# -*- coding: utf-8 -*-
"""watchlist 批量 PE 分位表（valuation/pe_rank.py）的纯函数：分位/陈旧判定、前瞻 PE、渲染。

联网部分（load_inputs / fetch_consensus / yfinance info）不在这里测——它们都是
既有模块的函数，本模块只负责拼装与口径。
"""
import json
from datetime import date, timedelta
from pathlib import Path

import pytest

from valuation import pe_rank as pr

KEY = "pe_trailing"
TODAY = date.today()


def _series(vals, end=TODAY):
    """逐日序列（末值=最新），日期倒推，间隔 1 天。"""
    n = len(vals)
    return [{"date": (end - timedelta(days=n - 1 - i)).isoformat(), KEY: v}
            for i, v in enumerate(vals)]


def _band(vals, end=TODAY, thin=False, with_series=False, recent=None):
    s = _series(vals, end)
    b = {"current": dict(s[-1], ttm_period="2026-06-30"), "_sorted": sorted(vals),
         "thin_coverage": thin, "days": len(vals), "recent": recent}
    if with_series:
        b["series"] = s
    return b


def test_rank_and_fresh():
    vals = list(range(10, 310))            # 300 天，末值 309 = 最高
    vals[-1] = 12                          # 当前压到很低
    b10 = _band(vals)
    b5 = _band(vals, with_series=True, recent={"pctiles": {10: 1, 50: 2, 90: 3}})
    m = pr.summarize(b10, b5, TODAY, KEY)
    assert m["fresh"] and m["pe"] == 12
    # 严格低于 12 的只有 10、11 两天
    assert round(m["r10"], 2) == round(100 * 2 / 300, 2)
    assert m["r5"] == m["r10"]
    assert m["p3"] == {10: 1, 50: 2, 90: 3}


def test_stale_current_is_flagged():
    b10 = _band(list(range(300)), end=TODAY - timedelta(days=40))
    m = pr.summarize(b10, None, TODAY, KEY)
    assert not m["fresh"]
    assert m["r5"] is None and m["r3"] is None


def _latest(eps, end="2026-09-30"):
    return {"period_end": end, "known_from": "2026-10-30", "ttm_eps": eps}


def test_loss_now_has_no_pe_and_no_rank():
    """最新公布的四季合计是亏损：以前拿末个有效点顶上（MSTR 在 2026 年一直显示 2020-07 的 77 倍）。"""
    vals = [float(v) for v in range(1, 301)]
    b10 = dict(_band(vals, end=TODAY - timedelta(days=900)), latest_window=_latest(-42.3))
    m = pr.summarize(b10, None, TODAY, KEY)
    assert m["pe"] is None and m["eps"] is None and m["r10"] is None and not m["fresh"]
    assert m["loss_end"] == "2026-09-30"
    assert m["date"] == (TODAY - timedelta(days=900)).isoformat()      # 上一次有 PE 是哪天，留着


def test_old_window_is_not_current_even_within_a_week():
    """亏损 / 畸变的新一季刚公布两天：旧窗口的 PE 离最新收盘不到 7 天，但说的已经不是现在。"""
    vals = [float(v) for v in range(1, 301)]
    b10 = dict(_band(vals, end=TODAY - timedelta(days=2)), latest_window=_latest(5.0))
    m = pr.summarize(b10, None, TODAY, KEY)
    assert not m["fresh"] and m["pe"] == 300 and "loss_end" not in m
    assert pr.summarize(dict(b10, latest_window=_latest(-1.0)), None, TODAY, KEY)["pe"] is None
    # 同一扇窗口、只差几天（外汇缺一天之类）仍算现在的；没有这一项的老数据照旧只看天数
    assert pr.summarize(dict(b10, latest_window=_latest(5.0, "2026-06-30")), None, TODAY, KEY)["fresh"]
    assert pr.summarize(dict(b10, latest_window=None), None, TODAY, KEY)["fresh"]


def test_thin_coverage_withholds_rank():
    m = pr.summarize(_band([20.0] * 100, thin=True), None, TODAY, KEY)
    assert m["r10"] is None and m["thin"]
    # 10y 够厚、5y 薄（近 5 年才转盈的型）：只扣 5y，不连坐 10y
    vals = [float(v) for v in range(300)]
    m = pr.summarize(_band(vals), _band(vals, thin=True, with_series=True), TODAY, KEY)
    assert m["r10"] is not None and m["r5"] is None


def test_three_year_rank_uses_only_recent_days():
    # 前 800 天 PE=500（都在 3 年前，全高于当前），近 3 年 300 天 PE 从 1 涨到 300
    old = [{"date": (TODAY - timedelta(days=2000 - i)).isoformat(), KEY: 500.0}
           for i in range(800)]
    new = _series([float(v) for v in range(1, 301)])
    series = old + new
    b5 = {"current": new[-1], "_sorted": sorted(s[KEY] for s in series),
          "thin_coverage": False, "days": len(series), "series": series, "recent": None}
    b10 = dict(b5)
    m = pr.summarize(b10, b5, TODAY, KEY)
    assert round(m["r3"], 2) == round(100 * 299 / 300, 2)   # 近 3 年里最高
    assert round(m["r10"], 2) == round(100 * 299 / 1100, 2)  # 全窗里被 500 那段压低


def test_three_year_rank_needs_min_days():
    b5 = _band([float(v) for v in range(100)], with_series=True)
    m = pr.summarize(b5, b5, TODAY, KEY)
    assert m["r3"] is None


def test_forward_pe_and_range_direction():
    cons = {"fy1": {"avg": 9.31, "low": 9.01, "high": 10.1, "n": 51},
            "fy2": {"avg": 15.68, "low": 9.80, "high": 18.75, "n": 53}}
    fw = pr.forward(225.51, cons)
    assert round(fw["fy1_pe"], 1) == 24.2
    assert round(fw["fy2_pe"], 1) == 14.4
    # 最乐观预期 -> 最低 PE
    assert fw["fy2_pe_lo"] < fw["fy2_pe"] < fw["fy2_pe_hi"]
    assert not fw["fy2_low_nonpos"]


def test_forward_loss_and_nan():
    nan = float("nan")
    fw = pr.forward(70.0, {"fy1": {"avg": -0.4, "low": -0.6, "high": -0.2, "n": 12},
                           "fy2": {"avg": 0.05, "low": -0.3, "high": 0.4, "n": 12}})
    assert fw["fy1_pe"] is None
    assert fw["fy2_pe_hi"] is None and fw["fy2_low_nonpos"]
    assert "含亏损" in pr._fwd_cells(fw)[2]
    fw = pr.forward(70.0, {"fy2": {"avg": nan, "low": nan, "high": nan, "n": 0}})
    assert fw["fy2_pe"] is None and not fw["fy2_low_nonpos"]
    assert pr._fwd_cells(fw)[2] == "—–—"
    # 分母趋零：RKLB 实测 70.31 ÷ 0.02 = 3515x
    fw = pr.forward(70.31, {"fy2": {"avg": 0.02, "low": -0.3, "high": 0.02, "n": 9}})
    assert pr._fwd_cells(fw)[1:] == [">999x", ">999–含亏损", "—"]


def test_last_close_skips_unsettled_nan_row():
    import pandas as pd
    nan = float("nan")
    idx = pd.to_datetime(["2026-09-29", "2026-09-30", "2026-10-01"]).tz_localize("America/New_York")
    hist = pd.DataFrame({"Open": [230.97, 229.27, 229.95], "Close": [227.21, 228.38, nan]},
                        index=idx)
    assert pr.last_close(hist) == (228.38, date(2026, 9, 30))
    import pytest
    with pytest.raises(RuntimeError):
        pr.last_close(hist.assign(Close=nan))


def _row(**over):
    m = {"pe": 28.5, "date": TODAY.isoformat(), "fresh": True, "ttm_period": "2026-07-26",
         "days10": 2000, "thin": False, "r10": 7.0, "r5": 2.0, "r3": 2.0,
         "p3": {10: 33, 50: 51, 90: 73}}
    r = {"ticker": "NVDA", "close": 225.51, "px_date": TODAY, "gaap": dict(m),
         "op": dict(m), "fwd": pr.forward(225.51, {"fy2": {"avg": 15.68, "low": 9.8,
                                                           "high": 18.75, "n": 53}}),
         "fy_labels": ("FY2027(至2027-01)", "FY2028(至2028-01)"),
         "yh": {"tpe": 28.47, "peg": 0.49}, "notes": []}
    r.update(over)
    return r


