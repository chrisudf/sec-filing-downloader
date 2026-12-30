# -*- coding: utf-8 -*-
"""财报速看：盯着用户名单里的公司，业绩 8-K 一到 EDGAR 就取新闻稿、让模型抽数字和要点、
和事先存好的一致预期比、推到手机。

    GET  /api/m/earnings/{ticker}        这只票最近一份速看 + 下次财报前的预期（个股页的卡片）
  管理员才能用的：
    GET  /api/m/admin/earnings           轮询和模型的状态、最近处理过的几份
    POST /api/m/admin/earnings/run       {"ticker"}：现在就把这只票最近一份业绩 8-K 跑一遍
                                         （不推送）。配好 key 以后用它确认整条链是通的

默认不启动。MOBILE_EARNINGS=1 才在服务启动时起轮询（和 MOBILE_PUSH 一样只支持单进程部署）。
不开时接口照常在，只是没有内容。

一份速看按 SEC 的 accession 号存一个文件（jobs/earnings/filings/），生成一次，之后谁来看都读它，
不再调模型。同一份只有管理员手动重跑才会重新生成；公司发更正版是新的 accession。

时间线（目标是文件到 EDGAR 后一两分钟内推到手机）：
  前一天   每天存一次一致预期（yfinance）——财报一出 Yahoo 就把预期换成下一季的了，必须提前存
  财报日   日历上今天前后一天要出财报的公司，盘前 / 盘后窗口内每 10 秒读一次它的申报列表
  其他     所有公司窗口内每 5 分钟、其余时段每 30 分钟读一次（兜住日历不准和临时公告）
  发现后   取 EX-99.1 → 转文字 → 模型填表 → 程序校验和判定（earnings_extract.py）→ 存盘 → 推送

盯哪些公司：手机默认名单 + watchlist.toml + 用户们自己加的票，最多 MAX_TICKERS 只。

模型那一步用哪家在 llm.py 里配（Claude / OpenAI / 自己起的开源模型）。没配、失败、新闻稿是图片：
照样存一份、照样推一条「业绩已公布」带事先存好的预期，只是没有抽出来的实际数；配好以后
管理员可以重跑。

推送：登记了设备、名单里有这只票、「财报速看」开着的人各一条。落在静音时段里的先排着，
静音结束再发；排了超过一天的不发了。要 MOBILE_PUSH=1（没开推送就只进动态页）。

服务器或这个进程挂了的话什么都发不出来，所以另有一条带外的心跳（MOBILE_EARNINGS_HEARTBEAT_URL）：
轮询正常时每 5 分钟向心跳服务报一次平安，报不上去由那边来告警。

只管 8-K 的 2.02 条目。TSM / ASML 这类外国发行人交的是 6-K，而且要等 EDGAR 早上 6 点开门
才到（公司自己几小时前就发了），这里不处理。

    python -m app.mobile.earnings NVDA      命令行跑一只票最近一份，打印结果（不推送）
"""
from __future__ import annotations

import asyncio
import json
import logging
import math
import os
import re
import sys
import time
from contextlib import suppress
from datetime import datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

import httpx
from fastapi import APIRouter, Depends
from pydantic import BaseModel

from app.core import edgar
from app.core import llm
from app.core.common import validate_ticker
from app.mobile import limit as mobile_limit
from app.mobile import store
from app.mobile.context import Ctx, Shared, mobile_default_tickers
from app.mobile.deps import current_user, owner_confirmed, owner_user, throttle
from app.services import earnings_extract as fx
from app.services import earnings_segments as seg

log = logging.getLogger(__name__)

ROOT = Path(__file__).resolve().parents[2]
DIR = ROOT / "jobs" / "earnings"
ET = ZoneInfo("America/New_York")

MAX_TICKERS = 300            # 盯这么多只：财报窗口里每 5 分钟各读一次申报列表，一轮约 40 秒
TICK_SECONDS = 10.0
HOT_INTERVAL = 10            # 今天前后要出财报的公司，窗口内
WARM_INTERVAL = 5 * 60       # 所有公司窗口内；热门公司窗口外
COLD_INTERVAL = 30 * 60      # 所有公司，EDGAR 收件时段的其余时间
FRESH_SECONDS = 6 * 3600     # 超过这么久才发现的（补录、重启）不推送
MAX_SNAPSHOT_AGE = 14 * 86400
SNAPSHOT_HOUR_ET = 12
MAX_PARALLEL = 3             # 同一时刻最多几份在抽（财报季 16:05 会同时到好几家）
FETCH_WAITS = (5.0, 15.0, 45.0)   # 取新闻稿失败（SEC 忙、断线）隔这么多秒各再试一次
MAX_RESTARTS = 1             # 处理到一半服务重启，自动重来几次。这份文件自己就能撑爆内存时不会没完没了
TENQ_RETRY = 3600           # 10-Q 的板块数没取成，隔这么久再试
TENQ_MAX_TRIES = 5
TENQ_DAYS = 100             # 新闻稿出来这么多天以后就不再等它的 10-Q
KEEP_COMPLETE_DAYS = 10      # 后来的更正件没抽出数字时，这么多天内的完整速看优先
UNSUPPORTED_RETRY = 24 * 3600     # SEC 代码表里没有的代码多久再问一次（代码表一天刷新一次）
HEARTBEAT_SECONDS = 5 * 60   # 多久向心跳服务报一次平安
UNHEALTHY_ROUNDS = 3         # 连续几轮一家公司都没读成，就不再报平安
ROSTER_TTL = 300             # 名单和财报日历多久重读一次（每 10 秒一轮，不值得每轮都读库和文件）
FEED_DAYS = 7                # 速看在动态页留几天
OUTBOX_KEEP = 24 * 3600      # 待发通知排多久还没发出去就不发了

_ACC_RE = re.compile(r"^\d{10}-\d{2}-\d{6}$")
_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}")

_next_poll: dict[str, float] = {}
_unsupported: dict[str, float] = {}     # SEC 查不到的代码（ETF、刚上市的新股）-> 哪一刻问的
_tasks: set[asyncio.Task] = set()
_tenq_tries: dict[str, tuple[int, float]] = {}     # 速看的 accession -> (试过几次, 上次哪一刻)
_running: set[str] = set()         # 这个进程正在处理的 accession
_status: dict = {}
_snapshot_day: list[str] = [""]
_roster_cache: list = [0.0, [], {}]
_heartbeat: dict = {"at": 0.0, "last_ok": None, "error": None}
_poll_failures: list[int] = [0]
_sem: list[asyncio.Semaphore | None] = [None]
_tenq_sem: list[asyncio.Semaphore | None] = [None]     # 补 10-Q 不急，一次一份，不占新财报的名额
# (用户 id, accession) -> 已经直发成功的设备。Expo 那边临时失败、下一轮重发时跳过它们（同 mobile_push）
_direct_sent: dict[tuple[int, str], set[tuple[str, str | None]]] = {}


