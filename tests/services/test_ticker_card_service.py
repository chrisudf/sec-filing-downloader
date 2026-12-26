# -*- coding: utf-8 -*-
"""一只票一页的概况卡：三个来源各自读文件、缺一块不影响别的块、顶上一行的模板。

全部用假文件 (票名 / 持仓都是编的)，不碰真实的 reports / 持仓快照。
"""
import asyncio
import json

from app.services import ticker_card_service as tc

PE = {"asof": "2026-11-27", "rows": [
    {"ticker": "QQQ", "kind": "index", "skip": "ETF/指数：SEC 没有 EPS"},
    {"ticker": "ABC", "close": 100.0, "px_date": "2026-11-25",
     "gaap": {"pe": 30.0, "r10": 40.0, "r3": 20.0,
              "onetime": {"pe": 28.0, "clean": {"r10": 35.0, "r3": 18.0}}},
     "fwd": {"fy1_pe": 25.0, "fy2_pe": 21.0, "fy2_pe_lo": 18.0, "fy2_pe_hi": 24.0},
     "rev": {"up30": 3, "down30": 1}, "fy_labels": ["FY2026", "FY2027"]}]}


def _scanner(tmp, generated="2026-11-27T16:00:00-05:00", mode="close", suffix="", **row):
    (tmp / "reports").mkdir(exist_ok=True)
    r = {"symbol": "ABC", "state": "UPTREND", "state_since": "2026-11-20",
         "tech": {"close": 110.0, "as_of": "2026-11-27", "change_pct": 1.2},
         "zone_dist_pct": 10.0, "below_floor": False, "earnings": "2026-12-10",
         "exdiv": "2026-12-01", "notes": [], "csp": None, "leap": None,
         "8k": {"events": [{"tier": "important", "form": "424B5", "filed": "2026-11-26",
                            "labels": [["", "ATM 新额度 (按市价陆续卖)", "important"]],
                            "snippet": "上限 $1B", "url": "https://www.sec.gov/x.htm"}]},
         "insider": {"summary": {"n": 3, "n_buyers": 2, "value": 1e6, "avg_price": 95.0,
                                 "cluster": True, "window_days": 180}}}
    r.update(row)
    (tmp / "reports" / f"latest-{mode}{suffix}.json").write_text(
        json.dumps({"mode": mode, "generated_et": generated, "results": [r]}), encoding="utf-8")
    (tmp / "watchlist.toml").write_text('[tickers.ABC]\nvalue_zone = [90.0, 100.0]\n',
                                        encoding="utf-8")


def _holdings(tmp):
    d = tmp / "ibkr"
    d.mkdir()
    (d / "U1.json").write_text(json.dumps({
        "stocks": [{"symbol": "ABC", "quantity": 10, "cost_basis": 950.0}],
        "options": [{"underlying": "ABC", "expiry": "18DEC26", "strike": 90.0, "right": "P",
                     "quantity": -2}]}), encoding="utf-8")
    (d / "U2.json").write_text(json.dumps({
        "stocks": [{"symbol": "ABC", "quantity": 5, "cost_basis": 500.0}],
        "options": [{"underlying": "ABC", "expiry": "21JAN28", "strike": 120.0, "right": "C",
                     "quantity": 1},
                    {"underlying": "XYZ", "expiry": "18DEC26", "strike": 5.0, "right": "P",
                     "quantity": -1}]}), encoding="utf-8")
    return str(d)


def _pe_dir(tmp):
    d = tmp / "pe"
    d.mkdir()
    (d / "pe_rank_2026-11-27.json").write_text(json.dumps(PE), encoding="utf-8")
    return d


def test_full_card(tmp_path):
    _scanner(tmp_path)
    c = tc.build_card("ABC", pe_dir=_pe_dir(tmp_path), scanner_dir=tmp_path,
                      ibkr_dir=_holdings(tmp_path))
    # 有一次性项: 跟 PE 表一样用还原口径; 分位已是 0-100
    assert c["valuation"]["ttm_pe"] == 28.0 and c["valuation"]["r10"] == 35.0
    assert c["status"] == ("下财年 PE 21.0x · TTM 28.0x（10 年 P35） · 价值区上方 +10% · "
                           "趋势上方 · 财报 12-10 · 除息 12-01 · 持股 15 · 卖 put 2 张 · 买 call 1 张")
    s = c["scanner"]
    assert s["zone"] == [90.0, 100.0] and s["manual"] is False
    assert s["events"][0]["labels"] == "ATM 新额度 (按市价陆续卖)"
    assert s["events"][0]["mark"] == "🟠"
    h = c["holdings"]
    assert h["shares"] == 15 and abs(h["avg_cost"] - 1450 / 15) < 1e-9   # 两户合计
    assert [(o["expiry"], o["right"], o["qty"]) for o in h["options"]] == [
        ("2026-12-18", "P", -2), ("2028-01-21", "C", 1)]                    # 别的票不混进来


