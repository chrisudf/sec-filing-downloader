# -*- coding: utf-8 -*-
"""估值模型设置：key 只进不出、只许本机用、换家不串 key、不影响 claude CLI 的计费方式。"""
import asyncio
import json
import os

import pytest
from fastapi.testclient import TestClient

from app.main import app as real_app
from app.services import judge_settings as js
from app.services import valuation_service as vs

KEY = "sk-test-" + "a1B2" * 8
URL = "/api/valuation/settings"


@pytest.fixture(autouse=True)
def _files(monkeypatch, tmp_path):
    for k in list(os.environ):
        if k.startswith("JUDGE_") or k in ("VALUATION_JUDGMENT_CMD", "VALUATION_MODEL",
                                           "ANTHROPIC_API_KEY", "OPENAI_API_KEY"):
            monkeypatch.delenv(k)
    monkeypatch.setattr(js, "ENV_FILE", tmp_path / ".env")
    monkeypatch.setattr(js, "SETTINGS_FILE", tmp_path / ".judge_settings.json")


@pytest.fixture
def web():
    return TestClient(real_app, base_url="http://127.0.0.1:8756", client=("127.0.0.1", 5))


def _put(web, provider="openai", model="gpt-6.2-sol", **kw):
    return web.put(URL, json={"provider": provider, "model": model, **kw})


def test_default_is_local_claude_code(web):
    d = web.get(URL).json()
    assert (d["provider"], d["model"], d["problem"]) == ("cli", "opus", None)
    assert js.api_command() is None and vs._uses_cli()


def test_key_goes_in_and_never_comes_out(web):
    js.ENV_FILE.write_text("# 注释\nOTHER=1\nOPENAI_API_KEY=\n", encoding="utf-8")
    r = _put(web, api_key=KEY)
    assert r.status_code == 200 and KEY not in r.text and KEY not in web.get(URL).text
    assert r.json()["has_key"] == {p: p == "openai" for p in js.KEY_ENV}
    assert js.ENV_FILE.read_text(encoding="utf-8") == f"# 注释\nOTHER=1\nOPENAI_API_KEY={KEY}\n"
    assert KEY not in js.SETTINGS_FILE.read_text(encoding="utf-8")
    assert "OPENAI_API_KEY" not in os.environ
    _put(web)                                   # 留空 = 沿用
    assert js.api_key("openai") == KEY
    _put(web, clear_key=True)
    assert js.api_key("openai") == "" and "OTHER=1" in js.ENV_FILE.read_text(encoding="utf-8")


def test_subprocess_gets_only_the_chosen_vendors_key(web, monkeypatch):
    _put(web, "anthropic", "claude-opus-5-6", api_key=KEY)
    _put(web, api_key=KEY + "o")
    monkeypatch.setenv("JUDGE_BASE_URL", "http://elsewhere")
    monkeypatch.setenv("JUDGE_API_KEY", "stale")
    monkeypatch.setenv("ANTHROPIC_API_KEY", "ambient")
    env = js.api_command()[1]
    assert env["OPENAI_API_KEY"] == KEY + "o" and env["JUDGE_PROVIDER"] == "openai"
    assert not {"ANTHROPIC_API_KEY", "JUDGE_API_KEY", "JUDGE_BASE_URL"} & set(env)


@pytest.mark.parametrize("body", [
    {"provider": "nope"}, {"model": "a b"}, {"model": ""}, {"model": 'x" & calc'},
    {"api_key": "short"}, {"api_key": KEY + "\nX=1"}, {"provider": "cli", "api_key": KEY}])
def test_bad_input_changes_nothing(web, body):
    r = _put(web, **{"provider": "openai", "model": "m", **body})
    assert r.status_code == 400
    assert not js.ENV_FILE.exists() and not js.SETTINGS_FILE.exists()


@pytest.mark.parametrize("base, client", [
    ("http://127.0.0.1:8756", "192.168.1.9"), ("http://evil.example:8756", "127.0.0.1")])
def test_only_this_computer(base, client):
    web = TestClient(real_app, base_url=base, client=(client, 5))
    assert [web.get(URL).status_code, _put(web, api_key=KEY).status_code,
            web.post(URL + "/test").status_code] == [403] * 3
    assert not js.ENV_FILE.exists()


def test_env_comment_is_not_part_of_the_key(web):
    js.ENV_FILE.write_text(f"OPENAI_API_KEY={KEY}   # 工作用\nANTHROPIC_API_KEY= # 还没填\n", encoding="utf-8")
    assert js.api_key("openai") == KEY and js.api_key("anthropic") == ""
    js.ENV_FILE.write_text(f'OPENAI_API_KEY="{KEY}#x"\n', encoding="utf-8")        # 没有空格的 # 是 key 的一部分
    assert js.api_key("openai") == KEY + "#x"


def test_clearing_reports_a_key_left_in_the_environment(web, monkeypatch):
    """页面据 has_key 说明：.env 里删了，启动时的环境变量里还有一把。"""
    _put(web, api_key=KEY)
    monkeypatch.setenv("OPENAI_API_KEY", "ambient")
    assert _put(web, clear_key=True).json()["has_key"]["openai"] is True


