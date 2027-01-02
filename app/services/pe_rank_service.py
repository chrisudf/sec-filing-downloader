# -*- coding: utf-8 -*-
"""Watchlist PE 分位表服务：读 valuation/pe_rank.py 的最近一份结果 + 后台刷新。

GET  /api/pe_rank           -> 最近一份 reports/pe_rank/pe_rank_YYYY-MM-DD.json（没有则 404），按票单取行、
                               排序；?add=A,B&remove=C 是这个浏览器自己的增删，服务器不存。computing / missing = 票单里有、表里还没有的（正在现算 / 还没算出来）
GET  /api/pe_rank/watchlist -> {default, tickers}：默认票单、套上 add / remove 之后的（app/core/pe_watchlist.py）；
                               代码不对、空名单、太多时 400，网页保存前用它检查
GET  /api/pe_rank/status    -> {status: idle|running|done|failed, done, total, current, error, note}
POST /api/pe_rank/refresh   -> 起一次后台重跑（同一时间只允许一次），返回任务状态

重跑走子进程（与估值管道 _run 同一做法）：yfinance/httpx 的阻塞调用不进服务进程，
进度从 stderr 的「[i/n] TICKER」行解析（格式定义在 pe_rank.run_table）。全表约 5 分钟。
结果文件由 pe_rank 原子写入，读不到半截文件；定时任务正在跑时，刷新当场失败并说明原因
（pe_rank.one_at_a_time）。页面只读文件、不读这里的内存状态，服务重启不丢结果。
"""
from __future__ import annotations

import asyncio
import json
import os
import re
import sys
import time
from pathlib import Path

from fastapi import APIRouter

from app.core import edgar, pe_watchlist
from app.services import pe_ondemand

ROOT = Path(__file__).resolve().parents[2]
OUT_DIR = ROOT / "reports" / "pe_rank"
SCRIPT = ROOT / "valuation" / "pe_rank.py"
PY = sys.executable
# 网页只看票单这张表：手机用户自己加的票留给每天的定时任务算
CMD = [PY, str(SCRIPT), "--no-extras", "--no-wait"]
TIMEOUT = 30 * 60   # 全表实测约 5 分钟；SEC/yfinance 慢时留足余量
MAX_LINE = 1 << 20  # stderr 单行的上限：yfinance 会把出错的响应整段打在一行里，默认的 64 KB 会让读取抛错
PROGRESS = re.compile(r"^\[(\d+)/(\d+)\] (\S+)")
RESULT = re.compile(r"^pe_rank_\d{4}-\d{2}-\d{2}\.json$")

router = APIRouter()
_state: dict = {"status": "idle"}
_bg_tasks: set = set()


ETF_FILE = "etf_pe.json"        # 与 valuation/etf_pe.OUT_FILE 一致
EXTRA_RESULT = re.compile(r"^pe_rank_extra_\d{4}-\d{2}-\d{2}\.json$")


def latest_extra_file(out_dir: Path | None = None) -> Path | None:
    """手机用户自己加的票的那份（pe_rank.extra_stem）。手机接口读；网页只从里面找刚加进票单的票。"""
    d = out_dir or OUT_DIR
    files = sorted(p for p in d.glob("pe_rank_extra_*.json") if EXTRA_RESULT.match(p.name))
    return files[-1] if files else None


def latest_file(out_dir: Path | None = None) -> Path | None:
    """文件名即日期，字典序 = 时间序；临时文件（.pe_rank_*.tmp）与 md/csv 不算。"""
    d = out_dir or OUT_DIR
    files = sorted(p for p in d.glob("pe_rank_*.json") if RESULT.match(p.name))
    return files[-1] if files else None   # 目录不存在时 glob 为空，不抛


async def _refresh(state: dict, cmd: list[str] | None = None,
                   timeout: float = TIMEOUT) -> None:
    cmd = cmd or CMD
    env = dict(os.environ, PYTHONIOENCODING="utf-8")
    began = time.time()
    tail: list[str] = []
    proc = None

    async def pump():
        async for raw in proc.stderr:
            line = raw.decode("utf-8", "ignore").rstrip()
            m = PROGRESS.match(line)
            if m:
                state.update(done=int(m[1]) - 1, total=int(m[2]), current=m[3])
            elif line:
                tail.append(line)
                del tail[:-20]
        await proc.wait()

    try:
        proc = await asyncio.create_subprocess_exec(
            *cmd, cwd=str(ROOT), env=env, limit=MAX_LINE,
            stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.PIPE)
        await asyncio.wait_for(pump(), timeout)
    except asyncio.TimeoutError:
        # 主表先写完，SPY/QQQ 的成分股合成排在最后：拖到超时的多半是它，个股那些行已经是新的
        f = latest_file()
        if f is not None and f.stat().st_mtime >= began:
            state.update(status="done", done=state.get("total"), current=None, finished=time.time(),
                         note="个股已更新；SPY/QQQ 的成分股合成没跑完，还是上一次的")
        else:
            state.update(status="failed", error=f"超时（{timeout / 60:.0f} 分钟）")
        return
    except Exception as e:  # noqa: BLE001 —— 任何失败都要报给前端
        state.update(status="failed", error=f"{type(e).__name__}: {e}")
        return
    finally:
        # 超时 / 任务被取消（服务关停）/ 异常：子进程不能留成孤儿继续打 SEC
        if proc is not None and proc.returncode is None:
            proc.kill()
            await proc.wait()
    if proc.returncode != 0:
        state.update(status="failed",
                     error=("\n".join(tail) or f"退出码 {proc.returncode}")[-800:])
    else:
        state.update(status="done", done=state.get("total"), current=None,
                     finished=time.time())


