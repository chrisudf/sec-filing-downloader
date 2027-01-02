# -*- coding: utf-8 -*-
"""financials 服务的口径组合规则与端到端重塑用例。"""
import pytest

from app.core.common import FREQ_PATTERN
from app.core.edgar import EdgarError
from app.services import financials_service as fs
from app.services import segments_service as ss


def make_inst(data: dict, n: int):
    """按 key 造 inst() 闭包，缺的 key 全 null。"""
    def inst(name):
        return data.get(name, [None] * n)
    return inst


def test_total_debt_classified():
    # AAPL 型：真非流动 + 当期到期 + 商业票据
    inst = make_inst({"lt_debt_noncurrent": [80e9],
                      "lt_debt_current": [10e9],
                      "commercial_paper": [5e9]}, 1)
    assert fs._total_debt(inst) == [95e9]


def test_total_debt_lt_total_no_double_count():
    # AT&T 型：LongTermDebt 总口径已含当期到期，只补 DebtCurrent 超出部分
    inst = make_inst({"lt_debt_total": [133_402e6],
                      "debt_current": [9_477e6],
                      "lt_debt_current": [7_386e6]}, 1)
    assert fs._total_debt(inst) == [133_402e6 + (9_477e6 - 7_386e6)]


def test_total_debt_null_over_wrong():
    # KO 型：没有任何长期腿时给 null，不许把商业票据当总债务
    inst = make_inst({"commercial_paper": [1_139e6]}, 1)
    assert fs._total_debt(inst) == [None]


def test_total_debt_combined_fallback():
    # SOFI/REIT 型：只有长短期合并口径
    inst = make_inst({"debt_combined": [3_301e6]}, 1)
    assert fs._total_debt(inst) == [3_301e6]


def test_total_debt_st_full_line_no_double_count():
    # IBM 型：ShortTermBorrowings 是整行短期债务（已含当期到期），附注又单标当期到期
    # 2026-06-30：56,212 + 5,775 = 61,987（公司口径）；旧规则得 67,759
    inst = make_inst({"lt_debt_noncurrent": [56_212e6],
                      "lt_debt_current": [5_772e6],
                      "st_borrowings": [5_775e6]}, 1)
    assert fs._total_debt(inst) == [(56_212 + 5_772 + 5_775) * 1e6]   # 旧行为保持
    assert fs._total_debt(inst, st_full_line=True) == [61_987e6]


def test_total_debt_st_full_line_absorbs_cp():
    # IBM 2019-12-31：整行 8,797 已含 CP 304 与当期到期 7,522 → 公司口径 62,899
    inst = make_inst({"lt_debt_noncurrent": [54_102e6],
                      "lt_debt_current": [7_522e6],
                      "commercial_paper": [304e6],
                      "st_borrowings": [8_797e6]}, 1)
    assert fs._total_debt(inst, st_full_line=True) == [62_899e6]


def test_total_debt_st_full_line_lt_total_branch():
    # 只有 LongTermDebt 总口径时：整行里的当期到期已在总口径中，只补超出部分
    inst = make_inst({"lt_debt_total": [60_000e6],
                      "lt_debt_current": [5_000e6],
                      "st_borrowings": [5_300e6]}, 1)
    assert fs._total_debt(inst, st_full_line=True) == [60_300e6]
    # 缺 lc 拆不开：不加（宁少勿双计）
    inst = make_inst({"lt_debt_total": [60_000e6], "st_borrowings": [5_300e6]}, 1)
    assert fs._total_debt(inst, st_full_line=True) == [60_000e6]


def test_st_full_line_detection():
    ibm = {  # 真实 IBM 形状（$B）：2018 两标签并存相等；其后 sb≈lc 多期
        "debt_current_instant": {"2018-12-31": 10.207, "2017-12-31": 6.987},
        "st_borrowings_instant": {"2018-12-31": 10.207, "2025-12-31": 6.424,
                                  "2026-03-31": 8.655, "2026-06-30": 5.775},
        "lt_debt_current_instant": {"2018-12-31": 7.051, "2025-12-31": 6.424,
                                    "2026-03-31": 7.554, "2026-06-30": 5.772},
    }
    assert fs._st_borrowings_is_full_line(ibm)
    # 只凭判据②也成立（没有 DebtCurrent 重叠期）
    only2 = {k: v for k, v in ibm.items() if k != "debt_current_instant"}
    assert fs._st_borrowings_is_full_line(only2)
    # 只凭判据①也成立（sb≈lc 的期不足两期）
    only1 = {"debt_current_instant": {"2018-12-31": 10.207},
             "st_borrowings_instant": {"2018-12-31": 10.207},
             "lt_debt_current_instant": {"2018-12-31": 7.051}}
    assert fs._st_borrowings_is_full_line(only1)
    # 按定义打标签：短借与当期到期是两笔独立的钱
    honest = {"st_borrowings_instant": {"2025-12-31": 3.0, "2026-06-30": 2.1},
              "lt_debt_current_instant": {"2025-12-31": 5.0, "2026-06-30": 4.4}}
    assert not fs._st_borrowings_is_full_line(honest)
    # 单期巧合相等不够
    once = {"st_borrowings_instant": {"2025-12-31": 5.0, "2026-06-30": 2.1},
            "lt_debt_current_instant": {"2025-12-31": 5.0, "2026-06-30": 4.4}}
    assert not fs._st_borrowings_is_full_line(once)
    # DebtCurrent == 短借 但当期到期为 0：相等是平凡的，不能当证据
    trivial = {"debt_current_instant": {"2025-12-31": 3.0},
               "st_borrowings_instant": {"2025-12-31": 3.0},
               "lt_debt_current_instant": {"2025-12-31": 0.0}}
    assert not fs._st_borrowings_is_full_line(trivial)
    assert not fs._st_borrowings_is_full_line({})


