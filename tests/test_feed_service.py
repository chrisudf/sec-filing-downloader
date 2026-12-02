# -*- coding: utf-8 -*-
"""手机页后端（app/feed_service.py）：读扫描器报告、动态去重落盘、轮询、推送、可选登录。

推送服务用 httpx.MockTransport 顶替，收到的密文用 test_webpush.decrypt 解开核对——
这样「发出去的东西手机能不能解」也在测试里，不只是「POST 了没有」。
"""
import asyncio
import json
import os
import time
from datetime import datetime, timedelta, timezone

import httpx
import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ec
from fastapi.testclient import TestClient

from app import feed_service as fs
from app import webpush
from app.main import app
from tests.test_webpush import decrypt

APPLE = "https://web.push.apple.com/QK7abc"
HDR = {"X-Requested-With": "pwa"}


@pytest.fixture
def feed(tmp_path, monkeypatch):
    reports = tmp_path / "watchlist-scanner" / "reports"
    reports.mkdir(parents=True)
    monkeypatch.setattr(fs, "REPORTS_DIR", reports)
    monkeypatch.setattr(fs, "FEED_DIR", tmp_path / "jobs" / "feed")
    monkeypatch.setattr(fs, "TOKEN", "")
    monkeypatch.setattr(fs, "_known_ids", None)
    fs._seen_mtime.clear()
    fs._login_fails.clear()
    fs._push_log.clear()
    private, _public = webpush.generate_keys()
    monkeypatch.setenv("PUSH_VAPID_PRIVATE_KEY", private)
    monkeypatch.setenv("PUSH_VAPID_SUB", "mailto:me@example.com")
    return reports


def et(hours_ago: float = 0.0) -> str:
    """generated_et 的样子：带美东偏移的 ISO 时间。"""
    tz = timezone(timedelta(hours=-5))
    return (datetime.now(tz) - timedelta(hours=hours_ago)).isoformat()


_tick = [0]


def write_report(reports, mode="close", generated=None, *, summary="新: 破下沿 NVDA | 延续 CSP×3",
                 quiet=False, stage="NORMAL", md="# 报告\n\n## 今日动作\n\n- **NVDA** 破下沿\n",
                 suffix=""):
    generated = generated or et()
    raw = {"mode": mode, "generated_et": generated, "regime": {"stage": stage},
           "results": [{"symbol": "NVDA"}, {"symbol": "QQQ"}]}
    if summary is not None:
        raw.update(subject_summary=summary, quiet=quiet)
    p = reports / f"latest-{mode}{suffix}.json"
    p.write_text(json.dumps(raw, ensure_ascii=False), encoding="utf-8")
    # 同一秒内连写两次，文件系统的 mtime 可能不变；测试里手动拨一下
    _tick[0] += 1
    os.utime(p, ns=(time.time_ns(), time.time_ns() + _tick[0] * 1_000_000))
    if md is not None:
        (reports / f"{generated[:10]}-{mode}{suffix}.md").write_text(md, encoding="utf-8")
    return generated


class Phone:
    """一台假手机：有自己的密钥，能解开推给它的密文。"""

    def __init__(self, endpoint=APPLE):
        self.endpoint = endpoint
        self.key = ec.generate_private_key(ec.SECP256R1())
        self.auth = os.urandom(16)
        self.received: list[dict] = []
        self.requests: list[httpx.Request] = []

    def subscription(self) -> dict:
        pub = self.key.public_key().public_bytes(
            serialization.Encoding.X962, serialization.PublicFormat.UncompressedPoint)
        return {"endpoint": self.endpoint,
                "keys": {"p256dh": webpush.b64u(pub), "auth": webpush.b64u(self.auth)}}

    def deliver(self, request: httpx.Request) -> None:
        self.requests.append(request)
        self.received.append(json.loads(decrypt(request.content, self.key, self.auth)))


def push_service(monkeypatch, phones, status=201):
    """顶替 fs._client：按 endpoint 找到假手机投递；status 可按 endpoint 指定。"""
    by_url = {p.endpoint: p for p in phones}
    calls = []

    def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        calls.append(url)
        code = status.get(url, 201) if isinstance(status, dict) else status
        if code < 300:
            by_url[url].deliver(request)
        return httpx.Response(code, text="" if code < 300 else "gone")

    monkeypatch.setattr(
        fs, "_client", lambda: httpx.AsyncClient(transport=httpx.MockTransport(handler)))
    return calls


