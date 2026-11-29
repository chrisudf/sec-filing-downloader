# -*- coding: utf-8 -*-
"""财报速报的后台（app/flash_service.py）：什么时候盯、怎么发现新文件、一份文件从头到尾怎么走。

EDGAR、yfinance、Claude API 全部顶替掉，不联网。模型那一步只验证「发出去的请求长什么样」
和「回来的各种情况怎么处理」——回答对不对由 test_flash_extract.py 管。
"""
import asyncio
import json
import sys
import time
import types
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

import pytest
from fastapi.testclient import TestClient

from app import edgar
from app import feed_service as feed
from app import flash_extract as fx
from app import flash_service as fs
from app.main import app
from tests.test_feed_service import HDR, Phone, add_sub, push_service

ET = ZoneInfo("America/New_York")
ACC = "0001045810-26-000088"
HTML = """<html><body>
<p>ACME reported revenue of $57.0 billion. GAAP and non-GAAP earnings per diluted share were $2.70 and $2.68.</p>
<table><tr><td>Revenue</td><td>$</td><td>57,006</td><td>$</td><td>47,505</td></tr>
<tr><td>Diluted EPS non-GAAP</td><td>$</td><td>2.68</td><td>$</td><td>1.27</td></tr></table>
<p>""" + ("Forward-looking statements. " * 30) + "</p></body></html>"
ANSWER = {
    "report_type": "quarterly_results", "fiscal_period": "Q3 FY2027", "period_end": "2026-10-25",
    "currency": "USD", **{k: None for k in fx.FIGURE_FIELDS},
    "revenue": {"raw": "57,006", "scale": "millions", "quote": "Revenue | $57,006 | $47,505"},
    "revenue_year_ago": {"raw": "47,505", "scale": "millions", "quote": "Revenue | $57,006 | $47,505"},
    "eps_non_gaap": {"raw": "2.68", "scale": "units", "quote": "Diluted EPS non-GAAP | $2.68 | $1.27"},
    "eps_non_gaap_year_ago": {"raw": "1.27", "scale": "units",
                              "quote": "Diluted EPS non-GAAP | $2.68 | $1.27"},
    "eps_gaap": {"raw": "9.99", "scale": "units", "quote": "made up"},        # 会被校验丢掉
    "guidance": [], "highlights": [], "summary": "摘要。",
}


@pytest.fixture
def flash(tmp_path, monkeypatch):
    scanner = tmp_path / "watchlist-scanner"
    (scanner / "reports").mkdir(parents=True)
    (scanner / "watchlist.toml").write_text(
        '[settings]\nx = 1\n[tickers.QQQ]\nkind = "index"\n[tickers.NVDA]\nhigh_beta = true\n'
        '[tickers.GLD]\nkind = "etf"\n[tickers.GOOG]\nkind = "stock"\n[tickers.TSM]\n',
        encoding="utf-8")
    monkeypatch.setattr(feed, "REPORTS_DIR", scanner / "reports")
    monkeypatch.setattr(feed, "FEED_DIR", tmp_path / "jobs" / "feed")
    monkeypatch.setattr(feed, "TOKEN", "")
    monkeypatch.setattr(feed, "_known_ids", None)
    monkeypatch.setattr(fs, "FLASH_DIR", tmp_path / "jobs" / "flash")
    monkeypatch.setattr(fs, "BACKFILL", True)
    monkeypatch.setattr(edgar, "REQUEST_GAP", 0)
    monkeypatch.setenv("SEC_EMAIL", "t@example.com")
    monkeypatch.setenv("ANTHROPIC_API_KEY", "test-key")
    monkeypatch.delenv("FLASH_TICKERS", raising=False)
    from app import webpush
    monkeypatch.setenv("PUSH_VAPID_PRIVATE_KEY", webpush.generate_keys()[0])
    monkeypatch.setenv("PUSH_VAPID_SUB", "mailto:me@example.com")
    for d in (fs._next_poll, fs._status, feed._seen_mtime):
        d.clear()
    fs._unsupported.clear()
    fs._tasks.clear()
    fs._sem[0] = None
    fs._snapshot_day[0] = ""
    fs._roster_cache[:] = [0.0, [], {}]
    fs._heartbeat.update(at=0.0, last_ok=None, error=None)
    fs._poll_failures[0] = 0
    monkeypatch.setattr(fs, "FALLBACK_MODEL", "claude-sonnet-5-5")
    monkeypatch.delenv("FLASH_HEARTBEAT_URL", raising=False)
    feed._push_log.clear()
    return scanner


def et(y, mo, d, h, mi=0):
    return datetime(y, mo, d, h, mi, tzinfo=ET)


def filing(acc=ACC, accepted="2026-11-17T21:20:51+00:00", form="8-K", items="2.02,9.01"):
    return {"accession": acc, "form": form, "items": items, "filed": accepted[:10],
            "primary": "nvda-20261117.htm", "accepted_at": accepted}


def subs(*rows):
    """submissions JSON 的样子：recent 下面是一组等长的数组。"""
    keys = ("accessionNumber", "form", "items", "filingDate", "primaryDocument",
            "acceptanceDateTime")
    return {"name": "NVIDIA CORP", "filings": {"recent": {k: [r[i] for r in rows]
                                                           for i, k in enumerate(keys)}}}


def row(acc, form="8-K", items="2.02,9.01", accepted="2026-11-17T21:20:51.000Z"):
    return (acc, form, items, accepted[:10], "primary.htm", accepted)


def fake_edgar(monkeypatch, html=HTML, exhibit="q3fy27pr.htm"):
    class Resp:
        content = html.encode()

        def raise_for_status(self):
            pass

    class Client:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return False

        async def get(self, url):
            Client.urls.append(url)
            return Resp()
    Client.urls = []

    async def press_release(client, cik, acc, primary):
        return exhibit

    monkeypatch.setattr(edgar, "_client", lambda email: Client())
    monkeypatch.setattr(edgar, "_8k_press_release", press_release)
    return Client


