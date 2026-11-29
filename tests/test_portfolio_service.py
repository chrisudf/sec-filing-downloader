# -*- coding: utf-8 -*-
"""持仓风险提醒（app/portfolio_service.py）：读面板的结论、比出新出现的、只推新的。

面板常年挂着十几条红线。这个模块存在的理由就是「不把它们每天全推一遍」，所以测试围着一件事转：
什么算新出现的。面板用 httpx.MockTransport 顶替，不联网。
"""
import asyncio
import json

import httpx
import pytest
from fastapi.testclient import TestClient

from app import feed_service as feed
from app import portfolio_service as ps
from app.main import app
from tests.test_feed_service import Phone, add_sub, push_service

URL = "http://app:8000/api/risk/alerts"


def item(key, tone="red", text=None):
    return {"key": key, "tone": tone, "text": text or f"{key} 的说明"}


def acct(acct_id="U111**11", *items, label="", level="red", brief="超线 1 项", kind="margin"):
    return {"id": acct_id, "label": label, "kind": kind, "as_of": "2026-10-30",
            "level": level, "brief": brief, "items": list(items)}


def answer(*accounts, as_of="2026-10-30", notes=()):
    return {"as_of": as_of, "accounts": list(accounts), "notes": list(notes),
            "generated_at": "2026-10-31T00:00:00+00:00"}


@pytest.fixture
def panel(tmp_path, monkeypatch):
    """假的持仓面板：panel["answer"] 是它下一次的回答，可以是 dict、状态码或异常。"""
    monkeypatch.setattr(feed, "FEED_DIR", tmp_path / "jobs" / "feed")
    monkeypatch.setattr(feed, "TOKEN", "")
    monkeypatch.setattr(feed, "_known_ids", None)
    monkeypatch.setenv("PORTFOLIO_ALERTS_URL", URL)
    from app import webpush
    monkeypatch.setenv("PUSH_VAPID_PRIVATE_KEY", webpush.generate_keys()[0])
    monkeypatch.setenv("PUSH_VAPID_SUB", "mailto:me@example.com")
    ps._status.update(error=None, checked_at=None)
    feed._push_log.clear()
    box = {"answer": answer(), "hits": []}

    def handler(request):
        box["hits"].append(str(request.url))
        a = box["answer"]
        if isinstance(a, Exception):
            raise a
        if isinstance(a, int):
            return httpx.Response(a, json={"error": "风险结论计算失败"})
        if isinstance(a, str):
            return httpx.Response(200, text=a)
        return httpx.Response(200, json=a)

    monkeypatch.setattr(
        ps, "_client", lambda: httpx.AsyncClient(transport=httpx.MockTransport(handler)))
    return box


def poll():
    return asyncio.run(ps.poll_once())


STOP = item("put:red:SOXL:18DEC26:80", "red", "SOXL 12/18 80P ×2 平仓价是权利金的 3.2 倍（止损线 3.0 倍）")
WARN = item("put:amber:SOXL:18DEC26:80", "amber", "SOXL 12/18 80P ×2 平仓价是权利金的 2.1 倍（预警线 2.0 倍）")
LINE = item("line:put", "red", "卖 put 名义 1.37x 净值（线 1.00x）")
DROP = item("stock:LITX", "amber", "LITX 正股较成本 -34%")


# ---------------------------------------------------------------- 什么算新出现的

def test_first_read_is_recorded_quietly(panel, monkeypatch):
    """刚接上面板：十几条红线都是老的。全弹出来是噪音，一条都不该推。"""
    phone = Phone()
    add_sub(phone, topics=("risk",))
    calls = push_service(monkeypatch, [phone])
    panel["answer"] = answer(acct("U111**11", LINE, STOP, DROP))
    ev = poll()
    assert ev["quiet"] is True and ev["body"] == "第一次读到 | 延续 红×2 · 黄×1"
    assert ev["title"] == "持仓风险 · 截至 10/30 收盘" and ev["url"] == "/pwa/#portfolio"
    assert calls == [] and panel["hits"] == [URL]
    assert ps.load_state()["new"] == []


def test_unchanged_answer_does_nothing(panel):
    panel["answer"] = answer(acct("U111**11", LINE))
    assert poll() is not None
    assert poll() is None and poll() is None             # 5 分钟一次，同一份报表读几十次
    assert len(feed.load_events()) == 1


