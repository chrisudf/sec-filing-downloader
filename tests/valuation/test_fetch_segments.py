# -*- coding: utf-8 -*-
"""fetch_segments 纯函数用例：合计行和重复项、改名缝合、整期取最新、Q4 推导。"""
from valuation.fetch_segments import (_build_axes, _conc_group, _derive_q4,
                                      _detect_aliases, _overlap_rules,
                                      _pick_cells, _slim, _tol)


M = 1e6


def slim_all(*cells):
    """[(成员（百万）, 总额（百万）)] 一根轴的各期 -> 每期去重后的 (成员名, 对不对得上)。"""
    cells = [({k: v * M for k, v in m.items()}, t * M) for m, t in cells]
    rules = _overlap_rules(cells)
    return [(set(m), ok) for m, ok in (_slim(m, t, rules) for m, t in cells)]


def test_parent_row_is_removed():
    # AAPL：ProductMember 和 iPhone / Mac / iPad / 穿戴并存
    a = {"IPhone": 209_586, "Services": 109_158, "Wear": 35_686, "Mac": 33_708, "IPad": 28_023,
         "ProductMember": 307_003}
    b = {"IPhone": 201_183, "Services": 96_169, "Wear": 37_005, "Mac": 29_984, "IPad": 26_694,
         "ProductMember": 294_866}
    kids = {"IPhone", "Services", "Wear", "Mac", "IPad"}
    assert slim_all((a, 416_161), (b, 391_035)) == [(kids, True), (kids, True)]


def test_parent_row_wins_over_a_convenient_subset():
    """HOOD 2026 年的三季：删掉「期权」也能把合计凑到容差以内，旧写法就这么删了，
    图上留下的是合计行「交易收入」加上没了期权的明细。"""
    q = [({"Transaction": 583, "Options": 265, "Crypto": 221, "Equities": 54, "OtherTxn": 43,
           "NetInterest": 357, "Other": 49}, 989),
         ({"Transaction": 539, "Options": 265, "Crypto": 160, "Equities": 66, "OtherTxn": 48,
           "NetInterest": 357, "Other": 93}, 989),
         ({"Transaction": 730, "Options": 304, "Crypto": 268, "Equities": 86, "OtherTxn": 72,
           "NetInterest": 456, "Other": 88}, 1_274)]
    for names, ok in slim_all(*q):
        assert ok and "Transaction" not in names and {"Options", "Crypto"} <= names


def test_parent_whose_children_changed():
    """NVDA 数据中心先按 计算 / 网络 拆，后来换成 超大客户 / 其他：两组子项都认。"""
    old = [({"DataCenter": 100 + i, "Compute": 80 + i, "Networking": 20, "Gaming": 30 + 2 * i}, 130 + 3 * i)
           for i in range(3)]
    new = [({"DataCenter": 200 + i, "Hyperscale": 120, "OtherDC": 80 + i, "Gaming": 41 + 3 * i}, 241 + 4 * i)
           for i in range(3)]
    out = slim_all(*old, *new)
    assert all(ok and "DataCenter" not in names for names, ok in out)


def test_parent_stays_when_its_children_are_incomplete():
    """老一期只列了一个子项：留合计行、去掉零星的子项，两样都留就重复了。"""
    full = [({"Ads": 70 + i, "Search": 50 + i, "YouTube": 20, "Other": 30 + 4 * i}, 100 + 5 * i)
            for i in range(3)]
    partial = ({"Ads": 60, "Search": 45, "Other": 25}, 85)
    assert slim_all(*full, partial)[-1] == ({"Ads", "Other"}, True)


def test_included_item_and_second_cut_are_removed():
    # META：美国含在美加里；AMZN：产品 / 服务是另一套切法，加起来也是总额
    meta = [({"USCanada": 60 + i, "Europe": 30, "Asia": 20, "UnitedStates": 55 + i}, 110 + i)
            for i in range(3)]
    assert all(x == ({"USCanada", "Europe", "Asia"}, True) for x in slim_all(*meta))
    amzn = [({"Online": 6_100 + 90 * i, "AWS": 3_300 + 250 * i, "Ads": 1_700 + 40 * i,
              "ProductMember": 4_720 + 70 * i, "ServiceMember": 6_380 + 310 * i}, 11_100 + 380 * i)
            for i in range(3)]
    assert all(x == ({"Online", "AWS", "Ads"}, True) for x in slim_all(*amzn))


