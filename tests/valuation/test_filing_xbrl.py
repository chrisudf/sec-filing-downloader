# -*- coding: utf-8 -*-
"""filing_xbrl：companyfacts 落后于最新年报时，读申报自带的 XBRL 实例补齐。

夹具 tests/fixtures/tsm_20f_fy2025_min.xml 裁自真实 TSM FY2025 20-F（0001628280-26-025362，
2026-04-16 交）的 tsm-20251231_htm.xml——SEC companyfacts 到 2026-11-30 仍没收录这份申报
（2026-04-09 起的 IFRS 20-F 全缺），TSM 在 companyfacts 里停在 FY2024。"""
import inspect
import json
from datetime import date
from pathlib import Path
from types import SimpleNamespace

import pytest

from valuation import filing_xbrl as fx

FIX = Path(__file__).resolve().parents[1] / "fixtures" / "tsm_20f_fy2025_min.xml"
TSM_CIK = 1046179
META = {"form": "20-F", "report_date": "2025-12-31", "filed": "2026-04-16",
        "accession": "0001628280-26-025362", "primary_doc": "tsm-20251231.htm"}
TODAY = date(2026, 11, 30)


def _by_end(rows):
    return {r["end"]: r["val"] for r in rows}


# ---------------------------------------------------------------- 解析实例
def test_parse_instance_real_tsm_shape():
    out = fx.parse_instance(FIX.read_bytes(), META)
    assert set(out) == {"ifrs-full"}      # dei 在这份夹具里只有文本事实；tsm: 扩展不收
    g = out["ifrs-full"]
    rev = g["RevenueFromContractsWithCustomers"]["units"]
    # 带维度（ProductsAndServicesAxis = Wafer）的那条 FY2025 营收被跳过
    assert _by_end(rev["TWD"]) == {"2024-12-31": 2894307700000, "2025-12-31": 3809054300000}
    assert _by_end(rev["USD"]) == {"2025-12-31": 121423500000}     # 便利折算列，单位分开
    assert g["DilutedEarningsLossPerShare"]["units"]["TWD/shares"][0]["val"] == 65.47
    assert g["AdjustedWeightedAverageShares"]["units"]["shares"][0]["val"] == 25930600000
    cash = g["CashAndCashEquivalents"]["units"]["TWD"][0]
    assert "start" not in cash and cash["end"] == "2025-12-31"       # 时点没有 start
    row = rev["TWD"][0]
    assert {k: row[k] for k in ("accn", "fy", "fp", "form", "filed")} == {
        "accn": "0001628280-26-025362", "fy": 2025, "fp": "FY", "form": "20-F",
        "filed": "2026-04-16"}
    assert not any("tsm" in k.lower() for k in g)


SYN = """<?xml version="1.0"?>
<xbrli:xbrl xmlns:xbrli="http://www.xbrl.org/2003/instance"
  xmlns:us-gaap="http://fasb.org/us-gaap/2025" xmlns:dei="http://xbrl.sec.gov/dei/2025"
  xmlns:srt="http://fasb.org/srt/2025" xmlns:iso4217="http://www.xbrl.org/2003/iso4217"
  xmlns:xbrldi="http://xbrl.org/2006/xbrldi"
  xmlns:xsi="http://www.w3.org/2001/XMLSchema-instance">
  <xbrli:context id="d"><xbrli:entity><xbrli:identifier scheme="x">1</xbrli:identifier></xbrli:entity>
    <xbrli:period><xbrli:startDate>2025-01-01</xbrli:startDate><xbrli:endDate>2025-12-31</xbrli:endDate></xbrli:period></xbrli:context>
  <xbrli:context id="sc"><xbrli:entity><xbrli:identifier scheme="x">1</xbrli:identifier></xbrli:entity>
    <xbrli:period><xbrli:startDate>2025-01-01</xbrli:startDate><xbrli:endDate>2025-12-31</xbrli:endDate></xbrli:period>
    <xbrli:scenario><xbrldi:explicitMember dimension="a:B">a:C</xbrldi:explicitMember></xbrli:scenario></xbrli:context>
  <xbrli:context id="sg"><xbrli:entity><xbrli:identifier scheme="x">1</xbrli:identifier>
    <xbrli:segment><xbrldi:explicitMember dimension="srt:ProductOrServiceAxis">a:Wafer</xbrldi:explicitMember></xbrli:segment></xbrli:entity>
    <xbrli:period><xbrli:startDate>2025-01-01</xbrli:startDate><xbrli:endDate>2025-12-31</xbrli:endDate></xbrli:period></xbrli:context>
  <xbrli:unit id="usd"><xbrli:measure>iso4217:USD</xbrli:measure></xbrli:unit>
  <xbrli:unit id="weird"><xbrli:measure>iso4217:USD</xbrli:measure><xbrli:measure>iso4217:EUR</xbrli:measure></xbrli:unit>
  <dei:DocumentFiscalYearFocus contextRef="d">2025</dei:DocumentFiscalYearFocus>
  <dei:DocumentFiscalPeriodFocus contextRef="d">FY</dei:DocumentFiscalPeriodFocus>
  <us-gaap:Revenues contextRef="sg" unitRef="usd" decimals="-6">60000000</us-gaap:Revenues>
  <us-gaap:SegmentOnlyFact contextRef="sg" unitRef="usd">9</us-gaap:SegmentOnlyFact>
  <us-gaap:Revenues contextRef="d" unitRef="usd" decimals="-6">100000000</us-gaap:Revenues>
  <us-gaap:Revenues contextRef="d" unitRef="usd" decimals="-6">100000000</us-gaap:Revenues>
  <us-gaap:Revenues contextRef="sc" unitRef="usd" decimals="-6">7</us-gaap:Revenues>
  <us-gaap:CostOfRevenue contextRef="d" unitRef="usd" xsi:nil="true"/>
  <us-gaap:GrossProfit contextRef="d" unitRef="weird">5</us-gaap:GrossProfit>
  <us-gaap:OperatingIncomeLoss contextRef="d" unitRef="usd">-1.5E7</us-gaap:OperatingIncomeLoss>
  <us-gaap:NetIncomeLoss contextRef="d" unitRef="usd">n/a</us-gaap:NetIncomeLoss>
  <srt:SomeSrtFact contextRef="d" unitRef="usd">3</srt:SomeSrtFact>
</xbrli:xbrl>"""