def test_nearest_instant():
    inst = {"2026-06-27": 1.0, "2026-03-28": 2.0}
    assert fs._nearest_instant(inst, ["2026-06-27"]) == [1.0]
    assert fs._nearest_instant(inst, ["2026-06-30"]) == [1.0]   # 3 天内
    assert fs._nearest_instant(inst, ["2026-09-30"]) == [None]  # 超 10 天窗口


def test_helpers():
    assert fs._add([1, None], [2, None]) == [3, None]
    assert fs._sub([5, None], [2, 1]) == [3, None]
    assert fs._ratio([1, None], [4, 4]) == [0.25, None]
    assert fs._ratio([1], [0]) == [None]


def _facts(n_quarters=5, bank=False):
    """最小合成 facts：单调递增营收，净利=营收 20%。"""
    ends = [f"202{5 + (3 + i) // 4}-{(3 + i) % 4 * 3 + 3:02d}-30"
            for i in range(n_quarters)]
    ends = ["2025-06-30", "2025-09-30", "2025-12-30", "2026-03-30",
            "2026-06-30"][:n_quarters]
    def series(mult):
        return {e: (i + 1) * mult for i, e in enumerate(ends)}
    return {
        "ticker": "TEST", "cik": 1, "bank_format": bank,
        "revenue_quarterly": series(100e6), "revenue_annual": {},
        "cogs_quarterly": series(40e6), "gross_profit_quarterly": {},
        "net_income_quarterly": series(20e6),
        "op_income_quarterly": series(30e6),
        "cfo_quarterly": series(25e6), "capex_quarterly": series(5e6),
        "ttm": {},
    }


def test_reshape_identities():
    r = fs._reshape(_facts(), {"name": "T", "fiscalYearEnd": ""}, "quarterly", 3)
    inc, cf = r["income"], r["cashflow"]
    for i in range(len(r["periods"])):
        assert inc["margins"]["net"][i] == round(
            inc["net_income"][i] / inc["revenue"][i], 4)
        assert cf["fcf"][i] == cf["ocf"][i] - cf["capex"][i]
        # 毛利回退 = 营收 - 营业成本
        assert inc["gross_profit"][i] == inc["revenue"][i] - inc["cogs"][i]


def test_reshape_wires_st_full_line_detection():
    """接线：_reshape 必须把发行人级判据传进 _total_debt（纯函数测不到调用点）。"""
    facts = _facts()
    ends = sorted(facts["revenue_quarterly"])
    facts["lt_debt_noncurrent_instant"] = {e: 56_000e6 for e in ends}
    facts["lt_debt_current_instant"] = {e: 5_772e6 for e in ends}
    facts["st_borrowings_instant"] = {e: 5_775e6 for e in ends}   # IBM 型整行
    r = fs._reshape(facts, {"name": "T"}, "quarterly", 3)
    assert r["balance"]["total_debt"] == [61_775e6] * len(ends)


def test_reshape_op_income_derived_flags():
    facts = _facts()
    facts["op_income_derived"] = {"quarterly": ["2026-03-30", "2026-06-30"]}
    r = fs._reshape(facts, {"name": "T"}, "quarterly", 3)
    assert r["income"]["op_income_derived"] == [False, False, False, True, True]
    r = fs._reshape(_facts(), {"name": "T"}, "quarterly", 3)
    assert not any(r["income"]["op_income_derived"])


def test_reshape_bank_format_suppresses_gross():
    # SOFI 教训：银行报表没有毛利概念，恰好有成本标签也不许硬算 82%
    r = fs._reshape(_facts(bank=True), {"name": "T"}, "quarterly", 3)
    assert all(v is None for v in r["income"]["cogs"])
    assert all(v is None for v in r["income"]["gross_profit"])
    assert all(v is None for v in r["income"]["margins"]["gross"])


def test_reshape_staleness_guard():
    # JPM/DUK 教训：营收标签断更时报错，不许把十年前的数据当最新画
    facts = _facts()
    facts["revenue_quarterly"] = {"2014-12-31": 1e9}
    facts["net_income_quarterly"] = {"2026-06-30": 1e9}
    with pytest.raises(EdgarError) as e:
        fs._reshape(facts, {"name": "T"}, "quarterly", 3)
    assert e.value.status == 422


def test_reshape_gap_warning():
    # XOM 教训：新申报主体断档时给 warning，不让相隔一年的柱贴着画
    facts = _facts()
    facts["revenue_quarterly"] = {"2025-06-30": 1e9, "2026-06-30": 2e9}
    facts["net_income_quarterly"] = dict(facts["revenue_quarterly"])
    facts["cfo_quarterly"] = {}
    facts["capex_quarterly"] = {}
    r = fs._reshape(facts, {"name": "T"}, "quarterly", 3)
    assert r["warning"] is not None


B = 1e9


def test_pick_securities_sparse_afs_loses_to_full_classified():
    # AMZN 季度 3 年窗实测：有价证券行 12 期齐全；AFS 只有 4 期，而且是 Anthropic
    # 可转债（中位 45.8B）。旧规则「中位数最大」选了后者：8 期空白 + 最新一期多 53B
    cls = [v * B for v in (14.6, 13.4, 12.2, 17.9, 13.0, 22.4, 28.4, 35.4,
                           27.3, 36.2, 41.3, 44.8)]
    afs = [None] * 8 + [23.7 * B, 45.8 * B, 42.2 * B, 97.9 * B]
    assert fs._pick_securities(cls, [None] * 12, afs) is cls


def test_pick_securities_afs_not_superset_is_dropped_even_when_full():
    # 定时炸弹：AMZN 再过几个季度 AFS 覆盖就过半、中位数又更大——光靠覆盖度门槛会
    # 重新选中 Anthropic 可转债。任何一期 AFS 明显小于证券行 ⇒ 不是证券合计
    cls = [27.3 * B, 36.2 * B, 41.3 * B, 44.8 * B]
    afs = [23.7 * B, 45.8 * B, 42.2 * B, 97.9 * B]
    assert not fs._afs_is_superset(afs, cls)
    assert fs._pick_securities(cls, [None] * 4, afs) is cls
    # NVDA 2026 拆行后 AFS 只剩债券腿（39.5 vs 债券+股票 52.0）：同理
    assert fs._pick_securities([38.5 * B, 52.0 * B], [None] * 2,
                               [52.1 * B, 39.5 * B]) == [38.5 * B, 52.0 * B]


