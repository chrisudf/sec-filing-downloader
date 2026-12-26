# -*- coding: utf-8 -*-
"""线上跑估值：只走 API、每天限次数、网页上改不了 key、不和 PE 整表同时跑；本机行为不变。"""
import asyncio
import json
import os
import threading
import time
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app.core.edgar import EdgarError
from app.main import app as real_app
from app.services import judge_settings as js
from app.services import pe_ondemand as po
from app.services import valuation_online as vo
from app.services import valuation_service as vs
from valuation import pe_rank

KEY = "sk-test-" + "a1B2" * 8
URL = "/api/valuation/settings"
SITE = "https://sec.example.com"


@pytest.fixture(autouse=True)
def _online(monkeypatch, tmp_path):
    for k in list(os.environ):
        if k.startswith(("JUDGE_", "VALUATION_")) or k in js.KEY_ENV.values():
            monkeypatch.delenv(k)
    monkeypatch.setenv("SEC_VALUATION_ONLINE", "1")
    monkeypatch.setenv("SEC_EMAIL", "a@b.c")
    monkeypatch.setenv("ANTHROPIC_API_KEY", KEY)
    monkeypatch.setattr(js, "ENV_FILE", tmp_path / ".env")
    monkeypatch.setattr(js, "SETTINGS_FILE", tmp_path / ".judge_settings.json")
    monkeypatch.setattr(vo, "JOBS", tmp_path / "jobs")
    monkeypatch.setattr(vs, "JOBS", tmp_path / "jobs")
    monkeypatch.setattr(vo, "PE_RANK_DIR", tmp_path / "pe_rank")
    monkeypatch.setattr(vs, "_running", False)
    monkeypatch.setattr(vs, "_jobs", {})


@pytest.fixture
def web():
    """经 Caddy 进来的样子：来源地址不是本机，Host 是站点域名。"""
    with TestClient(real_app, base_url=SITE, client=("172.18.0.2", 5)) as c:
        yield c


@pytest.fixture
def ran(monkeypatch):
    """估值管道换成假的，记下跑了哪些票。"""
    seen = []

    async def fake(job, ticker, email):
        seen.append(ticker)
        vo.charge()
        job.update(status="done", step="done", result=job["dir"])
    monkeypatch.setattr(vs, "_pipeline", fake)
    return seen


def _start(web, ticker="MSFT", again=False, **kw):
    """提交，成功的话等它跑完（任务在后台，响应先回来）。"""
    r = web.post("/api/valuation", json={"ticker": ticker, "again": again}, **kw)
    if r.status_code == 200:
        for _ in range(500):
            if not vs._running:
                break
            time.sleep(0.01)
        assert not vs._running
    return r


def test_runs_from_the_site_and_counts_down(web, ran):
    assert web.get(URL).json()["online"] == {"limit": 5, "left": 5}
    assert _start(web, headers={"Origin": SITE}).status_code == 200
    d = web.get(URL).json()
    assert ran == ["MSFT"] and d["online"]["left"] == 4
    assert (d["provider"], d["model"], d["problem"]) == ("anthropic", "claude-opus-5-6", None)
    assert KEY not in json.dumps(d) and "has_key" not in d


def test_daily_limit(web, ran, monkeypatch):
    monkeypatch.setenv("VALUATION_DAILY_LIMIT", "1")
    assert _start(web).status_code == 200
    r = _start(web, "NVDA")
    assert r.status_code == 429 and "每天 1 次" in r.json()["detail"] and ran == ["MSFT"]
    f = vo.JOBS / "valuation_quota.json"
    f.write_text(json.dumps({"date": "2020-01-01", "used": 99}), encoding="utf-8")     # 第二天从头数
    assert _start(web, "NVDA").status_code == 200
    f.write_text("{", encoding="utf-8")                 # 读不出来不能当成没用过
    assert _start(web, "AMD").status_code == 500 and ran == ["MSFT", "NVDA"]


@pytest.mark.parametrize("raw, want", [("", 5), ("0", 0), ("12", 12), ("-1", 5), ("abc", 5), ("²", 5)])
def test_a_bad_limit_never_means_unlimited(monkeypatch, raw, want):
    monkeypatch.setenv("VALUATION_DAILY_LIMIT", raw)
    assert vo.daily_limit() == want


def test_failing_before_the_model_is_free(web, monkeypatch):
    async def boom(*a, **k):
        raise RuntimeError("取数失败")
    monkeypatch.setattr(vs, "_run", boom)
    jid = _start(web).json()["job_id"]
    assert web.get(f"/api/valuation/{jid}").json()["status"] == "failed"
    assert vo.quota()["left"] == 5


def test_nothing_can_be_changed_from_the_page(web, monkeypatch):
    monkeypatch.setattr(vs, "_login_argv", lambda: pytest.fail("不该走到这里"))
    body = {"provider": "openai", "model": "m", "api_key": KEY}
    here = TestClient(real_app, base_url="http://127.0.0.1:8756", client=("127.0.0.1", 5))
    for c in (web, here):
        assert [c.put(URL, json=body).status_code, c.post(URL + "/test").status_code,
                c.post("/api/valuation/login").status_code] == [403] * 3
    assert not js.ENV_FILE.exists() and not js.SETTINGS_FILE.exists()


def test_other_websites_cannot_start_a_job(web, ran):
    for origin in ("https://evil.example", "null"):
        assert _start(web, headers={"Origin": origin}).status_code == 403
        assert web.get(URL, headers={"Origin": origin}).status_code == 403
    assert not ran


