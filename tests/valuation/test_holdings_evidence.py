# -*- coding: utf-8 -*-
"""战略持股金额的出处核对（valuation/holdings_evidence.py + 引擎接线）。

回归对象：`carrying_value_musd` 直接加进 DCF 与 SOTP，此前只有合计上限一道核对，上限以内的
错数拦不住。下面的财报句子照抄自真实 10-Q（AMZN / NVDA / TSLA / MSFT 2026）。
"""
import json
import subprocess
import sys

import openpyxl
import pytest

from app.services.valuation_checks import _validate_judgment
from tests.valuation.test_note_global_warnings import _std_cfg
from tests.valuation.test_prompt_contract import _mk
from tests.valuation.test_strategic_holdings import (BUILD, ENGINE, ENV, PROMPT, ROOT, _hold_facts,
                                                     _item, value_fn)
from valuation.holdings_evidence import (check_amount, check_holding, component_error,
                                         listing_from_levels,
                                         find_in_text, table_multiplier)

KEYS = ("inv_nonmarketable_equity_instant", "inv_equity_method_instant")
MM = "CONSOLIDATED BALANCE SHEETS (in millions) (unaudited) "
AMZN = MM + ("equity investments not accounted for using the equity-method, which primarily relate to "
             "nonvoting preferred stock in Anthropic and preferred stock in OpenAI, had a carrying value "
             "of $ 16.2 billion and $ 143.7 billion, with adjustments for observable changes in prices")
TSLA = MM + ("Commercial paper 6,623 — 6,623 — 5,617 — 5,617 — SpaceX equity investment (1) 2,865 2,865 "
             "— — — — — — Certificates of deposit and time deposits 12,141")
NVDA = MM + ("Non-marketable Equity Securities Our investments are recorded under the measurement "
             "alternative. Balance at beginning of period $ 34,100 $ 3,400 Net additions 26,400 504 330 "
             + "Adjustments related to observable price changes 12 9 " * 5
             + "Reclassification (2) ( 12,323 ) ( 5 ) Impairments ( 121 ) "
               "Balance at end of period $ 47,898 $ 3,799 $ 47,898 $ 3,799")
MSFT_OP = MM + "Operating income increased $12.4 billion or 28%. Cost of revenue increased $17.7 billion"


# ======================= 原文里找金额 =======================

@pytest.mark.parametrize("value,text", [(143700, AMZN), (2865, TSLA), (47898, NVDA)])
def test_real_amounts_are_found(value, text):
    assert find_in_text(value, text)


@pytest.mark.parametrize("value,text", [
    (134700, AMZN),         # 数字抄反
    (1437000, AMZN),        # 差 10 倍
    (143.7, AMZN),          # billion 当成 million
    (2856, TSLA),
    (865, TSLA),            # 「2,865」截一段不算
    (286, TSLA),
])
def test_wrong_amounts_are_not_found(value, text):
    assert find_in_text(value, text) is None


@pytest.mark.parametrize("value,text", [
    (500, "purchased 500 shares of preferred stock in an investment"),
    (365, "available-for-sale debt securities maturing within 365 days"),
    (815, "warrants are accounted for under ASC 815 and strategic investments"),
    (321, "equity investments measured under Topic 321 at fair value"),
    (500, "marketable equity securities that track the S&P 500 index"),
    (100, "a 100 basis point change in rates on our private investments"),
])
def test_counts_and_references_are_not_amounts(value, text):
    assert find_in_text(value, MM + text) is None


def test_dollar_amount_followed_by_the_next_row_label():
    """表格压成一行：3,799 后面的 Shares 是下一行的行名，不是「3,799 股」。"""
    assert find_in_text(3799, MM + "Non-marketable equity investments $ 3,799 Shares issued 120 $ 45")


def test_amount_without_investment_words_nearby_does_not_count():
    """同一个 $12.4B，说的是营业利润增加额，不能拿来证明一笔持股。"""
    assert find_in_text(12400, MSFT_OP) is None
    assert find_in_text(12400, MM + "equity investments measured using the equity method were "
                                    "$ 12.4 billion and $ 12.0 billion, respectively")


