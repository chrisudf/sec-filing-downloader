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
    split         近几天有拆股 / 合股时才有：{"day": 纽约日期, "ratio": 1 股变成几股}
取不到的票回 null，app 那一行接着显示扫描里的价。偶尔一次没取到、而几分钟前刚取到过的，接着给
那一份（time 照旧，看得出是几点的价）。
"""
from __future__ import annotations

import asyncio
import logging
import math
import time
from datetime import datetime, timezone
from urllib.parse import quote

import httpx

from app.core import tls
from app.core.common import bounded_lock
from app.mobile import limit as mobile_limit
from app.mobile import store

log = logging.getLogger("mobile_quotes")

URL = "https://query1.finance.yahoo.com/v8/finance/chart/{symbol}"
PARAMS = {"range": "1d", "interval": "1m", "includePrePost": "true"}
DAILY_PARAMS = {"range": "5d", "interval": "1d", "events": "split"}
PREV_TTL = 600.0            # 昨收一天只变一次（换了交易日马上重取，不等它过期）
TTL = 15.0                  # 取到的价，15 秒内直接用
FAIL_TTL = 60.0             # 取不到的，1 分钟内不再问
KEEP_GOOD = 300.0           # 上一次取到还不超过这么久：这次失败就接着用那一份
RETRY_TTL = 20.0            # 这种情况下隔多久再问
MAX_TICKERS = 60            # 一次最多问这么多只（名单上限之内）
CONCURRENCY = 8
TIMEOUT = 6.0
MAX_CACHE = 2000
SPLIT_DAYS = 7              # 拆股后这么多天内的报价带上 split
# 所有人加起来，每分钟最多去上游取这么多次
FETCH = ("quote_fetch", 600, 60.0)

_cache: dict[str, tuple[float, dict | None]] = {}
_good_at: dict[str, float] = {}                 # 代码 -> _cache 里那份价是什么时候取到的
_locks: dict[str, asyncio.Lock] = {}
# 代码 -> (过期时间, 昨收, 这个昨收是对哪个交易日说的)
_prev: dict[str, tuple[float, float, int]] = {}
# 代码 -> 最近一次拆股 / 合股。见过的都留着（也存进用户库，重启后读回来）：价值区是不是拆股前填的
# 要靠它判断，而日线只给最近 5 天。None = 还没从库里读
_splits: dict[str, dict] | None = None


def reset() -> None:
    global _splits
    _cache.clear()
    _good_at.clear()
    _splits = None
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


def split_from_daily(payload: dict) -> dict | None:
    """日线里最近一次拆股 / 合股：{"day": 当地日期, "ratio": 1 股变成几股}（1 拆 10 是 10，2 合 1 是 0.5）。"""
    try:
        result = payload["chart"]["result"][0]
        offset = int(result["meta"].get("gmtoffset") or 0)
        events = list(result["events"]["splits"].values())
        last = max(events, key=lambda e: e["date"])
        ratio = _num(last["numerator"]) / _num(last["denominator"])
        day = datetime.fromtimestamp(last["date"] + offset, timezone.utc).date().isoformat()
    except (KeyError, IndexError, TypeError, ValueError, AttributeError, OSError, OverflowError):
        return None
    return {"day": day, "ratio": round(ratio, 6)}


def split_label(split: dict) -> str:
    r = split["ratio"]
    return f"1 拆 {r:g}" if r >= 1 else f"{1 / r:g} 合 1"


def _since(day: str, now: float) -> float:
    return now - datetime.fromisoformat(day).replace(tzinfo=timezone.utc).timestamp()


def _all_splits() -> dict[str, dict]:
    global _splits
    if _splits is None:
        try:
            _splits = store.get_splits()
        except Exception:  # noqa: BLE001 —— 读不了库不能拖垮报价
            log.exception("读拆股记录失败")
            return {}
    return _splits


def known_split(ticker: str) -> dict | None:
    """取报价时见过的最近一次拆股；不联网。"""
    return _all_splits().get(ticker)


def _remember_split(ticker: str, split: dict) -> None:
    known = _all_splits()
    if known.get(ticker) == split:
        return
    known[ticker] = split
    try:
        store.save_split(ticker, split["day"], split["ratio"])
    except Exception:  # noqa: BLE001
        log.exception("存 %s 的拆股失败", ticker)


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
    try:
        meta = intraday["chart"]["result"][0]["meta"]
        reg_time = float(meta["regularMarketTime"])
        day = _day(reg_time, int(meta.get("gmtoffset") or 0))
    except (KeyError, IndexError, TypeError, ValueError):
        reg_time = day = None
    # 昨收是跟着 price 那个交易日走的：开盘前存下的是「前天」的收盘，一开盘就不能再用
    hit = _prev.get(ticker)
    prev = hit[1] if hit and now < hit[0] and hit[2] == day else None
    if prev is None:
        daily = await _get_json(client, ticker, DAILY_PARAMS) if reg_time else None
        prev = prev_close_from_daily(daily, reg_time) if daily else None
        split = split_from_daily(daily) if daily else None
        if split:
            await asyncio.to_thread(_remember_split, ticker, split)
        if prev:
            if len(_prev) >= MAX_CACHE:
                _prev.clear()
            _prev[ticker] = (now + PREV_TTL, prev, day)
    quote = parse(intraday, now, prev)
    split = known_split(ticker)
    if quote and split and _since(split["day"], now) < SPLIT_DAYS * 86400:
        quote["split"] = split
    return quote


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
            out[t] = _store(t, value)

    now = time.time()
    if all((hit := _cache.get(t)) and now < hit[0] for t in tickers):
        return {t: _cache[t][1] for t in tickers}       # 全在缓存里：不用建网络客户端
    async with httpx.AsyncClient(timeout=TIMEOUT, follow_redirects=True, verify=tls.context()) as client:
        await asyncio.gather(*(one(client, t) for t in tickers))
    return {t: out.get(t) for t in tickers}


def _store(ticker: str, value: dict | None) -> dict | None:
    """存下这次的结果，返回该给调用方的那一份（这次没取到、几分钟前取到过的，还是那一份）。"""
    now = time.time()
    if value is None:
        old = _cache.get(ticker)
        if old and old[1] and now - _good_at.get(ticker, 0) < KEEP_GOOD:
            _cache[ticker] = (now + RETRY_TTL, old[1])
            return old[1]
    if len(_cache) >= MAX_CACHE:
        for k in [k for k, (exp, _) in _cache.items() if exp <= now]:
            del _cache[k]
        if len(_cache) >= MAX_CACHE:
            del _cache[min(_cache, key=lambda k: _cache[k][0])]
        for k in [k for k in _good_at if k not in _cache]:
            del _good_at[k]
    _cache[ticker] = (now + (TTL if value else FAIL_TTL), value)
    if value:
        _good_at[ticker] = now
    return value
