# -*- coding: utf-8 -*-
"""手机财务接口：登录、参数校验、字段裁剪。取数全部打桩，不联网。"""
import pytest

from app import edgar, financials_service, segments_service
from app import mobile_service as ms
from tests.test_mobile_service import env  # noqa: F401 —— fixture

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
                 "reconciled": [True], "derived": [False]}],
       "concentration": {"rows": ["secret customer"]}, "warning": None}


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
                      "adr_ratio", "income", "cashflow", "balance", "ttm", "notes"}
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


def test_segments_is_trimmed(stub):
    client, h, calls = stub
    d = client.get("/api/m/segments/ABC", headers=h).json()
    assert calls == [("segments", "ABC", "quarterly", 3)]
    assert set(d) == {"ticker", "name", "freq", "axes", "warning"}
    assert "secret customer" not in str(d)                               # 客户集中度不往手机给
    (axis,) = d["axes"]
    assert set(axis) == {"key", "label", "periods", "members", "series", "other", "total"}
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
