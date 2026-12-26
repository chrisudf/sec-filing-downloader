# -*- coding: utf-8 -*-
"""期间和口径（xbrl_basis），以及 fetch_facts / pe_band 用它取出来的数。

fixtures/basis_companyfacts_min.json 是真实 companyfacts 的截取（2026-12-26 拉取，只留测试
用到的标签和年份），每行是 [起, 止, 值, 申报日, 表单, fp]。期望值都写成申报原文里的几个数相加减，
单位百万美元。
"""
import json
import sys
import types
from datetime import date, timedelta
from pathlib import Path

import pytest

from valuation import fetch_facts as ff
from valuation import pe_band as pb
from valuation import xbrl_basis as xb

_FIX = json.loads((Path(__file__).parents[1] / "fixtures" / "basis_companyfacts_min.json")
                  .read_text(encoding="utf-8"))
_KEYS = ("start", "end", "val", "filed", "form", "fp")
M = 1e6


def companyfacts(ticker):
    x = _FIX[ticker]
    facts = {tag: {"units": {u: [dict(zip(_KEYS, r)) for r in rows] for u, rows in units.items()}}
             for tag, units in x["facts"].items()}
    return {"cik": x["cik"], "facts": {x.get("taxonomy", "us-gaap"): facts}}


@pytest.fixture
def build(monkeypatch):
    def run(ticker):
        resp = companyfacts(ticker)
        monkeypatch.setattr(ff, "_companyfacts", lambda *a, **k: resp)
        return ff.build_facts(ticker, "t@example.com", cik=resp["cik"])
    return run


def D(*rows):
    """手写一个标签：(起, 止, 值, 申报日[, 表单])"""
    return {"units": {"USD": [dict(zip(("start", "end", "val", "filed", "form"), (*r, "10-Q")))
                              for r in rows]}}


# ---------------------------------------------------------------- 一个季度有多长

@pytest.mark.parametrize("days, ok", [
    (79, False), (84, True), (91, True), (98, True), (100, True),
    (104, False),                    # VIRT 上市时单独报的 01-01～04-15
    (111, True), (118, True),        # KR/ACI 的 16 周、COST 的 17 周
    (121, False), (181, False)])
def test_is_quarter(days, ok):
    a = date(2026, 1, 1)
    assert xb.is_quarter(a.isoformat(), (a + timedelta(days=days)).isoformat()) is ok


def test_consecutive_allows_long_quarters_but_not_a_missing_one():
    cost = ["2025-08-31", "2025-11-23", "2026-02-15", "2026-05-10", "2026-08-30"]
    assert xb.consecutive(cost)
    assert not xb.consecutive([cost[0], *cost[2:]])


def test_one_off_long_period_is_not_a_quarter():
    """TKO 2023-09-12 成立，那年报过一段 110 天的零头；KR 每年第一季都是 16 周，要留着。"""
    kr = [("2025-02-02", "2025-05-24", 45118 * M, "2025-06-27"),
          ("2026-02-01", "2026-05-23", 46121 * M, "2026-06-26")]
    f = xb.prepare({"Revenues": D(("2023-09-12", "2023-12-31", 900 * M, "2024-02-27"), *kr)})
    assert [r["end"] for r in f["Revenues"]["units"]["USD"]] == ["2025-05-24", "2026-05-23"]


# ---------------------------------------------------------------- 从累计数补季度

def _solve(*rows):
    return xb.solve_quarters(xb.versions({"T": D(*rows)}, ["T"], ("USD",)))


def test_second_and_fourth_quarter_from_cumulative():
    q = _solve(("2025-01-01", "2025-03-31", 10, "2025-05-01"),
               ("2025-01-01", "2025-06-30", 25, "2025-08-01"),
               ("2025-01-01", "2025-09-30", 45, "2025-11-01"),
               ("2025-01-01", "2025-12-31", 70, "2026-02-20"))
    assert {k: r["val"] for k, r in q.items()} == {
        "2025-03-31": 10, "2025-06-30": 15, "2025-09-30": 20, "2025-12-31": 25}
    assert q["2025-12-31"]["first_filed"] == "2026-02-20"       # 年报出来那天才算得出


