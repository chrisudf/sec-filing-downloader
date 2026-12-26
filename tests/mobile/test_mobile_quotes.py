# -*- coding: utf-8 -*-
"""实时报价：解析 Yahoo 图表接口（常规 / 盘前 / 盘后 / 坏数据）、缓存、接口的校验和登录。

全部不联网：上游换成假函数。时间是编的一天（2026-12-02，美东 EST）。"""
import asyncio

import pytest

from app.mobile import quotes as mq
from tests.mobile.test_mobile_service import env  # noqa: F401 —— fixture

PRE, OPEN, CLOSE, POST_END = 1796288400, 1796308200, 1796331600, 1796346000   # 04:00 09:30 16:00 20:00
PREV_CLOSE_T = CLOSE - 86400


def _chart(price=151.72, prev=156.42, reg_time=CLOSE, bars=(), periods=True):
    meta = {"symbol": "NVDA", "regularMarketPrice": price, "previousClose": prev,
            "chartPreviousClose": prev, "regularMarketTime": reg_time}
    if periods:
        meta["currentTradingPeriod"] = {
            "pre": {"start": PRE, "end": OPEN}, "regular": {"start": OPEN, "end": CLOSE},
            "post": {"start": CLOSE, "end": POST_END}}
    return {"chart": {"result": [{
        "meta": meta, "timestamp": [t for t, _ in bars],
        "indicators": {"quote": [{"close": [c for _, c in bars]}]}}]}}


@pytest.fixture(autouse=True)
def _clean(monkeypatch, tmp_path):
    monkeypatch.setenv("MOBILE_DB", str(tmp_path / "quotes.db"))      # 见过的拆股会存进库
    mq.reset()
    yield
    mq.reset()


# --------------------------------------------------------------------------
# parse
# --------------------------------------------------------------------------

def test_regular_session_no_ext():
    q = mq.parse(_chart(price=150.0, prev=156.42, reg_time=OPEN + 600,
                        bars=[(OPEN + 540, 149.9), (OPEN + 600, 150.0)]), now=OPEN + 610)
    assert q["price"] == 150.0 and q["prev_close"] == 156.42
    assert q["change"] == pytest.approx(-6.42) and q["change_pct"] == pytest.approx(-4.1, abs=0.01)
    assert q["ext"] is None and q["market"] == "regular"


def test_premarket_price_is_ext_against_last_close():
    # 前一天收盘 151.72（相对再前一天 156.42 跌 3.0%），今天盘前成交到 147.24
    q = mq.parse(_chart(reg_time=PREV_CLOSE_T, bars=[(PRE + 60, 147.0), (PRE + 120, 147.24)]),
                 now=PRE + 130)
    assert q["price"] == 151.72 and q["change_pct"] == pytest.approx(-3.0, abs=0.01)
    assert q["ext"] == {"session": "pre", "price": 147.24, "change_pct": pytest.approx(-2.95, abs=0.01),
                        "time": PRE + 120}
    assert q["market"] == "pre"


def test_after_hours_and_overnight():
    chart = _chart(price=151.72, reg_time=CLOSE, bars=[(CLOSE - 60, 151.7), (CLOSE + 1800, 152.5)])
    q = mq.parse(chart, now=CLOSE + 1900)
    assert q["ext"]["session"] == "post" and q["ext"]["price"] == 152.5 and q["market"] == "post"
    # 盘后结束以后，最后一笔盘后价还在，现在是休市
    assert mq.parse(chart, now=POST_END + 60)["market"] == "closed"
    assert mq.parse(chart, now=POST_END + 60)["ext"]["session"] == "post"


def test_skips_empty_bars_and_regular_last_bar():
    # 最后几根是空的；往前第一根有价的是常规时段的 —— 不算盘后
    q = mq.parse(_chart(reg_time=CLOSE, bars=[(CLOSE - 60, 151.72), (CLOSE + 60, None)]),
                 now=CLOSE + 120)
    assert q["ext"] is None


