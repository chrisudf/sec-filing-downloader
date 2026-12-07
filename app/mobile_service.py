# -*- coding: utf-8 -*-
"""手机 app 的接口：每屏一个请求，全部按登录用户取数。

    GET    /api/m/me                    我是谁 + 最近一份扫描的时间
    GET    /api/m/me/watchlist          Watchlist 页（名单 + 每只票一行 + 市场状态）
                                        表里还没有 PE 的票顺手排进后台现算（pe_ondemand）
    PUT    /api/m/me/watchlist          整份替换名单 {"tickers": [...]}
    DELETE /api/m/me/watchlist          回到默认名单
    PUT    /api/m/me/zones/{ticker}     填自己的价值区 {"lo": .., "hi": ..}
    DELETE /api/m/me/zones/{ticker}     清掉自己填的，回到默认区间
    GET    /api/m/ticker/{ticker}       个股卡片
    GET    /api/m/feed                  动态页（最近一份开盘 / 尾盘扫描里和我名单有关的事）
    GET    /api/m/feed?days=14          同上，但看最近 N 天各份扫描（服务器自己留的精简快照，见 mobile_history）
    GET    /api/m/quotes?tickers=A,B    实时报价（经服务器向 Yahoo 取，缓存 15 秒；见 mobile_quotes）
    GET    /api/m/chart/{ticker}?range=1Y  价格走势：日线收盘 + 20/200 日线（3M/6M/1Y/5Y；见 mobile_chart）
    WS     /api/m/stream                推送报价：有成交就推，每秒最多一次（协议见 mobile_stream）
    GET    /api/m/company/{ticker}      加票前查一下：SEC 的代码表里有没有、公司叫什么
    GET    /api/m/company/search?q=..   按公司名或代码找票 -> {"results": [{"ticker", "name"}], "table_loaded"}
    GET    /api/m/scan-tickers          给 watchlist-scanner 用：用户们加的、默认名单以外的票
                                        （不是用户 token，是 MOBILE_SCANNER_KEY）
    GET    /api/m/me/notify             推送：服务器开没开、我登记了几台设备、各类别的开关
    PUT    /api/m/me/notify             改类别开关 {"state": bool, "filing": .., "insider": .., "calendar": ..,
                                        "zone_live": .., "brief": ..}
                                        和静音时段 {"quiet": {"start": "22:00", "end": "07:30", "tz": ".."} | null}
    GET    /api/m/me/alerts             价格提醒 -> {"alerts": [{"id", "ticker", "kind", "price", "created",
                                        "triggered_at"}], "max", "server_enabled"}
    POST   /api/m/me/alerts             加一条 {"ticker", "kind": "above" | "below", "price"}
    DELETE /api/m/me/alerts/{id}        删一条
    POST   /api/m/me/alerts/{id}/rearm  触发过的重新打开
    PUT    /api/m/me/devices            登记这台设备 {"token": "ExponentPushToken[..]", "platform": "ios"}
                                        安卓可多带 "fcm": Firebase 设备号（有就直发，见 mobile_fcm）
    DELETE /api/m/me/devices/{token}    注销这台设备（退出登录时调）
    GET    /api/m/financials/{ticker}   财务图表：营收 / 利润 / 利润率 / EPS / 现金流 / 现金与债务
    GET    /api/m/segments/{ticker}     分部营收和客户集中度（首次要逐份解析申报，约 10-60 秒）
    GET    /api/m/insider/{ticker}      内部人交易明细（Form 4，近一年；首次约 10-60 秒）
    GET    /api/m/offering/{ticker}     最近一次定价增发和 ATM 额度（一句话 + 明细）
    GET    /api/m/13f/{ticker}          13F 大佬动向：跟踪的管理人上一季建 / 加 / 减 / 清（见 mobile_13f）
    GET    /api/m/earnings/{ticker}     财报速看：最近一份业绩新闻稿的实际数和预期差多少（见 mobile_earnings）

    POST   /api/m/auth/register/start   邮箱注册第一步 {"invite", "username", "password", "email"}：
                                        发 6 位验证码到邮箱，还不开号 -> {"sent", "minutes"}
    POST   /api/m/auth/register/verify  第二步 {"email", "code"}：码对了才开号 -> {"token", "user"}
    POST   /api/m/auth/register         老的直接注册（不验邮箱）：服务器开了邮件时回 400 code=need_email
    POST   /api/m/auth/login            密码登录 {"username", "password"} -> {"token", "user"}
    POST   /api/m/auth/logout           作废当前这个 token
    GET    /api/m/me/sessions           我在哪些设备上登录着 -> {"sessions": [{"id", "created", "last_used", "current"}]}
    DELETE /api/m/me/sessions/{id}      让那一台退出（当前这台用 logout）
    POST   /api/m/me/sessions/revoke-others  除了这一台全部退出 -> {"ok", "revoked", "reregister"}
    POST   /api/m/me/reauth             再确认一次是本人 {"password" | "id_token"} -> {"ok", "minutes"}
    POST   /api/m/me/password           改密码 {"old", "new"}，别的设备要重新登录
    POST   /api/m/me/delete             删除账号 {"password"}：这个人的所有数据一并删掉
    POST   /api/m/auth/reset            凭重置码（管理员给的或邮件收到的）设新密码 {"username", "code", "password"}
                                        （username 的值可以是用户名或绑定的邮箱）
                                        -> {"token", "user"}；别的设备全部退出
    GET    /api/m/auth/config           登录页开哪些按钮 -> {"google_client_id", "mail", "signup_email"}
    POST   /api/m/auth/google           Google 登录 {"id_token"} -> {"token", "user"}；还没账号时
                                        回 409 code=need_invite，再带 {"invite", "username"} 开号
    POST   /api/m/auth/forgot           忘记密码 {"login": 用户名或邮箱}：发重置码到绑定的邮箱
    POST   /api/m/me/google             绑定 / 换绑 Google {"id_token", "password" | "reauth_id_token"}
    POST   /api/m/me/google/unlink      解绑 Google {"password"}（要先有密码）
    POST   /api/m/me/email              绑定邮箱 {"email", "password" | "id_token"}：发验证码
    POST   /api/m/me/email/verify       填验证码 {"code"}
    POST   /api/m/me/email/remove       解绑邮箱 {"password" | "id_token"}
                                        （这几个都要再确认一次是本人，见 docs「敏感操作要再确认一次」；
                                        老 app 用的 DELETE /me/google、DELETE /me/email 只对没有
                                        密码也没绑 Google 的账号放行）
  管理员（is_owner）才能用的：
    GET    /api/m/admin/invites         邀请码列表（编号、备注、到期、谁用了）
    POST   /api/m/admin/invites         发一个邀请码 {"note"} -> {"code", ...}（明文只给这一次）
    DELETE /api/m/admin/invites/{id}    作废一个还没用的邀请码
    GET    /api/m/admin/users           用户列表（最后活跃、登录设备数）
    POST   /api/m/admin/users/{id}/reset-code   给这个人生成重置码 -> {"code", "name", "minutes"}
    POST   /api/m/admin/users/{id}/sign-out     让这个人所有设备退出登录
    POST   /api/m/admin/users/{id}/disable      停用 / 恢复 {"disabled": bool}
    POST   /api/m/admin/users/{id}/delete       删号
                                        （会改东西的几个要求当前登录 10 分钟内确认过是本人：
                                        POST /me/reauth，否则 403 code=reauth_required）

登录：请求头 Authorization: Bearer <token>。token 要么用 `python -m app.mobile_store` 发，
要么来自上面的注册 / 密码登录（auth 开头的两个不用带 token）。
站点前面的 Caddy basic_auth 要对 /api/m/* 放行（一个请求只能带一个 Authorization）。

前面这些只读 scanner 和 PE 批量表已经落盘的文件，不联网；只有最后两个财务接口会去 SEC 取数
（和网页端 /api/financials、/api/segments 共用同一份缓存和同一套口径，这里只是裁掉手机用不到的
字段、加上登录）。字段按白名单取：scanner 结果里的
notes / csp / leap / spread / ladder / rr25 / optflow 都不往外给 —— 手机端不出期权票，
也不显示持仓。

默认名单（用户没改过自己的名单时看到的）：MOBILE_DEFAULT_TICKERS（逗号分隔，按这个顺序）>
watchlist.toml 的名单。是实时跟随的，不在注册时复制；用户在 app 里改一次就存成自己的一份。

价值区：用户自己填的 > 默认（watchlist.toml 里的区间）> 没有。MOBILE_PUBLIC_DEFAULT_ZONES=0
时非 owner 用户看不到默认区间，只剩自己填的。状态标签按生效的价值区重贴，见 mobile_view。
"""
from __future__ import annotations

