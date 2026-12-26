# -*- coding: utf-8 -*-
"""每股数的口径：拆股、分拆、ADS 换股比、P/TBV 用哪个股数、哪个权益。

合成数据的真值都是算得出来的常数（PE 一直是 25），历史上任何一天偏了都看得见。不联网。
"""
from datetime import date, timedelta

import pytest

from tests.valuation.test_pe_band_guards import _hist, _inputs, _qstart, _quarter_ends
from valuation import pe_band as pb

Q = _quarter_ends(28)
DAY = Q[-6] + timedelta(days=45)        # 倒数第五季的正中间


def _rows(vals, new=None, day=DAY, total=False):
    """每一期申报两次：期末后 40 天，和下一年的财报里再报一次比较数。12 月季另有全年的一行
    （total=True 是四季合计，否则取平均）。
    new(i, v) = day 之后申报的那次印的数（拆股后按新股数重述），不给就和第一次一样。"""
    out = []
    for i, (e, v) in enumerate(zip(Q, vals)):
        spans = [(_qstart(e), v, "10-Q", "Q")]
        if e.month == 12 and i >= 3:
            y = sum(vals[i - 3:i + 1])
            spans.append((date(e.year, 1, 1), y if total else y / 4, "10-K", "FY"))
        for start, x, form, fp in spans:
            for filed in (e + timedelta(days=40), e + timedelta(days=405)):
                if filed <= date.today():
                    out.append({"start": start.isoformat(), "end": e.isoformat(), "form": form, "fp": fp,
                                "val": new(i, x) if new and filed >= day else x, "filed": filed.isoformat()})
    return out


def _case(ni, shares, new_shares=None, splits=None, closes=None):
    facts = {"NetIncomeLoss": {"units": {"USD": _rows(ni, total=True)}},
             "WeightedAverageNumberOfDilutedSharesOutstanding":
                 {"units": {"shares": _rows(shares, new_shares)}}}
    inp = _inputs(facts, _hist())
    inp["hist"]._rows = [(d, closes(d)) for d, _ in inp["hist"]._rows]
    return {**inp, "splits": splits or {}}


def _pe(inp, ticker="X"):
    b = pb.compute_band(ticker, "x@example.com", years=5, basis="trailing", inputs=inp, include_series=True)
    return b, [s["pe_trailing"] for s in b["series"]]


def _spun(before, after):
    """每季净利：分拆日之前 before，之后 after，分拆当季按天数混合。"""
    w = (DAY - Q[-6]).days / 91
    return [before if e < DAY else w * before + (1 - w) * after if e == Q[-5] else after for e in Q]


# --------------------------------------------------------------------------
# 分拆
# --------------------------------------------------------------------------

@pytest.mark.parametrize("ratio", [1.28, 1.25])         # 1.25 看着像 5:4 拆股，股数一股没变就不是
def test_spin_off_keeps_the_whole_history_on_one_basis(ratio):
    """分出去的业务占盈利的 1 − 1/ratio，股数一直是 100：旧股价被 Yahoo 除过 ratio，PE 处处是 25。"""
    ni = _spun(100.0, 100.0 / ratio)
    b, pes = _pe(_case(ni, [100.0] * 28, splits={DAY: ratio}, closes=lambda d: 100.0 / ratio))
    assert min(pes) == pytest.approx(25, rel=0.01) and max(pes) == pytest.approx(25, rel=0.01)
    assert len(pes) > 1200                              # 中间没有因为口径混着而缺一段
    assert any("疑似分拆" in n and DAY.isoformat() in n for n in b["split_notes"])


def test_plain_split_is_unchanged():
    # DAY 之后申报的，不管哪一期，印的都是新股数
    b, pes = _pe(_case([100.0] * 28, [100.0] * 28, lambda i, v: v * 4, {DAY: 4.0}, lambda d: 25.0))
    assert min(pes) == max(pes) == pytest.approx(25) and not any("分拆" in n for n in b["split_notes"])


def test_spin_off_and_reverse_split_on_the_same_day():
    """DD 2019-06-03 是 0.4725：三合一，同时分拆 1.4175。"""
    spin = 1.4175
    ni = _spun(100.0, 100.0 / spin)
    b, pes = _pe(_case(ni, [300.0] * 28, lambda i, v: v / 3, {DAY: spin / 3}, lambda d: 100.0 / spin))
    assert min(pes) == pytest.approx(25, rel=0.01) and max(pes) == pytest.approx(25, rel=0.01)
    assert any("股数只变成 0.333333 倍" in n for n in b["split_notes"])


