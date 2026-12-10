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