def fake_llm(monkeypatch, answer=ANSWER, error=None):
    calls = []

    async def extract(ticker, company, filed, text):
        calls.append((ticker, company, filed, text))
        if error:
            raise error
        return json.loads(json.dumps(answer)), {"model": "m", "input_tokens": 1, "output_tokens": 2}

    monkeypatch.setattr(fs, "llm_extract", extract)
    return calls


def snapshot(ticker="NVDA", taken="2026-11-17T17:00:00+00:00", **quarter):
    q = {"eps_avg": 2.525, "eps_year_ago": 1.27, "rev_avg": 55.0e9, "rev_year_ago": 47.505e9}
    q.update(quarter)
    return {"ticker": ticker, "taken_at": taken, "source": "yfinance", "quarter": q,
            "next_quarter": {"rev_avg": 60e9}, "history": [], "earnings_date": None}


# ---------------------------------------------------------------- 盯谁、盯多紧

def test_watchlist_skips_etfs_and_indexes(flash, monkeypatch):
    assert fs.watchlist_tickers() == ["NVDA", "GOOG", "TSM"]
    monkeypatch.setenv("FLASH_TICKERS", " aapl, msft ,")
    assert fs.watchlist_tickers() == ["AAPL", "MSFT"]
    monkeypatch.delenv("FLASH_TICKERS")
    (flash / "watchlist.toml").write_text("not [ toml", encoding="utf-8")
    assert fs.watchlist_tickers() == []


def test_calendar_and_hot_tickers(flash):
    (flash / "reports" / "latest-close.json").write_text(json.dumps({
        "generated_et": "2026-11-16T15:45:00-05:00",
        "results": [{"symbol": "NVDA", "earnings": ""}, {"symbol": "GOOG", "earnings": "2027-02-04"},
                    {"symbol": "TSM", "earnings": "soon"}, "junk"]}), encoding="utf-8")
    fs.save_snapshot({**snapshot("NVDA"), "earnings_date": "2026-11-17"})
    cal = fs.earnings_calendar()
    assert cal == {"GOOG": "2027-02-04", "NVDA": "2026-11-17"}      # 扫描器没有的用快照补
    assert fs.hot_tickers(et(2026, 11, 17, 16), cal) == {"NVDA"}
    assert fs.hot_tickers(et(2026, 11, 16, 16), cal) == {"NVDA"}     # 前一天就开始盯紧
    assert fs.hot_tickers(et(2026, 11, 18, 7), cal) == {"NVDA"}      # 后一天早上还在盯
    assert fs.hot_tickers(et(2026, 11, 19, 7), cal) == set()


@pytest.mark.parametrize("when, hot, expected", [
    (et(2026, 11, 17, 16, 5), True, 10),          # 周二盘后窗口，今天出财报
    (et(2026, 11, 17, 16, 5), False, 300),
    (et(2026, 11, 17, 7, 3), True, 10),           # 盘前窗口（SOFI 07:02 到）
    (et(2026, 11, 17, 18, 29), True, 10),
    (et(2026, 11, 17, 18, 30), True, 300),        # 窗口外
    (et(2026, 11, 17, 12, 0), False, 1800),
    (et(2026, 11, 17, 5, 59), True, None),        # EDGAR 06:00 才开门
    (et(2026, 11, 17, 22, 0), True, None),
    (et(2026, 11, 21, 16, 5), True, None),        # 周六
    (et(2026, 7, 21, 16, 5), True, 10),           # 夏令时：按美东钟面，不用管 UTC 差几小时
])
def test_poll_interval(when, hot, expected):
    assert fs.poll_interval(when, hot) == expected


# ---------------------------------------------------------------- 发现新文件

def test_earnings_filings_picks_2_02_only():
    s = subs(row("0001045810-26-000090", "10-Q", ""),
             row("0001045810-26-000088", accepted="2026-11-17T21:20:51.000Z"),
             row("0001045810-26-000070", "8-K", "5.02"),
             row("0001045810-26-000060", "6-K", "2.02"),
             row("0001045810-26-000050", "8-K/A", "2.02", "2026-08-27T20:00:00.000Z"),
             row("not-an-accession", accepted="2026-08-26T20:21:19.000Z"),
             row("0001045810-26-000040", accepted="2026-08-26T20:21:19.000Z"))
    got = fs.earnings_filings(s)
    assert [f["accession"] for f in got] == ["0001045810-26-000088", "0001045810-26-000050",
                                             "0001045810-26-000040"]
    assert got[0]["accepted_at"] == "2026-11-17T21:20:51+00:00" and got[1]["form"] == "8-K/A"
    assert fs.earnings_filings({}) == [] and fs.earnings_filings({"filings": {"recent": {}}}) == []


def test_new_filings_first_sight_backfills_latest_only(flash, monkeypatch):
    a, b, c = (filing(f"0001045810-26-00000{i}") for i in (3, 2, 1))
    assert fs.new_filings("NVDA", [a, b, c]) == [a]            # 第一次见：只补最新一份
    assert fs.new_filings("NVDA", [a, b, c]) == []             # 都见过了
    d = filing("0001045810-26-000004")
    assert fs.new_filings("NVDA", [d, a, b, c]) == [d]         # 之后只要新的
    monkeypatch.setattr(fs, "BACKFILL", False)
    assert fs.new_filings("GOOG", [a]) == [] and fs.new_filings("GOOG", [d, a]) == [d]