@pytest.mark.parametrize("payload", [
    {}, {"chart": {"result": None}}, {"chart": {"result": []}},
    _chart(price=None), _chart(price=0), _chart(price=float("nan")), _chart(price=True)])
def test_bad_payloads(payload):
    assert mq.parse(payload, now=OPEN) is None


def test_missing_prev_close_and_periods():
    q = mq.parse(_chart(prev=None, periods=False), now=OPEN)
    assert q["change"] is None and q["change_pct"] is None and q["market"] == "closed"


def test_yahoo_symbol():
    assert mq.yahoo_symbol("BRK.B") == "BRK-B" and mq.yahoo_symbol("NVDA") == "NVDA"


def _daily(days, offset=-18000):
    """days: [(当天 09:30 的 epoch, 收盘)]"""
    return {"chart": {"result": [{"meta": {"gmtoffset": offset},
                                  "timestamp": [t for t, _ in days],
                                  "indicators": {"quote": [{"close": [c for _, c in days]}]}}]}}


DAILY = _daily([(OPEN - 3 * 86400, 150.49), (OPEN - 2 * 86400, 152.55),
                (OPEN - 86400, 156.67), (OPEN, 151.72)])


def test_prev_close_from_daily():
    # 常规时段最后一笔在 12/02 16:00 -> 昨收是 12/01 那根
    assert mq.prev_close_from_daily(DAILY, CLOSE) == 156.67
    # 12/03 开盘后（日线里还没有 12/03 那根）-> 昨收是 12/02
    assert mq.prev_close_from_daily(DAILY, CLOSE + 86400 - 3600) == 151.72
    # 缺数据的那根跳过
    assert mq.prev_close_from_daily(_daily([(OPEN - 86400, None), (OPEN - 2 * 86400, 1.0)][::-1]), CLOSE) == 1.0
    assert mq.prev_close_from_daily({}, CLOSE) is None


class FakeClient:
    """按 interval 回日线或 1 分钟线；记下每次请求。"""

    def __init__(self, intraday, daily):
        self.calls, self.intraday, self.daily = [], intraday, daily

    async def get(self, url, params=None, headers=None):
        self.calls.append((url, params["interval"]))
        body = self.daily if params["interval"] == "1d" else self.intraday

        class R:
            status_code = 200 if body is not None else 503

            @staticmethod
            def json():
                return body
        return R()


def test_fetch_uses_daily_prev_close_and_caches_it():
    from app.mobile import limit as mobile_limit
    mobile_limit.limiter.reset()
    client = FakeClient(_chart(prev=156.42, reg_time=CLOSE), DAILY)
    q = asyncio.run(mq._fetch(client, "BRK.B"))
    assert q["prev_close"] == 156.67 and q["change"] == pytest.approx(-4.95)
    assert client.calls[0][0].endswith("/BRK-B")
    asyncio.run(mq._fetch(client, "BRK.B"))
    assert [i for _, i in client.calls] == ["1m", "1d", "1m"]      # 昨收第二次走缓存


def test_fetch_falls_back_when_daily_fails():
    from app.mobile import limit as mobile_limit
    mobile_limit.limiter.reset()
    q = asyncio.run(mq._fetch(FakeClient(_chart(prev=156.42), None), "NVDA"))
    assert q["prev_close"] == 156.42
    assert asyncio.run(mq._fetch(FakeClient(None, DAILY), "NVDA")) is None


# --------------------------------------------------------------------------
# 缓存
# --------------------------------------------------------------------------