def add_sub(phone, topics=("close",)):
    fs.save_subs(fs.load_subs() + [{**phone.subscription(), "topics": list(topics), "label": "t"}])


# ---------------------------------------------------------------- 读报告

def test_report_meta_with_and_without_subject_summary(feed):
    gen = write_report(feed, "close", quiet=True)
    meta = fs.report_meta("close", fs.read_latest("close"))
    assert meta == {"mode": "close", "label": "尾盘", "generated_et": gen, "date": gen[:10],
                    "stage": "NORMAL", "summary": "新: 破下沿 NVDA | 延续 CSP×3", "quiet": True,
                    "tickers": 2}
    # 扫描器还没打「邮件主题摘要」patch：没有这两个键，页面照常、也不当成 quiet
    write_report(feed, "open", summary=None)
    meta = fs.report_meta("open", fs.read_latest("open"))
    assert meta["summary"] is None and meta["quiet"] is False


@pytest.mark.parametrize("text", [
    '{"mode": "close", "generated_et": "2026-11-27T15:45',     # 写到一半
    '[1, 2]',
    '{"generated_et": 20261127}',
    '{"generated_et": "../../etc/passwd"}',
    '{"generated_et": "2026-11-27 not a time"}',
])
def test_read_latest_rejects_bad_files(feed, text):
    (feed / "latest-close.json").write_text(text, encoding="utf-8")
    assert fs.read_latest("close") is None


def test_missing_reports_dir_is_not_an_error(feed, monkeypatch):
    monkeypatch.setattr(fs, "REPORTS_DIR", feed / "nope")
    assert fs.read_latest("close") is None
    assert asyncio.run(fs.scan_once()) == []


# ---------------------------------------------------------------- 轮询 + 动态

def test_new_report_recorded_once_and_pushed(feed, monkeypatch):
    phone = Phone()
    add_sub(phone)
    calls = push_service(monkeypatch, [phone])
    gen = write_report(feed, "close", stage="STAGE2_WINDOW")

    new = asyncio.run(fs.scan_once())
    assert [e["id"] for e in new] == [f"scan:close:{gen}"]
    assert phone.received == [{"title": "尾盘 · STAGE2_WINDOW",
                               "body": "新: 破下沿 NVDA | 延续 CSP×3",
                               "url": "/pwa/#close", "tag": "scan-close"}]
    req = phone.requests[0]
    assert req.headers["content-encoding"] == "aes128gcm"
    assert req.headers["ttl"] == str(fs.PUSH_TTL)
    assert req.headers["authorization"].startswith("vapid t=")

    assert asyncio.run(fs.scan_once()) == []            # 文件没换：什么都不做
    # 扫描器重写了同一份（补发会碰到）：mtime 变了，但 generated_et 相同 → 不重复
    write_report(feed, "close", generated=gen, stage="STAGE2_WINDOW")
    assert asyncio.run(fs.scan_once()) == []
    assert len(calls) == 1 and len(fs.load_events()) == 1


def test_quiet_report_recorded_but_not_pushed(feed, monkeypatch):
    phone = Phone()
    add_sub(phone)
    calls = push_service(monkeypatch, [phone])
    write_report(feed, "close", summary="无新动作 | 延续 CSP×3", quiet=True)
    new = asyncio.run(fs.scan_once())
    assert len(new) == 1 and new[0]["quiet"] is True
    assert calls == []


def test_old_report_seen_late_is_not_pushed(feed, monkeypatch):
    """容器重启、第一次部署：目录里躺着的旧报告只进动态，不能半夜补弹一串通知。"""
    phone = Phone()
    add_sub(phone, topics=("close", "open"))
    calls = push_service(monkeypatch, [phone])
    write_report(feed, "close", generated=et(hours_ago=30))
    write_report(feed, "open", generated=et(hours_ago=1))
    new = asyncio.run(fs.scan_once())
    assert {e["topic"] for e in new} == {"close", "open"}
    assert len(calls) == 1 and phone.received[0]["url"] == "/pwa/#open"


def test_half_written_file_retried_next_round(feed, monkeypatch):
    push_service(monkeypatch, [])
    p = feed / "latest-close.json"
    p.write_text('{"mode": "close", "generated_et": "2026-11', encoding="utf-8")
    assert asyncio.run(fs.scan_once()) == []
    assert "close" not in fs._seen_mtime            # 没记 mtime，下一轮还会再读
    write_report(feed, "close")
    assert len(asyncio.run(fs.scan_once())) == 1


