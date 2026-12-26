# -*- coding: utf-8 -*-
"""一只票出错，不能拖垮整张 PE 表，也不能把上一份算好的数盖掉。

这里只把网络换成假的（SEC 的 httpx、yfinance），collect / load_inputs / resolve_cik / main 都是真的。
2026-12-25 之前的测试把 collect 整个换掉，所以「查不到代码时抛 SystemExit、每日任务中途退出」
全套测试一条都没报（docs/lessons/engineering.md）。
"""
import json
import sys
import types
from datetime import date, datetime, timedelta
from pathlib import Path

import pandas as pd
import pytest

from app.mobile import context as ctx
from app.mobile import store
from app.services import pe_rank_service as ps
from app.services import ticker_card_service as tc
from valuation import pe_band as pb
from valuation import pe_rank as pr

FACTS = json.loads((Path(__file__).parents[1] / "fixtures" / "mcd_companyfacts_min.json")
                   .read_text(encoding="utf-8"))
TODAY = date.today()
YESTERDAY = TODAY - timedelta(days=1)


class Resp:
    def __init__(self, data=None, status=200):
        self.status_code, self._data = status, data

    def json(self):
        if self._data is None:          # 错误页不是 JSON
            raise json.JSONDecodeError("Expecting value", "<html>", 0)
        return self._data


class Net:
    """假的 SEC 和 Yahoo。down 里的代码 Yahoo 限流；sec_status 不是 200 时 SEC 整体出故障。"""

    CIKS = {"MCD": 1, "GOOD": 2, "BRK-B": 3, "SPY": 4}      # SPY：在代码表里，但没有 XBRL 数据
    FUNDS = ("SOXL", "SPY")

    def __init__(self):
        self.down, self.sec_status, self.asked, self.last_fy_end = set(), 200, [], None

    def get(self, url, headers=None, timeout=None):
        if self.sec_status != 200:
            return Resp(status=self.sec_status)
        if "company_tickers" in url:
            return Resp({str(i): {"ticker": t, "cik_str": c}
                         for i, (t, c) in enumerate(self.CIKS.items())})
        cik = int(url.rsplit("CIK", 1)[1].split(".")[0])
        return Resp(status=404) if cik == self.CIKS["SPY"] else Resp(FACTS)

    def ticker(self, sym):
        net = self

        class Ticker:
            splits = {}
            eps_trend = eps_revisions = None
            earnings_estimate = pd.DataFrame(
                {"avg": [12.0, 13.0], "low": [11.0, 12.0], "high": [13.0, 14.0],
                 "numberOfAnalysts": [30, 28]}, index=["0y", "+1y"])
            fast_info = {"lastPrice": 300.0}

            @property
            def info(self):
                fye = net.last_fy_end or date(TODAY.year - 1, 12, 31)
                return {"quoteType": "ETF" if sym in net.FUNDS else "EQUITY",
                        "lastFiscalYearEnd": datetime(fye.year, fye.month, fye.day, 12).timestamp()}

            def history(self, period=None, auto_adjust=False):
                net.asked.append(sym)
                if sym in net.down:
                    raise RuntimeError("Too Many Requests. Rate limited. Try after a while.")
                days = pd.bdate_range(end=YESTERDAY, periods=2800)
                return pd.DataFrame({"Close": [300.0] * len(days)}, index=days)
        return Ticker()


@pytest.fixture
def net(monkeypatch, tmp_path):
    n = Net()
    monkeypatch.setenv("SEC_NO_FILING_XBRL", "1")
    monkeypatch.setenv("MOBILE_DB", str(tmp_path / "m.db"))
    monkeypatch.setattr(pb.httpx, "get", n.get)
    monkeypatch.setitem(sys.modules, "yfinance", types.SimpleNamespace(Ticker=n.ticker))
    monkeypatch.setattr(pr, "contact_email", lambda: "test@example.com")
    monkeypatch.setattr(pr, "us_market_open", lambda: False)
    return n


