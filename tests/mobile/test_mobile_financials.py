# -*- coding: utf-8 -*-
"""手机财务接口：登录、参数校验、字段裁剪。取数全部打桩，不联网。"""
import pytest

from app.core import edgar
from app.mobile.routes import data as ms
from app.services import financials_service
from app.services import segments_service
from tests.mobile.test_mobile_service import env  # noqa: F401 —— fixture

WEB = {
    "ticker": "ABC", "cik": "1", "bank_format": False, "warning": None, "fx": None,
    "supplement": None, "name": "ABC Corp", "fiscalYearEnd": "1231", "freq": "quarterly",
    "years": 3, "periods": [{"end": "2026-06-30", "label": "Jun '26"},
                            {"end": "2026-09-30", "label": "Sep '26"}],
    "income": {"revenue": [100.0, 120.0], "cogs": [40.0, 45.0], "gross_profit": [60.0, 75.0],
               "rnd": [1, 1], "sga": [1, 1], "opex": [2, 2], "op_income": [30.0, 40.0],
               "op_income_derived": [False, False], "pretax_income": [31, 41],
               "income_tax": [6, 8], "net_income": [25.0, 33.0], "eps_diluted": [1.0, 1.3],
               "shares_diluted": [25, 25],
               "margins": {"gross": [0.6, 0.625], "operating": [0.3, 0.333], "net": [0.25, 0.275]}},
    "cashflow": {"ocf": [35.0, 45.0], "capex": [5.0, 6.0], "fcf": [30.0, 39.0],
                 "buyback": [10.0, 0.0], "dividends": [2.0, 2.0], "sbc": [3, 3],
                 "finance_lease_principal": [None, None], "fcf_less_finance_lease": [None, None]},
    "balance": {"cash": [50.0, 60.0], "securities": [10.0, 12.0], "total_debt": [20.0, 20.0]},
    "oneoff": {"equity_inv_gain": [None, None]},
    "ttm": {"revenue": {"value": 430.0}, "net_income": {"value": 110.0},
            "cfo": {"value": 150.0}, "capex": {"value": 20.0},
            "eps_diluted": {"value": 4.4, "note": "四季 EPS 直加"},
            "op_income": {"value": None, "error": "口径滞后"}},
    "taxonomy": "us-gaap", "adr_ratio": None, "gaps": [],
}
SEG = {"ticker": "ABC", "name": "ABC Corp", "freq": "quarterly", "years": 3,
       "axes": [{"key": "segment", "label": "业务分部",
                 "periods": [{"end": "2026-09-30", "label": "Sep '26", "placeholder": False}],
                 "members": [{"key": "a", "label": "Cloud"}, {"key": "b", "label": "Devices"}],
                 "series": [[70.0], [40.0]], "other": [10.0], "total": [120.0],
                 "reconciled": [True], "derived": [False], "note": None}],
       "concentration": {
           "risk": {"level": "medium", "top_pct": 23.0, "top_party": "客户一", "aggregate": False,
                    "last_end": "2026-09-30"},
           "latest": [{"party": "客户一", "type": "客户", "benchmark": "营收", "aggregate": False,
                       "pct": 23.0, "pct_lo": None, "start": "2026-07-01", "end": "2026-09-30",
                       "days": 91, "annual": False}],
           "trend": [{"end": "2025-12-31", "label": "Dec '25", "sum": 20.0, "count": 1}]},
       "warning": None}


@pytest.fixture
def stub(env, monkeypatch):  # noqa: F811
    client, login, _ = env
    calls = []

    async def facts(ticker, email):
        calls.append(("facts", ticker, email))
        return {"ticker": ticker}, {"name": "ABC Corp"}

    def reshape(facts, info, freq, years):
        calls.append(("reshape", freq, years))
        return {**WEB, "freq": freq, "years": years}

    async def segments(ticker, freq, years):
        calls.append(("segments", ticker, freq, years))
        return SEG

    monkeypatch.setattr(financials_service, "_facts_and_info", facts)
    monkeypatch.setattr(financials_service, "_reshape", reshape)
    monkeypatch.setattr(segments_service, "segments", segments)
    monkeypatch.setenv("SEC_EMAIL", "test@example.com")
    return client, login("alice"), calls


def test_requires_login(stub):
    client, _, calls = stub
    for path in ("/api/m/financials/ABC", "/api/m/segments/ABC"):
        assert client.get(path).status_code == 401
        assert client.get(path, headers={"Authorization": "Bearer nope"}).status_code == 401
    assert calls == []                       # 没登录不去 SEC 取数


