# -*- coding: utf-8 -*-
"""管理员：在 app 里发 / 作废邀请码、给人生成重置码、让人退出登录；token 闲置过期。临时库，不联网。"""
import sqlite3
import time

import pytest

from app.mobile import store
from tests.mobile.test_mobile_service import env  # noqa: F401 —— fixture

PW = "correct horse battery"
PW2 = "another long passphrase"


@pytest.fixture
def db(tmp_path):
    return tmp_path / "a.db"


# --------------------------------------------------------------------------
# mobile_store：重置码
# --------------------------------------------------------------------------

def test_reset_code_sets_password_and_signs_out_everywhere(db):
    uid, old_token = store.register(store.add_invite(path=db), "alice", PW, path=db)
    code = store.new_reset_code(uid, path=db)
    assert len(code) == 8 and set(code) <= set(store.RESET_ALPHABET)
    assert code.encode() not in db.read_bytes()                       # 只存摘要
    user, token = store.reset_password("ALICE", f" {code[:4].lower()}-{code[4:]} ", PW2, path=db)
    assert user == {"id": uid, "name": "alice", "is_owner": False, "google_removed": False}
    assert store.user_for_token(old_token, path=db) is None           # 旧设备全部退出
    assert store.user_for_token(token, path=db)["id"] == uid
    store.login("alice", PW2, path=db)
    with pytest.raises(store.AccountError):
        store.login("alice", PW, path=db)
    with pytest.raises(store.AccountError, match="重置码"):            # 一次性
        store.reset_password("alice", code, PW, path=db)


def test_reset_code_expires_and_new_one_replaces_old(db):
    uid, _ = store.register(store.add_invite(path=db), "alice", PW, path=db)
    t0 = time.time()
    code = store.new_reset_code(uid, now=t0, path=db)
    with pytest.raises(store.AccountError, match="过期"):
        store.reset_password("alice", code, PW2, now=t0 + store.RESET_MINUTES * 60 + 1, path=db)
    first = store.new_reset_code(uid, path=db)
    second = store.new_reset_code(uid, path=db)
    with pytest.raises(store.AccountError):
        store.reset_password("alice", first, PW2, path=db)
    store.reset_password("alice", second, PW2, path=db)


def test_reset_code_dies_after_too_many_wrong_tries(db):
    uid, _ = store.register(store.add_invite(path=db), "alice", PW, path=db)
    code = store.new_reset_code(uid, path=db)
    for _ in range(store.RESET_MAX_FAILURES):
        with pytest.raises(store.AccountError):
            store.reset_password("alice", "WRONGCDE", PW2, path=db)
    with pytest.raises(store.AccountError):                           # 对的码也不行了
        store.reset_password("alice", code, PW2, path=db)
    store.login("alice", PW, path=db)                                 # 原密码没动


def test_reset_checks_password_and_user(db):
    uid, _ = store.register(store.add_invite(path=db), "alice", PW, path=db)
    code = store.new_reset_code(uid, path=db)
    with pytest.raises(store.AccountError, match="密码要"):
        store.reset_password("alice", code, "short", path=db)
    with pytest.raises(store.AccountError, match="重置码"):            # 别人的用户名用不了这个码
        store.reset_password("bob", code, PW2, path=db)
    store.reset_password("alice", code, PW2, path=db)                 # 前面的错没烧掉码
    with pytest.raises(ValueError):
        store.new_reset_code(999, path=db)


def test_reset_clears_login_lock(db):
    uid, _ = store.register(store.add_invite(path=db), "alice", PW, path=db)
    for _ in range(store.MAX_FAILURES):
        with pytest.raises(store.AccountError):
            store.login("alice", "nope", path=db)
    store.reset_password("alice", store.new_reset_code(uid, path=db), PW2, path=db)
    store.login("alice", PW2, path=db)


# --------------------------------------------------------------------------
# mobile_store：token 闲置过期、邀请码管理、让人退出
# --------------------------------------------------------------------------