def _flag(name: str) -> bool:
    return os.environ.get(name, "").strip().lower() in ("1", "true", "yes")


def enabled() -> bool:
    return _flag("MOBILE_EARNINGS")


def backfill() -> bool:
    """MOBILE_EARNINGS_BACKFILL=1：第一次见到一家公司时，把它最近一份业绩 8-K 也处理一遍
    （不推送），个股页的卡片一上线就有内容。默认关：名单里每只票都要调一次模型。"""
    return _flag("MOBILE_EARNINGS_BACKFILL")


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _read_json(path: Path, default):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return default


def _write_json(path: Path, data) -> None:
    """先写临时文件再改名：进程中途被杀不会留下半份 JSON。"""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=1), encoding="utf-8")
    os.replace(tmp, path)


# ---------------------------------------------------------------- 去 SEC 的请求一起排队

# ---------------------------------------------------------------- 盯哪些公司、什么时候盯得紧

def roster(shared: Shared | None = None) -> list[str]:
    """手机默认名单 + watchlist.toml + 用户们自己名单里的票（看的人多的在前），去重，
    最多 MAX_TICKERS 只。MOBILE_EARNINGS_TICKERS 可以整个覆盖。ETF / 指数不用在这里剔：
    SEC 的代码表里没有它们，读申报列表时会记成不支持，一天只问一次。"""
    override = os.environ.get("MOBILE_EARNINGS_TICKERS", "").strip()
    if override:
        seq = [t.strip().upper() for t in override.split(",") if t.strip()]
    else:
        shared = shared or Shared()
        seq = [*mobile_default_tickers(), *shared.cfg["tickers"],
               *store.watched_tickers(MAX_TICKERS)]
    out: list[str] = []
    for t in seq:
        if t not in out:
            out.append(t)
    return out[:MAX_TICKERS]


def earnings_calendar(shared: Shared, tickers: list[str]) -> dict[str, str]:
    """{代码: 'YYYY-MM-DD'}：扫描结果里的下次财报日，没有的用预期快照里的补。都来自 Yahoo，
    会有错的和缺的——所以它只决定谁被盯得紧，不决定谁被盯。"""
    out: dict[str, str] = {}
    for sym, r in shared.results.items():
        d = r.get("earnings") if isinstance(r, dict) else None
        if isinstance(sym, str) and isinstance(d, str) and _DATE_RE.match(d):
            out[sym.upper()] = d[:10]
    for ticker in tickers:
        if ticker in out:
            continue
        snaps = load_snapshots(ticker)
        d = snaps[-1].get("earnings_date") if snaps else None
        if isinstance(d, str) and _DATE_RE.match(d):
            out[ticker] = d[:10]
    return out


def hot_tickers(now_et: datetime, calendar: dict[str, str]) -> set[str]:
    """日历上昨天、今天、明天要出财报的。前后各放一天：Yahoo 的日期常差一天，
    盘后和次日盘前也分不清。"""
    days = {(now_et.date() + timedelta(days=d)).isoformat() for d in (-1, 0, 1)}
    return {t for t, d in calendar.items() if d in days}


def poll_interval(now_et: datetime, hot: bool) -> int | None:
    """这家公司现在多久读一次申报列表；None = 现在不读。

    窗口是实测出来的：近 6 季的业绩 8-K 盘后在 16:00–16:41、盘前在 07:02–07:09
    到 EDGAR。EDGAR 只在工作日 06:00–22:00（美东）收件。
    """
    if now_et.weekday() >= 5:
        return None
    m = now_et.hour * 60 + now_et.minute
    if not 6 * 60 <= m < 22 * 60:
        return None
    in_window = 6 * 60 <= m < 9 * 60 + 35 or 16 * 60 <= m < 18 * 60 + 30
    if in_window:
        return HOT_INTERVAL if hot else WARM_INTERVAL
    return WARM_INTERVAL if hot else COLD_INTERVAL


# ---------------------------------------------------------------- 一致预期快照

def _snap_file(ticker: str) -> Path:
    return DIR / "consensus" / f"{ticker}.json"


def load_snapshots(ticker: str) -> list[dict]:
    data = _read_json(_snap_file(ticker), [])
    return [s for s in data if isinstance(s, dict)] if isinstance(data, list) else []


def _num(v) -> float | None:
    try:
        f = float(v)
    except (TypeError, ValueError):
        return None
    return None if math.isnan(f) or math.isinf(f) else f


def take_snapshot(ticker: str) -> dict | None:
    """现在的一致预期（同步、会联网，放线程里跑）。取不到返回 None。"""
    import yfinance as yf     # 放这里是不想让 import 这个模块就拉起 pandas

    t = yf.Ticker(ticker)
    try:
        ee, rev = t.earnings_estimate, t.revenue_estimate
    except Exception as e:  # noqa: BLE001 —— yfinance 对缺数据的票会抛各种异常
        log.info("%s 取预期失败 %s: %s", ticker, type(e).__name__, e)
        return None

    def period(key: str) -> dict:
        out = {}
        for df, names in ((ee, {"avg": "eps_avg", "low": "eps_low", "high": "eps_high",
                                "yearAgoEps": "eps_year_ago", "numberOfAnalysts": "eps_analysts"}),
                          (rev, {"avg": "rev_avg", "low": "rev_low", "high": "rev_high",
                                 "yearAgoRevenue": "rev_year_ago",
                                 "numberOfAnalysts": "rev_analysts"})):
            for col, name in names.items():
                try:
                    out[name] = _num(df.loc[key, col])
                except Exception:  # noqa: BLE001 —— 缺行缺列都当没有
                    out[name] = None
        return out

    snap = {"ticker": ticker, "taken_at": _now_iso(), "source": "yfinance",
            "quarter": period("0q"), "next_quarter": period("+1q"),
            "history": [], "earnings_date": None}
    if snap["quarter"].get("eps_avg") is None and snap["quarter"].get("rev_avg") is None:
        return None
    try:
        today = datetime.now(ET).date()
        for ts, row in t.earnings_dates.iterrows():
            day = ts.date()
            if day >= today:
                # 表是新的在前：最后留下的是离今天最近的那个未来日期
                snap["earnings_date"] = day.isoformat()
            else:
                snap["history"].append({"date": day.isoformat(),
                                        "eps_estimate": _num(row.get("EPS Estimate")),
                                        "eps_reported": _num(row.get("Reported EPS"))})
        snap["history"] = snap["history"][:6]
    except Exception as e:  # noqa: BLE001 —— 历史表是锦上添花，取不到不影响快照本身
        log.info("%s 取财报日历史失败 %s: %s", ticker, type(e).__name__, e)
    return snap


def save_snapshot(snap: dict) -> None:
    snaps = load_snapshots(snap["ticker"])
    _write_json(_snap_file(snap["ticker"]), (snaps + [snap])[-40:])