def test_a_sum_that_fits_only_once_removes_nothing():
    """只在一期里碰巧加得上的不算规律：宁可标「对不上」，也不删成员。"""
    cells = [({"A": 60, "B": 40, "C": 100}, 200), ({"A": 70, "B": 45, "C": 90}, 205),
             ({"A": 75, "B": 50, "C": 95}, 220)]
    assert all(x == ({"A", "B", "C"}, True) for x in slim_all(*cells))
    # SOFI 分部含 Corporate/Other 调节项：对不上就标 False，不乱删
    sofi = ({"Lending": 725, "FS": 466, "Tech": 85}, 1_219)
    assert slim_all(sofi, sofi) == [({"Lending", "FS", "Tech"}, False)] * 2


def test_two_full_cuts_in_one_period_only():
    """IBM 2018 年第一季：同一份申报里两套切法各自都等于总额，柱子会画成总营收的两倍。"""
    usual = [({"Services": 120 + i, "Products": 60}, 180 + i) for i in range(4)]
    odd = ({"Services": 125, "Products": 60, "Cloud": 80, "Consulting": 70, "Infra": 35}, 185)
    assert slim_all(*usual, odd)[-1] == ({"Services", "Products"}, True)
    # 多出来的那几项凑不满一整套：不动，标「对不上」
    odd = ({"Services": 125, "Products": 60, "Cloud": 80}, 185)
    assert slim_all(*usual, odd)[-1] == ({"Services", "Products", "Cloud"}, False)


def test_slim_without_a_total():
    assert _slim({"A": 1e6}, None, ({}, [], set())) == ({"A": 1e6}, None)


def test_detect_aliases_rename():
    # MSFT：SearchAndNewsAdvertising -> SearchAdvertising，比较期同值重标
    versions = {("product", "2025-01-01", "2025-03-31"): [
        ("2025-04-30", {"SearchAndNewsAdvertisingMember": 3_504e6}),
        ("2026-04-30", {"SearchAdvertisingMember": 3_504e6}),
    ]}
    aliases = _detect_aliases(versions)
    assert aliases["product"]["SearchAndNewsAdvertisingMember"] == \
        "SearchAdvertisingMember"


def test_detect_aliases_zero_guard():
    # LLY：近零值谁都能对上，曾把 FY22 的 COVID 抗体错配成 Zepbound
    versions = {("product", "2022-01-01", "2022-12-31"): [
        ("2023-02-01", {"Covid19AntibodiesMember": 0.0}),
        ("2024-02-01", {"ZepboundMember": 0.0}),
    ]}
    assert _detect_aliases(versions) == {}


def test_detect_aliases_ambiguous_skipped():
    # 新版里两个成员同值：无法唯一判定，不缝合
    versions = {("product", "2025-01-01", "2025-03-31"): [
        ("2025-04-30", {"Old": 100e6}),
        ("2026-04-30", {"NewA": 100e6, "NewB": 100e6}),
    ]}
    assert _detect_aliases(versions) == {}


def test_pick_cells_latest_filed_and_rename():
    versions = {("product", "2025-01-01", "2025-03-31"): [
        ("2025-04-30", {"Old": 100e6, "Stay": 50e6}),
        ("2026-04-30", {"New": 100e6, "Stay": 50e6}),
    ]}
    aliases = {"product": {"Old": "New"}}
    cells = _pick_cells(versions, aliases)
    filed, members = cells[("product", "2025-01-01", "2025-03-31")]
    assert filed == "2026-04-30" and members == {"New": 100e6, "Stay": 50e6}


def test_conc_group_includes_type_and_benchmark():
    # 10-Q 会复用年度跨度上下文标应收款集中度，分组不带基准会误杀营收组
    e1 = {"start": "2025-01-01", "end": "2025-12-31",
          "dims": {"ConcentrationRiskByBenchmarkAxis": "SalesRevenueNetMember",
                   "ConcentrationRiskByTypeAxis": "CustomerConcentrationRiskMember"}}
    e2 = {"start": "2025-01-01", "end": "2025-12-31",
          "dims": {"ConcentrationRiskByBenchmarkAxis": "AccountsReceivableMember",
                   "ConcentrationRiskByTypeAxis": "CustomerConcentrationRiskMember"}}
    assert _conc_group(e1) != _conc_group(e2)


def test_build_axes_kind_split():
    cells = {("segment", "2025-01-01", "2025-03-31"): ("f", {"A": 60e6, "B": 40e6}),
             ("segment", "2025-01-01", "2025-12-31"): ("f", {"A": 240e6, "B": 160e6})}
    totals = {("2025-01-01", "2025-03-31"): [("f", 100e6)],
              ("2025-01-01", "2025-12-31"): [("f", 400e6)]}
    axes, _ = _build_axes(cells, totals)
    assert set(axes["segment"]["quarterly"]) == {"2025-03-31"}
    assert set(axes["segment"]["annual"]) == {"2025-12-31"}
    assert axes["segment"]["annual"]["2025-12-31"]["reconciled"] is True