def test_render_columns_align():
    stale = dict(_row()["gaap"], fresh=False, date="2026-07-30")
    rows = [_row(), _row(ticker="AMZN", gaap=stale),
            {"ticker": "QQQ", "kind": "index", "skip": pr.ETF_SKIP},
            _row(ticker="RKLB", gaap={"err": "样本不足"}, op={"err": "样本不足"}),
            {"ticker": "GLD", "kind": "etf", "skip": pr.ETF_SKIP},
            {"ticker": "XYZ", "skip": "yfinance 取不到 XYZ 价格"}]
    text, notes = pr.render(rows, "2026-09-24")
    table = [ln for ln in text.splitlines() if ln.startswith("| ")]
    # 跳过的票不占表格行：表头 + 3 只有数的票
    assert len(table) == 1 + 3
    assert not any(ln.startswith(("| QQQ", "| GLD", "| XYZ")) for ln in table)
    assert all(ln.count("|") == len(pr.HEADER) + 1 for ln in table)
    # 汇成表格下方一行，同因合并、不同因分开
    assert f"未纳入：QQQ、GLD（{pr.ETF_SKIP}）；XYZ（yfinance 取不到 XYZ 价格）" in text
    assert "28.5x†2026-07-30" in text
    assert any("AMZN TTM: 当前 TTM 窗口被剔" in n for n in notes)
    assert not any("QQQ" in n or "GLD" in n for n in notes)   # 脚注也不再逐条列
    assert any("RKLB 营业线: 样本不足" in n for n in notes)
    assert pr.skipped_line([_row()]) is None
    assert "未纳入" not in pr.render([_row()], "2026-09-24")[0]


def test_loss_and_stale_cells_in_all_three_groups():
    """MSTR 型：TTM 和营业线都在亏损、P/S 停在旧日期。旧数不能不带标记地摆在今天的价格旁边。"""
    base = _row()["gaap"]
    loss = dict(base, pe=None, eps=None, r10=None, r5=None, r3=None, p3=None, fresh=False,
                date="2020-07-27", loss_end="2026-09-30")
    old = dict(base, pe=4.0, r10=80.0, fresh=False, date="2023-05-01")
    r = _row(ticker="MSTR", gaap=loss, op=dict(loss, date="2018-07-25"), ps=old)
    assert pr._band_cells(loss, TODAY) == ["亏损", "—", "—", "—", "—"]
    assert pr._op_cell(r) == "亏损" and pr._ps_cell(old, TODAY) == "4.0x·P80†2023-05-01"
    text, notes = pr.render([r], "2026-11-27")
    row = next(ln for ln in text.splitlines() if ln.startswith("| MSTR"))
    assert "2020" not in row and row.count("亏损") == 2
    assert "MSTR TTM: 最近四季（至 2026-09-30）合计亏损，没有 PE；上一次有 PE 是 2020-07-27" in notes
    assert any(n.startswith("MSTR P/S: ") and "2023-05-01" in n for n in notes)
    assert pr.bear_reading(r) is None and pr.op_divergence(r) is None
    rec = pr.csv_rows([r])[0]
    assert rec["gaap_pe"] is None and rec["gaap_loss_end"] == "2026-09-30"
    # 营业线停在旧日期：标 †，也不和今天的 GAAP 分位比
    r = _row(op=dict(base, pe=37.1, r10=97.8, fresh=False, date="2018-07-25"))
    assert pr._op_cell(r) == "37.1x†2018-07-25" and pr.op_divergence(r) is None
    assert pr.op_divergence(_row(op=dict(base, r10=97.8))) == pytest.approx(90.8)


def test_csv_rows_flatten_all_kinds():
    recs = pr.csv_rows([_row(), {"ticker": "QQQ", "skip": "index"}])
    assert list(recs[0]) == list(recs[1])       # 同一组列，DictWriter 不会缺列
    assert recs[0]["gaap_3y_p50"] == 51 and recs[1]["skip"] == "index"
    assert recs[0]["fy2_label"] == "FY2028(至2028-01)"
    # PEG 已删（docs/lessons/valuation.md 2026-10-12）：Yahoo 组只留 tPE 做对账
    assert "Yahoo tPE" in pr.HEADER and "PEG" not in pr.HEADER
    assert recs[0]["yahoo_tpe"] == 28.47 and "yahoo_peg" not in recs[0]


def test_load_watchlist(tmp_path):
    f = tmp_path / "w.toml"
    f.write_text('[tickers.QQQ]\nkind = "index"\n[tickers.MSFT]\n', encoding="utf-8")
    assert pr.load_watchlist(f) == [("QQQ", "index"), ("MSFT", "stock")]
    assert pr.load_watchlist(f, "msft, nvda") == [("MSFT", "stock"), ("NVDA", "stock")]
    assert pr.load_watchlist(tmp_path / "missing.toml", "aapl") == [("AAPL", "stock")]


# ---- ⚠ 标到「本财年 PE」格 / 盘中判定 / 网页 JSON ----

def _trend(a0, c0, a1, c1):
    return {"0y": {"90daysAgo": a0, "current": c0}, "+1y": {"90daysAgo": a1, "current": c1}}


def test_one_time_flag_marks_only_fy1_cell():
    from datetime import date
    # AMZN 2026-08 实测：0y 8.57→12.11（+41%），+1y 只 +5.5%
    flag = pr.one_time_flag(_trend(8.57, 12.11, 9.90, 10.45))
    assert round(flag["j0"], 2) == 0.41 and round(flag["j1"], 3) == 0.056
    assert "+41%" in pr.one_time_note(flag)
    fw = dict(pr.forward(249.27, {"fy1": {"avg": 12.87, "low": 9, "high": 15, "n": 50},
                                  "fy2": {"avg": 10.47, "low": 8.69, "high": 15.04, "n": 50}},
                         date(2026, 12, 31), date(2026, 8, 15)),
              fy1_suspect=flag)
    cells = pr._fwd_cells(fw)
    assert cells[0].endswith("⚠") and "⚠" not in cells[1] + cells[2]
    # 基本面上修两年一起抬：不是一次性
    assert pr.one_time_flag(_trend(8.0, 9.6, 9.0, 10.8)) is None
    assert pr.one_time_flag(None) is None


def test_fy1_suspect_reaches_csv_and_table():
    flag = {"j0": 0.48, "j1": 0.05}
    r = _row()
    r["fwd"] = dict(r["fwd"], ntm_pe=19.4, ntm_w1=0.3, fy1_suspect=flag)
    text, _ = pr.render([r], "2026-09-24")
    assert "19.4x⚠" in text           # NTM 混了本财年预期，⚠ 跟着标在 NTM 格
    r["fwd"]["ntm_w1"] = 0.0          # 权重 0 = NTM 就是下财年，不标
    assert "19.4x⚠" not in pr.render([r], "2026-09-24")[0]
    assert pr.csv_rows([r])[0]["fy1_suspect"] is True
    assert pr.csv_rows([_row()])[0]["fy1_suspect"] is False


def test_us_market_open():
    from datetime import datetime
    ET = pr.ET
    assert pr.us_market_open(datetime(2026, 9, 25, 10, 0, tzinfo=ET))       # 周五盘中
    assert not pr.us_market_open(datetime(2026, 9, 25, 9, 29, tzinfo=ET))
    assert not pr.us_market_open(datetime(2026, 9, 25, 16, 0, tzinfo=ET))
    assert not pr.us_market_open(datetime(2026, 9, 26, 11, 0, tzinfo=ET))   # 周六
    # 定时任务的时点：布里斯班周二到周六 08:00 = 美东周一到周五 18:00（已收盘）
    from zoneinfo import ZoneInfo
    assert not pr.us_market_open(datetime(2026, 9, 26, 8, 0, tzinfo=ZoneInfo("Australia/Brisbane")))
    # 布里斯班周六 00:30 = 美东周五 10:30（盘中）
    assert pr.us_market_open(datetime(2026, 9, 26, 0, 30, tzinfo=ZoneInfo("Australia/Brisbane")))


def test_render_marks_intraday():
    assert pr.INTRADAY_NOTE in pr.render([_row()], "2026-09-25", intraday=True)[0]
    assert pr.INTRADAY_NOTE not in pr.render([_row()], "2026-09-25")[0]


def test_payload_is_strict_json():
    import json
    nan = float("nan")
    rows = [_row(yh={"tpe": nan, "peg": None}),
            _row(ticker="MSFT", px_date=TODAY - timedelta(days=3)),
            {"ticker": "QQQ", "skip": "index"}]
    p = pr.payload(rows, ["n1"], "2026-09-25", "2026-09-25T08:00:00+10:00", False, "w.toml")
    s = json.dumps(p, allow_nan=False)            # NaN 残留会在这里抛
    back = json.loads(s)
    assert back["px_date"] == TODAY.isoformat()   # 取各票最大价格日
    assert back["rows"][0]["yh"]["tpe"] is None
    assert back["rows"][0]["gaap"]["p3"]["50"] == 51           # int 键 -> str 键
    assert back["rows"][0]["fy_labels"] == ["FY2027(至2027-01)", "FY2028(至2028-01)"]
    assert back["header"] == pr.HEADER and back["notes"] == ["n1"]
    assert back["skipped"] == "未纳入：QQQ（index）"          # 网页与 md 同一行文字


