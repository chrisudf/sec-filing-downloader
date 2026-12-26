# -*- coding: utf-8 -*-
"""手机接口：登录、按用户的名单和价值区、状态重贴、白名单、动态。

全部用假文件和临时库 (票名是编的)，不碰真实的 reports / 持仓 / 用户库。
"""
import json

import pytest
from fastapi.testclient import TestClient

from app.core import edgar
from app.mobile import store
from app.mobile import view as mv
from app.services import pe_rank_service
from app.services import ticker_card_service as tc

SECRET = "不该出现在手机接口里"      # 塞进 scanner 结果里不该透出的字段

PE = {"asof": "2026-11-27", "rows": [
    {"ticker": "AAA", "close": 95.0, "px_date": "2026-11-27",
     "gaap": {"pe": 30.0, "r10": 40.0, "r3": 20.0},
     "fwd": {"fy1_pe": 25.0, "fy2_pe": 21.0}},
    {"ticker": "IDX", "kind": "index", "skip": "ETF/指数：SEC 没有 EPS"}]}

TOML = """
[settings]
near_zone_pct = 5.0

[tickers.AAA]
value_zone = [90.0, 100.0]
zone_asof = "2026-10-16"

[tickers.BBB]
value_zone = [40.0, 50.0]

[tickers.IDX]
kind = "index"
"""


def _res(symbol, state, close, prev="UPTREND", **extra):
    r = {"symbol": symbol, "state": state, "prev_state": prev, "state_since": "2026-11-20",
         "tech": {"close": close, "as_of": "2026-11-27", "change_pct": -1.5, "sma20": 99.0,
                  "sma200": 80.0, "vs_sma20_pct": -4.0, "vs_sma200_pct": 18.0,
                  "from_52w_high_pct": -12.0},
         "earnings": "2026-12-02", "exdiv": None, "error": None,
         "notes": [f"CSP 票 {SECRET}"], "csp": {"strike": 90, "why": SECRET},
         "leap": {"note": SECRET}, "spread": None, "ladder": [SECRET], "rr25": {"x": SECRET},
         "optflow": {"x": SECRET}, "optflow_summary": SECRET}
    r.update(extra)
    return r


def _write_scan(tmp, results, mode="close", generated="2026-11-27T16:00:00-05:00"):
    (tmp / "reports").mkdir(exist_ok=True)
    (tmp / "reports" / f"latest-{mode}.json").write_text(json.dumps({
        "mode": mode, "generated_et": generated,
        "regime": {"vix": 21.96, "vix3m": 22.63, "ratio": 0.97, "stage": "STAGE2_WINDOW",
                   "as_of": "2026-11-26", "gate_lines": [SECRET], "halt_csp": False},
        "subject_summary": SECRET, "results": results}), encoding="utf-8")


@pytest.fixture
def env(tmp_path, monkeypatch):
    """假 scanner 目录 + 假 PE 表 + 临时用户库；返回 (client, 发 token 的函数, scanner 目录)。"""
    sdir = tmp_path / "scanner"
    sdir.mkdir()
    (sdir / "watchlist.toml").write_text(TOML, encoding="utf-8")
    _write_scan(sdir, [
        _res("AAA", "LEFT_ZONE", 95.0),                 # 默认区间 90–100 内
        _res("BBB", "UPTREND", 60.0, earnings="2027-02-01"),
        _res("IDX", "PULLBACK", 500.0, earnings=None)])
    pe = tmp_path / "pe"
    pe.mkdir()
    (pe / "pe_rank_2026-11-27.json").write_text(json.dumps(PE), encoding="utf-8")
    monkeypatch.setattr(tc, "SCANNER_DIR", sdir)
    monkeypatch.setattr(pe_rank_service, "OUT_DIR", pe)
    monkeypatch.setenv("MOBILE_DB", str(tmp_path / "m.db"))
    monkeypatch.delenv("MOBILE_PUBLIC_DEFAULT_ZONES", raising=False)
    from app.mobile import limit as mobile_limit
    mobile_limit.limiter.reset()        # 限流计数在进程内存里，别让上一个用例的请求算到这个头上
    monkeypatch.delenv("MOBILE_TRUST_PROXY", raising=False)
    from app.mobile import alerts, push, quotes
    alerts._last.clear()
    push._unsure.clear()
    quotes.reset()
    # 公司名来自 SEC 的代码表：测试里一律不联网，表给一份假的

    async def no_network():
        return None
    from app.mobile.routes import watchlist as mobile_watchlist
    monkeypatch.setattr(mobile_watchlist, "ensure_names", no_network)
    monkeypatch.setitem(edgar._ticker_cache, "map", {
        "AAA": {"cik_str": 1, "ticker": "AAA", "title": "Triple A Corp"},
        "BRK-B": {"cik_str": 2, "ticker": "BRK-B", "title": "BERKSHIRE HATHAWAY INC"}})
    from app.main import app

    def login(name, owner=False):
        return {"Authorization": f"Bearer {store.add_user(name, owner=owner)[1]}"}

    return TestClient(app), login, sdir


