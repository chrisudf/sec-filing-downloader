# -*- coding: utf-8 -*-
"""安卓 Firebase 直发：设备号登记、消息格式、错误分类、失败退回 Expo、老库补列。

不联网：Firebase 的发送和授权都是假的。用户库和假 scanner 目录沿用 test_mobile_service 的 env。
"""
import asyncio
import sqlite3

import httpx
import pytest

from app import mobile_fcm as fcm
from app import mobile_push as push
from app import mobile_store as store
from tests.test_mobile_push import DAY1, DAY2, TOKEN_A, TOKEN_B, FakeExpo, _quiet, _row, _tick
from tests.test_mobile_service import env  # noqa: F401 —— env 是 fixture

FCM_A = "fcmA" + "x" * 40 + ":APA91b" + "y" * 30
FCM_B = "fcmB" + "x" * 40 + ":APA91b" + "y" * 30
MSG = {"title": "NVDA", "body": "进入价值区", "data": {"url": "/ticker/NVDA"},
       "sound": "default", "channelId": "default"}


class FakeFcm:
    """记下发给 Firebase 的每条；默认 200，可以按设备号指定 (状态, 错误码) 或抛异常。"""

    def __init__(self):
        self.sent: list[dict] = []
        self.fail: dict[str, tuple[int, str | None]] = {}
        self.exc: dict[str, Exception] = {}

    async def __call__(self, project, token, body):
        assert project == "proj" and token == "tok"
        t = body["message"]["token"]
        self.sent.append(body)
        if t in self.exc:
            raise self.exc[t]
        if t in self.fail:
            status, code = self.fail[t]
            details = [{"@type": "type.googleapis.com/google.firebase.fcm.v1.FcmError",
                        "errorCode": code}] if code else []
            return status, {"error": {"status": "X", "details": details}}
        return 200, {"name": "projects/proj/messages/1"}


@pytest.fixture
def configured(monkeypatch, tmp_path):
    key = tmp_path / "fcm.json"
    key.write_text("{}")
    monkeypatch.setenv("FCM_SERVICE_ACCOUNT", str(key))
    monkeypatch.setattr(fcm, "access", lambda: ("proj", "tok"))


def _send(items, fake):
    return asyncio.run(fcm.send(items, post=fake))


# --------------------------------------------------------------------------
# 纯函数和登记
# --------------------------------------------------------------------------

def test_message_is_a_high_priority_notification_on_the_alerts_channel():
    m = fcm.message(FCM_A, {**MSG, "data": {"url": "/feed", "n": 3}})["message"]
    assert m["token"] == FCM_A
    assert m["notification"] == {"title": "NVDA", "body": "进入价值区"}
    assert m["data"] == {"url": "/feed", "n": "3"}            # FCM 的 data 只收字符串
    assert m["android"]["priority"] == "high"
    assert m["android"]["notification"]["channel_id"] == "alerts"


def test_valid_fcm():
    assert push.valid_fcm(FCM_A)
    for bad in ("", "short", "a b" * 20, "x" * 501, None):
        assert not push.valid_fcm(bad)


def test_not_configured_without_key_file(monkeypatch, tmp_path):
    monkeypatch.delenv("FCM_SERVICE_ACCOUNT", raising=False)
    assert not fcm.configured()
    monkeypatch.setenv("FCM_SERVICE_ACCOUNT", str(tmp_path / "missing.json"))
    assert not fcm.configured()


def test_register_with_fcm(env):  # noqa: F811
    client, login, _ = env
    h = login("alice")
    put = lambda body: client.put("/api/m/me/devices", json=body, headers=h)  # noqa: E731
    assert put({"token": TOKEN_A, "platform": "android", "fcm": FCM_A}).status_code == 200
    uid = _uid("alice")
    assert store.get_devices(uid)[0]["fcm"] == FCM_A
    # 只有安卓能带；格式不对的不收
    assert put({"token": TOKEN_B, "platform": "ios", "fcm": FCM_B}).status_code == 400
    assert put({"token": TOKEN_B, "platform": "android", "fcm": "a b"}).status_code == 400
    # 旧版 app 重新登记（不带 fcm）：清掉，回到只走 Expo
    assert put({"token": TOKEN_A, "platform": "android"}).status_code == 200
    assert store.get_devices(uid)[0]["fcm"] is None