def test_manual_runs_ignored(feed, monkeypatch):
    push_service(monkeypatch, [])
    write_report(feed, "close", suffix="-manual")
    assert asyncio.run(fs.scan_once()) == []
    assert fs.read_latest("close") is None


def test_no_summary_falls_back_to_plain_text(feed, monkeypatch):
    phone = Phone()
    add_sub(phone, topics=("premarket",))
    push_service(monkeypatch, [phone])
    write_report(feed, "premarket", summary=None, stage=None)
    asyncio.run(fs.scan_once())
    assert phone.received == [{"title": "盘前报告", "body": "报告已出",
                               "url": "/pwa/#premarket", "tag": "scan-premarket"}]


def test_events_survive_restart_without_duplicates(feed, monkeypatch):
    push_service(monkeypatch, [])
    write_report(feed, "close")
    asyncio.run(fs.scan_once())
    # 模拟进程重启：内存状态清空，文件还在
    monkeypatch.setattr(fs, "_known_ids", None)
    fs._seen_mtime.clear()
    assert asyncio.run(fs.scan_once()) == []
    assert len(fs.load_events()) == 1


def test_events_file_trimmed_and_tolerates_torn_line(feed, monkeypatch):
    monkeypatch.setattr(fs, "MAX_EVENTS", 5)

    async def many():
        for i in range(12):
            await fs.publish({"id": f"x:{i}", "topic": "none", "title": f"t{i}"}, push=False)
    asyncio.run(many())
    ids = [e["id"] for e in fs.load_events()]
    assert ids[-1] == "x:11" and len(ids) <= 10        # 超过 2×上限时裁回上限
    with fs._events_file().open("a", encoding="utf-8") as fh:
        fh.write('{"id": "torn", "ti')                  # 写一行的中途被杀
    assert [e["id"] for e in fs.load_events()] == ids
    assert asyncio.run(fs.publish({"id": "x:11", "topic": "none", "title": "dup"})) is None


def test_publish_is_the_single_entry_for_other_sources(feed, monkeypatch):
    """财报速报之类的新来源：加一个 topic、调 publish()，订了的设备就能收到。"""
    monkeypatch.setitem(fs.TOPICS, "earnings", "财报速报")
    wants, skips = Phone(APPLE + "1"), Phone(APPLE + "2")
    add_sub(wants, topics=("earnings",))
    add_sub(skips, topics=("close",))
    push_service(monkeypatch, [wants, skips])
    ev = asyncio.run(fs.publish({
        "id": "earnings:NVDA:0001045810-26-000088", "topic": "earnings", "kind": "earnings",
        "title": "NVDA 财报", "body": "营收 +4.1% 超预期", "url": "/pwa/#events"}))
    assert ev["ts"] and ev["quiet"] is False
    assert [m["title"] for m in wants.received] == ["NVDA 财报"] and skips.received == []
    assert wants.received[0]["tag"] == "earnings:NVDA:0001045810-26-000088"


# ---------------------------------------------------------------- 推送失败的几种样子

def test_gone_subscription_removed_others_kept(feed, monkeypatch):
    dead, flaky, ok = Phone(APPLE + "dead"), Phone(APPLE + "flaky"), Phone(APPLE + "ok")
    for p in (dead, flaky, ok):
        add_sub(p)
    push_service(monkeypatch, [dead, flaky, ok],
                 status={dead.endpoint: 410, flaky.endpoint: 500})
    result = asyncio.run(fs.push_event(
        {"id": "e1", "topic": "close", "title": "t", "body": "b"}))
    assert (result["sent"], result["failed"], result["removed"]) == (1, 2, 1)
    subs = {s["endpoint"]: s for s in fs.load_subs()}
    assert set(subs) == {flaky.endpoint, ok.endpoint}
    assert subs[flaky.endpoint]["last_error"].startswith("500")
    assert subs[ok.endpoint]["last_ok"] and subs[ok.endpoint]["last_error"] is None
    assert list(fs._push_log)[-1]["id"] == "e1"


def test_network_error_does_not_stop_other_devices(feed, monkeypatch):
    a, b = Phone(APPLE + "a"), Phone(APPLE + "b")
    add_sub(a)
    add_sub(b)

    def handler(request):
        if str(request.url) == a.endpoint:
            raise httpx.ConnectError("boom")
        b.deliver(request)
        return httpx.Response(201)

    monkeypatch.setattr(
        fs, "_client", lambda: httpx.AsyncClient(transport=httpx.MockTransport(handler)))
    result = asyncio.run(fs.push_event({"id": "e", "topic": "close", "title": "t"}))
    assert (result["sent"], result["failed"]) == (1, 1) and len(b.received) == 1
    assert len(fs.load_subs()) == 2


