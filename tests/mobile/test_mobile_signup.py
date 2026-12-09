# -*- coding: utf-8 -*-
"""邮箱注册：先发验证码、填对了才开号和用掉邀请码。临时库，发邮件换成假的。"""
import re

import pytest

from app.mobile import mail as mobile_mail
from app.mobile import store
from tests.mobile.test_mobile_google_email import outbox  # noqa: F401 —— fixture
from tests.mobile.test_mobile_service import env  # noqa: F401 —— fixture

PW = "correct horse battery"


@pytest.fixture
def db(tmp_path):
    return tmp_path / "a.db"


def _code(text: str) -> str:
    return re.search(r"^\s{4}(\S+)$", text, re.M).group(1)


def _users(db):
    with store.connect(db) as con:
        return [dict(r) for r in con.execute("SELECT name, email FROM users")]


# --------------------------------------------------------------------------
# mobile_store
# --------------------------------------------------------------------------

def test_signup_creates_account_only_after_code(db):
    inv = store.add_invite(path=db)
    email, code = store.start_signup(inv, "Alice", PW, " Alice@Example.com ", now=1000, path=db)
    assert email == "alice@example.com" and re.fullmatch(r"\d{6}", code)
    assert _users(db) == []                                         # 还没开号
    assert store.list_invites(path=db)[0]["used_by"] is None        # 邀请码也没用掉
    with pytest.raises(store.AccountError, match="验证码"):
        store.confirm_signup(email, "000000" if code != "000000" else "111111", now=1001, path=db)
    user, token = store.confirm_signup("ALICE@example.com", f" {code[:3]} {code[3:]} ", now=1002, path=db)
    assert user == {"id": user["id"], "name": "alice", "is_owner": False}
    assert _users(db) == [{"name": "alice", "email": "alice@example.com"}]
    assert store.list_invites(path=db)[0]["used_by"] == "alice"
    assert store.login("alice", PW, path=db)[0]["name"] == "alice"
    with store.connect(db) as con:                                  # 摘要按现行参数算、也按它记
        assert con.execute("SELECT kdf FROM credentials").fetchone()["kdf"] == store.KDF
    assert store.user_for_token(token, path=db)["name"] == "alice"
    with pytest.raises(store.AccountError):                         # 码用过就没了
        store.confirm_signup(email, code, now=1003, path=db)


def test_signup_checks_before_sending(db):
    inv = store.add_invite(path=db)
    store.register(store.add_invite(path=db), "taken", PW, path=db)
    with store.connect(db) as con:
        con.execute("UPDATE users SET email = 'used@example.com' WHERE name = 'taken'")
    for args, msg in [(("nope", "bob", PW, "b@example.com"), "邀请码"),
                      ((inv, "taken", PW, "b@example.com"), "用户名"),
                      ((inv, "bob", PW, "USED@example.com"), "邮箱已经注册"),
                      ((inv, "bob", "short", "b@example.com"), "密码"),
                      ((inv, "bob", PW, "not-an-email"), "邮箱格式")]:
        with pytest.raises(store.AccountError, match=msg):
            store.start_signup(*args, now=1000, path=db)


def test_signup_resend_waits_and_overwrites(db):
    inv = store.add_invite(path=db)
    store.start_signup(inv, "bob", PW, "b@example.com", now=1000, path=db)
    with pytest.raises(store.AccountError, match="秒后再试"):
        store.start_signup(inv, "bob", PW, "b@example.com", now=1030, path=db)
    _, code = store.start_signup(inv, "bobby", PW, "b@example.com", now=1061, path=db)
    user, _ = store.confirm_signup("b@example.com", code, now=1070, path=db)
    assert user["name"] == "bobby"                                  # 以最后一次填的为准