def consensus_for(ticker: str, accepted_at: str) -> dict | None:
    """这份财报该和哪份预期比：到 EDGAR 之前存下的最后一份快照（不超过 14 天）。

    没有（刚部署、补录旧财报）就退一步：用最新快照里 Yahoo 事后登记的那一行——只有 EPS 的
    预期和实际，没有营收，也带上说明。再没有就 None。
    """
    snaps = load_snapshots(ticker)
    accepted = datetime.fromisoformat(accepted_at)
    for snap in reversed(snaps):
        taken = datetime.fromisoformat(snap["taken_at"])
        if taken < accepted and (accepted - taken).total_seconds() <= MAX_SNAPSHOT_AGE:
            return snap
    day = accepted.astimezone(ET).date()
    for snap in reversed(snaps):
        for row in snap.get("history") or []:
            try:
                gap = abs((datetime.fromisoformat(row["date"]).date() - day).days)
            except (KeyError, ValueError):
                continue
            if gap <= 1 and row.get("eps_estimate") is not None:
                return {"ticker": ticker, "taken_at": None, "source": "yfinance",
                        "note": "这份财报出来之前没存预期；EPS 预期用的是 Yahoo 事后登记的数，营收没有预期",
                        "quarter": {"eps_avg": row["eps_estimate"],
                                    "eps_reported": row.get("eps_reported")},
                        "next_quarter": {}}
    return None


async def snapshot_all(tickers: list[str]) -> int:
    n = 0
    for ticker in tickers:
        if ticker in _unsupported:
            continue
        snap = await asyncio.to_thread(take_snapshot, ticker)
        if snap:
            save_snapshot(snap)
            n += 1
    log.info("财报速看：存了 %d 份一致预期", n)
    return n


def snapshot_due(now_et: datetime, tickers: list[str]) -> bool:
    """每个工作日美东中午存一次；一份都没有的时候（刚部署）立刻存。"""
    today = now_et.date().isoformat()
    if _snapshot_day[0] == today:
        return False
    none_yet = not any(_snap_file(t).exists() for t in tickers)
    return none_yet or (now_et.weekday() < 5 and now_et.hour >= SNAPSHOT_HOUR_ET)


# ---------------------------------------------------------------- 发现新文件

def _record_file(accession: str) -> Path:
    return DIR / "filings" / f"{accession}.json"


def load_record(accession: str) -> dict | None:
    rec = _read_json(_record_file(accession), None)
    return rec if isinstance(rec, dict) else None


_INDEX_KEYS = ("accession", "ticker", "tickers", "form", "accepted_at", "detected_at", "status",
               "title", "body", "urls")
_index_cache: list = [None, None, []]      # [文件夹, 文件夹的修改时间, 目录]


def index() -> list[dict]:
    """所有记录的目录（每份只留几个小字段），新的在前。

    个股页和动态页每个请求都要问「这只票最近一份是哪份」，不能每次把几百上千个文件读一遍：
    目录按文件夹的修改时间缓存，有文件新建或改名（_write_json 就是改名）才重读。"""
    folder = DIR / "filings"
    try:
        stamp = folder.stat().st_mtime_ns
    except OSError:
        return []
    if _index_cache[0] != folder or _index_cache[1] != stamp:
        rows = []
        for path in folder.glob("*.json"):
            r = _read_json(path, None)
            if isinstance(r, dict) and r.get("accepted_at") and r.get("accession"):
                rows.append({k: r.get(k) for k in _INDEX_KEYS})
        rows.sort(key=lambda r: r["accepted_at"], reverse=True)
        _index_cache[:] = [folder, stamp, rows]
    return _index_cache[2]


def list_records(limit: int = 30) -> list[dict]:
    recs = (load_record(row["accession"]) for row in index()[:limit])
    return [r for r in recs if r is not None]


def tickers_of(rec: dict) -> list[str]:
    """这份速看是哪几个代码的：同一家公司的几类股（GOOG / GOOGL）交的是同一份 8-K。
    以前的记录只有 ticker。"""
    return rec.get("tickers") or ([rec["ticker"]] if rec.get("ticker") else [])


def latest_record(ticker: str) -> dict | None:
    """个股页给哪一份看：最近一份处理完的。它没抽出数字、而前几天有一份完整的，就给完整的——
    没有附件的更正件（8-K/A）不该把整张表换成一句「没找到新闻稿附件」。"""
    rows = [r for r in index() if ticker in tickers_of(r) and r.get("status") != "processing"]
    if not rows:
        return None
    top = load_record(rows[0]["accession"])
    if rows[0].get("status") == "complete":
        return top
    since = datetime.fromisoformat(rows[0]["accepted_at"]) - timedelta(days=KEEP_COMPLETE_DAYS)
    for row in rows[1:]:
        if datetime.fromisoformat(row["accepted_at"]) < since:
            break
        rec = load_record(row["accession"]) if row.get("status") == "complete" else None
        # 业绩预告、交付量公告不能顶替真正的业绩：那时该说的是「业绩已公布，数字没抽出来」
        if rec and (rows[0].get("form") == "8-K/A"
                    or (rec.get("extraction") or {}).get("report_type") == "quarterly_results"):
            return rec
    return top


def earnings_filings(subs: dict) -> list[dict]:
    """申报列表里的业绩 8-K（条目含 2.02），新的在前。"""
    r = (subs.get("filings") or {}).get("recent") or {}
    out = []
    for i, form in enumerate(r.get("form") or []):
        try:
            items, acc = r["items"][i], r["accessionNumber"][i]
            if form not in ("8-K", "8-K/A") or "2.02" not in (items or "") or not _ACC_RE.match(acc):
                continue
            accepted = datetime.fromisoformat(r["acceptanceDateTime"][i].replace("Z", "+00:00"))
            if accepted.tzinfo is None:
                accepted = accepted.replace(tzinfo=timezone.utc)
            out.append({"accession": acc, "form": form, "items": items,
                        "filed": r["filingDate"][i], "primary": r["primaryDocument"][i],
                        "accepted_at": accepted.isoformat()})
        except (KeyError, IndexError, ValueError):
            continue
    out.sort(key=lambda f: f["accepted_at"], reverse=True)
    return out


def _seen_file() -> Path:
    return DIR / "seen.json"


def new_filings(ticker: str, filings: list[dict], claim=None) -> list[dict]:
    """哪些是没见过的。第一次见到一家公司：全部记成见过，不把上一季的旧财报当新的。
    开了 MOBILE_EARNINGS_BACKFILL 时把最新一份拿出来补一遍（隔了很久的不会推送）。

    claim(todo)：在记成见过之前调用，先把记录文件写下。反过来的话，进程死在两步中间，
    这份申报就既「见过」又没有记录，谁也不会再处理它。"""
    seen = _read_json(_seen_file(), {})
    if not isinstance(seen, dict):
        seen = {}
    if ticker not in seen:
        todo = filings[:1] if backfill() else []
    else:
        known = set(seen[ticker])
        todo = [f for f in filings if f["accession"] not in known]
    if claim:
        claim(todo)
    seen[ticker] = sorted({*seen.get(ticker, []), *(f["accession"] for f in filings)})
    _write_json(_seen_file(), seen)
    return todo


