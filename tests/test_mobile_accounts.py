# -*- coding: utf-8 -*-
"""账号：邀请码注册、密码登录、连错锁定、改密码、退出、删号。临时库，不联网。"""
import pytest

from app import mobile_store as store
from tests.test_mobile_service import env  # noqa: F401 —— fixture

PW = "correct horse battery"          # 测试用密码
PW2 = "another long passphrase"


@pytest.fixture
def db(tmp_path):
    return tmp_path / "a.db"


# --------------------------------------------------------------------------
# mobile_store
# --------------------------------------------------------------------------

def test_register_with_invite_then_login(db):
    code = store.add_invite("给朋友", path=db)
    uid, token = store.register(code, "  Alice ", PW, path=db)
    assert store.user_for_token(token, path=db) == {"id": uid, "name": "alice", "is_owner": False}
    assert store.has_password(uid, path=db)
    user, token2 = store.login("ALICE", PW, path=db)              # 用户名不分大小写
    assert user["id"] == uid and token2 != token
    assert store.user_for_token(token2, path=db)["name"] == "alice"
    (inv,) = store.list_invites(path=db)
    assert inv["used_by"] == "alice" and inv["note"] == "给朋友"
    raw = db.read_bytes()
    assert PW.encode() not in raw and code.encode() not in raw   # 库里没有明文


def test_invite_is_single_use_and_expires(db):
    code = store.add_invite(path=db)
    store.register(code, "alice", PW, path=db)
    for bad in (code, "not-a-code", ""):
        with pytest.raises(store.AccountError, match="邀请码"):
            store.register(bad, "bob", PW, path=db)
    old = store.add_invite(path=db)
    late = __import__("time").time() + (store.INVITE_DAYS + 1) * 86400
    with pytest.raises(store.AccountError, match="邀请码"):
        store.register(old, "bob", PW, now=late, path=db)
    assert store.list_users(path=db)[-1]["name"] == "alice"       # 没建出 bob


def test_failed_registration_does_not_burn_the_invite(db):
    code = store.add_invite(path=db)
    store.add_user("taken", path=db)
    for name, pw, why in (("taken", PW, "已经有人用了"), ("ab", PW, "用户名"), ("-bad", PW, "用户名"),
                          ("has space", PW, "用户名"), ("good.name", "short", "密码"),
                          ("good.name", "x" * 201, "密码")):
        with pytest.raises(store.AccountError, match=why):
            store.register(code, name, pw, path=db)
    store.register(code, "good.name", PW, path=db)               # 码还能用


def test_wrong_password_and_unknown_user_look_the_same(db):
    store.register(store.add_invite(path=db), "alice", PW, path=db)
    with pytest.raises(store.AccountError) as a:
        store.login("alice", "wrong password", path=db)
    with pytest.raises(store.AccountError) as b:
        store.login("nobody", "wrong password", path=db)
    assert str(a.value) == str(b.value) == "用户名或密码不对"
    # 命令行建的用户没设密码：密码登录不了
    store.add_user("cli", path=db)
    with pytest.raises(store.AccountError, match="用户名或密码不对"):
        store.login("cli", "", path=db)


def test_lockout_after_repeated_failures(db):
    store.register(store.add_invite(path=db), "alice", PW, path=db)
    t = 1_000_000.0
    for i in range(store.MAX_FAILURES):
        with pytest.raises(store.AccountError, match="用户名或密码不对"):
            store.login("alice", "nope", now=t + i, path=db)
    with pytest.raises(store.AccountError, match="分钟后再试") as e:
        store.login("alice", PW, now=t + 10, path=db)             # 锁着的时候密码对也不行
    assert e.value.locked
    user, _ = store.login("alice", PW, now=t + store.MAX_FAILURES + store.LOCK_SECONDS, path=db)
    assert user["name"] == "alice"                                # 过了就好
    # 成功一次清零：再错一次不会马上锁
    with pytest.raises(store.AccountError, match="用户名或密码不对"):
        store.login("alice", "nope", path=db)
    store.login("alice", PW, path=db)
    # 不存在的用户名也会被锁：不让人拿它来试「这个名字有没有」
    for i in range(store.MAX_FAILURES):
        with pytest.raises(store.AccountError):
            store.login("ghost", "nope", now=t + i, path=db)
    with pytest.raises(store.AccountError, match="分钟后再试"):
        store.login("ghost", "nope", now=t + 10, path=db)


def test_change_password_signs_out_other_devices(db):
    uid, phone = store.register(store.add_invite(path=db), "alice", PW, path=db)
    _, tablet = store.login("alice", PW, path=db)
    with pytest.raises(store.AccountError, match="原密码不对"):
        store.change_password(uid, "wrong", PW2, keep_token=phone, path=db)
    with pytest.raises(store.AccountError, match="密码要"):
        store.change_password(uid, PW, "short", keep_token=phone, path=db)
    store.change_password(uid, PW, PW2, keep_token=phone, path=db)
    assert store.user_for_token(phone, path=db) is not None      # 当前这台留着
    assert store.user_for_token(tablet, path=db) is None         # 别的设备要重新登录
    with pytest.raises(store.AccountError):
        store.login("alice", PW, path=db)
    store.login("alice", PW2, path=db)


