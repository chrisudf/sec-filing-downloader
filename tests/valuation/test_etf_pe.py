# -*- coding: utf-8 -*-
"""SPY / QQQ 成分股合成 PE（valuation/etf_pe.py）：解析、日历年折算、按股数合成、叠表。

全部不联网：持仓用临时文件 / 手写字节，成分股数据手写。票名除 SPY/QQQ 外是编的。
"""
import io
import json
from datetime import datetime, timezone

import pytest

from valuation import etf_pe as ep


def ts(y, m, d):
    return int(datetime(y, m, d, tzinfo=timezone.utc).timestamp())


def stock(price, f0, f1, fye, ttm=None, ccy="USD", lo=None, hi=None, n=10):
    e = lambda v, l, h: {"avg": v, "low": l if l is not None else v * 0.9,  # noqa: E731
                         "high": h if h is not None else v * 1.1, "numberOfAnalysts": n}
    return {"price": price, "fye": fye, "trailing_eps": ttm, "ccy": ccy,
            "est": {"0y": e(f0, None, None), "+1y": e(f1, lo, hi)}}


FX = {"USD": 1.0, "EUR": 1.1}


# ---- 持仓解析 ----

def _ssga_xlsx(rows):
    import openpyxl
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.append(["Fund Name:", "SPDR S&P 500 ETF Trust"])
    ws.append(["Holdings:", "As of 02-Dec-2026"])
    ws.append([])
    ws.append(["Name", "Ticker", "Identifier", "SEDOL", "Weight", "Sector", "Shares Held", "Local Currency"])
    for r in rows:
        ws.append(r)
    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()


def test_parse_ssga_units_dates_and_junk():
    h = ep.parse_ssga(_ssga_xlsx([
        ["AAA CORP", "AAA", "x", "x", 5.0, "-", 1000.0, "USD"],
        ["BERK", "BRK.B", "x", "x", 1.0, "-", 50.0, "USD"],
        ["US DOLLAR", "-", "x", "x", 0.1, "-", 12345.0, "USD"],
        ["CONTRA", "2602335D", "x", "x", 0.0, "-", 3.0, "USD"],
        [None]]))
    assert h == {"asof": "2026-12-02", "units": {"AAA": 1000.0, "BRK-B": 50.0},
                 "w": {"AAA": pytest.approx(5 / 6), "BRK-B": pytest.approx(1 / 6)}}     # 只在收下的股票里归一


def test_parse_invesco_keeps_stock_and_adr_only():
    h = ep.parse_invesco(json.dumps({"effectiveDate": "2026-12-02", "holdings": [
        {"ticker": "AAA", "units": 10, "securityTypeCode": "COM", "securityTypeName": "Common Stock"},
        {"ticker": "ADRX", "units": 5, "securityTypeCode": "ADR", "securityTypeName": "American Depository Receipt"},
        {"ticker": "NQZ6", "units": 1, "securityTypeCode": "FUT", "securityTypeName": "Index Future"},
        {"ticker": None, "units": 1, "securityTypeName": "Currency Collateral"}]}).encode())
    assert h == {"asof": "2026-12-02", "units": {"AAA": 10.0, "ADRX": 5.0}}
    com = lambda t, w: {"ticker": t, "units": 1, "securityTypeCode": "COM", "percentageOfTotalNetAssets": w}  # noqa: E731
    parse = lambda *hs: ep.parse_invesco(json.dumps({"effectiveDate": "x", "holdings": hs}).encode())         # noqa: E731
    assert parse(com("AAA", 3), com("BBB", 1))["w"] == {"AAA": 0.75, "BBB": 0.25}
    assert "w" not in parse(com("AAA", 3), com("BBB", None))      # 有一只没给就整个不用，不拿半份权重


