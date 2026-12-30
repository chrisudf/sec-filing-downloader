# -*- coding: utf-8 -*-
"""手机推送：设备登记、类别开关、比出新事件、合成一条通知、发送失败的处理。

发送函数全部是假的（不联网）。假 scanner 目录和用户库沿用 test_mobile_service 的 env。
"""
import asyncio
from datetime import datetime, timezone

import httpx
import pytest

from app.mobile import push
from app.mobile import store
from tests.mobile.test_mobile_service import SECRET, _res, _write_scan, env  # noqa: F401 —— env 是 fixture

TOKEN_A = "ExponentPushToken[aaaaaaaaaaaaaaaaaaaaaa]"
TOKEN_B = "ExponentPushToken[bbbbbbbbbbbbbbbbbbbbbb]"
DAY1 = "2026-11-27T16:00:00-05:00"
DAY2 = "2026-11-30T16:00:00-05:00"
DAY3 = "2026-12-01T16:00:00-05:00"

FILING = {"8k": {"events": [{"tier": "urgent", "form": "8-K", "filed": "2026-11-30",
                             "labels": [["", "重述", "urgent"]], "snippet": SECRET,
                             "url": "https://www.sec.gov/y.htm"}]}}
INSIDER = {"insider": {"summary": {"n": 2, "n_buyers": 2, "value": 2.5e6, "cluster": True,
                                   "window_days": 180}}}


class FakeExpo:
    """记下每次请求；默认全部成功，可以指定 HTTP 状态、某个 token 的错误或直接抛异常。"""

    def __init__(self):
        self.calls: list[list[dict]] = []
        self.n = 0
        self.status = 200
        self.errors: dict[str, str] = {}
        self.exc: Exception | None = None

    async def __call__(self, messages):
        self.calls.append(messages)
        if self.exc:
            raise self.exc
        if self.status != 200:
            return self.status, {"errors": [{"code": "X", "message": "x"}]}
        self.n += len(messages)
        return 200, {"data": [
            {"status": "error", "message": "m", "details": {"error": self.errors[m["to"]]}}
            if m["to"] in self.errors
            else {"status": "ok", "id": f"ticket-{self.n - len(messages) + i}"}
            for i, m in enumerate(messages)]}

    @property
    def sent(self) -> list[dict]:
        return [m for call in self.calls for m in call]


def _tick(expo, now=None) -> int:
    return asyncio.run(push.tick(post=expo, now=now))


def _quiet(sdir, generated, *rows):
    """一份没有财报 / 申报 / 内部人的尾盘扫描：只有状态和价格。"""
    _write_scan(sdir, [_res(sym, state, close, prev=prev, earnings=None, **extra)
                       for sym, state, close, prev, extra in rows], generated=generated)


def _row(sym, state, close, prev="UPTREND", **extra):
    return sym, state, close, prev, extra


@pytest.fixture
def phone(env):  # noqa: F811
    """一个登记了一台设备、已经记过一次账（基线）的用户。"""
    client, login, sdir = env
    h = login("alice", owner=True)
    _quiet(sdir, DAY1, _row("AAA", "UPTREND", 110.0), _row("BBB", "TREND", 60.0),
           _row("IDX", "UPTREND", 500.0))
    assert client.put("/api/m/me/devices", json={"token": TOKEN_A, "platform": "ios"},
                      headers=h).status_code == 200
    expo = FakeExpo()
    assert _tick(expo) == 0 and expo.calls == []          # 第一次只记账
    return client, h, sdir, expo


# --------------------------------------------------------------------------
# 设备和类别开关
# --------------------------------------------------------------------------

def test_valid_token():
    assert push.valid_token(TOKEN_A)
    assert push.valid_token("ExpoPushToken[abc-DEF_123]")
    for bad in ("", "abc", "ExponentPushToken[]", "ExponentPushToken[a b]",
                "ExponentPushToken[a]x", "x ExponentPushToken[a]", None):
        assert not push.valid_token(bad)


def test_register_and_remove_device(env, monkeypatch):  # noqa: F811
    client, login, _ = env
    a, b = login("a"), login("b")
    assert client.get("/api/m/me/notify", headers=a).json() == {
        "server_enabled": False, "alerts_enabled": False, "devices": 0,
        "prefs": {"state": True, "filing": True, "insider": True, "calendar": False,
                  "zone_live": False, "brief": True},
        "quiet": None}
    monkeypatch.setenv("MOBILE_PUSH", "1")
    r = client.put("/api/m/me/devices", json={"token": TOKEN_A, "platform": "ios"}, headers=a)
    assert r.json()["devices"] == 1 and r.json()["server_enabled"] is True
    client.put("/api/m/me/devices", json={"token": TOKEN_A, "platform": "ios"}, headers=a)
    assert client.get("/api/m/me/notify", headers=a).json()["devices"] == 1      # 重复登记不多一行
    for body in ({"token": "nope", "platform": "ios"}, {"token": TOKEN_B, "platform": "web"}):
        assert client.put("/api/m/me/devices", json=body, headers=a).status_code == 400
    assert client.put("/api/m/me/devices", json={"token": TOKEN_A, "platform": "ios"}).status_code == 401

    # 别人删不掉我的设备
    client.delete(f"/api/m/me/devices/{TOKEN_A}", headers=b)
    assert client.get("/api/m/me/notify", headers=a).json()["devices"] == 1
    # 同一台手机换了登录用户：设备跟着换人，原用户不再收
    client.put("/api/m/me/devices", json={"token": TOKEN_A, "platform": "ios"}, headers=b)
    assert client.get("/api/m/me/notify", headers=a).json()["devices"] == 0
    assert client.get("/api/m/me/notify", headers=b).json()["devices"] == 1
    assert client.delete(f"/api/m/me/devices/{TOKEN_A}", headers=b).json()["devices"] == 0


def test_prefs_partial_update(env):  # noqa: F811
    client, login, _ = env
    h = login("alice")
    r = client.put("/api/m/me/notify", json={"calendar": True, "insider": False}, headers=h)
    assert r.json()["prefs"] == {"state": True, "filing": True, "insider": False, "calendar": True,
                                 "zone_live": False, "brief": True}
    r = client.put("/api/m/me/notify", json={"state": False}, headers=h)
    assert r.json()["prefs"] == {"state": False, "filing": True, "insider": False, "calendar": True,
                                 "zone_live": False, "brief": True}
    assert client.put("/api/m/me/notify", json={"state": "maybe"}, headers=h).status_code == 422