def _spawn(coro) -> asyncio.Task:
    task = asyncio.get_running_loop().create_task(coro)
    _tasks.add(task)
    task.add_done_callback(_tasks.discard)
    return task


async def poll_ticker(client, ticker: str, now: float | None = None) -> list[dict]:
    """读一家公司的申报列表，新的业绩 8-K 各起一个后台任务去处理。返回这次发现的。"""
    now = time.time() if now is None else now
    cik, subs = await edgar._submissions(client, ticker)
    company = str(subs.get("name") or ticker)
    seen = _read_json(_seen_file(), {})
    # 第一次见到这家公司时拿出来的那份是补录（MOBILE_EARNINGS_BACKFILL），不管多新都不推
    first_sight = not isinstance(seen, dict) or ticker not in seen

    def push_ok(filing: dict) -> bool:
        age = now - datetime.fromisoformat(filing["accepted_at"]).timestamp()
        return not first_sight and age < FRESH_SECONDS

    mine: list[dict] = []

    def claim(todo: list[dict]) -> None:
        for f in todo:
            if load_record(f["accession"]) is None:      # 已有记录：另一个代码先到，或上次死在记账前
                _write_json(_record_file(f["accession"]),
                            _stub(ticker, cik, company, f, push=push_ok(f)))
                mine.append(f)

    filings = earnings_filings(subs)
    todo = new_filings(ticker, filings, claim)
    for f in mine:
        _spawn(process(ticker, cik, company, f, push=push_ok(f)))
    await _share(ticker, filings, {f["accession"] for f in todo if push_ok(f)})
    _want_tenq(ticker, cik, subs, now)
    return mine


# ---------------------------------------------------------------- 10-Q 里的板块利润

def _tenq_of(rec: dict, subs: dict) -> dict | None:
    """这份速看对应的那份 10-Q：报告期末相同（差几天算同一个，新闻稿有时写的是月底）。"""
    end = _day((rec.get("extraction") or {}).get("period_end"))
    r = (subs.get("filings") or {}).get("recent") or {}
    for form, acc, report in zip(r.get("form") or [], r.get("accessionNumber") or [],
                                 r.get("reportDate") or []):
        day = _day(report)
        if form == "10-Q" and _ACC_RE.match(acc or "") and end and day and abs((day - end).days) <= 7:
            return {"accession": acc, "period_end": report}
    return None


def _day(text: object):
    try:
        return datetime.strptime(str(text or "")[:10], "%Y-%m-%d").date()
    except ValueError:
        return None


_Q4_RE = re.compile(r"Q4|4Q|fourth|第四|四季", re.I)


def _awaits_tenq(rec: dict, now: float) -> bool:
    """这份速看还会不会等到 10-Q 来补板块利润。第四季度没有 10-Q，10-K 只给全年数。"""
    clean = rec.get("extraction") or {}
    return (rec.get("status") == "complete" and "segments_10q" not in rec
            and clean.get("report_type") == "quarterly_results" and not seg.has_profit(clean)
            and _day(clean.get("period_end")) is not None
            and not _Q4_RE.search(clean.get("fiscal_period") or "")
            and now - datetime.fromisoformat(rec["accepted_at"]).timestamp() <= TENQ_DAYS * 86400)


def _want_tenq(ticker: str, cik: int, subs: dict, now: float) -> None:
    """最近一份速看的新闻稿没给板块利润、而 10-Q 已经到了：起一个后台任务去补。
    不调模型，数字是 10-Q 里公司自己标好的（XBRL）。"""
    rec = latest_record(ticker)
    if rec is None or not _awaits_tenq(rec, now):
        return
    acc = rec["accession"]
    tries, last = _tenq_tries.get(acc, (0, -math.inf))
    if tries >= TENQ_MAX_TRIES or now - last < TENQ_RETRY:
        return
    tenq = _tenq_of(rec, subs)
    if tenq:
        _tenq_tries[acc] = (tries + 1, now)
        _spawn(_fill_tenq(acc, cik, tenq))


async def _fill_tenq(acc: str, cik: int, tenq: dict) -> None:
    if _tenq_sem[0] is None:
        _tenq_sem[0] = asyncio.Semaphore(1)
    try:
        async with _tenq_sem[0]:
            rows = await asyncio.to_thread(seg.fetch, edgar.contact_email(), cik,
                                           tenq["accession"], tenq["period_end"])
    except Exception as e:  # noqa: BLE001 —— 补不上不影响已有的速看，过一小时再试
        log.warning("财报速看 %s 读 10-Q %s 的板块失败：%s: %s", acc, tenq["accession"], type(e).__name__, e)
        return
    rec = load_record(acc)          # 取的时候记录可能被重跑改过
    if rec is None or rec.get("status") != "complete":
        return
    rec["segments_10q"] = {**tenq, "rows": rows}      # 没拆板块的公司记空的，不再问
    _write_json(_record_file(acc), rec)
    _tenq_tries.pop(acc, None)


async def _share(ticker: str, filings: list[dict], push: set[str]) -> None:
    """这些申报里已经有速看、但记在同一家公司另一个代码名下的，补上这个代码：不再调一次模型，
    也不给两个都关注的人各推一条。push：哪几份对这个代码来说是刚到的，补推给只看它的人。"""
    rows = {r["accession"]: r for r in index()}
    for f in filings:
        row = rows.get(f["accession"])
        if row is None or ticker in tickers_of(row):
            continue
        rec = load_record(f["accession"])
        if rec is None or ticker in tickers_of(rec):
            continue
        rec["tickers"] = [*tickers_of(rec), ticker]
        _write_json(_record_file(f["accession"]), rec)
        # 还在处理的，处理完会按那时的全部代码找收件人
        if f["accession"] in push and rec.get("status") != "processing":
            await _queue(rec)


# ---------------------------------------------------------------- 处理一份

_STATUS_WHY = {"no_llm": "实际数还没抽出来", "no_exhibit": "没找到新闻稿附件",
               "no_text": "新闻稿是图片，读不出文字", "too_long": "附件太长，不像新闻稿",
               "failed": "实际数没抽出来"}


def _fallback_text(ticker: str, rec: dict, consensus: dict | None) -> tuple[str, str]:
    """没有抽出实际数时的 (标题, 正文)：事先存好的预期 + 一句为什么。给所有用户看的，
    不写服务器配置上的细节（那些在管理页）。"""
    q = (consensus or {}).get("quarter") or {}
    parts = []
    if q.get("rev_avg"):
        parts.append(f"预期营收 {fx.fmt_money(q['rev_avg'])}")
    if q.get("eps_avg") is not None:
        parts.append(f"预期 EPS {q['eps_avg']:.2f}")
    parts.append(_STATUS_WHY.get(rec["status"], ""))
    return f"{ticker} 业绩已公布", " · ".join(p for p in parts if p)


