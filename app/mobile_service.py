# -*- coding: utf-8 -*-
"""手机 app 的接口：每屏一个请求，全部按登录用户取数。

    GET    /api/m/me                    我是谁 + 最近一份扫描的时间
    GET    /api/m/me/watchlist          Watchlist 页（名单 + 每只票一行 + 市场状态）
    PUT    /api/m/me/watchlist          整份替换名单 {"tickers": [...]}
    DELETE /api/m/me/watchlist          回到默认名单
    PUT    /api/m/me/zones/{ticker}     填自己的价值区 {"lo": .., "hi": ..}
    DELETE /api/m/me/zones/{ticker}     清掉自己填的，回到默认区间
    GET    /api/m/ticker/{ticker}       个股卡片
    GET    /api/m/feed                  动态页（最近一份开盘 / 尾盘扫描里和我名单有关的事）
    GET    /api/m/me/notify             推送：服务器开没开、我登记了几台设备、各类别的开关
    PUT    /api/m/me/notify             改类别开关 {"state": bool, "filing": .., "insider": .., "calendar": ..}
                                        和静音时段 {"quiet": {"start": "22:00", "end": "07:30", "tz": ".."} | null}
    PUT    /api/m/me/devices            登记这台设备 {"token": "ExponentPushToken[..]", "platform": "ios"}
    DELETE /api/m/me/devices/{token}    注销这台设备（退出登录时调）
    GET    /api/m/financials/{ticker}   财务图表：营收 / 利润 / 利润率 / EPS / 现金流 / 现金与债务
    GET    /api/m/segments/{ticker}     分部营收（首次要逐份解析申报，约 10-60 秒）

登录：请求头 Authorization: Bearer <token>，token 用 `python -m app.mobile_store` 发。
站点前面的 Caddy basic_auth 要对 /api/m/* 放行（一个请求只能带一个 Authorization）。

前面这些只读 scanner 和 PE 批量表已经落盘的文件，不联网；只有最后两个财务接口会去 SEC 取数
（和网页端 /api/financials、/api/segments 共用同一份缓存和同一套口径，这里只是裁掉手机用不到的
字段、加上登录）。字段按白名单取：scanner 结果里的
notes / csp / leap / spread / ladder / rr25 / optflow 都不往外给 —— 手机端不出期权票，
也不显示持仓。

价值区：用户自己填的 > 默认（watchlist.toml 里的区间）> 没有。MOBILE_PUBLIC_DEFAULT_ZONES=0
时非 owner 用户看不到默认区间，只剩自己填的。状态标签按生效的价值区重贴，见 mobile_view。
"""
from __future__ import annotations

import os
import tomllib
from datetime import date, timedelta
from pathlib import Path

from fastapi import APIRouter, Depends, Header, Query
from pydantic import BaseModel

from . import edgar, financials_service, mobile_store as store, pe_rank_service
from . import segments_service
from . import ticker_card_service as tc
from .common import FREQ_PATTERN, YEARS_MAX, YEARS_MIN, validate_ticker
from .mobile_view import (NEAR_PCT_DEFAULT, RIGHT_SIDE, ZONE_STATES, base_state,
                          effective_zone, user_state, valid_zone, zone_pos)

router = APIRouter(prefix="/api/m")

STAGE_LABEL = {"NORMAL": "正常结构", "STAGE1": "倒挂", "STAGE1_DEEP": "倒挂 >1.1",
               "STAGE2_WINDOW": "倒挂解除窗口"}
SOON_DAYS = 7           # 财报 / 除息在这么多天内才进动态
TIER_ORDER = {"urgent": 0, "important": 1, "headline": 2}


# --------------------------------------------------------------------------
# 登录
# --------------------------------------------------------------------------

def current_user(authorization: str | None = Header(default=None)) -> dict:
    scheme, _, token = (authorization or "").partition(" ")
    user = store.user_for_token(token.strip()) if scheme.lower() == "bearer" else None
    if user is None:
        raise edgar.EdgarError(401, "未登录或 token 无效")
    return user


