# -*- coding: utf-8 -*-
"""财报速看里的板块拆分：营收和营业利润由哪几块组成、各占多少、和去年比。

两个来源，谁有利润用谁：
- 新闻稿：模型填、earnings_extract 核对过的 segments。有的公司当晚就给板块利润（MSFT），
  有的只给营收（NVDA），有的只有净销售额 / 会员费（COST）。
- 10-Q：公司自己在 XBRL 里标好的经营分部，不用模型。新闻稿没给利润的，等它到了再补。

板块没有免费的一致预期，所以这里只和去年同期比，不说超没超预期。
"""
from __future__ import annotations

import xml.etree.ElementTree as ET
from datetime import date

import httpx

from app.core.zh_labels import _member_label
from app.services import earnings_extract as fx
from valuation import fetch_segments as fs

_AXIS = "StatementBusinessSegmentsAxis"
_OPERATING = {"ConsolidationItemsAxis": "OperatingSegmentsMember"}
_PROFIT = "OperatingIncomeLoss"
_KEYS = ("revenue", "revenue_year_ago", "operating_income", "operating_income_year_ago")


# ---------------------------------------------------------------- 10-Q 的 XBRL

def parse(xml: bytes, period_end: str) -> list[dict]:
    """一份 10-Q 里本季各经营分部的营收和营业利润（连同去年同期）。凑不成一套返回 []。

    要求：每个分部营收和利润都有，营收加起来等于总营收（差 2% 以内）。缺一块、
    或者带内部往来的，占比会错，不用。"""
    root = ET.fromstring(xml)
    end = date.fromisoformat(period_end)
    contexts: dict[str, tuple[bool, dict]] = {}          # id -> (是不是本期, 维度)
    for ctx in root.iter(f"{{{fs.XBRLI}}}context"):
        s, e = (ctx.find(f"{{{fs.XBRLI}}}period/{{{fs.XBRLI}}}{n}") for n in ("startDate", "endDate"))
        if s is None or e is None or next(ctx.iter(f"{{{fs.XBRLDI}}}typedMember"), None) is not None:
            continue
        start, stop = fs._iso(s.text or ""), fs._iso(e.text or "")
        try:
            if not fs.is_quarter(start, stop):
                continue
            ago = (end - date.fromisoformat(stop)).days
        except ValueError:
            continue
        if ago == 0 or 350 <= ago <= 380:
            contexts[ctx.get("id")] = (ago == 0, {
                fs._local(m.get("dimension", "")): fs._local((m.text or "").strip())
                for m in ctx.iter(f"{{{fs.XBRLDI}}}explicitMember")})

    # (概念, 是不是本期) -> {分部: 值}；不带维度的是全公司合计
    by: dict[tuple[str, bool], dict[str, float]] = {}
    totals: dict[tuple[str, bool], float] = {}
    for concept, cref, val in fs._fact_items(root):
        if cref not in contexts or (concept != _PROFIT and concept not in fs.REVENUE_LOCALNAMES):
            continue
        current, dims = contexts[cref]
        if not dims:
            totals[(concept, current)] = val
        elif _AXIS in dims and {k: v for k, v in dims.items() if k != _AXIS} in ({}, _OPERATING):
            by.setdefault((concept, current), {})[dims[_AXIS]] = val

    profit, profit_ya = by.get((_PROFIT, True), {}), by.get((_PROFIT, False), {})
    total = next((totals[(c, True)] for c in fs.TOPLINE_PRIORITY if (c, True) in totals), None)
    for concept in fs.REVENUE_LOCALNAMES:
        rev, rev_ya = by.get((concept, True), {}), by.get((concept, False), {})
        if len(rev) < 2 or not set(rev) <= set(profit):
            continue
        if not fx._close(sum(rev.values()), total, fx.SEGMENT_SUM_PCT):
            continue
        return [{"key": m, "label": _member_label(m), "revenue": v, "revenue_year_ago": rev_ya.get(m),
                 "operating_income": profit[m], "operating_income_year_ago": profit_ya.get(m)}
                for m, v in rev.items()]
    return []


