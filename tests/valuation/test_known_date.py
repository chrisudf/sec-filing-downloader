# -*- coding: utf-8 -*-
"""可知日（first_filed）记晚导致整段 TTM 被陈旧守卫剔掉的两种形态（2026-12-10 全表复查）。

- COST：FY2019 原始 10-K 把整年行标成 fp=Q4，次年 10-K 才标 FY。pick 只认 FY 时 FY2019
  晚一年「可知」，Q4 由年度推出，2019-12~2020-10 的 TTM 全剔（209 天）。
- MO：2019–2020 的 10-Q 只报 EarningsPerShareBasicAndDiluted，合并股数一年后才补报；
  不认这个标签，backfill_shares_from_eps 没法把股数可知日提前。
数值取自 SEC companyfacts 原始行（只裁字段）。
"""
from valuation import pe_band as pb


def _cost_ni():
    fy = {"start": "2018-09-03", "end": "2019-09-01"}
    return {"NetIncomeLoss": {"units": {"USD": [
        dict(fy, val=3659e6, filed="2019-10-11", fp="Q4", form="10-K"),
        dict(fy, val=3659e6, filed="2020-10-07", fp="FY", form="10-K"),
        # 10-Q 里的「截至本季的 12 个月」行：长度同样落在年度区间，必须继续挡住
        dict(start="2018-05-14", end="2019-05-12", val=3500e6, filed="2019-06-06",
             fp="Q3", form="10-Q")]}}}


def test_annual_row_tagged_q4_in_10k_counts_from_original_filing():
    got = pb.pick(_cost_ni(), ["NetIncomeLoss"], "annual", {"USD"})
    assert set(got) == {"2019-09-01"}
    assert got["2019-09-01"]["first_filed"] == "2019-10-11"
    assert got["2019-09-01"]["filed"] == "2020-10-07"


def test_q4_tagged_annual_row_outside_10k_still_skipped():
    f = _cost_ni()
    f["NetIncomeLoss"]["units"]["USD"] = [dict(start="2018-09-03", end="2019-09-01", val=1.0,
                                               filed="2019-10-11", fp="Q4", form="8-K")]
    assert pb.pick(f, ["NetIncomeLoss"], "annual", {"USD"}) == {}


def test_basic_and_diluted_eps_pulls_share_known_date_forward():
    q = {"start": "2019-04-01", "end": "2019-06-30"}
    facts = {"EarningsPerShareBasicAndDiluted": {"units": {"USD/shares": [
        dict(q, val=1.07, filed="2019-07-30", fp="Q2", form="10-Q")]}}}
    eps_q = pb.pick(facts, pb.EPS_TAGS, "quarterly", {"USD/shares"})
    assert eps_q["2019-06-30"]["first_filed"] == "2019-07-30"
    sh = {"2019-06-30": {"val": 1870e6, "filed": "2020-07-30", "first_filed": "2020-02-25"}}
    ni = {"2019-06-30": {"val": 1996e6, "filed": "2019-07-30", "first_filed": "2019-07-30"}}
    pb.backfill_shares_from_eps(sh, ni, eps_q)
    assert sh["2019-06-30"]["first_filed"] == "2019-07-30"
    assert sh["2019-06-30"]["val"] == 1870e6


# ---------------------------------------------------------------- 爬升豁免（_op_backed）
def _q(vals, start_year=2020):
    ends = ["03-31", "06-30", "09-30", "12-31"]
    keys = [f"{start_year + i // 4}-{ends[i % 4]}" for i in range(len(vals))]
    return {k: {"val": v, "filed": k, "first_filed": k} for k, v in zip(keys, vals)}


def _window(d, n=4):
    return [(k, v["val"]) for k, v in sorted(d.items())][-n:]


def test_ramp_backed_by_op_and_revenue_is_exempt():
    """TSLA 2021 型：净利、营业利润、营收一起涨上去，创新高。"""
    ni = _q([0.1, 0.1, 0.1, 0.1, 0.27, 0.44, 1.14])
    op = _q([0.2, 0.2, 0.2, 0.2, 0.46, 0.47, 1.03])
    rev = _q([6.0, 6.0, 6.0, 6.0, 10.7, 10.4, 12.0])
    pool = _window(ni)
    q = pool[-1][0]
    assert pb._op_backed(q, pool, op, ni_all=ni, rev=rev)
    an, _, _ = pb._window_verdict(pool, pb.ANOM_K, {}, set(), op=op, ni_all=ni, rev=rev)
    assert an is False
    # 不给 op：行为同以前，照剔
    assert pb._window_verdict(pool, pb.ANOM_K, {}, set())[0] is True


def test_below_line_gain_not_exempt():
    """GOOG/AMZN 2026 型：净利跳升来自营业线以下，营业利润没动。"""
    ni = _q([20, 21, 22, 23, 24, 25, 26, 60])
    op = _q([25, 26, 27, 28, 29, 30, 31, 32])
    rev = _q([100, 104, 108, 112, 116, 120, 124, 140])
    pool = _window(ni)
    assert not pb._op_backed(pool[-1][0], pool, op, ni_all=ni, rev=rev)


def test_rebound_without_new_high_not_exempt():
    """META 2019 型：营业线内的罚款压低两季，之后恢复；恢复季只比前高高一点，不是爬升。"""
    ni = _q([5.0, 5.1, 5.1, 6.9, 2.4, 2.6, 6.1, 7.35])
    op = _q([6.0, 6.1, 6.1, 8.0, 3.4, 3.6, 7.1, 8.4])
    rev = _q([12, 13, 13.7, 16.9, 15.1, 16.9, 17.7, 21.1])
    pool = _window(ni)
    assert not pb._op_backed(pool[-1][0], pool, op, ni_all=ni, rev=rev)


def test_operating_gain_without_revenue_not_exempt():
    """MSTR 型：公允价值收益记在营业利润里，营收没动。"""
    ni = _q([1, 1, 1, 1, 1, 1, 1, 9])
    op = _q([1, 1, 1, 1, 1, 1, 1, 10])
    rev = _q([120, 120, 121, 120, 122, 121, 120, 123])
    pool = _window(ni)
    assert not pb._op_backed(pool[-1][0], pool, op, ni_all=ni, rev=rev)
    assert not pb._op_backed(pool[-1][0], pool, op, ni_all=ni, rev={})   # 缺营收不豁免


def test_ramp_that_falls_back_not_exempt():
    ni = _q([1, 1, 1, 1, 1, 1, 5, 0.9])
    op = _q([1, 1, 1, 1, 1, 1, 5, 0.9])
    rev = _q([10] * 6 + [20, 10])
    pool = _window(ni)
    assert not pb._op_backed(pool[2][0], pool, op, ni_all=ni, rev=rev)