def test_write_atomic_leaves_no_tmp(tmp_path, monkeypatch):
    f = tmp_path / "pe_rank_2026-09-25.json"
    pr.write_atomic(f, '{"a": 1}')
    pr.write_atomic(f, '{"a": 2}')
    assert f.read_text(encoding="utf-8") == '{"a": 2}'
    assert [p.name for p in tmp_path.iterdir()] == [f.name]
    # 两个进程同时写同一份：各写各的临时文件，后一个 replace 不会撞上「文件不在了」
    seen, real = [], pr.os.replace
    monkeypatch.setattr(pr.os, "replace", lambda a, b: seen.append(a.name) or real(a, b))
    for pid in (11, 22):
        monkeypatch.setattr(pr.os, "getpid", lambda pid=pid: pid)
        pr.write_atomic(f, "{}")
    assert len(set(seen)) == 2


def test_default_watchlist_follows_scanner_dir(monkeypatch, tmp_path):
    """手机接口从 SCANNER_DIR 找 scanner 仓库；PE 表认同一个变量，不用再单独配一遍路径。"""
    import importlib.util

    def load(name):
        spec = importlib.util.spec_from_file_location(name, pr.__file__)
        m = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(m)
        return m
    monkeypatch.setenv("SCANNER_DIR", str(tmp_path))
    assert load("pe_rank_a").DEFAULT_WATCHLIST == tmp_path / "watchlist.toml"
    monkeypatch.setenv("SCANNER_DIR", "")                   # compose 里留空 = 没设
    assert load("pe_rank_b").DEFAULT_WATCHLIST == pr.ROOT.parent / "watchlist-scanner" / "watchlist.toml"


# ---------------------------------------------------------------- gaap_onetime
# 夹具：AMZN / META / HD 的真实 companyfacts，只留 gaap_onetime 用到的 5 个 tag、
# 2022-06 起的 3 个月 / 12 个月期（2026-10-02 拉取）
_FIX = Path(__file__).parents[1] / "fixtures" / "onetime_companyfacts_min.json"


def _cf(t):
    return json.loads(_FIX.read_text(encoding="utf-8"))[t]


def test_onetime_amzn_stale_point_still_has_anthropic_gains():
    """† 停住的「末个有效点」（2025Q2–2026Q1 窗口）仍含 Q3'25 $10.2B、Q1'26 $15.7B
    Anthropic 重估：各自低于 pe_band 1.25 倍剔窗门槛，畸变守卫放行。表上 28.1x，还原约 35x。"""
    ot = pr.gaap_onetime(_cf("AMZN"), "2026-03-31")
    assert ot["ratio"] == pytest.approx(1.256, abs=0.005)
    assert ot["excess"] / 1e9 == pytest.approx(25.75, abs=0.05)
    # 被剔的 2026Q2 窗口本身更离谱（$53.4B 那季），同一判据也认得出
    assert pr.gaap_onetime(_cf("AMZN"), "2026-06-30")["ratio"] > 1.6


def test_onetime_meta_tax_charge_pushes_pe_up():
    """META Q3'25 OBBBA 一次性税费：净利 −86% 仍在剔窗门槛内（往下最多 −100%）。
    方向与 AMZN 相反——GAAP PE 被抬高，还原后更便宜。"""
    ot = pr.gaap_onetime(_cf("META"), "2026-06-30")
    assert ot["ratio"] == pytest.approx(0.875, abs=0.005)
    assert ot["etr"] == pytest.approx(0.222, abs=0.001)
    assert ot["etr_norm"] == pytest.approx(0.117, abs=0.001)
    g = dict(_row()["gaap"], pe=27.4, r10=43.1, r5=57.5, r3=43.6)
    note = pr.onetime_note(dict(ot, pe=23.9, asof="2026-10-01"), g)
    assert "有效税率 22%（常态 12%）" in note
    assert "营业外超常" not in note                 # 营业外只差 0.8%，不列
    assert "扣除后约 23.9x（2026-10-01 收盘）" in note
    assert note.endswith("原值 27.4x · P43/P58/P44")   # 表里是还原口径，原值进脚注


def test_onetime_clean_company_not_flagged():
    f = _cf("HD")
    end = max(pr._onetime_series(f)[1])
    assert pr.gaap_onetime(f, end) is None
    assert pr.gaap_onetime(f, end, impact=0)["ratio"] == pytest.approx(1, abs=0.01)


def test_onetime_does_not_mix_bases_after_a_spinoff():
    """HON 剥离两次：2025 年报的全年税前（5,476，剥离 Solstice 后）减 2026-10 又重述过的九个月
    （2,023），第四季成了 3,453，当季净利其实是 −115。凑不出同一口径的就不标。"""
    keys = ("start", "end", "val", "filed", "form", "fp")
    raw = json.loads((_FIX.parent / "basis_companyfacts_min.json").read_text(encoding="utf-8"))
    f = {tag: {"units": {u: [dict(zip(keys, r)) for r in rows] for u, rows in units.items()}}
         for tag, units in raw["HON"]["facts"].items()}
    ni, pt, tx, _ = pr._onetime_series(f)
    assert "2025-12-31" in ni and "2025-12-31" not in pt and "2025-12-31" not in tx
    assert pr.gaap_onetime(f, "2026-09-30") is None


def _syn(n=12, ni_over=None, drop=(), with_op=True):
    """合成 companyfacts：每季营业利润 10、营业外 +1、税率 15%（$B）；
    ni_over = {季序号: (税前, 税[, 营业利润])} 覆盖某季，drop = 去掉的季序号。"""
    tags = {t: [] for t in ("NetIncomeLoss", "IncomeTaxExpenseBenefit", "OperatingIncomeLoss",
                            pr.PRETAX_TAGS[0])}
    end0 = date(2023, 3, 31)
    for i in range(n):
        if i in drop:
            continue
        e = end0 + timedelta(days=91 * i)
        pre, tax, op = ((ni_over or {}).get(i, (11.0, 11.0 * 0.15)) + (10.0,))[:3]
        for tag, v in (("NetIncomeLoss", pre - tax), ("IncomeTaxExpenseBenefit", tax),
                       ("OperatingIncomeLoss", op), (pr.PRETAX_TAGS[0], pre)):
            tags[tag].append({"start": (e - timedelta(days=90)).isoformat(), "end": e.isoformat(),
                              "val": v * 1e9, "filed": (e + timedelta(days=30)).isoformat(),
                              "form": "10-Q", "fp": "Q"})
    if not with_op:
        del tags["OperatingIncomeLoss"]
    return {t: {"units": {"USD": rows}} for t, rows in tags.items()}, \
        (end0 + timedelta(days=91 * (n - 1))).isoformat()


def test_onetime_synthetic_guards():
    f, end = _syn()
    assert pr.gaap_onetime(f, end, impact=-1)["ratio"] == pytest.approx(1)   # -1 = 不过滤
    # 末季营业外 +21（常态 +1）：超常 20，税率不变 -> ratio = 税前 64 ÷ 干净税前 44
    f, end = _syn(ni_over={11: (31.0, 31.0 * 0.15)})
    ot = pr.gaap_onetime(f, end)
    assert ot["excess"] == pytest.approx(20e9) and ot["ratio"] == pytest.approx(64 / 44)
    # 取不齐就不标：没有营业利润（金融股）、历史不足 8 季、窗口中间缺季
    assert pr.gaap_onetime(_syn(with_op=False)[0], end) is None
    assert pr.gaap_onetime(*_syn(n=7)) is None
    assert pr.gaap_onetime(*_syn(ni_over={11: (31.0, 31.0 * 0.15)}, drop=(10,))) is None


def test_onetime_clean_loss_has_no_pe():
    """扣掉营业外收益后 TTM 转亏：ratio=None，仍要标（这正是最该提醒的情形）。"""
    over = {i: (1.0, 0.15) for i in range(8)}            # 前 8 季：营业 10、营业外 −9
    over.update({i: (-7.0, 0.0, 2.0) for i in (8, 9, 10)})  # 营业利润掉到 2，季季亏损
    over[11] = (60.0, 9.0, 2.0)                          # 末季一笔 +67 的营业外收益
    f, end = _syn(ni_over=over)
    ot = pr.gaap_onetime(f, end)
    assert ot["ratio"] is None
    assert "扣除后 TTM 亏损" in pr.onetime_note(dict(ot, pe=None), _row()["gaap"])


def test_onetime_marks_cells_and_csv():
    """标了的行整组换成还原口径：≈PE、还原分位、还原近 3 年带；原值不进格子。"""
    ot = {"ttm_end": "2026-03-31", "excess": 25.75e9, "base_q": 1.07e9, "pretax": 115.5e9,
          "etr": 0.209, "etr_norm": 0.188, "ratio": 1.256, "pe": 35.3,
          "clean": {"days": 1570, "r10": 2.4, "r5": 5.1, "r3": None,
                    "p3": None}}
    g = dict(_row()["gaap"], fresh=False, date="2026-07-30", onetime=ot)
    assert pr._band_cells(g) == ["≈35.3x⚠", "P2", "P5", "—", "—"]
    # 用最新窗口 × 当天收盘还原的是现在的数，不标 †；退回旧点还原的要标
    now = dict(g, onetime=dict(ot, asof=TODAY.isoformat()))
    assert pr._band_cells(now, TODAY)[0] == "≈35.3x⚠" and pr.stale_since(now, TODAY) is None
    back = dict(g, onetime=dict(ot, asof="2026-07-30"))
    assert pr._band_cells(back, TODAY)[0] == "≈35.3x⚠†2026-07-30"
    assert pr._band_cells(dict(g, onetime=dict(ot, pe=None, clean=None)))[0] == "亏损⚠"
    rec = pr.csv_rows([_row(gaap=g), _row()])
    assert rec[0]["gaap_onetime"] and rec[0]["gaap_clean_pe"] == 35.3
    assert rec[0]["gaap_clean_r5"] == 5.1 and rec[0]["gaap_r5"] == 2.0      # 原值仍留在 csv
    assert not rec[1]["gaap_onetime"] and rec[1]["gaap_clean_pe"] is None


