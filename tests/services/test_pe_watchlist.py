# -*- coding: utf-8 -*-
"""网页 Watchlist PE 自己的票单：文件读写、接口、按票单取行。"""
import json

import pytest
from fastapi.testclient import TestClient

from app.core import pe_watchlist as wl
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


def test_the_server_file_takes_over(files):
    assert wl.read() == [("SPY", "etf"), ("NVDA", "stock"), ("MSFT", "stock")]
    files.mkdir()
    wl.LIVE.write_bytes("\ufeffKO\r\nMO\r\n".encode("utf-8"))            # Windows 记事本存的
    assert wl.tickers() == ["KO", "MO"]
    wl.LIVE.write_bytes("# 注释\nKO\nPEP".encode("gbk"))
    assert wl.tickers() == ["KO", "PEP"]


def test_personal_changes_sit_on_top_of_the_default(files):
    assert wl.personal() == ["SPY", "NVDA", "MSFT"]
    assert wl.personal("pltr,BRK.B,PLTR,nvda", "SPY,ZZZ") == ["NVDA", "MSFT", "PLTR", "BRK-B"]
    assert wl.personal("SPY", "SPY") == ["SPY", "NVDA", "MSFT"]
    files.mkdir()
    wl.LIVE.write_text("SPY etf\nKO\nPLTR\n", encoding="utf-8")       # 默认名单改了：跟着变，不重复
    assert wl.personal("PLTR", "SPY") == ["KO", "PLTR"]


@pytest.mark.parametrize("q", ["add=a b", "add=12$", "add=<X>", "remove=NVDA%0AKO", "remove=SPY,NVDA,MSFT"])
def test_a_bad_list_is_refused(files, q):
    assert TestClient(app).get(f"{URL}?{q}").status_code == 400


def test_too_many_is_refused_but_the_table_still_opens(files, monkeypatch):
    names = [f"{a}{b}" for a in "ABCDEFGHI" for b in "ABCDEFGHI"]
    c = TestClient(app)
    assert c.get(URL, params={"add": ",".join(names)}).status_code == 400
    assert len(c.get(URL, params={"add": ",".join(names[:77])}).json()["tickers"]) == wl.MAX_TICKERS
    _table(files, "pe_rank_2026-12-26.json", "2026-12-26", [{"ticker": "NVDA"}])
    asked = []
    monkeypatch.setattr(pe_ondemand, "request", asked.append)
    assert c.get("/api/pe_rank", params={"add": ",".join(names)}).status_code == 200
    assert asked[0] == names[:wl.MAX_TICKERS]                    # 自己加的优先，默认的让位


def test_a_longer_default_never_pushes_out_my_own_tickers(files):
    files.mkdir()
    default = [f"{a}{b}" for a in "ABCDEFGHI" for b in "ABCDEFGHI"]                  # 81 只
    wl.LIVE.write_text("\n".join(default), encoding="utf-8")
    assert wl.fitted("PLTR") == default[:wl.MAX_TICKERS - 1] + ["PLTR"]
    c = TestClient(app)
    assert c.get(URL).json()["default"] == default                                    # 编辑框打得开
    assert c.get(URL, params={"add": "PLTR"}).status_code == 400                     # 存的时候说清楚
    assert c.get(URL, params={"add": "PLTR", "remove": "AA,AB"}).status_code == 200


def _table(files, name, asof, rows, notes=()):
    files.mkdir(exist_ok=True)
    (files / name).write_text(json.dumps({"asof": asof, "rows": rows, "notes": list(notes),
                                          "skipped": "未纳入：旧的"}), encoding="utf-8")


def test_personal_changes_shape_the_table_and_nobody_elses(files, monkeypatch):
    c = TestClient(app)
    files.mkdir()
    wl.LIVE.write_text("KO\nMSTR\nNVDA\n", encoding="utf-8")
    _table(files, "pe_rank_2026-12-26.json", "2026-12-26",
           [{"ticker": "NVDA"}, {"ticker": "MSTR"}, {"ticker": "KO"}],
           ["MSTR TTM: 亏损", "MSTR: x", "KO: y", "NVDA P/S: z"])
    _table(files, "pe_rank_extra_2026-12-26.json", "2026-12-26", [{"ticker": "PLTR", "notes": ["n"]}])
    _table(files, pe_ondemand.ONDEMAND_FILE, "2026-12-26",
           [{"ticker": "SHOP", "asof": "2026-12-22"}, {"ticker": "NET", "asof": "2026-12-26"}])
    asked = []
    monkeypatch.setattr(pe_ondemand, "request", asked.append)
    monkeypatch.setattr(pe_ondemand, "is_pending", lambda t: t == "SHOP")
    mine = {"add": "PLTR,SHOP,NET,ZZZ", "remove": "MSTR"}
    assert c.get(URL, params=mine).json() == {"default": ["KO", "MSTR", "NVDA"],
                                              "tickers": ["KO", "NVDA", "PLTR", "SHOP", "NET", "ZZZ"]}
    d = c.get("/api/pe_rank", params=mine).json()
    assert [r["ticker"] for r in d["rows"]] == ["KO", "NVDA", "PLTR", "NET"]      # 默认的在前，自己加的在后
    assert d["notes"] == ["KO: y", "NVDA P/S: z", "PLTR: n"] and "skipped" not in d
    # SHOP 只有几天前的旧数：不能当今天的摆出来，重新算
    assert asked == [["SHOP", "ZZZ"]] and d["computing"] == ["SHOP"] and d["missing"] == ["ZZZ"]
    monkeypatch.setattr(ps, "_state", {"status": "running"})                    # 整表在刷新：不另起进程
    c.get("/api/pe_rank", params=mine)
    assert len(asked) == 1
    # 别人打开的还是默认名单，服务器上的文件没动
    assert [r["ticker"] for r in c.get("/api/pe_rank").json()["rows"]] == ["KO", "MSTR", "NVDA"]
    assert wl.LIVE.read_text(encoding="utf-8") == "KO\nMSTR\nNVDA\n"


def test_a_row_that_failed_in_the_table_uses_the_one_computed_the_same_day():
    table = {"asof": "2026-12-26", "rows": [{"ticker": "PLTR", "skip": "限流"}, {"ticker": "GLD", "skip": "ETF"}]}
    other = {"asof": "2026-12-26", "rows": [{"ticker": "PLTR", "close": 1}, {"ticker": "GLD", "skip": "别的"}]}
    d, missing = ps.by_watchlist(table, ["PLTR", "GLD"], [None, other])
    assert d["rows"] == [{"ticker": "PLTR", "close": 1}, {"ticker": "GLD", "skip": "ETF"}] and missing == []


def test_the_web_cannot_change_the_default_list(files):
    c = TestClient(app)
    assert c.put(URL, json={"tickers": ["NVDA"]}).status_code == 405 and not wl.LIVE.exists()
    r = c.get(URL, params={"add": "NVDA,12$"})
    assert r.status_code == 400 and "12$" in r.json()["detail"]