def test_token_expires_after_idle_days(db, monkeypatch):
    monkeypatch.setenv("MOBILE_TOKEN_IDLE_DAYS", "90")
    _, token = store.add_user("alice", path=db)
    now = time.time()
    assert store.user_for_token(token, now=now + 89 * 86400, path=db)       # 用一次就续上
    assert store.user_for_token(token, now=now + 170 * 86400, path=db)      # 离上次用 81 天
    assert store.user_for_token(token, now=now + 261 * 86400, path=db) is None
    assert store.list_users(path=db)[0]["tokens"] == 0                      # 过期的删掉了


def test_token_idle_zero_means_never(db, monkeypatch):
    monkeypatch.setenv("MOBILE_TOKEN_IDLE_DAYS", "0")
    _, token = store.add_user("alice", path=db)
    assert store.user_for_token(token, now=time.time() + 3650 * 86400, path=db)
    monkeypatch.setenv("MOBILE_TOKEN_IDLE_DAYS", "junk")
    assert store.token_idle_days() == 90


def test_last_used_is_written_at_most_hourly(db):
    _, token = store.add_user("alice", path=db)
    now = time.time()
    store.user_for_token(token, now=now + 60, path=db)
    seen = store.list_users(path=db)[0]["last_seen"]
    assert abs(seen - now) < 5                                              # 一分钟后不写
    store.user_for_token(token, now=now + 7200, path=db)
    assert store.list_users(path=db)[0]["last_seen"] == pytest.approx(now + 7200)


def test_old_db_gets_last_used_column(tmp_path):
    db = tmp_path / "old.db"
    con = sqlite3.connect(db)
    con.executescript(
        "CREATE TABLE users (id INTEGER PRIMARY KEY, name TEXT NOT NULL UNIQUE, "
        "is_owner INTEGER NOT NULL DEFAULT 0, created REAL NOT NULL);"
        "CREATE TABLE tokens (token_hash TEXT PRIMARY KEY, user_id INTEGER NOT NULL, created REAL NOT NULL);")
    con.execute("INSERT INTO users VALUES (1, 'alice', 1, ?)", (time.time(),))
    con.execute("INSERT INTO tokens VALUES (?, 1, ?)", (store._hash("tok"), time.time()))
    con.commit()
    con.close()
    assert store.user_for_token("tok", path=db)["name"] == "alice"          # 老 token 照常能用
    assert store.list_users(path=db)[0]["last_seen"] is not None


def test_old_long_lived_token_gets_a_fresh_idle_window(tmp_path, monkeypatch):
    """老库没记最近一次使用：200 天前发的 token 部署后不能立刻被判过期。"""
    monkeypatch.setenv("MOBILE_TOKEN_IDLE_DAYS", "90")
    db = tmp_path / "old.db"
    con = sqlite3.connect(db)
    con.executescript(
        "CREATE TABLE users (id INTEGER PRIMARY KEY, name TEXT NOT NULL UNIQUE, "
        "is_owner INTEGER NOT NULL DEFAULT 0, created REAL NOT NULL);"
        "CREATE TABLE tokens (token_hash TEXT PRIMARY KEY, user_id INTEGER NOT NULL, created REAL NOT NULL);")
    long_ago = time.time() - 200 * 86400
    con.execute("INSERT INTO users VALUES (1, 'alice', 1, ?)", (long_ago,))
    con.execute("INSERT INTO tokens VALUES (?, 1, ?)", (store._hash("tok"), long_ago))
    con.commit()
    con.close()
    assert store.user_for_token("tok", path=db)["name"] == "alice"
    assert store.user_for_token("tok", now=time.time() + 89 * 86400, path=db)


def test_user_list_ignores_expired_tokens(db, monkeypatch):
    monkeypatch.setenv("MOBILE_TOKEN_IDLE_DAYS", "90")
    store.add_user("alice", path=db)                                # 这个 token 之后没人用
    later = time.time() + 100 * 86400
    (alice,) = store.list_users(now=later, path=db)
    assert alice["tokens"] == 0 and alice["last_seen"] is None


