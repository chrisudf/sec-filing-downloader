# -*- coding: utf-8 -*-
"""Google 登录、绑定邮箱、邮件找回密码。临时库；Google 验签和发邮件都换成假的，不联网。"""
import time

import pytest

from app.mobile import google as mobile_google
from app.mobile import mail as mobile_mail
from app.mobile import store
from tests.mobile.test_mobile_service import env  # noqa: F401 —— fixture

PW = "correct horse battery"
PW2 = "another long passphrase"


@pytest.fixture
def db(tmp_path):
    return tmp_path / "a.db"


# --------------------------------------------------------------------------
# mobile_store
# --------------------------------------------------------------------------

def test_google_register_then_login(db):
    code = store.add_invite(path=db)
    uid, token = store.google_register(code, "Carol", "g-1", "carol@gmail.com", path=db)
    assert store.user_for_token(token, path=db)["name"] == "carol"
    info = store.account_info(uid, path=db)
    assert info == {"has_password": False, "email": "carol@gmail.com", "google": "carol@gmail.com"}
    user, token2 = store.google_login("g-1", "carol@gmail.com", path=db)
    assert user["id"] == uid and token2 != token
    assert store.google_login("g-other", None, path=db) is None
    with pytest.raises(store.AccountError, match="注册过"):
        store.google_register(store.add_invite(path=db), "carol2", "g-1", None, path=db)
    with pytest.raises(store.AccountError, match="邀请码"):           # 码用过了
        store.google_register(code, "dave", "g-2", None, path=db)


def test_google_login_links_by_verified_email_only(db):
    uid, _ = store.register(store.add_invite(path=db), "alice", PW, path=db)
    # 没验证过的邮箱（email=None）不能拿来对应
    assert store.google_login("g-a", None, path=db) is None
    email, code = store.start_email_verify(uid, "Alice@Example.com", path=db)
    assert email == "alice@example.com"
    store.confirm_email(uid, code, path=db)
    user, _ = store.google_login("g-a", "alice@example.com", path=db)
    assert user["id"] == uid
    assert store.account_info(uid, path=db)["google"] == "alice@example.com"
    user, _ = store.google_login("g-a", None, path=db)                # 绑上之后不看邮箱
    assert user["id"] == uid


def test_link_and_unlink_google(db):
    uid, _ = store.register(store.add_invite(path=db), "alice", PW, path=db)
    other, _ = store.register(store.add_invite(path=db), "bob", PW, path=db)
    store.link_google(uid, "g-a", "a@gmail.com", path=db)
    with pytest.raises(store.AccountError, match="别的用户"):
        store.link_google(other, "g-a", None, path=db)
    store.link_google(uid, "g-a2", None, path=db)                    # 换绑：一人一个
    assert store.google_login("g-a", None, path=db) is None
    assert store.google_login("g-a2", None, path=db)[0]["id"] == uid
    store.unlink_google(uid, path=db)
    assert store.account_info(uid, path=db)["google"] is None
    gid, _ = store.google_register(store.add_invite(path=db), "carol", "g-c", None, path=db)
    with pytest.raises(store.AccountError, match="设密码"):          # 没密码不能解绑
        store.unlink_google(gid, path=db)


def test_google_only_account_sets_password_and_deletes_with_google(db):
    uid, _ = store.google_register(store.add_invite(path=db), "carol", "g-c", None, path=db)
    with pytest.raises(store.AccountError):
        store.change_password(uid, None, PW, path=db)
    with pytest.raises(store.AccountError):
        store.change_password(uid, None, PW, google_sub="g-someone-else", path=db)
    store.change_password(uid, None, PW, google_sub="g-c", path=db)
    store.login("carol", PW, path=db)
    # 有了密码以后就得用密码
    with pytest.raises(store.AccountError):
        store.delete_account(uid, None, google_sub="g-c", path=db)
    store.delete_account(uid, PW, path=db)
    assert store.google_login("g-c", None, path=db) is None          # 绑定跟着删了
    gid, _ = store.google_register(store.add_invite(path=db), "dave", "g-d", None, path=db)
    store.delete_account(gid, None, google_sub="g-d", path=db)


def test_email_verify_rules(db):
    uid, _ = store.register(store.add_invite(path=db), "alice", PW, path=db)
    bob, _ = store.register(store.add_invite(path=db), "bob", PW, path=db)
    for bad in ("nope", "a@b", "a b@c.com", "x" * 250 + "@a.com"):
        with pytest.raises(store.AccountError, match="格式"):
            store.start_email_verify(uid, bad, path=db)
    t0 = time.time()
    _, code = store.start_email_verify(uid, "a@example.com", now=t0, path=db)
    assert code.encode() not in db.read_bytes()
    with pytest.raises(store.AccountError, match="秒后"):              # 一分钟内不重发
        store.start_email_verify(uid, "a@example.com", now=t0 + 5, path=db)
    with pytest.raises(store.AccountError, match="过期"):
        store.confirm_email(uid, code, now=t0 + store.EMAIL_CODE_MINUTES * 60 + 1, path=db)
    store.confirm_email(uid, f" {code} ", now=t0 + 10, path=db)
    assert store.account_info(uid, path=db)["email"] == "a@example.com"
    with pytest.raises(store.AccountError, match="别的账号"):
        store.start_email_verify(bob, "A@example.com", path=db)
    store.remove_email(uid, path=db)
    assert store.account_info(uid, path=db)["email"] is None


