# -*- coding: utf-8 -*-
"""登录加固：连错锁定按「用户名 + 来源」记、按用户名的总上限兜底、密码摘要参数升级。临时库，不联网。"""
import sqlite3
import time
from concurrent.futures import ThreadPoolExecutor

import pytest

from app.mobile import limit as mobile_limit
from app.mobile import store
from tests.mobile.test_mobile_service import env  # noqa: F401 —— fixture

PW = "correct horse battery"


@pytest.fixture
def db(tmp_path):
    path = tmp_path / "a.db"
    store.add_user("alice", path=path)
    store.set_password("alice", PW, path=path)
    return path


def _fail(db, ip, now, name="alice"):
    with pytest.raises(store.AccountError) as e:
        store.login(name, "nope", ip=ip, now=now, path=db)
    return e.value


def _counts(db, name="alice"):
    with store.connect(db) as con:
        return {r["ip"]: r["count"] for r in
                con.execute("SELECT ip, count FROM login_fails WHERE name = ?", (name,))}


# --------------------------------------------------------------------------
# 连错锁定
# --------------------------------------------------------------------------

def test_lock_only_hits_the_source_that_guessed(db):
    t = 1_000_000.0
    for i in range(store.MAX_FAILURES):
        assert not _fail(db, "203.0.113.9", t + i).locked
    with pytest.raises(store.AccountError) as e:                  # 试密码的那个来源：密码对也不行
        store.login("alice", PW, ip="203.0.113.9", now=t + 10, path=db)
    assert e.value.locked
    user, _ = store.login("alice", PW, ip="198.51.100.7", now=t + 11, path=db)   # 本人在别处照常登录
    assert user["name"] == "alice"
    with pytest.raises(store.AccountError) as e:                  # 本人登录成功不给那个来源解锁
        store.login("alice", PW, ip="203.0.113.9", now=t + 12, path=db)
    assert e.value.locked
    store.login("alice", PW, ip="203.0.113.9", now=t + 10 + store.LOCK_SECONDS, path=db)   # 到点解锁


def test_name_wide_cap_stops_guessing_from_many_sources(db):
    t = 2_000_000.0
    for i in range(store.NAME_MAX_FAILURES):                      # 每个来源只试一次：单来源的锁永远碰不到
        assert not _fail(db, f"10.0.{i // 250}.{i % 250}", t + i).locked
    err = _fail(db, "192.0.2.1", t + 60)                          # 没试过的来源也停了
    assert err.locked and "太多次" in str(err)
    with pytest.raises(store.AccountError) as e:                  # 这一窗里本人也要等（或者走邮件找回）
        store.login("alice", PW, ip="198.51.100.7", now=t + 61, path=db)
    assert e.value.locked
    store.login("alice", PW, ip="198.51.100.7", now=t + store.NAME_WINDOW + 1, path=db)   # 窗过了


def test_own_success_does_not_refill_the_name_wide_budget(db):
    t = 3_000_000.0
    for i in range(store.NAME_MAX_FAILURES - 1):
        _fail(db, f"10.1.0.{i}", t + i)
    store.login("alice", PW, ip="198.51.100.7", now=t + 100, path=db)
    _fail(db, "10.2.0.1", t + 101)                                # 第 50 次
    assert _fail(db, "10.2.0.2", t + 102).locked                  # 总数没因为本人登录成功清零


def test_parallel_guesses_are_all_counted(db, monkeypatch):
    """先记次数再验：同时来 20 个，也只有 MAX_FAILURES 个真的去验密码。"""
    checked = []

    def slow(con, uid, password):
        checked.append(password)
        time.sleep(0.2)
        return False
    monkeypatch.setattr(store, "_password_ok", slow)

    def guess(_):
        with pytest.raises(store.AccountError) as e:
            store.login("alice", "nope", ip="203.0.113.9", now=6_000_000.0, path=db)
        return e.value.locked
    with ThreadPoolExecutor(20) as ex:
        locked = list(ex.map(guess, range(20)))
    assert len(checked) == store.MAX_FAILURES
    assert locked.count(True) == 20 - store.MAX_FAILURES
    assert _counts(db) == {"203.0.113.9": store.MAX_FAILURES, store.ANY_IP: store.MAX_FAILURES}


