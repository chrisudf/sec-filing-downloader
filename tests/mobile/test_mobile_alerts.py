# -*- coding: utf-8 -*-
"""盘中提醒：价格提醒的增删和触发、zone_live、静音里触发的补推、检查循环的时段和上限。

报价和发送全部是假的（不联网）。假 scanner 目录和用户库沿用 test_mobile_service 的 env
（默认价值区 AAA 90–100、BBB 40–50）。
"""
import asyncio
import sqlite3
from datetime import datetime, timezone

import pytest

from app.mobile import alerts
from app.mobile import store
from tests.mobile.test_mobile_push import TOKEN_A, TOKEN_B, FakeExpo
from tests.mobile.test_mobile_service import env  # noqa: F401 —— fixture

# 2026-12-01 是周二。纽约冬令时 = UTC-5
OPEN = datetime(2026, 12, 1, 15, 0, tzinfo=timezone.utc)        # 纽约 10:00，常规时段
PRE = datetime(2026, 12, 1, 10, 0, tzinfo=timezone.utc)         # 纽约 05:00，盘前
NIGHT = datetime(2026, 12, 1, 3, 0, tzinfo=timezone.utc)        # 纽约前一天 22:00，不在时段里
SATURDAY = datetime(2026, 12, 5, 15, 0, tzinfo=timezone.utc)
BNE = {"start": "22:00", "end": "07:30", "tz": "Australia/Brisbane"}    # 布里斯班 = UTC+10


class Quotes:
    """假报价源：prices 里给什么价就回什么（成交时间 = 请求那一刻），记下每次问了哪些票。"""

    def __init__(self, **prices):
        self.prices = dict(prices)
        self.asked: list[list[str]] = []
        self.now = OPEN
        self.ext: dict[str, tuple[str, float]] = {}
        self.age = 0.0

    async def __call__(self, tickers):
        self.asked.append(list(tickers))
        ts = int(self.now.timestamp() - self.age)
        out = {}
        for t in tickers:
            if t not in self.prices:
                out[t] = None
                continue
            q = {"price": self.prices[t], "time": ts, "ext": None, "market": "regular"}
            if t in self.ext:
                session, px = self.ext[t]
                q["ext"] = {"session": session, "price": px, "time": ts}
                q["time"] = ts - 8 * 3600
            out[t] = q
        return out


def _tick(quotes, expo, now=OPEN):
    quotes.now = now
    return asyncio.run(alerts.tick(now=now, quotes=quotes, post=expo))


def _uid(h):
    return store.user_for_token(h["Authorization"].split()[1])["id"]


@pytest.fixture
def user(env, monkeypatch):   # noqa: F811
    """一个登记了设备的用户，服务器两个开关都开着。"""
    client, login, sdir = env
    monkeypatch.setenv("MOBILE_PUSH", "1")
    monkeypatch.setenv("MOBILE_ALERTS", "1")
    h = login("alice")
    client.put("/api/m/me/devices", json={"token": TOKEN_A, "platform": "ios"}, headers=h)
    return client, h, login


def _add(client, h, ticker, kind, price):
    r = client.post("/api/m/me/alerts", json={"ticker": ticker, "kind": kind, "price": price}, headers=h)
    assert r.status_code == 200, r.text
    return r.json()


# --------------------------------------------------------------------------
# 接口
# --------------------------------------------------------------------------

def test_alert_crud(env):   # noqa: F811
    client, login, _ = env
    h, other = login("alice"), login("bob")
    assert client.get("/api/m/me/alerts").status_code == 401
    assert client.get("/api/m/me/alerts", headers=h).json() == {
        "alerts": [], "max": 50, "server_enabled": False}       # 服务器没开：照常能增删
    d = _add(client, h, " nvda ", "above", 150)
    assert d["max"] == 50 and d["server_enabled"] is False
    (a,) = d["alerts"]
    assert set(a) == {"id", "ticker", "kind", "price", "created", "triggered_at"}
    assert (a["ticker"], a["kind"], a["price"], a["triggered_at"]) == ("NVDA", "above", 150.0, None)
    _add(client, h, "NVDA", "below", 120.5)
    assert [x["kind"] for x in client.get("/api/m/me/alerts", headers=h).json()["alerts"]] == ["below", "above"]

    # 别人看不到、删不掉、重开不了我的
    assert client.get("/api/m/me/alerts", headers=other).json()["alerts"] == []
    assert client.delete(f"/api/m/me/alerts/{a['id']}", headers=other).status_code == 404
    assert client.post(f"/api/m/me/alerts/{a['id']}/rearm", headers=other).status_code == 404
    d = client.delete(f"/api/m/me/alerts/{a['id']}", headers=h).json()
    assert [x["kind"] for x in d["alerts"]] == ["below"]
    assert client.delete(f"/api/m/me/alerts/{a['id']}", headers=h).status_code == 404
    assert client.delete("/api/m/me/alerts/abc", headers=h).status_code == 422


