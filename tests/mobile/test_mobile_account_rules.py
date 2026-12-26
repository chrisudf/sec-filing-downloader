# -*- coding: utf-8 -*-
"""账号的细则：发信额度、码输错了算谁的、换密码 / 换邮箱以后旧码作不作废、Google 自动绑定、闲置登录的推送、
两个请求同时到、过期数据的清理、收到解析不了的内容。临时库；Google 验签和发邮件都是假的，不联网。"""
import json
import sqlite3
import threading
import time

import pytest
from starlette.websockets import WebSocketDisconnect

from app.mobile import limit as mobile_limit
from app.mobile import mail as mobile_mail
from app.mobile import store
from tests.mobile.test_mobile_google_email import PW, PW2, _code, fake_google, outbox  # noqa: F401
from tests.mobile.test_mobile_reauth import _bind, _register
from tests.mobile.test_mobile_service import env  # noqa: F401 —— fixture
from tests.mobile.test_mobile_stream import fake_hub  # noqa: F401 —— fixture


@pytest.fixture
def db(tmp_path):
    return tmp_path / "a.db"


def _alice(db, email=None):
    uid, token = store.register(store.add_invite(path=db), "alice", PW, path=db)
    if email:
        with store.connect(db) as con:
            con.execute("UPDATE users SET email = ? WHERE id = ?", (email, uid))
    return uid, token


# --------------------------------------------------------------------------
# 发信额度
# --------------------------------------------------------------------------

def test_a_mistyped_invite_does_not_use_up_the_mail_quota(env, outbox):
    client, _, _ = env
    body = {"invite": "typo", "username": "alice", "password": PW, "email": "a@example.com"}
    for _ in range(mobile_limit.MAIL[1] + 1):
        assert client.post("/api/m/auth/register/start", json=body).status_code == 400
    assert client.post("/api/m/auth/register/start",
                       json={**body, "invite": store.add_invite()}).status_code == 200
    assert len(outbox) == 1


def test_email_code_is_withdrawn_when_the_mail_is_not_sent(env, monkeypatch, outbox):
    client, _, _ = env
    h = _register(client)

    def down(*_):
        raise mobile_mail.MailError("HTTP 500")
    ok = mobile_mail.send
    monkeypatch.setattr(mobile_mail, "send", down)
    body = {"email": "a@example.com", "password": PW}
    assert client.post("/api/m/me/email", json=body, headers=h).status_code == 503
    monkeypatch.setattr(mobile_mail, "send", ok)
    assert client.post("/api/m/me/email", json=body, headers=h).status_code == 200      # 不用等 60 秒


def test_forgot_answers_the_same_and_charges_the_same(env, outbox):
    client, _, _ = env
    h = _register(client)
    _bind(client, h, outbox, "alice@example.com")
    mobile_limit.limiter.reset()
    outbox.clear()
    known = client.post("/api/m/auth/forgot", json={"login": "alice"})
    nobody = client.post("/api/m/auth/forgot", json={"login": "nobody"})
    assert (known.status_code, known.json()) == (nobody.status_code, nobody.json())
    assert [m[0] for m in outbox] == ["alice@example.com"]
    left = [client.post("/api/m/auth/forgot", json={"login": "nobody"}).status_code
            for _ in range(mobile_limit.MAIL[1])]
    assert left[-1] == 429


# --------------------------------------------------------------------------
# 重置码、验证码
# --------------------------------------------------------------------------

def test_reset_code_misses_count_per_source(db):
    uid, _ = _alice(db, "a@example.com")
    code = store.new_reset_code(uid, path=db)
    for _ in range(store.RESET_MAX_FAILURES):
        with pytest.raises(store.AccountError):
            store.reset_password("alice", "WRONGCDE", PW2, ip="9.9.9.9", path=db)
    with pytest.raises(store.AccountError) as e:                      # 那个来源停了，对的也不收
        store.reset_password("alice", code, PW2, ip="9.9.9.9", path=db)
    assert e.value.locked
    store.reset_password("alice", code, PW2, ip="1.1.1.1", path=db)   # 本人照常
    store.login("alice", PW2, path=db)