def test_device_cap_keeps_newest(tmp_path):
    db = tmp_path / "d.db"
    uid, _ = store.add_user("a", path=db)
    for i in range(store.MAX_DEVICES + 3):
        store.add_device(uid, f"ExponentPushToken[t{i}]", "ios", path=db)
    tokens = [d["token"] for d in store.get_devices(uid, path=db)]
    assert len(tokens) == store.MAX_DEVICES and "ExponentPushToken[t0]" not in tokens
    assert f"ExponentPushToken[t{store.MAX_DEVICES + 2}]" in tokens


def test_revoking_tokens_also_drops_devices(tmp_path):
    db = tmp_path / "d.db"
    uid, _ = store.add_user("a", path=db)
    other, _ = store.add_user("b", path=db)
    store.add_device(uid, TOKEN_A, "ios", path=db)
    store.add_device(other, TOKEN_B, "ios", path=db)
    store.revoke_tokens("a", path=db)
    assert store.get_devices(uid, path=db) == []
    assert len(store.get_devices(other, path=db)) == 1


def test_poller_is_off_by_default(monkeypatch):
    monkeypatch.delenv("MOBILE_PUSH", raising=False)
    assert push.enabled() is False

    async def go():
        return push.start()
    assert asyncio.run(go()) is None


# --------------------------------------------------------------------------
# 比出新事件
# --------------------------------------------------------------------------

def test_first_scan_only_baselines_then_same_scan_is_ignored(phone):
    _, _, _, expo = phone
    st = store.get_push_state(1)
    assert st["cursor"] == f"close:{DAY1}"
    assert st["snapshot"]["AAA"] == {"state": "UPTREND", "where": "above"}
    assert _tick(expo) == 0 and expo.calls == []          # 同一份扫描不再处理


def test_several_events_become_one_notification(phone):
    _, _, sdir, expo = phone
    _quiet(sdir, DAY2,
           _row("AAA", "LEFT_ZONE", 95.0, **FILING, **INSIDER),      # 进区 + 申报 + 内部人
           _row("BBB", "PULLBACK", 55.0, prev="TREND"),              # 右侧止损
           _row("IDX", "UPTREND", 505.0))                            # 没事
    assert _tick(expo) == 1
    (msg,) = expo.sent
    assert msg["to"] == TOKEN_A
    assert msg["title"] == "尾盘扫描：4 件新事"
    lines = msg["body"].split("\n")
    assert lines[0] in ("BBB 收盘跌破 20 日线，右侧状态结束", "AAA 8-K：重述")   # 要紧的在前
    assert set(lines) == {"BBB 收盘跌破 20 日线，右侧状态结束", "AAA 8-K：重述",
                          "AAA 趋势上方 → 价值区内(左侧)",
                          "AAA 近 180 天 2 名内部人买入，合计 $2.5M"}
    assert msg["data"] == {"url": "/feed"} and msg["priority"] == "high"
    assert msg["sound"] == "default" and msg["channelId"] == "default"
    assert SECRET not in str(msg)                          # 申报摘要和 scanner 的 notes 不进通知
    # 止损当天不再另报一次「右侧持仓 → 回调中」
    assert not any("右侧持仓" in line for line in lines)
    assert _tick(expo) == 0 and len(expo.calls) == 1       # 报过的不再报

    # 下一份扫描里申报和内部人汇总还在（7 天 / 180 天窗口），不重复报
    _quiet(sdir, DAY3, _row("AAA", "LEFT_ZONE", 95.0, prev="LEFT_ZONE", **FILING, **INSIDER),
           _row("BBB", "PULLBACK", 55.0, prev="PULLBACK"), _row("IDX", "UPTREND", 505.0))
    assert _tick(expo) == 0 and len(expo.calls) == 1


def test_single_event_opens_the_ticker(phone):
    _, _, sdir, expo = phone
    _quiet(sdir, DAY2, _row("AAA", "PULLBACK", 108.0), _row("BBB", "TREND", 61.0, prev="TREND"),
           _row("IDX", "UPTREND", 500.0))
    assert _tick(expo) == 1
    (msg,) = expo.sent
    assert msg["title"] == "AAA" and msg["body"] == "趋势上方 → 回调中(20日线下)"
    assert msg["data"] == {"url": "/ticker/AAA"} and "priority" not in msg


def test_long_digest_is_truncated(phone):
    client, h, sdir, expo = phone
    names = ["AAA", "BBB", "IDX", "CCC", "DDD", "EEE"]
    client.put("/api/m/me/watchlist", json={"tickers": names}, headers=h)
    px = {"AAA": 110.0, "BBB": 60.0, "IDX": 500.0}        # 原有三只价格不动，只看状态
    _quiet(sdir, DAY2, _row("AAA", "UPTREND", 110.0), _row("BBB", "TREND", 60.0, prev="TREND"),
           _row("IDX", "UPTREND", 500.0), *[_row(n, "UPTREND", 50.0) for n in names[3:]])
    _tick(expo)                                            # 新加的票只记账
    assert expo.calls == []
    _quiet(sdir, DAY3, *[_row(n, "PULLBACK", px.get(n, 50.0)) for n in names])
    assert _tick(expo) == 1
    body = expo.sent[0]["body"].split("\n")
    assert expo.sent[0]["title"] == "尾盘扫描：6 件新事"
    assert len(body) == push.DIGEST_LINES + 1 and body[-1] == "…还有 2 件"


def test_own_zone_gets_enter_and_break_events(phone):
    client, h, sdir, expo = phone
    client.put("/api/m/me/watchlist", json={"tickers": ["BBB"]}, headers=h)
    client.put("/api/m/me/zones/BBB", json={"lo": 50, "hi": 58}, headers=h)     # 现价 60，在上方
    assert store.get_push_state(1)["snapshot"]["BBB"] == {"state": "TREND", "where": "above"}

    _quiet(sdir, DAY2, _row("BBB", "TREND", 57.0, prev="TREND"))    # 还在 20 日线上，但进了我的区间
    assert _tick(expo) == 1
    assert expo.sent[-1]["body"] == "进入价值区"

    _quiet(sdir, DAY3, _row("BBB", "TREND", 49.0, prev="TREND"))    # 跌破我的下沿
    assert _tick(expo) == 1
    assert expo.sent[-1]["body"] == "跌破价值区下沿"

    _quiet(sdir, "2026-12-02T16:00:00-05:00", _row("BBB", "TREND", 48.0, prev="TREND"))
    assert _tick(expo) == 0                                # 一直在下面不反复报