def test_parse_summary_one_request_shape():
    js = {"quoteSummary": {"result": [{
        "earningsTrend": {"trend": [
            {"period": "0q", "earningsEstimate": {"avg": 1}},
            {"period": "0y", "earningsEstimate": {"avg": 9.6, "low": 9.4, "high": {"raw": 10.1}, "numberOfAnalysts": 52}},
            {"period": "+1y", "earningsEstimate": {"avg": 16.6, "low": 12.3, "high": 18.8, "numberOfAnalysts": 55}}]},
        "price": {"regularMarketPrice": 150.57},
        "defaultKeyStatistics": {"lastFiscalYearEnd": 1769299200, "trailingEps": 9.31},
        "financialData": {"financialCurrency": "USD"}}]}}
    v = ep.parse_summary(js)
    assert v["est"]["0y"] == {"avg": 9.6, "low": 9.4, "high": 10.1, "numberOfAnalysts": 52}
    assert (v["price"], v["fye"], v["trailing_eps"], v["ccy"]) == (150.57, 1769299200, 9.31, "USD")
    with pytest.raises(ValueError):
        ep.parse_summary({"quoteSummary": {"result": []}})


def test_holdings_falls_back_to_cache_then_seed(tmp_path):
    seed = tmp_path / "seed"
    seed.mkdir()
    (seed / "QQQ.json").write_text(json.dumps({"asof": "2026-12-02", "units": {"S": 1}}))
    boom = lambda url: (_ for _ in ()).throw(RuntimeError("406 Not Acceptable"))  # noqa: E731
    h = ep.holdings("QQQ", tmp_path, get=boom, seed_dir=seed)
    assert h["stale"] and h["asof"] == "2026-12-02" and h["src"] == "仓库种子"
    good = json.dumps({"effectiveDate": "2026-12-03", "holdings": [
        {"ticker": f"T{i}", "units": i + 1, "securityTypeCode": "COM"} for i in range(60)]}).encode()
    h = ep.holdings("QQQ", tmp_path, get=lambda url: good, seed_dir=seed)
    assert not h["stale"] and len(h["units"]) == 60
    h = ep.holdings("QQQ", tmp_path, get=boom, seed_dir=seed)      # 有了缓存就用缓存，不回种子
    assert h["stale"] and h["asof"] == "2026-12-03"
    tiny = json.dumps({"effectiveDate": "x", "holdings": []}).encode()
    assert ep.holdings("QQQ", tmp_path, get=lambda url: tiny, seed_dir=seed)["stale"]   # 太少也不认
    with pytest.raises(RuntimeError):
        ep.holdings("SPY", tmp_path / "none", get=boom, seed_dir=tmp_path / "none")


def _globalx_csv(n=60, asof="12/03/2026"):
    nl = chr(10)
    lines = ["Global X Nasdaq 100 Covered Call ETF", f"Fund Holdings Data as of {asof}",
             "% of Net Assets,Ticker,Name,SEDOL,Market Price ($),Shares Held,Market Value ($)"]
    lines += [f'1.0,T{i},NAME {i},X,10.00,"{i + 1:,}.00","1,000.00"' for i in range(n)]
    lines += ['0.5,BRK/B,BERKSHIRE,X,1.00,"1,234.00",1.00',
              '-1.2,,NDX US 12/19/26 C21000,X,1.00,"-130.00",1.00',
              "0.1,,CASH,X,1.00,1.00,1.00"]
    return (nl.join(lines) + nl).encode("utf-8-sig")


def test_parse_globalx_reads_date_and_shares():
    h = ep.parse_globalx(_globalx_csv())
    assert h["asof"] == "2026-12-03"
    assert h["units"]["T0"] == 1 and h["units"]["T59"] == 60
    assert h["units"]["BRK-B"] == 1234                   # 代码统一成 Yahoo 写法
    assert len(h["units"]) == 61                         # 期权、现金没有代码，丢掉
    assert h["w"]["T0"] == pytest.approx(1 / 60.5) and sum(h["w"].values()) == pytest.approx(1)


def test_qqq_falls_back_to_globalx_walking_back_dates(tmp_path):
    from datetime import date
    asked = []

    def get(url):
        asked.append(url)
        if "invesco" in url:
            raise RuntimeError("406 Not Acceptable")
        if url.endswith("20261202.csv"):                  # 今天的还没出，昨天的是坏文件
            return _globalx_csv(asof="12/02/2026")
        if url.endswith("20261203.csv"):
            return b"<html>not found</html>"
        raise RuntimeError("404")

    real = ep._get_globalx
    ep._get_globalx = lambda fund, g, today=None, check=None: real(fund, g, date(2026, 12, 4), check)
    try:
        h = ep.holdings("QQQ", tmp_path, get=get, seed_dir=tmp_path)
    finally:
        ep._get_globalx = real
    assert not h["stale"] and h["asof"] == "2026-12-02" and h["src"].startswith("Global X QYLD")
    assert "invesco" in asked[0] and asked[1].endswith("qyld_full-holdings_20261204.csv")
    assert json.loads((tmp_path / "etf_holdings_QQQ.json").read_text())["src"] == h["src"]
    with pytest.raises(RuntimeError, match="近 7 天"):
        ep._get_globalx("qyld", lambda u: (_ for _ in ()).throw(RuntimeError("404")), today=date(2026, 12, 4))


