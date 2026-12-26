# -*- coding: utf-8 -*-
"""动态的历史：服务器给每份扫描留一份精简快照，/feed?days=N 按现在的名单和价值区重算。不联网。"""
import json
import os
from datetime import datetime

import pytest

from app.mobile.routes import watchlist as mobile_watchlist
from app.mobile import context
from app.mobile import history as mh
from tests.mobile.test_mobile_service import SECRET, _res, _write_scan, env  # noqa: F401 —— fixture

D27_CLOSE = "2026-11-27T16:00:00-05:00"
D30_OPEN = "2026-11-30T09:45:00-05:00"
D30_CLOSE = "2026-11-30T16:00:00-05:00"
NOW = datetime.fromisoformat("2026-11-30T18:00:00-05:00").timestamp()


def _ts(iso):
    return int(datetime.fromisoformat(iso).timestamp())


def _filing(url, filed, label="重述"):
    return {"8k": {"events": [{"tier": "urgent", "form": "8-K", "filed": filed,
                               "labels": [["", label, "urgent"]], "snippet": "s", "url": url}]}}


@pytest.fixture
def hist(env, monkeypatch):   # noqa: F811
    client, login, sdir = env
    monkeypatch.setattr(context.time, "time", lambda: NOW)
    monkeypatch.setattr(mh.time, "time", lambda: NOW)
    mh._seen.clear()
    return client, login, sdir


_MTIME = int(NOW)


def _scan(sdir, results, mode, generated):
    """scanner 覆盖 latest 文件，服务器看到后留一份（后台每两分钟一次；这里直接调）。"""
    _write_scan(sdir, results, mode=mode, generated=generated)
    # record 按 (mtime, 大小) 判断文件变没变。两份等长的扫描连着写，Windows 上常落在同一个
    # mtime 精度里，第二份会被当成「没变」跳过（本机 6 次失败 5 次）；线上两次扫描隔几分钟不会。
    # 每写一次把 mtime 推后 1 秒，测的是 record 的逻辑，不是文件系统时钟
    global _MTIME
    _MTIME += 1
    src = sdir / "reports" / f"latest-{mode}.json"
    os.utime(src, ns=(_MTIME * 10**9, _MTIME * 10**9))
    return mh.record(sdir, now=NOW)


def _feed(client, h, days=None):
    r = client.get("/api/m/feed", params={} if days is None else {"days": days}, headers=h)
    assert r.status_code == 200, r.text
    return r.json()


def test_history_keeps_events_from_overwritten_scans(hist):
    client, login, sdir = hist
    h = login("alice")
    assert _scan(sdir, [_res("AAA", "LEFT_ZONE", 95.0, earnings=None,
                             **_filing("https://www.sec.gov/old.htm", "2026-11-27"))],
                 "close", D27_CLOSE) == 1
    assert _scan(sdir, [_res("AAA", "LEFT_ZONE", 95.0, earnings=None,
                             **_filing("https://www.sec.gov/new.htm", "2026-11-30"))],
                 "close", D30_CLOSE) == 1                      # 覆盖了 27 号那份

    plain = _feed(client, h)                                   # 不带 days：和以前一模一样
    assert set(plain) == {"scan", "items"}
    assert [i["url"] for i in plain["items"] if i["kind"] == "filing"] == ["https://www.sec.gov/new.htm"]
    assert all("ts" not in i and "scan" not in i for i in plain["items"])

    d = _feed(client, h, days=14)
    assert d["history_days"] == 14 and d["history_from"] == _ts(D27_CLOSE)
    assert d["history_truncated"] is False
    assert d["scan"]["generated_et"] == D30_CLOSE              # scan 仍然是最近一份
    filings = [i for i in d["items"] if i["kind"] == "filing"]
    assert [(i["url"], i["ts"], i["scan"]) for i in filings] == [
        ("https://www.sec.gov/new.htm", _ts(D30_CLOSE), D30_CLOSE),
        ("https://www.sec.gov/old.htm", _ts(D27_CLOSE), D27_CLOSE)]          # 日期新的在前
    assert len({i["id"] for i in d["items"]}) == len(d["items"])