def test_pick_securities_insurer_afs_total_still_wins():
    # MET：分类行零星（~5B），AFS 是整个债券组合（~300B）且逐期都大 ⇒ 仍选 AFS
    cls = [5.3 * B] * 12
    afs = [293.8 * B] * 12
    assert fs._pick_securities(cls, [18.1 * B] * 12, afs) is afs


def test_pick_securities_half_coverage_is_eligible():
    # AIG 年度：分类 4/10、无分类整行 10/10（18.8B 的其他投资）、AFS 6/10（251B 组合）。
    # 纯「覆盖度优先」会换成 18.8B 的子项；门槛是最佳覆盖的一半，AFS 6 期合格
    cls = [12.3 * B] * 4 + [None] * 6
    unc = [18.8 * B] * 10
    afs = [None] * 4 + [251.1 * B] * 6
    assert fs._pick_securities(cls, unc, afs) is afs


def test_pick_securities_unclassified_bank_and_ties():
    # SOFI：无分类整行与 AFS 同覆盖，中位数整行更大 ⇒ 整行（行为不变）
    unc, afs = [2.2 * B] * 12, [2.1 * B] * 12
    assert fs._pick_securities([None] * 12, unc, afs) is unc
    # 并列时按候选顺序取分类行
    cls = [5.0 * B] * 12
    assert fs._pick_securities(cls, [None] * 12, list(cls)) is cls
    # 三源全空：退回分类行（全 null）
    empty = [None] * 3
    assert fs._pick_securities(empty, [None] * 3, [None] * 3) is empty


def test_private_equity_gain_amzn_other_nonop():
    # AMZN 实测四季：Q3'25 / Q4'25 / Q1'26 / Q2'26
    up = [7.2 * B, 0.42 * B, 12.33 * B, 50.49 * B]
    eq = [0.15 * B, 0.86 * B, -0.88 * B, 1.3 * B]
    oth = [10.19 * B, 1.18 * B, 15.65 * B, 53.41 * B]
    # Q4'25 的 0.42B 小于同期股权投资损益 0.86B，按"可能在 eq 里"保守不单列
    assert fs._private_equity_gain(up, eq, oth) == [7.2 * B, None, 12.33 * B, 50.49 * B]


def test_private_equity_gain_inside_equity_gain_not_double_counted():
    # GOOGL 2021-03：eq 4.84 ⊇ 上调 4.68 ⇒ 不单列（否则与 equity_inv_gain 算两遍）
    assert fs._private_equity_gain([4.68 * B], [4.84 * B], [0.37 * B]) == [None]
    # NVDA 2026-04：eq 与 other_nonop 同为 ~15.9B（同一笔两次标注），上调 2.6B 在里面
    assert fs._private_equity_gain([2.6 * B], [15.94 * B], [15.93 * B]) == [None]
    # GOOGL 2022-06：eq 被有价股票浮亏拖成负数，但 other_nonop 0.26B 装不下 0.91B
    # ⇒ 只能在 eq 里；单比 eq 与上调的大小会误判
    assert fs._private_equity_gain([0.91 * B], [-0.25 * B], [0.26 * B]) == [None]
    # NVDA 2026-01：无 eq 标签、other_nonop 7.85B 装得下 1.28B ⇒ 单列
    assert fs._private_equity_gain([1.28 * B], [None], [7.85 * B]) == [1.28 * B]
    # 缺值/非正：一律不单列
    assert fs._private_equity_gain([None, 0.0, 1 * B], [None] * 3,
                                   [5 * B, 5 * B, None]) == [None, None, None]


def test_reshape_wires_securities_and_private_equity():
    """接线：_reshape 必须走新的证券选源与私募重估单列（纯函数测不到调用点）。"""
    facts = _facts()
    ends = sorted(facts["revenue_quarterly"])
    facts["st_securities_instant"] = {e: 30 * B for e in ends}
    facts["afs_securities_total_instant"] = {ends[-1]: 97.9 * B}
    # 末期 AMZN 型（单列）；倒数第二期 GOOGL 型（在股权投资损益里，不许单列）——
    # 后者保证接线走的是判定函数而不是直接透传 pe_upward_adj
    facts["pe_upward_adj_quarterly"] = {ends[-2]: 4.68 * B, ends[-1]: 50.49 * B}
    facts["equity_inv_gain_quarterly"] = {ends[-2]: 4.84 * B, ends[-1]: 1.3 * B}
    facts["other_nonop_quarterly"] = {ends[-2]: 0.37 * B, ends[-1]: 53.41 * B}
    r = fs._reshape(facts, {"name": "T"}, "quarterly", 3)
    assert r["balance"]["securities"] == [30 * B] * len(ends)
    assert r["oneoff"]["private_equity_gain"] == [None] * (len(ends) - 1) + [50.49 * B]


def _fl_facts(flq=None, fla=None, liab=None, cfo_end="2026-06-30"):
    """融资租赁用例：_facts() 的五个季度 + 末季为 cfo_end 的 TTM 现金流窗口。"""
    facts = _facts()
    facts["ttm"] = {"cfo": {"value": 100e6, "end": cfo_end}}
    facts["finance_lease_principal_quarterly"] = flq or {}
    facts["finance_lease_principal_annual"] = fla or {}
    facts["finance_lease_liability_instant"] = liab or {}
    return facts


TTM_Q = ["2025-09-30", "2025-12-30", "2026-03-30", "2026-06-30"]


