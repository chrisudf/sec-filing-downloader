# -*- coding: utf-8 -*-
"""摘录抽取的通道与配额规则。

起因（AMZN 2026-08-31）：post_period_capital_events 是必填字段，但此前没有任何
关键词专门抓期后事项，只能靠别的命中窗口顺带扫到。实测摘录正好断在
    "...$13.7 billion invested in Q2 2026. Subsequent to June 30, 20"
金额落在 CTX_AFTER=900 之外，判断层拿不到原文明写的 $21.3B / $25.0B，
只能抓它能看见的最后一个数字。**判断层没错，它的输入被截断了。**
"""
import ast
import re
from pathlib import Path

import pytest
from bs4 import BeautifulSoup

# extract_sections.py 是模块级脚本（import 即读 sys.argv 并写文件），不能直接
# import——按 test_pure.py 的手法从生产源码逐字抽函数 + 它依赖的模块级常量。
_SRC = (Path(__file__).resolve().parents[2] / "valuation"
        / "extract_sections.py").read_text(encoding="utf-8")
_TREE = ast.parse(_SRC)
_NEEDED = {"KEYWORDS", "KEYWORDS_RISK", "KEYWORDS_SUBSEQ", "CTX_BEFORE", "CTX_AFTER",
           "MAX_HITS", "MAX_TOTAL", "CTX_AFTER_SUBSEQ", "SUBSEQ_RESERVE", "RISK_RESERVE",
           "FACT_MIN", "OTHER_INFO_MAX", "_SENT_MIN", "OTHER_INFO_MIN", "_OTHER_INFO_HEAD",
           "_OTHER_INFO_END", "_OTHER_INFO_SPAN", "_INSIDER_PLAN", "_INSIDER_PLAN_LOOSE",
           "_DEAL", "SEGMENT_MAX", "SEGMENT_TABLES", "_SEG_PROFIT", "_SEG_NOT_PROFIT",
           "LEASE_HITS", "_LEASE_FUTURE", "_LEASE_AMOUNT", "FRESH_MIN", "_SUBSEQ_DATED",
           "INCOME_HITS", "_REV_ROW", "_AMOUNT", "_CUMULATIVE", "HOLDING_MAX", "HOLDING_SENT",
           "_HOLD_INVEST", "_HOLD_KIND", "_HOLD_AMOUNT", "_HOLD_LISTED", "_HOLD_NOT"}
_SEGS = []
for _n in _TREE.body:
    if isinstance(_n, ast.Assign) and any(
            isinstance(t, ast.Name) and t.id in _NEEDED for t in _n.targets):
        _SEGS.append(ast.get_source_segment(_SRC, _n))
    elif isinstance(_n, ast.Assign) and isinstance(_n.targets[0], ast.Tuple) and any(
            isinstance(e, ast.Name) and e.id in _NEEDED for e in _n.targets[0].elts):
        _SEGS.append(ast.get_source_segment(_SRC, _n))
    elif isinstance(_n, ast.FunctionDef) and _n.name in (
            "collect_hits", "html_to_text", "other_information", "_is_insider_plan",
            "segment_tables", "future_leases", "_find", "_fresh", "income_rows",
            "holding_notes", "newest_periodic"):
        _SEGS.append(ast.get_source_segment(_SRC, _n))
_NS = {"re": re, "BeautifulSoup": BeautifulSoup}
exec("\n".join(_SEGS), _NS)
collect_hits = _NS["collect_hits"]
html_to_text = _NS["html_to_text"]
SUBSEQ_RESERVE, RISK_RESERVE = _NS["SUBSEQ_RESERVE"], _NS["RISK_RESERVE"]
CTX_AFTER, CTX_AFTER_SUBSEQ = _NS["CTX_AFTER"], _NS["CTX_AFTER_SUBSEQ"]
MAX_TOTAL, FACT_MIN = _NS["MAX_TOTAL"], _NS["FACT_MIN"]