def test_signup_code_expires_and_dies_after_failures(db):
    inv = store.add_invite(path=db)
    _, code = store.start_signup(inv, "bob", PW, "b@example.com", now=1000, path=db)
    with pytest.raises(store.AccountError):
        store.confirm_signup("b@example.com", code, now=1000 + store.EMAIL_CODE_MINUTES * 60 + 1,
                             path=db)
    _, code = store.start_signup(inv, "bob", PW, "b@example.com", now=5000, path=db)
    wrong = "000000" if code != "000000" else "111111"
    for _ in range(store.EMAIL_CODE_MAX_FAILURES):
        with pytest.raises(store.AccountError):
            store.confirm_signup("b@example.com", wrong, now=5001, path=db)
    with pytest.raises(store.AccountError):                         # 对的码也晚了
        store.confirm_signup("b@example.com", code, now=5002, path=db)
    assert _users(db) == []


def test_signup_rechecks_at_confirm(db):
    """发码到填码之间，邀请码被别人用掉 / 用户名被别人占了：不开号，也不留半截。"""
    inv = store.add_invite(path=db)
    _, c1 = store.start_signup(inv, "bob", PW, "b@example.com", now=1000, path=db)
    _, c2 = store.start_signup(inv, "carol", PW, "c@example.com", now=1000, path=db)
    store.confirm_signup("b@example.com", c1, now=1010, path=db)
    with pytest.raises(store.AccountError, match="邀请码"):
        store.confirm_signup("c@example.com", c2, now=1011, path=db)
    assert [u["name"] for u in _users(db)] == ["bob"]

    inv2, inv3 = store.add_invite(path=db), store.add_invite(path=db)
    _, c3 = store.start_signup(inv2, "dave", PW, "d@example.com", now=2000, path=db)
    _, c4 = store.start_signup(inv3, "dave", PW, "d2@example.com", now=2000, path=db)
    store.confirm_signup("d@example.com", c3, now=2010, path=db)
    with pytest.raises(store.AccountError, match="用户名"):
        store.confirm_signup("d2@example.com", c4, now=2011, path=db)
    assert store.list_invites(path=db)[-1]["used_by"] is None       # inv3 没被用掉


def test_drop_signup_only_removes_its_own_code(db):
    """发信失败的清理晚到：同一个邮箱已经重发过，新的那条不能被删。"""
    inv = store.add_invite(path=db)
    _, old = store.start_signup(inv, "bob", PW, "b@example.com", now=1000, path=db)
    _, new = store.start_signup(inv, "bob", PW, "b@example.com", now=1100, path=db)
    store.drop_signup("b@example.com", old, path=db)
    user, _ = store.confirm_signup("b@example.com", new, now=1110, path=db)
    assert user["name"] == "bob"


def test_permanent_invite_signup(db):
    inv = store.add_invite(permanent=True, path=db)
    _, code = store.start_signup(inv, "mom", PW, "m@example.com", now=10 ** 10, path=db)
    store.confirm_signup("m@example.com", code, now=10 ** 10 + 5, path=db)
    assert store.list_invites(path=db)[0]["used_by"] == "mom"


# --------------------------------------------------------------------------
# 接口
# --------------------------------------------------------------------------

def test_signup_endpoints(env, outbox):
    client, _, _ = env
    inv = store.add_invite()
    body = {"invite": inv, "username": "Alice", "password": PW, "email": "Alice@Example.com"}
    # 开了邮件：老的直接注册不让用，提示升级
    r = client.post("/api/m/auth/register", json={k: body[k] for k in ("invite", "username", "password")})
    assert r.status_code == 400 and r.json()["code"] == "need_email"
    r = client.post("/api/m/auth/register/start", json=body)
    assert r.json() == {"sent": "alice@example.com", "minutes": store.EMAIL_CODE_MINUTES}
    (to, subject, text), = outbox
    assert to == "alice@example.com" and "注册" in subject
    r = client.post("/api/m/auth/register/verify", json={"email": "alice@example.com", "code": "x"})
    assert r.status_code == 400
    r = client.post("/api/m/auth/register/verify",
                    json={"email": "alice@example.com", "code": _code(text)})
    assert r.status_code == 200, r.text
    assert r.json()["user"] == {"name": "alice", "is_owner": False, "has_password": True,
                                "email": "alice@example.com", "google": None}
    h = {"Authorization": f"Bearer {r.json()['token']}"}
    assert client.get("/api/m/me", headers=h).status_code == 200
    # 同一个邀请码不能再发
    body2 = {**body, "username": "bob", "email": "b@example.com"}
    r = client.post("/api/m/auth/register/start", json=body2)
    assert r.status_code == 400 and "邀请码" in r.json()["detail"]
    assert len(outbox) == 1


