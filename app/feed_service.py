# -*- coding: utf-8 -*-
"""手机页（/pwa/）的后端：读 watchlist-scanner 的报告、记「动态」、发 Web Push。

GET  /api/feed/session          -> {auth_required, authed}
POST /api/feed/login            -> 口令换 cookie（只在配了 FEED_TOKEN 时需要）
GET  /api/feed/reports          -> 三种定时报告（尾盘/开盘/盘前）各自最近一份的摘要
GET  /api/feed/report/{mode}    -> 摘要 + 那份报告的 markdown 全文
GET  /api/feed/events           -> 最近的动态（新的在前）
GET  /api/push/config           -> {enabled, public_key, reason, topics}
POST /api/push/subscribe        -> 登记 / 更新一台设备的订阅和它要哪几类通知
POST /api/push/device           -> 这台设备在服务器上的订阅状态
POST /api/push/unsubscribe
POST /api/push/test             -> 给这台设备发一条测试通知

数据怎么来：扫描器在宿主机上按 cron 跑，报告目录只读挂进容器（见 deploy/docker-compose.yml）。
这里每分钟看一眼 reports/latest-{mode}.json 有没有换，换了就记一条动态并推送——扫描器
那边不用改、也不用知道有这个页面。

所有动态都走 publish() 一个入口（去重 → 落盘 → 按订阅的类别推送）。以后加别的来源
（比如财报速报）只要再调 publish()，页面和推送不用动。

状态放在 jobs/feed/（jobs 是持久卷）：events.jsonl 和 subscriptions.json。
"""
from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import os
import re
import sys
import time
from collections import deque
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import urlsplit

import httpx
from fastapi import APIRouter, Depends, Request, Response
from pydantic import BaseModel, Field

from . import edgar, webpush

ROOT = Path(__file__).resolve().parent.parent
# 和 valuation/pe_rank.py 找 watchlist.toml 同一个约定：仓库同级目录。
# 容器里 ROOT=/app，所以就是 compose 挂进来的 /watchlist-scanner
REPORTS_DIR = Path(os.environ.get("FEED_SCANNER_DIR", "").strip()
                   or ROOT.parent / "watchlist-scanner") / "reports"
FEED_DIR = ROOT / "jobs" / "feed"

MODES = ("close", "open", "premarket")
MODE_LABEL = {"close": "尾盘", "open": "开盘", "premarket": "盘前"}
# 页面上能勾的通知类别。新来源（财报速报等）在这里加一行，publish() 时带同名 topic
TOPICS = {"close": "尾盘扫描", "open": "开盘扫描", "premarket": "盘前扫描", "earnings": "财报速报",
          "risk": "持仓风险"}
DEFAULT_TOPICS = ("close", "earnings", "risk")

POLL_SECONDS = float(os.environ.get("FEED_POLL_SECONDS", "").strip() or 60)
FRESH_SECONDS = 6 * 3600     # 报告生成超过这么久才被看到（重启、补跑）：只记动态不推
MAX_EVENTS = 500
MAX_REPORT_BYTES = 2_000_000
PUSH_TTL = 12 * 3600         # 手机离线时推送服务替我们留多久
# 只往真的推送服务发：订阅地址是客户端报上来的，不设白名单就等于让人指挥服务器去 POST 任意 URL
PUSH_HOSTS = ("push.apple.com", "fcm.googleapis.com", "push.services.mozilla.com",
              "notify.windows.com")

TOKEN = os.environ.get("FEED_TOKEN", "").strip()
COOKIE = "feed_session"
COOKIE_MAX_AGE = 400 * 86400   # 浏览器允许的上限就是 400 天
LOGIN_WINDOW, LOGIN_MAX_FAILS = 300, 5

_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}")
_seen_mtime: dict[str, int] = {}
_known_ids: set[str] | None = None
_login_fails: deque[float] = deque()
_push_log: deque[dict] = deque(maxlen=20)


def _log(msg: str) -> None:
    print(f"[feed] {msg}", file=sys.stderr, flush=True)


# ---------------------------------------------------------------- 登录（可选）

def _session_value(token: str) -> str:
    return hmac.new(token.encode(), b"feed-session-v1", hashlib.sha256).hexdigest()