def test_a_new_reset_code_starts_counting_again(db):
    uid, _ = _alice(db, "a@example.com")
    store.new_reset_code(uid, path=db)
    for who in ("alice", "a@example.com"):
        for _ in range(store.RESET_MAX_FAILURES):
            with pytest.raises(store.AccountError):
                store.reset_password(who, "WRONGCDE", PW2, ip="1.1.1.1", path=db)
    code = store.new_reset_code(uid, path=db)
    store.reset_password("a@example.com", code, PW2, ip="1.1.1.1", path=db)


def test_signup_code_counts_per_source_with_a_total(db):
    inv = store.add_invite(path=db)
    _, code = store.start_signup(inv, "bob", PW, "b@example.com", now=1000, path=db)
    wrong = "000000" if code != "000000" else "111111"

    def miss(ip):
        with pytest.raises(store.AccountError):
            store.confirm_signup("b@example.com", wrong, ip=ip, now=1001, path=db)
    for _ in range(store.EMAIL_CODE_MAX_FAILURES):
        miss("9.9.9.9")
    miss("9.9.9.9")                                                   # 停了：这次不再算进总数
    user, _ = store.confirm_signup("b@example.com", code, ip="1.1.1.1", now=1002, path=db)
    assert user["name"] == "bob"

    _, code = store.start_signup(store.add_invite(path=db), "eve", PW, "e@example.com", now=2000, path=db)
    wrong = "000000" if code != "000000" else "111111"
    for i in range(store.SIGNUP_MAX_FAILURES):
        with pytest.raises(store.AccountError):
            store.confirm_signup("e@example.com", wrong, ip=f"10.0.0.{i // 4}", now=2001, path=db)
    with pytest.raises(store.AccountError):                           # 总数到了，对的也晚了
        store.confirm_signup("e@example.com", code, ip="1.1.1.1", now=2002, path=db)


@pytest.mark.parametrize("change", ["password", "new email", "no email"])
def test_reset_code_dies_with_the_credentials_it_was_made_for(db, change):
    uid, _ = _alice(db, "old@example.com")
    code = store.new_reset_code(uid, path=db)
    if change == "password":
        store.change_password(uid, PW, PW2, path=db)
    elif change == "new email":
        _, c = store.start_email_verify(uid, "new@example.com", path=db)
        store.confirm_email(uid, c, path=db)
    else:
        store.remove_email(uid, path=db)
    with pytest.raises(store.AccountError, match="重置码"):
        store.reset_password("alice", code, "a third passphrase", path=db)


def test_one_reset_code_changes_the_password_once(db, monkeypatch):
    """两个请求同时拿着同一个对的码：只有一个改得了。"""
    uid, _ = _alice(db)
    code = store.new_reset_code(uid, path=db)
    gate = threading.Barrier(2, timeout=10)
    real = store._digest
    monkeypatch.setattr(store, "_digest", lambda pw: (gate.wait(), real(pw))[1])
    results = _both(lambda i: store.reset_password("alice", code, f"passphrase number {i}", path=db))
    assert sorted(r is None for r in results) == [False, True]


def _both(fn):
    """两个线程同时跑，返回各自的 AccountError（成功是 None）。"""
    out = [None, None]

    def run(i):
        try:
            fn(i)
        except store.AccountError as e:
            out[i] = e
    ts = [threading.Thread(target=run, args=(i,)) for i in range(2)]
    [t.start() for t in ts]
    [t.join(30) for t in ts]
    return out


# --------------------------------------------------------------------------
# 邀请码
# --------------------------------------------------------------------------

