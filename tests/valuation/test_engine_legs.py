# -*- coding: utf-8 -*-
"""哪几种方法进综合价、缺数据时表里写什么（standard 模式，引擎和 Excel 都走子进程）。"""
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from tests.valuation.test_note_global_warnings import _run_engine, _std_cfg, _std_facts
from tests.valuation.test_valuation_guards import _NS

VAL = Path(__file__).resolve().parents[2] / "valuation"
steady_thin_margin = _NS["steady_thin_margin"]


def years(*pct):
    return [(f"{2021 + i}-12-31", v / 100) for i, v in enumerate(pct)]


def workbook(tmp_path, verify=True):
    openpyxl = pytest.importorskip("openpyxl")
    for args in ([VAL / "build_report.py", tmp_path / "out.json", tmp_path / "r.xlsx"],
                 [VAL / "verify_report.py", tmp_path / "out.json", tmp_path / "r.xlsx"])[:1 + verify]:
        r = subprocess.run([sys.executable, *map(str, args)], capture_output=True, text=True,
                           encoding="utf-8", errors="replace",
                           env=dict(os.environ, PYTHONIOENCODING="utf-8"))
        assert r.returncode == 0, r.stdout + r.stderr
    return openpyxl.load_workbook(tmp_path / "r.xlsx")


# ---------------------------------------------------------------- 薄利公司的界线

@pytest.mark.parametrize("name, hist, want", [
    ("MCK 十年都在 1.5% 上下", years(0.77, 1.58, 1.27, 1.23, 1.54), 0.0127 / 2),
    ("有一年亏损", years(1.2, 1.3, -0.4, 1.1, 1.2), None),
    ("最差一年不到中位数的一半", years(1.5, 1.6, 0.6, 1.5, 1.6), None),
    ("正常利润率照旧按 2%", years(10, 11, 12, 11, 10), None),
    ("历史不到四年", years(1.2, 1.3, 1.2), None)])
def test_steady_thin_margin(name, hist, want):
    got = steady_thin_margin(hist, hist[-1][0])
    assert got == (None if want is None else pytest.approx(want)), name


def test_thin_margin_history_must_reach_the_last_fiscal_year():
    """伯克希尔的营业利润停在 2012 年：不能拿十几年前的利润率给今天放宽界线。"""
    hist = years(1.5, 1.5, 1.4, 1.5, 1.6)                 # 2021–2025
    assert steady_thin_margin(hist, "2025-12-31") and steady_thin_margin(hist, "2026-12-31") is None
    gap = [("2009-12-31", 0.015)] + hist[1:]              # 中间断了十几年
    assert steady_thin_margin(gap, "2025-12-31") is None


def test_preferred_dividends_come_out_of_eps(tmp_path):
    """ORCL 2026 年发了优先股。历史 PE 带按归普通股净利算，前瞻每股盈利也要扣。"""
    plain = _run_engine(tmp_path, _std_cfg(), _std_facts())
    out = _run_engine(tmp_path, _std_cfg(), dict(_std_facts(), preferred_dividends_ttm=12.3456e6))
    fwd = _std_cfg()["fwd_shares"]
    for sc in ("bear", "base", "bull"):
        a, b = plain["scenarios"][sc], out["scenarios"][sc]
        assert b["eps1"] == pytest.approx(a["eps1"] - 12.3456 / fwd, abs=0.011)
        assert b["pe_target"] < a["pe_target"] and b["dcf_ps"] == a["dcf_ps"]
    ws = workbook(tmp_path)["情景假设"]
    assert ws["B17"].value == 12.3456 and ws["C34"].value == "=(C33-$B$17)/$B$14"


def _thin(op=1.5, fcf=1.5):
    """营收 40 万、利润率 1.5% 的分销商。"""
    f = _std_facts()
    a = list(f["revenue_annual"])
    rev = 400_000e6
    f["ttm"] = {"revenue": {"value": rev}, "op_income": {"value": rev * op / 100},
                "net_income": {"value": rev * op / 125}, "cfo": {"value": rev * (fcf + 0.2) / 100},
                "capex": {"value": rev * 0.002}}
    f["revenue_annual"] = {k: rev for k in a}
    f["op_income_annual"] = {k: rev * op / 100 for k in a}
    f["cfo_annual"] = {k: rev * (fcf + 0.2) / 100 for k in a}
    f["capex_annual"] = {k: rev * 0.002 for k in a}
    return f