@pytest.mark.parametrize("body", [
    {"ticker": "bad$$", "kind": "above", "price": 1},
    {"ticker": "NVDA", "kind": "cross", "price": 1},
    {"ticker": "NVDA", "kind": "above", "price": 0},
    {"ticker": "NVDA", "kind": "above", "price": -5},
    {"ticker": "NVDA", "kind": "above", "price": 2_000_000},
])
def test_alert_validation(env, body):   # noqa: F811
    client, login, _ = env
    r = client.post("/api/m/me/alerts", json=body, headers=login("alice"))
    assert r.status_code == 400


def test_alert_validation_shapes(env):   # noqa: F811
    client, login, _ = env
    h = login("alice")
    assert client.post("/api/m/me/alerts", json={"ticker": "NVDA", "kind": "above"}, headers=h).status_code == 422
    assert client.post("/api/m/me/alerts", json={"ticker": "NVDA", "kind": "above", "price": "x"},
                       headers=h).status_code == 422
    with pytest.raises(store.AlertError):
        store.add_alert(_uid(h), "NVDA", "above", float("nan"))
    with pytest.raises(store.AlertError):
        store.add_alert(_uid(h), "NVDA", "above", float("inf"))


def test_alert_limit_and_duplicate(env, monkeypatch):   # noqa: F811
    client, login, _ = env
    h = login("alice")
    monkeypatch.setattr(store, "MAX_ALERTS", 3)
    _add(client, h, "AAA", "above", 100)
    r = client.post("/api/m/me/alerts", json={"ticker": "AAA", "kind": "above", "price": 100}, headers=h)
    assert r.status_code == 400 and r.json()["code"] == "alert_duplicate"
    _add(client, h, "AAA", "above", 101)
    assert _add(client, h, "AAA", "below", 100)["max"] == 3
    r = client.post("/api/m/me/alerts", json={"ticker": "BBB", "kind": "above", "price": 1}, headers=h)
    assert r.status_code == 400 and r.json()["code"] == "alert_limit"
    assert len(client.get("/api/m/me/alerts", headers=login("bob")).json()["alerts"]) == 0     # 各人各算


def test_server_enabled_needs_both_switches(env, monkeypatch):   # noqa: F811
    client, login, _ = env
    h = login("alice")
    monkeypatch.setenv("MOBILE_ALERTS", "1")
    assert client.get("/api/m/me/alerts", headers=h).json()["server_enabled"] is False     # 推送本身没开
    assert client.get("/api/m/me/notify", headers=h).json()["alerts_enabled"] is False
    monkeypatch.setenv("MOBILE_PUSH", "1")
    assert client.get("/api/m/me/alerts", headers=h).json()["server_enabled"] is True
    assert client.get("/api/m/me/notify", headers=h).json()["alerts_enabled"] is True
    monkeypatch.delenv("MOBILE_ALERTS")
    assert client.get("/api/m/me/alerts", headers=h).json()["server_enabled"] is False
    assert client.get("/api/m/me/notify", headers=h).json()["server_enabled"] is True      # 扫描推送照常


def test_zone_live_pref_defaults_off_and_old_apps_are_unaffected(env):   # noqa: F811
    client, login, _ = env
    h = login("alice")
    assert client.get("/api/m/me/notify", headers=h).json()["prefs"]["zone_live"] is False
    # 老 app 只发它认识的键：zone_live 不动
    r = client.put("/api/m/me/notify", json={"zone_live": True}, headers=h)
    assert r.json()["prefs"]["zone_live"] is True
    r = client.put("/api/m/me/notify", json={"state": False}, headers=h)
    assert r.json()["prefs"] == {"state": False, "filing": True, "insider": True, "calendar": False,
                                 "zone_live": True, "brief": True}