def test_finance_lease_ok_sums_four_quarters_keeping_sign():
    # META 近四季 0.75/0.84/0.96/0.96B
    st = fs._finance_lease_status(_fl_facts(
        dict(zip(TTM_Q, (0.75 * B, 0.84 * B, 0.96 * B, 0.96 * B)))))
    assert st["status"] == "ok" and st["quarters"] == TTM_Q
    assert st["ttm_principal"] == pytest.approx(3.51 * B)
    # RKLB 2024-09 YTD 差分出 −0.2M：原样相加，取绝对值会多扣
    st = fs._finance_lease_status(_fl_facts(
        dict(zip(TTM_Q, (0.1e6, -0.2e6, 0.1e6, 0.1e6)))))
    assert st["ttm_principal"] == pytest.approx(0.1e6)


def test_finance_lease_incomplete_lists_missing_and_beats_annual():
    # 缺一季就扣不全；近期年报值也不能顶上（窗口不一致）
    flq = {e: 1e8 for e in TTM_Q if e != "2025-12-30"}
    st = fs._finance_lease_status(_fl_facts(flq, fla={"2025-12-30": 4e8}))
    assert st == {"status": "incomplete", "missing": ["Dec '25"]}


def test_finance_lease_annual_only_and_recency():
    # WMT 型：10-Q 不单列，只有 10-K 租赁附注（财年 1 月底）
    st = fs._finance_lease_status(_fl_facts(fla={"2026-01-31": 0.89 * B},
                                            liab={"2026-01-31": 5 * B}))
    assert st == {"status": "annual_only", "fy_end": "2026-01-31",
                  "fy_principal": 0.89 * B}
    # 早于 15 个月的年报值不算近期（INTC 停在 FY2023）
    st = fs._finance_lease_status(_fl_facts(fla={"2024-12-31": 0.1 * B}))
    assert st == {"status": "none"}


def test_finance_lease_not_disclosed_needs_recent_positive_liability():
    # AAPL 型：有融资租赁负债，本金没单独标——「没标」≠「没有」
    st = fs._finance_lease_status(_fl_facts(liab={"2025-09-27": 1.2 * B}))
    assert st == {"status": "not_disclosed", "liability_end": "2025-09-27",
                  "liability": 1.2 * B}
    # 负债为 0 或太旧（NVDA 停在 2017）：没有就是没有
    assert fs._finance_lease_status(_fl_facts(liab={"2026-06-30": 0})) == {"status": "none"}
    assert fs._finance_lease_status(_fl_facts(liab={"2017-10-29": 1e8})) == {"status": "none"}
    assert fs._finance_lease_status(_fl_facts()) == {"status": "none"}


def test_finance_lease_window_undetermined_is_none():
    # 无现金流 TTM / TTM 报错（口径滞后）：不下结论
    facts = _fl_facts()
    facts["ttm"] = {}
    assert fs._finance_lease_status(facts) is None
    facts["ttm"] = {"cfo": {"value": None, "error": "口径滞后"}}
    assert fs._finance_lease_status(facts) is None
    # 有末季没有值：FCF 卡片本身是「—」，注记也不能单独冒出来
    facts["ttm"] = {"cfo": {"value": None, "end": "2026-06-30"}}
    facts["finance_lease_principal_quarterly"] = {e: 1e6 for e in TTM_Q}
    assert fs._finance_lease_status(facts) is None
    # 末季对不上现金流季度序列，或窗口里断了一季
    assert fs._finance_lease_status(_fl_facts(cfo_end="2026-09-30")) is None
    facts = _fl_facts()
    del facts["cfo_quarterly"]["2025-12-30"]
    assert fs._finance_lease_status(facts) is None


def test_reshape_finance_lease_line_quarterly():
    """接线：季度图的扣除线与 TTM 卡片同一门槛；没过门槛整列 null，原始本金照给。"""
    flq = {e: 1e6 for e in TTM_Q}
    r = fs._reshape(_fl_facts(flq), {"name": "T"}, "quarterly", 3)
    cf = r["cashflow"]
    assert r["ttm"]["finance_lease"]["status"] == "ok"
    # 窗口外的首期没标：那一期断开，其余 = FCF − 本金
    assert cf["fcf_less_finance_lease"] == [None] + [f - 1e6 for f in cf["fcf"][1:]]
    assert cf["fcf"] == [o - c for o, c in zip(cf["ocf"], cf["capex"])]  # 原 FCF 不动

    del flq["2025-12-30"]
    r = fs._reshape(_fl_facts(flq), {"name": "T"}, "quarterly", 3)
    assert r["ttm"]["finance_lease"]["status"] == "incomplete"
    assert r["cashflow"]["fcf_less_finance_lease"] == [None] * 5
    assert r["cashflow"]["finance_lease_principal"] == [None, 1e6, None, 1e6, 1e6]

    r = fs._reshape(_facts(), {"name": "T"}, "quarterly", 3)   # 无现金流 TTM
    assert "finance_lease" not in r["ttm"]
    assert r["cashflow"]["fcf_less_finance_lease"] == [None] * 5


def test_reshape_finance_lease_line_annual_uses_latest_fy():
    # 年度图看窗口里最新财年标没标：仅年报披露的发行人（TTM 判 annual_only）年度图照画
    facts = _fl_facts(fla={"2025-12-31": 0.9 * B})
    facts["revenue_annual"] = {"2024-12-31": 10 * B, "2025-12-31": 12 * B}
    facts["cfo_annual"] = {"2024-12-31": 3 * B, "2025-12-31": 4 * B}
    facts["capex_annual"] = {"2024-12-31": 1 * B, "2025-12-31": 1.5 * B}
    r = fs._reshape(facts, {"name": "T"}, "annual", 2)
    assert r["ttm"]["finance_lease"]["status"] == "annual_only"
    assert r["cashflow"]["fcf_less_finance_lease"] == [None, pytest.approx(1.6 * B)]
    # 最新财年没标（只剩旧年）：不画
    facts["finance_lease_principal_annual"] = {"2024-12-31": 0.9 * B}
    r = fs._reshape(facts, {"name": "T"}, "annual", 2)
    assert r["cashflow"]["fcf_less_finance_lease"] == [None, None]


