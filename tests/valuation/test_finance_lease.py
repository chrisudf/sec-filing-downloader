# -*- coding: utf-8 -*-
"""融资租赁负债：判断层看得到、引擎列出影响但不改目标价（2026-12-25 MSFT）。"""
import ast
from datetime import date
from pathlib import Path

import pytest

from app.services.valuation_prompt import _compact_facts

_SRC = (Path(__file__).resolve().parents[2] / "valuation" / "engine.py").read_text(encoding="utf-8")
_NS = {"date": date}
for _n in ast.parse(_SRC).body:
    if (isinstance(_n, ast.FunctionDef) and _n.name in ("_isnum", "finance_lease_check")
            or isinstance(_n, ast.Assign) and getattr(_n.targets[0], "id", "") in ("FL_GATE", "FL_MAX_LAG")):
        exec(ast.get_source_segment(_SRC, _n), _NS)
check = _NS["finance_lease_check"]
W = {"pe": 1, "dcf": 1, "sotp": 1}
MSFT = {"finance_lease_liability_instant": {"2026-06-30": 66594e6, "2026-09-30": 70973e6},
        "data_latest": "2026-09-30"}


def _run(facts=MSFT, mcap=3465285, flag=None, legs=("pe", "dcf")):
    return check(facts, 7446, mcap, flag, legs, W)


def test_flags_large_balance_with_per_share_effect():
    warns, diag = _run()
    assert diag == {"asof": "2026-09-30", "liability_musd": 70973, "per_share": 9.53,
                    "blend_per_share": 4.77, "in_net_cash": False}
    assert [lv for lv, _ in warns] == ["yellow"] and "9.5" in warns[0][1]


@pytest.mark.parametrize("legs,want", [(("pe",), 0.0), (("dcf",), 9.53), (("pe", "dcf", "sotp"), 6.35), ((), 0.0)])
def test_effect_follows_the_legs_in_the_blend(legs, want):
    assert _run(legs=legs)[1]["blend_per_share"] == want


def test_already_deducted_or_small_is_recorded_without_a_flag():
    warns, diag = _run(flag=True)
    assert not warns and diag["in_net_cash"] is True
    warns, diag = _run(mcap=70973 * 101)
    assert not warns and diag["liability_musd"] == 70973


def test_missing_or_stale_balance_is_not_guessed():
    assert _run({}) == ([], None)
    assert _run(dict(MSFT, data_latest="2028-01-01")) == ([], None)


def test_prompt_shows_the_balance():
    base = {k: {} for k in ("revenue_annual", "op_income_annual", "net_income_annual", "eps_diluted_annual",
                            "revenue_quarterly", "op_income_quarterly", "net_income_quarterly", "ttm")}
    assert "融资租赁负债(XBRL): 2026-09-30 70,973M" in _compact_facts(dict(base, **MSFT))
    assert "融资租赁负债" not in _compact_facts(base)