def test_onetime_reading_dagger_row_uses_latest_window():
    """† 行：显示的是 7/30 旧点（截至 2026Q1、旧价格），还原要用最新公布的那扇窗口 ×
    当前收盘——AMZN 35.3x（旧点还原）vs 33.8x（最新窗口还原）。"""
    f = _cf("AMZN")
    g = {"fresh": False, "ttm_period": "2026-03-31", "pe": 28.13, "date": "2026-07-30"}
    b10 = {"latest_window": {"period_end": "2026-06-30", "ttm_eps": 12.454,
                             "known_from": "2026-07-31"}}
    ot = pr.onetime_reading(f, g, b10, 248.23, date(2026, 10, 1))
    assert ot["ttm_end"] == "2026-06-30" and ot["asof"] == "2026-10-01"
    assert ot["pe"] == pytest.approx(248.23 / 12.454 * 1.694, abs=0.05)
    # 没有当前窗口（数据断档）-> 退回旧点、旧价格
    ot = pr.onetime_reading(f, g, {"latest_window": None}, 235.5, date(2026, 7, 30))
    assert ot["ttm_end"] == "2026-03-31" and ot["asof"] == "2026-07-30"
    assert ot["pe"] == pytest.approx(28.13 * 1.256, abs=0.05)
    # 新鲜行直接用显示的点
    fresh = dict(g, fresh=True, ttm_period="2026-06-30", pe=19.93, date="2026-10-01")
    assert pr.onetime_reading(f, fresh, {}, 248.23, date(2026, 10, 1))["ttm_end"] == "2026-06-30"


def test_onetime_reading_falls_back_when_latest_window_clean():
    """最新窗口还原不出偏离（畸变在营业线以内）-> 退回旧点，旧点本身仍可能含一次性项。"""
    f, _ = _syn(ni_over={7: (31.0, 31.0 * 0.15)})       # q7 的一次性：q7~q10 四扇窗含它
    ends = sorted(pr._onetime_series(f)[1])
    g = {"fresh": False, "ttm_period": ends[10], "pe": 20.0, "date": ends[10]}
    b10 = {"latest_window": {"period_end": ends[11], "ttm_eps": 5.0, "known_from": ends[11]}}
    px = date.fromisoformat(ends[11]) + timedelta(days=60)
    ot = pr.onetime_reading(f, g, b10, 100.0, px)
    assert ot["ttm_end"] == ends[10] and ot["pe"] == pytest.approx(20.0 * 64 / 44)
    assert pr.stale_since(dict(g, onetime=ot), px) == ends[10]              # 旧点，表上标 †


def test_onetime_reading_skips_loss_rows():
    """COIN 型：最近四季亏损，两季之前那扇窗口含一次性项。以前拿它 × 今天的价格算出 48 倍、不带 †。"""
    f, _ = _syn(ni_over={7: (31.0, 31.0 * 0.15)})
    ends = sorted(pr._onetime_series(f)[1])
    g = {"fresh": False, "ttm_period": ends[9], "pe": None, "date": ends[9], "loss_end": ends[11]}
    b10 = {"latest_window": {"period_end": ends[11], "ttm_eps": -2.77, "known_from": ends[11]},
           "anom_windows": [{"period_end": ends[10], "quarter": ends[7], "ttm_eps": 5.0,
                             "known_from": ends[10]}]}
    assert pr.onetime_reading(f, g, b10, 100.0, date.fromisoformat(ends[11])) is None


def test_clean_band_ranks_against_restored_history():
    """历史逐窗乘各自的 ratio 后再排：只还原当前点、去比没还原的历史是两种口径相比
    （GOOG 那样会从 P47 假性跳到 P88+）。ratio 缺 / None 的窗口那几天不进分布。"""
    days = [(TODAY - timedelta(days=i)) for i in range(400, 0, -1)]
    series = [{"date": d.isoformat(), KEY: 20.0 + (i % 10), "ttm_period": "A" if i < 200 else "B"}
              for i, d in enumerate(days)]
    raw = pr.clean_band(series, {"A": 1.0, "B": 1.0}, KEY, 25.0)
    # B 窗口含一次性收益（PE 被压低）：还原 ×1.5 后同样的当前值 25x 落到更低的分位
    fixed = pr.clean_band(series, {"A": 1.0, "B": 1.5}, KEY, 25.0)
    assert fixed["r3"] < raw["r3"] and fixed["days"] == raw["days"] == 400
    assert fixed["p3"][50] > raw["p3"][50]
    gone = pr.clean_band(series, {"A": 1.0, "B": None}, KEY, 25.0)     # 还原后亏损的窗口
    assert gone["days"] == 200 and gone["r3"] is None                  # < MIN_DAYS 不给分位


def test_onetime_reading_attaches_clean_band():
    """b10 带 series 时，还原口径的分位一并算好（逐窗 ratio 走 _onetime_at，不偷看未来）。"""
    f, end = _syn(ni_over={11: (31.0, 31.0 * 0.15)})
    ends = sorted(pr._onetime_series(f)[1])
    series = [{"date": (TODAY - timedelta(days=300 - i)).isoformat(), KEY: 20.0,
               "ttm_period": ends[11] if i >= 150 else ends[10]} for i in range(300)]
    g = {"fresh": True, "ttm_period": end, "pe": 20.0, "date": TODAY.isoformat()}
    ot = pr.onetime_reading(f, g, {"series": series}, 100.0, TODAY)
    assert ot["pe"] == pytest.approx(20.0 * 64 / 44)
    assert ot["clean"]["days"] == 300 and ot["clean"]["r3"] is not None


# ---------------------------------------------------------------- 下财年修正 / ↓
# 表格形状照 2026-10-12 yfinance 实测：列名 upLast7days 小写 d、downLast7Days 大写 D

def _rev_df(up30, down30):
    import pandas as pd
    return pd.DataFrame({"upLast7days": [0, up30], "upLast30days": [0, up30],
                         "downLast30days": [0, down30], "downLast7Days": [0, down30],
                         "currency": ["USD", "USD"]}, index=pd.Index(["0y", "+1y"], name="period"))


def _trend_df(cur, ago30):
    import pandas as pd
    return pd.DataFrame({"current": [1.0, cur], "7daysAgo": [1.0, cur], "30daysAgo": [1.0, ago30],
                         "60daysAgo": [1.0, ago30], "90daysAgo": [1.0, ago30],
                         "currency": ["USD", "USD"]}, index=pd.Index(["0y", "+1y"], name="period"))


class _FakeTicker:
    def __init__(self, rev, trend):
        self.eps_revisions, self.eps_trend = rev, trend


def _rev(up30, down30, cur, ago30):
    return pr.parse_revisions(_rev_df(up30, down30), _trend_df(cur, ago30))


def test_revisions_parse_and_cell():
    # TSLA 2026-10-12 实测：↑1/↓4，一致预期 2.15858 -> 2.18245
    rv = pr.fetch_revisions("TSLA", _FakeTicker(_rev_df(1, 4), _trend_df(2.18245, 2.15858)))
    assert rv == {"up30": 1, "down30": 4, "eps": 2.18245, "eps_30d": 2.15858}
    assert pr.revision_cell(rv) == "↑1/↓4 · +1.1%"
    # 下修用真正的减号（与 onetime_note 的 −$1.0B 一致）
    assert pr.revision_cell(_rev(2, 15, 3.94, 4.00)) == "↑2/↓15 · −1.5%"
    # 亏损 / 穿零报绝对值：百分比方向会反（RKLB −0.089→−0.066 是减亏）
    assert pr.revision_cell(_rev(2, 6, -0.06557, -0.08929)) == "↑2/↓6 · −0.09→−0.07"
    assert pr.revision_cell(_rev(3, 0, 0.16, -0.05)) == "↑3/↓0 · −0.05→0.16"
    # 只缺一致预期：照给家数
    rv = pr.parse_revisions(_rev_df(3, 1), None)
    assert rv["eps"] is None and pr.revision_cell(rv) == "↑3/↓1"


