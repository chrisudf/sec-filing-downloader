# -*- coding: utf-8 -*-
"""登录设备列表和单独退出、管理员写操作的二次确认、停用和删除用户。临时库，不联网。"""
import sqlite3
import time

import pytest
from starlette.websockets import WebSocketDisconnect

from app.mobile import store
from app.mobile import stream as ms
from tests.mobile.test_mobile_google_email import fake_google  # noqa: F401 —— fixture
from tests.mobile.test_mobile_service import env  # noqa: F401 —— fixture
from tests.mobile.test_mobile_stream import fake_hub  # noqa: F401 —— fixture

PW = "correct horse battery"
PUSH_A = "ExponentPushToken[aaaaaaaaaaaaaaaaaaaaaa]"
PUSH_B = "ExponentPushToken[bbbbbbbbbbbbbbbbbbbbbb]"
PUSH_C = "ExponentPushToken[cccccccccccccccccccccc]"


@pytest.fixture
def db(tmp_path):
    return tmp_path / "a.db"


def _h(token):
    return {"Authorization": f"Bearer {token}"}


def _login(client, name, password=PW):
    r = client.post("/api/m/auth/login", json={"username": name, "password": password})
    assert r.status_code == 200, r.text
    return _h(r.json()["token"])


def _member(name, password=PW, owner=False):
    """建一个有密码的号，返回 uid。"""
    uid, _ = store.add_user(name, owner=owner)
    store.set_password(name, password)
    store.revoke_tokens(name)
    return uid


# --------------------------------------------------------------------------
# 登录设备
# --------------------------------------------------------------------------

def test_sessions_list_marks_current_and_hides_token_hashes(env):   # noqa: F811
    client, _, _ = env
    _member("alice")
    phone, tablet = _login(client, "alice"), _login(client, "alice")
    r = client.get("/api/m/me/sessions", headers=phone).json()["sessions"]
    assert len(r) == 2 and [s["current"] for s in r].count(True) == 1
    for s in r:
        assert set(s) == {"id", "created", "last_used", "current"} and len(s["id"]) == 12
    cur = next(s for s in r if s["current"])
    assert cur["id"] == store.session_id(phone["Authorization"].split()[1])
    other = client.get("/api/m/me/sessions", headers=tablet).json()["sessions"]
    assert next(s for s in other if s["current"])["id"] != cur["id"]


def test_revoke_one_session_and_its_push_registration(env):   # noqa: F811
    client, _, _ = env
    uid = _member("alice")
    phone, tablet = _login(client, "alice"), _login(client, "alice")
    assert client.put("/api/m/me/devices", json={"token": PUSH_A, "platform": "ios"},
                      headers=phone).status_code == 200
    assert client.put("/api/m/me/devices", json={"token": PUSH_B, "platform": "android"},
                      headers=tablet).status_code == 200
    sid = store.session_id(tablet["Authorization"].split()[1])
    mine = store.session_id(phone["Authorization"].split()[1])
    r = client.delete(f"/api/m/me/sessions/{mine}", headers=phone)          # 当前这台走退出登录
    assert r.status_code == 400 and r.json()["code"] == "current_session"
    assert client.delete("/api/m/me/sessions/zzzzzzzzzzzz", headers=phone).status_code == 404
    assert client.delete(f"/api/m/me/sessions/{sid}", headers=phone).json() == {"ok": True}
    assert client.get("/api/m/me", headers=tablet).status_code == 401
    assert client.get("/api/m/me", headers=phone).status_code == 200
    assert [d["token"] for d in store.get_devices(uid)] == [PUSH_A]         # 平板的推送登记跟着没了
    assert client.delete(f"/api/m/me/sessions/{sid}", headers=phone).status_code == 404


def test_cannot_revoke_someone_elses_session(env):   # noqa: F811
    client, _, _ = env
    _member("alice")
    _member("bob")
    alice, bob = _login(client, "alice"), _login(client, "bob")
    sid = store.session_id(bob["Authorization"].split()[1])
    assert client.delete(f"/api/m/me/sessions/{sid}", headers=alice).status_code == 404
    assert client.get("/api/m/me", headers=bob).status_code == 200


