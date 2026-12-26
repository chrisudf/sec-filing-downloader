# -*- coding: utf-8 -*-
"""app/core/llm.py：读配置、读模型的回答、几家之间怎么换。

后半截用真的 anthropic / openai SDK 对着本机起的一个假服务发请求（不出本机、不要 key）：
看 SDK 实际发出去的请求体是不是我们以为的那样，以及各种失败落到哪句话上。没装 SDK 的环境跳过。
"""
import asyncio
import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from app.core import llm

SCHEMA = {"type": "object", "properties": {"answer": {"type": "string"}},
          "required": ["answer"], "additionalProperties": False}
LLM_VARS = ("LLM_PROVIDER", "LLM_MODEL", "LLM_API_KEY", "LLM_BASE_URL", "LLM_EFFORT",
            "LLM_JSON_MODE", "LLM_MAX_TOKENS", "LLM_TIMEOUT", "LLM_FALLBACK_PROVIDER",
            "LLM_FALLBACK_MODEL", "LLM_FALLBACK_API_KEY", "LLM_FALLBACK_BASE_URL",
            "ANTHROPIC_API_KEY", "OPENAI_API_KEY", "ANTHROPIC_BASE_URL", "OPENAI_BASE_URL",
            "ANTHROPIC_AUTH_TOKEN", "ANTHROPIC_PROFILE")


@pytest.fixture(autouse=True)
def clean_env(monkeypatch):
    for name in LLM_VARS:
        monkeypatch.delenv(name, raising=False)


def _set(monkeypatch, **env):
    for k, v in env.items():
        monkeypatch.setenv(k, v)


# ---------------------------------------------------------------- 配置

def test_nothing_configured_is_off():
    assert llm.primary() is None
    assert llm.specs() == []
    assert not llm.enabled()
    st = llm.status()
    assert st["enabled"] is False and st["primary"] is None and "没配模型" in st["problem"]


def test_anthropic_key_alone_is_enough(monkeypatch):
    _set(monkeypatch, ANTHROPIC_API_KEY="k-a")
    spec = llm.primary()
    assert (spec.provider, spec.model, spec.api_key) == ("anthropic", "claude-opus-5-5", "k-a")
    assert spec.effort == "medium" and spec.max_tokens == 32000
    assert llm.enabled()


def test_openai_key_alone_still_needs_a_model(monkeypatch):
    _set(monkeypatch, OPENAI_API_KEY="k-o")
    assert llm.primary().provider == "openai"
    assert not llm.enabled()
    assert "LLM_MODEL" in llm.status()["problem"]
    _set(monkeypatch, LLM_MODEL="some-model")
    assert llm.enabled()
    spec = llm.primary()
    # openai 默认不传思考力度和上限：不是每个模型都认
    assert spec.effort == "" and spec.max_tokens is None


def test_anthropic_wins_when_both_keys_are_present(monkeypatch):
    _set(monkeypatch, ANTHROPIC_API_KEY="k-a", OPENAI_API_KEY="k-o")
    assert llm.primary().provider == "anthropic"
    _set(monkeypatch, LLM_PROVIDER="openai", LLM_MODEL="m")
    spec = llm.primary()
    assert (spec.provider, spec.api_key) == ("openai", "k-o")


def test_llm_api_key_beats_the_provider_specific_one(monkeypatch):
    _set(monkeypatch, LLM_PROVIDER="anthropic", LLM_API_KEY="generic", ANTHROPIC_API_KEY="specific")
    assert llm.primary().api_key == "generic"


def test_compatible_needs_base_url_and_model_but_no_key(monkeypatch):
    _set(monkeypatch, LLM_PROVIDER="compatible")
    assert "LLM_MODEL" in llm.problem(llm.primary())
    _set(monkeypatch, LLM_MODEL="qwen3:32b")
    assert "LLM_BASE_URL" in llm.problem(llm.primary())
    _set(monkeypatch, LLM_BASE_URL="http://localhost:11434/v1")
    assert llm.problem(llm.primary()) is None and llm.enabled()
    assert llm.primary().api_key == ""


@pytest.mark.parametrize("alias", ["ollama", "local", "openai-compatible", "OpenAI_Compatible"])
def test_provider_aliases(monkeypatch, alias):
    _set(monkeypatch, LLM_PROVIDER=alias, LLM_MODEL="m", LLM_BASE_URL="http://x/v1")
    assert llm.primary().provider == "compatible"


