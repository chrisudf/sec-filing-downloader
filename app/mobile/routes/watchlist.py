# -*- coding: utf-8 -*-
"""手机接口 · 自选和提醒：名单、搜公司、价值区、个股卡片、动态页、通知偏好、价格提醒、推送设备登记。

路由前缀 /api/m 在 app/mobile/api.py 里统一加；接口一览见那个文件的说明和 docs/mobile-api.md。
"""
from __future__ import annotations

import asyncio
import time
from datetime import date
from typing import Annotated

from fastapi import APIRouter, Depends, Query
from fastapi import Path as PathParam
from pydantic import BaseModel, Field

from app.core import edgar
from app.core import symbol_dir
from app.core.common import validate_ticker
from app.mobile import alerts as mobile_alerts
from app.mobile import earnings as mobile_earnings
from app.mobile import history as mobile_history
from app.mobile import push as mobile_push
from app.mobile import store
from app.mobile.context import FEED_HISTORY_MAX_ITEMS, SEARCH_LIMIT_MAX, SEARCH_Q_MAX, TIER_ORDER, Ctx, Shared, card, company_name, ensure_names, feed_history, feed_items, resnapshot, scan_meta, search_companies
from app.mobile.deps import current_user
from app.mobile.view import valid_zone

router = APIRouter()


class WatchlistBody(BaseModel):
    tickers: list[str]


class ZoneBody(BaseModel):
    lo: float
    hi: float


class QuietBody(BaseModel):
    start: str
    end: str
    tz: str


class NotifyBody(BaseModel):
    state: bool | None = None
    filing: bool | None = None
    insider: bool | None = None
    calendar: bool | None = None
    zone_live: bool | None = None       # 盘中现价进入价值区 / 跌破下沿（默认关，见 mobile_alerts）
    brief: bool | None = None           # 财报速看
    # 不带这个字段 = 不动；带 null = 取消静音时段
    quiet: QuietBody | None = None


class DeviceBody(BaseModel):
    token: str
    platform: str
    fcm: str | None = None      # 安卓的 Firebase 设备号；新版 app 才报，有它就能直发

@router.get("/me/watchlist")
async def get_watchlist(user: dict = Depends(current_user)):
    await ensure_names()               # 一天最多联网一次；失败只是没有公司名
    return await asyncio.to_thread(lambda: _watchlist_computing(Ctx(user)))


def _watchlist_computing(ctx: Ctx) -> dict:
    ctx.compute_missing_pe()
    return ctx.watchlist()


@router.get("/company/search")
def company_search(q: str = Query(..., max_length=200), limit: int = Query(10, ge=1, le=SEARCH_LIMIT_MAX),
                   user: dict = Depends(current_user)):
    """加票时按公司名或代码找：不用先知道代码怎么写。只查内存里已有的 SEC 公司表和 Nasdaq 代码目录，
    不为这个去联网（打字时每停一下就查一次）—— 表是打开 Watchlist 页时顺手加载的，还没加载就回
    table_loaded=false 和空结果，app 退回「直接填代码」。
    （这条路由要写在 /company/{ticker} 前面，不然 search 会被当成一个代码。）"""
    q = q.strip()
    if not 1 <= len(q) <= SEARCH_Q_MAX:
        raise edgar.EdgarError(400, f"要找的词 1–{SEARCH_Q_MAX} 个字")
    loaded = bool(edgar._ticker_cache.get("map")) or symbol_dir.loaded()
    return {"results": search_companies(q, limit) if loaded else [], "table_loaded": loaded}


@router.get("/company/{ticker}")
async def company(ticker: str, user: dict = Depends(current_user)):
    """加票前查一下。ETF 不在 SEC 的公司代码表里，靠 Nasdaq 代码目录补；指数（^VIX）两边都没有，
    所以查不到不等于代码写错 —— 只告诉 app 查没查到，让不让加由用户定。"""
    ticker = validate_ticker(ticker)
    await ensure_names()
    name = company_name(ticker)
    return {"ticker": ticker, "name": name, "found": name is not None,
            "in_scan": ticker in Shared().results,
            "table_loaded": bool(edgar._ticker_cache.get("map")) or symbol_dir.loaded()}


@router.put("/me/watchlist")
def put_watchlist(body: WatchlistBody, user: dict = Depends(current_user)):
    try:
        store.set_watchlist(user["id"], [validate_ticker(t) for t in body.tickers])
    except ValueError as e:
        raise edgar.EdgarError(400, str(e)) from None
    return _watchlist_computing(Ctx(user))


@router.delete("/me/watchlist")
def reset_watchlist(user: dict = Depends(current_user)):
    store.clear_watchlist(user["id"])
    return _watchlist_computing(Ctx(user))


@router.put("/me/zones/{ticker}")
def put_zone(ticker: str, body: ZoneBody, user: dict = Depends(current_user)):
    ticker = validate_ticker(ticker)
    z = valid_zone((body.lo, body.hi))
    if z is None:
        raise edgar.EdgarError(400, "价值区要两个正数，下沿小于上沿")
    store.set_zone(user["id"], ticker, z[0], z[1], date.today().isoformat())
    ctx = Ctx(user)
    resnapshot(ctx, ticker)
    return card(ctx, ticker)


@router.delete("/me/zones/{ticker}")
def delete_zone(ticker: str, user: dict = Depends(current_user)):
    ticker = validate_ticker(ticker)
    store.delete_zone(user["id"], ticker)
    ctx = Ctx(user)
    resnapshot(ctx, ticker)
    return card(ctx, ticker)


