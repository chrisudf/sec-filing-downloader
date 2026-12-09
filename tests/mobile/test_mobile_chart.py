# -*- coding: utf-8 -*-
"""价格走势：解析 Yahoo 日线、均线、区间截取和抽点、缓存、接口。全部不联网。"""
import asyncio
from datetime import datetime, timezone

import pytest

from app.mobile import chart as mc
from tests.mobile.test_mobile_service import env  # noqa: F401 —— fixture

DAY = 86400
# 编的一段日线：从 2025-01-02 起每个日历日一根（周末也有，不影响算法），收盘 = 序号 + 1
START = int(datetime(2025, 1, 2, 21, tzinfo=timezone.utc).timestamp())   # 美东 16:00


def _daily(n, gmtoffset=-18000, closes=None):
    stamps = [START + i * DAY for i in range(n)]
    closes = closes if closes is not None else [float(i + 1) for i in range(n)]
    return {"chart": {"result": [{"meta": {"gmtoffset": gmtoffset}, "timestamp": stamps,
                                  "indicators": {"quote": [{"close": closes}]}}]}}


@pytest.fixture(autouse=True)
def _clean():
    mc.reset()
    yield
    mc.reset()


def test_sma():
    assert mc._sma([1.0, 2.0, 3.0, 4.0], 3) == [None, None, 2.0, 3.0]


def test_parse_cuts_range_and_has_warmed_up_sma():
    n = 600
    now = START + (n - 1) * DAY + 3600
    out = mc.parse(_daily(n), "3M", now)
    assert len(out["dates"]) == 93 and out["dates"][-1] == "2026-08-24"
    assert len(out["close"]) == len(out["sma20"]) == len(out["sma200"]) == len(out["dates"])
    # 第一天就有 200 日线（多取的历史用来预热）
    assert out["sma200"][0] is not None and out["close"][-1] == 600.0
    assert out["sma20"][-1] == pytest.approx(590.5)


def test_parse_5y_thins_but_keeps_last_day():
    n = 2200
    now = START + (n - 1) * DAY + 3600
    out = mc.parse(_daily(n), "5Y", now)
    assert out["close"][-1] == float(n)
    assert out["close"][-1] - out["close"][-2] == 5.0
    # 均线按日线算完再抽点
    assert out["sma20"][-1] == pytest.approx(n - 9.5)


def test_parse_skips_bad_points_and_merges_same_day():
    p = _daily(5, closes=[1.0, None, -3.0, float("nan"), 5.0])
    p["chart"]["result"][0]["timestamp"].append(START + 4 * DAY + 600)     # 同一天再来一根
    p["chart"]["result"][0]["indicators"]["quote"][0]["close"].append(5.5)
    out = mc.parse(p, "3M", START + 5 * DAY)
    assert out["close"] == [1.0, 5.5] and out["sma200"] == [None, None]



@pytest.mark.parametrize("bad_ts", [float("nan"), float("inf"), 1e20])
def test_parse_skips_bad_timestamps(bad_ts):
    p = _daily(3)
    p["chart"]["result"][0]["timestamp"][1] = bad_ts
    out = mc.parse(p, "3M", START + 3 * DAY)
    assert out["close"] == [1.0, 3.0]


@pytest.mark.parametrize("payload", [{}, {"chart": {"result": []}}, _daily(0)])
def test_parse_garbage(payload):
    assert mc.parse(payload, "1Y", START) is None


def test_cache_and_failure_ttl():
    calls = []

    async def fake(client, t, r):
        calls.append((t, r))
        return None if t == "BAD" else {"dates": ["2026-12-04"], "close": [1.0], "sma20": [None],
                                        "sma200": [None]}

    a = asyncio.run(mc.get_chart("AAA", "1Y", fetch=fake))
    b = asyncio.run(mc.get_chart("AAA", "1Y", fetch=fake))
    assert a == b and a["ticker"] == "AAA" and a["range"] == "1Y"
    asyncio.run(mc.get_chart("AAA", "3M", fetch=fake))
    assert asyncio.run(mc.get_chart("BAD", "1Y", fetch=fake)) is None
    assert asyncio.run(mc.get_chart("BAD", "1Y", fetch=fake)) is None
    assert calls == [("AAA", "1Y"), ("AAA", "3M"), ("BAD", "1Y")]
    with pytest.raises(ValueError):
        asyncio.run(mc.get_chart("AAA", "2Y", fetch=fake))


def test_chart_endpoint(env, monkeypatch):  # noqa: F811
    client, login, _ = env
    seen = []

    async def fake_get(ticker, range_="1Y", fetch=None):
        seen.append((ticker, range_))
        return None if ticker == "NOPE" else {"ticker": ticker, "range": range_, "dates": []}

    monkeypatch.setattr(mc, "get_chart", fake_get)
    h = login("u")
    assert client.get("/api/m/chart/brk.b", headers=h).json()["range"] == "1Y"
    assert client.get("/api/m/chart/NVDA", params={"range": "5Y"}, headers=h).status_code == 200
    assert seen == [("BRK.B", "1Y"), ("NVDA", "5Y")]
    assert client.get("/api/m/chart/NVDA", params={"range": "2Y"}, headers=h).status_code == 422
    assert client.get("/api/m/chart/A$A", headers=h).status_code == 400
    assert client.get("/api/m/chart/NOPE", headers=h).status_code == 502
    assert client.get("/api/m/chart/NVDA").status_code == 401