@pytest.mark.parametrize("google", [False, True])
def test_one_invite_opens_one_account(db, monkeypatch, google):
    """两个人同时拿着同一个码，都查过「没用过」才开始写：只开得成一个号。"""
    inv = store.add_invite(path=db)
    gate = threading.Barrier(2, timeout=10)
    real = store._invite_open
    monkeypatch.setattr(store, "_invite_open", lambda row, now: (real(row, now), gate.wait())[0])
    if google:
        results = _both(lambda i: store.google_register(inv, f"user{i}", f"g-{i}", None, path=db))
    else:
        results = _both(lambda i: store.register(inv, f"user{i}", PW, path=db))
    assert sorted(r is None for r in results) == [False, True]
    assert len(store.list_users(path=db)) == 1


def test_deleting_a_user_keeps_the_invite_used_without_the_name(db):
    inv = store.add_invite(path=db)
    uid, _ = store.register(inv, "alice", PW, path=db)
    store.delete_account(uid, PW, path=db)
    assert store.list_invites(path=db)[0]["used_by"] == store.GONE
    with pytest.raises(store.AccountError, match="邀请码"):
        store.register(inv, "bob", PW, path=db)


def test_daily_backup_clears_stale_personal_data(db, tmp_path):
    inv, inv2 = store.add_invite(path=db), store.add_invite(path=db)
    store.register(inv, "alice", PW, path=db)
    store.start_signup(inv2, "bob", PW, "b@example.com", now=time.time() - 86400, path=db)
    with store.connect(db) as con:
        con.execute("INSERT INTO login_fails (name, ip, count, first, last) VALUES ('x', '9.9.9.9', 1, 0, 0)")
        con.execute("UPDATE invites SET used_by = 'left-long-ago' WHERE used_by = 'alice'")
    store.backup(tmp_path / "b.db", path=db)
    con = sqlite3.connect(tmp_path / "b.db")                          # 备份里也没有了
    assert con.execute("SELECT COUNT(*) FROM signups").fetchone()[0] == 0
    assert con.execute("SELECT COUNT(*) FROM login_fails").fetchone()[0] == 0
    assert con.execute("SELECT used_by FROM invites WHERE used_by IS NOT NULL").fetchall() == [(store.GONE,)]
    con.close()


# --------------------------------------------------------------------------
# Google
# --------------------------------------------------------------------------

def test_unlinked_google_does_not_come_back_by_itself(db):
    uid, _ = _alice(db, "a@example.com")
    user, _ = store.google_login("g-1", "a@example.com", path=db)
    assert user["google_linked"]
    assert not store.google_login("g-1", "a@example.com", path=db)[0]["google_linked"]
    store.unlink_google(uid, path=db)
    with pytest.raises(store.AccountError, match="登录方式"):
        store.google_login("g-1", "a@example.com", path=db)
    store.link_google(uid, "g-1", "a@example.com", path=db)           # 自己绑回来照常能用
    assert store.google_login("g-1", "a@example.com", path=db)[0]["id"] == uid


def test_a_second_google_account_is_not_linked_by_email(db):
    uid, _ = _alice(db, "a@example.com")
    store.link_google(uid, "g-1", "other@example.com", path=db)
    with pytest.raises(store.AccountError, match="登录方式"):
        store.google_login("g-2", "a@example.com", path=db)


def test_automatic_google_link_is_announced(env, fake_google, outbox):
    client, _, _ = env
    h = _register(client)
    _bind(client, h, outbox, "alice@example.com")
    outbox.clear()
    for _ in range(2):
        assert client.post("/api/m/auth/google",
                           json={"id_token": "ok:g-1|alice@example.com"}).status_code == 200
    assert [(m[0], "Google" in m[1]) for m in outbox] == [("alice@example.com", True)]