def fetch(email: str, cik: int, accession: str, period_end: str) -> list[dict]:
    """取一份 10-Q 的 XBRL 解析出来。同步函数，放线程里跑。取不到抛异常，太大的当没有。"""
    with httpx.Client(headers=fs._headers(email), timeout=60, follow_redirects=True) as client:
        xml = fs._fetch_instance(client, cik, accession)
    return parse(xml, period_end) if xml else []


# ---------------------------------------------------------------- 给 app 画的表

def _press(clean: dict) -> list[dict]:
    return [{"key": s["name"], "label": s["label"], **{k: fx._val(s.get(k)) for k in _KEYS}}
            for s in clean.get("segments") or []]


def has_profit(clean: dict) -> bool:
    rows = _press(clean)
    return bool(rows) and all(r["operating_income"] is not None for r in rows)


def _shares(rows: list[dict], key: str) -> list[float | None]:
    """各占多少（百分比）。有亏损的板块时占比没有意义，不算。"""
    vals = [r[key] for r in rows]
    if any(v is None or v < 0 for v in vals) or not sum(vals):
        return [None] * len(rows)
    return [v / sum(vals) * 100 for v in vals]


def _yoy(now: float | None, before: float | None, losses: bool = False) -> str | None:
    """同比。利润从亏转盈、或者一直亏，百分比读不懂，直接说。"""
    if now is None or before is None or not before:
        return None
    if losses and (now < 0 or before < 0):
        return ("扭亏" if now >= 0 else "转亏" if before >= 0
                else "亏损收窄" if now > before else "亏损扩大" if now < before else "亏损持平")
    return fx.fmt_pct(fx._pct(now, before))


def table(clean: dict, tenq: dict | None) -> dict | None:
    """给 app 的板块表：数字都排好版，占比另给数值（画条用）。两个来源都没有返回 None。"""
    rows, source = _press(clean), "新闻稿"
    if not has_profit(clean) and (tenq or {}).get("rows"):
        rows, source = tenq["rows"], "10-Q"
    if len(rows) < 2:
        return None
    ccy = clean.get("currency") or "USD"
    rows = sorted(rows, key=lambda r: -r["revenue"])
    rev, profit = _shares(rows, "revenue"), _shares(rows, "operating_income")
    out = []
    for r, rev_share, profit_share in zip(rows, rev, profit):
        op, op_ya = r["operating_income"], r["operating_income_year_ago"]
        margin = op / r["revenue"] * 100 if op is not None and r["revenue"] else None
        before = (op_ya / r["revenue_year_ago"] * 100
                  if margin is not None and op_ya is not None and r["revenue_year_ago"] else None)
        out.append({
            "key": r["key"], "label": r["label"],
            "revenue": fx.fmt_money(r["revenue"], ccy), "revenue_share": rev_share,
            "revenue_yoy": _yoy(r["revenue"], r["revenue_year_ago"]),
            "profit": None if op is None else fx.fmt_money(op, ccy), "profit_share": profit_share,
            "profit_yoy": _yoy(op, op_ya, losses=True),
            "margin": None if margin is None else f"{margin:.1f}%",
            "margin_change": None if before is None else f"{margin - before:+.1f} 个百分点"})
    return {"source": source, "rows": out, "note": _note(clean, rows, profit, tenq)}


def _note(clean: dict, rows: list[dict], profit: list, tenq: dict | None) -> str:
    parts = []
    ops = [r["operating_income"] for r in rows]
    if any(v is None for v in ops):
        # 第四季度没有 10-Q，10-K 只给全年数；10-Q 已经看过、没拆出来的也别再说「等」
        waiting = tenq is None and not (clean.get("fiscal_period") or "").upper().startswith("Q4")
        parts.append("新闻稿没给板块利润" + ("，等 10-Q 出来会补上" if waiting else ""))
    elif any(v is None for v in profit):
        parts.append("有板块亏损，利润不算占比")
    else:
        total = fx._val(clean.get("operating_income_gaap"))
        if total is not None and not fx._close(sum(ops), total, fx.SEGMENT_SUM_PCT):
            parts.append("利润占比按各板块合计算，没分到板块的总部费用不在内")
    parts.append("板块没有公开的市场预期，只和去年同期比")
    return "；".join(parts) + "。"