def test_same_event_keeps_first_appearance(hist):
    client, login, sdir = hist
    h = login("alice")
    same = _filing("https://www.sec.gov/x.htm", "2026-11-27")
    _scan(sdir, [_res("AAA", "LEFT_ZONE", 95.0, earnings="2026-12-02", **same)], "close", D27_CLOSE)
    _scan(sdir, [_res("AAA", "LEFT_ZONE", 96.0, earnings="2026-12-02", **same)], "open", D30_OPEN)
    _scan(sdir, [_res("AAA", "LEFT_ZONE", 97.0, earnings="2026-12-02", **same)], "close", D30_CLOSE)
    items = _feed(client, h, days=14)["items"]
    by = {i["kind"]: i for i in items}
    assert [i["kind"] for i in items].count("filing") == 1 and [i["kind"] for i in items].count("earnings") == 1
    assert by["filing"]["ts"] == _ts(D27_CLOSE) and by["filing"]["scan"] == D27_CLOSE    # 三份里都有：算第一次
    assert by["earnings"]["ts"] == _ts(D27_CLOSE)


def test_window_and_validation(hist):
    client, login, sdir = hist
    h = login("alice")
    _scan(sdir, [_res("AAA", "LEFT_ZONE", 95.0, earnings=None,
                      **_filing("https://www.sec.gov/old.htm", "2026-11-27"))], "close", D27_CLOSE)
    _scan(sdir, [_res("AAA", "LEFT_ZONE", 95.0, earnings=None,
                      **_filing("https://www.sec.gov/new.htm", "2026-11-30"))], "close", D30_CLOSE)
    d = _feed(client, h, days=1)                               # 27 号那份在 1 天窗口以外
    assert d["history_days"] == 1 and d["history_from"] == _ts(D30_CLOSE)
    assert [i["url"] for i in d["items"] if i["kind"] == "filing"] == ["https://www.sec.gov/new.htm"]
    assert _feed(client, h, days=99)["history_days"] == 14     # 大于上限按上限算
    assert client.get("/api/m/feed", params={"days": 0}, headers=h).status_code == 422
    assert client.get("/api/m/feed", params={"days": "x"}, headers=h).status_code == 422
    assert client.get("/api/m/feed", params={"days": 7}).status_code == 401


def test_latest_scan_is_always_included_even_if_older_than_window(hist):
    client, login, sdir = hist
    h = login("alice")
    _write_scan(sdir, [_res("AAA", "LEFT_ZONE", 95.0, earnings=None,
                            **_filing("https://www.sec.gov/old.htm", "2026-10-01"))],
                mode="close", generated="2026-10-01T16:00:00-04:00")      # 两个月前，窗口外，也不会被留下
    d = _feed(client, h, days=3)
    assert [i["url"] for i in d["items"] if i["kind"] == "filing"] == ["https://www.sec.gov/old.htm"]
    assert d["history_from"] == _ts("2026-10-01T16:00:00-04:00")
    assert not mh.history_dir().exists() or not list(mh.history_dir().glob("*.json"))


def test_history_is_recomputed_with_current_watchlist_and_zones(hist):
    client, login, sdir = hist
    h = login("alice")
    _scan(sdir, [_res("AAA", "LEFT_ZONE", 85.0, earnings=None),            # 默认区间 90–100：破下沿
                 _res("BBB", "UPTREND", 60.0, earnings=None,
                      **_filing("https://www.sec.gov/bbb.htm", "2026-11-27"))], "close", D27_CLOSE)
    _scan(sdir, [_res("AAA", "LEFT_ZONE", 95.0, earnings=None),
                 _res("BBB", "UPTREND", 61.0, earnings=None)], "close", D30_CLOSE)

    kinds = lambda d: {(i["kind"], i["ticker"]) for i in d["items"]}   # noqa: E731
    assert {("floor", "AAA"), ("filing", "BBB")} <= kinds(_feed(client, h, days=14))
    # 把 BBB 从名单里删掉：它以前的事也不再出现
    client.put("/api/m/me/watchlist", json={"tickers": ["AAA"]}, headers=h)
    assert ("filing", "BBB") not in kinds(_feed(client, h, days=14))
    # 加回来：马上又能看到它前几天的申报
    client.put("/api/m/me/watchlist", json={"tickers": ["AAA", "BBB"]}, headers=h)
    assert ("filing", "BBB") in kinds(_feed(client, h, days=14))
    # 把 AAA 的价值区改成 80–90：27 号那天 85 不再算破下沿（按现在的区间重判）
    client.put("/api/m/me/zones/AAA", json={"lo": 80, "hi": 90}, headers=h)
    assert ("floor", "AAA") not in kinds(_feed(client, h, days=14))
    # 别人看到的是按他自己的名单算的
    other = login("bob")
    assert ("floor", "AAA") in kinds(_feed(client, other, days=14))