def _versions(*filings):
    """[(申报日, 起, 止, 成员（百万）)] -> _collect_versions 的 versions / totals（总额 = 成员和）。"""
    versions, totals = {}, {}
    for filed, s, e, members in filings:
        versions.setdefault(("segment", s, e), []).append(
            (filed, {k: v * M for k, v in members.items()}))
        totals.setdefault((s, e), []).append((filed, sum(members.values()) * M))
    return versions, totals


Q = [("2022-07-01", "2022-09-30"), ("2022-10-01", "2022-12-31"), ("2023-01-01", "2023-03-31")]
FY = ("2022-07-01", "2023-06-30")


def _q4(*filings):
    versions, totals = _versions(*filings)
    aliases = _detect_aliases(versions)
    axes, rules = _build_axes(_pick_cells(versions, aliases), totals)
    _derive_q4(axes, versions, totals, aliases, rules)
    cell = axes["segment"]["quarterly"].get(FY[1])
    return cell and {k: round(v / M) for k, v in cell["members"].items()}


def test_q4_uses_one_grouping_for_all_four_numbers():
    """MSFT 2024-08 把一块业务从「个人计算」挪进「生产力」，下一年逐季重报了上一年的三季，
    年度却还是旧分组的数：各取最新会推出生产力 432 亿（实际 183 亿），合计照样对得上。"""
    old = [("2022-10-25", *Q[0], {"Prod": 160, "PC": 130}), ("2023-01-24", *Q[1], {"Prod": 170, "PC": 140}),
           ("2023-04-25", *Q[2], {"Prod": 175, "PC": 130}), ("2023-07-27", *FY, {"Prod": 688, "PC": 545})]
    regrouped = [("2024-10-30", *Q[0], {"Prod": 90, "PC": 200}), ("2025-01-29", *Q[1], {"Prod": 100, "PC": 210}),
                 ("2025-04-30", *Q[2], {"Prod": 105, "PC": 200})]
    assert _q4(*old, *regrouped) == {"Prod": 183, "PC": 145}
    # 年度也按新分组重报过：用新的那一套
    assert _q4(*old, *regrouped, ("2025-07-30", *FY, {"Prod": 410, "PC": 823})) == {"Prod": 115, "PC": 213}


def test_q4_after_a_fiscal_year_change():
    """改财年后有两个重叠的十二个月：后一个的「前三季」里有一季是刚推出来的，没有申报可取。"""
    q = {"A": 60, "B": 40}
    filings = [("2023-08-01", s, e, q) for s, e in (
        ("2022-01-01", "2022-03-31"), ("2022-04-01", "2022-06-30"), ("2022-07-01", "2022-09-30"),
        ("2023-01-01", "2023-03-31"), ("2023-04-01", "2023-06-30"))]
    versions, totals = _versions(*filings, ("2023-02-01", "2022-01-01", "2022-12-31", {"A": 250, "B": 160}),
                                 ("2023-11-20", "2022-10-01", "2023-09-30", {"A": 255, "B": 165}))
    axes, rules = _build_axes(_pick_cells(versions, {}), totals)
    _derive_q4(axes, versions, totals, {}, rules)
    assert axes["segment"]["quarterly"]["2022-12-31"]["members"] == {"A": 70 * M, "B": 40 * M}
    assert "2023-09-30" not in axes["segment"]["quarterly"]


def test_many_product_lines_do_not_hang():
    """药企的产品线有四五十项，找加总关系的组合数是指数级的：走够步数就停，不能算上几分钟。"""
    import random
    rnd = random.Random(1)
    base = [rnd.lognormvariate(5, 1.2) for _ in range(45)]
    cells = [({f"P{i}": round(b * rnd.uniform(.9, 1.1)) * M for i, b in enumerate(base)}, 0) for _ in range(12)]
    cells = [({**m, "Total": sum(m.values())}, sum(m.values())) for m, _ in cells]
    t = time.perf_counter()
    rules = _overlap_rules(cells)
    assert time.perf_counter() - t < 5
    assert all(_slim(m, total, rules)[1] for m, total in cells)       # 合计行照样去掉