def test_state_change_under_own_zone_uses_own_labels(phone):
    client, h, sdir, expo = phone
    client.put("/api/m/me/watchlist", json={"tickers": ["IDX"]}, headers=h)
    client.put("/api/m/me/zones/IDX", json={"lo": 450, "hi": 495}, headers=h)
    # scanner 没有 IDX 的价值区，只会说 UPTREND → PULLBACK；按我的区间是进了区内
    _quiet(sdir, DAY2, _row("IDX", "PULLBACK", 490.0))
    assert _tick(expo) == 1
    assert expo.sent[-1]["body"] == "趋势上方 → 价值区内(左侧)"


def test_editing_a_zone_is_not_reported_as_a_market_move(phone):
    client, h, sdir, expo = phone
    # AAA 110，默认区间 90–100：上方。改成 105–115 后变成区内 —— 是我改的，不是行情
    client.put("/api/m/me/zones/AAA", json={"lo": 105, "hi": 115}, headers=h)
    _quiet(sdir, DAY2, _row("AAA", "UPTREND", 110.0), _row("BBB", "TREND", 60.0, prev="TREND"),
           _row("IDX", "UPTREND", 500.0))
    assert _tick(expo) == 0 and expo.calls == []
    # 清掉回到默认，同理
    client.delete("/api/m/me/zones/AAA", headers=h)
    _quiet(sdir, DAY3, _row("AAA", "UPTREND", 110.0), _row("BBB", "TREND", 60.0, prev="TREND"),
           _row("IDX", "UPTREND", 500.0))
    assert _tick(expo) == 0 and expo.calls == []


def test_zone_edit_during_open_scan_drops_the_row(phone):
    client, h, sdir, expo = phone
    _write_scan(sdir, [_res("AAA", "PULLBACK", 97.0, earnings=None)], mode="open",
                generated="2026-11-30T09:45:00-05:00")
    client.put("/api/m/me/zones/AAA", json={"lo": 95, "hi": 99}, headers=h)
    assert "AAA" not in store.get_push_state(1)["snapshot"]     # 盘中状态不进快照
    _quiet(sdir, DAY2, _row("AAA", "LEFT_ZONE", 97.0), _row("BBB", "TREND", 60.0, prev="TREND"),
           _row("IDX", "UPTREND", 500.0))
    _tick(expo)
    assert not [m for m in expo.sent if "AAA" in m["title"] + m["body"]]


def test_open_scan_reports_filings_but_not_state(phone):
    _, _, sdir, expo = phone
    before = store.get_push_state(1)["snapshot"]
    _write_scan(sdir, [_res("AAA", "PULLBACK", 97.0, earnings=None, **FILING),
                       _res("BBB", "PULLBACK", 50.0, prev="TREND", earnings=None)],
                mode="open", generated="2026-11-30T09:45:00-05:00")
    assert _tick(expo) == 1
    assert expo.sent[0]["title"] == "AAA" and expo.sent[0]["body"] == "8-K：重述"
    assert store.get_push_state(1)["snapshot"] == before        # 开盘扫描不动快照


def test_switched_off_categories_are_recorded_not_replayed(phone):
    client, h, sdir, expo = phone
    client.put("/api/m/me/notify", json={"state": False, "filing": False, "insider": False},
               headers=h)
    _quiet(sdir, DAY2, _row("AAA", "LEFT_ZONE", 95.0, **FILING, **INSIDER),
           _row("BBB", "PULLBACK", 55.0, prev="TREND"), _row("IDX", "UPTREND", 500.0))
    assert _tick(expo) == 0 and expo.calls == []
    client.put("/api/m/me/notify", json={"state": True, "filing": True, "insider": True},
               headers=h)
    _quiet(sdir, DAY3, _row("AAA", "LEFT_ZONE", 95.0, prev="LEFT_ZONE", **FILING, **INSIDER),
           _row("BBB", "PULLBACK", 55.0, prev="PULLBACK"), _row("IDX", "UPTREND", 500.0))
    assert _tick(expo) == 0 and expo.calls == []           # 关着的时候发生的事，打开后不补推


def test_calendar_is_opt_in_and_waits_for_the_window(phone):
    client, h, sdir, expo = phone
    rows = lambda earnings: [_res("AAA", "UPTREND", 110.0, earnings=earnings),  # noqa: E731
                             _res("BBB", "TREND", 60.0, prev="TREND", earnings=None),
                             _res("IDX", "UPTREND", 500.0, earnings=None)]
    _write_scan(sdir, rows("2026-12-02"), generated=DAY2)          # 11-30 看 12-02：两天内，但默认关
    assert _tick(expo) == 0
    client.put("/api/m/me/notify", json={"calendar": True}, headers=h)
    _write_scan(sdir, rows("2026-12-02"), generated=DAY3)
    assert _tick(expo) == 0                                # 关着时已经记过，不补推

    _write_scan(sdir, rows("2026-12-10"), generated="2026-12-04T16:00:00-05:00")   # 还有 6 天：不报
    assert _tick(expo) == 0
    _write_scan(sdir, rows("2026-12-10"), generated="2026-12-08T16:00:00-05:00")   # 还有 2 天：报
    assert _tick(expo) == 1
    assert expo.sent[-1]["title"] == "AAA" and expo.sent[-1]["body"] == "财报 12-10"
    _write_scan(sdir, rows("2026-12-10"), generated="2026-12-09T16:00:00-05:00")
    assert _tick(expo) == 0                                # 只报一次


def test_users_get_their_own_events(phone):
    client, _, sdir, expo = phone
    b = {"Authorization": f"Bearer {store.add_user('bob')[1]}"}
    client.put("/api/m/me/watchlist", json={"tickers": ["IDX"]}, headers=b)
    client.put("/api/m/me/devices", json={"token": TOKEN_B, "platform": "android"}, headers=b)
    assert _tick(expo) == 0                                # bob 的基线
    _quiet(sdir, DAY2, _row("AAA", "PULLBACK", 108.0), _row("BBB", "TREND", 60.0, prev="TREND"),
           _row("IDX", "PULLBACK", 480.0))
    assert _tick(expo) == 2
    by = {m["to"]: m for m in expo.sent}
    assert by[TOKEN_A]["title"] == "尾盘扫描：2 件新事"       # alice 看默认名单：AAA 和 IDX
    assert by[TOKEN_B]["title"] == "IDX"                    # bob 只有 IDX
    assert "AAA" not in str(by[TOKEN_B])


