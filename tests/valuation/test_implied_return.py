# -*- coding: utf-8 -*-
"""现价隐含年化回报：引擎解得对不对，Excel 里那张表写得对不对。"""
import json
import os
import subprocess
import sys

import pytest

from tests.valuation.test_engine_legs import VAL, workbook
from tests.valuation.test_note_global_warnings import _run_engine, _std_cfg, _std_facts
from tests.valuation.test_valuation_guards import _NS, dcf

implied_return = _NS["implied_return"]
FLAT = [0.2] * 10


@pytest.mark.parametrize("g0, gN, margins, tg, r", [
    (0.15, 0.05, FLAT, 0.03, 0.09),
    (0.0, 0.0, FLAT, 0.0, 0.12),
    (0.40, 0.08, [-0.2, -0.1, 0.0, 0.05, 0.1, 0.15, 0.2, 0.2, 0.25, 0.25], 0.03, 0.11)])
def test_recovers_the_rate_that_priced_it(g0, gN, margins, tg, r):
    ev = dcf(1000.0, g0, gN, margins, r, tg, 0.0, 1.0)[1]
    assert implied_return(1000.0, g0, gN, margins, tg, ev) == (pytest.approx(r, abs=1e-6), None)


def test_no_growth_is_the_fcf_yield():
    """不增长、利润率不变，就是一笔永续年金：回报 = FCF / 企业价值。"""
    assert implied_return(1000.0, 0.0, 0.0, FLAT, 0.0, 2500.0)[0] == pytest.approx(200 / 2500)


@pytest.mark.parametrize("ev, margins, want", [
    (1e9, FLAT, (pytest.approx(0.04), "below")),
    (10.0, FLAT, (0.50, "above")),
    (0.0, FLAT, (None, "nm")),                              # 净现金比市值还多
    (2500.0, [0.2] * 9 + [-0.01], (None, "nm")),            # 终值是负的
    (2500.0, [0.2, -0.1] + [0.2] * 8, (None, "nm"))])       # 先正后负再转正
def test_no_made_up_number_when_it_cannot_be_solved(ev, margins, want):
    assert implied_return(1000.0, 0.1, 0.05, margins, 0.03, ev) == want


def test_table_agrees_with_the_dcf_leg(tmp_path):
    """同一情景里：隐含回报高于 WACC，当且仅当 DCF 每股价值高于现价。"""
    cfg = _std_cfg()
    out = _run_engine(tmp_path, cfg, _std_facts())
    rows = {r["growth"]: r["cells"] for r in out["implied_return"]["rows"]}
    assert list(rows) == ["zero", "bear", "base", "bull"]
    for sc in ("bear", "base", "bull"):
        c, s = rows[sc][sc], cfg["scenarios"][sc]
        assert c["state"] is None
        assert (c["r"] > s["wacc"]) == (out["scenarios"][sc]["dcf_ps"] > cfg["mcap"] / cfg["shares"])
        eq = dcf(_std_facts()["ttm"]["revenue"]["value"] / 1e6, s["g0"], s["gN"], s["margins"],
                 c["r"], s["tg"], cfg["net_cash"], cfg["shares"])[1]
        assert eq == pytest.approx(cfg["mcap"], rel=0.005)


def test_workbook_page(tmp_path):
    out = _run_engine(tmp_path, _std_cfg(), _std_facts())
    wb = workbook(tmp_path)
    assert wb.sheetnames[:2] == ["摘要", "现价回报"]
    ws = wb["现价回报"]
    base = out["implied_return"]["rows"][2]["cells"]["base"]["r"]
    assert ws["E9"].value == ws["C20"].value == f"=IF('摘要'!$B$4=24.0,{base!r},\"改价后需重跑\")"
    a = out["scenarios"]["bear"]["assumptions"]
    assert ws["B8"].value == f"第 1 年 {a['g0'] * 100:.3g}%，第 10 年 {a['gN'] * 100:.3g}%"
    growth = 1.0
    for i in range(10):
        growth *= 1 + a["g0"] + (a["gN"] - a["g0"]) * i / 9
    assert ws["C8"].value == pytest.approx(growth, abs=0.006)
    assert "个百分点" in ws["F8"].value and "不够" not in ws["F8"].value
    assert ws["B4"].value == out["scenarios"]["base"]["assumptions"]["wacc"]
    rules = [r for rng in ws.conditional_formatting for r in rng.rules]
    assert sum("ROUND(B18-$B$4,3)" in r.formula[0] for r in rules) == 2     # 和 F 列同一个取整
    assert len(rules) == 6 and all(r.dxf.fill.bgColor.rgb != "00000000" for r in rules)
    want = "偏贵" if out["reverse_dcf"] > out["scenarios"]["base"]["assumptions"]["g0"] else "偏便宜"
    assert want in ws["C14"].value
    assert "「现价回报」表" in str([c.value for c in wb["摘要"][18]])


