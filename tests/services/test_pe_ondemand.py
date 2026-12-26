# -*- coding: utf-8 -*-
"""手机加票时现算 PE：队列、去重、失败冷却、并表优先级、接口上的 pe_pending。

不联网：runner 换成假的，假的 runner 直接往临时目录写现算那份文件。
"""
import json
import threading

import pytest

from app.mobile import context as ctx
from app.services import pe_ondemand
from valuation import pe_rank
from tests.mobile.test_mobile_service import env, _row  # noqa: F401 —— 复用假 scanner / PE 表 / 用户库


@pytest.fixture
def ondemand(monkeypatch):
    monkeypatch.setenv("MOBILE_PE_ONDEMAND", "1")
    monkeypatch.setenv("SEC_EMAIL", "test@example.com")
    pe_ondemand.reset()
    calls = []
    monkeypatch.setattr(pe_ondemand, "runner", lambda batch: calls.append(list(batch)) or True)
    yield calls
    pe_ondemand.wait_idle()
    pe_ondemand.reset()


def test_disabled_by_env_or_without_email(monkeypatch):
    monkeypatch.setenv("MOBILE_PE_ONDEMAND", "0")
    assert pe_ondemand.request(["AAA"]) == []
    monkeypatch.setenv("MOBILE_PE_ONDEMAND", "1")
    monkeypatch.setenv("SEC_EMAIL", "")
    monkeypatch.setattr(pe_ondemand.edgar, "contact_email",
                        lambda: (_ for _ in ()).throw(pe_ondemand.edgar.EdgarError(500, "x")))
    assert pe_ondemand.request(["AAA"]) == []


def test_batches_dedupes_and_runs_in_background(ondemand, monkeypatch):
    gate = threading.Event()
    calls = ondemand

    def slow(batch):
        gate.wait(2)
        calls.append(list(batch))
        return True
    monkeypatch.setattr(pe_ondemand, "runner", slow)
    monkeypatch.setattr(pe_ondemand, "BATCH", 2)
    assert pe_ondemand.request(["A", "B", "C"]) == ["A", "B", "C"]
    assert pe_ondemand.request(["A", "C", "D"]) == ["D"]       # 在排 / 在算的不重复排
    assert all(pe_ondemand.is_pending(t) for t in "ABCD")
    gate.set()
    assert pe_ondemand.wait_idle()
    assert calls == [["A", "B"], ["C", "D"]]
    assert not pe_ondemand.is_pending("A")


def test_queue_cap(ondemand, monkeypatch):
    gate = threading.Event()
    monkeypatch.setattr(pe_ondemand, "runner", lambda b: gate.wait(2) or True)
    monkeypatch.setattr(pe_ondemand, "MAX_QUEUE", 3)
    assert pe_ondemand.request(list("ABCDE")) == ["A", "B", "C"]
    gate.set()


def test_failed_batch_cools_down(ondemand, monkeypatch):
    monkeypatch.setattr(pe_ondemand, "runner", lambda b: False)
    assert pe_ondemand.request(["A"]) == ["A"]
    assert pe_ondemand.wait_idle()
    assert pe_ondemand.request(["A"]) == []                    # 一小时内不再排
    monkeypatch.setattr(pe_ondemand, "runner", lambda b: 1 / 0)  # 抛异常线程也不能死
    assert pe_ondemand.request(["B"]) == ["B"]
    assert pe_ondemand.wait_idle()
    assert pe_ondemand.request(["C"]) == ["C"]


def test_merge_ondemand_upserts_and_expires():
    old = {"rows": [{"ticker": "OLD", "asof": "2026-11-20"},
                    {"ticker": "KEEP", "asof": "2026-12-01"},
                    {"ticker": "NEW", "asof": "2026-12-01", "close": 1}]}
    m = pe_rank.merge_ondemand(old, [{"ticker": "NEW", "close": 2}], "2026-12-04", "g")
    assert [(r["ticker"], r["asof"]) for r in m["rows"]] == [("KEEP", "2026-12-01"),
                                                           ("NEW", "2026-12-04")]
    assert m["rows"][1]["close"] == 2
    assert pe_rank.merge_ondemand(None, [], "2026-12-04", "g")["rows"] == []
    assert pe_rank.ONDEMAND_FILE == pe_ondemand.ONDEMAND_FILE


