# -*- coding: utf-8 -*-
"""财报速看的后台（app/mobile/earnings.py）：盯谁、怎么发现新文件、一份文件从头到尾怎么走、
给 app 的接口、推送。

EDGAR、yfinance、模型全部顶替掉，不联网。模型那一步只验证「送去的是什么」和「回来的各种情况
怎么处理」——回答对不对由 test_earnings_extract.py 管，各家模型的请求长什么样由 test_llm.py 管。
假 scanner 目录和用户库沿用 test_mobile_service 的 env（名单是 AAA、BBB、IDX）。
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

from app.core import edgar
from app.core import llm
from app.mobile import earnings as me
from app.mobile import store
from app.services import earnings_extract as fx
from tests.core.test_llm import LLM_VARS
from tests.mobile.test_mobile_push import TOKEN_A, TOKEN_B, FakeExpo
from tests.mobile.test_mobile_service import _res, _write_scan, env  # noqa: F401 —— env 是 fixture

ET = ZoneInfo("America/New_York")
ACC = "0000000001-26-000088"
ACCEPTED = "2026-11-17T21:20:51+00:00"
HTML = """<html><body>
<p>ACME reported revenue of $57.0 billion. GAAP and non-GAAP earnings per diluted share were $2.70 and $2.68.</p>
<p>Data center revenue grew 66% from a year ago.</p>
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
    "guidance": [], "highlights": [],
    "points": [{"text": "数据中心营收同比增长 66%",
                "quote": "Data center revenue grew 66% from a year ago."},
               {"text": "管理层说需求强劲", "quote": "Demand is off the charts."}],     # 原文没有：丢
    "summary": "摘要。",
}