def test_cache_shares_fetches_and_remembers_failures():
    calls = []

    async def fake(client, t):
        calls.append(t)
        await asyncio.sleep(0.01)
        return None if t == "BAD" else {"price": 1.0}

    async def run():
        # 同时来两批，同一只票只去上游取一次
        a, b = await asyncio.gather(mq.get_quotes(["AAA", "BAD"], fetch=fake),
                                    mq.get_quotes(["AAA", "BBB"], fetch=fake))
        c = await mq.get_quotes(["AAA", "BAD", "BBB"], fetch=fake)
        return a, b, c

    a, b, c = asyncio.run(run())
    assert sorted(calls) == ["AAA", "BAD", "BBB"]
    assert a == {"AAA": {"price": 1.0}, "BAD": None}
    assert list(c) == ["AAA", "BAD", "BBB"] and c["BAD"] is None


def test_cache_expires(monkeypatch):
    calls = []

    async def fake(client, t):
        calls.append(t)
        return {"price": float(len(calls))}

    now = [1000.0]
    monkeypatch.setattr(mq.time, "time", lambda: now[0])
    asyncio.run(mq.get_quotes(["AAA"], fetch=fake))
    now[0] += mq.TTL - 1
    assert asyncio.run(mq.get_quotes(["AAA"], fetch=fake))["AAA"]["price"] == 1.0
    now[0] += 2
    assert asyncio.run(mq.get_quotes(["AAA"], fetch=fake))["AAA"]["price"] == 2.0


# --------------------------------------------------------------------------
# 接口
# --------------------------------------------------------------------------

def test_quotes_endpoint(env, monkeypatch):  # noqa: F811
    client, login, _ = env
    seen = []

    async def fake_get(tickers, fetch=None):
        seen.append(tickers)
        return {t: {"price": 1.0} for t in tickers}

    monkeypatch.setattr(mq, "get_quotes", fake_get)
    h = login("u")
    r = client.get("/api/m/quotes", params={"tickers": "aaa, BBB,aaa,,brk.b"}, headers=h)
    assert r.status_code == 200
    assert seen == [["AAA", "BBB", "BRK.B"]] and r.json()["source"] == "yahoo"

    assert client.get("/api/m/quotes", params={"tickers": "AAA"}).status_code == 401
    assert client.get("/api/m/quotes", params={"tickers": "A$A"}, headers=h).status_code == 400
    assert client.get("/api/m/quotes", params={"tickers": " , "}, headers=h).status_code == 400
    many = ",".join(f"T{chr(65 + i // 26)}{chr(65 + i % 26)}" for i in range(mq.MAX_TICKERS + 1))
    assert client.get("/api/m/quotes", params={"tickers": many}, headers=h).status_code == 400


def test_global_upstream_budget(monkeypatch):
    from app.mobile import limit as mobile_limit
    mobile_limit.limiter.reset()
    monkeypatch.setattr(mq, "FETCH", ("quote_fetch_test", 1, 60.0))
    mobile_limit.limiter.allow(mq.FETCH, "all")        # 这一分钟的额度已经用完

    class Boom:
        async def get(self, *a, **k):
            raise AssertionError("额度用完时不该去上游")

    assert asyncio.run(mq._fetch(Boom(), "AAA")) is None
    mobile_limit.limiter.reset()


def test_premarket_change_is_against_the_day_before_price():
    """盘前：price 是上一交易日（12/02）的收盘，涨跌对 12/01；按「现在」找昨收会变成对自己，涨跌 0。"""
    from app.mobile import limit as mobile_limit
    mobile_limit.limiter.reset()
    client = FakeClient(_chart(price=151.72, reg_time=CLOSE, bars=[(CLOSE + 86400 - 18000, 147.39)]),
                        DAILY)
    q = asyncio.run(mq._fetch(client, "NVDA"))
    assert q["prev_close"] == 156.67 and q["change"] == pytest.approx(-4.95)


def test_lock_table_stays_bounded(monkeypatch):
    from app.core import common

    async def fake(client, t):
        return {"price": 1.0}

    async def run():
        for i in range(40):
            await mq.get_quotes([f"T{chr(65 + i // 26)}{chr(65 + i % 26)}"], fetch=fake)

    monkeypatch.setattr(mq, "bounded_lock", lambda locks, key: common.bounded_lock(locks, key, 5))
    asyncio.run(run())
    assert len(mq._locks) <= 5