def test_latest_window_says_when_it_spans_a_spin_off():
    ni = _spun(100.0, 78.125)
    recent = {**_case(ni, [100.0] * 28, splits={DAY: 1.28}, closes=lambda d: 78.125)}
    assert _pe(recent)[0]["spin_in_ttm"] is None        # 最近四季都在分拆之后
    late = Q[-2] + timedelta(days=45)
    b, _ = _pe({**recent, "splits": {late: 1.28}})
    assert b["spin_in_ttm"] == {"date": late.isoformat(), "ratio": pytest.approx(1.28)}
    assert _pe({**recent, "splits": {}})[0]["spin_in_ttm"] is None


def _history(*pairs):
    """[(申报日, 股数)]：同一期在不同日子报的股数。"""
    return {"WeightedAverageNumberOfDilutedSharesOutstanding": {"units": {"shares": [
        {"start": "2024-01-01", "end": "2024-03-31", "form": "10-Q", "filed": f, "val": v} for f, v in pairs]}}}


D = date(2025, 1, 15)


@pytest.mark.parametrize("ratio, after, ads, split, spin", [
    (4.0, 400.0, 1, 4.0, None),                 # 股数跟着变了：拆股
    (4.0, None, 1, 4.0, None),                  # 没有前后两次可比，比例是整的：拆股
    (1.061, 100.0, 1, None, 1.061),             # 股数没变：分拆
    (1.061, None, 1, None, 1.061),              # 没有可比的，比例不是简单分数：分拆
    (0.1, 10.0, 1, 0.1, None),                  # 合股
    (0.9535, 50.0, 1, 0.5, 1.907),              # 合股 + 分拆
    (5.0, 100.0, 1, None, None),                # 整倍数、股数没变：ADS 换股比改了
    (1.25, 100.0, 13, None, None),              # 已知是 ADS：简单分数也是换股比
    (1.25, 100.0, 1, None, 1.25)])
def test_split_parts_reads_the_share_count(ratio, after, ads, split, spin):
    pairs = [("2024-05-01", 100.0)] + ([("2025-05-01", after)] if after else [])
    true, spins, notes = pb.split_parts(_history(*pairs), {D: ratio}, ads)
    assert true == ({D: pytest.approx(split)} if split else {})
    assert spins == ([("2025-01-15", pytest.approx(spin))] if spin else [])
    assert bool(notes) == (split != ratio)


def test_split_parts_does_not_compare_across_another_split():
    """两次事件之间只有各自前后的申报算证据；拆股日前 4 天内的申报可能已经重述，不用。"""
    d2 = date(2025, 7, 1)
    pairs = [("2024-05-01", 100.0), ("2025-01-13", 400.0), ("2025-05-01", 400.0), ("2025-08-01", 400.0)]
    true, spins, _ = pb.split_parts(_history(*pairs), {D: 4.0, d2: 1.09})
    assert true == {D: 4.0} and spins == [("2025-07-01", pytest.approx(1.09))]
    # 早于第一期财报的分拆谁也影响不到，不用提
    assert pb.split_parts(_history(*pairs), {date(1965, 2, 4): 1.02}) == ({}, [], [])


def test_spin_factor_prorates_the_quarter_and_skips_restated_rows():
    row = {"filed": "2025-03-01"}
    f = lambda end, **k: pb.spin_factor(end, k.pop("row", row), [("2025-06-30", 2.0)], **k)     # noqa: E731
    assert f("2025-03-31") == 2.0 and f("2025-09-30") == pytest.approx(1.0)
    assert f("2025-06-30") == 2.0                       # 季末当天分拆：整季都含
    assert f("2025-08-15") == pytest.approx(1 + 45 / 91)
    assert f("2025-12-31", span=365) == pytest.approx(1 + 181 / 365)
    assert f("2025-06-29", span=0) == 2.0 and f("2025-06-30", span=0) == 1.0    # 时点数
    # 分拆后按剥离重述过的那几行已经不含分出去的业务
    br = [{"filed": "2025-08-01"}]
    assert f("2025-03-31", breaks=br, row={"filed": "2025-08-01"}) == 1.0
    assert f("2025-03-31", breaks=br, row={"filed": "2025-05-01"}) == 2.0
    assert f("2025-03-31", breaks=[{"filed": "2024-01-01"}], row={"filed": "2025-08-01"}) == 2.0


# --------------------------------------------------------------------------
# ADS
# --------------------------------------------------------------------------