def test_no_devices_no_work(env):  # noqa: F811
    _, login, _ = env
    login("alice")
    expo = FakeExpo()
    assert _tick(expo) == 0 and expo.calls == []
    assert store.get_push_state(1)["cursor"] is None       # 没设备的用户不记账


# --------------------------------------------------------------------------
# 发送失败
# --------------------------------------------------------------------------

def _one_event(sdir, generated=DAY2):
    _quiet(sdir, generated, _row("AAA", "PULLBACK", 108.0), _row("BBB", "TREND", 60.0, prev="TREND"),
           _row("IDX", "UPTREND", 500.0))


def test_dead_device_is_removed(phone):
    client, h, sdir, expo = phone
    client.put("/api/m/me/devices", json={"token": TOKEN_B, "platform": "android"}, headers=h)
    expo.errors[TOKEN_A] = "DeviceNotRegistered"
    _one_event(sdir)
    assert _tick(expo) == 1                                # 两台里送到一台
    assert [d["token"] for d in store.get_devices(1)] == [TOKEN_B]
    assert store.get_push_state(1)["cursor"] == f"close:{DAY2}"


@pytest.mark.parametrize("failure", ["500", "429", "network"])
def test_transient_failure_is_retried_next_tick(phone, failure):
    _, _, sdir, expo = phone
    if failure == "network":
        expo.exc = httpx.ConnectError("boom")
    else:
        expo.status = int(failure)
    _one_event(sdir)
    assert _tick(expo) == 0
    assert store.get_push_state(1)["cursor"] == f"close:{DAY1}"     # 没记账
    expo.exc, expo.status = None, 200
    assert _tick(expo) == 1 and expo.sent[-1]["title"] == "AAA"     # 下一轮整份重来
    assert _tick(expo) == 0


def test_rejected_request_is_not_retried(phone):
    _, _, sdir, expo = phone
    expo.status = 400
    _one_event(sdir)
    _tick(expo)
    assert store.get_push_state(1)["cursor"] == f"close:{DAY2}"     # 记账，不再重发同一份
    expo.status = 200
    assert _tick(expo) == 0 and len(expo.calls) == 1


def test_other_ticket_errors_keep_the_device(phone):
    _, _, sdir, expo = phone
    expo.errors[TOKEN_A] = "MessageRateExceeded"
    _one_event(sdir)
    _tick(expo)
    assert [d["token"] for d in store.get_devices(1)] == [TOKEN_A]


def test_batches_of_100():
    expo = FakeExpo()
    messages = [{"to": f"ExponentPushToken[t{i}]", "title": "t", "body": "b"} for i in range(250)]
    result = asyncio.run(push.send(messages, expo))
    assert [len(c) for c in expo.calls] == [100, 100, 50]
    assert result["retry"] is False and result["dead"] == [] and result["errors"] == []
    assert len(result["tickets"]) == 250 and result["tickets"][0] == ("ticket-0", "ExponentPushToken[t0]")


# --------------------------------------------------------------------------
# 静音时段
# --------------------------------------------------------------------------

BNE = {"start": "22:00", "end": "07:30", "tz": "Australia/Brisbane"}      # 布里斯班 = UTC+10，无夏令时


def _utc(hhmm, day="2026-12-01"):
    return datetime.fromisoformat(f"{day}T{hhmm}:00+00:00")


def test_in_quiet_overnight_window_in_users_timezone():
    # 尾盘扫描 06:45 布里斯班 = 前一天 20:45 UTC
    assert push.in_quiet(BNE, _utc("20:45")) is True
    assert push.in_quiet(BNE, _utc("12:00")) is True            # 22:00 当地，含开始
    assert push.in_quiet(BNE, _utc("11:59")) is False           # 21:59 当地
    assert push.in_quiet(BNE, _utc("21:29")) is True            # 07:29 当地
    assert push.in_quiet(BNE, _utc("21:30")) is False           # 07:30 当地，不含结束
    assert push.in_quiet(BNE, _utc("02:00")) is False           # 中午
    assert push.in_quiet(None, _utc("20:45")) is False


def test_in_quiet_same_day_window_and_broken_rows():
    lunch = {"start": "12:00", "end": "13:00", "tz": "UTC"}
    assert push.in_quiet(lunch, _utc("12:30")) and not push.in_quiet(lunch, _utc("13:00"))
    assert not push.in_quiet(lunch, _utc("11:59"))
    # 夏令时地区按当地墙上时间算：纽约 12 月是 UTC−5，7 月是 UTC−4
    ny = {"start": "22:00", "end": "07:00", "tz": "America/New_York"}
    assert push.in_quiet(ny, _utc("03:30", "2026-12-01"))        # 22:30 当地
    assert not push.in_quiet(ny, _utc("11:30", "2026-07-01"))    # 07:30 当地
    assert push.in_quiet(ny, _utc("10:30", "2026-07-01"))        # 06:30 当地
    # 库里的值坏了当没设，不能因此永远不推
    assert not push.in_quiet({"start": "xx", "end": "07:30", "tz": "UTC"}, _utc("03:00"))
    assert not push.in_quiet({"start": "22:00", "end": "07:30", "tz": "Mars/Base"}, _utc("03:00"))


def test_quiet_error():
    assert push.quiet_error("22:00", "07:30", "Australia/Brisbane") is None
    for start, end, tz in (("22", "07:30", "UTC"), ("24:00", "07:30", "UTC"), ("22:00", "7:30", "UTC"),
                           ("22:60", "07:30", "UTC"), ("", "07:30", "UTC")):
        assert "HH:MM" in push.quiet_error(start, end, tz)
    assert "同一个" in push.quiet_error("22:00", "22:00", "UTC")
    for tz in ("Mars/Base", "", "../etc/passwd"):
        assert "时区" in push.quiet_error("22:00", "07:30", tz)


