# -*- coding: utf-8 -*-
"""速看里的两块新东西：剔除一次性项目的 EPS、板块拆分（新闻稿的和 10-Q 的）。

守的还是那条线：凑不成一整套就不显示。少一块板块、漏判去年也有的项目，占比和判定就都错了。
"""
import pytest

from app.services import earnings_extract as fx
from app.services import earnings_segments as seg

COST = """Net income for the quarter was $2,514 million, $5.66 per diluted share, compared to $4.50 last year.
This year's results include tax benefits of $56 million, $0.13 per diluted share, relating to stock-based compensation, and $153 million, $0.34 per diluted share, due to the $30 per share special dividend. We had a benefit of $0.26 per diluted share from tariff refunds. Last year included $0.16 per diluted share, also stock-based compensation.
Net sales | $74,355 | $65,978
Membership fees | 1,412 | 1,329
Total revenue | 75,767 | 67,307
Diluted | $5.66 | $4.50
Cloud
Revenue | $60 | $50
Operating income | $30 | $20
Devices
Revenue | $40 | $50
Operating income | $(5) | $4
Total | $100 | $100
Operating income total | $25 | $24"""
SRC = fx._loose(COST)
STOCK = "$56 million, $0.13 per diluted share, relating to stock-based compensation"
DIVIDEND = "$0.34 per diluted share, due to the $30 per share special dividend"
TARIFF = "a benefit of $0.26 per diluted share from tariff refunds"
LAST = "Last year included $0.16 per diluted share"


def fig(raw, quote, scale="units"):
    return {"raw": raw, "scale": scale, "quote": quote}


def one(label, raw, quote, ya=None, effect="gain"):
    return {"label": label, "effect": effect, "per_share": fig(raw, quote), "year_ago_per_share": ya}


def answer(**over):
    return {"report_type": "quarterly_results", "fiscal_period": "Q1 FY2027", "currency": "USD",
            **{k: None for k in fx.FIGURE_FIELDS},
            "revenue": fig("75,767", "Total revenue | 75,767 | 67,307", "millions"),
            "revenue_year_ago": fig("67,307", "Total revenue | 75,767 | 67,307", "millions"),
            "eps_gaap": fig("5.66", "Diluted | $5.66 | $4.50"),
            "eps_gaap_year_ago": fig("4.50", "Diluted | $5.66 | $4.50"),
            "guidance": [], "highlights": [], "points": [], "summary": "", **over}


ONE_OFFS = [one("股权薪酬税收优惠", "0.13", STOCK, fig("0.16", LAST)),
            one("特别股息税收优惠", "0.34", DIVIDEND), one("关税退款", "0.26", TARIFF)]
EXPECT = {"quarter": {"eps_avg": 4.94293, "eps_year_ago": 4.5}}


# ---------------------------------------------------------------- 一次性项目

def test_core_eps_drives_verdict_title_and_rows():
    clean, dropped = fx.verify(answer(one_offs=ONE_OFFS), COST)
    assert dropped == []
    judged = fx.judge(clean, EXPECT)
    core = judged["eps_core"]
    assert core["actual"] == pytest.approx(5.06) and round(core["surprise_pct"], 1) == 2.4
    assert "EPS 5.66（GAAP），剔除一次性收益 5.06 超预期 +2.4%" in fx.headline("COST", clean, judged)[1]
    assert "14.5" not in fx.headline("COST", clean, judged)[1]
    rows = {r["key"]: r for r in fx.metric_rows(clean, judged)}
    assert (rows["eps_gaap"]["verdict"], rows["eps_gaap"]["verdict_text"]) == (None, "含一次性")
    assert rows["core_eps"]["verdict"] == "beat" and rows["core_eps"]["diff"] == "+2.4%"
    assert rows["core_eps"]["primary"] and rows["core_eps"]["label"] == "EPS（剔除一次性收益）"
    note = judged["notes"][-1]
    assert "特别股息税收优惠 0.34、关税退款 0.26，剔除后是 5.06" in note
    assert "股权薪酬税收优惠 0.13 去年同期也有（0.16），没有剔除" in note


def test_one_off_loss_adds_back():
    clean, _ = fx.verify(answer(one_offs=[one("诉讼", "0.26", TARIFF, effect="loss")]), COST)
    judged = fx.judge(clean, EXPECT)
    assert judged["eps_core"]["actual"] == pytest.approx(5.92)
    assert "剔除一次性损失 5.92" in fx.headline("COST", clean, judged)[1]