def test_seed_files_ship_with_repo():
    for e in ep.SUPPORTED:
        h = json.loads((ep.SEED_DIR / f"{e}.json").read_text(encoding="utf-8"))
        assert h["asof"] and len(h["units"]) >= 100
        assert set(h["w"]) == set(h["units"]) and sum(h["w"].values()) == pytest.approx(1, abs=1e-3)


def test_offline_holdings_still_know_the_weight_of_a_big_name(tmp_path):
    """持仓下载不到时用种子，或者老的缓存（没有权重）：少了 NVDA 一样要看得出缺了一大块。"""
    def boom(url):
        raise RuntimeError("406")
    for cached in (None, ["AAPL", "NVDA", "MSFT"]):
        if cached:
            (tmp_path / "etf_holdings_QQQ.json").write_text(json.dumps({"asof": "2026-12-20", "units": dict.fromkeys(cached, 1)}))
        h = ep.holdings("QQQ", tmp_path, get=boom)
        assert h["stale"]
        got = {t: {"price": 1.0} for t in h["units"] if t != "NVDA"}
        assert ep.gone_share(h, got) > 1 - ep.MIN_COVER


# ---- 日历年折算 ----

def test_fye_early_month_counts_as_previous_month():
    assert ep.fye(ts(2026, 1, 25)) == (2026, 1)
    assert ep.fye(ts(2026, 2, 1)) == (2026, 1)
    assert ep.fye(ts(2025, 12, 31)) == (2025, 12)
    assert ep.fye(ts(2026, 1, 3)) == (2025, 12)
    assert ep.fye(None) is None


def test_cal_year_dec_jan_sep_and_currency():
    dec = stock(100, 10, 12, ts(2025, 12, 31))
    assert ep.cal_year(dec, 2027, "avg", FX) == (12, False)
    assert ep.cal_year(dec, 2026, "avg", FX) == (10, False)
    jan = stock(100, 9.6, 16.8, ts(2026, 1, 25), ttm=9.3)    # NVDA 型：FY0 到 2027-01
    eps, ap = ep.cal_year(jan, 2027, "avg", FX)
    assert eps == pytest.approx(9.6 / 12 + 16.8 * 11 / 12) and not ap
    eps, ap = ep.cal_year(jan, 2026, "avg", FX)               # 要用到已报完的上一财年 ≈ TTM
    assert eps == pytest.approx(9.3 / 12 + 9.6 * 11 / 12) and ap
    sep = stock(100, 9.0, 12.0, ts(2026, 9, 26))              # AAPL 型
    assert ep.cal_year(sep, 2027, "avg", FX)[0] == pytest.approx(9 * 0.75 + 12 * 0.25)
    eur = stock(100, 10, 20, ts(2025, 12, 31), ccy="EUR")
    assert ep.cal_year(eur, 2027, "avg", FX)[0] == pytest.approx(22)
    assert ep.cal_year(stock(100, 1, 1, ts(2025, 12, 31), ccy="CNY"), 2027, "avg", FX) == (None, False)
    assert ep.cal_year({"price": 1, "fye": ts(2025, 12, 31), "est": {}}, 2027, "avg", FX) == (None, False)


def test_third_year_extrapolation_is_capped():
    """分析师只给两年，更远那年按增速外推。SPCX 0.31 → 4.23 按原样会推出 57 美元（股价 127）。"""
    dec = lambda a, b: ep.cal_year(stock(100, a, b, ts(2025, 12, 31)), 2028, "avg", FX)   # noqa: E731
    assert dec(0.31, 4.23)[0] == pytest.approx(4.23 * 1.3)
    assert dec(10, 11)[0] == pytest.approx(11 * 1.1)              # 正常增速原样外推
    assert dec(10, 4)[0] == pytest.approx(4 * 0.7)
    assert dec(-1, 2)[0] == 2 and dec(2, -1)[0] == -1             # 两年不都为正：没有增速
    assert dec(10, 11)[1]                                         # 记成近似


