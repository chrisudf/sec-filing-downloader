# -*- coding: utf-8 -*-
"""手机接口的按用户数据：用户、登录 token、各自的 watchlist 和价值区。

SQLite 一个文件（默认 jobs/mobile/mobile.db，compose 里 jobs 是持久卷）。每张按人的表
都带 user_id —— 现在只有一个用户，以后加人不用改表。

没有注册接口。用户和 token 在服务器上用命令行建：

    python -m app.mobile_store add-user alice --owner   # 打印一次 token，之后查不回来
    python -m app.mobile_store new-token alice          # 再发一个（换手机 / 丢了）
    python -m app.mobile_store revoke-tokens alice      # 作废这个用户的全部 token，并删掉他的推送设备
    python -m app.mobile_store list-users

token 只存 SHA-256，库被拿走也登不进来。
"""
from __future__ import annotations

import hashlib
import os
import secrets
import sqlite3
import sys
import time
from contextlib import contextmanager
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
MAX_WATCHLIST = 100

SCHEMA = """
CREATE TABLE IF NOT EXISTS users (
    id       INTEGER PRIMARY KEY,
    name     TEXT NOT NULL UNIQUE,
    is_owner INTEGER NOT NULL DEFAULT 0,
    created  REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS tokens (
    token_hash TEXT PRIMARY KEY,
    user_id    INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    created    REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS watchlist (
    user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    ticker  TEXT NOT NULL,
    pos     INTEGER NOT NULL,
    PRIMARY KEY (user_id, ticker)
);
CREATE TABLE IF NOT EXISTS zones (
    user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    ticker  TEXT NOT NULL,
    lo      REAL NOT NULL,
    hi      REAL NOT NULL,
    updated TEXT NOT NULL,
    PRIMARY KEY (user_id, ticker)
);
-- 推送：一台设备一行。token 是主键 —— 同一台手机换了登录用户，这一行跟着换人
CREATE TABLE IF NOT EXISTS devices (
    token    TEXT PRIMARY KEY,
    user_id  INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    platform TEXT NOT NULL,
    updated  REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS notify_prefs (
    user_id  INTEGER PRIMARY KEY REFERENCES users(id) ON DELETE CASCADE,
    state    INTEGER NOT NULL,
    filing   INTEGER NOT NULL,
    insider  INTEGER NOT NULL,
    calendar INTEGER NOT NULL
);
-- 静音时段：这段时间里不推，攒到结束再推。没有行 = 没设。时间是用户所在时区的 HH:MM
CREATE TABLE IF NOT EXISTS notify_quiet (
    user_id   INTEGER PRIMARY KEY REFERENCES users(id) ON DELETE CASCADE,
    start     TEXT NOT NULL,
    end       TEXT NOT NULL,
    tz        TEXT NOT NULL
);
-- 推送轮询的记账：处理到哪一份扫描、上一次尾盘每只票的状态和位置、哪些事已经报过
CREATE TABLE IF NOT EXISTS push_cursor (
    user_id INTEGER PRIMARY KEY REFERENCES users(id) ON DELETE CASCADE,
    scan    TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS push_snapshot (
    user_id    INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    ticker     TEXT NOT NULL,
    state      TEXT,
    zone_where TEXT,
    PRIMARY KEY (user_id, ticker)
);
-- 发出去、还没查回执的通知。Expo 收下只代表它收到了，送没送到手机要过一阵查回执
CREATE TABLE IF NOT EXISTS push_tickets (
    id    TEXT PRIMARY KEY,
    token TEXT NOT NULL,
    sent  REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS push_seen (
    user_id  INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    event_id TEXT NOT NULL,
    created  REAL NOT NULL,
    PRIMARY KEY (user_id, event_id)
);
"""

PREF_KEYS = ("state", "filing", "insider", "calendar")
# 日历（财报 / 除息）默认不推：它是已知的日程，不是新发生的事
PREF_DEFAULTS = {"state": True, "filing": True, "insider": True, "calendar": False}
MAX_DEVICES = 10
SEEN_KEEP_DAYS = 90