def test_consensus_and_revisions_share_one_ticker(monkeypatch):
    """一致预期和修正读同一个 Ticker 实例：yfinance 的 earningsTrend 按实例缓存，各建各的
    就是每只票多一次 Yahoo 请求（PR #39 review）。新建 Ticker 直接炸，证明两边都没另起实例。"""
    import pandas as pd
    import yfinance as yf
    from valuation import ref_table

    def no_new_ticker(*a, **k):
        raise AssertionError("不该再建 yf.Ticker")
    monkeypatch.setattr(yf, "Ticker", no_new_ticker)
    tk = _FakeTicker(_rev_df(2, 15), _trend_df(3.94, 4.00))
    tk.earnings_estimate = pd.DataFrame(
        {"avg": [3.5, 3.94], "low": [3.2, 3.5], "high": [3.8, 4.4], "numberOfAnalysts": [20, 18]},
        index=["0y", "+1y"])
    tk.fast_info = {"lastPrice": 100.0}
    cons, trend, px = ref_table.fetch_consensus("X", tk)
    assert cons["fy2"]["avg"] == 3.94 and trend["+1y"]["30daysAgo"] == 4.00 and px == 100.0
    assert pr.revisions("X", tk) == {"up30": 2, "down30": 15, "eps": 3.94, "eps_30d": 4.00}


def test_revisions_empty_etf_and_failure_show_dash():
    import pandas as pd
    empty = pd.DataFrame()
    # 空表（ETF/指数，或个股取数失败被 yfinance 吞掉）= 取不到，不是「没有修正」
    with pytest.raises(pr.EmptyRevisions):
        pr.fetch_revisions("QQQ", _FakeTicker(empty, empty))
    # 有表但下财年家数是 NaN：同样当取不到
    nan = float("nan")
    with pytest.raises(pr.EmptyRevisions):
        pr.fetch_revisions("X", _FakeTicker(_rev_df(nan, nan), _trend_df(1.0, 1.0)))
    rv = pr.revisions("QQQ", _FakeTicker(empty, empty))
    assert rv == {"err": "Yahoo 返回空表（无覆盖或取数失败）"}

    def boom(t, tk):
        raise ConnectionError("HTTP 429\nToo Many Requests")
    assert pr.revisions("NVDA", fetch=boom) == {"err": "ConnectionError: HTTP 429"}
    # 取不到：格子「—」、进脚注、不打标记；一致预期也没取到（fwd={}）照样不抛
    r = _row(fwd={})
    pr.apply_revisions(r, {"err": "Yahoo 返回空表（无覆盖或取数失败）"})
    assert r["notes"] == ["下财年修正取不到：Yahoo 返回空表（无覆盖或取数失败）"]
    assert not r["fwd"].get("fy2_down")
    # ETF 不联网直接跳过（collect 在取任何数之前就返回），不进表格
    etf = pr.collect("QQQ", "index", "x@example.com")
    assert etf["skip"] == pr.ETF_SKIP and "rev" not in etf
    # 旧结果 / 取不到的行：这一列「—」，表格列数不乱
    text, _ = pr.render([_row(), r, etf], "2026-10-12")
    table = [ln for ln in text.splitlines() if ln.startswith("| ")]
    assert len(table) == 1 + 2 and all(ln.count("|") == len(pr.HEADER) + 1 for ln in table)
    i = pr.HEADER.index("下财年修正(30天)")
    assert [ln.split(" | ")[i] for ln in table[1:]] == ["—", "—"]
    rec = pr.csv_rows([r, etf])
    assert list(rec[0]) == list(rec[1]) and rec[0]["fy2_rev_up30"] is None


def test_revision_mark_triggers_on_fy2_cell():
    rv = _rev(2, 15, 3.94, 4.00)
    assert pr.revised_down(rv)
    r = _row()
    pr.apply_revisions(r, rv)
    assert r["fwd"]["fy2_down"] is True
    assert r["notes"] == [pr.revision_note(rv)]
    assert "分母在被下修，下财年 PE 偏低、便宜得不实" in r["notes"][0]
    assert "↑2/↓15 · −1.5%" in r["notes"][0]
    cells = pr._fwd_cells(r["fwd"])
    assert cells[1] == "14.4x↓" and "↓" not in cells[0] + cells[2]
    text, notes = pr.render([r], "2026-10-12")
    row = next(ln for ln in text.splitlines() if ln.startswith("| NVDA"))
    assert "14.4x↓" in row and "↑2/↓15 · −1.5%" in row
    assert any("NVDA: 下财年 30 天" in n for n in notes)
    rec = pr.csv_rows([r])[0]
    assert rec["fy2_down"] is True and rec["fy2_rev_down30"] == 15
    # 门槛边界：恰好 REV_MIN_DOWN 家、0 家上调、一致预期微降 -> 标
    assert pr.revised_down(_rev(0, pr.REV_MIN_DOWN, 3.999, 4.00))
    # 门槛看下调家数、不看净数（README 写明）：↑4/↓5 净下调只有 1 家，也标
    assert pr.revised_down(_rev(4, 5, 3.99, 4.00))


def test_revision_counts_vs_magnitude_disagree_no_mark():
    cases = [
        _rev(1, 4, 2.18245, 2.15858),      # TSLA 实测：家数朝下（且不够 5 家），一致预期 +1.1%
        _rev(2, 6, -0.06557, -0.08929),    # RKLB 实测：净下调 6 家，但亏损在收窄（减亏）
        _rev(0, 8, 4.02, 4.00),            # 家数一边倒向下，一致预期反而上调
        _rev(6, 6, 3.90, 4.00),            # 幅度朝下，但不是净下调
        _rev(0, pr.REV_MIN_DOWN - 1, 3.90, 4.00),   # 幅度朝下，但下调家数不到门槛
        _rev(1, 9, 4.00, 4.00),            # 一致预期没动：变动 = 0 不算 < 0
        pr.parse_revisions(_rev_df(1, 9), None),    # 缺一致预期：只有家数不标
    ]
    for rv in cases:
        assert not pr.revised_down(rv), rv
        r = _row()
        pr.apply_revisions(r, rv)
        assert not r["fwd"].get("fy2_down") and r["notes"] == []
        assert "↓" not in pr._fwd_cells(r["fwd"])[1]
    # 下财年亏损（PE 为空）：家数和幅度都朝下也不标——没有「便宜」可言
    rv = _rev(1, 7, -0.30, -0.20)
    assert pr.revised_down(rv)
    r = _row(fwd=pr.forward(70.0, {"fy2": {"avg": -0.3, "low": -0.6, "high": 0.1, "n": 9}}))
    pr.apply_revisions(r, rv)
    assert not r["fwd"].get("fy2_down") and pr._fwd_cells(r["fwd"])[1] == "—"


def test_revision_mark_and_one_time_flag_independent():
    """⚠ 标本财年格（一次性收益进了本财年预期）、↓ 标下财年格（分母在被下修）：同一行可同时出现，
    各自一条脚注，互不覆盖。"""
    r = _row()
    r["fwd"] = dict(r["fwd"], ntm_pe=19.4, ntm_w1=0.3, fy1_suspect={"j0": 0.48, "j1": 0.05})
    r["notes"].append(pr.one_time_note(r["fwd"]["fy1_suspect"]))
    pr.apply_revisions(r, _rev(3, 12, 15.20, 15.68))
    cells = pr._fwd_cells(r["fwd"])
    assert cells[0] == "19.4x⚠" and cells[1] == "14.4x↓"
    assert len(r["notes"]) == 2
    assert "一次性" in r["notes"][0] and "分母在被下修" in r["notes"][1]
    rec = pr.csv_rows([r])[0]
    assert rec["fy1_suspect"] is True and rec["fy2_down"] is True
    text, _ = pr.render([r], "2026-10-12")
    assert "19.4x⚠ | 14.4x↓" in text
    # 网页 JSON 带上原始读数（前端按同口径格式化）
    back = json.loads(json.dumps(pr.payload([r], [], "2026-10-12", "t", False, "w"),
                                 allow_nan=False))
    assert back["rows"][0]["rev"]["down30"] == 12 and back["rows"][0]["fwd"]["fy2_down"] is True


def _run_main(monkeypatch, tmp_path, *argv):
    """main() 走真实写文件路径，只把联网的 collect 换成 ETF 跳过行。"""
    monkeypatch.setattr(pr, "collect", lambda t, kind, email: {
        "ticker": t, "kind": kind, "skip": pr.ETF_SKIP})
    monkeypatch.setattr(pr, "contact_email", lambda: "test@example.com")
    monkeypatch.setattr(pr, "us_market_open", lambda: False)
    monkeypatch.setattr("sys.argv", ["pe_rank.py", "--out-dir", str(tmp_path), *argv])
    pr.main()


def test_out_stem_manual_suffix():
    assert pr.out_stem("2026-10-12", manual=False) == "pe_rank_2026-10-12"
    assert pr.out_stem("2026-10-12", manual=True) == "pe_rank_2026-10-12-manual"


