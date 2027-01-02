# -*- coding: utf-8 -*-
"""在手订单与预收款的补数：companyfacts 剥掉带维度的事实，缺的从各期申报里找回来。

GET /api/backlog/{ticker}?freq=quarterly|annual&years=N -> {"backlog": 同 /api/financials 的 backlog}
2027-01 扫 watchlist 发现：AMZN 的在手订单（2026-09 为 578B）和 ISRG 的（3.8B）挂在「预计确认
起始日」维度下，companyfacts 里分别停在 2020-06 和 2021-09；V 有三个季度只标在增值服务下；
MA 的预收款按资产负债表位置拆成两行、没有合计。申报由 fetch_segments 逐份解析并落盘缓存，
和分部营收图共用，不多下载。
"""
from __future__ import annotations

from datetime import date

from fastapi import APIRouter, Query

from app.core import edgar
from app.core.common import FREQ_PATTERN, YEARS_MAX, YEARS_MIN, validate_ticker
from app.services.financials_service import _backlog, _facts_and_info, _reshape
from app.services.segments_service import _segments_cached
from valuation.fetch_segments import RPO_START

router = APIRouter()

SCOPE_AXES = ({"ProductOrServiceAxis"}, {"StatementBusinessSegmentsAxis"})
LOCATION_AXES = ({"BalanceSheetLocationAxis"}, {"StatementOfFinancialPositionLocationBalanceAxis"})
SCOPE_NEAR_DAYS = 400   # 单一业务线的数只在附近有过不带维度的总额时才用


def rpo_total(rows: list[dict]) -> float | None:
    """一份申报里只挂「预计确认起始日」的在手订单总额；拿不准就 None。

    几个不同的数 = 按时间段拆开，不猜怎么加；确认期不超过 12 个月（或没披露）= 可能只是
    「未来一年那一块」（PANW 9.4B / 总额 21B）。纯函数。"""
    hit = [r for r in rows if r["kind"] == "rpo" and set(r["dims"]) == {RPO_START}]
    if len({r["value"] for r in hit}) != 1 or max(r["months"] or 0 for r in hit) <= 12:
        return None
    return hit[0]["value"]


def rpo_single_scope(rows: list[dict]) -> float | None:
    """整份申报的在手订单只标在一条业务线 / 一个分部下（V 的增值服务）。纯函数。"""
    hit = [r for r in rows if r["kind"] == "rpo"]
    ok = len(hit) == 1 and set(hit[0]["dims"]) in SCOPE_AXES
    return hit[0]["value"] if ok else None


def liability_total(rows: list[dict]) -> float | None:
    """预收款按资产负债表位置拆成流动 / 非流动两行（MA）-> 合计。纯函数。"""
    for axis in LOCATION_AXES:
        part = {next(iter(r["dims"].values())): r["value"]
                for r in rows if r["kind"] == "liab" and set(r["dims"]) == axis}
        if len(part) == 2 and sum("Current" in k and "Noncurrent" not in k for k in part) == 1:
            return sum(part.values())
    return None


def fill(facts: dict, contract: dict) -> dict:
    """补出来的数并进 facts 的副本；companyfacts 已有的期一律不动。纯函数。

    申报原文是申报币种，facts 里的已折成美元（build_facts），补进去之前同样要折。"""
    fx = facts.get("fx_to_usd") or 1
    rpo = dict(facts.get("rpo_instant") or {})
    known = [date.fromisoformat(e) for e in rpo]
    liab = dict(facts.get("contract_liab_total_instant") or {})
    for end, rows in contract.items():
        v = rpo_total(rows)
        if v is None and any(abs((date.fromisoformat(end) - k).days) <= SCOPE_NEAR_DAYS for k in known):
            v = rpo_single_scope(rows)
        if v is not None:
            rpo.setdefault(end, v * fx)
        v = liability_total(rows)
        if v is not None:
            liab.setdefault(end, v * fx)
    return {**facts, "rpo_instant": rpo, "contract_liab_total_instant": liab}


@router.get("/api/backlog/{ticker}")
async def backlog(
    ticker: str,
    freq: str = Query(default="quarterly", pattern=FREQ_PATTERN),
    years: int = Query(default=3, ge=YEARS_MIN, le=YEARS_MAX),
):
    ticker = validate_ticker(ticker)
    email = edgar.contact_email()
    facts, info = await _facts_and_info(ticker, email)
    base = _reshape(facts, info, freq, years)
    if not base["backlog_incomplete"]:
        return {"ticker": ticker, "backlog": base["backlog"]}
    data, _ = await _segments_cached(ticker, email)
    return {"ticker": ticker,
            "backlog": _backlog(fill(facts, data.get("contract") or {}), freq,
                                [p["end"] for p in base["periods"]], base["income"]["revenue"],
                                searched=not data.get("skipped"))}