def test_old_database_gets_zone_live_column(tmp_path):
    path = tmp_path / "old.db"
    con = sqlite3.connect(path)
    con.executescript("""
        CREATE TABLE users (id INTEGER PRIMARY KEY, name TEXT NOT NULL UNIQUE,
                            is_owner INTEGER NOT NULL DEFAULT 0, created REAL NOT NULL);
        CREATE TABLE notify_prefs (user_id INTEGER PRIMARY KEY, state INTEGER NOT NULL,
                                   filing INTEGER NOT NULL, insider INTEGER NOT NULL, calendar INTEGER NOT NULL);
        INSERT INTO users VALUES (1, 'alice', 0, 1.0);
        INSERT INTO notify_prefs VALUES (1, 0, 1, 1, 1);
    """)
    con.commit()
    con.close()
    assert store.get_prefs(1, path=path) == {"state": False, "filing": True, "insider": True,
                                             "calendar": True, "zone_live": False, "brief": True}
    assert store.set_prefs(1, {"zone_live": True}, path=path)["zone_live"] is True
    assert store.list_alerts(1, path=path) == []


# --------------------------------------------------------------------------
# 价格提醒：触发
# --------------------------------------------------------------------------

def test_price_alert_fires_once_then_waits_for_rearm(user):
    client, h, _ = user
    _add(client, h, "NVDA", "above", 150)
    _add(client, h, "NVDA", "below", 120)
    q, expo = Quotes(NVDA=149.99), FakeExpo()
    assert _tick(q, expo) == 0 and q.asked == [["NVDA"]]
    q.prices["NVDA"] = 150.0                                   # 到了设的价（含等于）
    assert _tick(q, expo) == 1
    (msg,) = expo.sent
    assert msg["to"] == TOKEN_A and msg["title"] == "NVDA"
    assert msg["data"] == {"url": "/ticker/NVDA", "focus": "alerts"}
    assert msg["body"] == "盘中涨到 150.00，到了你设的 150.00" and msg["priority"] == "high"
    by = {a["kind"]: a for a in client.get("/api/m/me/alerts", headers=h).json()["alerts"]}
    assert by["above"]["triggered_at"] == OPEN.timestamp() and by["below"]["triggered_at"] is None
    assert [a["kind"] for a in client.get("/api/m/me/alerts", headers=h).json()["alerts"]] == ["below", "above"]

    q.prices["NVDA"] = 160.0                                   # 触发过的不再推
    assert _tick(q, expo) == 0 and len(expo.sent) == 1
    # 重新打开：现价还在那一边，下一轮就再响一次
    d = client.post(f"/api/m/me/alerts/{by['above']['id']}/rearm", headers=h).json()
    assert all(a["triggered_at"] is None for a in d["alerts"])
    assert _tick(q, expo) == 1 and expo.sent[-1]["body"] == "盘中涨到 160.00，到了你设的 150.00"
    q.prices["NVDA"] = 119.5
    assert _tick(q, expo) == 1 and expo.sent[-1]["body"] == "盘中跌到 119.50，到了你设的 120.00"
    assert _tick(q, expo) == 0                                 # 两条都触发过了：这只票不用再问
    assert q.asked[-1] == ["NVDA"] and len(q.asked) == 5


def test_several_tickers_in_one_round_make_one_notification(user):
    client, h, _ = user
    _add(client, h, "AAA", "above", 10)
    _add(client, h, "BBB", "below", 50)
    _add(client, h, "CCC", "above", 5)
    q, expo = Quotes(AAA=11, BBB=49, CCC=1), FakeExpo()
    assert _tick(q, expo) == 1
    (msg,) = expo.sent
    assert msg["title"] == "2 条盘中提醒" and msg["data"] == {"url": "/feed"}
    assert msg["body"].splitlines() == ["AAA 盘中涨到 11.00，到了你设的 10.00",
                                        "BBB 盘中跌到 49.00，到了你设的 50.00"]


def test_each_user_gets_only_their_own_alerts(user):
    client, h, login = user
    bob = login("bob")
    client.put("/api/m/me/devices", json={"token": TOKEN_B, "platform": "android"}, headers=bob)
    _add(client, h, "AAA", "above", 10)
    _add(client, bob, "AAA", "above", 20)
    q, expo = Quotes(AAA=15), FakeExpo()
    assert _tick(q, expo) == 1 and [m["to"] for m in expo.sent] == [TOKEN_A]
    assert q.asked == [["AAA"]]                                # 两个人的同一只票只问一次
    assert client.get("/api/m/me/alerts", headers=bob).json()["alerts"][0]["triggered_at"] is None


