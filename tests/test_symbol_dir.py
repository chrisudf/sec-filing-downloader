# -*- coding: utf-8 -*-
"""Nasdaq 代码目录：解析、查名字、取不到时不出错。不联网。"""
import asyncio
import time

import pytest

from app.core import edgar
from app.core import symbol_dir
from app.mobile import context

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
    assert context.company_name("NVDA") == "NVIDIA CORP"                 # SEC 优先
    assert context.company_name("QQQ") == "Invesco QQQ Trust, Series 1"  # ETF 用目录补
    assert context.company_name("ZZZZ") is None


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


def _fake_http(monkeypatch, texts):
    class R:
        def __init__(self, text):
            self.text = text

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
            return R(texts[url.rsplit("/", 1)[-1]])
    monkeypatch.setattr(symbol_dir.httpx, "AsyncClient", C)


def _big(header, row, n):
    return "\n".join([header] + [row.format(i=i) for i in range(n)]) + "\n"


def test_each_directory_is_checked_on_its_own(monkeypatch):
    """一份正常、一份改了格式（解析成空）：合起来过千也不能用，旧表留着。"""
    monkeypatch.setitem(symbol_dir._cache, "map", {"OLD": {"name": "old", "etf": False}})
    good = _big(NASDAQ.splitlines()[0], "S{i}|Name {i}|G|N|N|100|N|N", 6000)
    _fake_http(monkeypatch, {"nasdaqlisted.txt": good, "otherlisted.txt": "new|layout\n1|2\n"})
    with pytest.raises(ValueError, match="otherlisted.txt"):
        asyncio.run(symbol_dir._load())
    assert symbol_dir.lookup("OLD")
    other = _big(OTHER.splitlines()[0], "O{i}|Other {i}|N|O{i}|N|100|N|O{i}", 1500)
    _fake_http(monkeypatch, {"nasdaqlisted.txt": good, "otherlisted.txt": other})
    asyncio.run(symbol_dir._load())
    assert symbol_dir.lookup("O7")["name"] == "Other 7" and symbol_dir.lookup("OLD") is None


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
