# -*- coding: utf-8 -*-
"""推送报价：解码上游消息、把成交叠到报价上、中枢的订阅 / 分发 / 踢人、WebSocket 接口。

全部不联网：上游推送流和 get_quotes 都换成假的。时间是编的一天（2026-12-02，美东 EST）。"""
import asyncio
import base64
import json

import pytest
from starlette.websockets import WebSocketDisconnect

from app.mobile import stream as ms
from tests.mobile.test_mobile_service import env  # noqa: F401 —— fixture

PRE, OPEN, CLOSE = 1796288400, 1796308200, 1796331600     # 12/02 04:00 09:30 16:00 美东
DAY = 86400


def raw(sym, price, ts, hours=None):
    """上游一帧：JSON 外壳 + base64 的 protobuf。hours=None 就不写这个字段（盘前就是这样）。"""
    from yfinance.pricing_pb2 import PricingData
    p = PricingData(id=sym, price=price, time=int(ts * 1000))
    if hours is not None:
        p.market_hours = hours
    return json.dumps({"type": "pricing",
                       "message": base64.b64encode(p.SerializeToString()).decode()})


def quote(price=151.72, prev=156.67, t=CLOSE, ext=None, market="closed"):
    return {"price": price, "prev_close": prev, "change": round(price - prev, 4),
            "change_pct": round((price / prev - 1) * 100, 2), "time": t, "ext": ext, "market": market}


# --------------------------------------------------------------------------
# 解码
# --------------------------------------------------------------------------

def test_decode_sessions():
    assert ms.decode(raw("NVDA", 147.61, PRE + DAY + 60)) == {
        "id": "NVDA", "price": 147.61, "time": PRE + DAY + 60, "session": "pre"}
    assert ms.decode(raw("NVDA", 150, OPEN, 1))["session"] == "regular"
    assert ms.decode(raw("NVDA", 150, CLOSE + 60, 2))["session"] == "post"


@pytest.mark.parametrize("frame", [
    "not json", json.dumps({"message": "%%%"}), json.dumps({}),
    raw("NVDA", 150, OPEN, 3),          # 不认识的时段
    raw("NVDA", 0, OPEN, 1), raw("", 150, OPEN, 1), raw("NVDA", 150, 0, 1)])
def test_decode_rejects(frame):
    assert ms.decode(frame) is None


# --------------------------------------------------------------------------
# 叠成交
# --------------------------------------------------------------------------

def test_premarket_tick_goes_to_ext_only():
    q = ms.apply_tick(quote(), {"price": 147.39, "time": PRE + DAY + 60, "session": "pre"})
    assert q["price"] == 151.72 and q["change"] == pytest.approx(-4.95)        # 常规价不动
    assert q["ext"] == {"session": "pre", "price": 147.39, "change_pct": -2.85,
                        "time": PRE + DAY + 60}
    assert q["market"] == "pre"


def test_regular_tick_on_a_new_day_rolls_prev_close():
    # 底子是 12/03 盘前取的：price = 12/02 收盘，prev_close = 12/01 收盘。12/03 开盘第一笔：
    # 昨收要变成 12/02 的 151.72，不能还对 12/01
    pre = quote(ext={"session": "pre", "price": 147.39, "change_pct": -2.85, "time": PRE + DAY})
    q = ms.apply_tick(pre, {"price": 150.0, "time": OPEN + DAY + 5, "session": "regular"})
    assert q["prev_close"] == 151.72 and q["change"] == pytest.approx(-1.72)
    assert q["change_pct"] == pytest.approx(-1.13, abs=0.01)
    assert q["ext"] is None and q["market"] == "regular" and q["time"] == OPEN + DAY + 5
    # 同一天里接着来的一笔：昨收不再动
    q2 = ms.apply_tick(q, {"price": 151.0, "time": OPEN + DAY + 9, "session": "regular"})
    assert q2["prev_close"] == 151.72 and q2["change"] == pytest.approx(-0.72)


