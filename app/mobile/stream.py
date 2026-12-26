# -*- coding: utf-8 -*-
"""手机自选页的推送报价：服务器连一条 Yahoo 推送流，经 WebSocket 转给在线的手机。
上游可以换成 Finnhub（MOBILE_STREAM_SOURCE=finnhub + FINNHUB_TOKEN，见下面「上游」一节）。

为什么还要它（已经有 /api/m/quotes 了）：那个接口是服务器每 15 秒问一次 Yahoo，手机再每 15 秒
问一次服务器，最快也是 15 秒一跳。Yahoo 另有一条推送流，有成交就推（2026-12-03 盘前实测 NVDA
大约每秒一条），这里把它转给手机。

结构：
  - 上游：整个进程只连一条 wss://streamer.finance.yahoo.com，订阅所有在线用户名单的并集；
    断了按 1、2、4 … 60 秒退避重连。名单的并集变了就增量 subscribe / unsubscribe，
    另外每 15 秒把整份订阅重发一次（Yahoo 不重发会停推）。
  - 状态：每只票一份完整报价（和 /api/m/quotes 的一只票同一个形状，见 mobile_quotes）。
    底子来自 mobile_quotes.get_quotes（昨收、交易时段），推送来的成交叠上去（apply_tick）。
    推送流连着时每 60 秒、断着时每 15 秒再用 get_quotes 校一次底子 —— 断流期间手机照样
    15 秒一跳，不用自己退回轮询。
  - 下游：每秒最多给一台手机发一次，只发这一秒里变了的、它名单上的票。

推送消息只有价和时间，没有昨收，所以涨跌由这里按底子的昨收算。推送里的 market_hours：
0 盘前（proto3 默认值不上线，所以盘前的消息里根本没有这个字段）、1 常规、2 盘后；别的值丢掉。

协议（手机这一侧），全部是 JSON 文本帧：
  手机 -> {"token": "..."}                  连上后 10 秒内第一条，不对就以 4401 关闭
  手机 -> {"tickers": ["NVDA", ...]}        要看的票（最多 mobile_quotes.MAX_TICKERS 只）；
                                           随时可以再发一条换名单
  服务器 -> {"type": "quotes", "quotes": {代码: 报价 | null}, "live": bool}
                                           换名单后先回一份全量，之后只推变了的
  服务器 -> {"type": "status", "live": bool} 上游推送流连上 / 断开
  服务器 -> {"type": "error", "message": "..."}  名单不合法、太频繁、所有人加起来超过上游上限；连接不断
关闭码：4401 没登录 / token 失效，4403 服务器关了推送（MOBILE_STREAM=0），
        4429 连接太多，1003 发来的不是 JSON。手机遇到任何关闭都退回 /api/m/quotes 轮询。
"""
from __future__ import annotations

import asyncio
import base64
import contextlib
import json
import logging
import os
from datetime import datetime, timezone
from zoneinfo import ZoneInfo

from app.mobile import quotes as mobile_quotes

log = logging.getLogger(__name__)

UPSTREAM_URL = "wss://streamer.finance.yahoo.com/?version=2"
FINNHUB_URL = "wss://ws.finnhub.io?token="
FINNHUB_MAX_SYMBOLS = 50    # 免费档 WebSocket 最多 50 只（finnhub.io/pricing，2026-12-04 读）
FLUSH = 1.0                 # 每台手机每秒最多收一次
REFRESH_LIVE = 60.0         # 推送流连着时，多久用 get_quotes 校一次底子
REFRESH_DOWN = 15.0         # 推送流断着时（这时底子就是唯一的价源）
HEARTBEAT = 15.0            # 多久重发一次整份订阅
BACKOFF_MIN = 1.0
BACKOFF_MAX = 60.0
SEND_TIMEOUT = 5.0          # 给一台手机发不出去超过这么久就断开它，别拖住别人
MAX_CLIENTS = 200
MAX_PER_USER = 3
MAX_SYMBOLS = 500           # 上游最多订阅这么多只
SESSIONS = {0: "pre", 1: "regular", 2: "post"}
NY = ZoneInfo("America/New_York")


def enabled() -> bool:
    return os.environ.get("MOBILE_STREAM", "1").strip().lower() not in ("0", "false", "no")


def source_name() -> str:
    """MOBILE_STREAM_SOURCE：yahoo（默认）或 finnhub（要 FINNHUB_TOKEN）。"""
    return os.environ.get("MOBILE_STREAM_SOURCE", "yahoo").strip().lower() or "yahoo"