def test_reshape_finance_lease_bank_format_never_shown():
    # SOFI 教训：银行格式没有 FCF 卡片，年度图却单独多出一条扣除线。
    # 季度四季齐全（非银行会判 ok）与年度最新财年已标两种情形都不许出
    facts = _fl_facts({e: 1e6 for e in TTM_Q}, fla={"2025-12-31": 0.9 * B})
    facts["bank_format"] = True
    r = fs._reshape(facts, {"name": "T"}, "quarterly", 3)
    assert "finance_lease" not in r["ttm"]
    assert r["cashflow"]["fcf_less_finance_lease"] == [None] * 5
    assert r["cashflow"]["finance_lease_principal"] == [None, 1e6, 1e6, 1e6, 1e6]
    facts["revenue_annual"] = {"2024-12-31": 10 * B, "2025-12-31": 12 * B}
    facts["cfo_annual"] = {"2024-12-31": 3 * B, "2025-12-31": 4 * B}
    facts["capex_annual"] = {"2024-12-31": 1 * B, "2025-12-31": 1.5 * B}
    r = fs._reshape(facts, {"name": "T"}, "annual", 2)
    assert "finance_lease" not in r["ttm"]
    assert r["cashflow"]["fcf_less_finance_lease"] == [None, None]
    assert r["cashflow"]["finance_lease_principal"] == [None, 0.9 * B]


def test_shared_param_contract():
    # 两个端点的 freq/years 口径必须永远一致（同一常量）
    assert FREQ_PATTERN == "^(quarterly|annual)$"
    assert fs.FREQ_PATTERN is ss.FREQ_PATTERN


# ---------------------------------------------------------------- 外国发行人：季度画不了 → 自动切年度
# 2026-11-30 实测 50 只：TSM/ASML 等 31 只季度全空（季报走 6-K、不带 XBRL）；
# SHEL/BP/UL/AZN/TTE/VALE 只有半年报 6-K 带 XBRL，最新季停在 Jun '25 而年报到了 Dec '25；
# BIDU/TM/CNI 只剩 2009–2020 的零星季度。原先季度视图要么 404「没有季度营收数据」，
# 要么画一张缺最近几期、还提示「可能为重组后的新主体」的图
def _fpi_facts(form="20-F", quarterly=None, annual=None):
    f = _facts()
    f["annual_form"] = form
    f["revenue_quarterly"] = {} if quarterly is None else quarterly
    f["revenue_annual"] = annual if annual is not None else {
        "2023-12-31": 27.6e9, "2024-12-31": 28.3e9, "2025-12-31": 32.7e9}
    f["net_income_annual"] = {k: v * 0.3 for k, v in f["revenue_annual"].items()}
    return f


def test_annual_only_empty_quarterly_fpi():
    with pytest.raises(EdgarError) as e:
        fs._reshape(_fpi_facts(), {"name": "T"}, "quarterly", 3)
    assert e.value.status == 404 and e.value.code == "annual_only"
    assert "外国发行人（年报 20-F）" in e.value.msg and "6-K" in e.value.msg
    # 年度视图照常出图（前端就是切到这里）
    r = fs._reshape(_fpi_facts(), {"name": "T"}, "annual", 3)
    assert [p["end"] for p in r["periods"]] == ["2023-12-31", "2024-12-31", "2025-12-31"]


def test_annual_only_stale_quarterly_semiannual_filer():
    q = {"2024-06-30": 1e9, "2024-12-31": 1e9, "2025-03-31": 1e9, "2025-06-30": 1e9}
    with pytest.raises(EdgarError) as e:
        fs._reshape(_fpi_facts(quarterly=q), {"name": "T"}, "quarterly", 3)
    assert e.value.code == "annual_only"
    assert "Jun '25" in e.value.msg and "Dec '25" in e.value.msg


@pytest.mark.parametrize("a_end, hit", [("2026-09-30", False),    # Q4 推导失败：差 92 天
                                        ("2026-10-08", False),    # 差 100 天：不算
                                        ("2026-10-09", True)])    # 差 101 天：季度缺最近的期
def test_annual_only_stale_boundary_spares_10q_filers(a_end, hit):
    f = _facts()                       # 季度到 2026-06-30
    f["annual_form"] = "10-K"
    f["revenue_annual"] = {a_end: 10e9}
    assert (fs._annual_only_reason(f) is not None) is hit
    if not hit:
        assert len(fs._reshape(f, {"name": "T"}, "quarterly", 3)["periods"]) == 5


@pytest.mark.parametrize("form", ["20-F", "40-F", "6-K"])   # CNI 把年报装在 6-K 里交
def test_annual_only_fpi_forms(form):
    assert f"外国发行人（年报 {form}）" in fs._annual_only_reason(_fpi_facts(form=form))


def test_annual_only_non_fpi_message():
    for form in ("10-K", ""):
        msg = fs._annual_only_reason(_fpi_facts(form=form))
        assert "外国发行人" not in msg and "只有年度营收数据" in msg


def test_no_data_at_all_keeps_old_404():
    # 年度也没有：不是「切年度」能解决的，保持原报错、不带 code（前端不会去切）
    with pytest.raises(EdgarError) as e:
        fs._reshape(_fpi_facts(annual={}), {"name": "T"}, "quarterly", 3)
    assert e.value.status == 404 and e.value.code is None
    assert "没有季度营收数据" in e.value.msg


