# -*- coding: utf-8 -*-
"""手机自选页的实时报价：经服务器向 Yahoo 取，按代码缓存 15 秒。

为什么经服务器转一道，而不是让 app 直接去 Yahoo 取：
  - 缓存是所有人共用的：不管多少台手机开着自选页，每只票每 15 秒最多问上游一次，
    不容易被限流
  - 上游只看得到服务器在取哪些代码，分不出是谁的名单
  - 换行情源只改这一个文件，app 不用发版

数据源是 Yahoo 的图表接口（v8/finance/chart），不用 cookie。一只票取两份：
  - 1 分钟线（带盘前盘后）：现价、盘前 / 盘后价、交易时段，缓存 15 秒
  - 近 5 天日线：上一个交易日收盘，缓存 10 分钟。1 分钟线 meta 里的 previousClose 不可信
    （2026-12-03 实测 NVDA 给 156.42，日线和 TradingView 都是 156.67），所以昨收只认日线
它不是正式开放的接口，条款只允许个人使用：自己用没问题，对外分发前要换成有授权的源。

一只票回的字段：
    price         常规时段最新价（收盘后 = 当天收盘）
    prev_close    上一个交易日收盘
    change / change_pct  price 相对 prev_close
    time          price 的时间（epoch 秒）
    ext           盘前 / 盘后有成交时：{"session": "pre"|"post", "price", "change_pct"（相对 price）, "time"}；
                  没有则为 null
    market        现在处在哪一段：pre / regular / post / closed（按这只票交易所的时段算）
取不到的票回 null，app 那一行接着显示扫描里的价。
"""
from __future__ import annotations

import asyncio
import math
import time
from urllib.parse import quote

import httpx

from app.core.common import bounded_lock
from app.mobile import limit as mobile_limit

URL = "https://query1.finance.yahoo.com/v8/finance/chart/{symbol}"
PARAMS = {"range": "1d", "interval": "1m", "includePrePost": "true"}
DAILY_PARAMS = {"range": "5d", "interval": "1d"}
PREV_TTL = 600.0            # 昨收一天只变一次
TTL = 15.0                  # 取到的价，15 秒内直接用
FAIL_TTL = 60.0             # 取不到的，1 分钟内不再问
MAX_TICKERS = 60            # 一次最多问这么多只（名单上限之内）
CONCURRENCY = 8
TIMEOUT = 6.0
MAX_CACHE = 2000
# 所有人加起来，每分钟最多去上游取这么多次
FETCH = ("quote_fetch", 600, 60.0)

_cache: dict[str, tuple[float, dict | None]] = {}
_locks: dict[str, asyncio.Lock] = {}
_prev: dict[str, tuple[float, float]] = {}      # 代码 -> (过期时间, 昨收)


def reset() -> None:
    _cache.clear()
    _locks.clear()
    _prev.clear()


def yahoo_symbol(ticker: str) -> str:
    """BRK.B 在 Yahoo 上是 BRK-B。"""
    return ticker.replace(".", "-")


def _num(v) -> float | None:
    if isinstance(v, bool) or not isinstance(v, (int, float)):
        return None
    v = float(v)
    return v if math.isfinite(v) and v > 0 else None


def _pct(a: float, b: float | None) -> float | None:
    return round((a / b - 1) * 100, 2) if b else None


def _session(periods: dict, ts: float) -> str:
    """ts 落在当天哪一段。"""
    def inside(name):
        p = periods.get(name) or {}
        return isinstance(p.get("start"), (int, float)) and p["start"] <= ts < p.get("end", 0)
    for name in ("regular", "pre", "post"):
        if inside(name):
            return name
    return "closed"