def authed(request: Request) -> bool:
    """没配 FEED_TOKEN = 不设应用层登录，访问控制全靠前面的 Caddy basic auth。"""
    if not TOKEN:
        return True
    return hmac.compare_digest(request.cookies.get(COOKIE, ""), _session_value(TOKEN))


async def require_auth(request: Request) -> None:
    if not authed(request):
        raise edgar.EdgarError(401, "需要先登录")


async def require_app_header(request: Request) -> None:
    """写操作要带自定义请求头：别的网站的表单发不出自定义头（会先被 CORS 预检拦下），
    这样就没法借你浏览器里已登录的身份替你订阅一个它自己的推送地址。"""
    if request.headers.get("x-requested-with") != "pwa":
        raise edgar.EdgarError(400, "缺少 X-Requested-With 请求头")


router = APIRouter()
_read = [Depends(require_auth)]
_write = [Depends(require_auth), Depends(require_app_header)]


class LoginRequest(BaseModel):
    token: str = Field(max_length=500)


@router.get("/api/feed/session")
async def session(request: Request):
    return {"auth_required": bool(TOKEN), "authed": authed(request)}


@router.post("/api/feed/login", dependencies=[Depends(require_app_header)])
async def login(req: LoginRequest, request: Request, response: Response):
    if not TOKEN:
        return {"ok": True}
    now = time.time()
    while _login_fails and now - _login_fails[0] > LOGIN_WINDOW:
        _login_fails.popleft()
    if len(_login_fails) >= LOGIN_MAX_FAILS:
        raise edgar.EdgarError(429, "试错次数太多，过几分钟再试")
    if not hmac.compare_digest(req.token.strip().encode(), TOKEN.encode()):
        _login_fails.append(now)
        raise edgar.EdgarError(401, "口令不对")
    response.set_cookie(
        COOKIE, _session_value(TOKEN), max_age=COOKIE_MAX_AGE, httponly=True,
        samesite="lax", path="/",
        # 本机调试走 http://localhost，带 Secure 的 cookie 存不下来
        secure=request.url.hostname not in ("localhost", "127.0.0.1"))
    return {"ok": True}


# ---------------------------------------------------------------- 读扫描器的报告