def test_parse_instance_skips_nil_dup_scenario_and_odd_units():
    out = fx.parse_instance(SYN.encode(), {**META, "form": "10-K"})
    g = out["us-gaap"]
    # 重复只留一条；segment / scenario 带维度的不收——哪怕分部那条排在合并口径前面
    assert g["Revenues"]["units"]["USD"] == [{
        "start": "2025-01-01", "end": "2025-12-31", "val": 100000000,
        "accn": META["accession"], "fy": 2025, "fp": "FY", "form": "10-K",
        "filed": META["filed"]}]
    assert "SegmentOnlyFact" not in g
    assert type(g["Revenues"]["units"]["USD"][0]["val"]) is int     # 同 companyfacts：整数存整数
    assert g["OperatingIncomeLoss"]["units"]["USD"][0]["val"] == -1.5e7   # 科学计数法
    assert "CostOfRevenue" not in g          # nil
    assert "GrossProfit" not in g            # 两个 measure 的怪单位
    assert "NetIncomeLoss" not in g          # 不是数
    assert out["srt"]["SomeSrtFact"]["units"]["USD"][0]["val"] == 3


# ---------------------------------------------------------------- 纯函数
def _cf(rows, tax="ifrs-full", tag="Revenue", unit="TWD"):
    return {"facts": {tax: {tag: {"units": {unit: rows}}}}}


def test_newest_annual_end_ignores_quarters_and_dei():
    resp = _cf([{"start": "2024-01-01", "end": "2024-12-31", "val": 1, "accn": "a"},
                {"start": "2025-01-01", "end": "2025-03-31", "val": 1, "accn": "b"}])
    resp["facts"]["dei"] = {"X": {"units": {"shares": [
        {"start": "2025-01-01", "end": "2025-12-31", "val": 1}]}}}
    resp["facts"]["us-gaap"] = {"Y": {"units": {"USD": [{"end": "2026-06-30", "val": 1}]}}}
    assert fx.newest_annual_end(resp) == "2024-12-31"
    assert fx.newest_annual_end({"facts": {}}) == ""
    assert fx.ingested_accessions(resp) == {"a", "b", None}


def _sub(*rows):
    keys = ("form", "reportDate", "filingDate", "accessionNumber", "primaryDocument", "isXBRL")
    return {"filings": {"recent": {k: [r[i] for r in rows] for i, k in enumerate(keys)}}}