AMZN_REAL = (
    "x" * 400 + "prices for our debt as of those dates. 17 Table of Contents "
    "Subsequent to June 30, 2026, we issued $ 25.0 billion of U.S. Dollar-denominated "
    "Notes for general corporate purposes with maturities between 2029 and 2066, "
    + "y" * 600 + " and the amounts are disclosed above. " + "z" * 400)


def _channels(hits):
    out = {}
    for h in hits:
        out.setdefault(h["channel"], []).append(h)
    return out


def test_subsequent_channel_captures_amount_beyond_old_window():
    """核心回归：金额距关键词 >900 字符也要抓到（旧 CTX_AFTER 会截掉）。"""
    hits, _ = collect_hits(AMZN_REAL, 40_000)
    subs = _channels(hits).get("subsequent") or []
    assert subs, "期后段落必须被 subsequent 通道抓到"
    assert "25.0 billion" in subs[0]["text"]


def test_subsequent_window_is_wider_than_fact():
    assert CTX_AFTER_SUBSEQ > CTX_AFTER


def test_subsequent_runs_first():
    """它是必填字段的唯一来源，被 fact/risk 挤掉等于那个字段没数据。"""
    text = AMZN_REAL + " effective tax rate " + "a" * 2000 + " impairment " + "b" * 2000
    hits, _ = collect_hits(text, 40_000)
    assert hits[0]["channel"] == "subsequent"


def test_all_three_channels_survive_tight_budget():
    """AMZN 实测：加了 subsequent 之后 fact 把 per_file 吃满，risk 掉到 0 条。
    静默吃掉一整个通道，正是这一系列 PR 在修的毛病。"""
    # 夹具要点：fact 内容必须**真的填得满**预算，否则 risk 无论有没有预留都能跑，
    # 测不出区别（变异「去掉 risk 预留」首轮就是这样逃掉的）。每段填充还要各不
    # 相同——去重按 snippet 前 200 字符比对，重复填充会被当成同一条吞掉。
    blob = AMZN_REAL
    for j, kw in enumerate(["effective tax rate", "reportable segments",
                            "capital expenditures", "guidance", "one-time"]):
        for k in range(3):
            blob += " %s " % kw + ("%d%d" % (j, k)) * 700
    for k in range(3):
        blob += " going concern " + ("R%d" % k) * 700
    hits, _ = collect_hits(blob, 12_000)
    ch = _channels(hits)
    assert set(ch) == {"subsequent", "fact", "risk"}, f"通道被饿死: {sorted(ch)}"


def test_subsequent_reserve_does_not_starve_fact():
    """反向：某份财报里 Subsequent to 满天飞时，不能把 fact 通道吃光。"""
    # 每段填充必须不同：去重按 snippet 前 200 字符比对，而第 2/3 条命中的前 150
    # 字符都是紧邻的填充字符——用同一个字符会被误判成重复吞掉，于是 subsequent
    # 永远吃不满预留，变异「不设上限」「full 不重置」双双逃掉。
    text = "".join("Subsequent to June 30, 2026, event %d. " % i + ("E%d" % i) * 1500
                   for i in range(6)) + " effective tax rate " + "f" * 1200
    hits, used = collect_hits(text, 20_000)
    ch = _channels(hits)
    sub_chars = sum(len(h["text"]) for h in ch.get("subsequent", []))
    assert sub_chars <= SUBSEQ_RESERVE
    assert "fact" in ch, "subsequent 用满预留后 fact 必须还能跑"


def test_budget_respected_overall():
    text = AMZN_REAL + (" effective tax rate " + "f" * 1000) * 50
    _, used = collect_hits(text, 8_000)
    assert used <= 8_000


def test_no_subsequent_section_is_fine():
    """AAPL 实测：财报里确实没有 Subsequent 段落 —— 不该硬造，0 条是正确输出。"""
    hits, _ = collect_hits(" effective tax rate " + "f" * 900, 40_000)
    assert "subsequent" not in _channels(hits)


