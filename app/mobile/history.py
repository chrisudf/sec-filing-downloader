# -*- coding: utf-8 -*-
"""动态页的历史：把每一份开盘 / 尾盘扫描里算动态要用的那一小部分留一份，留 14 天。

为什么要自己留：scanner 每次扫描都把 reports/latest-open.json、latest-close.json 整个覆盖掉，
带日期的只有给人看的 .md 报告。不留的话动态页永远只有最近一份扫描，一天没打开 app，中间那份
扫描里的事（一份 8-K、一次状态变化）就再也看不到了。

留什么：每份扫描一个文件，只有 feed_items 用得到的字段（见 _RESULT_KEYS）—— 期权票、notes、
持仓这些本来就不往手机给的一样都不留。**不按用户存**：用户的名单和价值区不在里面，/feed?days=N
时拿这个人**现在**的名单和价值区对着每一份重算（见 mobile/context.feed_history）。

存在哪：MOBILE_FEED_HISTORY_DIR，默认用户库旁边的 feed-history/（jobs/mobile/feed-history，
compose 里 jobs 是持久卷）。一份扫描一个 JSON，名单两百只票、每只带几条申报摘要时约 100–300 KB；
一天两份、留 14 天，最多二十几个文件、几 MB。过期的在写新的时候顺手删。

什么时候留：服务启动后每两分钟看一眼那两个 latest 文件变没变（只 stat，变了才读）；
/feed?days=N 被请求时也看一眼。两次扫描之间隔好几个小时，漏不掉。服务停着的时候 scanner 跑过
两份同一时段的扫描，前一份就没了 —— 这种情况补不回来。
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import time
from contextlib import suppress
from datetime import datetime
from pathlib import Path

from app.mobile import store
from app.services import ticker_card_service as tc

log = logging.getLogger(__name__)

MAX_DAYS = 14               # 留这么多天，/feed?days= 的上限也是它
CHECK_SECONDS = 120.0       # 后台多久看一眼有没有新扫描
_FILE_RE = re.compile(r"^(\d{9,11})-(open|close)\.json$")
_RESULT_KEYS = ("symbol", "state", "prev_state", "state_since", "error", "zone_invalid",
                "earnings", "exdiv")
_TECH_KEYS = ("close", "as_of", "change_pct")
_EVENT_KEYS = ("form", "labels", "filed", "snippet", "tier", "url")
_INSIDER_KEYS = ("n", "n_buyers", "value", "window_days", "cluster")
_BUY_KEYS = ("owner_key", "date", "filed")      # 认出是哪一笔买入要用（context.insider_keys）
_seen: dict[str, tuple[int, int]] = {}      # latest 文件 -> 上次处理时的 (mtime_ns, size)


def enabled() -> bool:
    """MOBILE_FEED_HISTORY=0 关掉（不再落新的；已经落的照常能查，到期照常删）。默认开。"""
    return os.environ.get("MOBILE_FEED_HISTORY", "1").strip().lower() not in ("0", "false", "no")


def history_dir() -> Path:
    d = os.environ.get("MOBILE_FEED_HISTORY_DIR")
    return Path(d) if d else store.db_path().parent / "feed-history"


def scan_ts(scan: dict | None) -> float | None:
    """扫描的生成时间（Unix 秒）。generated_et 是带时区的 ISO 时间；读不出来返回 None。"""
    try:
        return datetime.fromisoformat(str((scan or {}).get("generated_et") or "")).timestamp()
    except ValueError:
        return None


def _pick(d: dict | None, keys) -> dict:
    return {k: d[k] for k in keys if k in d} if isinstance(d, dict) else {}


def slim(scan: dict) -> dict:
    """一份扫描里算动态要用的那一小部分。results 和 extra_results 并成一张
    （同一个代码两边都有时以主名单的为准，和 mobile/context.Shared 一样）。"""
    merged: dict[str, dict] = {}
    for key in ("extra_results", "results"):
        for r in scan.get(key) or []:
            if not isinstance(r, dict) or not r.get("symbol"):
                continue
            out = _pick(r, _RESULT_KEYS)
            out["tech"] = _pick(r.get("tech"), _TECH_KEYS)
            events = [_pick(e, _EVENT_KEYS) for e in (r.get("8k") or {}).get("events") or []
                      if isinstance(e, dict)]
            if events:
                out["8k"] = {"events": events}
            ins = r.get("insider") or {}
            summary = _pick(ins.get("summary"), _INSIDER_KEYS)
            if summary.get("n"):
                out["insider"] = {"summary": summary,
                                  "buys": [_pick(b, _BUY_KEYS) for b in ins.get("buys") or []
                                           if isinstance(b, dict)]}
            merged[r["symbol"]] = out
    return {"generated_et": scan.get("generated_et"), "mode": scan.get("mode"),
            "manual": bool(scan.get("manual")), "results": list(merged.values())}


def _prune(d: Path, now: float) -> None:
    cutoff = now - (MAX_DAYS + 1) * 86400       # 多留一天：窗口边上的那份别刚好被删
    for p in d.glob("*.json"):
        m = _FILE_RE.match(p.name)
        if m and int(m.group(1)) < cutoff:
            with suppress(OSError):
                p.unlink()


def _same(path: Path, text: str) -> bool:
    try:
        return path.read_text(encoding="utf-8") == text
    except (OSError, ValueError):
        return False


def record(scanner_dir: Path | None = None, *, now: float | None = None) -> int:
    """看一眼 scanner 的两个 latest 文件，没留过的留一份。返回这次写了几份。

    同一次扫描 scanner 会写两遍（docs/contracts.md 第 2 节）：第一遍里用户自己加的票还是上一份的，
    几分钟后第二遍才换成这次的。所以同名的已经有了、内容不一样时要换掉，不能跳过。

    正式扫描优先；一份正式的都没有（本机开发）才留 -manual 的，和 _latest_scan 一个口径。
    文件没变（mtime 和大小都一样）就不读。出错只记日志：留历史不能拖累正常请求。"""
    if not enabled():
        return 0
    sdir = scanner_dir or tc.SCANNER_DIR
    now = time.time() if now is None else now
    wrote = 0
    try:
        for suffix in ("", "-manual"):
            found = False
            for mode in ("open", "close"):
                src = sdir / "reports" / f"latest-{mode}{suffix}.json"
                try:
                    st = src.stat()
                except OSError:
                    continue
                found = True
                mark = (st.st_mtime_ns, st.st_size)
                if _seen.get(str(src)) == mark:
                    continue
                scan = tc._read_json(src)
                ts = scan_ts(scan)
                if not scan or ts is None or scan.get("mode") not in ("open", "close"):
                    continue                    # 写到一半 / 坏文件：下次再看，不记成「看过了」
                d = history_dir()
                dest = d / f"{int(ts)}-{scan['mode']}.json"
                text = json.dumps({**slim(scan), "manual": bool(suffix)},
                                  ensure_ascii=False, separators=(",", ":"))
                if ts >= now - (MAX_DAYS + 1) * 86400 and not _same(dest, text):
                    d.mkdir(parents=True, exist_ok=True)
                    tmp = dest.with_suffix(".tmp")
                    tmp.write_text(text, encoding="utf-8")
                    os.replace(tmp, dest)
                    wrote += 1
                _seen[str(src)] = mark
            if found:
                break
        if wrote:
            _prune(history_dir(), now)
    except Exception:  # noqa: BLE001
        log.exception("留动态历史失败")
    return wrote


def load(since: float) -> list[dict]:
    """since（Unix 秒）以后的各份扫描，旧的在前。每份多带一个 "ts"。坏文件跳过。"""
    out = []
    try:
        names = sorted(p.name for p in history_dir().glob("*.json"))
    except OSError:
        return out
    for name in names:
        m = _FILE_RE.match(name)
        if not m or int(m.group(1)) < since:
            continue
        d = tc._read_json(history_dir() / name)
        if isinstance(d, dict) and isinstance(d.get("results"), list):
            out.append({**d, "ts": int(m.group(1))})
    out.sort(key=lambda s: s["ts"])
    return out


async def run_forever(interval: float = CHECK_SECONDS) -> None:
    while True:
        await asyncio.to_thread(record)
        await asyncio.sleep(interval)


def start() -> asyncio.Task | None:
    """服务启动时调用。只看本机两个小文件的修改时间，不联网；关了（MOBILE_FEED_HISTORY=0）就不起。"""
    if not enabled():
        return None
    return asyncio.get_running_loop().create_task(run_forever())


async def stop(task: asyncio.Task | None) -> None:
    if task is not None:
        task.cancel()
        with suppress(asyncio.CancelledError):
            await task