def _row(payload, ticker):
    return next(r for r in payload["rows"] if r["ticker"] == ticker)


# --------------------------------------------------------------------------
# mobile_view：纯函数
# --------------------------------------------------------------------------

def test_valid_zone():
    assert mv.valid_zone([90, 100]) == (90.0, 100.0)
    for bad in ([100, 90], [90, 90], [0, 10], [-1, 5], ["a", 1], [1], None,
                [float("nan"), 5], [1, float("inf")]):
        assert mv.valid_zone(bad) is None


def test_effective_zone_order():
    d, u = {"lo": 90, "hi": 100, "asof": "2026-10-16"}, {"lo": 70, "hi": 80, "asof": "2026-12-01"}
    assert mv.effective_zone(d, u)["source"] == "user"
    assert mv.effective_zone(d, None) == {"lo": 90.0, "hi": 100.0, "asof": "2026-10-16",
                                          "source": "default"}
    assert mv.effective_zone(None, None) is None
    assert mv.effective_zone(d, None, allow_default=False) is None
    assert mv.effective_zone(d, u, allow_default=False)["source"] == "user"   # 自己填的不受开关影响
    assert mv.effective_zone(d, {"lo": 80, "hi": 70})["source"] == "default"  # 坏的自填退回默认


def test_user_state_default_zone_keeps_scanner_answer():
    z = {"lo": 90.0, "hi": 100.0, "source": "default"}
    for s in ("LEFT_ZONE", "NEAR_ZONE", "PULLBACK", "UPTREND", "TREND", "CONFIRMED", "NO_DATA"):
        assert mv.user_state(s, "UPTREND", 95.0, z) == s


def test_user_state_relabels_for_own_zone():
    z = {"lo": 70.0, "hi": 80.0, "source": "user"}
    assert mv.user_state("LEFT_ZONE", "UPTREND", 95.0, z) == "PULLBACK"      # 自己的区间在下面
    assert mv.user_state("PULLBACK", "PULLBACK", 80.0, z) == "LEFT_ZONE"     # 贴上沿算区内
    assert mv.user_state("PULLBACK", "PULLBACK", 60.0, z) == "LEFT_ZONE"     # 破下沿仍是区内标签
    assert mv.user_state("PULLBACK", "PULLBACK", 84.0, z) == "NEAR_ZONE"     # 上沿 +5% 内
    assert mv.user_state("PULLBACK", "PULLBACK", 84.01, z) == "PULLBACK"
    assert mv.user_state("NEAR_ZONE", "UPTREND", 84.0, z, near_pct=2.0) == "PULLBACK"
    # 20 日线上方的状态不看价值区
    for s in ("UPTREND", "TREND", "CONFIRMED"):
        assert mv.user_state(s, "UPTREND", 75.0, z) == s
    # 右侧止损当天 scanner 固定 PULLBACK，不重贴
    assert mv.user_state("PULLBACK", "TREND", 75.0, z) == "PULLBACK"
    assert mv.user_state("PULLBACK", "CONFIRMED", 75.0, z) == "PULLBACK"


def test_user_state_without_zone_strips_zone_labels():
    assert mv.user_state("LEFT_ZONE", "UPTREND", 95.0, None) == "PULLBACK"
    assert mv.user_state("NEAR_ZONE", "UPTREND", 95.0, None) == "PULLBACK"
    assert mv.user_state("TREND", "TREND", 95.0, None) == "TREND"
    assert mv.user_state(None, None, None, None) is None


def test_zone_pos_matches_scanner_wording():
    z = {"lo": 90.0, "hi": 100.0}
    assert mv.zone_pos(110.0, z)["label"] == "上方+10%"
    assert mv.zone_pos(100.46, z)["label"] == "上方+0.5%"       # 贴边给一位小数
    assert mv.zone_pos(95.0, z) == {"where": "in", "pct": 0.0, "label": "区内"}
    assert mv.zone_pos(100.0, z)["where"] == "in" and mv.zone_pos(90.0, z)["where"] == "in"
    below = mv.zone_pos(81.0, z)
    assert below["where"] == "below" and below["label"] == "破下沿-10%"
    assert mv.zone_pos(None, z) is None and mv.zone_pos(95.0, None) is None


