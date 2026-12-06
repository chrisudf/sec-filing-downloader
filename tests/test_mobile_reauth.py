# -*- coding: utf-8 -*-
"""换绑 / 解绑邮箱和 Google 之前要再确认一次是本人；改动之后给原来的邮箱发通知。
临时库；Google 验签和发邮件都换成假的，不联网。"""
import pytest

from app import mobile_limit
from app import mobile_store as store
from tests.test_mobile_google_email import PW, PW2, _code, fake_google, outbox  # noqa: F401
from tests.test_mobile_service import env  # noqa: F401 —— fixture


@pytest.fixture
def db(tmp_path):
    return tmp_path / "a.db"


# --------------------------------------------------------------------------
# mobile_store
# --------------------------------------------------------------------------

def test_require_reauth_rules(db):
    cli, _ = store.add_user("cli", path=db)                         # 命令行建的：没密码、没 Google
    assert store.reauth_exempt(cli, path=db)
    store.require_reauth(cli, None, path=db)                        # 没东西可验，放行

    uid, _ = store.register(store.add_invite(path=db), "alice", PW, path=db)
    assert not store.reauth_exempt(uid, path=db)
    with pytest.raises(store.AccountError) as e:
        store.require_reauth(uid, None, path=db)
    assert e.value.code == "reauth_required"
    with pytest.raises(store.AccountError) as e:
        store.require_reauth(uid, "wrong password", path=db)
    assert e.value.code == "reauth_failed"
    store.require_reauth(uid, PW, path=db)
    # 有密码的人不能拿 Google 代替密码
    store.link_google(uid, "g-a", None, path=db)
    with pytest.raises(store.AccountError) as e:
        store.require_reauth(uid, None, "g-a", path=db)
    assert e.value.code == "reauth_required"

    gid, _ = store.google_register(store.add_invite(path=db), "carol", "g-c", None, path=db)
    with pytest.raises(store.AccountError) as e:
        store.require_reauth(gid, None, path=db)
    assert e.value.code == "reauth_required"
    with pytest.raises(store.AccountError) as e:
        store.require_reauth(gid, None, "g-someone-else", path=db)
    assert e.value.code == "reauth_failed"
    store.require_reauth(gid, None, "g-c", path=db)
    assert store.google_subject(gid, path=db) == "g-c" and store.google_subject(cli, path=db) is None


# --------------------------------------------------------------------------
# 接口
# --------------------------------------------------------------------------

def _register(client, name="alice", pw=PW):
    reg = client.post("/api/m/auth/register", json={"invite": store.add_invite(),
                                                    "username": name, "password": pw}).json()
    return {"Authorization": f"Bearer {reg['token']}"}


def _bind(client, h, outbox, email, pw=PW):
    r = client.post("/api/m/me/email", json={"email": email, "password": pw}, headers=h)
    assert r.status_code == 200, r.text
    r = client.post("/api/m/me/email/verify", json={"code": _code(outbox[-1][2])}, headers=h)
    assert r.status_code == 200, r.text


def test_stolen_token_cannot_take_over_through_email(env, outbox):
    """只拿着登录 token：绑不了自己的邮箱，也就走不通「忘记密码」把号拿走。"""
    client, _, _ = env
    h = _register(client)
    r = client.post("/api/m/me/email", json={"email": "thief@example.com"}, headers=h)
    assert r.status_code == 400 and r.json()["code"] == "reauth_required"
    r = client.post("/api/m/me/email", json={"email": "thief@example.com", "password": "guess 123"},
                    headers=h)
    assert r.status_code == 400 and r.json()["code"] == "reauth_failed"
    assert outbox == []                                             # 一封验证码都没发出去
    _bind(client, h, outbox, "alice@example.com")
    # 老 app 的 DELETE 带不了密码：拒绝；新接口不带密码、带错密码也拒绝
    r = client.delete("/api/m/me/email", headers=h)
    assert r.status_code == 400 and r.json()["code"] == "reauth_required"
    assert client.post("/api/m/me/email/remove", json={}, headers=h).json()["code"] == "reauth_required"
    assert (client.post("/api/m/me/email/remove", json={"password": "x" * 9}, headers=h)
            .json()["code"] == "reauth_failed")
    assert client.get("/api/m/me", headers=h).json()["user"]["email"] == "alice@example.com"


def test_old_email_is_told_when_changed_or_removed(env, outbox):
    client, _, _ = env
    h = _register(client)
    _bind(client, h, outbox, "old@example.com")
    outbox.clear()
    with store.connect() as con:                                    # 跳过「一分钟内不重发」
        con.execute("DELETE FROM email_codes")
    _bind(client, h, outbox, "new@example.com")
    (to1, _s1, _t1), (to2, subject, text) = outbox
    assert to1 == "new@example.com"                                 # 验证码发到新地址
    assert to2 == "old@example.com" and "换掉" in subject           # 通知发到旧地址
    assert "n***@example.com" in text and "new@example.com" not in text
    outbox.clear()
    r = client.post("/api/m/me/email/remove", json={"password": PW}, headers=h)
    assert r.json()["user"]["email"] is None
    (to, subject, _), = outbox
    assert to == "new@example.com" and "解绑" in subject


def test_first_bind_sends_no_notice(env, outbox):
    client, _, _ = env
    h = _register(client)
    _bind(client, h, outbox, "a@example.com")
    assert len(outbox) == 1                                         # 只有那封验证码


def test_exempt_account_keeps_old_behaviour(env, outbox):
    """命令行建的、没密码也没 Google 的账号：没东西可验，照旧。"""
    client, issue, _ = env
    h = issue("cli")
    r = client.post("/api/m/me/email", json={"email": "c@example.com"}, headers=h)
    assert r.status_code == 200
    client.post("/api/m/me/email/verify", json={"code": _code(outbox[-1][2])}, headers=h)
    assert client.delete("/api/m/me/email", headers=h).json()["user"]["email"] is None