def test_poll_ticker_starts_processing(flash, monkeypatch):
    done = []

    async def submissions(client, ticker):
        return 1045810, subs(row(ACC, accepted="2026-11-17T21:20:51.000Z"))

    async def process(ticker, cik, company, f, *, push):
        done.append((ticker, cik, company, f["accession"], push))

    monkeypatch.setattr(edgar, "_submissions", submissions)
    monkeypatch.setattr(fs, "process", process)

    async def run(now):
        found = await fs.poll_ticker(None, "NVDA", now)
        await asyncio.gather(*fs._tasks)
        return found

    accepted = datetime(2026, 11, 17, 21, 20, 51, tzinfo=timezone.utc).timestamp()
    assert [f["accession"] for f in asyncio.run(run(accepted + 30))] == [ACC]
    assert done == [("NVDA", 1045810, "NVIDIA CORP", ACC, True)]         # 刚到：推
    fs._read_json(fs._seen_file(), {}).clear()
    fs._seen_file().unlink()
    asyncio.run(run(accepted + 3 * 86400))
    assert done[-1][-1] is False                                         # 三天前的（补录）：不推


# ---------------------------------------------------------------- 一致预期快照

def test_consensus_for_uses_last_snapshot_before_the_filing(flash):
    for taken in ("2026-11-14T17:00:00+00:00", "2026-11-17T17:00:00+00:00",
                  "2026-11-18T17:00:00+00:00"):          # 最后一份是财报出来之后的：不能用
        fs.save_snapshot(snapshot(taken=taken))
    got = fs.consensus_for("NVDA", "2026-11-17T21:20:51+00:00")
    assert got["taken_at"] == "2026-11-17T17:00:00+00:00"
    assert fs.consensus_for("GOOG", "2026-11-17T21:20:51+00:00") is None


def test_consensus_falls_back_to_after_the_fact_row(flash):
    """补录：财报之前没存过预期。用 Yahoo 事后登记的那一行（只有 EPS），并且说清楚。"""
    fs.save_snapshot({**snapshot(taken="2026-11-29T00:00:00+00:00"), "history": [
        {"date": "2026-11-17", "eps_estimate": 2.47, "eps_reported": 2.68},
        {"date": "2026-08-26", "eps_estimate": 2.09, "eps_reported": 2.22}]})
    got = fs.consensus_for("NVDA", "2026-11-17T21:20:51+00:00")
    assert got["taken_at"] is None and "事后" in got["note"]
    assert got["quarter"] == {"eps_avg": 2.47, "eps_reported": 2.68}
    assert fs.consensus_for("NVDA", "2026-05-20T20:21:19+00:00") is None      # 那一季不在表里
    # 太旧的快照（Yahoo 的当季早就不是这一季了）也不用
    fs.save_snapshot(snapshot("GOOG", taken="2026-10-01T00:00:00+00:00"))
    assert fs.consensus_for("GOOG", "2026-10-28T20:01:33+00:00") is None


def test_snapshot_due(flash):
    tickers = ["NVDA"]
    assert fs.snapshot_due(et(2026, 11, 21, 3), tickers) is True       # 一份都没有：周六凌晨也立刻存
    fs.save_snapshot(snapshot())
    assert fs.snapshot_due(et(2026, 11, 17, 11, 59), tickers) is False
    assert fs.snapshot_due(et(2026, 11, 17, 12, 0), tickers) is True
    assert fs.snapshot_due(et(2026, 11, 21, 12, 0), tickers) is False  # 周末不存
    fs._snapshot_day[0] = "2026-11-17"
    assert fs.snapshot_due(et(2026, 11, 17, 15), tickers) is False     # 今天存过了


def test_take_snapshot_reads_yfinance_frames(flash, monkeypatch):
    import pandas as pd

    class Ticker:
        def __init__(self, symbol):
            self.symbol = symbol
        earnings_estimate = pd.DataFrame(
            {"avg": [2.88, 3.32], "low": [2.8, 2.98], "high": [3.11, 3.63],
             "yearAgoEps": [1.62, float("nan")], "numberOfAnalysts": [41, 38]}, index=["0q", "+1q"])
        revenue_estimate = pd.DataFrame(
            {"avg": [130.8e9, 147.7e9], "low": [128e9, 126e9], "high": [138e9, 161e9],
             "numberOfAnalysts": [40, 38], "yearAgoRevenue": [68.1e9, 81.6e9]}, index=["0q", "+1q"])
        earnings_dates = pd.DataFrame(
            {"EPS Estimate": [2.88, 3.10, 2.47, 2.09], "Reported EPS": [float("nan")] * 2 + [2.68, 2.22]},
            index=pd.to_datetime(["2099-05-20 16:00", "2099-02-24 16:00", "2026-11-17 16:00",
                                  "2026-08-26 16:00"]).tz_localize("America/New_York"))

    monkeypatch.setitem(sys.modules, "yfinance", types.SimpleNamespace(Ticker=Ticker))
    snap = fs.take_snapshot("NVDA")
    assert snap["quarter"]["eps_avg"] == 2.88 and snap["quarter"]["rev_year_ago"] == 68.1e9
    assert snap["next_quarter"]["eps_year_ago"] is None            # NaN 不落盘
    assert snap["earnings_date"] == "2099-02-24"                   # 最近的那个未来日期
    assert snap["history"][0] == {"date": "2026-11-17", "eps_estimate": 2.47, "eps_reported": 2.68}
    json.dumps(snap)                                               # 能存成 JSON

    class Empty(Ticker):
        earnings_estimate = pd.DataFrame()
        revenue_estimate = pd.DataFrame()
    monkeypatch.setitem(sys.modules, "yfinance", types.SimpleNamespace(Ticker=Empty))
    assert fs.take_snapshot("XXXX") is None                        # 没有预期的票不存空快照


# ---------------------------------------------------------------- 处理一份