def test_gap_warning_names_6k_for_fpi():
    # PBR 型：年报停在 FY2024（SEC 缺口），季度比年度新但不连续——原因是 6-K，不是重组
    f = _facts()
    f["revenue_quarterly"] = {"2025-06-30": 1e9, "2026-06-30": 2e9}
    f["net_income_quarterly"] = dict(f["revenue_quarterly"])
    f["cfo_quarterly"], f["capex_quarterly"] = {}, {}
    f["revenue_annual"] = {"2024-12-31": 5e9}
    f["annual_form"] = "20-F"
    w = fs._reshape(f, {"name": "T"}, "quarterly", 3)["warning"]
    assert "6-K" in w and "重组" not in w
    f["annual_form"] = "10-K"
    assert "重组" in fs._reshape(f, {"name": "T"}, "quarterly", 3)["warning"]


def test_fx_note_only_for_non_usd():
    f = _facts()
    assert fs._reshape(f, {"name": "T"}, "quarterly", 3)["fx"] is None   # 缺字段 = 美元
    f.update(currency="USD", fx_to_usd=1.0, fx_asof=None)
    assert fs._reshape(f, {"name": "T"}, "quarterly", 3)["fx"] is None
    f.update(currency="EUR", fx_to_usd=1.0919, fx_asof="2026-11-30T07:12+00:00")
    assert fs._reshape(f, {"name": "T"}, "quarterly", 3)["fx"] == {
        "currency": "EUR", "rate": 1.0919, "asof": "2026-11-30T07:12+00:00"}


def test_supplement_note_only_when_filing_was_merged():
    # HDB 型：FY2026 20-F 07-29 交、SEC 接口没收录，filing_xbrl 从申报原文补上
    f = _facts()
    assert fs._reshape(f, {"name": "T"}, "quarterly", 3)["supplement"] is None
    f["filing_supplement"] = {"error": "ConnectionError: SEC down"}     # 补数失败：不注明
    assert fs._reshape(f, {"name": "T"}, "quarterly", 3)["supplement"] is None
    f["filing_supplement"] = {"form": "20-F", "report_date": "2026-03-31",
                              "filed": "2026-07-29", "accession": "0001628280-26-000001",
                              "primary_doc": "hdb.htm", "companyfacts_latest": "2025-03-31",
                              "rows": 1221}
    assert fs._reshape(f, {"name": "T"}, "quarterly", 3)["supplement"] == {
        "form": "20-F", "report_date": "2026-03-31", "filed": "2026-07-29", "label": "Mar '26"}


def test_error_handler_passes_code_only_when_set():
    import asyncio
    import json
    from app.main import edgar_error_handler
    r = asyncio.run(edgar_error_handler(None, EdgarError(404, "x", code="annual_only")))
    assert r.status_code == 404
    assert json.loads(r.body) == {"detail": "x", "code": "annual_only"}
    r = asyncio.run(edgar_error_handler(None, EdgarError(404, "y")))
    assert json.loads(r.body) == {"detail": "y"}          # 老契约逐字不变


# ---------------------------------------------------------------- 放开 IFRS（2026-11-30 用户拍板）
def test_ifrs_issuer_no_longer_rejected(monkeypatch):
    """原先 taxonomy != us-gaap 整页 404「财务图表暂不支持」；现在照常返回。"""
    import asyncio
    from app.core import edgar

    async def info(t, e):
        return {"cik": 1046179, "name": "TSMC"}
    monkeypatch.setattr(edgar, "company_info", info)
    monkeypatch.setattr(fs, "build_facts", lambda *a: {"ticker": "TSM", "taxonomy": "ifrs-full"})
    fs._facts_cache.pop("TSMX", None)
    facts, _ = asyncio.run(fs._facts_and_info("TSMX", "x@example.com"))
    assert facts["taxonomy"] == "ifrs-full"
    fs._facts_cache.pop("TSMX", None)


def _ifrs_facts():
    f = _fpi_facts(form="20-F", annual={"2024-12-31": 2.89e12, "2025-12-31": 3.81e12})
    f.update(ticker="TSM", taxonomy="ifrs-full",
             gross_profit_annual={"2024-12-31": 1.62e12, "2025-12-31": 2.28e12},
             income_tax_annual={"2025-12-31": 3.5e11},
             rnd_annual={"2025-12-31": 2.46e11})          # 只有一年有数：不算缺
    return f


def test_ifrs_gaps_and_adr_ratio():
    r = fs._reshape(_ifrs_facts(), {"name": "T"}, "annual", 2)
    assert r["taxonomy"] == "ifrs-full" and r["adr_ratio"] == 5
    # 有数的（毛利）不列；整列空的列出来，总债务排第一（空着不说会被看成没负债）
    assert r["gaps"][0] == "总债务" and "毛利" not in r["gaps"] and "研发" not in r["gaps"]
    assert {"税前利润", "回购", "分红", "SBC"} <= set(r["gaps"])
    # us-gaap 发行人不列缺口（行为不变）；年报是 10-K 的不给换股比（哪怕代码碰巧在表里）；
    # 不在换股比表里的外国发行人 adr_ratio 为 None
    us = _fpi_facts(form="10-K")
    us["ticker"] = "TSM"
    assert fs._reshape(us, {"name": "T"}, "annual", 2)["gaps"] == []
    assert fs._reshape(us, {"name": "T"}, "annual", 2)["adr_ratio"] is None
    other = _ifrs_facts()
    other["ticker"] = "ZZZZ"
    assert fs._reshape(other, {"name": "T"}, "annual", 2)["adr_ratio"] is None


