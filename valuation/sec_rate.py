# -*- coding: utf-8 -*-
"""SEC 请求的共用间隔：本进程里逐份取申报的地方都从这里领发车时间，合起来不超过每秒 10 次。

分部、内部人、增发三张卡同时取数，各走各的客户端；各自限速时合计会超过 SEC 的上限。
异步的走 edgar._client（请求钩子里领），分部和内部人用同步客户端，各自调 wait()。
只在锁里领时间点，出锁再睡：异步那边不能在锁里 sleep，会卡住整个事件循环。
定时任务是另一个进程，管不到。"""
import threading
import time

GAP = 0.12               # 上限 10 次/秒，留余量
_lock = threading.Lock()
_next = [0.0]


def reserve(gap: float = GAP) -> float:
    """领下一个发车时间，返回还要等几秒。"""
    with _lock:
        now = time.monotonic()
        at = max(now, _next[0])
        _next[0] = at + gap
        return at - now


def wait(gap: float = GAP) -> None:
    delay = reserve(gap)
    if delay > 0:
        time.sleep(delay)