def test_thousands_filer_does_not_prove_millions():
    """千美元申报的公司，表里的 2,865 是 $2.9M。看不出单位时不认裸数。"""
    body = "SpaceX equity investment (1) 2,865 2,865 — —"
    assert table_multiplier("(in thousands) " + body) == 1e3
    assert find_in_text(2865, "(in thousands) " + body) is None
    assert find_in_text(2.865, "(in thousands) " + body)
    assert table_multiplier(body) is None and find_in_text(2865, body) is None


def test_rounded_amount_matches_only_within_its_precision_and_one_percent():
    t = "our equity method investments were $ 3.9 billion"
    assert find_in_text(3878, t) and find_in_text(3900, t)
    assert find_in_text(3840, t) is None                       # 超出 3.9 的舍入范围
    assert find_in_text(2300, "equity method investments were $ 2 billion") is None   # 约数太粗
    assert find_in_text(2000, "equity method investments were $ 2 billion")


def test_foreign_currency_text_is_compared_after_fx():
    t = "(in millions) equity investments 100,000"
    assert find_in_text(3072.2, t, fx=0.030722)
    assert find_in_text(3150, t, fx=0.030722) is None


def test_unconverted_local_currency_is_not_proof():
    """忘了换算的本币数和原文一模一样——除非原文写明是美元，否则不认。"""
    t = "(in millions) equity investments 100,000"
    assert find_in_text(100000, t, fx=0.030722) is None
    assert find_in_text(5000, "equity investments of US$5.0 billion", fx=0.030722)
    assert find_in_text(5000, "equity investments of NT$5.0 billion", fx=0.030722) is None


def test_years_are_not_amounts():
    t = "(in millions) equity investments as of September 30, 2026 and 2025 were"
    assert find_in_text(2026, t) is None and find_in_text(2025, t) is None


@pytest.mark.parametrize("head", [
    "(Millions of dollars)", "($ in millions)",
    "(in millions, except number of shares, which are reflected in thousands)"])
def test_unit_heading_variants(head):
    assert find_in_text(2865, head + " SpaceX equity investment 2,865")


def test_newest_filing_is_cited_and_older_only_match_is_marked():
    t = {"X_10-K_2025-12-31.htm": MM + "equity investments 2,865 7,777",
         "X_10-Q_2026-09-30.htm": MM + "equity investments 2,865"}
    r = check_holding(_item(carrying_value_musd=2865), {}, KEYS, t)
    assert r["ok"] and not r["older"] and "10-Q" in r["detail"]
    r = check_holding(_item(carrying_value_musd=7777), {}, KEYS, t)
    assert r["ok"] and r["older"] and "10-K" in r["detail"]
    v, d, w = value_fn([_item()], 400.0, 100.0, evidence=[dict(OK, older=True)])
    assert v == pytest.approx(200.1) and any(lv == "yellow" and "较早的财报" in m for lv, m in w)


# ======================= XBRL 优先，往期数不认 =======================

FACTS = {"inv_nonmarketable_equity_instant": {"2026-06-30": 20_076e6, "2026-09-30": 21_077e6}}


def test_latest_xbrl_value_is_enough():
    r = check_amount(21077, FACTS, KEYS, {})
    assert r["ok"] and r["where"] == "xbrl" and "2026-09-30" in r["detail"]


def test_prior_period_xbrl_value_is_rejected_even_if_text_shows_it():
    """比较栏里的上期数在原文里也找得到——对上往期 XBRL 就是抄错列。"""
    t = {"10-Q": MM + "Non-marketable equity investments under measurement alternative 21,077 20,076"}
    r = check_amount(20076, FACTS, KEYS, t)
    assert not r["ok"] and "2026-06-30" in r["detail"] and "不是最新一期" in r["detail"]


# ======================= 拆项 =======================

L12 = {"10-Q": MM + ("Publicly-held equity securities Level 1 38,372 Publicly-held equity securities "
                     "Level 2 10,516 Non-marketable securities 65,528 measurement alternative 61,650")}


def test_components_each_need_a_source():
    ok = check_holding(_item(carrying_value_musd=48888, carrying_components_musd=[38372, 10516]),
                       {}, KEYS, L12)
    assert ok["ok"] and "38,372" in ok["detail"]
    assert check_holding(_item(carrying_value_musd=3878, carrying_components_musd=[65528, -61650]),
                         {}, KEYS, L12)["ok"]
    assert not check_holding(_item(carrying_value_musd=48888), {}, KEYS, L12)["ok"]
    bad = check_holding(_item(carrying_value_musd=48888, carrying_components_musd=[38000, 10888]),
                        {}, KEYS, L12)
    assert not bad["ok"] and "38,000" in bad["detail"]


