# -*- coding: utf-8 -*-
"""VALUATION_JUDGMENT_CMD 感知 + 超时可配置（0016）。

回归对象：判断层走自定义命令时，本机 claude CLI 的一份陈旧 .credentials.json
会让 _pipeline 预检拦死所有任务、/api/valuation/auth 亮红灯——而 CLI 全程没被
调用。超时硬编码 600s 则让慢网关模式没有出路。
"""
import asyncio
import os
import sys
import time

import pytest

from app.services import valuation_service as vs


# ---------- _claude_timeout：环境覆盖与垃圾值防线 ----------

def test_timeout_default_when_unset(monkeypatch):
    monkeypatch.delenv("VALUATION_CLAUDE_TIMEOUT", raising=False)
    assert vs._claude_timeout() == 600


def test_timeout_env_override(monkeypatch):
    monkeypatch.setenv("VALUATION_CLAUDE_TIMEOUT", "900")
    assert vs._claude_timeout() == 900


@pytest.mark.parametrize("bad", ["nan", "inf", "abc", "-5", "0", "12.5", "  "])
def test_timeout_garbage_falls_back_with_warning(monkeypatch, capsys, bad):
    # 姊妹仓 boot-loop 教训：float('nan') 能过 float() 校验——这里 int() + 正数闸，
    # 垃圾值必须回默认值而不是把 NaN/负数塞进 wait_for
    monkeypatch.setenv("VALUATION_CLAUDE_TIMEOUT", bad)
    assert vs._claude_timeout() == 600
    if bad.strip():  # 全空白等价于未设置，不告警
        assert "VALUATION_CLAUDE_TIMEOUT" in capsys.readouterr().err


# ---------- 预检：自定义命令时跳过本机 CLI 凭证探测 ----------

def _boom():
    raise AssertionError("VALUATION_JUDGMENT_CMD 下不应触碰 _auth_state")


async def _run_sentinel(*a, **k):
    raise RuntimeError("SENTINEL-facts")


def test_pipeline_preflight_skipped_with_custom_cmd(monkeypatch, tmp_path):
    """env 设置时预检整体跳过：_auth_state 哪怕会爆炸也不影响，任务走到 facts 步。"""
    monkeypatch.setenv("VALUATION_JUDGMENT_CMD", "cat")
    monkeypatch.setattr(vs, "_auth_state", _boom)
    monkeypatch.setattr(vs, "_run", _run_sentinel)
    job = {"dir": str(tmp_path)}
    with pytest.raises(RuntimeError, match="SENTINEL-facts"):
        asyncio.run(vs._pipeline(job, "TEST", "a@b.c"))
    assert job["step"] == "facts"  # 预检已通过，死在我们注入的下一步


def test_pipeline_preflight_still_blocks_without_custom_cmd(monkeypatch, tmp_path):
    monkeypatch.delenv("VALUATION_JUDGMENT_CMD", raising=False)
    monkeypatch.setattr(vs, "_auth_state",
                        lambda: {"ok": False, "reason": "凭证已被清空"})
    monkeypatch.setattr(vs, "_run", _run_sentinel)
    job = {"dir": str(tmp_path)}
    with pytest.raises(vs.JudgmentAuthError, match="凭证已被清空"):
        asyncio.run(vs._pipeline(job, "TEST", "a@b.c"))


def test_auth_endpoint_reports_custom_cmd_state(monkeypatch):
    monkeypatch.setenv("VALUATION_JUDGMENT_CMD", "cat")
    monkeypatch.setattr(vs, "_auth_state", _boom)
    st = asyncio.run(vs.valuation_auth())
    assert st["ok"] is True
    assert "自定义命令" in st["reason"] and "无需本机登录" in st["reason"]
    assert st["can_popup"] is False


# ---------- _claude：自定义命令的失败不得译成「未登录」 ----------

def test_custom_cmd_failure_not_classified_as_auth(monkeypatch):
    """stderr 撞上 _AUTH_PAT（'not logged in'）也只是普通失败——前端的「登录」
    按钮修不了自定义命令，JudgmentAuthError 在这里是误导。"""
    monkeypatch.setenv("VALUATION_JUDGMENT_CMD",
                       "sh -c 'echo not logged in >&2; exit 1'")
    with pytest.raises(RuntimeError) as ei:
        asyncio.run(vs._claude("x"))
    assert not isinstance(ei.value, vs.JudgmentAuthError)
    assert "判断层命令" in str(ei.value)


# ---------- 本机 claude：只做一问一答；超时要连子进程一起停 ----------

def test_cli_runs_without_tools_or_personal_config(monkeypatch):
    """财报、招股书都是外面来的文字：不给工具，就没法被它诱导去读写本机文件。"""
    seen = {}

    async def shell(cmd, **k):
        seen["cmd"] = cmd
        raise RuntimeError("stop")
    monkeypatch.delenv("VALUATION_JUDGMENT_CMD", raising=False)
    monkeypatch.setattr(vs.judge_settings, "api_command", lambda: None)
    monkeypatch.setattr(vs.judge_settings, "load", lambda: {"provider": "cli", "model": "opus"})
    monkeypatch.setattr(vs, "_find_claude", lambda: "claude")
    monkeypatch.setattr(vs.asyncio, "create_subprocess_shell", shell)
    with pytest.raises(RuntimeError, match="stop"):
        asyncio.run(vs._claude("x"))
    assert seen["cmd"] == '"claude" -p --model opus --safe-mode --tools ""'