def test_premarket_trade_counts_and_stale_quotes_do_not(user):
    client, h, _ = user
    _add(client, h, "NVDA", "above", 150)
    q, expo = Quotes(NVDA=151), FakeExpo()
    # 盘前还没成交：拿到的是昨天的收盘价（成交时间是十几个小时前），不能拿来触发
    q.age = 13 * 3600
    assert _tick(q, expo, now=PRE) == 0
    assert client.get("/api/m/me/alerts", headers=h).json()["alerts"][0]["triggered_at"] is None
    # 盘前有成交了：用盘前那一笔
    q.age = 0
    q.prices["NVDA"] = 140
    q.ext["NVDA"] = ("pre", 152.5)
    assert _tick(q, expo, now=PRE) == 1
    assert expo.sent[0]["body"] == "盘前涨到 152.50，到了你设的 150.00"


def test_no_quote_polling_outside_trading_hours(user):
    client, h, _ = user
    _add(client, h, "NVDA", "above", 150)
    q, expo = Quotes(NVDA=999), FakeExpo()
    assert _tick(q, expo, now=NIGHT) == 0 and _tick(q, expo, now=SATURDAY) == 0
    assert q.asked == [] and expo.sent == []
    # 夏令时：7 月纽约是 UTC-4，UTC 08:30 = 纽约 04:30（盘前）；冬令时同一个 UTC 时间是 03:30（没开）
    assert alerts.mobile_stream.ny_session(datetime(2026, 7, 1, 8, 30, tzinfo=timezone.utc).timestamp()) == "pre"
    assert alerts.mobile_stream.ny_session(datetime(2026, 12, 1, 8, 30, tzinfo=timezone.utc).timestamp()) is None


def test_ticker_without_quote_just_waits(user):
    client, h, _ = user
    _add(client, h, "ZZZZ", "above", 1)
    q, expo = Quotes(), FakeExpo()
    assert _tick(q, expo) == 0 and q.asked == [["ZZZZ"]]


def test_round_is_capped_and_price_alerts_come_first(user, monkeypatch):
    client, h, _ = user
    monkeypatch.setattr(alerts, "MAX_TICKERS", 3)
    monkeypatch.setattr(alerts.mobile_quotes, "MAX_TICKERS", 2)
    client.put("/api/m/me/notify", json={"zone_live": True}, headers=h)    # 名单 AAA / BBB 有默认价值区
    for t in ("TA", "TB", "AAA"):
        _add(client, h, t, "above", 1000)
    q, expo = Quotes(), FakeExpo()
    _tick(q, expo)
    assert q.asked == [["TA", "TB"], ["AAA"]]                  # 提醒的票先保；BBB 这一轮没看；一次最多问 2 只


def test_disabled_users_are_skipped(user):
    client, h, _ = user
    _add(client, h, "NVDA", "above", 150)
    store.set_disabled(_uid(h), True)
    q, expo = Quotes(NVDA=151), FakeExpo()
    assert _tick(q, expo) == 0 and q.asked == []


# --------------------------------------------------------------------------
# 静音、重试
# --------------------------------------------------------------------------

def test_alert_during_quiet_hours_is_triggered_then_summarised_afterwards(user):
    client, h, _ = user
    client.put("/api/m/me/notify", json={"quiet": BNE}, headers=h)
    _add(client, h, "AAA", "above", 10)
    _add(client, h, "BBB", "below", 50)
    q, expo = Quotes(AAA=11, BBB=60), FakeExpo()
    quiet1 = datetime(2026, 12, 1, 15, 0, tzinfo=timezone.utc)     # 布里斯班 01:00（静音里），纽约 10:00
    assert _tick(q, expo, now=quiet1) == 0 and expo.sent == []
    a = next(x for x in client.get("/api/m/me/alerts", headers=h).json()["alerts"] if x["ticker"] == "AAA")
    assert a["triggered_at"] == quiet1.timestamp()                 # 价格是这时候到的：已经记成触发
    q.prices["BBB"] = 49
    quiet2 = datetime(2026, 12, 1, 20, 0, tzinfo=timezone.utc)     # 布里斯班 06:00，还在静音里
    assert _tick(q, expo, now=quiet2) == 0 and expo.sent == []
    # 静音结束（布里斯班 07:30 = UTC 21:30 = 纽约 16:30）：合成一条补推
    after = datetime(2026, 12, 1, 21, 31, tzinfo=timezone.utc)
    assert _tick(q, expo, now=after) == 1
    (msg,) = expo.sent
    assert msg["title"] == "2 条盘中提醒" and msg["data"] == {"url": "/feed"}
    assert msg["body"].splitlines() == ["AAA 盘中涨到 11.00，到了你设的 10.00",
                                        "BBB 盘中跌到 49.00，到了你设的 50.00"]     # 说的是触发那一刻的时段和价
    assert _tick(q, expo, now=after) == 0 and len(expo.sent) == 1