def run(monkeypatch, tmp_path, watchlist=("MCD", "GOOD"), added=(), argv=()):
    """跑一遍真的 main()。added = 手机用户自己加的票。"""
    if added:
        uid, _token = store.add_user(f"u{len(list(tmp_path.glob('*')))}")
        store.set_watchlist(uid, list(added))
    wl = tmp_path / "watchlist.toml"
    wl.write_text("[tickers]\n" + "".join(f'"{t}" = {{ kind = "stock" }}\n' for t in watchlist),
                  encoding="utf-8")
    out = tmp_path / "out"
    monkeypatch.setattr("sys.argv", ["pe_rank.py", "--out-dir", str(out), "--watchlist", str(wl), *argv])
    pr.main()
    return out


def rows(path):
    return {r["ticker"]: r for r in json.loads(path.read_text(encoding="utf-8"))["rows"]}


def age(path, days=1):
    """把今天写出来的文件改成 days 天前的那一份。"""
    old = (TODAY - timedelta(days=days)).isoformat()
    d = json.loads(path.read_text(encoding="utf-8"))
    d["asof"] = old
    path.unlink()
    path.with_name(path.name.replace(TODAY.isoformat(), old)).write_text(
        json.dumps(d), encoding="utf-8")


# --------------------------------------------------------------------------
# SEC 查不到的代码
# --------------------------------------------------------------------------

def test_unknown_ticker_does_not_stop_the_daily_job(net, monkeypatch, tmp_path):
    out = run(monkeypatch, tmp_path, watchlist=("NOPE", "MCD"), added=("ZZZZ", "GOOD"))
    main = rows(ps.latest_file(out))
    assert main["NOPE"]["skip"] == "SEC EDGAR 中未找到 NOPE"
    assert main["MCD"]["close"] == 300.0                    # 排在它后面的票照算
    extra = rows(ps.latest_extra_file(out))
    assert extra["GOOD"]["close"] == 300.0
    # 再试也不会有的，写进去说明原因；不写的话手机端每小时都会再现算一遍
    assert extra["ZZZZ"]["nodata"] is True
    pe = json.loads(ps.latest_extra_file(out).read_text(encoding="utf-8"))
    assert not ctx.pe_missing(pe, "ZZZZ")
    assert ctx.valuation(pe, "ZZZZ")["missing"] == "SEC EDGAR 中未找到 ZZZZ"


def test_unknown_ticker_does_not_spoil_an_ondemand_batch(net, tmp_path):
    rc = pr.run_ondemand(["ZZZZ", "GOOD"], tmp_path, "test@example.com", tmp_path / "none.toml")
    assert rc == 0
    got = rows(tmp_path / pr.ONDEMAND_FILE)
    assert got["GOOD"]["close"] == 300.0 and got["ZZZZ"]["nodata"] is True


@pytest.mark.parametrize("fund", ["SOXL", "SPY"])           # 代码表里没有的 / 有代码但没有 XBRL 的
def test_funds_added_by_users_say_etf(net, monkeypatch, tmp_path, fund):
    out = run(monkeypatch, tmp_path, added=(fund,))
    assert rows(ps.latest_extra_file(out))[fund] == {"ticker": fund, "kind": "etf", "skip": pr.ETF_SKIP}
    assert pr.run_ondemand([fund], tmp_path, "test@example.com", tmp_path / "none.toml") == 0
    assert rows(tmp_path / pr.ONDEMAND_FILE)[fund]["skip"] == pr.ETF_SKIP


def test_class_shares_are_hyphenated_for_sec_and_yahoo(net):
    r = pr.collect("BRK.B", "stock", "test@example.com")
    assert "skip" not in r and r["ticker"] == "BRK.B"       # 行里保持用户写的那个代码，手机按它找
    assert net.asked == ["BRK-B"]