class Full(Exception):
    """连接数到上限。"""


class TooMany(Exception):
    """所有人的名单加起来超过上游能订阅的只数。"""


class SourceConfigError(Exception):
    """上游配置不对（比如选了 Finnhub 没给 token）。不是 ValueError：接口那边把 ValueError 当成
    手机发来的坏 JSON（1003），配置问题要当成「服务器没开推送」（4403），让 app 退回轮询。"""


# --------------------------------------------------------------------------
# 纯函数：解码、把一笔成交叠到报价上
# --------------------------------------------------------------------------

def decode(raw) -> dict | None:
    """上游一帧 -> {"id", "price", "time"（秒）, "session"}。认不出的回 None。"""
    try:
        from yfinance.pricing_pb2 import PricingData
        p = PricingData()
        p.ParseFromString(base64.b64decode(json.loads(raw)["message"]))
    except Exception:       # noqa: BLE001 —— 上游给什么都不能把转发拖垮
        return None
    price = mobile_quotes._num(p.price)
    session = SESSIONS.get(p.market_hours)
    if not p.id or price is None or p.time <= 0 or session is None:
        return None
    return {"id": p.id, "price": round(price, 4), "time": p.time / 1000, "session": session}


def _ny_day(ts: float):
    return datetime.fromtimestamp(ts, NY).date()


def _utc_day(ts: float):
    return datetime.fromtimestamp(ts, timezone.utc).date()


def day_of(ticker: str):
    """这只票的「一天」怎么算：BTC-USD 这类全天交易的，Yahoo 按 UTC 换日；别的按纽约日期。"""
    return _utc_day if ticker.endswith("-USD") else _ny_day


def freshness(q: dict | None) -> float:
    """一份报价里最新那笔成交的时间。"""
    if not q:
        return 0.0
    return max(q.get("time") or 0, (q.get("ext") or {}).get("time") or 0)


def apply_tick(q: dict | None, tick: dict, day=_ny_day) -> dict | None:
    """把一笔成交叠到报价上，回新的报价；没有底子、或这笔不比已有的新，回 None。

    常规时段：换 price，涨跌对 prev_close；成交落在 price 那天之后的一天（新的一天开盘），
    昨收顺移成原来的 price —— 盘前取的底子里 prev_close 还是前天的。
    盘前 / 盘后：只换 ext（涨跌相对 price），price 和它的涨跌不动，和 /api/m/quotes 一致。"""
    if not q or not q.get("price"):
        return None
    ts, price, session = tick["time"], tick["price"], tick["session"]
    if q.get("time") and ts <= q["time"]:
        return None
    if session == "regular":
        prev = q.get("prev_close")
        if q.get("time") and day(ts) > day(q["time"]):
            prev = q["price"]
        return {**q, "price": price, "prev_close": prev,
                "change": round(price - prev, 4) if prev else None,
                "change_pct": mobile_quotes._pct(price, prev),
                "time": int(ts), "ext": None, "market": "regular"}
    ext = q.get("ext")
    if ext and ts <= ext.get("time", 0):
        return None
    return {**q, "ext": {"session": session, "price": price,
                         "change_pct": mobile_quotes._pct(price, q["price"]), "time": int(ts)},
            "market": session}


def merge(cur: dict | None, fresh: dict | None, day=_ny_day) -> dict | None:
    """定期校底子：新取的不比现有的旧就整份换掉；旧了（推送流更快）只更新交易时段和昨收。
    昨收只在两份的 price 是同一个交易日时才换：隔了一天的底子，昨收是对前一天说的。
    新取的失败（None）就留着现有的。"""
    if fresh is None:
        return cur
    if cur is None or freshness(fresh) >= freshness(cur):
        return fresh
    out = {**cur, "market": fresh.get("market", cur.get("market"))}
    prev, price = fresh.get("prev_close"), cur.get("price")
    if prev and price and cur.get("time") and fresh.get("time") and day(cur["time"]) == day(fresh["time"]):
        out.update(prev_close=prev, change=round(price - prev, 4),
                   change_pct=mobile_quotes._pct(price, prev))
    return out


# --------------------------------------------------------------------------
# 上游：Yahoo（默认，不要 key）/ Finnhub（免费 key，最多 50 只，只许个人使用）
#
# 一个上游要回答：连哪、我们的代码在它那里叫什么、订阅 / 退订发什么、要不要定时重发订阅、
# 一帧里有哪些成交（统一成 decode 的形状：{"id", "price", "time"（秒）, "session"}）。
# --------------------------------------------------------------------------