def test_invites_list_and_revoke(db):
    a = store.add_invite("给妈妈", path=db)
    b = store.add_invite("", path=db)
    store.register(a, "mom", PW, path=db)
    inv = {i["note"]: i for i in store.list_invites(path=db)}
    assert inv["给妈妈"]["used_by"] == "mom"
    assert inv[""]["expires"] == pytest.approx(inv[""]["created"] + store.INVITE_DAYS * 86400)
    assert store.revoke_invite(inv["给妈妈"]["id"], path=db) is False        # 用过的不能删
    assert store.revoke_invite("short", path=db) is False
    assert store.revoke_invite(store.code_invite_id(b), path=db) is True
    with pytest.raises(store.AccountError, match="邀请码"):
        store.register(b, "bob", PW, path=db)


def test_permanent_invite_never_expires_but_is_still_single_use(db):
    p = store.add_invite("家人", permanent=True, path=db)
    t = store.add_invite("临时", path=db)
    inv = {i["note"]: i for i in store.list_invites(path=db)}
    assert inv["家人"]["permanent"] is True and inv["家人"]["expires"] == store.PERMANENT_EXPIRES
    assert inv["临时"]["permanent"] is False
    later = time.time() + (store.INVITE_DAYS + 400) * 86400
    with pytest.raises(store.AccountError, match="邀请码"):
        store.register(t, "temp", PW, now=later, path=db)              # 30 天的过期了
    store.register(p, "mom", PW, now=later, path=db)                   # 永久的一年多后还能用
    with pytest.raises(store.AccountError, match="邀请码"):
        store.register(p, "dad", PW, now=later, path=db)               # 但只能用一次


def test_invite_can_be_switched_between_permanent_and_expiring(db):
    code = store.add_invite("x", path=db)
    iid = store.code_invite_id(code)
    later = time.time() + (store.INVITE_DAYS + 1) * 86400
    assert store.set_invite_permanent(iid, True, path=db) is True
    assert store.list_invites(path=db)[0]["permanent"] is True
    assert store.set_invite_permanent(iid, False, path=db) is True     # 改回：仍从生成那天算
    with pytest.raises(store.AccountError, match="邀请码"):
        store.register(code, "mom", PW, now=later, path=db)
    assert store.set_invite_permanent("short", True, path=db) is False
    store.set_invite_permanent(iid, True, path=db)
    store.register(code, "mom", PW, now=later, path=db)
    assert store.set_invite_permanent(iid, False, path=db) is False    # 用过的不能改


def test_google_register_honours_permanent_invites(db):
    p = store.add_invite(permanent=True, path=db)
    later = time.time() + (store.INVITE_DAYS + 5) * 86400
    uid, _ = store.google_register(p, "mom", "sub-1", None, now=later, path=db)
    assert uid


def test_sign_out_user_drops_tokens_and_devices(db):
    uid, t1 = store.add_user("alice", path=db)
    t2 = store.new_token("alice", path=db)
    store.add_device(uid, "ExponentPushToken[abc]", "android", path=db)
    assert store.sign_out_user(uid, path=db) == 2
    assert store.user_for_token(t1, path=db) is None and store.user_for_token(t2, path=db) is None
    assert store.get_devices(uid, path=db) == []


# --------------------------------------------------------------------------
# 接口
# --------------------------------------------------------------------------

def test_admin_endpoints_are_owner_only(env):  # noqa: F811
    client, login, _ = env
    h = login("alice")
    for method, url in (("get", "/api/m/admin/invites"), ("post", "/api/m/admin/invites"),
                        ("delete", "/api/m/admin/invites/abcdefabcdef"),
                        ("patch", "/api/m/admin/invites/abcdefabcdef"), ("get", "/api/m/admin/users"),
                        ("post", "/api/m/admin/users/1/reset-code"),
                        ("post", "/api/m/admin/users/1/sign-out")):
        kw = ({"json": {}} if method == "post"
              else {"json": {"permanent": True}} if method == "patch" else {})
        r = getattr(client, method)(url, headers=h, **kw)
        assert r.status_code == 403 and r.json()["detail"] == "只有管理员能用", url
    assert client.get("/api/m/admin/users").status_code == 401