import asyncio
import copy
import hmac
import logging
import os
import re
import time
import tomllib
from datetime import date, timedelta
from pathlib import Path

from fastapi import (APIRouter, BackgroundTasks, Depends, Header, Query, Request, WebSocket,
                     WebSocketDisconnect)
from fastapi.responses import Response
from pydantic import BaseModel, Field

from . import edgar, financials_service, insider_service, mobile_store as store
from . import mobile_13f, mobile_chart, mobile_google, mobile_history, mobile_limit, mobile_logo
from . import mobile_mail
from . import mobile_quotes
from . import mobile_stream, offering_service
from . import pe_ondemand, pe_rank_service
from . import segments_service, symbol_dir
from . import ticker_card_service as tc
from .common import FREQ_PATTERN, YEARS_MAX, YEARS_MIN, validate_ticker
from .mobile_view import (NEAR_PCT_DEFAULT, RIGHT_SIDE, ZONE_STATES, base_state,
                          effective_zone, user_state, valid_zone, zone_pos)

router = APIRouter(prefix="/api/m")
log = logging.getLogger(__name__)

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
    _throttle(mobile_limit.USER, str(user["id"]))
    # 当前这个 token 留着：退出登录、改密码要知道是哪一个。不会出现在任何返回里
    return {**user, "token": token.strip()}


def owner_user(user: dict = Depends(current_user)) -> dict:
    if not user["is_owner"]:
        raise edgar.EdgarError(403, "只有管理员能用")
    return user


REAUTH_NEEDED = "这一步要先确认是你本人（再输一次密码）。看不到输入框的话，把 app 更新到最新版"


def owner_confirmed(user: dict = Depends(owner_user)) -> dict:
    """管理员的写操作用这个：当前这个登录要在 REAUTH_MINUTES 分钟内确认过是本人
    （POST /me/reauth，或者刚用密码 / Google 登录）。管理员的 token 被人拿到时，
    不能直接拿它发邀请码、给人生成重置码、停用和删别人的号。
    既没密码也没绑 Google 的管理员（命令行建的号）没有可以拿来确认的东西，放行 ——
    这种号等于只靠 token 保护，最好给它设个密码。"""
    if not store.reauth_exempt(user["id"]) and not store.reauth_fresh(user["token"]):
        raise edgar.EdgarError(403, REAUTH_NEEDED, code="reauth_required")
    return user


def _throttle(bucket: tuple, who: str) -> None:
    wait = mobile_limit.limiter.allow(bucket, who)
    if wait:
        raise edgar.EdgarError(429, f"请求太频繁，{int(wait) + 1} 秒后再试")


def sec_user(user: dict = Depends(current_user)) -> dict:
    """要去 SEC 取数的接口用这个：在普通额度之外再数一份更紧的。"""
    _throttle(mobile_limit.SEC, str(user["id"]))
    return user


def auth_gate(request: Request) -> None:
    """注册和密码登录：还没有用户，按来源 IP 数。"""
    _throttle(mobile_limit.AUTH, mobile_limit.client_ip(request))


MOBILE_DEFAULT_MAX = 50     # SCAN_TICKERS_MAX 是 200，至少给个人自选留 150 个


def _mobile_default_tickers() -> list[str]:
    """MOBILE_DEFAULT_TICKERS：手机端单独的默认名单。不设 = 跟 watchlist.toml 走。
    格式不对的代码跳过（记一条日志），重复的只留第一个；最多 MOBILE_DEFAULT_MAX 个，
    多的截掉并记日志 —— /scan-tickers 把这些排在最前，要给个人自选留出名额。"""
    out: list[str] = []
    for raw in os.environ.get("MOBILE_DEFAULT_TICKERS", "").split(","):
        if not raw.strip():
            continue
        try:
            t = validate_ticker(raw)
        except edgar.EdgarError:
            log.warning("MOBILE_DEFAULT_TICKERS 里有格式不对的代码，跳过：%r", raw.strip())
            continue
        if t not in out:
            out.append(t)
    if len(out) > MOBILE_DEFAULT_MAX:
        log.warning("MOBILE_DEFAULT_TICKERS 有 %d 个，只用前 %d 个", len(out), MOBILE_DEFAULT_MAX)
        out = out[:MOBILE_DEFAULT_MAX]
    return out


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


# --------------------------------------------------------------------------
# 公司名：SEC 的代码表（edgar 模块里缓存 24 小时的那份，一次请求拿到全部代码）；
# SEC 表里没有的（ETF 之类）用 Nasdaq 的代码目录补（symbol_dir）
# --------------------------------------------------------------------------

NAMES_TIMEOUT = 4.0


async def _ensure_names() -> None:
    """代码表没在内存里（或过期了）就取一次。取不到不报错 —— 名字只是附加信息，
    没配 SEC 邮箱、SEC 不通、超时，都只是这次不显示名字。"""
    try:
        async def load():
            async with edgar._client(edgar.contact_email()) as client:
                await edgar._ticker_map(client)
        await asyncio.gather(asyncio.wait_for(load(), NAMES_TIMEOUT),
                             symbol_dir.ensure(NAMES_TIMEOUT), return_exceptions=True)
    except Exception:  # noqa: BLE001
        pass


def company_name(ticker: str) -> str | None:
    """公司名：先查 SEC 的代码表，没有再查 Nasdaq 代码目录（ETF 在这里）；都没有（写错了、
    表没加载）返回 None。不联网。"""
    table = edgar._ticker_cache.get("map") or {}
    # SEC 的表对分级股用连字符（BRK-B），用户可能写成 BRK.B
    entry = table.get(ticker) or table.get(ticker.replace(".", "-"))
    if entry and entry.get("title"):
        return entry["title"]
    return (symbol_dir.lookup(ticker) or {}).get("name") or None


SEARCH_Q_MAX = 40
SEARCH_LIMIT_MAX = 20
_search_index: dict = {"sec": None, "dir": None, "rows": []}
_WORD_RE = re.compile(r"[^0-9a-z]+")


def _search_rows() -> list[tuple[str, str, str, list[str]]]:
    """搜索用的一张平表：(代码, 名字, 小写名字, 名字里的词)，SEC 表在前、Nasdaq 目录里多出来的
    （ETF 之类）在后。SEC 那份文件本身大致按市值从大到小排，这个顺序留着当「谁更可能是你要找的」。
    两张源表整张换掉时（24 小时刷新一次）才重建。"""
    sec = edgar._ticker_cache.get("map") or {}
    extra = symbol_dir._cache.get("map") or {}
    if _search_index["sec"] is sec and _search_index["dir"] is extra:
        return _search_index["rows"]
    rows, seen = [], set()
    for ticker, name in ([(t, (v or {}).get("title")) for t, v in sec.items()]
                         + [(t, (v or {}).get("name")) for t, v in extra.items()]):
        key = ticker.replace(".", "-")      # BRK-B（SEC 的写法）和 BRK.B（Nasdaq 的写法）是同一只
        if not name or key in seen:
            continue
        seen.add(key)
        low = str(name).lower()
        rows.append((ticker, str(name), low, [w for w in _WORD_RE.split(low) if w]))
    _search_index.update(sec=sec, dir=extra, rows=rows)
    return rows


def search_companies(q: str, limit: int = 10) -> list[dict]:
    """按代码或公司名找票。不联网，只查内存里已有的两张表。排序：
    代码一模一样 > 代码以它开头 > 名字以它开头 > 名字里某个词以它开头 > 名字里包含；
    同一档里按表里的顺序（大公司在前）。"""
    low = q.strip().lower()
    as_ticker = low.upper().replace(".", "-")
    tiers: list[list[dict]] = [[], [], [], [], []]
    for ticker, name, name_low, words in _search_rows():
        key = ticker.replace(".", "-")
        if key == as_ticker:
            tier = 0
        elif key.startswith(as_ticker):
            tier = 1
        elif name_low.startswith(low):
            tier = 2
        elif any(w.startswith(low) for w in words):
            tier = 3
        elif low in name_low:
            tier = 4
        else:
            continue
        if len(tiers[tier]) < limit:
            tiers[tier].append({"ticker": ticker, "name": name})
    return [r for tier in tiers for r in tier][:limit]


def merge_pe(main: dict | None, extra: dict | None) -> dict | None:
    """主表 + 手机用户自己加的票的那份 -> 一张表。同一个代码两边都有时以主表为准；
    并进来的行各自带上那份文件的日期（两份不一定是同一天算的）。"""
    if not extra:
        return main
    have = {r.get("ticker") for r in (main or {}).get("rows", [])}
    # 现算那份（pe_rank_ondemand.json）是多次攒起来的，每行自带日期
    added = [{**r, "asof": r.get("asof") or extra.get("asof")} for r in extra.get("rows", [])
             if r.get("ticker") not in have]
    if not main:
        return {"asof": extra.get("asof"), "rows": added}
    return {**main, "rows": list(main.get("rows", [])) + added}