def test_first_quarter_from_half_year_minus_second():
    """TAP 2026 年第一季的 10-Q 不在 companyfacts 里。"""
    q = _solve(("2026-01-01", "2026-06-30", 5447.6, "2026-08-06"),
               ("2026-04-01", "2026-06-30", 3096.5, "2026-08-06"))
    assert q["2026-03-31"]["val"] == pytest.approx(2351.1)


def test_missing_quarter_is_not_bridged():
    q = _solve(("2025-01-01", "2025-03-31", 10, "2025-05-01"),
               ("2025-01-01", "2025-12-31", 70, "2026-02-20"))
    assert list(q) == ["2025-03-31"]


def test_subtraction_pairs_figures_filed_one_after_the_other():
    """BAC 2013：净利后来重述成 10,539，九个月的 7,992 从没重述。第四季是 11,431 − 7,992。"""
    q = _solve(("2013-01-01", "2013-09-30", 7992, "2013-10-30"),
               ("2013-01-01", "2013-12-31", 11431, "2014-02-25"),
               ("2013-01-01", "2013-12-31", 10539, "2016-02-24"))
    assert q["2013-12-31"]["val"] == 3439


# ---------------------------------------------------------------- 换口径的分界

def _breaks(*rows, **kw):
    return xb.basis_breaks({"T": D(*rows)}, ["T"], lambda u: u == "USD", **kw)


_HON = [("2025-01-01", "2025-09-30", 30673, "2025-10-23"), ("2025-07-01", "2025-09-30", 10408, "2025-10-23"),
        ("2026-01-01", "2026-06-30", 18862, "2026-07-23"),
        ("2025-01-01", "2025-09-30", 14636, "2026-10-22"), ("2025-07-01", "2025-09-30", 4929, "2026-10-22"),
        ("2026-07-01", "2026-09-30", 4994, "2026-10-22")]


def test_break_when_most_comparable_periods_move():
    b, = _breaks(*_HON)
    assert (b["filed"], b["major"]) == ("2026-10-22", True) and b["ratio"] == pytest.approx(0.475, abs=0.01)


def test_single_corrected_period_is_not_a_break():
    """NVDA 2018-02 的 10-K 九期里只有一期对不上，是改错。"""
    ends = [("2017-01-30", "2017-04-30"), ("2017-05-01", "2017-07-30"), ("2017-07-31", "2017-10-29")]
    old = [(*p, 1000 + i, "2017-11-21") for i, p in enumerate(ends)]
    new = [(*p, 1000 + i + (300 if i == 1 else 0), "2018-02-28") for i, p in enumerate(ends)]
    assert _breaks(*old, *new) == []


def test_value_changed_and_changed_back_is_a_slip():
    """BRK 2023-05 的 10-Q 把期间标错，下一份年报又恢复原值。"""
    p = ("2022-01-01", "2022-12-31")
    assert _breaks((*p, 100, "2023-02-27"), (*p, 25, "2023-05-06"), (*p, 100, "2024-02-26")) == []


def test_sign_flip_correction_is_not_a_break():
    p = ("2024-03-01", "2025-02-28")
    assert _breaks((*p, -418.4, "2025-04-23"), (*p, 418.4, "2026-04-22")) == []


def test_other_items_need_two_periods_unless_revenue_moved_that_day():
    one = [("2025-01-01", "2025-09-30", 100, "2025-11-05"), ("2025-01-01", "2025-09-30", 60, "2026-11-05")]
    assert _breaks(*one, hints=set()) == []
    assert _breaks(*one, hints={"2026-11-05"})[0]["major"] is True
    two = [("2025-07-01", "2025-09-30", 40, "2025-11-05"), ("2025-07-01", "2025-09-30", 20, "2026-11-05")]
    assert _breaks(*one, *two, hints=set())[0]["major"] is False


