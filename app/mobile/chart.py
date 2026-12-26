# -*- coding: utf-8 -*-
"""个股页的价格走势：日线收盘价 + 20 / 200 日线，经服务器向 Yahoo 取，按 (代码, 区间) 缓存。

上游和 mobile_quotes 是同一个 Yahoo 图表接口（v8/finance/chart），共用它的全局取数额度；
条款同样只许个人使用，对外分发前要换有授权的源（见 mobile_quotes 文件头）。

价用的是 close：按拆股调整、不按分红调整。价值区是按当时的名义价写的，拿它对照才不会错位。

均线在服务器上算：取数时往前多取 WARMUP_DAYS 天，这样图的第一天就有 200 日线，
不用 app 自己去补历史。5 年的图每 5 个交易日留一个点（约 250 个），手机上画得动；
均线按日线算完再抽点，所以数值和日线图一致。

回的形状：
    {"ticker", "range", "dates": ["YYYY-MM-DD", ...], "close": [...],
     "sma20": [... 或 null], "sma200": [... 或 null]}
四个数组一样长。取不到回 None。
"""
from __future__ import annotations

import asyncio
import math
import time
from datetime import datetime, timezone

import httpx

from app.core import tls
from app.core.common import bounded_lock
from app.mobile import quotes as mobile_quotes

# 区间 -> (显示多少个日历日, 抽点间隔)
RANGES: dict[str, tuple[int, int]] = {
    "3M": (92, 1),
    "6M": (183, 1),
    "1Y": (366, 1),
    "5Y": (1827, 5),
}
DEFAULT_RANGE = "1Y"
WARMUP_DAYS = 300           # 约 205 个交易日，够算第一天的 200 日线
TTL = 1800.0                # 日线一天只变一次；盘中最后一根会动，半小时够了
FAIL_TTL = 120.0
MAX_CACHE = 500
TIMEOUT = 8.0

_cache: dict[tuple[str, str], tuple[float, dict | None]] = {}
_locks: dict[tuple[str, str], asyncio.Lock] = {}


def reset() -> None:
    _cache.clear()
    _locks.clear()


def _sma(values: list[float], n: int) -> list[float | None]:
    out: list[float | None] = []
    total = 0.0
    for i, v in enumerate(values):
        total += v
        if i >= n:
            total -= values[i - n]
        out.append(round(total / n, 4) if i >= n - 1 else None)
    return out


def parse(payload: dict, range_: str, now: float) -> dict | None:
    """Yahoo 日线 -> 走势图数据。坏数据、空数据回 None。"""
    try:
        result = payload["chart"]["result"][0]
        offset = int(result["meta"].get("gmtoffset") or 0)
        stamps = result.get("timestamp") or []
        closes = result["indicators"]["quote"][0]["close"] or []
    except (KeyError, IndexError, TypeError, ValueError):
        return None
    days: list[str] = []
    values: list[float] = []
    for ts, c in zip(stamps, closes):
        if isinstance(c, bool) or not isinstance(c, (int, float)) or not isinstance(ts, (int, float)):
            continue
        if not math.isfinite(c) or c <= 0 or not math.isfinite(ts):
            continue
        try:
            d = datetime.fromtimestamp(ts + offset, tz=timezone.utc).strftime("%Y-%m-%d")
        except (OverflowError, OSError, ValueError):   # 时间戳超范围：这一点跳过
            continue
        if days and days[-1] == d:          # 同一天两根（盘中那根）：留后面的
            values[-1] = float(c)
            continue
        days.append(d)
        values.append(float(c))
    if not values:
        return None

    sma20, sma200 = _sma(values, 20), _sma(values, 200)
    span, step = RANGES[range_]
    start = datetime.fromtimestamp(now - span * 86400, tz=timezone.utc).strftime("%Y-%m-%d")
    keep = [i for i, d in enumerate(days) if d >= start]
    if not keep:
        return None
    # 抽点从最后一天往前数，保证最新一天一定在图上
    last = keep[-1]
    keep = [i for i in keep if (last - i) % step == 0]
    return {
        "dates": [days[i] for i in keep],
        "close": [round(values[i], 4) for i in keep],
        "sma20": [sma20[i] for i in keep],
        "sma200": [sma200[i] for i in keep],
    }


async def _fetch(client: httpx.AsyncClient, ticker: str, range_: str) -> dict | None:
    now = time.time()
    span, _ = RANGES[range_]
    params = {"period1": str(int(now - (span + WARMUP_DAYS) * 86400)), "period2": str(int(now)),
              "interval": "1d"}
    payload = await mobile_quotes._get_json(client, ticker, params)
    return parse(payload, range_, now) if payload else None


async def get_chart(ticker: str, range_: str = DEFAULT_RANGE, fetch=None) -> dict | None:
    """一只票一个区间的走势。缓存命中直接回；同一 (代码, 区间) 同时只取一次。
    fetch(client, ticker, range_) 可替换，测试用。"""
    if range_ not in RANGES:
        raise ValueError(range_)
    fetch = fetch or _fetch
    key = (ticker, range_)
    hit = _cache.get(key)
    if hit and time.time() < hit[0]:
        return _shape(ticker, range_, hit[1])
    async with bounded_lock(_locks, key):
        hit = _cache.get(key)
        if hit and time.time() < hit[0]:
            return _shape(ticker, range_, hit[1])
        async with httpx.AsyncClient(timeout=TIMEOUT, follow_redirects=True,
                                     verify=tls.context()) as client:
            value = await fetch(client, ticker, range_)
        _store(key, value)
    return _shape(ticker, range_, value)


def _shape(ticker: str, range_: str, value: dict | None) -> dict | None:
    return {"ticker": ticker, "range": range_, **value} if value else None


def _store(key: tuple[str, str], value: dict | None) -> None:
    now = time.time()
    if len(_cache) >= MAX_CACHE:
        for k in [k for k, (exp, _) in _cache.items() if exp <= now]:
            del _cache[k]
        if len(_cache) >= MAX_CACHE:
            del _cache[min(_cache, key=lambda k: _cache[k][0])]
    _cache[key] = (now + (TTL if value else FAIL_TTL), value)