def test_snapshot_only_keeps_whitelisted_fields(hist):
    client, login, sdir = hist
    _scan(sdir, [_res("AAA", "LEFT_ZONE", 95.0,
                      **_filing("https://www.sec.gov/x.htm", "2026-11-27"),
                      insider={"summary": {"n": 1, "n_buyers": 1, "value": 1e6, "window_days": 180,
                                           "cluster": False, "names": [SECRET]}, "rows": [SECRET]})],
          "close", D27_CLOSE)
    files = sorted(mh.history_dir().glob("*.json"))
    assert [f.name for f in files] == [f"{_ts(D27_CLOSE)}-close.json"]
    raw = files[0].read_text(encoding="utf-8")
    assert SECRET not in raw                                   # notes / csp / leap / regime 的门槛文字都没进来
    snap = json.loads(raw)
    assert set(snap) == {"generated_et", "mode", "manual", "results"}
    assert set(snap["results"][0]) <= {"symbol", "state", "prev_state", "state_since", "error",
                                       "zone_invalid", "earnings", "exdiv", "tech", "8k", "insider"}
    assert set(snap["results"][0]["tech"]) == {"close", "as_of", "change_pct"}


def test_record_is_idempotent_skips_unchanged_and_prunes(hist):
    client, login, sdir = hist
    assert _scan(sdir, [_res("AAA", "LEFT_ZONE", 95.0)], "close", D27_CLOSE) == 1
    assert mh.record(sdir, now=NOW) == 0                       # 文件没变：不读也不写
    mh._seen.clear()
    assert mh.record(sdir, now=NOW) == 0                       # 服务重启后再看：已经留过，不重复
    # 一份 20 天前的快照：写新的时候顺手删
    old = mh.history_dir() / f"{int(NOW - 20 * 86400)}-close.json"
    old.write_text(json.dumps({"generated_et": "x", "mode": "close", "results": []}), encoding="utf-8")
    (mh.history_dir() / "notes.txt").write_text("别动我", encoding="utf-8")
    assert _scan(sdir, [_res("AAA", "LEFT_ZONE", 96.0)], "open", D30_OPEN) == 1
    names = sorted(p.name for p in mh.history_dir().iterdir())
    assert names == sorted([f"{_ts(D27_CLOSE)}-close.json", f"{_ts(D30_OPEN)}-open.json", "notes.txt"])


def test_record_ignores_broken_or_half_written_scan_then_picks_it_up(hist):
    client, login, sdir = hist
    (sdir / "reports").mkdir(exist_ok=True)
    f = sdir / "reports" / "latest-close.json"
    f.write_text('{"mode": "close", "generated_et": "2026-11-3', encoding="utf-8")     # 写到一半
    assert mh.record(sdir, now=NOW) == 0
    f.write_text(json.dumps({"mode": "close", "generated_et": "not a time", "results": []}), encoding="utf-8")
    assert mh.record(sdir, now=NOW) == 0
    assert _scan(sdir, [_res("AAA", "LEFT_ZONE", 95.0)], "close", D30_CLOSE) == 1
    assert mh.record(tmp := sdir / "nowhere", now=NOW) == 0 and not tmp.exists()       # 没有 scanner 目录


