# -*- coding: utf-8 -*-
"""定时任务报平安：只在真跑成了的时候报；没配地址什么都不做；报不上不影响任务，也不把地址写进日志。"""
import sys
from contextlib import nullcontext

import httpx
import pytest

from app.core import heartbeat
from app.mobile import f13
from valuation import pe_rank

URL = "https://hb.example/ping/secret-id"


@pytest.fixture
def pinged(monkeypatch):
    got = []
    monkeypatch.setattr(heartbeat, "ping", got.append)
    return got


def test_ping(monkeypatch, capsys):
    seen, status = [], [200]

    def get(url, timeout):
        seen.append(url)
        return httpx.Response(status[0], request=httpx.Request("GET", url))
    monkeypatch.setattr(httpx, "get", get)
    monkeypatch.delenv("X_URL", raising=False)
    assert heartbeat.ping("X_URL") is False and seen == []
    monkeypatch.setenv("X_URL", f" {URL} ")
    assert heartbeat.ping("X_URL") is True and seen == [URL]
    status[0] = 500
    assert heartbeat.ping("X_URL") is False
    monkeypatch.setattr(httpx, "get", lambda *a, **k: (_ for _ in ()).throw(httpx.ConnectError(URL)))
    assert heartbeat.ping("X_URL") is False
    err = capsys.readouterr().err
    assert "X_URL" in err and "secret-id" not in err


@pytest.mark.parametrize("result,want", [(True, ["PE_RANK_HEARTBEAT_URL"]), (False, [])])
def test_pe_rank_reports_only_a_complete_run(monkeypatch, pinged, result, want):
    monkeypatch.setattr(sys, "argv", ["pe_rank.py"])
    monkeypatch.setattr(pe_rank, "contact_email", lambda: "t@example.com")
    monkeypatch.setattr(pe_rank, "one_at_a_time", lambda *a: nullcontext())
    monkeypatch.setattr(pe_rank, "run_table", lambda a, email: result)
    pe_rank.main()
    assert pinged == want


def test_f13_reports_only_after_publishing(monkeypatch, pinged):
    async def ok(today):
        return {}

    async def bad(today):
        raise RuntimeError("保留上一份")
    monkeypatch.setattr(f13, "refresh", bad)
    with pytest.raises(RuntimeError):
        f13.main([])
    assert pinged == []
    monkeypatch.setattr(f13, "refresh", ok)
    assert f13.main([]) == 0 and pinged == ["F13_HEARTBEAT_URL"]
