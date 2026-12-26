# -*- coding: utf-8 -*-
"""线上跑估值：使用者自带 key（不落盘、不外泄、不拿服务器的顶上）、不和 PE 计算同时跑；本机行为不变。"""
import asyncio
import json
import os
import threading
import time
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app.main import app as real_app
from app.services import judge_settings as js
from app.services import pe_ondemand as po
from app.services import valuation_online as vo
from app.services import valuation_service as vs
from valuation import pe_rank

KEY = "sk-visitor-" + "a1B2" * 8
SERVER_KEY = "sk-server-" + "z9Y8" * 8
URL = "/api/valuation/settings"
SITE = "https://sec.example.com"
MINE = {"provider": "anthropic", "model": "claude-opus-5-6", "api_key": KEY}


@pytest.fixture(autouse=True)
def _online(monkeypatch, tmp_path):
    for k in list(os.environ):
        if k.startswith(("JUDGE_", "VALUATION_")) or k in js.KEY_ENV.values():
            monkeypatch.delenv(k)
    monkeypatch.setenv("SEC_VALUATION_ONLINE", "1")
    monkeypatch.setenv("SEC_EMAIL", "a@b.c")
    monkeypatch.setenv("ANTHROPIC_API_KEY", SERVER_KEY)         # 财报速看用的那把，估值不许碰
    monkeypatch.setattr(js, "ENV_FILE", tmp_path / ".env")
    monkeypatch.setattr(js, "SETTINGS_FILE", tmp_path / ".judge_settings.json")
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

    async def fake(job, ticker, email, choice=None):
        seen.append(ticker)
        job.update(status="done", step="done", result=job["dir"])
    monkeypatch.setattr(vs, "_pipeline", fake)
    return seen


def _start(web, ticker="MSFT", headers=None, **kw):
    """提交，成功的话等它跑完（任务在后台，响应先回来）。"""
    r = web.post("/api/valuation", json={"ticker": ticker, **MINE, **kw}, headers=headers)
    if r.status_code == 200:
        for _ in range(500):
            if not vs._running:
                break
            time.sleep(0.01)
        assert not vs._running
    return r


def _judge(monkeypatch, tmp_path, code):
    """判断层脚本换成假的，取数换成空的：跑到问模型那一步。"""
    fake = tmp_path / "fake.py"
    fake.write_text("import os,sys\nsys.stdin.read()\n" + code, encoding="utf-8")
    monkeypatch.setattr(js, "SCRIPT", fake)

    async def pipeline(job, ticker, email, choice=None):
        js.pin(choice)
        job.update(status="done", step="done", result=job["dir"], detail=await vs._claude("hi"))
    monkeypatch.setattr(vs, "_pipeline", pipeline)


def test_the_visitors_key_reaches_only_the_model_call(web, monkeypatch, tmp_path):
    _judge(monkeypatch, tmp_path, f"""
k = os.environ
print(k['JUDGE_PROVIDER'], k['JUDGE_MODEL'], k['OPENAI_API_KEY'] == {KEY!r}, 'ANTHROPIC_API_KEY' in k)""")
    r = _start(web, provider="openai", model="gpt-6.2-sol")
    st = web.get(f"/api/valuation/{r.json()['job_id']}")
    assert st.json()["detail"].split() == ["openai", "gpt-6.2-sol", "True", "False"]
    assert KEY not in r.text + st.text + web.get(URL).text and "owner" not in st.json()
    assert KEY not in repr(vs._jobs) and KEY not in repr(vs.ValuationRequest(ticker="A", **MINE))
    assert KEY not in os.environ.values()
    assert not [p for p in tmp_path.rglob("*") if p.is_file() and p.name != "fake.py"
                and KEY.encode() in p.read_bytes()]


def test_a_failed_call_does_not_show_the_key(web, monkeypatch, tmp_path):
    _judge(monkeypatch, tmp_path, "raise SystemExit('bad key ' + os.environ['ANTHROPIC_API_KEY'] + ' or sk-ab***yz')")
    st = web.get(f"/api/valuation/{_start(web).json()['job_id']}").json()
    assert st["status"] == "failed" and "bad key" in st["error"]
    assert KEY not in st["error"] and "sk-ab" not in st["error"]
    odd = "K" * 40                                              # 不是 sk- 开头的也抹掉
    st = web.get(f"/api/valuation/{_start(web, api_key=odd).json()['job_id']}").json()
    assert "bad key" in st["error"] and odd not in st["error"]


@pytest.mark.parametrize("provider,model,key", [
    ("gemini", "gemini-4-neon", "AQ.Ab8_" + "x" * 40), ("deepseek", "deepseek-flash", KEY)])
def test_gemini_and_deepseek(web, monkeypatch, tmp_path, provider, model, key):
    """只收到自己那把 key；半截的 key 出现在报错里也抹掉。"""
    name = js.KEY_ENV[provider]
    _judge(monkeypatch, tmp_path, f"""
ks = [k for k in {sorted(js.KEY_ENV.values())} if k in os.environ]
raise SystemExit(' '.join([os.environ['JUDGE_PROVIDER'], *ks, str(os.environ[{name!r}] == {key!r}), 'AIzaSy**ab AQ.Ab8**']))""")
    r = _start(web, provider=provider, model=model, api_key=key)
    err = web.get(f"/api/valuation/{r.json()['job_id']}").json()["error"]
    assert f"{provider} {name} True AIza*** AQ.***" in err


