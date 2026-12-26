# -*- coding: utf-8 -*-
"""趋势表、两次对比、归档、参考表里的「能不能直接比」。"""
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from valuation import ref_table, vintages

VAL = Path(__file__).resolve().parents[2] / "valuation"


def val(end, blend, *, shares=100.0, judge="cli:opus", holdings=0, vintage=None, **meta):
    s = {"assumptions": {"g": 0.1, "opm": 0.3, "pe": 25, "wacc": 0.09, "margins": [0.2] * 10,
                         "m1": 20, "m2": 8},
         "blend": blend, "upside": 0.1, "eps1": 5.0, "pe_target": blend, "dcf_ps": blend,
         "sotp_ps": blend, "blend_methods": ["pe", "dcf"], "warnings": []}
    m = {"price": 100.0, "shares": shares, "fwd_label": "NTM", "judge": judge, "net_cash": 10.0,
         "seg1_share": 0.9, "fwd_shares": shares,
         "vintage": {"report_end": end, "filed": end, **(vintage or {})},
         "strategic_holdings": {"status": "counted", "per_share": holdings} if holdings else {}}
    return {"ticker": "TT", "date": end, "semantics_version": 5, "mode": "standard", "adj_ni": 500.0,
            "adj_eps": 500.0 / shares, "other_income": 1.0, "meta": {**m, **meta},
            "ttm": {"revenue": 1000, "op_income": 300, "net_income": 200, "cfo": 250, "capex": 50},
            "scenarios": {n: json.loads(json.dumps(s)) for n in ("bear", "base", "bull")}}


def run(script, *args, root=None):
    code = (f"import runpy, sys, pathlib; sys.path.insert(0, {str(VAL)!r}); import vintages; "
            f"vintages.ROOT = pathlib.Path({str(root)!r}); sys.argv = ['x', *{[str(a) for a in args]!r}]; "
            f"runpy.run_path({str(VAL / script)!r}, run_name='__main__')")
    r = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, encoding="utf-8",
                       env=dict(os.environ, PYTHONIOENCODING="utf-8"))
    assert r.returncode == 0, r.stdout + r.stderr
    return r.stdout


def trend(tmp_path, *vals):
    for v in vals:
        vintages.record(v, gate_clean=True, root=tmp_path)
    return run("trend.py", "TT", root=tmp_path)


def test_identical_reruns_are_not_called_one_sample(tmp_path):
    out = trend(tmp_path, *[val("2026-03-31", 100.0)] * 3, *[val("2026-06-30", 130.0)] * 2)
    assert "±0%（3 次相同）" in out and "n=1" not in out
    assert "测不出噪声 → 无法判定" in out and "显著" not in out.split("相邻期变化")[1]


def test_noise_has_a_floor(tmp_path):
    """重跑会参考上一次的假设，组内只差千分之几；3% 的变化不能因此算显著。"""
    out = trend(tmp_path, val("2026-03-31", 100.0), val("2026-03-31", 100.2),
                val("2026-06-30", 103.0), val("2026-06-30", 103.2))
    assert "噪声内，不可区分（SE 用实测噪声下限 3.5%）" in out


@pytest.mark.parametrize("change, want", [
    (dict(shares=1000.0), "像是 1 拆 10"),
    (dict(holdings=5.0), "一期计入战略持股、一期没有"),
    (dict(judge="openai:gpt"), "换了模型（cli:opus → openai:gpt）")])
def test_trend_names_what_makes_periods_incomparable(tmp_path, change, want):
    out = trend(tmp_path, val("2026-03-31", 100.0), val("2026-06-30", 130.0, **change))
    assert want in out


def test_split_hint_ignores_ordinary_share_changes():
    assert vintages.split_hint(100, 1003) == "像是 1 拆 10"
    assert vintages.split_hint(1000, 101) == "像是 10 合 1"
    for a, b in ((100, 104), (100, 135), (100, 150), (100, 0), (None, 100)):
        assert vintages.split_hint(a, b) is None