def test_financials_is_trimmed(stub):
    client, h, calls = stub
    d = client.get("/api/m/financials/abc?freq=annual&years=5", headers=h).json()
    assert calls == [("facts", "ABC", "test@example.com"), ("reshape", "annual", 5)]
    assert set(d) == {"ticker", "name", "freq", "years", "periods", "bank_format", "taxonomy",
                      "adr_ratio", "income", "cashflow", "balance", "waterfall", "ttm", "notes"}
    assert len(d["waterfall"]) == len(d["periods"])
    assert d["freq"] == "annual" and d["years"] == 5 and d["name"] == "ABC Corp"
    assert set(d["income"]) == {"revenue", "op_income", "net_income", "eps_diluted", "margins"}
    assert d["income"]["margins"]["net"] == [0.25, 0.275]
    assert set(d["cashflow"]) == {"ocf", "fcf", "buyback", "dividends"}
    assert d["balance"] == {"cash": [50.0, 60.0], "securities": [10.0, 12.0],
                            "total_debt": [20.0, 20.0]}
    assert d["ttm"] == {"revenue": 430.0, "net_income": 110.0, "fcf": 130.0, "eps_diluted": 4.4}
    assert d["notes"] == []


def test_financials_notes_and_bank_format():
    d = ms.trim_financials({
        **WEB, "bank_format": True, "warning": "季度申报存在断档",
        "fx": {"currency": "EUR", "rate": 1.09, "asof": "2026-11-30"},
        "supplement": {"form": "20-F", "report_date": "2026-03-31", "filed": "2026-07-29",
                       "label": "Mar '26"},
        "gaps": ["毛利", "研发"]})
    assert d["cashflow"]["fcf"] is None and d["ttm"]["fcf"] is None      # 银行不给 FCF
    assert d["notes"][0] == "季度申报存在断档"
    assert "EUR" in d["notes"][1] and "2026-11-30" in d["notes"][1]
    assert "20-F" in d["notes"][2] and "Mar '26" in d["notes"][2]
    assert d["notes"][3] == "这家公司的申报里没有：毛利、研发"
    assert "银行" in d["notes"][4]


def test_ttm_missing_values_stay_none():
    d = ms.trim_financials({**WEB, "ttm": {"revenue": {"value": None, "error": "x"}}})
    assert d["ttm"] == {"revenue": None, "net_income": None, "fcf": None, "eps_diluted": None}
    assert ms.trim_financials({**WEB, "ttm": None})["ttm"]["fcf"] is None


def test_ttm_gaps_and_caveats_become_notes():
    """手机的大数字旁边没有注记的位置：没出数、口径有话要说的，写进页面下面的说明。"""
    ttm = {"revenue": {"value": None, "error": "口径不一致：2026-10-22 的申报重述了以前各期"},
           "net_income": {"value": 110.0}, "cfo": {"value": None, "error": "口径滞后：最新期 2023-03-31"}}
    notes = ms.trim_financials({**WEB, "ttm": ttm})["notes"]
    assert notes == ["最近十二个月的营收没有给数——口径不一致：2026-10-22 的申报重述了以前各期",
                     "最近十二个月的经营现金流没有给数——口径滞后：最新期 2023-03-31"]
    bank = ms.trim_financials({**WEB, "bank_format": True, "ttm": ttm})["notes"]
    assert len(bank) == 2 and "经营现金流含贷款发放" in bank[1]           # 银行本来就不给现金流


def test_segments_is_trimmed(stub):
    client, h, calls = stub
    d = client.get("/api/m/segments/ABC", headers=h).json()
    assert calls == [("segments", "ABC", "quarterly", 3)]
    assert set(d) == {"ticker", "name", "freq", "axes", "concentration", "warning"}
    assert d["concentration"]["risk"]["top_pct"] == 23.0
    assert d["concentration"]["latest"] == [{
        "party": "客户一", "type": "客户", "benchmark": "营收", "aggregate": False,
        "pct": 23.0, "pct_lo": None, "end": "2026-09-30", "annual": False}]
    assert "trend" not in d["concentration"]                              # 历史趋势手机上不画
    assert ms.trim_segments({**SEG, "concentration": None})["concentration"] is None
    (axis,) = d["axes"]
    assert set(axis) == {"key", "label", "periods", "members", "series", "other", "total",
                         "reconciled", "derived", "note"}
    assert axis["series"] == [[70.0], [40.0]] and axis["other"] == [10.0]