@pytest.mark.parametrize("item, reason", [
    (one("股息", "30", DIVIDEND), "比每股收益本身还大"),
    (one("税收优惠", "56", STOCK), "单位"),                    # 56 是百万美元总额
    (one("别的数", "4.50", "Diluted | $5.66 | $4.50"), "不是每股金额"),
    (one("编的", "0.99", "$0.99 per diluted share"), "找不到"),
    (one("没方向", "0.34", DIVIDEND, effect="?"), "增加还是减少"),
    # 去年的数核对不上：不知道是不是年年都有，不能当一次性剔掉
    (one("股权薪酬", "0.13", STOCK, fig("0.99", "made up")), "没有 0.99"),
])
def test_doubtful_one_off_is_not_removed(item, reason):
    clean, dropped = fx.verify(answer(one_offs=[item]), COST)
    assert clean["one_offs"] == [] and any(reason in d["reason"] for d in dropped)
    judged = fx.judge(clean, EXPECT)
    assert judged["eps_core"] is None and judged["eps"]["verdict"] == "beat"


def test_only_recurring_items_or_company_non_gaap_leave_eps_alone():
    clean, _ = fx.verify(answer(one_offs=ONE_OFFS[:1]), COST)
    assert fx.judge(clean, EXPECT)["eps_core"] is None
    clean, _ = fx.verify(answer(one_offs=ONE_OFFS, eps_non_gaap=fig("5.66", "Diluted | $5.66 | $4.50")), COST)
    assert clean["one_offs"] == []


def test_records_from_before_this_version_still_render():
    clean, _ = fx.verify(answer(), COST)
    judged = fx.judge(clean, EXPECT)
    del judged["eps_core"], clean["one_offs"], clean["segments"]
    assert fx.metric_rows(clean, judged)[1]["verdict_text"] == "超预期"
    assert "超预期 +14.5%" in fx.headline("COST", clean, judged)[1]
    assert seg.table(clean, None) is None and not seg.has_profit(clean)


@pytest.mark.parametrize("text, want", [
    ("由67,307百万美元升至75,767百万美元", "由673.1 亿美元升至757.7 亿美元"),
    ("回购56百万美元", "回购5,600 万美元"), ("1.5十亿美元", "15 亿美元"),
    ("预计25-30百万美元", "预计2,500 万-3,000 万美元"), ("90到110百万美元", "9,000 万到1.1 亿美元"), ("增长 12%", "增长 12%"),
])
def test_tidy_money(text, want):
    assert fx.tidy_money(text) == want


def test_show_highlight_uses_readable_magnitude():
    h = {"label": "净销售额", "raw": "74,355", "scale": "millions", "unit": "M", "quote": "q"}
    assert (fx.show_highlight(h)["raw"], fx.show_highlight(h)["unit"]) == ("74.36", "B")
    h = {**h, "raw": "3.5", "unit": "M用户"}
    assert (fx.show_highlight(h)["raw"], fx.show_highlight(h)["unit"]) == ("3.50", "M用户")
    h = {**h, "label": "回购支出", "raw": "(274)", "unit": "M"}
    assert (fx.show_highlight(h)["raw"], fx.show_highlight(h)["unit"]) == ("274.0", "M")
    for same in ({**h, "raw": "11.0", "scale": "percent", "unit": "%"},
                 {**h, "raw": "951", "scale": "units", "unit": "家"}):
        assert fx.show_highlight(same) == same
    drop = {**h, "label": "Windows 营收同比", "scale": "percent"}
    assert fx.show_highlight({**drop, "raw": "(22)", "unit": "%"})["raw"] == "-22"
    assert fx.show_highlight({**drop, "raw": "(22)%", "unit": ""})["raw"] == "-22%"


# ---------------------------------------------------------------- 新闻稿里的板块

def segment(label, name, rev, ya=None, op=None, op_ya=None):
    def f(raw, row):
        return fig("", "") if raw is None else fig(raw, row, "millions")
    return {"label": label, "name": name, "revenue": f(*rev), "revenue_year_ago": f(*(ya or (None, ""))),
            "operating_income": f(*(op or (None, ""))), "operating_income_year_ago": f(*(op_ya or (None, "")))}


SALES = ("Net sales | $74,355 | $65,978", "Membership fees | 1,412 | 1,329")
BLOCKS = [segment("净销售额", "Net sales", ("74,355", SALES[0]), ("65,978", SALES[0])),
          segment("会员费", "Membership fees", ("1,412", SALES[1]), ("1,329", SALES[1]))]


