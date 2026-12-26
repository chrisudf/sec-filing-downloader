# -*- coding: utf-8 -*-
"""整条估值任务从头跑到尾：取数、取价、下载、模型换成假的，抽摘录、引擎、Excel、复核都是真的。"""
import asyncio
import io
import json
import sys
import types
import zipfile

import pytest

from app.core import edgar
from app.services import judge_settings, valuation_service as vs
from tests.valuation.test_fin_valuation import _fin_facts, _mkfin
from tests.valuation.test_trading_range_regime import _std_cfg, _std_facts

SERVER = ("ticker", "name", "date", "mode", "price", "mcap", "shares", "fwd_label")
MANIFEST = "file,form,reportDate,filingDate,accessionNumber,sourceUrl\n"


def _facts():
    """年报到 2025-12-31、没有季度数据的外国公司。"""
    f = _std_facts(lag_days=60)
    for k in list(f):
        if k.endswith("_quarterly"):
            f[k] = {}
    for v in f["ttm"].values():
        v["end"] = "2025-12-31"
    f.update(data_latest="2025-12-31", currency="TWD", fx_to_usd=0.031, pe_band=None,
             shares_diluted_quarterly={"2025-12-31": 2.5e6}, shares_diluted_annual={},
             cash_instant={"2025-12-31": 500e6}, lt_debt_instant={"2025-12-31": 100e6})
    return f


def _answer(**over):
    d = {k: v for k, v in _std_cfg(400.0).items() if k not in SERVER}
    for s, pe in (("bear", 18), ("base", 22), ("bull", 26)):
        d["scenarios"][s].update(pe=pe, m1=pe / 2, margins=[0.15] * 10)
    d.update(fwd_shares=2.5, net_cash=400.0, post_period_capital_events=[], **over)
    return d


@pytest.fixture
def run(monkeypatch, tmp_path):
    """run(模型依次给的回答, 清单行) -> (job, 收到的 prompt)。"""
    async def info(*a): return {"cik": 1, "name": "Test Foundry", "latest": {}}
    async def nothing(*a): return []
    yf = types.ModuleType("yfinance")
    yf.Ticker = lambda t: types.SimpleNamespace(fast_info={"lastPrice": 400.0, "marketCap": 1000e6})
    monkeypatch.setitem(sys.modules, "yfinance", yf)
    monkeypatch.setattr(edgar, "company_info", info)
    monkeypatch.setattr(edgar, "recent_filings", nothing)
    monkeypatch.setattr(vs, "build_segments", lambda *a: {})
    monkeypatch.setattr(vs, "PREV_DIR", tmp_path / "prev")
    monkeypatch.setattr(vs, "_auth_state", lambda: {"ok": True})
    monkeypatch.setattr(judge_settings, "SETTINGS_FILE", tmp_path / "none.json")
    monkeypatch.setenv("VALUATION_VINTAGE_DIR", str(tmp_path / "vintages"))
    monkeypatch.setattr(sys, "path", [*sys.path, str(vs.VAL)])
    import vintages
    monkeypatch.setattr(vintages, "record", lambda *a, **k: None)
    real = vs._run

    def go(answers, rows, facts=None):
        z = io.BytesIO()
        with zipfile.ZipFile(z, "w") as f:
            f.writestr("manifest.csv", MANIFEST + "".join(",".join(r) + ",acc,url\n" for r in rows))
            for r in rows:
                f.writestr(r[0], "<html><p>Our effective tax rate was 10%.</p></html>")

        async def zip_latest(*a, **k): return z.getvalue(), len(rows)

        async def fake_run(cmd, cwd, timeout=300):
            if "fetch_facts.py" not in cmd[1]:
                return await real(cmd, cwd, timeout)
            (cwd / "facts.json").write_text(json.dumps(facts or _facts()), encoding="utf-8")
            return ""

        prompts, left = [], list(answers)

        async def claude(p):
            prompts.append(p)
            return json.dumps(left.pop(0) if len(left) > 1 else left[0], ensure_ascii=False)
        monkeypatch.setattr(edgar, "build_zip_latest", zip_latest)
        monkeypatch.setattr(vs, "_run", fake_run)
        monkeypatch.setattr(vs, "_claude", claude)
        wd = tmp_path / "TFAB_0123456789ab"
        wd.mkdir()
        vs._jobs["j"] = job = {"dir": str(wd), "ticker": "TFAB", "status": "running", "step": "facts"}
        try:
            asyncio.run(vs._run_job("j", "TFAB", "a@b.c"))
        finally:
            vs._jobs.pop("j")
        return job, prompts
    return go


