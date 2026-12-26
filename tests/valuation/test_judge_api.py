# -*- coding: utf-8 -*-
"""judge_openai_compat：Claude / OpenAI / 兼容端点各自的请求形状、选 key、截断不当成回答。"""
import importlib
import io
import json

import httpx
import pytest

VARS = ("JUDGE_PROVIDER", "JUDGE_API_KEY", "JUDGE_MODEL", "JUDGE_BASE_URL", "JUDGE_EFFORT",
        "JUDGE_MAX_TOKENS", "JUDGE_TIMEOUT", "JUDGE_USAGE_LOG", "ANTHROPIC_API_KEY", "OPENAI_API_KEY",
        "GEMINI_API_KEY", "DEEPSEEK_API_KEY")


def _load(monkeypatch, **env):
    for k in VARS:
        monkeypatch.delenv(k, raising=False)
    for k, v in env.items():
        monkeypatch.setenv(k, v)
    import valuation.judge_openai_compat as j
    return importlib.reload(j)


def _reply(monkeypatch, j, body):
    seen = {}

    def post(url, headers, json, timeout):
        seen.update(url=url, headers=headers, body=json)
        return httpx.Response(200, json=body, request=httpx.Request("POST", url))
    monkeypatch.setattr(j.httpx, "post", post)
    return seen


def _openai_body(finish="stop"):
    return {"model": "m", "choices": [{"message": {"content": "{}"}, "finish_reason": finish}],
            "usage": {"prompt_tokens": 7, "completion_tokens": 3}}


BOTH = {"ANTHROPIC_API_KEY": "ka", "OPENAI_API_KEY": "ko"}
ALL = {**BOTH, "GEMINI_API_KEY": "kg", "DEEPSEEK_API_KEY": "kd"}


def test_openai_uses_own_key_and_new_token_param(monkeypatch, tmp_path):
    log = tmp_path / "u.jsonl"
    j = _load(monkeypatch, JUDGE_PROVIDER="openai", JUDGE_MODEL="m",
              JUDGE_USAGE_LOG=str(log), JUDGE_API_KEY="other-vendor", **BOTH)
    seen = _reply(monkeypatch, j, _openai_body())
    assert j.call_openai("hi") == "{}"
    assert seen["url"] == "https://api.openai.com/v1/chat/completions"
    assert seen["headers"]["Authorization"] == "Bearer ko"
    assert "max_completion_tokens" in seen["body"] and "max_tokens" not in seen["body"]
    assert json.loads(log.read_text(encoding="utf-8"))["input_tokens"] == 7


def test_compat_keeps_old_token_param(monkeypatch):
    j = _load(monkeypatch, JUDGE_PROVIDER="openai-compat", JUDGE_MODEL="m", JUDGE_API_KEY="k",
              JUDGE_BASE_URL="http://x/v1/")
    seen = _reply(monkeypatch, j, _openai_body())
    j.call_openai("hi")
    assert seen["url"] == "http://x/v1/chat/completions"
    assert seen["body"]["max_tokens"] == 16000 and "max_completion_tokens" not in seen["body"]


@pytest.mark.parametrize("provider, url, key", [
    ("gemini", "https://generativelanguage.googleapis.com/v1beta/openai/chat/completions", "kg"),
    ("deepseek", "https://api.deepseek.com/chat/completions", "kd")])
def test_gemini_and_deepseek_go_to_their_own_address(monkeypatch, provider, url, key):
    """不设上限就不传，用它们自己的默认值；设了才传。"""
    j = _load(monkeypatch, JUDGE_PROVIDER=provider, JUDGE_MODEL="m", JUDGE_API_KEY="other-vendor", **ALL)
    j.check_config()
    seen = _reply(monkeypatch, j, _openai_body())
    assert j.call_openai("hi") == "{}"
    assert seen["url"] == url and seen["headers"]["Authorization"] == f"Bearer {key}"
    assert set(seen["body"]) == {"model", "messages"}
    j = _load(monkeypatch, JUDGE_PROVIDER=provider, JUDGE_MODEL="m", JUDGE_MAX_TOKENS="9", **ALL)
    seen = _reply(monkeypatch, j, _openai_body())
    j.call_openai("hi")
    assert seen["body"]["max_tokens"] == 9


@pytest.mark.parametrize("finish, msg", [("length", "截断"), ("insufficient_system_resource", "没有答完"),
                                         ("aborted", "没有答完"), ("content_filter", "没有答完")])
def test_half_an_answer_is_an_error(monkeypatch, finish, msg):
    j = _load(monkeypatch, JUDGE_PROVIDER="deepseek", JUDGE_MODEL="m", **ALL)
    _reply(monkeypatch, j, _openai_body(finish))
    with pytest.raises(SystemExit, match=msg):
        j.call_openai("hi")


def test_anthropic_uses_own_key_and_skips_thinking(monkeypatch):
    j = _load(monkeypatch, **BOTH)
    seen = _reply(monkeypatch, j, {"stop_reason": "end_turn", "content": [
        {"type": "thinking", "thinking": "x"}, {"type": "text", "text": "{}"}]})
    assert j.call_anthropic("hi") == "{}"
    assert seen["headers"]["x-api-key"] == "ka"
    assert "output_config" not in seen["body"]


def test_truncated_answer_is_an_error(monkeypatch):
    j = _load(monkeypatch, JUDGE_PROVIDER="openai", JUDGE_MODEL="m", **BOTH)
    _reply(monkeypatch, j, _openai_body("length"))
    with pytest.raises(SystemExit, match="截断"):
        j.call_openai("hi")
    j = _load(monkeypatch, **BOTH)
    _reply(monkeypatch, j, {"stop_reason": "max_tokens", "content": []})
    with pytest.raises(SystemExit, match="截断"):
        j.call_anthropic("hi")


@pytest.mark.parametrize("env, msg", [
    ({"JUDGE_PROVIDER": "openai", "JUDGE_MODEL": "m", "ANTHROPIC_API_KEY": "ka"}, "OPENAI_API_KEY"),
    ({"JUDGE_PROVIDER": "openai", "OPENAI_API_KEY": "ko"}, "JUDGE_MODEL"),
    ({"JUDGE_PROVIDER": "openai-compat", "JUDGE_MODEL": "m", "JUDGE_API_KEY": "k"}, "JUDGE_BASE_URL"),
    ({"JUDGE_PROVIDER": "nope", "JUDGE_API_KEY": "k"}, "nope"),
])
def test_bad_config_says_what_is_missing(monkeypatch, env, msg):
    j = _load(monkeypatch, **env)
    with pytest.raises(SystemExit, match=msg):
        j.check_config()


def test_read_timeout_is_not_resent(monkeypatch):
    j = _load(monkeypatch, **BOTH)
    calls = []

    def slow(prompt):
        calls.append(1)
        raise httpx.ReadTimeout("slow")
    monkeypatch.setattr(j.sys, "stdin", io.TextIOWrapper(io.BytesIO(b"hi")))
    monkeypatch.setattr(j, "call_anthropic", slow)
    with pytest.raises(SystemExit, match="JUDGE_TIMEOUT"):
        j.main()
    assert len(calls) == 1


def test_prompt_is_read_as_utf8(monkeypatch, capsys):
    j = _load(monkeypatch, **BOTH)
    monkeypatch.setattr(j.sys, "stdin", io.TextIOWrapper(io.BytesIO("财报—估值".encode()),
                                                         encoding="cp1252"))
    monkeypatch.setattr(j, "call_anthropic", lambda p: "OK" if p == "财报—估值" else "BAD")
    j.main()
    assert capsys.readouterr().out.strip() == "OK"