def test_press_segments_without_profit():
    clean, dropped = fx.verify(answer(segments=BLOCKS), COST)
    assert dropped == [] and not seg.has_profit(clean)
    t = seg.table(clean, None, waiting=True)
    assert [r["label"] for r in t["rows"]] == ["净销售额", "会员费"]
    assert round(t["rows"][1]["revenue_share"], 1) == 1.9 and t["rows"][1]["revenue_yoy"] == "+6.2%"
    assert t["rows"][0]["profit"] is None and "等 10-Q 出来会补上" in t["note"]
    assert "10-Q" not in seg.table(clean, None)["note"]


@pytest.mark.parametrize("segments, reason", [
    (BLOCKS[:1], "少于两个"),
    ([BLOCKS[0], BLOCKS[0]], "重复"),
    ([BLOCKS[0], {**BLOCKS[1], "name": "Gasoline"}], "找不到"),
    ([BLOCKS[1], {**BLOCKS[0], "revenue": None}], "对不上"),
    # 两块的数填反了：加起来一样对得上，靠出处那一行的名字认出来
    ([{**BLOCKS[0], "revenue": BLOCKS[1]["revenue"]}, {**BLOCKS[1], "revenue": BLOCKS[0]["revenue"]}],
     "抄成了别的板块"),
])
def test_incomplete_segments_are_dropped_whole(segments, reason):
    clean, dropped = fx.verify(answer(segments=segments), COST)
    assert clean["segments"] == [] and any(reason in d["reason"] for d in dropped)
    assert seg.table(clean, None) is None


def test_segment_revenue_survives_as_a_highlight_when_the_sum_is_off():
    total = fig("100", "Total | $100 | $100", "millions")
    over = [*blocks()["segments"], segment("会员费", "Membership fees", ("1,412", SALES[1]))]
    clean, _ = fx.verify(answer(revenue=total, segments=over), COST)
    assert clean["segments"] == [] and "loose_segments" not in clean
    assert [(h["label"], h["raw"], h["unit"]) for h in clean["highlights"]] == [
        ("云营收", "60", "M"), ("设备营收", "40", "M"), ("会员费营收", "1,412", "M")]


def blocks(swap=False):
    """分块的分部表：每一行只写「Operating income」，板块名在上面的小标题。"""
    ops = [("30", "Operating income | $30 | $20"), ("(5)", "Operating income | $(5) | $4")]
    if swap:
        ops.reverse()
    total = fig("100", "Total | $100 | $100", "millions")
    return answer(revenue=total, revenue_year_ago=total, segments=[
        segment("云", "Cloud", ("60", "Revenue | $60 | $50"), op=ops[0]),
        segment("设备", "Devices", ("40", "Revenue | $40 | $50"), op=ops[1])])


def test_swapped_rows_under_block_headings_are_caught():
    assert len(fx.verify(blocks(), COST)[0]["segments"]) == 2
    clean, dropped = fx.verify(blocks(swap=True), COST)
    assert clean["segments"] == [] and "抄成了别的板块" in dropped[-1]["reason"]
    # 板块并排成列时，上面那一行同时写着几个名字：说不准，不判
    columns = COST.replace("\nCloud\n", "\n").replace("\nDevices\n", "\n").replace(
        "Revenue | $60", "Cloud | Devices\nRevenue | $60")
    assert len(fx.verify(blocks(swap=True), columns)[0]["segments"]) == 2


def test_schema_fits_the_null_limit():
    import json
    assert json.dumps(fx.SCHEMA).count('"anyOf"') <= fx.MAX_UNIONS


def test_note_says_when_an_item_could_not_be_checked():
    clean, _ = fx.verify(answer(one_offs=[ONE_OFFS[2], one("编的", "0.99", "$0.99 per diluted share")]), COST)
    assert "另有 1 项没能和原文核对上，还在里面" in fx.judge(clean, EXPECT)["notes"][-1]