def test_stale_ticks_and_missing_base_are_ignored():
    base = quote(t=OPEN + 100, market="regular")
    assert ms.apply_tick(base, {"price": 1.0, "time": OPEN + 50, "session": "regular"}) is None
    with_ext = quote(ext={"session": "post", "price": 152, "change_pct": 0.2, "time": CLOSE + 600})
    assert ms.apply_tick(with_ext, {"price": 1.0, "time": CLOSE + 300, "session": "post"}) is None
    assert ms.apply_tick(None, {"price": 1.0, "time": OPEN, "session": "regular"}) is None


def test_merge_keeps_the_newer_price():
    streamed = quote(price=150.0, t=OPEN + 600, market="regular")
    older = quote(price=149.0, t=OPEN + 300, market="post")
    assert ms.merge(streamed, older) == {**streamed, "market": "post"}     # 只拿交易时段
    newer = quote(price=148.0, t=OPEN + 900, market="regular")
    assert ms.merge(streamed, newer) == newer
    assert ms.merge(streamed, None) == streamed                            # 取不到留着
    assert ms.merge(None, older) == older


# --------------------------------------------------------------------------
# 中枢
# --------------------------------------------------------------------------

class FakeUpstream:
    """假推送流：记下发上去的订阅；push() 往下游塞一帧。"""

    def __init__(self):
        self.sent, self.opened = [], 0
        self.q = None

    def __call__(self, url):
        return self

    async def __aenter__(self):
        self.opened += 1
        self.q = asyncio.Queue()
        return self

    async def __aexit__(self, *a):
        return False

    async def send(self, text):
        self.sent.append(json.loads(text))

    def push(self, frame):
        self.q.put_nowait(frame)

    def __aiter__(self):
        return self

    async def __anext__(self):
        return await self.q.get()


def snapshot_of(prices):
    calls = []

    async def snap(tickers):
        calls.append(list(tickers))
        return {t: (quote(price=prices[t], prev=prices[t], t=OPEN + 60, market="regular")
                    if t in prices else None) for t in tickers}
    snap.calls = calls
    return snap


class Inbox:
    def __init__(self, user_id=1):
        self.msgs, self.user = [], {"id": user_id}

    async def send(self, m):
        self.msgs.append(m)


async def _settle():
    for _ in range(5):
        await asyncio.sleep(0)


def test_hub_subscribes_union_pushes_only_changes_and_cleans_up():
    up = FakeUpstream()
    hub = ms.Hub(connect=up, snapshot=snapshot_of({"AAA": 10.0, "BRK.B": 500.0}))

    async def run():
        a, b = Inbox(1), Inbox(2)
        ca, cb = ms.Client(a.send, a.user), ms.Client(b.send, b.user)
        hub.join(ca)
        hub.join(cb)
        await hub.set_tickers(ca, ["AAA", "BRK.B"])
        await hub.set_tickers(cb, ["BRK.B", "ZZZ"])
        await _settle()
        # 换名单先回一份全量；ZZZ 取不到是 null
        assert a.msgs[0]["type"] == "quotes" and set(a.msgs[0]["quotes"]) == {"AAA", "BRK.B"}
        assert b.msgs[0]["quotes"]["ZZZ"] is None
        # 上游按 Yahoo 的写法订阅并集
        subscribed = {s for m in up.sent for s in m.get("subscribe", [])}
        assert subscribed == {"AAA", "BRK-B", "ZZZ"} and hub.live
        # BRK-B 来了一笔：两台都关心，只推这一只；AAA 没变不推
        up.push(raw("BRK-B", 505.0, OPEN + 120, 1))
        await _settle()
        a.msgs.clear()
        b.msgs.clear()
        await hub.flush()
        assert [m["type"] for m in a.msgs] in (["status", "quotes"], ["quotes"])
        qa = next(m for m in a.msgs if m["type"] == "quotes")
        assert list(qa["quotes"]) == ["BRK.B"] and qa["quotes"]["BRK.B"]["price"] == 505.0
        assert next(m for m in b.msgs if m["type"] == "quotes")["quotes"]["BRK.B"]["price"] == 505.0
        # 没变化就什么都不发
        a.msgs.clear()
        await hub.flush()
        assert a.msgs == []
        # b 走了：ZZZ 没人要了，退订、状态里清掉
        await hub.leave(cb)
        assert {"unsubscribe": ["ZZZ"]} in up.sent and "ZZZ" not in hub.state
        # 最后一台走了：后台全停
        await hub.leave(ca)
        assert hub._tasks == [] and hub.state == {} and not hub.live

    asyncio.run(run())