def test_quiet_summary_goes_out_even_after_the_market_closed(user):
    client, h, _ = user
    # 静音到纽约时间半夜才结束：补推不依赖开盘
    client.put("/api/m/me/notify", json={"quiet": {"start": "09:00", "end": "23:00",
                                                   "tz": "America/New_York"}}, headers=h)
    _add(client, h, "AAA", "above", 10)
    q, expo = Quotes(AAA=11), FakeExpo()
    assert _tick(q, expo, now=OPEN) == 0
    late = datetime(2026, 12, 2, 4, 30, tzinfo=timezone.utc)       # 纽约 23:30，不在交易时段
    assert _tick(q, expo, now=late) == 1 and len(q.asked) == 1
    assert expo.sent[0]["title"] == "AAA"


def test_push_outage_keeps_the_message_for_the_next_round(user):
    client, h, _ = user
    _add(client, h, "AAA", "above", 10)
    q, expo = Quotes(AAA=11), FakeExpo()
    expo.status = 503
    assert _tick(q, expo) == 0
    assert client.get("/api/m/me/alerts", headers=h).json()["alerts"][0]["triggered_at"] is not None
    expo.status = 200
    assert _tick(q, expo) == 1 and expo.sent[-1]["body"].startswith("盘中涨到 11.00")
    assert _tick(q, expo) == 0


def test_expo_retry_does_not_resend_to_devices_already_reached_directly(user, monkeypatch, tmp_path):
    """安卓直发成功、iOS 那边 Expo 临时失败：整份留到下一轮，已经直发到的安卓不再收一次。"""
    from tests.mobile.test_mobile_fcm import FCM_A, FakeFcm
    from app.mobile import fcm
    key = tmp_path / "fcm.json"
    key.write_text("{}")
    monkeypatch.setenv("FCM_SERVICE_ACCOUNT", str(key))
    monkeypatch.setattr(fcm, "access", lambda: ("proj", "tok"))
    monkeypatch.setattr(alerts, "_direct_sent", {})
    client, h, _ = user
    client.put("/api/m/me/devices", json={"token": TOKEN_B, "platform": "android", "fcm": FCM_A},
               headers=h)
    _add(client, h, "AAA", "above", 10)
    q, expo, fake = Quotes(AAA=11), FakeExpo(), FakeFcm()
    expo.status = 503

    def tick():
        q.now = OPEN
        return asyncio.run(alerts.tick(now=OPEN, quotes=q, post=expo, fcm_post=fake))

    assert tick() == 0 and len(fake.sent) == 1                  # 安卓直发到了，iOS 没发出去
    expo.status = 200
    assert tick() == 2
    assert len(fake.sent) == 1                                  # 安卓没再收一次
    assert [m["to"] for m in expo.sent] == [TOKEN_A, TOKEN_A]   # iOS 第二轮补上
    assert store.get_outbox() == {} and alerts._direct_sent == {}


def test_trigger_and_outbox_are_one_transaction(user, monkeypatch):
    """记成已触发和写进 outbox 是一个事务：写 outbox 失败的话提醒也不算触发，下一轮还能推。"""
    client, h, _ = user
    _add(client, h, "AAA", "above", 10)
    q, expo = Quotes(AAA=11), FakeExpo()
    real = store.connect

    class Boom:
        def __init__(self, con):
            self.con = con

        def __enter__(self):
            self.inner = self.con.__enter__()
            return self

        def __exit__(self, *a):
            return self.con.__exit__(*a)

        def execute(self, sql, *args):
            if sql.startswith("INSERT INTO alert_outbox"):
                raise sqlite3.OperationalError("disk I/O error")
            return self.inner.execute(sql, *args)

    monkeypatch.setattr(store, "connect", lambda path=None: Boom(real(path)))
    with pytest.raises(sqlite3.OperationalError):
        store.trigger_alert(store.pending_alerts()[0]["id"], OPEN.timestamp(), "x")
    monkeypatch.setattr(store, "connect", real)
    assert client.get("/api/m/me/alerts", headers=h).json()["alerts"][0]["triggered_at"] is None
    assert _tick(q, expo) == 1