def test_unknown_provider_is_reported_not_guessed(monkeypatch):
    _set(monkeypatch, LLM_PROVIDER="gemini", LLM_MODEL="m", LLM_API_KEY="k")
    assert not llm.enabled()
    assert "gemini" in llm.status()["problem"]


def test_effort_none_and_bad_numbers(monkeypatch):
    _set(monkeypatch, ANTHROPIC_API_KEY="k", LLM_EFFORT="none", LLM_MAX_TOKENS="abc",
         LLM_TIMEOUT="-3", LLM_JSON_MODE="weird")
    spec = llm.primary()
    assert spec.effort == "" and spec.max_tokens == 32000 and spec.timeout == llm.TIMEOUT
    assert spec.json_mode == "auto"


def test_fallback_same_provider_other_model(monkeypatch):
    _set(monkeypatch, ANTHROPIC_API_KEY="k", LLM_FALLBACK_MODEL="claude-sonnet-5-5")
    first, second = llm.specs()
    assert (second.provider, second.model, second.api_key) == ("anthropic", "claude-sonnet-5-5", "k")
    assert first.model == "claude-opus-5-5"


def test_fallback_other_provider_uses_its_own_key(monkeypatch):
    _set(monkeypatch, ANTHROPIC_API_KEY="k-a", OPENAI_API_KEY="k-o",
         LLM_FALLBACK_PROVIDER="openai", LLM_FALLBACK_MODEL="m2")
    first, second = llm.specs()
    assert (first.provider, first.api_key) == ("anthropic", "k-a")
    assert (second.provider, second.model, second.api_key, second.base_url) == ("openai", "m2", "k-o", "")


def test_fallback_identical_to_primary_is_dropped(monkeypatch):
    _set(monkeypatch, ANTHROPIC_API_KEY="k", LLM_FALLBACK_MODEL="claude-opus-5-5")
    assert len(llm.specs()) == 1


def test_broken_fallback_does_not_disable_the_primary(monkeypatch):
    _set(monkeypatch, ANTHROPIC_API_KEY="k", LLM_FALLBACK_PROVIDER="compatible",
         LLM_FALLBACK_MODEL="m")           # 缺地址
    assert [s.provider for s in llm.specs()] == ["anthropic"]
    assert "LLM_BASE_URL" in llm.status()["fallback"]["problem"]


def test_status_never_contains_a_key(monkeypatch):
    _set(monkeypatch, LLM_PROVIDER="compatible", LLM_MODEL="m", LLM_API_KEY="sk-very-secret",
         LLM_BASE_URL="https://user:pw@api.example.com/v1?token=abc",
         LLM_FALLBACK_PROVIDER="anthropic", LLM_FALLBACK_API_KEY="sk-also-secret")
    text = json.dumps(llm.status())
    assert "secret" not in text and "token=abc" not in text
    assert "user" not in text and "pw" not in text                # 地址里的登录信息也不露
    assert llm.status()["primary"]["base_url"] == "api.example.com"
    assert llm._host("http://localhost:11434/v1") == "localhost:11434"
    assert llm.status()["primary"]["has_key"] is True


# ---------------------------------------------------------------- 读回答

@pytest.mark.parametrize("text", [
    '{"answer": "ok"}',
    '  \n{"answer": "ok"}\n',
    '```json\n{"answer": "ok"}\n```',
    '<think>先想一想 {不是这个}</think>\n{"answer": "ok"}',
    '<thinking>hmm</thinking>好的，结果如下：\n{"answer": "ok"}\n希望有帮助',
    '先想 {a} 一下</think>\n{"answer": "ok"}',          # 服务端只拆掉了开头的 <think>
])
def test_parse_json_text_peels_wrappers(text):
    assert llm.parse_json_text(text) == {"answer": "ok"}


def test_think_tag_inside_a_valid_answer_is_kept():
    answer = '{"answer": "写着 </think> 几个字"}'
    for text in (answer, f"```json\n{answer}\n```", f"好的：\n{answer}"):
        assert llm.parse_json_text(text) == {"answer": "写着 </think> 几个字"}


def test_a_draft_in_the_thinking_is_not_the_answer():
    with pytest.raises(llm.LLMError):
        llm.parse_json_text('草稿 {"answer": "draft"}</think>抱歉，我做不到')


@pytest.mark.parametrize("text", ["", "抱歉，我做不到", "[1, 2]", '{"answer": ', "{oops}"])
def test_parse_json_text_rejects_non_objects(text):
    with pytest.raises(llm.LLMError):
        llm.parse_json_text(text)


