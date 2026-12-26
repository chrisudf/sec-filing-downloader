# -*- coding: utf-8 -*-
"""financials 与 segments 两个图表服务共享的样板：TTL 缓存 + 按键锁、
期间标签、参数校验。

缓存/锁/清扫/驱逐是竞态敏感代码，两个服务的行为必须一致——这类
样板只允许存在这一份；期间标签同理，两张卡同页显示，格式漂移
用户会先于开发者发现。
"""
from __future__ import annotations

import asyncio
import re
import time

from app.core import edgar

MONTHS = ("Jan", "Feb", "Mar", "Apr", "May", "Jun",
          "Jul", "Aug", "Sep", "Oct", "Nov", "Dec")

# 两个端点的参数口径必须一致
FREQ_PATTERN = "^(quarterly|annual)$"
YEARS_MIN, YEARS_MAX = 1, 10
_TICKER_RE = re.compile(r"^[A-Z.\-]{1,10}$")


def period_label(end: str) -> str:
    """'2026-06-27' -> \"Jun '26\"。"""
    return f"{MONTHS[int(end[5:7]) - 1]} '{end[2:4]}"


def validate_ticker(ticker: str) -> str:
    ticker = ticker.strip().upper()
    if not _TICKER_RE.match(ticker):
        raise edgar.EdgarError(400, "股票代码格式不对")
    return ticker


LOCKS_MAX = 1024


def bounded_lock(locks: dict, key, max_size: int = LOCKS_MAX) -> asyncio.Lock:
    """按键取一把锁（同一个键同时只让一个协程去上游取）。锁表到上限时先清掉没人拿着的锁，
    免得每个出现过的代码都永久留一把锁、表无限长。

    调用方拿到锁后紧接着 `async with`（中间没有 await），所以刚建的锁不会在被拿住之前被清掉。
    清理只看 locked()：刚被释放、等着的协程还没醒的那一瞬间也算空闲 —— 这时被清掉的后果
    只是同一个键多取一次，不会出错。"""
    lock = locks.get(key)
    if lock is None:
        if len(locks) >= max_size:
            for k in [k for k, v in locks.items() if not v.locked()]:
                del locks[k]
        lock = locks[key] = asyncio.Lock()
    return lock


PARTIAL_TTL = 90       # 有几份没取到的结果只留这么久：刷新能补齐，又不至于每次刷新都重打一遍上游


async def get_or_fetch(cache: dict, locks: dict, key: str,
                       ttl: float, max_size: int, fetch, partial=None):
    """双检查 TTL 缓存 + 按键锁（同键防惊群、不同键并行）+
    过期清扫 + 超容量驱逐最旧。fetch 为无参异步闭包，异常原样上抛
    （失败不落缓存，重试可再触发）。partial(value) 为真 = 这次没取全，只短暂缓存。"""
    hit = cache.get(key)
    if hit and time.time() - hit[0] < ttl:
        return hit[1]
    lock = locks.setdefault(key, asyncio.Lock())
    async with lock:
        hit = cache.get(key)
        if hit and time.time() - hit[0] < ttl:
            return hit[1]
        value = await fetch()
        now = time.time()
        for k in [k for k, (ts, *_) in cache.items() if now - ts > ttl]:
            del cache[k]
        if len(cache) >= max_size:
            del cache[min(cache, key=lambda k: cache[k][0])]
        short = partial is not None and partial(value)
        cache[key] = (now - max(0, ttl - PARTIAL_TTL) if short else now, value)
        return value