def test_two_regroupings_a_year_apart_are_two():
    """IBM 2019：5 月那份改了去年同期的分法，下一年 5 月又把它自己报的数改掉。隔了 366 天，
    但被改的数就是换口径那天报的，只能是又换了一次。"""
    versions, _ = _versions(
        ("2018-05-01", "2018-01-01", "2018-03-31", {"Svc": 120, "HW": 50}),
        ("2019-05-05", "2018-01-01", "2018-03-31", {"Svc": 130, "HW": 40}),
        ("2019-05-05", "2019-01-01", "2019-03-31", {"Svc": 124, "HW": 54}),
        ("2020-05-05", "2019-01-01", "2019-03-31", {"Svc": 119, "HW": 59}),
        ("2019-08-04", "2019-04-01", "2019-06-30", {"Svc": 123, "HW": 65}),
        ("2020-08-04", "2019-04-01", "2019-06-30", {"Svc": 118, "HW": 70}))
    assert fs._regroup_dates(versions, "segment", None) == ["2019-05-05", "2020-05-05"]


def test_q4_refuses_an_impossible_negative():
    """IBM 剥离一块业务后只重报了年度：年度减三季得出 −59 亿的服务收入，不能画出来。"""
    q = [("2022-10-25", *Q[0], {"Svc": 160, "HW": 30}), ("2023-01-24", *Q[1], {"Svc": 170, "HW": 40}),
         ("2023-04-25", *Q[2], {"Svc": 175, "HW": 30})]
    assert _q4(*q, ("2024-02-01", *FY, {"Svc": 440, "HW": 160})) is None


def test_q4_pairs_the_one_line_that_was_renamed():
    q = [("2022-10-25", *Q[0], {"Advertising": 10, "Online": 50}), ("2023-01-24", *Q[1], {"Advertising": 11, "Online": 60}),
         ("2023-04-25", *Q[2], {"Advertising": 12, "Online": 55})]
    assert _q4(*q, ("2023-07-27", *FY, {"AdvertisingServices": 47, "Online": 230})) == \
        {"Advertising": 14, "Online": 65}


def test_sixteen_week_quarter_is_a_quarter():
    """COST 的第四季、KR 的第一季是 16–17 周：按 80–100 天筛会当成没有。"""
    doc = _IXBRL_DOC.replace(b"2026-04-27", b"2026-05-11").replace(b"2026-07-26", b"2026-08-30")
    assert list(_parse_instance(doc)["periods"]) == [("2026-05-11", "2026-08-30")]


def test_tol_floor():
    assert _tol(100e6) == 2e6  # 小公司容差有 $2M 下限
    assert _tol(1e12) == 5e9


# ---- instance 发现：EDGAR 目录收缩后的 -xbrl.zip 兜底 ----
import io
import json
import zipfile

import time

import pytest

from valuation.fetch_segments import (SegmentsError, _fetch_instance,
                                      _instance_names)


class _FakeResp:
    status_code = 200

    def __init__(self, content: bytes):
        self.content = content

    def json(self):
        return json.loads(self.content)


class _FakeClient:
    """按 URL 尾段路由的假 httpx.Client，只覆盖 _get 用到的接口。"""

    def __init__(self, routes: dict):
        self.routes = routes

    def get(self, url: str):
        return _FakeResp(self.routes[url.rsplit("/", 1)[-1]])


def _index_json(names):
    return json.dumps(
        {"directory": {"item": [{"name": n} for n in names]}}).encode()


def test_instance_names_prefers_extracted():
    names = ["nvda-20260726_htm.xml", "nvda-20260726.xsd",
             "nvda-20260726_cal.xml", "nvda-20260726_lab.xml"]
    assert _instance_names(names) == ["nvda-20260726_htm.xml"]


def test_instance_names_legacy_excludes_linkbases():
    names = ["nvda-20180429.xml", "nvda-20180429_cal.xml",
             "nvda-20180429_pre.xml", "nvda-20180429.xsd"]
    assert _instance_names(names) == ["nvda-20180429.xml"]


def test_fetch_instance_direct():
    idx = _index_json(["nvda-20260426_htm.xml", "other.htm"])
    client = _FakeClient({"index.json": idx,
                          "nvda-20260426_htm.xml": b"<xbrl/>"})
    assert _fetch_instance(client, 1045810, "0001045810-26-000052") == b"<xbrl/>"


def test_fetch_instance_zip_fallback():
    # NVDA 2026-08-26 实况：目录只剩 index/txt/-xbrl.zip 四件，
    # instance 在 zip 里
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("nvda-20260726_htm.xml", "<xbrl>zip</xbrl>")
        zf.writestr("nvda-20260726_lab.xml", "<lab/>")
    idx = _index_json(["0001045810-26-000075-index.html",
                       "0001045810-26-000075.txt",
                       "0001045810-26-000075-xbrl.zip"])
    client = _FakeClient({"index.json": idx,
                          "0001045810-26-000075-xbrl.zip": buf.getvalue()})
    assert _fetch_instance(
        client, 1045810, "0001045810-26-000075") == b"<xbrl>zip</xbrl>"


