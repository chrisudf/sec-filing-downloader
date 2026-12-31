# -*- coding: utf-8 -*-
"""重试后仍有红旗时，报告要自己写明没解决（2027-01-01）。

TSLA 2026-12-31：模型按红旗改了 bull 的假设，在 notes 里写「已回到 [5,90] 内」，引擎重算是 90.4。
模型看不到重算结果，这句话只能由程序说。"""
import json
import os
import subprocess
import sys

import pytest

from app.services import valuation_service as vs
from tests.valuation.test_note_global_warnings import BUILD, _run_engine, _std_cfg, _std_facts

CLAIM = "bull 的 DCF 已回到 [5,90] 内"
RED = "DCF 隐含股权价值为 TTM FCF 的 90.4 倍（界外 [5,90]）"


def _column_a(tmp_path, val):
    openpyxl = pytest.importorskip("openpyxl")
    (tmp_path / "v.json").write_text(json.dumps(val), encoding="utf-8")
    r = subprocess.run([sys.executable, str(BUILD), str(tmp_path / "v.json"), str(tmp_path / "r.xlsx")],
                       capture_output=True, text=True, encoding="utf-8", errors="replace",
                       env=dict(os.environ, PYTHONIOENCODING="utf-8"))
    assert r.returncode == 0, r.stdout + r.stderr
    ws = openpyxl.load_workbook(tmp_path / "r.xlsx")["摘要"]
    return [str(c.value) for c in ws["A"] if c.value]


@pytest.fixture(scope="module")
def val(tmp_path_factory):
    v = _run_engine(tmp_path_factory.mktemp("e"), _std_cfg(notes=[CLAIM, "第二条"]), _std_facts())
    v["warnings_global"] = []
    for sc in v["scenarios"].values():
        sc["warnings"] = [["yellow", "黄旗不算"]]
    return v


def test_remaining_red_is_stated_right_above_the_models_notes(tmp_path, val):
    val = json.loads(json.dumps(val))
    val["scenarios"]["bull"]["warnings"].append(["red", RED])
    val["warnings_global"] = [["red", "全局问题"]]
    col = _column_a(tmp_path, val)
    i = col.index(CLAIM)
    assert col[i - 1].startswith("⛔ 未解决的红旗 2 项（全局、bull）") and "不算数" in col[i - 1]
    assert col[i + 1] == "第二条"
    assert any(RED in x for x in col[:i - 1])


def test_nothing_is_added_without_a_red(tmp_path, val):
    col = _column_a(tmp_path, val)
    assert not any("未解决" in x for x in col)
    assert col[col.index(CLAIM) - 1].startswith("判断层注记")


def test_review_prompt_says_the_result_is_not_known_yet():
    p = vs._review_prompt("原提示", {"g": 1}, [f"[bull] {RED}", "[base] 另一项"])
    assert p.startswith("原提示") and '{"g": 1}' in p
    assert f"- [bull] {RED}\n- [base] 另一项" in p and "不要写红旗已解决" in p