def read_latest(mode: str) -> dict | None:
    """latest-{mode}.json 的内容；不存在、写到一半、不是预期的形状都返回 None。"""
    try:
        raw = json.loads((REPORTS_DIR / f"latest-{mode}.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(raw, dict):
        return None
    gen = raw.get("generated_et")
    if not isinstance(gen, str) or not _DATE_RE.match(gen):
        return None
    try:
        datetime.fromisoformat(gen)
    except ValueError:
        return None
    return raw


def report_meta(mode: str, raw: dict) -> dict:
    regime = raw.get("regime") if isinstance(raw.get("regime"), dict) else {}
    summary = raw.get("subject_summary")
    results = raw.get("results")
    return {
        "mode": mode,
        "label": MODE_LABEL[mode],
        "generated_et": raw["generated_et"],
        "date": raw["generated_et"][:10],
        "stage": regime.get("stage") if isinstance(regime.get("stage"), str) else None,
        # 这两个键来自扫描器的「邮件主题摘要」改动；旧版报告没有，页面和推送都要能没有它
        "summary": summary if isinstance(summary, str) and summary else None,
        "quiet": raw.get("quiet") is True,
        "tickers": len(results) if isinstance(results, list) else None,
    }


def _generated_ts(meta: dict) -> float:
    dt = datetime.fromisoformat(meta["generated_et"])
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.timestamp()


@router.get("/api/feed/reports", dependencies=_read)
async def reports():
    out = []
    for mode in MODES:
        raw = read_latest(mode)
        if raw is not None:
            out.append(report_meta(mode, raw))
    out.sort(key=_generated_ts, reverse=True)
    return {"reports": out, "scanner_dir_found": REPORTS_DIR.is_dir(),
            "now": datetime.now(timezone.utc).isoformat()}


@router.get("/api/feed/report/{mode}", dependencies=_read)
async def report(mode: str):
    if mode not in MODES:
        raise edgar.EdgarError(404, "没有这种报告")
    raw = read_latest(mode)
    if raw is None:
        raise edgar.EdgarError(404, f"还没有{MODE_LABEL[mode]}报告")
    meta = report_meta(mode, raw)
    md = None
    path = REPORTS_DIR / f"{meta['date']}-{mode}.md"   # date 已过 _DATE_RE，拼不出目录穿越
    try:
        if path.stat().st_size <= MAX_REPORT_BYTES:
            md = path.read_text(encoding="utf-8")
    except OSError:
        pass
    return {**meta, "md": md}


# ---------------------------------------------------------------- 动态

def _events_file() -> Path:
    return FEED_DIR / "events.jsonl"


def load_events() -> list[dict]:
    try:
        lines = _events_file().read_text(encoding="utf-8").splitlines()
    except OSError:
        return []
    out = []
    for line in lines:
        try:
            ev = json.loads(line)
        except ValueError:
            continue    # 进程在写一行的中途被杀：丢这一行，不丢整个文件
        if isinstance(ev, dict) and isinstance(ev.get("id"), str):
            out.append(ev)
    return out


def _atomic_write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.tmp")
    tmp.write_text(text, encoding="utf-8")
    os.replace(tmp, path)


def _record(event: dict) -> bool:
    """去重后落盘。整段没有 await，单进程单事件循环下不会和别的协程交错。"""
    global _known_ids
    if _known_ids is None:
        _known_ids = {ev["id"] for ev in load_events()}
    if event["id"] in _known_ids:
        return False
    _known_ids.add(event["id"])
    f = _events_file()
    f.parent.mkdir(parents=True, exist_ok=True)
    with f.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(event, ensure_ascii=False) + "\n")
    if len(_known_ids) > MAX_EVENTS * 2:
        kept = load_events()[-MAX_EVENTS:]
        _atomic_write(f, "".join(json.dumps(ev, ensure_ascii=False) + "\n" for ev in kept))
        _known_ids = {ev["id"] for ev in kept}
    return True


async def publish(event: dict, *, push: bool = True) -> dict | None:
    """所有动态的唯一入口：按 id 去重 → 落盘 → 推给订了这个 topic 的设备。

    event 必须有 id / topic / title；body、url、tag、quiet 可选。重复的 id 返回 None。
    """
    event = {"ts": datetime.now(timezone.utc).isoformat(), "body": "", "url": "/pwa/",
             "quiet": False, **event}
    if not _record(event):
        return None
    if push:
        await push_event(event)
    return event


@router.get("/api/feed/events", dependencies=_read)
async def events(limit: int = 50):
    limit = max(1, min(limit, 200))
    return {"events": load_events()[-limit:][::-1]}


# ---------------------------------------------------------------- 轮询扫描器报告

def scan_event(meta: dict) -> dict:
    mode = meta["mode"]
    return {
        "id": f"scan:{mode}:{meta['generated_et']}",
        "topic": mode,
        "kind": "scan",
        "title": f"{meta['label']} · {meta['stage']}" if meta["stage"] else f"{meta['label']}报告",
        "body": meta["summary"] or "报告已出",
        "url": f"/pwa/#{mode}",
        "tag": f"scan-{mode}",
        "quiet": meta["quiet"],
        "generated_et": meta["generated_et"],
    }


async def scan_once(now: float | None = None) -> list[dict]:
    """看一眼三份 latest-*.json，换了的各记一条动态。返回这一轮新记下的。"""
    now = time.time() if now is None else now
    new = []
    for mode in MODES:
        try:
            mtime = (REPORTS_DIR / f"latest-{mode}.json").stat().st_mtime_ns
        except OSError:
            continue
        if _seen_mtime.get(mode) == mtime:
            continue
        raw = read_latest(mode)
        if raw is None:
            continue    # 扫描器正写到一半：不记 mtime，下一轮再读
        _seen_mtime[mode] = mtime
        meta = report_meta(mode, raw)
        fresh = now - _generated_ts(meta) < FRESH_SECONDS
        # quiet 的不推：iOS 要求每条推送都弹通知，没有新东西就别打扰；动态里照记
        ev = await publish(scan_event(meta), push=fresh and not meta["quiet"])
        if ev is not None:
            new.append(ev)
    return new


async def _watch() -> None:
    while True:
        try:
            await scan_once()
        except Exception as e:  # noqa: BLE001 —— 轮询不能因为一次意外就停掉
            _log(f"轮询出错 {type(e).__name__}: {e}")
        await asyncio.sleep(POLL_SECONDS)


def start_watcher() -> asyncio.Task | None:
    if os.environ.get("FEED_WATCH", "").strip().lower() in ("0", "false", "no"):
        return None
    return asyncio.get_running_loop().create_task(_watch())


async def stop_watcher(task: asyncio.Task | None) -> None:
    if task is None:
        return
    task.cancel()
    try:
        await task
    except asyncio.CancelledError:
        pass


# ---------------------------------------------------------------- Web Push

def vapid() -> tuple[object | None, str | None, str | None]:
    """(私钥, sub, 不可用的原因)。两个环境变量都配对了才算开启。"""
    private = os.environ.get("PUSH_VAPID_PRIVATE_KEY", "").strip()
    sub = os.environ.get("PUSH_VAPID_SUB", "").strip()
    if not private or not sub:
        return None, None, "服务器没配 PUSH_VAPID_PRIVATE_KEY / PUSH_VAPID_SUB"
    if not re.match(r"^(mailto:[^\s@]+@[^\s@]+|https://\S+)$", sub):
        return None, None, "PUSH_VAPID_SUB 要写成 mailto:地址 或 https:// 网址（不能有空格）"
    try:
        return webpush.load_private_key(private), sub, None
    except Exception as e:  # noqa: BLE001 —— 密钥格式五花八门，原因原样给到页面
        return None, None, f"PUSH_VAPID_PRIVATE_KEY 读不出来: {e}"


def _subs_file() -> Path:
    return FEED_DIR / "subscriptions.json"


def load_subs() -> list[dict]:
    try:
        data = json.loads(_subs_file().read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []
    return [s for s in data if isinstance(s, dict) and s.get("endpoint")] \
        if isinstance(data, list) else []


def save_subs(subs: list[dict]) -> None:
    _atomic_write(_subs_file(), json.dumps(subs, ensure_ascii=False, indent=1))


def check_endpoint(endpoint: str) -> str:
    parts = urlsplit(endpoint)
    host = (parts.hostname or "").lower()
    if parts.scheme != "https" or not any(
            host == h or host.endswith("." + h) for h in PUSH_HOSTS):
        raise edgar.EdgarError(400, "不认识的推送服务地址")
    return endpoint


class PushKeys(BaseModel):
    p256dh: str = Field(max_length=200)
    auth: str = Field(max_length=100)


class PushSubscription(BaseModel):
    endpoint: str = Field(max_length=2000)
    keys: PushKeys


class SubscribeRequest(BaseModel):
    subscription: PushSubscription
    topics: list[str] = Field(default_factory=lambda: list(DEFAULT_TOPICS), max_length=20)
    label: str = Field(default="", max_length=80)


class EndpointRequest(BaseModel):
    endpoint: str = Field(max_length=2000)


def _trim(text: str, n: int) -> str:
    return text if len(text) <= n else text[: n - 1] + "…"


def _client() -> httpx.AsyncClient:
    return httpx.AsyncClient(timeout=10)


async def _send(client: httpx.AsyncClient, sub: dict, payload: dict) -> tuple[int | None, str]:
    """发一条。返回 (HTTP 状态码或 None, 出错说明)。"""
    key, vsub, reason = vapid()
    if key is None:
        return None, reason or ""
    try:
        body = webpush.encrypt(
            json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode(),
            webpush.b64u_dec(sub["keys"]["p256dh"]), webpush.b64u_dec(sub["keys"]["auth"]))
        r = await client.post(check_endpoint(sub["endpoint"]), content=body, headers={
            "Authorization": webpush.vapid_authorization(sub["endpoint"], key, vsub),
            "Content-Encoding": "aes128gcm",
            "Content-Type": "application/octet-stream",
            "TTL": str(PUSH_TTL),
            "Urgency": "normal",
        })
    except edgar.EdgarError as e:
        return None, e.msg
    except Exception as e:  # noqa: BLE001 —— 一台设备发不出去不能连累其他设备
        return None, f"{type(e).__name__}: {e}"
    return r.status_code, "" if r.status_code < 300 else _trim(r.text.strip(), 200)


def _payload(event: dict) -> dict:
    return {"title": _trim(event["title"], 80), "body": _trim(event.get("body") or "", 600),
            "url": event.get("url") or "/pwa/", "tag": event.get("tag") or event["id"][:60]}


async def push_event(event: dict) -> dict:
    """推给订了 event['topic'] 的设备。推送服务说订阅已失效（404/410）的顺手删掉。"""
    subs = load_subs()
    targets = [s for s in subs if event.get("topic") in (s.get("topics") or [])]
    result = {"id": event["id"], "at": datetime.now(timezone.utc).isoformat(),
              "sent": 0, "failed": 0, "removed": 0, "errors": []}
    if targets:
        gone = set()
        async with _client() as client:
            for sub in targets:
                status, err = await _send(client, sub, _payload(event))
                if status is not None and status < 300:
                    result["sent"] += 1
                    sub.update(last_ok=result["at"], last_error=None)
                    continue
                result["failed"] += 1
                msg = f"{status or '发送失败'} {err}".strip()
                result["errors"].append(msg)
                sub["last_error"] = msg
                if status in (404, 410):
                    gone.add(sub["endpoint"])
        result["removed"] = len(gone)
        save_subs([s for s in subs if s["endpoint"] not in gone])
        _log(f"推送 {event['id']}: 成功 {result['sent']} 失败 {result['failed']}"
             + (f" {result['errors']}" if result["errors"] else ""))
    _push_log.append(result)
    return result


@router.get("/api/push/config", dependencies=_read)
async def push_config():
    key, _sub, reason = vapid()
    return {"enabled": key is not None,
            "public_key": webpush.public_key_b64(key) if key is not None else None,
            "reason": reason,
            "topics": [{"id": k, "label": v, "default": k in DEFAULT_TOPICS}
                       for k, v in TOPICS.items()],
            "devices": len(load_subs()),
            "recent": list(_push_log)[-5:]}


@router.post("/api/push/subscribe", dependencies=_write)
async def subscribe(req: SubscribeRequest):
    endpoint = check_endpoint(req.subscription.endpoint)
    try:
        webpush.check_subscription_keys(webpush.b64u_dec(req.subscription.keys.p256dh),
                                        webpush.b64u_dec(req.subscription.keys.auth))
        ok = True
    except ValueError:
        ok = False
    if not ok:
        raise edgar.EdgarError(400, "订阅里的密钥格式不对")
    topics = [t for t in dict.fromkeys(req.topics) if t in TOPICS]
    subs = load_subs()
    old = next((s for s in subs if s["endpoint"] == endpoint), {})
    sub = {**old, "endpoint": endpoint, "keys": req.subscription.keys.model_dump(),
           "topics": topics, "label": req.label.strip(),
           "created": old.get("created") or datetime.now(timezone.utc).isoformat()}
    save_subs([s for s in subs if s["endpoint"] != endpoint] + [sub])
    return {"ok": True, "topics": topics}


@router.post("/api/push/device", dependencies=_write)
async def device(req: EndpointRequest):
    """这台设备在服务器上的订阅状态。用 POST：订阅地址本身是凭据，不该出现在 URL 和日志里。"""
    sub = next((s for s in load_subs() if s["endpoint"] == req.endpoint), None)
    if sub is None:
        return {"subscribed": False, "topics": []}
    return {"subscribed": True, "topics": sub.get("topics") or [],
            "last_ok": sub.get("last_ok"), "last_error": sub.get("last_error")}


@router.post("/api/push/unsubscribe", dependencies=_write)
async def unsubscribe(req: EndpointRequest):
    subs = load_subs()
    kept = [s for s in subs if s["endpoint"] != req.endpoint]
    if len(kept) != len(subs):
        save_subs(kept)
    return {"ok": True, "removed": len(subs) - len(kept)}


@router.post("/api/push/test", dependencies=_write)
async def push_test(req: EndpointRequest):
    sub = next((s for s in load_subs() if s["endpoint"] == req.endpoint), None)
    if sub is None:
        raise edgar.EdgarError(404, "这台设备还没订阅")
    async with _client() as client:
        status, err = await _send(client, sub, {
            "title": "测试通知", "body": "收到这条说明推送通了。", "url": "/pwa/", "tag": "test"})
    if status in (404, 410):
        save_subs([s for s in load_subs() if s["endpoint"] != req.endpoint])
        raise edgar.EdgarError(410, "这台设备的订阅已失效，关掉通知再重新开一次")
    if status is None or status >= 300:
        raise edgar.EdgarError(502, f"推送服务没收下：{status or ''} {err}".strip())
    return {"ok": True, "status": status}