def test_adr_ratio_change_is_not_called_a_split(tmp_path):
    """股本已经按 ADR 比例折算过：把 1:1 改正成 1:5，股本少到五分之一，那不是合股。"""
    assert vintages.share_note(25900, 5180, 1.0, 5.0) == "ADR 折算比例从 1 改成了 5"
    assert vintages.share_note(25900, 5180, None, 5.0) == "像是 5 合 1，也可能是 ADR 折算比例改过"
    assert vintages.share_note(100, 1000, None, 1.0) == vintages.share_note(100, 1000) == "像是 1 拆 10"
    old = val("2026-03-31", 100.0, shares=25900.0, adr_multiple=1.0)
    new = val("2026-06-30", 500.0, shares=5180.0, adr_multiple=5.0)
    for out in (compare(tmp_path, old, new), trend(tmp_path, old, new)):
        assert "ADR 折算比例从 1 改成了 5" in out and "像是" not in out


def compare(tmp_path, old, new):
    for n, v in (("o", old), ("n", new)):
        (tmp_path / f"{n}.json").write_text(json.dumps(v), encoding="utf-8")
    return run("compare.py", tmp_path / "o.json", tmp_path / "n.json", root=tmp_path)


def test_compare_lists_every_assumption_that_moves_the_price(tmp_path):
    old, new = val("2026-03-31", 100.0), val("2026-06-30", 110.0, judge="openai:gpt", net_cash=-500.0)
    new["scenarios"]["base"]["assumptions"].update(m1=30, margins=[0.2] * 9 + [0.25])
    out = compare(tmp_path, old, new)
    assert "20→30" in out and "20.0%→25.0%" in out and "净现金 $M：10 → -500" in out
    assert "来自不同的模型（cli:opus → openai:gpt）" in out


def test_compare_uses_the_quarter_already_announced(tmp_path):
    """业绩已出、10-Q 未交：report_end 还是旧季度，窗口却已经前滚，不是口径分裂。"""
    old = val("2026-06-30", 100.0)
    new = val("2026-06-30", 110.0, vintage={"vintage_end": "2026-09-30"}, fwd_label="NTM+1")
    out = compare(tmp_path, old, new)
    assert "口径分裂" not in out and "前瞻窗口随报告期滚动" in out


def test_compare_survives_a_method_that_does_not_apply(tmp_path):
    old, new = val("2026-03-31", 100.0), val("2026-06-30", 110.0)
    new["scenarios"]["base"]["sotp_ps"] = None
    assert "SOTP 100→n.m." in compare(tmp_path, old, new)


def test_broken_archive_is_kept_aside(tmp_path):
    f = vintages.record(val("2026-06-30", 100.0), gate_clean=True, root=tmp_path)
    f.write_text('{"samples": [', encoding="utf-8")
    vintages.record(val("2026-06-30", 101.0), gate_clean=True, root=tmp_path)
    kept = list(f.parent.glob("*.broken-*"))
    assert [k.read_text(encoding="utf-8") for k in kept] == ['{"samples": [']
    assert len(vintages.load("TT", root=tmp_path)[0]["samples"]) == 1


def test_eps_override_follows_its_fiscal_year():
    """按「本财年」填的数，过了财年末会套到下一年头上；按财年写的不会。"""
    ov = {"eps_FY2026": 9.06, "eps_FY2026_note": "剔一次性"}
    assert ref_table.eps_override(ov, "fy1", "FY2026(至2026-12)") == (9.06, "剔一次性")
    assert ref_table.eps_override(ov, "fy1", "FY2027(至2027-12)") == (None, "")
    got, note = ref_table.eps_override({"eps_fy1": 9}, "fy1", "FY2026(至2026-12)")
    assert got == 9.0 and "eps_FY2026" in note