def _stub(ticker: str, cik: int, company: str, filing: dict, *, push: bool,
          restarts: int = 0) -> dict:
    """刚开始处理时的记录。push / queued / restarts 是给重启后接着处理用的（recover）。"""
    acc = filing["accession"]
    return {**filing, "ticker": ticker, "tickers": [ticker], "cik": cik, "company": company,
            "detected_at": _now_iso(), "status": "processing", "error": None,
            "push": push, "queued": False, "restarts": restarts,
            "prompt_version": fx.PROMPT_VERSION,
            "urls": {"index": edgar.INDEX_HTML_URL.format(cik=cik, acc=acc.replace("-", ""),
                                                          acc_dashed=acc),
                     "exhibit": None}}


def _save(rec: dict) -> dict:
    """处理完落盘，返回现在算数的那份。处理期间别的代码可能并了进来（_share），先合上；
    这次没成、而盘上有一份完整的（管理员重跑碰上额度用完），留着完整的，只记一笔重跑结果。"""
    path = _record_file(rec["accession"])
    was = load_record(rec["accession"]) or {}
    rec["tickers"] = list(dict.fromkeys([*tickers_of(was), *tickers_of(rec)]))
    rec["push"] = bool(rec.get("push") or was.get("push"))
    rec["queued"] = bool(rec.get("queued") or was.get("queued"))
    if "segments_10q" in was:                # 从 10-Q 补来的，和重跑模型无关
        rec["segments_10q"] = was["segments_10q"]
    if was.get("status") == "complete" and rec["status"] != "complete":
        rec = {**was, **{k: rec[k] for k in ("tickers", "push", "queued")},
               "rerun": {k: rec.get(k) for k in ("status", "error", "completed_at")}}
    _write_json(path, rec)
    return rec


async def _queue(rec: dict) -> None:
    """排推送，并在记录里记下排过了。出错不能让这份速看本身算失败。"""
    try:
        await enqueue(rec)
    except Exception:  # noqa: BLE001
        log.exception("财报速看 %s 排推送失败", rec["accession"])
        return
    now = load_record(rec["accession"])
    if now is not None and not now.get("queued"):
        _write_json(_record_file(rec["accession"]), {**now, "queued": True})


async def process(ticker: str, cik: int, company: str, filing: dict, *, push: bool,
                  restarts: int = 0) -> dict:
    """一份 8-K 从头到尾：取新闻稿 → 抽 → 校验 → 判定 → 存盘 → 排推送。返回这一次的结果。"""
    if _sem[0] is None:
        _sem[0] = asyncio.Semaphore(MAX_PARALLEL)
    acc = filing["accession"]
    rec = _stub(ticker, cik, company, filing, push=push, restarts=restarts)
    was = load_record(acc)
    if was is None or was.get("status") != "complete":
        if was:
            rec.update(tickers=list(dict.fromkeys([*tickers_of(was), ticker])),
                       push=push or bool(was.get("push")), queued=bool(was.get("queued")))
        _write_json(_record_file(acc), rec)
    consensus = consensus_for(ticker, filing["accepted_at"])
    _running.add(acc)
    try:
        await _fill(rec, consensus)
    finally:
        _running.discard(acc)
    rec["completed_at"] = _now_iso()
    rec["consensus"] = consensus and {k: consensus.get(k) for k in
                                      ("taken_at", "source", "quarter", "next_quarter")}
    if rec["status"] == "complete":
        rec["title"], rec["body"] = fx.headline(ticker, rec["extraction"], rec["judged"])
    else:
        rec["title"], rec["body"] = _fallback_text(ticker, rec, consensus)
    kept = _save(rec)
    if push:
        await _queue(kept)
    return rec


async def _fill(rec: dict, consensus: dict | None) -> None:
    """取新闻稿、让模型填表，结果写进 rec。任何失败都落到 status / error，不往外抛。"""
    acc, ticker = rec["accession"], rec["ticker"]
    try:
        for wait in (*FETCH_WAITS, None):
            try:
                async with _sem[0]:      # 取文件也占名额：一份几 MB，二十家一起到会撑爆内存
                    return await _extract(rec, consensus)
            except edgar.EdgarError as e:
                if wait is None or isinstance(e, edgar.EdgarBlocked):
                    raise
            await asyncio.sleep(wait)    # 等的时候让出名额，别把后面的几家也堵住
    except Exception as e:  # noqa: BLE001 —— 任何失败都落到记录里给管理页看，不能让它悄悄消失
        # LLMError / EdgarError 的文字本来就是写给人看的；别的异常带上类名才知道是哪一步
        why = str(e) if isinstance(e, (llm.LLMError, edgar.EdgarError)) else f"{type(e).__name__}: {e}"
        rec.update(status="failed", error=why[:500])
        log.warning("财报速看 %s %s 处理失败：%s", ticker, acc, rec["error"])


async def _extract(rec: dict, consensus: dict | None) -> None:
    """取一次、抽一次。SEC 那边取不到抛 EdgarError（_fill 隔一会儿再来）。"""
    async with edgar._client(edgar.contact_email()) as client:
        got = await edgar._8k_release(client, rec["cik"], rec["accession"], rec["primary"], waits=())
    if got is None:
        rec["status"] = "no_exhibit"
        return
    rec["urls"]["exhibit"] = got[0]
    text = await asyncio.to_thread(fx.html_to_text, got[2])
    rec["text_chars"] = len(text)
    if len(text) < 500:
        rec["status"] = "no_text"
    elif len(text) > fx.MAX_DOC_CHARS:
        rec["status"] = "too_long"
    elif not llm.enabled():
        rec["status"] = "no_llm"
    else:
        raw, usage = await llm.fill(
            fx.SYSTEM_PROMPT, fx.user_prompt(rec["ticker"], rec["company"], rec["filed"], text),
            fx.SCHEMA, name="earnings_brief")
        clean, dropped = fx.verify(raw, text)
        judged = fx.judge(clean, consensus)
        if consensus and consensus.get("note"):
            judged["notes"].insert(0, consensus["note"])
        rec.update(status="complete", extraction=clean, dropped=dropped, judged=judged, usage=usage)


_FILING_KEYS = ("accession", "form", "items", "filed", "primary", "accepted_at")