# --------------------------------------------------------------------------
# mobile_store
# --------------------------------------------------------------------------

def test_store_users_and_tokens(tmp_path):
    db = tmp_path / "s.db"
    uid, token = store.add_user("alice", owner=True, path=db)
    assert store.user_for_token(token, path=db) == {"id": uid, "name": "alice", "is_owner": True}
    assert store.user_for_token("nope", path=db) is None
    assert store.user_for_token("", path=db) is None
    assert token not in db.read_bytes().decode("latin-1")        # 库里只有哈希
    with pytest.raises(ValueError):
        store.add_user("alice", path=db)
    second = store.new_token("alice", path=db)
    assert store.user_for_token(second, path=db)["id"] == uid
    assert store.revoke_tokens("alice", path=db) == 2
    assert store.user_for_token(token, path=db) is None
    with pytest.raises(ValueError):
        store.new_token("nobody", path=db)


def test_store_watchlist_and_zones_are_per_user(tmp_path):
    db = tmp_path / "s.db"
    a, _ = store.add_user("a", path=db)
    b, _ = store.add_user("b", path=db)
    assert store.get_watchlist(a, path=db) is None
    assert store.set_watchlist(a, ["X", "Y", "X"], path=db) == ["X", "Y"]     # 去重保序
    assert store.get_watchlist(a, path=db) == ["X", "Y"]
    assert store.get_watchlist(b, path=db) is None
    store.set_watchlist(a, ["Y"], path=db)
    assert store.get_watchlist(a, path=db) == ["Y"]
    with pytest.raises(ValueError):
        store.set_watchlist(a, [], path=db)
    with pytest.raises(ValueError):
        store.set_watchlist(a, [f"T{i}" for i in range(store.MAX_WATCHLIST + 1)], path=db)
    assert store.get_watchlist(a, path=db) == ["Y"]               # 失败不留半截
    store.clear_watchlist(a, path=db)
    assert store.get_watchlist(a, path=db) is None

    store.set_zone(a, "X", 1.0, 2.0, "2026-12-01", path=db)
    store.set_zone(a, "X", 3.0, 4.0, "2026-12-02", path=db)       # 覆盖
    assert store.get_zones(a, path=db) == {"X": {"lo": 3.0, "hi": 4.0, "asof": "2026-12-02"}}
    assert store.get_zones(b, path=db) == {}
    store.delete_zone(a, "X", path=db)
    assert store.get_zones(a, path=db) == {}