def test_same_basis_only_compares_breaks_both_went_through():
    b = [{"filed": "2023-10-27", "ratio": 0.8, "major": True}]
    old, new = {"filed": "2022-04-29"}, {"filed": "2024-02-16"}
    assert not xb.same_basis(new, b, old, b)
    assert xb.same_basis(new, b, new, b) and xb.same_basis(new, b, old, [])


def test_item_never_reported_again_counts_as_moved():
    """HON 的毛利只在年报里标，剥离后的季报没有它：营收已经是新口径，毛利还是旧的，
    照除是 66%。季报里重报过、数没变的（净利）不算。"""
    day = "2026-10-22"
    f = {"GrossProfit": D(("2025-07-01", "2025-09-30", 3233, "2026-02-17")),
         "NetIncomeLoss": D(("2025-07-01", "2025-09-30", 1825, "2025-10-23"),
                            ("2025-07-01", "2025-09-30", 1825, day))}
    usd = lambda u: u == "USD"                                            # noqa: E731
    assert xb.untested(f, ["GrossProfit"], usd, {day}) == {day}
    assert xb.untested(f, ["NetIncomeLoss"], usd, {day}) == set()
    rev = [{"filed": day, "ratio": 0.5, "major": True}]
    new, old = {"filed": day}, {"filed": "2026-02-17"}
    assert xb.same_basis(new, rev, old, []) and not xb.same_basis(new, rev, old, [], {day})


def test_basis_split():
    basis = {"breaks": [{"filed": "2026-02-17"}, {"filed": "2026-10-22"}],
             "quarterly": {"2025-06-30": 1, "2025-09-30": 2, "2026-09-30": 2}}
    ends = list(basis["quarterly"])
    assert xb.basis_split(basis, "quarterly", ends) == {
        "filed": "2026-10-22", "new": ends[1:], "old": ends[:1]}
    assert xb.basis_split(basis, "quarterly", ends[1:]) is None
    assert xb.basis_split(None, "quarterly", ends) is None


# ---------------------------------------------------------------- 拆股、费用、归母净利

@pytest.mark.parametrize("ratio, ratios, want", [
    (3.0, [3], 3), (1 / 3, [3], pytest.approx(1 / 3)), (2.9, [3], 3), (1.9, [3], 1), (1.05, [3], 1),
    (6.0, [2, 3], 6), (-3.0, [3], 1), (3.0, [], 1)])
def test_split_multiple(ratio, ratios, want):
    assert xb.split_multiple(ratio, ratios) == want


def test_lists_all_costs_uses_the_median():
    ok = (100, 80, 82, 18)
    assert xb.lists_all_costs([ok, ok, (100, 80, 130, -30)])          # 一次性费用只有一期
    assert not xb.lists_all_costs([(100, 60, 92, 8)] * 3)             # CVX：折旧、税费单列
    assert not xb.lists_all_costs([(100, 60, None, 8)] * 3)           # 没标费用合计，看税前利润
    assert xb.lists_all_costs([(100, 60, None, None)])                # 没法核对，照旧


def test_parent_net_income_filled_only_where_not_reported():
    f = {"ProfitLoss": D(("2026-07-01", "2026-09-30", 1348, "2026-11-05"),
                         ("2026-04-01", "2026-06-30", 1338, "2026-08-06")),
         "NetIncomeLossAttributableToNoncontrollingInterest": D(
             ("2026-07-01", "2026-09-30", 1034, "2026-11-05"),
             ("2026-04-01", "2026-06-30", 1026, "2026-08-06")),
         "NetIncomeLoss": D(("2026-04-01", "2026-06-30", 300, "2026-08-06"))}
    got = {r["end"]: r["val"] for r in xb.with_parent_net_income(f)["NetIncomeLoss"]["units"]["USD"]}
    assert got == {"2026-06-30": 300, "2026-09-30": 314}


# ---------------------------------------------------------------- 真实公司的 TTM