def test_hub_refresh_fills_in_when_stream_is_down():
    prices = {"AAA": 10.0}
    snap = snapshot_of(prices)
    hub = ms.Hub(connect=FakeUpstream(), snapshot=snap)

    async def run():
        a = Inbox()
        c = ms.Client(a.send, a.user)
        hub.join(c)
        await hub.set_tickers(c, ["AAA"])
        prices["AAA"] = 11.0
        snap.calls.clear()
        await hub.refresh()
        assert snap.calls == [["AAA"]] and "AAA" in hub.dirty
        # 时间戳一样（推送流比校准快的情况）：留着现有的价
        hub.state["AAA"] = {**hub.state["AAA"], "price": 12.0, "time": OPEN + 999}
        await hub.refresh()
        assert hub.state["AAA"]["price"] == 12.0
        await hub.stop()

    asyncio.run(run())


def test_hub_limits_and_kicks_broken_clients():
    hub = ms.Hub(connect=FakeUpstream(), snapshot=snapshot_of({"AAA": 1.0}))

    async def run():
        for _ in range(ms.MAX_PER_USER):
            hub.join(ms.Client(Inbox(7).send, {"id": 7}))
        with pytest.raises(ms.Full):
            hub.join(ms.Client(Inbox(7).send, {"id": 7}))
        hub.clients.clear()

        closed = []

        async def broken(m):
            raise ConnectionError("gone")

        async def close():
            closed.append(True)
        good = Inbox(2)
        cb = ms.Client(broken, {"id": 1}, close=close)
        cg = ms.Client(good.send, good.user)
        hub.join(cb)
        hub.join(cg)
        await hub.set_tickers(cg, ["AAA"])
        cb.tickers = ["AAA"]            # 直接挂上名单，跳过 set_tickers 的那份全量
        hub.dirty.add("AAA")
        await hub.flush()
        assert closed == [True] and hub.clients == [cg]
        assert any(m["type"] == "quotes" for m in good.msgs[1:])   # 好的那台照收
        await hub.stop()

    asyncio.run(run())


def test_upstream_reconnects_and_resubscribes(monkeypatch):
    monkeypatch.setattr(ms, "BACKOFF_MIN", 0.01)
    monkeypatch.setattr(ms, "BACKOFF_MAX", 0.01)

    class Flaky(FakeUpstream):
        async def __anext__(self):
            if self.opened == 1:
                raise ConnectionError("dropped")
            return await self.q.get()

    up = Flaky()
    hub = ms.Hub(connect=up, snapshot=snapshot_of({"AAA": 1.0}))

    async def run():
        a = Inbox()
        c = ms.Client(a.send, a.user)
        hub.join(c)
        await hub.set_tickers(c, ["AAA"])
        for _ in range(50):
            await asyncio.sleep(0.01)
            if up.opened >= 2 and hub.live:
                break
        assert up.opened >= 2 and hub.live
        assert [m for m in up.sent if m.get("subscribe") == ["AAA"]]   # 重连后整份重订
        await hub.stop()

    asyncio.run(run())


# --------------------------------------------------------------------------
# 接口
# --------------------------------------------------------------------------

@pytest.fixture
def fake_hub(monkeypatch):
    hub = ms.Hub(connect=FakeUpstream(), snapshot=snapshot_of({"AAA": 10.0, "BBB": 20.0}))
    monkeypatch.setattr(ms, "hub", hub)
    return hub


def _token(h):
    return h["Authorization"].split()[1]