@pytest.mark.parametrize("parts,ok", [
    (None, True), ([200, 100], True), ([400, -100], True),
    ([300], False), ([200, 101.5], False), ([100, "200"], False), ([300, 0], False),
    ([50] * 6, True), ([300 / 7] * 7, False), ("200+100", False)])
def test_component_shape(parts, ok):
    it = _item(carrying_components_musd=parts)
    assert (component_error(it) is None) is ok
    d = _mk(strategic_holdings=[it], strategic_holdings_note="10-Q Note 4")
    if ok:
        _validate_judgment(d, "standard")
    else:
        with pytest.raises(ValueError, match="carrying_components_musd"):
            _validate_judgment(d, "standard")


def test_post_period_amount_is_checked_against_text_only():
    it = _item(post_period_investment_musd=21300.0)
    t = {"10-Q": MM + "Subsequent to June 30, 2026, we invested an additional $21.3 billion in OpenAI"}
    f = {"inv_nonmarketable_equity_instant": {"2026-06-30": 300e6}}
    assert check_holding(it, f, KEYS, t)["post_ok"] is True
    assert check_holding(it, f, KEYS, {"10-Q": MM})["post_ok"] is False
    assert check_holding(_item(), f, KEYS, {"10-Q": MM})["post_ok"] is None


# ======================= strategic_holdings_value 怎么用核对结果 =======================

OK = dict(ok=True, detail="XBRL x", post_ok=None, post_detail=None)
MISS = dict(ok=False, detail="找不到", post_ok=None, post_detail=None)


def test_only_the_unsourced_item_is_dropped():
    items = [_item(), _item(name="编的", carrying_value_musd=90.0)]
    v, d, w = value_fn(items, 400.0, 100.0, evidence=[OK, MISS])
    assert v == pytest.approx(200.1) and d["status"] == "counted" and d["carrying_musd"] == 300.0
    assert d["items"][1]["counted"] is False and d["items"][1]["reason"] == "金额找不到出处"
    reds = [m for lv, m in w if lv == "red"]
    assert len(reds) == 1 and "编的 90M" in reds[0] and "X Labs" not in reds[0]


def test_all_unsourced_counts_nothing():
    v, d, w = value_fn([_item()], 400.0, 100.0, evidence=[MISS])
    assert v == 0.0 and d["status"] == "no_source" and [lv for lv, _ in w] == ["red"]
    assert '"no_source"' in BUILD.read_text(encoding="utf-8")       # 报告要有对应的中文说明


def test_item_already_in_net_cash_is_not_flagged():
    """本来就不加的项，金额对不上也不影响估值，不打旗。"""
    assert value_fn([_item(in_net_cash=True)], 400.0, 100.0, evidence=[MISS])[2] == []


def test_unsourced_post_period_part_is_dropped_but_carrying_value_stays():
    it = _item(post_period_investment_musd=100.0)
    v, d, w = value_fn([it], 400.0, 100.0, ppce_out=100.0, evidence=[dict(OK, post_ok=False)])
    assert v == pytest.approx(200.1) and d["post_period_counted"] is False
    assert any(lv == "yellow" and "期后追加投资的金额" in m for lv, m in w)
    assert value_fn([it], 400.0, 100.0, ppce_out=100.0, evidence=[dict(OK, post_ok=True)])[0] > v


# ======================= 引擎与抽取脚本全链 =======================

def _engine(tmp_path, holdings, texts, tag):
    """texts：dict 写成文件；str 原样写（坏文件）；None 不传第六个参数。"""
    p = {k: tmp_path / f"{k}_{tag}.json" for k in ("c", "f", "o", "s", "t")}
    p["c"].write_text(json.dumps(_std_cfg(strategic_holdings=holdings)), encoding="utf-8")
    p["f"].write_text(json.dumps(_hold_facts()), encoding="utf-8")
    p["s"].write_text("{}", encoding="utf-8")
    (tmp_path / "m.csv").write_text("", encoding="utf-8")
    argv = [p["c"], p["f"], p["o"], tmp_path / "m.csv", p["s"]]
    if texts is not None:
        p["t"].write_text(texts if isinstance(texts, str) else json.dumps(texts), encoding="utf-8")
        argv.append(p["t"])
    r = subprocess.run([sys.executable, str(ENGINE), *map(str, argv)], capture_output=True, text=True,
                       encoding="utf-8", errors="replace", env=ENV)
    assert r.returncode == 0, r.stdout + r.stderr
    return json.loads(p["o"].read_text(encoding="utf-8"))