def test_ondemand_rows_rank_below_main_and_extra(tmp_path):
    pe = tmp_path
    (pe / "pe_rank_2026-12-03.json").write_text(json.dumps(
        {"asof": "2026-12-03", "rows": [{"ticker": "AAA", "gaap": {"pe": 10.0}}]}), encoding="utf-8")
    (pe / "pe_rank_extra_2026-12-03.json").write_text(json.dumps(
        {"asof": "2026-12-03", "rows": [{"ticker": "XXX", "gaap": {"pe": 20.0}}]}), encoding="utf-8")
    (pe / pe_ondemand.ONDEMAND_FILE).write_text(json.dumps({"asof": "2026-12-04", "rows": [
        {"ticker": "AAA", "asof": "2026-12-04", "gaap": {"pe": 99.0}},
        {"ticker": "XXX", "asof": "2026-12-04", "gaap": {"pe": 99.0}},
        {"ticker": "NEW", "asof": "2026-12-04", "gaap": {"pe": 30.0}}]}), encoding="utf-8")
    sh = ctx.Shared(scanner_dir=tmp_path, pe_dir=pe)
    got = {t: ctx.valuation(sh.pe, t) for t in ("AAA", "XXX", "NEW")}
    assert (got["AAA"]["ttm_pe"], got["XXX"]["ttm_pe"], got["NEW"]["ttm_pe"]) == (10.0, 20.0, 30.0)
    assert got["NEW"]["asof"] == "2026-12-04"


def test_adding_ticker_starts_pe_and_shows_pending(env, ondemand, monkeypatch, tmp_path):  # noqa: F811
    client, login, _ = env
    h = login("alice")
    gate = threading.Event()
    calls = ondemand
    pe_dir = ctx.pe_rank_service.OUT_DIR

    def fake(batch):            # 假装算完：往现算那份里写一行
        gate.wait(2)
        calls.append(list(batch))
        (pe_dir / pe_ondemand.ONDEMAND_FILE).write_text(json.dumps({"rows": [
            {"ticker": t, "asof": "2026-12-04", "gaap": {"pe": 12.5, "r10": 33.0}} for t in batch]}),
            encoding="utf-8")
        return True
    monkeypatch.setattr(pe_ondemand, "runner", fake)

    r = client.put("/api/m/me/watchlist", headers=h, json={"tickers": ["AAA", "IDX", "NEWCO"]})
    assert r.status_code == 200
    rows = {x["ticker"]: x for x in r.json()["rows"]}
    assert rows["NEWCO"]["pe_pending"] is True and rows["NEWCO"]["pe"] is None
    assert rows["AAA"]["pe_pending"] is False                  # 表里有的不现算
    assert rows["IDX"]["pe_pending"] is False                  # 有行但 skip（指数）的也不算
    card = client.get("/api/m/ticker/NEWCO", headers=h).json()
    assert card["valuation"]["pending"] is True
    assert card["valuation"]["missing"] == ctx.PE_COMPUTING

    gate.set()
    assert pe_ondemand.wait_idle()
    assert calls == [["NEWCO"]]
    row = _row(client.get("/api/m/me/watchlist", headers=h).json(), "NEWCO")
    assert row["pe_pending"] is False
    assert row["pe"]["ttm_pe"] == 12.5 and row["pe"]["asof"] == "2026-12-04"
    assert calls == [["NEWCO"]]                                # 有了就不再排


def test_card_outside_watchlist_does_not_compute(env, ondemand):  # noqa: F811
    client, login, _ = env
    h = login("bob")
    card = client.get("/api/m/ticker/ZZZ", headers=h).json()
    assert card["valuation"] is None or not card["valuation"].get("pending")
    assert pe_ondemand.wait_idle()
    assert ondemand == []