def test_owner_invites_someone_who_then_registers(env):  # noqa: F811
    client, login, _ = env
    h = login("owner", owner=True)
    r = client.post("/api/m/admin/invites", headers=h, json={"note": " 给妈妈 "})
    assert r.status_code == 200
    inv = r.json()
    assert inv["note"] == "给妈妈" and inv["used_by"] is None and len(inv["id"]) == 12
    listed = client.get("/api/m/admin/invites", headers=h).json()
    assert listed["days"] == store.INVITE_DAYS
    assert [i["id"] for i in listed["invites"]] == [inv["id"]]
    assert "code" not in listed["invites"][0]                          # 明文只在生成时给一次
    r = client.post("/api/m/auth/register", json={"invite": inv["code"], "username": "mom", "password": PW})
    assert r.status_code == 200
    assert client.get("/api/m/admin/invites", headers=h).json()["invites"][0]["used_by"] == "mom"
    assert client.delete(f"/api/m/admin/invites/{inv['id']}", headers=h).status_code == 404
    r = client.post("/api/m/admin/invites", headers=h, json={"note": "x" * 61})
    assert r.status_code == 400


def test_owner_makes_permanent_invites_and_switches_them(env):  # noqa: F811
    client, login, _ = env
    h = login("owner", owner=True)
    inv = client.post("/api/m/admin/invites", headers=h, json={"note": "家人", "permanent": True}).json()
    assert inv["permanent"] is True and inv["expires"] == store.PERMANENT_EXPIRES
    tmp = client.post("/api/m/admin/invites", headers=h, json={"note": "临时"}).json()
    assert tmp["permanent"] is False
    r = client.patch(f"/api/m/admin/invites/{tmp['id']}", headers=h, json={"permanent": True})
    assert r.status_code == 200 and r.json()["permanent"] is True and r.json()["note"] == "临时"
    r = client.patch(f"/api/m/admin/invites/{tmp['id']}", headers=h, json={"permanent": False})
    assert r.json()["permanent"] is False
    assert client.patch("/api/m/admin/invites/abcdefabcdef", headers=h,
                        json={"permanent": True}).status_code == 404
    assert client.patch(f"/api/m/admin/invites/{tmp['id']}", headers=h, json={}).status_code == 422
    client.post("/api/m/auth/register", json={"invite": inv["code"], "username": "mom", "password": PW})
    assert client.patch(f"/api/m/admin/invites/{inv['id']}", headers=h,
                        json={"permanent": False}).status_code == 404       # 用过的不能改


def test_owner_revokes_unused_invite(env):  # noqa: F811
    client, login, _ = env
    h = login("owner", owner=True)
    inv = client.post("/api/m/admin/invites", headers=h, json={}).json()
    assert client.delete(f"/api/m/admin/invites/{inv['id']}", headers=h).json() == {"ok": True}
    r = client.post("/api/m/auth/register", json={"invite": inv["code"], "username": "mom", "password": PW})
    assert r.status_code == 400