# 网页上那句「不在 watchlist PE 表里」是给看得到那张表的人说的；手机上的用户不知道有这张表
PE_NOT_YET = "还没算过这只票的 PE。PE 每个交易日收盘后更新，新加的票要等下一次。"
PE_COMPUTING = "正在算这只票的 PE，大约半分钟到一分钟。"


def pe_missing(pe: dict | None, ticker: str) -> bool:
    """表里（主表 + extra + 现算那份）没有这只票的行。有行但 skip 的（ETF、SEC 没数）不算缺。"""
    v = tc.valuation_from(pe, ticker)
    return v is None or v.get("missing") == tc.NOT_IN_TABLE


def valuation(pe: dict | None, ticker: str) -> dict | None:
    if pe_missing(pe, ticker) and pe_ondemand.is_pending(ticker):
        return {"asof": (pe or {}).get("asof"), "missing": PE_COMPUTING, "pending": True}
    v = tc.valuation_from(pe, ticker)
    if v and v.get("missing") == tc.NOT_IN_TABLE:
        return {**v, "missing": PE_NOT_YET}
    return v


RISK_LEVELS = ("normal", "watch", "reduce")


def risk_lights(res: dict | None) -> dict | None:
    """scanner 算好的风险灯（watchlist-scanner README「风险灯」）原样转给 app，只留认识的键。

    回撤（距 52 周高 ≤-15%）/ 趋势（收盘 < 200 日线）/ 大盘（VIX>25 或倒挂）三盏，
    true 亮 false 灭 null 数据不够；level normal / watch / reduce = 亮 0 / 1 / ≥2 盏。
    旧扫描没有这个字段、或形状不对 → None，app 就不显示。档位按三盏灯重新数，不信 scanner 的 level。"""
    r = (res or {}).get("risk")
    if not isinstance(r, dict):
        return None
    lights = {k: r.get(k) if isinstance(r.get(k), bool) else None
              for k in ("dd52", "below200", "market")}
    n = sum(1 for v in lights.values() if v)
    return {**lights, "count": n, "level": RISK_LEVELS[min(n, 2)]}


class Shared:
    """和用户无关的输入：scanner 配置、最近一份扫描、PE 批量表。各读一次，
    推送轮询时多个用户共用一份。"""

    def __init__(self, scanner_dir: Path | None = None, pe_dir: Path | None = None):
        self.sdir = scanner_dir or tc.SCANNER_DIR
        self.cfg = _config(self.sdir)
        self.scan = tc._latest_scan(self.sdir)
        # extra_results：用户们加的、默认名单以外的票，scanner 只给它们算了价格和状态
        # （watchlist-scanner 的 extras.py）。同一个代码两边都有时以主名单的为准
        self.results = {r.get("symbol"): r
                        for key in ("extra_results", "results")
                        for r in (self.scan or {}).get(key) or []}
        f = pe_rank_service.latest_file(pe_dir)
        x = pe_rank_service.latest_extra_file(pe_dir)
        o = (pe_dir or pe_rank_service.OUT_DIR) / pe_ondemand.ONDEMAND_FILE
        # 优先级：主表 > 每日的 extra > 加票时现算的那份；SPY/QQQ 的成分股合成盖在最上面
        self.pe = merge_pe(merge_pe(tc._read_json(f) if f else None, tc._read_json(x) if x else None),
                           tc._read_json(o) if o.exists() else None)
        self.pe = pe_rank_service.etf_overlay(
            self.pe, pe_rank_service.etf_doc(pe_dir), add_missing=True)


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
        self.tickers = (own or _mobile_default_tickers() or list(self.cfg["tickers"])
                        or list(self.results))

    def compute_missing_pe(self, tickers: list[str] | None = None) -> None:
        """名单里表中还没有 PE 的票，立刻排进后台现算（pe_ondemand）。不等结果。"""
        pe_ondemand.request([t for t in (tickers or self.tickers) if pe_missing(self.pe, t)])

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
        v = valuation(self.pe, ticker)
        has_pe = bool(v) and not v.get("missing")
        return {
            "ticker": ticker,
            "name": company_name(ticker),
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
                    "fy2_pe": v.get("fy2_pe"), "ntm_pe": v.get("ntm_pe"),
                    "fy2_down": v.get("fy2_down", False),
                    "asof": v.get("asof")} if has_pe else None),
            # 后台正在现算这只票的 PE：app 看到就隔几秒重取，算完即显示
            "pe_pending": bool(v and v.get("pending")),
            "risk": risk_lights(res),
        }

    def at(self, scan: dict) -> "_Ctx":
        """同一个人、同样的名单和价值区，对着另一份（留下来的）扫描看。算动态的历史用；
        PE 表不带（动态用不到，逐票查表又慢）。"""
        c = copy.copy(self)
        c.scan = scan
        c.results = {r.get("symbol"): r for r in scan.get("results") or []}
        c.pe = None
        return c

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


FEED_HISTORY_MAX_ITEMS = 500    # 带历史的动态最多回这么多条（最新的），再多手机也翻不完


def feed_history(ctx: _Ctx, days: int, *, now: float | None = None) -> tuple[list[dict], int | None]:
    """最近 days 天各份扫描里和这个用户名单有关的事，返回 (条目, 最早那份扫描的 Unix 秒)。
    条目不截断，截到 FEED_HISTORY_MAX_ITEMS 由接口做。

    每一份都拿这个人**现在**的名单和**现在**的价值区重算（留下来的扫描里没有用户的东西）：
    刚加进名单的票马上能看到它前几天的事，删掉的票不再出现；改过价值区的话，「低于下沿」和
    状态变化按新区间重判，和当时推送里说的可能不一样。
    同一件事（id 一样）在好几份扫描里都有时只留最早那次：ts / scan 就是它第一次出现的那份。
    最近一份扫描不管多旧都算进来（长假里窗口内可能一份都没有），所以结果不会比不带 days 时少。"""
    now = time.time() if now is None else now
    mobile_history.record(ctx.sdir, now=now)
    scans = mobile_history.load(now - days * 86400)
    latest_ts = mobile_history.scan_ts(ctx.scan)
    if ctx.scan and latest_ts is not None and not any(
            s["ts"] == int(latest_ts) and s.get("mode") == ctx.scan.get("mode") for s in scans):
        # 最近一份没留下来（比窗口旧、关了留历史、目录写不了）：直接用内存里这份
        scans.append({**mobile_history.slim(ctx.scan), "ts": int(latest_ts)})
        scans.sort(key=lambda s: s["ts"])
    seen: dict[str, dict] = {}
    for snap in scans:
        for item in feed_items(ctx.at(snap)):
            seen.setdefault(item["id"], {**item, "ts": snap["ts"], "scan": snap.get("generated_et")})
    items = list(seen.values())
    # 和 feed_items 一个排法：日期新到旧，同一天里要紧的在前；再相同的，后出现的在前
    items.sort(key=lambda i: i["ts"], reverse=True)
    items.sort(key=lambda i: TIER_ORDER.get(i["tier"], 3))
    items.sort(key=lambda i: i["date"] or "", reverse=True)
    return items, (scans[0]["ts"] if scans else None)


# --------------------------------------------------------------------------
# 个股卡片
# --------------------------------------------------------------------------

def card(ctx: _Ctx, ticker: str) -> dict:
    res = ctx.results.get(ticker)
    tech = (res or {}).get("tech") or {}
    # 申报和内部人直接从这只票的结果里取：手机用户自己加的票在 extra_results 里，
    # scanner_block 只认主名单的 results
    ev = tc.events_block(res) if res else {}
    v = valuation(ctx.pe, ticker)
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
        "events": ev.get("events") or [],
        "events_error": ev.get("events_error"),
        "insider": ev.get("insider"),
        "vp": tc._vp(tech.get("vp")),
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
    zone_live: bool | None = None       # 盘中现价进入价值区 / 跌破下沿（默认关，见 mobile_alerts）
    brief: bool | None = None           # 财报速看
    # 不带这个字段 = 不动；带 null = 取消静音时段
    quiet: QuietBody | None = None


class DeviceBody(BaseModel):
    token: str
    platform: str
    fcm: str | None = None      # 安卓的 Firebase 设备号；新版 app 才报，有它就能直发