def test_email_code_dies_after_too_many_failures(db):
    uid, _ = store.register(store.add_invite(path=db), "alice", PW, path=db)
    _, code = store.start_email_verify(uid, "a@example.com", path=db)
    wrong = "000000" if code != "000000" else "111111"
    for _ in range(store.EMAIL_CODE_MAX_FAILURES):
        with pytest.raises(store.AccountError):
            store.confirm_email(uid, wrong, path=db)
    with pytest.raises(store.AccountError):
        store.confirm_email(uid, code, path=db)


def test_email_reset_by_name_or_email(db):
    uid, old = store.register(store.add_invite(path=db), "alice", PW, path=db)
    assert store.start_email_reset("alice", path=db) is None          # 没绑邮箱
    _, code = store.start_email_verify(uid, "a@example.com", path=db)
    store.confirm_email(uid, code, path=db)
    assert store.start_email_reset("nobody", path=db) is None
    t0 = time.time()
    email, name, rc = store.start_email_reset("A@Example.com", now=t0, path=db)
    assert (email, name) == ("a@example.com", "alice")
    assert store.start_email_reset("alice", now=t0 + 5, path=db) is None   # 一分钟内不重发
    user, token = store.reset_password("a@example.com", rc, PW2, path=db)  # 用邮箱也行
    assert user["id"] == uid and store.user_for_token(old, path=db) is None
    store.login("alice", PW2, path=db)


def test_old_database_gets_email_column(db):
    import sqlite3
    con = sqlite3.connect(db)
    con.executescript("CREATE TABLE users (id INTEGER PRIMARY KEY, name TEXT NOT NULL UNIQUE, "
                      "is_owner INTEGER NOT NULL DEFAULT 0, created REAL NOT NULL);"
                      "INSERT INTO users (name, created) VALUES ('old', 0);")
    con.commit()
    con.close()
    assert store.account_info(1, path=db)["email"] is None


# --------------------------------------------------------------------------
# 接口
# --------------------------------------------------------------------------

@pytest.fixture
def fake_google(monkeypatch):
    """假 ID token："sub|email"，email 空 = 没验证过。"""
    monkeypatch.setenv("MOBILE_GOOGLE_CLIENT_IDS", "web-id.apps.googleusercontent.com,android-id")

    def verify(token):
        if not token.startswith("ok:"):
            raise store.AccountError("Google 登录没通过，请重试")
        sub, _, email = token[3:].partition("|")
        return {"sub": sub, "email": email or None}
    monkeypatch.setattr(mobile_google, "verify", verify)


@pytest.fixture
def outbox(monkeypatch):
    sent = []
    monkeypatch.setenv("RESEND_API_KEY", "re_test")
    monkeypatch.setenv("MOBILE_MAIL_FROM", "TickerWing <no-reply@example.com>")
    monkeypatch.setattr(mobile_mail, "send", lambda to, subject, text: sent.append((to, subject, text)))
    return sent


def _code(text: str) -> str:
    import re
    return re.search(r"^\s{4}(\S+)$", text, re.M).group(1)


def test_auth_config(env, monkeypatch):
    client, _, _ = env
    monkeypatch.delenv("MOBILE_GOOGLE_CLIENT_IDS", raising=False)
    monkeypatch.delenv("RESEND_API_KEY", raising=False)
    assert client.get("/api/m/auth/config").json() == {"google_client_id": None, "mail": False,
                                                       "signup_email": False}
    monkeypatch.setenv("MOBILE_GOOGLE_CLIENT_IDS", " web-id , android-id")
    monkeypatch.setenv("RESEND_API_KEY", "re_x")
    monkeypatch.setenv("MOBILE_MAIL_FROM", "a <b@c.com>")
    assert client.get("/api/m/auth/config").json() == {"google_client_id": "web-id", "mail": True,
                                                       "signup_email": True}


def test_google_endpoint_needs_invite_then_logs_in(env, fake_google):
    client, _, _ = env
    r = client.post("/api/m/auth/google", json={"id_token": "ok:g-9|new@gmail.com"})
    assert r.status_code == 409 and r.json()["code"] == "need_invite"
    assert client.post("/api/m/auth/google", json={"id_token": "bad"}).status_code == 400
    invite = store.add_invite()
    r = client.post("/api/m/auth/google", json={"id_token": "ok:g-9|new@gmail.com",
                                                "invite": invite, "username": "Newbie"})
    assert r.status_code == 200, r.text
    assert r.json()["user"] == {"name": "newbie", "is_owner": False, "has_password": False,
                                "email": "new@gmail.com", "google": "new@gmail.com"}
    r = client.post("/api/m/auth/google", json={"id_token": "ok:g-9|new@gmail.com"})
    token = r.json()["token"]
    me = client.get("/api/m/me", headers={"Authorization": f"Bearer {token}"}).json()
    assert me["user"]["name"] == "newbie"
    # 设第一个密码：不带原密码，带 Google 重新确认
    h = {"Authorization": f"Bearer {token}"}
    assert client.post("/api/m/me/password", json={"new": PW}, headers=h).status_code == 400
    assert client.post("/api/m/me/password", json={"new": PW, "id_token": "ok:g-9|"},
                       headers=h).status_code == 200
    assert client.post("/api/m/auth/login", json={"username": "newbie", "password": PW}).status_code == 200


