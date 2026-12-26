# -*- coding: utf-8 -*-
"""手机用户自己加的、默认名单以外的票：PE 单独算一份、卡片上也有申报和内部人买入。"""
import json

from app.mobile import context as ctx
from app.mobile import store
from app.services import pe_rank_service as ps
from app.services import ticker_card_service as tc
from tests.mobile.test_mobile_service import _res, _row, _write_scan, env  # noqa: F401 —— fixture
from valuation import pe_rank as pr

WL = '[tickers]\nAAA = { kind = "stock" }\nQQQ = { kind = "etf" }\n'


def _users(monkeypatch, tmp_path, lists):
    """建几个用户，各有一份自己的名单。"""
    monkeypatch.setenv("MOBILE_DB", str(tmp_path / "m.db"))
    for i, tickers in enumerate(lists):
        uid, _token = store.add_user(f"u{i}")
        store.set_watchlist(uid, tickers)


def _run(monkeypatch, tmp_path, *argv, capsys=None):
    """main() 走真实写文件路径，联网的 collect 换成假的：记下算了哪些票。"""
    seen = []

    def collect(t, kind, email):
        seen.append((t, kind))
        if kind in pr.SKIP_KINDS:
            return {"ticker": t, "kind": kind, "skip": pr.ETF_SKIP}
        if t == "BAD":
            return {"ticker": t, "skip": "SEC 没有这个代码", "nodata": True}    # 混进了写错的代码
        return {"ticker": t, "notes": [], "close": 10.0, "px_date": "2026-12-02",
                "gaap": {"err": "x"}, "op": {"err": "x"}, "fwd": {}, "yh": {}, "fy_labels": None}

    monkeypatch.setattr(pr, "collect", collect)
    monkeypatch.setattr(pr, "_quote_type", lambda t: "EQUITY")
    monkeypatch.setattr(pr, "render", lambda rows, asof, intraday=False: ("", []))
    monkeypatch.setattr(pr, "csv_rows", lambda rows: [{"ticker": r["ticker"]} for r in rows])
    monkeypatch.setattr(pr, "contact_email", lambda: "test@example.com")
    monkeypatch.setattr(pr, "us_market_open", lambda: False)
    wl = tmp_path / "watchlist.toml"
    wl.write_text(WL, encoding="utf-8")
    out = tmp_path / "out"
    monkeypatch.setattr("sys.argv", ["pe_rank.py", "--out-dir", str(out), "--watchlist", str(wl), *argv])
    pr.main()
    return out, seen


# --------------------------------------------------------------------------
# 哪些票算「额外的」
# --------------------------------------------------------------------------

def test_no_user_db_means_no_extras(monkeypatch, tmp_path):
    monkeypatch.setenv("MOBILE_DB", str(tmp_path / "nope.db"))
    assert pr.extra_tickers(["AAA"]) == []
    assert not (tmp_path / "nope.db").exists()                 # 只是问一下，不能顺手把库建出来


def test_extras_are_what_users_added_beyond_the_list(monkeypatch, tmp_path):
    _users(monkeypatch, tmp_path, [["AAA", "PLTR", "SHOP"], ["PLTR", "NET"], ["PLTR", "SHOP"]])
    # 看的人多的在前；默认名单里已有的不算
    assert pr.extra_tickers(["AAA", "QQQ"]) == ["PLTR", "SHOP", "NET"]
    assert pr.extra_tickers(["aaa"]) == ["PLTR", "SHOP", "NET"]              # 票单里大小写不敏感
    assert pr.extra_tickers(["AAA"], limit=2) == ["PLTR", "SHOP"]
    assert pr.extra_tickers(["AAA", "PLTR", "SHOP", "NET"]) == []