def test_unsent_messages_expire_and_are_dropped_without_devices(user):
    client, h, _ = user
    _add(client, h, "AAA", "above", 10)
    q, expo = Quotes(AAA=11), FakeExpo()
    client.put("/api/m/me/notify", json={"quiet": {"start": "00:00", "end": "23:59", "tz": "UTC"}}, headers=h)
    assert _tick(q, expo) == 0 and len(store.get_outbox()) == 1
    client.put("/api/m/me/notify", json={"quiet": None}, headers=h)
    later = datetime(2026, 12, 2, 16, 0, tzinfo=timezone.utc)      # 过了 24 小时：不补了
    assert _tick(q, expo, now=later) == 0 and store.get_outbox() == {} and expo.sent == []

    _add(client, h, "BBB", "above", 10)
    client.delete(f"/api/m/me/devices/{TOKEN_A}", headers=h)       # 触发时已经没有设备
    q.prices["BBB"] = 11
    assert _tick(q, expo, now=later) == 0 and store.get_outbox() == {}
    assert any(a["triggered_at"] for a in client.get("/api/m/me/alerts", headers=h).json()["alerts"])


def test_dead_device_is_removed(user):
    client, h, _ = user
    _add(client, h, "AAA", "above", 10)
    q, expo = Quotes(AAA=11), FakeExpo()
    expo.errors[TOKEN_A] = "DeviceNotRegistered"
    assert _tick(q, expo) == 0
    assert store.get_devices(_uid(h)) == [] and store.get_outbox() == {}


# --------------------------------------------------------------------------
# zone_live
# --------------------------------------------------------------------------

@pytest.fixture
def live(user):
    client, h, login = user
    client.put("/api/m/me/notify", json={"zone_live": True}, headers=h)
    return client, h, login


def test_zone_live_reports_entering_and_breaking_once_a_day(live):
    client, h, _ = live                                            # AAA 默认价值区 90–100
    q, expo = Quotes(AAA=105, BBB=60), FakeExpo()
    assert _tick(q, expo) == 0 and sorted(q.asked[0]) == ["AAA", "BBB"]     # 第一次看到：只记位置
    q.prices["AAA"] = 99.5
    assert _tick(q, expo) == 1
    assert expo.sent[-1]["title"] == "AAA"
    assert expo.sent[-1]["data"] == {"url": "/ticker/AAA", "focus": "zone"}
    assert expo.sent[-1]["body"] == "盘中进入价值区：现价 99.50，区间 90–100"
    q.prices["AAA"] = 101                                          # 在上沿来回穿：当天不再响
    assert _tick(q, expo) == 0
    q.prices["AAA"] = 99
    assert _tick(q, expo) == 0
    q.prices["AAA"] = 89                                           # 跌破下沿是另一个方向：报
    assert _tick(q, expo) == 1
    assert expo.sent[-1]["body"] == "盘中跌破价值区下沿：现价 89.00，下沿 90"
    q.prices["AAA"] = 95                                           # 从下沿以下回到区内：不算「进入」
    assert _tick(q, expo) == 0
    q.prices["AAA"] = 89
    assert _tick(q, expo) == 0                                     # 当天第二次跌破：不再响
    assert len(expo.sent) == 2

    # 第二天（纽约日期变了）又可以各响一次
    next_day = datetime(2026, 12, 2, 15, 0, tzinfo=timezone.utc)
    q.prices["AAA"] = 95
    assert _tick(q, expo, now=next_day) == 0
    q.prices["AAA"] = 89
    assert _tick(q, expo, now=next_day) == 1 and "跌破价值区下沿" in expo.sent[-1]["body"]


def test_zone_live_straight_from_above_to_below_reports_the_break(live):
    client, h, _ = live
    q, expo = Quotes(AAA=105), FakeExpo()
    _tick(q, expo)
    q.prices["AAA"] = 85                                           # 跳空直接到下沿以下
    assert _tick(q, expo) == 1 and "跌破价值区下沿" in expo.sent[-1]["body"]