def test_delete_account_removes_everything(db):
    uid, token = store.register(store.add_invite(path=db), "alice", PW, path=db)
    other, other_token = store.register(store.add_invite(path=db), "bob", PW, path=db)
    store.set_watchlist(uid, ["AAA"], path=db)
    store.set_zone(uid, "AAA", 1, 2, "2026-12-01", path=db)
    store.add_device(uid, "ExponentPushToken[a]", "ios", path=db)
    store.add_tickets([("t1", "ExponentPushToken[a]")], 1.0, path=db)
    store.set_prefs(uid, {"calendar": True}, path=db)
    store.set_quiet(uid, {"start": "22:00", "end": "07:30", "tz": "UTC"}, path=db)
    store.save_push_state(uid, cursor="close:x", snapshot={"AAA": {"state": "UPTREND", "where": None}},
                          seen={"e1"}, path=db)
    store.set_watchlist(other, ["BBB"], path=db)
    with pytest.raises(store.AccountError, match="密码不对"):
        store.delete_account(uid, "wrong", path=db)
    assert store.user_for_token(token, path=db) is not None
    store.delete_account(uid, PW, path=db)
    assert store.user_for_token(token, path=db) is None
    with store.connect(db) as con:
        for table in ("users", "tokens", "credentials", "watchlist", "zones", "devices",
                      "notify_prefs", "notify_quiet", "push_cursor", "push_snapshot", "push_seen"):
            col = "id" if table == "users" else "user_id"
            assert con.execute(f"SELECT COUNT(*) FROM {table} WHERE {col} = ?", (uid,)).fetchone()[0] == 0, table
        assert con.execute("SELECT COUNT(*) FROM push_tickets").fetchone()[0] == 0
    # 别人的不动；删掉的名字可以重新注册，但邀请码不会复活
    assert store.get_watchlist(other, path=db) == ["BBB"]
    assert store.user_for_token(other_token, path=db)["name"] == "bob"
    assert all(i["used_by"] for i in store.list_invites(path=db))
    store.register(store.add_invite(path=db), "alice", PW2, path=db)


def test_cli_created_user_can_get_a_password(db, monkeypatch, capsys):
    monkeypatch.setenv("MOBILE_DB", str(db))
    uid, _ = store.add_user("alice", owner=True)
    assert not store.has_password(uid)
    with pytest.raises(store.AccountError, match="密码不对"):
        store.delete_account(uid, "", path=db)                    # 没设密码的账号不能在 app 里删
    answers = iter([PW, PW])
    monkeypatch.setattr(store.getpass, "getpass", lambda _prompt: next(answers))
    assert store.main(["set-password", "alice"]) == 0
    user, _ = store.login("alice", PW)
    assert user["is_owner"] is True
    answers = iter([PW, "different"])
    assert store.main(["set-password", "alice"]) == 1               # 两次不一样
    assert store.main(["add-invite", "给", "Cheng"]) == 0
    code = capsys.readouterr().out.strip().splitlines()[-1]
    store.register(code, "cheng", PW)
    assert store.main(["list-invites"]) == 0
    assert "已用（cheng）" in capsys.readouterr().out


# --------------------------------------------------------------------------
# 接口
# --------------------------------------------------------------------------

def test_register_login_logout_flow(env):  # noqa: F811
    client, _, _ = env
    code = store.add_invite()
    r = client.post("/api/m/auth/register", json={"invite": code, "username": "Alice", "password": PW})
    assert r.status_code == 200
    assert r.json()["user"] == {"name": "alice", "is_owner": False, "has_password": True,
                                 "email": None, "google": None}
    h = {"Authorization": f"Bearer {r.json()['token']}"}
    assert client.get("/api/m/me", headers=h).json()["user"]["name"] == "alice"
    assert len(client.get("/api/m/me/watchlist", headers=h).json()["rows"]) == 3    # 新用户看默认名单

    r = client.post("/api/m/auth/login", json={"username": "alice", "password": PW})
    h2 = {"Authorization": f"Bearer {r.json()['token']}"}
    assert client.post("/api/m/auth/logout", headers=h2).json() == {"ok": True}
    assert client.get("/api/m/me", headers=h2).status_code == 401                   # 退出后这个 token 作废
    assert client.get("/api/m/me", headers=h).status_code == 200                    # 别的设备不受影响
    assert client.post("/api/m/auth/logout").status_code == 401