def test_engine_end_to_end(tmp_path):
    good = {"10-Q": MM + "X Labs preferred stock 300 —"}
    base = _engine(tmp_path, [_item()], None, "old")
    ok = _engine(tmp_path, [_item()], good, "ok")
    sh = ok["meta"]["strategic_holdings"]
    assert sh["status"] == "counted" and "10-Q" in sh["items"][0]["evidence"]
    # 核对通过不改任何估值数
    assert {k: v["blend"] for k, v in ok["scenarios"].items()} == \
           {k: v["blend"] for k, v in base["scenarios"].items()}
    assert "evidence" not in base["meta"]["strategic_holdings"]["items"][0]

    bad = _engine(tmp_path, [_item(carrying_value_musd=310.0)], good, "bad")
    assert bad["meta"]["strategic_holdings"]["status"] == "no_source"

    x = tmp_path / "r.xlsx"
    subprocess.run([sys.executable, str(BUILD), str(tmp_path / "o_ok.json"), str(x)], check=True, env=ENV,
                   capture_output=True)
    cells = [c.value for row in openpyxl.load_workbook(x)["出处"].iter_rows() for c in row]
    assert any("核对：10-Q" in str(c) for c in cells)
    assert any(lv == "red" and "找不到出处" in m for lv, m in bad["warnings_global"])


@pytest.mark.parametrize("broken", ["not json", "{}", "[]"])
def test_unreadable_text_file_says_so_instead_of_pretending(tmp_path, broken):
    out = _engine(tmp_path, [_item()], broken, "broken")
    assert out["meta"]["strategic_holdings"]["status"] == "counted"
    assert any(lv == "yellow" and "没有核对出处" in m for lv, m in out["warnings_global"])


def test_extract_sections_writes_full_text(tmp_path):
    h = tmp_path / "X_10-Q.htm"
    h.write_text("<html><body><p>" + "filler " * 900 + "</p><p>SpaceX equity investment 2,865</p></body></html>",
                 encoding="utf-8")
    script = str(ROOT / "valuation" / "extract_sections.py")

    def run(*a):
        r = subprocess.run([sys.executable, script, *map(str, a)], capture_output=True, text=True,
                           encoding="utf-8", errors="replace", env=ENV)
        assert r.returncode == 0, r.stderr
    run("--text-out", tmp_path / "t.json", tmp_path / "s.json", h)
    run(tmp_path / "s2.json", h)
    assert "SpaceX equity investment 2,865" in json.loads((tmp_path / "t.json").read_text("utf-8"))["X_10-Q.htm"]
    assert (tmp_path / "s.json").read_bytes() == (tmp_path / "s2.json").read_bytes()


def test_service_and_prompt_are_wired():
    svc = (ROOT / "app" / "services" / "valuation_service.py").read_text(encoding="utf-8")
    assert svc.count('wd / "filings_text.json"') == 3      # 抽取时写、并入期后 8-K、交给引擎      # 抽取时写、引擎时读
    assert '"carrying_components_musd"' in PROMPT


# ---- 上市状态（2026-12-17）：折价按财报的公允价值层级，不按判断层的说法 ----
# TSLA 10-Q 2026-09-30 原文：SpaceX 已 IPO，列在 Level I；判断层标了 private
TSLA_LEVELS = (
    "as follows (in millions): September 30, 2026 December 31, 2025 Fair Value Level I Level II "
    "Level III Fair Value Level I Level II Level III U.S. government securities $ 8,826 $ — "
    "$ 8,826 $ — $ 7,321 $ — $ 7,321 $ — Commercial paper 6,623 — 6,623 — 5,617 — 5,617 — "
    "SpaceX equity investment (1) 2,865 2,865 — — — — — — Certificates of deposit 12,145 — "
    "12,145 — 14,600 — 14,600 — ")