def _public_user(user: dict) -> dict:
    # has_password / email / google（绑定的 Google 账号邮箱）：设置页据此显示改密码还是设密码、
    # 邮箱绑没绑、Google 绑没绑
    return {"name": user["name"], "is_owner": user["is_owner"], **store.account_info(user["id"])}


@router.get("/me")
def me(user: dict = Depends(current_user)):
    ctx = _Ctx(user)
    return {"user": _public_user(user),
            "scan": _scan_meta(ctx.scan), "default_zones": ctx.allow_default}


# --------------------------------------------------------------------------
# 账号：邀请码注册、密码登录、改密码、退出、删号
# --------------------------------------------------------------------------

class RegisterBody(BaseModel):
    invite: str
    username: str
    password: str


class SignupBody(BaseModel):
    invite: str = Field(..., max_length=100)
    username: str = Field(..., max_length=64)
    password: str = Field(..., max_length=400)
    email: str = Field(..., max_length=254)


class SignupVerifyBody(BaseModel):
    email: str = Field(..., max_length=254)
    code: str = Field(..., max_length=32)


class LoginBody(BaseModel):
    username: str
    password: str


class PasswordBody(BaseModel):
    old: str | None = None
    new: str
    id_token: str | None = None     # 没设过密码的 Google 用户：重新用 Google 确认一次代替原密码


class DeleteBody(BaseModel):
    password: str | None = None
    id_token: str | None = None     # 同上


class ResetBody(BaseModel):
    username: str
    code: str
    password: str


class InviteBody(BaseModel):
    note: str = ""
    permanent: bool = False


class InvitePatch(BaseModel):
    permanent: bool


def _account_error(e: store.AccountError) -> edgar.EdgarError:
    status = 429 if e.locked else 403 if e.code == "account_disabled" else 400
    return edgar.EdgarError(status, str(e), code=e.code)


@router.post("/auth/register", dependencies=[Depends(auth_gate)])
def register(body: RegisterBody):
    """老的直接注册。服务器开了邮件就只认先验邮箱的 /auth/register/start + verify，
    免得有人拿一个邀请码不验邮箱就开号；老版本 app 收到 need_email 提示升级。"""
    if mobile_mail.enabled():
        raise edgar.EdgarError(400, "现在注册要先验证邮箱：请把 app 升级到最新版再注册",
                               code="need_email")
    try:
        uid, token = store.register(body.invite, body.username, body.password)
    except store.AccountError as e:
        raise _account_error(e) from None
    user = {"id": uid, "name": store.normalize_name(body.username), "is_owner": False}
    return {"token": token, "user": _public_user(user)}


@router.post("/auth/login", dependencies=[Depends(auth_gate)])
def login(body: LoginBody, request: Request):
    try:
        # 连错锁定按「用户名 + 来源 IP」：只锁试密码的那个来源，本人在别处照常能登录
        user, token = store.login(body.username, body.password,
                                  ip=mobile_limit.client_ip(request))
    except store.AccountError as e:
        raise _account_error(e) from None
    return {"token": token, "user": _public_user(user)}


@router.post("/auth/reset", dependencies=[Depends(auth_gate)])
def reset_password(body: ResetBody, background: BackgroundTasks):
    try:
        user, token = store.reset_password(body.username, body.code, body.password)
    except store.AccountError as e:
        raise _account_error(e) from None
    # 重置码可能是管理员给的、也可能是别人拿到了他的邮箱：告诉本人一声
    _notify_mail(background, store.get_email(user["id"]),
                 mobile_mail.password_reset_text(user["name"]))
    return {"token": token, "user": _public_user(user)}


@router.post("/auth/logout")
def logout(user: dict = Depends(current_user)):
    store.revoke_token(user["token"])
    return {"ok": True}


# ---- 登录设备：看自己在哪些设备上登录着，让别的退出 ----

@router.get("/me/sessions")
def my_sessions(user: dict = Depends(current_user)):
    return {"sessions": store.list_sessions(user["id"], user["token"])}


@router.delete("/me/sessions/{sid}")
def revoke_session(sid: str, user: dict = Depends(current_user)):
    done = store.revoke_session(user["id"], sid.strip().lower(), current=user["token"])
    if done == "current":
        raise edgar.EdgarError(400, "这是你现在用的这台：要退出就用「退出登录」",
                               code="current_session")
    if done != "ok":
        raise edgar.EdgarError(404, "没有这个登录，可能已经退出了")
    return {"ok": True}


@router.post("/me/sessions/revoke-others")
def revoke_other_sessions(user: dict = Depends(current_user)):
    revoked, reregister = store.revoke_other_sessions(user["id"], user["token"])
    # reregister：摘掉了分不清是哪台的老推送登记，本机的可能也在里面 —— app 把本机重新登记一次
    return {"ok": True, "revoked": revoked, "reregister": reregister}


def _google_sub(id_token: str | None) -> str | None:
    return mobile_google.verify(id_token)["sub"] if id_token else None


def _reauth_throttle(user: dict, *given) -> None:
    """带了密码 / Google 凭据来再确认身份的请求，按用户另数一份很紧的额度：
    拿着偷来的 token 的人不能靠这些接口一分钟试两百多次密码。"""
    if any(g is not None for g in given):
        _throttle(mobile_limit.REAUTH, str(user["id"]))


def _require_reauth(user: dict, password: str | None, id_token: str | None) -> None:
    """换绑 / 解绑邮箱和 Google 之前：再确认一次是本人（store.require_reauth）。"""
    _reauth_throttle(user, password, id_token)
    store.require_reauth(user["id"], password, _google_sub(id_token))


class ReauthBody(BaseModel):
    """再确认一次是本人：有密码的给 password；没设过密码、绑了 Google 的给刚重新登录拿到的 id_token。"""
    password: str | None = Field(default=None, max_length=200)
    id_token: str | None = Field(default=None, max_length=8192)


@router.post("/me/reauth")
def reauth(body: ReauthBody, user: dict = Depends(current_user)):
    """把当前这个登录记成「刚确认过是本人」，REAUTH_MINUTES 分钟内管理员的写操作不用再问。
    只认当前这一个 token，别的设备各确认各的。"""
    try:
        _require_reauth(user, body.password, body.id_token)
    except store.AccountError as e:
        raise _account_error(e) from None
    store.mark_reauth(user["token"])
    return {"ok": True, "minutes": store.REAUTH_MINUTES}


def _notify_mail(background: BackgroundTasks, to: str | None, subject_text: tuple[str, str]) -> None:
    """「你的账号刚被改了」的通知：回应发出去以后再发信，发不出去只记日志，不影响这次操作。
    没开通邮件、这个人没绑邮箱就不发。"""
    if not to or not mobile_mail.enabled():
        return

    def send():
        try:
            mobile_mail.send(to, *subject_text)
        except mobile_mail.MailError as e:
            log.warning("mobile mail (notice): %s", e)
    background.add_task(send)


@router.post("/me/password")
def change_password(body: PasswordBody, user: dict = Depends(current_user)):
    _reauth_throttle(user, body.old, body.id_token)
    try:
        reregister = store.change_password(user["id"], body.old, body.new,
                                           keep_token=user["token"],
                                           google_sub=_google_sub(body.id_token))
    except store.AccountError as e:
        raise _account_error(e) from None
    # reregister：同 /me/sessions/revoke-others，本机的老推送登记可能也被摘了
    return {"ok": True, "reregister": reregister}


@router.post("/me/delete")
def delete_account(body: DeleteBody, user: dict = Depends(current_user)):
    """POST 而不是 DELETE：要带密码，DELETE 带请求体有的代理会丢。"""
    _reauth_throttle(user, body.password, body.id_token)
    try:
        store.delete_account(user["id"], body.password, google_sub=_google_sub(body.id_token))
    except store.AccountError as e:
        raise _account_error(e) from None
    return {"ok": True}


# --------------------------------------------------------------------------
# Google 登录、绑定邮箱、邮件找回密码
# --------------------------------------------------------------------------

class GoogleBody(BaseModel):
    id_token: str = Field(..., max_length=8192)
    # 第一次用 Google 登录、还没有账号时才带：凭邀请码开号
    invite: str | None = None
    username: str | None = None
    # 只有 POST /me/google（绑定 / 换绑）用：再确认一次是本人。有密码的带 password；
    # 没密码的带 reauth_id_token —— 现在绑着的那个 Google 账号刚重新登录拿到的 ID token
    password: str | None = Field(default=None, max_length=200)
    reauth_id_token: str | None = Field(default=None, max_length=8192)


class EmailBody(ReauthBody):
    email: str = Field(..., max_length=254)


class CodeBody(BaseModel):
    code: str = Field(..., max_length=32)