def test_quiet_hours_api(env):  # noqa: F811
    client, login, _ = env
    h, other = login("alice"), login("bob")
    r = client.put("/api/m/me/notify", json={"quiet": BNE}, headers=h)
    assert r.status_code == 200 and r.json()["quiet"] == BNE
    # 改类别不动静音时段；改静音时段不动类别
    r = client.put("/api/m/me/notify", json={"calendar": True}, headers=h)
    assert r.json()["quiet"] == BNE and r.json()["prefs"]["calendar"] is True
    r = client.put("/api/m/me/notify", json={"quiet": {**BNE, "end": "08:00"}}, headers=h)
    assert r.json()["quiet"]["end"] == "08:00" and r.json()["prefs"]["calendar"] is True
    assert client.get("/api/m/me/notify", headers=other).json()["quiet"] is None       # 各人各的
    for bad in ({"start": "22:00", "end": "22:00", "tz": "UTC"},
                {"start": "9pm", "end": "07:30", "tz": "UTC"},
                {"start": "22:00", "end": "07:30", "tz": "Nowhere/City"}):
        assert client.put("/api/m/me/notify", json={"quiet": bad}, headers=h).status_code == 400
    assert client.put("/api/m/me/notify", json={"quiet": {"start": "22:00"}}, headers=h).status_code == 422
    assert client.get("/api/m/me/notify", headers=h).json()["quiet"]["end"] == "08:00"   # 失败不留半截
    r = client.put("/api/m/me/notify", json={"quiet": None}, headers=h)                  # 明确给 null = 取消
    assert r.json()["quiet"] is None and r.json()["prefs"]["calendar"] is True


def test_events_wait_for_quiet_hours_to_end(phone):
    client, h, sdir, expo = phone
    client.put("/api/m/me/notify", json={"quiet": BNE}, headers=h)
    _one_event(sdir)                                        # 尾盘扫描出来了
    assert _tick(expo, _utc("20:45")) == 0 and expo.calls == []          # 06:45 当地：静音中
    assert store.get_push_state(1)["cursor"] == f"close:{DAY1}"          # 没记账，等着
    assert _tick(expo, _utc("21:29")) == 0 and expo.calls == []          # 07:29：还在静音
    assert _tick(expo, _utc("21:30")) == 1                               # 07:30：发
    assert expo.sent[0]["title"] == "AAA" and expo.sent[0]["body"] == "趋势上方 → 回调中(20日线下)"
    assert _tick(expo, _utc("21:31")) == 0 and len(expo.calls) == 1      # 只发一次


def test_scans_arriving_during_quiet_hours_merge_into_one(phone):
    client, h, sdir, expo = phone
    client.put("/api/m/me/notify", json={"quiet": BNE}, headers=h)
    # 夜里先来一份开盘扫描（带一条申报），又来一份尾盘扫描（一只票跌破 20 日线）
    _write_scan(sdir, [_res("AAA", "UPTREND", 110.0, earnings=None, **FILING),
                       _res("BBB", "TREND", 60.0, prev="TREND", earnings=None),
                       _res("IDX", "UPTREND", 500.0, earnings=None)],
                mode="open", generated="2026-11-30T09:45:00-05:00")
    assert _tick(expo, _utc("14:45")) == 0
    _quiet(sdir, DAY2, _row("AAA", "UPTREND", 110.0, **FILING), _row("BBB", "PULLBACK", 55.0, prev="TREND"),
           _row("IDX", "UPTREND", 500.0))
    assert _tick(expo, _utc("20:45")) == 0 and expo.calls == []
    assert _tick(expo, _utc("21:30")) == 1
    (msg,) = expo.sent
    assert msg["title"] == "尾盘扫描：2 件新事"
    assert set(msg["body"].split("\n")) == {"BBB 收盘跌破 20 日线，右侧状态结束", "AAA 8-K：重述"}


def test_quiet_hours_do_not_stall_eventless_scans_or_other_users(phone):
    client, h, sdir, expo = phone
    client.put("/api/m/me/notify", json={"quiet": BNE}, headers=h)
    b = {"Authorization": f"Bearer {store.add_user('bob')[1]}"}
    client.put("/api/m/me/devices", json={"token": TOKEN_B, "platform": "android"}, headers=b)
    assert _tick(expo, _utc("20:00")) == 0                  # bob 的基线：静音不静音都只记账
    # 没事的扫描：静音中也照常记账
    _quiet(sdir, DAY2, _row("AAA", "UPTREND", 111.0), _row("BBB", "TREND", 61.0, prev="TREND"),
           _row("IDX", "UPTREND", 501.0))
    assert _tick(expo, _utc("20:45")) == 0
    assert store.get_push_state(1)["cursor"] == f"close:{DAY2}"
    # 有事的扫描：alice 在静音里等着，bob 没设静音，马上收到
    _one_event(sdir, DAY3)
    assert _tick(expo, _utc("20:45", "2026-12-02")) == 1
    assert [m["to"] for m in expo.sent] == [TOKEN_B]
    assert _tick(expo, _utc("21:30", "2026-12-02")) == 1
    assert [m["to"] for m in expo.sent] == [TOKEN_B, TOKEN_A]



# --------------------------------------------------------------------------
# 回执：发出去之后过一阵再查，才知道有没有交到手机上
# --------------------------------------------------------------------------

class FakeReceipts:
    def __init__(self, data=None, status=200, exc=None):
        self.data, self.status, self.exc = data or {}, status, exc
        self.calls: list[list[str]] = []

    async def __call__(self, ids):
        self.calls.append(list(ids))
        if self.exc:
            raise self.exc
        return self.status, {"data": {i: self.data[i] for i in ids if i in self.data}}


def _receipts(fake, now):
    return asyncio.run(push.check_receipts(post=fake, now=now))


def _sent_one(phone):
    """发出一条通知（08:00 UTC），返回 (回执 id, 假的发送端)。"""
    _, _, sdir, expo = phone
    _one_event(sdir)
    assert _tick(expo, _utc("08:00")) == 1
    (tid,) = store.due_tickets(_utc("09:00").timestamp(), 10)
    return tid, expo


def test_receipts_wait_fifteen_minutes(phone):
    tid, _ = _sent_one(phone)
    fake = FakeReceipts({tid: {"status": "ok"}})
    assert _receipts(fake, _utc("08:14"))["checked"] == 0 and fake.calls == []     # 还没到
    r = _receipts(fake, _utc("08:15"))
    assert r == {"checked": 1, "ok": 1, "dead": [], "errors": []} and fake.calls == [[tid]]
    assert _receipts(fake, _utc("08:30"))["checked"] == 0 and len(fake.calls) == 1  # 查过的不再查
    assert [d["token"] for d in store.get_devices(1)] == [TOKEN_A]