@pytest.mark.skipif(os.name != "nt", reason="只有 Windows 上 claude 是 .cmd，要经过 cmd.exe")
def test_timeout_stops_the_real_process_not_just_the_shell(monkeypatch, tmp_path):
    """以前只杀外壳：里面的 claude 照样跑到底，用户重试时两个一起算。"""
    done, script = tmp_path / "done", tmp_path / "slow.py"
    script.write_text(f"import time\ntime.sleep(3)\nopen(r'{done}', 'w').write('x')\n", encoding="utf-8")
    bat = tmp_path / "fake.cmd"
    bat.write_text(f'@"{sys.executable}" "{script}"\n', encoding="utf-8")
    monkeypatch.setenv("VALUATION_JUDGMENT_CMD", f'"{bat}"')
    monkeypatch.setenv("VALUATION_CLAUDE_TIMEOUT", "1")
    with pytest.raises(RuntimeError, match="超时（1s）"):
        asyncio.run(vs._claude("x"))
    time.sleep(3)
    assert not done.exists()


def test_children_are_stopped_before_the_shell(monkeypatch):
    """外壳先没了，taskkill /T 就找不到它的子进程了。"""
    order = []

    class Proc:
        pid = 42
        def kill(self): order.append("kill")
        async def wait(self): return 0

    async def spawn(*cmd, **k):
        order.append(cmd)
        return Proc()
    monkeypatch.setattr(vs.os, "name", "nt")
    monkeypatch.setattr(vs.asyncio, "create_subprocess_exec", spawn)
    asyncio.run(vs._kill(Proc()))
    assert order == [("taskkill", "/T", "/F", "/PID", "42"), "kill"]


# ---------- 失败和降级的原因要到得了页面 ----------

def test_error_without_text_still_names_itself(monkeypatch):
    async def boom(*a): raise TimeoutError
    monkeypatch.setattr(vs, "_pipeline", boom)
    monkeypatch.setitem(vs._jobs, "j", {"step": "filings"})
    asyncio.run(vs._run_job("j", "TEST", "a@b.c"))
    assert vs._jobs["j"]["status"] == "failed" and vs._jobs["j"]["error"].endswith("] TimeoutError")


def test_notes_do_not_overwrite_each_other():
    job = {}
    vs._note(job, "甲")
    vs._note(job, "乙")
    assert job["detail"] == "甲；乙"


def test_continuity_carries_the_base_that_growth_was_set_on():
    """g=26% 是对着前滚后的营收定的：只带 g、不带基准，下次就乘到旧营收上去了。"""
    prev = {"ttm_revenue_override": 160000, "ttm_revenue_note": "n", "pe_regime": "recent",
            "pe_regime_note": "m", "price": 1.0, "scenarios": {}}
    assert vs._prev_core(prev) == {k: v for k, v in prev.items() if k != "price"}


# ---------- 最新一期是哪一期、要不要前滚营收 ----------

def _mrow(form, end, filed):
    return {"form": form, "reportDate": end, "filingDate": filed}


@pytest.mark.parametrize("rows, want", [
    ([_mrow("10-K", "2025-12-31", "2026-02-10"), _mrow("10-Q", "2026-09-30", "2026-10-28")], "2026-09-30"),
    ([_mrow("10-Q", "2026-06-30", "2026-07-30"), _mrow("8-K", "2026-10-28", "2026-10-28")], "2026-06-30"),
    ([_mrow("20-F", "2025-12-31", "2026-04-16"), _mrow("6-K", "2026-09-30", "2026-11-13"),
      _mrow("6-K (exhibit)", "2026-09-30", "2026-11-13")], "2026-09-30"),
    ([_mrow("20-F", "2025-12-31", "2026-02-24"), _mrow("6-K", "2026-10-30", "2026-10-30")], "2025-12-31"),
    ([_mrow("6-K", "2026-10-30", "2026-10-30")], ""), ([], "")])
def test_periodic_end(rows, want):
    assert vs._periodic_end(rows) == want


@pytest.mark.parametrize("ttm_end, periodic, stale, pending, want", [
    ("2026-09-30", "2026-09-30", 87, False, ""), ("2026-09-27", "2026-09-30", 87, False, ""),
    ("2025-12-31", "2026-09-30", 360, False, "lag"), ("2026-06-30", "2026-09-30", 87, False, "lag"),
    ("2025-12-31", "2025-12-31", 360, False, ""), ("2024-12-31", "2024-12-31", 700, False, "stale"),
    ("2026-06-30", "2026-06-30", 100, True, "pending"), (None, "2026-09-30", 0, False, ""),
    ("2026-06-30", "", 100, False, "")])
def test_when_the_revenue_base_must_be_rolled(ttm_end, periodic, stale, pending, want):
    assert vs._rebase_reason(ttm_end, periodic, stale, pending) == want
