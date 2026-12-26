# -*- coding: utf-8 -*-
"""通用 API 判断层：stdin 进 prompt，stdout 出模型回答。

替代本机 `claude -p`（消费者订阅无法部署、且商用违反 ToS）——走 API 计费，
单次报告成本可计量，是部署/收费的前置。用法：

    export VALUATION_JUDGMENT_CMD="python valuation/judge_openai_compat.py"

    # Claude（原生 Messages API）
    export JUDGE_PROVIDER=anthropic           # 默认
    export ANTHROPIC_API_KEY=...              # 或 JUDGE_API_KEY
    export JUDGE_MODEL=claude-opus-5-6        # 默认

    # OpenAI（Chat Completions）
    export JUDGE_PROVIDER=openai
    export OPENAI_API_KEY=...                 # 或 JUDGE_API_KEY
    export JUDGE_MODEL=gpt-6.2-sol            # 必须设

    # Gemini / DeepSeek（各自的 OpenAI 兼容接口，地址是固定的）
    export JUDGE_PROVIDER=gemini              # 或 deepseek
    export GEMINI_API_KEY=...                 # 或 DEEPSEEK_API_KEY
    export JUDGE_MODEL=gemini-4-neon          # 必须设

    # 或任何别的 OpenAI 兼容端点（Qwen / Kimi / GLM ...）
    export JUDGE_PROVIDER=openai-compat
    export JUDGE_BASE_URL=https://api.example.com/v1
    export JUDGE_API_KEY=sk-...
    export JUDGE_MODEL=...

几把 key 可以同时放在 .env 里，靠 JUDGE_PROVIDER 选用哪把。其余可选变量：
JUDGE_EFFORT（思考力度，不设用模型默认）、JUDGE_MAX_TOKENS（回答上限，含思考，默认 32000，兼容端点 16000；
Gemini、DeepSeek 不设就不传，用它们自己的默认 64K）、
JUDGE_TIMEOUT（秒，默认 540）、JUDGE_USAGE_LOG（每次调用把模型名和 token 数追加进这个 jsonl）。

schema 校验与重试在 valuation_service 里对所有 provider 通用，这里只负责一问一答。
"""
import json
import os
import sys
import time

import httpx

PROVIDER = os.environ.get("JUDGE_PROVIDER", "").strip().lower() or "anthropic"
_KEY_ENV = {"anthropic": "ANTHROPIC_API_KEY", "openai": "OPENAI_API_KEY",
            "gemini": "GEMINI_API_KEY", "deepseek": "DEEPSEEK_API_KEY"}
_BASE = {"openai": "https://api.openai.com/v1",
         "gemini": "https://generativelanguage.googleapis.com/v1beta/openai",
         "deepseek": "https://api.deepseek.com"}
# 先认这一家自己的变量：JUDGE_API_KEY 里可能留着另一家的 key，不能发错地方
API_KEY = (os.environ.get(_KEY_ENV.get(PROVIDER, ""), "").strip()
           or os.environ.get("JUDGE_API_KEY", "").strip())
MODEL = (os.environ.get("JUDGE_MODEL", "").strip()
         or ("claude-opus-5-6" if PROVIDER == "anthropic" else ""))
EFFORT = os.environ.get("JUDGE_EFFORT", "").strip().lower()
TIMEOUT = float(os.environ.get("JUDGE_TIMEOUT", "540"))
# 兼容端点的输出上限普遍低一些，超过就回 400，所以默认值保守。0 = 不传：Gemini 的文档没写它认哪个参数
MAX_TOKENS = int(os.environ.get("JUDGE_MAX_TOKENS")
                 or {"openai-compat": "16000", "gemini": "0", "deepseek": "0"}.get(PROVIDER, "32000"))


def check_config() -> None:
    if PROVIDER not in (*_KEY_ENV, "openai-compat"):
        raise SystemExit(f"不认识的 JUDGE_PROVIDER {PROVIDER!r}，"
                         "只能是 " + " / ".join((*_KEY_ENV, "openai-compat")))
    if not API_KEY:
        extra = f" 或 {_KEY_ENV[PROVIDER]}" if PROVIDER in _KEY_ENV else ""
        raise SystemExit(f"缺少 JUDGE_API_KEY{extra} 环境变量")
    if not MODEL:
        raise SystemExit(f"{PROVIDER} 要设模型名（JUDGE_MODEL）")
    if PROVIDER == "openai-compat" and not os.environ.get("JUDGE_BASE_URL", "").strip():
        raise SystemExit("openai-compat 模式需要 JUDGE_BASE_URL（如 https://api.example.com/v1）")


