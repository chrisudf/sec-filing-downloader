# -*- coding: utf-8 -*-
"""手机接口的按用户数据：用户、登录 token、各自的 watchlist 和价值区。

SQLite 一个文件（默认 jobs/mobile/mobile.db，compose 里 jobs 是持久卷）。每张按人的表
都带 user_id —— 现在只有一个用户，以后加人不用改表。

两种进门方式：
  - 服务器上用命令行建用户、发 token（自己用最省事）
  - 发邀请码，对方在 app 里用邀请码注册、自己设用户名和密码，之后用密码登录

    python -m app.mobile.store add-user alice --owner   # 打印一次 token，之后查不回来
    python -m app.mobile.store new-token alice          # 再发一个（换手机 / 丢了）
    python -m app.mobile.store set-password alice       # 给命令行建的用户设密码（之后也能用密码登录）
    python -m app.mobile.store add-invite [备注]      # 发一个邀请码（一次性，30 天内有效）
    python -m app.mobile.store list-invites
    python -m app.mobile.store revoke-tokens alice      # 作废这个用户的全部 token，并删掉他的推送设备
    python -m app.mobile.store list-users
    python -m app.mobile.store backup 目标路径.db          # 在线备份一份（服务照跑），并做完整性检查

token 和邀请码只存 SHA-256；密码存 scrypt（每人一个随机盐，参数跟着每条记录存，
登录时发现参数旧了就顺手按现行参数重算）。库被拿走也登不进来。
"""
from __future__ import annotations

