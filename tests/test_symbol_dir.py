# -*- coding: utf-8 -*-
"""Nasdaq 代码目录：解析、查名字、取不到时不出错。不联网。"""
import asyncio
import time

import pytest

from app import edgar, mobile_service, symbol_dir

NASDAQ = """Symbol|Security Name|Market Category|Test Issue|Financial Status|Round Lot Size|ETF|NextShares
QQQ|Invesco QQQ Trust, Series 1|G|N|N|40|Y|N
NVDA|NVIDIA Corporation - Common Stock|Q|N|N|100|N|N
ZXZZT|NASDAQ TEST STOCK|G|Y|N|100|N|N
File Creation Time: 1204202603:02|||||||
"""
OTHER = """ACT Symbol|Security Name|Exchange|CQS Symbol|ETF|Round Lot Size|Test Issue|NASDAQ Symbol
SOXL|Direxion Daily Semiconductor Bull 3X ETF|P|SOXL|Y|100|N|SOXL
BRK.B|Berkshire Hathaway Inc. New Common Stock|N|BRK.B|N|40|N|BRK.B
File Creation Time: 1204202603:02|||||||
"""


@pytest.fixture
def table(monkeypatch):
    t = {**symbol_dir.parse(NASDAQ), **symbol_dir.parse(OTHER)}
    monkeypatch.setitem(symbol_dir._cache, "map", t)
    monkeypatch.setitem(symbol_dir._cache, "ts", time.time())
    return t


def test_parse_both_layouts_skip_test_issues_and_footer(table):
    assert table["QQQ"] == {"name": "Invesco QQQ Trust, Series 1", "etf": True}
    assert table["NVDA"] == {"name": "NVIDIA Corporation", "etf": False}       # 去掉 " - Common Stock"
    assert table["SOXL"]["etf"] and table["BRK.B"]["name"] == "Berkshire Hathaway Inc. New"
    assert "ZXZZT" not in table and not any(k.startswith("FILE") for k in table)
    assert symbol_dir.parse("") == {} and symbol_dir.parse("a|b\n1|2") == {}


def test_lookup_accepts_dash_class_shares(table):
    assert symbol_dir.lookup("BRK-B")["name"].startswith("Berkshire")
    assert symbol_dir.lookup("NOPE") is None


def test_company_name_prefers_sec_then_falls_back(table, monkeypatch):
    monkeypatch.setitem(edgar._ticker_cache, "map", {"NVDA": {"title": "NVIDIA CORP"}})
    assert mobile_service.company_name("NVDA") == "NVIDIA CORP"                 # SEC 优先
    assert mobile_service.company_name("QQQ") == "Invesco QQQ Trust, Series 1"  # ETF 用目录补
    assert mobile_service.company_name("ZZZZ") is None


def test_ensure_failure_is_quiet_and_backs_off(monkeypatch):
    monkeypatch.setitem(symbol_dir._cache, "map", None)
    monkeypatch.setitem(symbol_dir._cache, "ts", 0.0)
    calls = []

    async def boom():
        calls.append(1)
        raise OSError("down")
    monkeypatch.setattr(symbol_dir, "_load", boom)

    async def run():
        await symbol_dir.ensure(1.0)
        await symbol_dir.ensure(1.0)                    # 一小时内不再试
    asyncio.run(run())
    assert calls == [1] and symbol_dir.lookup("QQQ") is None and not symbol_dir.loaded()


def test_ensure_slow_download_is_not_cancelled(monkeypatch):
    """等不到不取消：第一次请求只等 wait 秒，下载在后台接着跑完，后面的请求就有名字了。"""
    monkeypatch.setitem(symbol_dir._cache, "map", None)
    monkeypatch.setitem(symbol_dir._cache, "ts", 0.0)

    async def slow():
        await asyncio.sleep(0.2)
        symbol_dir._cache["map"] = {"QQQ": {"name": "Q", "etf": True}}
        symbol_dir._cache["ts"] = time.time()
    monkeypatch.setattr(symbol_dir, "_load", slow)

    async def run():
        await symbol_dir.ensure(0.01)
        assert symbol_dir.lookup("QQQ") is None
        await asyncio.sleep(0.3)
        assert symbol_dir.lookup("QQQ")["name"] == "Q"
    asyncio.run(run())


def test_half_file_does_not_replace_good_table(monkeypatch):
    class R:
        text = NASDAQ

        def raise_for_status(self):
            pass

    class C:
        def __init__(self, **k):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return False

        async def get(self, url):
            return R()
    monkeypatch.setattr(symbol_dir.httpx, "AsyncClient", C)
    with pytest.raises(ValueError, match="只解析出"):
        asyncio.run(symbol_dir._load())
