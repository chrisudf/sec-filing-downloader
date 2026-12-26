# -*- coding: utf-8 -*-
"""手机用户或网页票单加了 PE 表里还没有的票：立刻在后台现算，不等第二天的定时任务。

网页读表时、手机接口（app/mobile）在取名单 / 改名单 / 看自己名单里的个股卡片时调 request(缺 PE 的票)。
这里排队，后台线程一次一批起子进程 `valuation/pe_rank.py --ondemand A,B`（和定时任务同一套
collect，结果并进 reports/pe_rank/pe_rank_ondemand.json）。每只约 10 秒；app 看到 pe_pending
就隔几秒重取一次，算完那一刻就拿到。

- 同一时间只跑一个子进程（容器限 512MB，pe_rank 一个进程 ~200MB）；线上估值在跑时等它跑完。
- 队列有上限，超出的这次不排，下次取名单时再排；整批失败的票 RETRY_AFTER 内不再排。
- 子进程在线程里 subprocess.run：路由是同步函数（线程池里跑），这里没有事件循环可用。
- MOBILE_PE_ONDEMAND=0 关掉（测试默认关，见 tests/conftest.py）；没配 SEC 邮箱也不排。
"""
from __future__ import annotations

import os
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Callable

from app.core import edgar
from app.services import valuation_online

ROOT = Path(__file__).resolve().parents[2]
SCRIPT = ROOT / "valuation" / "pe_rank.py"
ONDEMAND_FILE = "pe_rank_ondemand.json"   # 和 valuation/pe_rank.py 的同名常量一致
BATCH = 5             # 一个子进程算几只：进程启动 + import 要几秒，攒一下；太多则头一只等得久
MAX_QUEUE = 30        # 排队 + 在算的上限（名单最多 100 只，正常一次只加一两只）
TIMEOUT = 5 * 60      # 一批 5 只实测约 1 分钟，SEC / Yahoo 慢时留余量
RETRY_AFTER = 3600    # 整批失败（超时 / 退出码非 0）的票，这么久内不再排

_lock = threading.Lock()
_queue: list[str] = []
_running: set[str] = set()
_failed: dict[str, float] = {}
_worker: threading.Thread | None = None


def _default_runner(tickers: list[str]) -> bool:
    env = dict(os.environ, PYTHONIOENCODING="utf-8")
    try:
        r = subprocess.run([sys.executable, str(SCRIPT), "--ondemand", ",".join(tickers)],
                           cwd=str(ROOT), env=env, timeout=TIMEOUT,
                           stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
    except (subprocess.TimeoutExpired, OSError) as e:
        print(f"[pe_ondemand] {','.join(tickers)} 失败：{type(e).__name__}", file=sys.stderr)
        return False
    if r.returncode != 0:
        tail = r.stderr.decode("utf-8", "ignore").strip().splitlines()[-3:]
        print(f"[pe_ondemand] {','.join(tickers)} 退出码 {r.returncode}：{' | '.join(tail)}",
              file=sys.stderr)
    return r.returncode == 0


runner: Callable[[list[str]], bool] = _default_runner   # 测试换成假的


def enabled() -> bool:
    if os.environ.get("MOBILE_PE_ONDEMAND", "1") == "0":
        return False
    try:
        edgar.contact_email()
    except edgar.EdgarError:
        return False
    return True


def busy() -> bool:
    with _lock:
        return bool(_running)


def is_pending(ticker: str) -> bool:
    with _lock:
        return ticker in _running or ticker in _queue


def request(tickers: list[str]) -> list[str]:
    """把这些（缺 PE 的）票排进队列，返回这次新排上的。已在排 / 在算 / 刚失败过的跳过。"""
    global _worker
    if not tickers or not enabled():
        return []
    now = time.monotonic()
    added: list[str] = []
    with _lock:
        for t in tickers:
            if len(_queue) + len(_running) >= MAX_QUEUE:
                break
            if t in _queue or t in _running or now - _failed.get(t, -RETRY_AFTER) < RETRY_AFTER:
                continue
            _queue.append(t)
            added.append(t)
        if _queue and (_worker is None or not _worker.is_alive()):
            _worker = threading.Thread(target=_work, name="pe-ondemand", daemon=True)
            _worker.start()
    return added


def _work() -> None:
    global _worker
    while True:
        with _lock:
            if not _queue:
                _worker = None
                return
            batch = _queue[:BATCH]
            del _queue[:BATCH]
            _running.update(batch)
        valuation_online.wait_until_idle()      # 已经记进 _running：这之后不会再有新的估值开始
        try:
            ok = runner(batch)
        except Exception as e:                       # noqa: BLE001 —— 线程不能死，后面还有票
            print(f"[pe_ondemand] {batch} 异常：{e}", file=sys.stderr)
            ok = False
        with _lock:
            _running.difference_update(batch)
            if not ok:
                now = time.monotonic()
                for t in batch:
                    _failed[t] = now


def wait_idle(timeout: float = 5.0) -> bool:
    """测试用：等队列跑空。"""
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        with _lock:
            if not _queue and not _running:
                return True
        time.sleep(0.01)
    return False


def reset() -> None:
    """测试用：清空队列和失败记录（不动正在跑的线程）。"""
    with _lock:
        _queue.clear()
        _running.clear()
        _failed.clear()