def test_revoke_others_keeps_this_device(env):   # noqa: F811
    client, _, _ = env
    uid = _member("alice")
    phone, tablet, laptop = (_login(client, "alice") for _ in range(3))
    client.put("/api/m/me/devices", json={"token": PUSH_A, "platform": "ios"}, headers=phone)
    client.put("/api/m/me/devices", json={"token": PUSH_B, "platform": "ios"}, headers=tablet)
    r = client.post("/api/m/me/sessions/revoke-others", headers=phone).json()
    assert r == {"ok": True, "revoked": 2, "reregister": False}
    assert client.get("/api/m/me", headers=phone).status_code == 200
    assert client.get("/api/m/me", headers=tablet).status_code == 401
    assert client.get("/api/m/me", headers=laptop).status_code == 401
    assert [d["token"] for d in store.get_devices(uid)] == [PUSH_A]


def test_revoke_others_drops_unlinked_legacy_registrations(env):   # noqa: F811
    """升级前登记的推送设备没记是哪个登录报的：分不清，一起摘掉，并告诉 app 重新登记本机。"""
    client, _, _ = env
    uid = _member("alice")
    phone = _login(client, "alice")
    _login(client, "alice")
    store.add_device(uid, PUSH_C, "ios")                                    # 老登记：session 为空
    client.put("/api/m/me/devices", json={"token": PUSH_A, "platform": "ios"}, headers=phone)
    r = client.post("/api/m/me/sessions/revoke-others", headers=phone).json()
    assert r == {"ok": True, "revoked": 1, "reregister": True}
    assert [d["token"] for d in store.get_devices(uid)] == [PUSH_A]


def test_change_password_and_logout_drop_linked_registrations(env):   # noqa: F811
    client, _, _ = env
    uid = _member("alice")
    phone, tablet = _login(client, "alice"), _login(client, "alice")
    client.put("/api/m/me/devices", json={"token": PUSH_A, "platform": "ios"}, headers=phone)
    client.put("/api/m/me/devices", json={"token": PUSH_B, "platform": "ios"}, headers=tablet)
    r = client.post("/api/m/me/password", json={"old": PW, "new": PW + "!"}, headers=phone)
    assert r.json() == {"ok": True, "reregister": False}
    assert [d["token"] for d in store.get_devices(uid)] == [PUSH_A]         # 被踢掉的平板不再收通知
    client.post("/api/m/auth/logout", headers=phone)
    assert store.get_devices(uid) == []


def test_change_and_reset_password_drop_unlinked_legacy_registrations(env):   # noqa: F811
    """改密码、重置密码也踢掉别的设备：升级前的老登记分不清是哪台的，和「退出其他设备」一样摘掉。"""
    client, _, _ = env
    uid = _member("alice")
    phone = _login(client, "alice")
    store.add_device(uid, PUSH_C, "ios")                                    # 老登记：session 为空
    client.put("/api/m/me/devices", json={"token": PUSH_A, "platform": "ios"}, headers=phone)
    r = client.post("/api/m/me/password", json={"old": PW, "new": PW + "!"}, headers=phone)
    assert r.json() == {"ok": True, "reregister": True}                     # 本机要重新登记
    assert [d["token"] for d in store.get_devices(uid)] == [PUSH_A]

    store.add_device(uid, PUSH_C, "ios")
    code = store.new_reset_code(uid)
    store.reset_password("alice", code, PW + "!!")                          # 所有登录作废
    assert store.get_devices(uid) == []


def test_old_db_gets_session_reauth_and_disabled_columns(tmp_path):
    path = tmp_path / "old.db"
    con = sqlite3.connect(path)
    con.executescript("""
        CREATE TABLE users (id INTEGER PRIMARY KEY, name TEXT NOT NULL UNIQUE,
                            is_owner INTEGER NOT NULL DEFAULT 0, created REAL NOT NULL);
        CREATE TABLE tokens (token_hash TEXT PRIMARY KEY, user_id INTEGER NOT NULL, created REAL NOT NULL,
                             last_used REAL);
        CREATE TABLE devices (token TEXT PRIMARY KEY, user_id INTEGER NOT NULL, platform TEXT NOT NULL,
                              updated REAL NOT NULL, fcm TEXT);
    """)
    con.execute("INSERT INTO users VALUES (1, 'alice', 1, 1.0)")
    con.execute("INSERT INTO tokens VALUES (?, 1, 1.0, ?)", (store._hash("tok"), time.time()))
    con.execute("INSERT INTO devices VALUES (?, 1, 'ios', 1.0, NULL)", (PUSH_A,))
    con.commit()
    con.close()
    assert store.user_for_token("tok", path=path)["name"] == "alice"       # 老 token 照常能用
    assert store.list_users(path=path)[0]["disabled"] == 0
    assert not store.reauth_fresh("tok", path=path)                         # 老 token 没确认过
    assert [d["token"] for d in store.get_devices(1, path=path)] == [PUSH_A]