class ForgotBody(BaseModel):
    login: str = Field(..., max_length=254)     # 用户名或绑定的邮箱


@router.get("/auth/config")
def auth_config():
    """登录页开哪些按钮：Google 登录（给 app 用的 Web 客户端 ID）、邮件找回。不用登录。"""
    # signup_email：注册要先验邮箱（走 /auth/register/start + verify）。老服务器没有这个字段，
    # app 据此决定走新注册还是老的 /auth/register
    mail = mobile_mail.enabled()
    return {"google_client_id": mobile_google.web_client_id(), "mail": mail, "signup_email": mail}


@router.post("/auth/google", dependencies=[Depends(auth_gate)])
def google_auth(body: GoogleBody):
    """用 Google 登录。这个 Google 账号还没对应到人时：没带邀请码回 409 code=need_invite
    （app 接着问邀请码和用户名再调一次），带了就开号。"""
    try:
        g = mobile_google.verify(body.id_token)
        found = store.google_login(g["sub"], g["email"])
        if found is None:
            if not body.invite:
                raise edgar.EdgarError(409, "第一次用 Google 登录，需要邀请码", code="need_invite")
            uid, token = store.google_register(body.invite, body.username or "", g["sub"], g["email"])
            found = ({"id": uid, "name": store.normalize_name(body.username or ""),
                      "is_owner": False}, token)
    except store.AccountError as e:
        raise _account_error(e) from None
    user, token = found
    return {"token": token, "user": _public_user(user)}


@router.post("/me/google")
def link_google(body: GoogleBody, background: BackgroundTasks,
                user: dict = Depends(current_user)):
    """绑定 Google；已经绑着一个时是换绑。绑上以后用那个 Google 账号点一下就能登录，
    所以要再确认一次是本人：只拿着登录 token 的人不能给账号加一条自己的进门路。"""
    try:
        g = mobile_google.verify(body.id_token)
        if g["sub"] != store.google_subject(user["id"]):     # 重绑同一个账号什么都没变，不用再确认
            _require_reauth(user, body.password, body.reauth_id_token)
        before = store.get_email(user["id"])
        store.link_google(user["id"], g["sub"], g["email"])
    except store.AccountError as e:
        raise _account_error(e) from None
    _notify_mail(background, before, mobile_mail.google_linked_text(user["name"], g["email"]))
    return {"user": _public_user(user)}


def _unlink_google(user: dict, body: ReauthBody | None, background: BackgroundTasks) -> dict:
    try:
        # 先说「还没设密码」：这种人解绑了就再也登不进来，让他再确认一次身份没有意义
        if not store.has_password(user["id"]) and store.google_subject(user["id"]):
            raise store.AccountError("你还没设密码，解绑后就登录不了：先在「改密码」里设一个")
        if body is None:
            if not store.reauth_exempt(user["id"]):
                raise store.AccountError(OLD_APP_REAUTH, code="reauth_required")
        else:
            _require_reauth(user, body.password, body.id_token)
        store.unlink_google(user["id"])
    except store.AccountError as e:
        raise _account_error(e) from None
    _notify_mail(background, store.get_email(user["id"]),
                 mobile_mail.google_unlinked_text(user["name"]))
    return {"user": _public_user(user)}


# 老版本 app 用 DELETE 解绑，带不了密码：对有密码 / 绑了 Google 的账号一律拒绝
OLD_APP_REAUTH = "解绑前要再确认一次是你本人，这个版本的 app 做不了：更新 app 后再试"


@router.post("/me/google/unlink")
def unlink_google_confirmed(body: ReauthBody, background: BackgroundTasks,
                            user: dict = Depends(current_user)):
    """解绑 Google（要先有密码），带密码再确认一次。"""
    return _unlink_google(user, body, background)


@router.delete("/me/google")
def unlink_google(background: BackgroundTasks, user: dict = Depends(current_user)):
    """老版本 app 的解绑。只对既没密码也没绑 Google 的账号（没有可解绑的）放行，其余要走
    POST /me/google/unlink。"""
    return _unlink_google(user, None, background)


def _send(to: str, subject_text: tuple[str, str]) -> None:
    try:
        mobile_mail.send(to, *subject_text)
    except mobile_mail.MailError as e:
        log.warning("mobile mail: %s", e)
        raise edgar.EdgarError(503, "邮件暂时发不出去，稍后再试") from None


@router.post("/auth/register/start", dependencies=[Depends(auth_gate)])
def register_start(body: SignupBody, request: Request):
    """邮箱注册第一步：邀请码、用户名、邮箱都能用就发验证码，填对了（/auth/register/verify）才开号。"""
    if not mobile_mail.enabled():
        raise edgar.EdgarError(503, "服务器还没开通邮件")
    _throttle(mobile_limit.MAIL, mobile_limit.client_ip(request))
    try:
        email, code = store.start_signup(body.invite, body.username, body.password, body.email)
    except store.AccountError as e:
        raise _account_error(e) from None
    try:
        _send(email, mobile_mail.signup_text(code, store.EMAIL_CODE_MINUTES))
    except edgar.EdgarError:
        store.drop_signup(email, code)
        raise
    return {"sent": email, "minutes": store.EMAIL_CODE_MINUTES}


@router.post("/auth/register/verify", dependencies=[Depends(auth_gate)])
def register_verify(body: SignupVerifyBody):
    try:
        user, token = store.confirm_signup(body.email, body.code)
    except store.AccountError as e:
        raise _account_error(e) from None
    return {"token": token, "user": _public_user(user)}


@router.post("/me/email")
def start_email(body: EmailBody, user: dict = Depends(current_user)):
    """要绑这个邮箱：发 6 位验证码过去，填对了才生效。"""
    if not mobile_mail.enabled():
        raise edgar.EdgarError(503, "服务器还没开通邮件")
    try:
        # 绑上新邮箱就能走「忘记密码」把号拿走：发验证码之前先确认是本人
        _require_reauth(user, body.password, body.id_token)
    except store.AccountError as e:
        raise _account_error(e) from None
    _throttle(mobile_limit.MAIL, str(user["id"]))
    try:
        email, code = store.start_email_verify(user["id"], body.email)
    except store.AccountError as e:
        raise _account_error(e) from None
    _send(email, mobile_mail.verify_text(code, store.EMAIL_CODE_MINUTES))
    return {"sent": email, "minutes": store.EMAIL_CODE_MINUTES}


@router.post("/me/email/verify")
def verify_email(body: CodeBody, background: BackgroundTasks,
                 user: dict = Depends(current_user)):
    before = store.get_email(user["id"])
    try:
        email = store.confirm_email(user["id"], body.code)
    except store.AccountError as e:
        raise _account_error(e) from None
    if before and before != email:
        _notify_mail(background, before, mobile_mail.email_changed_text(user["name"], email))
    return {"user": _public_user(user)}


def _remove_email(user: dict, body: ReauthBody | None, background: BackgroundTasks) -> dict:
    try:
        if body is None:
            if not store.reauth_exempt(user["id"]):
                raise store.AccountError(OLD_APP_REAUTH, code="reauth_required")
        else:
            _require_reauth(user, body.password, body.id_token)
    except store.AccountError as e:
        raise _account_error(e) from None
    before = store.get_email(user["id"])
    store.remove_email(user["id"])
    _notify_mail(background, before, mobile_mail.email_removed_text(user["name"]))
    return {"user": _public_user(user)}


@router.post("/me/email/remove")
def remove_email_confirmed(body: ReauthBody, background: BackgroundTasks,
                           user: dict = Depends(current_user)):
    """解绑邮箱，带密码（没密码的带 Google 的 id_token）再确认一次。"""
    return _remove_email(user, body, background)


@router.delete("/me/email")
def remove_email(background: BackgroundTasks, user: dict = Depends(current_user)):
    """老版本 app 的解绑。只对既没密码也没绑 Google 的账号放行，其余要走 POST /me/email/remove。"""
    return _remove_email(user, None, background)


@router.post("/auth/forgot", dependencies=[Depends(auth_gate)])
def forgot(body: ForgotBody, request: Request):
    """忘记密码：给这个用户名 / 邮箱绑定的邮箱发重置码，之后走 /auth/reset。
    有没有这个人、绑没绑邮箱，回应都一样（不让人试出谁有账号）。"""
    if not mobile_mail.enabled():
        raise edgar.EdgarError(503, "服务器还没开通邮件，找管理员要重置码")
    _throttle(mobile_limit.MAIL, mobile_limit.client_ip(request))
    found = store.start_email_reset(body.login)
    if found:
        email, name, code = found
        try:
            mobile_mail.send(email, *mobile_mail.reset_text(name, code, store.RESET_MINUTES))
        except mobile_mail.MailError as e:
            # 不把「发失败」告诉对方：那等于告诉他这个人存在并且绑了邮箱
            log.warning("mobile mail (reset): %s", e)
    return {"ok": True, "minutes": store.RESET_MINUTES}