def test_openai_request_per_mode():
    spec = llm.Spec("openai", "m", effort="low", max_tokens=900)
    r = llm._openai_request(spec, "SYS", "USER", SCHEMA, "brief", "schema")
    assert r["response_format"] == {"type": "json_schema", "json_schema": {
        "name": "brief", "schema": SCHEMA, "strict": True}}
    assert r["messages"] == [{"role": "system", "content": "SYS"},
                             {"role": "user", "content": "USER"}]
    assert r["reasoning_effort"] == "low" and r["max_completion_tokens"] == 900

    r = llm._openai_request(spec, "SYS", "USER", SCHEMA, "brief", "object")
    assert r["response_format"] == {"type": "json_object"}
    assert '"additionalProperties": false' in r["messages"][0]["content"]

    spec = llm.Spec("compatible", "m", max_tokens=900)
    r = llm._openai_request(spec, "SYS", "USER", SCHEMA, "brief", "none")
    assert "response_format" not in r and "reasoning_effort" not in r
    assert r["max_tokens"] == 900 and "max_completion_tokens" not in r
    assert r["messages"][0]["content"].startswith("SYS") and "JSON Schema" in r["messages"][0]["content"]


# ---------------------------------------------------------------- 几家之间怎么换

def _fake_callers(monkeypatch, script):
    """script: {provider: 回答 dict 或 LLMError}。记下调用顺序。"""
    calls = []

    def make(provider):
        async def call(spec, system, user, schema, name):
            calls.append(spec.label)
            out = script[provider]
            if isinstance(out, Exception):
                raise out
            return out, {"model": spec.model, "input_tokens": 1, "output_tokens": 2}
        return call
    monkeypatch.setattr(llm, "_CALLERS", {p: make(p) for p in llm.PROVIDERS})
    return calls


def test_fill_without_config_says_what_is_missing():
    with pytest.raises(llm.LLMError, match="没配模型"):
        asyncio.run(llm.fill("s", "u", SCHEMA))


def test_fill_returns_first_success(monkeypatch):
    _set(monkeypatch, ANTHROPIC_API_KEY="k", LLM_FALLBACK_PROVIDER="openai",
         LLM_FALLBACK_MODEL="m2", OPENAI_API_KEY="k2")
    calls = _fake_callers(monkeypatch, {"anthropic": {"answer": "a"}, "openai": {"answer": "o"}})
    data, usage = asyncio.run(llm.fill("s", "u", SCHEMA))
    assert data == {"answer": "a"} and calls == ["anthropic:claude-opus-5-5"]
    assert usage["provider"] == "anthropic" and usage["attempts"] == []


def test_fill_moves_to_fallback_and_records_why(monkeypatch):
    _set(monkeypatch, ANTHROPIC_API_KEY="k", LLM_FALLBACK_PROVIDER="openai",
         LLM_FALLBACK_MODEL="m2", OPENAI_API_KEY="k2")
    calls = _fake_callers(monkeypatch, {"anthropic": llm.LLMError("被限流：慢点"),
                                        "openai": {"answer": "o"}})
    data, usage = asyncio.run(llm.fill("s", "u", SCHEMA))
    assert data == {"answer": "o"} and calls == ["anthropic:claude-opus-5-5", "openai:m2"]
    assert (usage["provider"], usage["model"]) == ("openai", "m2")
    assert usage["attempts"] == [{"provider": "anthropic", "model": "claude-opus-5-5",
                                  "error": "被限流：慢点"}]


def test_fill_all_failed_names_each(monkeypatch):
    _set(monkeypatch, ANTHROPIC_API_KEY="k", LLM_FALLBACK_PROVIDER="openai",
         LLM_FALLBACK_MODEL="m2", OPENAI_API_KEY="k2")
    _fake_callers(monkeypatch, {"anthropic": llm.LLMError("A 坏了"), "openai": llm.LLMError("B 坏了")})
    with pytest.raises(llm.LLMError) as e:
        asyncio.run(llm.fill("s", "u", SCHEMA))
    assert "anthropic:claude-opus-5-5：A 坏了" in str(e.value) and "openai:m2：B 坏了" in str(e.value)