def test_fetch_instance_missing_raises():
    idx = _index_json(["0000000000-00-000000.txt"])
    client = _FakeClient({"index.json": idx})
    with pytest.raises(SegmentsError):
        _fetch_instance(client, 1, "0000000000-00-000000")


def test_fetch_instance_bad_zip_raises():
    idx = _index_json(["a-xbrl.zip"])
    client = _FakeClient({"index.json": idx, "a-xbrl.zip": b"not a zip"})
    with pytest.raises(SegmentsError):
        _fetch_instance(client, 1, "0000000000-00-000001")


# ---- 单申报结构性失败：降级跳过，瞬态冒泡 ----
from valuation import fetch_segments as fs


def test_collect_versions_skips_structural_failure(monkeypatch):
    parsed_ok = {"periods": {"2026-01-01|2026-03-31": {
        "total": 100e6, "axes": {"segment": {"A": 60e6, "B": 40e6}}}},
        "concentration": []}

    def fake_parse(client, cik, acc):
        if acc == "bad-acc":
            raise SegmentsError("申报 bad-acc 里找不到 XBRL instance")
        return parsed_ok

    monkeypatch.setattr(fs, "_parse_filing_cached", fake_parse)
    versions, totals, conc, skipped, dropped = fs._collect_versions(
        None, 1, [{"acc": "bad-acc", "filed": "2026-08-26"},
                  {"acc": "good-acc", "filed": "2026-05-20"}])
    assert skipped == [("bad-acc", "申报 bad-acc 里找不到 XBRL instance", False)]
    assert ("segment", "2026-01-01", "2026-03-31") in versions
    assert totals[("2026-01-01", "2026-03-31")] == [("2026-05-20", 100e6)]
    assert dropped == {}


def test_collect_versions_transient_still_raises(monkeypatch):
    def fake_parse(client, cik, acc):
        raise SegmentsError("SEC 接口返回 429: index.json", transient=True)

    monkeypatch.setattr(fs, "_parse_filing_cached", fake_parse)
    with pytest.raises(SegmentsError):
        fs._collect_versions(None, 1, [{"acc": "x", "filed": "2026-01-01"}])


# ---- iXBRL（收缩目录申报的唯一形态）解析 ----
from valuation.fetch_segments import _parse_instance

_IXBRL_DOC = b"""<?xml version="1.0" encoding="utf-8"?>
<html xmlns="http://www.w3.org/1999/xhtml"
      xmlns:ix="http://www.xbrl.org/2013/inlineXBRL"
      xmlns:xbrli="http://www.xbrl.org/2003/instance"
      xmlns:xbrldi="http://xbrl.org/2006/xbrldi"
      xmlns:us-gaap="http://fasb.org/us-gaap/2026">
<body>
<div style="display:none">
  <xbrli:context id="c-total">
    <xbrli:period><xbrli:startDate>2026-04-27</xbrli:startDate>
    <xbrli:endDate>2026-07-26</xbrli:endDate></xbrli:period>
  </xbrli:context>
  <xbrli:context id="c-segA">
    <xbrli:entity><xbrli:segment>
      <xbrldi:explicitMember dimension="us-gaap:StatementBusinessSegmentsAxis"
        >nvda:ComputeMember</xbrldi:explicitMember>
    </xbrli:segment></xbrli:entity>
    <xbrli:period><xbrli:startDate>2026-04-27</xbrli:startDate>
    <xbrli:endDate>2026-07-26</xbrli:endDate></xbrli:period>
  </xbrli:context>
  <xbrli:context id="c-conc">
    <xbrli:entity><xbrli:segment>
      <xbrldi:explicitMember dimension="us-gaap:ConcentrationRiskByBenchmarkAxis"
        >us-gaap:RevenueBenchmarkMember</xbrldi:explicitMember>
    </xbrli:segment></xbrli:entity>
    <xbrli:period><xbrli:startDate>2026-04-27</xbrli:startDate>
    <xbrli:endDate>2026-07-26</xbrli:endDate></xbrli:period>
  </xbrli:context>
</div>
<p>Revenue was $<ix:nonFraction name="us-gaap:Revenues" contextRef="c-total"
   scale="6" format="ixt:num-dot-decimal" unitRef="usd">96,221</ix:nonFraction>
   million; Compute segment $<ix:nonFraction name="us-gaap:Revenues"
   contextRef="c-segA" scale="6" format="ixt:num-dot-decimal"
   unitRef="usd">88,299</ix:nonFraction> million.
   Repeat on cover: <ix:nonFraction name="us-gaap:Revenues" contextRef="c-total"
   scale="6" format="ixt:num-dot-decimal" unitRef="usd">96,221</ix:nonFraction>.
   One customer was <ix:nonFraction name="us-gaap:ConcentrationRiskPercentage1"
   contextRef="c-conc" scale="-2" unitRef="pure">16</ix:nonFraction>%
   of revenue. Offset item: <ix:nonFraction name="us-gaap:Revenues"
   contextRef="c-bad" scale="6">1</ix:nonFraction>
</p>
</body></html>"""