# --------------------------------------------------------------------------
# 管理员：邀请码、重置码、让人退出登录
# --------------------------------------------------------------------------

NOTE_MAX = 60


@router.get("/admin/invites")
def admin_invites(user: dict = Depends(owner_user)):
    return {"invites": store.list_invites()[::-1], "days": store.INVITE_DAYS}   # 新的在前


@router.post("/admin/invites")
def admin_new_invite(body: InviteBody, user: dict = Depends(owner_confirmed)):
    note = body.note.strip()
    if len(note) > NOTE_MAX:
        raise edgar.EdgarError(400, f"备注最多 {NOTE_MAX} 个字")
    code = store.add_invite(note, permanent=body.permanent)
    inv = next(i for i in store.list_invites() if i["id"] == store.code_invite_id(code))
    return {**inv, "code": code}


@router.patch("/admin/invites/{iid}")
def admin_patch_invite(iid: str, body: InvitePatch, user: dict = Depends(owner_confirmed)):
    """没用过的码改成永久 / 改回按天过期（改回时仍从生成那天算，超过了就立刻失效）。"""
    if not store.set_invite_permanent(iid, body.permanent):
        raise edgar.EdgarError(404, "没有这个邀请码，或者已经用过了")
    return next(i for i in store.list_invites() if i["id"] == iid)


@router.delete("/admin/invites/{iid}")
def admin_revoke_invite(iid: str, user: dict = Depends(owner_confirmed)):
    if not store.revoke_invite(iid):
        raise edgar.EdgarError(404, "没有这个邀请码，或者已经用过了")
    return {"ok": True}


@router.get("/admin/users")
def admin_users(user: dict = Depends(owner_user)):
    return {"users": [{"id": u["id"], "name": u["name"], "is_owner": bool(u["is_owner"]),
                       "created": u["created"], "last_seen": u["last_seen"],
                       "sessions": u["tokens"], "devices": u["devices"],
                       "has_password": bool(u["has_password"]), "disabled": bool(u["disabled"]),
                       "me": u["id"] == user["id"]}
                      for u in store.list_users()],
            "token_idle_days": store.token_idle_days()}


def _target(uid: int) -> dict:
    target = next((u for u in store.list_users() if u["id"] == uid), None)
    if target is None:
        raise edgar.EdgarError(404, "没有这个用户")
    return target


@router.post("/admin/users/{uid}/reset-code")
def admin_reset_code(uid: int, user: dict = Depends(owner_confirmed)):
    target = _target(uid)
    if target["disabled"]:
        raise edgar.EdgarError(400, "这个账号已停用：先恢复，再给重置码")
    code = store.new_reset_code(uid)
    return {"code": code, "name": target["name"], "minutes": store.RESET_MINUTES}


async def _kick_streams(uid: int) -> None:
    """登录全被作废的人：连着的报价推送马上断开（不然要等 STREAM_RECHECK 才发现）。"""
    try:
        await mobile_stream.hub.kick_user(uid)
    except Exception as e:      # noqa: BLE001 —— 断不掉也不影响这次操作，最多晚几分钟
        log.warning("mobile stream kick: %s", e)


def _other_member(uid: int, me: dict, verb: str) -> dict:
    """停用 / 删除的对象：不能是自己，不能是别的管理员（管理员之间互相动不了，要动用命令行）。"""
    target = _target(uid)
    if uid == me["id"]:
        raise edgar.EdgarError(400, f"不能{verb}自己")
    if target["is_owner"]:
        raise edgar.EdgarError(400, f"不能{verb}别的管理员")
    return target


@router.post("/admin/users/{uid}/sign-out")
async def admin_sign_out(uid: int, user: dict = Depends(owner_confirmed)):
    _target(uid)
    if uid == user["id"]:
        raise edgar.EdgarError(400, "不能让自己退出：在设置里退出登录，或改密码")
    revoked = store.sign_out_user(uid)
    await _kick_streams(uid)
    return {"ok": True, "revoked": revoked}


class DisableBody(BaseModel):
    disabled: bool


@router.post("/admin/users/{uid}/disable")
async def admin_disable(uid: int, body: DisableBody, user: dict = Depends(owner_confirmed)):
    """停用 / 恢复。停用 = 全部登录作废、推送设备摘掉、之后什么方式都登录不了；
    名单、价值区、设置留着。恢复后对方要重新登录。"""
    _other_member(uid, user, "停用")
    revoked = store.set_disabled(uid, body.disabled)
    if body.disabled:
        await _kick_streams(uid)
    return {"ok": True, "disabled": body.disabled, "revoked": revoked}


@router.post("/admin/users/{uid}/delete")
async def admin_delete(uid: int, user: dict = Depends(owner_confirmed)):
    """删号：和本人在 app 里删号删的是同一批东西，删了找不回来。"""
    _other_member(uid, user, "删除")
    name = store.admin_delete_user(uid)
    await _kick_streams(uid)
    return {"ok": True, "name": name}


@router.get("/me/watchlist")
async def get_watchlist(user: dict = Depends(current_user)):
    await _ensure_names()               # 一天最多联网一次；失败只是没有公司名
    return await asyncio.to_thread(lambda: _watchlist_computing(_Ctx(user)))


def _watchlist_computing(ctx: _Ctx) -> dict:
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
    await _ensure_names()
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
    return _watchlist_computing(_Ctx(user))


@router.delete("/me/watchlist")
def reset_watchlist(user: dict = Depends(current_user)):
    store.clear_watchlist(user["id"])
    return _watchlist_computing(_Ctx(user))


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
    ctx, ticker = _Ctx(user), validate_ticker(ticker)
    if ticker in ctx.tickers:       # 只给自己名单里的票现算，随手点开的不算
        ctx.compute_missing_pe([ticker])
    return card(ctx, ticker)


@router.get("/feed")
def feed(days: int | None = Query(None, ge=1), user: dict = Depends(current_user)):
    """不带 days：只看最近一份扫描（一直以来的行为，回应里也没有新字段）。
    带 days（1–14，再大按 14 算）：最近这么多天各份扫描里的事，见 feed_history。"""
    from . import mobile_earnings       # 那个模块反过来依赖本模块，这里用到时再引
    ctx = _Ctx(user)
    # 财报速看不跟着扫描走（文件一到 EDGAR 就有），所以不在 feed_items 里：推送轮询拿 feed_items
    # 和上一份扫描比，速看有自己的推送
    briefs = mobile_earnings.feed_items(ctx.tickers)
    if days is None:
        items = feed_items(ctx) + briefs
        items.sort(key=lambda i: TIER_ORDER.get(i["tier"], 3))
        items.sort(key=lambda i: i["date"] or "", reverse=True)
        return {"scan": _scan_meta(ctx.scan), "items": items}
    days = min(days, mobile_history.MAX_DAYS)
    items, since = feed_history(ctx, days)
    cutoff = time.time() - days * 86400
    items += [i for i in briefs if i["ts"] >= cutoff]
    items.sort(key=lambda i: i["ts"], reverse=True)
    items.sort(key=lambda i: TIER_ORDER.get(i["tier"], 3))
    items.sort(key=lambda i: i["date"] or "", reverse=True)
    return {"scan": _scan_meta(ctx.scan), "items": items[:FEED_HISTORY_MAX_ITEMS],
            "history_days": days, "history_from": since,
            "history_truncated": len(items) > FEED_HISTORY_MAX_ITEMS}


# --------------------------------------------------------------------------
# 推送：设备和类别开关（轮询和发送在 mobile_push.py）
# --------------------------------------------------------------------------

def _notify(user: dict) -> dict:
    from . import mobile_alerts, mobile_push    # 轮询模块反过来依赖本模块，这里用到时再引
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


# ---- 价格提醒：现价涨到 / 跌到某个数推一条（检查和发送在 mobile_alerts.py）----

class AlertBody(BaseModel):
    ticker: str = Field(..., max_length=20)
    kind: str = Field(..., max_length=10)
    price: float


def _alerts(user: dict) -> dict:
    from . import mobile_alerts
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
def delete_alert(aid: int, user: dict = Depends(current_user)):
    if not store.delete_alert(user["id"], aid):
        raise edgar.EdgarError(404, "没有这条提醒")
    return _alerts(user)


@router.post("/me/alerts/{aid}/rearm")
def rearm_alert(aid: int, user: dict = Depends(current_user)):
    """触发过的重新打开，接着等下一次。"""
    if not store.rearm_alert(user["id"], aid):
        raise edgar.EdgarError(404, "没有这条提醒")
    return _alerts(user)