def test_fill_single_failure_keeps_the_plain_message(monkeypatch):
    _set(monkeypatch, ANTHROPIC_API_KEY="k")
    _fake_callers(monkeypatch, {"anthropic": llm.LLMError("API key 无效：x")})
    with pytest.raises(llm.LLMError) as e:
        asyncio.run(llm.fill("s", "u", SCHEMA))
    assert str(e.value) == "API key 无效：x"


# ---------------------------------------------------------------- 真 SDK 对本机假服务

class FakeAPI:
    """本机 HTTP 服务：每个请求交给 handler(path, headers, body) -> (状态码, 响应头, 响应体字节)。"""

    def __init__(self, handler):
        self.requests: list[dict] = []
        outer = self

        class H(BaseHTTPRequestHandler):
            def do_POST(self):
                body = json.loads(self.rfile.read(int(self.headers.get("content-length", 0))))
                outer.requests.append({"path": self.path, "headers": {k.lower(): v for k, v in self.headers.items()},
                                       "body": body})
                status, headers, payload = handler(self.path, self.headers, body)
                self.send_response(status)
                for k, v in headers.items():
                    self.send_header(k, v)
                self.send_header("content-length", str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)

            def log_message(self, *a):
                pass

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), H)
        self.url = f"http://127.0.0.1:{self.server.server_address[1]}"
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def close(self):
        self.server.shutdown()
        self.server.server_close()


@pytest.fixture
def api():
    servers = []

    def start(handler):
        servers.append(FakeAPI(handler))
        return servers[-1]
    yield start
    for s in servers:
        s.close()


def _json(status, obj):
    return status, {"content-type": "application/json"}, json.dumps(obj).encode()


def _sse(text, *, stop_reason="end_turn", model="claude-opus-5-5"):
    events = [
        ("message_start", {"type": "message_start", "message": {
            "id": "msg_1", "type": "message", "role": "assistant", "model": model, "content": [],
            "stop_reason": None, "stop_sequence": None,
            "usage": {"input_tokens": 1200, "output_tokens": 0}}}),
        ("content_block_start", {"type": "content_block_start", "index": 0,
                                 "content_block": {"type": "text", "text": ""}}),
        ("content_block_delta", {"type": "content_block_delta", "index": 0,
                                 "delta": {"type": "text_delta", "text": text}}),
        ("content_block_stop", {"type": "content_block_stop", "index": 0}),
        ("message_delta", {"type": "message_delta",
                           "delta": {"stop_reason": stop_reason, "stop_sequence": None},
                           "usage": {"output_tokens": 34}}),
        ("message_stop", {"type": "message_stop"}),
    ]
    payload = "".join(f"event: {name}\ndata: {json.dumps(data)}\n\n" for name, data in events)
    return 200, {"content-type": "text/event-stream"}, payload.encode()


def _anthropic_error(status, kind, message):
    return _json(status, {"type": "error", "error": {"type": kind, "message": message}})


def _completion(content, *, finish="stop", model="m-served", refusal=None):
    return _json(200, {"id": "c1", "object": "chat.completion", "created": 1, "model": model,
                       "choices": [{"index": 0, "finish_reason": finish,
                                    "message": {"role": "assistant", "content": content,
                                                "refusal": refusal}}],
                       "usage": {"prompt_tokens": 900, "completion_tokens": 21,
                                 "total_tokens": 921}})


def _openai_error(status, message):
    return _json(status, {"error": {"message": message, "type": "invalid_request_error"}})


def test_anthropic_sdk_request_and_answer(monkeypatch, api):
    pytest.importorskip("anthropic")
    srv = api(lambda path, headers, body: _sse('{"answer": "ok"}'))
    _set(monkeypatch, LLM_PROVIDER="anthropic", LLM_API_KEY="k-test", LLM_BASE_URL=srv.url)
    data, usage = asyncio.run(llm.fill("SYS", "USER", SCHEMA))
    assert data == {"answer": "ok"}
    assert usage == {"provider": "anthropic", "model": "claude-opus-5-5", "input_tokens": 1200,
                     "output_tokens": 34, "attempts": []}
    (req,) = srv.requests
    assert req["path"].startswith("/v1/messages")
    body = req["body"]
    assert body["model"] == "claude-opus-5-5" and body["stream"] is True
    assert body["system"] == "SYS" and body["messages"] == [{"role": "user", "content": "USER"}]
    assert body["output_config"] == {"effort": "medium",
                                     "format": {"type": "json_schema", "schema": SCHEMA}}
    assert body["fallbacks"] == "default"
    assert llm.ANTHROPIC_FALLBACK_BETA in req["headers"]["anthropic-beta"]
    # key 放在哪个头里随 SDK 版本变（老的 x-api-key，新的 Authorization），只认它带上了
    assert "k-test" in (req["headers"].get("x-api-key") or req["headers"].get("authorization"))
    # 这个模型不接受的参数一个都不能带
    for banned in ("temperature", "top_p", "top_k", "tool_choice", "thinking"):
        assert banned not in body, banned


