# -*- coding: utf-8 -*-
"""在手订单 / 预收款从各期申报补缺。数字取自真实申报（2026 年 9 月季前后）。"""
import asyncio

from app.services import backlog_service as bs
from app.services import financials_service as fs
from valuation import fetch_segments as seg

S = seg.RPO_START


def _r(value, dims, months=None, kind="rpo", end="2026-09-30"):
    return {"kind": kind, "end": end, "value": value, "dims": dims, "months": months}


def test_rpo_total_needs_term_over_a_year():
    amzn = [_r(578e9, {S: "2026-10-01"}, 73),
            _r(38e9, {S: "2026-10-01", "MajorCustomersAxis": "OpenAIGroupPBCMember"}, 73)]
    assert bs.rpo_total(amzn) == 578e9
    assert bs.rpo_total([_r(9.4e9, {S: "2026-11-01"}, 12)]) is None     # PANW：只是未来 12 个月
    assert bs.rpo_total([_r(9.4e9, {S: "2026-11-01"})]) is None         # 没披露确认期，拿不准
    assert bs.rpo_total([_r(4e9, {S: "2026-10-01"}, 12), _r(7e9, {S: "2027-10-01"}, 36)]) is None


def test_single_scope_only_fills_near_known_total():
    vas = [_r(5.6e9, {"ProductOrServiceAxis": "ValueAddedServicesMember"}, end="2026-06-30")]
    assert bs.fill({"rpo_instant": {"2025-09-30": 4.9e9}}, {"2026-06-30": vas})["rpo_instant"] == {
        "2025-09-30": 4.9e9, "2026-06-30": 5.6e9}
    assert bs.fill({}, {"2026-06-30": vas})["rpo_instant"] == {}
    brk = [_r(24e9, {"ProductOrServiceAxis": "A"}), _r(11.5e9, {"ProductOrServiceAxis": "B"})]
    assert bs.rpo_single_scope(brk) is None


def test_liability_split_by_location_is_summed():
    def ma(axis, cur, non):
        return [_r(1511e6, {axis: cur}, kind="liab"), _r(329e6, {axis: non}, kind="liab")]
    assert bs.liability_total(ma("StatementOfFinancialPositionLocationBalanceAxis",
                                 "OtherLiabilitiesCurrent", "OtherLiabilitiesNoncurrent")) == 1840e6
    old = ma("BalanceSheetLocationAxis", "OtherCurrentLiabilitiesMember", "OtherLiabilitiesMember")
    assert bs.liability_total(old) == 1840e6
    assert bs.liability_total(old[:1]) is None                          # 只有一半不能当合计


def test_fill_keeps_companyfacts_values_and_input():
    facts = {"rpo_instant": {"2026-09-30": 1.0}}
    out = bs.fill(facts, {"2026-09-30": [_r(2.0, {S: "x"}, 60)], "2026-06-30": [_r(3.0, {S: "x"}, 60)]})
    assert out["rpo_instant"] == {"2026-09-30": 1.0, "2026-06-30": 3.0}
    assert facts == {"rpo_instant": {"2026-09-30": 1.0}}


def test_contract_facts_parsed_from_instance():
    def ctx(i, dims):
        return (f'<context id="{i}"><entity><identifier scheme="x">1</identifier><segment>{dims}</segment>'
                '</entity><period><instant>2026-09-30</instant></period></context>')
    start = (f'<d:typedMember dimension="us-gaap:{S}"><g:date.domain>2026-07-01</g:date.domain></d:typedMember>')
    top = '<d:explicitMember dimension="srt:RangeAxis">srt:MaximumMember</d:explicitMember>'
    tag = "g:" + seg.RPO_TAG
    xml = (f'<xbrl xmlns="{seg.XBRLI}" xmlns:d="{seg.XBRLDI}" xmlns:g="http://fasb.org/us-gaap/2026">'
           + ctx("a", start) + ctx("b", start + top)
           + f'<{tag} contextRef="a">3800000000</{tag}>'
           + f'<{tag}ExpectedTimingOfSatisfactionPeriod1 contextRef="a">P1Y</{tag}ExpectedTimingOfSatisfactionPeriod1>'
           + f'<{tag}ExpectedTimingOfSatisfactionPeriod1 contextRef="b">P5Y</{tag}ExpectedTimingOfSatisfactionPeriod1>'
           + "</xbrl>")
    rows = seg._parse_instance(xml.encode())["contract"]                # ISRG：1 年和最长 5 年都标了
    assert rows == [_r(3.8e9, {S: "2026-07-01"}, 60)]
    assert bs.rpo_total(rows) == 3.8e9


def test_duration_months():
    got = [seg._duration_months(x) for x in ("P6Y1M6D", "P12M", "P5Y", "", "P", "4.1 years", None)]
    assert got == [73, 12, 60, None, None, None, None]


def _call(monkeypatch, contract, skipped=(), incomplete=True):
    async def facts(*_):
        return {"rpo_instant": {"2020-06-30": 41.0}}, {}

    async def segs(*_):
        assert incomplete, "不缺数时不该去翻申报"
        return {"contract": contract, "skipped": list(skipped)}, {}
    ends = ["2025-09-30", "2025-12-31", "2026-03-31", "2026-06-30", "2026-09-30"]
    monkeypatch.setattr(bs.edgar, "contact_email", lambda: "t@example.com")
    monkeypatch.setattr(bs, "_facts_and_info", facts)
    monkeypatch.setattr(bs, "_segments_cached", segs)
    monkeypatch.setattr(bs, "_reshape", lambda *_: {
        "backlog_incomplete": incomplete, "backlog": "原样", "periods": [{"end": e} for e in ends],
        "income": {"revenue": [100.0] * 5}})
    return asyncio.run(bs.backlog("AMZN", "quarterly", 3))["backlog"]


def test_endpoint_fills_stopped_total(monkeypatch):
    out = _call(monkeypatch, {e: [_r(v, {S: "x"}, 73, end=e)]
                              for e, v in (("2025-09-30", 200.0), ("2026-06-30", 496.0), ("2026-09-30", 578.0))})
    assert out["rpo"] == [200.0, None, None, 496.0, 578.0] and out["rpo_yoy"][-1] == 1.89


def test_endpoint_skips_filings_when_complete(monkeypatch):
    assert _call(monkeypatch, {}, incomplete=False) == "原样"


def test_fill_converts_to_usd():
    out = bs.fill({"fx_to_usd": 0.5}, {"2026-09-30": [_r(8.0, {S: "x"}, 60)]})
    assert out["rpo_instant"] == {"2026-09-30": 4.0}


def test_incomplete_when_any_liability_period_missing():
    ends = ["2026-03-31", "2026-06-30", "2026-09-30"]
    full = {e: 9.0 for e in ends}
    check = fs._backlog_incomplete
    assert not check({"rpo_instant": full, "contract_liab_total_instant": full}, ends)
    gap = {e: 9.0 for e in ends[1:]}                                   # 最新一期有、早的缺
    assert check({"rpo_instant": full, "contract_liab_total_instant": gap}, ends)
    assert not check({"bank_format": True}, ends)