def test_new_item_is_pushed_and_named(panel, monkeypatch):
    phone = Phone()
    add_sub(phone, topics=("risk",))
    push_service(monkeypatch, [phone])
    panel["answer"] = answer(acct("U111**11", LINE, DROP))
    poll()
    panel["answer"] = answer(acct("U111**11", LINE, STOP, DROP), as_of="2026-11-02")
    ev = poll()
    assert ev["quiet"] is False
    assert ev["body"] == ("新: SOXL 12/18 80P ×2 平仓价是权利金的 3.2 倍（止损线 3.0 倍）"
                          " | 延续 红×1 · 黄×1")
    assert phone.received == [{"title": "持仓风险 · 截至 11/02 收盘", "body": ev["body"],
                               "url": "/pwa/#portfolio", "tag": "risk"}]
    assert ps.load_state()["new"] == ["U111**11|put:red:SOXL:18DEC26:80"]


def test_same_alarms_on_a_new_statement_day_stay_quiet(panel, monkeypatch):
    """每天换一份报表，数字都在动，但超线的还是那几条：记一条动态，不推。"""
    calls = push_service(monkeypatch, [])
    panel["answer"] = answer(acct("U111**11", LINE, STOP))
    poll()
    moved = item(LINE["key"], "red", "卖 put 名义 1.41x 净值（线 1.00x）")      # 数字变了，key 没变
    panel["answer"] = answer(acct("U111**11", moved, STOP), as_of="2026-11-02")
    ev = poll()
    assert ev["quiet"] is True and ev["body"] == "无新增 | 延续 红×2" and calls == []
    assert ev["title"] == "持仓风险 · 截至 11/02 收盘"


def test_warning_escalating_to_stop_counts_as_new(panel):
    """面板给预警和止损不同的 key：从黄升到红是一件新的事。"""
    panel["answer"] = answer(acct("U111**11", WARN))
    poll()
    panel["answer"] = answer(acct("U111**11", STOP))
    ev = poll()
    assert ev["quiet"] is False and ev["body"].startswith("新: SOXL 12/18 80P ×2 平仓价是权利金的 3.2 倍")
    assert ps.load_state()["gone"] == ["U111**11|put:amber:SOXL:18DEC26:80"]


def test_items_clearing_is_recorded_but_not_pushed(panel, monkeypatch):
    calls = push_service(monkeypatch, [])
    panel["answer"] = answer(acct("U111**11", LINE, STOP, DROP))
    poll()
    panel["answer"] = answer(acct("U111**11", LINE))
    ev = poll()
    assert ev["quiet"] is True and ev["body"] == "无新增，解除 2 条 | 延续 红×1" and calls == []
    panel["answer"] = answer(acct("U111**11", level="ok", brief="线内"))
    assert poll()["body"] == "无新增，解除 1 条"
    panel["answer"] = answer(acct("U111**11", level="ok", brief="线内"), as_of="2026-11-03")
    assert poll()["body"] == "线内"


def test_same_contract_in_two_accounts_are_two_alarms(panel):
    panel["answer"] = answer(acct("U111**11", STOP, label="Cheng"), acct("U222**22", label="主账户"))
    poll()
    panel["answer"] = answer(acct("U111**11", STOP, label="Cheng"),
                             acct("U222**22", STOP, LINE, label="主账户"))
    ev = poll()
    assert ps.load_state()["new"] == ["U222**22|line:put", "U222**22|put:red:SOXL:18DEC26:80"]
    # 多个账户时每条前面标是哪个
    assert ev["body"] == ("新: 主账户：SOXL 12/18 80P ×2 平仓价是权利金的 3.2 倍（止损线 3.0 倍）；"
                          "主账户：卖 put 名义 1.37x 净值（线 1.00x） | 延续 红×1")


def test_long_list_of_new_items_is_capped_in_the_notification(panel):
    panel["answer"] = answer(acct("U111**11"))
    poll()
    panel["answer"] = answer(acct("U111**11", *(item(f"line:single:T{i}", text=f"T{i} 超线")
                                               for i in range(7))))
    assert poll()["body"] == "新: T0 超线；T1 超线；T2 超线 等 7 条"


def test_new_account_appearing_is_new(panel):
    panel["answer"] = answer(acct("U111**11", LINE))
    poll()
    panel["answer"] = answer(acct("U111**11", LINE), acct("U222**22", DROP))
    assert poll()["quiet"] is False


def test_empty_panel_records_state_without_an_event(panel):
    panel["answer"] = {"empty": True, "as_of": "", "accounts": [], "notes": []}
    assert poll() is None and feed.load_events() == []
    assert ps.load_state()["accounts"] == []


# ---------------------------------------------------------------- 读不到的时候