def test_below_floor_and_zone_state_not_repeated(tmp_path):
    _scanner(tmp_path, state="LEFT_ZONE", zone_dist_pct=-15.0, below_floor=True,
             tech={"close": 85.0}, earnings="", exdiv=None)
    c = tc.build_card("ABC", pe_dir=tmp_path / "nope", scanner_dir=tmp_path, ibkr_dir="")
    assert c["status"] == "破价值区下沿 -6%"
    assert c["valuation"] is None and c["holdings"] is None


def test_newer_of_open_close_and_manual_only_as_fallback(tmp_path):
    _scanner(tmp_path, generated="2026-11-28T09:45:00-05:00", mode="open", state="PULLBACK")
    _scanner(tmp_path, generated="2026-11-27T16:00:00-05:00", mode="close")
    s = tc.scanner_block("ABC", tmp_path)
    assert (s["mode"], s["state"]) == ("open", "PULLBACK")
    # 只有手动跑的 (本机开发): 退到 -manual 并标出来
    for p in (tmp_path / "reports").glob("latest-*.json"):
        p.unlink()
    _scanner(tmp_path, suffix="-manual")
    assert tc.scanner_block("ABC", tmp_path)["manual"] is True


def test_missing_ticker_and_skipped_row(tmp_path):
    _scanner(tmp_path)
    pe = _pe_dir(tmp_path)
    c = tc.build_card("ZZZ", pe_dir=pe, scanner_dir=tmp_path, ibkr_dir="")
    assert c["valuation"]["missing"] == "不在 watchlist PE 表里"
    assert c["scanner"]["missing"] == "不在 scanner 的 watchlist 里"
    assert c["status"] == ""
    assert tc.valuation_block("QQQ", pe)["missing"].startswith("ETF/指数")


def test_holdings_errors(tmp_path):
    assert tc.holdings_block("ABC", "") is None
    assert "没有 U*.json" in tc.holdings_block("ABC", str(tmp_path))["error"]
    (tmp_path / "U1.json").write_text("{bad", encoding="utf-8")
    assert "读取失败" in tc.holdings_block("ABC", str(tmp_path))["error"]


def _accounts(tmp, **periods):
    d = tmp / "ibkr"
    d.mkdir()
    for name, extra in periods.items():
        (d / f"{name}.json").write_text(json.dumps({
            "stocks": [{"symbol": "BRK B", "quantity": 5, "cost_basis": 2000.0}],
            "options": [{"underlying": "BRK B", "expiry": "18DEC26", "strike": 400.0, "right": "P",
                         "quantity": -1}], **extra}), encoding="utf-8")
    return str(d)


def test_class_shares_match_however_they_are_written(tmp_path):
    """网页输入 BRK.B、PE 表写 BRK-B、IBKR 写「BRK B」：是同一只。"""
    pe = tmp_path / "pe"
    pe.mkdir()
    (pe / "pe_rank_2026-11-27.json").write_text(json.dumps(
        {"asof": "2026-11-27", "rows": [{"ticker": "BRK-B", "close": 500.0, "gaap": {"pe": 15.0}}]}),
        encoding="utf-8")
    folder = _accounts(tmp_path, U1={})
    for typed in ("BRK.B", "BRK-B"):
        c = tc.build_card(typed, pe_dir=pe, scanner_dir=tmp_path, ibkr_dir=folder)
        assert c["valuation"]["ttm_pe"] == 15.0
        assert c["holdings"]["shares"] == 5 and len(c["holdings"]["options"]) == 1


def test_holdings_date_is_the_older_account(tmp_path):
    """两户合计只能新到较旧的那一户；文件时间不算数（拉一次两份都是刚才）。"""
    folder = _accounts(
        tmp_path, U1={"nav_history": [{"date": "2026-12-20"}, {"date": "2026-12-23"}]},
        U2={"statement": {"Period": "November 1, 2026 - December 3, 2026"}})
    h = tc.holdings_block("BRK-B", folder)
    assert (h["asof"], h["newer"], h["shares"]) == ("2026-12-03", "2026-12-23", 10)


def test_holdings_without_a_statement_date(tmp_path):
    """说不出日期就是说不出：文件是刚从服务器拉的，它的时间会让人以为持仓是今天的。"""
    folder = _accounts(tmp_path, U1={"statement": {"Period": "2026-12-01 → 2026-12-18"}}, U2={})
    h = tc.holdings_block("BRK-B", folder)
    assert (h["asof"], h["newer"], h["shares"]) == (None, None, 10)


def test_holdings_a_weekend_apart_are_not_flagged(tmp_path):
    folder = _accounts(tmp_path, U1={"statement": {"Period": "2026-12-01 → 2026-12-18"}},
                       U2={"statement": {"Period": "2026-12-21 → 2026-12-21"}})
    h = tc.holdings_block("BRK-B", folder)
    assert (h["asof"], h["newer"]) == ("2026-12-18", None)