def _log_usage(model: str, tokens_in, tokens_out) -> None:
    """记账失败不许影响已经付过钱的回答。"""
    path = os.environ.get("JUDGE_USAGE_LOG", "").strip()
    if not path:
        return
    try:
        with open(path, "a", encoding="utf-8") as f:
            f.write(json.dumps({"at": time.strftime("%Y-%m-%dT%H:%M:%S"), "provider": PROVIDER,
                                "model": model, "input_tokens": tokens_in,
                                "output_tokens": tokens_out}) + "\n")
    except OSError as e:
        print(f"用量没记上：{e}", file=sys.stderr)


def call_anthropic(prompt: str) -> str:
    base = (os.environ.get("JUDGE_BASE_URL", "").strip() or "https://api.anthropic.com").rstrip("/")
    body = {"model": MODEL, "max_tokens": MAX_TOKENS,
            "messages": [{"role": "user", "content": prompt}]}
    if EFFORT:
        body["output_config"] = {"effort": EFFORT}
    resp = httpx.post(
        f"{base}/v1/messages",
        headers={"x-api-key": API_KEY, "anthropic-version": "2023-06-01"},
        json=body, timeout=TIMEOUT,
    )
    resp.raise_for_status()
    d = resp.json()
    u = d.get("usage") or {}
    _log_usage(d.get("model") or MODEL, u.get("input_tokens"), u.get("output_tokens"))
    if d.get("stop_reason") == "refusal":
        raise SystemExit("判断层请求被模型安全策略拒绝（stop_reason=refusal）")
    if d.get("stop_reason") == "max_tokens":
        raise SystemExit(f"模型的回答被截断（JUDGE_MAX_TOKENS={MAX_TOKENS} 不够）")
    return "".join(b.get("text", "") for b in d["content"] if b.get("type") == "text")


def call_openai(prompt: str) -> str:
    base = (os.environ.get("JUDGE_BASE_URL", "").strip() or _BASE[PROVIDER]).rstrip("/")
    # OpenAI 自己的新模型只认 max_completion_tokens；兼容端点大多只认老的 max_tokens
    limit = "max_completion_tokens" if PROVIDER == "openai" else "max_tokens"
    body = {"model": MODEL, "messages": [{"role": "user", "content": prompt}]}
    if MAX_TOKENS:
        body[limit] = MAX_TOKENS
    if EFFORT:
        body["reasoning_effort"] = EFFORT
    resp = httpx.post(
        f"{base}/chat/completions",
        headers={"Authorization": f"Bearer {API_KEY}"},
        json=body, timeout=TIMEOUT,
    )
    resp.raise_for_status()
    d = resp.json()
    u = d.get("usage") or {}
    _log_usage(d.get("model") or MODEL, u.get("prompt_tokens"), u.get("completion_tokens"))
    choice = d["choices"][0]
    if choice["message"].get("refusal"):
        raise SystemExit("判断层请求被模型拒绝")
    if choice.get("finish_reason") == "length":
        raise SystemExit(f"模型的回答被截断（JUDGE_MAX_TOKENS={MAX_TOKENS or '模型默认'} 不够）")
    if choice.get("finish_reason") in ("content_filter", "insufficient_system_resource", "aborted"):
        raise SystemExit(f"模型没有答完（{choice['finish_reason']}），过一会儿再试或换个模型")
    return choice["message"].get("content") or ""


def main() -> None:
    check_config()
    # 服务端按 UTF-8 写入；Windows 上 stdin 默认是本地代码页，直接 read() 会把中文读坏
    prompt = sys.stdin.buffer.read().decode("utf-8")
    call = call_anthropic if PROVIDER == "anthropic" else call_openai
    last_err = None
    for attempt in range(3):
        try:
            print(call(prompt))
            return
        except httpx.HTTPStatusError as e:
            # 429/5xx 退避重试，4xx 直接失败
            if e.response.status_code in (429,) or e.response.status_code >= 500:
                last_err = e
                time.sleep(2 ** attempt * 5)
                continue
            raise SystemExit(f"判断层 API 错误 {e.response.status_code}: {e.response.text[:300]}")
        except httpx.ReadTimeout:
            # 请求已经在计费，外层 VALUATION_CLAUDE_TIMEOUT 也快到了：重发只会多付一次钱
            raise SystemExit(f"模型 {TIMEOUT:.0f}s 没答完（JUDGE_TIMEOUT；"
                             "调大时 VALUATION_CLAUDE_TIMEOUT 也要跟着调）") from None
        except httpx.TransportError as e:
            last_err = e
            time.sleep(2 ** attempt * 5)
    raise SystemExit(f"判断层 API 重试 3 次仍失败: {last_err}")


if __name__ == "__main__":
    main()
