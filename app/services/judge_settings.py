# -*- coding: utf-8 -*-
"""估值判断层用哪个模型：首页「设置」弹窗读写的就是这里。

GET  /api/valuation/settings        当前选择 + 哪家已有 key（从不返回 key 本身）
PUT  /api/valuation/settings        保存选择；带 api_key 就写进 .env，clear_key 就删掉
POST /api/valuation/settings/test   用保存好的设置问模型一句，确认 key 和模型名是通的

选择存 .judge_settings.json，key 存 .env（都已 gitignore）。key 不进 os.environ：
claude CLI 看到 ANTHROPIC_API_KEY 会不声不响地从订阅改成按 API 计费。
启动时设了 VALUATION_JUDGMENT_CMD 的以它为准，页面上的选择不生效（locked）。

线上（valuation_online）服务器不存任何选择：来源、模型、key 都由请求带来（from_visitor），PUT 不能用。
"""
from __future__ import annotations

import asyncio
import contextvars
import json
import os
import re
import sys
from pathlib import Path
from urllib.parse import urlsplit

from fastapi import APIRouter, Request
from pydantic import BaseModel

from app.core import edgar
from app.services import valuation_online

ROOT = Path(__file__).resolve().parents[2]
ENV_FILE = ROOT / ".env"
SETTINGS_FILE = ROOT / ".judge_settings.json"
SCRIPT = ROOT / "valuation" / "judge_openai_compat.py"

KEY_ENV = {"anthropic": "ANTHROPIC_API_KEY", "openai": "OPENAI_API_KEY",
           "gemini": "GEMINI_API_KEY", "deepseek": "DEEPSEEK_API_KEY"}
# 下拉框里的建议项；模型名可以自己填，新模型出来不用改代码
MODELS = {"cli": ["opus", "sonnet", "fable"],
          "anthropic": ["claude-opus-5-6", "claude-sonnet-5-6", "claude-fable-5-2"],
          "openai": ["gpt-6.2-sol", "gpt-6-luna"],
          "gemini": ["gemini-4-neon", "gemini-4-carbon", "gemini-3.8-flash"],
          "deepseek": ["deepseek-flash", "deepseek-v4-pro"]}
_MODEL_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:\-]{0,79}")
_KEY_RE = re.compile(r"[A-Za-z0-9_.\-]{20,400}")      # Gemini 新的 key 里有点号
_LOCAL = {"127.0.0.1", "::1", "localhost"}
TEST_TIMEOUT = 90
# 本次估值任务开跑时的选择。只在那个任务自己的 asyncio 上下文里有值：跑到一半在页面上
# 换模型，影响的是下一次，不会让一份报告出自两个模型
_pinned: contextvars.ContextVar[dict | None] = contextvars.ContextVar("judge", default=None)

_testing = asyncio.Lock()
router = APIRouter()


def locked() -> bool:
    return bool(os.environ.get("VALUATION_JUDGMENT_CMD"))


def pin(choice: dict | None = None) -> None:
    _pinned.set(choice or load())


def from_visitor(provider: str, model: str, key: str) -> dict:
    """线上：把请求里带来的来源、模型、key 查一遍 -> {provider, model, api_key}。"""
    provider, model, key = provider.strip(), model.strip(), key.strip()
    if locked():
        return load()
    if not key:
        raise edgar.EdgarError(400, "先点「设置」填你自己的 API key")
    if provider not in KEY_ENV:
        raise edgar.EdgarError(400, "不认识的模型来源")
    if not _MODEL_RE.fullmatch(model):
        raise edgar.EdgarError(400, "模型名格式不对")
    if not _KEY_RE.fullmatch(key):
        raise edgar.EdgarError(400, "API key 格式不对：检查有没有多复制空格或漏掉一段")
    return {"provider": provider, "model": model, "api_key": key}


def _key(choice: dict) -> str:
    """线上只认使用者带来的那把，没有就是没有，不去看服务器自己的。"""
    return choice.get("api_key", "") if valuation_online.enabled() else api_key(choice["provider"])


def scrub(text: str) -> str:
    """报错里的 key 抹掉：有的服务会把 key 的一部分写进报错。"""
    key = (_pinned.get() or {}).get("api_key")
    return re.sub(r"\b(sk-|AIza|AQ\.)[\w*.\-]+", r"\1***", text.replace(key, "***") if key else text)