def test_sec_errors_say_the_status_instead_of_a_json_error(net):
    net.sec_status = 503
    r = pr.collect("MCD", "stock", "test@example.com")
    assert r == {"ticker": "MCD", "skip": "SEC 接口返回 503"}
    assert pr.failed(r)


# --------------------------------------------------------------------------
# 没料到的异常
# --------------------------------------------------------------------------

@pytest.mark.parametrize("err", [KeyError("up30"), SystemExit("提前退出"), ValueError()])
def test_unexpected_error_costs_only_its_own_row(net, monkeypatch, tmp_path, capsys, err):
    real = pr.bear_reading
    calls = []

    def boom(row):
        calls.append(row["ticker"])
        if row["ticker"] == "MCD":
            raise err
        return real(row)
    monkeypatch.setattr(pr, "bear_reading", boom)
    out = run(monkeypatch, tmp_path)
    got = rows(ps.latest_file(out))
    assert calls == ["MCD", "GOOD"]
    assert got["MCD"]["skip"].startswith("计算出错：") and got["GOOD"]["close"] == 300.0
    assert "Traceback" in capsys.readouterr().err           # 日志里要能查到是哪一行


@pytest.mark.parametrize("raw, want", [("Infinity", None), (float("nan"), None), (None, None), (31.5, 31.5)])
def test_odd_trailing_pe_costs_only_that_cell(net, monkeypatch, raw, want):
    """盈利刚好是 0 时 Yahoo 的 trailingPE 是字符串 "Infinity"：只有这一格没有数，别的照算。"""
    real = net.ticker

    def ticker(sym):
        tk = real(sym)
        type(tk).info = {**tk.info, "trailingPE": raw}
        return tk
    monkeypatch.setitem(sys.modules, "yfinance", types.SimpleNamespace(Ticker=ticker))
    r = pr.collect("MCD", "stock", "test@example.com")
    assert r["yh"]["tpe"] == want and r["yh"]["last_fy_end"] and r["fwd"]["fy2_pe"]
    pr.render([r], TODAY.isoformat(), False)


def test_why_survives_an_error_without_text():
    assert pr.why(ValueError()) == "ValueError"
    assert pr.why(RuntimeError("\n第一行\n第二行")) == "第一行"


# --------------------------------------------------------------------------
# 这次没取到：沿用上一份的行；一只都没取到：不写新表
# --------------------------------------------------------------------------

def test_failed_ticker_keeps_the_previous_row(net, monkeypatch, tmp_path):
    out = run(monkeypatch, tmp_path)
    y = ps.latest_file(out)
    d = json.loads(y.read_text(encoding="utf-8"))
    d["rows"][0]["notes"].append("⚠ 一次性项")               # 那一行自己的脚注要跟着走
    y.write_text(json.dumps(d), encoding="utf-8")
    age(y)
    net.down = {"MCD"}
    run(monkeypatch, tmp_path)
    d = json.loads(ps.latest_file(out).read_text(encoding="utf-8"))
    got = {r["ticker"]: r for r in d["rows"]}
    assert d["asof"] == TODAY.isoformat() and d["px_date"]
    assert "carried" not in got["GOOD"]
    mcd = got["MCD"]
    assert mcd["asof"] == YESTERDAY.isoformat() and mcd["close"] == 300.0
    assert mcd["carried"].startswith("Too Many Requests")
    assert any(n.startswith("MCD: 这次没取到数") and YESTERDAY.isoformat() in n for n in d["notes"])
    assert "MCD: ⚠ 一次性项" in d["notes"]
    assert d["skipped"] is None                             # 有数的行不再列进「未纳入」
    # 手机卡片：日期是那天的，说明里讲清楚
    v = tc.valuation_from(d, "MCD")
    assert v["asof"] == YESTERDAY.isoformat() and "没取到数" in v["notes"][0]
    assert tc.valuation_from(d, "GOOD")["asof"] == TODAY.isoformat()


