# -*- coding: utf-8 -*-
"""按公司名或代码找票：只查内存里的 SEC 公司表和 Nasdaq 代码目录，不联网。"""
import pytest

from app.core import edgar
from app.core import symbol_dir
from app.mobile.routes import watchlist as mobile_watchlist
from tests.mobile.test_mobile_service import env  # noqa: F401 —— fixture

# SEC 那份表大致按市值从大到小排：这里的顺序就是「同一档里谁在前」
SEC = {t: {"cik_str": i, "ticker": t, "title": name} for i, (t, name) in enumerate([
    ("NVDA", "NVIDIA CORP"),
    ("AAPL", "Apple Inc."),
    ("AMZN", "AMAZON COM INC"),
    ("BRK-B", "BERKSHIRE HATHAWAY INC"),
    ("A", "AGILENT TECHNOLOGIES, INC."),
    ("AA", "Alcoa Corp"),
    ("APP", "AppLovin Corp"),
    ("AMAT", "APPLIED MATERIALS INC /DE"),
    ("PINE", "Alpine Income Property Trust, Inc."),
    ("MAPL", "Maple Leaf Foods"),
    ("NONAME", ""),
])}
DIR = {"QQQ": {"name": "Invesco QQQ Trust, Series 1", "etf": True},
       "BRK.B": {"name": "Berkshire Hathaway Inc. Class B", "etf": False},
       "AAPL": {"name": "Apple Inc. - duplicate from Nasdaq", "etf": False},
       "AAXJ": {"name": "iShares MSCI All Country Asia ex Japan ETF", "etf": True}}


@pytest.fixture
def tables(env, monkeypatch):   # noqa: F811
    monkeypatch.setitem(edgar._ticker_cache, "map", SEC)
    monkeypatch.setitem(symbol_dir._cache, "map", DIR)
    client, login, _ = env
    return client, login("alice")


def _tickers(client, h, q, **params):
    r = client.get("/api/m/company/search", params={"q": q, **params}, headers=h)
    assert r.status_code == 200, r.text
    assert r.json()["table_loaded"] is True
    return [x["ticker"] for x in r.json()["results"]]


def test_exact_ticker_then_prefix_then_name(tables):
    client, h = tables
    # 代码一模一样 > 代码以它开头（按表里的顺序，大公司在前；Nasdaq 目录多出来的 ETF 排在 SEC 的后面）
    # > 名字以它开头 > 名字里某个词以它开头 > 名字里包含
    assert _tickers(client, h, "a", limit=20) == [
        "A",                                                    # 代码一模一样
        "AAPL", "AMZN", "AA", "APP", "AMAT", "AAXJ",            # 代码以 a 开头
        "PINE",                                                 # 名字以 a 开头（Alpine…）
        "NVDA", "BRK-B", "MAPL"]                                # 名字里包含 a
    assert _tickers(client, h, "aa") == ["AA", "AAPL", "AAXJ"]
    assert _tickers(client, h, "app") == ["APP", "AAPL", "AMAT"]    # 代码 APP > 名字 Apple… > Applied…


def test_name_search_is_case_insensitive_and_ranks_word_prefix_over_substring(tables):
    client, h = tables
    r = client.get("/api/m/company/search", params={"q": "  Apple "}, headers=h).json()
    assert r == {"results": [{"ticker": "AAPL", "name": "Apple Inc."}], "table_loaded": True}
    assert _tickers(client, h, "berkshire") == ["BRK-B"]            # 两张表都有：只回一条，SEC 的写法
    assert _tickers(client, h, "hathaway") == ["BRK-B"]             # 名字里的词
    assert _tickers(client, h, "pine") == ["PINE"]                  # 代码 PINE（名字里 Alpine 只是包含）
    assert _tickers(client, h, "leaf") == ["MAPL"]
    assert _tickers(client, h, "invesco") == ["QQQ"]                # SEC 表里没有的 ETF 靠 Nasdaq 目录
    assert _tickers(client, h, "zzzz") == []


def test_ticker_with_dot_or_dash(tables):
    client, h = tables
    assert _tickers(client, h, "brk.b") == ["BRK-B"]
    assert _tickers(client, h, "BRK-") == ["BRK-B"]
    assert _tickers(client, h, "brk") == ["BRK-B"]


def test_limit_and_validation(tables):
    client, h = tables
    assert len(_tickers(client, h, "a", limit=3)) == 3
    assert _tickers(client, h, "a", limit=1) == ["A"]
    assert client.get("/api/m/company/search", params={"q": "a"}).status_code == 401
    assert client.get("/api/m/company/search", params={"q": "   "}, headers=h).status_code == 400
    assert client.get("/api/m/company/search", params={"q": "x" * 41}, headers=h).status_code == 400
    assert client.get("/api/m/company/search", params={"q": "x" * 40}, headers=h).status_code == 200
    assert client.get("/api/m/company/search", headers=h).status_code == 422
    assert client.get("/api/m/company/search", params={"q": "a", "limit": 21}, headers=h).status_code == 422
    assert client.get("/api/m/company/search", params={"q": "a", "limit": 0}, headers=h).status_code == 422
    # 特殊字符只是找不到，不报错
    assert _tickers(client, h, "%_'\"$") == []


def test_search_route_is_not_swallowed_by_ticker_route(tables):
    """/company/search 写在 /company/{ticker} 前面：不然 search 会被当成代码去查。"""
    client, h = tables
    d = client.get("/api/m/company/search", params={"q": "nvidia"}, headers=h).json()
    assert "results" in d and "found" not in d
    assert client.get("/api/m/company/NVDA", headers=h).json()["name"] == "NVIDIA CORP"


def test_tables_not_loaded_returns_empty_without_fetching(env, monkeypatch):   # noqa: F811
    client, login, _ = env
    h = login("alice")
    monkeypatch.setitem(edgar._ticker_cache, "map", None)
    monkeypatch.setitem(symbol_dir._cache, "map", None)

    async def boom():
        raise AssertionError("搜索不该去取代码表")
    monkeypatch.setattr(mobile_watchlist, "ensure_names", boom)
    r = client.get("/api/m/company/search", params={"q": "apple"}, headers=h).json()
    assert r == {"results": [], "table_loaded": False}
    # 只有 Nasdaq 目录在：照样能找
    monkeypatch.setitem(symbol_dir._cache, "map", DIR)
    r = client.get("/api/m/company/search", params={"q": "qqq"}, headers=h).json()
    assert r == {"results": [{"ticker": "QQQ", "name": "Invesco QQQ Trust, Series 1"}], "table_loaded": True}


def test_index_is_rebuilt_when_a_table_is_replaced(tables, monkeypatch):
    client, h = tables
    assert _tickers(client, h, "nvidia") == ["NVDA"]
    monkeypatch.setitem(edgar._ticker_cache, "map",
                        {"NEW": {"cik_str": 9, "ticker": "NEW", "title": "Newly Listed Nvidia Rival"}})
    assert _tickers(client, h, "nvidia") == ["NEW"]