@pytest.mark.parametrize("env, reason", [
    ({"PUSH_VAPID_PRIVATE_KEY": ""}, "没配"),
    ({"PUSH_VAPID_SUB": ""}, "没配"),
    ({"PUSH_VAPID_SUB": "me@example.com"}, "mailto:"),
    ({"PUSH_VAPID_SUB": "mailto: me@example.com"}, "mailto:"),      # 苹果会回 BadJwtToken
    ({"PUSH_VAPID_PRIVATE_KEY": "not-a-key"}, "读不出来"),
])
def test_vapid_misconfig_reported_not_sent(feed, monkeypatch, env, reason):
    for k, v in env.items():
        monkeypatch.setenv(k, v)
    phone = Phone()
    add_sub(phone)
    calls = push_service(monkeypatch, [phone])
    key, _sub, why = fs.vapid()
    assert key is None and reason in why
    result = asyncio.run(fs.push_event({"id": "e", "topic": "close", "title": "t"}))
    assert calls == [] and result["failed"] == 1 and reason in result["errors"][0]


def test_long_text_trimmed_to_fit_push_limit(feed, monkeypatch):
    phone = Phone()
    add_sub(phone)
    push_service(monkeypatch, [phone])
    asyncio.run(fs.push_event(
        {"id": "e", "topic": "close", "title": "标" * 300, "body": "文" * 5000}))
    got = phone.received[0]
    assert len(got["title"]) == 80 and len(got["body"]) == 600 and got["body"].endswith("…")
    assert len(phone.requests[0].content) <= 4096


# ---------------------------------------------------------------- HTTP 接口

@pytest.fixture
def client(feed):
    return TestClient(app)


def test_reports_and_report_endpoints(feed, client):
    assert client.get("/api/feed/reports").json()["reports"] == []
    old = write_report(feed, "close", generated=et(hours_ago=20))
    new = write_report(feed, "open", generated=et(hours_ago=2), md="## 异动\n\n- gap **NVDA**\n")
    data = client.get("/api/feed/reports").json()
    assert [r["mode"] for r in data["reports"]] == ["open", "close"]       # 新的在前
    assert data["scanner_dir_found"] is True
    r = client.get("/api/feed/report/open").json()
    assert r["generated_et"] == new and r["md"].startswith("## 异动")
    assert client.get("/api/feed/report/close").json()["generated_et"] == old
    assert client.get("/api/feed/report/premarket").status_code == 404
    assert client.get("/api/feed/report/evil").status_code == 404
    # 正文文件被清理掉了：摘要照给，md 为空
    (feed / f"{new[:10]}-open.md").unlink()
    assert client.get("/api/feed/report/open").json()["md"] is None


def test_events_endpoint_newest_first(feed, client):
    async def three():
        for i in range(3):
            await fs.publish({"id": f"e{i}", "topic": "x", "title": f"t{i}"}, push=False)
    asyncio.run(three())
    assert [e["id"] for e in client.get("/api/feed/events").json()["events"]] == ["e2", "e1", "e0"]
    assert len(client.get("/api/feed/events?limit=1").json()["events"]) == 1


def test_subscribe_lifecycle(feed, client):
    phone = Phone()
    body = {"subscription": phone.subscription(), "topics": ["close", "open", "bogus", "close"],
            "label": "iPhone"}
    assert client.post("/api/push/subscribe", json=body).status_code == 400    # 没带自定义头
    r = client.post("/api/push/subscribe", json=body, headers=HDR)
    assert r.json() == {"ok": True, "topics": ["close", "open"]}                # 去重、丢掉不认识的
    assert client.post("/api/push/device", json={"endpoint": APPLE}, headers=HDR).json() == {
        "subscribed": True, "topics": ["close", "open"], "last_ok": None, "last_error": None}
    # 同一台设备改类别：更新，不新增
    body["topics"] = []
    client.post("/api/push/subscribe", json=body, headers=HDR)
    subs = fs.load_subs()
    assert len(subs) == 1 and subs[0]["topics"] == [] and subs[0]["label"] == "iPhone"
    assert client.get("/api/push/config").json()["devices"] == 1
    r = client.post("/api/push/unsubscribe", json={"endpoint": APPLE}, headers=HDR)
    assert r.json() == {"ok": True, "removed": 1} and fs.load_subs() == []
    assert client.post("/api/push/device", json={"endpoint": APPLE}, headers=HDR).json() == {
        "subscribed": False, "topics": []}