def test_newer_annual_filing_picks_latest_xbrl_annual_report():
    sub = _sub(("6-K", "2026-09-30", "2026-10-16", "6k", "a.htm", 0),
               ("20-F/A", "2025-12-31", "2026-06-01", "amend", "b.htm", 1),   # 修正版不算
               ("20-F", "2025-12-31", "2026-04-16", "0001628280-26-025362",
                "tsm-20251231.htm", 1),
               ("20-F", "2024-12-31", "2025-04-17", "old", "c.htm", 1))
    got = fx.newer_annual_filing(sub, "2024-12-31")
    assert got == {"form": "20-F", "report_date": "2025-12-31", "filed": "2026-04-16",
                   "accession": "0001628280-26-025362", "primary_doc": "tsm-20251231.htm"}
    assert fx.newer_annual_filing(sub, "2025-12-31") is None
    # 期末只晚几天（52/53 周财年对不齐日历日）不算更新的年报；晚一个多月才算
    late4 = _sub(("10-K", "2025-12-31", "2026-02-20", "x", "x.htm", 1))
    assert fx.newer_annual_filing(late4, "2025-12-27") is None
    assert fx.newer_annual_filing(late4, "2025-11-30")["accession"] == "x"
    # 不带 XBRL 的不算
    assert fx.newer_annual_filing(_sub(("40-F", "2025-12-31", "2026-03-01", "y", "y.htm", 0)),
                                  "2024-12-31") is None
    assert fx.newer_annual_filing({}, "2024-12-31") is None


def test_merge_only_into_existing_financial_taxonomy():
    resp = _cf([{"start": "2024-01-01", "end": "2024-12-31", "val": 1}])
    extra = {"ifrs-full": {"Revenue": {"units": {"TWD": [{"end": "2025-12-31", "val": 2}],
                                                 "USD": [{"end": "2025-12-31", "val": 3}]}},
                           "GrossProfit": {"units": {"TWD": [{"end": "2025-12-31", "val": 4}]}}},
             "us-gaap": {"Revenues": {"units": {"USD": [{"end": "2025-12-31", "val": 5}]}}},
             "dei": {"EntityCommonStockSharesOutstanding": {"units": {"shares": [{"val": 6}]}}}}
    assert fx.merge(resp, extra) == 4
    g = resp["facts"]
    assert [r["val"] for r in g["ifrs-full"]["Revenue"]["units"]["TWD"]] == [1, 2]
    assert g["ifrs-full"]["GrossProfit"]["units"]["TWD"][0]["val"] == 4
    # 凭空多一节 us-gaap 会让 pe_band 的「us-gaap 优先」选错整套数据
    assert "us-gaap" not in g
    assert g["dei"]["EntityCommonStockSharesOutstanding"]["units"]["shares"][0]["val"] == 6


# ---------------------------------------------------------------- supplement（假 get）
TSM_CF = _cf([{"start": "2023-01-01", "end": "2023-12-31", "val": 2161735800000,
               "accn": "0001193125-24-099840", "form": "20-F", "filed": "2024-04-18"},
              {"start": "2024-01-01", "end": "2024-12-31", "val": 2894307700000,
               "accn": "0001193125-25-083423", "form": "20-F", "filed": "2025-04-17"}],
             tag="RevenueFromContractsWithCustomers")
TSM_SUB = _sub(("20-F", "2025-12-31", "2026-04-16", META["accession"], META["primary_doc"], 1),
               ("20-F", "2024-12-31", "2025-04-17", "0001193125-25-083423", "d896993d20f.htm", 1))


class _R:
    def __init__(self, status=200, data=None, content=b""):
        self.status_code, self._d, self.content = status, data, content

    def json(self):
        return self._d

    def raise_for_status(self):
        if self.status_code >= 400:
            raise RuntimeError(f"HTTP {self.status_code}")


def _fake_get(routes, calls):
    def get(url, headers=None, timeout=None):
        calls.append(url)
        for key, resp in routes.items():
            if key in url:
                return resp
        return _R(404)
    return get


def _fresh_tsm():
    return json.loads(json.dumps(TSM_CF))


def test_supplement_merges_unlisted_20f():
    calls, resp = [], _fresh_tsm()
    get = _fake_get({"submissions/CIK0001046179": _R(data=TSM_SUB),
                     "tsm-20251231_htm.xml": _R(content=FIX.read_bytes())}, calls)
    fx.supplement(resp, TSM_CIK, {}, today=TODAY, get=get)
    assert len(calls) == 2                          # submissions + 实例，猜名一次命中
    rows = resp["facts"]["ifrs-full"]["RevenueFromContractsWithCustomers"]["units"]["TWD"]
    assert sorted(_by_end(rows)) == ["2023-12-31", "2024-12-31", "2025-12-31"]
    sup = resp["_supplement"]
    assert sup["accession"] == META["accession"] and sup["companyfacts_latest"] == "2024-12-31"
    assert sup["rows"] > 0 and sup["form"] == "20-F" and sup["filed"] == "2026-04-16"