@pytest.mark.parametrize("google,kept", [("alice@example.com", True), ("else@example.com", False)])
def test_password_reset_drops_a_google_login_with_another_email(env, fake_google, outbox, google, kept):
    client, _, _ = env
    h = _register(client)
    _bind(client, h, outbox, "alice@example.com")
    store.link_google(1, "g-1", google)
    code = store.new_reset_code(1)
    outbox.clear()
    r = client.post("/api/m/auth/reset", json={"username": "alice", "code": code, "password": PW2})
    assert r.status_code == 200 and (r.json()["user"]["google"] == google) is kept
    assert ("一起解绑" in outbox[0][2]) is not kept


def test_notice_to_a_replaced_mailbox_points_to_the_admin(env, outbox):
    """旧邮箱收到「邮箱换掉了」：重置码已经发不到这里，不能叫他点「忘记密码」。"""
    client, _, _ = env
    h = _register(client)
    _bind(client, h, outbox, "old@example.com")
    outbox.clear()
    store_code = client.post("/api/m/me/email", json={"email": "new@example.com", "password": PW}, headers=h)
    assert store_code.status_code == 200
    client.post("/api/m/me/email/verify", json={"code": _code(outbox[-1][2])}, headers=h)
    to, _, text = outbox[-1]
    assert to == "old@example.com" and "找管理员要一个重置码" in text and "把邮箱换回来" in text and "点「忘记密码」没有用" in text


# --------------------------------------------------------------------------
# 管理员
# --------------------------------------------------------------------------

def test_admins_cannot_reset_or_sign_out_each_other(env):
    client, login, _ = env
    boss, login_h = login("boss", owner=True), login("second", owner=True)
    second = next(u["id"] for u in store.list_users() if u["name"] == "second")
    me = next(u["id"] for u in store.list_users() if u["name"] == "boss")
    for what in ("reset-code", "sign-out"):
        r = client.post(f"/api/m/admin/users/{second}/{what}", headers=boss)
        assert r.status_code == 400 and "命令行" in r.json()["detail"], what
    assert client.get("/api/m/me", headers=login_h).status_code == 200
    assert client.post(f"/api/m/admin/users/{me}/reset-code", headers=boss).status_code == 200


# --------------------------------------------------------------------------
# 闲置登录、通知开关、提醒
# --------------------------------------------------------------------------

def test_expired_login_takes_its_push_registration_with_it(db):
    uid, token = _alice(db)
    store.add_device(uid, "ExponentPushToken[a]", "ios", session=token, path=db)
    assert [u["id"] for u in store.users_with_devices(path=db)] == [uid]
    old = time.time() - 91 * 86400
    with store.connect(db) as con:
        con.execute("UPDATE tokens SET last_used = ?", (old,))
    assert store.users_with_devices(path=db) == []                    # 推送这一轮就不再给它发
    assert store.user_for_token(token, path=db) is None


def test_two_switches_at_once_both_stick(db):
    uid, _ = _alice(db)
    keys = list(store.PREF_KEYS)[:2]
    was = store.get_prefs(uid, path=db)
    ts = [threading.Thread(target=_flip, args=(db, uid, k, was)) for k in keys]
    [t.start() for t in ts]
    [t.join(30) for t in ts]
    now = store.get_prefs(uid, path=db)
    assert all(now[k] != was[k] for k in keys)


def _flip(db, uid, key, was):
    for want in (not was[key], was[key]) * 10 + (not was[key],):
        store.set_prefs(uid, {key: want}, path=db)


def test_rearm_refuses_a_duplicate(env):
    client, login, _ = env
    h = login("alice")
    body = {"ticker": "AAA", "kind": "above", "price": 100}
    first = client.post("/api/m/me/alerts", json=body, headers=h).json()["alerts"][0]["id"]
    with store.connect() as con:
        con.execute("UPDATE price_alerts SET triggered_at = 1 WHERE id = ?", (first,))
    assert client.post("/api/m/me/alerts", json=body, headers=h).status_code == 200
    r = client.post(f"/api/m/me/alerts/{first}/rearm", headers=h)
    assert r.status_code == 400 and r.json()["code"] == "alert_duplicate"