def test_receipt_says_device_is_gone(phone):
    # 发的时候 Expo 收下了，交给苹果时才发现设备已经卸载
    tid, _ = _sent_one(phone)
    fake = FakeReceipts({tid: {"status": "error", "message": "gone",
                               "details": {"error": "DeviceNotRegistered"}}})
    r = _receipts(fake, _utc("08:20"))
    assert r["dead"] == [TOKEN_A] and r["errors"] == []
    assert store.get_devices(1) == []


def test_other_receipt_errors_are_reported_and_device_kept(phone):
    tid, _ = _sent_one(phone)
    fake = FakeReceipts({tid: {"status": "error", "message": "bad key",
                               "details": {"error": "InvalidCredentials"}}})
    r = _receipts(fake, _utc("08:20"))
    assert r["errors"] == ["InvalidCredentials: bad key"] and r["dead"] == []
    assert [d["token"] for d in store.get_devices(1)] == [TOKEN_A]
    assert store.due_tickets(_utc("23:00").timestamp(), 10) == {}                   # 查过了，不再查


def test_receipt_not_ready_is_asked_again_then_given_up_after_a_day(phone):
    tid, _ = _sent_one(phone)
    fake = FakeReceipts({})                                    # Expo 还没出结果
    assert _receipts(fake, _utc("08:20"))["checked"] == 0
    assert _receipts(fake, _utc("09:00"))["checked"] == 0 and fake.calls == [[tid], [tid]]
    _receipts(fake, _utc("08:01", "2026-12-02"))               # 过了 24 小时：不再查
    assert store.due_tickets(_utc("23:00", "2026-12-03").timestamp(), 10) == {}


@pytest.mark.parametrize("failure", ["500", "network"])
def test_receipt_request_failure_changes_nothing(phone, failure):
    tid, _ = _sent_one(phone)
    fake = FakeReceipts(status=500) if failure == "500" else FakeReceipts(exc=httpx.ConnectError("x"))
    r = _receipts(fake, _utc("08:20"))
    assert r["checked"] == 0 and len(r["errors"]) == 1
    assert list(store.due_tickets(_utc("09:00").timestamp(), 10)) == [tid]          # 留着下轮再查


def test_failed_sends_leave_no_tickets(phone):
    _, _, sdir, expo = phone
    expo.errors[TOKEN_A] = "DeviceNotRegistered"
    _one_event(sdir)
    _tick(expo, _utc("08:00"))
    assert store.due_tickets(_utc("23:00").timestamp(), 10) == {}


# --------------------------------------------------------------------------
# 内部人买入：按「谁、哪天买的」认，不按笔数
# --------------------------------------------------------------------------

def _insider(*buys, detail=True):
    """buys = (谁, 哪天买的, 哪天申报的)。detail=False：只有汇总，没有逐笔（老数据）。"""
    s = {"n": len(buys), "n_buyers": len({b[0] for b in buys}), "value": 3e5 * len(buys),
         "window_days": 180, "cluster": False}
    rows = [{"owner_key": o, "date": d, "filed": f, "acc": f"{o}-{f}", "owner": SECRET}
            for o, d, f in buys]
    return {"insider": {"summary": s, **({"buys": rows} if detail else {})}}


A1, B1, B2 = ("11", "2026-06-10", "2026-06-12"), ("22", "2026-08-03", "2026-08-05"), \
    ("22", "2026-08-20", "2026-08-21")


def _aaa(sdir, generated, ins):
    _quiet(sdir, generated, _row("AAA", "UPTREND", 110.0, **ins),
           _row("BBB", "TREND", 60.0, prev="TREND"), _row("IDX", "UPTREND", 500.0))


def _day(d):
    return f"{d}T16:00:00-05:00"


def test_insider_push_only_for_newly_reported_buys(phone):
    _, _, sdir, expo = phone
    _aaa(sdir, DAY2, _insider(A1, B1, B2))
    assert _tick(expo) == 1 and expo.sent[-1]["body"].startswith("近 180 天 2 名内部人买入")
    # 最早那笔满 180 天滚出窗口：3 笔变 2 笔，没有人新买
    _aaa(sdir, _day("2026-12-08"), _insider(B1, B2))
    assert _tick(expo) == 0
    # 明细里还留着窗口外的那笔也一样（scanner 按申报日多留 20 天）
    ins = _insider(B1, B2)
    ins["insider"]["buys"].insert(0, {"owner_key": "33", "date": "2026-05-01", "filed": "2026-12-08"})
    _aaa(sdir, _day("2026-12-09"), ins)
    assert _tick(expo) == 0
    # 修正申报换了申报号和申报日，还是那笔
    _aaa(sdir, _day("2026-12-10"), _insider(B1, (*B2[:2], "2026-12-10")))
    assert _tick(expo) == 0
    # 笔数回到 3：这次是真的有新的一笔
    new = ("11", "2026-12-09", "2026-12-11")
    _aaa(sdir, _day("2026-12-11"), _insider(B1, B2, new))
    assert _tick(expo) == 1
    # 迟报：比已知最近那笔还早买的，也是新消息
    _aaa(sdir, _day("2026-12-14"), _insider(B1, B2, new, ("44", "2026-07-02", "2026-12-14")))
    assert _tick(expo) == 1
    # 同一个人同一天的另一批，隔天才报：笔数多了，是新消息
    late = (*new[:2], "2026-12-15")
    _aaa(sdir, _day("2026-12-15"), _insider(B1, B2, new, ("44", "2026-07-02", "2026-12-14"), late))
    assert _tick(expo) == 1
    assert SECRET not in str(expo.sent)


def test_insider_buy_is_not_pushed_again_after_seen_expiry(phone, monkeypatch):
    """买入在扫描里一挂 180 天，账本只留 90 天：一直还在的事不能满 90 天就忘掉。"""
    _, _, sdir, expo = phone
    monkeypatch.setenv("MOBILE_TOKEN_IDLE_DAYS", "0")       # 时钟拨过去半年：别让登录先过期
    t0 = store.time.time()
    clock = [t0]
    monkeypatch.setattr(store.time, "time", lambda: clock[0])
    buy = ("22", "2026-11-25", "2026-11-27")
    for n, d in enumerate(("2026-11-30", "2026-12-30", "2027-01-29", "2027-03-02", "2027-04-01",
                           "2027-05-01")):
        clock[0] = t0 + n * 30 * 86400
        _aaa(sdir, _day(d), _insider(buy))
        assert _tick(expo) == (1 if n == 0 else 0), d
    # 真的不再出现的，过期照删
    clock[0] += 91 * 86400
    _aaa(sdir, _day("2027-07-01"), {})
    _tick(expo)
    assert not [e for e in store.get_push_state(1)["seen"] if e.startswith("insider:")]