async def recover(now: float | None = None) -> dict[str, int]:
    """上次停下时没做完的接着做，只在轮询启动时跑一次：这时盘上还写着 processing 的，都是
    被重启打断的（这个进程自己的任务记在 _running 里）。

      * 处理到一半的重新处理；已经重来过一次又断了的标成失败，等管理员手动跑；
      * 存好了、还没排推送的补排。
    到 SEC 超过 6 小时的只补卡片，不推。"""
    now = time.time() if now is None else now
    out = {"restarted": 0, "failed": 0, "queued": 0}
    for row in index():
        fresh = now - datetime.fromisoformat(row["accepted_at"]).timestamp() < FRESH_SECONDS
        if row["accession"] in _running or not (fresh or row.get("status") == "processing"):
            continue
        rec = load_record(row["accession"])
        if rec is None:
            continue
        push = bool(rec.get("push", True)) and fresh       # 老记录没有这一项：按该推算
        if rec.get("status") != "processing":
            if "push" in rec and push and not rec.get("queued"):
                await _queue(rec)
                out["queued"] += 1
        elif rec.get("restarts", 0) >= MAX_RESTARTS or not all(k in rec for k in _FILING_KEYS):
            rec.update(status="failed", error="处理到一半服务重启了", completed_at=_now_iso())
            rec["title"], rec["body"] = _fallback_text(
                rec["ticker"], rec, consensus_for(rec["ticker"], rec["accepted_at"]))
            _write_json(_record_file(rec["accession"]), rec)
            if push:
                await _queue(rec)
            out["failed"] += 1
        else:
            _spawn(process(rec["ticker"], rec["cik"], rec["company"],
                           {k: rec[k] for k in _FILING_KEYS}, push=push,
                           restarts=rec.get("restarts", 0) + 1))
            out["restarted"] += 1
    return out


async def run_latest(ticker: str) -> dict:
    """现在就把这只票最近一份业绩 8-K 跑一遍（不推送）。管理页和命令行用。"""
    async with edgar._client(edgar.contact_email()) as client:
        cik, subs = await edgar._submissions(client, ticker)
    filings = earnings_filings(subs)
    if not filings:
        raise edgar.EdgarError(404, f"{ticker} 最近的申报里没有业绩 8-K（外国发行人交的是 6-K，这里不处理）")
    if not load_snapshots(ticker):
        # 一份预期都没存过：先存一份，里面有 Yahoo 事后登记的那几季，至少 EPS 能比
        snap = await asyncio.to_thread(take_snapshot, ticker)
        if snap:
            save_snapshot(snap)
    return await process(ticker, cik, str(subs.get("name") or ticker), filings[0], push=False)


# ---------------------------------------------------------------- 给 app 的样子

def _sources(clean: dict) -> list[dict]:
    """每个用上的数字出自原文哪一句：卡片底下「数字出处」那一栏。"""
    out = [{"label": label, "raw": clean[name]["raw"], "quote": clean[name]["quote"]}
           for name, label in fx.FIGURE_FIELDS.items() if isinstance(clean.get(name), dict)]
    for g in clean.get("guidance") or []:
        for part, word in (("low", "下限"), ("high", "上限"), ("point", "")):
            fig = g.get(part)
            if isinstance(fig, dict):
                out.append({"label": f"指引·{g.get('label') or g.get('metric')}{word}",
                            "raw": fig["raw"], "quote": fig["quote"]})
    for o in clean.get("one_offs") or []:
        out.append({"label": f"一次性·{o['label']}", "raw": o["per_share"]["raw"],
                    "quote": o["per_share"]["quote"]})
    for s in clean.get("segments") or []:
        for key in ("revenue", "operating_income"):
            if isinstance(s.get(key), dict):
                out.append({"label": f"{s['label']}·{fx.SEGMENT_FIELDS[key]}", "raw": s[key]["raw"],
                            "quote": s[key]["quote"]})
    return out


def title_for(rec: dict, ticker: str) -> str:
    """标题开头是代码；同一份速看给 GOOGL 看的时候写 GOOGL。"""
    title = rec.get("title") or f"{rec['ticker']} 业绩已公布"
    head = f"{rec['ticker']} "
    return f"{ticker} {title[len(head):]}" if title.startswith(head) else title


def public(rec: dict, ticker: str | None = None) -> dict:
    """一份记录给普通用户看的部分。用量、失败原因、内部路径这些只在管理页。
    ticker：看的是哪个代码（一份速看可能属于同一家公司的几个代码），不给就用记录里那个。"""
    out = {k: rec.get(k) for k in ("accession", "ticker", "company", "form", "filed",
                                    "accepted_at", "status", "title", "body")}
    if ticker and rec.get("ticker"):
        out.update(ticker=ticker, title=title_for(rec, ticker))
    out["urls"] = {k: (rec.get("urls") or {}).get(k) for k in ("index", "exhibit")}
    clean, judged = rec.get("extraction"), rec.get("judged")
    if rec.get("status") != "complete" or not isinstance(clean, dict) or not isinstance(judged, dict):
        return {**out, "report_type": None, "fiscal_period": None, "summary": None, "rows": [],
                "points": [], "highlights": [], "segments": None, "notes": [], "sources": [],
                "consensus_at": (rec.get("consensus") or {}).get("taken_at"), "model": None}
    notes = list(judged.get("notes") or [])
    if judged["eps"].get("basis_note") and judged["eps"].get("actual") is None:
        notes.append(f"EPS：{judged['eps']['basis_note']}")
    return {**out,
            "report_type": clean.get("report_type"), "fiscal_period": clean.get("fiscal_period") or None,
            "summary": clean.get("summary") or None,
            "rows": fx.metric_rows(clean, judged),
            "points": [{"text": p["text"], "quote": p["quote"]} for p in clean.get("points") or []],
            "highlights": [fx.show_highlight(h) for h in clean.get("highlights") or []],
            "segments": seg.table(clean, rec.get("segments_10q"),
                                  waiting=enabled() and _awaits_tenq(rec, time.time())),
            "notes": notes, "sources": _sources(clean),
            "consensus_at": judged.get("consensus_at"),
            "model": (rec.get("usage") or {}).get("model")}


def upcoming(ticker: str, today: str) -> dict | None:
    """下次财报之前的预期（最近一份快照）。没存过返回 None。"""
    snaps = load_snapshots(ticker)
    if not snaps:
        return None
    s = snaps[-1]
    q = s.get("quarter") or {}
    day = s.get("earnings_date")
    analysts = [n for n in (q.get("eps_analysts"), q.get("rev_analysts")) if n]
    return {"date": day if isinstance(day, str) and day >= today else None,
            "taken_at": s.get("taken_at"),
            "revenue": fx.fmt_money(q["rev_avg"]) if q.get("rev_avg") else None,
            "eps": f"{q['eps_avg']:.2f}" if q.get("eps_avg") is not None else None,
            "analysts": int(max(analysts)) if analysts else None}


