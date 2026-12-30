# -*- coding: utf-8 -*-
"""现价隐含年化回报：引擎解得对不对，Excel 里那张表写得对不对。"""
import json

import pytest

from tests.valuation.test_engine_legs import workbook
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


def test_workbook_table(tmp_path):
    out = _run_engine(tmp_path, _std_cfg(), _std_facts())
    wb = workbook(tmp_path)
    ws = wb["DCF"]
    base = out["implied_return"]["rows"][2]["cells"]["base"]["r"]
    assert ws["C68"].value == f"=IF('摘要'!$B$4=24.0,{base!r},\"改价后需重跑\")"
    assert ws["A66"].value.startswith("零增长") and ws["A68"].value.startswith("合理 ")
    wacc = out["scenarios"]["base"]["assumptions"]["wacc"]
    assert f"WACC（{wacc:.1%}）" in ws["A71"].value and ws["A73"].value.startswith("③")
    assert "DCF 表第 62 行" in str([c.value for c in wb["摘要"][18]])


def test_workbook_says_so_when_out_of_range(tmp_path):
    _run_engine(tmp_path, _std_cfg(mcap=900_000), _std_facts())
    assert "低于 " in workbook(tmp_path, verify=False)["DCF"]["B66"].value


def test_table_warns_when_the_dcf_leg_has_no_cash_flow_behind_it(tmp_path):
    """DCF 腿因为 TTM 自由现金流为负被剔出综合：回报表用的是同一条利润率路径，不能不提。"""
    assert _run_engine(tmp_path, _std_cfg(), _std_facts())["implied_return"]["dcf_nm"] == {}
    assert workbook(tmp_path)["DCF"]["A70"].value is None
    f = _std_facts()
    f["ttm"]["capex"]["value"] = f["ttm"]["cfo"]["value"] * 1.5
    out = _run_engine(tmp_path, _std_cfg(), f)
    assert "dcf" not in out["scenarios"]["base"]["blend_methods"]
    assert "不要拿来做判断" in workbook(tmp_path)["DCF"]["A70"].value


def test_old_result_without_the_table_still_builds(tmp_path):
    out = _run_engine(tmp_path, _std_cfg(), _std_facts())
    del out["implied_return"]
    (tmp_path / "out.json").write_text(json.dumps(out, ensure_ascii=False), encoding="utf-8")
    assert workbook(tmp_path)["DCF"]["A62"].value is None
