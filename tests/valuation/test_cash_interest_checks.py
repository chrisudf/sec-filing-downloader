# -*- coding: utf-8 -*-
"""判断层给的净现金、其他收益，对着资产负债表和净利息核一遍。数字都是真实财报里的。"""
import pytest

from tests.valuation.test_valuation_guards import _NS
from valuation.fetch_facts import _drop_unsure_interest, assemble_series

ceiling, net_interest, crosscheck = (_NS[k] for k in (
    "net_cash_ceiling_check", "net_interest_check", "other_income_crosscheck"))
END = "2026-10-25"
QS = ("2025-12-31", "2026-03-31", "2026-06-30", "2026-09-30")


def _bs(end=END, latest=None, **musd):
    return {"data_latest": latest or end} | {k + "_instant": {end: v * 1e6} for k, v in musd.items()}


NVDA = dict(cash=29_089, debt_securities_st=24_423, equity_securities_st=44_219, lt_debt=32_371,
            afs_securities_total=36_200)


def test_cash_equivalents_counted_twice():
    """DeepSeek Flash 把附注的可供出售总额 36,200 加在现金上，里面 11,777 是现金等价物。"""
    (lv, msg), = ceiling(77_137, _bs(**NVDA), [])
    assert lv == "yellow" and "多 11,777M" in msg and "算两遍" in msg


@pytest.mark.parametrize("nc", [16_203, 21_141, 65_360, 68_000])
def test_other_ways_to_count_net_cash_pass(nc):
    """不算上市股权、再扣应付收购款、算满股权、差一点点，都不该响。"""
    assert ceiling(nc, _bs(**NVDA), []) == []


def test_a_reported_total_already_contains_the_equity_line():
    f = _bs(cash=10_000, st_securities=50_000, equity_securities_st=20_000)
    assert ceiling(60_000, f, []) == []
    (_, msg), = ceiling(80_000, f, [])
    assert "多 20,000M" in msg


MSFT = dict(cash=20_281, st_securities=44_228, lt_securities=37_808, lt_debt=31_090, afs_securities_total=58_894)


def test_long_term_equity_stakes_are_not_securities():
    """MSFT 的「权益及其他投资」37,808M 主要是 OpenAI：Flash 算进净现金，66,836M。"""
    f = _bs(**MSFT, inv_long_term=37_808)
    (_, msg), = ceiling(66_836, f, [])
    assert "多 33,417M" in msg and "长期投资 37,808M" in msg
    assert ceiling(29_028, f, []) == ceiling(33_419, f, []) == []
    (_, msg), = ceiling(43_694, f, [])                       # 用附注总额 58,894 加现金
    assert "算两遍" in msg


def test_real_long_term_securities_still_count():
    """AAPL 的长期证券有自己的标签，照常算进上限。"""
    f = _bs(cash=36_305, st_securities=20_417, lt_securities=80_213, lt_debt=68_208)
    assert ceiling(56_824, f, []) == ceiling(56_824, {**f, **_bs(inv_long_term=500)}, []) == []


def test_only_events_already_counted_raise_the_ceiling():
    f = _bs(cash=11_222, st_securities=71_227, lt_debt=80_922)
    ev = {"net_cash_impact_musd": 12_500, "reflected_in_net_cash": True}
    assert ceiling(11_280, f, [ev]) == []
    for events in ([], None, [{**ev, "reflected_in_net_cash": False}], [{**ev, "net_cash_impact_musd": True}], ["x"]):
        assert ceiling(11_280, f, events)


@pytest.mark.parametrize("facts", [
    None, {}, _bs(cash=100), _bs(latest="2026-12-31", cash=100, st_securities=100),
    {**_bs(cash=100), "st_securities_instant": {"2020-01-26": 1e9}}])
def test_no_comparison_without_a_matching_balance_sheet(facts):
    """证券没标、停在旧期，或余额比最新数据旧：上限会偏低，不能拿来报警。"""
    assert ceiling(9_000, facts, []) == []


def _oi(ii, ie, other):
    return {"data_latest": QS[-1]} | {k + "_quarterly": {q: v * 1e6 / 4 for q in QS} for k, v in (
        ("interest_income", ii), ("interest_expense_nonop", ie), ("other_nonop", other))}