# 财年 + 本财年累计 − 上年同期累计，数字都是申报原文
_TTM = [
    ("KR", "revenue", 147_642 + 115_616 - 112_917),          # 第一季 16 周
    ("KR", "net_income", 1_016 + 2_205 - 155),
    ("MTB", "revenue", (6_948 + 2_742) + (5_337 + 2_172) - (5_169 + 2_046)),   # 净利息 + 非息
    ("IBKR", "net_income", (4_357 - 3_373) + (3_857 - 2_964) - (3_156 - 2_456)),   # 减少数股东
    ("TAP", "revenue", 11_140.8 + 8_374.1 - 8_478.4),        # 含税、不含税两个标签用反了
    ("STZ", "revenue", 9_139.0 + 5_065.7 - 4_996.0),         # 不含消费税
    ("JEF", "revenue", 7_343.75 + 6_445.52 - 5_274.9),       # 净收入，不是毛收入
    ("SOFI", "revenue", 3_613.35 + 3_704.14 - 2_588.3),
]


@pytest.mark.parametrize("ticker, item, want", _TTM, ids=[f"{t}-{i}" for t, i, _ in _TTM])
def test_ttm_of_real_companies(build, ticker, item, want):
    e = build(ticker)["ttm"][item]
    assert e["value"] / M == pytest.approx(want, abs=1.5)
    assert not e.get("caveat")


def test_costco_seventeen_week_quarter(build):
    """第四季 16–17 周，以前「四季连续」判不过，整张 TTM 表是空的。"""
    f = build("COST")
    assert {e["end"] for e in f["ttm"].values()} == {"2026-11-22"}
    q = list(f["revenue_quarterly"].values())[-4:]
    assert f["ttm"]["revenue"]["value"] == pytest.approx(sum(q)) == pytest.approx(311_614 * M)
    assert f["ttm"]["net_income"]["value"] == pytest.approx(9_739 * M)


def test_ttm_refused_when_window_mixes_bases(build):
    """HON 2026-10-22 剥离后重述：去年第三季 9.4B → 4.9B，中间三季还是旧口径。"""
    ttm = build("HON")["ttm"]
    for k in ("revenue", "op_income"):
        assert ttm[k]["value"] is None and ttm[k]["mixed"] and "2026-10-22" in ttm[k]["error"]
    assert ttm["net_income"]["value"] == pytest.approx((-115 + 821 + 5_682 + 664) * M)


def test_ttm_with_a_small_basis_change_is_shown_with_a_note(build):
    e = build("RKT")["ttm"]["revenue"]
    assert e["value"] / M == pytest.approx(6_695 - 4_002.8 + 9_009, abs=1.5)
    assert e["caveat"] and "2026-05-12" in e["note"] and "1.4%" in e["note"]


def test_foreign_issuer_that_switched_currency(build):
    """DEO 2024 财年起用美元申报，以前按英镑取，停在两年前。"""
    f = build("DEO")
    assert f["currency"] == "USD" and f["currency_switch"]["currency"] == "GBP"
    e = f["ttm"]["revenue"]
    assert e["end"] == "2025-06-30" and e["fiscal"] and e["caveat"]


def test_classify_core_gaps_explains_mixed_basis(build):
    assert any("口径不一致" in x and "年报" in x for x in ff.classify_core_gaps(build("HON")))


# ---------------------------------------------------------------- 季度序列

def test_fourth_quarter_not_mixed_across_a_restatement(build):
    """HON 2025 财年：年报已剥离 Solstice，九个月的数有剥离前、又剥离一次两版，没有一版能减。"""
    f = build("HON")
    for k in ("op_income", "pretax_income", "income_tax"):
        assert "2025-12-31" not in f[k + "_quarterly"]
    mixed = f["mixed_basis"]["quarterly"]
    assert mixed["op_income"] == ["2024-03-31", "2024-06-30", "2024-09-30", "2024-12-31"]
    assert mixed["gross_profit"] == ["2025-09-30"] and "net_income" not in mixed


def test_revenue_restated_but_costs_not(build):
    """JNJ 2022 上半年的营收在剥离 Kenvue 后重述过、成本没有。"""
    f = build("JNJ")
    assert f["mixed_basis"]["quarterly"]["cogs"] == ["2022-04-03", "2022-07-03"]
    q = f["revenue_quarterly"]
    assert q["2022-01-02"] == pytest.approx(24_804 * M, abs=M)         # 全年 − 前三季，都是剥离前