@pytest.mark.parametrize("down, etfs, reported", [
    ((), ["QQQ", "SPY"], True),
    (("MCD",), ["QQQ", "SPY"], True),                      # 三只里一只没取到，明天多半就有了
    (("MCD", "GOOD"), ["QQQ", "SPY"], False),              # 过半
    ((), ["SPY"], False),                                  # QQQ 一直算不出来，行还是旧的
    ((), [], False),
])
def test_the_heartbeat_means_the_table_is_fresh(net, monkeypatch, tmp_path, down, etfs, reported):
    pinged = []
    monkeypatch.setattr(pr.heartbeat, "ping", pinged.append)
    monkeypatch.delenv("PE_RANK_ETF", raising=False)
    monkeypatch.setitem(sys.modules, "etf_pe",
                        types.SimpleNamespace(SUPPORTED={"SPY", "QQQ"}, run=lambda out: etfs))
    net.down = set(down)
    out = run(monkeypatch, tmp_path, watchlist=("MCD", "GOOD", "BRK-B"))
    assert ps.latest_file(out) and pinged == (["PE_RANK_HEARTBEAT_URL"] if reported else [])


@pytest.mark.parametrize("outage", ["yahoo", "sec"])
def test_total_outage_does_not_replace_the_good_table(net, monkeypatch, tmp_path, outage):
    out = run(monkeypatch, tmp_path)
    age(ps.latest_file(out))
    before = ps.latest_file(out)
    if outage == "sec":
        net.sec_status = 503
    else:
        net.down = {"MCD", "GOOD"}
    with pytest.raises(SystemExit) as e:                    # 退出码非 0，网页「刷新」会报失败
        run(monkeypatch, tmp_path)
    assert "没有写新表" in str(e.value)
    assert ps.latest_file(out) == before
    assert sorted(p.suffix for p in out.glob(f"pe_rank_{TODAY}*") if p.suffix != ".csv") == [".md"]


def test_carry_over_expires_and_keeps_the_original_date():
    prev = {"asof": "2026-12-24", "rows": [
        {"ticker": "A", "close": 1.0}, {"ticker": "B", "close": 2.0, "asof": "2026-12-17"},
        {"ticker": "C", "close": 3.0, "asof": "2026-12-18"}, {"ticker": "D", "skip": "x"},
        {"ticker": "F", "close": 5.0}]}
    now = [{"ticker": t, "skip": "限流"} for t in "ABCD"]
    now += [{"ticker": "F", "skip": "SEC EDGAR 中未找到 F", "nodata": True}, {"ticker": "G", "close": 9.0}]
    got = {r["ticker"]: r for r in pr.carry_over(now, prev, "2026-12-25")}
    assert got["A"]["asof"] == "2026-12-24"
    assert got["C"]["asof"] == "2026-12-18"                 # 连着几天取不到：日期还是最初算的那天
    assert got["B"]["skip"] == "限流"                        # 超过 7 天就不再用
    assert got["D"]["skip"] == "限流" and "close" not in got["F"]
    assert got["G"] == {"ticker": "G", "close": 9.0}
    assert pr.carry_over(now, None, "2026-12-25") is now


def test_failed_extra_does_not_hide_the_ondemand_result(net, monkeypatch, tmp_path):
    """用户昨天加的票当场算好了；今天的定时任务没取到它 —— 那个数还得看得到。"""
    out = tmp_path / "out"
    assert pr.run_ondemand(["GOOD"], out, "test@example.com", tmp_path / "none.toml") == 0
    net.down = {"GOOD"}
    run(monkeypatch, tmp_path, watchlist=("MCD",), added=("GOOD", "ZZZZ"))
    assert pr.failed(rows(ps.latest_extra_file(out))["GOOD"])
    pe = ctx.Shared(scanner_dir=tmp_path, pe_dir=out).pe
    assert ctx.valuation(pe, "GOOD")["close"] == 300.0