def test_link_google_endpoint(env, fake_google):
    client, issue, _ = env
    h = issue("alice")
    r = client.post("/api/m/me/google", json={"id_token": "ok:g-a|a@gmail.com"}, headers=h)
    assert r.json()["user"]["google"] == "a@gmail.com"
    r = client.post("/api/m/auth/google", json={"id_token": "ok:g-a|"})
    assert r.json()["user"]["name"] == "alice"
    r = client.delete("/api/m/me/google", headers=h)        # alice 是命令行建的、没密码
    assert r.status_code == 400 and "设密码" in r.json()["detail"]


def test_email_bind_and_forgot_flow(env, outbox):
    client, _, _ = env
    _, token = store.register(store.add_invite(), "alice", PW)   # 开了邮件，接口只认先验邮箱的注册
    h = {"Authorization": f"Bearer {token}"}
    r = client.post("/api/m/me/email", json={"email": "Alice@Example.com", "password": PW},
                    headers=h)
    assert r.json()["sent"] == "alice@example.com"
    (to, subject, text), = outbox
    assert to == "alice@example.com" and "验证码" in subject
    assert client.post("/api/m/me/email/verify", json={"code": "nope"}, headers=h).status_code == 400
    r = client.post("/api/m/me/email/verify", json={"code": _code(text)}, headers=h)
    assert r.json()["user"]["email"] == "alice@example.com"
    # 找回：不存在的人和存在的人回应一样，只有存在的人收到信
    for login in ("ghost", "alice@example.com"):
        r = client.post("/api/m/auth/forgot", json={"login": login})
        assert r.json() == {"ok": True, "minutes": store.RESET_MINUTES}
    assert len(outbox) == 2
    to, subject, text = outbox[-1]
    assert to == "alice@example.com" and "alice" in text
    r = client.post("/api/m/auth/reset", json={"username": "alice@example.com",
                                               "code": _code(text), "password": PW2})
    assert r.status_code == 200
    assert client.post("/api/m/auth/login", json={"username": "alice", "password": PW2}).status_code == 200
    r = client.post("/api/m/me/email/remove", json={"password": PW2},
                    headers={"Authorization": f"Bearer {r.json()['token']}"})
    assert r.json()["user"]["email"] is None


def test_mail_off_and_mail_failures(env, monkeypatch):
    client, issue, _ = env
    monkeypatch.delenv("RESEND_API_KEY", raising=False)
    h = issue("alice")
    assert client.post("/api/m/me/email", json={"email": "a@b.com"}, headers=h).status_code == 503
    assert client.post("/api/m/auth/forgot", json={"login": "alice"}).status_code == 503
    monkeypatch.setenv("RESEND_API_KEY", "re_x")
    monkeypatch.setenv("MOBILE_MAIL_FROM", "a <b@c.com>")

    def boom(*a):
        raise mobile_mail.MailError("邮件发送失败：HTTP 500")
    monkeypatch.setattr(mobile_mail, "send", boom)
    assert client.post("/api/m/me/email", json={"email": "a@b.com"}, headers=h).status_code == 503


def test_mail_rate_limit(env, outbox):
    client, _, _ = env
    codes = [client.post("/api/m/auth/forgot", json={"login": f"u{i}"}).status_code for i in range(7)]
    assert codes[:5] == [200] * 5 and codes[5] == 429


def test_real_verify_rejects_garbage(monkeypatch):
    monkeypatch.setenv("MOBILE_GOOGLE_CLIENT_IDS", "web-id")
    with pytest.raises(store.AccountError):
        mobile_google.verify("not.a.jwt")
    monkeypatch.delenv("MOBILE_GOOGLE_CLIENT_IDS")
    with pytest.raises(store.AccountError, match="没开"):
        mobile_google.verify("x")


def test_resend_request_shape(monkeypatch):
    calls = []

    class R:
        status_code = 200
    monkeypatch.setenv("RESEND_API_KEY", "re_k")
    monkeypatch.setenv("MOBILE_MAIL_FROM", "TW <n@x.com>")
    monkeypatch.setattr(mobile_mail.requests, "post", lambda url, **kw: calls.append((url, kw)) or R())
    mobile_mail.send("to@x.com", "s", "t")
    url, kw = calls[0]
    assert url == mobile_mail.API and kw["json"]["to"] == ["to@x.com"]
    assert kw["headers"]["Authorization"] == "Bearer re_k"
    R.status_code = 422
    with pytest.raises(mobile_mail.MailError, match="422"):
        mobile_mail.send("to@x.com", "s", "t")

