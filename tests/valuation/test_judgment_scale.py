# -*- coding: utf-8 -*-
"""模型把单位写错、把文字写成对象：数字本身合法，要么出一份差几十倍的报告，要么到做 Excel 才崩。"""
import copy

import pytest

from app.services.valuation_checks import _isnum, _validate_judgment, check_scale
from tests.valuation.test_prompt_contract import _mk, _mkfin
from tests.valuation.test_trading_range_regime import _run_engine, _std_cfg, _std_facts, _verify
from tests.valuation.test_valuation_guards import _NS

net_cash_scale_check = _NS["net_cash_scale_check"]
NVR = dict(shares=(2.779, 2.81), ttm_rev=10_000.0)


@pytest.mark.parametrize("fwd, ok", [(2.7, True), (1.4, True), (5.5, True), (2_700_000.0, False), (0.0027, False),
                                     (5.7, False), (1.3, False)])
def test_share_count_must_be_in_millions(fwd, ok):
    if ok:
        return check_scale({"fwd_shares": fwd}, **NVR)
    with pytest.raises(ValueError, match="单位是百万股"):
        check_scale({"fwd_shares": fwd}, **NVR)


def test_fresh_ipo_is_judged_by_market_value_too():
    """刚上市的公司加权股数只有现在的几分之一：接近市值 ÷ 现价也算对。"""
    check_scale({"fwd_shares": 900.0}, shares=(200.0, 880.0), ttm_rev=100.0)


@pytest.mark.parametrize("ov, ok", [(None, True), (12_000.0, True), (29_000.0, True), (320_000.0, False), (10.0, False)])
def test_rolled_revenue_must_be_in_dollars(ov, ok):
    d = {"fwd_shares": 2.8, "ttm_revenue_override": ov}
    if ok:
        return check_scale(d, **NVR)
    with pytest.raises(ValueError, match="折成美元"):
        check_scale(d, **NVR)


def test_revenue_that_really_grew_fourfold_passes():
    """Nebius：FY2025 529.8M − 去年前三季 302.1M + 今年前三季 1,962.1M = 2,189.8M。"""
    check_scale({"fwd_shares": 300.0, "ttm_revenue_override": 2_189.8}, shares=(280.0,), ttm_rev=529.8)


@pytest.mark.parametrize("fx, ov, ok", [(0.14, 7_500.0, False), (0.031, 32_000.0, False), (0.0065, 160_000.0, False),
                                        (0.14, 1_300.0, True), (1.17, 4_000.0, True)])
def test_unconverted_currency_is_still_caught(fx, ov, ok):
    d = {"fwd_shares": 300.0, "ttm_revenue_override": ov}
    if ok:
        return check_scale(d, shares=(280.0,), ttm_rev=1_000.0, fx=fx)
    with pytest.raises(ValueError, match="折成美元"):
        check_scale(d, shares=(280.0,), ttm_rev=1_000.0, fx=fx)


def test_nan_and_infinity_are_not_numbers():
    assert [_isnum(x) for x in (1, 0.5, -3, float("nan"), float("inf"), -float("inf"), True, None, "1")] == \
        [True] * 3 + [False] * 6
    for k in ("net_cash", "adj_ni"):
        with pytest.raises(ValueError, match=k):
            _validate_judgment(dict(_mk(), **{k: float("nan")}), "standard")


@pytest.mark.parametrize("mk, mode", [(_mk, "standard"), (_mkfin, "financials")])
@pytest.mark.parametrize("path, bad", [
    (("rationale", "g"), {"bear": "x"}), (("adj_note",), ["x"]), (("notes",), [{"a": 1}]), (("notes",), ["x", None]),
    (("ttm_revenue_note",), {"a": 1}), (("scenarios", "extra"), {"g": 0.1}),
    (("post_period_capital_events",), [{"date": "2026-08-01", "kind": "增发", "note": ["x"]}])])
def test_text_fields_must_be_text(mk, mode, path, bad):
    d = copy.deepcopy(mk())
    _validate_judgment(copy.deepcopy(d), mode)
    at = d
    for k in path[:-1]:
        at = at[k]
    at[path[-1]] = bad
    if path == ("ttm_revenue_note",):
        d["ttm_revenue_override"] = 1000.0
    with pytest.raises(ValueError):
        _validate_judgment(d, mode)


def _bs(cash, debt):
    return {"cash_instant": {"2026-06-30": 1.0, "2026-09-30": cash * 1e6}, "lt_debt_instant": {"2026-09-30": debt * 1e6}}


@pytest.mark.parametrize("nc, cash, debt, flagged", [
    (21_751.0, 60_000, 38_000, False), (21.751, 60_000, 38_000, True),         # 写成了十亿
    (-30.5, 5_000, 35_000, True), (-30_500.0, 5_000, 35_000, False),
    (21_751e6, 60_000, 38_000, True),                                          # 写成了美元
    (50.0, 40_000, 39_900, False),                                             # 本来就接近零
    (120_000.0, 60_000, 38_000, False), (5.0, 0, 0, False)])
def test_net_cash_unit(nc, cash, debt, flagged):
    got = net_cash_scale_check(nc, _bs(cash, debt))
    assert bool(got) is flagged and all(lv == "yellow" for lv, _ in got)


def test_net_cash_without_balance_sheet_data_is_silent():
    assert net_cash_scale_check(5.0, {}) == [] == net_cash_scale_check(5.0, None)


# ---------------------------------------------------------------- 股数很少的公司（NVR 只有 278 万股）

def test_small_share_counts_keep_their_decimals(tmp_path):
    """以前取整到百万：278 万股变成 3，每股盈利、净现金和目标价一起差 7%。"""
    openpyxl = pytest.importorskip("openpyxl")
    cfg = _std_cfg(7300.0)
    cfg.update(shares=2.779, fwd_shares=2.61, mcap=20287)
    out = _run_engine(tmp_path, cfg, _std_facts(), "form,reportDate,filingDate\n10-Q,2026-06-30,2026-08-01\n")
    note = next(m for _, m in out["warnings_global"] if "时点不一致" in m)
    assert "2.61M" in note and "2.78M" in note and "差 0.17M（6.1%" in note
    _verify(tmp_path)
    cells = [c for ws in openpyxl.load_workbook(tmp_path / "r.xlsx") for row in ws.iter_rows() for c in row
             if c.value in (2.779, 2.61)]
    assert len(cells) >= 2 and {c.number_format for c in cells} == {"[<100]0.00;#,##0"}


# ---------------------------------------------------------------- 报告页写的「基于哪一期」

ROWS = ("form,reportDate,filingDate\n20-F,2025-12-31,2026-02-24\n6-K,2026-07-27,2026-07-27\n"
        "6-K,2026-10-30,2026-10-30\n8-K,2026-11-05,2026-11-05\n")


def test_report_date_comes_from_the_service_when_the_6k_has_none(tmp_path):
    """阿斯利康的 6-K 报告期填的是提交日：引擎以前写成「基于 2026-10-30 的财报」。"""
    def vintage(**over):
        cfg = dict(_std_cfg(24.0), date="2026-12-26", **over)
        return _run_engine(tmp_path, cfg, _std_facts(), ROWS)["meta"]["vintage"]
    new = vintage(report_end="2025-12-31")
    assert (new["report_end"], new["filed"], new["age_days"]) == ("2025-12-31", "2026-02-24", 360)
    old = vintage()                                              # 老配置没有这一项，照旧
    assert old["report_end"] == "2026-10-30" and vintage(report_end="2024-12-31") == old
