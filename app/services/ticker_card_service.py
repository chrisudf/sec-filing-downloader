# -*- coding: utf-8 -*-
"""单票页顶部的"一只票一页"卡片：把散在四处的信息按票拼成一张。

GET /api/ticker_card/{ticker}

  - 估值：watchlist PE 分位批量表（reports/pe_rank 最近一份）里这只票那一行
  - scanner：watchlist-scanner 最近一份开盘/尾盘报告的 JSON（状态、价值区、财报 /
    除息、近 7 天 8-K 与增发、内部人汇总），价值区取自 watchlist.toml
  - 持仓：ibkr-portfolio 的持仓快照（U*.json，两户合计），只在配了 IBKR_DIR 时读

只读文件、不联网，每一块都带自己的数据日期；缺一块就标"没有"，不影响别的块。
顶上一行"状态"由模板拼出来（同一个数只取自一个来源，不另算）——Howl 那种同一个
PE 两页两个数、结论停在几周前的毛病，靠这两条避免。

部署：容器里 /watchlist-scanner 已只读挂载（compose）；持仓目录另挂到 /ibkr。
本机开发时两者默认就是同级目录 ../watchlist-scanner 和 ../ibkr-portfolio/uploads。
"""
from __future__ import annotations

import glob
import json
import math
import os
import re
import tomllib
from datetime import date, datetime
from pathlib import Path

from fastapi import APIRouter

from app.core import symbol_dir
from app.core.common import validate_ticker
from app.services import pe_rank_service

ROOT = Path(__file__).resolve().parents[2]
SCANNER_DIR = Path(os.environ.get("SCANNER_DIR") or ROOT.parent / "watchlist-scanner")
_DEV_IBKR = ROOT.parent / "ibkr-portfolio" / "uploads"
IBKR_DIR = os.environ.get("IBKR_DIR") or (str(_DEV_IBKR) if _DEV_IBKR.is_dir() else "")

router = APIRouter()

# 与 watchlist-scanner 的 STATE_LABEL 同一套叫法
STATE_LABEL = {
    "UPTREND": "趋势上方", "PULLBACK": "回调中(20日线下)",
    "NEAR_ZONE": "接近价值区", "LEFT_ZONE": "价值区内(左侧)",
    "CONFIRMED": "右侧确认", "TREND": "右侧持仓(跟踪20日线)",
    "NO_DATA": "数据不足",
}
TIER_MARK = {"urgent": "🔴", "important": "🟠", "headline": "⚪"}


def _sym(s) -> str:
    """分级股的写法统一成横线：BRK.B（网页输入）、BRK B（IBKR）、BRK-B（PE 表、scanner）是同一只。"""
    return re.sub(r"[.\s/]+", "-", str(s or "").strip().upper())