def test_added_ticker_is_kept_unless_the_fetch_failed(monkeypatch):
    ok = {"ticker": "COST", "gaap": {"pe": 50.0}}
    etf = {"ticker": "QQQ", "kind": "etf", "skip": pe_rank.ETF_SKIP}
    err = {"ticker": "SPY", "skip": "Expecting value: line 1 column 1 (char 0)"}
    gone = {"ticker": "ZZZZ", "skip": "SEC EDGAR 中未找到 ZZZZ", "nodata": True}

    def added(row, quote_type):
        monkeypatch.setattr(pe_rank, "collect", lambda t, kind, email: row)
        monkeypatch.setattr(pe_rank, "_quote_type", lambda t: quote_type)
        return pe_rank.collect_added(row["ticker"], "stock", "x@example.com")
    assert added(ok, "EQUITY") is ok and not pe_rank.failed(ok)
    assert added(etf, None) is etf and not pe_rank.failed(etf)
    assert added(err, "ETF") == {"ticker": "SPY", "kind": "etf", "skip": pe_rank.ETF_SKIP}
    for qt in ("EQUITY", None):
        assert pe_rank.failed(added(err, qt))                 # 临时取数失败：不落盘，冷却后重试
        assert not pe_rank.failed(added(gone, qt))            # SEC 本来就没有：写进去，不用再试


def test_run_ondemand_keeps_the_scanner_etf_mark(tmp_path, monkeypatch):
    """网页票单里删掉的 ETF，手机名单里还有：现算时照 scanner 标的 etf 跳过，不当个股去取。"""
    from valuation import pe_rank
    toml = tmp_path / "scanner.toml"
    toml.write_text('[tickers.GLD]\nkind = "etf"\n', encoding="utf-8")
    wl = tmp_path / "list.txt"
    wl.write_text("QQQ etf\nNVDA\n", encoding="utf-8")
    monkeypatch.setattr(pe_rank, "SCANNER_WATCHLIST", toml)
    seen = []
    monkeypatch.setattr(pe_rank, "collect_added", lambda t, kind, email: seen.append((t, kind)) or {"ticker": t})
    assert pe_rank.run_ondemand(["GLD", "QQQ", "NVDA", "PLTR"], tmp_path, "x@example.com", wl) == 0
    assert seen == [("GLD", "etf"), ("QQQ", "etf"), ("NVDA", "stock"), ("PLTR", "stock")]


def test_run_ondemand_uses_watchlist_kind_and_fails_on_errors(tmp_path, monkeypatch):
    wl = tmp_path / "watchlist.toml"
    wl.write_text('[tickers.QQQ]' + chr(10) + 'kind = "etf"' + chr(10), encoding="utf-8")
    seen = []

    def fake_collect(t, kind, email):
        seen.append((t, kind))
        if kind == "etf":
            return {"ticker": t, "kind": kind, "skip": pe_rank.ETF_SKIP}
        return {"ticker": t, "skip": "timeout"} if t == "BAD" else {"ticker": t, "gaap": {"pe": 9.0}}
    monkeypatch.setattr(pe_rank, "collect", fake_collect)
    monkeypatch.setattr(pe_rank, "_quote_type", lambda t: "EQUITY")
    rc = pe_rank.run_ondemand(["QQQ", "GOOD", "BAD"], tmp_path, "x@example.com", wl)
    assert rc != 0
    assert seen == [("QQQ", "etf"), ("GOOD", "stock"), ("BAD", "stock")]
    d = json.loads((tmp_path / pe_rank.ONDEMAND_FILE).read_text(encoding="utf-8"))
    assert [r["ticker"] for r in d["rows"]] == ["QQQ", "GOOD"]
    assert pe_rank.run_ondemand(["GOOD"], tmp_path, "x@example.com", wl) == 0


def test_reset_to_default_list_also_computes(env, ondemand, monkeypatch):  # noqa: F811
    client, login, sdir = env
    h = login("carol")
    (sdir / "watchlist.toml").write_text(
        (sdir / "watchlist.toml").read_text(encoding="utf-8") + chr(10) + "[tickers.CCC]" + chr(10), encoding="utf-8")
    gate = threading.Event()
    monkeypatch.setattr(pe_ondemand, "runner", lambda b: gate.wait(2) or True)
    r = client.delete("/api/m/me/watchlist", headers=h)
    assert _row(r.json(), "CCC")["pe_pending"] is True
    gate.set()