def test_never_falls_back_to_the_claude_cli(web, ran, monkeypatch):
    js.SETTINGS_FILE.write_text(json.dumps({"provider": "cli", "model": "opus"}), encoding="utf-8")
    assert not vs._uses_cli()
    monkeypatch.delenv("ANTHROPIC_API_KEY")
    r = _start(web)
    assert r.status_code == 503 and "ANTHROPIC_API_KEY" in r.json()["detail"]
    monkeypatch.setenv("VALUATION_PROVIDER", "cli")
    assert _start(web).status_code == 503 and web.get(URL).status_code == 200 and not ran


def test_provider_and_model_come_from_the_server(monkeypatch):
    monkeypatch.setenv("VALUATION_PROVIDER", "OpenAI")
    monkeypatch.setenv("OPENAI_API_KEY", KEY + "o")
    assert js.label() == "openai:gpt-6.2-sol" and js.problem() is None
    monkeypatch.setenv("VALUATION_API_MODEL", "gpt-6-luna")
    env = js.api_command()[1]
    assert env["JUDGE_MODEL"] == "gpt-6-luna" and env["OPENAI_API_KEY"] == KEY + "o"
    assert "ANTHROPIC_API_KEY" not in env and env["JUDGE_USAGE_LOG"] == str(vo.JOBS / "judge_usage.jsonl")
    monkeypatch.setenv("VALUATION_API_MODEL", "a b")
    assert "VALUATION_API_MODEL" in js.problem()


def test_not_while_the_pe_table_runs(web, ran):
    with pe_rank.one_at_a_time(vo.PE_RANK_DIR, 0):
        r = _start(web)
        assert r.status_code == 409 and "PE 分位表" in r.json()["detail"]
        assert not ran and not vs._running and not vs._jobs and not list(vo.JOBS.glob("*"))
    assert _start(web).status_code == 200


def test_the_pe_table_waits_for_a_running_valuation(monkeypatch):
    seen = []

    async def pipeline(job, ticker, email):
        with pytest.raises(SystemExit, match="估值报告"):
            with pe_rank.one_at_a_time(vo.PE_RANK_DIR, 0):
                pass
        seen.append(ticker)
        raise RuntimeError("失败了也要放开")
    monkeypatch.setattr(vs, "_pipeline", pipeline)
    vs._jobs["j"] = {}
    vo.hold()
    asyncio.run(vs._run_job("j", "MSFT", "a@b.c"))
    assert seen == ["MSFT"] and vs._jobs["j"]["status"] == "failed"
    with pe_rank.one_at_a_time(vo.PE_RANK_DIR, 0):
        pass


def test_local_mode_has_no_limit_and_no_lock(monkeypatch, ran):
    monkeypatch.delenv("SEC_VALUATION_ONLINE")
    monkeypatch.setenv("VALUATION_DAILY_LIMIT", "0")
    monkeypatch.setattr(vo, "hold", lambda: pytest.fail("本机不占锁"))
    with TestClient(real_app, base_url="http://127.0.0.1:8756", client=("127.0.0.1", 5)) as here:
        assert _start(here).status_code == 200
        assert "online" not in here.get(URL).json()


def test_charge_happens_right_before_the_model():
    """扣次数在取数之后、第一次问模型之前：放早了取数失败也算一次，放晚了花了钱没记上。"""
    src = Path(vs.__file__).read_text(encoding="utf-8")
    assert (src.index('job["step"] = "sections"') < src.index("valuation_online.charge()")
            < src.index("await _claude(", src.index("async def _pipeline")))


def test_unwritable_counter_stops_the_job(monkeypatch):
    vo.JOBS.mkdir()
    (vo.JOBS / "valuation_quota.json").mkdir()
    with pytest.raises(EdgarError):
        vo.charge()


def test_compose_is_off_by_default_and_keeps_the_history():
    text = (Path(vs.ROOT) / "deploy" / "docker-compose.yml").read_text(encoding="utf-8")
    assert "SEC_DISABLE_VALUATION: ${SEC_DISABLE_VALUATION:-1}" in text and 'SEC_VALUATION_ONLINE: "1"' in text
    for line in ("- jobs:/app/jobs", "- prev_configs:/app/prev_configs", "- vintages:/app/vintages"):
        assert line in text


def test_todays_report_is_handed_out_again(web, ran, monkeypatch):
    """关了页面回来再点：给今天那一份，次数用完了也给；要新的得明说；隔天的不算。"""
    monkeypatch.setenv("VALUATION_DAILY_LIMIT", "2")
    first = _start(web).json()["job_id"]
    d = _start(web).json()
    assert d["job_id"] == first and d["earlier"] and ran == ["MSFT"]
    assert _start(web, again=True).json()["job_id"] != first and ran == ["MSFT"] * 2
    assert _start(web).status_code == 200 and _start(web, again=True).status_code == 429
    for j in vs._jobs.values():
        j["created"] -= 86400
    assert _start(web).status_code == 429


def test_phone_pe_and_valuation_take_turns(web, ran, monkeypatch):
    monkeypatch.setenv("MOBILE_PE_ONDEMAND", "1")
    order, go = [], threading.Event()

    def runner(batch):
        order.append(vo._held is None)
        go.wait(5)
        return True
    monkeypatch.setattr(po, "runner", runner)
    po.reset()
    vo.hold()
    po.request(["AMD"])
    time.sleep(0.2)
    assert not order                        # 估值在跑：现算等着
    vo.release()
    for _ in range(300):
        if order:
            break
        time.sleep(0.01)
    assert order == [True]
    r = _start(web)
    assert r.status_code == 409 and "手机" in r.json()["detail"] and not ran
    go.set()
    assert po.wait_idle() and _start(web).status_code == 200


def test_the_cron_outwaits_the_slowest_valuation():
    assert pe_rank.LOCK_WAIT >= 3 * vs.CLAUDE_TIMEOUT + 20 * 60