def test_note_says_when_next_year_is_extrapolated():
    """2 月中：多数公司出了年报（看 2027 / 2028），没出的那些 2028 年整个是外推的。"""
    data = {f"S{i}": stock(100, 4, 5, ts(2026, 12, 31), ttm=4) for i in range(6)}
    data |= {f"L{i}": stock(100, 4, 5, ts(2025, 12, 31), ttm=4) for i in range(4)}
    q = {"price": 500.0, "tpe": 25.0, "px_date": "2027-02-12"}
    notes = lambda d: ep.build_row("QQQ", {"asof": "2027-02-11", "units": {t: 10 for t in d}}, d, FX, q)["notes"]  # noqa: E731
    r = [n for n in notes(data) if "按下财年增速外推" in n]
    assert len(r) == 1 and r[0].startswith("CY2028 有 40% 的市值")
    done = {t: stock(100, 4, 5, ts(2026, 12, 31), ttm=4) for t in data}
    assert not any("外推" in n for n in notes(done))


def test_base_year_follows_december_companies():
    data = {"A": stock(100, 1, 1, ts(2025, 12, 31)), "B": stock(100, 1, 1, ts(2026, 1, 25))}
    assert ep.base_year({"A": 10, "B": 1000}, data) == 2026        # 只看 12 月结账的
    data["C"] = stock(100, 1, 1, ts(2026, 12, 31))
    assert ep.base_year({"A": 10, "C": 20}, data) == 2027


# ---- 合成 ----

def test_synth_is_total_cap_over_total_earnings():
    data = {"A": stock(100, 4, 5, ts(2025, 12, 31)), "B": stock(50, 1, 2, ts(2025, 12, 31))}
    r = ep.synth({"A": 10, "B": 40}, data, FX, 2027)
    # 市值 1000 + 2000，盈利 50 + 80
    assert r["pe"] == pytest.approx(3000 / 130)
    assert r["cover"] == 1 and r["contrib"][0][0] == "B"
    assert r["contrib"][0][1] == pytest.approx(80 / 130) and r["contrib"][0][2] == pytest.approx(2000 / 3000)


def test_synth_refuses_thin_coverage_and_counts_losses():
    data = {"A": stock(100, 4, 5, ts(2025, 12, 31)), "B": {"price": 100, "err": "429"}}
    assert ep.synth({"A": 90, "B": 10}, data, FX, 2027) is None           # 覆盖 90% < 95%
    data["B"] = stock(100, -1, -1, ts(2025, 12, 31))
    r = ep.synth({"A": 90, "B": 10}, data, FX, 2027)
    assert r["pe"] == pytest.approx(10000 / (450 - 10))                  # 亏损照算进分母


def test_ttm_excludes_losers():
    data = {"A": stock(100, 1, 1, 0, ttm=5), "B": stock(100, 1, 1, 0, ttm=-40)}
    t = ep.ttm({"A": 1, "B": 1}, data)
    assert t["pe"] == pytest.approx(20) and t["loss_w"] == pytest.approx(0.5) and t["na_w"] == 0


def test_ttm_without_data_is_not_a_loss():
    """Yahoo 没给 trailingEps 的，不能说它亏损；没数的占市值超过 5% 就不出 TTM PE。"""
    data = {f"S{i}": stock(100, 1, 1, 0, ttm=5) for i in range(97)}
    data |= {f"N{i}": stock(100, 1, 1, 0) for i in range(3)}
    units = dict.fromkeys(data, 1)
    t = ep.ttm(units, data)
    assert t["pe"] == pytest.approx(20) and t["loss_w"] == 0 and t["na_w"] == pytest.approx(0.03)
    t = ep.ttm(units, data, gone=0.03)                    # 整只没取到的也算没数
    assert t["pe"] is None and t["na_w"] == pytest.approx(1 - 0.97 * 0.97)
    data |= {t: stock(100, 4, 5, ts(2025, 12, 31)) for t in list(data)[:60]}
    r = ep.build_row("QQQ", {"asof": "2026-12-02", "units": units}, data | {
        t: {**d, "fye": ts(2025, 12, 31)} for t, d in data.items()}, FX, {"price": 500.0, "px_date": "2026-12-03"})
    assert "err" in r["gaap"] and any("不等于亏损" in n and "不出" in n for n in r["notes"])
    assert not any("亏损的成分股" in n for n in r["notes"])