# --------------------------------------------------------------------------
# 再确认是本人
# --------------------------------------------------------------------------

def test_reauth_window(db):
    uid, token = store.add_user("dana", owner=True, path=db)
    t = 1_000_000.0
    assert not store.reauth_fresh(token, now=t, path=db)
    store.mark_reauth(token, now=t, path=db)
    assert store.reauth_fresh(token, now=t + store.REAUTH_MINUTES * 60 - 1, path=db)
    assert not store.reauth_fresh(token, now=t + store.REAUTH_MINUTES * 60, path=db)
    assert not store.reauth_fresh("nope", now=t, path=db)
    other = store.new_token("dana", path=db)                                 # 只认确认的那一个 token
    assert not store.reauth_fresh(other, now=t + 1, path=db)


def test_admin_writes_need_recent_confirmation(env):   # noqa: F811
    client, _, _ = env
    _member("dana", owner=True)
    uid = _member("bob")
    owner = _h(store.new_token("dana"))                                      # 一个放了很久的登录：没确认过
    writes = [("post", "/api/m/admin/invites", {"note": "x"}),
              ("patch", "/api/m/admin/invites/abcdef012345", {"permanent": True}),
              ("delete", "/api/m/admin/invites/abcdef012345", None),
              ("post", f"/api/m/admin/users/{uid}/reset-code", None),
              ("post", f"/api/m/admin/users/{uid}/sign-out", None),
              ("post", f"/api/m/admin/users/{uid}/disable", {"disabled": True}),
              ("post", f"/api/m/admin/users/{uid}/delete", None)]
    for method, url, body in writes:
        r = client.request(method.upper(), url, json=body, headers=owner)
        assert r.status_code == 403 and r.json()["code"] == "reauth_required", url
    assert client.get("/api/m/admin/users", headers=owner).status_code == 200      # 只读的不用
    assert client.get("/api/m/admin/invites", headers=owner).status_code == 200
    assert [u["name"] for u in store.list_users()] == ["dana", "bob"]               # 什么都没动

    r = client.post("/api/m/me/reauth", json={}, headers=owner)
    assert r.status_code == 400 and r.json()["code"] == "reauth_required"
    r = client.post("/api/m/me/reauth", json={"password": "wrong password"}, headers=owner)
    assert r.status_code == 400 and r.json()["code"] == "reauth_failed"
    assert client.post("/api/m/admin/invites", json={"note": "x"}, headers=owner).status_code == 403
    r = client.post("/api/m/me/reauth", json={"password": PW}, headers=owner)
    assert r.json() == {"ok": True, "minutes": store.REAUTH_MINUTES}
    assert client.post("/api/m/admin/invites", json={"note": "x"}, headers=owner).status_code == 200
    assert client.post(f"/api/m/admin/users/{uid}/reset-code", headers=owner).status_code == 200

    # 过了有效期又要再确认
    store.mark_reauth(owner["Authorization"].split()[1], now=time.time() - store.REAUTH_MINUTES * 60 - 1)
    assert client.post("/api/m/admin/invites", json={"note": "x"}, headers=owner).status_code == 403


def test_fresh_password_login_counts_as_confirmed(env):   # noqa: F811
    client, _, _ = env
    _member("dana", owner=True)
    owner = _login(client, "dana")
    assert client.post("/api/m/admin/invites", json={"note": "x"}, headers=owner).status_code == 200
    other = _h(store.new_token("dana"))                                      # 别的设备各确认各的
    assert client.post("/api/m/admin/invites", json={"note": "x"}, headers=other).status_code == 403