def test_manual_scans_only_when_no_official_one(hist):
    client, login, sdir = hist
    (sdir / "reports").mkdir(exist_ok=True)
    for f in (sdir / "reports").glob("latest-*.json"):
        f.unlink()
    manual = {"mode": "close", "generated_et": D27_CLOSE, "results": [_res("AAA", "LEFT_ZONE", 95.0)]}
    (sdir / "reports" / "latest-close-manual.json").write_text(json.dumps(manual), encoding="utf-8")
    assert mh.record(sdir, now=NOW) == 1
    assert mh.load(0)[0]["manual"] is True
    _write_scan(sdir, [_res("AAA", "LEFT_ZONE", 95.0)], mode="close", generated=D30_CLOSE)
    manual["generated_et"] = D30_OPEN
    (sdir / "reports" / "latest-close-manual.json").write_text(json.dumps(manual), encoding="utf-8")
    assert mh.record(sdir, now=NOW) == 1                       # 有正式的了：只留正式的
    assert [s["generated_et"] for s in mh.load(0)] == [D27_CLOSE, D30_CLOSE]


def test_history_can_be_turned_off(hist, monkeypatch):
    client, login, sdir = hist
    h = login("alice")
    monkeypatch.setenv("MOBILE_FEED_HISTORY", "0")
    assert _scan(sdir, [_res("AAA", "LEFT_ZONE", 95.0, earnings=None,
                             **_filing("https://www.sec.gov/x.htm", "2026-11-30"))], "close", D30_CLOSE) == 0
    assert not mh.history_dir().exists()
    d = _feed(client, h, days=14)                              # 照常能用：只有最近一份
    assert [i["url"] for i in d["items"] if i["kind"] == "filing"] == ["https://www.sec.gov/x.htm"]
    assert d["history_from"] == _ts(D30_CLOSE)


def test_feed_request_records_the_latest_scan_itself(hist):
    """后台那一轮还没跑到时，/feed?days 自己也会留一份。"""
    client, login, sdir = hist
    h = login("alice")
    _write_scan(sdir, [_res("AAA", "LEFT_ZONE", 95.0)], mode="close", generated=D30_CLOSE)
    _feed(client, h, days=14)
    assert [p.name for p in mh.history_dir().glob("*.json")] == [f"{_ts(D30_CLOSE)}-close.json"]


def test_history_dir_env(hist, monkeypatch, tmp_path):
    monkeypatch.setenv("MOBILE_FEED_HISTORY_DIR", str(tmp_path / "elsewhere"))
    assert mh.history_dir() == tmp_path / "elsewhere"
    monkeypatch.delenv("MOBILE_FEED_HISTORY_DIR")
    assert mh.history_dir().name == "feed-history"
    assert str(mh.history_dir().parent) == os.path.dirname(os.environ["MOBILE_DB"])


def test_history_is_capped_to_the_newest_items(hist, monkeypatch):
    client, login, sdir = hist
    h = login("alice")
    monkeypatch.setattr(mobile_watchlist, "FEED_HISTORY_MAX_ITEMS", 2)
    _scan(sdir, [_res("AAA", "LEFT_ZONE", 95.0, earnings=None,
                      **_filing("https://www.sec.gov/old.htm", "2026-11-27")),
                 _res("BBB", "UPTREND", 60.0, earnings=None,
                      **_filing("https://www.sec.gov/older.htm", "2026-11-26"))], "close", D27_CLOSE)
    _scan(sdir, [_res("AAA", "LEFT_ZONE", 95.0, earnings=None,
                      **_filing("https://www.sec.gov/new.htm", "2026-11-30"))], "close", D30_CLOSE)
    d = _feed(client, h, days=14)
    assert d["history_truncated"] is True
    assert [i["url"] for i in d["items"]] == ["https://www.sec.gov/new.htm", "https://www.sec.gov/old.htm"]


def test_background_recorder_runs_with_the_app(hist):
    """服务启动就起后台那一轮（不依赖 MOBILE_PUSH）：进到 lifespan 里，最近一份扫描就被留下来。"""
    import time as _t
    from fastapi.testclient import TestClient
    from app.main import app
    client, login, sdir = hist
    _write_scan(sdir, [_res("AAA", "LEFT_ZONE", 95.0)], mode="close", generated=D30_CLOSE)
    with TestClient(app):
        for _ in range(200):
            if mh.history_dir().exists() and list(mh.history_dir().glob("*.json")):
                break
            _t.sleep(0.01)
    assert [p.name for p in mh.history_dir().glob("*.json")] == [f"{_ts(D30_CLOSE)}-close.json"]