def test_parse_instance_ixbrl():
    out = _parse_instance(_IXBRL_DOC)
    key = ("2026-04-27", "2026-07-26")
    assert out["periods"][key]["total"] == 96_221e6
    assert out["periods"][key]["axes"]["segment"]["ComputeMember"] == 88_299e6
    assert len(out["concentration"]) == 1
    conc = out["concentration"][0]
    assert abs(conc["value"] - 0.16) < 1e-9
    assert conc["dims"]["ConcentrationRiskByBenchmarkAxis"] == \
        "RevenueBenchmarkMember"


def test_ix_number_sign_and_zero():
    import xml.etree.ElementTree as ET
    from valuation.fetch_segments import _ix_number
    el = ET.fromstring(
        '<n xmlns:x="x" sign="-" scale="3" format="ixt:num-dot-decimal">1,5</n>')
    el.text = "1,500"
    assert _ix_number(el) == -1_500_000
    zero = ET.fromstring('<n format="ixt:fixed-zero">anything</n>')
    assert _ix_number(zero) == 0.0
    exotic = ET.fromstring('<n format="ixt:num-comma-decimal">1.234,5</n>')
    assert _ix_number(exotic) is None


def test_fetch_instance_zip_ixbrl_primary_doc():
    # 现代收缩目录实况：zip 里没有提取件，只有 iXBRL 主文档 + linkbase
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("nvda-20260726.htm", "<html>primary</html>")
        zf.writestr("nvda-20260726_lab.xml", "<lab/>")
        zf.writestr("nvda2027q2ex311.htm", "<html>exhibit</html>")
    idx = _index_json(["0001045810-26-000075.txt",
                       "0001045810-26-000075-xbrl.zip"])
    client = _FakeClient({"index.json": idx,
                          "0001045810-26-000075-xbrl.zip": buf.getvalue()})
    assert _fetch_instance(
        client, 1045810, "0001045810-26-000075") == b"<html>primary</html>"


# ---- 评审修复批：zip 边界、超大守卫、全跳过响亮报错 ----
def test_fetch_instance_zip_only_linkbases_raises():
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("a-20260101_cal.xml", "<cal/>")
        zf.writestr("a-20260101_lab.xml", "<lab/>")
    idx = _index_json(["a-xbrl.zip"])
    client = _FakeClient({"index.json": idx, "a-xbrl.zip": buf.getvalue()})
    with pytest.raises(SegmentsError):
        _fetch_instance(client, 1, "0000000000-00-000002")


def test_fetch_instance_direct_oversized_returns_none(monkeypatch):
    monkeypatch.setattr(fs, "MAX_INSTANCE_BYTES", 4)
    idx = _index_json(["a-20260101_htm.xml"])
    client = _FakeClient({"index.json": idx,
                          "a-20260101_htm.xml": b"<xbrl>toolong</xbrl>"})
    assert fs._fetch_instance(client, 1, "0000000000-00-000003") is None


def test_fetch_instance_zip_oversized_member_returns_none(monkeypatch):
    monkeypatch.setattr(fs, "MAX_INSTANCE_BYTES", 4)
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("a-20260101.htm", "<html>big ixbrl doc</html>")
    idx = _index_json(["a-xbrl.zip"])
    client = _FakeClient({"index.json": idx, "a-xbrl.zip": buf.getvalue()})
    assert fs._fetch_instance(client, 1, "0000000000-00-000004") is None


def test_fetch_instance_corrupt_member_raises_segments_error():
    # 成员 deflate 数据损坏走 zlib.error（非 BadZipFile）：必须归一为
    # SegmentsError，否则逃出结构性跳过路径、整个请求 500
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("a-20260101.xml", "<xbrl>" + "data " * 200 + "</xbrl>")
    raw = bytearray(buf.getvalue())
    off = 30 + len("a-20260101.xml") + 4  # 本地文件头(30) + 文件名 + 进 payload
    raw[off] ^= 0xFF
    idx = _index_json(["a-xbrl.zip"])
    client = _FakeClient({"index.json": idx, "a-xbrl.zip": bytes(raw)})
    with pytest.raises(SegmentsError):
        _fetch_instance(client, 1, "0000000000-00-000005")