def test_owner_without_password_or_google_is_exempt(env):   # noqa: F811
    client, issue, _ = env
    owner = issue("dana", owner=True)                                        # 命令行建的号：没有可验的东西
    assert client.post("/api/m/admin/invites", json={"note": "x"}, headers=owner).status_code == 200
    assert client.post("/api/m/me/reauth", json={}, headers=owner).json()["ok"] is True


def test_google_only_owner_confirms_with_google(env, fake_google):   # noqa: F811
    client, issue, _ = env
    owner = issue("dana", owner=True)
    uid = store.user_for_token(owner["Authorization"].split()[1])["id"]
    store.link_google(uid, "g-dana", "dana@example.com")
    assert client.post("/api/m/admin/invites", json={"note": "x"}, headers=owner).status_code == 403
    r = client.post("/api/m/me/reauth", json={"id_token": "ok:g-other|o@example.com"}, headers=owner)
    assert r.status_code == 400 and r.json()["code"] == "reauth_failed"
    r = client.post("/api/m/me/reauth", json={"id_token": "ok:g-dana|dana@example.com"}, headers=owner)
    assert r.status_code == 200
    assert client.post("/api/m/admin/invites", json={"note": "x"}, headers=owner).status_code == 200


def test_non_owner_reauth_does_not_open_admin(env):   # noqa: F811
    client, _, _ = env
    _member("bob")
    bob = _login(client, "bob")
    assert client.post("/api/m/me/reauth", json={"password": PW}, headers=bob).status_code == 200
    assert client.post("/api/m/admin/invites", json={"note": "x"}, headers=bob).status_code == 403
    assert client.post("/api/m/admin/invites", json={"note": "x"}, headers=bob).json().get("code") is None


# --------------------------------------------------------------------------
# 停用 / 删除用户
# --------------------------------------------------------------------------

def test_disable_signs_out_and_blocks_every_way_in(env, fake_google):   # noqa: F811
    client, issue, _ = env
    owner = issue("dana", owner=True)
    uid = _member("bob")
    store.link_google(uid, "g-bob", "bob@example.com")
    bob = _login(client, "bob")
    client.put("/api/m/me/devices", json={"token": PUSH_A, "platform": "ios"}, headers=bob)
    client.put("/api/m/me/watchlist", json={"tickers": ["AAA"]}, headers=bob)

    r = client.post(f"/api/m/admin/users/{uid}/disable", json={"disabled": True}, headers=owner)
    assert r.json() == {"ok": True, "disabled": True, "revoked": 1}
    assert client.get("/api/m/me", headers=bob).status_code == 401
    assert store.get_devices(uid) == []
    row = next(u for u in client.get("/api/m/admin/users", headers=owner).json()["users"] if u["id"] == uid)
    assert row["disabled"] is True and row["sessions"] == 0

    r = client.post("/api/m/auth/login", json={"username": "bob", "password": PW})
    assert r.status_code == 403 and r.json()["code"] == "account_disabled" and "停用" in r.json()["detail"]
    r = client.post("/api/m/auth/login", json={"username": "bob", "password": "wrong password"})
    assert r.status_code == 400 and r.json().get("code") is None            # 密码不对的人看不出来停没停用
    r = client.post("/api/m/auth/google", json={"id_token": "ok:g-bob|bob@example.com"})
    assert r.status_code == 403 and r.json()["code"] == "account_disabled"
    assert client.post(f"/api/m/admin/users/{uid}/reset-code", headers=owner).status_code == 400
    code = store.new_reset_code(uid)                                        # 就算手里有码
    r = client.post("/api/m/auth/reset", json={"username": "bob", "code": code, "password": PW + "!"})
    assert r.status_code == 403 and r.json()["code"] == "account_disabled"
    assert store.start_email_reset("bob") is None
    with pytest.raises(ValueError):                                         # 命令行也不给停用的人发 token
        store.new_token("bob")

    # 恢复：名单还在，重新登录就行
    r = client.post(f"/api/m/admin/users/{uid}/disable", json={"disabled": False}, headers=owner)
    assert r.json() == {"ok": True, "disabled": False, "revoked": 0}
    bob = _login(client, "bob")
    assert client.get("/api/m/me", headers=bob).status_code == 200
    assert store.get_watchlist(uid) == ["AAA"]


