# -*- coding: utf-8 -*-
"""拆股口径：从重述痕迹里找出拆股，把还停在拆前口径的每股收益 / 股数换算过来。

场景都来自真实公司（比例、日期照抄，数值取整）：NVDA、ISRG、GE、GOOGL、DXCM、PANW、
富国银行、SIRI。不联网。"""
from valuation.fetch_facts import (SPEC, _to_latest_basis, assemble_series, detect_splits,
                                   pick, pick_rows)

BASIC = "WeightedAverageNumberOfSharesOutstandingBasic"
BOTH = "WeightedAverageNumberOfShareOutstandingBasicAndDiluted"
DILUTED = "WeightedAverageNumberOfDilutedSharesOutstanding"
EPS = "EarningsPerShareDiluted"


def U(unit, *rows, form="10-K"):
    """rows: (start, end, val, filed)"""
    return {"units": {unit: [{"start": s, "end": e, "val": v, "filed": f, "form": form}
                             for s, e, v, f in rows]}}


def Q(year, q):
    """日历季度的 (start, end)"""
    start = ("01-01", "04-01", "07-01", "10-01")[q - 1]
    end = ("03-31", "06-30", "09-30", "12-31")[q - 1]
    return f"{year}-{start}", f"{year}-{end}"


def restated(tag, unit, periods, old, new, old_filed, new_filed):
    """同一批期间：先按旧口径报一次，再按新口径重述一次。"""
    rows = []
    for (s, e), fo, fn in zip(periods, old_filed, new_filed):
        rows += [(s, e, old, fo), (s, e, new, fn)]
    return {tag: U(unit, *rows)}


def test_single_split_boundary_is_first_new_basis_filing():
    # NVDA 2024 年 1 拆 10：拆后第一份 10-Q（08-28）重述了去年同季
    facts = restated(DILUTED, "shares", [Q(2023, 2), Q(2023, 3)], 2_500e6, 25_000e6,
                     ["2023-08-25", "2023-11-21"], ["2024-08-28", "2024-11-20"])
    (e,) = detect_splits(facts)
    assert e["filed"] == "2024-08-28" and e["ratio"] == 10.0
    assert e["support"] == 2 and e["source"] == "shares"


def test_two_splits_same_ratio_stay_separate_and_wide_span_is_explained():
    # ISRG：2017、2021 各 1 拆 3。隔了很多年才再次列报的那一期（9 倍）被两次拆股连乘解释掉，
    # 不能当成第三次拆股
    facts = {DILUTED: U(
        "shares",
        *[r for (s, e), fo, fn in zip([Q(2016, 3), Q(2016, 4)], ["2016-10-20", "2017-02-03"],
                                      ["2017-10-20", "2018-02-02"])
          for r in ((s, e, 39e6, fo), (s, e, 117e6, fn))],
        *[r for (s, e), fo, fn in zip([Q(2020, 3), Q(2020, 4)], ["2020-10-20", "2021-02-10"],
                                      ["2021-10-20", "2022-02-03"])
          for r in ((s, e, 120e6, fo), (s, e, 360e6, fn))],
        ("2015-01-01", "2015-12-31", 38e6, "2016-02-02"),
        ("2015-01-01", "2015-12-31", 342e6, "2022-02-03"))}
    events = detect_splits(facts)
    assert [(e["filed"], e["ratio"]) for e in events] == [("2017-10-20", 3.0), ("2021-10-20", 3.0)]
    assert events[0]["support"] == 3 and events[1]["support"] == 3     # 各 2 期 + 那条 9 倍的


def test_reverse_split():
    # GE 2021 年 8 合 1
    facts = restated(DILUTED, "shares", [Q(2020, 3), Q(2020, 4)], 8_760e6, 1_095e6,
                     ["2020-10-28", "2021-02-12"], ["2021-10-26", "2022-02-11"])
    (e,) = detect_splits(facts)
    assert e["ratio"] == 0.125 and e["filed"] == "2021-10-26"