def test_stream_endpoint(env, fake_hub):  # noqa: F811
    client, login, _ = env
    h = login("u")
    with client.websocket_connect("/api/m/stream") as ws:
        ws.send_json({"token": _token(h)})
        ws.send_json({"tickers": ["aaa", "BBB", "aaa"]})
        m = ws.receive_json()
        assert m["type"] == "quotes" and list(m["quotes"]) == ["AAA", "BBB"]
        assert m["quotes"]["AAA"]["price"] == 10.0
        ws.send_json({"tickers": ["A$A"]})
        assert ws.receive_json() == {"type": "error", "message": "股票代码格式不对"}
        ws.send_json({"tickers": "AAA"})
        assert ws.receive_json()["type"] == "error"
        ws.send_json({"tickers": ["AAA"]})
        assert list(ws.receive_json()["quotes"]) == ["AAA"]
    assert fake_hub.clients == [] and fake_hub._tasks == []


@pytest.mark.parametrize("first", [{"token": "nope"}, {}, ["x"]])
def test_stream_rejects_bad_token(env, fake_hub, first):  # noqa: F811
    client, _, _ = env
    with client.websocket_connect("/api/m/stream") as ws:
        ws.send_json(first)
        with pytest.raises(WebSocketDisconnect) as e:
            ws.receive_json()
    assert e.value.code == 4401


def test_stream_can_be_turned_off(env, fake_hub, monkeypatch):  # noqa: F811
    client, _, _ = env
    monkeypatch.setenv("MOBILE_STREAM", "0")
    with client.websocket_connect("/api/m/stream") as ws:
        with pytest.raises(WebSocketDisconnect) as e:
            ws.receive_json()
    assert e.value.code == 4403


def test_stream_misconfigured_source_is_4403_not_1003(env, fake_hub, monkeypatch):  # noqa: F811
    """选了 Finnhub 没给 token：当成服务器没开推送（app 退回轮询），不能当成手机发了坏 JSON。"""
    client, login, _ = env
    monkeypatch.setenv("MOBILE_STREAM_SOURCE", "finnhub")
    monkeypatch.delenv("FINNHUB_TOKEN", raising=False)
    with client.websocket_connect("/api/m/stream") as ws:
        with pytest.raises(WebSocketDisconnect) as e:
            ws.receive_json()
    assert e.value.code == 4403


def test_stream_drops_revoked_token(env, fake_hub, monkeypatch):  # noqa: F811
    from app.mobile.routes import data as mobile_data
    from app.mobile import store as mobile_store
    client, login, _ = env
    h = login("u")
    monkeypatch.setattr(mobile_data, "STREAM_RECHECK", 0.05)
    with client.websocket_connect("/api/m/stream") as ws:
        ws.send_json({"token": _token(h)})
        ws.send_json({"tickers": ["AAA"]})
        ws.receive_json()
        mobile_store.revoke_tokens("u")
        with pytest.raises(WebSocketDisconnect) as e:
            while True:
                ws.receive_json()
    assert e.value.code == 4401


def test_stream_per_user_limit(env, fake_hub, monkeypatch):  # noqa: F811
    client, login, _ = env
    monkeypatch.setattr(ms, "MAX_PER_USER", 1)
    tok = _token(login("u"))
    with client.websocket_connect("/api/m/stream") as ws1:
        ws1.send_json({"token": tok})
        ws1.send_json({"tickers": ["AAA"]})
        ws1.receive_json()
        with client.websocket_connect("/api/m/stream") as ws2:
            ws2.send_json({"token": tok})
            with pytest.raises(WebSocketDisconnect) as e:
                ws2.receive_json()
    assert e.value.code == 4429


# --------------------------------------------------------------------------
# Copilot 评审补的几种情况
# --------------------------------------------------------------------------

def test_switching_list_drops_old_state_and_refetches_on_return():
    snap = snapshot_of({"AAA": 1.0, "BBB": 2.0})
    hub = ms.Hub(connect=FakeUpstream(), snapshot=snap)

    async def run():
        a = Inbox()
        c = ms.Client(a.send, a.user)
        hub.join(c)
        await hub.set_tickers(c, ["AAA"])
        await hub.set_tickers(c, ["BBB"])
        assert "AAA" not in hub.state
        snap.calls.clear()
        await hub.set_tickers(c, ["AAA"])
        assert snap.calls == [["AAA"]]          # 换回来重新取底子，不用旧价
        await hub.stop()

    asyncio.run(run())