def test_zone_live_uses_own_zone_and_rebaselines_when_it_changes(live):
    client, h, _ = live
    q, expo = Quotes(AAA=105), FakeExpo()
    _tick(q, expo)
    # 把价值区改成 100–110：105 一下子「在区内」了，但这是区间变了，不是行情
    client.put("/api/m/me/zones/AAA", json={"lo": 100, "hi": 110}, headers=h)
    assert _tick(q, expo) == 0
    q.prices["AAA"] = 112
    assert _tick(q, expo) == 0
    q.prices["AAA"] = 108                                          # 按自己填的区间报
    assert _tick(q, expo) == 1
    assert expo.sent[-1]["body"] == "盘中进入价值区：现价 108.00，区间 100–110"


def test_zone_live_is_opt_in_needs_a_device_and_a_zone(user):
    client, h, login = user
    q, expo = Quotes(AAA=105, BBB=60, IDX=500), FakeExpo()
    assert _tick(q, expo) == 0 and q.asked == []                   # 默认关：一只票都不问
    bob = login("bob")                                             # 开了但没登记设备：也不问
    client.put("/api/m/me/notify", json={"zone_live": True}, headers=bob)
    assert _tick(q, expo) == 0 and q.asked == []
    client.put("/api/m/me/notify", json={"zone_live": True}, headers=h)
    _tick(q, expo)
    assert sorted(q.asked[0]) == ["AAA", "BBB"]                    # IDX 没有价值区：不问


def test_zone_live_and_price_alert_on_one_ticker_share_a_notification(live):
    client, h, _ = live
    _add(client, h, "AAA", "below", 99.8)
    q, expo = Quotes(AAA=105), FakeExpo()
    _tick(q, expo)
    q.prices["AAA"] = 99.5
    assert _tick(q, expo) == 1
    (msg,) = expo.sent
    assert msg["title"] == "AAA" and msg["data"] == {"url": "/ticker/AAA", "focus": "zone"}
    assert msg["body"].splitlines() == ["盘中跌到 99.50，到了你设的 99.80",
                                        "盘中进入价值区：现价 99.50，区间 90–100"]


# --------------------------------------------------------------------------
# 纯函数、开关
# --------------------------------------------------------------------------

def test_live_price_picks_extended_trade_and_rejects_stale():
    now = 1_000_000.0
    assert alerts.live_price(None, now) is None
    assert alerts.live_price({"price": 10.0, "time": now - 60, "ext": None}, now) == (10.0, "regular")
    assert alerts.live_price({"price": 10.0, "time": now - alerts.FRESH - 1, "ext": None}, now) is None
    assert alerts.live_price({"price": 10.0, "time": None, "ext": None}, now) is None
    q = {"price": 10.0, "time": now - 9999, "ext": {"session": "post", "price": 11.0, "time": now - 5}}
    assert alerts.live_price(q, now) == (11.0, "post")


def test_digest_truncates_long_lists():
    rows = [{"ticker": f"T{i}", "text": "x"} for i in range(6)]
    msg = alerts.digest(rows)
    assert msg["title"] == "6 条盘中提醒" and msg["body"].splitlines()[-1] == "…还有 2 条"
    assert len(msg["body"].splitlines()) == alerts.DIGEST_LINES + 1


def test_loop_only_starts_with_both_switches(monkeypatch):
    async def started():
        task = alerts.start()
        await alerts.stop(task)
        return task is not None
    monkeypatch.delenv("MOBILE_PUSH", raising=False)
    monkeypatch.delenv("MOBILE_ALERTS", raising=False)
    assert asyncio.run(started()) is False
    monkeypatch.setenv("MOBILE_ALERTS", "1")
    assert asyncio.run(started()) is False
    monkeypatch.setenv("MOBILE_PUSH", "1")
    monkeypatch.setattr(alerts, "tick", lambda: asyncio.sleep(0))
    assert asyncio.run(started()) is True
    monkeypatch.setenv("MOBILE_ALERTS_INTERVAL", "5")
    assert alerts.interval() == 30.0                               # 最小 30 秒
    monkeypatch.setenv("MOBILE_ALERTS_INTERVAL", "x")
    assert alerts.interval() == 60.0


SPLIT = {"day": "2026-12-01", "ratio": 10.0}


class SplitQuotes(Quotes):
    split = None

    async def __call__(self, tickers):
        out = await super().__call__(tickers)
        return {t: {**q, "split": self.split} if q and self.split else q for t, q in out.items()}


