# -*- coding: utf-8 -*-
"""去 SEC 的请求：共用一个间隔、出错说人话、代码表刷新失败用旧的、没取全的结果只短暂缓存。"""
import asyncio
import threading
import time

import httpx
import pytest
from fastapi.testclient import TestClient

from app.core import edgar
from app.core.common import PARTIAL_TTL, get_or_fetch
from app.main import app
from valuation import sec_rate


def test_threads_and_the_event_loop_share_one_gap(monkeypatch):
    """分部、内部人（线程里）和增发（事件循环里）同时取数，合起来不能超过每秒 10 次。"""
    monkeypatch.setattr(edgar, "REQUEST_GAP", 0.04)
    monkeypatch.setattr(sec_rate, "_next", [0.0])
    stamps = []

    def worker():
        for _ in range(4):
            sec_rate.wait(0.04)
            stamps.append(time.monotonic())

    async def cards():
        def ok(_req):
            stamps.append(time.monotonic())
            return httpx.Response(200, json={})
        async with edgar._client("t@example.com") as real:
            async with httpx.AsyncClient(transport=httpx.MockTransport(ok),
                                         event_hooks=real.event_hooks) as c:
                await asyncio.gather(*(edgar._get_json(c, "https://data.sec.gov/x") for _ in range(4)))
    threads = [threading.Thread(target=worker) for _ in range(2)]
    for t in threads:
        t.start()
    asyncio.run(cards())
    for t in threads:
        t.join()
    # 看总时长：单个间隔会受线程唤醒的抖动影响
    assert len(stamps) == 12 and max(stamps) - min(stamps) >= 0.04 * 10


def _get(handler, url="https://data.sec.gov/x"):
    async def go():
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as c:
            return await edgar._get_json(c, url)
    return asyncio.run(go())


def _timeout(req):
    raise httpx.ReadTimeout("slow", request=req)


@pytest.mark.parametrize("handler,says", [
    (lambda r: httpx.Response(429), "返回 429"),
    (lambda r: httpx.Response(503), "返回 503"),
    (lambda r: httpx.Response(200, text="<html>maintenance</html>"), "不完整"),
    (_timeout, "超时")])
def test_upstream_trouble_becomes_a_readable_502(handler, says):
    with pytest.raises(edgar.EdgarError) as e:
        _get(handler)
    assert e.value.status == 502 and says in str(e.value) and "请稍后重试" in str(e.value)
    assert not isinstance(e.value, edgar.EdgarBlocked)


def test_403_means_stop():
    with pytest.raises(edgar.EdgarBlocked):
        _get(lambda r: httpx.Response(403))


@pytest.mark.parametrize("path", ["/api/company/AAPL", "/api/financials/AAPL", "/api/segments/AAPL",
                                  "/api/insider/AAPL", "/api/offering/AAPL"])
def test_pages_get_the_reason_not_a_bare_500(monkeypatch, path):
    monkeypatch.setattr(edgar, "contact_email", lambda: "t@example.com")
    monkeypatch.setattr(edgar, "_ticker_cache", {"map": None, "ts": 0.0})
    monkeypatch.setattr(edgar, "_client", lambda email: httpx.AsyncClient(
        transport=httpx.MockTransport(lambda r: httpx.Response(503))))
    r = TestClient(app, raise_server_exceptions=False).get(path)
    assert r.status_code == 502 and "返回 503" in r.json()["detail"]


def test_an_unhandled_httpx_error_is_still_readable(monkeypatch):
    async def boom(*_a):
        raise httpx.ConnectError("no route")
    monkeypatch.setattr(edgar, "contact_email", lambda: "t@example.com")
    monkeypatch.setattr(edgar, "company_info", boom)
    r = TestClient(app, raise_server_exceptions=False).get("/api/company/AAPL")
    assert r.status_code == 502 and "连不上" in r.json()["detail"]


def test_ticker_table_refresh_failure_keeps_the_old_table(monkeypatch):
    old = {"AAPL": {"cik_str": 320193, "ticker": "AAPL"}}
    cache = {"map": old, "ts": time.time() - edgar.TICKER_TTL - 10}
    monkeypatch.setattr(edgar, "_ticker_cache", cache)
    calls = []

    def down(req):
        calls.append(req)
        return httpx.Response(503)

    async def twice():
        async with httpx.AsyncClient(transport=httpx.MockTransport(down)) as c:
            return [await edgar._ticker_map(c), await edgar._ticker_map(c)]
    assert asyncio.run(twice()) == [old, old]
    assert len(calls) == 1                      # 几分钟内不再去撞
    cache["ts"] -= edgar.TICKER_RETRY + 1
    asyncio.run(twice())
    assert len(calls) == 2