def test_old_db_gets_fcm_column(tmp_path):
    db = tmp_path / "old.db"
    con = sqlite3.connect(db)
    con.executescript("""
        CREATE TABLE devices (token TEXT PRIMARY KEY, user_id INTEGER NOT NULL,
                              platform TEXT NOT NULL, updated REAL NOT NULL);
        INSERT INTO devices VALUES ('ExponentPushToken[old]', 1, 'android', 1.0);""")
    con.commit()
    con.close()
    with store.connect(db) as c:
        assert c.execute("SELECT fcm FROM devices").fetchone()["fcm"] is None
        assert "last_used" in {r["name"] for r in c.execute("PRAGMA table_info(tokens)")}
    with store.connect(db):                                  # 第二次连接不再补
        pass


# --------------------------------------------------------------------------
# 发送和错误分类
# --------------------------------------------------------------------------

def test_send_classifies_errors(configured):
    fake = FakeFcm()
    c, d = FCM_A + "c", FCM_A + "d"
    fake.fail = {FCM_B: (404, "UNREGISTERED"), c: (503, "UNAVAILABLE"), d: (400, None)}
    fake.exc = {FCM_A + "e": httpx.ConnectError("x")}
    r = _send([(f, MSG) for f in (FCM_A, FCM_B, c, d, FCM_A + "e")], fake)
    assert r["ok"] == [FCM_A] and r["dead"] == [FCM_B]
    assert sorted(r["fallback"]) == sorted([c, d, FCM_A + "e"])   # 请求格式错也不能清设备号
    assert len(r["errors"]) == 3


def test_auth_failure_sends_everything_back_to_expo(monkeypatch):
    def boom():
        raise OSError("no network")
    monkeypatch.setattr(fcm, "access", boom)
    fake = FakeFcm()
    r = _send([(FCM_A, MSG)], fake)
    assert r["fallback"] == [FCM_A] and fake.sent == [] and r["errors"]


# --------------------------------------------------------------------------
# 轮询：直发 / 退回 Expo
# --------------------------------------------------------------------------

@pytest.fixture
def droid(env):  # noqa: F811
    """一个安卓（带 Firebase 设备号）+ 一个 iOS 设备、已经记过一次账的用户。"""
    client, login, sdir = env
    h = login("alice", owner=True)
    _quiet(sdir, DAY1, _row("AAA", "UPTREND", 110.0))
    client.put("/api/m/me/devices", json={"token": TOKEN_A, "platform": "android", "fcm": FCM_A},
               headers=h)
    client.put("/api/m/me/devices", json={"token": TOKEN_B, "platform": "ios"}, headers=h)
    assert _tick(FakeExpo()) == 0
    return sdir


def _event(sdir):
    _quiet(sdir, DAY2, _row("AAA", "LEFT_ZONE", 95.0))


def _tick2(expo, fake):
    return asyncio.run(push.tick(post=expo, fcm_post=fake))


def test_android_goes_direct_ios_through_expo(droid, configured):
    _event(droid)
    expo, fake = FakeExpo(), FakeFcm()
    assert _tick2(expo, fake) == 2
    assert [m["message"]["token"] for m in fake.sent] == [FCM_A]
    assert [m["to"] for m in expo.sent] == [TOKEN_B]
    assert fake.sent[0]["message"]["notification"]["title"] == expo.sent[0]["title"]


def test_without_key_everything_goes_through_expo(droid, monkeypatch):
    monkeypatch.delenv("FCM_SERVICE_ACCOUNT", raising=False)
    _event(droid)
    expo, fake = FakeExpo(), FakeFcm()
    assert _tick2(expo, fake) == 2
    assert fake.sent == [] and sorted(m["to"] for m in expo.sent) == [TOKEN_A, TOKEN_B]