def test_supplement_skips_when_fresh_or_already_ingested():
    calls = []
    get = _fake_get({"submissions": _R(data=TSM_SUB)}, calls)
    resp = _fresh_tsm()
    fx.supplement(resp, TSM_CIK, {}, today=date(2025, 12, 1), get=get)   # 距 FY2024 末 335 天
    assert calls == [] and "_supplement" not in resp
    # LAG_DAYS 边界：第 400 天不查，第 401 天查
    fx.supplement(resp, TSM_CIK, {}, today=date(2026, 2, 4), get=get)
    assert calls == []
    fx.supplement(_fresh_tsm(), TSM_CIK, {}, today=date(2026, 2, 5), get=get)
    assert calls and calls[0].endswith("submissions/CIK0001046179.json")
    # 已收录（accession 在 companyfacts 里）→ 不下实例
    calls.clear()
    resp = _fresh_tsm()
    resp["facts"]["ifrs-full"]["RevenueFromContractsWithCustomers"]["units"]["TWD"][1][
        "accn"] = META["accession"]
    fx.supplement(resp, TSM_CIK, {}, today=TODAY, get=get)
    assert len(calls) == 1 and "_supplement" not in resp


def test_supplement_falls_back_to_index_when_guess_404():
    calls, resp = [], _fresh_tsm()
    get = _fake_get({"submissions": _R(data=TSM_SUB),
                     "index.json": _R(data={"directory": {"item": [
                         {"name": "tsm-20251231.htm"}, {"name": "tsm20f_htm.xml"}]}}),
                     "tsm20f_htm.xml": _R(content=FIX.read_bytes())}, calls)
    fx.supplement(resp, TSM_CIK, {}, today=TODAY, get=get)
    assert [c.rsplit("/", 1)[-1] for c in calls[1:]] == [
        "tsm-20251231_htm.xml", "index.json", "tsm20f_htm.xml"]
    assert resp["_supplement"]["rows"] > 0


def test_supplement_failure_never_breaks_facts():
    resp = _fresh_tsm()
    before = json.dumps(resp["facts"], sort_keys=True)

    def boom(*a, **k):
        raise ConnectionError("SEC down")
    fx.supplement(resp, TSM_CIK, {}, today=TODAY, get=boom)
    assert resp["_supplement"] == {"error": "ConnectionError: SEC down"}
    assert json.dumps(resp["facts"], sort_keys=True) == before


def test_supplement_env_switch(monkeypatch):
    calls, resp = [], _fresh_tsm()
    monkeypatch.setenv("SEC_NO_FILING_XBRL", "1")
    fx.supplement(resp, TSM_CIK, {}, today=TODAY, get=_fake_get({}, calls))
    assert calls == [] and "_supplement" not in resp


# ---------------------------------------------------------------- 接线
def test_build_facts_sees_fy2025_through_companyfacts(monkeypatch):
    """端到端：_companyfacts 不替换，只换掉 httpx.get——图表 / 估值拿到的 TSM 年度营收要有
    FY2025，并带上补数来源。"""
    import httpx
    import yfinance

    from valuation import fetch_facts as ff
    calls = []
    monkeypatch.setattr(httpx, "get", _fake_get({
        "companyfacts/CIK0001046179": _R(data=_fresh_tsm()),
        "submissions/CIK0001046179": _R(data=TSM_SUB),
        "tsm-20251231_htm.xml": _R(content=FIX.read_bytes())}, calls))
    monkeypatch.setattr(yfinance, "Ticker",
                        lambda s: SimpleNamespace(fast_info={"lastPrice": 0.03}))
    monkeypatch.setattr(fx, "date", SimpleNamespace(today=lambda: TODAY,
                                                    fromisoformat=date.fromisoformat))
    out = ff.build_facts("TSM", "x@example.com", cik=TSM_CIK)
    assert out["revenue_annual"]["2025-12-31"] == pytest.approx(3809054300000 * 0.03)
    assert out["filing_supplement"]["accession"] == META["accession"]
    assert out["annual_form"] == "20-F" and out["currency"] == "TWD"


def test_load_inputs_wired():
    """pe_band.load_inputs（Watchlist PE 的取数口）也要补；它还要取价，只做接线哨兵。"""
    from valuation import pe_band as pb
    src = inspect.getsource(pb.load_inputs)
    assert "filing_xbrl.supplement(resp, cik, H)" in src and '"supplement"' in src


def test_foreign_reading_passes_supplement_to_note():
    """foreign_reading 要把补数来源交给 source_note（脚注注明「取自申报原文」）；
    它要联网取 Yahoo，只做接线哨兵。"""
    from valuation import foreign_band as fb
    src = inspect.getsource(fb.foreign_reading)
    assert 'inputs.get("supplement")' in src and '"supplement": (' in src