@router.get("/ticker/{ticker}")
def ticker_card(ticker: str, user: dict = Depends(current_user)):
    ctx, ticker = Ctx(user), validate_ticker(ticker)
    if ticker in ctx.tickers:       # 只给自己名单里的票现算，随手点开的不算
        ctx.compute_missing_pe([ticker])
    return card(ctx, ticker)


@router.get("/feed")
def feed(days: int | None = Query(None, ge=1), user: dict = Depends(current_user)):
    """不带 days：只看最近一份扫描（一直以来的行为，回应里也没有新字段）。
    带 days（1–14，再大按 14 算）：最近这么多天各份扫描里的事，见 feed_history。"""
    ctx = Ctx(user)
    # 财报速看不跟着扫描走（文件一到 EDGAR 就有），所以不在 feed_items 里：推送轮询拿 feed_items
    # 和上一份扫描比，速看有自己的推送
    briefs = mobile_earnings.feed_items(ctx.tickers)
    if days is None:
        items = feed_items(ctx) + briefs
        items.sort(key=lambda i: TIER_ORDER.get(i["tier"], 3))
        items.sort(key=lambda i: i["date"] or "", reverse=True)
        return {"scan": scan_meta(ctx.scan), "items": items}
    days = min(days, mobile_history.MAX_DAYS)
    items, since = feed_history(ctx, days)
    cutoff = time.time() - days * 86400
    items += [i for i in briefs if i["ts"] >= cutoff]
    items.sort(key=lambda i: i["ts"], reverse=True)
    items.sort(key=lambda i: TIER_ORDER.get(i["tier"], 3))
    items.sort(key=lambda i: i["date"] or "", reverse=True)
    return {"scan": scan_meta(ctx.scan), "items": items[:FEED_HISTORY_MAX_ITEMS],
            "history_days": days, "history_from": since,
            "history_truncated": len(items) > FEED_HISTORY_MAX_ITEMS}


# --------------------------------------------------------------------------
# 推送：设备和类别开关（轮询和发送在 mobile_push.py）
# --------------------------------------------------------------------------

def _notify(user: dict) -> dict:
    return {"server_enabled": mobile_push.enabled(),
            # 盘中提醒（价格提醒、zone_live）服务器开没开：没开时 zone_live 这一项开了也不会推
            "alerts_enabled": mobile_alerts.enabled(),
            "devices": len(store.get_devices(user["id"])),
            "prefs": store.get_prefs(user["id"]),
            "quiet": store.get_quiet(user["id"])}


@router.get("/me/notify")
def get_notify(user: dict = Depends(current_user)):
    return _notify(user)


@router.put("/me/notify")
def put_notify(body: NotifyBody, user: dict = Depends(current_user)):
    if "quiet" in body.model_fields_set:
        q = body.quiet
        if q is not None:
            why = mobile_push.quiet_error(q.start, q.end, q.tz)
            if why:
                raise edgar.EdgarError(400, why)
        store.set_quiet(user["id"], q.model_dump() if q else None)
    store.set_prefs(user["id"], body.model_dump(exclude={"quiet"}))
    return _notify(user)


# ---- 价格提醒：现价涨到 / 跌到某个数推一条（检查和发送在 mobile_alerts.py）----

class AlertBody(BaseModel):
    ticker: str = Field(..., max_length=20)
    kind: str = Field(..., max_length=10)
    price: float


Aid = Annotated[int, PathParam(ge=1, le=store.MAX_ID)]


def _alerts(user: dict) -> dict:
    return {"alerts": store.list_alerts(user["id"]), "max": store.MAX_ALERTS,
            "server_enabled": mobile_alerts.enabled()}


@router.get("/me/alerts")
def get_alerts(user: dict = Depends(current_user)):
    return _alerts(user)


@router.post("/me/alerts")
def add_alert(body: AlertBody, user: dict = Depends(current_user)):
    """加一条。服务器没开盘中提醒（server_enabled=false）时照常能加，只是不会触发。"""
    ticker = validate_ticker(body.ticker)
    try:
        store.add_alert(user["id"], ticker, body.kind.strip().lower(), body.price)
    except store.AlertError as e:
        raise edgar.EdgarError(400, str(e), code=e.code) from None
    return _alerts(user)


@router.delete("/me/alerts/{aid}")
def delete_alert(aid: Aid, user: dict = Depends(current_user)):
    if not store.delete_alert(user["id"], aid):
        raise edgar.EdgarError(404, "没有这条提醒")
    return _alerts(user)


@router.post("/me/alerts/{aid}/rearm")
def rearm_alert(aid: Aid, user: dict = Depends(current_user)):
    """触发过的重新打开，接着等下一次。"""
    try:
        found = store.rearm_alert(user["id"], aid)
    except store.AlertError as e:
        raise edgar.EdgarError(400, str(e), code=e.code) from None
    if not found:
        raise edgar.EdgarError(404, "没有这条提醒")
    return _alerts(user)


@router.put("/me/devices")
def put_device(body: DeviceBody, user: dict = Depends(current_user)):
    token = body.token.strip()
    if not mobile_push.valid_token(token):
        raise edgar.EdgarError(400, "推送 token 格式不对")
    if body.platform not in ("ios", "android"):
        raise edgar.EdgarError(400, "platform 只能是 ios 或 android")
    fcm = (body.fcm or "").strip() or None
    if fcm is not None and (body.platform != "android" or not mobile_push.valid_fcm(fcm)):
        raise edgar.EdgarError(400, "Firebase 设备号格式不对")
    # 记下是哪个登录报上来的：这个登录被单独作废时，这条登记一起摘掉
    store.add_device(user["id"], token, body.platform, fcm, session=user["token"])
    return _notify(user)


@router.delete("/me/devices/{token}")
def delete_device(token: str, user: dict = Depends(current_user)):
    store.remove_device(token, uid=user["id"])
    return _notify(user)