def test_ticker_table_is_downloaded_once_when_many_ask(monkeypatch):
    calls = []

    async def table(req):
        calls.append(req)
        await asyncio.sleep(0.05)
        return httpx.Response(200, json={"0": {"cik_str": 1, "ticker": "abc", "title": "x"}})

    async def many():
        async with httpx.AsyncClient(transport=httpx.MockTransport(table)) as c:
            return await asyncio.gather(*(edgar._ticker_map(c) for _ in range(12)))
    for start in ({"map": None, "ts": 0.0}, {"map": {"OLD": {}}, "ts": 0.0}):
        calls.clear()
        monkeypatch.setattr(edgar, "_ticker_cache", dict(start))
        got = asyncio.run(many())
        assert len(calls) == 1 and "ABC" in edgar._ticker_cache["map"]
        # 有旧表时，除了去刷新的那一个，别的都不用等
        assert sum("OLD" in m for m in got) == (11 if start["map"] else 0)


def test_waiting_requests_share_one_failure(monkeypatch):
    """刚启动、SEC 又不通：排队的请求不能一个接一个各等一次超时。"""
    calls = []

    async def down(req):
        calls.append(req)
        await asyncio.sleep(0.05)
        raise httpx.ConnectTimeout("x")

    async def many():
        async with httpx.AsyncClient(transport=httpx.MockTransport(down)) as c:
            got = await asyncio.gather(*(edgar._ticker_map(c) for _ in range(10)), return_exceptions=True)
            assert all(isinstance(e, edgar.EdgarError) for e in got) and len(calls) == 1
            with pytest.raises(edgar.EdgarError):      # 之后来的照常再试
                await edgar._ticker_map(c)
            assert len(calls) == 2
    monkeypatch.setattr(edgar, "_ticker_cache", {"map": None, "ts": 0.0})
    asyncio.run(many())


def test_slow_sec_does_not_restart_the_name_download(monkeypatch):
    """手机端只等几秒，等不到就先不显示名字；下载接着跑，下一次请求就有了。"""
    from app.mobile import context
    calls = []

    async def slow(req):
        calls.append(req)
        await asyncio.sleep(0.15)
        return httpx.Response(200, json={"0": {"cik_str": 1, "ticker": "ABC", "title": "x"}})

    async def nothing(_wait):
        return None
    monkeypatch.setattr(edgar, "_ticker_cache", {"map": None, "ts": 0.0})
    monkeypatch.setattr(edgar, "contact_email", lambda: "t@example.com")
    monkeypatch.setattr(edgar, "_client", lambda email: httpx.AsyncClient(transport=httpx.MockTransport(slow)))
    monkeypatch.setattr(context.symbol_dir, "ensure", nothing)
    monkeypatch.setattr(context, "NAMES_TIMEOUT", 0.05)

    async def go():
        for _ in range(2):
            await context.ensure_names()
        assert edgar._ticker_cache["map"] is None
        await asyncio.sleep(0.2)
    asyncio.run(go())
    assert len(calls) == 1 and context.company_name("ABC") == "x"


@pytest.mark.parametrize("raw, ok", [
    ("a@example.com\n".encode("utf-8-sig"), True), ("a@example.com".encode("utf-16"), False),
    ("a@example.com".encode("utf-16-le"), False), ("张@example.com".encode(), False), (b"", False)])
def test_contact_email_file_encodings(monkeypatch, tmp_path, raw, ok):
    monkeypatch.delenv("SEC_EMAIL", raising=False)
    monkeypatch.setattr(edgar, "__file__", str(tmp_path / "app" / "core" / "edgar.py"))
    (tmp_path / ".sec_email").write_bytes(raw)
    if ok:
        assert edgar.contact_email() == "a@example.com"
        return
    with pytest.raises(edgar.EdgarError, match="重新存成 UTF-8" if raw else "未配置"):
        edgar.contact_email()


def test_download_names_the_filing_that_failed(monkeypatch):
    monkeypatch.setattr(edgar, "RETRY_WAITS", (0.0,))
    row = {"form": "10-K", "accessionNumber": "0-0-1", "primaryDocument": "a.htm",
           "reportDate": "2025-12-31", "filingDate": "2026-02-01"}

    async def go():
        async with httpx.AsyncClient(transport=httpx.MockTransport(
                lambda r: httpx.Response(503))) as c:
            await edgar._pack(c, 1, "ABC", [row])
    with pytest.raises(edgar.EdgarError) as e:
        asyncio.run(go())
    assert e.value.status == 502 and "10-K（2025-12-31）" in str(e.value)


def test_partial_results_are_cached_briefly(monkeypatch):
    now = [1_000_000.0]
    monkeypatch.setattr("app.core.common.time.time", lambda: now[0])
    values = [{"partial": True, "n": 1}, {"partial": False, "n": 2}]
    cache, locks, calls = {}, {}, []

    async def fetch():
        calls.append(1)
        return values[len(calls) - 1]

    def ask():
        return asyncio.run(get_or_fetch(cache, locks, "K", 3600, 8, fetch,
                                        partial=lambda v: v["partial"]))["n"]
    assert ask() == 1 and ask() == 1            # 连着刷新不会每次都去上游
    now[0] += PARTIAL_TTL + 1
    assert ask() == 2                           # 过一两分钟就能补齐
    now[0] += 3000
    assert ask() == 2 and len(calls) == 2       # 取全了的照常放满时长
