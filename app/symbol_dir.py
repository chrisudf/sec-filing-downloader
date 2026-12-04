# -*- coding: utf-8 -*-
"""Nasdaq Trader 的代码目录：美国所有上市证券（含 ETF、分级股）的代码和名称。

SEC 的公司代码表（company_tickers.json）只有向 SEC 申报的公司，没有 ETF —— QQQ、SOXL、SPY
都查不到，手机自选页上这些票就没有名字。这里拿 Nasdaq 官方每天生成的两份目录补上：
  nasdaqlisted.txt  在 Nasdaq 上市的（列：Symbol|Security Name|Market Category|Test Issue|
                    Financial Status|Round Lot Size|ETF|NextShares）
  otherlisted.txt   在 NYSE / NYSE American / Arca / Cboe 等上市的（列：ACT Symbol|Security Name|
                    Exchange|CQS Symbol|ETF|Round Lot Size|Test Issue|NASDAQ Symbol）
两份最后一行是 "File Creation Time: …"，测试代码（Test Issue = Y）不要。

只当公司名的后备：SEC 表里有的以 SEC 为准（名字更干净，"NVIDIA CORP" 而不是
"NVIDIA Corporation - Common Stock"）。取不到不报错，只是这次没有名字。
"""
from __future__ import annotations

import asyncio
import contextlib
import logging
import time

import httpx

log = logging.getLogger(__name__)

URLS = (
    "https://www.nasdaqtrader.com/dynamic/SymDir/nasdaqlisted.txt",
    "https://www.nasdaqtrader.com/dynamic/SymDir/otherlisted.txt",
)
TTL = 24 * 3600
FETCH_TIMEOUT = 30.0
MIN_ROWS = 1000         # 一份目录少于这么多只就当坏了（半截文件、改了格式），不用它
# 证券名后面常挂着类别说明，显示时去掉
_SUFFIXES = (" - Common Stock", " - Class A Common Stock", " - Class B Common Stock",
             " - Class C Capital Stock", " - American Depositary Shares", " Common Stock",
             " Ordinary Shares")

_cache: dict = {"map": None, "ts": 0.0}
_task: asyncio.Task | None = None


def _clean(name: str) -> str:
    name = name.strip()
    for s in _SUFFIXES:
        if name.endswith(s):
            return name[: -len(s)].rstrip(" ,-")
    return name


def parse(text: str) -> dict[str, dict]:
    """一份目录 -> {代码: {"name", "etf"}}。认表头决定哪一列是什么，两份目录通用。"""
    lines = [ln for ln in text.splitlines() if ln.strip()]
    if not lines:
        return {}
    head = lines[0].split("|")
    try:
        i_sym = head.index("Symbol") if "Symbol" in head else head.index("ACT Symbol")
        i_name, i_etf, i_test = head.index("Security Name"), head.index("ETF"), head.index("Test Issue")
    except ValueError:
        return {}
    out: dict[str, dict] = {}
    for ln in lines[1:]:
        if ln.startswith("File Creation Time"):
            continue
        cols = ln.split("|")
        if len(cols) < len(head) or cols[i_test] == "Y":
            continue
        sym = cols[i_sym].strip().upper()
        if sym and cols[i_name].strip():
            out[sym] = {"name": _clean(cols[i_name]), "etf": cols[i_etf] == "Y"}
    return out


async def _load() -> None:
    table: dict[str, dict] = {}
    async with httpx.AsyncClient(timeout=FETCH_TIMEOUT,
                                 headers={"User-Agent": "sec-filing-downloader"}) as client:
        for url in URLS:
            r = await client.get(url)
            r.raise_for_status()
            part = parse(r.text)
            # 每份单独查（两份平时都有五千只以上）：一份改了格式、另一份正常时，
            # 合起来照样过千，会拿半张表顶掉好的旧表
            if len(part) < MIN_ROWS:
                raise ValueError(f"{url.rsplit('/', 1)[-1]} 只解析出 {len(part)} 只")
            table.update(part)
    _cache["map"], _cache["ts"] = table, time.time()


async def ensure(wait: float) -> None:
    """表过期了就在后台取一次，最多等 wait 秒。等不到不取消下载：下一次请求就有了。
    同一时间只取一份。失败只记日志。"""
    global _task
    if _cache["map"] is not None and time.time() - _cache["ts"] < TTL:
        return
    if _task is None or _task.done():
        async def run():
            try:
                await _load()
            except Exception as e:      # noqa: BLE001
                log.warning("Nasdaq 代码目录取不到：%s", e)
                # 一小时内别再试，免得每个请求都去撞；旧表（如果有）照用
                if _cache["map"] is None:
                    _cache["map"] = {}
                _cache["ts"] = time.time() - TTL + 3600
        _task = asyncio.create_task(run())
    with contextlib.suppress(asyncio.TimeoutError, Exception):
        await asyncio.wait_for(asyncio.shield(_task), wait)


def lookup(ticker: str) -> dict | None:
    """{"name", "etf"}；表没加载或没有这个代码回 None。不联网。BRK-B 和 BRK.B 都认。"""
    table = _cache.get("map") or {}
    return table.get(ticker) or table.get(ticker.replace("-", "."))


def loaded() -> bool:
    return bool(_cache.get("map"))