def test_disabled_user_token_is_refused_even_if_one_exists(db):
    uid, token = store.add_user("bob", path=db)
    with store.connect(db) as con:                                          # 绕过 set_disabled：只打标记
        con.execute("UPDATE users SET disabled = 1 WHERE id = ?", (uid,))
    assert store.user_for_token(token, path=db) is None


def test_admin_delete_removes_everything(env):   # noqa: F811
    client, issue, _ = env
    owner = issue("dana", owner=True)
    uid = _member("bob")
    bob = _login(client, "bob")
    client.put("/api/m/me/watchlist", json={"tickers": ["AAA"]}, headers=bob)
    client.put("/api/m/me/devices", json={"token": PUSH_A, "platform": "ios"}, headers=bob)
    r = client.post(f"/api/m/admin/users/{uid}/delete", headers=owner)
    assert r.json() == {"ok": True, "name": "bob"}
    assert client.get("/api/m/me", headers=bob).status_code == 401
    assert [u["name"] for u in store.list_users()] == ["dana"]
    with store.connect() as con:
        for table in ("tokens", "watchlist", "devices", "credentials"):
            assert con.execute(f"SELECT COUNT(*) FROM {table} WHERE user_id = ?", (uid,)).fetchone()[0] == 0
    assert client.post(f"/api/m/admin/users/{uid}/delete", headers=owner).status_code == 404
    r = client.post("/api/m/auth/login", json={"username": "bob", "password": PW})
    assert r.status_code == 400                                             # 号没了：和密码不对一个回应


def test_cannot_disable_or_delete_self_or_another_owner(env):   # noqa: F811
    client, issue, _ = env
    owner = issue("dana", owner=True)
    issue("cheng", owner=True)
    me = next(u for u in store.list_users() if u["name"] == "dana")["id"]
    other = next(u for u in store.list_users() if u["name"] == "cheng")["id"]
    for uid, word in ((me, "自己"), (other, "管理员")):
        r = client.post(f"/api/m/admin/users/{uid}/disable", json={"disabled": True}, headers=owner)
        assert r.status_code == 400 and word in r.json()["detail"]
        r = client.post(f"/api/m/admin/users/{uid}/delete", headers=owner)
        assert r.status_code == 400 and word in r.json()["detail"]
    assert client.post("/api/m/admin/users/999/disable", json={"disabled": True},
                       headers=owner).status_code == 404
    assert len(store.list_users()) == 2 and not any(u["disabled"] for u in store.list_users())


def test_disable_and_delete_are_owner_only(env):   # noqa: F811
    client, issue, _ = env
    issue("dana", owner=True)
    bob = issue("bob")
    uid = next(u for u in store.list_users() if u["name"] == "dana")["id"]
    assert client.post(f"/api/m/admin/users/{uid}/disable", json={"disabled": True},
                       headers=bob).status_code == 403
    assert client.post(f"/api/m/admin/users/{uid}/delete", headers=bob).status_code == 403


def test_disable_cuts_the_quote_stream_at_once(env, fake_hub):   # noqa: F811
    client, issue, _ = env
    owner = issue("dana", owner=True)
    bob = issue("bob")
    uid = next(u for u in store.list_users() if u["name"] == "bob")["id"]
    with client.websocket_connect("/api/m/stream") as ws:
        ws.send_json({"token": bob["Authorization"].split()[1]})
        ws.send_json({"tickers": ["AAA"]})
        ws.receive_json()
        r = client.post(f"/api/m/admin/users/{uid}/disable", json={"disabled": True}, headers=owner)
        assert r.status_code == 200
        with pytest.raises(WebSocketDisconnect) as e:                       # 没等 STREAM_RECHECK（5 分钟）
            while True:
                ws.receive_json()
    assert e.value.code == 4401
    assert fake_hub.clients == []


def test_cli_disable_and_enable(env, capsys):   # noqa: F811
    client, issue, _ = env
    bob = issue("bob")
    assert store.main(["disable-user", "bob"]) == 0
    assert client.get("/api/m/me", headers=bob).status_code == 401
    assert store.main(["list-users"]) == 0
    assert "已停用" in capsys.readouterr().out
    assert store.main(["enable-user", "bob"]) == 0
    assert store.main(["disable-user", "ghost"]) == 1
    bob = _h(store.new_token("bob"))
    assert client.get("/api/m/me", headers=bob).status_code == 200