# ---- 成分股没取到数 ----

def _failed(units, data, *lost, w=None):
    h = {"asof": "2026-12-02", "units": units, **({"w": w} if w else {})}
    return ep.build_row("QQQ", h, {**data, **{t: {"err": "Too Many Requests"} for t in lost}}, FX,
                        {"price": 500.0, "px_date": "2026-12-03"})


def test_failed_constituents_stay_in_the_denominator():
    data = {f"S{i}": stock(100, 4, 5, ts(2025, 12, 31), ttm=4) for i in range(99)}
    data["BIG"] = stock(100, 4, 5, ts(2025, 12, 31), ttm=4)
    units = {t: 1 for t in data} | {"BIG": 11}
    w = {t: n / 110 for t, n in units.items()}
    r = _failed(units, data, "BIG", w=w)                  # 一只大权重股占 10%：不出数，沿用上一份
    assert "BIG" not in r and r["skip"] == "成分股合成失败：成分股预期覆盖不足（1 只没取到数，约占市值 10%）"
    r = _failed(units, data, "S1", "S2", w=w)             # 两只小的：照出，但说实话
    assert "覆盖市值 98.2%（没取到数的：S1、S2）" in r["notes"][0]
    assert "覆盖市值 100.0%；" in _failed(units, data, w=w)["notes"][0]
    # 老的缓存、种子里没有权重：按只数估
    assert "skip" not in _failed(units, data, "S1", "S2", "S3")
    assert "skip" in _failed(units, data, *[f"S{i}" for i in range(6)])


def test_gone_share_uses_weights_then_counts():
    h = {"units": {"A": 1, "B": 1, "C": 1, "D": 1}, "w": {"A": 0.7, "B": 0.1, "C": 0.1, "D": 0.1}}
    data = {"B": {"price": 1}, "C": {"price": 1}, "D": {"err": "x"}}
    assert ep.gone_share(h, data) == pytest.approx(0.8)
    assert ep.gone_share({"units": h["units"]}, data) == 0.5
    assert ep.gone_share({**h, "w": {"B": 0.6, "C": 0.2, "D": 0.2}}, data) == pytest.approx(0.45)   # A 刚调进来，权重里没有
    assert ep.gone_share({"units": {}}, {}) == 0


def test_brake_stops_a_throttled_batch():
    asked = []

    def fetch(t, brake):
        if brake.on():
            return t, {"err": brake.why}
        asked.append(t)
        brake.report(t, "Too Many Requests")
        return t, {"err": "Too Many Requests"}
    names = [f"T{i}" for i in range(500)]
    got = ep.fetch_all(names, fetch, ep.Brake(fails=12))
    assert len(got) == 500 and 12 <= len(asked) <= 12 + ep.WORKERS        # 其余的没再去打 Yahoo
    assert "连着 12 次失败" in got["T99"]["err"]
    assert ep.Brake(budget=0).on() and not ep.Brake().on()
    b = ep.Brake(fails=2)
    for err in ("x", None, "x", None, "x"):               # 中间成了一次就重新数
        b.report("A", err)
        b.report("B", None)
    assert not b.on()


def test_a_few_dead_tickers_do_not_stop_the_batch(monkeypatch):
    """三只改了名的成分股挨在一起，三个线程各重试 4 次，中间一次没成：不能把其余几百只也停掉。
    真是服务器出错（每只都失败）照样停。"""
    b = ep.Brake(fails=12)
    for _ in range(4):
        for t in ("DEAD1", "DEAD2", "DEAD3"):
            b.report(t, "quoteSummary 没有结果")
    assert not b.on()
    for i in range(12):
        b.report(f"T{i}", "quoteSummary 没有结果")
    assert b.on() and "没有结果" in b.why