@pytest.mark.parametrize("bad, text", [
    (500, "回了 500"),
    (httpx.ConnectError("refused"), "连不上持仓面板"),
    ("<html>502 Bad Gateway</html>", "不是 JSON"),
    ({"accounts": "nope"}, "不是预期的形状"),
    ({"error": "风险结论计算失败"}, "不是预期的形状"),
    ({"accounts": [{"id": "U1", "items": [{"tone": "red", "text": "没有 key"}]}]}, "没有 key"),
    ({"accounts": [{"label": "没有 id", "items": []}]}, "读不懂"),
])
def test_unreadable_answer_never_reads_as_all_clear(panel, monkeypatch, bad, text):
    """面板坏了的那一天不能变成「解除 N 条」：上一次的答案原样留着，状态里写明读不到。"""
    calls = push_service(monkeypatch, [])
    panel["answer"] = answer(acct("U111**11", LINE, STOP))
    poll()
    before = ps.load_state()
    panel["answer"] = bad
    assert poll() is None
    assert text in ps._status["error"]
    assert ps.load_state() == before and len(feed.load_events()) == 1 and calls == []
    panel["answer"] = answer(acct("U111**11", LINE, STOP))
    assert poll() is None and ps._status["error"] is None            # 恢复了，而且没变：不出动态


def test_payload_is_trimmed_and_normalised():
    raw = {"as_of": "2026-10-30T00:00", "notes": ["n" * 900, 3],
           "accounts": [{"id": "U111**11", "label": "L" * 90, "kind": "weird", "level": "purple",
                         "brief": "b", "nav": 123456, "items": [
                             {"key": "k", "tone": "blue", "text": "t" * 900, "extra": 1}]}]}
    out = ps.clean_payload(raw)
    a = out["accounts"][0]
    assert out["as_of"] == "2026-10-30" and len(out["notes"]) == 1 and len(out["notes"][0]) == 300
    assert a["kind"] is None and a["level"] == "ok" and len(a["label"]) == 40 and "nav" not in a
    assert a["items"] == [{"key": "k", "tone": "amber", "text": "t" * 300}]


# ---------------------------------------------------------------- 开关、接口、后台

def test_off_without_url(panel, monkeypatch):
    monkeypatch.delenv("PORTFOLIO_ALERTS_URL")
    assert poll() is None and panel["hits"] == []

    async def run():
        assert ps.start_watcher() is None
        await ps.stop_watcher(None)
    asyncio.run(run())
    data = TestClient(app).get("/api/feed/portfolio").json()
    assert data == {"configured": False, "error": None, "checked_at": None,
                    "changed_age_seconds": None, "state": None}


def test_endpoint_returns_last_answer_and_what_is_new(panel):
    c = TestClient(app)
    panel["answer"] = answer(acct("U111**11", LINE), notes=["1 个账户未设类型"])
    poll()
    panel["answer"] = answer(acct("U111**11", LINE, STOP))
    poll()
    data = c.get("/api/feed/portfolio").json()
    assert data["configured"] is True and data["error"] is None
    st = data["state"]
    assert st["new"] == ["U111**11|put:red:SOXL:18DEC26:80"] and st["as_of"] == "2026-10-30"
    assert [i["key"] for i in st["accounts"][0]["items"]] == ["line:put", "put:red:SOXL:18DEC26:80"]
    assert "keys" not in st and data["changed_age_seconds"] >= 0
    panel["answer"] = 500
    poll()
    data = c.get("/api/feed/portfolio").json()
    assert "500" in data["error"] and data["state"]["new"] == st["new"]      # 旧答案还在


def test_endpoint_behind_token(panel, monkeypatch):
    monkeypatch.setattr(feed, "TOKEN", "t")
    assert TestClient(app).get("/api/feed/portfolio").status_code == 401


def test_watcher_polls_and_survives_errors(panel, monkeypatch):
    monkeypatch.setattr(ps, "POLL_SECONDS", 0.005)
    rounds = []
    real = ps.poll_once

    async def flaky():
        rounds.append(1)
        if len(rounds) == 1:
            raise RuntimeError("disk full")
        return await real()

    monkeypatch.setattr(ps, "poll_once", flaky)
    panel["answer"] = answer(acct("U111**11", LINE))

    async def run():
        task = ps.start_watcher()
        for _ in range(200):
            if feed.load_events():
                break
            await asyncio.sleep(0.005)
        await ps.stop_watcher(task)

    asyncio.run(run())
    assert len(rounds) >= 2 and len(feed.load_events()) == 1


def test_risk_topic_is_on_by_default(panel):
    topics = {t["id"]: t["default"] for t in TestClient(app).get("/api/push/config").json()["topics"]}
    assert topics["risk"] is True and list(topics) == ["close", "open", "premarket", "earnings", "risk"]