def load() -> dict:
    """-> {provider, model}。没存过、文件坏了都退回本机 Claude Code。"""
    if _pinned.get():
        return dict(_pinned.get())
    if valuation_online.enabled():      # 没人带来选择：给个默认模型，没有 key，跑不起来
        return {"provider": "anthropic", "model": MODELS["anthropic"][0]}
    try:
        d = json.loads(SETTINGS_FILE.read_text(encoding="utf-8"))
        if d["provider"] in MODELS and _MODEL_RE.fullmatch(d["model"]):
            return {"provider": d["provider"], "model": d["model"]}
    except (OSError, ValueError, KeyError, TypeError):
        pass
    model = os.environ.get("VALUATION_MODEL", "")
    return {"provider": "cli", "model": model if _MODEL_RE.fullmatch(model) else MODELS["cli"][0]}


def _env_line(name: str) -> re.Pattern:
    return re.compile(rf"^[ \t]*(?:export[ \t]+)?{name}[ \t]*=(.*)$", re.M)


def _read_env() -> str:
    try:
        return ENV_FILE.read_text(encoding="utf-8-sig")
    except FileNotFoundError:
        return ""
    except (OSError, UnicodeDecodeError) as e:
        # 不能当成空文件：接下来的保存会把里面别的内容全冲掉
        raise edgar.EdgarError(500, f".env 读不了（{type(e).__name__}）：检查它是不是被占用，"
                                    "编码是不是 UTF-8") from e


def api_key(provider: str) -> str:
    """.env 里的优先（页面刚改过的要立刻生效），没有再看启动时的环境变量。"""
    name = KEY_ENV[provider]
    found = _env_line(name).findall(_read_env())
    # 手写的 .env 常在行尾加注释：KEY=xxx  # 工作用
    value = re.sub(r"(?:^|\s)#.*$", "", found[-1]).strip().strip("'\"") if found else ""
    return value or os.environ.get(name, "").strip()


def _write(path: Path, text: str) -> None:
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(text, encoding="utf-8")
    try:
        os.chmod(tmp, 0o600)
    except OSError:
        pass
    os.replace(tmp, path)


def save_key(provider: str, key: str) -> None:
    """只动这一家的那一行，.env 里别的内容和注释原样保留。"""
    name, text = KEY_ENV[provider], _read_env()
    line, pat = f"{name}={key}", _env_line(name)
    if pat.search(text):
        text = pat.sub(lambda m: line, text)
    else:
        text = text + ("" if not text or text.endswith("\n") else "\n") + line + "\n"
    _write(ENV_FILE, text)


def label() -> str:
    """这次估值由谁定的假设，写进 config 留档。"""
    if locked():
        return "custom:" + (os.environ.get("JUDGE_MODEL") or "VALUATION_JUDGMENT_CMD")
    s = load()
    return f"{s['provider']}:{s['model']}"


def problem() -> str | None:
    s = load()
    if locked():
        return None
    if s["provider"] == "cli" or _key(s):
        return None
    return f"选了 {s['provider']} 的 {s['model']}，但还没填 {KEY_ENV[s['provider']]}：点「设置」填好再跑"


def api_command() -> tuple[list[str], dict] | None:
    """选了 API 时返回（命令, 环境变量）；用本机 Claude Code 时返回 None。

    只把选中那一家的 key 交给子进程；JUDGE_* 全部重设，残留的 JUDGE_BASE_URL
    会把 key 发到别的地址去。"""
    s = load()
    if s["provider"] == "cli":
        return None
    drop = {"JUDGE_API_KEY", "JUDGE_BASE_URL", *KEY_ENV.values()}
    env = {k: v for k, v in os.environ.items() if k not in drop}
    env.update(JUDGE_PROVIDER=s["provider"], JUDGE_MODEL=s["model"], PYTHONIOENCODING="utf-8")
    env[KEY_ENV[s["provider"]]] = _key(s)
    return [sys.executable, str(SCRIPT)], env