def test_tickers_run_does_not_clobber_full_table(monkeypatch, tmp_path):
    # 2026-10-12 之前：--tickers 写同名 pe_rank_YYYY-MM-DD.*，盖掉当天整表，网页随之只剩那几只
    from app.services import pe_rank_service as ps
    wl = tmp_path / "watchlist.toml"
    wl.write_text('[tickers]\nQQQ = { kind = "etf" }\nGLD = { kind = "etf" }\n', encoding="utf-8")
    out = tmp_path / "out"
    _run_main(monkeypatch, out, "--watchlist", str(wl))
    full = ps.latest_file(out)
    assert full is not None and not full.stem.endswith("-manual")
    full_text = full.read_text(encoding="utf-8")

    _run_main(monkeypatch, out, "--watchlist", str(wl), "--tickers", "QQQ")
    manual = sorted(p.name for p in out.glob("pe_rank_*-manual.*"))
    assert [n.rsplit(".", 1)[1] for n in manual] == ["csv", "json", "md"]
    assert ps.latest_file(out) == full                      # 网页仍读整表
    assert full.read_text(encoding="utf-8") == full_text    # 整表没被覆盖
    assert '"GLD"' in full_text
    assert '"GLD"' not in (out / manual[1]).read_text(encoding="utf-8")


# ---- 一致预期折美元（外国发行人：Yahoo 一致预期与公告值同币种）----

CONS_EUR = {"fy1": {"avg": 41.41, "low": 37.12, "high": 43.77, "n": 24},
            "fy2": {"avg": 56.43, "low": 37.43, "high": 63.89, "n": 27}}
TREND_EUR = {"+1y": {"current": 56.43, "30daysAgo": 51.73}}


def _foreign_row(ccy, fx):
    return {"gaap": {"src": "yahoo", "xcheck": {"eps_ccy": ccy, "fx_now": fx}}}


def test_consensus_in_usd_converts_eur():
    cons, trend, why = pr.consensus_in_usd(_foreign_row("EUR", 0.9114), CONS_EUR, TREND_EUR)
    assert cons["fy2"]["avg"] == pytest.approx(56.43 / 0.9114)
    assert cons["fy2"]["high"] == pytest.approx(63.89 / 0.9114) and cons["fy2"]["n"] == 27
    assert trend["+1y"]["current"] / trend["+1y"]["30daysAgo"] == pytest.approx(56.43 / 51.73)
    assert "EUR" in why
    fw = pr.forward(1383.11, cons)
    # ASML 2026-11-18：美元收盘 ÷ 欧元 EPS 是 24.5x，折美元后约 22.3x
    assert fw["fy2_pe"] == pytest.approx(1383.11 / (56.43 / 0.9114))
    assert 22.0 < fw["fy2_pe"] < 22.6
    assert CONS_EUR["fy2"]["avg"] == 56.43          # 不改入参


def test_consensus_in_usd_passthrough_and_refusals():
    # 美股（没有兜底读数）/ 兜底判定为美元（TSM）：原样
    assert pr.consensus_in_usd({"gaap": {"pe": 20}}, CONS_EUR, None) == (CONS_EUR, None, None)
    assert pr.consensus_in_usd(_foreign_row("USD", None), CONS_EUR, None)[0] is CONS_EUR
    # 非美元但没有当日汇率 / 外国发行人兜底没出数：不出前瞻 PE，不拿混币种的数凑
    cons, _, why = pr.consensus_in_usd(_foreign_row("EUR", None), CONS_EUR, None)
    assert cons is None and "EUR" in why
    cons, _, why = pr.consensus_in_usd({"gaap": {"err": "x"}}, CONS_EUR, None, foreign=True)
    assert cons is None and "币种" in why
    # 近几季都没对上 20-F，币种不知道：以前按美元处理，ASML 的下财年 PE 从 22.3 变 24.5，还没有说明
    cons, _, why = pr.consensus_in_usd(_foreign_row(None, 0.9), CONS_EUR, None)
    assert cons is None and "币种判定不了" in why


# ---- 每股数的口径：和 Yahoo 对一下、折算过的说一句 ----

def _basis_row(pe=20.0, ps=5.0, tpe=20.0, yps=5.0, **gaap):
    return {"gaap": {"pe": pe, "fresh": True, **gaap}, "op": {"pe": 18.0, "fresh": True},
            "ps": {"pe": ps, "fresh": True}, "yh": {"tpe": tpe, "ps": yps}}


def test_mismatch_note_only_for_basis_sized_gaps():
    note = pr.mismatch_note
    assert note(_basis_row()) is None
    assert note(_basis_row(pe=36.8)) is None                # 一次性项：实测最多差 1.84 倍
    # ONC 没折换股比时：自算 746，Yahoo 57
    s = note(_basis_row(pe=746.0, tpe=57.4, ps=103.4, yps=8.0))
    assert "TTM PE 自算 746.0、Yahoo 57.4；P/S 自算 103.4、Yahoo 8.0" in s and "ADS" in s
    assert note(_basis_row(pe=4.0)) and note(_basis_row(ps=1.0, yps=5.0))      # 反过来差也算
    # 没有可比的：Yahoo 没给、亏损、读数停在旧的一天、本来就是 Yahoo 的数、取不到
    for r in (_basis_row(pe=100.0, tpe=None), _basis_row(pe=None), _basis_row(pe=100.0, fresh=False),
              _basis_row(pe=100.0, src="yahoo"), {**_basis_row(), "gaap": {"err": "x"}},
              {"gaap": {"err": "x"}, "ps": {"err": "x"}}):
        assert note(r) is None


def test_basis_notes_name_the_adjusted_groups():
    spin = {"date": "2026-06-29", "ratio": 1.2805}
    row = _basis_row()
    assert pr.basis_notes(row, 1, {}) == []
    (s,) = pr.basis_notes(row, 1, {"gaap": spin, "op": None, "ps": spin})
    assert s.startswith("2026-06-29 分拆过业务：TTM PE、P/S 里") and "÷1.28" in s
    row["gaap"]["fresh"] = False                            # 已经标了 †，不再说折算的事
    (s,) = pr.basis_notes(row, 1, {"gaap": spin, "ps": spin})
    assert "TTM PE" not in s and "P/S" in s
    assert pr.basis_notes(row, 13, {}) == ["1 ADS = 13 股普通股，每股盈利和营收已折成每 ADS"]
    foreign = {"gaap": {"pe": 20.0, "src": "yahoo"}, "op": {"err": "x"}, "ps": {"err": "x"}}
    assert pr.basis_notes(foreign, 13, {}) == []            # 用的是 Yahoo 每 ADR 的数，我们没折过


# ---- 一致预期有一年是空的 ----

def _estimates(monkeypatch, **cols):
    import types

    import pandas as pd
    nan = float("nan")
    base = {"avg": [nan, 13.0], "low": [nan, 12.0], "high": [nan, 14.0], "numberOfAnalysts": [nan, nan]}
    tk = types.SimpleNamespace(earnings_estimate=pd.DataFrame({**base, **cols}, index=["0y", "+1y"]),
                               eps_trend=None, fast_info={"lastPrice": 300.0})
    monkeypatch.setitem(__import__("sys").modules, "yfinance", types.SimpleNamespace(Ticker=lambda t: tk))
    from valuation.ref_table import fetch_consensus
    return fetch_consensus("X", tk)


def test_consensus_with_an_empty_year_keeps_the_other(monkeypatch):
    cons, trend, px = _estimates(monkeypatch)
    assert cons == {"fy2": {"avg": 13.0, "low": 12.0, "high": 14.0, "n": 0}} and px == 300.0
    fw = pr.forward(px, cons, date(2026, 12, 31), date(2026, 12, 1))
    assert fw["fy2_pe"] == pytest.approx(300 / 13) and "ntm_pe" not in fw and "growth" not in fw
    assert pr._fwd_cells(fw)[0] == "—" and pr._fwd_cells(fw)[3] == "—"
    nan = float("nan")
    with pytest.raises(SystemExit, match="都没有分析师覆盖"):
        _estimates(monkeypatch, avg=[nan, nan])


# ---- 未来 12 个月 PE / EPS 增速 / 高成长提示 / 营业线合并 / P/S ----

def test_forward_ntm_blend_and_growth():
    from datetime import date
    cons = {"fy1": {"avg": 10.0, "low": 9, "high": 11, "n": 30},
            "fy2": {"avg": 13.0, "low": 11, "high": 15, "n": 30}}
    # 本财年还剩 3 个月左右：NTM ≈ 0.25 × 10 + 0.75 × 13
    fw = pr.forward(120.0, cons, date(2027, 3, 1), date(2026, 12, 1))
    assert abs(fw["ntm_w1"] - 90 / 365.25) < 1e-9
    assert abs(fw["ntm_eps"] - (fw["ntm_w1"] * 10 + (1 - fw["ntm_w1"]) * 13)) < 1e-9
    assert abs(fw["ntm_pe"] - 120 / fw["ntm_eps"]) < 1e-9
    assert abs(fw["growth"] - 0.3) < 1e-12
    # 本财年已过（Yahoo 还没滚动）：w 夹到 0，NTM = 下财年
    fw = pr.forward(120.0, cons, date(2026, 11, 30), date(2026, 12, 4))
    assert fw["ntm_w1"] == 0 and fw["ntm_pe"] == fw["fy2_pe"]
    # 没有财年截止日：不出 NTM，增速照算；穿零不算增速
    fw = pr.forward(120.0, cons)
    assert "ntm_pe" not in fw and "growth" in fw
    fw = pr.forward(120.0, {"fy1": {"avg": -1.0, "low": -2, "high": 0, "n": 5},
                            "fy2": {"avg": 2.0, "low": 1, "high": 3, "n": 5}},
                    date(2027, 6, 30), date(2026, 12, 4))
    assert "growth" not in fw
    assert fw["ntm_eps"] > 0 and abs(fw["ntm_pe"] - 120 / fw["ntm_eps"]) < 1e-9   # 混合后转正照样出
    assert pr._fwd_cells({"ntm_pe": 20.0, "fy2_pe": 15.0, "growth": -0.12})[3] == "−12%"