def test_success_takes_back_only_its_own_count(db):
    t = 7_000_000.0
    store.login("alice", PW, ip="198.51.100.7", now=t, path=db)
    assert _counts(db) == {}                                      # 正常登录一条都不留
    _fail(db, "203.0.113.9", t + 1)
    _fail(db, "198.51.100.7", t + 2)
    store.login("alice", PW, ip="198.51.100.7", now=t + 3, path=db)
    assert _counts(db) == {"203.0.113.9": 1, store.ANY_IP: 2}


def test_password_check_does_not_hold_the_write_lock(db, monkeypatch):
    real = store._password_ok

    def check(con, uid, password):
        with store.connect(db) as other:                          # 拿不到写锁会等 5 秒然后抛 locked
            other.execute("PRAGMA busy_timeout = 0")
            other.execute("BEGIN IMMEDIATE")
        return real(con, uid, password)
    monkeypatch.setattr(store, "_password_ok", check)
    store.login("alice", PW, ip="198.51.100.7", path=db)


def test_reset_and_cli_password_clear_every_source(db):
    t = 4_000_000.0
    for i in range(store.MAX_FAILURES):
        _fail(db, "203.0.113.9", t + i)
    store.set_password("alice", PW, path=db)                      # CLI 设密码：全部清零
    store.login("alice", PW, ip="203.0.113.9", now=t + 10, path=db)
    with store.connect(db) as con:
        assert con.execute("SELECT COUNT(*) FROM login_fails WHERE name = 'alice'").fetchone()[0] == 0


def test_stale_failure_rows_are_pruned(db):
    t = 5_000_000.0
    for i in range(30):
        _fail(db, "203.0.113.9", t + i, name=f"ghost{i}")
    _fail(db, "203.0.113.9", t + 2 * store.LOCK_SECONDS, name="ghost-late")
    with store.connect(db) as con:
        names = {r[0] for r in con.execute("SELECT name FROM login_fails")}
    assert names == {"ghost-late"}