def test_verify_catches_a_wrong_return(tmp_path):
    out = _run_engine(tmp_path, _std_cfg(), _std_facts())
    workbook(tmp_path)
    out["implied_return"]["rows"][2]["cells"]["base"]["r"] += 0.005
    (tmp_path / "out.json").write_text(json.dumps(out, ensure_ascii=False), encoding="utf-8")
    r = subprocess.run([sys.executable, str(VAL / "verify_report.py"), str(tmp_path / "out.json"),
                        str(tmp_path / "r.xlsx")], capture_output=True, text=True, encoding="utf-8",
                       env=dict(os.environ, PYTHONIOENCODING="utf-8"))
    assert r.returncode == 1 and "base 现价回报" in r.stdout


def test_workbook_says_so_when_out_of_range(tmp_path):
    _run_engine(tmp_path, _std_cfg(mcap=900_000), _std_facts())
    ws = workbook(tmp_path)["现价回报"]
    assert "低于 " in ws["E9"].value and "低于 " in ws["A2"].value
    assert "至少低 " in ws["F9"].value and "偏贵" in ws["C14"].value


def test_page_warns_when_the_dcf_leg_has_no_cash_flow_behind_it(tmp_path):
    """DCF 腿因为 TTM 自由现金流为负被剔出综合：回报用的是同一条利润率路径，不能拿去和要求比。"""
    assert _run_engine(tmp_path, _std_cfg(), _std_facts())["implied_return"]["dcf_nm"] == {}
    assert "⚠" not in workbook(tmp_path)["现价回报"]["A2"].value
    f = _std_facts()
    f["ttm"]["capex"]["value"] = f["ttm"]["cfo"]["value"] * 1.5
    out = _run_engine(tmp_path, _std_cfg(), f)
    assert "dcf" not in out["scenarios"]["base"]["blend_methods"]
    ws = workbook(tmp_path)["现价回报"]
    assert "不要拿来做判断" in ws["A2"].value and out["implied_return"]["dcf_nm"]["base"] in ws["A2"].value
    assert ws["F9"].value == ws["C14"].value == "没有依据"


@pytest.mark.parametrize("need, bound, ours, word", [
    (0.13, None, 0.26, "偏便宜"), (0.40, None, 0.26, "偏贵"), (0.268, None, 0.26, "差不多"),
    (0.80, "above", 0.85, "判断不了"), (0.80, "above", 0.40, "偏贵"),
    (-0.20, "below", 0.05, "偏便宜"), (-0.20, "below", -0.30, "判断不了"),
])
def test_growth_note_only_judges_when_the_bound_settles_it(need, bound, ours, word):
    import ast
    src = (VAL / "build_report.py").read_text(encoding="utf-8")
    ns = {}
    exec(next(ast.get_source_segment(src, n) for n in ast.parse(src).body
              if getattr(n, "name", "") == "_growth_note"), ns)
    assert word in ns["_growth_note"](need, bound, ours)


def test_old_result_without_the_table_still_builds(tmp_path):
    out = _run_engine(tmp_path, _std_cfg(), _std_facts())
    del out["implied_return"]
    (tmp_path / "out.json").write_text(json.dumps(out, ensure_ascii=False), encoding="utf-8")
    assert "现价回报" not in workbook(tmp_path).sheetnames