def feed_items(tickers: list[str], now: float | None = None) -> list[dict]:
    """动态页里的速看：这些票最近 FEED_DAYS 天的，一份一条。形状和 mobile/context.feed_items 一样。"""
    now = time.time() if now is None else now
    out = []
    for rec in index():
        its = tickers_of(rec)
        ticker = next((t for t in tickers if t in its), None)     # 名单里有两个代码也只出一条
        if ticker is None or rec.get("status") == "processing":
            continue
        try:
            accepted = datetime.fromisoformat(rec["accepted_at"])
        except ValueError:
            continue
        if now - accepted.timestamp() > FEED_DAYS * 86400:
            break                       # 新的在前：后面的只会更旧
        out.append({"id": f"brief:{rec['accession']}", "kind": "brief", "ticker": ticker,
                    "date": accepted.astimezone(ET).date().isoformat(),
                    "ts": int(accepted.timestamp()),
                    "title": title_for(rec, ticker),
                    "detail": rec.get("body") or None, "tier": "important",
                    "url": (rec.get("urls") or {}).get("exhibit")
                           or (rec.get("urls") or {}).get("index")})
    return out


# ---------------------------------------------------------------- 推送

def message(rec: dict, ticker: str | None = None) -> dict:
    """ticker：收件人自己名单里的那个代码，标题和点进去的页面都用它。

    focus：点开后滚到个股页的哪张卡片。单独一个字段，别接在 url 后面（/ticker/X?focus=…）：
    app 只认固定格式的地址，装着旧版的手机点了会完全没反应。"""
    ticker = ticker or rec["ticker"]
    return {"title": title_for(rec, ticker),
            "body": rec.get("body") or "", "data": {"url": f"/ticker/{ticker}", "focus": "brief"},
            "sound": "default", "channelId": "default", "priority": "high"}


def _recipients(tickers: list[str]) -> list[int]:
    """登记了设备、名单里有这几个代码之一、「财报速看」开着的人。"""
    shared, want = Shared(), set(tickers)
    return [u["id"] for u in store.users_with_devices()
            if store.get_prefs(u["id"]).get("brief") and want & set(Ctx(u, shared).tickers)]


def _their_ticker(user: dict, rec: dict) -> str:
    """这个人名单里的是哪个代码。只有一个代码的不用查名单。"""
    its = tickers_of(rec)
    if len(its) < 2:
        return rec["ticker"]
    return next((t for t in Ctx(user, Shared()).tickers if t in its), rec["ticker"])


async def enqueue(rec: dict) -> int:
    """给该收的人各排一条待发通知。没开推送就不排。返回新排了几条。"""
    from app.mobile import push as mobile_push
    if not mobile_push.enabled():
        return 0

    def work() -> int:
        return store.queue_briefs(rec["accession"], _recipients(tickers_of(rec)), time.time())
    return await asyncio.to_thread(work)


async def flush_outbox(post=None, now: datetime | None = None, fcm_post=None) -> int:
    """把排着的通知发出去，返回发了几条（一台设备算一条）。在静音时段里的人先跳过，下一轮再看。
    post、now、fcm_post 只给测试用。"""
    from app.mobile import push as mobile_push
    now = now or datetime.now(timezone.utc)
    await asyncio.to_thread(store.purge_briefs, now.timestamp() - OUTBOX_KEEP)
    sent = 0
    for item in await asyncio.to_thread(store.pending_briefs):
        user, acc = item["user"], item["accession"]
        key = (user["id"], acc)
        try:
            rec = load_record(acc)
            devices = await asyncio.to_thread(store.get_devices, user["id"])
            wanted = (await asyncio.to_thread(store.get_prefs, user["id"])).get("brief")
            if rec is None or not devices or not wanted:
                await asyncio.to_thread(store.drop_brief, *key)     # 没东西可发、没处可发、不想收了
                _direct_sent.pop(key, None)
                continue
            if rec.get("status") == "processing":
                continue                # 正在重跑：等它出结果，不推一条空的
            if mobile_push.in_quiet(await asyncio.to_thread(store.get_quiet, user["id"]), now):
                continue
            already = _direct_sent.get(key, set())
            todo = [d for d in devices if (d["token"], d.get("fcm")) not in already]
            ticker = await asyncio.to_thread(_their_ticker, user, rec)
            result = await mobile_push.deliver(message(rec, ticker), todo, post or mobile_push._post,
                                               fcm_post)
            for token in result["dead"]:
                await asyncio.to_thread(store.remove_device, token)
            for err in result["errors"]:
                log.warning("财报速看推送给 %s: %s", user["name"], err)
            if result["tickets"]:
                await asyncio.to_thread(store.add_tickets, result["tickets"], now.timestamp())
            if mobile_push.again(result, ("brief", *key)):
                done = set(result["direct"])
                _direct_sent[key] = already | {(d["token"], d.get("fcm")) for d in todo
                                               if d["token"] in done}
                continue                # 没送到推送服务：留着，下一轮重发
            sent += len(todo) - len(result["dead"])
            await asyncio.to_thread(store.drop_brief, *key)
            _direct_sent.pop(key, None)
        except Exception:  # noqa: BLE001 —— 一个用户出错不能拖住别的用户
            log.exception("财报速看推送给 %s 失败", user["name"])
    return sent


# ---------------------------------------------------------------- 后台循环

async def tick(now: float | None = None) -> list[str]:
    """一轮：到点的公司各读一次申报列表；该存预期了就存。返回这一轮读了哪些公司。"""
    now = time.time() if now is None else now
    now_et = datetime.fromtimestamp(now, ET)
    if now - _roster_cache[0] >= ROSTER_TTL or not _roster_cache[1]:
        def load():
            shared = Shared()
            tickers = roster(shared)
            return tickers, earnings_calendar(shared, tickers)
        _roster_cache[:] = [now, *await asyncio.to_thread(load)]
    tickers, calendar = _roster_cache[1], _roster_cache[2]
    hot = hot_tickers(now_et, calendar)
    if snapshot_due(now_et, tickers):
        _snapshot_day[0] = now_et.date().isoformat()
        if backfill() and not any(_snap_file(t).exists() for t in tickers):
            # 刚部署又要补录：先把预期存好再往下走，补录旧财报时才有东西可比
            await snapshot_all(tickers)
        else:
            _spawn(snapshot_all(tickers))
    seen = _read_json(_seen_file(), {})
    due = []
    for t in tickers:
        if now < _next_poll.get(t, 0) or now - _unsupported.get(t, -math.inf) < UNSUPPORTED_RETRY:
            continue
        interval = poll_interval(now_et, t in hot)
        # 从没见过的公司不等时段：立刻读一次，把它现有的申报记成见过，之后才认得出新的
        if interval is None and t in seen:
            continue
        due.append((t, interval or COLD_INTERVAL))
    polled = []
    failed = 0
    if due:
        async with edgar._client(edgar.contact_email()) as client:
            for t, interval in due:
                _next_poll[t] = now + interval
                try:
                    await poll_ticker(client, t, now)
                    _unsupported.pop(t, None)
                    polled.append(t)
                except edgar.EdgarError as e:
                    if e.status == 404:
                        _unsupported[t] = now    # ETF 之类，或刚上市还没收录：隔一天再问
                    else:
                        failed += 1
                        log.warning("财报速看 %s 读申报列表失败：%s", t, e.msg)
                except Exception as e:  # noqa: BLE001 —— 一家出错不耽误下一家
                    failed += 1
                    log.warning("财报速看 %s 读申报列表失败 %s: %s", t, type(e).__name__, e)
    # 这一轮该读的全都没读成（SEC 封了我们、网络断了）：记一笔。偶尔一轮不算，连着几轮才算出事
    if failed and not polled:
        _poll_failures[0] += 1
    elif polled:
        _poll_failures[0] = 0
    _status.update(last_tick=_now_iso(), hot=sorted(hot), tickers=len(tickers),
                   unsupported=len(_unsupported), poll_failures=_poll_failures[0])
    return polled