class YahooSource:
    name = "yahoo"
    resubscribe = True              # Yahoo 不重发订阅会停推

    @property
    def max_symbols(self) -> int:
        return MAX_SYMBOLS

    def url(self) -> str:
        return UPSTREAM_URL

    def symbol(self, ticker: str) -> str:
        return mobile_quotes.yahoo_symbol(ticker)

    def subscribe(self, symbols: list[str]) -> list[dict]:
        return [{"subscribe": symbols}] if symbols else []

    def unsubscribe(self, symbols: list[str]) -> list[dict]:
        return [{"unsubscribe": symbols}] if symbols else []

    def ticks(self, raw) -> list[dict]:
        t = decode(raw)
        return [t] if t else []


def ny_session(ts: float) -> str | None:
    """按纽约时间推交易时段（Finnhub 的成交不带时段）：工作日 4:00–9:30 盘前、9:30–16:00 常规、
    16:00–20:00 盘后；夜盘和周末回 None（丢掉，和 Yahoo 那边认不出的时段一样处理）。
    节假日不认：那天没有常规成交，推不进来。"""
    d = datetime.fromtimestamp(ts, NY)
    if d.weekday() >= 5:
        return None
    m = d.hour * 60 + d.minute
    if 4 * 60 <= m < 9 * 60 + 30:
        return "pre"
    if 9 * 60 + 30 <= m < 16 * 60:
        return "regular"
    if 16 * 60 <= m < 20 * 60:
        return "post"
    return None


class FinnhubSource:
    """wss://ws.finnhub.io?token=…；一只一条 {"type":"subscribe","symbol":…}；
    推来 {"type":"trade","data":[{"s","p","t"(毫秒),"v"}…]}，另有 {"type":"ping"}（保活用，
    官方文档和示例都不回 pong；协议层的 ping/pong 由 websockets 库每 20 秒做）。
    一个 key 同时只能开一条连接：本机调试和线上别用同一个 key。
    代码里带冒号的（BINANCE:BTCUSDT 之类）是加密货币，全天按常规时段算。"""
    name = "finnhub"
    resubscribe = False
    max_symbols = FINNHUB_MAX_SYMBOLS

    def __init__(self, token: str):
        if not token:
            raise SourceConfigError("MOBILE_STREAM_SOURCE=finnhub 要设 FINNHUB_TOKEN")
        self._token = token

    def url(self) -> str:
        return FINNHUB_URL + self._token

    def symbol(self, ticker: str) -> str:
        # Yahoo 写法的加密货币（BTC-USD）在 Finnhub 没有美元对，拿币安的 USDT 对代替（差几个基点）；
        # 股票照原样，BRK.B 在 Finnhub 就是 BRK.B
        if ticker.endswith("-USD"):
            return f"BINANCE:{ticker[:-4]}USDT"
        return ticker

    def subscribe(self, symbols: list[str]) -> list[dict]:
        return [{"type": "subscribe", "symbol": s} for s in symbols]

    def unsubscribe(self, symbols: list[str]) -> list[dict]:
        return [{"type": "unsubscribe", "symbol": s} for s in symbols]

    def ticks(self, raw) -> list[dict]:
        try:
            msg = json.loads(raw)
            data = msg.get("data") if msg.get("type") == "trade" else None
        except Exception:               # noqa: BLE001
            return []
        last: dict[str, dict] = {}      # 一帧里同一只可能有几十笔，只留最新那笔
        for d in data or []:
            try:
                sym, price, t = d["s"], mobile_quotes._num(d["p"]), d["t"] / 1000
            except Exception:           # noqa: BLE001
                continue
            if not sym or price is None or t <= 0:
                continue
            session = "regular" if ":" in sym else ny_session(t)
            if session is None:
                continue
            if sym not in last or t >= last[sym]["time"]:
                last[sym] = {"id": sym, "price": round(price, 4), "time": t, "session": session}
        return list(last.values())


def make_source():
    if source_name() == "finnhub":
        return FinnhubSource(os.environ.get("FINNHUB_TOKEN", "").strip())
    return YahooSource()


# --------------------------------------------------------------------------
# 中枢
# --------------------------------------------------------------------------