# --------------------------------------------------------------------------
# 收到解析不了的内容
# --------------------------------------------------------------------------

def test_unusable_input_is_a_client_error(env, monkeypatch):
    client, login, _ = env
    h = login("boss", owner=True)
    raw = {"content-type": "application/json"}
    for body in ('{"username": "a\\ud800", "password": "secret-phrase"}',
                 '{"username": "alice", "password": "secret\\ud800phrase"}'):
        assert client.post("/api/m/auth/login", content=body, headers=raw).status_code == 422
    huge = 10 ** 30
    assert client.delete(f"/api/m/me/alerts/{huge}", headers=h).status_code == 422
    assert client.post(f"/api/m/admin/users/{huge}/reset-code", headers=h).status_code == 422
    monkeypatch.setenv("MOBILE_SCANNER_KEY", "k")
    r = client.get("/api/m/scan-tickers", headers={"Authorization": "Bearer é".encode("latin-1")})
    assert r.status_code == 401


def test_validation_errors_do_not_echo_what_was_sent(env):
    client, _, _ = env
    r = client.post("/api/m/auth/login", json={"username": "alice", "password": {"typed": "secret-phrase"}})
    assert r.status_code == 422 and "secret-phrase" not in r.text
    assert {"type", "loc", "msg"} == set(r.json()["detail"][0])
    r = client.post("/api/m/auth/login", content='{"username": NaN, "password": "x"}',
                    headers={"content-type": "application/json"})
    assert r.status_code == 422


@pytest.mark.parametrize("send", ["binary", "deep", "text", "surrogate"])
def test_stream_closes_on_unreadable_messages(env, fake_hub, send):
    client, _, _ = env
    with client.websocket_connect("/api/m/stream") as ws:
        if send == "binary":
            ws.send_bytes(b"\x00\xff")
        else:
            ws.send_text({"deep": "[" * 60000, "text": "hello",
                          "surrogate": json.dumps({"token": "\ud800"})}[send])
        with pytest.raises(WebSocketDisconnect) as e:
            ws.receive_json()
    assert e.value.code == 1003


# --------------------------------------------------------------------------
# 忙、建表
# --------------------------------------------------------------------------

def test_a_long_queue_for_hashing_answers_busy(env, monkeypatch):
    client, _, _ = env
    _register(client)
    monkeypatch.setattr(store, "KDF_WAIT", 0.01)
    gate = threading.BoundedSemaphore(1)
    monkeypatch.setattr(store, "_KDF_GATE", gate)
    gate.acquire()
    for _ in range(store.MAX_FAILURES + 2):                           # 没排上不算输错
        r = client.post("/api/m/auth/login", json={"username": "alice", "password": PW})
        assert r.status_code == 503 and "正忙" in r.json()["detail"]
    gate.release()
    assert client.post("/api/m/auth/login", json={"username": "alice", "password": PW}).status_code == 200


def test_tables_are_set_up_once_per_database(db, monkeypatch):
    calls = []
    real = store._migrate
    monkeypatch.setattr(store, "_migrate", lambda con: (calls.append(1), real(con)))
    for _ in range(3):
        store.list_users(path=db)
    assert len(calls) == 1
    # 服务没停就把一份旧备份换回来：照样补列
    old = db.with_name("old.db")
    con = sqlite3.connect(old)
    con.executescript("CREATE TABLE users (id INTEGER PRIMARY KEY, name TEXT NOT NULL UNIQUE, "
                      "is_owner INTEGER NOT NULL DEFAULT 0, created REAL NOT NULL);"
                      "INSERT INTO users (name, created) VALUES ('old', 0);")
    con.commit()
    con.close()
    old.replace(db)
    assert [u["name"] for u in store.list_users(path=db)] == ["old"] and len(calls) == 2