def _limits():
    from app.mobile import limit as mobile_limit
    mobile_limit.limiter.reset()


def test_prev_close_is_refetched_when_the_trading_day_changes():
    """开盘前存下的昨收是对前一个交易日说的，一开盘就要重取，不能等它 10 分钟过期。"""
    _limits()
    before = asyncio.run(mq._fetch(FakeClient(_chart(price=151.72, reg_time=CLOSE - 86400), DAILY), "NVDA"))
    after = asyncio.run(mq._fetch(FakeClient(_chart(price=150.03, reg_time=OPEN + 30), DAILY), "NVDA"))
    assert before["prev_close"] != after["prev_close"] == 156.67


def test_one_failed_fetch_keeps_the_last_good_price(monkeypatch):
    now, up = [1000.0], [True]
    monkeypatch.setattr(mq.time, "time", lambda: now[0])

    async def fake(client, t):
        return {"price": 100.0, "time": 990} if up[0] else None

    def ask():
        return asyncio.run(mq.get_quotes(["AAA"], fetch=fake))["AAA"]

    assert ask()["price"] == 100.0
    up[0] = False
    now[0] += mq.TTL + 1
    assert ask()["price"] == 100.0                      # 这次没取到：先用刚才那份
    now[0] += mq.KEEP_GOOD
    assert ask() is None                                # 太久了就老实说没有
    now[0] += mq.FAIL_TTL - 1
    up[0] = True
    assert ask() is None                                # 1 分钟内不再问
    now[0] += 2
    assert ask()["price"] == 100.0


def test_cached_quotes_do_not_open_a_client(monkeypatch):
    async def fake(client, t):
        return {"price": 1.0}

    asyncio.run(mq.get_quotes(["AAA"], fetch=fake))

    def boom(*a, **k):
        raise AssertionError("全在缓存里，不该建网络客户端")
    monkeypatch.setattr(mq.httpx, "AsyncClient", boom)
    assert asyncio.run(mq.get_quotes(["AAA"]))["AAA"] == {"price": 1.0}


def _with_split(payload, ts, num, den):
    r = payload["chart"]["result"][0]
    return {"chart": {"result": [{**r, "events": {"splits": {str(ts): {
        "date": ts, "numerator": num, "denominator": den, "splitRatio": f"{num}:{den}"}}}}]}}


def test_quote_carries_a_recent_split(monkeypatch):
    _limits()
    monkeypatch.setattr(mq.time, "time", lambda: float(OPEN + 60))
    daily = _with_split(DAILY, OPEN, 10, 1)
    daily["chart"]["result"][0]["meta"] = {"gmtoffset": -18000}
    q = asyncio.run(mq._fetch(FakeClient(_chart(reg_time=OPEN + 30), daily), "AAA"))
    assert q["split"] == {"day": "2026-12-03", "ratio": 10.0}
    assert mq.split_label(q["split"]) == "1 拆 10" and mq.split_label({"ratio": 0.05}) == "20 合 1"
    assert mq.known_split("AAA") == q["split"] and mq.known_split("BBB") is None
    monkeypatch.setattr(mq.time, "time", lambda: float(OPEN + 9 * 86400))
    q = asyncio.run(mq._fetch(FakeClient(_chart(reg_time=OPEN + 30), DAILY), "AAA"))
    assert "split" not in q                             # 过了一周就不用再带
    assert "split" not in asyncio.run(mq._fetch(FakeClient(_chart(), DAILY), "BBB"))
    mq.reset()                                          # 重启、日线里也早没有了：还记得
    assert mq.known_split("AAA") == {"day": "2026-12-03", "ratio": 10.0}
    for bad in ({}, {"chart": {"result": [{"meta": {}, "events": {"splits": {}}}]}}, _with_split(DAILY, OPEN, 1, 0)):
        assert mq.split_from_daily(bad) is None
