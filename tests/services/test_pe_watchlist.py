# -*- coding: utf-8 -*-
"""网页 Watchlist PE 自己的票单：文件读写、接口、按票单取行。"""
import json

import pytest
from fastapi.testclient import TestClient

from app.core import pe_watchlist as wl
from app.core.edgar import EdgarError
from app.main import app
from app.services import pe_ondemand
from app.services import pe_rank_service as ps

URL = "/api/pe_rank/watchlist"


@pytest.fixture
def files(tmp_path, monkeypatch):
    seed = tmp_path / "seed.txt"
    seed.write_text("# 注释\nSPY etf\nNVDA   # 行尾注释\n\nmsft\nNVDA\n", encoding="utf-8")
    monkeypatch.setattr(wl, "SEED", seed)
    monkeypatch.setattr(wl, "LIVE", tmp_path / "out" / "watchlist.txt")
    monkeypatch.setattr(ps, "OUT_DIR", tmp_path / "out")
    monkeypatch.setattr(ps, "_state", {"status": "idle"})
    return tmp_path / "out"


def test_the_shipped_list_reads():
    names = [t for t, _ in wl.read(wl.SEED)]
    assert "NVDA" in names and dict(wl.read(wl.SEED))["GLD"] == "etf"
    assert "MSTR" not in names and "COIN" not in names


def test_saved_list_takes_over_and_keeps_etf_marks(files):
    assert wl.read() == [("SPY", "etf"), ("NVDA", "stock"), ("MSFT", "stock")]
    assert wl.save(["pltr", "BRK.B", "SPY", "PLTR"]) == ["PLTR", "BRK-B", "SPY"]
    assert wl.read() == [("PLTR", "stock"), ("BRK-B", "stock"), ("SPY", "etf")]
    assert [p.name for p in files.iterdir()] == ["watchlist.txt"]        # 没留下临时文件
    wl.LIVE.write_bytes("\ufeffKO\r\nMO\r\n".encode("utf-8"))            # Windows 记事本存的
    assert wl.tickers() == ["KO", "MO"]
    wl.LIVE.write_bytes("# 注释\nKO\nPEP".encode("gbk"))
    assert wl.tickers() == ["KO", "PEP"]


@pytest.mark.parametrize("bad", [[], ["NVDA", "a b"], ["NVDA\nKO"], [""], ["<X>"]])
def test_a_bad_list_is_not_saved(files, bad):
    with pytest.raises(EdgarError) as e:
        wl.save(bad)
    assert e.value.status == 400 and not wl.LIVE.exists()


def test_too_many_is_refused(files):
    names = [f"{a}{b}" for a in "ABCDEFGHI" for b in "ABCDEFGHI"]
    with pytest.raises(EdgarError):
        wl.save(names)
    assert len(wl.save(names[:wl.MAX_TICKERS])) == wl.MAX_TICKERS


def _table(files, name, asof, rows, notes=()):
    files.mkdir(exist_ok=True)
    (files / name).write_text(json.dumps({"asof": asof, "rows": rows, "notes": list(notes),
                                          "skipped": "未纳入：旧的"}), encoding="utf-8")


def test_editing_online_changes_the_table_at_once(files, monkeypatch):
    c = TestClient(app)
    _table(files, "pe_rank_2026-12-26.json", "2026-12-26",
           [{"ticker": "NVDA"}, {"ticker": "MSTR"}, {"ticker": "KO"}],
           ["MSTR TTM: 亏损", "MSTR: x", "KO: y", "NVDA P/S: z"])
    _table(files, "pe_rank_extra_2026-12-26.json", "2026-12-26", [{"ticker": "PLTR", "notes": ["n"]}])
    _table(files, pe_ondemand.ONDEMAND_FILE, "2026-12-26",
           [{"ticker": "SHOP", "asof": "2026-12-22"}, {"ticker": "NET", "asof": "2026-12-26"}])
    asked = []
    monkeypatch.setattr(pe_ondemand, "request", asked.append)
    monkeypatch.setattr(pe_ondemand, "is_pending", lambda t: t == "SHOP")
    assert c.put(URL, json={"tickers": ["KO", "PLTR", "NVDA", "SHOP", "NET", "ZZZ"]}).status_code == 200
    assert c.get(URL).json() == {"tickers": ["KO", "PLTR", "NVDA", "SHOP", "NET", "ZZZ"]}
    d = c.get("/api/pe_rank").json()
    assert [r["ticker"] for r in d["rows"]] == ["KO", "PLTR", "NVDA", "NET"]      # 顺序跟票单
    assert d["notes"] == ["KO: y", "NVDA P/S: z", "PLTR: n"] and "skipped" not in d
    # SHOP 只有几天前的旧数：不能当今天的摆出来，重新算
    assert asked == [["SHOP", "ZZZ"]] and d["computing"] == ["SHOP"] and d["missing"] == ["ZZZ"]
    monkeypatch.setattr(ps, "_state", {"status": "running"})                    # 整表在刷新：不另起进程
    c.get("/api/pe_rank")
    assert len(asked) == 1


def test_a_row_that_failed_in_the_table_uses_the_one_computed_the_same_day():
    table = {"asof": "2026-12-26", "rows": [{"ticker": "PLTR", "skip": "限流"}, {"ticker": "GLD", "skip": "ETF"}]}
    other = {"asof": "2026-12-26", "rows": [{"ticker": "PLTR", "close": 1}, {"ticker": "GLD", "skip": "别的"}]}
    d, missing = ps.by_watchlist(table, ["PLTR", "GLD"], [None, other])
    assert d["rows"] == [{"ticker": "PLTR", "close": 1}, {"ticker": "GLD", "skip": "ETF"}] and missing == []


def test_bad_requests_say_why(files):
    c = TestClient(app)
    r = c.put(URL, json={"tickers": ["NVDA", "12$"]})
    assert r.status_code == 400 and "12$" in r.json()["detail"]
    assert c.put(URL, json={}).status_code == 422