def test_dedup_keeps_distinct_events():
    """AMZN 的两条期后事项相隔上千字符，不能被去重规则误判成同一条。"""
    text = ("Subsequent to June 30, 2026, we invested $ 21.3 billion in OpenAI. "
            + "p" * 2500
            + " Subsequent to June 30, 2026, we issued $ 25.0 billion of Notes. "
            + "q" * 2500)
    hits, _ = collect_hits(text, 40_000)
    subs = _channels(hits)["subsequent"]
    joined = " ".join(h["text"] for h in subs)
    assert "21.3 billion" in joined and "25.0 billion" in joined


# ---- 多文件预算不变量（运行期复现：7/9/10 文件时 fact=0）----

def _boilerplate_10q():
    """复现形态：两条 "Subsequent to" 模板文（各 ~1.5k 字符窗口）在前，
    流动性/税率/减值内容在后。填充各不相同——去重按前 200 字符比对。"""
    t = ""
    for i in range(2):
        t += (" Subsequent to June 30, 2026, boilerplate item %d. " % i
              + ("S%d" % i) * 700)
    t += " Cash, cash equivalents, and marketable securities were " + "c" * 1100
    t += " effective tax rate of 15%. " + "e" * 1100
    t += " impairment charges were immaterial. " + "r" * 1100
    return t


@pytest.mark.parametrize("nfiles", [2, 7, 9, 10])
def test_fact_survives_any_file_count(nfiles):
    """不变量：每个通道的预留在任意文件数下都要兑现。修前 file_total 累计制下
    subsequent 只被 SUBSEQ_RESERVE 封顶，>=7 文件（per_file<=6428）时两条模板
    期后文就把 fact 的上限垫掉——流动性/现金通道整个饿死（fact=0）。"""
    per_file = MAX_TOTAL // nfiles
    hits, used = collect_hits(_boilerplate_10q(), per_file)
    ch = _channels(hits)
    assert "fact" in ch, f"nfiles={nfiles}: fact 通道被 subsequent 吃光"
    assert "risk" in ch, f"nfiles={nfiles}: risk 通道被饿死"
    assert used <= per_file