def test_the_servers_own_key_is_never_used(web, ran):
    js.ENV_FILE.write_text(f"ANTHROPIC_API_KEY={SERVER_KEY}\n", encoding="utf-8")
    js.SETTINGS_FILE.write_text(json.dumps({"provider": "cli", "model": "opus"}), encoding="utf-8")
    r = web.post("/api/valuation", json={"ticker": "MSFT"})
    assert r.status_code == 400 and "你自己的 API key" in r.json()["detail"] and not ran
    assert web.post(URL + "/test").status_code == 400
    assert not vs._uses_cli() and js.problem()
    assert SERVER_KEY not in js.api_command()[1].values()


@pytest.mark.parametrize("bad", [
    {"provider": "cli"}, {"provider": ""}, {"model": "a b"}, {"model": ""}, {"api_key": "short"},
    {"api_key": KEY + "\nX: 1"}])
def test_bad_choice_is_refused(web, ran, bad):
    assert _start(web, **bad).status_code == 400 and not ran


def test_checking_a_key(web, monkeypatch, tmp_path):
    fake = tmp_path / "fake.py"
    fake.write_text("import sys\nsys.stdin.read()\nprint('ok')", encoding="utf-8")
    monkeypatch.setattr(js, "SCRIPT", fake)
    assert web.post(URL + "/test", json=MINE).json() == {"ok": True, "label": "anthropic:claude-opus-5-6"}
    fake.write_text("import os\nraise SystemExit('no ' + os.environ['ANTHROPIC_API_KEY'])", encoding="utf-8")
    r = web.post(URL + "/test", json=MINE)
    assert r.status_code == 502 and KEY not in r.text
    assert not js.ENV_FILE.exists() and not js.SETTINGS_FILE.exists()


def test_nothing_is_stored_on_the_server(web, monkeypatch):
    monkeypatch.setattr(vs, "_login_argv", lambda: pytest.fail("不该走到这里"))
    here = TestClient(real_app, base_url="http://127.0.0.1:8756", client=("127.0.0.1", 5))
    for c in (web, here):
        assert [c.put(URL, json=MINE).status_code, c.post("/api/valuation/login").status_code] == [403] * 2
    assert not js.ENV_FILE.exists() and not js.SETTINGS_FILE.exists()
    assert set(web.get(URL).json()["models"]) == {"anthropic", "openai", "gemini", "deepseek"}


def test_other_websites_cannot_start_a_job(web, ran):
    assert _start(web, headers={"Origin": SITE}).status_code == 200
    for origin in ("https://evil.example", "null"):
        h = {"Origin": origin}
        assert _start(web, "NVDA", headers=h).status_code == 403
        assert web.post(URL + "/test", json=MINE, headers=h).status_code == 403
    assert ran == ["MSFT"]


def test_todays_report_goes_back_to_whoever_paid_for_it(web, ran):
    """关了页面回来再点：给今天那一份；要新的得明说；别人的 key、别的模型、隔天的都不算。"""
    first = _start(web).json()["job_id"]
    d = _start(web).json()
    assert d["job_id"] == first and d["earlier"] and ran == ["MSFT"]
    for other in ({"api_key": KEY + "x"}, {"model": "claude-sonnet-5-6"}, {"again": True}):
        assert "earlier" not in _start(web, **other).json(), other
    assert len(ran) == 4
    for j in vs._jobs.values():
        j["created"] -= 86400
    assert "earlier" not in _start(web).json()


def test_a_running_job_is_only_resumed_by_its_owner(web, monkeypatch):
    monkeypatch.setattr(vs, "_running", True)
    monkeypatch.setattr(vs, "_jobs", {"now": {"status": "running", "ticker": "MSFT", "owner": vo.owner(MINE)}})
    body = {"ticker": "MSFT", **MINE}
    assert web.post("/api/valuation", json=body).json() == {"job_id": "now", "resumed": True}
    assert web.post("/api/valuation", json={**body, "api_key": KEY + "x"}).status_code == 409


def test_not_while_the_pe_table_runs(web, ran):
    with pe_rank.one_at_a_time(vo.PE_RANK_DIR, 0):
        r = _start(web)
        assert r.status_code == 409 and "PE 分位表" in r.json()["detail"]
        assert not ran and not vs._running and not vs._jobs and not list(vs.JOBS.glob("*"))
    assert _start(web).status_code == 200


def test_the_pe_table_waits_for_a_running_valuation(monkeypatch):
    seen = []

    async def pipeline(job, ticker, email, choice=None):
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


def test_local_mode_is_unchanged(monkeypatch, ran):
    monkeypatch.delenv("SEC_VALUATION_ONLINE")
    monkeypatch.setattr(vo, "hold", lambda: pytest.fail("本机不占锁"))
    with TestClient(real_app, base_url="http://127.0.0.1:8756", client=("127.0.0.1", 5)) as here:
        assert here.post("/api/valuation", json={"ticker": "MSFT"}).status_code == 200
        assert "online" not in here.get(URL).json()


def test_compose_runs_online_mode_and_keeps_the_history():
    text = (Path(vs.ROOT) / "deploy" / "docker-compose.yml").read_text(encoding="utf-8")
    assert "SEC_DISABLE_VALUATION: ${SEC_DISABLE_VALUATION:-0}" in text and 'SEC_VALUATION_ONLINE: "1"' in text
    for line in ("- jobs:/app/jobs", "- prev_configs:/app/prev_configs", "- vintages:/app/vintages"):
        assert line in text