def test_loss_making_segment_has_no_profit_share():
    both = [segment("云", "Cloud", ("60", "Revenue | $60 | $50"), ("50", "Revenue | $60 | $50"),
                    ("30", "Operating income | $30 | $20"), ("20", "Operating income | $30 | $20")),
            segment("设备", "Devices", ("40", "Revenue | $40 | $50"), ("50", "Revenue | $40 | $50"),
                    ("(5)", "Operating income | $(5) | $4"), ("4", "Operating income | $(5) | $4"))]
    total = "Total | $100 | $100"
    clean, dropped = fx.verify(answer(segments=both, revenue=fig("100", total, "millions"),
                                      revenue_year_ago=fig("100", total, "millions")), COST)
    assert dropped == [] and seg.has_profit(clean)
    t = seg.table(clean, {"rows": [{"should": "not be used"}]})
    assert t["source"] == "新闻稿" and "有板块亏损，利润不算占比" in t["note"]
    assert [r["profit_share"] for r in t["rows"]] == [None, None]
    assert (t["rows"][0]["margin"], t["rows"][0]["margin_change"]) == ("50.0%", "+10.0 个百分点")
    assert t["rows"][1]["profit"] == "-$5.00M" and t["rows"][1]["profit_yoy"] == "转亏"


# ---------------------------------------------------------------- 10-Q 的 XBRL

def xbrl(facts):
    """facts: (概念, 起, 止, 维度, 值)"""
    out = ['<xbrl xmlns="http://www.xbrl.org/2003/instance" xmlns:d="http://xbrl.org/2006/xbrldi" '
           'xmlns:g="http://fasb.org/us-gaap/2026">']
    for i, (concept, start, end, dims, val) in enumerate(facts):
        dim = "".join(f'<d:explicitMember dimension="us-gaap:{k}">co:{v}</d:explicitMember>'
                      for k, v in dims.items())
        out.append(f'<context id="c{i}"><entity><identifier scheme="x">1</identifier><segment>{dim}</segment>'
                   f'</entity><period><startDate>{start}</startDate><endDate>{end}</endDate></period></context>'
                   f'<g:{concept} contextRef="c{i}" unitRef="usd" decimals="-6">{val}</g:{concept}>')
    return ("".join(out) + "</xbrl>").encode()


Q, YA, YTD = ("2026-07-27", "2026-10-25"), ("2025-07-28", "2025-10-26"), ("2026-01-26", "2026-10-25")
S, C = "StatementBusinessSegmentsAxis", "ConsolidationItemsAxis"
OP = {C: "OperatingSegmentsMember"}


def nvda(**over):
    rows = [("Revenues", *Q, {}, 115_844), ("Revenues", *YTD, {}, 293_681)]
    for m, (r, p, r0, p0) in {"ComputeAndNetworkingSegmentMember": (105_970, 75_336, 50_908, 35_721),
                              "GraphicsSegmentMember": (9_874, 5_336, 6_098, 2_546), **over}.items():
        rows += [("Revenues", *Q, {S: m, **OP}, r), ("Revenues", *YA, {S: m, **OP}, r0),
                 ("Revenues", *YTD, {S: m, **OP}, r * 3)]
        if p is not None:
            rows += [("OperatingIncomeLoss", *Q, {S: m, **OP}, p),
                     ("OperatingIncomeLoss", *YA, {S: m, **OP}, p0),
                     ("OperatingIncomeLoss", *YTD, {S: m, **OP}, p * 3)]
    # 分部 × 地区的交叉数、总部费用：都不是分部合计
    rows += [("Revenues", *Q, {S: "GraphicsSegmentMember", "StatementGeographicalAxis": "US"}, 1),
             ("OperatingIncomeLoss", *Q, {C: "CorporateNonSegmentMember"}, -900)]
    return xbrl(rows)


def test_tenq_segments_take_the_quarter_not_year_to_date():
    rows = seg.parse(nvda(), "2026-10-25")
    assert [(r["label"], r["revenue"], r["operating_income"], r["operating_income_year_ago"]) for r in rows] == [
        ("计算与网络", 105_970, 75_336, 35_721), ("图形", 9_874, 5_336, 2_546)]
    t = seg.table({"fiscal_period": "Q3 FY2027", "operating_income_gaap": {"value": 77_520}}, {"rows": rows})
    assert t["source"] == "10-Q" and round(t["rows"][0]["profit_share"], 1) == 93.4
    assert "总部费用不在内" in t["note"] and "补上" not in t["note"]


def test_tenq_segments_must_be_a_complete_set():
    assert seg.parse(nvda(GraphicsSegmentMember=(9_874, None, 6_098, None)), "2026-10-25") == []   # 缺利润
    assert seg.parse(nvda(GraphicsSegmentMember=(1_000, 500, 900, 400)), "2026-10-25") == []       # 凑不齐总营收
    assert seg.parse(nvda(), "2026-07-26") == []                                                   # 不是这一季
    assert seg.parse(xbrl([("Revenues", *Q, {}, 5)]), "2026-10-25") == []