def test_phone_defaults_missing_from_the_web_list_are_still_computed(monkeypatch, tmp_path, capsys):
    """网页票单和手机默认名单（scanner 的 watchlist.toml）是两份：网页上删掉的票，手机上照样每天有 PE。"""
    from app.core import pe_watchlist
    _users(monkeypatch, tmp_path, [["PLTR", "MSTR"]])
    toml = tmp_path / "scanner.toml"
    toml.write_text('[tickers.AAA]\n[tickers.MSTR]\n[tickers.GLD]\nkind = "etf"\n', encoding="utf-8")
    live = tmp_path / "list.txt"
    live.write_text("AAA\n", encoding="utf-8")
    monkeypatch.setattr(pr, "SCANNER_WATCHLIST", toml)
    monkeypatch.setattr(pe_watchlist, "LIVE", live)
    seen = []
    monkeypatch.setattr(pr, "collect", lambda t, kind, email: seen.append((t, kind)) or
                        {"ticker": t, "skip": pr.ETF_SKIP, "nodata": True})
    monkeypatch.setattr(pr, "contact_email", lambda: "test@example.com")
    monkeypatch.setattr("sys.argv", ["pe_rank.py", "--out-dir", str(tmp_path / "o")])
    pr.main()
    assert seen == [("AAA", "stock"), ("MSTR", "stock"), ("GLD", "etf"), ("PLTR", "stock")]
    main = json.loads(ps.latest_file(tmp_path / "o").read_text(encoding="utf-8"))
    assert [r["ticker"] for r in main["rows"]] == ["AAA"]
    monkeypatch.setattr(pr, "SCANNER_WATCHLIST", tmp_path / "none.toml")      # scanner 不在：只少这一块
    assert pr.scanner_tickers() == [] and "读不到 scanner 的名单" in capsys.readouterr().err


def test_reading_the_user_list_can_never_break_the_main_table(monkeypatch, tmp_path, capsys):
    _users(monkeypatch, tmp_path, [["PLTR"]])

    def boom(limit, **kw):
        raise RuntimeError("库坏了")
    monkeypatch.setattr(store, "watched_tickers", boom)
    assert pr.extra_tickers(["AAA"]) == []
    assert "这次不算额外的票" in capsys.readouterr().err


# --------------------------------------------------------------------------
# 跑表：主表不变，额外的票单独一个文件
# --------------------------------------------------------------------------

def test_main_writes_extras_to_their_own_file(monkeypatch, tmp_path, capsys):
    _users(monkeypatch, tmp_path, [["AAA", "PLTR", "BAD"], ["PLTR"]])
    out, seen = _run(monkeypatch, tmp_path)
    # 先算完主表，再算额外的；额外的一律当个股算
    assert seen == [("AAA", "stock"), ("QQQ", "etf"), ("PLTR", "stock"), ("BAD", "stock")]

    main = json.loads(ps.latest_file(out).read_text(encoding="utf-8"))
    assert [r["ticker"] for r in main["rows"]] == ["AAA", "QQQ"]            # 网页那张表里没有别人加的票

    extra_path = ps.latest_extra_file(out)
    assert extra_path is not None and extra_path.name.startswith("pe_rank_extra_")
    extra = json.loads(extra_path.read_text(encoding="utf-8"))
    assert [r["ticker"] for r in extra["rows"]] == ["PLTR", "BAD"]
    assert extra["rows"][1]["skip"] == "SEC 没有这个代码"

    # 进度行的总数把额外的票也算上（网页的进度条靠它）
    err = capsys.readouterr().err
    assert "[1/4] AAA" in err and "[3/4] PLTR" in err and "[4/4] BAD" in err


def test_no_extra_file_when_nothing_extra_or_switched_off(monkeypatch, tmp_path):
    _users(monkeypatch, tmp_path, [["AAA"]])                    # 只有默认名单里的票
    out, seen = _run(monkeypatch, tmp_path)
    assert [t for t, _ in seen] == ["AAA", "QQQ"] and ps.latest_extra_file(out) is None

    uid, _token = store.add_user("later")                      # 又来一个人，加了名单以外的票
    store.set_watchlist(uid, ["PLTR"])
    out, seen = _run(monkeypatch, tmp_path, "--no-extras")
    assert "PLTR" not in [t for t, _ in seen] and ps.latest_extra_file(out) is None

    out, seen = _run(monkeypatch, tmp_path, "--tickers", "AAA")       # 手工只跑几只：不带额外的
    assert [t for t, _ in seen] == ["AAA"] and ps.latest_extra_file(out) is None


def test_extra_file_is_invisible_to_the_web_table(tmp_path):
    (tmp_path / "pe_rank_2026-12-01.json").write_text("{}", encoding="utf-8")
    (tmp_path / "pe_rank_extra_2026-12-03.json").write_text("{}", encoding="utf-8")
    (tmp_path / "pe_rank_extra_2026-12-02.json").write_text("{}", encoding="utf-8")
    (tmp_path / "pe_rank_extra_notadate.json").write_text("{}", encoding="utf-8")
    assert ps.latest_file(tmp_path).name == "pe_rank_2026-12-01.json"       # 日期更新的 extra 不会顶替主表
    assert ps.latest_extra_file(tmp_path).name == "pe_rank_extra_2026-12-03.json"
    assert ps.latest_extra_file(tmp_path / "missing") is None


# --------------------------------------------------------------------------
# 两份并成一张
# --------------------------------------------------------------------------