def _insider(*buys, detail=True):
    s = {"n": len(buys), "n_buyers": len({b[0] for b in buys}), "value": 1e6, "window_days": 180}
    rows = [{"owner_key": o, "date": d, "filed": f, "owner": SECRET, "acc": SECRET} for o, d, f in buys]
    return {"insider": {"summary": s, **({"buys": rows} if detail else {})}}


def test_insider_rolloff_is_not_a_new_item(hist):
    """老的一笔滚出 180 天、笔数变少，动态里不多出一条；真有新的一笔才多。"""
    client, login, sdir = hist
    h = login("alice")
    old, b, new = (("1", "2026-06-02", "2026-06-03"), ("2", "2026-09-01", "2026-09-02"),
                   ("3", "2026-11-28", "2026-11-30"))
    items = lambda: [i for i in _feed(client, h, days=14)["items"] if i["kind"] == "insider"]  # noqa: E731
    _scan(sdir, [_res("AAA", "LEFT_ZONE", 95.0, earnings=None, **_insider(old, b))], "close", D27_CLOSE)
    _scan(sdir, [_res("AAA", "LEFT_ZONE", 95.0, earnings=None, **_insider(b))], "open", D30_OPEN)
    assert [i["ts"] for i in items()] == [_ts(D27_CLOSE)]
    _scan(sdir, [_res("AAA", "LEFT_ZONE", 95.0, earnings=None, **_insider(b, new))], "close", D30_CLOSE)
    assert [i["ts"] for i in items()] == [_ts(D30_CLOSE), _ts(D27_CLOSE)]
    raw = "".join(p.read_text(encoding="utf-8") for p in mh.history_dir().glob("*.json"))
    assert SECRET not in raw                                   # 名字和申报号不落盘


def test_insider_amendment_is_not_a_new_item(hist):
    """老的一笔被修正申报后申报日最新、排到最前，不算新事；同一天真有新的一笔时，新的那笔要出来。"""
    client, login, sdir = hist
    h = login("alice")
    a, b = ("1", "2026-08-02", "2026-08-03"), ("2", "2026-09-01", "2026-09-02")
    fixed = (*a[:2], "2026-11-30")
    items = lambda: [i for i in _feed(client, h, days=14)["items"] if i["kind"] == "insider"]  # noqa: E731
    _scan(sdir, [_res("AAA", "LEFT_ZONE", 95.0, earnings=None, **_insider(a, b))], "close", D27_CLOSE)
    _scan(sdir, [_res("AAA", "LEFT_ZONE", 95.0, earnings=None, **_insider(fixed, b))], "open", D30_OPEN)
    assert [i["ts"] for i in items()] == [_ts(D27_CLOSE)]
    _scan(sdir, [_res("AAA", "LEFT_ZONE", 95.0, earnings=None,
                      **_insider(fixed, b, ("0", "2026-07-20", "2026-11-30")))], "close", D30_CLOSE)
    assert [i["ts"] for i in items()] == [_ts(D30_CLOSE), _ts(D27_CLOSE)]


def test_insider_item_from_a_pre_upgrade_snapshot_is_not_doubled(hist):
    client, login, sdir = hist
    h = login("alice")
    buys = (("1", "2026-08-02", "2026-08-03"), ("2", "2026-09-01", "2026-09-02"))
    _scan(sdir, [_res("AAA", "LEFT_ZONE", 95.0, earnings=None, **_insider(*buys, detail=False))],
          "close", D27_CLOSE)
    _scan(sdir, [_res("AAA", "LEFT_ZONE", 95.0, earnings=None, **_insider(*buys))], "close", D30_CLOSE)
    d = [i for i in _feed(client, h, days=14)["items"] if i["kind"] == "insider"]
    assert [i["ts"] for i in d] == [_ts(D27_CLOSE)]