def test_auth_errors(env):  # noqa: F811
    client, _, _ = env
    code = store.add_invite()
    r = client.post("/api/m/auth/register", json={"invite": "wrong", "username": "alice", "password": PW})
    assert r.status_code == 400 and "邀请码" in r.json()["detail"]
    r = client.post("/api/m/auth/register", json={"invite": code, "username": "al", "password": PW})
    assert r.status_code == 400 and "用户名" in r.json()["detail"]
    assert client.post("/api/m/auth/register", json={"invite": code, "username": "alice"}).status_code == 422
    client.post("/api/m/auth/register", json={"invite": code, "username": "alice", "password": PW})
    for _ in range(store.MAX_FAILURES):
        r = client.post("/api/m/auth/login", json={"username": "alice", "password": "nope"})
        assert r.status_code == 400 and r.json()["detail"] == "用户名或密码不对"
    r = client.post("/api/m/auth/login", json={"username": "alice", "password": PW})
    assert r.status_code == 429 and "分钟后再试" in r.json()["detail"]
    assert PW not in r.text


def test_change_password_and_delete_account(env):  # noqa: F811
    client, _, _ = env
    r = client.post("/api/m/auth/register",
                    json={"invite": store.add_invite(), "username": "alice", "password": PW})
    h = {"Authorization": f"Bearer {r.json()['token']}"}
    other = client.post("/api/m/auth/login", json={"username": "alice", "password": PW}).json()["token"]
    assert client.post("/api/m/me/password", json={"old": "bad", "new": PW2}, headers=h).status_code == 400
    assert client.post("/api/m/me/password", json={"old": PW, "new": PW2}, headers=h).json() == {"ok": True}
    assert client.get("/api/m/me", headers={"Authorization": f"Bearer {other}"}).status_code == 401
    assert client.get("/api/m/me", headers=h).status_code == 200
    assert client.post("/api/m/me/password", json={"old": PW, "new": PW2}).status_code == 401

    client.put("/api/m/me/watchlist", json={"tickers": ["AAA"]}, headers=h)
    assert client.post("/api/m/me/delete", json={"password": "bad"}, headers=h).status_code == 400
    assert client.get("/api/m/me", headers=h).status_code == 200
    assert client.post("/api/m/me/delete", json={"password": PW2}, headers=h).json() == {"ok": True}
    assert client.get("/api/m/me", headers=h).status_code == 401
    assert client.post("/api/m/auth/login", json={"username": "alice", "password": PW2}).status_code == 400


def test_token_never_appears_in_responses(env):  # noqa: F811
    client, login, _ = env
    h = login("alice", owner=True)
    token = h["Authorization"].split()[1]
    for path in ("/api/m/me", "/api/m/me/watchlist", "/api/m/feed", "/api/m/ticker/AAA", "/api/m/me/notify"):
        assert token not in client.get(path, headers=h).text, path


def test_cli_user_names_match_login(db):
    """命令行建的用户、设的密码、发的 token 和登录用同一套用户名规则（大小写不分）。"""
    store.add_user("Alice", path=db)
    store.set_password("ALICE", PW, path=db)
    assert store.login("alice", PW, path=db)
    assert store.new_token("aLiCe", path=db)


# --------------------------------------------------------------------------
# 备份
# --------------------------------------------------------------------------

def test_backup_is_a_consistent_copy(db, tmp_path):
    uid, token = store.register(store.add_invite(path=db), "alice", PW, path=db)
    store.set_watchlist(uid, ["NVDA", "AAPL"], path=db)
    dest = tmp_path / "bk" / "mobile-20261204.db"
    info = store.backup(dest, path=db)
    assert info["users"] == 1 and info["bytes"] == dest.stat().st_size
    # 备份能直接当库用：同一个 token 认得、名单还在、密码能登录
    assert store.user_for_token(token, path=dest)["name"] == "alice"
    assert store.get_watchlist(uid, path=dest) == ["NVDA", "AAPL"]
    store.login("alice", PW, path=dest)
    assert not (dest.parent / (dest.name + ".tmp")).exists()


def test_backup_overwrites_and_later_changes_do_not_leak_in(db, tmp_path):
    store.add_user("alice", path=db)
    dest = tmp_path / "b.db"
    store.backup(dest, path=db)
    store.add_user("bob", path=db)
    assert [u["name"] for u in store.list_users(path=dest)] == ["alice"]
    store.backup(dest, path=db)                                   # 同名覆盖
    assert [u["name"] for u in store.list_users(path=dest)] == ["alice", "bob"]


def test_backup_cli(db, tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("MOBILE_DB", str(db))
    store.add_user("alice", path=db)
    assert store.main(["backup", str(tmp_path / "c.db")]) == 0
    assert "1 个用户" in capsys.readouterr().out


def test_backup_refuses_a_missing_database(tmp_path):
    missing = tmp_path / "nope" / "mobile.db"
    with pytest.raises(ValueError, match="不存在"):
        store.backup(tmp_path / "b.db", path=missing)
    assert not missing.exists() and not (tmp_path / "b.db").exists()     # 没建出空库，也没留备份