@router.get("/api/pe_rank")
async def pe_rank_latest(add: str = "", remove: str = ""):
    names = pe_watchlist.fitted(add, remove)
    f = latest_file()
    if f is None:
        raise edgar.EdgarError(404, "还没有结果——点「刷新」生成第一份（约 5 分钟）")
    try:
        table = json.loads(f.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        raise edgar.EdgarError(503, "结果文件读取失败，稍后再试")
    # SPY/QQQ：主表里是「ETF/指数：SEC 没有 EPS」，换成成分股合成的那行（valuation/etf_pe.py）
    table = etf_overlay(table, etf_doc(f.parent), add_missing=True)
    others = [_read(p) for p in (latest_extra_file(f.parent), f.parent / pe_ondemand.ONDEMAND_FILE) if p]
    table, missing = by_watchlist(table, names, others)
    # 整表正在刷新时不另起一个进程（容器内存有限）；刷完页面会重读，还缺的那时再算
    if _state.get("status") != "running":
        pe_ondemand.request(missing)
    computing = [t for t in missing if pe_ondemand.is_pending(t)]
    return {**table, "computing": computing, "missing": [t for t in missing if t not in computing]}


def _read(p: Path) -> dict | None:
    try:
        return json.loads(p.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None


def by_watchlist(table: dict, names: list[str], others: list[dict | None]) -> tuple[dict, list[str]]:
    """按票单取行、排序 -> (表, 还没有行的票)。纯函数。

    表是票单改动之前跑的：删掉的票连同脚注一起拿掉；新加的从 others（给手机算的那两份）里找，只认不比
    这张表旧的 —— 旧几天的 PE 摆在今天的旁边看不出来。others 里靠前的优先。"""
    asof = table.get("asof") or ""
    old = {r["ticker"]: r for r in table.get("rows", [])}
    found: dict[str, dict] = {}
    for doc in others:
        for r in (doc or {}).get("rows", []):
            if (r.get("asof") or doc.get("asof") or "") >= asof:
                found.setdefault(r["ticker"], r)
    rows, notes, missing = [], [], []
    for t in names:
        spare = t in found and "skip" not in found[t]
        if t in old and not ("skip" in old[t] and spare):       # 整表这次没取到、另一份有数：用有数的
            rows.append(old[t])
        elif t in found:
            rows.append(found[t])
            notes += [f"{t}: {n}" for n in found[t].get("notes", [])]
        else:
            missing.append(t)
    gone = set(old) - set(names)            # 脚注都以「代码: 」或「代码 TTM: 」开头
    kept = [n for n in table.get("notes", []) if re.split(r"[: ]", n, maxsplit=1)[0] not in gone]
    # skipped（「未纳入」那句）是按跑表时的行写好的，去掉，网页自己按现在的行重新拼
    out = {k: v for k, v in table.items() if k != "skipped"}
    return {**out, "rows": rows, "notes": kept + notes}, missing


@router.get("/api/pe_rank/watchlist")
async def pe_watchlist_get(add: str = "", remove: str = ""):
    names = pe_watchlist.personal(add, remove)
    if add or remove:           # 只读默认名单时不检查：默认名单再长，编辑框也要打得开，才能删
        pe_watchlist.check(names)
    return {"default": pe_watchlist.tickers(), "tickers": names}


def etf_doc(out_dir: Path | None = None) -> dict | None:
    try:
        return json.loads(((out_dir or OUT_DIR) / ETF_FILE).read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None


def etf_overlay(table, doc, add_missing=False):
    p = str(ROOT / "valuation")
    if p not in sys.path:       # 每次读表都会走到这里：重复插会让 sys.path 越来越长
        sys.path.insert(0, p)
    import etf_pe
    return etf_pe.overlay(table, doc, add_missing)


@router.get("/api/pe_rank/status")
async def pe_rank_status():
    return dict(_state)


@router.post("/api/pe_rank/refresh")
async def pe_rank_refresh():
    if _state.get("status") == "running":
        raise edgar.EdgarError(409, "已有一次刷新在运行，请等它完成")
    if pe_ondemand.busy():      # 不用 409：页面把 409 当成「已经在刷新」去接进度
        raise edgar.EdgarError(503, "刚加的票正在算 PE，服务器内存不够两边一起跑，过一分钟再刷新")
    edgar.contact_email()   # 没配 SEC 邮箱就当场报错，别等子进程跑起来才失败
    _state.clear()
    _state.update(status="running", done=0, total=None, current=None, started=time.time())
    task = asyncio.get_running_loop().create_task(_refresh(_state))
    _bg_tasks.add(task)
    task.add_done_callback(_bg_tasks.discard)
    return dict(_state)