def _day(ts: float, offset: int) -> int:
    """交易所当地日期（按天数计）。"""
    return int((ts + offset) // 86400)


def prev_close_from_daily(payload: dict, reg_time: float) -> float | None:
    """近几天日线里，常规时段最后一笔（reg_time）那天之前最近一天的收盘。

    故意按 reg_time 而不是「现在」找：昨收是 price（= regularMarketPrice）的参照。盘前时
    price 还是上一个交易日的收盘，它的涨跌就该对再前一天 —— 和 TradingView 盘前显示的一样
    （2026-12-03 盘前 NVDA 151.72 / −4.95，对 12-01 的 156.67）。盘前相对 price 的涨跌在 ext 里。
    按「现在」找的话盘前会拿 price 自己当昨收，涨跌恒为 0。"""
    try:
        result = payload["chart"]["result"][0]
        offset = int(result["meta"].get("gmtoffset") or 0)
        stamps = result.get("timestamp") or []
        closes = result["indicators"]["quote"][0]["close"]
    except (KeyError, IndexError, TypeError, ValueError):
        return None
    today = _day(reg_time, offset)
    for ts, c in zip(reversed(stamps), reversed(closes)):
        if isinstance(ts, (int, float)) and _day(ts, offset) < today and _num(c):
            return round(float(c), 4)
    return None


def parse(payload: dict, now: float, prev_close: float | None = None) -> dict | None:
    """Yahoo 图表接口（1 分钟线）的返回 -> 一只票的报价。认不出来的回 None。
    prev_close 是从日线取的昨收；没有时退回 meta 里的（不太准，见文件头）。"""
    try:
        result = payload["chart"]["result"][0]
        meta = result["meta"]
    except (KeyError, IndexError, TypeError):
        return None
    price = _num(meta.get("regularMarketPrice"))
    if price is None:
        return None
    prev = (_num(prev_close) or _num(meta.get("previousClose"))
            or _num(meta.get("chartPreviousClose")))
    periods = meta.get("currentTradingPeriod") or {}
    reg_time = meta.get("regularMarketTime")

    ext = None
    stamps = result.get("timestamp") or []
    closes = ((result.get("indicators") or {}).get("quote") or [{}])[0].get("close") or []
    for ts, c in zip(reversed(stamps), reversed(closes)):
        c = _num(c)
        if c is None or not isinstance(ts, (int, float)):
            continue
        # 最后一笔成交落在盘前或盘后、而且晚于常规时段最后一笔，才算盘前 / 盘后价
        session = _session(periods, ts)
        if session in ("pre", "post") and (not isinstance(reg_time, (int, float)) or ts > reg_time):
            ext = {"session": session, "price": round(c, 4), "change_pct": _pct(c, price),
                   "time": int(ts)}
        break

    return {
        "price": round(price, 4),
        "prev_close": round(prev, 4) if prev else None,
        "change": round(price - prev, 4) if prev else None,
        "change_pct": _pct(price, prev),
        "time": int(reg_time) if isinstance(reg_time, (int, float)) else None,
        "ext": ext,
        "market": _session(periods, now),
    }


async def _get_json(client: httpx.AsyncClient, ticker: str, params: dict) -> dict | None:
    if mobile_limit.limiter.allow(FETCH, "all"):
        return None                         # 全局额度用完：这一轮当取不到
    try:
        r = await client.get(URL.format(symbol=quote(yahoo_symbol(ticker), safe="-")),
                             params=params, headers={"User-Agent": "Mozilla/5.0"})
        return r.json() if r.status_code == 200 else None
    except (httpx.HTTPError, ValueError):
        return None


async def _fetch(client: httpx.AsyncClient, ticker: str) -> dict | None:
    intraday = await _get_json(client, ticker, PARAMS)
    if intraday is None:
        return None
    now = time.time()
    hit = _prev.get(ticker)
    prev = hit[1] if hit and now < hit[0] else None
    if prev is None:
        try:
            reg_time = float(intraday["chart"]["result"][0]["meta"]["regularMarketTime"])
        except (KeyError, IndexError, TypeError, ValueError):
            reg_time = None
        daily = await _get_json(client, ticker, DAILY_PARAMS) if reg_time else None
        prev = prev_close_from_daily(daily, reg_time) if daily else None
        if prev:
            if len(_prev) >= MAX_CACHE:
                _prev.clear()
            _prev[ticker] = (now + PREV_TTL, prev)
    return parse(intraday, now, prev)


async def get_quotes(tickers: list[str], fetch=None) -> dict[str, dict | None]:
    """一批代码的报价。缓存命中的直接回，其余并发去取（同一只票同时只取一次）。
    fetch(client, ticker) 可替换，测试用。"""
    fetch = fetch or _fetch
    out: dict[str, dict | None] = {}
    sem = asyncio.Semaphore(CONCURRENCY)

    async def one(client, t):
        hit = _cache.get(t)
        if hit and time.time() < hit[0]:
            out[t] = hit[1]
            return
        lock = bounded_lock(_locks, t)
        async with lock:
            hit = _cache.get(t)
            if hit and time.time() < hit[0]:
                out[t] = hit[1]
                return
            async with sem:
                value = await fetch(client, t)
            _store(t, value)
            out[t] = value

    async with httpx.AsyncClient(timeout=TIMEOUT, follow_redirects=True) as client:
        await asyncio.gather(*(one(client, t) for t in tickers))
    return {t: out.get(t) for t in tickers}


def _store(ticker: str, value: dict | None) -> None:
    now = time.time()
    if len(_cache) >= MAX_CACHE:
        for k in [k for k, (exp, _) in _cache.items() if exp <= now]:
            del _cache[k]
        if len(_cache) >= MAX_CACHE:
            del _cache[min(_cache, key=lambda k: _cache[k][0])]
    _cache[ticker] = (now + (TTL if value else FAIL_TTL), value)