def _thin_cfg(**over):
    c = _std_cfg(price=700.0, mcap=87_500, shares=125.0, fwd_shares=122.0, adj_ni=4800.0,
                 net_cash=-2000.0, **over)
    for s in c["scenarios"].values():
        s.update(opm=0.015, margins=[0.014] * 10)
    return c


def test_steady_distributor_keeps_all_its_legs(tmp_path):
    """麦克森每股盈利三十多美元，照 2% 一刀切时 PE、DCF 两条腿都被剔掉。"""
    out = _run_engine(tmp_path, _thin_cfg(), _thin())
    b = out["scenarios"]["base"]
    assert b["blend_methods"] == ["pe", "dcf"]            # seg1_share 0.9：SOTP 本来就只作参考
    assert not any("n.m." in m for _, m in b["warnings"])
    assert out["meta"]["pe_opm_floor"] == 0.0075


def test_thin_margin_without_steady_history_is_still_dropped(tmp_path):
    f = _thin()
    f["op_income_annual"]["2023-12-31"] = -1e9
    f["cfo_annual"]["2023-12-31"] = 0
    b = _run_engine(tmp_path, _thin_cfg(), f)["scenarios"]["base"]
    assert b["blend_methods"] == ["dcf"]                  # 都不能用时留一条占位，并打红旗
    assert any(lv == "red" for lv, _ in b["warnings"])


# ---------------------------------------------------------------- SOTP 与倒挂

def test_sotp_leg_leaves_when_debt_exceeds_enterprise_value(tmp_path):
    """CHTR 的 bear：营业利润是正的，净负债却超过分部估值之和，SOTP 是 −178 美元，以前照样平均进去。"""
    out = _run_engine(tmp_path, _std_cfg(seg1_share=0.6, net_cash=-700.0), _std_facts())
    bear, base = out["scenarios"]["bear"], out["scenarios"]["base"]
    assert bear["sotp_ps"] < 0 and "sotp" not in bear["blend_methods"]
    assert any("SOTP 腿 n.m." in m and "净负债" in m for _, m in bear["warnings"])
    assert "sotp" in base["blend_methods"]
    workbook(tmp_path)


def test_inverted_blends_are_flagged_with_the_legs(tmp_path):
    """bear 的 PE 腿被剔后只剩 DCF，综合价高过 base：只提示，不打红旗也不改数。"""
    c = _std_cfg()
    c["scenarios"]["bear"].update(opm=0.01, pe=18, margins=[0.35] * 10)
    out = _run_engine(tmp_path, c, _std_facts())
    assert out["scenarios"]["bear"]["blend"] > out["scenarios"]["base"]["blend"]
    hit = [(lv, m) for lv, m in out["warnings_global"] if "倒挂" in m]
    assert len(hit) == 1 and hit[0][0] == "yellow" and "（DCF）" in hit[0][1]


# ---------------------------------------------------------------- 反向 DCF、缺失的历史

@pytest.mark.parametrize("mcap, bound, shown", [
    (2400, None, None), (900_000, "above", "高于 80%"), (100, "below", "低于 -20%")])
def test_reverse_dcf_says_when_the_answer_is_outside_its_range(tmp_path, mcap, bound, shown):
    out = _run_engine(tmp_path, _std_cfg(mcap=mcap), _std_facts())
    assert out["reverse_dcf_bound"] == bound
    cell = workbook(tmp_path, verify=False)["摘要"]["B18"].value
    assert cell.startswith("=IF($B$4=24.0,") and "改价后需重跑" in cell
    assert (shown or str(out["reverse_dcf"])) in cell