def test_bad_params_and_upstream_errors(stub, monkeypatch):
    client, h, calls = stub
    assert client.get("/api/m/financials/bad$$", headers=h).status_code == 400
    assert client.get("/api/m/financials/ABC?freq=weekly", headers=h).status_code == 422
    assert client.get("/api/m/financials/ABC?years=99", headers=h).status_code == 422
    assert client.get("/api/m/segments/ABC?freq=weekly", headers=h).status_code == 422
    assert calls == []

    def boom(*_a):
        raise edgar.EdgarError(404, "ABC 没有季度营收数据")
    monkeypatch.setattr(financials_service, "_reshape", boom)
    r = client.get("/api/m/financials/ABC", headers=h)
    assert r.status_code == 404 and r.json()["detail"] == "ABC 没有季度营收数据"   # 原样上浮

    monkeypatch.delenv("SEC_EMAIL")
    monkeypatch.setattr(edgar, "contact_email",
                        lambda: (_ for _ in ()).throw(edgar.EdgarError(500, "未配置 SEC 联系邮箱")))
    assert client.get("/api/m/financials/ABC", headers=h).status_code == 500


def test_split_note_wording():
    d = ms.trim_financials({**WEB, "splits": {"events": [{"ratio": 10.0, "filed": "2024-08-28"},
                                                    {"ratio": 0.125, "filed": "2021-10-26"}],
                                         "periods": ["2022-01-30", "2023-01-29"]}})
    assert d["notes"] == ["每股收益已换算到现在的股本口径（2024 年 1 拆 10、2021 年 8 合 1）；"
                          "换算过的 2 期和当年申报上印的数不一样"]
    assert ms.trim_financials({**WEB, "splits": None})["notes"] == []


# --------------------------------------------------------------------------
# 内部人交易明细 / 增发
# --------------------------------------------------------------------------

INSIDER = {"ticker": "ABC", "cik": 1, "name": "ABC Corp", "since": "2025-12-01", "years": 1,
           "prices": [["2026-11-19", 146.0]], "markers": [{"x": 1}],
           "rows": [{"date": "2026-11-19", "filed": "2026-11-23", "form": "4", "acc": "a-1",
                     "owner_key": "9", "owner": "Doe Jane", "role": "CFO", "code": "S",
                     "kind": "sell_plan", "shares": 1434.0, "price": 146.03, "value": 209406.7,
                     "after": 2686226.0, "indirect": True, "nature": "By Trust",
                     "security": "Common Stock", "plan": True, "late_days": 0,
                     "url": "https://www.sec.gov/x-index.htm"},
                    {"date": "2026-10-01", "filed": "2026-10-02", "owner": "Roe Rick", "role": "Director",
                     "kind": "mystery", "shares": 10.0, "price": None, "value": None,
                     "indirect": False, "url": "https://www.sec.gov/y-index.htm"}],
           "summary": {"buy": {"n": 0, "people": 0, "value": 0, "cluster": False, "last": None},
                       "sell": {"n": 1, "people": 1, "value": 5.0}, "other_n": 1},
           "warning": None}


def test_insider_is_a_table_without_price_series(stub, monkeypatch):
    client, h, _ = stub
    calls = []

    async def load(ticker, years, email):
        calls.append((ticker, years, email))
        return INSIDER
    from app.services import insider_service
    monkeypatch.setattr(insider_service, "_load", load)
    assert client.get("/api/m/insider/ABC").status_code == 401 and calls == []
    d = client.get("/api/m/insider/abc", headers=h).json()
    assert calls == [("ABC", 1, "test@example.com")]
    assert set(d) == {"ticker", "name", "since", "summary", "rows", "warning"}
    assert d["rows"][0] == {
        "date": "2026-11-19", "filed": "2026-11-23", "owner": "Doe Jane", "role": "CFO",
        "kind": "sell_plan", "kind_label": "10b5-1 计划卖出", "shares": 1434.0, "price": 146.03,
        "value": 209406.7, "indirect": True, "url": "https://www.sec.gov/x-index.htm"}
    assert d["rows"][1]["kind_label"] == "其他"                  # 不认识的类别不报错
    assert d["summary"]["sell"]["n"] == 1


def _offer(**kw):
    return {"ticker": "ABC", "cik": 1, "name": "ABC", "lookback_years": 3, "candidates": 4,
            "scanned": 4, "offering": None, "atm_programs": [], "atm_sales": None,
            "warning": None, **kw}


PRICED = {"date": "2024-03-19", "date_kind": "定价前收盘日", "filing_date": "2024-03-20",
          "form": "424B5", "price": 875.0, "last_price": 910.97, "discount_pct": -3.95,
          "who": "primary", "who_label": "一级发行", "shares": 2_000_000, "block": False,
          "forward": False, "concurrent_buyback": False, "trading_days_since": 706,
          "stabilizing": False, "drift_window": False, "url": "https://www.sec.gov/o-index.htm"}