def test_ads_price_is_divided_by_per_ads_earnings():
    base = _case([100.0] * 28, [1300.0] * 28, closes=lambda d: 100.0)
    b, pes = _pe(base, "ONC")                           # 每 ADS 每季 1 元
    assert min(pes) == max(pes) == pytest.approx(25)
    assert any("1 ADS = 13 股" in n for n in b["split_notes"])
    assert _pe(base, "OTHER")[1][-1] == pytest.approx(325)
    day = lambda n: (date.today() - timedelta(days=n)).isoformat()             # noqa: E731
    dei = lambda *rows: {"EntityListingDepositoryReceiptRatio": {"units": {"pure": [       # noqa: E731
        {"end": day(n), "val": v, "filed": day(n)} for n, v in rows]}}}
    assert _pe({**base, "dei": dei((500, 5), (100, 13))}, "OTHER")[1][-1] == pytest.approx(25)     # 封面上有就用最新那次的
    # 三年前的封面标过、后来不标了：可能已经改成直接挂普通股，不折
    assert _pe({**base, "dei": dei((1100, 13))}, "OTHER")[1][-1] == pytest.approx(325)
    assert base["facts"]["WeightedAverageNumberOfDilutedSharesOutstanding"]["units"]["shares"][0]["val"] == 1300.0


def test_ads_ratio_defaults_to_one():
    assert pb.ads_ratio("AAPL") == pb.ads_ratio("AAPL", {}) == 1
    assert pb.ads_ratio("onc") == 13 and pb.ads_ratio("ZLAB") == 10


# --------------------------------------------------------------------------
# P/S 不做「分母趋零」剔除
# --------------------------------------------------------------------------

def test_fast_growing_revenue_keeps_its_early_years():
    rev = [100.0 * 1.2 ** i for i in range(28)]
    inp = _case(rev, [100.0] * 28, closes=lambda d: 100.0)
    inp["facts"]["Revenues"] = inp["facts"]["NetIncomeLoss"]
    ps = pb.compute_band("X", "x@example.com", years=5, basis="trailing", inputs=inp, metric="rps", include_series=True)
    pe = pb.compute_band("X", "x@example.com", years=5, basis="trailing", inputs=inp, include_series=True)
    assert not ps["near_zero_days"] and pe["near_zero_days"]            # 盈利照旧剔
    assert ps["days"] > pe["days"]


# --------------------------------------------------------------------------
# P/TBV：每季各配各的股数，权益用归母的
# --------------------------------------------------------------------------

def _inst(vals, lag=40, day=lambda e: e):
    return [{"end": day(e).isoformat(), "val": v, "form": "10-Q", "filed": (e + timedelta(days=lag)).isoformat()}
            for e, v in zip(Q, vals) if v is not None]


def _bank(equity, spot=None, cover=None, weighted=None, incl=None):
    facts = {"StockholdersEquity": {"units": {"USD": _inst(equity)}}}
    if incl:
        facts["StockholdersEquityIncludingPortionAttributableToNoncontrollingInterest"] = {
            "units": {"USD": _inst(incl, lag=60)}}
    if spot:
        facts["CommonStockSharesOutstanding"] = {"units": {"shares": _inst(spot)}}
    if weighted:
        facts["WeightedAverageNumberOfDilutedSharesOutstanding"] = {"units": {"shares": _rows(weighted)}}
    inp = _inputs(facts, _hist())
    if cover:
        inp["dei"] = {"EntityCommonStockSharesOutstanding": {"units": {"shares": _inst(
            cover, day=lambda e: e + timedelta(days=30))}}}
    return inp


def _tbv(inp, years=5):
    b = pb.compute_ptbv_band("X", "x@example.com", years=years, inputs=inp)
    return b


def test_cover_shares_after_the_quarter_end_are_used():
    """倒数第二季增发一倍、权益从 1000 变 4000：每股有形账面价值 20，不是拿上一季股数算出来的 40。"""
    inp = _bank([1000.0] * 26 + [4000.0] * 2, cover=[100.0] * 26 + [200.0] * 2, weighted=[100.0] * 26 + [180.0, 200.0])
    b = _tbv(inp)
    assert b["current"]["tbv_ps"] == pytest.approx(20) and b["shares_basis"] == "instant"
    lo = min(s for s in b["pctiles"].values())
    assert lo == pytest.approx(5, rel=0.01)             # 100 元 ÷ 20


def test_shares_issued_after_the_quarter_end_wait_for_the_next_quarter():
    """封面比上一季多 30%，当季加权股数没动：增发在季末之后，这一季的权益还没收到那笔钱。"""
    inp = _bank([1000.0] * 28, cover=[100.0] * 27 + [130.0], weighted=[100.0] * 28)
    b = _tbv(inp)
    assert b["current"]["tbv_ps"] == pytest.approx(10)
    assert any("变动发生在季末之后" in n and Q[-1].isoformat() in n for n in b["split_notes"])