def _two_pass(sdir, main, extra, generated, meta=None, mode="close"):
    """scanner 的真实写法：同一次扫描写两遍，第二遍才有 extra_meta。"""
    global _MTIME
    _MTIME += 1
    src = sdir / "reports" / f"latest-{mode}.json"
    src.write_text(json.dumps({"mode": mode, "generated_et": generated, "regime": {}, "results": main,
                               "extra_results": extra, **({"extra_meta": meta} if meta else {})}),
                   encoding="utf-8")
    os.utime(src, ns=(_MTIME * 10**9, _MTIME * 10**9))
    return mh.record(sdir, now=NOW)


def test_second_pass_of_a_scan_replaces_the_first(hist):
    client, login, sdir = hist
    h = login("alice")
    client.put("/api/m/me/watchlist", json={"tickers": ["AAA", "NEW"]}, headers=h)
    main = [_res("AAA", "LEFT_ZONE", 95.0, prev="LEFT_ZONE", earnings=None)]
    old = _res("NEW", "TREND", 50.0, prev="TREND", earnings=None)
    new = _res("NEW", "PULLBACK", 45.0, prev="TREND", earnings=None,
               **_filing("https://www.sec.gov/new.htm", "2026-11-30"))
    assert _two_pass(sdir, main, [old], D30_CLOSE) == 1
    assert _two_pass(sdir, main, [new], D30_CLOSE, {"n": 1}) == 1
    got = {i["kind"] for i in _feed(client, h, days=14)["items"] if i["ticker"] == "NEW"}
    assert got == {"stop", "filing"}
    mh._seen.clear()                                    # 服务重启：同样的内容不重写
    assert mh.record(sdir, now=NOW) == 0


def test_rescheduled_earnings_only_keep_the_new_date(hist):
    client, login, sdir = hist
    h = login("alice")

    def dates():
        return [i["date"] for i in _feed(client, h, days=14)["items"] if i["kind"] == "earnings"]

    def day(mode, generated, earnings):
        _scan(sdir, [_res("AAA", "LEFT_ZONE", 95.0, prev="LEFT_ZONE", earnings=earnings)], mode, generated)

    day("close", D27_CLOSE, "2026-12-02")
    day("open", D30_OPEN, "2026-12-04")
    assert dates() == ["2026-12-04"]
    day("close", D30_CLOSE, None)                       # 没取到日历，不算取消
    assert dates() == ["2026-12-04"]


def test_next_quarter_date_on_the_day_itself_is_not_a_reschedule(hist):
    client, login, sdir = hist
    h = login("alice")
    _scan(sdir, [_res("AAA", "LEFT_ZONE", 95.0, earnings="2026-11-30")], "close", D27_CLOSE)
    _scan(sdir, [_res("AAA", "LEFT_ZONE", 95.0, earnings="2027-02-20")], "close", D30_CLOSE)
    assert [i["date"] for i in _feed(client, h, days=14)["items"] if i["kind"] == "earnings"] == ["2026-11-30"]


def test_small_insider_amounts_are_not_zero_million():
    assert [context.usd_short(v) for v in (900, 25100, 999_400, 999_600, 2.5e6, 1.25e9)] == [
        "$900", "$25K", "$999K", "$1.0M", "$2.5M", "$1.25B"]


def test_split_note_is_dated_from_the_split_on(hist):
    """拆股前的几份扫描，价和价值区对得上，不该冒出「请重新设」。"""
    from app.mobile import quotes, store
    client, login, sdir = hist
    h = login("alice")
    client.put("/api/m/me/zones/AAA", json={"lo": 90, "hi": 100}, headers=h)
    with store.connect() as con:
        con.execute("UPDATE zones SET updated = '2026-11-01'")
    quotes._remember_split("AAA", {"day": "2026-11-30", "ratio": 10.0})
    _scan(sdir, [_res("AAA", "LEFT_ZONE", 95.0, prev="LEFT_ZONE", earnings=None)], "close", D27_CLOSE)
    _scan(sdir, [_res("AAA", "LEFT_ZONE", 9.5, prev="LEFT_ZONE", earnings=None)], "close", D30_CLOSE)
    got = [i for i in _feed(client, h, days=14)["items"] if i["kind"] == "floor"]
    assert [i["ts"] for i in got] == [_ts(D30_CLOSE)] and got[0]["title"].endswith("请重新设")