def test_subsequent_still_runs_when_budget_allows():
    """预算充足（2/7 文件）时 subsequent 不受新封顶影响；per_file 太小时
    它牺牲（0 条是合法输出——期后段落本就可能不存在），fact/risk 优先。"""
    for nfiles in (2, 7):
        hits, _ = collect_hits(_boilerplate_10q(), MAX_TOTAL // nfiles)
        assert "subsequent" in _channels(hits), f"nfiles={nfiles}"


# ---- ix:hidden / ix:header 标签汤剥离 ----

_IXBRL_10Q = """<html><body>
<div style="display:none"><ix:header><ix:hidden>
<ix:nonNumeric name="dei:AmendmentFlag" contextRef="c1">false</ix:nonNumeric>
</ix:hidden>
<ix:resources>
<xbrli:context id="c1"><xbrli:entity><xbrli:segment>
<xbrldi:explicitMember dimension="us-gaap:StatementBusinessSegmentsAxis"
>msft:ShareRepurchaseProgramMember</xbrldi:explicitMember>
</xbrli:segment></xbrli:entity>
<xbrli:period><xbrli:startDate>2026-04-01</xbrli:startDate>
<xbrli:endDate>2026-06-30</xbrli:endDate></xbrli:period>
</xbrli:context>
</ix:resources></ix:header></div>
<p>During the quarter, we repurchased 10.2 million shares under our share
repurchase program for $4.1 billion. Restructuring charges were immaterial.</p>
</body></html>"""


def test_ix_hidden_and_header_stripped():
    """实测（GOOG/MSFT/TSLA/TSM）：context 标签汤被 get_text 拍平后污染
    repurchase/restructuring 通道成纯 context-ref 堆。容器删掉、prose 保留。"""
    text = html_to_text(_IXBRL_10Q)
    assert "ShareRepurchaseProgramMember" not in text
    assert "2026-04-01" not in text and "AmendmentFlag" not in text
    assert "repurchased 10.2 million shares" in text
    assert "Restructuring charges" in text


def test_excerpt_is_prose_not_context_soup():
    hits, _ = collect_hits(html_to_text(_IXBRL_10Q), 40_000)
    rep = [h for h in hits if h["keyword"] == "repurchase"]
    assert rep, "正文里的 repurchase prose 必须仍被抓到"
    assert "msft:" not in rep[0]["text"]
    assert "$4.1 billion" in rep[0]["text"]


# ---- 未闭合 ix 容器的吞文护栏（0022 UV2）----

def test_unclosed_ix_hidden_does_not_swallow_document():
    """未闭合 <ix:hidden>：lxml 的容错解析会把其后**全部正文**嵌进该子树，
    decompose 连正文一起静默吞掉——SECTIONS 变空还不报错。摘除量过半即回退
    不摘除（宁要标签汤污染的假命中，不要整份财报消失）。"""
    prose = "Cash and marketable investments totaled $12.3 billion. " * 40
    html = f"<html><body><ix:hidden>ctx-junk<div>{prose}</div></body></html>"
    text = html_to_text(html)
    assert "marketable investments" in text


def test_unclosed_ix_header_does_not_swallow_document():
    prose = "capital expenditures were $2.1 billion in the quarter. " * 40
    html = f"<html><body><ix:header>meta<div>{prose}</div></body></html>"
    assert "capital expenditures" in html_to_text(html)


def test_wellformed_ix_hidden_still_stripped():
    """护栏不动合法路径：闭合的 ix 容器照常摘除，prose 保留。"""
    prose = "Real prose about the repurchase program. " * 40
    html = ("<html><body><ix:hidden>msft:Member 2026-04-01</ix:hidden>"
            f"<div>{prose}</div></body></html>")
    text = html_to_text(html)
    assert "msft:Member" not in text and "repurchase program" in text


# ---- other_info 通道（2026-12-17）----
other_information = _NS["other_information"]
# TSLA 10-Q 2026-09-30 Item 5 原文
TSLA_ITEM5 = (
    "Table of Contents Item 5. Other Information 41 Item 6. Exhibits 42 "
    "ITEM 4. MINE SAFETY DISCLOSURES Not applicable. ITEM 5. OTHER INFORMATION "
    "Rule 10b5-1 Trading Arrangements None of the Company’s directors or officers adopted , "
    "modified or terminated a Rule 10b5-1 trading arrangement or a non-Rule 10b5-1 trading "
    "arrangement during the Company’s fiscal quarter ended September 30, 2026, as such terms "
    "are defined under Item 408(a) of Regulation S-K. The Tesla board of directors has formed "
    "a special committee (the “Special Committee”) comprising disinterested directors to "
    "explore deepening Tesla’s relationship with SpaceX, which could be through certain "
    "arrangements including without limitation a business combination (a “Transaction”). "
    "ITEM 6. EXHIBITS See Index to Exhibits")


def test_other_information_reaches_the_judgment_layer():
    got = other_information(TSLA_ITEM5)
    assert got.startswith("The Tesla board") and "business combination" in got
    assert "10b5-1" not in got
    hits, n = collect_hits(TSLA_ITEM5, 22_500)
    assert hits[0]["channel"] == "other_info" and n >= len(got)


@pytest.mark.parametrize("body", [
    "None.",
    # 高管减持计划的例行披露：MSFT / RKLB / META 的真实句式
    "On June 1, 2026, Amy E. Hood adopted a Rule 10b5-1 trading plan to sell (i) up to 48,700 "
    "shares of our common stock. The plan will terminate on February 20, 2027, subject to early "
    "termination for certain specified events set forth in the plan. The actual number of shares "
    "that may be sold will be calculated as RSU vesting and satisfaction of tax withholding "
    "obligations occur.",
])
def test_routine_other_information_is_left_out(body):
    assert other_information(f"ITEM 5. OTHER INFORMATION {body} ITEM 6. EXHIBITS") == ""


@pytest.mark.parametrize("body", [
    # 增发和并购条款会用到「sell up to」「vest」，不能当减持计划滤掉
    "On May 1, 2026, we entered into a sales agreement with X Securities under which we may sell "
    "up to $500 million of our common stock from time to time through the agent.",
    "Under the merger agreement, each unvested award will vest at closing and holders will "
    "receive an aggregate number of shares equal to the exchange ratio of 0.5 per share.",
])
def test_deals_are_not_mistaken_for_insider_plans(body):
    assert other_information(f"ITEM 5. OTHER INFORMATION {body} ITEM 6. EXHIBITS") == body


def test_long_section_is_kept_and_the_real_section_beats_earlier_references():
    deal = "The Company entered into a merger agreement with X Corp. " * 300     # 约 17k 字符
    text = ("as discussed in Item 5. Other Information " + "see the liquidity discussion above. " * 50
            + f"ITEM 5. OTHER INFORMATION {deal}ITEM 6. EXHIBITS")
    assert other_information(text) == deal.strip()
    # 真正的那一节写 None 时，不能拿前面交叉引用后面的正文顶上
    text = ("as discussed in Item 5. Other Information " + "see the liquidity discussion above. " * 50
            + "ITEM 5. OTHER INFORMATION None. ITEM 6. EXHIBITS")
    assert other_information(text) == ""


def test_other_information_cross_reference_without_a_section_end_is_ignored():
    assert other_information("see Item 9B. Other Information " + "for details. " * 4_000) == ""


def test_other_information_does_not_displace_other_channels():
    """另加而不是占用预算：其余摘录必须和没有这一节时一模一样。"""
    body = " ".join(f"capital expenditures {i} " + "c" * 1_200 + " impairment " + "r" * 1_200
                    for i in range(30))
    plain, n0 = collect_hits(body, 15_000)
    event = ("ITEM 5. OTHER INFORMATION " + "The Company entered into a merger agreement with X. "
             * 100 + "ITEM 6. EXHIBITS")
    hits, n1 = collect_hits(body + event, 15_000)
    assert [h for h in hits if h["channel"] != "other_info"] == plain
    other = hits[0]["text"]
    assert other.endswith("已截断]") and n1 == n0 + len(other)
    assert len(other) < _NS["OTHER_INFO_MAX"] + 20


# ---------- segment 通道：靠 iXBRL 标签找分部利润表 ----------

def _ctx(i, member, axis="us-gaap:StatementBusinessSegmentsAxis"):
    return (f'<xbrli:context id="{i}"><xbrli:entity><xbrli:segment><xbrldi:explicitMember '
            f'dimension="{axis}">{member}</xbrldi:explicitMember></xbrli:segment></xbrli:entity>'
            "</xbrli:context>")


def _table(title, name, *cells):
    return "<table>" + title + "".join(
        f'<tr><td>{c}</td><td><ix:nonFraction name="{name}" contextRef="{c}">{v}</ix:nonFraction>'
        "</td></tr>" for c, v in cells) + "</table>"


_HEAD = ("<html><body><ix:header>" + _ctx("a", "x:CloudMember") + _ctx("b", "x:DevicesMember")
         + _ctx("p", "x:PhoneMember", "srt:ProductOrServiceAxis") + "</ix:header>")


def _tables(body):
    return _NS["segment_tables"](BeautifulSoup(_HEAD + body + "</body></html>", "lxml"))


def test_segment_profit_table_is_found_by_tags_not_words():
    got = _tables(_table("REV", "us-gaap:Revenues", ("a", 9), ("b", 8))
                  + _table("OP", "us-gaap:OperatingIncomeLoss", ("a", 40558), ("b", 5357)))
    assert len(got) == 1 and "40558" in got[0] and "REV" not in got[0]


def test_segment_table_needs_two_segments_and_the_segment_axis():
    assert _tables(_table("T", "us-gaap:OperatingIncomeLoss", ("a", 1))) == []
    assert _tables(_table("T", "us-gaap:OperatingIncomeLoss", ("a", 1), ("p", 2))) == []
    assert _tables(_table("T", "us-gaap:IncomeTaxExpenseBenefit", ("a", 1), ("b", 2))) == []


def test_segment_profit_may_be_pretax():
    tag = "us-gaap:IncomeLossFromContinuingOperationsBeforeIncomeTaxesExtraordinaryItemsNoncontrollingInterest"
    assert len(_tables(_table("T", tag, ("a", 1), ("b", 2)))) == 1


def test_segment_tables_respect_the_cap():
    big = _table("x" * 5000, "us-gaap:GrossProfit", ("a", 1), ("b", 2))
    small = _table("s", "us-gaap:GrossProfit", ("a", 1), ("b", 2))
    got = _tables(big + small)
    assert len(got) == 1 and got[0].endswith("[表未完，已截断]")
    many = "".join(_table(f"t{i}", "us-gaap:GrossProfit", ("a", 1), ("b", 2)) for i in range(5))
    assert len(_tables(many)) == _NS["SEGMENT_TABLES"]


def test_html_to_text_same_with_prebuilt_soup():
    html = _HEAD + "<p>正文</p></body></html>"
    assert _NS["html_to_text"](None, BeautifulSoup(html, "lxml")) == _NS["html_to_text"](html)


# ---------- income 通道：6-K / 新闻稿利润表里的营收行 ----------
@pytest.mark.parametrize("row", [
    "NET REVENUE (Notes 20, 31 and 37) $ 1,494,243,284 100 $ 989,918,318 100 $ 3,898,726,974 100 $ 2,762,963,851 100",
    "Operating revenues 4, 6(21), 7 $ 74,239,117 $ 59,127,040 $ 204,009,681 $ 175,743,654",
    "Net system sales 5,553.8 8,373.2 16,890.3 21,217.3", "Revenues 146.1 \u200b 980.8 \u200b 302.1 \u200b 1,962.1"])
def test_revenue_row_is_kept_with_its_header(row):
    """真实写法：台积电、联电、ASML（整份没有 <table>）、Nebius。"""
    head = "For the nine months ended September 30, 2026 2025 (In Thousands) "
    got = _NS["income_rows"]("a " * 2000 + head + row + " Cost of revenue 1 " + "b " * 2000)
    assert len(got) == 1 and head in got[0] and row in got[0]


@pytest.mark.parametrize("text", [
    "revenue increased 41.2% year-over-year and 16.2% from the previous quarter to $46.72 billion",
    "Cost of revenue 1,234 2,345 3,456 4,567", "Deferred revenue 1,302.0 7,963.7 1,445.5",
    "Sales 32.8 % 44.4 % 34.3 % 39.6 %", "Revenue 2026 2025 2026 2025"])
def test_sentences_costs_and_percentages_are_not_revenue_rows(text):
    assert _NS["income_rows"]("a " * 500 + text + " b" * 500) == []


def test_cumulative_revenue_comes_first():
    q = "Three months ended September 30 Total revenue 10,270 9,076 9,500 " + "x " * 800
    ytd = "Nine months ended September 30 Total revenue 29,703 27,116 28,000 " + "y " * 800
    got = _NS["income_rows"](q * 3 + ytd)
    assert len(got) == _NS["INCOME_HITS"] and "29,703" in got[0]


# ---------- lease 通道：尚未开始的租约 ----------
_PAD = " filler text " * 80


def test_future_leases_prefers_the_big_commitment_over_prepayments():
    small = "we made $ 159 million of lease prepayments for leases not yet commenced, respectively."
    big = "we have entered into leases that have not yet commenced with future lease payments of $ 130.5 billion."
    got = _NS["future_leases"](_PAD.join(["", small, small, big, ""]))
    assert len(got) == 2 and "130.5 billion" in got[0]


def test_future_leases_reads_tables_and_amounts_written_before():
    table = "Leases not yet commenced 2,590 12,448 11,477 164,922"
    before = "had $ 523 million of payment obligations under additional leases that had not yet commenced."
    for s in (table, before):
        assert len(_NS["future_leases"](_PAD + s + _PAD)) == 1


def test_future_leases_ignores_non_leases_and_missing_amounts():
    f = _NS["future_leases"]
    assert f(_PAD + "The trial has not yet commenced; damages of $ 5 billion are sought." + _PAD) == []
    assert f(_PAD + "Some leases have not yet commenced." + _PAD) == []


def test_future_leases_reads_oracle_wording():
    s = ("we had $ 263 billion of additional lease commitments, substantially all related to data center "
         "arrangements, that are generally expected to commence later and for terms of 15 to 19 years that "
         "were not reflected on our condensed consolidated balance sheets.")
    f = _NS["future_leases"]
    assert len(f(_PAD + s + _PAD)) == 1
    assert f(_PAD + "We paid $ 5 billion under additional lease obligations." + _PAD) == []


# ---- 期后事项：先认附注标题和带日期的说法（2026-12-26）----

BOILER = ("In July 2013, subsequent to her appointment as Chief Financial Officer, she joined the board. " + "a " * 900
          + "Revenue is recognized subsequent to invoicing for multi-year agreements. " + "b " * 900
          + "The notice covers tax years subsequent to 2010 and we disagree with it. " + "c " * 900)


def _subs(text, per_file=22_500):
    return [h["text"] for h in collect_hits(text, per_file)[0]
            if h["channel"] == "subsequent" and h["keyword"] != "_budget"]


def test_boilerplate_subsequent_to_does_not_crowd_out_the_note():
    """MSFT 10-K 2026-06-30：高管简历和收入确认的两句「subsequent to」占满了这一格。"""
    note = "NOTE 20 SUBSEQUENT EVENT On July 15, 2026 the Company issued $ 25.0 billion of notes."
    got = _subs(BOILER + note)
    assert len(got) == 1 and "25.0 billion" in got[0]
    assert _subs(BOILER) == []


def test_the_note_with_an_amount_comes_before_the_table_of_contents():
    toc = "Note 18. Subsequent Events 56 Item 2. Management's Discussion " + "d " * 900
    text = toc * 3 + "Note 18. Subsequent Events In August 2026 we borrowed $ 1.5 billion."
    assert "1.5 billion" in _subs(text)[0]


@pytest.mark.parametrize("when", ["June 30, 2026", "the end of the quarter", "year end", "our fiscal year-end",
                                  "the balance sheet date", "Dec. 31, 2025"])
def test_dated_wording_still_counts(when):
    assert _subs(f"Subsequent to {when}, we repurchased $ 2.0 billion of stock.")


# ---- 同一段话不摘两遍（2026-12-26：28 份真实财报平均 21% 是重复文字）----

def test_overlapping_hits_are_not_repeated():
    text = "x " * 300 + "Our effective tax rate and capital expenditures and repurchase plans follow. " + "y " * 2000
    hits = [h for h in collect_hits(text, 22_500)[0] if h["channel"] == "fact"]
    assert len(hits) == 1 and hits[0]["keyword"] == "effective tax rate"


def test_partly_covered_hit_continues_where_the_last_one_stopped():
    text = "effective tax rate " + "m" * 800 + " repurchase " + "n" * 3000
    a, b = [h["text"] for h in collect_hits(text, 22_500)[0] if h["channel"] == "fact"]
    assert "repurchase" in a and b == "n" * len(b) and text.index(a) + len(a) + len(b) <= len(text)
    assert text.startswith(a + b)


def test_real_distance_keeps_both():
    text = "effective tax rate " + "m" * 3000 + " repurchase " + "n" * 3000
    assert len([h for h in collect_hits(text, 22_500)[0] if h["channel"] == "fact"]) == 2


# ---- holding 通道（2026-12-31）：战略持股的附注原句 ----
holding_notes, newest_periodic = _NS["holding_notes"], _NS["newest_periodic"]
# TSLA 10-Q 2026-09-30 原文（Note 2 脚注、Note 13）
TSLA_NOTES = (
    "Commercial paper 6,623 — 6,623 — 5,617 — 5,617 — SpaceX equity investment (1) 2,865 2,865. "
    "During the third quarter of 2026, regulatory restrictions on the shares expired, resulting in the "
    "release of the previously applied discount for lack of marketability and the transfer of the "
    "investment from Level 2 to Level 1 within the fair value hierarchy. Additionally, the shares remain "
    "subject to customary sales restrictions in connection with the SpaceX initial public offering that "
    "expire in December 2026. Upon receiving the applicable regulatory approvals, the Company invested "
    "$ 2.00 billion in SpaceX common stock (formerly a preferred share investment in xAI) representing an "
    "ownership interest of less than 1 % in March 2026. We ended the quarter with $ 45.4 billion of cash. ")


def test_holding_notes_say_what_the_stake_was_and_that_it_is_listed():
    got = holding_notes(TSLA_NOTES)
    assert "formerly a preferred share investment in xAI" in got
    assert "SpaceX initial public offering" in got and "Level 2 to Level 1" in got
    assert "45.4 billion" not in got and "Commercial paper" not in got


@pytest.mark.parametrize("text", [
    # 别人投自己、自己的股票、现金流变动、债券、讲自己 IPO 但没有持股
    "On March 2, 2026, NVIDIA made a $2 billion investment in the Company, through the purchase of common stock.",
    "In 2026 we invested in growth and completed a $ 3.0 billion repurchase of our common stock.",
    "Cash used increased by $ 825 million due to purchases of investments in equity securities this year.",
    "As of June 30, 2026, we had $472.0 million of investments in AFS debt securities and preferred stock pledged.",
    "The shares sold in the initial public offering began trading on the New York Stock Exchange in June.",
])
def test_holding_notes_leave_out_what_is_not_a_stake(text):
    assert holding_notes(text) == ""


def test_adding_to_a_stake_is_not_a_cash_flow_explanation():
    text = "In Q3 2026, we increased our equity investment in OpenAI by $ 5.0 billion through preferred stock."
    assert holding_notes(text) == text


def test_holding_notes_keep_the_purchases_when_space_runs_out():
    filler = " ".join(f"The carrying value of equity investments in group {i} was $ {i}.5 billion as of "
                      f"September 30, 2026 {'and so on ' * 20}." for i in range(1, 30))
    got = holding_notes(filler + " In Q3 2026, we invested the remaining $ 21.3 billion in Series C Preferred Stock.")
    assert "21.3 billion" in got and len(got) <= _NS["HOLDING_MAX"] + 3 * 30


def test_newest_periodic_ignores_releases_and_older_reports():
    names = ["TSLA_10-K_2025-12-31.htm", "TSLA_10-Q_2026-09-30.htm", "TSLA_8-K_2027-01-27_ex_a.htm"]
    assert newest_periodic(names) == "TSLA_10-Q_2026-09-30.htm"
    assert newest_periodic(["TSM_6-K_2026-09-30.htm"]) is None


def test_only_the_newest_report_contributes_holding_notes(tmp_path):
    """旧 10-K 里「签约投资 xAI」不能再作为一条持股说明送进去：那笔已经换成 SpaceX。"""
    import json
    import subprocess
    import sys
    old = "In January 2026, the Company agreed to invest approximately $ 2 billion to acquire Series E Preferred Stock of xAI."
    (tmp_path / "T_10-K_2025-12-31.htm").write_text(f"<p>{old}</p>", encoding="utf-8")
    (tmp_path / "T_10-Q_2026-09-30.htm").write_text(f"<p>{TSLA_NOTES}</p>", encoding="utf-8")
    out = tmp_path / "s.json"
    script = Path(__file__).resolve().parents[2] / "valuation" / "extract_sections.py"
    r = subprocess.run([sys.executable, str(script), str(out), str(tmp_path / "T_10-K_2025-12-31.htm"),
                        str(tmp_path / "T_10-Q_2026-09-30.htm")], capture_output=True)
    assert r.returncode == 0, r.stderr
    got = {k: [h for h in v if h["channel"] == "holding"]
           for k, v in json.loads(out.read_text(encoding="utf-8")).items()}
    assert got["T_10-K_2025-12-31.htm"] == [] and "SpaceX" in got["T_10-Q_2026-09-30.htm"][0]["text"]