def test_store_cli(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("MOBILE_DB", str(tmp_path / "cli.db"))
    assert store.main(["add-user", "alice", "--owner"]) == 0
    token = capsys.readouterr().out.strip().splitlines()[-1]
    assert store.user_for_token(token)["is_owner"] is True
    assert store.main(["add-user", "alice"]) == 1                   # 重名
    assert store.main(["list-users"]) == 0
    assert "alice" in capsys.readouterr().out
    assert store.main([]) == 2


# --------------------------------------------------------------------------
# 接口：登录
# --------------------------------------------------------------------------

def test_requires_bearer_token(env):
    client, login, _ = env
    for headers in ({}, {"Authorization": "Bearer wrong"}, {"Authorization": "Basic abc"},
                    {"Authorization": "Bearer"}):
        for path in ("/api/m/me", "/api/m/me/watchlist", "/api/m/feed", "/api/m/ticker/AAA"):
            assert client.get(path, headers=headers).status_code == 401
    r = client.get("/api/m/me", headers=login("alice", owner=True))
    assert r.status_code == 200
    assert r.json()["user"] == {"name": "alice", "is_owner": True, "has_password": False,
                                 "email": None, "google": None}
    assert r.json()["scan"]["regime"]["stage_label"] == "倒挂解除窗口"


# --------------------------------------------------------------------------
# 接口：watchlist
# --------------------------------------------------------------------------

def test_default_watchlist_follows_toml_order(env):
    client, login, _ = env
    d = client.get("/api/m/me/watchlist", headers=login("alice")).json()
    assert d["custom"] is False
    assert [r["ticker"] for r in d["rows"]] == ["AAA", "BBB", "IDX"]
    a = _row(d, "AAA")
    assert a["state"] == "LEFT_ZONE" and a["state_label"] == "价值区内(左侧)"
    assert a["state_since"] == "2026-11-20"
    assert a["zone"] == {"lo": 90.0, "hi": 100.0, "asof": "2026-10-16", "source": "default"}
    assert a["zone_pos"]["where"] == "in" and a["below_floor"] is False
    assert a["close"] == 95.0 and a["earnings"] == "2026-12-02"
    assert a["name"] == "Triple A Corp" and _row(d, "IDX")["name"] is None    # ETF 不在 SEC 的表里
    assert a["pe"] == {"ttm_pe": 30.0, "r10": 40.0, "fy2_pe": 21.0, "ntm_pe": None,
                       "fy2_down": False, "asof": "2026-11-27"}
    assert _row(d, "BBB")["pe"] is None                           # 不在 PE 表里
    idx = _row(d, "IDX")
    assert idx["pe"] is None and idx["zone"] is None and idx["zone_pos"] is None



def test_risk_lights_pass_through_whitelisted(env):
    """scanner 的风险灯原样给 app：只留三盏灯，档位按灯重新数；旧扫描没有就是 None。"""
    client, login, sdir = env
    _write_scan(sdir, [
        _res("AAA", "LEFT_ZONE", 95.0, risk={"dd52": True, "below200": None, "market": True,
                                             "count": 2, "level": "reduce", "label": "降敞口",
                                             "secret": SECRET}),
        _res("BBB", "UPTREND", 60.0, risk={"dd52": False, "below200": "yes", "market": False,
                                           "level": "reduce"}),
        _res("IDX", "PULLBACK", 500.0)])
    h = login("alice")
    d = client.get("/api/m/me/watchlist", headers=h).json()
    assert _row(d, "AAA")["risk"] == {"dd52": True, "below200": None, "market": True,
                                      "count": 2, "level": "reduce"}
    # 坏值当"数据不够"，档位按灯数而不是照抄 scanner 的 level
    assert _row(d, "BBB")["risk"] == {"dd52": False, "below200": None, "market": False,
                                      "count": 0, "level": "normal"}
    assert _row(d, "IDX")["risk"] is None
    card = client.get("/api/m/ticker/AAA", headers=h).json()
    assert card["row"]["risk"]["level"] == "reduce"
    assert SECRET not in json.dumps(d) + json.dumps(card)

def test_own_zone_relabels_state(env):
    client, login, _ = env
    h = login("alice")
    r = client.put("/api/m/me/zones/aaa", json={"lo": 70, "hi": 80}, headers=h)
    assert r.status_code == 200 and r.json()["row"]["zone"]["source"] == "user"
    a = _row(client.get("/api/m/me/watchlist", headers=h).json(), "AAA")
    assert a["state"] == "PULLBACK"                               # 95 在自己的 70–80 上方 19%
    assert a["state_since"] is None                               # 重贴的标签不冒用起始日
    assert a["zone_pos"]["where"] == "above"
    # IDX 在 20 日线下、没有默认区间；自己填一个包住现价的就变成区内
    client.put("/api/m/me/zones/IDX", json={"lo": 450, "hi": 520}, headers=h)
    assert _row(client.get("/api/m/me/watchlist", headers=h).json(), "IDX")["state"] == "LEFT_ZONE"
    # 清掉回到默认
    r = client.delete("/api/m/me/zones/AAA", headers=h)
    assert r.json()["row"]["zone"]["source"] == "default"
    assert r.json()["row"]["state"] == "LEFT_ZONE"


def test_zone_validation(env):
    client, login, _ = env
    h = login("alice")
    for body in ({"lo": 80, "hi": 70}, {"lo": 0, "hi": 5}, {"lo": -1, "hi": 5}):
        assert client.put("/api/m/me/zones/AAA", json=body, headers=h).status_code == 400
    assert client.put("/api/m/me/zones/AAA", json={"lo": "x", "hi": 5}, headers=h).status_code == 422
    assert client.put("/api/m/me/zones/bad$$", json={"lo": 1, "hi": 2}, headers=h).status_code == 400


def test_edit_and_reset_watchlist(env):
    client, login, _ = env
    h = login("alice")
    d = client.put("/api/m/me/watchlist", json={"tickers": ["bbb", "NEW", "BBB"]}, headers=h).json()
    assert d["custom"] is True
    assert [r["ticker"] for r in d["rows"]] == ["BBB", "NEW"]
    new = _row(d, "NEW")                                          # 不在扫描名单里的票：空行，不报错
    assert new["in_scan"] is False and new["close"] is None and new["state"] is None
    assert client.put("/api/m/me/watchlist", json={"tickers": []}, headers=h).status_code == 400
    assert client.put("/api/m/me/watchlist", json={"tickers": ["a b"]}, headers=h).status_code == 400
    d = client.delete("/api/m/me/watchlist", headers=h).json()
    assert d["custom"] is False and len(d["rows"]) == 3


def test_users_do_not_see_each_other(env):
    client, login, _ = env
    a, b = login("a"), login("b")
    client.put("/api/m/me/watchlist", json={"tickers": ["BBB"]}, headers=a)
    client.put("/api/m/me/zones/AAA", json={"lo": 1, "hi": 2}, headers=a)
    d = client.get("/api/m/me/watchlist", headers=b).json()
    assert d["custom"] is False and len(d["rows"]) == 3
    assert _row(d, "AAA")["zone"]["source"] == "default"


def test_default_zones_can_be_switched_off_for_non_owners(env, monkeypatch):
    client, login, _ = env
    owner, guest = login("alice", owner=True), login("guest")
    monkeypatch.setenv("MOBILE_PUBLIC_DEFAULT_ZONES", "0")
    g = _row(client.get("/api/m/me/watchlist", headers=guest).json(), "AAA")
    assert g["zone"] is None and g["zone_pos"] is None
    assert g["state"] == "PULLBACK"                               # 没有区间就没有区内标签
    assert client.get("/api/m/ticker/AAA", headers=guest).json()["default_zone"] is None
    assert client.get("/api/m/me", headers=guest).json()["default_zones"] is False
    o = _row(client.get("/api/m/me/watchlist", headers=owner).json(), "AAA")
    assert o["zone"]["source"] == "default" and o["state"] == "LEFT_ZONE"
    # 自己填的照常生效
    client.put("/api/m/me/zones/AAA", json={"lo": 90, "hi": 100}, headers=guest)
    g = _row(client.get("/api/m/me/watchlist", headers=guest).json(), "AAA")
    assert g["zone"]["source"] == "user" and g["state"] == "LEFT_ZONE"


def test_split_invalidated_default_zone_is_not_offered(env):
    client, login, sdir = env
    _write_scan(sdir, [_res("AAA", "PULLBACK", 30.0, zone_invalid="拆股 3:1 @ 2026-11-05")])
    h = login("alice")
    c = client.get("/api/m/ticker/AAA", headers=h).json()
    assert c["default_zone"] is None and c["row"]["zone"] is None
    assert c["zone_invalid"] == "拆股 3:1 @ 2026-11-05"
    client.put("/api/m/me/zones/AAA", json={"lo": 28, "hi": 33}, headers=h)
    assert client.get("/api/m/ticker/AAA", headers=h).json()["row"]["state"] == "LEFT_ZONE"


# --------------------------------------------------------------------------
# 接口：白名单
# --------------------------------------------------------------------------

def test_option_tickets_and_holdings_never_leave(env, tmp_path, monkeypatch):
    client, login, _ = env
    ibkr = tmp_path / "ibkr"
    ibkr.mkdir()
    (ibkr / "U1.json").write_text(json.dumps({
        "stocks": [{"symbol": "AAA", "quantity": 777, "cost_basis": 12345.0}],
        "options": []}), encoding="utf-8")
    monkeypatch.setattr(tc, "IBKR_DIR", str(ibkr))
    h = login("alice", owner=True)
    for path in ("/api/m/me", "/api/m/me/watchlist", "/api/m/feed", "/api/m/ticker/AAA"):
        text = client.get(path, headers=h).text
        assert SECRET not in text, path
        for key in ('"csp"', '"leap"', '"spread"', '"ladder"', '"rr25"', '"optflow"',
                    '"holdings"', '"has_ticket"', '"gate_lines"', '"halt_csp"'):
            assert key not in text, (path, key)
        assert "777" not in text and "12345" not in text, path


# --------------------------------------------------------------------------
# 接口：个股卡片
# --------------------------------------------------------------------------

def test_card(env):
    client, login, sdir = env
    _write_scan(sdir, [_res(
        "AAA", "LEFT_ZONE", 95.0,
        **{"8k": {"events": [{"tier": "important", "form": "8-K", "filed": "2026-11-26",
                              "labels": [["", "高管变动", "important"]],
                              "snippet": "CFO 离任", "url": "https://www.sec.gov/x.htm"}]},
           "insider": {"summary": {"n": 3, "n_buyers": 2, "value": 1.5e6, "avg_price": 95.0,
                                   "cluster": True, "window_days": 180}}})])
    h = login("alice")
    c = client.get("/api/m/ticker/aaa", headers=h).json()
    assert c["ticker"] == "AAA" and c["in_watchlist"] is True
    assert c["row"]["state"] == "LEFT_ZONE"
    assert c["tech"]["vs_sma20_pct"] == -4.0 and c["tech"]["sma200"] == 80.0
    assert c["valuation"]["ttm_pe"] == 30.0 and c["valuation"]["fy2_pe"] == 21.0
    assert c["events"][0]["labels"] == "高管变动" and c["events"][0]["url"].startswith("https://")
    assert c["insider"]["n_buyers"] == 2 and c["insider"]["cluster"] is True
    assert c["default_zone"]["source"] == "default"
    # 不在扫描里的票：能开卡片，各块为空
    z = client.get("/api/m/ticker/ZZZ", headers=h).json()
    assert z["row"]["in_scan"] is False and z["tech"] is None and z["events"] == []
    assert z["valuation"]["missing"] and z["in_watchlist"] is False
    assert client.get("/api/m/ticker/bad$$", headers=h).status_code == 400


# --------------------------------------------------------------------------
# 接口：动态
# --------------------------------------------------------------------------

def _feed(client, h):
    return client.get("/api/m/feed", headers=h).json()["items"]


def test_feed_from_closing_scan(env):
    client, login, sdir = env
    _write_scan(sdir, [
        _res("AAA", "LEFT_ZONE", 85.0, prev="PULLBACK", earnings="2026-12-02",    # 进区 + 破下沿
             **{"8k": {"events": [{"tier": "urgent", "form": "8-K", "filed": "2026-11-27",
                                   "labels": [["", "重述", "urgent"]], "snippet": "s",
                                   "url": "https://www.sec.gov/y.htm"}]},
                "insider": {"summary": {"n": 2, "n_buyers": 2, "value": 2.5e6,
                                        "cluster": True, "window_days": 180}}}),
        _res("BBB", "PULLBACK", 60.0, prev="TREND", earnings="2027-02-01",        # 右侧止损
             exdiv="2026-11-30"),
        _res("IDX", "PULLBACK", 500.0, prev="PULLBACK", earnings=None)])           # 没事
    items = _feed(client, login("alice"))
    by = {(i["kind"], i["ticker"]): i for i in items}
    assert by[("state", "AAA")]["title"] == "回调中(20日线下) → 价值区内(左侧)"
    assert by[("floor", "AAA")]["title"] == "低于价值区下沿 6%"
    assert "默认" in by[("floor", "AAA")]["detail"]
    assert by[("filing", "AAA")]["url"] == "https://www.sec.gov/y.htm"
    assert by[("insider", "AAA")]["title"] == "近 180 天 2 名内部人买入，合计 $2.5M"
    assert by[("earnings", "AAA")]["date"] == "2026-12-02"
    assert by[("stop", "BBB")]["tier"] == "urgent"
    assert ("state", "BBB") not in by                             # 止损日只报止损，不再报一次状态变化
    assert ("earnings", "BBB") not in by                          # 7 天以外
    assert by[("exdiv", "BBB")]["date"] == "2026-11-30"
    assert not [i for i in items if i["ticker"] == "IDX"]
    assert len({i["id"] for i in items}) == len(items)
    dates = [i["date"] for i in items]
    assert dates == sorted(dates, reverse=True)
    same_day = [i["tier"] for i in items if i["date"] == "2026-11-27"]
    assert same_day[0] == "urgent"                                # 同一天里要紧的在前


def test_feed_with_own_zone_only_reports_zone_free_changes(env):
    client, login, sdir = env
    _write_scan(sdir, [
        _res("AAA", "LEFT_ZONE", 95.0, prev="PULLBACK", earnings=None),    # 只是默认区间下的进区
        _res("BBB", "PULLBACK", 60.0, prev="UPTREND", earnings=None)])     # 真的跌破 20 日线
    h = login("alice")
    client.put("/api/m/me/zones/AAA", json={"lo": 94, "hi": 96}, headers=h)
    client.put("/api/m/me/zones/BBB", json={"lo": 55, "hi": 65}, headers=h)
    by = {(i["kind"], i["ticker"]): i for i in _feed(client, h)}
    assert ("state", "AAA") not in by             # 没有上一次的位置可比，不编一个「进入价值区」
    assert by[("state", "BBB")]["title"] == "趋势上方 → 价值区内(左侧)"


def test_feed_follows_own_watchlist_and_ignores_open_scan_states(env):
    client, login, sdir = env
    h = login("alice")
    client.put("/api/m/me/watchlist", json={"tickers": ["IDX"]}, headers=h)
    assert {i["ticker"] for i in _feed(client, h)} == {"IDX"}     # AAA 的财报不在我的名单里
    client.delete("/api/m/me/watchlist", headers=h)
    _write_scan(sdir, [_res("BBB", "PULLBACK", 60.0, prev="TREND", earnings=None)],
                mode="open", generated="2026-11-30T09:45:00-05:00")
    assert not [i for i in _feed(client, h) if i["kind"] in ("stop", "state")]


def test_no_scan_yet(env):
    client, login, sdir = env
    for f in (sdir / "reports").glob("*.json"):
        f.unlink()
    h = login("alice")
    d = client.get("/api/m/me/watchlist", headers=h).json()
    assert d["scan"] is None and [r["ticker"] for r in d["rows"]] == ["AAA", "BBB", "IDX"]
    assert all(r["in_scan"] is False for r in d["rows"])
    assert _row(d, "AAA")["zone"]["source"] == "default"          # 区间来自 toml，不依赖扫描
    assert client.get("/api/m/feed", headers=h).json() == {"scan": None, "items": []}


def test_company_lookup(env, monkeypatch):
    client, login, _ = env
    assert client.get("/api/m/company/AAA").status_code == 401
    h = login("alice")
    assert client.get("/api/m/company/aaa", headers=h).json() == {
        "ticker": "AAA", "name": "Triple A Corp", "found": True, "in_scan": True,
        "table_loaded": True}
    # 写成 BRK.B 也认；不在扫描名单里
    d = client.get("/api/m/company/BRK.B", headers=h).json()
    assert d["name"] == "BERKSHIRE HATHAWAY INC" and d["in_scan"] is False
    # 表里没有（ETF 或写错）：不报错，只说没查到
    d = client.get("/api/m/company/IDX", headers=h).json()
    assert d["found"] is False and d["name"] is None and d["in_scan"] is True
    assert client.get("/api/m/company/bad$$", headers=h).status_code == 400
    # 代码表没取到（SEC 不通、没配邮箱）：接口照常回，名字为空，并告诉 app 是表没取到
    monkeypatch.setitem(edgar._ticker_cache, "map", None)
    d = client.get("/api/m/company/AAA", headers=h).json()
    assert d == {"ticker": "AAA", "name": None, "found": False, "in_scan": True,
                 "table_loaded": False}
    assert client.get("/api/m/me/watchlist", headers=h).status_code == 200


# --------------------------------------------------------------------------
# 别的用户加的票：给 scanner 的名单，和 scanner 算回来的结果
# --------------------------------------------------------------------------

def test_scan_tickers_needs_its_own_key(env, monkeypatch):
    client, login, _ = env
    a, b = login("a"), login("b")
    client.put("/api/m/me/watchlist", json={"tickers": ["AAA", "PLTR", "SHOP"]}, headers=a)
    client.put("/api/m/me/watchlist", json={"tickers": ["SHOP", "BBB", "NET"]}, headers=b)
    assert client.get("/api/m/scan-tickers").status_code == 404           # 没配密钥 = 没有这个接口
    monkeypatch.setenv("MOBILE_SCANNER_KEY", "scanner-secret")
    assert client.get("/api/m/scan-tickers").status_code == 401
    assert client.get("/api/m/scan-tickers", headers=a).status_code == 401   # 用户 token 不行
    r = client.get("/api/m/scan-tickers", headers={"Authorization": "Bearer scanner-secret"})
    # 默认名单里已有的（AAA、BBB）不要；两个人都看的排前面；只有代码，没有是谁加的
    assert r.json() == {"tickers": ["SHOP", "NET", "PLTR"]}
    assert "a" not in r.json() and len(r.json()) == 1


def test_mobile_default_list_replaces_toml_for_default_followers(env, monkeypatch):
    client, login, _ = env
    a, b = login("a"), login("b")
    client.put("/api/m/me/watchlist", json={"tickers": ["AAA", "PLTR"]}, headers=a)
    monkeypatch.setenv("MOBILE_DEFAULT_TICKERS", " bbb, NET ,bad ticker!,BBB,,idx ")
    d = client.get("/api/m/me/watchlist", headers=b).json()
    # 按设的顺序、去重、跳过格式不对的；默认价值区照旧按 watchlist.toml 给
    assert d["custom"] is False and [r["ticker"] for r in d["rows"]] == ["BBB", "NET", "IDX"]
    assert _row(d, "NET")["zone"] is None
    # 改过名单的人不受影响
    assert [r["ticker"] for r in client.get("/api/m/me/watchlist", headers=a).json()["rows"]] ==         ["AAA", "PLTR"]
    # 清掉自己的名单 = 回到（手机的）默认
    client.delete("/api/m/me/watchlist", headers=a)
    assert [r["ticker"] for r in client.get("/api/m/me/watchlist", headers=a).json()["rows"]] ==         ["BBB", "NET", "IDX"]
    monkeypatch.setenv("MOBILE_DEFAULT_TICKERS", "bad ticker!")      # 全是坏的 = 当没设
    assert [r["ticker"] for r in client.get("/api/m/me/watchlist", headers=b).json()["rows"]] ==         ["AAA", "BBB", "IDX"]


def test_mobile_default_list_is_capped(env, monkeypatch, caplog):
    from app.mobile.routes import data as ms
    from app.mobile import context as ctx
    monkeypatch.setenv("MOBILE_DEFAULT_TICKERS", ",".join(f"Q{chr(65 + i // 26)}{chr(65 + i % 26)}"
                                                   for i in range(ctx.MOBILE_DEFAULT_MAX + 5)))
    out = ctx.mobile_default_tickers()
    assert len(out) == ctx.MOBILE_DEFAULT_MAX and out[0] == "QAA"
    assert "只用前" in caplog.text
    assert ctx.MOBILE_DEFAULT_MAX <= ms.SCAN_TICKERS_MAX - 100      # 给个人自选留够名额


def test_scan_tickers_include_mobile_defaults_scanner_lacks(env, monkeypatch):
    client, login, _ = env
    a = login("a")
    client.put("/api/m/me/watchlist", json={"tickers": ["SHOP", "NET"]}, headers=a)
    monkeypatch.setenv("MOBILE_SCANNER_KEY", "scanner-secret")
    monkeypatch.setenv("MOBILE_DEFAULT_TICKERS", "AAA,NET,PLTR")
    r = client.get("/api/m/scan-tickers", headers={"Authorization": "Bearer scanner-secret"})
    # 跟随默认的人库里没名单行：默认里 scanner 没有的（NET、PLTR）排前面，AAA 已在 toml 里不重复
    assert r.json() == {"tickers": ["NET", "PLTR", "SHOP"]}


def test_extra_results_show_up_for_users_who_added_them(env):
    client, login, sdir = env
    scan = json.loads((sdir / "reports" / "latest-close.json").read_text(encoding="utf-8"))
    scan["extra_results"] = [
        {"symbol": "PLTR", "state": "PULLBACK", "prev_state": "UPTREND", "extra": True,
         "error": None, "earnings": "2027-02-03", "notes": [],
         "tech": {"close": 150.0, "as_of": "2026-11-27", "change_pct": -2.0, "sma20": 160.0,
                  "sma200": 120.0, "vs_sma20_pct": -6.2, "vs_sma200_pct": 25.0,
                  "from_52w_high_pct": -20.0,
                  "vp": {"3M": {"bars": 63, "partial": False, "start": "2026-08-27",
                                "end": "2026-11-27", "low": 140.0, "high": 190.0, "poc": 165.0,
                                "val": 155.0, "vah": 175.0, "position": "below", "close": 150.0,
                                "dense_below": None, "dense_above": 165.0, "shares": [1, 2, 3]}}}},
        # 同一个代码主名单里也有：以主名单的为准
        {"symbol": "AAA", "state": "NO_DATA", "extra": True, "error": "x", "tech": None}]
    (sdir / "reports" / "latest-close.json").write_text(json.dumps(scan), encoding="utf-8")
    h = login("alice")
    client.put("/api/m/me/watchlist", json={"tickers": ["AAA", "PLTR"]}, headers=h)
    d = client.get("/api/m/me/watchlist", headers=h).json()
    p = _row(d, "PLTR")
    assert p["in_scan"] is True and p["close"] == 150.0 and p["state"] == "PULLBACK"
    assert p["zone"] is None and p["earnings"] == "2027-02-03"
    assert _row(d, "AAA")["state"] == "LEFT_ZONE"                         # 主名单的结果没被盖掉

    # 自己填价值区，状态跟着重贴（150 在 140–155 里、又在 20 日线下）
    c = client.put("/api/m/me/zones/PLTR", json={"lo": 140, "hi": 155}, headers=h).json()
    assert c["row"]["state"] == "LEFT_ZONE" and c["row"]["zone"]["source"] == "user"
    assert c["tech"]["vs_sma20_pct"] == -6.2
    assert c["vp"]["3M"]["poc"] == 165.0 and c["events"] == [] and c["insider"] is None

    # 动态里也有它（状态变了）；没加它的人看不到
    kinds = {(i["kind"], i["ticker"]) for i in client.get("/api/m/feed", headers=h).json()["items"]}
    assert ("state", "PLTR") in kinds
    other = login("other")
    assert "PLTR" not in client.get("/api/m/me/watchlist", headers=other).text
    assert client.get("/api/m/company/PLTR", headers=other).json()["in_scan"] is True
