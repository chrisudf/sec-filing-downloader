# -*- coding: utf-8 -*-
"""持仓风险提醒：读持仓面板（ibkr-portfolio）算好的风险结论，有新出现的就推送。

GET /api/feed/portfolio   -> 最近一次读到的结论 + 哪些条目是新出现的 + 读取状态

这里不算任何规则。红线、阈值、哪张 put 到了止损线，全是面板那边
`GET /api/risk/alerts` 的答案（它是面板 risk.js 的服务器端移植）。这个文件只做一件面板做不了的事：
记住上一次的答案，比出「今天新出现了什么」。

为什么要比：面板上常年有十几条红线挂着，每天把它们全推一遍等于没推。面板给每条结论一个 key
（put:red:SOXL:18DEC26:80、breaker:2 ……），key 只含规则和仓位、不含每天在变的数字。
前后两次的 key 一比：

  新出现的   -> 推送，正文写的就是这几条
  一直挂着的 -> 只报个数
  第一次读到 -> 全部当作「一直挂着」，不推（否则一部署就把十几条全弹出来）

put 从预警升到止损、断路器从一级升到二级，面板会给新的 key，在这里就是「新出现」。

PORTFOLIO_ALERTS_URL 没配时整个功能关闭。配法见 README「持仓风险提醒」：两个容器在同一个
docker 网络里，直接访问面板容器，不经过 Caddy。
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import os
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

import httpx
from fastapi import APIRouter

from . import feed_service

POLL_SECONDS = float(os.environ.get("PORTFOLIO_POLL_SECONDS", "").strip() or 300)
MAX_ACCOUNTS, MAX_ITEMS, MAX_TEXT = 20, 200, 300
MAX_NEW_IN_BODY = 3

_status: dict = {"error": None, "checked_at": None}


def _log(msg: str) -> None:
    print(f"[portfolio] {msg}", file=sys.stderr, flush=True)


def source_url() -> str:
    return os.environ.get("PORTFOLIO_ALERTS_URL", "").strip()


def _state_file() -> Path:
    return feed_service.FEED_DIR / "portfolio.json"


def load_state() -> dict | None:
    try:
        data = json.loads(_state_file().read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) and isinstance(data.get("accounts"), list) else None


# ---------------------------------------------------------------- 读面板的答案

class SourceError(Exception):
    pass


def clean_payload(raw: object) -> dict:
    """面板的回答 -> 只留我们用的字段，并且限长。形状不对就抛 SourceError。

    「读不出来」和「没有任何超线」必须分得开：把一个坏回答当成空清单，等于告诉你一切正常。
    """
    if not isinstance(raw, dict) or not isinstance(raw.get("accounts"), list):
        raise SourceError("面板的回答不是预期的形状")
    accounts = []
    for a in raw["accounts"][:MAX_ACCOUNTS]:
        if not isinstance(a, dict) or not isinstance(a.get("id"), str) \
                or not isinstance(a.get("items"), list):
            raise SourceError("面板的回答里有一个账户读不懂")
        items = []
        for it in a["items"][:MAX_ITEMS]:
            if not isinstance(it, dict) or not isinstance(it.get("key"), str) or not it["key"]:
                raise SourceError("面板的回答里有一条结论没有 key")
            items.append({"key": it["key"][:120],
                          "tone": "red" if it.get("tone") == "red" else "amber",
                          "text": str(it.get("text") or "")[:MAX_TEXT]})
        accounts.append({
            "id": a["id"][:40], "label": str(a.get("label") or "")[:40],
            "kind": a.get("kind") if a.get("kind") in ("pm", "margin", "cash") else None,
            "as_of": str(a.get("as_of") or "")[:10],
            "level": a.get("level") if a.get("level") in ("red", "amber", "ok") else "ok",
            "brief": str(a.get("brief") or "")[:MAX_TEXT], "items": items})
    notes = [str(n)[:MAX_TEXT] for n in raw.get("notes") or [] if isinstance(n, str)][:10]
    return {"as_of": str(raw.get("as_of") or "")[:10], "accounts": accounts, "notes": notes,
            "empty": bool(raw.get("empty"))}


def _client() -> httpx.AsyncClient:
    return httpx.AsyncClient(timeout=15)


async def fetch(url: str) -> dict:
    try:
        async with _client() as client:
            resp = await client.get(url)
    except Exception as e:  # noqa: BLE001 —— 连不上、超时、DNS，都是「这次没读到」
        raise SourceError(f"连不上持仓面板：{type(e).__name__}") from e
    if resp.status_code != 200:
        raise SourceError(f"持仓面板回了 {resp.status_code}")
    try:
        return clean_payload(resp.json())
    except ValueError as e:
        raise SourceError("持仓面板的回答不是 JSON") from e


# ---------------------------------------------------------------- 比出新出现的

def all_keys(payload: dict) -> set[str]:
    """跨账户唯一的 key：同一张合约可以在两个账户里各有一张。"""
    return {f"{a['id']}|{it['key']}" for a in payload["accounts"] for it in a["items"]}


def diff(prev: dict | None, payload: dict) -> dict:
    """和上一次比。prev 为 None（第一次读到）时没有「新出现」：全部算一直挂着的。"""
    now = all_keys(payload)
    before = set(prev["keys"]) if prev else now
    return {"new": sorted(now - before), "gone": sorted(before - now), "first": prev is None}


def _who(acct: dict, many: bool) -> str:
    """多个账户时条目前面要标是哪个：同一条线两个账户都可能超。"""
    return f"{acct['label'] or acct['id']}：" if many else ""


def event_for(payload: dict, d: dict) -> dict:
    """写成一条动态。正文先列新出现的（最多 3 条），再报一直挂着的个数。"""
    many = len(payload["accounts"]) > 1
    new = set(d["new"])
    fresh, red, amber = [], 0, 0
    for a in payload["accounts"]:
        for it in a["items"]:
            if f"{a['id']}|{it['key']}" in new:
                fresh.append(_who(a, many) + it["text"])
            elif it["tone"] == "red":
                red += 1
            else:
                amber += 1
    standing = " · ".join(p for p in (f"红×{red}" if red else "", f"黄×{amber}" if amber else "")
                          if p)
    if fresh:
        head = "新: " + "；".join(fresh[:MAX_NEW_IN_BODY])
        if len(fresh) > MAX_NEW_IN_BODY:
            head += f" 等 {len(fresh)} 条"
    elif d["gone"]:
        head = f"无新增，解除 {len(d['gone'])} 条"
    elif d["first"]:
        head = "第一次读到"
    else:
        head = "无新增"
    if standing:
        body = f"{head} | 延续 {standing}"
    elif fresh or d["gone"]:
        body = head
    else:
        body = "线内"
    digest = hashlib.sha1("\n".join(sorted(all_keys(payload))).encode()).hexdigest()[:10]
    when = payload["as_of"][5:].replace("-", "/") if payload["as_of"] else ""
    return {
        "id": f"risk:{payload['as_of']}:{digest}", "topic": "risk", "kind": "risk",
        "title": f"持仓风险 · 截至 {when} 收盘" if when else "持仓风险",
        "body": body, "url": "/pwa/#portfolio", "tag": "risk",
        "quiet": not fresh,
    }


async def poll_once() -> dict | None:
    """读一次面板。答案和上次不一样（换了报表日、或者超线的条目变了）就记一条动态；
    有新出现的条目才推送。返回这次记下的动态，没变或没读到返回 None。"""
    url = source_url()
    if not url:
        return None
    _status["checked_at"] = datetime.now(timezone.utc).isoformat()
    try:
        payload = await fetch(url)
    except SourceError as e:
        # 读不到不动上一次的答案：页面继续显示旧的，并写明现在读不到
        if _status["error"] != str(e):
            _log(str(e))
        _status["error"] = str(e)
        return None
    _status["error"] = None
    prev = load_state()
    keys = sorted(all_keys(payload))
    if prev and prev.get("keys") == keys and prev.get("as_of") == payload["as_of"]:
        return None
    d = diff(prev, payload)
    feed_service._atomic_write(_state_file(), json.dumps({
        **payload, "keys": keys, "new": d["new"], "gone": d["gone"],
        "changed_at": _status["checked_at"]}, ensure_ascii=False, indent=1))
    if not payload["accounts"]:
        return None      # 面板里还没有账户：记下来，但没有什么可说的
    event = event_for(payload, d)
    return await feed_service.publish(event, push=not event["quiet"])


# ---------------------------------------------------------------- 后台循环

async def _watch() -> None:
    while True:
        try:
            await poll_once()
        except Exception as e:  # noqa: BLE001 —— 轮询不能因为一次意外就停掉
            _log(f"轮询出错 {type(e).__name__}: {e}")
        await asyncio.sleep(POLL_SECONDS)


def start_watcher() -> asyncio.Task | None:
    if not source_url():
        return None
    return asyncio.get_running_loop().create_task(_watch())


async def stop_watcher(task: asyncio.Task | None) -> None:
    await feed_service.stop_watcher(task)


# ---------------------------------------------------------------- 接口

router = APIRouter()


@router.get("/api/feed/portfolio", dependencies=feed_service._read)
async def portfolio():
    state = load_state()
    age = None
    if state and state.get("changed_at"):
        try:
            age = time.time() - datetime.fromisoformat(state["changed_at"]).timestamp()
        except ValueError:
            pass
    return {"configured": bool(source_url()), "error": _status["error"],
            "checked_at": _status["checked_at"], "changed_age_seconds": age,
            "state": state and {k: state.get(k) for k in
                                ("as_of", "accounts", "notes", "new", "gone", "changed_at")}}