def test_ticker_that_never_works_gives_a_reason_and_is_not_recomputed(net, monkeypatch, tmp_path):
    """SEC 有、Yahoo 没有价格的票（退市的）：手机上要看得到原因，也不能每小时重排一次现算。"""
    net.down = {"GOOD"}
    out = run(monkeypatch, tmp_path, watchlist=("MCD",), added=("GOOD",))
    pe = ctx.Shared(scanner_dir=tmp_path, pe_dir=out).pe
    assert not ctx.pe_missing(pe, "GOOD")
    assert ctx.valuation(pe, "GOOD")["missing"].startswith("Too Many Requests")


def test_merge_prefers_a_row_with_data_over_a_skip():
    bad, good = {"ticker": "A", "skip": "限流"}, {"ticker": "A", "close": 1.0}
    main, extra = {"asof": "2026-12-25", "rows": [bad]}, {"asof": "2026-12-24", "rows": [good]}
    assert ctx.merge_pe(main, extra)["rows"] == [{**good, "asof": "2026-12-24"}]
    assert ctx.merge_pe({**main, "rows": [good]}, {**extra, "rows": [bad]})["rows"] == [good]
    assert ctx.merge_pe(main, {**extra, "rows": [bad]})["rows"] == [bad]


def test_last_table_reads_the_file_the_web_reads(tmp_path):
    for name in ("pe_rank_2026-12-23.json", "pe_rank_2026-12-24.json", "pe_rank_2026-12-25-manual.json",
                 "pe_rank_extra_2026-12-25.json", "pe_rank_ondemand.json"):
        (tmp_path / name).write_text(json.dumps({"name": name}), encoding="utf-8")
    assert pr.last_table(tmp_path, lambda d: pr.out_stem(d, manual=False))["name"] == \
        ps.latest_file(tmp_path).name
    assert pr.last_table(tmp_path, pr.extra_stem)["name"] == ps.latest_extra_file(tmp_path).name
    (tmp_path / "pe_rank_2026-12-26.json").write_text("{半截", encoding="utf-8")
    assert pr.last_table(tmp_path, lambda d: pr.out_stem(d, manual=False)) is None
    assert pr.last_table(tmp_path / "missing", pr.extra_stem) is None


# --------------------------------------------------------------------------
# 财年标签
# --------------------------------------------------------------------------

def test_labels_follow_yahoo_until_results_are_out(net):
    """财年 10 天前结束、业绩还没出：Yahoo 的 0y 还是刚结束的那个财年，标签也得是它。
    2026-10 的 AAPL 和 V 标早了一年；每年 1 月到 2 月中，所有 12 月结账的公司都会中。"""
    fy1_end = TODAY - timedelta(days=10)
    net.last_fy_end = fy1_end.replace(year=fy1_end.year - 1, day=min(fy1_end.day, 28))
    r = pr.collect("MCD", "stock", "test@example.com")
    want = pr.fy1_end_of(net.last_fy_end.isoformat())
    assert r["fy_labels"][0] == f"FY{want.year}(至{want:%Y-%m})"
    assert r["fy_labels"][1] == f"FY{want.year + 1}(至{want.year + 1}-{want:%m})"


def test_fy_labels_handle_feb_29():
    from valuation import ref_table
    assert ref_table.year_labels(date(2028, 2, 29)) == ("FY2028(至2028-02)", "FY2029(至2029-02)")
    fy1, fy2 = ref_table.fy_labels({"fiscal_years": [{"fy_end": "2024-02-29"}]})
    assert fy1.startswith("FY") and int(fy2[2:6]) == int(fy1[2:6]) + 1


# --------------------------------------------------------------------------
# 整表同一时间只跑一份
# --------------------------------------------------------------------------