def test_spec_ifrs_chart_items_declared():
    """契约：图表放开 IFRS 后靠这七项画毛利率 / 研发 / 瀑布 / 分红回购；现金流两项不推 Q4
    （IFRS 发行人没有可靠的季度 YTD，年度 − 前三季会凭空推出 Q4）。"""
    from valuation.fetch_facts import SPEC_IFRS
    assert SPEC_IFRS["cogs"]["tags"] == ["CostOfSales"]
    assert SPEC_IFRS["gross_profit"]["tags"] == ["GrossProfit"]
    assert SPEC_IFRS["rnd"]["tags"] == ["ResearchAndDevelopmentExpense"]
    assert SPEC_IFRS["pretax_income"]["tags"] == ["ProfitLossBeforeTax"]
    assert SPEC_IFRS["income_tax"]["tags"] == ["IncomeTaxExpenseContinuingOperations"]
    assert SPEC_IFRS["buyback"]["no_q4"] and SPEC_IFRS["dividends"]["no_q4"]
    assert "total_debt" not in SPEC_IFRS and "lt_debt_noncurrent" not in SPEC_IFRS


# ---------------------------------------------------------------- 季度长度、口径、TTM 每股收益
# 形状取自真实公司：COST 第四季 16–17 周、JEF 缺一季、HON/JNJ 剥离后只重述了几期、DEO 换过申报货币

def _q(ends, base=1e9):
    f = _facts()
    for name, k in (("revenue", 1.0), ("cogs", 0.4), ("op_income", 0.3), ("net_income", 0.2)):
        f[name + "_quarterly"] = {e: base * k for e in ends}
    f["cfo_quarterly"], f["capex_quarterly"] = {}, {}
    f["revenue_annual"] = {f"20{y}-12-31": 4e9 for y in range(20, 26)}
    return f


COST_Q = ["2025-08-31", "2025-11-23", "2026-02-15", "2026-05-10", "2026-08-30", "2026-11-22"]


def _warn(f, freq="quarterly", years=3):
    return fs._reshape(f, {"name": "T"}, freq, years)["warning"]


def test_sixteen_week_quarter_is_not_a_gap():
    assert _warn(_q(COST_Q)) is None


def test_gap_notice_names_the_hole():
    w = _warn(_q(["2025-08-31", "2025-11-30", "2026-05-31", "2026-08-31"]))
    assert "Nov '25 到 May '26 之间缺季度数据" in w and "重组" not in w      # 年报历史够长，不是新主体


def test_restatement_notice_names_the_shorter_side():
    f = _q(COST_Q)
    era = dict.fromkeys(COST_Q, 0)
    f["revenue_basis"] = {"breaks": [{"filed": "2026-10-22", "ratio": 0.5, "major": True}],
                          "quarterly": {**era, COST_Q[-1]: 1}, "annual": {}}
    w = _warn(f)
    assert "2026-10-22" in w and "图里 Nov '26 是新口径，其余还是原来的" in w
    f["revenue_basis"]["quarterly"] = {**dict.fromkeys(COST_Q, 1), COST_Q[0]: 0}
    assert "图里 Aug '25 是原来的口径，其余是新的" in _warn(f)
    f["revenue_basis"]["quarterly"] = dict.fromkeys(COST_Q, 1)              # 画出来的都是新口径
    assert _warn(f) is None


def test_currency_switch_notice_only_when_history_is_short():
    f = _q(COST_Q)
    f["currency_switch"] = {"currency": "GBP", "through": "2023-06-30"}
    assert "Jun '23 及以前用 GBP 申报" in _warn(f)                          # 要 12 季，只有 6 季
    f["revenue_annual"] = {f"20{y}-06-30": 4e9 for y in range(23, 27)}
    assert _warn(f, "annual", 3) is None


def test_sanity_sentences_reach_the_page():
    f = _q(COST_Q)
    f["sanity"] = ["TTM 净利大于营收"]
    assert _warn(f) == "TTM 净利大于营收"


def test_items_on_another_basis_are_left_blank():
    """JNJ 2022 上半年：营收重述过、成本没有，照除毛利率是 62%，实际 69%。"""
    f = _q(COST_Q)
    f["mixed_basis"] = {"quarterly": {"cogs": [COST_Q[1]], "op_income": [COST_Q[2]]}, "annual": {}}
    inc = fs._reshape(f, {"name": "T"}, "quarterly", 3)["income"]
    assert inc["cogs"][1] is None and inc["margins"]["gross"][1] is None
    assert inc["op_income"][2] is None and inc["margins"]["operating"][2] is None
    assert inc["margins"]["gross"][0] == pytest.approx(0.6)
    assert inc["revenue"] == [1e9] * 6                                    # 营收照画


def test_cost_and_gross_profit_fill_each_other():
    """HON：2024 年各季毛利跟着营收重述了、成本没有；去年第三季反过来。两者相加就是营收。"""
    f = _q(COST_Q)
    f["gross_profit_quarterly"] = {COST_Q[1]: 0.55e9, COST_Q[3]: 0.7e9}
    f["mixed_basis"] = {"quarterly": {"cogs": [COST_Q[1]], "gross_profit": [COST_Q[3]]}, "annual": {}}
    inc = fs._reshape(f, {"name": "T"}, "quarterly", 3)["income"]
    assert inc["cogs"][1] == pytest.approx(0.45e9) and inc["margins"]["gross"][1] == pytest.approx(0.55)
    assert inc["margins"]["gross"][3] == pytest.approx(0.6)               # 用没混口径的成本
    f["cogs_quarterly"] = {}
    f["gross_profit_quarterly"] = dict.fromkeys(COST_Q, 0.5e9)            # 从不标成本的不替它补
    assert fs._reshape(f, {"name": "T"}, "quarterly", 3)["income"]["cogs"] == [None] * 6


def _eps(q, annual=None, **ttm):
    return fs._ttm_eps({"eps_diluted_quarterly": q, "eps_diluted_annual": annual or {}, "ttm": ttm})