def test_quarters_after_a_late_restatement_of_the_nine_months(build):
    """BAC 2025 年报改了税收抵免的记法，九个月的数到 2026-10 才按新记法重报。"""
    q = build("BAC")["net_income_quarterly"]
    a = build("BAC")["net_income_annual"]
    year = [v for k, v in q.items() if k.startswith("2025")]
    assert len(year) == 4 and sum(year) == pytest.approx(a["2025-12-31"], rel=0.01)


def test_operating_income_not_derived_when_costs_are_missing(build):
    """CVX 的折旧、税费单列，营收减三项是 75B，税前利润只有 20B。"""
    f = build("CVX")
    assert f["ttm"]["op_income"]["value"] is None and not f["op_income_quarterly"]


def test_eps_filed_after_a_split_but_still_on_the_old_basis(build):
    """ISRG 2022-02 的年报在 3:1 拆股之后才交，2020 年各季的每股收益还是拆股前的 2.62、0.57…"""
    f = build("ISRG")
    q = f["eps_diluted_quarterly"]
    assert [round(q[k], 2) for k in ("2020-03-31", "2020-06-30", "2020-09-30", "2020-12-31")] == [
        0.87, 0.19, 0.87, 1.01]
    assert sum(q[k] for k in q if k.startswith("2020")) == pytest.approx(
        f["eps_diluted_annual"]["2020-12-31"], abs=0.02)
    assert "2020-03-31" in f["split_adjusted"]["eps_diluted_quarterly"]


def test_sanity_notes_are_quiet_on_ordinary_companies(build):
    for t in ("COST", "KR", "MTB", "JEF", "TAP", "IBKR", "SOFI", "STZ", "CHTR", "RKT"):
        assert build(t)["sanity"] == [], t


def test_sanity_notes():
    q = ["2025-12-31", "2026-03-31", "2026-06-30", "2026-09-30"]
    base = {"ttm": {"revenue": {"value": 100 * M}, "net_income": {"value": 40 * M, "quarters": q}},
            "revenue_quarterly": {k: 25 * M for k in q}, "revenue_annual": {},
            "eps_diluted_quarterly": {k: 1.0 for k in q}, "shares_diluted_quarterly": {k: 10 * M for k in q}}
    assert ff.sanity_notes(base) == []
    big = {**base, "ttm": {**base["ttm"], "net_income": {"value": 150 * M}}}
    assert "大于营收" in ff.sanity_notes(big)[0]
    neg = {**base, "revenue_quarterly": {**base["revenue_quarterly"], q[0]: -1.0}}
    assert "负数" in ff.sanity_notes(neg)[0]
    off = {**base, "eps_diluted_quarterly": {k: 10.0 for k in q}}
    assert "每股收益" in ff.sanity_notes(off)[0]


# ---------------------------------------------------------------- 历史带和财务数据同一套数

@pytest.mark.parametrize("ticker", [t for t in _FIX if t != "DEO"])
def test_band_rows_match_fetch_facts(build, ticker):
    """两个模块以前各写各的：SOFI 的 P/S 用了手续费收入当营收，高出 7.7 倍。"""
    f = build(ticker)
    facts = xb.prepare(companyfacts(ticker)["facts"]["us-gaap"])
    rows = {"revenue": pb.revenue_rows(facts)[1], "net_income": pb.net_income_rows(facts)[1],
            "op_income": {k: {**r, "val": r["val"] / (1 - pb.OP_TAX)}
                          for k, r in pb.op_income_rows(facts)[1].items()}}
    for item, got in rows.items():
        want = f[item + "_quarterly"]
        assert got.keys() == want.keys(), item
        for k in got:
            assert got[k]["val"] == pytest.approx(want[k], rel=0.005, abs=M), (item, k)