def test_wrong_net_interest_hides_behind_one_off_gains():
    """MSFT：原始合计 9,773M，给 3,000M 看着保守，净利息其实是 −154M。"""
    args = (_oi(3_069, 3_223, 9_927), 3_000, 20.78, 7_446)
    assert crosscheck(*args) == []
    (lv, msg), = net_interest(*args)
    assert lv == "yellow" and "-154M" in msg and "+3,154M" in msg


@pytest.mark.parametrize("oi", [-1_000, -400, 100, 250])
def test_reasonable_other_income_passes(oi):
    assert net_interest(_oi(3_069, 3_223, 9_927), oi, 20.4, 7_446) == []


@pytest.mark.parametrize("facts, eps, shares", [
    ({}, 20, 7_446), (_oi(3_069, 3_223, 0), None, 7_446), (_oi(3_069, 3_223, 0), 0.0, 7_446),
    (_oi(3_069, 3_223, 0), 20, 0)])
def test_net_interest_needs_data_and_a_denominator(facts, eps, shares):
    assert net_interest(facts, 90_000, eps, shares) == []


def test_the_two_other_income_checks_are_combined():
    warn = _NS["other_income_warnings"]
    big = _oi(4_747, 4_484, 69_536)
    assert len(warn(big, -2_000, 8.58, 11_000)) == 1                    # 差额那句已经列了利息收支
    no_other = {k: v for k, v in _oi(3_069, 3_223, 0).items() if not k.startswith("other_nonop")}
    assert [("无法与财报对照" in m, "净利息" in m) for _, m in warn(no_other, 3_000, 20.78, 7_446)] == \
        [(True, False), (False, True)]


def _tag(vals, form="10-Q"):
    starts = dict(zip(QS, ("2025-10-01", "2026-01-01", "2026-04-01", "2026-07-01")))
    return {"units": {"USD": [{"start": starts[e], "end": e, "val": v, "filed": "2026-10-30", "form": form,
                               "fp": "Q3", "fy": 2026} for e, v in vals.items()]}}


@pytest.mark.parametrize("tag", ["InvestmentIncomeNet", "InterestIncomeOther"])
def test_interest_income_falls_back_only_where_missing(tag):
    """MSFT、GOOG 用别的标签；主标签有的期一律不动。"""
    facts = {tag: _tag({QS[2]: 755, QS[3]: 744})}
    assert assemble_series(facts, "interest_income")[1] == {QS[2]: 755, QS[3]: 744}
    facts["InvestmentIncomeInterest"] = _tag({QS[3]: 700})
    assert assemble_series(facts, "interest_income")[1] == {QS[2]: 755, QS[3]: 700}


def test_interest_and_dividends_wins_over_investment_income():
    """V 两个都标：721 含投资损益，573 才是利息加股息。"""
    facts = {"InvestmentIncomeNet": _tag({QS[3]: 721}), "InvestmentIncomeInterestAndDividend": _tag({QS[3]: 573})}
    assert assemble_series(facts, "interest_income")[1] == {QS[3]: 573}


@pytest.mark.parametrize("ii, ie, on, pre, op, kept", [
    (745, 644, 681, 21_037, 21_000, False),            # V FY2023：其他非经营里已经有利息
    (590, 3_005, 518, 52_255, 54_742, False),          # AVGO FY2026：同上
    (3_301, 3_051, 4_722, 165_934, 155_237, True),     # MSFT FY2026：单独一行
    (4_337, 736, 1_667, 158_826, 129_039, True),       # GOOG FY2025
    (2_825, 2_931, -228, 119_103, 119_437, True),      # AAPL FY2022：加上利息才对得上
    (300, None, None, 1_000, 700, True),
    (731, None, 772, 16_063, 15_804, False),           # V FY2021：没有利息支出，核不了
    (10, 5, 2, 1_000, None, False), (10, 5, 2, None, 900, False)])
def test_fallback_interest_is_dropped_when_already_counted(ii, ie, on, pre, op, kept):
    k = "2026-09-30"
    out = {n + "_annual": {k: v} for n, v in (("interest_income", ii), ("interest_expense_nonop", ie),
                                              ("other_nonop", on), ("pretax_income", pre), ("op_income", op))}
    _drop_unsure_interest(out, {"annual": {k: ii}, "quarterly": {}})
    assert out["interest_income_annual"] == {k: ii}                      # 主标签的数一律不动
    _drop_unsure_interest(out, {"annual": {}, "quarterly": {}})
    assert bool(out["interest_income_annual"]) is kept
