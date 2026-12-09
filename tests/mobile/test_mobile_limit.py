# -*- coding: utf-8 -*-
"""手机接口限流：三档各数各的，超了回 429，过了时间窗恢复。"""
import pytest

from app.mobile import limit as ml
from app.mobile import store
from app.services import financials_service
from tests.mobile.test_mobile_financials import WEB
from tests.mobile.test_mobile_service import env  # noqa: F401 —— fixture


class Clock:
    def __init__(self):
        self.t = 1000.0

    def __call__(self):
        return self.t


def test_sliding_window():
    clock = Clock()
    lim = ml.Limiter(clock)
    bucket = ("x", 3, 10.0)
    assert [lim.allow(bucket, "a") for _ in range(3)] == [0.0, 0.0, 0.0]
    assert lim.allow(bucket, "a") == pytest.approx(10.0)          # 第 4 次：要等到第 1 次过期
    assert lim.allow(bucket, "b") == 0.0                          # 各人各的
    assert lim.allow(("y", 3, 10.0), "a") == 0.0                  # 各档各的
    clock.t += 4
    assert lim.allow(bucket, "a") == pytest.approx(6.0)
    clock.t += 6                                                  # 前 3 次都满 10 秒了
    assert [lim.allow(bucket, "a") for _ in range(3)] == [0.0, 0.0, 0.0]   # 被拒的那两次没占位置
    assert lim.allow(bucket, "a") > 0
    lim.reset()
    assert lim.allow(bucket, "a") == 0.0


def test_prune_drops_idle_keys():
    clock = Clock()
    lim = ml.Limiter(clock)
    for i in range(50):
        lim.allow(ml.AUTH, f"ip{i}")
    clock.t += 61
    lim.allow(ml.AUTH, "fresh")
    lim._prune(clock.t)
    assert list(lim._hits) == [("auth", "fresh")]


def test_client_ip_only_trusts_forwarded_header_when_told(monkeypatch):
    class Req:
        headers = {"x-forwarded-for": "203.0.113.9, 10.0.0.1"}

        class client:
            host = "172.18.0.5"
    monkeypatch.delenv("MOBILE_TRUST_PROXY", raising=False)
    assert ml.client_ip(Req) == "172.18.0.5"                     # 默认不信：这个头谁都能写
    monkeypatch.setenv("MOBILE_TRUST_PROXY", "1")
    assert ml.client_ip(Req) == "203.0.113.9"
    Req.headers = {}
    assert ml.client_ip(Req) == "172.18.0.5"


def test_login_attempts_are_limited_per_ip(env):  # noqa: F811
    client, _, _ = env
    n = ml.AUTH[1]
    for i in range(n):
        r = client.post("/api/m/auth/login", json={"username": f"user{i}", "password": "x" * 8})
        assert r.status_code == 400                               # 每次换一个用户名：绕不过按 IP 的这道
    r = client.post("/api/m/auth/login", json={"username": "another", "password": "x" * 8})
    assert r.status_code == 429 and "太频繁" in r.json()["detail"]
    r = client.post("/api/m/auth/register", json={"invite": "x", "username": "abc", "password": "x" * 8})
    assert r.status_code == 429                                   # 注册和登录共用这一档


def test_sec_backed_endpoints_have_their_own_tighter_budget(env, monkeypatch):  # noqa: F811
    client, login, _ = env

    async def facts(ticker, email):
        return {"ticker": ticker}, {"name": "ABC"}
    monkeypatch.setattr(financials_service, "_facts_and_info", facts)
    monkeypatch.setattr(financials_service, "_reshape", lambda f, i, freq, years: WEB)
    monkeypatch.setenv("SEC_EMAIL", "test@example.com")
    a, b = login("a"), login("b")
    for _ in range(ml.SEC[1]):
        assert client.get("/api/m/financials/ABC", headers=a).status_code == 200
    assert client.get("/api/m/financials/ABC", headers=a).status_code == 429
    assert client.get("/api/m/insider/ABC", headers=a).status_code == 429          # 同一档
    assert client.get("/api/m/me/watchlist", headers=a).status_code == 200         # 不去 SEC 的不受影响
    assert client.get("/api/m/financials/ABC", headers=b).status_code == 200       # 别人不受影响


def test_general_budget_per_user(env, monkeypatch):  # noqa: F811
    client, login, _ = env
    monkeypatch.setattr(ml, "USER", ("user", 5, 60.0))
    a, b = login("a"), login("b")
    for _ in range(5):
        assert client.get("/api/m/me", headers=a).status_code == 200
    r = client.get("/api/m/me", headers=a)
    assert r.status_code == 429 and "秒后再试" in r.json()["detail"]
    assert client.get("/api/m/me", headers=b).status_code == 200
    # 没登录的请求不占任何人的额度，直接 401
    assert client.get("/api/m/me").status_code == 401
    assert store.user_for_token(a["Authorization"].split()[1]) is not None


def test_prune_keeps_mail_counts_for_the_whole_hour():
    """邮件档的窗口是一小时：key 多了清理时不能提前清掉，否则每小时 5 封的额度会提前重置。"""
    clock = Clock()
    lim = ml.Limiter(clock)
    for _ in range(ml.MAIL[1]):
        lim.allow(ml.MAIL, "u1")
    clock.t += 30 * 60                   # 比别的档的窗口都长，但还在一小时内
    lim._prune(clock.t)
    assert lim.allow(ml.MAIL, "u1") > 0