def test_build_segments_all_skipped_raises_true_cause(monkeypatch):
    # 全军覆没不许静默返回空结果：会被服务端缓存 6h 且 404 文案把
    # 取数故障说成「公司未披露分部数据」
    monkeypatch.setattr(fs, "_list_filings", lambda c, k, cut: [
        {"acc": "a1", "filed": "2026-08-26", "report": "2026-07-26"},
        {"acc": "a2", "filed": "2026-05-20", "report": "2026-04-26"}])
    monkeypatch.setattr(fs, "_sweep_stale_cache", lambda: None)
    monkeypatch.setattr(fs, "_collect_versions", lambda c, k, p: (
        {}, {}, {}, [("a1", "申报 a1 里找不到 XBRL instance", False),
                     ("a2", "申报 a2 里找不到 XBRL instance", False)], {}))
    # 文案在 PR #16 评审后合并了两种成因，不再写死「全部」（混合批次里那是
    # 假话）——断言仍钉住"真实成因必须被携带"这个意图
    with pytest.raises(SegmentsError, match="2 份申报没读到（申报 a1 里找不到 XBRL instance）"):
        fs.build_segments("XXXX", "t@e.st", cik=1)


# ---- TR1-3 旧名 transform（NVDA 2019-2020 申报的实测形态）----

def test_parse_instance_ixbrl_tr3_names_equal_tr4():
    # 同一份文档只把 TR4 连字符名换成 TR3 无连字符旧名：解析结果必须逐位相等
    tr3 = _IXBRL_DOC.replace(b"ixt:num-dot-decimal", b"ixt3:numdotdecimal")
    out4, out3 = _parse_instance(_IXBRL_DOC), _parse_instance(tr3)
    assert out3["periods"] == out4["periods"]
    assert out3["concentration"] == out4["concentration"]
    assert out3["dropped_transforms"] == {}


def test_ix_number_tr_family_names():
    import xml.etree.ElementTree as ET
    from valuation.fetch_segments import _ix_number
    # dot-decimal 族：TR1/TR2-3/TR4 名等价（format 前缀是申报方自选文本）
    for f in ("ixt:numcommadot", "ixt3:numdotdecimal", "ixt4:num-dot-decimal"):
        el = ET.fromstring(f'<n format="{f}" scale="6">96,221</n>')
        assert _ix_number(el) == 96_221e6, f
    # zero 族
    for f in ("ixt:numdash", "ixt3:zerodash", "ixt4:fixed-zero"):
        el = ET.fromstring(f'<n format="{f}">7</n>')
        assert _ix_number(el) == 0.0, f
    # TR1 numspacedot：空格千分位
    el = ET.fromstring('<n format="ixt:numspacedot" scale="3">1 234.5</n>')
    assert _ix_number(el) == 1_234_500.0


def test_ix_number_unknown_transform_traced():
    import xml.etree.ElementTree as ET
    from valuation.fetch_segments import _ix_number
    dropped = {}
    el = ET.fromstring('<n format="ixt:num-comma-decimal">1.234,5</n>')
    assert _ix_number(el, dropped) is None
    assert dropped == {"num-comma-decimal": 1}


def test_parse_instance_unknown_transform_counted():
    # 三个营收事实全被未识别 transform 丢掉：零期 + 计数上浮（不再静默）
    doc = _IXBRL_DOC.replace(b"ixt:num-dot-decimal", b"ixt:num-comma-decimal")
    out = _parse_instance(doc)
    assert out["periods"] == {}
    assert out["dropped_transforms"] == {"num-comma-decimal": 3}


def test_collect_versions_aggregates_dropped(monkeypatch):
    monkeypatch.setattr(fs, "_parse_filing_cached", lambda c, k, a: {
        "periods": {}, "concentration": [],
        "dropped_transforms": {"num-comma-decimal": 2}})
    *_, dropped = fs._collect_versions(
        None, 1, [{"acc": "a", "filed": "f1"}, {"acc": "b", "filed": "f2"}])
    assert dropped == {"num-comma-decimal": 4}


def test_build_segments_all_dropped_raises(monkeypatch):
    # 事实全被未识别 transform 丢掉且无 skip 记录：不许 404 成「公司未披露」
    monkeypatch.setattr(fs, "_list_filings", lambda c, k, cut: [
        {"acc": "a1", "filed": "2026-08-26", "report": "2026-07-26"}])
    monkeypatch.setattr(fs, "_sweep_stale_cache", lambda: None)
    monkeypatch.setattr(fs, "_collect_versions", lambda c, k, p: (
        {}, {}, {}, [], {"num-comma-decimal": 40}))
    with pytest.raises(SegmentsError, match="transform"):
        fs.build_segments("XXXX", "t@e.st", cik=1)