def test_merge_pe():
    main = {"asof": "2026-12-01", "rows": [{"ticker": "AAA", "gaap": {"pe": 30.0}}]}
    extra = {"asof": "2026-12-03", "rows": [{"ticker": "PLTR", "gaap": {"pe": 200.0}},
                                            {"ticker": "AAA", "gaap": {"pe": 1.0}}]}
    merged = ctx.merge_pe(main, extra)
    assert [r["ticker"] for r in merged["rows"]] == ["AAA", "PLTR"]
    assert merged["rows"][0]["gaap"]["pe"] == 30.0                           # 两边都有：主表为准
    assert merged["asof"] == "2026-12-01" and merged["rows"][1]["asof"] == "2026-12-03"
    assert main["rows"] == [{"ticker": "AAA", "gaap": {"pe": 30.0}}]         # 没改原来那份

    assert ctx.merge_pe(main, None) is main and ctx.merge_pe(None, None) is None
    only = ctx.merge_pe(None, extra)
    assert only["asof"] == "2026-12-03" and len(only["rows"]) == 2
    # 并进来的行用自己的日期
    assert tc.valuation_from(merged, "PLTR")["asof"] == "2026-12-03"
    assert tc.valuation_from(merged, "AAA")["asof"] == "2026-12-01"


# --------------------------------------------------------------------------
# 手机接口
# --------------------------------------------------------------------------

EXTRA_PE = {"asof": "2026-12-03", "rows": [
    {"ticker": "PLTR", "close": 150.0, "px_date": "2026-12-02",
     "gaap": {"pe": 210.0, "r10": 60.0, "r3": 55.0},
     "fwd": {"fy1_pe": 150.0, "fy2_pe": 110.0}, "fy_labels": ["FY2026", "FY2027"]},
    # 同一个代码主表里也有：不能盖掉主表的数
    {"ticker": "AAA", "gaap": {"pe": 1.0, "r10": 1.0, "r3": 1.0}, "fwd": {}}]}

PLTR_SCAN = {
    "symbol": "PLTR", "state": "PULLBACK", "prev_state": "UPTREND", "extra": True, "error": None,
    "earnings": "", "notes": [],
    "tech": {"close": 150.0, "as_of": "2026-11-27", "change_pct": -2.0, "sma20": 160.0,
             "sma200": 120.0, "vs_sma20_pct": -6.2, "vs_sma200_pct": 25.0,
             "from_52w_high_pct": -20.0},
    "8k": {"events": [{"form": "8-K", "filed": "2026-11-25", "tier": "important",
                       "labels": [["5.02", "高管/董事变动", "important"]],
                       "snippet": "首席运营官离任", "url": "https://www.sec.gov/x"}]},
    "insider": {"summary": {"window_days": 30, "n": 2, "n_buyers": 2, "value": 1_500_000.0,
                            "avg_price": 148.0, "cluster": True},
                "buys": [{"secret": "不该出现"}]},
    "csp": {"why": "不该出现"}}


def _add_extra_scan(sdir, *results):
    path = sdir / "reports" / "latest-close.json"
    scan = json.loads(path.read_text(encoding="utf-8"))
    scan["extra_results"] = list(results)
    path.write_text(json.dumps(scan), encoding="utf-8")


def test_added_ticker_gets_pe_once_the_extra_table_exists(env):
    client, login, sdir = env
    h = login("alice")
    client.put("/api/m/me/watchlist", json={"tickers": ["AAA", "PLTR"]}, headers=h)

    # 还没算过：一句手机用户看得懂的话，不提「watchlist PE 表」
    card = client.get("/api/m/ticker/PLTR", headers=h).json()
    assert card["valuation"]["missing"] == ctx.PE_NOT_YET
    assert "watchlist" not in card["valuation"]["missing"]
    assert _row(client.get("/api/m/me/watchlist", headers=h).json(), "PLTR")["pe"] is None
    # 网页那边的卡片用的还是原来那句
    assert tc.valuation_from({"asof": "x", "rows": []}, "PLTR")["missing"] == tc.NOT_IN_TABLE

    (ps.OUT_DIR / "pe_rank_extra_2026-12-03.json").write_text(json.dumps(EXTRA_PE), encoding="utf-8")
    card = client.get("/api/m/ticker/PLTR", headers=h).json()
    v = card["valuation"]
    assert v["ttm_pe"] == 210.0 and v["r10"] == 60.0 and v["fy2_pe"] == 110.0
    assert v["asof"] == "2026-12-03" and v["px_date"] == "2026-12-02"
    rows = client.get("/api/m/me/watchlist", headers=h).json()
    assert _row(rows, "PLTR")["pe"] == {"ttm_pe": 210.0, "r10": 60.0, "fy2_pe": 110.0,
                                        "ntm_pe": None, "fy2_down": False, "asof": "2026-12-03"}
    assert _row(rows, "AAA")["pe"]["ttm_pe"] == 30.0                         # 主表的数没被盖掉