def healthy() -> bool:
    return _poll_failures[0] < UNHEALTHY_ROUNDS


async def ping_heartbeat(now: float | None = None) -> bool:
    """向心跳服务报一次平安（每 HEARTBEAT_SECONDS 最多一次）。返回这次有没有真的发。

    只在一切正常时调用——出了问题就不报，由心跳服务按「好久没收到」来告警。这样服务器断电、
    容器被杀、进程卡死、SEC 把我们封了，走的都是同一条告警，而且不依赖这台机器还能往外发东西。
    MOBILE_EARNINGS_HEARTBEAT_URL 没配时什么都不做。
    """
    url = os.environ.get("MOBILE_EARNINGS_HEARTBEAT_URL", "").strip()
    if not url:
        return False
    now = time.time() if now is None else now
    if now - _heartbeat["at"] < HEARTBEAT_SECONDS:
        return False
    _heartbeat["at"] = now
    try:
        async with httpx.AsyncClient(timeout=10) as client:
            resp = await client.get(url)
            resp.raise_for_status()
        _heartbeat.update(last_ok=_now_iso(), error=None)
    except Exception as e:  # noqa: BLE001 —— 报平安失败不能影响轮询；心跳服务那边自然会告警
        _heartbeat["error"] = f"{type(e).__name__}: {e}"[:200]
        log.warning("财报速看心跳没报上去 %s", _heartbeat["error"])
    return True


async def _watch() -> None:
    try:
        n = await recover()
        if any(n.values()):
            log.info("财报速看：上次没做完的，重新处理 %(restarted)d 份，补排推送 %(queued)d 份，"
                     "标成失败 %(failed)d 份", n)
    except Exception:  # noqa: BLE001
        log.exception("财报速看启动检查出错")
    while True:
        try:
            edgar.contact_email()
        except edgar.EdgarError as e:
            _status.update(error=e.msg)
            await asyncio.sleep(300)             # 没配 SEC 邮箱：不轮询，隔一阵再看
            continue
        try:
            await tick()
            _status.pop("error", None)
            if healthy():
                await ping_heartbeat()
        except Exception as e:  # noqa: BLE001 —— 轮询不能因为一次意外就停掉
            log.exception("财报速看轮询出错")
            _status.update(error=f"{type(e).__name__}: {e}"[:200])
        try:
            await flush_outbox()
        except Exception:  # noqa: BLE001
            log.exception("财报速看发通知出错")
        await asyncio.sleep(TICK_SECONDS)


def start() -> asyncio.Task | None:
    """服务启动时调用；没开 MOBILE_EARNINGS 就不起。"""
    if not enabled():
        return None
    log.info("财报速看轮询已启动（模型：%s）",
             " → ".join(s.label for s in llm.specs()) or "没配")
    return asyncio.get_running_loop().create_task(_watch())


async def stop(task: asyncio.Task | None) -> None:
    pending = [t for t in (task, *_tasks) if t is not None]
    for t in pending:
        t.cancel()
    for t in pending:
        with suppress(asyncio.CancelledError, Exception):
            await t


# ---------------------------------------------------------------- 接口

router = APIRouter(prefix="/api/m")


class RunBody(BaseModel):
    ticker: str


@router.get("/earnings/{ticker}")
def earnings_brief(ticker: str, user: dict = Depends(current_user)):
    """个股页的卡片：最近一份速看（没有是 null）+ 下次财报前的预期（没存过是 null）。
    只读已经落盘的文件，不联网、不调模型。"""
    ticker = validate_ticker(ticker)
    rec = latest_record(ticker)
    return {"ticker": ticker, "brief": public(rec, ticker) if rec else None,
            "upcoming": upcoming(ticker, datetime.now(ET).date().isoformat()),
            "watching": enabled(), "llm": llm.enabled()}


def _admin_row(rec: dict) -> dict:
    usage = rec.get("usage") or {}
    error, rerun = rec.get("error"), rec.get("rerun")
    if not error and rerun:
        error = f"后来重跑没成功，留着原来这份：{rerun.get('error') or _STATUS_WHY.get(rerun.get('status'), '')}"
    return {"accession": rec.get("accession"), "ticker": " / ".join(tickers_of(rec)),
            "accepted_at": rec.get("accepted_at"), "completed_at": rec.get("completed_at"),
            "status": rec.get("status"), "error": error, "title": rec.get("title"),
            "body": rec.get("body"), "provider": usage.get("provider"), "model": usage.get("model"),
            "input_tokens": usage.get("input_tokens"), "output_tokens": usage.get("output_tokens"),
            "attempts": usage.get("attempts") or [], "dropped": rec.get("dropped") or []}


@router.get("/admin/earnings")
def admin_earnings(user: dict = Depends(owner_user)):
    return {"enabled": enabled(), "watching": bool(_status.get("last_tick")),
            "status": dict(_status), "llm": llm.status(),
            "heartbeat": {
                "configured": bool(os.environ.get("MOBILE_EARNINGS_HEARTBEAT_URL", "").strip()),
                "last_ok": _heartbeat["last_ok"], "error": _heartbeat["error"]},
            "recent": [_admin_row(r) for r in list_records(limit=10)]}


@router.post("/admin/earnings/run")
async def admin_run(body: RunBody, user: dict = Depends(owner_confirmed)):
    """现在就跑一只票最近一份业绩 8-K。会去 SEC 取文件、调一次模型（花钱），所以单独限流。"""
    ticker = validate_ticker(body.ticker)
    throttle(mobile_limit.LLM, str(user["id"]))
    rec = await run_latest(ticker)
    return {"record": _admin_row(rec), "brief": public(rec)}


def main(argv: list[str]) -> int:
    if len(argv) != 1:
        print("用法：python -m app.mobile.earnings <代码>", file=sys.stderr)
        return 2
    print(json.dumps(llm.status(), ensure_ascii=False, indent=1), file=sys.stderr)
    try:
        rec = asyncio.run(run_latest(validate_ticker(argv[0])))
    except edgar.EdgarError as e:
        print(e.msg, file=sys.stderr)
        return 1
    print(json.dumps({"record": _admin_row(rec), "brief": public(rec)}, ensure_ascii=False, indent=1))
    return 0 if rec["status"] == "complete" else 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