@pytest.fixture
def band(monkeypatch):
    pd = pytest.importorskip("pandas")
    monkeypatch.setitem(sys.modules, "yfinance", types.ModuleType("yfinance"))
    days = pd.bdate_range("2024-12-26", "2026-12-24")
    hist = pd.DataFrame({"Close": [100.0] * len(days)}, index=days)

    def run(ticker, metric):
        facts = xb.prepare(companyfacts(ticker)["facts"]["us-gaap"])
        return pb.compute_band(ticker, "t@example.com", 2, basis="trailing", metric=metric,
                               include_series=True, inputs={
                                   "facts": facts, "hist": hist, "splits": {}, "dei": {},
                                   "years": 2, "cik": 1, "taxonomy": "us-gaap"})["series"][-1]
    return run


def test_price_to_sales_uses_total_revenue(band):
    """每股营收 = TTM 营收 ÷ 稀释股数（TTM 营收见上面 _TTM 的算式）。"""
    sofi, mtb = band("SOFI", "rps"), band("MTB", "rps")
    assert sofi["ttm_eps"] == pytest.approx(3.48, abs=0.03) and sofi["ttm_period"] == "2026-09-30"
    assert mtb["ttm_eps"] == pytest.approx(67.05, abs=0.3)


def test_price_to_earnings_uses_parent_net_income(band):
    ibkr = band("IBKR", "eps")
    assert ibkr["ttm_eps"] == pytest.approx(2.61, abs=0.03)          # 四季申报合计 2.61


def test_sixteen_week_first_quarter_has_a_band(band):
    kr = band("KR", "eps")
    assert kr["ttm_period"] == "2026-11-07" and kr["ttm_eps"] == pytest.approx(5.0, abs=0.05)


def test_band_skips_a_window_with_mixed_bases(band):
    """HON 截至 2026-09-30 的四季营收有两种口径，停在上一个干净的窗口。"""
    assert band("HON", "rps")["ttm_period"] == "2026-06-30"


def test_negative_revenue_total_is_refused():
    def run(rev):
        ttm = {"revenue": {"value": rev, "end": "2026-09-30"}, "net_income": {"value": 1e6}}
        ff._flag_odd_totals(ttm)
        return ttm["revenue"]
    assert run(100e6) == {"value": 100e6, "end": "2026-09-30"}
    assert run(0)["value"] == 0 and run(None)["value"] is None            # 还没有收入的公司照出
    bad = run(-2556e6)
    assert bad["value"] is None and "负数" in bad["error"]


def test_ttm_gap_says_stale_only_when_it_is():
    """刚上市只有三季、或中间缺一季时，最新期就是今天这一期，不能说「滞后」。"""
    def item(*ends):
        return {"quarterly": {e: {"val": 1e8, "filed": "2026-11-01"} for e in ends},
                "annual": {}, "ytd": {}, "breaks": []}
    q = ("2025-12-31", "2026-03-31", "2026-06-30", "2026-09-30")
    core = ("revenue", "op_income", "net_income")
    new = ff._ttm_table({n: item(*q[1:]) for n in core}, core)
    assert all("凑不齐" in new[n]["error"] for n in core)
    t = ff._ttm_table({"revenue": item(*q), "op_income": item(q[0], *q[2:]),
                       "net_income": item(*q[:3])}, core)
    assert "凑不齐" in t["op_income"]["error"]
    assert t["net_income"]["error"] == "口径滞后：最新期 2026-06-30"


# ---------------------------------------------------------------- 优先股

def _inst(*rows):
    return {"units": {"USD": [dict(end=e, val=v, filed=f, form="10-Q") for e, v, f in rows]}}


def _bank():
    """四个季度：净利 100、归普通股 95；2025 年报起标优先股。"""
    q = [("2025-10-01", "2025-12-31"), ("2026-01-01", "2026-03-31"),
         ("2026-04-01", "2026-06-30"), ("2026-07-01", "2026-09-30")]
    filed = ["2026-02-10", "2026-05-05", "2026-08-05", "2026-11-05"]
    return {"NetIncomeLoss": D(*[(a, b, 100 * M, f) for (a, b), f in zip(q, filed)]),
            "NetIncomeLossAvailableToCommonStockholdersBasic":
                D(*[(a, b, 95 * M, f) for (a, b), f in zip(q, filed)]),
            "PreferredStockValue": _inst(("2026-09-30", 1000 * M, "2026-11-05"))}