# ---- PR #16 评审：计数范围与零期护栏的成因 ----

def test_dropped_transforms_ignores_unrelated_concepts():
    """transform 丢弃计数只该覆盖营收/集中度 concept。

    申报里随便一个无关事实（股数、每股股利……）用了未识别 transform，就会被
    算进 dropped_transforms；对一家本来就没披露分部营收的公司，零期护栏于是
    把「公司没这个披露」报成「解析器故障」，成功结果也会挂上误导性告警。"""
    doc = _IXBRL_DOC.replace(b'name="us-gaap:Revenues"',
                             b'name="us-gaap:CommonStockSharesOutstanding"')
    doc = doc.replace(b"ixt:num-dot-decimal", b"ixt:num-comma-decimal")
    out = _parse_instance(doc)
    assert out["periods"] == {}          # 无关 concept 本就不产期间
    assert out["dropped_transforms"] == {}


def test_zero_period_error_carries_both_causes(monkeypatch):
    """混合批次：一份缺 instance + 其余败给未识别 transform。

    两个护栏原来是先后两条 if，skip 分支先命中并宣称「全部取不到 instance」——
    对有 instance 只是丢了事实的那几份是假话，而唯一可行动的信息（transform
    名）被整条吞掉。"""
    monkeypatch.setattr(fs, "_list_filings", lambda c, k, cut: [
        {"acc": "a1", "filed": "2026-08-26", "report": "2026-07-26"},
        {"acc": "a2", "filed": "2026-05-20", "report": "2026-04-26"}])
    monkeypatch.setattr(fs, "_sweep_stale_cache", lambda: None)
    monkeypatch.setattr(fs, "_collect_versions", lambda c, k, p: (
        {}, {}, {}, [("a1", "申报 a1 里找不到 XBRL instance", False)],
        {"num-comma-decimal": 7}))
    with pytest.raises(SegmentsError) as e:
        fs.build_segments("XXXX", "t@e.st", cik=1)
    msg = str(e.value)
    assert "XBRL instance" in msg          # 成因一仍在
    assert "num-comma-decimal" in msg      # 成因二：可行动的名字不许被吞掉
    assert "全部" not in msg               # 混合批次里"全部"是假话


# ---- 读不了的申报：说清楚是哪种，太大的记下来、没下全的不记 ----

@pytest.fixture
def one_filing(monkeypatch, tmp_path):
    monkeypatch.setattr(fs, "CACHE_DIR", tmp_path)
    box = {"content": _IXBRL_DOC, "calls": 0}

    def fetch(client, cik, acc):
        box["calls"] += 1
        return box["content"]
    monkeypatch.setattr(fs, "_fetch_instance", fetch)
    return box


def test_oversized_filing_is_reported_and_remembered(one_filing):
    one_filing["content"] = None
    for _ in range(2):
        with pytest.raises(SegmentsError, match="超过 30 MB") as e:
            fs._parse_filing_cached(None, 1, "0-0-1")
        assert not e.value.transient and not e.value.retry
    assert one_filing["calls"] == 1             # 58 MB 的文件不要每次都重下


def test_truncated_filing_is_reported_but_not_cached(one_filing):
    one_filing["content"] = _IXBRL_DOC[:900]
    with pytest.raises(SegmentsError, match="不完整") as e:
        fs._parse_filing_cached(None, 1, "0-0-1")
    assert e.value.retry
    one_filing["content"] = _IXBRL_DOC          # 下一次下全了就好
    assert fs._parse_filing_cached(None, 1, "0-0-1")["periods"]
    assert fs._parse_filing_cached(None, 1, "0-0-1")["periods"] and one_filing["calls"] == 2


def test_nothing_readable_because_of_truncated_files_is_transient(monkeypatch):
    monkeypatch.setattr(fs, "_list_filings", lambda c, k, cut: [
        {"acc": "a1", "filed": "2026-08-26", "report": "2026-07-26"}])
    monkeypatch.setattr(fs, "_sweep_stale_cache", lambda: None)
    monkeypatch.setattr(fs, "_collect_versions", lambda c, k, p: (
        {}, {}, {}, [("a1", "XBRL 文件不完整，读不了", True)], {}))
    with pytest.raises(SegmentsError) as e:
        fs.build_segments("XXXX", "t@e.st", cik=1)
    assert e.value.transient