def test_second_full_run_waits_or_gives_up(net, monkeypatch, tmp_path, capsys):
    """网页刷新和定时任务撞上：各跑一份会把容器的内存顶满，先写完的还会被后写完的盖掉。"""
    monkeypatch.setattr(pr, "LOCK_POLL", 0.01)
    out = tmp_path / "out"
    with pr.one_at_a_time(out):
        with pytest.raises(SystemExit) as e:                # 网页的「刷新」：当场说明原因，不排队
            run(monkeypatch, tmp_path, argv=("--no-wait",))
        assert "另一份整表正在算" in str(e.value) and not net.asked
        # 只看几只的手工跑法、手机加票现算：各写各的文件，不用等
        run(monkeypatch, tmp_path, argv=("--tickers", "MCD"))
        with pytest.raises(SystemExit) as e:
            run(monkeypatch, tmp_path, argv=("--ondemand", "GOOD"))
        assert e.value.code == 0 and net.asked == ["MCD", "GOOD"]
        monkeypatch.setattr(pr, "LOCK_WAIT", 0.05)          # 定时任务：等一阵，等不到才放弃
        with pytest.raises(SystemExit):
            run(monkeypatch, tmp_path)
        assert "等它跑完" in capsys.readouterr().err
    assert ps.latest_file(out) is None
    run(monkeypatch, tmp_path, argv=("--no-wait",))         # 前一份跑完了，锁自己放开
    assert rows(ps.latest_file(out))["MCD"]["close"] == 300.0


def test_waiting_run_starts_when_the_first_one_ends(net, monkeypatch, tmp_path):
    import threading
    monkeypatch.setattr(pr, "LOCK_POLL", 0.01)
    out, held, go = tmp_path / "out", threading.Event(), threading.Event()

    def first():
        with pr.one_at_a_time(out):
            held.set()
            go.wait(5)
    t = threading.Thread(target=first)
    t.start()
    held.wait(5)
    threading.Timer(0.1, go.set).start()
    run(monkeypatch, tmp_path)
    t.join()
    assert ps.latest_file(out) is not None


def test_lock_is_released_when_a_run_crashes(tmp_path):
    with pytest.raises(ValueError):
        with pr.one_at_a_time(tmp_path):
            raise ValueError("x")
    with pr.one_at_a_time(tmp_path, wait=0):
        pass


# --------------------------------------------------------------------------
# 现算：算好一只写一只
# --------------------------------------------------------------------------

def test_ondemand_saves_each_ticker_as_it_finishes(net, monkeypatch, tmp_path):
    """五只一批、限时 180 秒：第二只卡住被杀，第一只已经在盘上，不用整批重来。"""
    real, path = pr.collect, tmp_path / pr.ONDEMAND_FILE

    def collect(t, kind, email):
        if t == "GOOD":
            assert rows(path)["MCD"]["close"] == 300.0      # 算第二只时第一只已经写好
            raise KeyboardInterrupt                         # 子进程这时被杀
        return real(t, kind, email)
    monkeypatch.setattr(pr, "collect", collect)
    with pytest.raises(KeyboardInterrupt):
        pr.run_ondemand(["MCD", "GOOD"], tmp_path, "test@example.com", tmp_path / "none.toml")
    assert list(rows(path)) == ["MCD"]


def test_adjusted_and_odd_rows_say_so(net, monkeypatch, tmp_path):
    """端到端：换股比、和 Yahoo 差很多，都要写进这一行的脚注。"""
    real = net.ticker

    def ticker(sym):
        tk = real(sym)
        type(tk).info = {**tk.info, "trailingPE": 1.0, "financialCurrency": "USD"}
        return tk
    monkeypatch.setitem(sys.modules, "yfinance", types.SimpleNamespace(Ticker=ticker))
    base = pr.collect("MCD", "stock", "test@example.com")
    assert base["notes"][0].startswith("⚠ 和 Yahoo 差 3 倍以上：TTM PE 自算")
    monkeypatch.setitem(pr.pb.ADS_RATIO, "MCD", 13)         # pe_rank 按脚本的方式导入，和上面的 pb 是两份模块
    r = pr.collect("MCD", "stock", "test@example.com")
    assert r["gaap"]["pe"] == pytest.approx(base["gaap"]["pe"] / 13)
    assert any("1 ADS = 13 股" in n for n in r["notes"])