def test_backup_route_failure_costs_one_stock_not_the_index(monkeypatch):
    """yfinance 改了内部接口时改走公开接口：其中一只出错，只丢这一只。"""
    import sys
    import types

    class Ticker:
        def __init__(self, t):
            self.t = t
    monkeypatch.setitem(sys.modules, "yfinance", types.SimpleNamespace(Ticker=Ticker))     # 没有 _quote
    tries = []

    def two_calls(t):
        tries.append(t)
        if t == "BAD":
            raise RuntimeError("Too Many Requests")
        return {"price": 1.0, "est": {}}
    monkeypatch.setattr(ep, "_fetch_two_calls", two_calls)
    monkeypatch.setattr(ep, "PAUSE", 0)
    monkeypatch.setattr(ep.Brake, "wait", lambda self, s: None)
    got = ep.fetch_all(["GOOD", "BAD", "FINE"])
    assert got["GOOD"]["price"] == got["FINE"]["price"] == 1.0 and got["BAD"] == {"err": "Too Many Requests"}
    assert tries.count("BAD") == 4                        # 和主路径一样重试


def _universe():
    data = {f"S{i}": stock(100, 4, 5, ts(2025, 12, 31), ttm=4) for i in range(20)}
    data["CYC"] = stock(100, 30, 40, ts(2025, 12, 31), ttm=10, lo=10, hi=80)   # 周期股：盈利占比远超市值
    data["JAN"] = stock(100, 4, 5, ts(2026, 1, 25), ttm=4)
    units = {t: 10 for t in data}
    return units, data


def test_build_row_shape_matches_pe_rank_rows():
    units, data = _universe()
    r = ep.build_row("QQQ", {"asof": "2026-12-02", "units": units, "stale": True}, data, FX,
                     {"price": 500.0, "tpe": 25.0, "px_date": "2026-12-03"})
    assert r["kind"] == "etf" and r["close"] == 500.0
    assert r["fy_labels"] == ["CY2026(至2026-12)", "CY2027(至2027-12)"]
    fw = r["fwd"]
    assert fw["synthetic"] and fw["fy2_pe"] == pytest.approx(500 / fw["fy2_eps"])
    assert fw["fy2_pe_lo"] < fw["fy2_pe"] < fw["fy2_pe_hi"]
    assert r["gaap"]["etf"] and r["gaap"]["r10"] is None and "err" in r["op"]
    assert r["yh"] == {"tpe": 25.0} and r["etf"]["stale"]
    assert any("CYC 的盈利占比" in n for n in r["notes"])
    assert "沿用之前的" in r["notes"][0]
    json.dumps(r, allow_nan=False)
    # 和个股一样能进手机的估值块
    from app.services import ticker_card_service as tc
    v = tc.valuation_from({"rows": [r]}, "QQQ")
    assert v["fy2_pe"] == fw["fy2_pe"] and v["ttm_pe"] == r["gaap"]["pe"]


def test_build_row_warns_on_old_holdings_and_skips_without_price():
    units, data = _universe()
    r = ep.build_row("SPY", {"asof": "2026-09-01", "units": units}, data, FX,
                     {"price": 500.0, "px_date": "2026-12-03"})
    assert any("持仓已是" in n for n in r["notes"])
    assert "skip" in ep.build_row("SPY", {"asof": None, "units": units}, data, FX, {"price": None})


# ---- 叠表 ----

DOC = {"asof": "2026-12-03", "rows": [
    {"ticker": "SPY", "kind": "etf", "etf": {}, "gaap": {"pe": 22.8}, "notes": ["合成说明"]}]}


def test_overlay_replaces_skip_row_and_recomputes_skipped_line():
    table = {"asof": "2026-12-03", "rows": [
        {"ticker": "AAA", "gaap": {"pe": 30}},
        {"ticker": "SPY", "kind": "etf", "skip": "ETF/指数：SEC 没有 EPS"},
        {"ticker": "IDX", "kind": "index", "skip": "ETF/指数：SEC 没有 EPS"}],
        "skipped": "未纳入：SPY、IDX（ETF/指数：SEC 没有 EPS）", "notes": ["AAA: x"]}
    out = ep.overlay(table, DOC)
    assert [r["ticker"] for r in out["rows"]] == ["AAA", "SPY", "IDX"]
    assert out["rows"][1]["gaap"]["pe"] == 22.8
    assert out["skipped"] == "未纳入：IDX（ETF/指数：SEC 没有 EPS）"
    assert out["notes"] == ["AAA: x", "SPY: 合成说明"]
    assert table["rows"][1].get("skip")                           # 不改原表
    assert ep.overlay(table, None) is table
    assert [r["ticker"] for r in ep.overlay({"rows": []}, DOC)["rows"]] == []
    assert [r["ticker"] for r in ep.overlay({"rows": []}, DOC, add_missing=True)["rows"]] == ["SPY"]
    assert ep.overlay(None, DOC, add_missing=True)["rows"][0]["ticker"] == "SPY"