def test_endpoint_validates_ticker(monkeypatch, tmp_path):
    monkeypatch.setattr(tc, "SCANNER_DIR", tmp_path)
    monkeypatch.setattr(tc, "IBKR_DIR", "")
    out = asyncio.run(tc.ticker_card("abc"))
    assert out["ticker"] == "ABC"


def test_pct_rounds_like_js():
    # Python round(34.5) == 34 (银行家舍入); Watchlist 页的 Math.round 给 35
    assert tc._pct(34.5) == "P35"
    assert tc._pct(35.5) == "P36"
    assert tc._pct(34.49) == "P34"
    assert tc._pct(None) == "—"


def _pe_rows(tmp, gaap):
    d = tmp / "pe2"
    d.mkdir()
    (d / "pe_rank_2026-11-28.json").write_text(json.dumps(
        {"asof": "2026-11-28", "rows": [{"ticker": "ABC", "close": 100.0, "gaap": gaap}]}),
        encoding="utf-8")
    return d


def test_onetime_never_falls_back_to_gaap(tmp_path):
    # 还原后转亏: pe 为 None → 不能拿 GAAP 30x 顶上; 还原分布缺失 → 分位为空
    v = tc.valuation_block("ABC", _pe_rows(tmp_path, {
        "pe": 30.0, "r10": 40.0, "r3": 20.0, "onetime": {"pe": None, "clean": {}}}))
    assert v["ttm_pe"] is None and v["ttm_loss"] and v["ttm_clean"]
    assert v["r10"] is None and v["r3"] is None


def test_no_onetime_uses_gaap(tmp_path):
    v = tc.valuation_block("ABC", _pe_rows(tmp_path, {"pe": 30.0, "r10": 40.0, "r3": 20.0}))
    assert (v["ttm_pe"], v["r10"], v["r3"], v["ttm_clean"], v["ttm_loss"]) == (30.0, 40.0, 20.0, False, False)


def _val(gaap, **row):
    return tc.valuation_from({"asof": "2026-11-27", "rows": [
        {"ticker": "ABC", "close": 80.0, "px_date": "2026-11-25", "gaap": gaap, **row}]}, "ABC")


def test_loss_now_is_not_an_old_pe():
    v = _val({"pe": None, "r10": None, "date": "2020-07-27", "fresh": False, "loss_end": "2026-09-30"})
    assert v["ttm_pe"] is None and v["ttm_loss"] and not v["ttm_clean"] and v["ttm_stale"] is None
    assert v["notes"] == ["最近四季（至 2026-09-30）合计亏损，没有 TTM PE"]


def test_pe_stuck_on_an_old_date_is_blank():
    """手机和概况卡没有地方标 †：停在旧日期的 PE 和分位给空，不能当成现在的（2026-11-27 的 MSTR
    收盘 79.96，手机写 77.0 倍 / P86，那是 2020-07-27 的数）。"""
    old = {"pe": 28.1, "r10": 85.95, "r5": 60.0, "r3": 50.0, "date": "2020-07-27", "fresh": False,
           "p3": {"10": 20.0, "50": 30.0, "90": 40.0}}
    one = {"asof": "2020-07-27", "pe": 77.0, "clean": {"r10": 86.0, "r5": 1.0, "r3": 1.0}}
    for g in (old, dict(old, onetime=one)):
        v = _val(g)
        assert (v["ttm_pe"], v["r10"], v["r5"], v["r3"]) == (None, None, None, None)
        assert v["ttm_stale"] == "2020-07-27" and not v["ttm_loss"] and not v["ttm_clean"]
        assert "2020-07-27" in v["notes"][0]
        assert "TTM" not in tc.status_line(v, None, None)
    assert _val(old)["p3"] == {"10": 20.0, "50": 30.0, "90": 40.0}      # 近 3 年带是历史分布，照给
    # AMZN / GOOG 型：带子停在 7 月，但已拿最新窗口 × 当天收盘还原，就是现在的数
    v = _val(dict(old, onetime=dict(one, asof="2026-11-25")))
    assert v["ttm_pe"] == 77.0 and v["r10"] == 86.0 and v["ttm_clean"] and v["ttm_stale"] is None


def test_old_ps_is_blank():
    ps = {"pe": 4.0, "r10": 80.0, "date": "2023-05-01"}
    v = _val({"pe": 10.0, "fresh": True}, ps=dict(ps, fresh=False))
    assert v["ps"] is None and v["ps_r10"] is None
    assert _val({"pe": 10.0, "fresh": True}, ps=dict(ps, fresh=True))["ps"] == 4.0