ANNUAL = ("a.htm", "20-F", "2025-12-31", "2026-04-16")
Q3 = ("q.htm", "6-K", "2026-09-30", "2026-10-15")


def test_revenue_base_must_be_rolled_to_the_latest_quarter(run):
    """TSM：XBRL 只有年报，6-K 已经到三季度。以前不要求前滚，前瞻窗口从 10 月算起、增速却乘在
    去年的营收上，中间三个季度的增长就丢了。"""
    job, prompts = run([_answer(), _answer(ttm_revenue_override=1300.0, ttm_revenue_note="旧 − 去年同期 + 今年")],
                       [ANNUAL, Q3])
    assert job["status"] == "done", job.get("error")
    assert "TTM（截至 2025-12-31 的十二个月" in prompts[0]
    assert "FACTS 的 TTM 只到 2025-12-31，最新财报已到 2026-09-30" in prompts[0] and "原文是 TWD" in prompts[0]
    assert "TTM 只到 2025-12-31" in prompts[1].split("上次输出被拒绝")[1]
    cfg = json.loads((vs.Path(job["dir"]) / "config.json").read_text(encoding="utf-8"))
    assert cfg["report_end"] == "2026-09-30" and cfg["fwd_window"]["start"] == "2026-10-01"
    assert cfg["shares"] == 2.5                       # 不取整到百万


def test_wrong_units_are_sent_back(run):
    """外币没折美元（差 32 倍）、股数写成十亿：以前照样出报告，还存成下次的基准。"""
    ok = dict(ttm_revenue_override=1300.0, ttm_revenue_note="x")
    job, prompts = run([_answer(ttm_revenue_override=1300.0 * 32, ttm_revenue_note="x"), _answer(**ok)], [ANNUAL, Q3])
    assert job["status"] == "done" and "外币要先折成美元" in prompts[1]


def test_6k_without_a_period_does_not_move_the_window(run):
    """阿斯利康的 6-K 报告期填的是提交日：不能当成期末，也不能装作没有。"""
    job, prompts = run([_answer()], [ANNUAL, ("q.htm", "6-K", "2026-10-30", "2026-10-30")])
    assert job["status"] == "done", job.get("error")
    assert "2026-10-30 提交的 6-K 没有写明报告期" in prompts[0] and "没写明报告期" in job["detail"]
    cfg = json.loads((vs.Path(job["dir"]) / "config.json").read_text(encoding="utf-8"))
    assert cfg["report_end"] == "2025-12-31" and cfg["fwd_window"]["start"] == "2026-01-01"


def test_text_field_with_the_wrong_type_is_retried_not_fatal(run):
    """rationale 按三情景写成对象：以前到做 Excel 才崩，模型的钱已经花了，也不会再试。"""
    bad = _answer()
    bad["rationale"]["g"] = {"bear": "x", "base": "y"}
    job, prompts = run([bad, _answer()], [("a.htm", "10-K", "2025-12-31", "2026-02-10")])
    assert job["status"] == "done" and "rationale.g 必须是一段文字" in prompts[1]


@pytest.mark.parametrize("bad, why", [(dict(fwd_shares=2.5e6), "单位是百万股"),
                                      (dict(fwd_shares=2.5, adj_note=["x"]), "adj_note 必须是一段文字")])
def test_bank_goes_through_the_same_checks(run, bad, why):
    """金融股另有一套字段：单位核对和文字核对也要走到，报告照样出得来。"""
    facts = _fin_facts(data_latest="2026-06-30", shares_diluted_quarterly={"2026-06-30": 2.5e6}, shares_diluted_annual={})
    job, prompts = run([_mkfin(**bad), _mkfin(fwd_shares=2.5)],
                       [("a.htm", "10-K", "2025-12-31", "2026-02-10"), ("q.htm", "10-Q", "2026-06-30", "2026-08-01")], facts)
    assert job["status"] == "done", job.get("error")
    assert why in prompts[1].split("上次输出被拒绝")[1]
    assert "FACTS 的 TTM 只到" not in prompts[0]           # 已经是最近十二个月，不要求前滚


@pytest.mark.parametrize("err, want", [(TimeoutError(), "Yahoo 60 秒没有回应"),
                                       (KeyError("currentTradingPeriod"), "取不到 TFAB 的现价和市值")])
def test_price_failure_says_why(run, monkeypatch, err, want):
    """超时的异常没有文字，页面上只剩一句「② 获取现价…」。"""
    def boom(t): raise err
    monkeypatch.setattr(sys.modules["yfinance"], "Ticker", boom)
    job, _ = run([_answer()], [ANNUAL])
    assert job["status"] == "failed" and want in job["error"]