def test_anthropic_400_retries_with_a_plain_request(monkeypatch, api):
    pytest.importorskip("anthropic")

    def handler(path, headers, body):
        if "fallbacks" in body:
            return _anthropic_error(400, "invalid_request_error", "fallbacks: not supported")
        return _sse('{"answer": "plain"}', model="claude-haiku-4-5")
    srv = api(handler)
    _set(monkeypatch, LLM_PROVIDER="anthropic", LLM_API_KEY="k", LLM_BASE_URL=srv.url,
         LLM_MODEL="claude-haiku-4-5")
    data, usage = asyncio.run(llm.fill("SYS", "USER", SCHEMA))
    assert data == {"answer": "plain"} and usage["model"] == "claude-haiku-4-5"
    first, second = srv.requests
    assert "fallbacks" not in second["body"] and "anthropic-beta" not in second["headers"]
    assert second["body"]["output_config"] == {"format": {"type": "json_schema", "schema": SCHEMA}}


@pytest.mark.parametrize("status, kind, expect", [
    (401, "authentication_error", "API key 无效"),
    (403, "permission_error", "没有权限"),
    (404, "not_found_error", "没有这个模型"),
])
def test_anthropic_errors_become_readable(monkeypatch, api, status, kind, expect):
    pytest.importorskip("anthropic")
    srv = api(lambda *a: _anthropic_error(status, kind, "nope"))
    _set(monkeypatch, LLM_PROVIDER="anthropic", LLM_API_KEY="k", LLM_BASE_URL=srv.url)
    with pytest.raises(llm.LLMError, match=expect):
        asyncio.run(llm.fill("s", "u", SCHEMA))


@pytest.mark.parametrize("stop, expect", [("refusal", "拒绝"), ("max_tokens", "截断")])
def test_anthropic_stop_reasons(monkeypatch, api, stop, expect):
    pytest.importorskip("anthropic")
    srv = api(lambda *a: _sse('{"answer": "x"}', stop_reason=stop))
    _set(monkeypatch, LLM_PROVIDER="anthropic", LLM_API_KEY="k", LLM_BASE_URL=srv.url)
    with pytest.raises(llm.LLMError, match=expect):
        asyncio.run(llm.fill("s", "u", SCHEMA))


def test_openai_sdk_request_and_answer(monkeypatch, api):
    pytest.importorskip("openai")
    srv = api(lambda *a: _completion('{"answer": "ok"}'))
    _set(monkeypatch, LLM_PROVIDER="openai", LLM_API_KEY="k-test", LLM_MODEL="m-asked",
         LLM_BASE_URL=srv.url + "/v1")
    data, usage = asyncio.run(llm.fill("SYS", "USER", SCHEMA, name="brief"))
    assert data == {"answer": "ok"}
    assert usage == {"provider": "openai", "model": "m-served", "json_mode": "schema",
                     "input_tokens": 900, "output_tokens": 21, "attempts": []}
    (req,) = srv.requests
    assert req["path"] == "/v1/chat/completions"
    assert req["headers"]["authorization"] == "Bearer k-test"
    body = req["body"]
    assert body["model"] == "m-asked"
    assert body["response_format"]["json_schema"] == {"name": "brief", "schema": SCHEMA,
                                                      "strict": True}
    for absent in ("reasoning_effort", "max_tokens", "max_completion_tokens", "temperature",
                   "stream"):
        assert absent not in body, absent


def test_compatible_server_degrades_json_mode(monkeypatch, api):
    pytest.importorskip("openai")

    def handler(path, headers, body):
        fmt = (body.get("response_format") or {}).get("type")
        if fmt == "json_schema":
            return _openai_error(400, "response_format json_schema is not supported")
        if fmt == "json_object":
            return _openai_error(422, "response_format is not supported")
        return _completion('<think>嗯</think>\n```json\n{"answer": "local"}\n```')
    srv = api(handler)
    _set(monkeypatch, LLM_PROVIDER="ollama", LLM_MODEL="qwen3:32b", LLM_BASE_URL=srv.url + "/v1")
    data, usage = asyncio.run(llm.fill("SYS", "USER", SCHEMA))
    assert data == {"answer": "local"} and usage["json_mode"] == "none"
    assert [(r["body"].get("response_format") or {}).get("type") for r in srv.requests] == [
        "json_schema", "json_object", None]
    last = srv.requests[-1]["body"]
    assert "JSON Schema" in last["messages"][0]["content"]
    assert srv.requests[-1]["headers"]["authorization"] == "Bearer not-needed"