@router.put("/me/devices")
def put_device(body: DeviceBody, user: dict = Depends(current_user)):
    from . import mobile_push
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


# --------------------------------------------------------------------------
# 财务图表：口径全在 financials_service / segments_service，这里只裁字段
# --------------------------------------------------------------------------

def waterfall_items(d: dict, i: int) -> list[dict] | None:
    """第 i 期的利润瀑布：营收一路减到净利润。[{"name", "val", "total"}]，total=True 是小计
    （营收 / 营业利润 / 净利润），其余是增减项。营收或净利缺了返回 None。纯函数。

    和网页端 dashboard.js 的 wfItems 逐行对应（tests 里拿 node 跑那边的函数对拍）。
    网页端 hover 里「营业外损益按 XBRL 组件拆解」那层手机上没做。"""
    inc = d["income"]

    def v(key):
        col = inc.get(key)
        return col[i] if col and col[i] is not None else None

    rev, cogs, rnd, sga, opex = v("revenue"), v("cogs"), v("rnd"), v("sga"), v("opex")
    op, pretax, tax, ni = v("op_income"), v("pretax_income"), v("income_tax"), v("net_income")
    if rev is None or ni is None:
        return None
    items = [{"name": "营收", "val": rev, "total": True}]
    run = rev
    floor = abs(rev) * 0.001            # 小于营收千分之一的对账差不单列

    def push(name, delta):
        nonlocal run
        items.append({"name": name, "val": delta, "total": False})
        run += delta

    if cogs is not None:
        push("营业成本", -cogs)
    if rnd is not None:
        push("研发", -rnd)
    if sga is not None:
        push("销售及管理", -sga)
    if opex is not None:
        other = opex - (rnd or 0) - (sga or 0)
        # 银行没有「其他运营费用」概念：整块是非利息支出
        label = (("非利息支出(其他)" if (rnd or sga) else "非利息支出")
                 if d.get("bank_format") else "其他运营费用")
        if abs(other) > floor:
            push(label, -other)
    if op is not None:
        if abs(op - run) > floor:
            push("其他(经营)", op - run)
        items.append({"name": "营业利润", "val": op, "total": True})
        run = op
    if pretax is not None:
        if abs(pretax - run) > floor:
            # 银行的税前桥接项主体是信贷损失拨备，不是「营业外」
            push("拨备及其他" if d.get("bank_format") else "营业外损益", pretax - run)
        run = pretax
    if tax is not None:
        push("所得税", -tax)
    if abs(ni - run) > floor:
        push("其他(税后)", ni - run)
    items.append({"name": "净利润", "val": ni, "total": True})
    return items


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
        # 每一期一份利润瀑布（和 periods 等长）
        "waterfall": [waterfall_items(d, i) for i in range(len(d["periods"]))],
        "ttm": {"revenue": tv("revenue"), "net_income": tv("net_income"),
                "fcf": (ocf - capex) if not bank and ocf is not None and capex is not None
                else None,
                "eps_diluted": tv("eps_diluted")},
        "notes": notes,
    }


CONC_KEYS = ("party", "type", "benchmark", "aggregate", "pct", "pct_lo", "end", "annual")


def trim_segments(d: dict) -> dict:
    """分部营收只留画堆叠柱要的；客户集中度只给最新披露的那几行（不要历史趋势）。纯函数。"""
    keep = ("key", "label", "periods", "members", "series", "other", "total")
    conc = d.get("concentration")
    return {"ticker": d["ticker"], "name": d.get("name") or "", "freq": d["freq"],
            "axes": [{k: a.get(k) for k in keep} for a in d.get("axes") or []],
            "concentration": ({"risk": conc.get("risk"),
                               "latest": [{k: r.get(k) for k in CONC_KEYS}
                                          for r in conc.get("latest") or []]} if conc else None),
            "warning": d.get("warning")}


@router.get("/financials/{ticker}")
async def m_financials(
    ticker: str,
    freq: str = Query(default="quarterly", pattern=FREQ_PATTERN),
    years: int = Query(default=3, ge=YEARS_MIN, le=YEARS_MAX),
    user: dict = Depends(sec_user),
):
    ticker = validate_ticker(ticker)
    facts, info = await financials_service._facts_and_info(ticker, edgar.contact_email())
    return trim_financials(financials_service._reshape(facts, info, freq, years))


@router.get("/segments/{ticker}")
async def m_segments(
    ticker: str,
    freq: str = Query(default="quarterly", pattern=FREQ_PATTERN),
    years: int = Query(default=3, ge=YEARS_MIN, le=YEARS_MAX),
    user: dict = Depends(sec_user),
):
    return trim_segments(await segments_service.segments(validate_ticker(ticker), freq, years))


# --------------------------------------------------------------------------
# 内部人交易明细 / 增发：数据和口径都在 insider_service / offering_service
# --------------------------------------------------------------------------

# 和网页端 dashboard.js 的 INS_KIND 同一套叫法
INSIDER_KIND = {"buy": "公开市场买入", "private": "私募/认购", "sell": "自主卖出",
                "sell_plan": "10b5-1 计划卖出", "espp": "员工购股计划", "tax": "扣税",
                "exercise": "行权/转换", "grant": "授予", "gift": "赠与", "other": "其他"}
INSIDER_ROW_KEYS = ("date", "filed", "owner", "role", "kind", "shares", "price", "value",
                    "indirect", "url")


def trim_insider(d: dict) -> dict:
    """手机上是一张表：不要股价序列和图上的点。纯函数。"""
    rows = [{**{k: r.get(k) for k in INSIDER_ROW_KEYS},
             "kind_label": INSIDER_KIND.get(r.get("kind"), INSIDER_KIND["other"])}
            for r in d["rows"]]
    return {"ticker": d["ticker"], "name": d.get("name") or "", "since": d["since"],
            "summary": d["summary"], "rows": rows, "warning": d.get("warning")}


def _usd_cn(v: float) -> str:
    """和网页端 fmtUsdCn 同口径：≥1 亿用「亿」，否则「万」。"""
    if v >= 1e8:
        return f"${v / 1e8:.2f}".rstrip("0").rstrip(".") + " 亿"
    return f"${round(v / 1e4):,} 万"


def _shares_cn(n: float | None) -> str | None:
    if not n:
        return None
    return f"{n / 1e8:.2f} 亿股" if n >= 1e8 else f"{round(n / 1e4):,} 万股"


def offering_summary(d: dict) -> dict:
    """网页端那一行「增发」信息，拆成手机上一句话 + 几行明细。纯函数。

    文案和网页端 dashboard.js 的 renderOffering / atmSummary / saleWhat 对齐，
    改那边的说法时这里要同步。发行价「不是压力/支撑位」那句是 2015–25 全样本
    4,058 笔事件研究的结论（见 offering_service 文件头），不能省。"""
    o = d.get("offering")
    atms = d.get("atm_programs") or []
    fresh = [a for a in atms if not a["amendment"] and not a["rollover"]]
    lines: list[dict] = []
    caveats: list[str] = []

    def size(a):
        return (f"上限 {_usd_cn(a['usd'])}" if a.get("usd")
                else f"上限 {_shares_cn(a['shares'])}" if a.get("shares") else "额度未注明")

    if o:
        parts = [None if o["date_kind"] == "定价日" else f"（{o['date_kind']}）",
                 o.get("who_label"), _shares_cn(o.get("shares"))]
        if o.get("discount_pct") is not None:
            parts.append(f"较前收 {'+' if o['discount_pct'] > 0 else '−'}{abs(o['discount_pct']):.1f}%")
        if o.get("block"):
            parts.append("大宗（承销商买入价）")
        if o.get("concurrent_buyback"):
            parts.append("含公司同步回购")
        headline = f"最近定价增发 {o['date']} · ${o['price']:,.2f}"
        lines.append({"text": " · ".join(p for p in parts if p) + f" · {o['form']}",
                      "url": o.get("url")})
        n = o.get("trading_days_since")
        caveats.append(
            f"发行后第 {n} 个交易日：发行价不托底（前 30 日跌破反而多约 6pp），120 日平均跑输约 9pp"
            if o.get("stabilizing") else
            f"发行价不是压力/支撑位；增发后 120 日平均跑输约 9pp（现为第 {n} 个交易日）"
            if o.get("drift_window") else
            "发行价不是压力/支撑位（2015–25 全样本 4,058 笔）")
    elif fresh:
        headline = f"近 {d['lookback_years']} 年没有定价增发；开过 {len(fresh)} 次 ATM 额度"
    else:
        headline = f"近 {d['lookback_years']} 年没有定价增发，也没有开 ATM（发债、员工计划不计）"

    if fresh:
        sold = {a["prior_date"]: a["prior_sold_usd"] for a in atms
                if a.get("prior_date") and a.get("prior_sold_usd")}
        for a in atms:
            text = ("修订既有额度" if a["amendment"]
                    else f"旧额度续展（{size(a)}）" if a["rollover"]
                    else size(a) + (f"，后实卖 {_usd_cn(sold[a['date']])}" if a["date"] in sold else ""))
            lines.append({"text": f"ATM {a['date']}  {text}", "url": a.get("url")})
        for e in (d.get("atm_sales") or {}).get("entries") or []:
            window = (f"{e['window_start']} → {e.get('window_end') or ''}" if e.get("window_start")
                      else f"截至 {e['window_end']}" if e.get("window_end") else "期间不详")
            what = (f"领口远期 {_shares_cn(e['shares'])}，价格区间 ${e['avg_price']:.2f}"
                    + (f"–{e['avg_high']:.2f}" if e.get("avg_high") else "") + "（交割时定）"
                    if e["kind"] == "collar"
                    else f"卖出 {_shares_cn(e['shares'])}，均价 ${e['avg_price']:.2f}")
            lines.append({"text": f"实际成交 {window} · {what}", "url": e.get("source_url")})
        caveats.append("ATM 按市价陆续卖出：申报日价格不是成交价，以定期报告为准")

    return {"ticker": d["ticker"], "headline": headline, "lines": lines,
            "caveats": caveats, "warning": d.get("warning")}