def test_year_end_only_share_counts_do_not_lose_the_other_quarters():
    """JPM：资产负债表上的股数只有年末有。其余各季用封面的，不再丢掉二、三季度。"""
    year_end = [100.0 if e.month == 12 else None for e in Q]
    full = _tbv(_bank([1000.0] * 28, spot=[100.0] * 28))
    b = _tbv(_bank([1000.0] * 28, spot=year_end, cover=[101.0] * 28))
    assert b["days"] == full["days"] and b["current"]["period_end"] == Q[-1].isoformat()
    assert b["shares_basis"] == "instant" and not any("加权" in n for n in b["split_notes"])


def test_zero_or_missing_counts_fall_back_to_weighted_shares():
    """HOOD：时点股数只有几条、最后两条是 0，封面按股份类别报。退回加权稀释股数并说明。"""
    b = _tbv(_bank([1000.0] * 28, spot=[None] * 24 + [100.0, 100.0, 0.0, 0.0], weighted=[125.0] * 28))
    assert b["current"]["tbv_ps"] == pytest.approx(8) and b["shares_basis"] == "weighted_avg_fallback"
    note = next(n for n in b["split_notes"] if "没有时点流通股" in n)
    assert Q[-1].isoformat() in note and Q[0].isoformat() not in note       # 只说带子用得到的那几期
    with pytest.raises(RuntimeError, match="XBRL 不足"):
        _tbv(_bank([1000.0] * 28, spot=[None] * 26 + [100.0] * 2))


def test_misscaled_share_counts_are_not_used():
    """HBAN 2015-03 的封面写成 8,090 亿股，实际 8 亿；CRM 有一期封面是 134 股。"""
    cover = [100.0] * 28
    cover[-3], cover[-6] = 100_000.0, 0.1
    b = _tbv(_bank([1000.0] * 28, cover=cover, weighted=[100.0] * 28))
    assert b["min"] == b["max"] == pytest.approx(10) and not b["near_zero_days"]
    assert any("2 期和前后各期差 100 倍以上" in n for n in b["split_notes"])


def test_weighted_shares_filed_in_thousands_are_rescaled():
    """整段加权股数按千股填、又没有别的股数：用同期 净利÷稀释EPS 校正，和 PE 带一样。"""
    inp = _bank([1e9] * 28, weighted=[1e5] * 28)
    inp["facts"]["NetIncomeLoss"] = {"units": {"USD": _rows([1e8] * 28, total=True)}}
    inp["facts"]["EarningsPerShareDiluted"] = {"units": {"USD/shares": _rows([1.0] * 28, total=True)}}
    assert _tbv(inp)["current"]["tbv_ps"] == pytest.approx(10)


def test_equity_of_the_parent_is_not_mixed_with_noncontrolling_interest():
    """VIRT：两个标签同一期都报，合并口径申报得更晚。归母的有就用归母的，没有的期才用合并的补。"""
    b = _tbv(_bank([1000.0] * 20 + [None] * 2 + [1000.0] * 6, spot=[100.0] * 28, incl=[1000.0] * 20 + [1000.0] * 2 + [2500.0] * 6))
    assert b["min"] == b["max"] == pytest.approx(10)


def test_spin_off_and_ads_apply_to_book_value_too():
    inp = _bank([1280.0 if e < DAY else 1000.0 for e in Q], spot=[100.0] * 28)
    b = _tbv({**inp, "splits": {DAY: 1.28}})
    assert b["min"] == b["max"] == pytest.approx(10) and any("疑似分拆" in n for n in b["split_notes"])
    inp = _bank([1000.0] * 28, spot=[1300.0] * 28)
    b = pb.compute_ptbv_band("ONC", "x@example.com", years=5, inputs=inp)
    assert b["max"] == pytest.approx(10) and any("1 ADS = 13 股" in n for n in b["split_notes"])


# --------------------------------------------------------------------------
# SEC 代码表一次批处理只下载一次
# --------------------------------------------------------------------------

def test_ticker_map_is_downloaded_once(monkeypatch):
    calls = []

    class R:
        status_code = 200

        def json(self):
            return {"0": {"ticker": "AAA", "cik_str": 1}, "1": {"ticker": "BRK-B", "cik_str": 2}}
    monkeypatch.setattr(pb.httpx, "get", lambda url, **k: calls.append(url) or R())
    assert (pb.resolve_cik("AAA", {}), pb.resolve_cik("BRK.B", {})) == (1, 2)
    with pytest.raises(pb.NoSecData):
        pb.resolve_cik("NOPE", {})
    assert len(calls) == 1