def test_signup_mail_off_keeps_old_register(env, monkeypatch):
    client, _, _ = env
    monkeypatch.delenv("RESEND_API_KEY", raising=False)
    body = {"invite": store.add_invite(), "username": "alice", "password": PW}
    assert client.post("/api/m/auth/register/start",
                       json={**body, "email": "a@example.com"}).status_code == 503
    assert client.post("/api/m/auth/register", json=body).status_code == 200


def test_signup_send_failure_allows_retry(env, monkeypatch):
    client, _, _ = env
    monkeypatch.setenv("RESEND_API_KEY", "re_x")
    monkeypatch.setenv("MOBILE_MAIL_FROM", "a <b@c.com>")
    sent = []

    def flaky(to, subject, text):
        if not sent:
            sent.append(None)
            raise mobile_mail.MailError("邮件发送失败：HTTP 500")
        sent.append(text)
    monkeypatch.setattr(mobile_mail, "send", flaky)
    body = {"invite": store.add_invite(), "username": "alice", "password": PW, "email": "a@example.com"}
    assert client.post("/api/m/auth/register/start", json=body).status_code == 503
    # 没发出去的那次不占「60 秒内别重发」
    assert client.post("/api/m/auth/register/start", json=body).status_code == 200


def test_signup_mail_quota_per_ip(env, outbox):
    client, _, _ = env
    inv = store.add_invite()
    codes = []
    for i in range(6):
        r = client.post("/api/m/auth/register/start", json={
            "invite": inv, "username": f"user{i}", "password": PW, "email": f"u{i}@example.com"})
        codes.append(r.status_code)
    assert codes == [200] * 5 + [429]


def test_signup_started_before_kdf_upgrade_still_logs_in(db):
    """升级前开始注册的：signups 里的摘要是老参数算的，开号时 kdf 要照抄，不能写成现行的。"""
    inv = store.add_invite(path=db)
    email, code = store.start_signup(inv, "Alice", PW, "alice@example.com", now=1000, path=db)
    salt = b"s" * 16
    with store.connect(db) as con:                                  # 摆成升级前存进来的样子
        con.execute("UPDATE signups SET salt = ?, hash = ?, kdf = ?",
                    (salt, store._scrypt(PW, salt, store.KDF_LEGACY), store.KDF_LEGACY))
    store.confirm_signup(email, code, now=1001, path=db)
    assert store.login("alice", PW, path=db)[0]["name"] == "alice"
    with store.connect(db) as con:                                  # 登录时顺手换成现行参数
        assert con.execute("SELECT kdf FROM credentials").fetchone()["kdf"] == store.KDF


def test_old_signups_table_gets_kdf_column(db):
    """#74 建的 signups 表没有 kdf 列：补上，已有的行按老参数算。"""
    import sqlite3
    store.add_invite(path=db)                                       # 先建一个完整的新库
    con = sqlite3.connect(db)
    con.executescript("""
        DROP TABLE signups;
        CREATE TABLE signups (email TEXT PRIMARY KEY, name TEXT NOT NULL, invite_hash TEXT NOT NULL,
                              salt BLOB NOT NULL, hash BLOB NOT NULL, code_hash TEXT NOT NULL,
                              created REAL NOT NULL, failures INTEGER NOT NULL DEFAULT 0);
        INSERT INTO signups VALUES ('a@example.com', 'a', 'x', x'00', x'00', 'y', 1, 0);
    """)
    con.commit()
    con.close()
    with store.connect(db) as con:
        assert con.execute("SELECT kdf FROM signups").fetchone()["kdf"] == store.KDF_LEGACY