def test_union_over_upstream_capacity_is_rejected(monkeypatch):
    monkeypatch.setattr(ms, "MAX_SYMBOLS", 2)
    hub = ms.Hub(connect=FakeUpstream(), snapshot=snapshot_of({}))

    async def run():
        ca, cb = ms.Client(Inbox(1).send, {"id": 1}), ms.Client(Inbox(2).send, {"id": 2})
        hub.join(ca)
        hub.join(cb)
        await hub.set_tickers(ca, ["AAA", "BBB"])
        with pytest.raises(ms.TooMany):
            await hub.set_tickers(cb, ["CCC"])
        await hub.set_tickers(cb, ["AAA"])      # 已经订阅的不算多
        assert cb.tickers == ["AAA"]
        await hub.stop()

    asyncio.run(run())


def test_dot_and_dash_spellings_both_get_ticks():
    up = FakeUpstream()
    hub = ms.Hub(connect=up, snapshot=snapshot_of({"BRK.B": 500.0, "BRK-B": 500.0}))

    async def run():
        ca, cb = ms.Client(Inbox(1).send, {"id": 1}), ms.Client(Inbox(2).send, {"id": 2})
        hub.join(ca)
        hub.join(cb)
        await hub.set_tickers(ca, ["BRK.B"])
        await hub.set_tickers(cb, ["BRK-B"])
        await _settle()
        hub.on_raw(raw("BRK-B", 505.0, OPEN + 120, 1))
        assert hub.dirty == {"BRK.B", "BRK-B"}
        assert hub.state["BRK.B"]["price"] == hub.state["BRK-B"]["price"] == 505.0
        await hub.stop()

    asyncio.run(run())


def test_refresh_speeds_up_as_soon_as_stream_drops(monkeypatch):
    monkeypatch.setattr(ms, "REFRESH_LIVE", 100.0)
    monkeypatch.setattr(ms, "REFRESH_DOWN", 0.5)
    hub = ms.Hub(connect=FakeUpstream(), snapshot=snapshot_of({"AAA": 1.0}))
    calls = []

    async def fake_refresh():
        calls.append(1)
    hub.refresh = fake_refresh

    async def run():
        hub.live = True
        task = asyncio.create_task(hub._refresher())
        await asyncio.sleep(0.1)
        hub.live = False                        # 刚开始一段「连着」的等待就断了
        await asyncio.sleep(1.3)
        task.cancel()
        assert calls                            # 不用等满 100 秒

    asyncio.run(run())


def test_flush_sends_to_clients_concurrently(monkeypatch):
    import time as _t
    monkeypatch.setattr(ms, "SEND_TIMEOUT", 0.3)
    hub = ms.Hub(connect=FakeUpstream(), snapshot=snapshot_of({"AAA": 1.0}))

    async def stuck(m):
        await asyncio.sleep(10)

    async def run():
        good = Inbox(9)
        slow = [ms.Client(stuck, {"id": i}) for i in range(5)]
        for c in slow:
            hub.join(c)
            c.tickers = ["AAA"]
        cg = ms.Client(good.send, good.user)
        hub.join(cg)
        cg.tickers = ["AAA"]
        hub.state["AAA"] = quote()
        hub.dirty.add("AAA")
        t0 = _t.monotonic()
        await hub.flush()
        assert _t.monotonic() - t0 < 1.0        # 5 台卡住的一起等，不是 5 × 0.3 秒排队
        assert hub.clients == [cg] and good.msgs
        await hub.stop()

    asyncio.run(run())


def test_stream_non_json_first_frame_is_1003(env, fake_hub):  # noqa: F811
    client, _, _ = env
    with client.websocket_connect("/api/m/stream") as ws:
        ws.send_text("not json")
        with pytest.raises(WebSocketDisconnect) as e:
            ws.receive_json()
    assert e.value.code == 1003