def db_path() -> Path:
    return Path(os.environ.get("MOBILE_DB") or ROOT / "jobs" / "mobile" / "mobile.db")


@contextmanager
def connect(path: Path | None = None):
    """一次调用一个连接：成功提交、异常回滚、用完就关。请求量很小，不做连接池。"""
    p = path or db_path()
    p.parent.mkdir(parents=True, exist_ok=True)
    con = sqlite3.connect(str(p), timeout=5)
    con.row_factory = sqlite3.Row
    try:
        con.execute("PRAGMA foreign_keys = ON")
        con.executescript(SCHEMA)
        yield con
        con.commit()
    except BaseException:
        con.rollback()
        raise
    finally:
        con.close()


def _hash(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


# --------------------------------------------------------------------------
# 用户与 token
# --------------------------------------------------------------------------

def add_user(name: str, *, owner: bool = False, path: Path | None = None) -> tuple[int, str]:
    """建用户并发第一个 token，返回 (user_id, 明文 token)。重名抛 ValueError。"""
    name = name.strip()
    if not name:
        raise ValueError("用户名不能为空")
    with connect(path) as con:
        try:
            uid = con.execute("INSERT INTO users (name, is_owner, created) VALUES (?, ?, ?)",
                              (name, int(owner), time.time())).lastrowid
        except sqlite3.IntegrityError:
            raise ValueError(f"用户 {name} 已存在") from None
        return uid, _issue(con, uid)


def new_token(name: str, *, path: Path | None = None) -> str:
    with connect(path) as con:
        row = con.execute("SELECT id FROM users WHERE name = ?", (name.strip(),)).fetchone()
        if row is None:
            raise ValueError(f"没有用户 {name}")
        return _issue(con, row["id"])


def revoke_tokens(name: str, *, path: Path | None = None) -> int:
    """作废这个用户的全部登录 token，并删掉他登记的推送设备 —— 手机丢了的时候用，
    登不进来的同时也不该再收到通知。"""
    with connect(path) as con:
        con.execute("DELETE FROM devices WHERE user_id = (SELECT id FROM users WHERE name = ?)",
                    (name.strip(),))
        return con.execute(
            "DELETE FROM tokens WHERE user_id = (SELECT id FROM users WHERE name = ?)",
            (name.strip(),)).rowcount


def _issue(con, uid: int) -> str:
    token = secrets.token_urlsafe(32)
    con.execute("INSERT INTO tokens (token_hash, user_id, created) VALUES (?, ?, ?)",
                (_hash(token), uid, time.time()))
    return token


def user_for_token(token: str, *, path: Path | None = None) -> dict | None:
    if not token:
        return None
    with connect(path) as con:
        row = con.execute(
            "SELECT u.id, u.name, u.is_owner FROM tokens t JOIN users u ON u.id = t.user_id "
            "WHERE t.token_hash = ?", (_hash(token),)).fetchone()
    return {"id": row["id"], "name": row["name"], "is_owner": bool(row["is_owner"])} if row else None


def list_users(*, path: Path | None = None) -> list[dict]:
    with connect(path) as con:
        return [dict(r) for r in con.execute(
            "SELECT u.id, u.name, u.is_owner, "
            "(SELECT COUNT(*) FROM tokens t WHERE t.user_id = u.id) AS tokens "
            "FROM users u ORDER BY u.id")]


# --------------------------------------------------------------------------
# watchlist：没有行 = 跟随默认名单；第一次改动时把整份名单写进来
# --------------------------------------------------------------------------

def get_watchlist(uid: int, *, path: Path | None = None) -> list[str] | None:
    """用户自己的名单（按顺序）；None = 没改过，跟随默认。"""
    with connect(path) as con:
        rows = con.execute("SELECT ticker FROM watchlist WHERE user_id = ? ORDER BY pos",
                           (uid,)).fetchall()
    return [r["ticker"] for r in rows] or None


def set_watchlist(uid: int, tickers: list[str], *, path: Path | None = None) -> list[str]:
    """整份替换（去重保序）。空名单不合法：要回到默认用 clear_watchlist。"""
    seen: list[str] = []
    for t in tickers:
        if t not in seen:
            seen.append(t)
    if not seen:
        raise ValueError("名单不能为空")
    if len(seen) > MAX_WATCHLIST:
        raise ValueError(f"最多 {MAX_WATCHLIST} 只")
    with connect(path) as con:
        con.execute("DELETE FROM watchlist WHERE user_id = ?", (uid,))
        con.executemany("INSERT INTO watchlist (user_id, ticker, pos) VALUES (?, ?, ?)",
                        [(uid, t, i) for i, t in enumerate(seen)])
    return seen


def clear_watchlist(uid: int, *, path: Path | None = None) -> None:
    with connect(path) as con:
        con.execute("DELETE FROM watchlist WHERE user_id = ?", (uid,))


# --------------------------------------------------------------------------
# 价值区
# --------------------------------------------------------------------------

def get_zones(uid: int, *, path: Path | None = None) -> dict[str, dict]:
    with connect(path) as con:
        rows = con.execute("SELECT ticker, lo, hi, updated FROM zones WHERE user_id = ?",
                           (uid,)).fetchall()
    return {r["ticker"]: {"lo": r["lo"], "hi": r["hi"], "asof": r["updated"]} for r in rows}


def set_zone(uid: int, ticker: str, lo: float, hi: float, today: str, *,
             path: Path | None = None) -> None:
    with connect(path) as con:
        con.execute(
            "INSERT INTO zones (user_id, ticker, lo, hi, updated) VALUES (?, ?, ?, ?, ?) "
            "ON CONFLICT (user_id, ticker) DO UPDATE SET lo = excluded.lo, hi = excluded.hi, "
            "updated = excluded.updated", (uid, ticker, lo, hi, today))


def delete_zone(uid: int, ticker: str, *, path: Path | None = None) -> None:
    with connect(path) as con:
        con.execute("DELETE FROM zones WHERE user_id = ? AND ticker = ?", (uid, ticker))


# --------------------------------------------------------------------------
# 推送：设备和通知偏好
# --------------------------------------------------------------------------

def add_device(uid: int, token: str, platform: str, *, path: Path | None = None) -> int:
    """登记一台设备（已存在就更新，换了用户就换人），返回这个用户现在有几台。"""
    with connect(path) as con:
        con.execute(
            "INSERT INTO devices (token, user_id, platform, updated) VALUES (?, ?, ?, ?) "
            "ON CONFLICT (token) DO UPDATE SET user_id = excluded.user_id, "
            "platform = excluded.platform, updated = excluded.updated",
            (token, uid, platform, time.time()))
        # 超了就丢最久没更新的（换过很多台手机、旧 token 又没被推送服务判失效）
        con.execute(
            "DELETE FROM devices WHERE user_id = ? AND token NOT IN "
            "(SELECT token FROM devices WHERE user_id = ? ORDER BY updated DESC LIMIT ?)",
            (uid, uid, MAX_DEVICES))
        return con.execute("SELECT COUNT(*) FROM devices WHERE user_id = ?", (uid,)).fetchone()[0]


def remove_device(token: str, *, uid: int | None = None, path: Path | None = None) -> int:
    """删一台设备。uid 给了就只删这个用户名下的（接口用）；不给是推送服务判它失效时用。"""
    with connect(path) as con:
        if uid is None:
            return con.execute("DELETE FROM devices WHERE token = ?", (token,)).rowcount
        return con.execute("DELETE FROM devices WHERE token = ? AND user_id = ?",
                           (token, uid)).rowcount


def get_devices(uid: int, *, path: Path | None = None) -> list[dict]:
    with connect(path) as con:
        return [dict(r) for r in con.execute(
            "SELECT token, platform FROM devices WHERE user_id = ? ORDER BY updated", (uid,))]


def users_with_devices(*, path: Path | None = None) -> list[dict]:
    with connect(path) as con:
        rows = con.execute(
            "SELECT u.id, u.name, u.is_owner FROM users u "
            "WHERE EXISTS (SELECT 1 FROM devices d WHERE d.user_id = u.id) ORDER BY u.id").fetchall()
    return [{"id": r["id"], "name": r["name"], "is_owner": bool(r["is_owner"])} for r in rows]


def get_prefs(uid: int, *, path: Path | None = None) -> dict[str, bool]:
    with connect(path) as con:
        row = con.execute("SELECT state, filing, insider, calendar FROM notify_prefs "
                          "WHERE user_id = ?", (uid,)).fetchone()
    return {k: bool(row[k]) for k in PREF_KEYS} if row else dict(PREF_DEFAULTS)


def set_prefs(uid: int, changes: dict[str, bool], *, path: Path | None = None) -> dict[str, bool]:
    """只改给了的那几项，其余保持。"""
    prefs = {**get_prefs(uid, path=path),
             **{k: bool(v) for k, v in changes.items() if k in PREF_KEYS and v is not None}}
    with connect(path) as con:
        con.execute(
            "INSERT INTO notify_prefs (user_id, state, filing, insider, calendar) "
            "VALUES (?, ?, ?, ?, ?) ON CONFLICT (user_id) DO UPDATE SET state = excluded.state, "
            "filing = excluded.filing, insider = excluded.insider, calendar = excluded.calendar",
            (uid, *(int(prefs[k]) for k in PREF_KEYS)))
    return prefs


def get_quiet(uid: int, *, path: Path | None = None) -> dict | None:
    """{"start": "22:00", "end": "07:30", "tz": "Australia/Brisbane"}；没设是 None。"""
    with connect(path) as con:
        row = con.execute("SELECT start, end, tz FROM notify_quiet WHERE user_id = ?",
                          (uid,)).fetchone()
    return dict(row) if row else None


def set_quiet(uid: int, quiet: dict | None, *, path: Path | None = None) -> None:
    """quiet=None 是取消静音时段。格式由调用方先验过。"""
    with connect(path) as con:
        if quiet is None:
            con.execute("DELETE FROM notify_quiet WHERE user_id = ?", (uid,))
        else:
            con.execute(
                "INSERT INTO notify_quiet (user_id, start, end, tz) VALUES (?, ?, ?, ?) "
                "ON CONFLICT (user_id) DO UPDATE SET start = excluded.start, "
                "end = excluded.end, tz = excluded.tz",
                (uid, quiet["start"], quiet["end"], quiet["tz"]))


# --------------------------------------------------------------------------
# 推送：轮询的记账
# --------------------------------------------------------------------------

def get_push_state(uid: int, *, path: Path | None = None) -> dict:
    """{"cursor": 处理到的那份扫描 | None, "snapshot": {ticker: {state, where}}, "seen": {id}}"""
    with connect(path) as con:
        cur = con.execute("SELECT scan FROM push_cursor WHERE user_id = ?", (uid,)).fetchone()
        snap = con.execute("SELECT ticker, state, zone_where FROM push_snapshot "
                           "WHERE user_id = ?", (uid,)).fetchall()
        seen = con.execute("SELECT event_id FROM push_seen WHERE user_id = ?", (uid,)).fetchall()
    return {"cursor": cur["scan"] if cur else None,
            "snapshot": {r["ticker"]: {"state": r["state"], "where": r["zone_where"]}
                         for r in snap},
            "seen": {r["event_id"] for r in seen}}


def save_push_state(uid: int, *, cursor: str, snapshot: dict[str, dict] | None,
                    seen: set[str], path: Path | None = None) -> None:
    """一次事务里记下：处理到哪份扫描、新报过的事、（给了才换）整份快照。"""
    now = time.time()
    with connect(path) as con:
        con.execute("INSERT INTO push_cursor (user_id, scan) VALUES (?, ?) "
                    "ON CONFLICT (user_id) DO UPDATE SET scan = excluded.scan", (uid, cursor))
        con.executemany("INSERT OR IGNORE INTO push_seen (user_id, event_id, created) "
                        "VALUES (?, ?, ?)", [(uid, e, now) for e in seen])
        con.execute("DELETE FROM push_seen WHERE user_id = ? AND created < ?",
                    (uid, now - SEEN_KEEP_DAYS * 86400))
        if snapshot is not None:
            con.execute("DELETE FROM push_snapshot WHERE user_id = ?", (uid,))
            con.executemany(
                "INSERT INTO push_snapshot (user_id, ticker, state, zone_where) VALUES (?, ?, ?, ?)",
                [(uid, t, v.get("state"), v.get("where")) for t, v in snapshot.items()])


def add_tickets(tickets: list[tuple[str, str]], sent: float, *, path: Path | None = None) -> None:
    """记下这批通知的 (回执 id, 设备 token)，等会儿查回执。"""
    with connect(path) as con:
        con.executemany("INSERT OR IGNORE INTO push_tickets (id, token, sent) VALUES (?, ?, ?)",
                        [(tid, token, sent) for tid, token in tickets])


def due_tickets(before: float, limit: int, *, path: Path | None = None) -> dict[str, str]:
    """sent 早于 before 的 {回执 id: 设备 token}，最老的在前。"""
    with connect(path) as con:
        rows = con.execute("SELECT id, token FROM push_tickets WHERE sent <= ? "
                           "ORDER BY sent LIMIT ?", (before, limit)).fetchall()
    return {r["id"]: r["token"] for r in rows}


def drop_tickets(ids, *, older_than: float | None = None, path: Path | None = None) -> None:
    """查过的删掉；older_than 给了就顺手清掉早于它的（Expo 只留 24 小时，再查也查不到）。"""
    with connect(path) as con:
        con.executemany("DELETE FROM push_tickets WHERE id = ?", [(i,) for i in ids])
        if older_than is not None:
            con.execute("DELETE FROM push_tickets WHERE sent < ?", (older_than,))


def set_snapshot_row(uid: int, ticker: str, row: dict | None, *,
                     path: Path | None = None) -> None:
    """改一只票的快照；row=None 是删掉（下一次尾盘只重新记，不报变化）。"""
    with connect(path) as con:
        con.execute("DELETE FROM push_snapshot WHERE user_id = ? AND ticker = ?", (uid, ticker))
        if row is not None:
            con.execute(
                "INSERT INTO push_snapshot (user_id, ticker, state, zone_where) VALUES (?, ?, ?, ?)",
                (uid, ticker, row.get("state"), row.get("where")))


# --------------------------------------------------------------------------
# 命令行
# --------------------------------------------------------------------------

def main(argv: list[str]) -> int:
    usage = ("用法: python -m app.mobile_store "
             "add-user NAME [--owner] | new-token NAME | revoke-tokens NAME | list-users")
    try:
        if len(argv) >= 2 and argv[0] == "add-user":
            _, token = add_user(argv[1], owner="--owner" in argv[2:])
            print(f"用户 {argv[1]} 已建。token（只显示这一次）:\n{token}")
        elif len(argv) == 2 and argv[0] == "new-token":
            print(f"新 token（只显示这一次）:\n{new_token(argv[1])}")
        elif len(argv) == 2 and argv[0] == "revoke-tokens":
            print(f"已作废 {revoke_tokens(argv[1])} 个 token")
        elif argv == ["list-users"]:
            for u in list_users():
                print(f"{u['id']:>3}  {u['name']:<20} {'owner' if u['is_owner'] else '':<6} "
                      f"token×{u['tokens']}")
        else:
            print(usage, file=sys.stderr)
            return 2
    except ValueError as e:
        print(e, file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