def test_bad_option_expiry_is_isolated(tmp_path):
    (tmp_path / "U1.json").write_text(json.dumps({"options": [
        {"underlying": "ABC", "expiry": "2026-12-18", "strike": 90.0, "right": "P", "quantity": -1}]}),
        encoding="utf-8")
    # 以前是生成器留到 try 外面 sorted 才求值 → 500; 现在归为持仓读取错误
    assert "读取失败" in tc.holdings_block("ABC", str(tmp_path))["error"]


def test_scanner_block_passes_volume_profile(tmp_path):
    p = {"bars": 63, "partial": False, "start": "2026-09-02", "end": "2026-12-01",
         "low": 90.0, "high": 120.0, "poc": 101.5, "val": 95.0, "vah": 108.0,
         "position": "inside", "close": 110.0, "dense_below": {"lo": 100.0, "hi": 103.0},
         "dense_above": None, "shares": [0.1] * 10, "zones": [{"kind": "thick"}]}
    _scanner(tmp_path, tech={"close": 110.0, "as_of": "2026-12-01",
                             "vp": {"3M": p, "6M": p, "bogus": p, "12M": {"shares": []}}})
    vp = tc.scanner_block("ABC", tmp_path)["vp"]
    assert set(vp) == {"3M", "6M"}               # 不认识的窗口 / 空分布不传
    assert vp["3M"]["poc"] == 101.5 and len(vp["3M"]["shares"]) == 10
    assert "zones" not in vp["3M"]               # 前端用不到的不传
    assert vp["3M"]["dense_below"] == {"lo": 100.0, "hi": 103.0}


def test_scanner_block_without_volume_profile(tmp_path):
    _scanner(tmp_path)                           # 旧报告没有 tech.vp
    assert tc.scanner_block("ABC", tmp_path)["vp"] is None


def test_valuation_carries_r5_band_ntm_growth_ps():
    d = {"asof": "2026-12-04", "rows": [
        {"ticker": "AAA", "close": 100.0,
         "gaap": {"pe": 30.0, "r10": 40.0, "r5": 35.0, "r3": 20.0,
                  "p3": {"10": 22.0, "50": 28.0, "90": 36.0}},
         "fwd": {"fy1_pe": 25.0, "fy2_pe": 20.0, "ntm_pe": 21.3, "growth": 0.25,
                 "fy2_down": True, "hg_low": {"growth": 0.5, "rank": 3}},
         "ps": {"pe": 6.5, "r10": 55.0}},
        {"ticker": "OTX", "close": 50.0,
         "gaap": {"pe": 10.0, "r10": 1.0, "r5": 1.0, "r3": 1.0, "p3": {10: 9.0, 50: 11.0, 90: 14.0},
                  "onetime": {"pe": 15.0, "clean": {"r10": 30.0, "r5": 31.0, "r3": 32.0,
                                                    "p3": {10: 12.0, 50: 16.0, 90: 20.0}}}},
         "fwd": {}, "ps": {"err": "样本不足"}}]}
    v = tc.valuation_from(d, "AAA")
    assert (v["r10"], v["r5"], v["r3"]) == (40.0, 35.0, 20.0)
    assert v["p3"] == {"10": 22.0, "50": 28.0, "90": 36.0}
    assert (v["ntm_pe"], v["growth"], v["fy2_down"], v["hg_low"]) == (21.3, 0.25, True, True)
    assert (v["ps"], v["ps_r10"]) == (6.5, 55.0)
    # 一次性项：分位和近 3 年带都换成还原口径；P/S 取不到就是空
    v = tc.valuation_from(d, "OTX")
    assert (v["ttm_pe"], v["r10"], v["r5"], v["r3"]) == (15.0, 30.0, 31.0, 32.0)
    assert v["p3"] == {"10": 12.0, "50": 16.0, "90": 20.0}
    assert v["ps"] is None and v["ps_r10"] is None and v["ntm_pe"] is None


def test_valuation_growth_uses_onetime_adjusted():
    """AMZN 2026 型：本财年预期含一次性项 -> growth 给扣除后的，原值在 growth_onetime。"""
    d = {"asof": "2026-12-10", "rows": [
        {"ticker": "AMZN", "close": 257.55, "gaap": {"pe": 30.0},
         "fwd": {"growth": -0.164, "fy1_onetime": {"ps": 4.35, "fy1_adj": 8.45, "growth_adj": 0.265}}},
        {"ticker": "BBB", "close": 10.0, "gaap": {"pe": 30.0}, "fwd": {"growth": 0.1}}]}
    v = tc.valuation_from(d, "AMZN")
    assert v["growth"] == 0.265
    assert v["growth_onetime"] == {"raw": -0.164, "fy1_adj": 8.45, "ps": 4.35}
    v = tc.valuation_from(d, "BBB")
    assert v["growth"] == 0.1 and v["growth_onetime"] is None