def _atm(date_, usd, **kw):
    return {"date": date_, "form": "424B5", "usd": usd, "shares": None, "amendment": False,
            "rollover": False, "prior_sold_usd": None, "prior_date": None,
            "url": f"https://www.sec.gov/{date_}.htm", **kw}


def test_offering_none():
    d = ms.offering_summary(_offer())
    assert d["headline"] == "近 3 年没有定价增发，也没有开 ATM（发债、员工计划不计）"
    assert d["lines"] == [] and d["caveats"] == []


def test_offering_priced_keeps_the_not_a_support_level_caveat():
    d = ms.offering_summary(_offer(offering=PRICED))
    assert d["headline"] == "最近定价增发 2024-03-19 · $875.00"
    assert d["lines"] == [{"text": "（定价前收盘日） · 一级发行 · 200 万股 · 较前收 −4.0% · 424B5",
                           "url": "https://www.sec.gov/o-index.htm"}]
    assert d["caveats"] == ["发行价不是压力/支撑位（2015–25 全样本 4,058 笔）"]
    fresh = ms.offering_summary(_offer(offering={**PRICED, "stabilizing": True,
                                                 "trading_days_since": 12, "date_kind": "定价日",
                                                 "block": True, "concurrent_buyback": True}))
    assert fresh["caveats"][0].startswith("发行后第 12 个交易日：发行价不托底")
    assert fresh["lines"][0]["text"].startswith("一级发行 · 200 万股")
    assert "大宗（承销商买入价）" in fresh["lines"][0]["text"] and "含公司同步回购" in fresh["lines"][0]["text"]
    drift = ms.offering_summary(_offer(offering={**PRICED, "drift_window": True, "trading_days_since": 80}))
    assert "现为第 80 个交易日" in drift["caveats"][0]


def test_offering_rollover_only_and_unread():
    d = ms.offering_summary(_offer(atm_programs=[_atm("2026-08-13", 1e9, rollover=True)]))
    assert d["headline"] == "近 3 年没有定价增发；没有新开 ATM 额度，有 1 次旧额度续展"
    assert "旧额度续展" in d["lines"][0]["text"] and d["caveats"]
    d = ms.offering_summary(_offer(offering=PRICED, unread=2))
    assert d["headline"].startswith("更新的 2 份招股书没读到，读到的最近一次定价增发 2024-03-19")


def test_offering_atm_only():
    # RKLB：只靠 ATM 融资。续展不算新额度；实际成交单列；申报日价格不是成交价
    d = ms.offering_summary(_offer(
        atm_programs=[_atm("2026-08-13", 1_944_369_826.0, rollover=True,
                           prior_date="2026-05-20", prior_sold_usd=1_055_630_173.0),
                      _atm("2026-05-20", 3_000_000_000.0),
                      _atm("2026-03-10", None, amendment=True)],
        atm_sales={"entries": [
            {"kind": "sale", "shares": 7_783_458, "avg_price": 135.62, "avg_high": None,
             "window_start": "2026-05-20", "window_end": "2026-09-30",
             "source_url": "https://www.sec.gov/q.htm"},
            {"kind": "collar", "shares": 7_451_200, "avg_price": 63.61, "avg_high": 86.16,
             "window_start": None, "window_end": None, "source_url": "https://www.sec.gov/q.htm"}]}))
    assert d["headline"] == "近 3 年没有定价增发；开过 1 次 ATM 额度"
    assert [x["text"] for x in d["lines"]] == [
        "ATM 2026-08-13  旧额度续展（上限 $19.44 亿）",
        "ATM 2026-05-20  上限 $30 亿，后实卖 $10.56 亿",
        "ATM 2026-03-10  修订既有额度",
        "实际成交 2026-05-20 → 2026-09-30 · 卖出 778 万股，均价 $135.62",
        "实际成交 期间不详 · 领口远期 745 万股，价格区间 $63.61–86.16（交割时定）"]
    assert d["caveats"] == ["ATM 按市价陆续卖出：申报日价格不是成交价，以定期报告为准"]
    assert d["lines"][3]["url"] == "https://www.sec.gov/q.htm"


def test_offering_endpoint(stub, monkeypatch):
    client, h, _ = stub

    async def offering(ticker):
        return _offer(ticker=ticker, warning="2 份招股书下载失败已跳过")
    from app.services import offering_service
    monkeypatch.setattr(offering_service, "offering", offering)
    assert client.get("/api/m/offering/ABC").status_code == 401
    d = client.get("/api/m/offering/abc", headers=h).json()
    assert d["ticker"] == "ABC" and d["warning"] == "2 份招股书下载失败已跳过"
    assert set(d) == {"ticker", "headline", "lines", "caveats", "warning"}