# --------------------------------------------------------------------------
# 上游换成 Finnhub
# --------------------------------------------------------------------------

def fh(*trades):
    return json.dumps({"type": "trade", "data": [{"s": s, "p": p, "t": int(t * 1000), "v": 1}
                                                  for s, p, t in trades]})


def test_ny_session_by_clock():
    assert ms.ny_session(PRE + 60) == "pre"
    assert ms.ny_session(OPEN) == "regular"
    assert ms.ny_session(CLOSE - 1) == "regular"
    assert ms.ny_session(CLOSE + 60) == "post"
    assert ms.ny_session(PRE - 60) is None                      # 夜盘
    assert ms.ny_session(OPEN + 2 * DAY) is None                # 周六


def test_finnhub_ticks_keep_latest_per_symbol_and_skip_noise():
    src = ms.FinnhubSource("k")
    got = src.ticks(fh(("NVDA", 150.0, OPEN + 1), ("NVDA", 150.5, OPEN + 3),
                       ("NVDA", 149.0, OPEN + 2), ("AAPL", 200.0, CLOSE + 60),
                       ("BINANCE:BTCUSDT", 90000.0, PRE - 3600), ("ZZZ", "x", OPEN)))
    by = {t["id"]: t for t in got}
    assert by["NVDA"] == {"id": "NVDA", "price": 150.5, "time": OPEN + 3, "session": "regular"}
    assert by["AAPL"]["session"] == "post"
    assert by["BINANCE:BTCUSDT"]["session"] == "regular"         # 加密货币不看钟点
    assert "ZZZ" not in by
    assert src.ticks(json.dumps({"type": "ping"})) == []
    assert src.ticks("not json") == []


def test_finnhub_needs_a_token(monkeypatch):
    monkeypatch.setenv("MOBILE_STREAM_SOURCE", "finnhub")
    monkeypatch.delenv("FINNHUB_TOKEN", raising=False)
    with pytest.raises(ms.SourceConfigError, match="FINNHUB_TOKEN"):
        ms.make_source()
    assert not ms.Hub().ready()
    monkeypatch.setenv("FINNHUB_TOKEN", "k")
    assert isinstance(ms.make_source(), ms.FinnhubSource)
    monkeypatch.setenv("MOBILE_STREAM_SOURCE", "yahoo")
    assert isinstance(ms.make_source(), ms.YahooSource)


def test_hub_on_finnhub_subscribes_per_symbol_and_applies_trades():
    up = FakeUpstream()
    urls = []

    def connect(url):
        urls.append(url)
        return up

    hub = ms.Hub(connect=connect, snapshot=snapshot_of({"AAA": 10.0, "BRK.B": 500.0}),
                 source=ms.FinnhubSource("secret"))

    async def run():
        a = Inbox(1)
        ca = ms.Client(a.send, a.user)
        hub.join(ca)
        await hub.set_tickers(ca, ["AAA", "BRK.B"])
        await _settle()
        assert urls == ["wss://ws.finnhub.io?token=secret"]
        assert sorted(m["symbol"] for m in up.sent if m["type"] == "subscribe") == ["AAA", "BRK.B"]
        up.push(fh(("BRK.B", 505.0, OPEN + 120)))
        await _settle()
        a.msgs.clear()
        await hub.flush()
        q = next(m for m in a.msgs if m["type"] == "quotes")["quotes"]
        assert q == {"BRK.B": q["BRK.B"]} and q["BRK.B"]["price"] == 505.0
        await hub.set_tickers(ca, ["AAA"])
        assert {"type": "unsubscribe", "symbol": "BRK.B"} in up.sent
        await hub.leave(ca)

    asyncio.run(run())


def test_finnhub_free_tier_symbol_cap():
    hub = ms.Hub(connect=FakeUpstream(), snapshot=snapshot_of({}), source=ms.FinnhubSource("k"))

    async def run():
        c = ms.Client(Inbox().send, {"id": 1})
        hub.join(c)
        with pytest.raises(ms.TooMany):
            await hub.set_tickers(c, [f"T{i}" for i in range(ms.FINNHUB_MAX_SYMBOLS + 1)])
        await hub.stop()

    asyncio.run(run())