def test_added_ticker_card_shows_filings_and_insider_buys(env):
    client, login, sdir = env
    _add_extra_scan(sdir, PLTR_SCAN)
    h = login("alice")
    client.put("/api/m/me/watchlist", json={"tickers": ["AAA", "PLTR"]}, headers=h)

    card = client.get("/api/m/ticker/PLTR", headers=h).json()
    assert card["events"] == [{"tier": "important", "mark": "🟠", "form": "8-K",
                               "filed": "2026-11-25", "labels": "5.02 高管/董事变动",
                               "snippet": "首席运营官离任", "url": "https://www.sec.gov/x"}]
    assert card["events_error"] is None
    assert card["insider"] == {"n": 2, "n_buyers": 2, "value": 1_500_000.0, "avg_price": 148.0,
                               "cluster": True, "window_days": 30}
    assert "不该出现" not in json.dumps(card, ensure_ascii=False)             # 逐笔买入、期权票照样不往外给

    # 动态里也有
    kinds = {(i["ticker"], i["kind"]) for i in client.get("/api/m/feed", headers=h).json()["items"]}
    assert ("PLTR", "filing") in kinds and ("PLTR", "insider") in kinds


def test_added_ticker_with_failed_filing_lookup_says_so(env):
    client, login, sdir = env
    _add_extra_scan(sdir, {**PLTR_SCAN, "8k": {"error": "SEC 请求超时"}, "insider": None})
    h = login("alice")
    client.put("/api/m/me/watchlist", json={"tickers": ["PLTR"]}, headers=h)
    card = client.get("/api/m/ticker/PLTR", headers=h).json()
    assert card["events"] == [] and card["events_error"] == "SEC 请求超时"
    assert card["insider"] is None


def test_default_list_ticker_card_is_unchanged(env):
    """主名单的票原来走 scanner_block，现在和额外的票走同一个函数：两条路给出的三块必须一样。"""
    client, login, sdir = env
    path = sdir / "reports" / "latest-close.json"
    scan = json.loads(path.read_text(encoding="utf-8"))
    scan["results"][0].update({"8k": PLTR_SCAN["8k"], "insider": PLTR_SCAN["insider"]})
    path.write_text(json.dumps(scan), encoding="utf-8")
    card = client.get("/api/m/ticker/AAA", headers=login("alice")).json()
    block = tc.scanner_block("AAA", sdir)
    for key in ("events", "events_error", "insider"):
        assert card[key] == block[key]
    assert card["events"][0]["labels"] == "5.02 高管/董事变动"


def test_card_says_why_filings_are_empty(env, monkeypatch):  # noqa: F811
    """没查、查失败、外国发行人都不能显示成「没有」；ETF 本来就没有，照旧显示没有。"""
    from app.core import symbol_dir
    monkeypatch.setitem(symbol_dir._cache, "map", {"FUND": {"name": "Some ETF", "etf": True}})
    client, login, sdir = env
    h = login("alice")
    _write_scan(sdir, [
        _res("AAA", "UPTREND", 110.0, **{"8k": {"events": [], "foreign": True}}, insider={"error": "SEC 超时"}),
        _res("LATE", "UPTREND", 10.0, extra=True, **{"8k": None}, insider=None),
        _res("FUND", "UPTREND", 10.0, extra=True, **{"8k": {"error": "SEC 代码表里没有这个代码"}},
             insider={"error": "SEC 代码表里没有这个代码"}),
        _res("DOWN", "UPTREND", 10.0, **{"8k": {"error": "取数失败"}}),
        _res("NONE", "UPTREND", 10.0, **{"8k": {"events": []}}, insider={"summary": {"n": 0}})])

    def why(t):
        c = client.get(f"/api/m/ticker/{t}", headers=h).json()
        assert c["events"] == [] and c["insider"] is None
        return c["events_error"], c["insider_error"]

    assert why("AAA") == ("外国发行人，交的是 6-K，这里只看 8-K 和增发", "SEC 超时")
    assert all("没轮到" in x for x in why("LATE"))
    assert why("FUND") == (None, None) and why("NONE") == (None, None)
    assert why("DOWN") == ("取数失败", None)