# TSM 20-F 的列序：合计在最后，空格用连字符（数字改成百万表）
TSM_LEVELS = (
    "(In Millions) Level 1 Level 2 Level 3 Total Financial assets at FVTPL Convertible preferred "
    "stocks $ - $ - $ 13,608.8 $ 13,608.8 Mutual funds - - 1,297.5 1,297.5 Equity instruments "
    "Non-publicly traded equity investments - - 8,797.2 8,797.2 Publicly traded stocks 3,956.1 "
    "- - 3,956.1 Notes and accounts receivable, net - 6,000.0 - 6,000.0 ")


@pytest.mark.parametrize("value,text,kind", [
    (2865, TSLA_LEVELS, "public"),
    (8797.2, TSM_LEVELS, "private"),
    (13608.8, TSM_LEVELS, "private"),
    (3956.1, TSM_LEVELS, "public"),
    (8826, TSLA_LEVELS, None),          # 国债：行名不是投资类
    (6000, TSM_LEVELS, None),           # Level 2 不判
    (1297.5, TSM_LEVELS, None),         # 基金：行名不能借上一行的 preferred stocks
    (2865, TSLA_LEVELS.replace("Level I Level II Level III", ""), None),    # 没有层级表头
    (2865, TSLA_LEVELS.replace("2,865 2,865 —", "2,865 1,865 1,000"), None),  # 跨两层
])
def test_listing_from_fair_value_levels(value, text, kind):
    got = listing_from_levels(value, text)
    assert (got and got[0]) == kind


def test_listing_uses_only_the_newest_filing():
    item = {"carrying_value_musd": 2865, "kind": "private"}
    old = TSLA_LEVELS
    new = "(in millions) SpaceX equity investment 2,865 at period end."
    r = check_holding(item, {}, (), {"T_10-K_2025-12-31.htm": old, "T_10-Q_2026-09-30.htm": new})
    assert r["ok"] and r["listing"] is None
    r = check_holding(item, {}, (), {"T_10-Q_2026-09-30.htm": old})
    assert r["listing"] == "public" and "SpaceX" in r["listing_detail"]


def test_listing_skips_the_earnings_8k_even_though_it_is_newer():
    item = {"carrying_value_musd": 2865, "kind": "private"}
    r = check_holding(item, {}, (), {
        "T_10-Q_2026-09-30.htm": TSLA_LEVELS,
        "T_8-K_2027-01-27_ex_a.htm": "(in millions) SpaceX equity investment 2,865 gain"})
    assert r["listing"] == "public"


def test_listing_converts_local_currency():
    fx = 0.03125
    assert listing_from_levels(8797.2 * fx, TSM_LEVELS, fx)[0] == "private"
    assert listing_from_levels(8797.2, TSM_LEVELS, fx) is None


def test_engine_discounts_by_the_filing_not_by_the_declared_kind(tmp_path):
    h = _item(name="SpaceX", kind="private", carrying_value_musd=300, cost_basis_musd=200)
    text = {"T_10-Q_2026-09-30.htm": TSLA_LEVELS.replace("2,865 2,865", "300 300")}
    out = _engine(tmp_path, [h], text, "listed")
    sh = out["meta"]["strategic_holdings"]
    it = sh["items"][0]
    assert (it["kind"], it["declared_kind"], it["after_discount_musd"]) == ("public", "private", 300.0)
    assert sh["value_musd"] == pytest.approx(300 - 0.21 * 100, abs=0.1)
    w = [m for lv, m in out["warnings_global"] if lv == "yellow" and "上市状态" in m]
    assert len(w) == 1 and "SpaceX" in w[0]
    assert not [m for lv, m in out["warnings_global"] if lv == "red" and "战略持股" in m]
    # 申报对了就不出旗，明细里也没有 declared_kind
    out = _engine(tmp_path, [dict(h, kind="public")], text, "same")
    assert "declared_kind" not in out["meta"]["strategic_holdings"]["items"][0]
    assert not [m for _, m in out["warnings_global"] if "上市状态" in m]


def test_later_8k_does_not_make_the_current_report_look_old():
    t = {"X_10-Q_2026-09-30.htm": MM + "equity investments 2,865",
         "X_8-K_2026-12-04_post0": "Item 8.01 Other Events. Issued notes."}
    assert not check_holding(_item(carrying_value_musd=2865), {}, KEYS, t)["older"]