def test_old_lock_table_is_dropped_on_migrate(tmp_path):
    path = tmp_path / "old.db"
    con = sqlite3.connect(path)
    con.execute("CREATE TABLE login_failures (name TEXT PRIMARY KEY, count INTEGER NOT NULL, last REAL NOT NULL)")
    con.execute("INSERT INTO login_failures VALUES ('alice', 5, 1.0)")
    con.commit()
    con.close()
    with store.connect(path) as con:
        tables = {r[0] for r in con.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
    assert "login_failures" not in tables and "login_fails" in tables


def test_http_login_locks_per_forwarded_ip(env, monkeypatch):   # noqa: F811
    client, issue, _ = env
    issue("alice")
    store.set_password("alice", PW)
    monkeypatch.setenv("MOBILE_TRUST_PROXY", "1")
    bad = {"X-Forwarded-For": "203.0.113.9"}
    for _ in range(store.MAX_FAILURES):
        r = client.post("/api/m/auth/login", json={"username": "alice", "password": "nope"}, headers=bad)
        assert r.status_code == 400
    r = client.post("/api/m/auth/login", json={"username": "alice", "password": PW}, headers=bad)
    assert r.status_code == 429
    r = client.post("/api/m/auth/login", json={"username": "alice", "password": PW},
                    headers={"X-Forwarded-For": "198.51.100.7"})
    assert r.status_code == 200 and r.json()["user"]["name"] == "alice"


def test_http_login_without_trusted_proxy_shares_one_source(env, monkeypatch):   # noqa: F811
    """没开 MOBILE_TRUST_PROXY 时 X-Forwarded-For 不算数：伪造这个头换不来新的额度。"""
    client, issue, _ = env
    issue("alice")
    store.set_password("alice", PW)
    monkeypatch.delenv("MOBILE_TRUST_PROXY", raising=False)
    for i in range(store.MAX_FAILURES):
        client.post("/api/m/auth/login", json={"username": "alice", "password": "nope"},
                    headers={"X-Forwarded-For": f"203.0.113.{i}"})
    r = client.post("/api/m/auth/login", json={"username": "alice", "password": PW},
                    headers={"X-Forwarded-For": "198.51.100.7"})
    assert r.status_code == 429
    mobile_limit.limiter.reset()


# --------------------------------------------------------------------------
# 密码摘要参数
# --------------------------------------------------------------------------

def _kdf(db, name="alice"):
    with store.connect(db) as con:
        return con.execute("SELECT c.kdf, c.salt, c.hash FROM credentials c JOIN users u ON u.id = c.user_id "
                           "WHERE u.name = ?", (name,)).fetchone()


def test_real_parameters_fit_in_memory_and_differ_from_legacy(monkeypatch):
    monkeypatch.setattr(store, "KDF", "scrypt:15:8:3")
    salt = b"s" * 16
    new = store._scrypt("pw", salt)                               # 不带 maxmem 的话这里直接抛 ValueError
    assert len(new) == 32 and new != store._scrypt("pw", salt, store.KDF_LEGACY)
    with pytest.raises(ValueError):
        store._scrypt("pw", salt, "md5:1:1:1")


def test_new_password_records_current_parameters(db):
    assert _kdf(db)["kdf"] == store.KDF


def test_legacy_hash_still_logs_in_and_is_upgraded(db, monkeypatch):
    # 造一条升级之前的记录：老参数算的摘要，kdf 列是补列时的默认值
    salt = b"\x01" * 16
    with store.connect(db) as con:
        con.execute("UPDATE credentials SET salt = ?, hash = ?, kdf = ?",
                    (salt, store._scrypt(PW, salt, store.KDF_LEGACY), store.KDF_LEGACY))
    with pytest.raises(store.AccountError):
        store.login("alice", "wrong password", path=db)
    assert _kdf(db)["kdf"] == store.KDF_LEGACY                    # 密码不对：不动
    store.login("alice", PW, path=db)
    row = _kdf(db)
    assert row["kdf"] == store.KDF and row["salt"] != salt        # 登录成功：按现行参数重算，换了盐
    store.login("alice", PW, path=db)                             # 重算以后照样登得进
    monkeypatch.setattr(store, "KDF", "scrypt:9:8:1")             # 以后再调参数也是同一条路
    store.login("alice", PW, path=db)
    assert _kdf(db)["kdf"] == "scrypt:9:8:1"


def test_old_database_without_kdf_column_is_migrated(tmp_path):
    path = tmp_path / "old.db"
    salt = b"\x02" * 16
    con = sqlite3.connect(path)
    con.executescript("""
        CREATE TABLE users (id INTEGER PRIMARY KEY, name TEXT UNIQUE NOT NULL,
                            is_owner INTEGER NOT NULL DEFAULT 0, created REAL NOT NULL);
        CREATE TABLE credentials (user_id INTEGER PRIMARY KEY REFERENCES users(id) ON DELETE CASCADE,
                                  salt BLOB NOT NULL, hash BLOB NOT NULL, updated REAL NOT NULL);
    """)
    con.execute("INSERT INTO users (id, name, created) VALUES (1, 'alice', 1.0)")
    con.execute("INSERT INTO credentials VALUES (1, ?, ?, 1.0)",
                (salt, store._scrypt(PW, salt, store.KDF_LEGACY)))
    con.commit()
    con.close()
    assert _kdf(path)["kdf"] == store.KDF_LEGACY
    user, _ = store.login("alice", PW, path=path)
    assert user["name"] == "alice" and _kdf(path)["kdf"] == store.KDF


def test_reauth_with_legacy_hash_still_works(db):
    salt = b"\x03" * 16
    with store.connect(db) as con:
        uid = con.execute("SELECT id FROM users WHERE name = 'alice'").fetchone()[0]
        con.execute("UPDATE credentials SET salt = ?, hash = ?, kdf = ?",
                    (salt, store._scrypt(PW, salt, store.KDF_LEGACY), store.KDF_LEGACY))
    store.require_reauth(uid, PW, path=db)
    with pytest.raises(store.AccountError):
        store.require_reauth(uid, "wrong password", path=db)