def _view() -> dict:
    if valuation_online.enabled():
        return {"online": True, "locked": locked(), "models": {p: MODELS[p] for p in KEY_ENV}}
    return {**load(), "locked": locked(), "label": label(), "problem": problem(),
            "models": MODELS, "has_key": {p: bool(api_key(p)) for p in KEY_ENV}}


def _same_origin(request: Request) -> bool:
    # 没有请求体的 POST 跨站也能直接发：带了 Origin 就必须是本页面自己
    origin = request.headers.get("origin")
    return not origin or urlsplit(origin).netloc == request.headers.get("host")


def may_use(request: Request) -> None:
    """看设置、开始估值：线上谁能进来由 Caddy 的登录管，这里只挡别的网站代发；本机照旧只许本机。"""
    if not valuation_online.enabled():
        return local_only(request)
    if not _same_origin(request):
        raise edgar.EdgarError(403, "只能从本站的页面上用")


def local_only(request: Request) -> None:
    """写 key、开始估值、打开登录窗口这几个接口只许本机页面用。Host 也要查：别的网站可以把
    自己的域名解析到 127.0.0.1（DNS rebinding），那时来源地址看着也是本机。"""
    if valuation_online.enabled():
        raise edgar.EdgarError(403, "线上不在服务器上存设置：来源、模型和 key 都留在你自己的浏览器里")
    client = request.client.host if request.client else ""
    host = urlsplit("//" + request.headers.get("host", "")).hostname or ""
    if client not in _LOCAL or host not in _LOCAL or not _same_origin(request):
        raise edgar.EdgarError(403, "这个功能只能在运行本服务的电脑上用（用 127.0.0.1 或 localhost 打开）")


class SettingsIn(BaseModel):
    provider: str
    model: str
    api_key: str = ""
    clear_key: bool = False


@router.get("/api/valuation/settings")
async def get_settings(request: Request):
    may_use(request)
    return _view()


@router.put("/api/valuation/settings")
async def put_settings(req: SettingsIn, request: Request):
    local_only(request)
    if locked():
        raise edgar.EdgarError(409, "启动时设了 VALUATION_JUDGMENT_CMD，页面上改不了模型")
    model, key = req.model.strip(), req.api_key.strip()
    if req.provider not in MODELS:
        raise edgar.EdgarError(400, "不认识的模型来源")
    if not _MODEL_RE.fullmatch(model):
        raise edgar.EdgarError(400, "模型名格式不对")
    if key and (req.provider not in KEY_ENV or not _KEY_RE.fullmatch(key)):
        raise edgar.EdgarError(400, "API key 格式不对：检查有没有多复制空格或漏掉一段")
    if req.provider in KEY_ENV and (key or req.clear_key):
        save_key(req.provider, key)
    _write(SETTINGS_FILE, json.dumps({"provider": req.provider, "model": model}))
    return _view()


@router.post("/api/valuation/settings/test")
async def test_settings(request: Request, req: SettingsIn | None = None):
    may_use(request)
    if valuation_online.enabled():
        if _testing.locked():       # 每次测试要起一个子进程，排着来
            raise edgar.EdgarError(409, "有人正在测试，过几秒再点")
        async with _testing:
            pin(from_visitor(req.provider, req.model, req.api_key) if req else None)
            return await _ask_ok()
    return await _ask_ok()


async def _ask_ok() -> dict:
    if locked():
        raise edgar.EdgarError(409, "启动时设了 VALUATION_JUDGMENT_CMD，页面上测不了")
    if problem():
        raise edgar.EdgarError(400, problem())
    api = api_command()
    if api is None:
        raise edgar.EdgarError(400, "本机 Claude Code 不用 key，直接生成报告就行")
    cmd, env = api
    proc = await asyncio.create_subprocess_exec(
        *cmd, env=env, stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)
    try:
        out, err = await asyncio.wait_for(proc.communicate(b"Reply with only: ok"), TEST_TIMEOUT)
    except asyncio.TimeoutError:
        proc.kill()
        raise edgar.EdgarError(504, f"{TEST_TIMEOUT} 秒没有回应") from None
    if proc.returncode != 0 or not out.strip():
        msg = err.decode("utf-8", "ignore").strip()[-300:] or "模型没有给出回答"
        raise edgar.EdgarError(502, scrub(msg))
    return {"ok": True, "label": label()}
