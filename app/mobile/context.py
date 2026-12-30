# -*- coding: utf-8 -*-
"""手机端和用户相关的「看到什么」：scanner 配置、最近一份扫描、PE 表（Shared，和用户无关、
推送轮询时多个用户共用）+ 这个用户的名单和价值区（Ctx）-> 每只票一行、动态、个股卡片。

路由（api）、推送 / 提醒 / 财报速看的轮询都从这里取，这里不依赖它们任何一个。
"""
from __future__ import annotations

import asyncio
import copy
import logging
import os
import re
import time
import tomllib
from datetime import date, timedelta
from pathlib import Path

from app.core import edgar
from app.core import symbol_dir
from app.core.common import validate_ticker
from app.mobile import history as mobile_history
from app.mobile import quotes as mobile_quotes
from app.mobile import store
from app.services import pe_ondemand
from app.services import pe_rank_service
from app.services import ticker_card_service as tc
from app.mobile.view import (NEAR_PCT_DEFAULT, RIGHT_SIDE, ZONE_STATES, base_state,
                             effective_zone, user_state, valid_zone, zone_pos)

log = logging.getLogger(__name__)

STAGE_LABEL = {"NORMAL": "正常结构", "STAGE1": "倒挂", "STAGE1_DEEP": "倒挂 >1.1",
               "STAGE2_WINDOW": "倒挂解除窗口"}
SOON_DAYS = 7           # 财报 / 除息在这么多天内才进动态
TIER_ORDER = {"urgent": 0, "important": 1, "headline": 2}


MOBILE_DEFAULT_MAX = 50     # SCAN_TICKERS_MAX 是 200，至少给个人自选留 150 个


def mobile_default_tickers() -> list[str]:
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

def scanner_config(scanner_dir: Path) -> dict:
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


def scan_meta(scan: dict | None) -> dict | None:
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


_names_task: asyncio.Task | None = None