def test_ttm_eps_must_end_with_revenue():
    rev = {"value": 4e9, "end": "2026-11-22"}
    q = dict(zip(COST_Q, (5.87, 4.5, 4.58, 4.28, 6.4, 4.94)))
    e = _eps(q, revenue=rev)
    assert e["value"] == pytest.approx(4.58 + 4.28 + 6.4 + 4.94) and e["end"] == "2026-11-22"
    # 最新一季的每股收益推不出来：不拿更早的四季顶上（JEF 曾和旁边的净利差着两个季度）
    late = _eps({k: v for k, v in q.items() if k != COST_Q[-1]}, revenue=rev)
    assert late == {"value": None, "error": "口径滞后：最新期 2026-08-30"}
    hole = _eps({k: v for k, v in q.items() if k not in (COST_Q[1], COST_Q[3])}, revenue=rev)
    assert hole["value"] is None and "不全" in hole["error"]


def test_ttm_eps_follows_the_fiscal_year_fallback():
    rev = {"value": 28e9, "end": "2025-06-30", "fiscal": True, "note": "= FY(2025-06-30)"}
    e = _eps({}, {"2025-06-30": 1.058}, revenue=rev)
    assert (e["value"], e["fiscal"], e["note"]) == (1.06, True, "= FY(2025-06-30)")
    assert _eps({}, {}, revenue=rev) is None                              # 一期都没有：页面显示 —


def test_ttm_eps_without_revenue_uses_net_income_window():
    q = dict(zip(COST_Q, (1.0,) * 6))
    e = _eps(q, revenue={"value": None, "error": "口径不一致"}, net_income={"value": 1.0, "end": COST_Q[-1]})
    assert e["value"] == 4.0


def test_ttm_notes_merge_items_that_share_a_reason():
    ttm = {"revenue": {"value": None, "error": "口径不一致"}, "capex": {"value": None, "error": "口径不一致"},
           "net_income": {"value": 1.0, "note": "= FY(2025-06-30)", "caveat": True},
           "eps_diluted": {"value": 1.0, "note": "四季 EPS 直加"}, "cfo": {"value": 2.0}}
    assert fs.ttm_notes(ttm) == ["最近十二个月的营收、资本开支没有给数——口径不一致",
                                 "最近十二个月的净利：= FY(2025-06-30)"]
    assert fs.ttm_notes({}) == []


def test_finance_lease_window_accepts_sixteen_week_quarter():
    f = _fl_facts(dict.fromkeys(COST_Q, 1e6), cfo_end=COST_Q[-1])
    f["cfo_quarterly"] = dict.fromkeys(COST_Q, 1e9)
    st = fs._finance_lease_status(f)
    assert st["status"] == "ok" and st["ttm_principal"] == pytest.approx(4e6)


# ---- 在手订单与预收款 ----
BQ = ["2025-06-30", "2025-09-30", "2025-12-31", "2026-03-31", "2026-06-30"]


def _bk(rpo=None, rev=100.0, freq="quarterly", **liab):
    facts = {"rpo_instant": rpo or {}, "revenue_quarterly": {e: rev for e in BQ},
             **{k + "_instant": v for k, v in liab.items()}}
    return fs._backlog(facts, freq, BQ, [rev] * 5)


def test_backlog_absent_is_none_not_zero():
    assert _bk() is None
    assert _bk(contract_liab_current={e: 2.0 for e in BQ}) is None      # 占营收 0.5%，不值得一张卡
    out = _bk(deferred_revenue_current={e: 8.0 for e in BQ})            # COST 型：只有老标签
    assert out["rpo"] == [None] * 5 and out["deferred_basis"] == "current"
    assert "只画预收款" in out["note"]


def test_backlog_stopped_disclosure_is_not_drawn():
    # AMZN 型：总额标签停在 2020-06
    out = _bk({"2020-03-31": 34.0, "2020-06-30": 41.0}, contract_liab_current={e: 50.0 for e in BQ})
    assert out["rpo"] == [None] * 5 and "2020-06-30" in out["note"]


def test_backlog_ratio_and_thin_note():
    out = _bk({e: 800.0 for e in BQ})
    assert out["rpo_to_revenue"] == 2.0 and out["note"] is None
    assert out["thin"] is False
    thin = _bk({e: 4.0 for e in BQ})                                    # NVDA 型：1%
    assert thin["thin"] is True and "别用它判断需求" in thin["note"]


def test_backlog_says_when_disclosure_started():
    out = _bk({BQ[3]: 500.0, BQ[4]: 600.0})                             # MU 型：窗口中途才开始报
    assert out["rpo"][:3] == [None] * 3 and out["thin"] is False
    assert fs.period_label(BQ[3]) in out["note"] and "不是 0" in out["note"]


def test_backlog_yoy_uses_history_before_window():
    out = _bk({"2024-06-30": 400.0} | {e: 800.0 for e in BQ})
    assert out["rpo_yoy"] == [1.0, None, None, None, 0.0]


def test_contract_liability_one_basis_for_whole_window():
    # TSLA 型：总口径标签只含一部分，且季报里不全 → 用 流动+非流动
    series, vals, basis = fs._contract_liability({
        "contract_liab_total_instant": {"2025-12-31": 3.9, "2026-06-30": 3.9},
        "contract_liab_current_instant": {e: 3.0 for e in BQ},
        "contract_liab_noncurrent_instant": {e: 4.0 for e in BQ}}, BQ)
    assert vals == [7.0] * 5 and basis == "total"
    # GOOGL 型：非流动停报 → 整段只用流动，不拿总额去补
    _, vals, basis = fs._contract_liability({
        "contract_liab_total_instant": {"2025-12-31": 9.0, "2026-06-30": 9.0},
        "contract_liab_current_instant": {e: 3.0 for e in BQ},
        "contract_liab_noncurrent_instant": {"2025-06-30": 1.0}}, BQ)
    assert vals == [3.0] * 5 and basis == "current"
    # 最新一期没有数的口径不用
    assert fs._contract_liability({"contract_liab_current_instant": {BQ[0]: 3.0}}, BQ)[2] is None


def test_backlog_bank_format_hidden():
    facts = {"bank_format": True, "rpo_instant": {e: 9.0 for e in BQ}}
    assert fs._backlog(facts, "quarterly", BQ, [1.0] * 5) is None