def _read_json(p: Path) -> dict | None:
    try:
        return json.loads(p.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def _js_round(x: float) -> int:
    """与 JavaScript Math.round 同口径 (x.5 一律进位)。Python round 是银行家舍入,
    34.5 会得 34, 而 Watchlist 页显示 P35。"""
    return math.floor(x + 0.5)


def _pct(r: float | None) -> str:
    """pe_rank 的 r10/r5/r3 已经是 0-100 的分位 (同 watchlist.js 的 P${Math.round(v)})。"""
    return f"P{_js_round(r)}" if r is not None else "—"


# --------------------------------------------------------------------------
# 估值 (PE 批量表)
# --------------------------------------------------------------------------

def valuation_block(ticker: str, out_dir: Path | None = None) -> dict | None:
    f = pe_rank_service.latest_file(out_dir)
    return valuation_from(_read_json(f) if f else None, ticker)


NOT_IN_TABLE = "不在 watchlist PE 表里"


def _p3(p3: dict, k: str):
    """近 3 年分位点：读文件来的 JSON 键是 "10"，内存里的是 10。"""
    v = p3.get(k)
    return p3.get(int(k)) if v is None else v


def _stale(m: dict, px_date) -> str | None:
    """这组读数停在哪天；说的是现在就返回 None。同 pe_rank.stale_since：当前 TTM 窗口被剔、
    又没有拿最新窗口 × 当天收盘还原过的，都算停住的 (旧结果没有 fresh 的当作现在的)。"""
    if m.get("fresh") is not False:
        return None
    asof = m["onetime"].get("asof") if m.get("onetime") else m.get("date")
    return None if asof is None or str(asof) == str(px_date) else str(asof)


def valuation_from(d: dict | None, ticker: str) -> dict | None:
    """已读进来的 PE 批量表 -> 这只票的估值块 (手机接口一次读表、逐票取行)。"""
    if not d:
        return None
    row = next((r for r in d.get("rows", []) if r.get("ticker") == ticker), None)
    if row is None:
        return {"asof": d.get("asof"), "missing": NOT_IN_TABLE}
    if row.get("skip"):
        return {"asof": d.get("asof"), "missing": row["skip"]}
    g = row.get("gaap") or {}
    # 有一次性项时表里整组换成还原口径 (watchlist.js: ot ? ot.clean[k] : gaap[k])。
    # 还原后转亏 (pe 为 None) 或还原分布缺失时就是空, 不能退回 GAAP 的数
    one = g.get("onetime")
    fwd = row.get("fwd") or {}
    if one:
        clean = one.get("clean") or {}
        ttm_pe, src = one.get("pe"), clean
    else:
        ttm_pe, src = g.get("pe"), g
    p3 = src.get("p3")
    # PE 停在旧日期 (当前窗口被剔)：这里没有地方标 †，几个月甚至几年前的数会被当成现在的，所以给空，
    # 日期放 ttm_stale。近 3 年带是历史分布，不受影响
    loss_end = g.get("loss_end")            # 最近四季合计亏损：表里 PE 和分位本来就是空的
    stale = None if loss_end else _stale(g, row.get("px_date"))
    if stale:
        ttm_pe, src, one = None, {}, None
    why = []
    if loss_end:
        why.append(f"最近四季（至 {loss_end}）合计亏损，没有 TTM PE")
    elif stale:
        why.append(f"没有当前的 TTM PE：最近四季亏损、含一次性大额项目、接近零或数据不全，上一次有效是 {stale}")
    ps = row.get("ps") or {}
    if "err" in ps or _stale(ps, row.get("px_date")):
        ps = {}
    return {
        # 行自己带 asof 的是从另一份文件并进来的（手机用户加的票），日期可能和主表不同
        "asof": row.get("asof") or d.get("asof"),
        "px_date": row.get("px_date"), "close": row.get("close"),
        "ttm_pe": ttm_pe,
        "ttm_clean": bool(one),
        # 最近四季合计亏损，或扣掉一次性项后是亏损 (ttm_clean)
        "ttm_loss": bool(loss_end) or (bool(one) and ttm_pe is None),
        "ttm_stale": stale,
        "r10": src.get("r10"), "r5": src.get("r5"), "r3": src.get("r3"),
        # 近 3 年 PE 的 P10 / P50 / P90（倍数，可直接乘 EPS 算价格）；JSON 里键是字符串
        "p3": {k: _p3(p3, k) for k in ("10", "50", "90")} if p3 else None,
        "fy1_pe": fwd.get("fy1_pe"), "fy2_pe": fwd.get("fy2_pe"),
        # 未来 12 个月 PE（本财年 / 下财年按剩余月份加权）、EPS 增速（下财年 ÷ 本财年 − 1）
        # 本财年预期含一次性项（pe_rank.fy1_onetime，AMZN 2026）：growth 给扣除后的，原值在 growth_onetime
        "ntm_pe": fwd.get("ntm_pe"),
        "growth": (fwd["fy1_onetime"].get("growth_adj") if fwd.get("fy1_onetime")
                   else fwd.get("growth")),
        "growth_onetime": ({"raw": fwd.get("growth"), "fy1_adj": fwd["fy1_onetime"].get("fy1_adj"),
                            "ps": fwd["fy1_onetime"].get("ps")} if fwd.get("fy1_onetime") else None),
        "fy1_suspect": bool(fwd.get("fy1_suspect")),
        "fy2_down": bool(fwd.get("fy2_down")),
        # 增速高、TTM 分位低：分位低来自分母变大，不是历史级别的便宜
        "hg_low": bool(fwd.get("hg_low")),
        "ps": ps.get("pe"),
        "ps_r10": ps.get("r10"),
        "fy2_lo": fwd.get("fy2_pe_lo"), "fy2_hi": fwd.get("fy2_pe_hi"),
        "fy_labels": row.get("fy_labels"),
        "rev": row.get("rev"),
        # 这次没取到数、沿用上一份的行（pe_rank.carry_over）：asof 是那天的日期，再说一句为什么
        "notes": ([f"最近一次没取到数（{row['carried']}），这些是 {row.get('asof')} 算的"]
                  if row.get("carried") else []) + why + (row.get("notes") or []),
    }


# --------------------------------------------------------------------------
# scanner (最近一份开盘/尾盘报告)
# --------------------------------------------------------------------------

def _latest_scan(scanner_dir: Path) -> dict | None:
    """latest-open / latest-close 里较新的那份。正式扫描优先; 一份都没有时 (本机开发)
    才退到 -manual, 并标 manual=True。"""
    for suffix in ("", "-manual"):
        best = None
        for mode in ("close", "open"):
            d = _read_json(scanner_dir / "reports" / f"latest-{mode}{suffix}.json")
            if d and (best is None or d.get("generated_et", "") > best.get("generated_et", "")):
                best = d
        if best:
            return {**best, "manual": bool(suffix)}
    return None


def _zone(scanner_dir: Path, ticker: str) -> list | None:
    try:
        cfg = tomllib.loads((scanner_dir / "watchlist.toml").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    t = {k.upper(): v for k, v in cfg.get("tickers", {}).items()}.get(ticker) or {}
    return t.get("value_zone")


def scanner_block(ticker: str, scanner_dir: Path | None = None) -> dict | None:
    sdir = scanner_dir or SCANNER_DIR
    d = _latest_scan(sdir)
    if not d:
        return None
    r = next((x for x in d.get("results", []) if x.get("symbol") == ticker), None)
    if r is None:
        return {"generated_et": d.get("generated_et"), "mode": d.get("mode"),
                "missing": "不在 scanner 的 watchlist 里"}
    tech = r.get("tech") or {}
    return {
        "generated_et": d.get("generated_et"), "mode": d.get("mode"),
        "manual": d.get("manual", False),
        "state": r.get("state"), "state_label": STATE_LABEL.get(r.get("state"), r.get("state")),
        "state_since": r.get("state_since"),
        "close": tech.get("close"), "as_of": tech.get("as_of"),
        "change_pct": tech.get("change_pct"), "vs_sma20_pct": tech.get("vs_sma20_pct"),
        "vs_sma200_pct": tech.get("vs_sma200_pct"),
        "from_52w_high_pct": tech.get("from_52w_high_pct"),
        "zone": _zone(sdir, ticker), "zone_dist_pct": r.get("zone_dist_pct"),
        "below_floor": bool(r.get("below_floor")),
        "earnings": r.get("earnings") or None, "exdiv": r.get("exdiv"),
        **events_block(r),
        "notes": r.get("notes") or [],
        "has_ticket": bool(r.get("csp") or r.get("leap") or r.get("spread")),
        "vp": _vp(tech.get("vp")),
    }


NOT_CHECKED = "自己加的票只查看的人最多的前 40 只，这只没轮到"      # 40 = scanner extras.EVENTS_TOP


def _no_filings(ticker: str) -> bool:
    """ETF、指数、加密货币: 没有 8-K 和内部人这回事。认不出来的 (代码目录没加载) 当作有。"""
    return (ticker.startswith("^") or ticker.endswith("-USD")
            or bool((symbol_dir.lookup(ticker) or {}).get("etf")))


def events_block(r: dict) -> dict:
    """一条 scanner 结果里的申报和内部人买入 -> 卡片上那两块。主名单的票和手机用户
    自己加的票 (extra_results) 是同一个形状, 都从这里出。

    空的要说清是哪一种: events_error 是取数失败; events_note 是这次没查 / 查不了 (外国发行人交的
    6-K 不在这里); 两个都没有才是真没有。ETF 和指数本来就没有这两样, 不算失败。"""
    k8, insider = r.get("8k") or {}, r.get("insider") or {}
    ins = insider.get("summary") or {}
    fund = _no_filings(r.get("symbol") or "")

    def unchecked(key):         # scanner 给没查的票明确写 None
        return not fund and r.get("extra") and key in r and r[key] is None
    note = (NOT_CHECKED if unchecked("8k")
            else "外国发行人，交的是 6-K，这里只看 8-K 和增发"
            if k8.get("foreign") and not k8.get("events") and not k8.get("error") else None)
    return {
        "events": [{"tier": e.get("tier"), "mark": TIER_MARK.get(e.get("tier"), ""),
                    "form": e.get("form"), "filed": e.get("filed"),
                    "labels": " · ".join(f"{i} {n}".strip() for i, n, _l in e.get("labels", [])),
                    "snippet": e.get("snippet"), "url": e.get("url")}
                   for e in k8.get("events", [])],
        "events_error": None if fund else k8.get("error"),
        "events_note": note,
        "insider_error": (None if fund else insider.get("error")
                          or (NOT_CHECKED if unchecked("insider") else None)),
        "insider": ({"n": ins.get("n"), "n_buyers": ins.get("n_buyers"),
                     "value": ins.get("value"), "avg_price": ins.get("avg_price"),
                     "cluster": ins.get("cluster"), "window_days": ins.get("window_days")}
                    if ins.get("n") else None),
    }


VP_KEYS = ("bars", "partial", "start", "end", "low", "high", "poc", "val", "vah",
           "position", "close", "dense_below", "dense_above", "shares")


def _vp(vp) -> dict | None:
    """scanner 的 3/6/12 个月成交量分布 (volprofile.py) 原样转给前端画小直方图;
    旧报告没有这个字段就是 None, 卡片不画这一行。"""
    if not isinstance(vp, dict):
        return None
    out = {w: {k: p.get(k) for k in VP_KEYS} for w, p in vp.items()
           if w in ("3M", "6M", "12M") and isinstance(p, dict) and p.get("shares")}
    return out or None


# --------------------------------------------------------------------------
# 持仓 (ibkr-portfolio 快照)
# --------------------------------------------------------------------------

_MONTHS = ("january", "february", "march", "april", "may", "june", "july", "august",
           "september", "october", "november", "december")
STALE_HOLDINGS_DAYS = 3        # 两户的报表日期差超过这么多天才提（隔个周末是正常的）


def _statement_date(d: dict) -> str | None:
    """快照自己的报表日期。文件时间不算数：从服务器拉一次，两份都会变成拉取那一刻。
    和 ibkr-portfolio 的 parser/snapshots.py::_as_of_date 同一套取法。"""
    hist = d.get("nav_history") or []
    if hist and hist[-1].get("date"):
        return hist[-1]["date"]
    period = (d.get("statement") or {}).get("Period") or ""
    iso = re.findall(r"\d{4}-\d{2}-\d{2}", period)
    if iso:
        return max(iso)
    for mon, day, year in reversed(re.findall(r"([A-Za-z]+)\s+(\d{1,2}),\s*(\d{4})", period)):
        if mon.lower() in _MONTHS:
            return f"{year}-{_MONTHS.index(mon.lower()) + 1:02d}-{int(day):02d}"
    return None


def holdings_block(ticker: str, ibkr_dir: str | None = None) -> dict | None:
    """两户合计的正股和这只票的期权; 没配目录 = None (页面显示"没有, 未配置")。"""
    folder = IBKR_DIR if ibkr_dir is None else ibkr_dir
    if not folder:
        return None
    files = sorted(glob.glob(os.path.join(folder, "U*.json")))
    if not files:
        return {"error": "持仓快照目录里没有 U*.json"}
    shares, cost, opts, days = 0.0, 0.0, {}, []
    try:
        for f in files:
            d = json.loads(Path(f).read_text(encoding="utf-8"))
            for s in d.get("stocks") or []:
                if _sym(s.get("symbol")) == ticker:
                    shares += float(s.get("quantity") or 0)
                    cost += float(s.get("cost_basis") or 0)
            for o in d.get("options") or []:
                if _sym(o.get("underlying")) == ticker:
                    k = (o["expiry"], float(o["strike"]), o["right"])
                    opts[k] = opts.get(k, 0.0) + float(o["quantity"])
            days.append(_statement_date(d))
        # 有一户说不出日期，合计就没有日期可写
        old, new = (min(days), max(days)) if all(days) else (None, None)
        lag = (date.fromisoformat(new) - date.fromisoformat(old)).days if old else 0
        # 到期日转换也在 try 里: 生成器若留到外面 sorted 才求值, 一个坏日期就是 500
        options = sorted(
            [{"expiry": datetime.strptime(e, "%d%b%y").date().isoformat(), "strike": k,
              "right": r, "qty": q} for (e, k, r), q in opts.items() if q],
            key=lambda o: (o["expiry"], o["strike"]))
    except (OSError, ValueError, KeyError, TypeError) as e:
        return {"error": f"持仓快照读取失败: {type(e).__name__}"}
    # 合计只能新到最旧的那一户
    return {"asof": old, "newer": new if lag > STALE_HOLDINGS_DAYS else None, "shares": shares or None,
            "avg_cost": (cost / shares) if shares else None, "options": options}


# --------------------------------------------------------------------------
# 顶上一行
# --------------------------------------------------------------------------

def status_line(v: dict | None, s: dict | None, h: dict | None) -> str:
    """模板拼一行: 估值 · 价值区 · 状态 · 财报 / 除息 · 持仓。缺的块不出。"""
    bits = []
    if v and not v.get("missing"):
        if v.get("fy2_pe"):
            bits.append(f"下财年 PE {v['fy2_pe']:.1f}x")
        if v.get("ttm_pe"):
            bits.append(f"TTM {v['ttm_pe']:.1f}x（10 年 {_pct(v.get('r10'))}）")
    if s and not s.get("missing"):
        z = s.get("zone")
        zone_said = False
        if z and s.get("zone_dist_pct") is not None:
            dist = s["zone_dist_pct"]       # 相对价值区上沿
            if s.get("below_floor") and s.get("close"):
                bits.append(f"破价值区下沿 {(s['close'] / z[0] - 1) * 100:.0f}%")
            elif dist > 0:
                bits.append(f"价值区上方 +{dist:.0f}%")
            else:
                bits.append("价值区内")
            zone_said = True
        # 价值区那一项已经说了位置, 状态是"接近 / 价值区内"时不再重复
        if s.get("state_label") and not (zone_said and s.get("state") in ("LEFT_ZONE", "NEAR_ZONE")):
            bits.append(s["state_label"])
        if s.get("earnings"):
            bits.append(f"财报 {s['earnings'][5:]}")
        if s.get("exdiv"):
            bits.append(f"除息 {s['exdiv'][5:]}")
    if h and not h.get("error"):
        if h.get("shares"):
            bits.append(f"持股 {h['shares']:g}")
        puts = sum(-o["qty"] for o in h["options"] if o["right"] == "P" and o["qty"] < 0)
        calls = sum(-o["qty"] for o in h["options"] if o["right"] == "C" and o["qty"] < 0)
        if puts:
            bits.append(f"卖 put {puts:g} 张")
        if calls:
            bits.append(f"卖 call {calls:g} 张")
        for right, name in (("C", "买 call"), ("P", "买 put")):
            n = sum(o["qty"] for o in h["options"] if o["right"] == right and o["qty"] > 0)
            if n:
                bits.append(f"{name} {n:g} 张")
    return " · ".join(bits)


def build_card(ticker: str, *, pe_dir: Path | None = None, scanner_dir: Path | None = None,
               ibkr_dir: str | None = None) -> dict:
    ticker = _sym(ticker)
    v = valuation_block(ticker, pe_dir)
    s = scanner_block(ticker, scanner_dir)
    h = holdings_block(ticker, ibkr_dir)
    return {"ticker": ticker, "status": status_line(v, s, h),
            "valuation": v, "scanner": s, "holdings": h}


@router.get("/api/ticker_card/{ticker}")
async def ticker_card(ticker: str):
    return build_card(validate_ticker(ticker))