def _backdate(day="2026-11-01"):
    ts = datetime.fromisoformat(day).timestamp()
    with store.connect() as con:
        con.execute("UPDATE price_alerts SET created = ?", (ts,))
        con.execute("UPDATE zones SET updated = ?", (day,))


def test_split_asks_to_reset_instead_of_firing(live):
    client, h, _ = live
    client.put("/api/m/me/zones/AAA", json={"lo": 90, "hi": 120}, headers=h)
    _add(client, h, "AAA", "below", 80)
    _backdate()
    q, expo = SplitQuotes(AAA=160, BBB=60), FakeExpo()
    assert _tick(q, expo) == 0
    q.prices["AAA"], q.split = 16.1, SPLIT
    assert _tick(q, expo) == 1
    assert expo.sent[-1]["body"].split("\n") == [
        "12-01 1 拆 10，你设的 80.00 是拆股前的价，请重设",
        "12-01 1 拆 10，你填的价值区 90–120 是拆股前的，请重设"]
    assert _tick(q, expo) == 0                                              # 只说一次
    # 拆股后重设的照常比
    (a,) = client.get("/api/m/me/alerts", headers=h).json()["alerts"]
    client.post(f"/api/m/me/alerts/{a['id']}/rearm", headers=h)
    client.put("/api/m/me/zones/AAA", json={"lo": 9, "hi": 12}, headers=h)
    assert _tick(q, expo) == 1 and "盘中跌到 16.10，到了你设的 80.00" in expo.sent[-1]["body"]
    q.prices["AAA"] = 11
    assert _tick(q, expo) == 1 and "盘中进入价值区" in expo.sent[-1]["body"]
    # 过了一周报价不再带拆股：旧区间也不会突然报「跌破」
    client.put("/api/m/me/zones/AAA", json={"lo": 90, "hi": 120}, headers=h)
    _backdate()
    _tick(q, expo)
    q.split, n = None, len(expo.sent)
    assert _tick(q, expo) == 0 and len(expo.sent) == n


def test_default_zone_before_a_split_stays_quiet(live):
    q, expo = SplitQuotes(AAA=105, BBB=60), FakeExpo()                      # AAA 默认区间 90–100
    _tick(q, expo)
    q.prices["AAA"], q.split = 10.5, SPLIT
    assert _tick(q, expo) == 0 and store.get_zone_live(1)["AAA"]["pos"] == "split"


def test_price_jump_is_reported_with_a_warning(user):
    """拆股当天开盘前 Yahoo 还没登记：照常推，加一句先核对。"""
    client, h, _ = user
    _add(client, h, "AAA", "below", 80)
    q, expo = Quotes(AAA=160), FakeExpo()
    _tick(q, expo)
    q.prices["AAA"] = 16
    assert _tick(q, expo) == 1 and expo.sent[-1]["body"].endswith(alerts.JUMP_NOTE)
    assert alerts.jumped(50, 100) and alerts.jumped(200, None, 100) and not alerts.jumped(60, 100, None)


def test_reopening_zone_live_starts_from_now(live):
    client, h, _ = live
    q, expo = Quotes(AAA=105, BBB=60), FakeExpo()
    _tick(q, expo)
    client.put("/api/m/me/notify", json={"zone_live": False}, headers=h)
    q.prices["AAA"] = 95
    _tick(q, expo)
    client.put("/api/m/me/notify", json={"zone_live": True}, headers=h)
    assert _tick(q, expo) == 0                                              # 早就在区里了，不是刚进来
    client.put("/api/m/me/notify", json={"zone_live": True}, headers=h)     # 本来就开着：不重记
    q.prices["AAA"] = 85
    assert _tick(q, expo) == 1


def test_old_outbox_rows_without_focus_still_go_out(tmp_path):
    """升级那一刻还没发出去的几条没有 focus：照常发，点开停在页面顶部。"""
    import sqlite3
    db = tmp_path / "m.db"
    with store.connect(db) as con:
        con.execute("INSERT INTO users (name, created) VALUES ('a', 0)")
    old = sqlite3.connect(db)
    old.execute("ALTER TABLE alert_outbox DROP COLUMN focus")
    old.execute("INSERT INTO alert_outbox (user_id, ticker, text, created) VALUES (1, 'AAA', 'x', 1)")
    old.commit()
    old.close()
    (rows,) = store.get_outbox(path=db).values()
    assert alerts.digest(rows)["data"] == {"url": "/ticker/AAA"}
