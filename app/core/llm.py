# -*- coding: utf-8 -*-
"""调大模型的统一入口：给一段系统提示、一段正文和一张 JSON 表，要回一个填好的 JSON 对象。

    data, usage = await llm.fill(system, user, schema)

用哪家模型由环境变量定，调用的地方不用知道。三种接法：

  LLM_PROVIDER=anthropic    Claude，走官方 SDK（anthropic）。key：LLM_API_KEY 或 ANTHROPIC_API_KEY。
                            LLM_MODEL 不设用 claude-opus-5-5
  LLM_PROVIDER=openai       OpenAI，走官方 SDK（openai）的 Chat Completions。
                            key：LLM_API_KEY 或 OPENAI_API_KEY。LLM_MODEL 必须设
  LLM_PROVIDER=compatible   任何说 OpenAI 接口的服务：Ollama、vLLM、LM Studio 这类自己起的开源模型，
                            或者 Together、Groq、DeepSeek、OpenRouter 这类托管的。LLM_BASE_URL 和
                            LLM_MODEL 必须设；本机服务不要 key 的可以不给

LLM_PROVIDER 不设时看有哪把 key：有 ANTHROPIC_API_KEY 就是 anthropic，否则有 OPENAI_API_KEY 就是
openai。都没有 = 没配，enabled() 是 False，调用的地方自己决定没有模型时怎么办。

其余变量（都可以不设）：
  LLM_BASE_URL       接口地址。anthropic / openai 一般不用设（走代理或网关时才设）
  LLM_EFFORT         思考力度。anthropic 默认 medium；openai / compatible 默认不传（不是每个模型都认），
                     设了就作为 reasoning_effort 传过去。设成 none = 哪家都不传
  LLM_JSON_MODE      openai / compatible 怎么要 JSON：auto（默认）先按 JSON Schema 严格输出要，
                     服务回 400 / 422 说不支持就退到 json_object，再不支持就只靠提示词；
                     也可以写死 schema / object / none
  LLM_MAX_TOKENS     回答的上限。anthropic 默认 32000；另两种默认不传，用服务自己的默认
  LLM_TIMEOUT        一次请求最多等几秒，默认 180。超时、限流、服务端出错会再试一次，所以换后备之前最多等两倍
  LLM_FALLBACK_PROVIDER / _MODEL / _API_KEY / _BASE_URL
                     后备：首选没成功时换它再试一次。只设 _MODEL = 同一家换个模型；
                     设了 _PROVIDER = 换一家（那一家的 key 和地址用带 FALLBACK 的这几个变量，
                     不设 key 时照样去读 ANTHROPIC_API_KEY / OPENAI_API_KEY）

两个 SDK 都是用到时才 import：没配模型的部署不为它们付内存（各几十 MB）。

模型的回答只保证是一个 JSON 对象。anthropic 和 schema 模式下服务端保证它符合那张表；
object / none 模式下不保证，调用的地方要自己当成不可信的输入来读。

    python -m app.core.llm        打印当前配置，并真的问模型一句，确认 key 和模型名是通的
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import sys
from dataclasses import dataclass
from urllib.parse import urlparse

log = logging.getLogger(__name__)

PROVIDERS = ("anthropic", "openai", "compatible")
ANTHROPIC_MODEL = "claude-opus-5-5"
ANTHROPIC_EFFORT = "medium"
ANTHROPIC_MAX_TOKENS = 32000
TIMEOUT = 180.0
RETRIES = 1        # SDK 默认重试 2 次，超时也算：首选卡住时要等三个 LLM_TIMEOUT 才轮到后备
JSON_MODES = ("schema", "object", "none")
# 模型的安全分类器偶尔会误拒一个请求：让 API 自己换到推荐的后备模型重跑
ANTHROPIC_FALLBACK_BETA = "server-side-fallback-2026-07-01"
_KEY_ENV = {"anthropic": "ANTHROPIC_API_KEY", "openai": "OPENAI_API_KEY"}
_ALIASES = {"claude": "anthropic", "openai_compatible": "compatible",
            "openai-compatible": "compatible", "ollama": "compatible", "local": "compatible"}


class LLMError(Exception):
    """这一次没拿到能用的回答。文字是写给人看的，会出现在管理页上。"""


@dataclass(frozen=True)
class Spec:
    provider: str
    model: str
    api_key: str = ""
    base_url: str = ""
    effort: str = ""
    json_mode: str = "auto"
    max_tokens: int | None = None
    timeout: float = TIMEOUT

    @property
    def label(self) -> str:
        return f"{self.provider}:{self.model}"


def _env(name: str) -> str:
    return os.environ.get(name, "").strip()


def _provider(raw: str) -> str:
    p = raw.lower()
    return _ALIASES.get(p, p)


def _number(name: str, default, cast):
    try:
        v = cast(_env(name))
    except ValueError:
        return default
    return v if v > 0 else default


def _spec(provider: str, model: str, api_key: str, base_url: str) -> Spec:
    effort = _env("LLM_EFFORT").lower()
    if effort == "none":
        effort = ""
    elif not effort and provider == "anthropic":
        effort = ANTHROPIC_EFFORT
    mode = _env("LLM_JSON_MODE").lower()
    return Spec(
        provider=provider,
        model=model or (ANTHROPIC_MODEL if provider == "anthropic" else ""),
        api_key=api_key or _env(_KEY_ENV.get(provider, "")),
        base_url=base_url,
        effort=effort,
        json_mode=mode if mode in JSON_MODES else "auto",
        max_tokens=_number("LLM_MAX_TOKENS",
                           ANTHROPIC_MAX_TOKENS if provider == "anthropic" else None, int),
        timeout=_number("LLM_TIMEOUT", TIMEOUT, float),
    )


def primary() -> Spec | None:
    """环境变量里配的首选模型；什么都没配返回 None。配了但配得不全也返回（problem() 会说缺什么）。"""
    provider = _provider(_env("LLM_PROVIDER"))
    if not provider:
        if _env("ANTHROPIC_API_KEY"):
            provider = "anthropic"
        elif _env("OPENAI_API_KEY"):
            provider = "openai"
        else:
            return None
    return _spec(provider, _env("LLM_MODEL"), _env("LLM_API_KEY"), _env("LLM_BASE_URL"))


def fallback(first: Spec | None = None) -> Spec | None:
    first = first or primary()
    provider = _provider(_env("LLM_FALLBACK_PROVIDER"))
    model = _env("LLM_FALLBACK_MODEL")
    if first is None or not (provider or model):
        return None
    if not provider or provider == first.provider:
        # 同一家换个模型：key 和地址不另给就沿用首选的
        spec = _spec(first.provider, model, _env("LLM_FALLBACK_API_KEY") or first.api_key,
                     _env("LLM_FALLBACK_BASE_URL") or first.base_url)
    else:
        spec = _spec(provider, model, _env("LLM_FALLBACK_API_KEY"), _env("LLM_FALLBACK_BASE_URL"))
    return None if spec == first else spec


def problem(spec: Spec | None) -> str | None:
    """这份配置哪里不全；没问题返回 None。只看配置，不联网。"""
    if spec is None:
        return "没配模型：设 LLM_PROVIDER，或者给一把 ANTHROPIC_API_KEY / OPENAI_API_KEY"
    if spec.provider not in PROVIDERS:
        return f"不认识的 LLM_PROVIDER {spec.provider!r}，只能是 {' / '.join(PROVIDERS)}"
    if not spec.model:
        return f"{spec.provider} 要设模型名（LLM_MODEL）"
    if spec.provider == "compatible" and not spec.base_url:
        return "compatible 要设接口地址（LLM_BASE_URL），比如 http://localhost:11434/v1"
    if spec.provider == "openai" and not spec.api_key:
        return "openai 要一把 key（LLM_API_KEY 或 OPENAI_API_KEY）"
    # anthropic 没给 key 不算错：SDK 还会去找别的登录方式（ant auth login 的配置、工作负载身份）
    return None


def specs() -> list[Spec]:
    """按顺序要试的模型：首选，然后后备。配置不全的不在里面。"""
    first = primary()
    return [s for s in (first, fallback(first)) if s is not None and problem(s) is None]


def enabled() -> bool:
    return bool(specs())


def _host(url: str) -> str:
    """只给主机名和端口：地址里可能带着 user:password@，不能出现在管理页上。"""
    u = urlparse(url if "//" in url else f"//{url}")
    try:
        port = u.port
    except ValueError:
        port = None
    host = u.hostname or ""
    return f"{host}:{port}" if host and port else host


def status() -> dict:
    """给管理页看的配置摘要。不含 key。"""
    def one(spec: Spec | None) -> dict | None:
        if spec is None:
            return None
        return {"provider": spec.provider, "model": spec.model,
                "base_url": _host(spec.base_url) if spec.base_url else None,
                "has_key": bool(spec.api_key), "problem": problem(spec)}
    first = primary()
    return {"enabled": enabled(), "primary": one(first), "fallback": one(fallback(first)),
            "problem": problem(first)}


# ---------------------------------------------------------------- 读模型的回答

_THINK_RE = re.compile(r"<think(?:ing)?>.*?</think(?:ing)?>", re.S | re.I)
_THINK_END_RE = re.compile(r"</think(?:ing)?>", re.I)


def _loads(text: str) -> bool:
    try:
        json.loads(text)
    except ValueError:
        return False
    return True


def parse_json_text(text: str) -> dict:
    """模型回的一段文字 -> JSON 对象。开源模型常在前面带一段 <think>，或者把 JSON 包在
    代码块里、前后加两句话：都剥掉，取最外层那对花括号。读不出一个对象就抛 LLMError。"""
    body = _THINK_RE.sub("", text or "").strip()
    try:
        data = json.loads(body)
    except ValueError:
        start, end = body.find("{"), body.rfind("}")
        tail = _THINK_END_RE.split(body)[-1]
        if tail != body and not (start < len(body) - len(tail) <= end and _loads(body[start:end + 1])):
            # 有的服务只留下 </think>、不带开头：前面的思考里也有花括号，会取错，去掉。
            # 正经的 JSON 里也可能写着这几个字，所以先看整段读不读得通
            body = tail
            start, end = body.find("{"), body.rfind("}")
        if start < 0 or end <= start:
            raise LLMError("模型的回答里没有 JSON") from None
        try:
            data = json.loads(body[start:end + 1])
        except ValueError as e:
            raise LLMError(f"模型的回答不是合法的 JSON：{e}") from e
    if not isinstance(data, dict):
        raise LLMError("模型的回答不是一个 JSON 对象")
    return data


def schema_hint(schema: dict) -> str:
    """服务端不替我们管格式时，把那张表写进提示词。"""
    return ("\n\n只输出一个 JSON 对象，前后不要有任何别的文字，也不要用代码块包起来。"
            "它必须符合下面这张 JSON Schema（每个 required 的键都要有，没有的值填 null 或空数组）：\n"
            + json.dumps(schema, ensure_ascii=False))


# ---------------------------------------------------------------- anthropic

async def _call_anthropic(spec: Spec, system: str, user: str, schema: dict, name: str
                          ) -> tuple[dict, dict]:
    try:
        import anthropic
    except ImportError as e:
        raise LLMError("服务器上没装 anthropic 这个包（pip install anthropic）") from e

    base = dict(model=spec.model, max_tokens=spec.max_tokens or ANTHROPIC_MAX_TOKENS,
                system=system, messages=[{"role": "user", "content": user}])
    fmt = {"type": "json_schema", "schema": schema}
    full = {**base, "output_config": {**({"effort": spec.effort} if spec.effort else {}),
                                      "format": fmt}}
    # 没给 key 时传 None，让 SDK 按它自己的顺序去找（环境变量、ant auth login 的配置……）
    client = anthropic.AsyncAnthropic(api_key=spec.api_key or None,
                                      base_url=spec.base_url or None, timeout=spec.timeout,
                                      max_retries=RETRIES)

    async def run(open_stream, request):
        # 流式：新闻稿加思考可能要跑一两分钟，非流式容易撞上 HTTP 超时
        async with open_stream(**request) as stream:
            return await stream.get_final_message()

    try:
        try:
            message = await run(client.beta.messages.stream,
                                {**full, "betas": [ANTHROPIC_FALLBACK_BETA], "fallbacks": "default"})
        except anthropic.BadRequestError as e:
            # 400 多半是某个参数这个模型不认（后备、思考力度）：去掉它们，发一个最朴素的请求再试一次
            log.warning("%s 不接受完整的请求（%s），去掉后备和思考力度再试", spec.label, e.message)
            message = await run(client.messages.stream, {**base, "output_config": {"format": fmt}})
    except anthropic.AuthenticationError as e:
        raise LLMError(f"API key 无效：{e.message}") from e
    except anthropic.PermissionDeniedError as e:
        raise LLMError(f"这把 key 没有权限：{e.message}") from e
    except anthropic.NotFoundError as e:
        raise LLMError(f"没有这个模型或接口：{e.message}") from e
    except anthropic.RateLimitError as e:
        raise LLMError(f"被限流：{e.message}") from e
    except anthropic.APIStatusError as e:
        raise LLMError(f"API 报错 {e.status_code}：{e.message}") from e
    except anthropic.APIConnectionError as e:
        raise LLMError(f"连不上 API：{e}") from e
    except anthropic.AnthropicError as e:      # 找不到任何登录方式之类，发请求之前就失败的
        raise LLMError(f"{type(e).__name__}：{e}") from e
    finally:
        await client.close()

    if message.stop_reason == "refusal":
        raise LLMError("模型拒绝了这个请求")
    if message.stop_reason == "max_tokens":
        raise LLMError("模型的回答被截断了（LLM_MAX_TOKENS 太小）")
    text = next((b.text for b in message.content if b.type == "text"), "")
    return parse_json_text(text), {"model": message.model,
                                   "input_tokens": message.usage.input_tokens,
                                   "output_tokens": message.usage.output_tokens}


# ---------------------------------------------------------------- openai / compatible

def _json_modes(spec: Spec) -> list[str]:
    return list(JSON_MODES) if spec.json_mode == "auto" else [spec.json_mode]


def _openai_request(spec: Spec, system: str, user: str, schema: dict, name: str, mode: str) -> dict:
    """这一种 JSON 模式下发给 Chat Completions 的参数。纯函数。"""
    if mode != "schema":
        system = system + schema_hint(schema)
    request: dict = {"model": spec.model,
                     "messages": [{"role": "system", "content": system},
                                  {"role": "user", "content": user}]}
    if mode == "schema":
        request["response_format"] = {"type": "json_schema",
                                      "json_schema": {"name": name, "schema": schema,
                                                      "strict": True}}
    elif mode == "object":
        request["response_format"] = {"type": "json_object"}
    if spec.effort:
        request["reasoning_effort"] = spec.effort
    if spec.max_tokens:
        # OpenAI 自己的新模型只认 max_completion_tokens；自己起的服务大多只认老的 max_tokens
        request["max_completion_tokens" if spec.provider == "openai" else "max_tokens"] = \
            spec.max_tokens
    return request


async def _call_openai(spec: Spec, system: str, user: str, schema: dict, name: str
                       ) -> tuple[dict, dict]:
    try:
        import openai
    except ImportError as e:
        raise LLMError("服务器上没装 openai 这个包（pip install openai）") from e

    # 本机起的服务不查 key，但 SDK 不许空着
    client = openai.AsyncOpenAI(api_key=spec.api_key or "not-needed",
                                base_url=spec.base_url or None, timeout=spec.timeout,
                                max_retries=RETRIES)
    modes = _json_modes(spec)
    try:
        for i, mode in enumerate(modes):
            try:
                resp = await client.chat.completions.create(
                    **_openai_request(spec, system, user, schema, name, mode))
                break
            except (openai.BadRequestError, openai.UnprocessableEntityError) as e:
                if i + 1 == len(modes):
                    raise
                # 不认 json_schema / json_object 的服务会在这里回 400 或 422：退一档再要
                log.warning("%s 不接受 JSON 模式 %s（%s），换 %s", spec.label, mode, e.message,
                            modes[i + 1])
    except openai.AuthenticationError as e:
        raise LLMError(f"API key 无效：{e.message}") from e
    except openai.PermissionDeniedError as e:
        raise LLMError(f"这把 key 没有权限：{e.message}") from e
    except openai.NotFoundError as e:
        raise LLMError(f"没有这个模型或接口：{e.message}") from e
    except openai.RateLimitError as e:
        raise LLMError(f"被限流或额度用完了：{e.message}") from e
    except openai.APIStatusError as e:
        raise LLMError(f"API 报错 {e.status_code}：{e.message}") from e
    except openai.APIConnectionError as e:
        raise LLMError(f"连不上 API：{e}") from e
    except openai.OpenAIError as e:
        raise LLMError(f"{type(e).__name__}：{e}") from e
    finally:
        await client.close()

    if not hasattr(resp, "choices"):      # 回了 200 的网页：SDK 原样给一段字符串
        raise LLMError("接口回的不是 Chat Completions 的格式，检查 LLM_BASE_URL（多半要以 /v1 结尾）")
    choice = resp.choices[0] if resp.choices else None
    if choice is None:
        raise LLMError("模型没有给出回答")
    if getattr(choice.message, "refusal", None):
        raise LLMError("模型拒绝了这个请求")
    if choice.finish_reason == "length":
        raise LLMError("模型的回答被截断了（调大 LLM_MAX_TOKENS 或服务端的上限）")
    if choice.finish_reason == "content_filter":
        raise LLMError("回答被内容过滤拦下了")
    usage = resp.usage
    return parse_json_text(choice.message.content or ""), {
        "model": resp.model or spec.model, "json_mode": mode,
        "input_tokens": getattr(usage, "prompt_tokens", None),
        "output_tokens": getattr(usage, "completion_tokens", None)}


_CALLERS = {"anthropic": _call_anthropic, "openai": _call_openai, "compatible": _call_openai}


# ---------------------------------------------------------------- 入口

async def fill(system: str, user: str, schema: dict, *, name: str = "result"
               ) -> tuple[dict, dict]:
    """让模型按 schema 填一个 JSON 对象。返回 (对象, 用量)。

    按 specs() 的顺序试，第一个成功的算数。用量里 provider / model 是实际作答的那个，
    attempts 记着前面没成功的那几次。全都没成功抛 LLMError，文字里写明每一家败在哪。"""
    plan = specs()
    if not plan:
        raise LLMError(problem(primary()) or "没配模型")
    failed: list[dict] = []
    for i, spec in enumerate(plan):
        try:
            data, usage = await _CALLERS[spec.provider](spec, system, user, schema, name)
        except LLMError as e:
            failed.append({"provider": spec.provider, "model": spec.model, "error": str(e)})
            if i + 1 < len(plan):
                log.warning("%s 没成功（%s），换 %s 再试", spec.label, e, plan[i + 1].label)
            continue
        return data, {"provider": spec.provider, **usage, "attempts": failed}
    if len(failed) == 1:
        raise LLMError(failed[0]["error"])
    raise LLMError("；".join(f"{f['provider']}:{f['model']}：{f['error']}" for f in failed))


_PING_SCHEMA = {"type": "object", "properties": {"answer": {"type": "string"}},
                "required": ["answer"], "additionalProperties": False}


def main() -> int:
    print(json.dumps(status(), ensure_ascii=False, indent=1))
    if not enabled():
        return 1
    try:
        data, usage = asyncio.run(fill("你在做连通性测试。", "把 answer 填成 ok。", _PING_SCHEMA,
                                       name="ping"))
    except LLMError as e:
        print(f"没通：{e}", file=sys.stderr)
        return 1
    print(json.dumps({"answer": data, "usage": usage}, ensure_ascii=False, indent=1))
    return 0


if __name__ == "__main__":
    sys.exit(main())