def test_band_earnings_belong_to_common_holders():
    """GS 2025 年净利 ÷ 股数是 54.08 美元，申报的稀释 EPS 是 51.32：差的就是优先股股息。"""
    facts = _bank()
    assert {r["val"] for r in pb.net_income_rows(facts)[1].values()} == {95 * M}
    del facts["PreferredStockValue"]            # 没发过优先股：两个标签的差别是别的原因，不动
    assert {r["val"] for r in pb.net_income_rows(facts)[1].values()} == {100 * M}


def test_common_income_from_another_scope_is_not_used():
    """差得太多的不是优先股股息，是两个标签的合并范围不同。"""
    facts = _bank()
    for r in facts["NetIncomeLossAvailableToCommonStockholdersBasic"]["units"]["USD"]:
        r["val"] = 20 * M
    assert {r["val"] for r in pb.net_income_rows(facts)[1].values()} == {100 * M}


def _untagged_quarters():
    """花旗：2025 年报标了归普通股净利（年净利 400、归普通股 380），2026 年的季报不再标。"""
    f = _bank()
    f["NetIncomeLoss"]["units"]["USD"] += D(("2025-01-01", "2025-12-31", 400 * M, "2026-02-10"))["units"]["USD"]
    f["NetIncomeLossAvailableToCommonStockholdersBasic"] = D(("2025-01-01", "2025-12-31", 380 * M, "2026-02-10"))
    return f


def test_untagged_quarters_use_last_years_difference():
    f = _untagged_quarters()
    a, q, _ = pb.net_income_rows(f)
    assert a["2025-12-31"]["val"] == 380 * M
    assert [q[k]["val"] for k in ("2026-03-31", "2026-06-30", "2026-09-30")] == [95 * M] * 3
    f["PreferredStockValue"] = _inst(("2026-09-30", 0, "2026-11-05"))      # 已经赎回：不再扣
    assert pb.net_income_rows(f)[1]["2026-09-30"]["val"] == 100 * M


@pytest.mark.parametrize("preferred, want", [
    ({"2025-12-31": 1e9}, 20 * M), ({"2025-12-31": 1e9, "2026-09-30": 0}, None), ({}, None),
    ({"2014-12-31": 1e9}, None)])
def test_preferred_dividends_fall_back_to_the_last_annual_report(preferred, want):
    def item(annual, quarterly):
        return {k: {e: {"val": v, "filed": "2026-11-05"} for e, v in d.items()}
                for k, d in (("annual", annual), ("quarterly", quarterly))} | {"ytd": {}, "breaks": []}
    q = dict.fromkeys(("2025-12-31", "2026-03-31", "2026-06-30", "2026-09-30"), 100 * M)
    items = {"net_income": item({"2025-12-31": 400 * M}, q),
             "net_income_common": item({"2025-12-31": 380 * M}, {})}
    ttm = {"net_income": {"value": 400 * M, "end": "2026-09-30", "quarters": list(q)}}
    assert ff._preferred_dividends_ttm(items, ttm, preferred) == want


@pytest.mark.parametrize("common, want", [(380 * M, 20 * M), (400 * M, None), (450 * M, None),
                                          (100 * M, None), (None, None)])
def test_preferred_dividends_ttm(common, want):
    def item(v):
        return {"annual": {"2025-12-31": {"val": v, "filed": "2026-02-10"}} if v is not None else {},
                "quarterly": {}, "ytd": {}, "breaks": []}
    ttm = {"net_income": {"value": 400 * M, "end": "2025-12-31", "fiscal": True}}
    got = ff._preferred_dividends_ttm({"net_income": item(400 * M), "net_income_common": item(common)}, ttm,
                                      {"2025-12-31": 1e9})
    assert got == want


def test_preferred_tags_match_between_modules():
    assert ff.SPEC["preferred_equity"]["tags"] == pb.PREF_TAGS
    assert ff.SPEC["net_income_common"]["tags"] == [pb.NI_COMMON]