@pytest.mark.parametrize("endpoint", [
    "http://web.push.apple.com/x",                    # 不是 https
    "https://evil.example.com/x",
    "https://web.push.apple.com.evil.example/x",      # 后缀骗术
    "https://169.254.169.254/latest/meta-data",       # 内网地址
    "https://localhost:8756/api/download",
])
def test_subscribe_rejects_non_push_hosts(feed, client, endpoint):
    sub = {**Phone().subscription(), "endpoint": endpoint}
    r = client.post("/api/push/subscribe", json={"subscription": sub}, headers=HDR)
    assert r.status_code == 400 and fs.load_subs() == []


@pytest.mark.parametrize("p256dh", [
    webpush.b64u(b"\x04" + b"\x01" * 64),          # 长度对，不在曲线上
    webpush.b64u(b"\x02" + b"\x01" * 64),          # 不是未压缩格式
])
def test_subscribe_rejects_invalid_p256_point(feed, client, p256dh):
    sub = Phone().subscription()
    sub["keys"]["p256dh"] = p256dh
    r = client.post("/api/push/subscribe", json={"subscription": sub}, headers=HDR)
    assert r.status_code == 400 and fs.load_subs() == []


def test_subscribe_accepts_the_real_push_services(feed, client):
    for host in ("web.push.apple.com", "fcm.googleapis.com",
                 "updates.push.services.mozilla.com", "wns2-by3p.notify.windows.com"):
        sub = {**Phone().subscription(), "endpoint": f"https://{host}/abc"}
        r = client.post("/api/push/subscribe", json={"subscription": sub}, headers=HDR)
        assert r.status_code == 200, host
    # 没传 topics = 默认要尾盘扫描、财报速报、持仓风险
    assert [s["topics"] for s in fs.load_subs()] == [["close", "earnings", "risk"]] * 4


def test_subscribe_rejects_bad_keys(feed, client):
    sub = Phone().subscription()
    sub["keys"]["p256dh"] = "AAAA"
    r = client.post("/api/push/subscribe", json={"subscription": sub}, headers=HDR)
    assert r.status_code == 400 and "密钥" in r.json()["detail"]


def test_push_config(feed, client, monkeypatch):
    cfg = client.get("/api/push/config").json()
    key = webpush.load_private_key(os.environ["PUSH_VAPID_PRIVATE_KEY"])
    assert cfg["enabled"] is True and cfg["public_key"] == webpush.public_key_b64(key)
    assert [(t["id"], t["default"]) for t in cfg["topics"]] == [
        ("close", True), ("open", False), ("premarket", False), ("earnings", True),
        ("risk", True)]
    monkeypatch.delenv("PUSH_VAPID_PRIVATE_KEY")
    cfg = client.get("/api/push/config").json()
    assert cfg["enabled"] is False and cfg["public_key"] is None and "没配" in cfg["reason"]


def test_push_test_endpoint(feed, client, monkeypatch):
    phone = Phone()
    push_service(monkeypatch, [phone])
    r = client.post("/api/push/test", json={"endpoint": APPLE}, headers=HDR)
    assert r.status_code == 404
    add_sub(phone, topics=())
    assert client.post("/api/push/test", json={"endpoint": APPLE}, headers=HDR).json()["ok"]
    assert phone.received[0]["title"] == "测试通知"       # 不看订了哪些类别
    push_service(monkeypatch, [phone], status=410)
    r = client.post("/api/push/test", json={"endpoint": APPLE}, headers=HDR)
    assert r.status_code == 410 and fs.load_subs() == []


# ---------------------------------------------------------------- 可选的口令登录

def test_no_token_means_no_app_level_login(feed, client):
    assert client.get("/api/feed/session").json() == {"auth_required": False, "authed": True}
    assert client.get("/api/feed/reports").status_code == 200