def test_insider_key_change_does_not_replay_old_buys(phone):
    """升级前按「笔数:人数」记的账：换编号后的第一轮只记不推；之后笔数凑巧又一样也照推。"""
    _, _, sdir, expo = phone
    _aaa(sdir, DAY2, _insider(A1, B1, detail=False))          # 没有逐笔明细 = 旧编号
    assert _tick(expo) == 1
    assert "insider:AAA:2:2" in store.get_push_state(1)["seen"]
    _aaa(sdir, DAY3, _insider(A1, B1))
    assert _tick(expo) == 0
    _aaa(sdir, _day("2026-12-08"), _insider(B1, ("55", "2026-12-04", "2026-12-07")))   # 又是 2 笔 2 人
    assert _tick(expo) == 1


def _pass(sdir, generated, main, extra, meta=None):
    import json
    (sdir / "reports" / "latest-close.json").write_text(json.dumps({
        "mode": "close", "generated_et": generated, "regime": {}, "results": main, "extra_results": extra,
        **({"extra_meta": meta} if meta else {})}), encoding="utf-8")


def _r(sym, state, close, prev="UPTREND", **extra):
    return _res(sym, state, close, prev=prev, earnings=None, extra=True, **extra)


def test_own_tickers_wait_for_the_second_pass(phone):
    """scanner 一次扫描写两遍，第一遍里用户自己加的票还是上一份的：主名单马上推，加的票等第二遍。"""
    client, h, sdir, expo = phone
    client.put("/api/m/me/watchlist", json={"tickers": ["AAA", "NEW"]}, headers=h)
    main = [_res("AAA", "UPTREND", 110.0, earnings=None)]
    _pass(sdir, DAY1.replace("16:00", "16:10"), main, [_r("NEW", "TREND", 50.0, "TREND")], {"n": 1})
    assert _tick(expo) == 0 and store.get_push_state(1)["snapshot"]["NEW"]["state"] == "TREND"

    main = [_res("AAA", "LEFT_ZONE", 95.0, earnings=None)]
    _pass(sdir, DAY2, main, [_r("NEW", "TREND", 50.0, "TREND")])
    assert _tick(expo) == 1 and expo.sent[-1]["body"] == "趋势上方 → 价值区内(左侧)"
    assert store.get_push_state(1)["snapshot"]["NEW"]["state"] == "TREND"           # 第一遍不动它
    assert _tick(expo) == 0
    _pass(sdir, DAY2, main, [_r("NEW", "PULLBACK", 45.0, "TREND", **FILING)], {"n": 1})
    assert _tick(expo) == 1                                                         # 只补加的票，AAA 不再推
    assert expo.sent[-1]["title"] == "尾盘扫描：2 件新事"
    assert set(expo.sent[-1]["body"].split("\n")) == {"NEW 收盘跌破 20 日线，右侧状态结束", "NEW 8-K：重述"}
    assert _tick(expo) == 0


def test_day_without_quotes_is_not_a_state_change(phone):
    _, _, sdir, expo = phone
    _quiet(sdir, DAY2, _row("AAA", "NO_DATA", None, prev=None), _row("BBB", "NO_DATA", None, prev=None))
    assert _tick(expo) == 0
    assert store.get_push_state(1)["snapshot"]["AAA"] == {"state": "UPTREND", "where": "above"}
    _quiet(sdir, DAY3, _row("AAA", "UPTREND", 85.0), _row("BBB", "TREND", 60.0, prev="TREND"))
    assert _tick(expo) == 1 and expo.sent[-1]["body"] == "跌破价值区下沿"             # 缺的那天不耽误它


def test_newly_added_ticker_does_not_replay_old_filings(phone):
    client, h, sdir, expo = phone
    old = {"8k": {"events": [{**FILING["8k"]["events"][0], "filed": "2026-11-27"}]}}
    client.put("/api/m/me/watchlist", json={"tickers": ["AAA", "CCC"]}, headers=h)
    _quiet(sdir, DAY2, _row("AAA", "UPTREND", 110.0), _row("CCC", "UPTREND", 20.0, **old, **INSIDER))
    assert _tick(expo) == 0
    new = {"8k": {"events": old["8k"]["events"] + [
        {**old["8k"]["events"][0], "filed": "2026-12-01", "url": "https://www.sec.gov/z.htm"}]}}
    _quiet(sdir, DAY3, _row("AAA", "UPTREND", 110.0), _row("CCC", "UPTREND", 20.0, **new, **INSIDER))
    assert _tick(expo) == 1 and expo.sent[-1]["title"] == "CCC"                      # 之后的新申报照推
    # 移出名单：记号一起删，以后再加回来还是先记一次
    client.put("/api/m/me/watchlist", json={"tickers": ["AAA"]}, headers=h)
    _quiet(sdir, DAY3.replace("16:00", "17:00"), _row("AAA", "UPTREND", 110.0), _row("CCC", "UPTREND", 20.0))
    _tick(expo)
    assert {e for e in store.get_push_state(1)["seen"] if e.startswith("ticker:")} == {
        "ticker:8k:AAA", "ticker:insider:AAA"}


def test_existing_users_without_marks_still_get_filings(phone):
    """升级前就在用的人库里没有这种记号：快照里有的票当作早就记过，不能漏推一天。"""
    _, _, sdir, expo = phone
    with store.connect() as con:
        con.execute("DELETE FROM push_seen WHERE event_id LIKE 'ticker:%'")
    late = {"8k": {"events": [{**FILING["8k"]["events"][0], "filed": "2026-11-27"}]}}
    _quiet(sdir, DAY2, _row("AAA", "UPTREND", 110.0, **late))
    assert _tick(expo) == 1 and expo.sent[-1]["body"] == "8-K：重述"