def test_fy1_end_of():
    from datetime import date
    assert pr.fy1_end_of("2026-01-25") == date(2027, 1, 25)
    assert pr.fy1_end_of("2024-02-29") == date(2025, 2, 28)
    assert pr.fy1_end_of(None) is None


def test_growth_flag_uses_clean_rank_and_thresholds():
    row = {"gaap": {"r10": 3.0, "fresh": True}, "fwd": {"growth": 0.72}}
    hg = pr.growth_flag(row)
    assert hg == {"growth": 0.72, "rank": 3.0} and "72%" in pr.growth_note(hg)
    assert pr.growth_flag({"gaap": {"r10": 30.0, "fresh": True}, "fwd": {"growth": 0.72}}) is None
    assert pr.growth_flag({"gaap": {"r10": 3.0, "fresh": True}, "fwd": {"growth": 0.2}}) is None
    # † 旧读数：分位是旧的，不配今天的增速
    assert pr.growth_flag({"gaap": {"r10": 3.0, "fresh": False}, "fwd": {"growth": 0.72}}) is None
    # 一次性项还原口径优先（按当天收盘重算才算数）；10y 缺退 5y
    ot = {"asof": "2026-12-04", "clean": {"r10": None, "r5": 40.0}}
    row = {"px_date": "2026-12-04", "gaap": {"r10": 1.0, "fresh": False, "onetime": ot},
           "fwd": {"growth": 0.9}}
    assert pr.growth_flag(row) is None
    ot["clean"]["r5"] = 4.0
    assert pr.growth_flag(row) == {"growth": 0.9, "rank": 4.0}
    row["px_date"] = "2026-12-05"
    assert pr.growth_flag(row) is None
    # collect() 里 px_date 是 date 对象（12/05 线上 NVDA 因此漏标 ⇡）
    from datetime import date
    row["px_date"] = date(2026, 12, 4)
    assert pr.growth_flag(row) == {"growth": 0.9, "rank": 4.0}
    assert pr.growth_flag({"gaap": {"err": "x"}, "fwd": {"growth": 0.9}}) is None


def test_op_column_merged_with_divergence_mark():
    r = _row()
    r["gaap"] = dict(r["gaap"], r10=61.0)
    r["op"] = dict(r["op"], pe=34.07, r10=88.0)       # KO 12/04：营业线 P88 vs GAAP P61
    assert pr.op_divergence(r) == 27.0 and pr._op_cell(r) == "34.1x≠P88"
    r["op"]["r10"] = 70.0
    assert pr.op_divergence(r) is None and pr._op_cell(r) == "34.1x"
    assert pr._op_cell({"op": {"err": "n/a"}}) == "n/a"


def test_ps_cell_and_table_shape():
    assert pr._ps_cell({"pe": 12.34, "r10": 40.2}) == "12.3x·P40"
    assert pr._ps_cell({"pe": 12.34, "r10": None, "r5": 30.0}) == "12.3x"     # 不拿 5 年冒充 10 年
    assert pr._ps_cell({"err": "x"}) == "—" and pr._ps_cell(None) == "—"
    r = _row()
    r["ps"] = {"pe": 5.0, "r10": 20.0}
    text, _ = pr.render([r], "2026-12-04")
    line = [ln for ln in text.splitlines() if ln.startswith(f"| {r['ticker']} ")][0]
    assert line.count("|") == len(pr.HEADER) + 1 and "5.0x·P20" in line
    assert pr.HEADER.index("P/S") == pr.HEADER.index("Yahoo tPE") - 1


def test_hg_mark_on_ttm_cell():
    r = _row()
    r["fwd"] = dict(r["fwd"], hg_low={"growth": 0.72, "rank": 0.3})
    text, _ = pr.render([r], "2026-12-04")
    line = [ln for ln in text.splitlines() if ln.startswith(f"| {r['ticker']} ")][0]
    assert line.split(" | ")[2].endswith("⇡")


# ---- EPS 下修压力测试（bear_reading / op_max_drawdown）----
def _ann(*vals):
    return {f"{2010 + i}-12-31": {"val": v} for i, v in enumerate(vals)}


def test_op_max_drawdown_peak_to_trough():
    d = pr.op_max_drawdown(_ann(100, 120, 90, 60, 150, 140))
    assert d == {"dd": 60 / 120 - 1, "peak": "2011-12-31", "trough": "2013-12-31"}
    # 跌穿零 = 转亏，dd < −1
    assert pr.op_max_drawdown(_ann(100, -12))["dd"] == pytest.approx(-1.12)
    # 正好跌到零 = −100%，不是转亏（#79 评审）
    zero = {"bear": None, "op_dd": pr.op_max_drawdown(_ann(100, 0))}
    assert zero["op_dd"]["dd"] == -1 and pr._bear_cells(zero)[2] == "−100%(2010→2011)"
    # 一路上涨、负的起点之后才有正峰值：没有回撤
    assert pr.op_max_drawdown(_ann(-5, 10, 20, 30)) is None
    assert pr.op_max_drawdown({}) is None


def _bear_row(**gaap):
    m = {"pe": 20.0, "eps": 5.0, "date": TODAY.isoformat(), "fresh": True,
         "p3": {10: 15.0, 25: 18.0, 50: 22.0, 75: 26.0, 90: 30.0}}
    m.update(gaap)
    return {"ticker": "X", "close": 100.0, "px_date": TODAY, "gaap": m}


def test_bear_reading_implied_cut_and_prices():
    b = pr.bear_reading(_bear_row())
    assert b["implied_cut"] == pytest.approx(1 - 100 / (5 * 18))      # 现价高于 EPS×P25：负 = 无
    assert b["px"] == {"0.3": pytest.approx(5 * 0.7 * 15), "0.5": pytest.approx(5 * 0.5 * 15)}
    cheap = pr.bear_reading(dict(_bear_row(), close=45.0))
    assert cheap["implied_cut"] == pytest.approx(0.5)                 # 45 = 5 × 0.5 × 18
    # 读回来的 JSON：分位键是字符串
    js = pr.bear_reading(_bear_row(p3={"10": 15.0, "25": 18.0}))
    assert js["px"]["0.5"] == pytest.approx(37.5)
    # 没有 eps 字段的旧结果 / 外国发行人：退回 收盘 ÷ PE
    assert pr.bear_reading(_bear_row(eps=None))["eps"] == pytest.approx(5.0)


def test_bear_reading_refuses_unusable_rows():
    assert pr.bear_reading(_bear_row(fresh=False)) is None            # † 行：旧窗口配今天的价
    assert pr.bear_reading(_bear_row(p3=None)) is None
    assert pr.bear_reading(_bear_row(p3={10: 15.0, 50: 22.0})) is None  # 缺 P25
    assert pr.bear_reading({"ticker": "X", "close": 1.0, "gaap": {"err": "x"}}) is None


def test_bear_reading_uses_restored_eps_and_clean_band():
    clean = {"p3": {10: 30.0, 25: 36.0}}
    # 还原的是今天：EPS = 收盘 ÷ 还原后的 PE，带子换 clean
    r = _bear_row(onetime={"pe": 25.0, "asof": TODAY.isoformat(), "ratio": 1.25, "clean": clean})
    b = pr.bear_reading(r)
    assert b["eps"] == pytest.approx(4.0) and b["p_mid"] == 36.0 and b["p_lo"] == 30.0
    # 当前窗口（fresh），带子末点不是收盘那天：同一扇窗口的 EPS 按同一比例还原
    old = {"pe": 25.0, "asof": "2026-01-02", "ratio": 1.25, "clean": clean}
    assert pr.bear_reading(_bear_row(onetime=old))["eps"] == pytest.approx(5.0 / 1.25)
    # † 行退回旧窗口还原：旧窗口 EPS 配今天的价格，不给（#79 评审）
    assert pr.bear_reading(_bear_row(fresh=False, onetime=old)) is None
    # 还原后亏损：不给
    r = _bear_row(onetime={"pe": None, "asof": TODAY.isoformat(), "ratio": None, "clean": {}})
    assert pr.bear_reading(r) is None