def test_basic_shares_beat_diluted():
    # DXCM 2022：1 拆 4 的同时换了可转债稀释算法，稀释股数重述 4.29 倍，基本股数正好 4 倍
    periods, of, nf = [Q(2021, 2), Q(2021, 3)], ["2021-07-29", "2021-10-28"], ["2022-07-28", "2022-10-27"]
    facts = {**restated(DILUTED, "shares", periods, 100e6, 428.9e6, of, nf),
             **restated(BASIC, "shares", periods, 96e6, 384e6, of, nf)}
    (e,) = detect_splits(facts)
    assert e["ratio"] == 4.0


def test_tag_switch_from_basic_and_diluted():
    # PANW 2022：亏损期只报「基本和稀释」合一的概念，转盈利后的 10-Q 改报两个，
    # 比较数也换了概念。按期间对齐才能在拆后第一份 10-Q（11-18）就认出来
    s, e = Q(2021, 3)
    facts = {BOTH: U("shares", (s, e, 97.6e6, "2021-11-19"), ("2021-01-01", "2021-03-31", 96e6, "2021-05-21")),
             BASIC: U("shares", (s, e, 292.9e6, "2022-11-18"), ("2021-01-01", "2021-03-31", 288e6, "2023-05-24"))}
    (ev,) = detect_splits(facts)
    assert ev["filed"] == "2022-11-18" and ev["ratio"] == 3.0


def test_eps_only_when_no_share_counts():
    # GOOGL 2022 年 1 拆 20：双类股的股数带维度，companyfacts 里没有，只能看 EPS
    facts = restated(EPS, "USD/shares", [Q(2021, 2), Q(2021, 3), Q(2021, 4)], 27.26, 1.36,
                     ["2021-07-28", "2021-10-27", "2022-02-02"],
                     ["2022-07-27", "2022-10-26", "2023-02-03"])
    (e,) = detect_splits(facts)
    assert e["ratio"] == 20.0 and e["filed"] == "2022-07-27" and e["source"] == "eps"


def test_eps_restatement_without_share_change_is_not_a_split():
    # 富国银行 2021：改会计政策，2020 年各季 EPS 重述约 1.5 倍；股数照常在报、一股没变
    periods, of, nf = [Q(2020, 2), Q(2020, 3)], ["2020-08-04", "2020-11-02"], ["2021-07-28", "2021-11-01"]
    facts = {**restated(EPS, "USD/shares", periods, -0.66, -0.99, of, nf),
             **restated(DILUTED, "shares", periods, 4_100e6, 4_100e6, of, nf)}
    assert detect_splits(facts) == []


def test_small_eps_is_too_noisy_to_count():
    # 0.08 → 0.01 的比值是 8，其实是 1 拆 10 加两位小数舍入；这种不拿来当证据
    facts = restated(EPS, "USD/shares", [Q(2021, 2), Q(2021, 3)], 0.08, 0.01,
                     ["2021-07-28", "2021-10-27"], ["2022-07-27", "2022-10-26"])
    assert detect_splits(facts) == []


def test_odd_ratio_is_left_alone():
    # SIRI 2024：并购换股，股数追溯重述 0.0931 倍 —— 不是整比例，不碰
    facts = restated(DILUTED, "shares", [Q(2023, 3), Q(2023, 4)], 3_900e6, 363e6,
                     ["2023-10-31", "2024-02-01"], ["2024-10-31", "2025-01-30"])
    assert detect_splits(facts) == []


def test_scale_errors_are_not_splits():
    # 漏标千 / 百万（KO、MCD 都出过）差 1000 倍、100 万倍：归 _fix_share_scale 管
    for factor in (1000, 1e6, 0.001):
        facts = restated(DILUTED, "shares", [Q(2018, 2), Q(2018, 3)], 4_300e6, 4_300e6 * factor,
                         ["2018-07-26", "2018-10-25"], ["2019-07-25", "2019-10-24"])
        assert detect_splits(facts) == []