def test_overlay_marks_a_row_older_than_the_table():
    """合成没成功、沿用着前几天的那行：和个股沿用旧行时一样标出日期，不当成今天的数。"""
    doc = {"rows": [{**DOC["rows"][0], "px_date": "2026-12-01"}]}
    table = {"px_date": "2026-12-03", "rows": [{"ticker": "SPY", "skip": "x"}], "notes": []}
    out = ep.overlay(table, doc)
    assert out["rows"][0]["asof"] == "2026-12-01" and out["rows"][0]["carried"]
    assert out["notes"][0].startswith("SPY: 这一行停在 2026-12-01") and out["notes"][1] == "SPY: 合成说明"
    assert out["rows"][0]["notes"] == ["合成说明"]          # 手机的估值块自己会加一句，不在行里再写一遍
    from app.services import ticker_card_service as tc
    v = tc.valuation_from(out, "SPY")
    assert sum("2026-12-01" in n for n in v["notes"]) == 1
    same = ep.overlay({**table, "px_date": "2026-12-01"}, doc)
    assert "carried" not in same["rows"][0]


def test_api_pe_rank_and_mobile_see_synthetic_row(tmp_path, monkeypatch):
    from fastapi.testclient import TestClient
    from app.mobile import context as ctx
    from app.services import pe_rank_service
    (tmp_path / "pe_rank_2026-12-03.json").write_text(json.dumps({"asof": "2026-12-03", "rows": [
        {"ticker": "SPY", "kind": "etf", "skip": "ETF/指数：SEC 没有 EPS"}], "notes": []}), encoding="utf-8")
    units, data = _universe()
    row = ep.build_row("SPY", {"asof": "2026-12-02", "units": units}, data, FX,
                       {"price": 500.0, "tpe": 22.0, "px_date": "2026-12-03"})
    (tmp_path / ep.OUT_FILE).write_text(json.dumps({"asof": "2026-12-03", "rows": [row]}), encoding="utf-8")
    monkeypatch.setattr(pe_rank_service, "OUT_DIR", tmp_path)
    from app.main import app
    got = TestClient(app).get("/api/pe_rank").json()
    spy = next(r for r in got["rows"] if r["ticker"] == "SPY")
    assert "skip" not in spy and spy["fwd"]["fy2_pe"] == row["fwd"]["fy2_pe"]
    sh = ctx.Shared(scanner_dir=tmp_path, pe_dir=tmp_path)
    v = ctx.valuation(sh.pe, "SPY")
    assert v["fy2_pe"] == row["fwd"]["fy2_pe"] and not v.get("missing")
    assert not ctx.pe_missing(sh.pe, "SPY")


def test_daily_pe_rank_runs_etf_last_unless_switched_off(tmp_path, monkeypatch):
    from valuation import pe_rank as pr
    import etf_pe as ep_mod                     # pe_rank 里按 valuation/ 在 sys.path 上的名字导入
    calls = []
    monkeypatch.setattr(pr, "collect", lambda t, kind, email: {"ticker": t, "kind": kind, "skip": pr.ETF_SKIP})
    monkeypatch.setattr(pr, "contact_email", lambda: "x@example.com")
    monkeypatch.setattr(pr, "extra_tickers", lambda known, **k: [])
    monkeypatch.setattr(ep_mod, "run", lambda out: calls.append(out) or out / ep_mod.OUT_FILE)
    wl = tmp_path / "w.toml"
    wl.write_text('[tickers.SPY]' + chr(10) + 'kind = "etf"' + chr(10), encoding="utf-8")
    base = ["pe_rank.py", "--watchlist", str(wl), "--out-dir", str(tmp_path)]
    monkeypatch.setenv("PE_RANK_ETF", "1")
    monkeypatch.setattr("sys.argv", base)
    pr.main()
    assert calls == [tmp_path]
    monkeypatch.setattr("sys.argv", base + ["--no-etf"])
    pr.main()
    monkeypatch.setattr("sys.argv", base + ["--tickers", "SPY"])
    pr.main()
    assert calls == [tmp_path]                 # --no-etf、--tickers 都不跑