def test_bear_columns_in_table_and_csv():
    r = _row()
    r["bear"] = pr.bear_reading(dict(_bear_row(), close=45.0))
    r["op_dd"] = {"dd": -1.12, "peak": "2008-01-27", "trough": "2010-01-31"}
    text, _ = pr.render([r, _row(ticker="KO")], "2026-12-04")
    lines = [ln for ln in text.splitlines() if ln.startswith("| ")]
    assert all(ln.count("|") == len(pr.HEADER) + 1 for ln in lines)
    nv = [ln for ln in lines if ln.startswith("| NVDA ")][0]
    assert nv.endswith("| −50% | 52/38 | −112% 转亏(2008→2010) |")
    ko = [ln for ln in lines if ln.startswith("| KO ")][0]
    assert ko.endswith("| — | — | — |")                            # 旧结果没有这两项
    assert pr._bear_cells({"bear": pr.bear_reading(_bear_row()),
                           "op_dd": {"dd": -0.281, "peak": "2012-12-31",
                                     "trough": "2017-12-31"}}) == ["无", "52/38", "−28%(2012→2017)"]
    recs = pr.csv_rows([r, {"ticker": "QQQ", "skip": "index"}])
    assert list(recs[0]) == list(recs[1])
    assert recs[0]["bear_implied_cut"] == pytest.approx(0.5)
    assert recs[0]["bear_px_30"] == pytest.approx(52.5) and recs[0]["bear_px_50"] == pytest.approx(37.5)
    assert recs[0]["op_max_dd"] == -1.12 and recs[0]["op_dd_trough"] == "2010-01-31"
    # 整份 payload 仍是严格 JSON
    json.loads(json.dumps(pr._jsonable(r), allow_nan=False))


def _fy(vals, unit, tag="ProfitLossFromOperatingActivities"):
    ents = [{"start": f"{y}-01-01", "end": f"{y}-12-31", "fp": "FY", "form": "20-F",
             "filed": f"{y + 1}-02-15", "val": v} for y, v in vals]
    return {tag: {"units": {unit: ents}}}


def test_op_dd_foreign_issuer_any_currency():
    """20-F 外国发行人：营业利润是欧元 / 新台币、IFRS 标签——pe_band.op_income_rows 只认美元
    取不到，回撤是比值、与币种无关，退到按单一币种直接取（ASML 2007→2009 实测 −120%）。"""
    eur = _fy([(2007, 814.7), (2008, 600.0), (2009, -163.1), (2010, 1300.0)], "EUR")
    d = pr.op_max_drawdown(pr.op_annual_for_dd({"facts": eur, "facts_alt": {}}))
    assert d["dd"] == pytest.approx(-163.1 / 814.7 - 1) and d["trough"] == "2009-12-31"
    # 另一套 taxonomy 里才有（facts 是空桩）也能取到
    d2 = pr.op_annual_for_dd({"facts": {}, "facts_alt": _fy([(2022, 11.2), (2023, 9.2)], "TWD",
                                                            tag="OperatingIncomeLoss")})
    assert len(d2) == 2
    # 两个币种并存（换过申报币种）：取年度行多的那个，不混在一条序列里
    mixed = _fy([(2007, 1.0), (2008, 2.0), (2009, 3.0)], "EUR")
    mixed["ProfitLossFromOperatingActivities"]["units"]["USD"] = (
        _fy([(2010, 900.0)], "USD")["ProfitLossFromOperatingActivities"]["units"]["USD"])
    assert set(pr.op_annual_for_dd({"facts": mixed})) == {f"{y}-12-31" for y in (2007, 2008, 2009)}
    assert pr.op_annual_for_dd({"facts": {}}) == {}


def test_bear_cell_shows_magnitude_with_loss_mark():
    deep = {"bear": None, "op_dd": {"dd": -1.2, "peak": "2007-12-31", "trough": "2009-12-31"}}
    assert pr._bear_cells(deep)[2] == "−120% 转亏(2007→2009)"


def test_op_dd_merges_taxonomies_and_breaks_ties_stably():
    """#80 评审：换过准则的发行人历史分在 facts / facts_alt 两边，同币种要合并；
    行数并列时选择要稳定（美元优先、再按币种代码），不随 set 遍历顺序变。"""
    early = _fy([(2007, 800.0), (2008, 100.0)], "JPY", tag="OperatingIncomeLoss")
    late = _fy([(2009, -50.0), (2010, 900.0)], "JPY")
    rows = pr.op_annual_for_dd({"facts": late, "facts_alt": early})
    assert len(rows) == 4
    assert pr.op_max_drawdown(rows)["dd"] == pytest.approx(-50 / 800 - 1)
    tie = _fy([(2007, 1.0), (2008, 2.0)], "EUR")
    tie["ProfitLossFromOperatingActivities"]["units"]["CHF"] = (
        _fy([(2007, 5.0), (2008, 1.0)], "CHF")["ProfitLossFromOperatingActivities"]["units"]["CHF"])
    picks = {pr.op_annual_for_dd({"facts": tie})["2008-12-31"]["val"] for _ in range(5)}
    assert picks == {2.0}                      # EUR > CHF（按币种代码），每次都一样


def test_blank_redundant_windows_by_sample_start():
    """长窗口里没有短窗口之外的数据（样本起点晚于短窗口起点）-> 长窗口置空；只看起点。"""
    def at(years):
        return (TODAY - timedelta(days=round(365.25 * years))).isoformat()
    full = {"r10": 10.0, "r5": 20.0, "r3": 30.0}
    # SOFI 型：盈利才一年多 -> 10y、5y 都空，3y 留着
    m = pr.pb.blank_redundant_windows(dict(full), at(1.5))
    assert (m["r10"], m["r5"], m["r3"]) == (None, None, 30.0) and m["short"] == [10, 5]
    # TSLA 型：起点在 3–5 年之间 -> 只空 10y
    m = pr.pb.blank_redundant_windows(dict(full), at(4))
    assert (m["r10"], m["r5"]) == (None, 20.0) and m["short"] == [10]
    # GOOG/AMZN 型：起点在 5 年前（中间被剔的段不管）-> 全留
    m = pr.pb.blank_redundant_windows(dict(full), at(7.8))
    assert m["r10"] == 10.0 and m["short"] == [] and m["first"] == at(7.8)
    # 起点未知（旧结果）-> 不动
    assert pr.pb.blank_redundant_windows(dict(full), None)["r10"] == 10.0


def test_summarize_blanks_long_window_from_span_start():
    vals = [float(v) for v in range(300)]
    b10 = dict(_band(vals), span={"start": (TODAY - timedelta(days=500)).isoformat()})
    m = pr.summarize(b10, _band(vals, with_series=True), TODAY, KEY)
    assert m["r10"] is None and m["r5"] is None and m["short"] == [10, 5]


def test_clean_band_blanks_by_first_point():
    series = [{"date": (TODAY - timedelta(days=299 - i)).isoformat(), KEY: float(i + 1),
               "ttm_period": "q"} for i in range(300)]
    c = pr.clean_band(series, {"q": 1.0}, KEY, 5.0)
    assert c["r10"] is None and c["r5"] is None and c["r3"] is not None and c["short"] == [10, 5]


def test_fy1_onetime_adjusts_when_consensus_includes_gain():
    """AMZN 2026 型：预期含重估收益 -> 扣掉；GOOG 2026 型：预期是调整后口径 -> 不扣。"""
    fy1_end = date(2026, 12, 31)
    amzn = {"onetime": {"pe": 32.09, "ratio": 1.5416, "ttm_end": "2026-09-30"}}
    a = pr.fy1_onetime(amzn, 257.55, {"fy1_eps": 12.80, "fy2_eps": 10.69}, fy1_end)
    clean = 257.55 / 32.09
    assert a["ps"] == pytest.approx(clean * 0.5416)
    assert a["fy1_adj"] == pytest.approx(12.80 - clean * 0.5416)
    assert 0.2 < a["growth_adj"] < 0.35
    goog = {"onetime": {"pe": 24.45, "ratio": 1.684, "ttm_end": "2026-09-30"}}
    assert pr.fy1_onetime(goog, 278.59, {"fy1_eps": 12.87, "fy2_eps": 15.41}, fy1_end) is None
    # TTM 窗口末不在本财年里（预期已滚到下一个财年）-> 不扣
    assert pr.fy1_onetime(amzn, 257.55, {"fy1_eps": 12.80, "fy2_eps": 10.69},
                          date(2027, 12, 31)) is None
    # COHR 型：6 月财年，TTM 至 9 月只有一季在本财年；且高增长下预期离两者都远 -> 不扣
    cohr = {"onetime": {"pe": 58.77, "ratio": 1.186, "ttm_end": "2026-09-30"}}
    assert pr.fy1_onetime(cohr, 240.76, {"fy1_eps": 10.37, "fy2_eps": 15.75},
                          date(2027, 6, 30)) is None
    assert pr.fy1_onetime(cohr, 240.76, {"fy1_eps": 10.37, "fy2_eps": 15.75},
                          date(2026, 12, 31)) is None
    # 没有一次性项 / 缺预期
    assert pr.fy1_onetime({}, 257.55, {"fy1_eps": 12.80, "fy2_eps": 10.69}, fy1_end) is None
    assert pr.fy1_onetime(amzn, 257.55, {"fy1_eps": 12.80}, fy1_end) is None


def test_growth_cell_and_flag_use_adjusted_growth():
    fw = {"growth": -0.16, "fy1_onetime": {"ps": 4.35, "fy1_adj": 8.45, "growth_adj": 0.265}}
    assert pr._fwd_cells(fw)[3] == "≈+26%⚠"
    assert pr._fwd_cells({"growth": -0.16})[3] == "−16%"