class Client:
    def __init__(self, send, user: dict, close=None, kick=None):
        self.send = send                # async (dict) -> None
        self.close = close              # async () -> None：被中枢踢掉时关掉连接
        self.kick = kick                # async () -> None：这个人的登录被作废时关掉连接（没给就用 close）
        self.user = user
        self.tickers: list[str] = []


def _ws_connect(url):
    from websockets.asyncio.client import connect
    return connect(url, open_timeout=10, ping_interval=20, ping_timeout=20)


class Hub:
    def __init__(self, connect=None, snapshot=None, source=None):
        self._connect = connect or _ws_connect
        self._source = source
        self._snapshot = snapshot or mobile_quotes.get_quotes
        self.clients: list[Client] = []
        self.state: dict[str, dict | None] = {}
        self.dirty: set[str] = set()
        self.live = False
        self._status_dirty = False
        self._ws = None
        self._subscribed: set[str] = set()      # 已经向上游订阅的上游代码
        # 上游代码 -> 我们的代码。可能不止一个：BRK.B 和 BRK-B 在 Yahoo 上是同一只
        self._from_up: dict[str, list[str]] = {}
        self._tasks: list[asyncio.Task] = []

    @property
    def src(self):
        """上游在第一次用到时才按环境变量挑（模块导入时就建 hub，测试和部署都在那之后设变量）。"""
        if self._source is None:
            self._source = make_source()
        return self._source

    def ready(self) -> bool:
        """上游配置能用。不能用时记一条错误，接口按「没开推送」（4403）处理。"""
        try:
            self.src
        except SourceConfigError as e:
            log.error("报价推送没开：%s", e)
            return False
        return True

    # ---- 手机进出 ----

    def join(self, client: Client) -> None:
        if len(self.clients) >= MAX_CLIENTS or sum(
                c.user["id"] == client.user["id"] for c in self.clients) >= MAX_PER_USER:
            raise Full
        self.clients.append(client)

    async def leave(self, client: Client) -> None:
        if client in self.clients:
            self.clients.remove(client)
        self._forget_unwanted()
        if not self.clients:
            await self.stop()
        else:
            await self._sync_upstream()

    async def kick_user(self, uid: int) -> int:
        """这个人的登录全被作废了（管理员让他退出、停用、删号）：他连着的手机马上断开，
        不等下一次重查 token。返回断了几条。"""
        mine = [c for c in self.clients if c.user["id"] == uid]
        for c in mine:
            shut = c.kick or c.close
            if shut:
                with contextlib.suppress(Exception):
                    await shut()
            await self.leave(c)
        return len(mine)

    async def set_tickers(self, client: Client, tickers: list[str]) -> None:
        others = {t for c in self.clients if c is not client for t in c.tickers}
        if len(others | set(tickers)) > self.src.max_symbols:
            raise TooMany
        client.tickers = list(tickers)
        self._forget_unwanted()             # 换下去的票不留旧价：换回来时重新取底子
        missing = [t for t in tickers if t not in self.state]
        if missing:
            fresh = await self._snapshot(missing)
            for t in missing:
                self.state[t] = merge(self.state.get(t), fresh.get(t), day_of(t))
        await client.send({"type": "quotes", "live": self.live,
                           "quotes": {t: self.state.get(t) for t in tickers}})
        self._start()
        await self._sync_upstream()

    def wanted(self) -> list[str]:
        seen: dict[str, None] = {}
        for c in self.clients:
            seen.update(dict.fromkeys(c.tickers))
        return list(seen)

    def _forget_unwanted(self) -> None:
        wanted = set(self.wanted())
        for t in [t for t in self.state if t not in wanted]:
            del self.state[t]
        self.dirty &= wanted

    # ---- 后台 ----

    def _start(self) -> None:
        if not self._tasks:
            self._tasks = [asyncio.create_task(f()) for f in (self._upstream, self._flusher,
                                                              self._refresher)]

    async def stop(self) -> None:
        # 先把共用的状态清干净再等旧任务收尾：等的这一会儿可能又有手机连上来，
        # 等完再清，清掉的就是它的底子和订阅
        tasks, self._tasks = self._tasks, []
        self._ws, self._subscribed, self.live = None, set(), False
        self.state.clear()
        self.dirty.clear()
        # 后台任务自己踢掉最后一台手机时，别取消、也别等自己：它发现自己不在 _tasks 里会退出
        me = asyncio.current_task()
        others = [t for t in tasks if t is not me]
        for t in others:
            t.cancel()
        for t in others:
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await t

    async def _sync_upstream(self) -> None:
        want: dict[str, list[str]] = {}
        for t in self.wanted():
            want.setdefault(self.src.symbol(t), []).append(t)
        self._from_up = want
        ws = self._ws
        if ws is None:
            return
        add = sorted(set(want) - self._subscribed)
        drop = sorted(self._subscribed - set(want))
        self._subscribed = set(want)
        with contextlib.suppress(Exception):    # 发不出去说明断了，重连时会整份重订
            for m in self.src.subscribe(add) + self.src.unsubscribe(drop):
                await ws.send(json.dumps(m))

    def _set_live(self, live: bool) -> None:
        if live != self.live:
            self.live = live
            self._status_dirty = True

    async def _upstream(self) -> None:
        backoff = BACKOFF_MIN
        while True:
            try:
                async with self._connect(self.src.url()) as ws:
                    self._ws, self._subscribed = ws, set()
                    await self._sync_upstream()
                    self._set_live(True)
                    backoff = BACKOFF_MIN
                    beat = asyncio.create_task(self._heartbeat(ws))
                    try:
                        async for raw in ws:
                            self.on_raw(raw)
                    finally:
                        beat.cancel()
            except asyncio.CancelledError:
                raise
            except Exception as e:      # noqa: BLE001
                # 只记异常类型和它自己的话，不记地址：Finnhub 的 token 在地址里
                log.warning("报价推送流（%s）断开：%s", self.src.name, e)
            self._ws = None
            self._set_live(False)
            await asyncio.sleep(backoff)
            backoff = min(backoff * 2, BACKOFF_MAX)

    async def _heartbeat(self, ws) -> None:
        while True:
            await asyncio.sleep(HEARTBEAT)
            if self._subscribed and self.src.resubscribe:
                for m in self.src.subscribe(sorted(self._subscribed)):
                    await ws.send(json.dumps(m))

    def on_raw(self, raw) -> None:
        for tick in self.src.ticks(raw):
            for t in self._from_up.get(tick["id"], []):
                q = apply_tick(self.state.get(t), tick, day_of(t))
                if q is not None:
                    self.state[t] = q
                    self.dirty.add(t)

    async def refresh(self) -> None:
        wanted = self.wanted()
        for i in range(0, len(wanted), mobile_quotes.MAX_TICKERS):
            chunk = wanted[i:i + mobile_quotes.MAX_TICKERS]
            fresh = await self._snapshot(chunk)
            for t in chunk:
                if t not in self.state and t not in self.wanted():
                    continue                    # 取的这一会儿没人要了
                new = merge(self.state.get(t), fresh.get(t), day_of(t))
                if new != self.state.get(t):
                    self.state[t] = new
                    self.dirty.add(t)

    async def _refresher(self) -> None:
        # 每秒看一眼该不该校：推送流刚断时不用等完一整个 60 秒
        last = asyncio.get_running_loop().time()
        while True:
            await asyncio.sleep(1.0)
            now = asyncio.get_running_loop().time()
            if now - last < (REFRESH_LIVE if self.live else REFRESH_DOWN):
                continue
            last = now
            try:
                await self.refresh()
            except Exception as e:      # noqa: BLE001
                log.warning("报价校准失败：%s", e)

    async def flush(self) -> None:
        dirty, self.dirty = self.dirty, set()
        status, self._status_dirty = self._status_dirty, False

        async def one(c: Client) -> Client | None:
            msgs = []
            if status:
                msgs.append({"type": "status", "live": self.live})
            mine = [t for t in c.tickers if t in dirty]
            if mine:
                msgs.append({"type": "quotes", "live": self.live,
                             "quotes": {t: self.state.get(t) for t in mine}})
            try:
                for m in msgs:
                    await asyncio.wait_for(c.send(m), SEND_TIMEOUT)
            except Exception:           # noqa: BLE001 —— 发不出去：踢掉，它那头会重连
                return c
            return None

        # 各台手机同时发：一台卡住最多拖 SEND_TIMEOUT，不会一台接一台地排队
        dead = [c for c in await asyncio.gather(*(one(c) for c in list(self.clients))) if c]
        for c in dead:
            if c.close:
                with contextlib.suppress(Exception):
                    await c.close()
            await self.leave(c)

    async def _flusher(self) -> None:
        me = asyncio.current_task()
        while me in self._tasks:
            await asyncio.sleep(FLUSH)
            await self.flush()


hub = Hub()