def test_single_period_is_not_enough():
    facts = restated(DILUTED, "shares", [Q(2023, 2)], 100e6, 200e6, ["2023-08-01"], ["2024-08-01"])
    assert detect_splits(facts) == []


def test_ordinary_restatements_and_proxy_rows_ignored():
    facts = restated(DILUTED, "shares", [Q(2023, 2), Q(2023, 3)], 100e6, 104e6,
                     ["2023-08-01", "2023-11-01"], ["2024-08-01", "2024-11-01"])
    assert detect_splits(facts) == []
    # 委托书里的行不算数（它不是财报，量纲常常是错的）
    facts = {DILUTED: {"units": {"shares": [
        {"start": s, "end": e, "val": v, "filed": f, "form": form}
        for (s, e), v, f, form in ((Q(2023, 2), 100e6, "2023-08-01", "10-Q"),
                                   (Q(2023, 2), 200e6, "2024-04-01", "DEF 14A"),
                                   (Q(2023, 3), 100e6, "2023-11-01", "10-Q"),
                                   (Q(2023, 3), 200e6, "2024-04-01", "DEF 14A"))]}}}
    assert detect_splits(facts) == []


# --------------------------------------------------------------------------
# 换算
# --------------------------------------------------------------------------

SPLITS = [{"filed": "2021-08-20", "ratio": 4.0}, {"filed": "2024-08-28", "ratio": 10.0}]


def test_to_latest_basis_stacks_events_by_filed_date():
    rows = {"a": {"val": 4.0, "filed": "2020-02-20"},      # 早于两次：÷40
            "b": {"val": 4.0, "filed": "2023-02-24"},      # 夹在中间：÷10
            "c": {"val": 4.0, "filed": "2024-08-28"},      # 分界日当天的申报已经是新口径
            "d": {"val": 4.0, "filed": ""}}                # 没有 filed 判不了，不动
    assert _to_latest_basis(rows, SPLITS, -1) == ["a", "b"]
    assert [rows[k]["val"] for k in "abcd"] == [0.1, 0.4, 4.0, 4.0]
    shares = {"a": {"val": 1e6, "filed": "2020-02-20"}}
    _to_latest_basis(shares, SPLITS, +1)
    assert shares["a"]["val"] == 40e6


def test_pick_and_pick_rows_agree():
    facts = {"A": U("USD", ("2025-01-01", "2025-03-31", 100, "2025-05-01"),
                    ("2025-01-01", "2025-03-31", 105, "2026-05-01"))}
    assert pick_rows(facts, ["A"], "quarterly") == {"2025-03-31": {"val": 105, "filed": "2026-05-01"}}
    assert pick(facts, ["A"], "quarterly") == {"2025-03-31": 105}


def _nvda_like():
    """FY2024（截至 2024-01）：Q1 只在拆前报过，Q2 / Q3 在拆后被当比较数重述过，年度在 FY2025
    年报里重述过。FY2022 年度只在拆前报过。"""
    return {EPS: U(
        "USD/shares",
        ("2021-02-01", "2022-01-30", 3.85, "2022-03-18"),          # 拆前，再没人提
        ("2023-01-30", "2024-01-28", 11.93, "2024-02-21"),
        ("2023-01-30", "2024-01-28", 1.19, "2025-02-26"),          # 拆后重述
        ("2023-01-30", "2023-04-30", 0.82, "2023-05-26"),          # 拆前，再没人提
        ("2023-05-01", "2023-07-30", 2.48, "2023-08-25"),
        ("2023-05-01", "2023-07-30", 0.25, "2024-08-28"),
        ("2023-07-31", "2023-10-29", 3.71, "2023-11-21"),
        ("2023-07-31", "2023-10-29", 0.37, "2024-11-20")),
        DILUTED: U(
        "shares",
        ("2021-02-01", "2022-01-30", 2_535e6, "2022-03-18"),
        ("2023-01-30", "2024-01-28", 2_494e6, "2024-02-21"),
        ("2023-01-30", "2024-01-28", 24_940e6, "2025-02-26"),
        ("2023-05-01", "2023-07-30", 2_499e6, "2023-08-25"),
        ("2023-05-01", "2023-07-30", 24_990e6, "2024-08-28"),
        ("2023-07-31", "2023-10-29", 2_494e6, "2023-11-21"),
        ("2023-07-31", "2023-10-29", 24_940e6, "2024-11-20"))}