def test_link_google_needs_password(env, fake_google, outbox):
    client, _, _ = env
    h = _register(client)
    _bind(client, h, outbox, "alice@example.com")
    outbox.clear()
    r = client.post("/api/m/me/google", json={"id_token": "ok:g-thief|t@gmail.com"}, headers=h)
    assert r.status_code == 400 and r.json()["code"] == "reauth_required"
    r = client.post("/api/m/me/google", json={"id_token": "ok:g-thief|t@gmail.com",
                                              "password": "wrong pass"}, headers=h)
    assert r.json()["code"] == "reauth_failed"
    assert client.post("/api/m/auth/google", json={"id_token": "ok:g-thief|"}).status_code == 409
    r = client.post("/api/m/me/google", json={"id_token": "ok:g-a|a@gmail.com", "password": PW},
                    headers=h)
    assert r.json()["user"]["google"] == "a@gmail.com"
    (to, subject, text), = outbox                                   # 绑定的邮箱收到通知
    assert to == "alice@example.com" and "Google" in subject and "a***@gmail.com" in text
    # 重绑同一个账号什么都没变：不用再确认
    assert client.post("/api/m/me/google", json={"id_token": "ok:g-a|a@gmail.com"},
                       headers=h).status_code == 200
    # 解绑：老接口拒绝，新接口要密码
    assert client.delete("/api/m/me/google", headers=h).json()["code"] == "reauth_required"
    assert client.post("/api/m/me/google/unlink", json={}, headers=h).json()["code"] == "reauth_required"
    r = client.post("/api/m/me/google/unlink", json={"password": PW}, headers=h)
    assert r.json()["user"]["google"] is None
    assert "解绑" in outbox[-1][1]


def test_google_only_account_relinks_with_current_google(env, fake_google):
    """没密码的人换绑：要证明自己是现在绑着的那个 Google 账号。"""
    client, _, _ = env
    r = client.post("/api/m/auth/google", json={"id_token": "ok:g-c|c@gmail.com",
                                                "invite": store.add_invite(), "username": "carol"})
    h = {"Authorization": f"Bearer {r.json()['token']}"}
    r = client.post("/api/m/me/google", json={"id_token": "ok:g-new|n@gmail.com"}, headers=h)
    assert r.json()["code"] == "reauth_required"
    r = client.post("/api/m/me/google", json={"id_token": "ok:g-new|n@gmail.com",
                                              "reauth_id_token": "ok:g-new|"}, headers=h)
    assert r.json()["code"] == "reauth_failed"
    r = client.post("/api/m/me/google", json={"id_token": "ok:g-new|n@gmail.com",
                                              "reauth_id_token": "ok:g-c|"}, headers=h)
    assert r.status_code == 200 and r.json()["user"]["google"] == "n@gmail.com"
    # 没密码不能解绑（先说这个，不先要凭据）
    r = client.post("/api/m/me/google/unlink", json={"id_token": "ok:g-new|"}, headers=h)
    assert r.status_code == 400 and "设密码" in r.json()["detail"]


def test_google_only_account_binds_email_with_google(env, fake_google, outbox):
    client, _, _ = env
    r = client.post("/api/m/auth/google", json={"id_token": "ok:g-c|",
                                                "invite": store.add_invite(), "username": "carol"})
    h = {"Authorization": f"Bearer {r.json()['token']}"}
    r = client.post("/api/m/me/email", json={"email": "c@example.com"}, headers=h)
    assert r.json()["code"] == "reauth_required"
    r = client.post("/api/m/me/email", json={"email": "c@example.com", "id_token": "ok:g-c|"},
                    headers=h)
    assert r.status_code == 200 and r.json()["sent"] == "c@example.com"


def test_reset_tells_the_bound_email(env, outbox):
    client, _, _ = env
    h = _register(client)
    _bind(client, h, outbox, "alice@example.com")
    client.post("/api/m/auth/forgot", json={"login": "alice"})
    code = _code(outbox[-1][2])
    outbox.clear()
    r = client.post("/api/m/auth/reset", json={"username": "alice", "code": code, "password": PW2})
    assert r.status_code == 200
    (to, subject, _), = outbox
    assert to == "alice@example.com" and "重置" in subject


def test_notice_failure_does_not_break_the_change(env, outbox, monkeypatch):
    from app import mobile_mail
    client, _, _ = env
    h = _register(client)
    _bind(client, h, outbox, "alice@example.com")

    def boom(*a):
        raise mobile_mail.MailError("邮件发送失败：HTTP 500")
    monkeypatch.setattr(mobile_mail, "send", boom)
    r = client.post("/api/m/me/email/remove", json={"password": PW}, headers=h)
    assert r.status_code == 200 and r.json()["user"]["email"] is None


def test_password_guessing_through_reauth_is_throttled(env, outbox):
    """拿着 token 试密码：改密码、删号、换绑共用一份很紧的额度。"""
    client, _, _ = env
    h = _register(client)
    limit = mobile_limit.REAUTH[1]
    codes = [client.post("/api/m/me/delete", json={"password": f"guess {i:04d}"}, headers=h).status_code
             for i in range(limit)]
    assert codes == [400] * limit
    assert client.post("/api/m/me/password", json={"old": "g" * 9, "new": PW2},
                       headers=h).status_code == 429
    assert client.post("/api/m/me/email/remove", json={"password": PW}, headers=h).status_code == 429
    # 不带凭据的请求不占这份额度
    assert client.get("/api/m/me", headers=h).status_code == 200