def _defaults_allowed(user: dict) -> bool:
    public = os.environ.get("MOBILE_PUBLIC_DEFAULT_ZONES", "1").strip().lower() not in (
        "0", "false", "no")
    return user["is_owner"] or public


# --------------------------------------------------------------------------
# 读文件：scanner 配置、最近一份扫描、PE 批量表
# --------------------------------------------------------------------------

def _config(scanner_dir: Path) -> dict:
    """watchlist.toml -> 默认名单（文件里的顺序）、每只票的默认价值区和 near_zone_pct。"""
    try:
        cfg = tomllib.loads((scanner_dir / "watchlist.toml").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        cfg = {}
    settings = cfg.get("settings") or {}
    near = settings.get("near_zone_pct", NEAR_PCT_DEFAULT)
    tickers: dict[str, dict] = {}
    for sym, t in (cfg.get("tickers") or {}).items():
        if not isinstance(t, dict):
            continue
        z = valid_zone(t.get("value_zone") or ())
        tickers[sym.upper()] = {
            "zone": {"lo": z[0], "hi": z[1], "asof": t.get("zone_asof")} if z else None,
            "near_pct": t.get("near_zone_pct", near),
        }
    return {"tickers": tickers, "near_pct": near}


def _scan_meta(scan: dict | None) -> dict | None:
    if not scan:
        return None
    rg = scan.get("regime") or {}
    return {
        "generated_et": scan.get("generated_et"), "mode": scan.get("mode"),
        "manual": bool(scan.get("manual")),
        "regime": ({"vix": rg.get("vix"), "vix3m": rg.get("vix3m"), "ratio": rg.get("ratio"),
                    "stage": rg.get("stage"),
                    "stage_label": STAGE_LABEL.get(rg.get("stage"), rg.get("stage")),
                    "as_of": rg.get("as_of")} if rg else None),
    }


class Shared:
    """和用户无关的输入：scanner 配置、最近一份扫描、PE 批量表。各读一次，
    推送轮询时多个用户共用一份。"""

    def __init__(self, scanner_dir: Path | None = None, pe_dir: Path | None = None):
        self.sdir = scanner_dir or tc.SCANNER_DIR
        self.cfg = _config(self.sdir)
        self.scan = tc._latest_scan(self.sdir)
        self.results = {r.get("symbol"): r for r in (self.scan or {}).get("results", [])}
        f = pe_rank_service.latest_file(pe_dir)
        self.pe = tc._read_json(f) if f else None


class _Ctx:
    """一个用户看到的东西：共享输入 + 这个用户的名单和价值区。"""

    def __init__(self, user: dict, shared: Shared | None = None):
        shared = shared or Shared()
        self.user = user
        self.sdir, self.cfg, self.scan = shared.sdir, shared.cfg, shared.scan
        self.results, self.pe = shared.results, shared.pe
        self.user_zones = store.get_zones(user["id"])
        self.allow_default = _defaults_allowed(user)
        own = store.get_watchlist(user["id"])
        self.custom = own is not None
        self.tickers = own or list(self.cfg["tickers"]) or list(self.results)

    def default_zone(self, ticker: str) -> dict | None:
        """默认区间；scanner 检出拆股 / 合股后把它作废了 (zone_invalid) 就不再给。"""
        if (self.results.get(ticker) or {}).get("zone_invalid"):
            return None
        d = (self.cfg["tickers"].get(ticker) or {}).get("zone")
        return effective_zone(d, None, allow_default=self.allow_default)

    def zone(self, ticker: str) -> dict | None:
        return effective_zone(self.default_zone(ticker), self.user_zones.get(ticker))

    def near_pct(self, ticker: str) -> float:
        return (self.cfg["tickers"].get(ticker) or {}).get("near_pct", self.cfg["near_pct"])

    def row(self, ticker: str) -> dict:
        res = self.results.get(ticker)
        tech = (res or {}).get("tech") or {}
        close = tech.get("close")
        zone = self.zone(ticker)
        state = (user_state(res.get("state"), res.get("prev_state"), close, zone,
                            self.near_pct(ticker)) if res else None)
        pos = zone_pos(close, zone)
        v = tc.valuation_from(self.pe, ticker)
        has_pe = bool(v) and not v.get("missing")
        return {
            "ticker": ticker,
            "in_scan": res is not None,
            "error": bool(res and res.get("error")),
            "close": close, "change_pct": tech.get("change_pct"), "as_of": tech.get("as_of"),
            "state": state, "state_label": tc.STATE_LABEL.get(state, state),
            # 重贴过的标签没有自己的起始日，不拿 scanner 那个冒充
            "state_since": res.get("state_since") if res and state == res.get("state") else None,
            "zone": zone, "zone_pos": pos,
            "below_floor": bool(pos and pos["where"] == "below"),
            "earnings": (res or {}).get("earnings") or None,
            "exdiv": (res or {}).get("exdiv") or None,
            "pe": ({"ttm_pe": v.get("ttm_pe"), "r10": v.get("r10"),
                    "fy2_pe": v.get("fy2_pe"), "asof": v.get("asof")} if has_pe else None),
        }

    def watchlist(self) -> dict:
        return {"scan": _scan_meta(self.scan), "custom": self.custom,
                "rows": [self.row(t) for t in self.tickers]}


def snapshot_row(row: dict) -> dict:
    """推送轮询记的那一小份：这只票按这个用户的价值区的状态和位置。"""
    return {"state": row["state"], "where": (row["zone_pos"] or {}).get("where")}


def _resnapshot(ctx: _Ctx, ticker: str) -> None:
    """用户改了一只票的价值区之后，把推送快照里这只票对齐到新区间。

    不对齐的话，下一次尾盘会把「区间变了导致的标签变化」当成行情变化推出去。
    最近一份不是尾盘扫描时（状态是盘中价算的）直接删掉这一行：下次尾盘只重新记，不报。"""
    closing = (ctx.scan or {}).get("mode") == "close"
    row = snapshot_row(ctx.row(ticker)) if closing and ticker in ctx.results else None
    store.set_snapshot_row(ctx.user["id"], ticker, row)


# --------------------------------------------------------------------------
# 动态
# --------------------------------------------------------------------------

def _soon(day: str | None, today: date) -> bool:
    try:
        d = date.fromisoformat(day or "")
    except ValueError:
        return False
    return today <= d <= today + timedelta(days=SOON_DAYS)


def feed_items(ctx: _Ctx) -> list[dict]:
    """最近一份扫描里和这个用户名单有关的事。不存历史：换一份扫描就换一批。

    「进入价值区」这类要和上一次比的事件，只有默认区间能给（scanner 存了 prev_state）；
    用户自己填的区间没有上一次的位置可比，只报不依赖价值区的状态变化。"""
    scan = ctx.scan or {}
    gen = (scan.get("generated_et") or "")[:10]
    try:
        today = date.fromisoformat(gen)
    except ValueError:
        return []
    items: list[dict] = []

    def add(kind, ticker, day, title, *, detail=None, tier="headline", url=None, key="",
            ident=None):
        # id 对同一件事要跨扫描不变 —— 推送靠它判断「这件事报过没有」
        items.append({"id": ident or f"{kind}:{ticker}:{day}:{key}", "kind": kind,
                      "ticker": ticker, "date": day, "title": title, "detail": detail,
                      "tier": tier, "url": url})

    for t in ctx.tickers:
        res = ctx.results.get(t)
        if not res:
            continue
        row = ctx.row(t)
        day = row["as_of"] or gen
        zone, prev, cur = row["zone"], res.get("prev_state"), row["state"]
        label = tc.STATE_LABEL.get

        # 状态机只在尾盘扫描推进；开盘那份的 state 是盘中价算的，不当成状态变化报
        closing = scan.get("mode") == "close"
        if closing and prev in RIGHT_SIDE and res.get("state") == "PULLBACK":
            add("stop", t, day, "收盘跌破 20 日线，右侧状态结束", tier="urgent")
        elif closing and prev and cur:
            by_default = bool(zone) and zone["source"] == "default"
            changed = (prev != cur) if by_default else (base_state(prev) != base_state(cur))
            if changed:
                shown_prev = prev if by_default else base_state(prev)
                add("state", t, day, f"{label(shown_prev, shown_prev)} → {label(cur, cur)}",
                    tier="important" if cur in ZONE_STATES + RIGHT_SIDE else "headline")

        if row["below_floor"]:
            add("floor", t, day, f"低于价值区下沿 {-row['zone_pos']['pct']:.0f}%",
                detail=f"价值区 {zone['lo']:g}–{zone['hi']:g}"
                       f"（{'自己填的' if zone['source'] == 'user' else '默认'}）",
                tier="important")

        for e in (res.get("8k") or {}).get("events", []):
            labels = " · ".join(f"{i} {n}".strip() for i, n, _l in e.get("labels", []))
            add("filing", t, e.get("filed") or day, f"{e.get('form') or '申报'}：{labels}",
                detail=e.get("snippet"), tier=e.get("tier") or "headline", url=e.get("url"),
                key=e.get("url") or labels)

        ins = (res.get("insider") or {}).get("summary") or {}
        if ins.get("n"):
            value = ins.get("value")
            add("insider", t, day,
                f"近 {ins.get('window_days')} 天 {ins.get('n_buyers')} 名内部人买入"
                + (f"，合计 ${value / 1e6:.1f}M" if value else ""),
                tier="important" if ins.get("cluster") else "headline",
                # 汇总是滚动窗口，天天都在；只有笔数或人数变了才算新的一件事
                ident=f"insider:{t}:{ins.get('n')}:{ins.get('n_buyers')}")

        if _soon(row["earnings"], today):
            add("earnings", t, row["earnings"], "财报")
        if _soon(row["exdiv"], today):
            add("exdiv", t, row["exdiv"], "除息日")

    # 先按日期新到旧，同一天里要紧的在前
    items.sort(key=lambda i: TIER_ORDER.get(i["tier"], 3))
    items.sort(key=lambda i: i["date"] or "", reverse=True)
    return items


# --------------------------------------------------------------------------
# 个股卡片
# --------------------------------------------------------------------------

def card(ctx: _Ctx, ticker: str) -> dict:
    res = ctx.results.get(ticker)
    tech = (res or {}).get("tech") or {}
    s = tc.scanner_block(ticker, ctx.sdir) if res else None
    v = tc.valuation_from(ctx.pe, ticker)
    return {
        "ticker": ticker,
        "scan": _scan_meta(ctx.scan),
        "in_watchlist": ticker in ctx.tickers,
        "row": ctx.row(ticker),
        "default_zone": ctx.default_zone(ticker),
        # scanner 检出拆股后默认区间作废的原因，如 "拆股 3:1 @ 2026-11-05"
        "zone_invalid": (res or {}).get("zone_invalid"),
        "tech": ({k: tech.get(k) for k in ("sma20", "sma200", "vs_sma20_pct", "vs_sma200_pct",
                                            "from_52w_high_pct")} if res else None),
        "valuation": v,
        "events": (s or {}).get("events") or [],
        "events_error": (s or {}).get("events_error"),
        "insider": (s or {}).get("insider"),
        "vp": (s or {}).get("vp"),
    }


# --------------------------------------------------------------------------
# 路由（同步函数：SQLite 和读文件都在线程池里跑，不占事件循环）
# --------------------------------------------------------------------------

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
    # 不带这个字段 = 不动；带 null = 取消静音时段
    quiet: QuietBody | None = None


class DeviceBody(BaseModel):
    token: str
    platform: str


@router.get("/me")
def me(user: dict = Depends(current_user)):
    ctx = _Ctx(user)
    return {"user": {"name": user["name"], "is_owner": user["is_owner"]},
            "scan": _scan_meta(ctx.scan), "default_zones": ctx.allow_default}


@router.get("/me/watchlist")
def get_watchlist(user: dict = Depends(current_user)):
    return _Ctx(user).watchlist()


@router.put("/me/watchlist")
def put_watchlist(body: WatchlistBody, user: dict = Depends(current_user)):
    try:
        store.set_watchlist(user["id"], [validate_ticker(t) for t in body.tickers])
    except ValueError as e:
        raise edgar.EdgarError(400, str(e)) from None
    return _Ctx(user).watchlist()


@router.delete("/me/watchlist")
def reset_watchlist(user: dict = Depends(current_user)):
    store.clear_watchlist(user["id"])
    return _Ctx(user).watchlist()


@router.put("/me/zones/{ticker}")
def put_zone(ticker: str, body: ZoneBody, user: dict = Depends(current_user)):
    ticker = validate_ticker(ticker)
    z = valid_zone((body.lo, body.hi))
    if z is None:
        raise edgar.EdgarError(400, "价值区要两个正数，下沿小于上沿")
    store.set_zone(user["id"], ticker, z[0], z[1], date.today().isoformat())
    ctx = _Ctx(user)
    _resnapshot(ctx, ticker)
    return card(ctx, ticker)


@router.delete("/me/zones/{ticker}")
def delete_zone(ticker: str, user: dict = Depends(current_user)):
    ticker = validate_ticker(ticker)
    store.delete_zone(user["id"], ticker)
    ctx = _Ctx(user)
    _resnapshot(ctx, ticker)
    return card(ctx, ticker)


@router.get("/ticker/{ticker}")
def ticker_card(ticker: str, user: dict = Depends(current_user)):
    return card(_Ctx(user), validate_ticker(ticker))


@router.get("/feed")
def feed(user: dict = Depends(current_user)):
    ctx = _Ctx(user)
    return {"scan": _scan_meta(ctx.scan), "items": feed_items(ctx)}


# --------------------------------------------------------------------------
# 推送：设备和类别开关（轮询和发送在 mobile_push.py）
# --------------------------------------------------------------------------

def _notify(user: dict) -> dict:
    from . import mobile_push       # 轮询模块反过来依赖本模块，这里用到时再引
    return {"server_enabled": mobile_push.enabled(),
            "devices": len(store.get_devices(user["id"])),
            "prefs": store.get_prefs(user["id"]),
            "quiet": store.get_quiet(user["id"])}


@router.get("/me/notify")
def get_notify(user: dict = Depends(current_user)):
    return _notify(user)


@router.put("/me/notify")
def put_notify(body: NotifyBody, user: dict = Depends(current_user)):
    from . import mobile_push
    if "quiet" in body.model_fields_set:
        q = body.quiet
        if q is not None:
            why = mobile_push.quiet_error(q.start, q.end, q.tz)
            if why:
                raise edgar.EdgarError(400, why)
        store.set_quiet(user["id"], q.model_dump() if q else None)
    store.set_prefs(user["id"], body.model_dump(exclude={"quiet"}))
    return _notify(user)


@router.put("/me/devices")
def put_device(body: DeviceBody, user: dict = Depends(current_user)):
    from . import mobile_push
    token = body.token.strip()
    if not mobile_push.valid_token(token):
        raise edgar.EdgarError(400, "推送 token 格式不对")
    if body.platform not in ("ios", "android"):
        raise edgar.EdgarError(400, "platform 只能是 ios 或 android")
    store.add_device(user["id"], token, body.platform)
    return _notify(user)


@router.delete("/me/devices/{token}")
def delete_device(token: str, user: dict = Depends(current_user)):
    store.remove_device(token, uid=user["id"])
    return _notify(user)


# --------------------------------------------------------------------------
# 财务图表：口径全在 financials_service / segments_service，这里只裁字段
# --------------------------------------------------------------------------

def trim_financials(d: dict) -> dict:
    """网页端那份 payload -> 手机五张图要的几列。纯函数。

    TTM 四个数在这里取好：手机上只当大数字显示，不需要网页端那些注记字段。"""
    inc, cf, bal, ttm = d["income"], d["cashflow"], d["balance"], d.get("ttm") or {}
    bank = bool(d.get("bank_format"))

    def tv(name):
        return (ttm.get(name) or {}).get("value")

    ocf, capex = tv("cfo"), tv("capex")
    notes = []
    if d.get("warning"):
        notes.append(d["warning"])
    fx = d.get("fx")
    if fx:
        notes.append(f"原始申报币种 {fx.get('currency')}，按 {fx.get('asof') or '取数时'} 的汇率"
                     f"统一折成美元；柱子的涨跌是本币口径，不含汇率变动")
    sup = d.get("supplement")
    if sup:
        notes.append(f"{sup.get('label')} 这一期取自 {sup.get('form')} 申报原文（SEC 汇总接口还没收录）")
    if d.get("splits"):
        how = "、".join(
            f"{e['filed'][:4]} 年 " + (f"1 拆 {e['ratio']:g}" if e["ratio"] >= 1
                                     else f"{1 / e['ratio']:g} 合 1")
            for e in d["splits"]["events"])
        notes.append(f"每股收益已换算到现在的股本口径（{how}）；"
                     f"换算过的 {len(d['splits']['periods'])} 期和当年申报上印的数不一样")
    if d.get("gaps"):
        notes.append("这家公司的申报里没有：" + "、".join(d["gaps"]))
    if bank:
        notes.append("银行格式报表：没有毛利；经营现金流含贷款发放，不算自由现金流")
    return {
        "ticker": d["ticker"], "name": d.get("name") or "", "freq": d["freq"],
        "years": d["years"], "periods": d["periods"], "bank_format": bank,
        "taxonomy": d.get("taxonomy"), "adr_ratio": d.get("adr_ratio"),
        "income": {"revenue": inc["revenue"], "op_income": inc["op_income"],
                   "net_income": inc["net_income"], "eps_diluted": inc["eps_diluted"],
                   "margins": inc["margins"]},
        "cashflow": {"ocf": cf["ocf"], "fcf": None if bank else cf["fcf"],
                     "buyback": cf["buyback"], "dividends": cf["dividends"]},
        "balance": {"cash": bal["cash"], "securities": bal["securities"],
                    "total_debt": bal["total_debt"]},
        "ttm": {"revenue": tv("revenue"), "net_income": tv("net_income"),
                "fcf": (ocf - capex) if not bank and ocf is not None and capex is not None
                else None,
                "eps_diluted": tv("eps_diluted")},
        "notes": notes,
    }


def trim_segments(d: dict) -> dict:
    """分部营收只留画堆叠柱要的；客户集中度手机上先不做。纯函数。"""
    keep = ("key", "label", "periods", "members", "series", "other", "total")
    return {"ticker": d["ticker"], "name": d.get("name") or "", "freq": d["freq"],
            "axes": [{k: a.get(k) for k in keep} for a in d.get("axes") or []],
            "warning": d.get("warning")}


@router.get("/financials/{ticker}")
async def m_financials(
    ticker: str,
    freq: str = Query(default="quarterly", pattern=FREQ_PATTERN),
    years: int = Query(default=3, ge=YEARS_MIN, le=YEARS_MAX),
    user: dict = Depends(current_user),
):
    ticker = validate_ticker(ticker)
    facts, info = await financials_service._facts_and_info(ticker, edgar.contact_email())
    return trim_financials(financials_service._reshape(facts, info, freq, years))


@router.get("/segments/{ticker}")
async def m_segments(
    ticker: str,
    freq: str = Query(default="quarterly", pattern=FREQ_PATTERN),
    years: int = Query(default=3, ge=YEARS_MIN, le=YEARS_MAX),
    user: dict = Depends(current_user),
):
    return trim_segments(await segments_service.segments(validate_ticker(ticker), freq, years))