def test_process_complete_record_event_and_push(flash, monkeypatch):
    client = fake_edgar(monkeypatch)
    calls = fake_llm(monkeypatch)
    fs.save_snapshot(snapshot())
    phone = Phone()
    add_sub(phone, topics=("earnings",))
    push_service(monkeypatch, [phone])

    rec = asyncio.run(fs.process("NVDA", 1045810, "NVIDIA CORP", filing(), push=True))

    assert rec["status"] == "complete" and rec["error"] is None
    assert rec["extraction"]["revenue"]["value"] == 57_006_000_000
    assert rec["extraction"]["eps_gaap"] is None                              # 编的那个被丢了
    assert rec["dropped"] == [{"field": "本期 GAAP 摊薄 EPS", "reason": "原文片段里没有 9.99"}]
    assert rec["judged"]["revenue"]["verdict"] == "beat"
    assert rec["judged"]["eps"]["basis"] == "non_gaap" and rec["judged"]["eps"]["verdict"] == "beat"
    assert rec["title"] == "NVDA Q3 FY2027 财报" and "超预期" in rec["body"]
    assert rec["urls"]["exhibit"].endswith("/000104581026000088/q3fy27pr.htm")
    assert "/000104581026000088/0001045810-26-000088-index.htm" in rec["urls"]["index"]
    assert client.urls == [rec["urls"]["exhibit"]]
    assert calls[0][:3] == ("NVDA", "NVIDIA CORP", "2026-11-17")
    assert "Revenue | $57,006 | $47,505" in calls[0][3]                       # 送去的是转好的文字
    assert rec["consensus"]["taken_at"] == "2026-11-17T17:00:00+00:00"
    assert fs.load_record(ACC) == rec                                         # 落盘的就是返回的

    ev = feed.load_events()
    assert [(e["id"], e["topic"], e["url"]) for e in ev] == [
        (f"earnings:{ACC}", "earnings", f"/pwa/#flash/{ACC}")]
    assert phone.received == [{"title": rec["title"], "body": rec["body"],
                               "url": f"/pwa/#flash/{ACC}", "tag": "earnings-NVDA"}]


def test_process_backfill_does_not_push(flash, monkeypatch):
    fake_edgar(monkeypatch)
    fake_llm(monkeypatch)
    phone = Phone()
    add_sub(phone, topics=("earnings",))
    calls = push_service(monkeypatch, [phone])
    rec = asyncio.run(fs.process("NVDA", 1, "N", filing(), push=False))
    assert rec["status"] == "complete" and calls == []
    assert rec["judged"]["revenue"]["verdict"] is None                 # 没有预期：只列实际数
    assert feed.load_events()[0]["quiet"] is True