def test_assemble_series_converts_before_deriving_q4():
    facts = _nvda_like()
    splits = detect_splits(facts)
    assert [(e["filed"], e["ratio"]) for e in splits] == [("2024-08-28", 10.0)]

    # 不换算：年度 3.85 挨着 1.19；Q4 = 1.19 − (0.82 + 0.25 + 0.37) = −0.25，方向都反了
    annual, quarterly = assemble_series(facts, "eps_diluted")
    assert annual["2022-01-30"] == 3.85
    assert round(quarterly["2024-01-28"], 2) == -0.25

    log: dict = {}
    annual, quarterly = assemble_series(facts, "eps_diluted", splits=splits, split_log=log)
    assert round(annual["2022-01-30"], 3) == 0.385 and annual["2024-01-28"] == 1.19
    assert round(quarterly["2023-04-30"], 3) == 0.082
    assert round(quarterly["2024-01-28"], 2) == 0.49           # 真实值
    assert log == {"eps_diluted_annual": {"2022-01-30"}, "eps_diluted_quarterly": {"2023-04-30"}}

    annual, _ = assemble_series(facts, "shares_diluted", splits=splits)
    assert annual == {"2022-01-30": 25_350e6, "2024-01-28": 24_940e6}


def test_amount_series_are_never_touched():
    facts = {**_nvda_like(),
             "NetIncomeLoss": U("USD", ("2021-02-01", "2022-01-30", 9_752e6, "2022-03-18"))}
    log: dict = {}
    annual, _ = assemble_series(facts, "net_income", splits=detect_splits(facts), split_log=log)
    assert annual == {"2022-01-30": 9_752e6} and log == {}
    assert SPEC["net_income"]["split"] == 0
    assert SPEC["eps_diluted"]["split"] == -1 and SPEC["shares_diluted"]["split"] == 1


def test_wired_into_build_facts():
    # 接线哨兵：检测和换算必须在 build_facts 主流程里，且换算要传进 assemble_series
    import inspect
    from valuation.fetch_facts import build_facts
    src = inspect.getsource(build_facts)
    assert "detect_splits(facts, spec)" in src and "splits=splits" in src
    assert 'out["splits"] = splits' in src


# --------------------------------------------------------------------------
# 图表上的说明
# --------------------------------------------------------------------------

def test_chart_note_only_when_window_has_converted_periods():
    from app.services.financials_service import _split_note
    facts = {"splits": [{"filed": "2021-08-20", "ratio": 4.0, "support": 14, "source": "shares"},
                        {"filed": "2024-08-28", "ratio": 10.0, "support": 14, "source": "shares"}],
             "split_adjusted": {"eps_diluted_annual": ["2021-01-31", "2022-01-30"],
                                "shares_diluted_annual": ["2022-01-30"]}}
    note = _split_note(facts, "annual", ["2022-01-30", "2023-01-29", "2024-01-28"])
    assert note == {"events": [{"ratio": 10.0, "filed": "2024-08-28"}], "periods": ["2022-01-30"]}
    assert _split_note(facts, "annual", ["2025-01-26", "2026-01-25"]) is None
    assert _split_note(facts, "quarterly", ["2022-01-30"]) is None
    assert _split_note({}, "annual", ["2022-01-30"]) is None