async def ensure_names() -> None:
    """代码表没在内存里（或过期了）就取一次。取不到不报错 —— 名字只是附加信息，
    没配 SEC 邮箱、SEC 不通、超时，都只是这次不显示名字。等不到不取消下载，
    同一时间只取一份：SEC 慢的时候，下一次请求就有了。"""
    global _names_task
    try:
        async def load():
            async with edgar._client(edgar.contact_email()) as client:
                await edgar._ticker_map(client)
        if _names_task is None or _names_task.done():
            _names_task = asyncio.create_task(load())
            _names_task.add_done_callback(lambda t: t.cancelled() or t.exception())   # 失败了没人等也不报警告
        await asyncio.gather(asyncio.wait_for(asyncio.shield(_names_task), NAMES_TIMEOUT),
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
    """主表 + 手机用户自己加的票的那份 -> 一张表。同一个代码两边都有时以主表为准，
    除非主表那行只是一句「取不到」（skip）而这份有数；
    并进来的行各自带上那份文件的日期（两份不一定是同一天算的）。"""
    if not extra:
        return main
    # 现算那份（pe_rank_ondemand.json）是多次攒起来的，每行自带日期
    add = {r.get("ticker"): {**r, "asof": r.get("asof") or extra.get("asof")}
           for r in extra.get("rows", [])}
    if not main:
        return {"asof": extra.get("asof"), "rows": list(add.values())}
    rows = []
    for r in main.get("rows", []):
        o = add.pop(r.get("ticker"), None)
        rows.append(o if o and "skip" in r and "skip" not in o else r)
    return {**main, "rows": rows + list(add.values())}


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
        self.cfg = scanner_config(self.sdir)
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


class Ctx:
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
        self.tickers = (own or mobile_default_tickers() or list(self.cfg["tickers"])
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
        """生效的价值区。自己填的那个是拆股前填的话多一个 split（"1 拆 10 @ 2026-12-28"）：
        数字照样给用户看，但不能拿现在的价去比。"""
        z = effective_zone(self.default_zone(ticker), self.user_zones.get(ticker))
        split = self._split(ticker) if z else None
        return {**z, "split": split[1]} if split and before_split(z, split[0]) else z

    def _split(self, ticker: str) -> tuple[str, str] | None:
        """(哪天, 怎么说)：到这份扫描那天为止，这只票最近一次拆股 / 合股。scanner 只检查有默认区间
        的票，其余的靠取报价时顺便看到的那份。扫描那天还没拆的不算：那时的价和价值区对得上。"""
        found = []
        m = SPLIT_RE.search((self.results.get(ticker) or {}).get("zone_invalid") or "")
        if m:
            found.append((m.group(1), m.group(0)))
        s = mobile_quotes.known_split(ticker)
        if s and s["day"] <= ((self.scan or {}).get("generated_et") or "")[:10]:
            found.append((s["day"], f"{mobile_quotes.split_label(s)} @ {s['day']}"))
        return max(found) if found else None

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

    def at(self, scan: dict) -> "Ctx":
        """同一个人、同样的名单和价值区，对着另一份（留下来的）扫描看。算动态的历史用；
        PE 表不带（动态用不到，逐票查表又慢）。"""
        c = copy.copy(self)
        c.scan = scan
        c.results = {r.get("symbol"): r for r in scan.get("results") or []}
        c.pe = None
        return c

    def watchlist(self) -> dict:
        return {"scan": scan_meta(self.scan), "custom": self.custom,
                "rows": [self.row(t) for t in self.tickers]}


SPLIT_RE = re.compile(r"[^（(]*@ (\d{4}-\d{2}-\d{2})")     # "拆股 3:1 @ 2026-11-05"


def before_split(zone: dict, day: str) -> bool:
    """这个价值区是不是 day（拆股生效日）以前定的。没标日期的当作是。"""
    return str(zone.get("asof") or "") < day


def snapshot_row(row: dict) -> dict | None:
    """推送轮询记的那一小份：这只票按这个用户的价值区的状态和位置。这次没取到行情的返回 None ——
    「数据不足」不是行情变化，记进去的话当天和恢复那天各推一条假的，真跌破下沿反而比不出来。

    价值区是拆股前填的：位置和价值区标签都不作数，只留不看价值区的那部分状态。"""
    if row["close"] is None or row["state"] in (None, "NO_DATA"):
        return None
    if (row["zone"] or {}).get("split"):
        return {"state": base_state(row["state"]), "where": None}
    return {"state": row["state"], "where": (row["zone_pos"] or {}).get("where")}


def resnapshot(ctx: Ctx, ticker: str) -> None:
    """用户改了一只票的价值区之后，把推送快照里这只票对齐到新区间。

    不对齐的话，下一次尾盘会把「区间变了导致的标签变化」当成行情变化推出去。
    最近一份不是尾盘扫描（状态是盘中价算的）、或者那份里没取到它的行情时，直接删掉这一行：
    下次尾盘只重新记，不报。"""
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


def insider_keys(ctx: Ctx, ticker: str) -> list[str]:
    """窗口里每一笔内部人买入的编号，最近申报的在前；没有买入 = []。

    编号用「谁、哪天买的、那天的第几笔」：修正申报（4/A）换了申报号，说的还是同一笔；同一天的买入
    分两份申报先后到，后到的是新的一笔。不用汇总的笔数和人数：老的一笔滚出 180 天窗口，笔数变少，
    看着就像又有人买了。
    扫描里没有逐笔明细时（升级前留下的动态历史）退回笔数和人数。"""
    ins = (ctx.results.get(ticker) or {}).get("insider") or {}
    s = ins.get("summary") or {}
    if not s.get("n"):
        return []
    try:
        day = date.fromisoformat(((ctx.scan or {}).get("generated_et") or "")[:10])
        start = (day - timedelta(days=s["window_days"])).isoformat()
    except (KeyError, TypeError, ValueError):
        start = ""
    buys = [b for b in ins.get("buys") or [] if b.get("owner_key") and (b.get("date") or "") >= start]
    buys.sort(key=lambda b: (b.get("filed") or "", b["date"], str(b["owner_key"])))
    keys: list[str] = []
    nth: dict[str, int] = {}
    for b in buys:
        k = f"insider:{ticker}:{b['owner_key']}:{b['date']}"
        nth[k] = nth.get(k, 0) + 1
        keys.append(f"{k}:{nth[k]}")
    return keys[::-1] or [insider_count_key(ctx, ticker)]


def insider_count_key(ctx: Ctx, ticker: str) -> str:
    """2026-12 以前的编号（笔数 + 人数）。只用来认出升级前报过的，免得换编号那天整批重推一遍；
    推送账本和动态历史里都没有旧编号之后（部署满 90 天）可以删。"""
    s = ((ctx.results.get(ticker) or {}).get("insider") or {}).get("summary") or {}
    return f"insider:{ticker}:{s.get('n')}:{s.get('n_buyers')}"


def usd_short(v: float) -> str:
    """25100 → $25K，2.5e6 → $2.5M。scanner 从 2.5 万美元起收，全按百万写的话小的都成了 $0.0M。"""
    if v >= 999_500_000:
        return f"${v / 1e9:.2f}B"
    if v >= 999_500:
        return f"${v / 1e6:.1f}M"
    return f"${v / 1e3:.0f}K" if v >= 1000 else f"${v:.0f}"


def state_focus(state: str | None) -> str | None:
    """状态变化要看个股页的哪张卡片：和价值区有关的看价值区；别的状态和它的说明就在页面顶部。"""
    return "zone" if state in ZONE_STATES else None


def feed_items(ctx: Ctx) -> list[dict]:
    """最近一份扫描里和这个用户名单有关的事。不存历史：换一份扫描就换一批。

    focus 是点开以后要滚到个股页的哪张卡片（取值见 docs/mobile-api.md「推送」）；要看的就在页面
    顶部的（财报日、除息日、多数状态）是 None。推送用的也是它。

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
            ident=None, focus=None):
        # id 对同一件事要跨扫描不变 —— 推送靠它判断「这件事报过没有」
        items.append({"id": ident or f"{kind}:{ticker}:{day}:{key}", "kind": kind,
                      "ticker": ticker, "date": day, "title": title, "detail": detail,
                      "tier": tier, "url": url, "focus": focus})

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
            add("stop", t, day, "收盘跌破 20 日线，右侧状态结束", tier="urgent",
                focus="tech")
        elif closing and prev and cur:
            by_default = bool(zone) and zone["source"] == "default"
            changed = (prev != cur) if by_default else (base_state(prev) != base_state(cur))
            if changed:
                shown_prev = prev if by_default else base_state(prev)
                add("state", t, day, f"{label(shown_prev, shown_prev)} → {label(cur, cur)}",
                    tier="important" if cur in ZONE_STATES + RIGHT_SIDE else "headline",
                    focus=state_focus(cur))

        if zone and zone.get("split"):
            add("floor", t, day, f"价值区是拆股前填的（{zone['split']}），请重新设",
                detail=f"价值区 {zone['lo']:g}–{zone['hi']:g}", tier="important",
                ident=f"floor:{t}:split:{zone['split']}", focus="zone")
        elif row["below_floor"]:
            add("floor", t, day, f"低于价值区下沿 {-row['zone_pos']['pct']:.0f}%",
                detail=f"价值区 {zone['lo']:g}–{zone['hi']:g}"
                       f"（{'自己填的' if zone['source'] == 'user' else '默认'}）",
                tier="important", focus="zone")

        for e in (res.get("8k") or {}).get("events", []):
            labels = " · ".join(f"{i} {n}".strip() for i, n, _l in e.get("labels", []))
            add("filing", t, e.get("filed") or day, f"{e.get('form') or '申报'}：{labels}",
                detail=e.get("snippet"), tier=e.get("tier") or "headline", url=e.get("url"),
                key=e.get("url") or labels, focus="events")

        ins = (res.get("insider") or {}).get("summary") or {}
        if ins.get("n"):
            value = ins.get("value")
            add("insider", t, day,
                f"近 {ins.get('window_days')} 天 {ins.get('n_buyers')} 名内部人买入"
                + (f"，合计 {usd_short(value)}" if value else ""),
                tier="important" if ins.get("cluster") else "headline",
                # 汇总是滚动窗口，天天都在；有新报上来的买入才算新的一件事
                ident=insider_keys(ctx, t)[0], focus="insider")

        if _soon(row["earnings"], today):
            add("earnings", t, row["earnings"], "财报")
        if _soon(row["exdiv"], today):
            add("exdiv", t, row["exdiv"], "除息日")

    # 先按日期新到旧，同一天里要紧的在前
    items.sort(key=lambda i: TIER_ORDER.get(i["tier"], 3))
    items.sort(key=lambda i: i["date"] or "", reverse=True)
    return items


CALENDAR_KINDS = ("earnings", "exdiv")


def _moved(item: dict, said: dict) -> bool:
    """这个财报日 / 除息日后来改了吗：那天之前最后一份取到日历的扫描说的是别的日期，就是改了。
    只看那天之前的：到了当天，Yahoo 可能已经换成下一季的日期，不算改期。"""
    if item["kind"] not in CALENDAR_KINDS:
        return False
    before = [d for gen, d in said.get((item["kind"], item["ticker"]), []) if gen < item["date"]]
    return bool(before) and before[-1] != item["date"]


FEED_HISTORY_MAX_ITEMS = 500    # 带历史的动态最多回这么多条（最新的），再多手机也翻不完


def feed_history(ctx: Ctx, days: int, *, now: float | None = None) -> tuple[list[dict], int | None]:
    """最近 days 天各份扫描里和这个用户名单有关的事，返回 (条目, 最早那份扫描的 Unix 秒)。
    条目不截断，截到 FEED_HISTORY_MAX_ITEMS 由接口做。

    每一份都拿这个人**现在**的名单和**现在**的价值区重算（留下来的扫描里没有用户的东西）：
    刚加进名单的票马上能看到它前几天的事，删掉的票不再出现；改过价值区的话，「低于下沿」和
    状态变化按新区间重判，和当时推送里说的可能不一样。
    同一件事（id 一样）在好几份扫描里都有时只留最早那次：ts / scan 就是它第一次出现的那份。
    财报 / 除息改了日期的，只留改过以后的那个。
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
    buys: set[str] = set()          # 前面各份扫描里见过的每一笔内部人买入
    said: dict[tuple[str, str], list[tuple[str, str]]] = {}     # (哪类, 代码) -> [(扫描日, 说的日期)]
    for snap in scans:
        at = ctx.at(snap)
        gen = (snap.get("generated_et") or "")[:10]
        for r in snap["results"]:
            for kind in CALENDAR_KINDS:
                if r.get(kind):             # 空的是没取到，不是取消
                    said.setdefault((kind, r.get("symbol")), []).append((gen, r[kind]))
        for item in feed_items(at):
            if item["kind"] == "insider":
                # 要看所有笔，不能只看排第一的：老的一笔被修正申报后会排到最前，编号就换了
                keys = insider_keys(at, item["ticker"])
                new = [k for k in keys if k not in buys]
                # 一笔都没见过、旧编号见过：前一份是升级前留下的，说的是同一件事
                upgraded = len(new) == len(keys) and insider_count_key(at, item["ticker"]) in buys
                buys.update(keys)
                if not new or upgraded:
                    continue
                item = {**item, "id": new[0]}
            seen.setdefault(item["id"], {**item, "ts": snap["ts"], "scan": snap.get("generated_et")})
    items = [i for i in seen.values() if not _moved(i, said)]
    # 和 feed_items 一个排法：日期新到旧，同一天里要紧的在前；再相同的，后出现的在前
    items.sort(key=lambda i: i["ts"], reverse=True)
    items.sort(key=lambda i: TIER_ORDER.get(i["tier"], 3))
    items.sort(key=lambda i: i["date"] or "", reverse=True)
    return items, (scans[0]["ts"] if scans else None)


# --------------------------------------------------------------------------
# 个股卡片
# --------------------------------------------------------------------------

def card(ctx: Ctx, ticker: str) -> dict:
    res = ctx.results.get(ticker)
    tech = (res or {}).get("tech") or {}
    # 申报和内部人直接从这只票的结果里取：手机用户自己加的票在 extra_results 里，
    # scanner_block 只认主名单的 results
    ev = tc.events_block(res) if res else {}
    v = valuation(ctx.pe, ticker)
    return {
        "ticker": ticker,
        "scan": scan_meta(ctx.scan),
        "in_watchlist": ticker in ctx.tickers,
        "row": ctx.row(ticker),
        "default_zone": ctx.default_zone(ticker),
        # scanner 检出拆股后默认区间作废的原因，如 "拆股 3:1 @ 2026-11-05"
        "zone_invalid": (res or {}).get("zone_invalid"),
        "tech": ({k: tech.get(k) for k in ("sma20", "sma200", "vs_sma20_pct", "vs_sma200_pct",
                                            "from_52w_high_pct")} if res else None),
        "valuation": v,
        "events": ev.get("events") or [],
        # app 只有这一个地方说明「为什么是空的」，前面固定写着「这次没取到：」，所以没查的、
        # 查不了的也放在这里 —— 空着的话它会显示「没有」
        "events_error": ev.get("events_error") or ev.get("events_note"),
        "insider": ev.get("insider"),
        "insider_error": ev.get("insider_error") or ev.get("insider_note"),
        "vp": tc._vp(tech.get("vp")),
    }