@pytest.mark.parametrize("base, client, origin", [
    ("http://127.0.0.1:8756", "192.168.1.9", None), ("http://other.example:8756", "127.0.0.1", None),
    ("http://127.0.0.1:8756", "127.0.0.1", "https://other.example")])
def test_starting_a_job_or_login_is_local_only(monkeypatch, base, client, origin):
    monkeypatch.setattr(vs, "_login_argv", lambda: pytest.fail("不该走到这里"))
    web = TestClient(real_app, base_url=base, client=(client, 5), headers={"origin": origin} if origin else None)
    assert web.post("/api/valuation", json={"ticker": "MSFT"}).status_code == 403
    assert web.post("/api/valuation/login").status_code == 403


def test_same_ticker_again_picks_up_the_running_job(web, monkeypatch):
    """刷新页面后再点一次：接着看原来那个，别的票才说「还在跑」。"""
    monkeypatch.setattr(vs, "_running", True)
    monkeypatch.setattr(vs, "_jobs", {"old": {"status": "done", "ticker": "MSFT"},
                                      "now": {"status": "running", "ticker": "MSFT", "step": "facts"}})
    assert web.post("/api/valuation", json={"ticker": " msft"}).json() == {"job_id": "now", "resumed": True}
    r = web.post("/api/valuation", json={"ticker": "NVDA"})
    assert r.status_code == 409 and "MSFT 的估值还在跑" in r.json()["detail"]


def test_startup_command_wins(web, monkeypatch):
    _put(web, api_key=KEY)
    monkeypatch.setenv("VALUATION_JUDGMENT_CMD", "cat")
    assert web.get(URL).json()["locked"] is True
    assert _put(web).status_code == 409 and web.post(URL + "/test").status_code == 409


def test_missing_key_stops_the_job_before_any_download(web, monkeypatch, tmp_path):
    _put(web)
    monkeypatch.setattr(vs, "_run", None)
    with pytest.raises(RuntimeError, match="OPENAI_API_KEY"):
        asyncio.run(vs._pipeline({"dir": str(tmp_path)}, "TEST", "a@b.c"))
    assert web.get("/api/valuation/auth").json()["ok"] is False
    assert web.post(URL + "/test").status_code == 400


def test_judgment_call_uses_the_chosen_model(web, monkeypatch, tmp_path):
    fake = tmp_path / "fake.py"
    fake.write_text("import os,sys\nsys.stdin.read()\n"
                    "print(os.environ['JUDGE_PROVIDER'], os.environ['JUDGE_MODEL'])", encoding="utf-8")
    monkeypatch.setattr(js, "SCRIPT", fake)
    _put(web, api_key=KEY)
    assert asyncio.run(vs._claude("hi")).split() == ["openai", "gpt-6.2-sol"]
    assert web.post(URL + "/test").json() == {"ok": True, "label": "openai:gpt-6.2-sol"}
    fake.write_text(f"raise SystemExit('bad key {KEY}')", encoding="utf-8")
    r = web.post(URL + "/test")
    assert r.status_code == 502 and "sk-***" in r.text and KEY not in r.text


def test_damaged_settings_fall_back(web):
    for bad in ("{", "[]", json.dumps({"provider": "openai"}), json.dumps({"provider": "x", "model": "m"})):
        js.SETTINGS_FILE.write_text(bad, encoding="utf-8")
        assert web.get(URL).json()["provider"] == "cli"


def test_new_model_does_not_inherit_old_assumptions():
    prev = {"ticker": "T", "semantics_version": 5, "judge": "cli:opus"}
    kw = dict(ticker="T", mode="standard", latest_report="", price=1.0, adr_multiple=1.0)
    assert vs._prev_stale_reason(prev, **kw, judge="cli:opus") is None
    assert "换了判断层模型" in vs._prev_stale_reason(prev, **kw, judge="openai:m")
    # 12/25 之前的留档没有 judge 字段：都是本机 opus 跑的
    old = {k: v for k, v in prev.items() if k != "judge"}
    assert vs._prev_stale_reason(old, **kw, judge="cli:opus") is None
    assert "换了判断层模型" in vs._prev_stale_reason(old, **kw, judge="openai:m")


def test_changing_the_model_mid_run_affects_only_the_next_run(web):
    async def job():
        js.pin()
        _put(web, "openai", "m2", api_key=KEY)
        return js.label()
    assert asyncio.run(job()) == "cli:opus"
    assert js.label() == "openai:m2"


def test_unreadable_env_is_never_overwritten(web):
    raw = "OPENAI_API_KEY=旧\nOTHER=1\n".encode("utf-16")
    js.ENV_FILE.write_bytes(raw)
    r = _put(web, api_key=KEY)
    assert r.status_code == 500 and "UTF-8" in r.text
    assert js.ENV_FILE.read_bytes() == raw


def test_other_websites_cannot_call_it(web):
    _put(web, api_key=KEY)
    for origin in ("https://evil.example", "http://127.0.0.1:9999", "null"):
        assert web.post(URL + "/test", headers={"Origin": origin}).status_code == 403
    assert web.get(URL, headers={"Origin": "http://127.0.0.1:8756"}).status_code == 200