@pytest.fixture
def earn(env, tmp_path, monkeypatch):  # noqa: F811
    client, login, sdir = env
    monkeypatch.setattr(me, "DIR", tmp_path / "jobs" / "earnings")
    monkeypatch.setattr(edgar, "REQUEST_GAP", 0)
    monkeypatch.setenv("SEC_EMAIL", "t@example.com")
    for name in (*LLM_VARS, "MOBILE_EARNINGS", "MOBILE_EARNINGS_BACKFILL",
                 "MOBILE_EARNINGS_TICKERS", "MOBILE_EARNINGS_HEARTBEAT_URL", "MOBILE_PUSH",
                 "MOBILE_DEFAULT_TICKERS"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("LLM_API_KEY", "test-key")           # 配了模型（默认算 Claude）；调用是假的
    monkeypatch.setenv("LLM_PROVIDER", "anthropic")
    for d in (me._next_poll, me._status, me._direct_sent):
        d.clear()
    me._unsupported.clear()
    me._tasks.clear()
    me._running.clear()
    me._sem[0] = None
    me._tenq_sem[0] = None
    me._snapshot_day[0] = ""
    me._roster_cache[:] = [0.0, [], {}]
    me._index_cache[:] = [None, None, []]
    me._heartbeat.update(at=0.0, last_ok=None, error=None)
    me._poll_failures[0] = 0
    return client, login, sdir


def et(y, mo, d, h, mi=0):
    return datetime(y, mo, d, h, mi, tzinfo=ET)


def utc(text):
    return datetime.fromisoformat(text).replace(tzinfo=timezone.utc)


def filing(acc=ACC, accepted=ACCEPTED, form="8-K", items="2.02,9.01"):
    return {"accession": acc, "form": form, "items": items, "filed": accepted[:10],
            "primary": "aaa-20261117.htm", "accepted_at": accepted}


def subs(*rows):
    """submissions JSON 的样子：recent 下面是一组等长的数组。"""
    keys = ("accessionNumber", "form", "items", "filingDate", "primaryDocument",
            "acceptanceDateTime")
    return {"name": "TRIPLE A CORP", "filings": {"recent": {k: [r[i] for r in rows]
                                                             for i, k in enumerate(keys)}}}


def row(acc, form="8-K", items="2.02,9.01", accepted="2026-11-17T21:20:51.000Z"):
    return (acc, form, items, accepted[:10], "primary.htm", accepted)


def fake_edgar(monkeypatch, html=HTML, exhibit="q3fy27pr.htm", submissions=None):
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

    async def release(client, cik, accession, primary, *, waits=None):
        if exhibit is None:
            return None
        url = edgar.DOC_URL.format(cik=cik, acc=accession.replace("-", ""), doc=exhibit)
        return url, exhibit, (await client.get(url)).content

    async def subs_for(client, ticker):
        return 1, submissions

    monkeypatch.setattr(edgar, "_client", lambda email: Client())
    monkeypatch.setattr(edgar, "_8k_release", release)
    if submissions is not None:
        monkeypatch.setattr(edgar, "_submissions", subs_for)
    return Client


def fake_llm(monkeypatch, answer=ANSWER, error=None):
    calls = []

    async def fill(system, user, schema, *, name="result"):
        calls.append({"system": system, "user": user, "schema": schema, "name": name})
        if error:
            raise error
        return json.loads(json.dumps(answer)), {
            "provider": "anthropic", "model": "m", "input_tokens": 1, "output_tokens": 2,
            "attempts": []}

    monkeypatch.setattr(llm, "fill", fill)
    return calls


def snapshot(ticker="AAA", taken="2026-11-17T17:00:00+00:00", **quarter):
    q = {"eps_avg": 2.525, "eps_year_ago": 1.27, "rev_avg": 55.0e9, "rev_year_ago": 47.505e9,
         "eps_analysts": 41, "rev_analysts": 40}
    q.update(quarter)
    return {"ticker": ticker, "taken_at": taken, "source": "yfinance", "quarter": q,
            "next_quarter": {"rev_avg": 60e9}, "history": [], "earnings_date": None}


def run_one(ticker="AAA", acc=ACC, accepted=ACCEPTED, push=False):
    return asyncio.run(me.process(ticker, 1, "TRIPLE A CORP", filing(acc, accepted), push=push))


# ---------------------------------------------------------------- 盯谁、盯多紧

def test_roster_merges_defaults_toml_and_users_lists(earn, monkeypatch):
    client, login, _ = earn
    assert me.roster() == ["AAA", "BBB", "IDX"]                    # 没人改过名单：watchlist.toml
    client.put("/api/m/me/watchlist", json={"tickers": ["ZZZ", "AAA"]}, headers=login("a"))
    assert me.roster() == ["AAA", "BBB", "IDX", "ZZZ"]             # 用户自己加的也盯
    monkeypatch.setenv("MOBILE_DEFAULT_TICKERS", "MMM,AAA")
    assert me.roster() == ["MMM", "AAA", "BBB", "IDX", "ZZZ"]      # 手机默认名单排最前
    monkeypatch.setattr(me, "MAX_TICKERS", 2)
    assert me.roster() == ["MMM", "AAA"]
    monkeypatch.setenv("MOBILE_EARNINGS_TICKERS", " nvda, msft ,")
    assert me.roster() == ["NVDA", "MSFT"]                         # 整个覆盖


def test_calendar_and_hot_tickers(earn):
    _, _, sdir = earn
    _write_scan(sdir, [_res("AAA", "UPTREND", 1.0, earnings=""),
                       _res("BBB", "UPTREND", 1.0, earnings="2027-02-04"),
                       _res("IDX", "UPTREND", 1.0, earnings="soon")])
    me.save_snapshot({**snapshot("AAA"), "earnings_date": "2026-11-17"})
    cal = me.earnings_calendar(me.Shared(), ["AAA", "BBB", "IDX"])
    assert cal == {"BBB": "2027-02-04", "AAA": "2026-11-17"}        # 扫描器没有的用快照补
    assert me.hot_tickers(et(2026, 11, 17, 16), cal) == {"AAA"}
    assert me.hot_tickers(et(2026, 11, 16, 16), cal) == {"AAA"}     # 前一天就开始盯紧
    assert me.hot_tickers(et(2026, 11, 18, 7), cal) == {"AAA"}      # 后一天早上还在盯
    assert me.hot_tickers(et(2026, 11, 19, 7), cal) == set()


@pytest.mark.parametrize("when, hot, expected", [
    (et(2026, 11, 17, 16, 5), True, 10),          # 周二盘后窗口，今天出财报
    (et(2026, 11, 17, 16, 5), False, 300),
    (et(2026, 11, 17, 7, 3), True, 10),           # 盘前窗口
    (et(2026, 11, 17, 18, 29), True, 10),
    (et(2026, 11, 17, 18, 30), True, 300),        # 窗口外
    (et(2026, 11, 17, 12, 0), False, 1800),
    (et(2026, 11, 17, 5, 59), True, None),        # EDGAR 06:00 才开门
    (et(2026, 11, 17, 22, 0), True, None),
    (et(2026, 11, 21, 16, 5), True, None),        # 周六
    (et(2026, 7, 21, 16, 5), True, 10),           # 夏令时：按美东钟面，不用管 UTC 差几小时
])
def test_poll_interval(when, hot, expected):
    assert me.poll_interval(when, hot) == expected


# ---------------------------------------------------------------- 发现新文件

def test_earnings_filings_picks_2_02_only():
    s = subs(row("0000000001-26-000090", "10-Q", ""),
             row("0000000001-26-000088", accepted="2026-11-17T21:20:51.000Z"),
             row("0000000001-26-000070", "8-K", "5.02"),
             row("0000000001-26-000060", "6-K", "2.02"),
             row("0000000001-26-000050", "8-K/A", "2.02", "2026-08-27T20:00:00.000Z"),
             row("not-an-accession", accepted="2026-08-26T20:21:19.000Z"),
             row("0000000001-26-000040", accepted="2026-08-26T20:21:19.000Z"))
    got = me.earnings_filings(s)
    assert [f["accession"] for f in got] == ["0000000001-26-000088", "0000000001-26-000050",
                                             "0000000001-26-000040"]
    assert got[0]["accepted_at"] == "2026-11-17T21:20:51+00:00" and got[1]["form"] == "8-K/A"
    assert me.earnings_filings({}) == [] and me.earnings_filings({"filings": {"recent": {}}}) == []


def test_new_filings_first_sight_only_marks_seen(earn, monkeypatch):
    a, b, c = (filing(f"0000000001-26-00000{i}") for i in (3, 2, 1))
    assert me.new_filings("AAA", [a, b, c]) == []              # 第一次见：都记成见过，不处理旧的
    assert me.new_filings("AAA", [a, b, c]) == []
    d = filing("0000000001-26-000004")
    assert me.new_filings("AAA", [d, a, b, c]) == [d]          # 之后只要新的
    monkeypatch.setenv("MOBILE_EARNINGS_BACKFILL", "1")
    assert me.new_filings("BBB", [a, b, c]) == [a]             # 开了补录：第一次见补最新一份
    assert me.new_filings("BBB", [a, b, c]) == []


def test_poll_ticker_starts_processing(earn, monkeypatch):
    done = []
    state = {"rows": [row("0000000001-26-000001", accepted="2026-08-26T20:21:19.000Z")]}

    async def submissions(client, ticker):
        return 1, subs(*state["rows"])

    async def process(ticker, cik, company, f, *, push):
        done.append((ticker, cik, company, f["accession"], push))

    monkeypatch.setattr(edgar, "_submissions", submissions)
    monkeypatch.setattr(me, "process", process)

    async def run(now):
        found = await me.poll_ticker(None, "AAA", now)
        await asyncio.gather(*me._tasks)
        return found

    accepted = utc("2026-11-17T21:20:51").timestamp()
    assert asyncio.run(run(accepted - 60)) == [] and done == []          # 第一次见：只记账
    state["rows"].insert(0, row(ACC))
    assert [f["accession"] for f in asyncio.run(run(accepted + 30))] == [ACC]
    assert done == [("AAA", 1, "TRIPLE A CORP", ACC, True)]              # 刚到：推
    state["rows"].insert(0, row("0000000001-26-000099", accepted="2026-11-18T21:00:00.000Z"))
    asyncio.run(run(accepted + 3 * 86400))
    assert done[-1][-2:] == ("0000000001-26-000099", False)              # 隔了两天才发现：不推

    # 开着补录、第一次见到一家公司：拿出来补的那份再新也不推
    monkeypatch.setenv("MOBILE_EARNINGS_BACKFILL", "1")
    done.clear()
    state["rows"] = [row("0000000002-26-000007", accepted="2026-11-17T21:20:51.000Z")]
    found = asyncio.run(_poll_new("BBB", accepted + 30))
    assert [f["accession"] for f in found] == ["0000000002-26-000007"]
    assert done == [("BBB", 1, "TRIPLE A CORP", "0000000002-26-000007", False)]


async def _poll_new(ticker, now):
    found = await me.poll_ticker(None, ticker, now)
    await asyncio.gather(*me._tasks)
    return found


# ---------------------------------------------------------------- 一致预期快照

def test_consensus_for_uses_last_snapshot_before_the_filing(earn):
    for taken in ("2026-11-14T17:00:00+00:00", "2026-11-17T17:00:00+00:00",
                  "2026-11-18T17:00:00+00:00"):          # 最后一份是财报出来之后的：不能用
        me.save_snapshot(snapshot(taken=taken))
    got = me.consensus_for("AAA", ACCEPTED)
    assert got["taken_at"] == "2026-11-17T17:00:00+00:00"
    assert me.consensus_for("BBB", ACCEPTED) is None


def test_consensus_falls_back_to_after_the_fact_row(earn):
    """财报之前没存过预期（刚部署、手动跑旧的）。用 Yahoo 事后登记的那一行（只有 EPS），并且说清楚。"""
    me.save_snapshot({**snapshot(taken="2026-11-29T00:00:00+00:00"), "history": [
        {"date": "2026-11-17", "eps_estimate": 2.47, "eps_reported": 2.68},
        {"date": "2026-08-26", "eps_estimate": 2.09, "eps_reported": 2.22}]})
    got = me.consensus_for("AAA", ACCEPTED)
    assert got["taken_at"] is None and "事后" in got["note"]
    assert got["quarter"] == {"eps_avg": 2.47, "eps_reported": 2.68}
    assert me.consensus_for("AAA", "2026-05-20T20:21:19+00:00") is None      # 那一季不在表里
    # 太旧的快照（Yahoo 的当季早就不是这一季了）也不用
    me.save_snapshot(snapshot("BBB", taken="2026-10-01T00:00:00+00:00"))
    assert me.consensus_for("BBB", "2026-10-28T20:01:33+00:00") is None


def test_snapshot_due(earn):
    tickers = ["AAA"]
    assert me.snapshot_due(et(2026, 11, 21, 3), tickers) is True       # 一份都没有：周六凌晨也立刻存
    me.save_snapshot(snapshot())
    assert me.snapshot_due(et(2026, 11, 17, 11, 59), tickers) is False
    assert me.snapshot_due(et(2026, 11, 17, 12, 0), tickers) is True
    assert me.snapshot_due(et(2026, 11, 21, 12, 0), tickers) is False  # 周末不存
    me._snapshot_day[0] = "2026-11-17"
    assert me.snapshot_due(et(2026, 11, 17, 15), tickers) is False     # 今天存过了


def test_take_snapshot_reads_yfinance_frames(earn, monkeypatch):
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
    snap = me.take_snapshot("AAA")
    assert snap["quarter"]["eps_avg"] == 2.88 and snap["quarter"]["rev_year_ago"] == 68.1e9
    assert snap["next_quarter"]["eps_year_ago"] is None            # NaN 不落盘
    assert snap["earnings_date"] == "2099-02-24"                   # 最近的那个未来日期
    assert snap["history"][0] == {"date": "2026-11-17", "eps_estimate": 2.47, "eps_reported": 2.68}
    json.dumps(snap)                                               # 能存成 JSON

    class Empty(Ticker):
        earnings_estimate = pd.DataFrame()
        revenue_estimate = pd.DataFrame()
    monkeypatch.setitem(sys.modules, "yfinance", types.SimpleNamespace(Ticker=Empty))
    assert me.take_snapshot("XXXX") is None                        # 没有预期的票不存空快照


# ---------------------------------------------------------------- 处理一份

def test_process_complete_record(earn, monkeypatch):
    client = fake_edgar(monkeypatch)
    calls = fake_llm(monkeypatch)
    me.save_snapshot(snapshot())

    rec = run_one()

    assert rec["status"] == "complete" and rec["error"] is None
    assert rec["extraction"]["revenue"]["value"] == 57_006_000_000
    assert rec["extraction"]["eps_gaap"] is None                              # 编的那个被丢了
    assert {"field": "本期 GAAP 摊薄 EPS", "reason": "原文片段里没有 9.99"} in rec["dropped"]
    assert [p["text"] for p in rec["extraction"]["points"]] == ["数据中心营收同比增长 66%"]
    assert rec["judged"]["revenue"]["verdict"] == "beat"
    assert rec["judged"]["eps"]["basis"] == "non_gaap" and rec["judged"]["eps"]["verdict"] == "beat"
    assert rec["title"] == "AAA Q3 FY2027 财报" and "超预期" in rec["body"]
    assert rec["urls"]["exhibit"].endswith("/000000000126000088/q3fy27pr.htm")
    assert "/000000000126000088/0000000001-26-000088-index.htm" in rec["urls"]["index"]
    assert client.urls == [rec["urls"]["exhibit"]]
    # 送给模型的：固定的系统提示词和表格定义 + 转成文字的新闻稿
    assert len(calls) == 1 and calls[0]["system"] == fx.SYSTEM_PROMPT
    assert calls[0]["schema"] is fx.SCHEMA and calls[0]["name"] == "earnings_brief"
    assert "Revenue | $57,006 | $47,505" in calls[0]["user"] and "TRIPLE A CORP" in calls[0]["user"]
    assert rec["usage"]["provider"] == "anthropic"
    assert rec["consensus"]["taken_at"] == "2026-11-17T17:00:00+00:00"
    assert me.load_record(ACC) == rec                                         # 落盘的就是返回的
    assert me.latest_record("AAA") == rec and me.latest_record("BBB") is None


def test_process_without_consensus_lists_actuals_only(earn, monkeypatch):
    fake_edgar(monkeypatch)
    fake_llm(monkeypatch)
    rec = run_one()
    assert rec["status"] == "complete" and rec["consensus"] is None
    assert rec["judged"]["revenue"]["verdict"] is None and rec["judged"]["eps"]["verdict"] is None
    rows = {r["key"]: r for r in me.public(rec)["rows"]}
    assert rows["revenue"]["actual"] == "$57.01B" and rows["revenue"]["expected"] is None


@pytest.mark.parametrize("setup, status, text", [
    ("no_model", "no_llm", "还没抽出来"),
    ("no_exhibit", "no_exhibit", "没找到新闻稿"),
    ("image_only", "no_text", "图片"),
    ("huge", "too_long", "太长"),
])
def test_process_degrades_but_still_reports(earn, monkeypatch, setup, status, text):
    """抽不出数字的几种情况：照样存一份，标题正文里是事先存好的预期和原因。"""
    html = {"image_only": "<html><body><img src='a.jpg'></body></html>",
            "huge": "<p>" + "x " * (fx.MAX_DOC_CHARS // 2 + 10) + "</p>"}.get(setup, HTML)
    fake_edgar(monkeypatch, html=html, exhibit=None if setup == "no_exhibit" else "pr.htm")
    calls = fake_llm(monkeypatch)
    if setup == "no_model":
        monkeypatch.delenv("LLM_API_KEY")
        monkeypatch.delenv("LLM_PROVIDER")
    me.save_snapshot(snapshot())
    rec = run_one()
    assert rec["status"] == status and calls == []
    assert rec["title"] == "AAA 业绩已公布"
    assert "预期营收 $55.00B" in rec["body"] and "预期 EPS 2.52" in rec["body"] and text in rec["body"]
    pub = me.public(rec)
    assert pub["rows"] == [] and pub["summary"] is None and pub["status"] == status
    assert pub["consensus_at"] == "2026-11-17T17:00:00+00:00"


def test_process_llm_failure_is_recorded_not_raised(earn, monkeypatch):
    fake_edgar(monkeypatch)
    fake_llm(monkeypatch, error=llm.LLMError("模型服务报错 529：Overloaded"))
    rec = run_one()
    assert rec["status"] == "failed" and rec["error"] == "模型服务报错 529：Overloaded"
    assert rec["title"] == "AAA 业绩已公布" and "没抽出来" in rec["body"]
    assert "529" not in json.dumps(me.public(rec), ensure_ascii=False)      # 报错细节只给管理页
    fake_llm(monkeypatch, error=RuntimeError("boom"))
    assert run_one()["error"] == "RuntimeError: boom"                # 意料之外的异常带上类名


def test_process_survives_a_garbage_answer(earn, monkeypatch):
    """模型按格式回了，但里面是乱的（开源模型常见）：能用的留下，不能用的丢，不算失败。"""
    fake_edgar(monkeypatch)
    fake_llm(monkeypatch, answer={"revenue": "57 billion", "points": "none", "guidance": None,
                                  "eps_non_gaap": {"raw": "2.68", "scale": "units",
                                                   "quote": "Diluted EPS non-GAAP | $2.68 | $1.27"}})
    rec = run_one()
    assert rec["status"] == "complete"
    assert rec["extraction"]["revenue"] is None and rec["extraction"]["eps_non_gaap"]["value"] == 2.68
    assert me.public(rec)["points"] == []


def test_many_filings_at_once_all_finish(earn, monkeypatch):
    """财报季 16:05 会同时到好几家：并发上限是 3，但每一份都得处理完。"""
    fake_edgar(monkeypatch)
    running = {"now": 0, "peak": 0}

    async def slow(system, user, schema, *, name="result"):
        running["now"] += 1
        running["peak"] = max(running["peak"], running["now"])
        await asyncio.sleep(0.01)
        running["now"] -= 1
        return json.loads(json.dumps(ANSWER)), {}

    monkeypatch.setattr(llm, "fill", slow)

    async def run():
        return await asyncio.gather(*(
            me.process(f"T{i}", i, "C", filing(f"0000000001-26-00000{i}"), push=False)
            for i in range(7)))

    recs = asyncio.run(run())
    assert [r["status"] for r in recs] == ["complete"] * 7
    assert running["peak"] == me.MAX_PARALLEL
    assert len(me.list_records()) == 7


def test_index_rereads_only_when_files_change(earn, monkeypatch):
    fake_edgar(monkeypatch)
    fake_llm(monkeypatch)
    assert me.index() == []                                          # 文件夹还不存在
    run_one()
    assert [r["accession"] for r in me.index()] == [ACC]
    reads = []
    real = me._read_json
    monkeypatch.setattr(me, "_read_json", lambda path, default: reads.append(path) or real(path, default))
    assert [r["accession"] for r in me.index()] == [ACC] and reads == []      # 没变化：用缓存
    assert me.index()[0].keys() == set(me._INDEX_KEYS)
    run_one("BBB", "0000000001-26-000099", "2026-11-18T21:00:00+00:00")
    reads.clear()
    assert [r["ticker"] for r in me.index()] == ["BBB", "AAA"] and len(reads) == 2   # 新的在前


async def _recover(now=None):
    n = await me.recover(now)
    await asyncio.gather(*list(me._tasks))
    return n


def _interrupted(acc=ACC, *, minutes=2, restarts=0, **over):
    """处理到一半被杀的样子：盘上那份停在 processing。"""
    accepted = (datetime.now(timezone.utc) - timedelta(minutes=minutes)).isoformat()
    rec = {**me._stub("AAA", 1, "TRIPLE A CORP", filing(acc, accepted), push=True, restarts=restarts),
           **over}
    me._write_json(me._record_file(acc), rec)
    return rec


def test_restart_in_the_middle_finishes_the_job_and_still_pushes(phones):
    client, a, b, expo = phones
    _interrupted()
    assert asyncio.run(_recover()) == {"restarted": 1, "failed": 0, "queued": 0}
    rec = me.load_record(ACC)
    assert rec["status"] == "complete" and rec["restarts"] == 1
    assert _flush(expo) == 1 and expo.sent[0]["title"] == "AAA Q3 FY2027 财报"
    assert asyncio.run(_recover()) == {"restarted": 0, "failed": 0, "queued": 0}      # 再启动没事可做


def test_restart_gives_up_after_one_more_try(phones):
    """正是这份文件把容器撑爆内存的话，不能每次启动都再来一遍。"""
    client, a, b, expo = phones
    me.save_snapshot(snapshot(taken=(datetime.now(timezone.utc) - timedelta(hours=3)).isoformat()))
    _interrupted(restarts=me.MAX_RESTARTS)
    assert asyncio.run(_recover()) == {"restarted": 0, "failed": 1, "queued": 0}
    rec = me.load_record(ACC)
    assert rec["status"] == "failed" and "重启" in rec["error"]
    assert _flush(expo) == 1 and "预期营收 $55.00B" in expo.sent[0]["body"]      # 至少让人知道业绩出了


def test_restart_does_not_push_old_filings_or_backfills(phones):
    client, a, b, expo = phones
    _interrupted(minutes=7 * 60)
    _interrupted("0000000001-26-000099", push=False)
    assert asyncio.run(_recover())["restarted"] == 2
    assert me.load_record(ACC)["status"] == "complete" and store.pending_briefs() == []


def test_restart_between_saving_and_queueing_still_pushes(phones, monkeypatch):
    client, a, b, expo = phones
    real = me.enqueue

    async def killed(rec):
        raise asyncio.CancelledError
    monkeypatch.setattr(me, "enqueue", killed)
    now = datetime.now(timezone.utc).isoformat()
    with pytest.raises(asyncio.CancelledError):
        run_one(accepted=now, push=True)
    assert me.load_record(ACC)["status"] == "complete" and store.pending_briefs() == []
    monkeypatch.setattr(me, "enqueue", real)
    assert asyncio.run(_recover())["queued"] == 1
    assert _flush(expo) == 1 and asyncio.run(_recover())["queued"] == 0


def test_recover_leaves_running_and_finished_records_alone(earn):
    _interrupted()
    me._running.add(ACC)
    assert asyncio.run(_recover()) == {"restarted": 0, "failed": 0, "queued": 0}
    me._running.clear()
    old = _interrupted(status="complete")          # 这个功能之前的记录：没有 push 这一项
    for k in ("push", "queued", "restarts", "tickers"):
        old.pop(k)
    me._write_json(me._record_file(ACC), old)
    assert asyncio.run(_recover()) == {"restarted": 0, "failed": 0, "queued": 0}
    old.update(status="processing")
    old.pop("primary")                             # 缺了重来要用的东西：标成失败，不抛
    me._write_json(me._record_file(ACC), old)
    assert asyncio.run(_recover())["failed"] == 1


def test_record_is_written_before_the_filing_counts_as_seen(earn, monkeypatch):
    """死在两步中间：下次启动要么重新发现它，要么有记录可以接着做。"""
    fake_edgar(monkeypatch, submissions=subs(row(ACC)))
    me._write_json(me._seen_file(), {"AAA": []})
    real = me._write_json

    def write(path, data):
        if path == me._seen_file():
            raise RuntimeError("killed")
        real(path, data)
    monkeypatch.setattr(me, "_write_json", write)
    with pytest.raises(RuntimeError):
        asyncio.run(me.poll_ticker(None, "AAA", utc("2026-11-17T21:21:00").timestamp()))
    rec = me.load_record(ACC)
    assert rec["status"] == "processing" and rec["push"] is True


# ---------------------------------------------------------------- 一家公司两个代码

def _dual(monkeypatch, client, headers, names=("AAA", "AAL")):
    """AAL 是 AAA 那家公司的另一类股：同一个 CIK，申报列表一模一样。"""
    calls = fake_llm(monkeypatch)
    fake_edgar(monkeypatch, submissions=subs(row(ACC)))
    me._write_json(me._seen_file(), {n: [] for n in names})
    return calls


async def _poll_both(now, *names):
    for n in names:
        await me.poll_ticker(None, n, now)
    await asyncio.gather(*list(me._tasks))


NOW = utc("2026-11-17T21:21:00")


def test_two_share_classes_share_one_brief(phones, monkeypatch):
    client, a, b, expo = phones
    client.put("/api/m/me/watchlist", json={"tickers": ["AAL", "AAA"]}, headers=a)      # 两个都关注
    client.put("/api/m/me/watchlist", json={"tickers": ["AAL"]}, headers=b)             # 只关注 AAL
    calls = _dual(monkeypatch, client, a)
    asyncio.run(_poll_both(NOW.timestamp(), "AAA", "AAL"))
    assert len(calls) == 1 and me.load_record(ACC)["tickers"] == ["AAA", "AAL"]
    assert len(store.pending_briefs()) == 2
    assert _flush(expo) == 2                                       # 一人一条
    for m in expo.sent:                                            # 用各自名单里的那个代码
        assert m["title"] == "AAL Q3 FY2027 财报" and m["data"]["url"] == "/ticker/AAL"
    for ticker in ("AAA", "AAL"):
        card = client.get(f"/api/m/earnings/{ticker}", headers=a).json()["brief"]
        assert card["ticker"] == ticker and card["title"] == f"{ticker} Q3 FY2027 财报"
    assert [i["ticker"] for i in me.feed_items(["AAL", "AAA"], NOW.timestamp())] == ["AAL"]


def test_second_ticker_found_later_only_reaches_people_not_told_yet(phones, monkeypatch):
    """AAL 过几分钟才轮到读：不再调模型；只看 AAL 的人补一条，已经收到的不再收。"""
    client, a, b, expo = phones
    client.put("/api/m/me/watchlist", json={"tickers": ["AAA", "AAL"]}, headers=a)
    client.put("/api/m/me/watchlist", json={"tickers": ["AAL"]}, headers=b)
    calls = _dual(monkeypatch, client, a)
    asyncio.run(_poll_both(NOW.timestamp(), "AAA"))
    assert _flush(expo) == 1 and expo.sent[0]["to"] == TOKEN_A
    asyncio.run(_poll_both(NOW.timestamp() + 240, "AAL"))
    assert _flush(expo) == 1 and expo.sent[-1]["to"] == TOKEN_B and len(calls) == 1
    assert expo.sent[-1]["title"].startswith("AAL ")


def test_a_ticker_added_later_gets_the_card_without_a_push(phones, monkeypatch):
    client, a, b, expo = phones
    calls = _dual(monkeypatch, client, a, names=("AAA",))
    asyncio.run(_poll_both(NOW.timestamp(), "AAA"))
    _flush(expo)
    client.put("/api/m/me/watchlist", json={"tickers": ["AAL"]}, headers=b)
    asyncio.run(_poll_both(NOW.timestamp() + 600, "AAL"))          # 第一次见 AAL：不推
    assert store.pending_briefs() == [] and len(calls) == 1
    assert client.get("/api/m/earnings/AAL", headers=b).json()["brief"]["status"] == "complete"


# ---------------------------------------------------------------- 不完整的不盖掉完整的

def test_failed_rerun_keeps_the_complete_brief(earn, monkeypatch):
    fake_edgar(monkeypatch)
    fake_llm(monkeypatch)
    good = run_one()
    fake_llm(monkeypatch, error=llm.LLMError("额度用完了"))
    assert run_one()["status"] == "failed"                          # 管理员看得到这次没成
    rec = me.load_record(ACC)
    assert rec["status"] == "complete" and rec["body"] == good["body"]
    assert "额度用完了" in me._admin_row(rec)["error"] and "留着原来" in me._admin_row(rec)["error"]
    fake_llm(monkeypatch)
    run_one()
    assert me._admin_row(me.load_record(ACC))["error"] is None      # 重跑成功了，那句就没了


def test_amendment_without_exhibit_does_not_replace_the_card(earn, monkeypatch):
    fake_edgar(monkeypatch)
    fake_llm(monkeypatch)
    run_one()
    fake_edgar(monkeypatch, exhibit=None)
    amend = filing("0000000001-26-000090", "2026-11-19T21:00:00+00:00", form="8-K/A")
    asyncio.run(me.process("AAA", 1, "C", amend, push=False))
    assert me.latest_record("AAA")["accession"] == ACC
    later = filing("0000000001-26-000091", "2026-12-15T21:00:00+00:00", form="8-K/A")
    asyncio.run(me.process("AAA", 1, "C", later, push=False))
    assert me.latest_record("AAA")["accession"] == "0000000001-26-000091"      # 隔太久的不顶


def test_results_that_failed_are_not_hidden_behind_a_preannouncement(earn, monkeypatch):
    fake_edgar(monkeypatch)
    fake_llm(monkeypatch, {**ANSWER, "report_type": "preliminary_results"})
    run_one()
    fake_llm(monkeypatch, error=llm.LLMError("x"))
    run_one(acc="0000000001-26-000090", accepted="2026-11-24T21:00:00+00:00")
    assert me.latest_record("AAA")["status"] == "failed"


def test_no_blank_push_while_a_rerun_is_going(phones):
    client, a, b, expo = phones
    run_one(push=True)
    rec = me.load_record(ACC)
    me._write_json(me._record_file(ACC), {**rec, "status": "processing", "title": None, "body": None})
    assert _flush(expo) == 0 and len(store.pending_briefs()) == 1       # 等它出结果
    me._write_json(me._record_file(ACC), rec)
    assert _flush(expo) == 1 and expo.sent[0]["body"] == rec["body"]


def test_sec_hiccup_while_fetching_is_retried(earn, monkeypatch):
    """16:05 SEC 正忙：断一次就放弃的话，这份速看再也不会有数字。"""
    import httpx
    fake_llm(monkeypatch)
    monkeypatch.setattr(me, "FETCH_WAITS", (0, 0, 0))
    page = ('<table><tr><td>2</td><td>PR</td><td><a href="/x/pr.htm">pr.htm</a></td>'
            "<td>EX-99.1</td><td>9</td></tr></table>")
    state = {"n": 0, "down": 2}

    def handler(req):
        state["n"] += 1
        if state["n"] <= state["down"]:
            return httpx.Response(503)
        return httpx.Response(200, text=page if str(req.url).endswith("-index.htm") else HTML)
    monkeypatch.setattr(edgar, "_client",
                        lambda email: httpx.AsyncClient(transport=httpx.MockTransport(handler)))
    assert run_one()["status"] == "complete"
    # 等重试的时候不占名额：别家照常处理
    order = []

    async def nap(seconds):
        order.append(me._sem[0]._value)
    monkeypatch.setattr(me, "FETCH_WAITS", (1, 1, 1))
    monkeypatch.setattr(me.asyncio, "sleep", nap)
    state.update(n=0)
    assert run_one("CCC", "0000000001-26-000078")["status"] == "complete"
    assert order and set(order) == {me.MAX_PARALLEL}
    # 一直取不到：说「没抽出来」，不说「没找到附件」
    state.update(n=0, down=999)
    rec = run_one("BBB", "0000000001-26-000077")
    assert rec["status"] == "failed" and "503" in rec["error"] and "没找到" not in rec["body"]


def test_run_latest_takes_a_snapshot_first(earn, monkeypatch):
    fake_edgar(monkeypatch, submissions=subs(row(ACC), row("0000000001-26-000001",
                                                            accepted="2026-08-26T20:21:19.000Z")))
    fake_llm(monkeypatch)
    taken = []

    def take(ticker):
        taken.append(ticker)
        return {**snapshot(taken="2026-12-01T00:00:00+00:00"), "history": [
            {"date": "2026-11-17", "eps_estimate": 2.47, "eps_reported": 2.68}]}

    monkeypatch.setattr(me, "take_snapshot", take)
    rec = asyncio.run(me.run_latest("AAA"))
    assert rec["accession"] == ACC and taken == ["AAA"]
    assert rec["judged"]["eps"]["verdict"] == "beat" and "事后" in rec["judged"]["notes"][0]
    asyncio.run(me.run_latest("AAA"))
    assert taken == ["AAA"]                                          # 有快照了：不再取
    fake_edgar(monkeypatch, submissions=subs(row("0000000001-26-000060", "6-K", "")))
    with pytest.raises(edgar.EdgarError, match="6-K"):
        asyncio.run(me.run_latest("AAA"))


# ---------------------------------------------------------------- 后台循环

def _stub_polling(monkeypatch, behaviour=None):
    polled = []

    async def poll(client, ticker, now):
        polled.append(ticker)
        if behaviour:
            behaviour(ticker)
        me._write_json(me._seen_file(), {**me._read_json(me._seen_file(), {}), ticker: []})
        return []

    async def no_snapshots(tickers):
        return 0

    fake_edgar(monkeypatch)
    monkeypatch.setattr(me, "poll_ticker", poll)
    monkeypatch.setattr(me, "snapshot_all", no_snapshots)
    return polled


def test_tick_polls_by_schedule(earn, monkeypatch):
    def behaviour(ticker):
        if ticker == "IDX":
            raise edgar.EdgarError(404, "SEC EDGAR 中未找到股票代码")
        if ticker == "BBB":
            raise RuntimeError("network")

    polled = _stub_polling(monkeypatch, behaviour)
    _, _, sdir = earn
    _write_scan(sdir, [_res("AAA", "UPTREND", 1.0, earnings="2026-11-17"),
                       _res("BBB", "UPTREND", 1.0, earnings="2027-02-01")])

    t0 = et(2026, 11, 17, 16, 5).timestamp()
    assert asyncio.run(me.tick(t0)) == ["AAA"]                     # BBB 出错、IDX 查无此码：都不算读到
    assert polled == ["AAA", "BBB", "IDX"] and set(me._unsupported) == {"IDX"}
    assert me._status["hot"] == ["AAA"] and me._status["tickers"] == 3
    assert asyncio.run(me.tick(t0 + 5)) == []                      # 还没到点
    assert asyncio.run(me.tick(t0 + 10)) == ["AAA"]                # 热门：10 秒一次
    polled.clear()
    asyncio.run(me.tick(t0 + 300))
    assert polled == ["AAA", "BBB"]                                # 其余 5 分钟一次；IDX 不再问


def test_ticker_missing_from_the_sec_table_is_asked_again_next_day(earn, monkeypatch):
    """上市当天加的新股，SEC 代码表几天后才收录。"""
    listed = []

    def behaviour(ticker):
        if ticker == "IDX" and not listed:
            raise edgar.EdgarError(404, "SEC EDGAR 中未找到股票代码")
    polled = _stub_polling(monkeypatch, behaviour)
    t0 = et(2026, 11, 17, 12, 0).timestamp()
    asyncio.run(me.tick(t0))
    asyncio.run(me.tick(t0 + 3600))
    assert polled.count("IDX") == 1
    listed.append(1)
    assert "IDX" in asyncio.run(me.tick(t0 + me.UNSUPPORTED_RETRY)) and not me._unsupported


def test_tick_polls_unseen_tickers_even_when_closed(earn, monkeypatch):
    """周六部署：EDGAR 不收件，但从没见过的公司要立刻读一次，把现有的申报记成见过。"""
    polled = _stub_polling(monkeypatch)
    sat = et(2026, 11, 21, 3).timestamp()
    assert asyncio.run(me.tick(sat)) == ["AAA", "BBB", "IDX"]
    assert asyncio.run(me.tick(sat + 7200)) == [] and len(polled) == 3     # 见过了：周末不再读


def test_roster_is_reread_every_few_minutes(earn, monkeypatch):
    client, login, _ = earn
    polled = _stub_polling(monkeypatch)
    t0 = et(2026, 11, 17, 12, 0).timestamp()
    asyncio.run(me.tick(t0))
    client.put("/api/m/me/watchlist", json={"tickers": ["ZZZ"]}, headers=login("a"))
    asyncio.run(me.tick(t0 + 10))
    assert "ZZZ" not in polled                                     # 名单缓存着
    asyncio.run(me.tick(t0 + me.ROSTER_TTL))
    assert polled[-1] == "ZZZ"                                     # 过了时限重读：新加的票马上读一次


def test_first_tick_saves_consensus_before_backfilling(earn, monkeypatch):
    """开了补录的第一轮：先存预期再读申报列表。反过来的话，补出来的那些全都没有预期可比。"""
    order = []

    async def poll(client, ticker, now):
        order.append(f"poll:{ticker}")
        return []

    async def snapshots(tickers):
        order.append("snapshot")
        me.save_snapshot(snapshot("AAA"))
        return 1

    fake_edgar(monkeypatch)
    monkeypatch.setattr(me, "poll_ticker", poll)
    monkeypatch.setattr(me, "snapshot_all", snapshots)
    monkeypatch.setenv("MOBILE_EARNINGS_BACKFILL", "1")
    asyncio.run(me.tick(et(2026, 11, 21, 3).timestamp()))
    assert order[0] == "snapshot" and order[1] == "poll:AAA"
    # 之后每天中午那次放后台，不挡轮询
    me._next_poll.clear()
    order.clear()

    async def run():
        await me.tick(et(2026, 11, 23, 12, 1).timestamp())
        first = list(order)
        await asyncio.gather(*list(me._tasks))
        return first

    assert asyncio.run(run())[0].startswith("poll:") and "snapshot" in order


def test_health_and_heartbeat(earn, monkeypatch):
    def behaviour(ticker):
        raise RuntimeError("blocked")

    _stub_polling(monkeypatch, behaviour)
    t0 = et(2026, 11, 17, 12, 0).timestamp()
    for i in range(me.UNHEALTHY_ROUNDS):
        assert me.healthy()
        me._next_poll.clear()
        asyncio.run(me.tick(t0 + i))
    assert not me.healthy() and me._status["poll_failures"] == me.UNHEALTHY_ROUNDS

    assert asyncio.run(me.ping_heartbeat(t0)) is False             # 没配地址：什么都不做
    monkeypatch.setenv("MOBILE_EARNINGS_HEARTBEAT_URL", "https://hb.example/ping/x")
    got = []

    class Client:
        def __init__(self, **kw):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return False

        async def get(self, url):
            got.append(url)
            if len(got) == 2:
                raise RuntimeError("down")
            return types.SimpleNamespace(raise_for_status=lambda: None)

    monkeypatch.setattr(me.httpx, "AsyncClient", Client)
    assert asyncio.run(me.ping_heartbeat(t0)) is True and me._heartbeat["last_ok"]
    assert asyncio.run(me.ping_heartbeat(t0 + 60)) is False        # 5 分钟最多一次
    assert asyncio.run(me.ping_heartbeat(t0 + me.HEARTBEAT_SECONDS)) is True
    assert got == ["https://hb.example/ping/x"] * 2 and "down" in me._heartbeat["error"]


def test_watcher_idles_without_sec_email(earn, monkeypatch):
    monkeypatch.setenv("MOBILE_EARNINGS", "1")
    monkeypatch.setattr(edgar, "contact_email",
                        lambda: (_ for _ in ()).throw(edgar.EdgarError(500, "未配置 SEC 联系邮箱")))
    ticks = []

    async def tick():
        ticks.append(1)

    monkeypatch.setattr(me, "tick", tick)

    async def run():
        task = me.start()
        await asyncio.sleep(0.05)
        await me.stop(task)

    asyncio.run(run())
    assert ticks == [] and "SEC" in me._status["error"]


def test_lifespan_runs_the_watcher_only_when_enabled(earn, monkeypatch):
    from app.main import app
    ticks = []

    async def tick():
        ticks.append(1)

    async def flush():
        return 0

    monkeypatch.setattr(me, "tick", tick)
    monkeypatch.setattr(me, "flush_outbox", flush)
    monkeypatch.setattr(me, "TICK_SECONDS", 0.005)
    with TestClient(app):               # with 才会跑 lifespan
        time.sleep(0.05)
    assert ticks == []                  # 默认不起
    monkeypatch.setenv("MOBILE_EARNINGS", "1")
    with TestClient(app):
        for _ in range(200):
            if len(ticks) >= 2:
                break
            time.sleep(0.01)
    assert len(ticks) >= 2
    n = len(ticks)
    time.sleep(0.05)
    assert len(ticks) == n              # 出了 with：轮询停了


# ---------------------------------------------------------------- 接口

def test_card_endpoint(earn, monkeypatch):
    client, login, _ = earn
    h = login("alice")
    assert client.get("/api/m/earnings/AAA").status_code == 401
    assert client.get("/api/m/earnings/A$A", headers=h).status_code == 400
    assert client.get("/api/m/earnings/AAA", headers=h).json() == {
        "ticker": "AAA", "brief": None, "upcoming": None, "watching": False, "llm": True}

    me.save_snapshot({**snapshot(), "earnings_date": "2099-02-24"})
    up = client.get("/api/m/earnings/aaa", headers=h).json()["upcoming"]
    assert up == {"date": "2099-02-24", "taken_at": "2026-11-17T17:00:00+00:00",
                  "revenue": "$55.00B", "eps": "2.52", "analysts": 41}

    fake_edgar(monkeypatch)
    fake_llm(monkeypatch)
    rec = run_one()
    monkeypatch.setenv("MOBILE_EARNINGS", "1")
    body = client.get("/api/m/earnings/AAA", headers=h).json()
    assert body["watching"] is True
    b = body["brief"]
    assert b["title"] == rec["title"] and b["status"] == "complete" and b["model"] == "m"
    assert b["fiscal_period"] == "Q3 FY2027" and b["summary"] == "摘要。"
    assert b["urls"]["exhibit"] == rec["urls"]["exhibit"]
    rows = {r["key"]: r for r in b["rows"]}
    assert rows["revenue"] == {
        "key": "revenue", "label": "营收", "actual": "$57.01B", "expected": "$55.00B",
        "diff": "+3.6%", "verdict": "beat", "verdict_text": "超预期", "yoy": "+20.0%",
        "primary": True}
    assert rows["eps_non_gaap"]["actual"] == "2.68" and rows["eps_non_gaap"]["expected"] == "2.52"
    assert rows["eps_non_gaap"]["verdict"] == "beat"
    assert b["points"] == [{"text": "数据中心营收同比增长 66%",
                            "quote": "Data center revenue grew 66% from a year ago."}]
    assert {"label": "本期营收", "raw": "57,006", "quote": "Revenue | $57,006 | $47,505"} in b["sources"]
    assert b["consensus_at"] == "2026-11-17T17:00:00+00:00"
    # 内部的东西不出去：用量、被丢掉的字段、原始抽取结果
    assert not {"usage", "dropped", "extraction", "judged", "error", "cik"} & b.keys()

    # 正在处理的那份不给看（半截的），先给上一份
    me._write_json(me._record_file("0000000001-26-000099"), {
        **filing("0000000001-26-000099", "2026-11-18T21:00:00+00:00"), "ticker": "AAA",
        "status": "processing"})
    assert client.get("/api/m/earnings/AAA", headers=h).json()["brief"]["accession"] == ACC
    me._record_file(ACC).unlink()
    assert client.get("/api/m/earnings/AAA", headers=h).json()["brief"] is None


def test_admin_endpoints_are_owner_only_and_throttled(earn, monkeypatch):
    client, login, _ = earn
    owner, other = login("boss", owner=True), login("bob")
    assert client.get("/api/m/admin/earnings", headers=other).status_code == 403
    assert client.post("/api/m/admin/earnings/run", json={"ticker": "AAA"},
                       headers=other).status_code == 403
    st = client.get("/api/m/admin/earnings", headers=owner).json()
    assert st["enabled"] is False and st["watching"] is False and st["recent"] == []
    assert st["llm"]["enabled"] is True and st["llm"]["primary"]["provider"] == "anthropic"
    assert "test-key" not in json.dumps(st)                          # key 不出现在任何接口里

    fake_edgar(monkeypatch, submissions=subs(row(ACC)))
    fake_llm(monkeypatch, error=llm.LLMError("模型服务拒绝了这个 key"))
    monkeypatch.setattr(me, "take_snapshot", lambda ticker: None)
    r = client.post("/api/m/admin/earnings/run", json={"ticker": "aaa"}, headers=owner)
    assert r.status_code == 200
    assert r.json()["record"]["status"] == "failed" and "key" in r.json()["record"]["error"]
    assert r.json()["brief"]["title"] == "AAA 业绩已公布"
    fake_llm(monkeypatch)
    r = client.post("/api/m/admin/earnings/run", json={"ticker": "AAA"}, headers=owner)
    assert r.json()["record"]["status"] == "complete" and r.json()["record"]["provider"] == "anthropic"
    recent = client.get("/api/m/admin/earnings", headers=owner).json()["recent"]
    assert [x["accession"] for x in recent] == [ACC]                 # 同一份重跑是覆盖，不是多一份

    from app.mobile import limit as mobile_limit
    limit = mobile_limit.LLM[1]
    codes = [client.post("/api/m/admin/earnings/run", json={"ticker": "AAA"},
                         headers=owner).status_code for _ in range(limit)]
    assert codes[-1] == 429 and codes[:limit - 2] == [200] * (limit - 2)


def test_feed_carries_recent_briefs(earn, monkeypatch):
    client, login, _ = earn
    h, other = login("alice"), login("bob")
    client.put("/api/m/me/watchlist", json={"tickers": ["BBB"]}, headers=other)
    fake_edgar(monkeypatch)
    fake_llm(monkeypatch)
    now = time.time()
    fresh = datetime.fromtimestamp(now - 3600, timezone.utc).isoformat()
    stale = datetime.fromtimestamp(now - (me.FEED_DAYS + 1) * 86400, timezone.utc).isoformat()
    rec = run_one(accepted=fresh)
    run_one(acc="0000000001-26-000001", accepted=stale)

    items = [i for i in client.get("/api/m/feed", headers=h).json()["items"] if i["kind"] == "brief"]
    assert len(items) == 1                                           # 一周前的不再出现
    assert items[0] == {"id": f"brief:{ACC}", "kind": "brief", "ticker": "AAA",
                        "date": datetime.fromisoformat(fresh).astimezone(ET).date().isoformat(),
                        "title": rec["title"], "detail": rec["body"], "tier": "important",
                        "url": rec["urls"]["exhibit"], "focus": "brief",
                        "ts": int(datetime.fromisoformat(fresh).timestamp())}
    theirs = client.get("/api/m/feed", headers=other).json()["items"]
    assert not [i for i in theirs if i["kind"] == "brief"]           # 名单里没有这只票的人看不到

    # 带 days 的动态（14 天历史）也带上速看，按 days 截
    hist = client.get("/api/m/feed?days=14", headers=h).json()["items"]
    assert [i["id"] for i in hist if i["kind"] == "brief"] == [f"brief:{ACC}"]
    old = datetime.fromtimestamp(now - 3 * 86400, timezone.utc).isoformat()
    run_one(acc="0000000001-26-000002", accepted=old)
    one_day = client.get("/api/m/feed?days=1", headers=h).json()["items"]
    assert [i["id"] for i in one_day if i["kind"] == "brief"] == [f"brief:{ACC}"]
    four = client.get("/api/m/feed?days=4", headers=h).json()["items"]
    assert [i["id"] for i in four if i["kind"] == "brief"] == [f"brief:{ACC}",
                                                                 "brief:0000000001-26-000002"]


# ---------------------------------------------------------------- 推送

@pytest.fixture
def phones(earn, monkeypatch):
    """alice（默认名单，含 AAA）和 bob（只看 BBB）各登记一台手机；推送开着。"""
    client, login, _ = earn
    monkeypatch.setenv("MOBILE_PUSH", "1")
    a, b = login("alice"), login("bob")
    client.put("/api/m/me/watchlist", json={"tickers": ["BBB"]}, headers=b)
    for h, token in ((a, TOKEN_A), (b, TOKEN_B)):
        assert client.put("/api/m/me/devices", json={"token": token, "platform": "ios"},
                          headers=h).status_code == 200
    fake_edgar(monkeypatch)
    fake_llm(monkeypatch)
    return client, a, b, FakeExpo()


def _flush(expo, now=None):
    return asyncio.run(me.flush_outbox(post=expo, now=now))


def test_brief_pref_defaults_on_and_can_be_switched_off(earn):
    client, login, _ = earn
    h = login("alice")
    assert client.get("/api/m/me/notify", headers=h).json()["prefs"]["brief"] is True
    r = client.put("/api/m/me/notify", json={"brief": False}, headers=h)
    assert r.json()["prefs"] == {"state": True, "filing": True, "insider": True,
                                 "calendar": False, "zone_live": False, "brief": False}
    r = client.put("/api/m/me/notify", json={"calendar": True}, headers=h)
    assert r.json()["prefs"]["brief"] is False                       # 改别的不动它


def test_prefs_table_from_before_this_feature_gains_the_column(tmp_path):
    import sqlite3
    db = tmp_path / "old.db"
    uid, _ = store.add_user("a", path=db)
    con = sqlite3.connect(db)
    con.execute("DROP TABLE notify_prefs")
    con.execute("CREATE TABLE notify_prefs (user_id INTEGER PRIMARY KEY, state INTEGER NOT NULL "
                "DEFAULT 1, filing INTEGER NOT NULL DEFAULT 1, insider INTEGER NOT NULL DEFAULT 1, "
                "calendar INTEGER NOT NULL DEFAULT 0)")
    con.execute("INSERT INTO notify_prefs (user_id, state, calendar) VALUES (?, 0, 1)", (uid,))
    con.commit()
    con.close()
    assert store.get_prefs(uid, path=db) == {"state": False, "filing": True, "insider": True,
                                             "calendar": True, "zone_live": False, "brief": True}


def test_push_goes_to_users_who_watch_the_ticker(phones):
    client, a, b, expo = phones
    rec = run_one(push=True)
    assert [(p["user"]["name"], p["accession"]) for p in store.pending_briefs()] == [("alice", ACC)]
    assert _flush(expo) == 1
    assert expo.sent == [{"to": TOKEN_A, "title": rec["title"], "body": rec["body"],
                          # 地址必须还是老格式：旧版 app 只认它，定位放在 focus 里
                          "data": {"url": "/ticker/AAA", "focus": "brief"}, "sound": "default",
                          "channelId": "default", "priority": "high"}]
    assert _flush(expo) == 0 and len(expo.calls) == 1                # 只发一次
    assert store.pending_briefs() == []


def test_push_skips_backfill_switched_off_and_server_off(phones, monkeypatch):
    client, a, b, expo = phones
    run_one(push=False)                                              # 补录 / 手动跑：不推
    assert store.pending_briefs() == []
    client.put("/api/m/me/notify", json={"brief": False}, headers=a)
    run_one(push=True)
    assert store.pending_briefs() == []                              # 这个人关了
    client.put("/api/m/me/notify", json={"brief": True}, headers=a)
    monkeypatch.delenv("MOBILE_PUSH")
    run_one(push=True)
    assert store.pending_briefs() == []                              # 服务器没开推送


def test_degraded_brief_is_still_pushed(phones, monkeypatch):
    client, a, b, expo = phones
    monkeypatch.delenv("LLM_API_KEY")                                # 没配模型
    monkeypatch.delenv("LLM_PROVIDER")
    me.save_snapshot(snapshot())
    run_one(push=True)
    assert _flush(expo) == 1
    assert expo.sent[0]["title"] == "AAA 业绩已公布" and "预期营收 $55.00B" in expo.sent[0]["body"]


def test_push_waits_for_quiet_hours_to_end(phones):
    client, a, b, expo = phones
    client.put("/api/m/me/notify", json={"quiet": {"start": "22:00", "end": "07:30",
                                                   "tz": "Australia/Brisbane"}}, headers=a)
    run_one(push=True)
    store.queue_briefs(ACC, [1], utc("2026-11-17T21:21:00").timestamp())     # 排队时间定住
    assert _flush(expo, utc("2026-11-17T21:21:00")) == 0 and expo.calls == []   # 当地 07:21：静音中
    assert _flush(expo, utc("2026-11-17T21:29:00")) == 0
    assert _flush(expo, utc("2026-11-17T21:30:00")) == 1                     # 07:30：发
    assert _flush(expo, utc("2026-11-17T21:31:00")) == 0 and len(expo.calls) == 1


def test_push_older_than_a_day_is_dropped(phones):
    client, a, b, expo = phones
    run_one(push=True)
    late = datetime.now(timezone.utc) + timedelta(seconds=me.OUTBOX_KEEP + 60)
    assert _flush(expo, late) == 0 and expo.calls == [] and store.pending_briefs() == []


def test_push_retries_when_the_push_service_is_down(phones):
    client, a, b, expo = phones
    run_one(push=True)
    expo.status = 503
    assert _flush(expo) == 0 and len(store.pending_briefs()) == 1    # 没送到：留着
    expo.status = 200
    assert _flush(expo) == 1 and store.pending_briefs() == []


def test_push_drops_dead_devices_and_users_without_devices(phones):
    client, a, b, expo = phones
    run_one(push=True)
    expo.errors[TOKEN_A] = "DeviceNotRegistered"
    assert _flush(expo) == 0
    assert store.get_devices(1) == [] and store.pending_briefs() == []
    run_one(acc="0000000001-26-000099", push=True)                   # 没设备了：不排
    assert store.pending_briefs() == []


def test_outbox_goes_with_the_account(phones):
    client, a, b, expo = phones
    run_one(push=True)
    assert len(store.pending_briefs()) == 1
    import sqlite3
    with sqlite3.connect(store.db_path()) as con:
        con.execute("PRAGMA foreign_keys = ON")
        con.execute("DELETE FROM users WHERE name = 'alice'")
    assert store.pending_briefs() == []


# ---------------------------------------------------------------- 从 10-Q 补板块利润

TENQ = "0000000001-26-000101"
TENQ_ROWS = [{"key": k, "label": k, "revenue": r, "revenue_year_ago": r / 2, "operating_income": r / 4,
              "operating_income_year_ago": r / 8} for k, r in (("A", 40e9), ("B", 17.006e9))]


def _poll_tenq(monkeypatch, now, *, report="2026-10-25", form="10-Q", fetch=None):
    calls = []

    def fake(email, cik, acc, end):
        calls.append((cik, acc, end))
        if isinstance(fetch, Exception):
            raise fetch
        return TENQ_ROWS if fetch is None else fetch

    monkeypatch.setattr(me.seg, "fetch", fake)
    s = subs(row(ACC), row(TENQ, form=form, items="", accepted="2026-11-18T21:00:00.000Z"))
    s["filings"]["recent"]["reportDate"] = ["2026-11-17", report]
    fake_edgar(monkeypatch, submissions=s)

    async def go():
        await me.poll_ticker(None, "AAA", now)
        while me._tasks:
            await asyncio.gather(*me._tasks)
    asyncio.run(go())
    return calls


@pytest.fixture
def briefed(earn, monkeypatch):
    me._tenq_tries.clear()
    fake_edgar(monkeypatch)
    fake_llm(monkeypatch)
    assert run_one()["status"] == "complete"
    return earn


TENQ_NOW = utc("2026-11-19T00:00:00").timestamp()


def test_tenq_fills_segment_profit_once_without_a_model(briefed, monkeypatch):
    client, login, _ = briefed
    monkeypatch.setattr(llm, "fill", None)                     # 调到就会炸
    assert _poll_tenq(monkeypatch, TENQ_NOW) == [(1, TENQ, "2026-10-25")]
    b = client.get("/api/m/earnings/AAA", headers=login("a")).json()["brief"]
    assert b["segments"]["source"] == "10-Q" and b["segments"]["rows"][0]["profit"] == "$10.00B"
    assert _poll_tenq(monkeypatch, TENQ_NOW + 60) == []             # 补过了
    # 管理员重跑模型：补来的板块还在
    fake_edgar(monkeypatch)
    fake_llm(monkeypatch)
    run_one()
    assert me.load_record(ACC)["segments_10q"]["accession"] == TENQ


def test_tenq_without_segments_is_not_asked_again(briefed, monkeypatch):
    assert len(_poll_tenq(monkeypatch, TENQ_NOW, fetch=[])) == 1
    assert _poll_tenq(monkeypatch, TENQ_NOW + 7200, fetch=[]) == []
    assert me.public(me.load_record(ACC))["segments"] is None


def test_tenq_failure_waits_an_hour_and_gives_up(briefed, monkeypatch):
    boom = ValueError("SEC 503")
    assert len(_poll_tenq(monkeypatch, TENQ_NOW, fetch=boom)) == 1
    assert _poll_tenq(monkeypatch, TENQ_NOW + 60, fetch=boom) == []
    tried = sum(len(_poll_tenq(monkeypatch, TENQ_NOW + 3700 * i, fetch=boom)) for i in range(1, 9))
    assert tried == me.TENQ_MAX_TRIES - 1
    assert me.load_record(ACC)["status"] == "complete"


def test_other_quarters_and_annual_reports_are_ignored(briefed, monkeypatch):
    assert _poll_tenq(monkeypatch, TENQ_NOW, report="2026-07-26") == []
    assert _poll_tenq(monkeypatch, TENQ_NOW, form="10-K") == []
    assert _poll_tenq(monkeypatch, TENQ_NOW + 200 * 86400) == []


def test_card_only_promises_a_tenq_that_can_come(briefed):
    rec = me.load_record(ACC)
    assert me._awaits_tenq(rec, TENQ_NOW)
    assert not me._awaits_tenq(rec, TENQ_NOW + 200 * 86400)
    assert not me._awaits_tenq({**rec, "segments_10q": {"rows": []}}, TENQ_NOW)
    for changed in ({"fiscal_period": "Q4 FY2027"}, {"fiscal_period": "Fourth quarter 2026"},
                    {"period_end": ""}, {"report_type": "preliminary_results"}):
        assert not me._awaits_tenq({**rec, "extraction": {**rec["extraction"], **changed}}, TENQ_NOW)