@pytest.mark.parametrize("exc", [httpx.ReadTimeout("slow"), httpx.RemoteProtocolError("closed")])
def test_no_answer_is_retried_once_then_booked(phone, exc):
    """请求发出去了、没等到回应：Expo 可能已经收下，最多再发一次，不能每分钟发一遍。"""
    _, _, sdir, expo = phone
    _quiet(sdir, DAY2, _row("AAA", "UPTREND", 110.0, **FILING))
    expo.exc = exc
    for _ in range(5):
        _tick(expo)
    assert len(expo.calls) == 2 and push._unsure == {}
    assert store.get_push_state(1)["cursor"] == f"close:{DAY2}"


def test_zone_from_before_a_split_is_not_compared(phone):
    client, h, sdir, expo = phone
    client.put("/api/m/me/zones/AAA", json={"lo": 90, "hi": 100}, headers=h)
    with store.connect() as con:
        con.execute("UPDATE zones SET updated = '2026-11-01'")
    _quiet(sdir, DAY2, _row("AAA", "UPTREND", 11.0, zone_invalid="拆股 10:1 @ 2026-11-30"))
    assert _tick(expo) == 0                              # 不推「跌破价值区下沿」
    row = client.get("/api/m/me/watchlist", headers=h).json()["rows"][0]
    assert row["zone"]["split"] == "拆股 10:1 @ 2026-11-30"
    (i,) = [i for i in client.get("/api/m/feed", headers=h).json()["items"] if i["kind"] == "floor"]
    assert i["title"] == "价值区是拆股前填的（拆股 10:1 @ 2026-11-30），请重新设"


def test_ticker_not_looked_up_yet_is_not_marked_as_known(phone):
    """第一次没轮到查（null）、或者没查成：等真查到那天，里面的旧申报和旧买入仍然只记不推。"""
    client, h, sdir, expo = phone
    client.put("/api/m/me/watchlist", json={"tickers": ["AAA", "CCC"]}, headers=h)
    a = _row("AAA", "UPTREND", 110.0)
    _quiet(sdir, DAY2, a, _row("CCC", "UPTREND", 20.0, **{"8k": None}, insider=None))
    _tick(expo)
    old = {"8k": {"events": [{**FILING["8k"]["events"][0], "filed": "2026-11-27"}]}}
    _quiet(sdir, DAY3, a, _row("CCC", "UPTREND", 20.0, **old, insider={"error": "ReadTimeout"}))
    assert _tick(expo) == 0
    _quiet(sdir, _day("2026-12-03"), a, _row("CCC", "UPTREND", 20.0, **old, **INSIDER))
    assert _tick(expo) == 0
    assert {"ticker:8k:CCC", "ticker:insider:CCC"} <= store.get_push_state(1)["seen"]


def _split_zone(client, h):
    client.put("/api/m/me/zones/BBB", json={"lo": 90, "hi": 100}, headers=h)
    with store.connect() as con:
        con.execute("UPDATE zones SET updated = '2026-11-01'")


def test_split_does_not_look_like_a_state_change(phone):
    """昨天在价值区里，今天拆股：标签没了是因为价值区作废，不是行情变化。重启后也一样。"""
    from app.mobile import quotes
    client, h, sdir, expo = phone
    _split_zone(client, h)
    a = _row("AAA", "UPTREND", 110.0)
    _quiet(sdir, DAY2, a, _row("BBB", "PULLBACK", 95.0, prev="PULLBACK"))
    _tick(expo)
    assert store.get_push_state(1)["snapshot"]["BBB"] == {"state": "LEFT_ZONE", "where": "in"}
    n = len(expo.sent)
    quotes._remember_split("BBB", {"day": DAY3[:10], "ratio": 10.0})
    _quiet(sdir, DAY3, a, _row("BBB", "PULLBACK", 9.5, prev="PULLBACK"))
    assert _tick(expo) == 0 and store.get_push_state(1)["snapshot"]["BBB"] == {"state": "PULLBACK", "where": None}
    quotes.reset()                                      # 服务重启：从库里读回来
    _quiet(sdir, _day("2026-12-14"), a, _row("BBB", "PULLBACK", 9.6, prev="PULLBACK"))
    assert _tick(expo) == 0 and len(expo.sent) == n
    (i,) = [i for i in client.get("/api/m/feed", headers=h).json()["items"] if i["kind"] == "floor"]
    assert i["title"].endswith("请重新设")


def test_far_below_the_floor_asks_to_check_for_a_split(phone):
    client, h, sdir, expo = phone
    _quiet(sdir, DAY2, _row("AAA", "UPTREND", 11.0))
    assert _tick(expo) == 1 and expo.sent[-1]["body"] == "跌破价值区下沿" + push.FAR_NOTE


# --------------------------------------------------------------------------
# 点开看哪张卡片
# --------------------------------------------------------------------------

@pytest.mark.parametrize("row, body, focus", [
    (_row("AAA", "LEFT_ZONE", 95.0), "趋势上方 → 价值区内(左侧)", "zone"),
    (_row("AAA", "UPTREND", 85.0), "跌破价值区下沿", "zone"),
    (_row("AAA", "PULLBACK", 108.0), "趋势上方 → 回调中(20日线下)", None),     # 状态就在页面顶部
    (_row("AAA", "UPTREND", 110.0, **FILING), "8-K：重述", "events"),
    (_row("AAA", "UPTREND", 110.0, **INSIDER), "近 180 天 2 名内部人买入，合计 $2.5M", "insider"),
])
def test_single_event_says_which_card_to_open(phone, row, body, focus):
    _, _, sdir, expo = phone
    _quiet(sdir, DAY2, row, _row("BBB", "TREND", 61.0, prev="TREND"), _row("IDX", "UPTREND", 500.0))
    assert _tick(expo) == 1
    (msg,) = expo.sent
    assert msg["body"] == body
    assert msg["data"] == ({"url": "/ticker/AAA", "focus": focus} if focus else {"url": "/ticker/AAA"})


def test_stop_opens_the_position_card(phone):
    client, h, sdir, expo = phone
    _quiet(sdir, DAY2, _row("AAA", "UPTREND", 110.0), _row("BBB", "PULLBACK", 55.0, prev="TREND"),
           _row("IDX", "UPTREND", 500.0))
    assert _tick(expo) == 1
    assert expo.sent[0]["data"] == {"url": "/ticker/BBB", "focus": "tech"}
    # 动态里的同一件事带同一个 focus
    assert {i["kind"]: i["focus"] for i in client.get("/api/m/feed", headers=h).json()["items"]
            if i["ticker"] == "BBB"}["stop"] == "tech"