@pytest.mark.parametrize("setup, status, text", [
    ("no_key", "no_llm", "没配 API key"),
    ("no_exhibit", "no_exhibit", "没找到新闻稿"),
    ("image_only", "no_text", "图片"),
    ("huge", "too_long", "太长"),
])
def test_process_degrades_but_still_notifies(flash, monkeypatch, setup, status, text):
    """抽不出数字的几种情况：照样进动态、照样推，带上事先存好的预期和原因。"""
    html = {"image_only": "<html><body><img src='a.jpg'></body></html>",
            "huge": "<p>" + "x " * (fx.MAX_DOC_CHARS // 2 + 10) + "</p>"}.get(setup, HTML)
    fake_edgar(monkeypatch, html=html, exhibit=None if setup == "no_exhibit" else "pr.htm")
    calls = fake_llm(monkeypatch)
    if setup == "no_key":
        monkeypatch.delenv("ANTHROPIC_API_KEY")
    fs.save_snapshot(snapshot())
    phone = Phone()
    add_sub(phone, topics=("earnings",))
    push_service(monkeypatch, [phone])
    rec = asyncio.run(fs.process("NVDA", 1, "N", filing(), push=True))
    assert rec["status"] == status and calls == []
    assert rec["title"] == "NVDA 业绩 8-K 已出"
    assert "预期营收 $55.00B" in rec["body"] and "预期 EPS 2.52" in rec["body"] and text in rec["body"]
    assert phone.received[0]["title"] == "NVDA 业绩 8-K 已出"


def test_process_llm_failure_is_recorded_not_raised(flash, monkeypatch):
    fake_edgar(monkeypatch)
    fake_llm(monkeypatch, error=fs.ExtractError("API 报错 529：Overloaded"))
    rec = asyncio.run(fs.process("NVDA", 1, "N", filing(), push=False))
    assert rec["status"] == "failed" and rec["error"] == "API 报错 529：Overloaded"
    assert "抽取失败" in rec["body"] and len(feed.load_events()) == 1
    fake_llm(monkeypatch, error=RuntimeError("boom"))
    rec = asyncio.run(fs.process("NVDA", 1, "N", filing(), push=False))
    assert rec["error"] == "RuntimeError: boom"                      # 意料之外的异常带上类名


def test_many_filings_at_once_all_finish(flash, monkeypatch):
    """财报季 16:05 会同时到好几家：并发上限是 3，但每一份都得处理完。"""
    fake_edgar(monkeypatch)
    running = {"now": 0, "peak": 0}

    async def slow(ticker, company, filed, text):
        running["now"] += 1
        running["peak"] = max(running["peak"], running["now"])
        await asyncio.sleep(0.01)
        running["now"] -= 1
        return json.loads(json.dumps(ANSWER)), {}

    monkeypatch.setattr(fs, "llm_extract", slow)

    async def run():
        return await asyncio.gather(*(
            fs.process(f"T{i}", i, "C", filing(f"0000000001-26-00000{i}"), push=False)
            for i in range(7)))

    recs = asyncio.run(run())
    assert [r["status"] for r in recs] == ["complete"] * 7
    assert running["peak"] == fs.MAX_PARALLEL
    assert len(fs.list_records()) == 7 and len(feed.load_events()) == 7


def test_recover_stuck_marks_interrupted_records(flash):
    old = {**filing(), "ticker": "NVDA", "cik": 1, "company": "N", "status": "processing",
           "detected_at": (datetime.now(timezone.utc) - timedelta(hours=1)).isoformat()}
    recent = {**filing("0001045810-26-000099"), "ticker": "NVDA", "cik": 1, "company": "N",
              "status": "processing", "detected_at": datetime.now(timezone.utc).isoformat()}
    for r in (old, recent):
        fs._write_json(fs._record_file(r["accession"]), r)
    assert fs.recover_stuck() == 1
    assert fs.load_record(ACC)["status"] == "failed" and "重启" in fs.load_record(ACC)["error"]
    assert fs.load_record("0001045810-26-000099")["status"] == "processing"     # 可能真的还在跑


# ---------------------------------------------------------------- 后台循环

def test_tick_polls_by_schedule(flash, monkeypatch):
    polled = []

    async def poll(client, ticker, now):
        polled.append(ticker)
        if ticker == "TSM":
            raise edgar.EdgarError(404, "SEC EDGAR 中未找到股票代码")
        if ticker == "GOOG":
            raise RuntimeError("network")
        fs._write_json(fs._seen_file(), {**fs._read_json(fs._seen_file(), {}), ticker: []})
        return []

    async def no_snapshots(tickers):
        return 0

    fake_edgar(monkeypatch)
    monkeypatch.setattr(fs, "poll_ticker", poll)
    monkeypatch.setattr(fs, "snapshot_all", no_snapshots)
    fs.save_snapshot({**snapshot("NVDA"), "earnings_date": "2026-11-17"})

    t0 = et(2026, 11, 17, 16, 5).timestamp()
    assert asyncio.run(fs.tick(t0)) == ["NVDA"]                    # GOOG 出错、TSM 查无此码：都不算读到
    assert polled == ["NVDA", "GOOG", "TSM"] and fs._unsupported == {"TSM"}
    assert fs._status["hot"] == ["NVDA"]
    assert asyncio.run(fs.tick(t0 + 5)) == []                      # 还没到点
    assert asyncio.run(fs.tick(t0 + 10)) == ["NVDA"]               # 热门：10 秒一次
    polled.clear()
    asyncio.run(fs.tick(t0 + 300))
    assert polled == ["NVDA", "GOOG"]                              # 其余 5 分钟一次；TSM 不再问


def test_tick_polls_unseen_tickers_even_when_closed(flash, monkeypatch):
    """周六部署：EDGAR 不收件，但从没见过的公司要立刻读一次，把最新一份补出来。"""
    polled = []

    async def poll(client, ticker, now):
        polled.append(ticker)
        fs._write_json(fs._seen_file(), {**fs._read_json(fs._seen_file(), {}), ticker: []})
        return []

    async def no_snapshots(tickers):
        return 0

    fake_edgar(monkeypatch)
    monkeypatch.setattr(fs, "poll_ticker", poll)
    monkeypatch.setattr(fs, "snapshot_all", no_snapshots)
    sat = et(2026, 11, 21, 3).timestamp()
    assert asyncio.run(fs.tick(sat)) == ["NVDA", "GOOG", "TSM"]
    assert asyncio.run(fs.tick(sat + 7200)) == []                  # 见过了：周末不再读


def test_first_tick_saves_consensus_before_backfilling(flash, monkeypatch):
    """刚部署的第一轮：先存预期再补录。反过来的话，补录出来的十几份全都没有预期可比。"""
    order = []

    async def poll(client, ticker, now):
        order.append(f"poll:{ticker}")
        return []

    async def snapshots(tickers):
        order.append("snapshot")
        fs.save_snapshot(snapshot("NVDA"))
        return 1

    fake_edgar(monkeypatch)
    monkeypatch.setattr(fs, "poll_ticker", poll)
    monkeypatch.setattr(fs, "snapshot_all", snapshots)
    asyncio.run(fs.tick(et(2026, 11, 21, 3).timestamp()))
    assert order[0] == "snapshot" and order[1] == "poll:NVDA"
    # 之后每天中午那次放后台，不挡轮询
    fs._next_poll.clear()
    order.clear()

    async def run():
        await fs.tick(et(2026, 11, 23, 12, 1).timestamp())
        first = list(order)
        await asyncio.gather(*list(fs._tasks))
        return first

    assert asyncio.run(run())[0].startswith("poll:") and "snapshot" in order


def test_watcher_idles_without_sec_email(flash, monkeypatch):
    monkeypatch.delenv("SEC_EMAIL")
    monkeypatch.setattr(edgar, "contact_email",
                        lambda: (_ for _ in ()).throw(edgar.EdgarError(500, "未配置 SEC 联系邮箱")))
    ticks = []

    async def tick():
        ticks.append(1)

    monkeypatch.setattr(fs, "tick", tick)

    async def run():
        task = fs.start_watcher()
        await asyncio.sleep(0.05)
        await fs.stop_watcher(task)

    asyncio.run(run())
    assert ticks == [] and "SEC" in fs._status["error"]


def test_lifespan_runs_the_flash_watcher(flash, monkeypatch):
    ticks = []

    async def tick():
        ticks.append(1)

    monkeypatch.setattr(fs, "tick", tick)
    monkeypatch.setattr(fs, "TICK_SECONDS", 0.005)
    monkeypatch.setenv("FEED_WATCH", "0")
    with TestClient(app):               # with 才会跑 lifespan
        for _ in range(200):
            if len(ticks) >= 2:
                break
            time.sleep(0.01)
    assert len(ticks) >= 2
    n = len(ticks)
    time.sleep(0.05)
    assert len(ticks) == n              # 出了 with：轮询停了


def test_watcher_kill_switch(flash, monkeypatch):
    monkeypatch.setenv("FLASH_WATCH", "0")

    async def run():
        assert fs.start_watcher() is None
        await fs.stop_watcher(None)

    asyncio.run(run())


# ---------------------------------------------------------------- 调模型：请求长什么样、失败了怎么办

class FakeMessage:
    def __init__(self, text, stop_reason="end_turn", model="claude-opus-5-5"):
        self.stop_reason = stop_reason
        self.model = model
        self.content = [types.SimpleNamespace(type="thinking", thinking=""),
                        types.SimpleNamespace(type="text", text=text)]
        self.usage = types.SimpleNamespace(input_tokens=9000, output_tokens=1200)


def fake_anthropic(monkeypatch, *outcomes):
    """顶替 anthropic 包里的客户端。outcomes 按调用顺序给：FakeMessage = 这次的回答，
    异常 = 这次抛它。记下每次 stream() 走的是哪个入口、带了什么参数。异常类用真的。"""
    import anthropic
    seen = {"calls": [], "closed": 0, "client_kwargs": []}
    queue = list(outcomes)

    class Stream:
        def __init__(self, outcome):
            self.outcome = outcome

        async def __aenter__(self):
            if isinstance(self.outcome, Exception):
                raise self.outcome
            return self

        async def __aexit__(self, *a):
            return False

        async def get_final_message(self):
            return self.outcome

    class Client:
        def __init__(self, **kw):
            seen["client_kwargs"].append(kw)
            self.beta = types.SimpleNamespace(
                messages=types.SimpleNamespace(stream=lambda **k: self._stream("beta", k)))
            self.messages = types.SimpleNamespace(stream=lambda **k: self._stream("plain", k))

        def _stream(self, entry, kw):
            seen["calls"].append((entry, kw))
            return Stream(queue.pop(0))

        async def close(self):
            seen["closed"] += 1

    monkeypatch.setattr(anthropic, "AsyncAnthropic", Client)
    return seen


def api_error(cls, code):
    import httpx2
    resp = httpx2.Response(code, request=httpx2.Request("POST", "https://api.anthropic.com/v1/messages"))
    return cls("nope", response=resp, body=None)


def test_llm_request_shape(flash, monkeypatch):
    seen = fake_anthropic(monkeypatch, FakeMessage(json.dumps(ANSWER)))
    data, usage = asyncio.run(fs.llm_extract("NVDA", "NVIDIA CORP", "2026-11-17", "DOC TEXT"))
    assert data["revenue"]["raw"] == "57,006"
    assert usage == {"model": "claude-opus-5-5", "input_tokens": 9000, "output_tokens": 1200,
                     "attempts": []}
    assert len(seen["calls"]) == 1                                    # 一次成功就不再调第二个模型
    entry, req = seen["calls"][0]
    assert entry == "beta" and req["model"] == "claude-opus-5-5"
    assert req["system"] == fx.SYSTEM_PROMPT
    assert req["messages"] == [{"role": "user", "content": fx.user_prompt(
        "NVDA", "NVIDIA CORP", "2026-11-17", "DOC TEXT")}]
    # 结构化输出走 output_config.format；这个模型不接受强制 tool_choice，也不接受关掉思考
    assert req["output_config"] == {"effort": "medium",
                                    "format": {"type": "json_schema", "schema": fx.SCHEMA}}
    assert "tool_choice" not in req and "tools" not in req and "thinking" not in req
    assert "temperature" not in req                                   # 这个模型上传采样参数会 400
    assert req["betas"] == ["server-side-fallback-2026-07-01"] and req["fallbacks"] == "default"
    assert req["max_tokens"] >= 16000
    assert seen["client_kwargs"] == [{}] and seen["closed"] == 1      # key 由 SDK 自己从环境变量读


def test_llm_falls_back_to_second_model_with_plain_request(flash, monkeypatch):
    """首选模型败在 API 报错：换后备模型，并且去掉 beta 参数走最朴素的请求——
    如果首选是败在某个参数不被接受，原样再发只会再败一次。"""
    import anthropic
    seen = fake_anthropic(monkeypatch, api_error(anthropic.BadRequestError, 400),
                          FakeMessage(json.dumps(ANSWER), model="claude-sonnet-5-5"))
    data, usage = asyncio.run(fs.llm_extract("NVDA", "N", "2026-11-17", "DOC"))
    assert data["revenue"]["raw"] == "57,006" and usage["model"] == "claude-sonnet-5-5"
    assert usage["attempts"] == [{"model": "claude-opus-5-5", "error": "API 报错 400：nope"}]
    (e1, r1), (e2, r2) = seen["calls"]
    assert (e1, r1["model"]) == ("beta", "claude-opus-5-5")
    assert (e2, r2["model"]) == ("plain", "claude-sonnet-5-5")
    assert "betas" not in r2 and "fallbacks" not in r2
    assert r2["output_config"] == r1["output_config"] and r2["messages"] == r1["messages"]
    assert seen["closed"] == 2


@pytest.mark.parametrize("first, text", [
    (FakeMessage("{}", "refusal"), "拒绝"),
    (FakeMessage('{"report_type": "quart', "max_tokens"), "截断"),
    (FakeMessage("not json"), "不是 JSON"),
    (FakeMessage("[1, 2]"), "不是一个对象"),
])
def test_llm_bad_answers_are_retried_on_the_fallback(flash, monkeypatch, first, text):
    seen = fake_anthropic(monkeypatch, first,
                          FakeMessage(json.dumps(ANSWER), model="claude-sonnet-5-5"))
    _data, usage = asyncio.run(fs.llm_extract("NVDA", "N", "2026-11-17", "DOC"))
    assert len(seen["calls"]) == 2 and text in usage["attempts"][0]["error"]


def test_llm_both_models_failing_reports_both(flash, monkeypatch):
    import anthropic
    fake_anthropic(monkeypatch, api_error(anthropic.RateLimitError, 429),
                   FakeMessage("{}", "refusal"))
    with pytest.raises(fs.ExtractError) as e:
        asyncio.run(fs.llm_extract("NVDA", "N", "2026-11-17", "DOC"))
    assert str(e.value) == "claude-opus-5-5：被限流：nope；claude-sonnet-5-5：模型拒绝了这个请求"


def test_llm_errors_another_model_cannot_fix_are_not_retried(flash, monkeypatch):
    """key 不对、没权限、网络不通：换模型也是一样的结果，不白等第二次。"""
    import anthropic
    import httpx2
    for err, text in ((api_error(anthropic.AuthenticationError, 401), "API key 无效"),
                      (api_error(anthropic.PermissionDeniedError, 403), "没有权限"),
                      (anthropic.APIConnectionError(request=httpx2.Request("POST", "https://x")),
                       "连不上")):
        seen = fake_anthropic(monkeypatch, err, FakeMessage(json.dumps(ANSWER)))
        with pytest.raises(fs.ExtractError, match=text):
            asyncio.run(fs.llm_extract("NVDA", "N", "2026-11-17", "DOC"))
        assert len(seen["calls"]) == 1 and seen["closed"] == 1


@pytest.mark.parametrize("fallback", ["", "claude-opus-5-5"])
def test_llm_fallback_can_be_turned_off(flash, monkeypatch, fallback):
    import anthropic
    monkeypatch.setattr(fs, "FALLBACK_MODEL", fallback)      # 空 = 关掉；和首选相同 = 没有意义，也当关掉
    seen = fake_anthropic(monkeypatch, api_error(anthropic.InternalServerError, 500),
                          FakeMessage(json.dumps(ANSWER)))
    with pytest.raises(fs.ExtractError, match="^API 报错 500：nope$"):
        asyncio.run(fs.llm_extract("NVDA", "N", "2026-11-17", "DOC"))
    assert len(seen["calls"]) == 1


def test_card_says_which_model_extracted_after_a_fallback(flash, monkeypatch):
    import anthropic
    fake_edgar(monkeypatch)
    fake_anthropic(monkeypatch, api_error(anthropic.OverloadedError, 529),
                   FakeMessage(json.dumps(ANSWER), model="claude-sonnet-5-5"))
    rec = asyncio.run(fs.process("NVDA", 1, "N", filing(), push=False))
    assert rec["status"] == "complete" and rec["usage"]["model"] == "claude-sonnet-5-5"
    assert rec["judged"]["notes"][-1] == (
        "claude-opus-5-5 没成功（API 报错 529：nope），这一份是 claude-sonnet-5-5 抽的")


def test_llm_enabled_follows_env(flash, monkeypatch):
    assert fs.llm_enabled() is True
    monkeypatch.setenv("ANTHROPIC_API_KEY", "  ")
    assert fs.llm_enabled() is False


# ---------------------------------------------------------------- 心跳

def fake_heartbeat_service(monkeypatch, status=200, raises=None):
    import httpx
    hits = []

    def handler(request):
        hits.append(str(request.url))
        if raises:
            raise raises
        return httpx.Response(status)

    real = httpx.AsyncClient
    monkeypatch.setattr(fs.httpx, "AsyncClient",
                        lambda **kw: real(transport=httpx.MockTransport(handler), **kw))
    return hits


def test_heartbeat_pings_at_most_every_five_minutes(flash, monkeypatch):
    hits = fake_heartbeat_service(monkeypatch)
    assert asyncio.run(fs.ping_heartbeat(1000.0)) is False and hits == []      # 没配：什么都不做
    monkeypatch.setenv("FLASH_HEARTBEAT_URL", " https://hc-ping.com/abc ")
    assert asyncio.run(fs.ping_heartbeat(1000.0)) is True
    assert asyncio.run(fs.ping_heartbeat(1010.0)) is False                     # 10 秒一轮，不是每轮都报
    assert asyncio.run(fs.ping_heartbeat(1000.0 + fs.HEARTBEAT_SECONDS)) is True
    assert hits == ["https://hc-ping.com/abc"] * 2
    assert fs._heartbeat["last_ok"] and fs._heartbeat["error"] is None


@pytest.mark.parametrize("kw, text", [({"status": 503}, "503"),
                                      ({"raises": RuntimeError("dns")}, "dns")])
def test_heartbeat_failure_never_breaks_polling(flash, monkeypatch, kw, text):
    fake_heartbeat_service(monkeypatch, **kw)
    monkeypatch.setenv("FLASH_HEARTBEAT_URL", "https://hc-ping.com/abc")
    assert asyncio.run(fs.ping_heartbeat(1000.0)) is True                      # 试了，没成，不抛
    assert text in fs._heartbeat["error"] and fs._heartbeat["last_ok"] is None


def test_unhealthy_after_three_rounds_of_total_poll_failure(flash, monkeypatch):
    """SEC 把我们封了、或者容器断网：每一轮该读的全都读不成。连着三轮就不再报平安，
    让心跳服务去告警。只坏一家、或者偶尔一轮，不算。"""
    broken = {"NVDA", "GOOG", "TSM"}

    async def poll(client, ticker, now):
        if ticker in broken:
            raise RuntimeError("403 from SEC")
        return []

    async def no_snapshots(tickers):
        return 0

    fake_edgar(monkeypatch)
    monkeypatch.setattr(fs, "poll_ticker", poll)
    monkeypatch.setattr(fs, "snapshot_all", no_snapshots)
    fs._write_json(fs._seen_file(), {"NVDA": [], "GOOG": [], "TSM": []})
    t0 = et(2026, 11, 17, 16, 5).timestamp()
    for i in range(2):
        asyncio.run(fs.tick(t0 + i * 400))
        assert fs.healthy() is True                       # 两轮：可能只是抖了一下
    asyncio.run(fs.tick(t0 + 800))
    assert fs.healthy() is False and fs._status["poll_failures"] == 3
    broken.discard("NVDA")                                # 恢复一家就算通了
    asyncio.run(fs.tick(t0 + 1200))
    assert fs.healthy() is True and fs._status["poll_failures"] == 0
    asyncio.run(fs.tick(t0 + 1205))                       # 没有到点的公司：不算失败
    assert fs.healthy() is True


def test_watcher_pings_only_while_healthy(flash, monkeypatch):
    pings = []

    async def ping(now=None):
        pings.append(1)
        return True

    async def tick():
        return []

    async def run(seconds=0.05):
        task = fs.start_watcher()
        await asyncio.sleep(seconds)
        await fs.stop_watcher(task)

    monkeypatch.setattr(fs, "ping_heartbeat", ping)
    monkeypatch.setattr(fs, "tick", tick)
    monkeypatch.setattr(fs, "TICK_SECONDS", 0.005)
    asyncio.run(run())
    assert len(pings) >= 2

    pings.clear()
    fs._poll_failures[0] = fs.UNHEALTHY_ROUNDS            # 读不到 SEC：不报平安
    asyncio.run(run())
    assert pings == []

    fs._poll_failures[0] = 0

    async def boom():
        raise RuntimeError("disk full")

    monkeypatch.setattr(fs, "tick", boom)                 # 轮询本身在抛异常：也不报
    asyncio.run(run())
    assert pings == []


def test_status_reports_heartbeat_and_fallback(flash, monkeypatch):
    c = TestClient(app)
    st = c.get("/api/feed/flash").json()["status"]
    assert st["heartbeat"] == {"configured": False, "last_ok": None, "error": None}
    assert st["fallback_model"] == "claude-sonnet-5-5"
    monkeypatch.setenv("FLASH_HEARTBEAT_URL", "https://hc-ping.com/abc")
    monkeypatch.setattr(fs, "FALLBACK_MODEL", "")
    st = c.get("/api/feed/flash").json()["status"]
    assert st["heartbeat"]["configured"] is True and st["fallback_model"] == ""
    assert "hc-ping.com" not in json.dumps(st)            # 心跳地址本身是凭据，不出现在接口里


# ---------------------------------------------------------------- 接口

@pytest.fixture
def client(flash):
    return TestClient(app)


def test_flash_endpoints(flash, client, monkeypatch):
    assert client.get("/api/feed/flash").json()["items"] == []
    fake_edgar(monkeypatch)
    fake_llm(monkeypatch)
    older = filing("0001045810-26-000040", accepted="2026-08-26T20:21:19+00:00")
    asyncio.run(fs.process("NVDA", 1, "N", older, push=False))
    asyncio.run(fs.process("NVDA", 1, "N", filing(), push=False))
    data = client.get("/api/feed/flash").json()
    assert [r["accession"] for r in data["items"]] == [ACC, older["accession"]]      # 新的在前
    assert data["status"]["llm"] is True and data["status"]["model"] == "claude-opus-5-5"
    assert len(client.get("/api/feed/flash?limit=1").json()["items"]) == 1
    assert client.get(f"/api/feed/flash/{ACC}").json()["ticker"] == "NVDA"
    assert client.get("/api/feed/flash/0001045810-26-999999").status_code == 404
    assert client.get("/api/feed/flash/..%2F..%2Fseen").status_code == 404           # 不是 accession 的样子


def test_retry_regenerates_without_second_event(flash, client, monkeypatch):
    fake_edgar(monkeypatch)
    fake_llm(monkeypatch, error=fs.ExtractError("API 报错 529"))
    asyncio.run(fs.process("NVDA", 1045810, "NVIDIA CORP", filing(), push=False))
    assert client.post(f"/api/feed/flash/{ACC}/retry", json={}).status_code == 400    # 没带自定义头
    calls = fake_llm(monkeypatch)
    phone = Phone()
    add_sub(phone, topics=("earnings",))
    pushes = push_service(monkeypatch, [phone])
    r = client.post(f"/api/feed/flash/{ACC}/retry", json={}, headers=HDR)
    assert r.status_code == 200 and r.json()["status"] == "complete"
    assert calls[0][:2] == ("NVDA", "NVIDIA CORP")
    assert fs.load_record(ACC)["status"] == "complete"
    assert len(feed.load_events()) == 1 and pushes == []            # 动态不重复，也不再推一次
    assert client.post("/api/feed/flash/0001045810-26-999999/retry", json={},
                       headers=HDR).status_code == 404
    fs._write_json(fs._record_file(ACC), {**fs.load_record(ACC), "status": "processing"})
    assert client.post(f"/api/feed/flash/{ACC}/retry", json={}, headers=HDR).status_code == 409


def test_flash_endpoints_behind_token(flash, client, monkeypatch):
    monkeypatch.setattr(feed, "TOKEN", "t")
    assert client.get("/api/feed/flash").status_code == 401
    assert client.get(f"/api/feed/flash/{ACC}").status_code == 401
    assert client.post(f"/api/feed/flash/{ACC}/retry", json={}, headers=HDR).status_code == 401


def test_earnings_topic_is_on_by_default(flash, client):
    topics = {t["id"]: t["default"] for t in client.get("/api/push/config").json()["topics"]}
    assert topics["earnings"] is True and topics["open"] is False