def test_owner_resets_a_forgotten_password(env):  # noqa: F811
    client, login, _ = env
    h = login("owner", owner=True)
    r = client.post("/api/m/auth/register",
                    json={"invite": store.add_invite(), "username": "mom", "password": PW})
    mom_old = {"Authorization": f"Bearer {r.json()['token']}"}
    users = client.get("/api/m/admin/users", headers=h).json()
    assert users["token_idle_days"] == 90
    mom = next(u for u in users["users"] if u["name"] == "mom")
    assert mom["sessions"] == 1 and mom["has_password"] and not mom["me"] and mom["last_seen"]
    assert next(u for u in users["users"] if u["name"] == "owner")["me"]

    r = client.post(f"/api/m/admin/users/{mom['id']}/reset-code", headers=h)
    assert r.json()["name"] == "mom" and r.json()["minutes"] == store.RESET_MINUTES
    code = r.json()["code"]
    r = client.post("/api/m/auth/reset", json={"username": "mom", "code": "WRONGCDE", "password": PW2})
    assert r.status_code == 400 and "重置码" in r.json()["detail"]
    r = client.post("/api/m/auth/reset", json={"username": "mom", "code": code, "password": PW2})
    assert r.status_code == 200
    assert r.json()["user"] == {"name": "mom", "is_owner": False, "has_password": True,
                                 "email": None, "google": None}
    assert client.get("/api/m/me", headers=mom_old).status_code == 401           # 旧设备退出了
    new = {"Authorization": f"Bearer {r.json()['token']}"}
    assert client.get("/api/m/me", headers=new).status_code == 200
    assert PW2 not in r.text
    assert client.post("/api/m/admin/users/999/reset-code", headers=h).status_code == 404


def test_owner_signs_someone_out(env):  # noqa: F811
    client, login, _ = env
    h = login("owner", owner=True)
    hb = login("bob")
    bob = next(u for u in client.get("/api/m/admin/users", headers=h).json()["users"] if u["name"] == "bob")
    assert client.post(f"/api/m/admin/users/{bob['id']}/sign-out", headers=h).json() == {
        "ok": True, "revoked": 1}
    assert client.get("/api/m/me", headers=hb).status_code == 401
    me = next(u for u in client.get("/api/m/admin/users", headers=h).json()["users"] if u["me"])
    r = client.post(f"/api/m/admin/users/{me['id']}/sign-out", headers=h)
    assert r.status_code == 400
    assert client.post("/api/m/admin/users/999/sign-out", headers=h).status_code == 404


def _old_db(path, last_used_null=False):
    con = sqlite3.connect(path)
    cols = ", last_used REAL" if last_used_null else ""
    con.executescript(
        "CREATE TABLE users (id INTEGER PRIMARY KEY, name TEXT NOT NULL UNIQUE, "
        "is_owner INTEGER NOT NULL DEFAULT 0, created REAL NOT NULL);"
        f"CREATE TABLE tokens (token_hash TEXT PRIMARY KEY, user_id INTEGER NOT NULL, created REAL NOT NULL{cols});")
    con.execute("INSERT INTO users VALUES (1, 'alice', 1, ?)", (time.time(),))
    con.execute("INSERT INTO tokens (token_hash, user_id, created) VALUES (?, 1, ?)",
                (store._hash("tok"), time.time()))
    con.commit()
    con.close()


def test_migration_is_committed_before_the_connection_is_used(tmp_path):
    """迁移不能挂着写事务：线上第一次备份正好赶上迁移，backup() 被自己连接的写锁卡死。"""
    db = tmp_path / "old.db"
    _old_db(db)
    with store.connect(db) as con:
        assert not con.in_transaction
        other = sqlite3.connect(db, timeout=0)
        assert other.execute("SELECT last_used FROM tokens").fetchone()[0] is not None
        other.execute("BEGIN IMMEDIATE")                             # 别的连接拿得到写锁
        other.rollback()
        other.close()


def test_backup_of_an_old_database_finishes(tmp_path):
    import threading
    db = tmp_path / "old.db"
    _old_db(db)
    done = {}
    t = threading.Thread(target=lambda: done.update(store.backup(tmp_path / "b.db", path=db)), daemon=True)
    t.start()
    t.join(15)
    assert done.get("users") == 1


def test_token_with_null_last_used_still_works(tmp_path, monkeypatch):
    """列加上了、值没补上（老版本迁移到一半被杀）：不能把所有人踢出去。"""
    monkeypatch.setenv("MOBILE_TOKEN_IDLE_DAYS", "90")
    db = tmp_path / "half.db"
    _old_db(db, last_used_null=True)
    assert store.user_for_token("tok", path=db)["name"] == "alice"
    assert store.user_for_token("tok", now=time.time() + 89 * 86400, path=db)