@router.get("/insider/{ticker}")
async def m_insider(ticker: str, user: dict = Depends(sec_user)):
    return trim_insider(await insider_service._load(validate_ticker(ticker), 1,
                                                    edgar.contact_email()))


@router.get("/offering/{ticker}")
async def m_offering(ticker: str, user: dict = Depends(sec_user)):
    return offering_summary(await offering_service.offering(validate_ticker(ticker)))


@router.get("/13f/{ticker}")
async def m_13f(ticker: str, user: dict = Depends(current_user)):
    """读批量跑好的 reports/f13/latest.json，不去 SEC；只有查拆股会问一次 Yahoo（按季缓存）。
    数据文件还没生成回 503，app 不显示这张卡。"""
    data = await mobile_13f.ticker_view(validate_ticker(ticker))
    if data is None:
        raise edgar.EdgarError(503, "13F 数据还没准备好")
    return data


# --------------------------------------------------------------------------
# 给 watchlist-scanner：用户们加的、默认名单以外的票
# --------------------------------------------------------------------------

LOGO_MAX_AGE = 7 * 86400


@router.get("/logo/{ticker}")
async def m_logo(ticker: str, request: Request):
    """标的图标，128×128 PNG。**不用登录**：网页上的图片标签带不了 token，图标也不是谁的数据。
    按来源 IP 限流；去上游取图另有全局上限（见 mobile_logo）。没有图标回 404，app 显示字母方块。"""
    _throttle(mobile_limit.LOGO, mobile_limit.client_ip(request))
    data = await mobile_logo.get(validate_ticker(ticker))
    if data is None:
        raise edgar.EdgarError(404, "没有图标")
    return Response(data, media_type=mobile_logo.media_type(data),
                    headers={"Cache-Control": f"public, max-age={LOGO_MAX_AGE}"})


@router.get("/quotes")
async def quotes(tickers: str = Query(..., max_length=1000), user: dict = Depends(current_user)):
    """自选页每 15 秒左右来取一次。代码用逗号隔开，最多 MAX_TICKERS 只；取不到的回 null。"""
    wanted = quote_tickers(tickers.split(","))
    return {"quotes": await mobile_quotes.get_quotes(wanted), "source": "yahoo"}


@router.get("/chart/{ticker}")
async def chart(ticker: str, range: str = Query(mobile_chart.DEFAULT_RANGE, pattern="^(3M|6M|1Y|5Y)$"),
                user: dict = Depends(current_user)):
    """个股页的价格走势图。取不到（代码不对、上游不通）回 502，app 显示一句话。"""
    data = await mobile_chart.get_chart(validate_ticker(ticker), range)
    if data is None:
        raise edgar.EdgarError(502, "暂时取不到价格历史")
    return data


def quote_tickers(raw: list) -> list[str]:
    """要报价的代码：校验格式、大写、去重保序，至少 1 只、最多 MAX_TICKERS 只。"""
    wanted: list[str] = []
    for r in raw:
        if not isinstance(r, str):
            raise edgar.EdgarError(400, "股票代码格式不对")
        if r.strip():
            t = validate_ticker(r)
            if t not in wanted:
                wanted.append(t)
    if not wanted:
        raise edgar.EdgarError(400, "没给股票代码")
    if len(wanted) > mobile_quotes.MAX_TICKERS:
        raise edgar.EdgarError(400, f"一次最多 {mobile_quotes.MAX_TICKERS} 只")
    return wanted


STREAM_AUTH_TIMEOUT = 10.0      # 连上后多久内要发 token
STREAM_RECHECK = 300.0          # 多久重查一次 token（退出登录 / 改密码后别的设备要断）


@router.websocket("/stream")
async def stream(ws: WebSocket):
    """推送报价。协议见 mobile_stream 文件头。token 走第一条消息而不是 URL：
    URL 会进 Caddy 和 uvicorn 的访问日志。"""
    await ws.accept()
    if not mobile_stream.enabled() or not mobile_stream.hub.ready():
        await ws.close(4403)
        return
    try:
        first = await asyncio.wait_for(ws.receive_json(), STREAM_AUTH_TIMEOUT)
        token = str(first.get("token") or "") if isinstance(first, dict) else ""
    except ValueError:
        await ws.close(1003)
        return
    except (asyncio.TimeoutError, WebSocketDisconnect):
        token = ""
    user = store.user_for_token(token)
    if user is None:
        await ws.close(4401)
        return
    client = mobile_stream.Client(ws.send_json, user, close=lambda: ws.close(4429),
                                  kick=lambda: ws.close(4401))
    try:
        mobile_stream.hub.join(client)
    except mobile_stream.Full:
        await ws.close(4429)
        return
    try:
        while True:
            try:
                msg = await asyncio.wait_for(ws.receive_json(), STREAM_RECHECK)
            except asyncio.TimeoutError:
                msg = None
            if store.user_for_token(token) is None:
                await ws.close(4401)
                return
            if msg is None:
                continue
            try:
                _throttle(mobile_limit.USER, str(user["id"]))
                raw = msg.get("tickers") if isinstance(msg, dict) else None
                wanted = quote_tickers(raw if isinstance(raw, list) else [None])
            except edgar.EdgarError as e:
                await ws.send_json({"type": "error", "message": e.msg})
                continue
            try:
                await mobile_stream.hub.set_tickers(client, wanted)
            except mobile_stream.TooMany:
                await ws.send_json({"type": "error", "message": "服务器上同时看的票太多了，稍后再试"})
    except ValueError:
        await ws.close(1003)
    except (WebSocketDisconnect, RuntimeError):
        pass
    finally:
        await mobile_stream.hub.leave(client)


SCAN_TICKERS_MAX = 200      # 和 scanner 那边 extras.MAX_EXTRA 一致


@router.get("/scan-tickers", dependencies=[Depends(auth_gate)])
def scan_tickers(authorization: str | None = Header(default=None)):
    """scanner 每次扫描前来取。只回代码，不回是谁加的。

    用单独的密钥（MOBILE_SCANNER_KEY），不是用户 token：scanner 不是某个用户，
    密钥泄露了也只能看到一份代码列表。没配密钥 = 这个接口不存在。"""
    key = os.environ.get("MOBILE_SCANNER_KEY", "").strip()
    if not key:
        raise edgar.EdgarError(404, "未启用")
    scheme, _, given = (authorization or "").partition(" ")
    if scheme.lower() != "bearer" or not hmac.compare_digest(given.strip(), key):
        raise edgar.EdgarError(401, "密钥不对")
    known = set(_config(tc.SCANNER_DIR)["tickers"])
    # 手机默认名单里 scanner 没有的排最前：跟随默认的人在库里没有名单行，watched_tickers 数不到
    tickers = [t for t in _mobile_default_tickers() if t not in known]
    # 多取一些再去掉 scanner 名单里已有的，免得被它们占满名额
    for t in store.watched_tickers(SCAN_TICKERS_MAX + len(known) + len(tickers)):
        if t not in known and t not in tickers:
            tickers.append(t)
    return {"tickers": tickers[:SCAN_TICKERS_MAX]}