def test_missing_history_is_a_dash_not_zero(tmp_path):
    """资本开支没申报时写 0，自由现金流就成了经营现金流，读者看不出来。"""
    f = _std_facts()
    del f["capex_annual"]["2022-12-31"], f["op_income_quarterly"]["2026-03-31"]
    out = _run_engine(tmp_path, _std_cfg(), f)
    i = [k[:4] for k in sorted(f["revenue_annual"])][-len(out["history"]["annual"]["labels"]):].index("2022")
    assert out["history"]["annual"]["capex"][i] is None
    wb = workbook(tmp_path)
    ws, col = wb["历史数据"], "BCDEFGHIJ"[i]
    assert ws[f"{col}9"].value == "-"
    assert ws[f"{col}10"].value == f'=IF(COUNT({col}8,{col}9)=2,{col}8-{col}9,"-")'


# ---------------------------------------------------------------- 工作簿里的文字

def test_workbook_text_from_the_model_stays_text(tmp_path):
    """判断层写的「=…」会被 Excel 当公式，控制字符会让文件存不下来（以前整次估值白跑）。"""
    c = _std_cfg(adj_note="=SUM(A1) 剔除一次性\x0b项目", notes="整段写的注记")
    c["rationale"].update(dcf_margin="=终值依据", sotp="可比公司 X", tax="按 13% 指引")
    c["fwd_shares"] = 103.0
    _run_engine(tmp_path, c, _std_facts())
    wb = workbook(tmp_path)
    ws = wb["情景假设"]
    assert ws["E22"].value == " =SUM(A1) 剔除一次性项目" and ws["E22"].data_type == "s"
    assert ws["E6"].value == "按 13% 指引" and "多 3.0%" in ws["E14"].value
    assert wb["DCF"]["A51"].value == "FCF 利润率依据： =终值依据"
    assert wb["SOTP"]["A20"].value.endswith("可比公司 X")
    assert "整段写的注记" in [r[0].value for r in wb["摘要"].iter_rows(max_col=1)]


def test_verify_catches_a_small_mismatch(tmp_path):
    """以前容差固定在一美元上下，二十几美元的股票差 2% 也报「全部一致」。"""
    _run_engine(tmp_path, _std_cfg(), _std_facts())
    workbook(tmp_path)
    d = json.loads((tmp_path / "out.json").read_text(encoding="utf-8"))
    d["scenarios"]["base"]["blend"] += 0.4
    (tmp_path / "out.json").write_text(json.dumps(d), encoding="utf-8")
    r = subprocess.run([sys.executable, str(VAL / "verify_report.py"), str(tmp_path / "out.json"),
                        str(tmp_path / "r.xlsx")], capture_output=True, text=True, encoding="utf-8",
                       env=dict(os.environ, PYTHONIOENCODING="utf-8"))
    assert r.returncode == 1 and "1 项不一致" in r.stdout


# ---------------------------------------------------------------- 重算留档

def test_replay_reports_changes_and_unreadable_runs(tmp_path):
    for name in ("same", "moved", "broken"):
        (tmp_path / name).mkdir()
        _run_engine(tmp_path / name, _std_cfg(), _std_facts())
        os.replace(tmp_path / name / "out.json", tmp_path / name / "valuation.json")
    f = tmp_path / "moved" / "valuation.json"
    d = json.loads(f.read_text(encoding="utf-8"))
    d["scenarios"]["base"]["blend"] = 10.0
    f.write_text(json.dumps(d), encoding="utf-8")
    (tmp_path / "broken" / "facts.json").write_text("{}", encoding="utf-8")
    r = subprocess.run([sys.executable, str(VAL / "replay.py"),
                        *(str(tmp_path / n) for n in ("same", "moved", "broken"))],
                       capture_output=True, text=True, encoding="utf-8",
                       env=dict(os.environ, PYTHONIOENCODING="utf-8"))
    legacy = subprocess.run(r.args, capture_output=True, env=dict(os.environ, PYTHONIOENCODING="cp1252"))
    assert legacy.returncode == 1 and "✗ broken" in legacy.stdout.decode("utf-8")   # 存进文件时的编码
    lines = r.stdout.splitlines()
    assert lines[0].startswith("= same")
    assert lines[1].startswith("≠ moved") and lines[2].strip().startswith("base")
    assert any(ln.startswith("✗ broken") for ln in lines)
    assert r.returncode == 1 and "1 份算不出来" in lines[-1]