import getpass
import hashlib
import hmac
import os
import re
import secrets
import sqlite3
import sys
import threading
import time
from contextlib import contextmanager
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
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
    created    REAL NOT NULL,
    last_used  REAL                 -- 老库没有这一列：connect 时补上（_migrate）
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
-- 密码：只有自己注册的、或用命令行 set-password 设过的用户才有这一行
CREATE TABLE IF NOT EXISTS credentials (
    user_id INTEGER PRIMARY KEY REFERENCES users(id) ON DELETE CASCADE,
    salt    BLOB NOT NULL,
    hash    BLOB NOT NULL,
    updated REAL NOT NULL,
    -- 这条摘要是用什么参数算的（"scrypt:log2(N):r:p"）。默认值是加这一列之前一直用的那组：
    -- 老库补列后，已有的行自然被标成它
    kdf     TEXT NOT NULL DEFAULT 'scrypt:14:8:1'
);
-- 邀请码：一次性。used_by 不设外键 —— 用的人后来删号了，这个码也不能复活
CREATE TABLE IF NOT EXISTS invites (
    code_hash TEXT PRIMARY KEY,
    note      TEXT NOT NULL DEFAULT '',
    created   REAL NOT NULL,
    used_by   TEXT,
    used_at   REAL
);
-- 重置密码的一次性码：管理员在 app 里给某个人生成，那个人凭它设新密码。一个人同时只有一个有效的
CREATE TABLE IF NOT EXISTS reset_codes (
    user_id   INTEGER PRIMARY KEY REFERENCES users(id) ON DELETE CASCADE,
    code_hash TEXT NOT NULL,
    created   REAL NOT NULL,
    failures  INTEGER NOT NULL DEFAULT 0
);
-- 密码连错几次就先锁一阵：按「用户名 + 来源 IP」记，只锁试的那个来源 —— 按用户名锁的话，
-- 知道用户名的人随便输几次错密码就能把本人一直挡在外面。ip = '*' 的那一行是这个用户名
-- 不分来源的总数（换着 IP 试密码的兜底），first 是它这一窗的起点
CREATE TABLE IF NOT EXISTS login_fails (
    name  TEXT NOT NULL,
    ip    TEXT NOT NULL,
    count INTEGER NOT NULL,
    first REAL NOT NULL,
    last  REAL NOT NULL,
    PRIMARY KEY (name, ip)
);
-- 推送：一台设备一行。token 是主键 —— 同一台手机换了登录用户，这一行跟着换人
CREATE TABLE IF NOT EXISTS devices (
    token    TEXT PRIMARY KEY,
    user_id  INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    platform TEXT NOT NULL,
    updated  REAL NOT NULL,
    fcm      TEXT            -- 安卓的 Firebase 设备号（新版 app 才报）；有就直接经 Firebase 发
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
-- 财报速看的待发通知：一份速报对一个用户一行。静音时段里的先留着；发出去的记下时间（sent），
-- 过期才删：同一份 8-K 归几个代码时会排不止一次，删早了同一个人会收到两条
CREATE TABLE IF NOT EXISTS brief_outbox (
    user_id   INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    accession TEXT NOT NULL,
    created   REAL NOT NULL,
    sent      REAL,
    PRIMARY KEY (user_id, accession)
);
CREATE TABLE IF NOT EXISTS push_seen (
    user_id  INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    event_id TEXT NOT NULL,
    created  REAL NOT NULL,
    PRIMARY KEY (user_id, event_id)
);
-- 第三方登录：一个外部账号（provider + subject）绑一个用户。现在只有 google；
-- email 是绑定时对方给的邮箱，只用来在设置页显示「已绑定 xx@gmail.com」
CREATE TABLE IF NOT EXISTS identities (
    provider TEXT NOT NULL,
    subject  TEXT NOT NULL,
    user_id  INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    email    TEXT,
    created  REAL NOT NULL,
    PRIMARY KEY (provider, subject)
);
-- 绑定邮箱的验证码：发到新邮箱，填对了才写进 users.email。一个人同时只有一个
CREATE TABLE IF NOT EXISTS email_codes (
    user_id   INTEGER PRIMARY KEY REFERENCES users(id) ON DELETE CASCADE,
    email     TEXT NOT NULL,
    code_hash TEXT NOT NULL,
    created   REAL NOT NULL,
    failures  INTEGER NOT NULL DEFAULT 0
);
-- 邮箱注册等验证的人：邀请码、用户名、密码（已加盐散列）先放这里，填对邮件里的验证码才开号、
-- 才算用掉邀请码。一个邮箱同时只有一条；过了 EMAIL_CODE_MINUTES 的下次有人注册时顺手清掉
CREATE TABLE IF NOT EXISTS signups (
    email       TEXT PRIMARY KEY,
    name        TEXT NOT NULL,
    invite_hash TEXT NOT NULL,
    salt        BLOB NOT NULL,
    hash        BLOB NOT NULL,
    code_hash   TEXT NOT NULL,
    created     REAL NOT NULL,
    failures    INTEGER NOT NULL DEFAULT 0,
    kdf         TEXT NOT NULL DEFAULT 'scrypt:14:8:1'   -- hash 是用什么参数算的，开号时照抄
);
-- 价格提醒：现价涨到 / 跌到某个数就推一条。触发一次记下时间、不再推，重新打开（rearm）才再等
CREATE TABLE IF NOT EXISTS price_alerts (
    id           INTEGER PRIMARY KEY,
    user_id      INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    ticker       TEXT NOT NULL,
    kind         TEXT NOT NULL,         -- above：现价 >= price；below：现价 <= price
    price        REAL NOT NULL,
    created      REAL NOT NULL,
    triggered_at REAL                   -- NULL = 还在等
);
CREATE INDEX IF NOT EXISTS price_alerts_user ON price_alerts(user_id);
-- 盘中进价值区提醒（zone_live）的记账：上一次看到这只票在这个人价值区的哪一边、当时的区间
-- （区间变了就重新记，不当成行情变化）、「进入」和「跌破」各自上一次推是纽约时间哪一天
CREATE TABLE IF NOT EXISTS zone_live (
    user_id   INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    ticker    TEXT NOT NULL,
    pos       TEXT NOT NULL,
    lo        REAL NOT NULL,
    hi        REAL NOT NULL,
    in_day    TEXT,
    below_day TEXT,
    PRIMARY KEY (user_id, ticker)
);
-- 盘中提醒（价格提醒 + zone_live）要发、还没发出去的：静音时段里触发的、推送服务暂时不通的
-- 都先放这里，下一轮合成一条发
CREATE TABLE IF NOT EXISTS alert_outbox (
    id      INTEGER PRIMARY KEY,
    user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    ticker  TEXT NOT NULL,
    text    TEXT NOT NULL,
    created REAL NOT NULL,
    focus   TEXT                    -- 点开后滚到哪张卡片：alerts（价格提醒）/ zone（价值区）
);
-- 取报价时见过的最近一次拆股 / 合股：价值区是不是拆股前填的要靠它判断，服务重启不能忘
CREATE TABLE IF NOT EXISTS splits (
    ticker TEXT PRIMARY KEY,
    day    TEXT NOT NULL,           -- 生效日（交易所当地）
    ratio  REAL NOT NULL            -- 1 股变成几股
);
"""

PREF_KEYS = ("state", "filing", "insider", "calendar", "zone_live", "brief")
# 日历（财报 / 除息）默认不推：它是已知的日程，不是新发生的事。
# brief = 财报速看：业绩新闻稿一出就推一条（实际数和预期差多少），默认开。
# zone_live（盘中现价进入价值区 / 跌破下沿）默认不推：要服务器盘中一直去取报价，想要的人自己开
PREF_DEFAULTS = {"state": True, "filing": True, "insider": True, "calendar": False,
                 "zone_live": False, "brief": True}
MAX_ID = 2 ** 63 - 1        # SQLite 整数的上限：再大绑不进 SQL
MAX_ALERTS = 50             # 每人最多这么多条价格提醒（触发过的也算，删掉或重新打开）
ALERT_KINDS = ("above", "below")
ALERT_PRICE_MAX = 1_000_000.0
OUTBOX_KEEP = 24 * 3600     # 没发出去的盘中提醒最多留这么久
MAX_DEVICES = 10
INVITE_DAYS = 30
# 永久码给的 expires：老版本 app 直接拿 expires 比大小，给 None 会显示成「已过期」，所以给个很远的时间
PERMANENT_EXPIRES = 4102444800.0      # 2100-01-01
MAX_FAILURES = 5            # 同一个来源对同一个用户名密码连错这么多次
LOCK_SECONDS = 15 * 60      # 就把这个来源锁这么久
NAME_MAX_FAILURES = 50      # 一个用户名在 NAME_WINDOW 里不分来源总共错这么多次，所有来源都先停
NAME_WINDOW = 15 * 60
ANY_IP = "*"
# 密码摘要的现行参数："scrypt:log2(N):r:p"。OWASP 现行建议里的一档（N=2^15, r=8, p=3，
# 一次约 32 MB 内存、0.2 秒）。要再调就改这一行：老的摘要在本人下次密码登录时自动重算
KDF = "scrypt:15:8:3"
KDF_LEGACY = "scrypt:14:8:1"
# 同时最多算这么多个：一次 32 MB，登录请求一拥而上时不让它把小机器的内存吃光
_KDF_GATE = threading.BoundedSemaphore(2)
PASSWORD_MIN, PASSWORD_MAX = 8, 200
_NAME_RE = re.compile(r"^[a-z0-9][a-z0-9_.-]{2,31}$")
SEEN_KEEP_DAYS = 90         # 报过的事最后一次出现之后再留这么久
RESET_MINUTES = 15          # 重置码有效期
REAUTH_MINUTES = 10         # 「再确认是本人」之后这么久内，管理员的写操作不用再输密码
DISABLED_MSG = "账号已停用，找管理员"
RESET_MAX_FAILURES = 5      # 同一个来源对着一个用户名输错这么多次重置码，就先停这个来源（码不作废）
# 重置码要在手机上照着打：8 位，去掉 0/O/1/I/L 这些容易看错的字符（约 40 位熵，15 分钟有效）
RESET_ALPHABET = "23456789ABCDEFGHJKMNPQRSTUVWXYZ"
KDF_WAIT = 3.0              # 排队等算密码摘要最多这么多秒，再久就回「服务器忙」
GONE = "已删除"             # 邀请码是谁用的：那个人删号以后写这个（不能置空，置空码就又能用了）
TOKEN_TOUCH_SECONDS = 3600  # last_used 一小时最多写一次，不让每个请求都写库


def db_path() -> Path:
    return Path(os.environ.get("MOBILE_DB") or ROOT / "jobs" / "mobile" / "mobile.db")


_ready: dict[str, tuple] = {}        # 库文件 -> 建好表时它的样子


def _shape(con, p: Path) -> tuple:
    """这是哪个文件、表结构是第几版。运行中把旧备份换回来，两样总有一样会变。"""
    version = con.execute("PRAGMA schema_version").fetchone()[0]      # 新库读这一下才真有文件
    st = os.stat(p)
    return st.st_dev, st.st_ino, version


@contextmanager
def connect(path: Path | None = None):
    """一次调用一个连接：成功提交、异常回滚、用完就关。请求量很小，不做连接池。
    建表和补列只在这个进程第一次碰到这个库文件时做。"""
    p = path or db_path()
    p.parent.mkdir(parents=True, exist_ok=True)
    con = sqlite3.connect(str(p), timeout=5)
    con.row_factory = sqlite3.Row
    try:
        con.execute("PRAGMA foreign_keys = ON")
        if _ready.get(str(p)) != _shape(con, p):
            con.executescript(SCHEMA)
            _migrate(con)
            con.commit()
            _ready[str(p)] = _shape(con, p)
        yield con
        con.commit()
    except BaseException:
        con.rollback()
        raise
    finally:
        con.close()


def _migrate(con) -> None:
    """老库补列。只加列、不改已有数据的含义。"""
    # 老库没记过最近一次用的时间：按「刚用过」算，从现在起给满闲置期。
    # 用 created 的话，三个月前登录、天天在用的 token 部署后第一个请求就会被判过期
    _add_column(con, "tokens", "last_used", "REAL",
                fill=lambda: con.execute("UPDATE tokens SET last_used = ?", (time.time(),)))
    _add_column(con, "devices", "fcm", "TEXT")
    # 验证过的邮箱（找回密码发到这里）；小写存，一个邮箱只能绑一个人
    _add_column(con, "users", "email", "TEXT")
    # 永久邀请码：不过期，但仍然只能注册一个账号
    _add_column(con, "invites", "permanent", "INTEGER NOT NULL DEFAULT 0")
    # 密码摘要的参数：老库里的都是加这一列之前那组参数算的
    _add_column(con, "credentials", "kdf", f"TEXT NOT NULL DEFAULT '{KDF_LEGACY}'")
    # 注册到一半的人的密码摘要同理：升级前存进来的是老参数算的，开号时要照抄过去
    _add_column(con, "signups", "kdf", f"TEXT NOT NULL DEFAULT '{KDF_LEGACY}'")
    # 连错锁定原来按用户名记（login_failures），现在按「用户名 + 来源」记在 login_fails。
    # 老表里只有还没过期的锁，丢掉最多是让被锁的人提前解锁
    con.execute("DROP TABLE IF EXISTS login_failures")
    # 管理员停用的账号：什么方式都登录不了，名单和设置留着，恢复后接着用
    _add_column(con, "users", "disabled", "INTEGER NOT NULL DEFAULT 0")
    # 这个 token 最近一次「再确认是本人」的时间（POST /me/reauth，或者刚用密码 / Google 登录）：
    # 管理员的写操作要求它在 REAUTH_MINUTES 分钟内。记在库里而不是内存里：服务重启、
    # 多个 worker 都认，token 作废时跟着这一行一起没
    _add_column(con, "tokens", "reauth_at", "REAL")
    # 这条推送登记是哪个登录（token 摘要）报上来的：单独让一台设备退出时，把它的登记一起摘掉。
    # 老行是 NULL，那台设备下次打开 app 重新登记时补上
    _add_column(con, "devices", "session", "TEXT")
    # 通知类别 zone_live：老库里已有的人一律是关
    _add_column(con, "notify_prefs", "zone_live", "INTEGER NOT NULL DEFAULT 0")
    # 财报速看的通知开关：老库里已经存过偏好的人默认开
    _add_column(con, "notify_prefs", "brief", "INTEGER NOT NULL DEFAULT 1")
    _add_column(con, "brief_outbox", "sent", "REAL")
    # Google 邮箱和账号邮箱一样时自动绑上：本人解绑过就关掉，之后要登录进来自己绑
    _add_column(con, "users", "google_auto", "INTEGER NOT NULL DEFAULT 1")
    # 升级那一刻还没发出去的几条没有这一项：点开停在页面顶部，和以前一样
    _add_column(con, "alert_outbox", "focus", "TEXT")
    con.execute("CREATE UNIQUE INDEX IF NOT EXISTS users_email ON users(email) "
                "WHERE email IS NOT NULL")


def _add_column(con, table: str, col: str, ddl: str, fill=None) -> None:
    if col in {r["name"] for r in con.execute(f"PRAGMA table_info({table})")}:
        return
    # 加列和补值放在一个事务里，并且马上提交：
    # - 分开的话，ALTER 自动提交了、UPDATE 还挂着时进程被杀，列在而值全是 NULL，所有人被判过期；
    # - 不马上提交的话，这个连接一直拿着写锁：服务的请求等 5 秒就报 locked，
    #   同一个连接上的 backup() 也会一直拿到 SQLITE_LOCKED（Python 会无限重试，卡死）。
    con.execute("BEGIN IMMEDIATE")
    try:
        # 拿到写锁后再看一次：别的进程可能刚加过
        if col not in {r["name"] for r in con.execute(f"PRAGMA table_info({table})")}:
            con.execute(f"ALTER TABLE {table} ADD COLUMN {col} {ddl}")
            if fill:
                fill()
        con.commit()
    except BaseException:
        con.rollback()
        raise


def token_idle_days() -> float:
    """token 闲置多少天作废（MOBILE_TOKEN_IDLE_DAYS，默认 90；0 = 永不过期）。"""
    try:
        return max(0.0, float(os.environ.get("MOBILE_TOKEN_IDLE_DAYS", "90")))
    except ValueError:
        return 90.0


def _hash(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def backup(dest: Path, *, path: Path | None = None) -> dict:
    """把库在线备份到 dest（SQLite backup API：服务照跑，拿到的是一个一致的快照），再对备份做
    integrity_check。dest 已存在就覆盖。返回 {"users": 人数, "bytes": 文件大小}，给备份脚本记日志。
    备份文件里有密码的 scrypt 摘要和 token 的 SHA-256，没有明文，但还是只给 root 读。"""
    src = Path(path or db_path())
    if not src.is_file():
        # 不能让 connect 顺手建一个空库再备份出去：卷挂错了、库被删了时，空库会顶掉 latest.db，
        # 好的旧备份过了保留期也被删掉
        raise ValueError(f"库文件不存在：{src}（不备份，免得空库顶掉好的备份）")
    dest = Path(dest)
    dest.parent.mkdir(parents=True, exist_ok=True)
    tmp = dest.with_name(dest.name + ".tmp")
    tmp.unlink(missing_ok=True)
    with connect(src) as con:
        try:
            _purge_stale(con, time.time())
        except sqlite3.OperationalError:        # 正忙：明天再清，不耽误备份
            con.rollback()
        # backup() 遇到本连接自己挂着的写事务会一直 SQLITE_LOCKED，Python 无限重试；先提交干净
        con.commit()
        out = sqlite3.connect(str(tmp))
        try:
            con.backup(out)
            ok = out.execute("PRAGMA integrity_check").fetchone()[0]
            users = out.execute("SELECT COUNT(*) FROM users").fetchone()[0]
        finally:
            out.close()
    if ok != "ok":
        tmp.unlink(missing_ok=True)
        raise ValueError(f"备份的完整性检查没过：{ok}")
    os.chmod(tmp, 0o600)
    os.replace(tmp, dest)
    return {"users": users, "bytes": dest.stat().st_size}


def _purge_stale(con, now: float) -> None:
    """每天备份时顺手清：没完成的注册（带着邮箱）、过期的连错记录（带着来源 IP）、
    邀请码上已经删号的用户名。平时只在有人注册、登录时才清，没人来就一直留着。"""
    con.execute("DELETE FROM signups WHERE created < ?", (now - EMAIL_CODE_MINUTES * 60,))
    _purge_fails(con, now)
    con.execute("UPDATE invites SET used_by = ? WHERE used_by IS NOT NULL "
                "AND used_by NOT IN (SELECT name FROM users)", (GONE,))
    con.commit()


# --------------------------------------------------------------------------
# 用户与 token
# --------------------------------------------------------------------------

def add_user(name: str, *, owner: bool = False, path: Path | None = None) -> tuple[int, str]:
    """建用户并发第一个 token，返回 (user_id, 明文 token)。重名抛 ValueError。
    用户名和注册、密码登录同一个口径（normalize_name：去空白、转小写），否则 `add-user Alice`
    建的号用密码登录时查的是 alice，永远登不进。"""
    name = normalize_name(name)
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
        row = con.execute("SELECT id FROM users WHERE name = ?", (normalize_name(name),)).fetchone()
        if row is None:
            raise ValueError(f"没有用户 {name}")
        if _disabled(con, row["id"]):
            raise ValueError(f"用户 {name} 已停用：先 enable-user")
        return _issue(con, row["id"])


def revoke_tokens(name: str, *, path: Path | None = None) -> int:
    """作废这个用户的全部登录 token，并删掉他登记的推送设备 —— 手机丢了的时候用，
    登不进来的同时也不该再收到通知。"""
    with connect(path) as con:
        con.execute("DELETE FROM devices WHERE user_id = (SELECT id FROM users WHERE name = ?)",
                    (normalize_name(name),))
        return con.execute(
            "DELETE FROM tokens WHERE user_id = (SELECT id FROM users WHERE name = ?)",
            (normalize_name(name),)).rowcount


def sign_out_user(uid: int, *, path: Path | None = None) -> int:
    """管理员用：作废这个人的全部 token、删掉他的推送设备（和 revoke-tokens 一样，按 id）。"""
    with connect(path) as con:
        con.execute("DELETE FROM devices WHERE user_id = ?", (uid,))
        return con.execute("DELETE FROM tokens WHERE user_id = ?", (uid,)).rowcount


def revoke_token(token: str, *, path: Path | None = None) -> None:
    """作废这一个 token（退出登录），它报上来的推送登记一起摘掉。"""
    with connect(path) as con:
        con.execute("DELETE FROM devices WHERE session = ?", (_hash(token),))
        con.execute("DELETE FROM tokens WHERE token_hash = ?", (_hash(token),))


def _drop_orphan_devices(con, uid: int) -> None:
    """登录已经作废的那些设备，推送登记也摘掉（退出了就不该再收到这个账号的通知）。
    只动记了是哪个登录报上来的行；老行（session 为空）分不清是哪台的，留着。"""
    con.execute("DELETE FROM devices WHERE user_id = ? AND session IS NOT NULL AND session NOT IN "
                "(SELECT token_hash FROM tokens WHERE user_id = ?)", (uid, uid))


def _drop_devices_after_revoke(con, uid: int) -> bool:
    """批量作废了别的登录（退出其他设备、改密码、重置密码）之后摘推送登记：作废的登录报上来的，
    加上分不清是哪台的老登记（升级前报上来的，session 为空）—— 退出的设备不能接着收这个账号的
    通知。返回有没有摘掉老登记：本机的那条可能也在里面，调用方让 app 重新登记一次。"""
    legacy = con.execute("DELETE FROM devices WHERE user_id = ? AND session IS NULL",
                         (uid,)).rowcount
    _drop_orphan_devices(con, uid)
    return legacy > 0


# --------------------------------------------------------------------------
# 登录设备：一个 token 一台。对外的编号是 token 摘要的前 12 位（摘要本身不往外给）
# --------------------------------------------------------------------------

SESSION_ID_LEN = 12
_SESSION_ID_RE = re.compile(r"^[0-9a-f]{12}$")


def session_id(token: str) -> str:
    return _hash(token)[:SESSION_ID_LEN]


def list_sessions(uid: int, current: str | None = None, *, now: float | None = None,
                  path: Path | None = None) -> list[dict]:
    """这个人现在还有效的登录，最近用过的在前。current 是发请求的这个 token（标出「本机」）。
    last_used 一小时最多刷新一次（TOKEN_TOUCH_SECONDS），不是精确到秒的。"""
    cur = _hash(current) if current else ""
    with connect(path) as con:
        _purge_idle(con, time.time() if now is None else now)
        return [{"id": r["token_hash"][:SESSION_ID_LEN], "created": r["created"],
                 "last_used": r["last_used"], "current": r["token_hash"] == cur}
                for r in con.execute(
                    "SELECT token_hash, created, last_used FROM tokens WHERE user_id = ? "
                    "ORDER BY COALESCE(last_used, created) DESC, created DESC", (uid,))]


def revoke_session(uid: int, sid: str, *, current: str | None = None,
                   path: Path | None = None) -> str:
    """让这个人的某一台设备退出。返回 "ok" / "missing"（没有这个编号）/ "current"
    （是发请求的这一台：不在这里删，走退出登录）。"""
    if not _SESSION_ID_RE.match(sid or ""):
        return "missing"
    with connect(path) as con:
        row = con.execute("SELECT token_hash FROM tokens WHERE user_id = ? AND "
                          "substr(token_hash, 1, ?) = ?", (uid, SESSION_ID_LEN, sid)).fetchone()
        if row is None:
            return "missing"
        if current and row["token_hash"] == _hash(current):
            return "current"
        con.execute("DELETE FROM tokens WHERE token_hash = ?", (row["token_hash"],))
        _drop_orphan_devices(con, uid)
        return "ok"


def revoke_other_sessions(uid: int, keep: str, *, path: Path | None = None) -> tuple[int, bool]:
    """除了 keep 这个 token，这个人别的登录全部作废，它们的推送登记一起摘掉。
    返回 (作废了几个, 有没有摘掉分不清是哪台的老登记)。

    老登记（升级前报上来的，没记是哪个登录）分不清是别的设备还是本机的：和 sign_out_user
    一个口径，一起摘掉 —— 退出的设备不能接着收通知；本机的那条可能也在里面，所以第二个
    返回值为真时 app 要把本机重新登记一次。"""
    kept = _hash(keep)
    with connect(path) as con:
        n = con.execute("DELETE FROM tokens WHERE user_id = ? AND token_hash != ?",
                        (uid, kept)).rowcount
        return n, _drop_devices_after_revoke(con, uid)


# --------------------------------------------------------------------------
# 再确认是本人：管理员的写操作要求当前 token 在 REAUTH_MINUTES 分钟内确认过
# --------------------------------------------------------------------------

def mark_reauth(token: str, *, now: float | None = None, path: Path | None = None) -> None:
    with connect(path) as con:
        con.execute("UPDATE tokens SET reauth_at = ? WHERE token_hash = ?",
                    (time.time() if now is None else now, _hash(token)))


def reauth_fresh(token: str, *, now: float | None = None, path: Path | None = None) -> bool:
    now = time.time() if now is None else now
    with connect(path) as con:
        row = con.execute("SELECT reauth_at FROM tokens WHERE token_hash = ?",
                          (_hash(token),)).fetchone()
    return bool(row and row["reauth_at"] is not None
                and 0 <= now - row["reauth_at"] < REAUTH_MINUTES * 60)


# --------------------------------------------------------------------------
# 停用 / 删除用户（管理员）
# --------------------------------------------------------------------------

def _disabled(con, uid: int) -> bool:
    row = con.execute("SELECT disabled FROM users WHERE id = ?", (uid,)).fetchone()
    return bool(row and row["disabled"])


def set_disabled(uid: int, disabled: bool, *, path: Path | None = None) -> int:
    """停用 / 恢复一个账号，返回停用时作废了几个登录。

    停用 = 全部登录作废、推送设备摘掉、没用的重置码和邮箱验证码作废，之后密码、Google、
    重置码都登录不了（DISABLED_MSG）；名单、价值区、设置都留着。恢复后要重新登录。"""
    with connect(path) as con:
        if con.execute("UPDATE users SET disabled = ? WHERE id = ?",
                       (int(bool(disabled)), uid)).rowcount == 0:
            raise ValueError("没有这个用户")
        if not disabled:
            return 0
        con.execute("DELETE FROM push_tickets WHERE token IN "
                    "(SELECT token FROM devices WHERE user_id = ?)", (uid,))
        con.execute("DELETE FROM devices WHERE user_id = ?", (uid,))
        con.execute("DELETE FROM reset_codes WHERE user_id = ?", (uid,))
        con.execute("DELETE FROM email_codes WHERE user_id = ?", (uid,))
        return con.execute("DELETE FROM tokens WHERE user_id = ?", (uid,)).rowcount


def set_disabled_by_name(name: str, disabled: bool, *, path: Path | None = None) -> int:
    """命令行用。"""
    with connect(path) as con:
        row = con.execute("SELECT id FROM users WHERE name = ?", (normalize_name(name),)).fetchone()
    if row is None:
        raise ValueError(f"没有用户 {name}")
    return set_disabled(row["id"], disabled, path=path)


def _delete_user(con, uid: int) -> None:
    """删掉这个人和他的一切（外键级联）：token、名单、价值区、设备、通知设置、推送记账。"""
    name = con.execute("SELECT name FROM users WHERE id = ?", (uid,)).fetchone()["name"]
    con.execute("DELETE FROM push_tickets WHERE token IN "
                "(SELECT token FROM devices WHERE user_id = ?)", (uid,))
    _clear_failures(con, name)
    _clear_code_fails(con, uid)
    con.execute("UPDATE invites SET used_by = ? WHERE used_by = ?", (GONE, name))
    con.execute("DELETE FROM users WHERE id = ?", (uid,))


def admin_delete_user(uid: int, *, path: Path | None = None) -> str:
    """管理员删号：和本人在 app 里删号删的是同一批东西，不用对方的密码。返回被删的用户名。
    能不能删（不能删自己、不能删别的管理员）由接口层把关。"""
    with connect(path) as con:
        row = con.execute("SELECT name FROM users WHERE id = ?", (uid,)).fetchone()
        if row is None:
            raise ValueError("没有这个用户")
        _delete_user(con, uid)
        return row["name"]


# --------------------------------------------------------------------------
# 账号：邀请码注册、密码登录
# --------------------------------------------------------------------------

class AccountError(ValueError):
    """给用户看的原因；locked=True 表示是连错太多被锁住了；code 是给 app 看的机器可读原因
    （reauth_required：要先确认是本人；reauth_failed：给的密码 / Google 账号不对）。"""

    def __init__(self, msg: str, locked: bool = False, code: str | None = None):
        super().__init__(msg)
        self.locked = locked
        self.code = code


class ServerBusy(AccountError):
    """算密码摘要的人太多，没排上：和密码对不对无关。"""

    def __init__(self):
        super().__init__("服务器正忙，过几秒再试", code="busy")


def _scrypt(password: str, salt: bytes, kdf: str | None = None) -> bytes:
    """按 kdf（"scrypt:log2(N):r:p"，不给 = 现行参数）算摘要。"""
    algo, ln, r, p = (kdf or KDF).split(":")
    if algo != "scrypt":
        raise ValueError(f"不认识的密码摘要算法：{algo}")
    n, r, p = 2 ** int(ln), int(r), int(p)
    # 有限地等：排太久就让他过几秒再试
    if not _KDF_GATE.acquire(timeout=KDF_WAIT):
        raise ServerBusy()
    try:
        # maxmem 默认 32 MiB，N=2^15、r=8 刚好超一点：按实际要用的两倍给
        return hashlib.scrypt(password.encode("utf-8"), salt=salt, n=n, r=r, p=p, dklen=32,
                              maxmem=2 * 128 * r * n)
    finally:
        _KDF_GATE.release()


def normalize_name(name: str) -> str:
    """用户名不分大小写：一律存小写。"""
    return name.strip().lower()


def check_new_account(name: str, password: str) -> None:
    if not _NAME_RE.match(name):
        raise AccountError("用户名要 3–32 位，只能用字母、数字和 . _ -，以字母或数字开头")
    check_password(password)


def check_password(password: str) -> None:
    if not PASSWORD_MIN <= len(password) <= PASSWORD_MAX:
        raise AccountError(f"密码要 {PASSWORD_MIN}–{PASSWORD_MAX} 位")


def _digest(password: str) -> tuple[bytes, bytes, str]:
    """(盐, 摘要, 参数)。慢，要在拿写锁之前算。"""
    salt = secrets.token_bytes(16)
    return salt, _scrypt(password, salt, KDF), KDF


def _save_password(con, uid: int, digest: tuple[bytes, bytes, str]) -> None:
    """存新密码，没用的重置码一起作废：它是给旧密码准备的。"""
    salt, pw_hash, kdf = digest
    con.execute(
        "INSERT INTO credentials (user_id, salt, hash, updated, kdf) VALUES (?, ?, ?, ?, ?) "
        "ON CONFLICT (user_id) DO UPDATE SET salt = excluded.salt, hash = excluded.hash, "
        "updated = excluded.updated, kdf = excluded.kdf",
        (uid, salt, pw_hash, time.time(), kdf))
    con.execute("DELETE FROM reset_codes WHERE user_id = ?", (uid,))


def _set_password(con, uid: int, password: str) -> None:
    _save_password(con, uid, _digest(password))


def _password_ok(con, uid: int, password: str) -> bool:
    row = con.execute("SELECT salt, hash, kdf FROM credentials WHERE user_id = ?",
                      (uid,)).fetchone()
    if row is None:
        # 没有这个用户 / 没设过密码也照样算一次：不然从响应快慢就能看出用户名存不存在
        _scrypt(password, b"\0" * 16)
        return False
    return hmac.compare_digest(_scrypt(password, row["salt"], row["kdf"]), row["hash"])


def _rehash_if_stale(con, uid: int, password: str) -> None:
    """密码刚验对：摘要要是用旧参数算的，趁手里有明文按现行参数重算一遍（换新盐）。"""
    row = con.execute("SELECT kdf FROM credentials WHERE user_id = ?", (uid,)).fetchone()
    if row is not None and row["kdf"] != KDF:
        try:
            _set_password(con, uid, password)
        except ServerBusy:
            pass                    # 下次登录再算


def _clear_failures(con, name: str) -> None:
    con.execute("DELETE FROM login_fails WHERE name = ?", (name,))


def _purge_fails(con, now: float) -> None:
    con.execute("DELETE FROM login_fails WHERE last < ?", (now - max(LOCK_SECONDS, NAME_WINDOW),))


def _code_gate(con, key: str, ip: str, now: float, limit: int) -> None:
    """重置码 / 注册验证码按「对着谁 + 来源」数错误次数，超了只停这个来源、码不作废，
    各个来源互不影响。也记在 login_fails，key 带冒号，
    和用户名不会重。先记一次并提交再比对（同 login），对了由调用方清掉。"""
    con.execute("BEGIN IMMEDIATE")
    _purge_fails(con, now)
    row = con.execute("SELECT count, last FROM login_fails WHERE name = ? AND ip = ?",
                      (key, ip)).fetchone()
    if row and row["count"] >= limit:
        wait = int((LOCK_SECONDS - (now - row["last"])) // 60) + 1
        raise AccountError(f"验证码输错太多次，{max(wait, 1)} 分钟后再试", locked=True)
    con.execute("INSERT INTO login_fails (name, ip, count, first, last) VALUES (?, ?, 1, ?, ?) "
                "ON CONFLICT (name, ip) DO UPDATE SET count = count + 1, last = excluded.last",
                (key, ip, now, now))
    con.commit()


def _clear_code_fails(con, uid: int) -> None:
    """这个人的重置码从头数：用户名和邮箱都能用来重置，两个都清。"""
    u = con.execute("SELECT name, email FROM users WHERE id = ?", (uid,)).fetchone()
    for who in filter(None, (u["name"], u["email"])):
        _clear_failures(con, f"reset:{who}")


def add_invite(note: str = "", *, permanent: bool = False, path: Path | None = None) -> str:
    """发一个邀请码，返回明文（只这一次）。permanent = 不过期（仍然只能注册一个账号）。"""
    code = secrets.token_urlsafe(9)
    with connect(path) as con:
        con.execute("INSERT INTO invites (code_hash, note, created, permanent) VALUES (?, ?, ?, ?)",
                    (_hash(code), note.strip(), time.time(), int(permanent)))
    return code


def set_invite_permanent(iid: str, permanent: bool = True, *, path: Path | None = None) -> bool:
    """把一个还没用的邀请码改成永久 / 改回按天过期。用过的、找不到的返回 False。
    改回按天过期时仍从生成那天算，已经超过的会立刻失效。"""
    if len(iid) != 12:
        return False
    with connect(path) as con:
        return con.execute("UPDATE invites SET permanent = ? WHERE substr(code_hash, 1, 12) = ? "
                           "AND used_by IS NULL", (int(permanent), iid)).rowcount > 0


def _invite_open(row, now: float) -> bool:
    """这个码现在还能注册：存在、没用过、永久或者还没过期。"""
    return (row is not None and row["used_by"] is None
            and (bool(row["permanent"]) or now - row["created"] <= INVITE_DAYS * 86400))


def invite_id(code_hash: str) -> str:
    """给 app 看的邀请码编号：摘要的前 12 位。明文码只在生成时给一次，之后靠它指认。"""
    return code_hash[:12]


def code_invite_id(code: str) -> str:
    return invite_id(_hash(code.strip()))


def list_invites(*, path: Path | None = None) -> list[dict]:
    """全部邀请码，新的在后。expires 是到期时间；used_by 不为空就是用过了。"""
    with connect(path) as con:
        return [{"id": invite_id(r["code_hash"]), "note": r["note"], "created": r["created"],
                 "permanent": bool(r["permanent"]),
                 "expires": (PERMANENT_EXPIRES if r["permanent"]
                             else r["created"] + INVITE_DAYS * 86400),
                 "used_by": r["used_by"], "used_at": r["used_at"]}
                for r in con.execute("SELECT * FROM invites ORDER BY created")]


def revoke_invite(iid: str, *, path: Path | None = None) -> bool:
    """作废一个还没用的邀请码（删掉）。用过的留着当记录，不能删；找不到返回 False。"""
    if len(iid) != 12:
        return False
    with connect(path) as con:
        return con.execute("DELETE FROM invites WHERE substr(code_hash, 1, 12) = ? "
                           "AND used_by IS NULL", (iid,)).rowcount > 0


def _use_invite(con, invite_hash: str, name: str, now: float) -> None:
    """标成用过。两个人同时拿着同一个码来，后到的在这里撞上：整件事回滚。"""
    if con.execute("UPDATE invites SET used_by = ?, used_at = ? WHERE code_hash = ? AND used_by IS NULL",
                   (name, now, invite_hash)).rowcount != 1:
        raise AccountError("邀请码不对，或者已经用过、过期了")


def register(invite: str, name: str, password: str, *, now: float | None = None,
             path: Path | None = None) -> tuple[int, str]:
    """用邀请码注册，返回 (user_id, 明文 token)。出错抛 AccountError，什么都不留下。"""
    now = time.time() if now is None else now
    name = normalize_name(name)
    check_new_account(name, password)
    with connect(path) as con:
        row = con.execute("SELECT created, used_by, permanent FROM invites WHERE code_hash = ?",
                          (_hash(invite.strip()),)).fetchone()
        # 不存在、用过了、过期了给同一句话：不让人靠报错去试哪些码是真的
        if not _invite_open(row, now):
            raise AccountError("邀请码不对，或者已经用过、过期了")
        digest = _digest(password)          # 慢：码对了才算，而且要在第一次写（拿写锁）之前
        try:
            uid = con.execute("INSERT INTO users (name, is_owner, created) VALUES (?, 0, ?)",
                              (name, now)).lastrowid
        except sqlite3.IntegrityError:
            raise AccountError("这个用户名已经有人用了") from None
        _save_password(con, uid, digest)
        _use_invite(con, _hash(invite.strip()), name, now)
        return uid, _issue(con, uid, confirmed=True)


def login(name: str, password: str, *, ip: str = "", now: float | None = None,
          path: Path | None = None) -> tuple[dict, str]:
    """密码登录，返回 (用户, 新发的明文 token)。每登录一次发一个 token（一台设备一个）。

    用户名不存在和密码不对给同一句话。同一个来源（ip）对同一个用户名连错 MAX_FAILURES 次，
    这个来源锁 LOCK_SECONDS —— 别的来源不受影响，本人照常能登录。另有一道兜底：一个用户名在
    NAME_WINDOW 里不分来源总共错了 NAME_MAX_FAILURES 次，所有来源都先停到这一窗结束（防换着
    IP 试密码）。锁着的时候连密码都不验（不给继续试的机会）。

    先记一次失败并提交，再去算摘要，验对了再撤掉：算摘要要 0.2 秒，验完才记的话，同时来的几十个
    请求读到的都是同一个旧次数，全能验、只记一次。算摘要时不拿着写锁。"""
    now = time.time() if now is None else now
    name = normalize_name(name)
    with connect(path) as con:
        con.execute("BEGIN IMMEDIATE")
        fail = con.execute("SELECT count, last FROM login_fails WHERE name = ? AND ip = ?",
                           (name, ip)).fetchone()
        if fail and fail["count"] >= MAX_FAILURES and now - fail["last"] < LOCK_SECONDS:
            wait = int((LOCK_SECONDS - (now - fail["last"])) // 60) + 1
            raise AccountError(f"密码连错太多次，{wait} 分钟后再试", locked=True)
        total = con.execute("SELECT count, first FROM login_fails WHERE name = ? AND ip = ?",
                            (name, ANY_IP)).fetchone()
        if total and now - total["first"] >= NAME_WINDOW:
            total = None                # 这一窗过了，重新数
        if total and total["count"] >= NAME_MAX_FAILURES:
            wait = int((NAME_WINDOW - (now - total["first"])) // 60) + 1
            raise AccountError(f"这个账号被试了太多次密码，{wait} 分钟后再试", locked=True)
        # 锁过期后重新从 1 数
        count = 1 if not fail or now - fail["last"] >= LOCK_SECONDS else fail["count"] + 1
        upsert = ("INSERT INTO login_fails (name, ip, count, first, last) VALUES (?, ?, ?, ?, ?) "
                  "ON CONFLICT (name, ip) DO UPDATE SET count = excluded.count, "
                  "first = excluded.first, last = excluded.last")
        con.execute(upsert, (name, ip, count, now, now))
        con.execute(upsert, (name, ANY_IP, total["count"] + 1 if total else 1,
                             total["first"] if total else now, now))
        # 顺手清掉早就过期的行：拿一堆不存在的用户名来试的话，不让这张表一直长
        _purge_fails(con, now)
        con.commit()
        user = con.execute("SELECT id, name, is_owner FROM users WHERE name = ?",
                           (name,)).fetchone()
        try:
            ok = _password_ok(con, user["id"] if user is not None else -1, password)
        except ServerBusy:
            # 没排上不是输错：撤掉刚才记的那一次
            con.execute("UPDATE login_fails SET count = count - 1 WHERE name = ? AND ip IN (?, ?)",
                        (name, ip, ANY_IP))
            con.execute("DELETE FROM login_fails WHERE name = ? AND count <= 0", (name,))
            con.commit()
            raise
        if ok:
            _rehash_if_stale(con, user["id"], password)
            # 这个来源的清零；总数那一行只撤掉自己刚记的这次 —— 其余是别人试出来的，
            # 不因为本人登录成功就给他们续上额度
            con.execute("DELETE FROM login_fails WHERE name = ? AND ip = ?", (name, ip))
            con.execute("UPDATE login_fails SET count = count - 1 WHERE name = ? AND ip = ?",
                        (name, ANY_IP))
            con.execute("DELETE FROM login_fails WHERE name = ? AND ip = ? AND count <= 0",
                        (name, ANY_IP))
            if _disabled(con, user["id"]):
                # 密码对了才说：不让没密码的人试出哪个账号被停用了
                con.commit()
                raise AccountError(DISABLED_MSG, code="account_disabled")
            return ({"id": user["id"], "name": user["name"], "is_owner": bool(user["is_owner"])},
                    _issue(con, user["id"], confirmed=True))
        raise AccountError("用户名或密码不对")


def has_password(uid: int, *, path: Path | None = None) -> bool:
    with connect(path) as con:
        return con.execute("SELECT 1 FROM credentials WHERE user_id = ?", (uid,)).fetchone() is not None


def change_password(uid: int, old: str | None, new: str, *, keep_token: str | None = None,
                    google_sub: str | None = None, path: Path | None = None) -> bool:
    """改密码，并作废这个用户别的 token（别的设备要重新登录）；keep_token 是当前这台的。
    返回有没有摘掉分不清是哪台的老推送登记（和 revoke_other_sessions 一样，为真时 app 把
    本机重新登记一次）。

    用 Google 注册、从没设过密码的人没有原密码：改成刚刚重新验证过的 Google 账号
    （google_sub，接口层验过 ID token）当凭据，设第一个密码。"""
    check_password(new)
    with connect(path) as con:
        if not _reauth_ok(con, uid, old, google_sub):
            raise AccountError("原密码不对")
        _set_password(con, uid, new)
        con.execute("DELETE FROM tokens WHERE user_id = ? AND token_hash != ?",
                    (uid, _hash(keep_token) if keep_token else ""))
        return _drop_devices_after_revoke(con, uid)


def set_password(name: str, password: str, *, path: Path | None = None) -> None:
    """命令行用：给已有用户设 / 重设密码。"""
    check_password(password)
    with connect(path) as con:
        row = con.execute("SELECT id FROM users WHERE name = ?", (normalize_name(name),)).fetchone()
        if row is None:
            raise ValueError(f"没有用户 {name}")
        _set_password(con, row["id"], password)
        _clear_failures(con, normalize_name(name))


def new_reset_code(uid: int, *, now: float | None = None, path: Path | None = None) -> str:
    """给这个人生成一个重置密码的一次性码（明文只返回这一次），之前没用的作废。
    RESET_MINUTES 分钟内有效。"""
    now = time.time() if now is None else now
    with connect(path) as con:
        if con.execute("SELECT 1 FROM users WHERE id = ?", (uid,)).fetchone() is None:
            raise ValueError("没有这个用户")
        return _new_reset_code(con, uid, now)


def _new_reset_code(con, uid: int, now: float) -> str:
    code = "".join(secrets.choice(RESET_ALPHABET) for _ in range(8))
    con.execute(
        "INSERT INTO reset_codes (user_id, code_hash, created, failures) VALUES (?, ?, ?, 0) "
        "ON CONFLICT (user_id) DO UPDATE SET code_hash = excluded.code_hash, "
        "created = excluded.created, failures = 0", (uid, _hash(code), now))
    _clear_code_fails(con, uid)
    return code


def _find_user(con, login: str):
    """按用户名或邮箱（带 @ 的就当邮箱）找人，找不到返回 None。"""
    login = login.strip().lower()
    col = "email" if "@" in login else "name"
    return con.execute(f"SELECT id, name, is_owner FROM users WHERE {col} = ?",
                       (login,)).fetchone()


def _norm_code(code: str) -> str:
    """照着打的码：不分大小写，空格和横线忽略。"""
    return re.sub(r"[\s-]", "", code).upper()


def reset_password(name: str, code: str, password: str, *, ip: str = "", now: float | None = None,
                   path: Path | None = None) -> tuple[dict, str]:
    """凭重置码设新密码。成功后：码作废、这个人别的 token 全作废（丢的手机上那份也登不了）、
    连错锁定清零，返回 (用户, 新 token)。用户名不存在、没有码、码不对、过期了都给同一句话。

    邮箱和账号邮箱不同的 Google 绑定也解掉（返回里 google_removed 为真）：重置以后账号
    应该只剩本人能进。邮箱相同的留着，那就是本人的邮箱。"""
    now = time.time() if now is None else now
    check_password(password)
    bad = AccountError("用户名或重置码不对，或者重置码已过期（重新获取一个）")
    with connect(path) as con:
        key = f"reset:{name.strip().lower()}"
        _code_gate(con, key, ip, now, RESET_MAX_FAILURES)
        user = _find_user(con, name)
        row = con.execute("SELECT code_hash, created FROM reset_codes WHERE user_id = ?",
                          (user["id"] if user else -1,)).fetchone()
        if (row is None or now - row["created"] > RESET_MINUTES * 60
                or not hmac.compare_digest(_hash(_norm_code(code)), row["code_hash"])):
            raise bad
        uid = user["id"]
        _clear_code_fails(con, uid)
        con.commit()
        if _disabled(con, uid):
            # 码对了才说（和密码登录一样）。码留着：恢复以后还在有效期内的话接着能用
            raise AccountError(DISABLED_MSG, code="account_disabled")
        digest = _digest(password)
        # 码在这里用掉：同一个码两个请求同时到，只有一个能改
        if con.execute("DELETE FROM reset_codes WHERE user_id = ? AND code_hash = ?",
                       (uid, row["code_hash"])).rowcount != 1:
            raise bad
        _save_password(con, uid, digest)
        removed = con.execute(
            "DELETE FROM identities WHERE provider = 'google' AND user_id = ? AND lower(COALESCE(email, '')) "
            "IS NOT (SELECT email FROM users WHERE id = ?)", (uid, uid)).rowcount
        con.execute("DELETE FROM tokens WHERE user_id = ?", (uid,))
        # 本机换了新 token，app 登录后会自己重新登记推送
        _drop_devices_after_revoke(con, uid)
        _clear_failures(con, user["name"])
        return ({"id": uid, "name": user["name"], "is_owner": bool(user["is_owner"]),
                 "google_removed": removed > 0},
                _issue(con, uid, confirmed=True))


def _reauth_ok(con, uid: int, password: str | None, google_sub: str | None) -> bool:
    """敏感操作前再确认一次是本人：有密码的验密码；没设过密码、绑了 Google 的，
    验刚刚重新登录拿到的 Google 账号是不是绑在这个人身上。"""
    if con.execute("SELECT 1 FROM credentials WHERE user_id = ?", (uid,)).fetchone():
        return password is not None and _password_ok(con, uid, password)
    if google_sub:
        return con.execute("SELECT 1 FROM identities WHERE provider = 'google' AND subject = ? "
                           "AND user_id = ?", (google_sub, uid)).fetchone() is not None
    return False


def reauth_exempt(uid: int, *, path: Path | None = None) -> bool:
    """既没设过密码、也没绑 Google 的账号（命令行建的、只用 token 登录）：没有东西可以拿来
    再确认一次，敏感操作对它不设这道关。给它设个密码（set-password）这道关就生效了。"""
    with connect(path) as con:
        return _reauth_exempt(con, uid)


def _reauth_exempt(con, uid: int) -> bool:
    return (con.execute("SELECT 1 FROM credentials WHERE user_id = ?", (uid,)).fetchone() is None
            and con.execute("SELECT 1 FROM identities WHERE provider = 'google' AND user_id = ?",
                            (uid,)).fetchone() is None)


def require_reauth(uid: int, password: str | None, google_sub: str | None = None, *,
                   path: Path | None = None) -> None:
    """换绑 / 解绑邮箱和 Google 之前再确认一次是本人。只拿着登录 token 不够：这几样改了以后
    能走「忘记密码」把号拿走，等于绕过了改密码要原密码那道关。

    有密码的验密码；没密码、绑了 Google 的验刚重新登录拿到的 Google 账号（google_sub）。
    没给凭据抛 code=reauth_required，给了不对抛 code=reauth_failed。"""
    with connect(path) as con:
        if _reauth_exempt(con, uid):
            return
        has_pw = con.execute("SELECT 1 FROM credentials WHERE user_id = ?", (uid,)).fetchone()
        if has_pw and password is None:
            raise AccountError("要先输入密码，确认是你本人", code="reauth_required")
        if not has_pw and not google_sub:
            raise AccountError("要先用 Google 重新登录一次，确认是你本人", code="reauth_required")
        if not _reauth_ok(con, uid, password, google_sub):
            raise AccountError("密码不对" if has_pw else "这不是绑在这个账号上的 Google 账号",
                               code="reauth_failed")


def google_subject(uid: int, *, path: Path | None = None) -> str | None:
    """这个人现在绑着的 Google 账号编号；没绑是 None。"""
    with connect(path) as con:
        r = con.execute("SELECT subject FROM identities WHERE provider = 'google' AND user_id = ?",
                        (uid,)).fetchone()
        return r["subject"] if r else None


def get_email(uid: int, *, path: Path | None = None) -> str | None:
    """这个人绑定的（验证过的）邮箱；没绑是 None。"""
    with connect(path) as con:
        r = con.execute("SELECT email FROM users WHERE id = ?", (uid,)).fetchone()
        return r["email"] if r else None


def delete_account(uid: int, password: str | None, *, google_sub: str | None = None,
                   path: Path | None = None) -> None:
    """删号：用户、token、名单、价值区、设备、通知设置、推送记账全部删掉（外键级联）。
    要再输一次密码（Google 注册、没密码的人改为重新用 Google 确认一次）。
    既没密码又没绑 Google 的账号（命令行建的）不能在 app 里删，用命令行。"""
    with connect(path) as con:
        if not _reauth_ok(con, uid, password, google_sub):
            raise AccountError("密码不对")
        _delete_user(con, uid)


# --------------------------------------------------------------------------
# Google 登录、绑定邮箱、邮件找回密码
# --------------------------------------------------------------------------

EMAIL_CODE_MINUTES = 30     # 绑定邮箱验证码的有效期
EMAIL_CODE_MAX_FAILURES = 5
SIGNUP_MAX_FAILURES = 20    # 注册验证码只有 6 位：每个来源 5 次之外，总共错这么多次就作废
RESEND_SECONDS = 60         # 同一个人两封验证 / 找回邮件至少隔这么久
_EMAIL_RE = re.compile(r"^[^@\s]{1,64}@[^@\s]+\.[^@\s]{2,}$")


def normalize_email(email: str) -> str:
    email = email.strip().lower()
    if len(email) > 254 or not _EMAIL_RE.match(email):
        raise AccountError("邮箱格式不对")
    return email


def _user_row(con, uid: int) -> dict:
    r = con.execute("SELECT id, name, is_owner FROM users WHERE id = ?", (uid,)).fetchone()
    return {"id": r["id"], "name": r["name"], "is_owner": bool(r["is_owner"])}


def _claim_email(con, uid: int, email: str | None) -> None:
    """Google 验证过的邮箱顺手记成这个人的邮箱：他还没有、也没被别人占着时才记。"""
    if not email:
        return
    if con.execute("SELECT 1 FROM users WHERE email = ?", (email,)).fetchone():
        return
    con.execute("UPDATE users SET email = ? WHERE id = ? AND email IS NULL", (email, uid))


def google_login(sub: str, email: str | None, *, path: Path | None = None
                 ) -> tuple[dict, str] | None:
    """用 Google 账号登录。sub 是 Google 的账号编号（接口层已验过 ID token），email 只在
    Google 说验证过时才传。返回 (用户, 新 token)；这个 Google 账号还没对应到任何人返回 None。

    对应规则：先找绑定过的；没绑过但邮箱和某人验证过的邮箱一样，就当是他本人，顺手绑上
    （两边都验证过这个邮箱归他），返回的用户里 google_linked 为真，由接口层发通知。
    他解绑过 Google、或者已经绑着另一个，就不自动绑：让他先用原来的方式登录再绑。"""
    linked = False
    with connect(path) as con:
        row = con.execute("SELECT user_id FROM identities WHERE provider = 'google' AND subject = ?",
                          (sub,)).fetchone()
        if row is None and email:
            u = con.execute("SELECT id, disabled, google_auto, EXISTS (SELECT 1 FROM identities i WHERE "
                            "i.provider = 'google' AND i.user_id = users.id AND i.subject != ?) AS other "
                            "FROM users WHERE email = ?", (sub, email)).fetchone()
            if u is not None and u["disabled"]:
                raise AccountError(DISABLED_MSG, code="account_disabled")
            if u is not None and (u["other"] or not u["google_auto"]):
                raise AccountError("用这个邮箱的账号没有绑这个 Google：先用原来的方式登录，"
                                   "再到「设置 → 登录方式」里绑定")
            if u is not None:
                # 同一个 Google 账号两个请求同时进来（连点两下）时，另一个可能刚插过：
                # 冲突就跳过，再读一次以落库的那行为准
                linked = con.execute(
                    "INSERT INTO identities (provider, subject, user_id, email, created) "
                    "VALUES ('google', ?, ?, ?, ?) ON CONFLICT DO NOTHING",
                    (sub, u["id"], email, time.time())).rowcount == 1
                row = con.execute("SELECT user_id FROM identities WHERE provider = 'google' "
                                  "AND subject = ?", (sub,)).fetchone()
        if row is None:
            return None
        if _disabled(con, row["user_id"]):
            raise AccountError(DISABLED_MSG, code="account_disabled")
        return ({**_user_row(con, row["user_id"]), "google_linked": linked},
                _issue(con, row["user_id"], confirmed=True))


def google_register(invite: str, name: str, sub: str, email: str | None, *,
                    now: float | None = None, path: Path | None = None) -> tuple[int, str]:
    """第一次用 Google 登录的新人：凭邀请码开号，不设密码，绑上这个 Google 账号。"""
    now = time.time() if now is None else now
    name = normalize_name(name)
    if not _NAME_RE.match(name):
        raise AccountError("用户名要 3–32 位，只能用字母、数字和 . _ -，以字母或数字开头")
    with connect(path) as con:
        if con.execute("SELECT 1 FROM identities WHERE provider = 'google' AND subject = ?",
                       (sub,)).fetchone():
            raise AccountError("这个 Google 账号已经注册过了，直接登录就行")
        row = con.execute("SELECT created, used_by, permanent FROM invites WHERE code_hash = ?",
                          (_hash(invite.strip()),)).fetchone()
        if not _invite_open(row, now):
            raise AccountError("邀请码不对，或者已经用过、过期了")
        try:
            uid = con.execute("INSERT INTO users (name, is_owner, created) VALUES (?, 0, ?)",
                              (name, now)).lastrowid
        except sqlite3.IntegrityError:
            raise AccountError("这个用户名已经有人用了") from None
        con.execute("INSERT INTO identities (provider, subject, user_id, email, created) "
                    "VALUES ('google', ?, ?, ?, ?)", (sub, uid, email, now))
        _claim_email(con, uid, email)
        _use_invite(con, _hash(invite.strip()), name, now)
        return uid, _issue(con, uid, confirmed=True)


def link_google(uid: int, sub: str, email: str | None, *, path: Path | None = None) -> None:
    """已登录的人把 Google 账号绑上来（之后可以一点就登录）。一个人只绑一个 Google 账号。"""
    with connect(path) as con:
        row = con.execute("SELECT user_id FROM identities WHERE provider = 'google' AND subject = ?",
                          (sub,)).fetchone()
        if row is not None and row["user_id"] != uid:
            raise AccountError("这个 Google 账号已经绑在别的用户上了")
        con.execute("DELETE FROM identities WHERE provider = 'google' AND user_id = ?", (uid,))
        con.execute("INSERT INTO identities (provider, subject, user_id, email, created) "
                    "VALUES ('google', ?, ?, ?, ?)", (sub, uid, email, time.time()))
        _claim_email(con, uid, email)


def unlink_google(uid: int, *, path: Path | None = None) -> None:
    """解绑 Google。没设过密码的人解绑了就再也登不进来，所以要先设密码。"""
    with connect(path) as con:
        if not con.execute("SELECT 1 FROM credentials WHERE user_id = ?", (uid,)).fetchone():
            raise AccountError("你还没设密码，解绑后就登录不了：先在「改密码」里设一个")
        con.execute("DELETE FROM identities WHERE provider = 'google' AND user_id = ?", (uid,))
        con.execute("UPDATE users SET google_auto = 0 WHERE id = ?", (uid,))


def account_info(uid: int, *, path: Path | None = None) -> dict:
    """设置页要的：有没有密码、绑定的邮箱、绑定的 Google 账号的邮箱。"""
    with connect(path) as con:
        u = con.execute("SELECT email FROM users WHERE id = ?", (uid,)).fetchone()
        g = con.execute("SELECT email FROM identities WHERE provider = 'google' AND user_id = ?",
                        (uid,)).fetchone()
        has_pw = con.execute("SELECT 1 FROM credentials WHERE user_id = ?", (uid,)).fetchone()
        return {"has_password": has_pw is not None, "email": u["email"] if u else None,
                "google": (g["email"] or "已绑定") if g else None}


def start_email_verify(uid: int, email: str, *, now: float | None = None,
                       path: Path | None = None) -> tuple[str, str]:
    """要绑这个邮箱：生成 6 位验证码，返回 (规范化的邮箱, 明文码)，由接口层发邮件。"""
    now = time.time() if now is None else now
    email = normalize_email(email)
    code = _email_code()
    with connect(path) as con:
        # 先拿写锁再查「刚发过没有」：不然两个并发请求都能过检查，各发一封、前一封的码作废
        con.execute("BEGIN IMMEDIATE")
        if con.execute("SELECT 1 FROM users WHERE email = ? AND id != ?", (email, uid)).fetchone():
            raise AccountError("这个邮箱已经绑在别的账号上了")
        prev = con.execute("SELECT created FROM email_codes WHERE user_id = ?", (uid,)).fetchone()
        if prev and now - prev["created"] < RESEND_SECONDS:
            raise AccountError(f"刚发过，{int(RESEND_SECONDS - (now - prev['created'])) + 1} 秒后再试")
        con.execute(
            "INSERT INTO email_codes (user_id, email, code_hash, created, failures) "
            "VALUES (?, ?, ?, ?, 0) ON CONFLICT (user_id) DO UPDATE SET email = excluded.email, "
            "code_hash = excluded.code_hash, created = excluded.created, failures = 0",
            (uid, email, _hash(code), now))
    return email, code


def drop_email_code(uid: int, code: str, *, path: Path | None = None) -> None:
    """验证邮件没发出去：撤掉这个码，让他马上能重试（同 drop_signup）。"""
    with connect(path) as con:
        con.execute("DELETE FROM email_codes WHERE user_id = ? AND code_hash = ?", (uid, _hash(code)))


def confirm_email(uid: int, code: str, *, now: float | None = None,
                  path: Path | None = None) -> str:
    """填验证码：对了就把邮箱记到这个人名下，返回邮箱。错 EMAIL_CODE_MAX_FAILURES 次码作废。"""
    now = time.time() if now is None else now
    bad = AccountError("验证码不对或已过期")
    with connect(path) as con:
        row = con.execute("SELECT * FROM email_codes WHERE user_id = ?", (uid,)).fetchone()
        if row is None or now - row["created"] > EMAIL_CODE_MINUTES * 60:
            raise bad
        if not hmac.compare_digest(_hash(re.sub(r"\s", "", code)), row["code_hash"]):
            if row["failures"] + 1 >= EMAIL_CODE_MAX_FAILURES:
                con.execute("DELETE FROM email_codes WHERE user_id = ?", (uid,))
            else:
                con.execute("UPDATE email_codes SET failures = failures + 1 WHERE user_id = ?",
                            (uid,))
            con.commit()
            raise bad
        try:
            con.execute("UPDATE users SET email = ? WHERE id = ?", (row["email"], uid))
        except sqlite3.IntegrityError:          # 发码之后被别人抢先绑了
            raise AccountError("这个邮箱已经绑在别的账号上了") from None
        con.execute("DELETE FROM email_codes WHERE user_id = ?", (uid,))
        # 发到旧邮箱的重置码不能再用
        con.execute("DELETE FROM reset_codes WHERE user_id = ?", (uid,))
        return row["email"]


def _email_code() -> str:
    return "".join(secrets.choice("0123456789") for _ in range(6))


def start_signup(invite: str, name: str, password: str, email: str, *, now: float | None = None,
                 path: Path | None = None) -> tuple[str, str]:
    """邮箱注册第一步：查邀请码、用户名、邮箱都能用，把注册信息存进 signups（还不开号、
    不用掉邀请码），返回 (规范化的邮箱, 6 位明文验证码)，由接口层发到这个邮箱。
    同一个邮箱 RESEND_SECONDS 内只发一次；重发时用新填的用户名和密码覆盖上一次的。"""
    now = time.time() if now is None else now
    name = normalize_name(name)
    check_new_account(name, password)
    email = normalize_email(email)
    code = _email_code()
    salt = secrets.token_bytes(16)
    pw_hash = _scrypt(password, salt, KDF)      # 慢，放在拿写锁之前算
    invite_hash = _hash(invite.strip())
    with connect(path) as con:
        con.execute("BEGIN IMMEDIATE")
        con.execute("DELETE FROM signups WHERE created < ?", (now - EMAIL_CODE_MINUTES * 60,))
        row = con.execute("SELECT created, used_by, permanent FROM invites WHERE code_hash = ?",
                          (invite_hash,)).fetchone()
        if not _invite_open(row, now):
            raise AccountError("邀请码不对，或者已经用过、过期了")
        if con.execute("SELECT 1 FROM users WHERE name = ?", (name,)).fetchone():
            raise AccountError("这个用户名已经有人用了")
        if con.execute("SELECT 1 FROM users WHERE email = ?", (email,)).fetchone():
            raise AccountError("这个邮箱已经注册过了：直接登录，忘了密码可以用邮箱找回")
        prev = con.execute("SELECT created FROM signups WHERE email = ?", (email,)).fetchone()
        if prev and now - prev["created"] < RESEND_SECONDS:
            raise AccountError(f"刚发过，{int(RESEND_SECONDS - (now - prev['created'])) + 1} 秒后再试")
        con.execute(
            "INSERT INTO signups (email, name, invite_hash, salt, hash, code_hash, created, failures, "
            "kdf) VALUES (?, ?, ?, ?, ?, ?, ?, 0, ?) ON CONFLICT (email) DO UPDATE SET "
            "name = excluded.name, invite_hash = excluded.invite_hash, salt = excluded.salt, "
            "hash = excluded.hash, code_hash = excluded.code_hash, created = excluded.created, "
            "failures = 0, kdf = excluded.kdf",
            (email, name, invite_hash, salt, pw_hash, _hash(code), now, KDF))
        _clear_failures(con, f"signup:{email}")
    return email, code


def drop_signup(email: str, code: str, *, path: Path | None = None) -> None:
    """验证邮件没发出去：把这条撤掉，让对方马上能重试（不用等 RESEND_SECONDS）。
    只删还是这个码的那条：发信卡了很久的话，同一个邮箱可能已经重发过，新的那条不能删。"""
    with connect(path) as con:
        con.execute("DELETE FROM signups WHERE email = ? AND code_hash = ?", (email, _hash(code)))


def confirm_signup(email: str, code: str, *, ip: str = "", now: float | None = None,
                   path: Path | None = None) -> tuple[dict, str]:
    """邮箱注册第二步：验证码对了才开号（邮箱记成已验证）、用掉邀请码，返回 (用户, token)。
    同一个来源错 EMAIL_CODE_MAX_FAILURES 次先停这个来源；总共错 SIGNUP_MAX_FAILURES 次这次注册
    作废，要从头再来。"""
    now = time.time() if now is None else now
    bad = AccountError("验证码不对或已过期")
    try:
        email = normalize_email(email)
    except AccountError:
        raise bad from None
    with connect(path) as con:
        _code_gate(con, f"signup:{email}", ip, now, EMAIL_CODE_MAX_FAILURES)
        con.execute("BEGIN IMMEDIATE")
        row = con.execute("SELECT * FROM signups WHERE email = ?", (email,)).fetchone()
        if row is None or now - row["created"] > EMAIL_CODE_MINUTES * 60:
            raise bad
        if not hmac.compare_digest(_hash(re.sub(r"\s", "", code)), row["code_hash"]):
            if row["failures"] + 1 >= SIGNUP_MAX_FAILURES:
                con.execute("DELETE FROM signups WHERE email = ?", (email,))
            else:
                con.execute("UPDATE signups SET failures = failures + 1 WHERE email = ?", (email,))
            con.commit()
            raise bad

        def give_up(msg: str):
            # 码是对的，但开不了号：这条留着也没用，删掉让对方从头填
            con.execute("DELETE FROM signups WHERE email = ?", (email,))
            _clear_failures(con, f"signup:{email}")
            con.commit()
            return AccountError(msg)

        inv = con.execute("SELECT created, used_by, permanent FROM invites WHERE code_hash = ?",
                          (row["invite_hash"],)).fetchone()
        if not _invite_open(inv, now):
            raise give_up("邀请码在这期间被用掉或过期了，找发码的人要个新的")
        if con.execute("SELECT 1 FROM users WHERE name = ?", (row["name"],)).fetchone():
            raise give_up("这个用户名刚被别人注册了，回去换一个")
        if con.execute("SELECT 1 FROM users WHERE email = ?", (email,)).fetchone():
            raise give_up("这个邮箱已经注册过了：直接登录，忘了密码可以用邮箱找回")
        uid = con.execute("INSERT INTO users (name, is_owner, created, email) VALUES (?, 0, ?, ?)",
                          (row["name"], now, email)).lastrowid
        # kdf 照抄 signups 里记的：不写就落成列默认的 KDF_LEGACY，新参数算的摘要永远验不对；
        # 升级前开始注册的那几条是老参数算的，也不能一律写 KDF
        con.execute("INSERT INTO credentials (user_id, salt, hash, updated, kdf) "
                    "VALUES (?, ?, ?, ?, ?)", (uid, row["salt"], row["hash"], now, row["kdf"]))
        _use_invite(con, row["invite_hash"], row["name"], now)
        con.execute("DELETE FROM signups WHERE email = ?", (email,))
        _clear_failures(con, f"signup:{email}")
        return _user_row(con, uid), _issue(con, uid)


def remove_email(uid: int, *, path: Path | None = None) -> None:
    with connect(path) as con:
        con.execute("UPDATE users SET email = NULL WHERE id = ?", (uid,))
        con.execute("DELETE FROM email_codes WHERE user_id = ?", (uid,))
        con.execute("DELETE FROM reset_codes WHERE user_id = ?", (uid,))


def start_email_reset(login: str, *, now: float | None = None,
                      path: Path | None = None) -> tuple[str, str, str] | None:
    """忘记密码：按用户名或邮箱找人，他绑过邮箱就生成重置码，返回 (邮箱, 用户名, 明文码)，
    由接口层发邮件；之后照旧走 reset_password。找不到人、没绑邮箱、离上一封不到
    RESEND_SECONDS 都返回 None —— 接口层对外一律说「如果有，已发出」，不让人试出谁有账号。"""
    now = time.time() if now is None else now
    with connect(path) as con:
        # 查「刚发过没有」和换新码在同一个拿了写锁的事务里：并发的两个请求只有一个能发信
        con.execute("BEGIN IMMEDIATE")
        user = _find_user(con, login)
        if user is None or _disabled(con, user["id"]):
            return None
        email = con.execute("SELECT email FROM users WHERE id = ?", (user["id"],)).fetchone()["email"]
        if not email:
            return None
        prev = con.execute("SELECT created FROM reset_codes WHERE user_id = ?",
                           (user["id"],)).fetchone()
        if prev and now - prev["created"] < RESEND_SECONDS:
            return None
        return email, user["name"], _new_reset_code(con, user["id"], now)


def _issue(con, uid: int, *, confirmed: bool = False) -> str:
    """发一个 token。confirmed：这个 token 是刚验过密码 / Google / 重置码换来的，
    算「刚确认过是本人」（见 reauth_fresh）；命令行发的不算。"""
    token = secrets.token_urlsafe(32)
    now = time.time()
    con.execute("INSERT INTO tokens (token_hash, user_id, created, last_used, reauth_at) "
                "VALUES (?, ?, ?, ?, ?)", (_hash(token), uid, now, now, now if confirmed else None))
    return token


def user_for_token(token: str, *, now: float | None = None,
                   path: Path | None = None) -> dict | None:
    """token 对应的用户；不存在或闲置超过 token_idle_days() 天返回 None（过期的顺手删掉）。
    用一次就刷新 last_used（一小时最多写一次）。"""
    if not token:
        return None
    now = time.time() if now is None else now
    idle = token_idle_days() * 86400
    th = _hash(token)
    with connect(path) as con:
        row = con.execute(
            "SELECT u.id, u.name, u.is_owner, u.disabled, t.last_used FROM tokens t "
            "JOIN users u ON u.id = t.user_id WHERE t.token_hash = ?", (th,)).fetchone()
        if row is None or row["disabled"]:
            # 停用时 token 已经全删了；这里再挡一道，防的是停用以后又从别的路发出来的
            return None
        last = row["last_used"]
        if last is None:
            # 没记过（例如老版本迁移到一半）：当作刚用过，不当作 1970 年用过——那样所有人都被踢出去
            con.execute("UPDATE tokens SET last_used = ? WHERE token_hash = ?", (now, th))
        elif idle and now - last > idle:
            con.execute("DELETE FROM devices WHERE session = ?", (th,))
            con.execute("DELETE FROM tokens WHERE token_hash = ?", (th,))
            return None
        elif now - last > TOKEN_TOUCH_SECONDS:
            con.execute("UPDATE tokens SET last_used = ? WHERE token_hash = ?", (now, th))
    return {"id": row["id"], "name": row["name"], "is_owner": bool(row["is_owner"])}


def _purge_idle(con, now: float) -> None:
    """删掉已经闲置过期的 token，和它报上来的推送登记（登录没了就不该再收通知）。
    user_for_token 只在 token 被用到时才删，没人用的会一直留着。"""
    idle = token_idle_days() * 86400
    old = ("FROM tokens WHERE last_used < ?", (now - idle,))
    if idle and con.execute(f"SELECT 1 {old[0]} LIMIT 1", old[1]).fetchone():
        con.execute(f"DELETE FROM devices WHERE session IN (SELECT token_hash {old[0]})", old[1])
        con.execute(f"DELETE {old[0]}", old[1])


def list_users(*, now: float | None = None, path: Path | None = None) -> list[dict]:
    """全部用户。tokens / last_seen 只算还有效的 token（先清掉过期的）。"""
    with connect(path) as con:
        _purge_idle(con, time.time() if now is None else now)
        return [dict(r) for r in con.execute(
            "SELECT u.id, u.name, u.is_owner, u.created, u.disabled, "
            "(SELECT COUNT(*) FROM tokens t WHERE t.user_id = u.id) AS tokens, "
            "(SELECT MAX(t.last_used) FROM tokens t WHERE t.user_id = u.id) AS last_seen, "
            "(SELECT COUNT(*) FROM devices d WHERE d.user_id = u.id) AS devices, "
            "EXISTS (SELECT 1 FROM credentials c WHERE c.user_id = u.id) AS has_password "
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


def watched_tickers(limit: int, *, path: Path | None = None) -> list[str]:
    """所有用户自己的名单里出现过的代码，看的人多的在前。给 scanner 用。"""
    with connect(path) as con:
        rows = con.execute("SELECT ticker FROM watchlist GROUP BY ticker "
                           "ORDER BY COUNT(*) DESC, ticker LIMIT ?", (limit,)).fetchall()
    return [r["ticker"] for r in rows]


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

def add_device(uid: int, token: str, platform: str, fcm: str | None = None, *,
               session: str | None = None, path: Path | None = None) -> int:
    """登记一台设备（已存在就更新，换了用户就换人），返回这个用户现在有几台。
    fcm 每次登记都整个换掉：旧版 app 不报，就清掉，回到只走 Expo。
    Firebase 设备号认的是手机上这次安装，不认账号：别的用户名下还挂着同一个号（换账号登录、
    旧行没删），就从那边摘掉，免得把别人的通知直发到这台手机。
    session 是报这条登记的登录 token（明文，这里只存摘要）：那个登录被单独作废时，这条跟着摘掉。"""
    sess = _hash(session) if session else None
    with connect(path) as con:
        if fcm:
            con.execute("UPDATE devices SET fcm = NULL WHERE fcm = ? AND user_id != ?", (fcm, uid))
        con.execute(
            "INSERT INTO devices (token, user_id, platform, updated, fcm, session) "
            "VALUES (?, ?, ?, ?, ?, ?) "
            "ON CONFLICT (token) DO UPDATE SET user_id = excluded.user_id, "
            "platform = excluded.platform, updated = excluded.updated, fcm = excluded.fcm, "
            "session = excluded.session",
            (token, uid, platform, time.time(), fcm, sess))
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
            "SELECT token, platform, fcm FROM devices WHERE user_id = ? ORDER BY updated", (uid,))]


def clear_fcm(fcm: str, *, path: Path | None = None) -> int:
    """Firebase 说这个设备号失效了：清掉它，这台设备回到只走 Expo（Expo 那边失效会另外删）。"""
    with connect(path) as con:
        return con.execute("UPDATE devices SET fcm = NULL WHERE fcm = ?", (fcm,)).rowcount


def users_with_devices(*, path: Path | None = None) -> list[dict]:
    """推送每一轮从这里拿名单。先清掉闲置过期的登录：很久没打开的旧手机不再收这个账号的通知。"""
    with connect(path) as con:
        _purge_idle(con, time.time())
        rows = con.execute(
            "SELECT u.id, u.name, u.is_owner FROM users u "
            "WHERE EXISTS (SELECT 1 FROM devices d WHERE d.user_id = u.id) ORDER BY u.id").fetchall()
    return [{"id": r["id"], "name": r["name"], "is_owner": bool(r["is_owner"])} for r in rows]


def _prefs(con, uid: int) -> dict[str, bool]:
    row = con.execute(f"SELECT {', '.join(PREF_KEYS)} FROM notify_prefs "
                      "WHERE user_id = ?", (uid,)).fetchone()
    return {k: bool(row[k]) for k in PREF_KEYS} if row else dict(PREF_DEFAULTS)


def get_prefs(uid: int, *, path: Path | None = None) -> dict[str, bool]:
    with connect(path) as con:
        return _prefs(con, uid)


def set_prefs(uid: int, changes: dict[str, bool], *, path: Path | None = None) -> dict[str, bool]:
    """只改给了的那几项，其余保持。"""
    with connect(path) as con:
        con.execute("BEGIN IMMEDIATE")          # 读和写在一个写事务里：两个开关几乎同时改也各算各的
        was = _prefs(con, uid)
        prefs = {**was, **{k: bool(v) for k, v in changes.items() if k in PREF_KEYS and v is not None}}
        if prefs["zone_live"] and not was["zone_live"]:
            # 关着的时候没人更新位置：重新打开时从头记，不拿关掉之前的位置来比
            con.execute("DELETE FROM zone_live WHERE user_id = ?", (uid,))
        con.execute(
            f"INSERT INTO notify_prefs (user_id, {', '.join(PREF_KEYS)}) "
            f"VALUES (?, {', '.join('?' * len(PREF_KEYS))}) ON CONFLICT (user_id) DO UPDATE SET "
            + ", ".join(f"{k} = excluded.{k}" for k in PREF_KEYS),
            (uid, *(int(prefs[k]) for k in PREF_KEYS)))
    return prefs


# --------------------------------------------------------------------------
# 财报速看的待发通知（谁该收、怎么发在 mobile_earnings.py）
# --------------------------------------------------------------------------

def queue_briefs(accession: str, uids: list[int], now: float, *, path: Path | None = None) -> int:
    """给这些用户各排一条。同一份速报对同一个人只排一次（重新抽取不会再推一遍）。返回新排了几条。"""
    with connect(path) as con:
        cur = con.executemany(
            "INSERT OR IGNORE INTO brief_outbox (user_id, accession, created) VALUES (?, ?, ?)",
            [(uid, accession, now) for uid in uids])
        return cur.rowcount


def pending_briefs(*, path: Path | None = None) -> list[dict]:
    with connect(path) as con:
        rows = con.execute(
            "SELECT b.user_id, b.accession, b.created, u.name, u.is_owner FROM brief_outbox b "
            "JOIN users u ON u.id = b.user_id WHERE b.sent IS NULL "
            "ORDER BY b.created, b.user_id").fetchall()
    return [{"accession": r["accession"], "created": r["created"],
             "user": {"id": r["user_id"], "name": r["name"], "is_owner": bool(r["is_owner"])}}
            for r in rows]


def drop_brief(uid: int, accession: str, *, path: Path | None = None) -> None:
    """发过了，或者不用发了。留着这一行，同一份不会再给这个人排一次（purge_briefs 过期清掉）。"""
    with connect(path) as con:
        con.execute("UPDATE brief_outbox SET sent = ? WHERE user_id = ? AND accession = ?",
                    (time.time(), uid, accession))


def purge_briefs(before: float, *, path: Path | None = None) -> int:
    """排了太久还没发出去的不发了（隔了一天的财报不算新闻，动态页里还看得到）；发过的也在这时清掉。"""
    with connect(path) as con:
        return con.execute("DELETE FROM brief_outbox WHERE created < ?", (before,)).rowcount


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
# 盘中提醒：价格提醒、zone_live 的记账、待发的（检查和发送在 mobile_alerts.py）
# --------------------------------------------------------------------------

class AlertError(ValueError):
    """价格提醒填得不对 / 超了上限。接口回 400，code 给 app 分辨。"""

    def __init__(self, msg: str, code: str | None = None):
        super().__init__(msg)
        self.code = code


def _alert_row(r) -> dict:
    return {"id": r["id"], "ticker": r["ticker"], "kind": r["kind"], "price": r["price"],
            "created": r["created"], "triggered_at": r["triggered_at"]}


def list_alerts(uid: int, *, path: Path | None = None) -> list[dict]:
    """这个人的价格提醒：还在等的在前（新建的在前），触发过的在后（刚触发的在前）。"""
    with connect(path) as con:
        return [_alert_row(r) for r in con.execute(
            "SELECT id, ticker, kind, price, created, triggered_at FROM price_alerts "
            "WHERE user_id = ? ORDER BY triggered_at IS NOT NULL, "
            "COALESCE(triggered_at, created) DESC, id DESC", (uid,))]


def add_alert(uid: int, ticker: str, kind: str, price: float, *, now: float | None = None,
              path: Path | None = None) -> dict:
    """加一条。ticker 的格式由调用方先验过。上限 MAX_ALERTS（触发过的也算）。"""
    if kind not in ALERT_KINDS:
        raise AlertError("kind 只能是 above（涨到）或 below（跌到）")
    try:
        price = round(float(price), 4)
    except (TypeError, ValueError, OverflowError):
        raise AlertError("价格要是一个正数") from None
    if not 0 < price <= ALERT_PRICE_MAX:        # NaN 两头都不满足，也落在这里
        raise AlertError("价格要是一个正数")
    with connect(path) as con:
        con.execute("BEGIN IMMEDIATE")          # 数条数和插入在一个写事务里：连点两下不会超上限
        if con.execute("SELECT COUNT(*) FROM price_alerts WHERE user_id = ?",
                       (uid,)).fetchone()[0] >= MAX_ALERTS:
            raise AlertError(f"最多 {MAX_ALERTS} 条价格提醒：先删掉几条用不着的", code="alert_limit")
        if con.execute("SELECT 1 FROM price_alerts WHERE user_id = ? AND ticker = ? AND kind = ? "
                       "AND price = ? AND triggered_at IS NULL", (uid, ticker, kind, price)).fetchone():
            raise AlertError("已经有一条一样的提醒了", code="alert_duplicate")
        aid = con.execute(
            "INSERT INTO price_alerts (user_id, ticker, kind, price, created) VALUES (?, ?, ?, ?, ?)",
            (uid, ticker, kind, price, time.time() if now is None else now)).lastrowid
        return _alert_row(con.execute("SELECT * FROM price_alerts WHERE id = ?", (aid,)).fetchone())


def delete_alert(uid: int, aid: int, *, path: Path | None = None) -> bool:
    with connect(path) as con:
        return con.execute("DELETE FROM price_alerts WHERE id = ? AND user_id = ?",
                           (aid, uid)).rowcount > 0


def rearm_alert(uid: int, aid: int, *, path: Path | None = None) -> bool:
    """触发过的重新打开，接着等；时间也算成现在重新设的（拆股提醒靠它判断价格是拆股前还是后填的）。
    本来就在等的不动。没有这一条返回 False；已经有一条一样的在等就拒绝（和新建一个口径）。"""
    with connect(path) as con:
        con.execute("BEGIN IMMEDIATE")
        if con.execute("SELECT 1 FROM price_alerts a JOIN price_alerts b ON b.user_id = a.user_id "
                       "AND b.ticker = a.ticker AND b.kind = a.kind AND b.price = a.price AND b.id != a.id "
                       "AND b.triggered_at IS NULL WHERE a.id = ? AND a.user_id = ? "
                       "AND a.triggered_at IS NOT NULL", (aid, uid)).fetchone():
            raise AlertError("已经有一条一样的提醒在等了", code="alert_duplicate")
        return con.execute(
            "UPDATE price_alerts SET created = CASE WHEN triggered_at IS NULL THEN created ELSE ? END, "
            "triggered_at = NULL WHERE id = ? AND user_id = ?", (time.time(), aid, uid)).rowcount > 0


def pending_alerts(*, path: Path | None = None) -> list[dict]:
    """所有人还在等的价格提醒，先建的在前（票太多要截断时先建的先保）。停用的账号不算。"""
    with connect(path) as con:
        return [dict(r) for r in con.execute(
            "SELECT a.id, a.user_id, a.ticker, a.kind, a.price, a.created FROM price_alerts a "
            "JOIN users u ON u.id = a.user_id WHERE a.triggered_at IS NULL AND u.disabled = 0 "
            "ORDER BY a.created, a.id")]


def trigger_alert(aid: int, ts: float, text: str, *, path: Path | None = None) -> bool:
    """记成已触发，同一个事务里把要推的那句写进 outbox。已经触发过 / 刚被删掉返回 False
    （不重复推）。两步分开提交的话，中间进程停了，提醒算触发了却永远没推。"""
    with connect(path) as con:
        if not con.execute("UPDATE price_alerts SET triggered_at = ? WHERE id = ? "
                           "AND triggered_at IS NULL", (ts, aid)).rowcount:
            return False
        row = con.execute("SELECT user_id, ticker FROM price_alerts WHERE id = ?", (aid,)).fetchone()
        con.execute("INSERT INTO alert_outbox (user_id, ticker, text, created, focus) "
                    "VALUES (?, ?, ?, ?, 'alerts')",
                    (row["user_id"], row["ticker"], text, ts))
        return True


def zone_live_users(*, path: Path | None = None) -> list[dict]:
    """开了 zone_live、而且有设备可推的人。停用的账号不算。"""
    with connect(path) as con:
        rows = con.execute(
            "SELECT u.id, u.name, u.is_owner FROM users u JOIN notify_prefs p ON p.user_id = u.id "
            "WHERE p.zone_live = 1 AND u.disabled = 0 "
            "AND EXISTS (SELECT 1 FROM devices d WHERE d.user_id = u.id) ORDER BY u.id").fetchall()
    return [{"id": r["id"], "name": r["name"], "is_owner": bool(r["is_owner"])} for r in rows]


def get_zone_live(uid: int, *, path: Path | None = None) -> dict[str, dict]:
    with connect(path) as con:
        return {r["ticker"]: dict(r) for r in con.execute(
            "SELECT ticker, pos, lo, hi, in_day, below_day FROM zone_live WHERE user_id = ?", (uid,))}


def save_zone_live(uid: int, rows: dict[str, dict], texts: list[tuple[str, str]], ts: float, *,
                   path: Path | None = None) -> None:
    """rows: {代码: {"pos", "lo", "hi", "in_day", "below_day"}}，只写给了的这些票；
    texts: [(代码, 一句话)] 这一轮要推的，和位置在同一个事务里写进 outbox（理由同 trigger_alert：
    位置记下了、要推的没写进去的话，下一轮看位置没变，这条就丢了）。"""
    with connect(path) as con:
        con.executemany("INSERT INTO alert_outbox (user_id, ticker, text, created, focus) "
                        "VALUES (?, ?, ?, ?, 'zone')", [(uid, t, x, ts) for t, x in texts])
        con.executemany(
            "INSERT INTO zone_live (user_id, ticker, pos, lo, hi, in_day, below_day) "
            "VALUES (?, ?, ?, ?, ?, ?, ?) ON CONFLICT (user_id, ticker) DO UPDATE SET "
            "pos = excluded.pos, lo = excluded.lo, hi = excluded.hi, in_day = excluded.in_day, "
            "below_day = excluded.below_day",
            [(uid, t, r["pos"], r["lo"], r["hi"], r.get("in_day"), r.get("below_day"))
             for t, r in rows.items()])


def get_outbox(*, before: float | None = None, path: Path | None = None) -> dict[int, list[dict]]:
    """待发的盘中提醒，按用户分组、先来的在前。before 给了就先删掉比它更早的（过期不发了）。"""
    with connect(path) as con:
        if before is not None:
            con.execute("DELETE FROM alert_outbox WHERE created < ?", (before,))
        out: dict[int, list[dict]] = {}
        for r in con.execute("SELECT id, user_id, ticker, text, created, focus FROM alert_outbox "
                             "ORDER BY created, id"):
            out.setdefault(r["user_id"], []).append(dict(r))
        return out


def drop_outbox(ids: list[int], *, path: Path | None = None) -> None:
    if not ids:
        return
    with connect(path) as con:
        con.executemany("DELETE FROM alert_outbox WHERE id = ?", [(i,) for i in ids])


def get_user(uid: int, *, path: Path | None = None) -> dict | None:
    with connect(path) as con:
        r = con.execute("SELECT id, name, is_owner FROM users WHERE id = ? AND disabled = 0",
                        (uid,)).fetchone()
    return {"id": r["id"], "name": r["name"], "is_owner": bool(r["is_owner"])} if r else None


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


def save_push_state(uid: int, *, cursor: str, snapshot: dict[str, dict] | None, seen: set[str],
                    forget: set[str] = frozenset(), path: Path | None = None) -> None:
    """一次事务里记下：处理到哪份扫描、新报过的事、不用再记的事、（给了才换）整份快照。"""
    now = time.time()
    with connect(path) as con:
        con.execute("INSERT INTO push_cursor (user_id, scan) VALUES (?, ?) "
                    "ON CONFLICT (user_id) DO UPDATE SET scan = excluded.scan", (uid, cursor))
        # 再见到就把时间改成现在：内部人买入在扫描里一挂 180 天，只记第一次的话满 SEEN_KEEP_DAYS
        # 就被删掉，下一份扫描当成新事再推一遍
        con.executemany("INSERT INTO push_seen (user_id, event_id, created) VALUES (?, ?, ?) "
                        "ON CONFLICT (user_id, event_id) DO UPDATE SET created = excluded.created",
                        [(uid, e, now) for e in seen])
        con.executemany("DELETE FROM push_seen WHERE user_id = ? AND event_id = ?",
                        [(uid, e) for e in forget])
        con.execute("DELETE FROM push_seen WHERE user_id = ? AND created < ?",
                    (uid, now - SEEN_KEEP_DAYS * 86400))
        if snapshot is not None:
            con.execute("DELETE FROM push_snapshot WHERE user_id = ?", (uid,))
            con.executemany(
                "INSERT INTO push_snapshot (user_id, ticker, state, zone_where) VALUES (?, ?, ?, ?)",
                [(uid, t, v.get("state"), v.get("where")) for t, v in snapshot.items()])


def save_split(ticker: str, day: str, ratio: float, *, path: Path | None = None) -> None:
    with connect(path) as con:
        con.execute("INSERT INTO splits (ticker, day, ratio) VALUES (?, ?, ?) ON CONFLICT (ticker) "
                    "DO UPDATE SET day = excluded.day, ratio = excluded.ratio", (ticker, day, ratio))


def get_splits(*, path: Path | None = None) -> dict[str, dict]:
    with connect(path) as con:
        return {r["ticker"]: {"day": r["day"], "ratio": r["ratio"]}
                for r in con.execute("SELECT ticker, day, ratio FROM splits")}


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
    usage = ("用法: python -m app.mobile.store "
             "add-user NAME [--owner] | new-token NAME | revoke-tokens NAME | list-users | "
             "disable-user NAME | enable-user NAME | "
             "set-password NAME | add-invite [--permanent] [备注] | list-invites | "
             "make-permanent ID | make-expiring ID | backup DEST")
    try:
        if len(argv) >= 2 and argv[0] == "add-user":
            _, token = add_user(argv[1], owner="--owner" in argv[2:])
            print(f"用户 {argv[1]} 已建。token（只显示这一次）:\n{token}")
        elif len(argv) == 2 and argv[0] == "new-token":
            print(f"新 token（只显示这一次）:\n{new_token(argv[1])}")
        elif len(argv) == 2 and argv[0] == "revoke-tokens":
            print(f"已作废 {revoke_tokens(argv[1])} 个 token")
        elif len(argv) == 2 and argv[0] in ("disable-user", "enable-user"):
            off = argv[0] == "disable-user"
            n = set_disabled_by_name(argv[1], off)
            print(f"用户 {argv[1]} 已停用，作废 {n} 个 token" if off else f"用户 {argv[1]} 已恢复，要重新登录")
        elif len(argv) == 2 and argv[0] == "set-password":
            # 密码从终端读，不回显、不进 shell 历史
            password = getpass.getpass("新密码: ")
            if getpass.getpass("再输一次: ") != password:
                raise ValueError("两次输入不一样")
            set_password(argv[1], password)
            print(f"用户 {argv[1]} 的密码已设")
        elif argv and argv[0] == "add-invite":
            permanent = "--permanent" in argv[1:]
            code = add_invite(" ".join(a for a in argv[1:] if a != "--permanent"),
                              permanent=permanent)
            span = "永久有效" if permanent else f"{INVITE_DAYS} 天内有效"
            print(f"邀请码（只显示这一次，{span}，只能用一次）:\n{code}")
        elif len(argv) == 2 and argv[0] in ("make-permanent", "make-expiring"):
            on = argv[0] == "make-permanent"
            if not set_invite_permanent(argv[1], on):
                raise ValueError("没有这个邀请码，或者已经用过了")
            print(f"邀请码 {argv[1]} 已改成" + ("永久有效" if on else f"生成后 {INVITE_DAYS} 天内有效"))
        elif argv == ["list-invites"]:
            for i in list_invites():
                made = time.strftime("%Y-%m-%d", time.localtime(i["created"]))
                state = f"已用（{i['used_by']}）" if i["used_by"] else "未用"
                span = "永久" if i["permanent"] else "30 天"
                print(f"{made}  {i['id']}  {span:<5} {state:<16} {i['note']}")
        elif len(argv) == 2 and argv[0] == "backup":
            info = backup(Path(argv[1]))
            print(f"已备份到 {argv[1]}：{info['users']} 个用户，{info['bytes']} 字节")
        elif argv == ["list-users"]:
            for u in list_users():
                print(f"{u['id']:>3}  {u['name']:<20} {'owner' if u['is_owner'] else '':<6} "
                      f"token×{u['tokens']}" + ("  已停用" if u["disabled"] else ""))
        else:
            print(usage, file=sys.stderr)
            return 2
    except ValueError as e:
        print(e, file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