def test_finnhub_symbols():
    src = ms.FinnhubSource("k")
    assert src.symbol("BRK.B") == "BRK.B"
    assert src.symbol("BTC-USD") == "BINANCE:BTCUSDT"


def test_merge_takes_the_new_prev_close_only_for_the_same_day():
    """推送流更快时底子旧，但昨收该更新：否则开盘前取的错昨收会跟一整天。"""
    streamed = quote(price=150.03, prev=156.67, t=OPEN + 600, market="regular")
    fixed = ms.merge(streamed, quote(price=150.0, prev=151.72, t=OPEN + 300, market="regular"))
    assert (fixed["price"], fixed["prev_close"], fixed["change"], fixed["change_pct"]) == (150.03, 151.72, -1.69, -1.11)
    old = ms.merge(streamed, quote(price=151.72, prev=140.0, t=CLOSE - DAY))      # 昨天的底子：昨收不能用
    assert old["prev_close"] == 156.67


def test_crypto_rolls_the_day_at_utc_midnight():
    ny_midnight, utc_midnight = OPEN + 14 * 3600 + 1800, OPEN + 9 * 3600 + 1800
    base = quote(price=101000.0, prev=100000.0, t=ny_midnight - 60, market="regular")
    tick = {"price": 101010.0, "time": ny_midnight + 60, "session": "regular"}
    day = ms.day_of("BTC-USD")
    assert ms.apply_tick(base, tick, day)["change_pct"] == 1.01                 # 纽约零点不换昨收
    base["time"] = utc_midnight - 60
    assert ms.apply_tick(base, {**tick, "time": utc_midnight + 60}, day)["prev_close"] == 101000.0
    assert ms.day_of("NVDA") is ms._ny_day


class SlowClose(FakeUpstream):
    """关闭要等一会儿的上游，每条连接各有各的队列。"""

    def __init__(self):
        super().__init__()
        self.release = None

    async def __aexit__(self, *a):
        if self.opened == 1:
            await self.release.wait()
        return False


def test_phone_joining_while_the_last_one_leaves_keeps_its_data():
    """切页面：旧连接还在收尾时新连接已经上来了，收尾不能把新连接的底子和订阅清掉。"""
    up = SlowClose()
    hub = ms.Hub(connect=up, snapshot=snapshot_of({"AAA": 10.0}))

    async def run():
        up.release = asyncio.Event()
        a, b = Inbox(1), Inbox(1)
        ca, cb = ms.Client(a.send, a.user), ms.Client(b.send, b.user)
        hub.join(ca)
        await hub.set_tickers(ca, ["AAA"])
        await _settle()
        leaving = asyncio.create_task(hub.leave(ca))
        await _settle()
        hub.join(cb)
        await hub.set_tickers(cb, ["AAA"])
        await _settle()
        up.release.set()
        await leaving
        assert hub.state["AAA"]["price"] == 10.0 and hub.live and hub._subscribed == {"AAA"}
        up.push(raw("AAA", 11.0, OPEN + 120, 1))
        await _settle()
        assert hub.state["AAA"]["price"] == 11.0
        await hub.stop()

    asyncio.run(run())


def test_flusher_exits_after_kicking_the_last_phone(monkeypatch):
    monkeypatch.setattr(ms, "FLUSH", 0.01)
    hub = ms.Hub(connect=FakeUpstream(), snapshot=snapshot_of({"AAA": 1.0}))

    async def run():
        ok = [True]

        async def send(m):
            if not ok[0]:
                raise ConnectionError("gone")
        c = ms.Client(send, {"id": 1})
        hub.join(c)
        await hub.set_tickers(c, ["AAA"])
        ok[0] = False
        hub.dirty.add("AAA")
        await asyncio.sleep(0.1)
        assert hub.clients == [] and hub._tasks == []
        left = [t for t in asyncio.all_tasks() if t is not asyncio.current_task()]
        assert left == []

    asyncio.run(run())