# ---- Copilot 评审补的 ----

def _summary(est_ccy, price_ccy="USD"):
    e = lambda v: {"avg": v, "low": v, "high": v, "numberOfAnalysts": 5, "earningsCurrency": est_ccy}  # noqa: E731
    return {"quoteSummary": {"result": [{
        "earningsTrend": {"trend": [{"period": "0y", "earningsEstimate": e(72.0)},
                                    {"period": "+1y", "earningsEstimate": e(84.0)}]},
        "price": {"regularMarketPrice": 85.33, "currency": price_ccy},
        "defaultKeyStatistics": {"lastFiscalYearEnd": 1767139200, "trailingEps": 8.91},
        "financialData": {"financialCurrency": "CNY"}}]}}


def test_estimate_currency_comes_from_earnings_currency():
    assert ep.parse_summary(_summary("CNY"))["ccy"] == "CNY"
    assert ep.parse_summary(_summary("USD"))["ccy"] == "USD"     # financialCurrency 是 CNY 也不管
    v = ep.parse_summary(_summary("CNY"))
    assert v["trailing_eps"] == 8.91                               # TTM 是报价币种（美元），不换
    assert ep.parse_summary(_summary("CNY", price_ccy="HKD"))["trailing_eps"] is None
    mixed = _summary("CNY")
    mixed["quoteSummary"]["result"][0]["earningsTrend"]["trend"][1]["earningsEstimate"]["earningsCurrency"] = "USD"
    assert ep.parse_summary(mixed)["ccy"] is None                  # 两期币种不一致：判不了
    assert ep.cal_year({**stock(100, 1, 2, ts(2025, 12, 31)), "ccy": None}, 2027, "avg", FX) == (None, False)


def test_missing_range_bound_keeps_average():
    units, data = _universe()
    for t in list(data)[:5]:                                      # 四分之一的市值没有最低预期
        data[t]["est"]["+1y"]["low"] = None
    r = ep.build_row("SPY", {"asof": "2026-12-02", "units": units}, data, FX,
                     {"price": 500.0, "px_date": "2026-12-03"})
    assert r["fwd"]["fy2_pe"] and "fy2_pe_lo" not in r["fwd"] and "fy2_pe_hi" not in r["fwd"]
    json.dumps(r, allow_nan=False)


def test_partial_refresh_keeps_previous_row(tmp_path, monkeypatch):
    old = {"asof": "2026-12-02", "rows": [{"ticker": "SPY", "asof": "2026-12-02", "close": 1},
                                          {"ticker": "QQQ", "asof": "2026-12-02", "close": 2}]}
    (tmp_path / ep.OUT_FILE).write_text(json.dumps(old), encoding="utf-8")
    monkeypatch.setattr(ep, "compute", lambda out_dir=None: {
        "SPY": {"ticker": "SPY", "close": 3, "px_date": "2026-12-03"},
        "QQQ": {"ticker": "QQQ", "skip": "成分股合成失败：429"}})
    assert ep.run(tmp_path) == ["SPY"]                       # 沿用旧行的不算这次算出来的
    rows = {r["ticker"]: r for r in ep.load(tmp_path)["rows"]}
    assert rows["SPY"]["close"] == 3 and rows["SPY"]["asof"] == "2026-12-03"
    assert rows["QQQ"]["close"] == 2 and rows["QQQ"]["asof"] == "2026-12-02"
    monkeypatch.setattr(ep, "compute", lambda out_dir=None: {"SPY": {"ticker": "SPY", "skip": "x"},
                                                             "QQQ": {"ticker": "QQQ", "skip": "x"}})
    assert ep.run(tmp_path) == [] and len(ep.load(tmp_path)["rows"]) == 2   # 全失败不动文件


def test_fetch_one_falls_back_when_internal_api_changes(monkeypatch):
    import yfinance as yf

    class Q:
        def _fetch(self, proxy, modules):          # 老版本签名：按关键字只传 modules 会 TypeError
            raise AssertionError("不该走到这里")

    class T:
        def __init__(self, t):
            self._quote = Q()
    monkeypatch.setattr(yf, "Ticker", T)
    monkeypatch.setattr(ep, "_fetch_two_calls", lambda t: {"via": "public"})
    assert ep.fetch_one("AAA") == ("AAA", {"via": "public"})