def test_direct_failure_falls_back_to_expo(droid, configured):
    _event(droid)
    expo, fake = FakeExpo(), FakeFcm()
    fake.fail = {FCM_A: (500, "INTERNAL")}
    assert _tick2(expo, fake) == 2
    assert sorted(m["to"] for m in expo.sent) == [TOKEN_A, TOKEN_B]
    uid = _uid("alice")
    assert {d["token"]: d["fcm"] for d in store.get_devices(uid)}[TOKEN_A] == FCM_A   # 没清


def test_unregistered_clears_fcm_and_still_tries_expo(droid, configured):
    _event(droid)
    expo, fake = FakeExpo(), FakeFcm()
    fake.fail = {FCM_A: (404, "UNREGISTERED")}
    _tick2(expo, fake)
    assert sorted(m["to"] for m in expo.sent) == [TOKEN_A, TOKEN_B]
    uid = _uid("alice")
    assert {d["token"]: d["fcm"] for d in store.get_devices(uid)}[TOKEN_A] is None


def _uid(name: str) -> int:
    return next(u["id"] for u in store.users_with_devices() if u["name"] == name)


@pytest.fixture(autouse=True)
def _fresh_direct_sent(monkeypatch):
    monkeypatch.setattr(push, "_direct_sent", {})


def test_same_fcm_on_two_rows_is_sent_once(droid, configured):
    """Expo token 换过、旧行还在：两行同一个 Firebase 设备号，只直发一次，两行都不再走 Expo。"""
    store.add_device(_uid("alice"), TOKEN_A.replace("a", "c"), "android", FCM_A)
    _event(droid)
    expo, fake = FakeExpo(), FakeFcm()
    _tick2(expo, fake)
    assert [m["message"]["token"] for m in fake.sent] == [FCM_A]
    assert [m["to"] for m in expo.sent] == [TOKEN_B]


def test_expo_retry_does_not_resend_direct(droid, configured):
    """iOS 那边 Expo 临时失败、整份下一轮重来：已经直发到的安卓不再收一次。"""
    _event(droid)
    expo, fake = FakeExpo(), FakeFcm()
    expo.status = 503
    assert _tick2(expo, fake) == 0
    assert len(fake.sent) == 1
    expo.status = 200
    _tick2(expo, fake)
    assert len(fake.sent) == 1                                   # 没重发
    assert [m["to"] for m in expo.sent] == [TOKEN_B, TOKEN_B]    # iOS 第二轮补上
    assert _tick2(expo, fake) == 0 and len(fake.sent) == 1      # 记过账，不再发
    assert push._direct_sent == {}


def test_fcm_moves_to_the_user_who_registers_it(env):  # noqa: F811
    """同一台手机换账号登录：Firebase 设备号只留在新账号名下，旧账号的行回到只走 Expo。"""
    client, login, _ = env
    ha, hb = login("alice"), login("bob")
    client.put("/api/m/me/devices", json={"token": TOKEN_A, "platform": "android", "fcm": FCM_A},
               headers=ha)
    client.put("/api/m/me/devices", json={"token": TOKEN_B, "platform": "android", "fcm": FCM_A},
               headers=hb)
    with store.connect() as c:
        rows = dict(c.execute("SELECT token, fcm FROM devices").fetchall())
    assert rows == {TOKEN_A: None, TOKEN_B: FCM_A}


def test_retry_resends_to_a_device_that_re_registered_with_a_new_fcm(droid, configured):
    _event(droid)
    expo, fake = FakeExpo(), FakeFcm()
    expo.status = 503
    _tick2(expo, fake)
    store.add_device(_uid("alice"), TOKEN_A, "android", FCM_B)     # 中间换了设备号
    expo.status = 200
    _tick2(expo, fake)
    assert [m["message"]["token"] for m in fake.sent] == [FCM_A, FCM_B]


def test_failed_direct_falls_back_once_per_handset(droid, configured):
    """两行同一个设备号、直发失败：只经最新登记的那行退回 Expo。"""
    newer = TOKEN_A.replace("a", "c")
    store.add_device(_uid("alice"), newer, "android", FCM_A)
    _event(droid)
    expo, fake = FakeExpo(), FakeFcm()
    fake.fail = {FCM_A: (500, "INTERNAL")}
    _tick2(expo, fake)
    assert sorted(m["to"] for m in expo.sent) == sorted([newer, TOKEN_B])