def test_token_login_flow(feed, monkeypatch):
    # https：线上的 cookie 带 Secure，走 http 的话浏览器（和 httpx）都不会把它带回来
    client = TestClient(app, base_url="https://sec.example.com")
    monkeypatch.setattr(fs, "TOKEN", "s3cret-口令")
    write_report(feed, "close")
    assert client.get("/api/feed/session").json() == {"auth_required": True, "authed": False}
    for path in ("/api/feed/reports", "/api/feed/report/close", "/api/feed/events",
                 "/api/push/config"):
        assert client.get(path).status_code == 401, path
    for path in ("/api/push/subscribe", "/api/push/unsubscribe", "/api/push/test",
                 "/api/push/device"):
        assert client.post(path, json={"endpoint": APPLE}, headers=HDR).status_code == 401, path

    assert client.post("/api/feed/login", json={"token": "wrong"}, headers=HDR).status_code == 401
    assert client.post("/api/feed/login", json={"token": "s3cret-口令"}).status_code == 400
    r = client.post("/api/feed/login", json={"token": " s3cret-口令 "}, headers=HDR)
    assert r.status_code == 200
    cookie = r.headers["set-cookie"]
    assert "HttpOnly" in cookie and "SameSite=lax" in cookie and "Max-Age=" in cookie
    assert "s3cret" not in cookie                       # cookie 里不放口令本身
    assert client.get("/api/feed/session").json()["authed"] is True
    assert client.get("/api/feed/report/close").status_code == 200
    # 换了口令：旧 cookie 作废
    monkeypatch.setattr(fs, "TOKEN", "new")
    assert client.get("/api/feed/reports").status_code == 401


def test_login_throttled_after_repeated_failures(feed, client, monkeypatch):
    monkeypatch.setattr(fs, "TOKEN", "right")
    for _ in range(fs.LOGIN_MAX_FAILS):
        assert client.post("/api/feed/login", json={"token": "x"}, headers=HDR).status_code == 401
    # 锁住之后连正确的口令也不收：否则锁就挡不住撞库
    assert client.post("/api/feed/login", json={"token": "right"}, headers=HDR).status_code == 429
    fs._login_fails.clear()
    fs._login_fails.extend([time.time() - fs.LOGIN_WINDOW - 1] * fs.LOGIN_MAX_FAILS)
    assert client.post("/api/feed/login", json={"token": "right"}, headers=HDR).status_code == 200


def test_cookie_secure_flag_follows_host(feed, monkeypatch):
    monkeypatch.setattr(fs, "TOKEN", "t")
    prod = TestClient(app, base_url="https://sec.example.com")
    r = prod.post("/api/feed/login", json={"token": "t"}, headers=HDR)
    assert "Secure" in r.headers["set-cookie"]
    local = TestClient(app, base_url="http://localhost:8756")
    r = local.post("/api/feed/login", json={"token": "t"}, headers=HDR)
    assert "Secure" not in r.headers["set-cookie"]


# ---------------------------------------------------------------- 后台任务开关

def test_watcher_start_stop_and_kill_switch(feed, monkeypatch):
    async def run():
        monkeypatch.setenv("FEED_WATCH", "0")
        assert fs.start_watcher() is None
        await fs.stop_watcher(None)
        monkeypatch.delenv("FEED_WATCH")
        monkeypatch.setattr(fs, "POLL_SECONDS", 0.01)
        write_report(feed, "close", quiet=True)
        task = fs.start_watcher()
        for _ in range(200):
            if fs.load_events():
                break
            await asyncio.sleep(0.01)
        await fs.stop_watcher(task)
        return task
    task = asyncio.run(run())
    assert task.cancelled() and len(fs.load_events()) == 1


def test_watcher_survives_a_failing_round(feed, monkeypatch):
    rounds = []

    async def boom():
        rounds.append(1)
        raise RuntimeError("disk full")

    async def run():
        monkeypatch.setattr(fs, "scan_once", boom)
        monkeypatch.setattr(fs, "POLL_SECONDS", 0.005)
        task = fs.start_watcher()
        await asyncio.sleep(0.08)
        await fs.stop_watcher(task)
    asyncio.run(run())
    assert len(rounds) >= 3         # 一轮抛异常，下一轮照跑


def test_lifespan_runs_the_watcher(feed, monkeypatch):
    # lifespan 也会起财报速报的轮询；本机配了 SEC 邮箱的话它会真的去读 EDGAR，这里关掉
    monkeypatch.setenv("FLASH_WATCH", "0")
    monkeypatch.setattr(fs, "POLL_SECONDS", 0.01)
    write_report(feed, "close", quiet=True)
    with TestClient(app) as c:      # with 才会跑 lifespan
        for _ in range(200):
            if c.get("/api/feed/events").json()["events"]:
                break
            time.sleep(0.01)
        assert len(c.get("/api/feed/events").json()["events"]) == 1