# --------------------------------------------------------------------------
# 利润瀑布
# --------------------------------------------------------------------------

def _wf(i=1, **income):
    return ms.waterfall_items({**WEB, "income": {**WEB["income"], **income}}, i)


def test_waterfall_walks_from_revenue_to_net_income():
    # 120 − 45 成本 − 1 研发 − 1 销管 = 73；营业利润报的是 40 → 「其他(经营)」−33 把账对上
    items = _wf()
    assert [(x["name"], x["val"], x["total"]) for x in items] == [
        ("营收", 120.0, True), ("营业成本", -45.0, False), ("研发", -1, False),
        ("销售及管理", -1, False), ("其他(经营)", -33.0, False), ("营业利润", 40.0, True),
        ("营业外损益", 1.0, False), ("所得税", -8, False), ("净利润", 33.0, True)]
    # 每个小计都等于前面一路加下来的数
    run = 0.0
    for x in items:
        if x["total"]:
            if x["name"] != "营收":
                assert abs(run - x["val"]) < 1e-9, x["name"]
            run = x["val"]
        else:
            run += x["val"]


def test_waterfall_bank_labels_and_missing_inputs():
    bank = ms.waterfall_items({**WEB, "bank_format": True,
                               "income": {**WEB["income"], "cogs": [None, None], "rnd": [None, None],
                                          "sga": [None, None], "opex": [70.0, 80.0]}}, 1)
    names = [x["name"] for x in bank]
    assert "非利息支出" in names and "拨备及其他" in names and "营业外损益" not in names
    assert _wf(revenue=[100.0, None]) is None                       # 没有营收画不了
    assert _wf(net_income=[25.0, None]) is None
    # 没报营业利润和税前：从营收直接对到净利润，差额里各种费用都有，不能叫「税后」
    bare = _wf(cogs=[None, None], rnd=[None, None], sga=[None, None], opex=[None, None],
               op_income=[None, None], pretax_income=[None, None], income_tax=[None, None])
    assert [(x["name"], x["val"]) for x in bare] == [("营收", 120.0), ("其他费用及营业外", -87.0),
                                                       ("净利润", 33.0)]
    # 有营业利润、没报税前：这一段里还有营业外损益
    assert "其他(营业外+税后)" in [x["name"] for x in _wf(pretax_income=[None, None], income_tax=[None, None])]
    # 有税前、没有营业利润（CVX）：中间那块含没列出来的经营费用，不能叫营业外
    names = [x["name"] for x in _wf(op_income=[None, None])]
    assert "其他费用及营业外" in names and "营业外损益" not in names and "营业利润" not in names


def test_waterfall_matches_the_web_dashboard():
    """拿 node 跑网页端 dashboard.js 里的 wfItems，和这边逐项对拍 —— 两边各写了一份，
    谁改了口径另一边没跟上，这里会红。没有 node 时跳过。"""
    import json
    import re
    import shutil
    import subprocess
    from pathlib import Path
    node = shutil.which("node")
    if node is None:
        pytest.skip("没有 node")
    js = (Path(__file__).resolve().parents[2] / "static" / "dashboard.js").read_text(encoding="utf-8")
    fn = re.search(r"^function wfItems\(d, i\) \{.*?^\}", js, re.S | re.M).group(0)
    cases = [
        WEB,
        {**WEB, "bank_format": True,
         "income": {**WEB["income"], "cogs": [None, None], "rnd": [None, None], "sga": [None, None],
                    "opex": [70.0, 80.0]}},
        {**WEB, "income": {**WEB["income"], "opex": [5.0, 9.0], "pretax_income": [None, None]}},
        {**WEB, "income": {**WEB["income"], "net_income": [-25.0, -33.0], "income_tax": [None, None]}},
        {**WEB, "income": {**WEB["income"], "op_income": [None, None]}},
        {**WEB, "income": {**WEB["income"], "op_income": [None, None], "pretax_income": [None, None]}},
    ]
    script = fn + "\nconst cases = " + json.dumps(cases) + \
        ";\nconsole.log(JSON.stringify(cases.map(d => [0, 1].map(i => wfItems(d, i)))));"
    out = subprocess.run([node, "-e", script], capture_output=True, text=True, encoding="utf-8")
    assert out.returncode == 0, out.stderr
    for d, theirs in zip(cases, json.loads(out.stdout)):
        for i in (0, 1):
            assert ms.waterfall_items(d, i) == theirs[i]