def test_fixed_json_mode_does_not_degrade(monkeypatch, api):
    pytest.importorskip("openai")
    srv = api(lambda *a: _openai_error(400, "bad schema"))
    _set(monkeypatch, LLM_PROVIDER="openai", LLM_API_KEY="k", LLM_MODEL="m",
         LLM_BASE_URL=srv.url + "/v1", LLM_JSON_MODE="schema")
    with pytest.raises(llm.LLMError, match="API 报错 400"):
        asyncio.run(llm.fill("s", "u", SCHEMA))
    assert len(srv.requests) == 1


@pytest.mark.parametrize("resp, expect", [
    (_openai_error(401, "bad key"), "API key 无效"),
    (_openai_error(404, "no such model"), "没有这个模型"),
    (_completion('{"answer": "x"}', finish="length"), "截断"),
    (_completion(None, refusal="不行"), "拒绝"),
    (_completion("我不知道"), "没有 JSON"),
])
def test_openai_failures_become_readable(monkeypatch, api, resp, expect):
    pytest.importorskip("openai")
    srv = api(lambda *a: resp)
    _set(monkeypatch, LLM_PROVIDER="openai", LLM_API_KEY="k", LLM_MODEL="m",
         LLM_BASE_URL=srv.url + "/v1")
    with pytest.raises(llm.LLMError, match=expect):
        asyncio.run(llm.fill("s", "u", SCHEMA))


def test_cross_provider_fallback_end_to_end(monkeypatch, api):
    pytest.importorskip("anthropic")
    pytest.importorskip("openai")
    claude = api(lambda *a: _anthropic_error(401, "authentication_error", "invalid x-api-key"))
    local = api(lambda *a: _completion('{"answer": "from-local"}', model="llama"))
    _set(monkeypatch, LLM_PROVIDER="anthropic", LLM_API_KEY="k", LLM_BASE_URL=claude.url,
         LLM_FALLBACK_PROVIDER="compatible", LLM_FALLBACK_MODEL="llama",
         LLM_FALLBACK_BASE_URL=local.url + "/v1")
    data, usage = asyncio.run(llm.fill("s", "u", SCHEMA))
    assert data == {"answer": "from-local"}
    assert (usage["provider"], usage["model"]) == ("compatible", "llama")
    assert usage["attempts"][0]["provider"] == "anthropic"
    assert "API key 无效" in usage["attempts"][0]["error"]


def test_web_page_instead_of_an_api_moves_to_the_fallback(monkeypatch, api):
    """LLM_BASE_URL 忘了写 /v1：服务回 200 的欢迎页。"""
    pytest.importorskip("openai")
    web = api(lambda *a: (200, {"content-type": "text/html"}, b"<html>welcome</html>"))
    good = api(lambda *a: _completion('{"answer": "ok"}'))
    _set(monkeypatch, LLM_PROVIDER="compatible", LLM_MODEL="m", LLM_BASE_URL=web.url,
         LLM_FALLBACK_PROVIDER="compatible", LLM_FALLBACK_MODEL="m2", LLM_FALLBACK_BASE_URL=good.url + "/v1")
    data, usage = asyncio.run(llm.fill("s", "u", SCHEMA))
    assert data == {"answer": "ok"} and "LLM_BASE_URL" in usage["attempts"][0]["error"]


@pytest.mark.parametrize("provider", ["openai", "anthropic"])
def test_a_failing_server_is_asked_twice_not_three_times(monkeypatch, api, provider):
    pytest.importorskip(provider)
    srv = api(lambda *a: _openai_error(503, "busy"))
    _set(monkeypatch, LLM_PROVIDER=provider, LLM_API_KEY="k", LLM_MODEL="m", LLM_BASE_URL=srv.url)
    with pytest.raises(llm.LLMError):
        asyncio.run(llm.fill("s", "u", SCHEMA))
    assert len(srv.requests) == 1 + llm.RETRIES == 2
