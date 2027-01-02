# -*- coding: utf-8 -*-
"""通用估值报告生成器：engine.py 输出的 valuation JSON -> 六表 Excel 工作簿。

用法: python build_report.py VALUATION.json [OUT.xlsx]
默认输出到仓库 reports/{TICKER}_valuation_{date}.xlsx（reports/ 已在 .gitignore）。
工作表：摘要 / 情景假设 / DCF / SOTP / 历史数据 / 出处；黄色格为可调假设，改动后全表联动。
"""
import json
import os
import sys
from fractions import Fraction

import openpyxl
from openpyxl.cell.cell import ILLEGAL_CHARACTERS_RE
from openpyxl.styles import Font, PatternFill, Alignment, Border, Side
from openpyxl.utils import get_column_letter


def _adr_label(m):
    """5/9、2/3 这类除不尽的 ADR 比例写成 p/q（与 valuation_adr._adr_ratio_label 同规则）。"""
    f = Fraction(m).limit_denominator(9)
    if f.denominator in (3, 6, 7, 9) and abs(float(f) - m) < 1e-9:
        return f"{f.numerator}/{f.denominator}"
    return f"{m:g}"


def _plain(x):
    """判断层写的文字原样当文字：以等号开头的会被 Excel 当公式，控制字符会让整个文件存不了。"""
    if isinstance(x, dict):
        return {k: _plain(v) for k, v in x.items()}
    if isinstance(x, list):
        return [_plain(v) for v in x]
    if not isinstance(x, str):
        return x
    x = ILLEGAL_CHARACTERS_RE.sub("", x)
    return " " + x if x.startswith("=") else x


SP = os.path.dirname(os.path.abspath(__file__))
d = _plain(json.load(open(sys.argv[1], encoding="utf-8")))
if isinstance(d.get("notes"), str):     # 写成一整段时别拆成一字一行
    d["notes"] = [d["notes"]]


def unresolved_reds(d):
    """引擎最后一次计算仍判红的项 -> [(情景, 说明)]。"""
    return [(sc, msg) for sc, ws_ in
            [("全局", d.get("warnings_global") or [])]
            + [(s, d["scenarios"][s].get("warnings", [])) for s in ("bear", "base", "bull")]
            for lv, msg in ws_ if lv == "red"]


def put_notes(ws, row):
    """判断层注记。仍有红旗时先写明没解决：注记是模型写的，它看不到改完假设后的重算结果，
    TSLA 2026-12-31 写了「bull 已回到 [5,90] 内」，引擎算出来是 90.4。"""
    put(ws, f"A{row}", "判断层注记（均有财报原文出处）：", H2, border=False)
    reds = unresolved_reds(d)
    if reds:
        row += 1
        where = "、".join(dict.fromkeys(sc for sc, _ in reds))
        put(ws, f"A{row}", f"⛔ 未解决的红旗 {len(reds)} 项（{where}），以上面引擎算的为准；"
                           "下面注记里若说已解决、已回到范围内，不算数。",
            Font(name="Arial", color="CC0000", bold=True, size=10), border=False)
    for j, note in enumerate(d["notes"]):
        put(ws, f"A{row+1+j}", note, GREEN, border=False)


T = d["ticker"]
OUT = sys.argv[2] if len(sys.argv) > 2 else os.path.join(
    os.path.dirname(SP), "reports", f"{T}_valuation_{d['date']}.xlsx")

BLUE = Font(name="Arial", color="0000FF", size=10)
BLACK = Font(name="Arial", color="000000", size=10)
GREEN = Font(name="Arial", color="008000", size=10)
BOLD = Font(name="Arial", bold=True, size=10)
TITLE = Font(name="Arial", bold=True, size=14)
H2 = Font(name="Arial", bold=True, size=11)
YELLOW = PatternFill("solid", fgColor="FFFF00")
HDRFILL = PatternFill("solid", fgColor="D9D9F3")
GREENFILL = PatternFill("solid", fgColor="E2EFDA")
REDFILL = PatternFill("solid", fgColor="FCE4E4")
THIN = Border(*[Side(style="thin", color="BFBFBF")] * 4)

FM_M = '$#,##0;($#,##0);"-"'
FM_PCT = '0.0%;(0.0%);"-"'
FM_X = '0.0"x"'
FM_PX = '$#,##0.0'
FM_EPS = '$0.00'
FM_SH = '[<100]0.00;#,##0'      # 股本（百万股）：NVR 只有 2.78M 股，取整会显示成 3

wb = openpyxl.Workbook()


def put(ws, cell, value, font=BLACK, fmt=None, fill=None, border=True, wrap=False):
    c = ws[cell]
    if isinstance(value, (dict, list)):
        value = json.dumps(value, ensure_ascii=False)
    c.value = value
    c.font = font
    if fmt:
        c.number_format = fmt
    if fill:
        c.fill = fill
    if border:
        c.border = THIN
    if wrap:
        c.alignment = Alignment(wrap_text=True, vertical="top")
    return c


def dash(v):
    """没有申报的数写横线：写 0 会被读成「是零」，留空又像漏了。"""
    return "-" if v is None else v


def calc(expr, *cells):
    """用到的格子都是数才算，否则横线。"""
    return f'=IF(COUNT({",".join(cells)})={len(cells)},{expr},"-")'


def at_price(v, cell="$B$4"):
    """只在原来的现价下成立的读数：读者改了摘要的现价，就提示重跑，不留着旧数。"""
    v = '"' + v.replace('"', '""') + '"' if isinstance(v, str) else repr(v)
    return f'=IF({cell}={d["meta"]["price"]!r},{v},"改价后需重跑")'


S = d["scenarios"]
R = d["rationale"]
FWD = d["meta"]["fwd_label"]
# 战略持股（0033）：只在确实计入（status=counted 且 >0）时新增 情景假设!B29 并改写
# DCF/SOTP 的「加：净现金」一行——没有持股的报告与改动前逐格相同
_SH = d["meta"].get("strategic_holdings") or {}
HOLD = (_SH["value_musd"] if _SH.get("status") == "counted"
        and (_SH.get("value_musd") or 0) > 0 else None)
MODE = d.get("mode", "standard")

# ttm_revenue_override 生效时只有营收被滚动到含最新季度的窗口，同块的利润/现金流
# 仍是 XBRL 的上一窗口。不标窗口的话，"关键事实（勿改）"里会出现两类矛盾：
# 按行相除得到跨期利润率（SOFI 实测 646/4306=15.0%，分子缺最新季度利润）；
# 已滚动的调整后净利高于陈旧的报告净利（637 vs 577），而 adj_note 恰好说二者相等。
# 窗口日期必须取 data_latest（XBRL 数据期末），不能用 vintage.report_end（定期报告
# 期末）——TSM 这类 6-K 发行人二者分别是 2024-12-31 与 2026-06-30，标错等于把
# "严重滞后"写成"刚更新"。老 valuation.json 没这个键，缺了就不写日期。
_asof = d["meta"].get("data_latest")
STALE = (f"；仍为 XBRL 窗口（至 {_asof}），不含最新季度" if _asof
         else "；仍为 XBRL 窗口，不含最新季度") if d.get("rev0_note") else ""


def _fwd_note(m):
    """前瞻股本和现在比是增是减。写死过「回购小幅缩减」，RKLB 实际是增发 3%。"""
    c = m["fwd_shares"] / m["shares"] - 1
    return ("和现在的稀释股本持平" if abs(c) < 0.0005 else
            f"比现在的稀释股本{'多' if c > 0 else '少'} {abs(c):.1%}") + "；三情景共用"


def _judge_row():
    return [("情景假设来自", str(d["meta"]["judge"]))] if d["meta"].get("judge") else []


if MODE == "financials":
    # ============================================================
    # 金融股工作簿：摘要 / 情景假设 / PTBV敏感性 / 历史数据 / 出处
    # 方法 = PE 法 + P/TBV 法（Gordon justified P/TBV 作参考列）
    # ============================================================
    FM_X2 = '0.00"x"'
    M = d["meta"]
    TBV_NM = bool(M.get("ptbv_nm"))     # 有形账面值为负或太薄：P/TBV 这一套都不适用
    _pref_note = f"−优先股 {M['preferred_equity']:,}M" if M.get("preferred_equity") else ""

    # ---------- 情景假设 ----------
    ws = wb.active
    ws.title = "情景假设"
    ws.column_dimensions["A"].width = 30
    for col in "BCD":
        ws.column_dimensions[col].width = 13
    ws.column_dimensions["E"].width = 66
    put(ws, "A1", f"{T} 情景假设与关键事实（金融股模式）", TITLE, border=False)
    put(ws, "A2", "黄色格 = 可调整的假设，改动后目标价公式自动重算；黑字 = 公式；出处见「出处」表。"
                  "哪几种方法计入综合、敏感性表、历史分位和红旗是引擎算好的，改动较大时请重跑",
        GREEN, border=False)
    for cell, v in [("A3", "参数"), ("B3", "悲观 Bear"), ("C3", "合理 Base"),
                    ("D3", "乐观 Bull"), ("E3", "依据（判断层，可人工复核）")]:
        put(ws, cell, v, BOLD, fill=HDRFILL)
    params = [
        (f"{FWD} 总净收入增速 (vs TTM)", "g", FM_PCT, R["g"]),
        (f"{FWD} 净利率（净利/总净收入）", "nm", FM_PCT, R["nm"]),
        (f"目标 PE (对 {FWD} EPS)", "pe", '0"x"', R["pe"]),
        ("目标 P/TBV", "ptbv", FM_X2, R["ptbv"]),
        ("股权资本成本 WACC", "wacc", FM_PCT, R["wacc"]),
        ("永续增长率", "tg", FM_PCT, "长期名义 GDP 附近；用于 justified P/TBV"),
    ]
    r = 4
    for label, key, fmt, note in params:   # 行号：g=4 nm=5 pe=6 ptbv=7 wacc=8 tg=9
        put(ws, f"A{r}", label, BOLD)
        for col, sc in zip("BCD", ("bear", "base", "bull")):
            put(ws, f"{col}{r}", S[sc]["assumptions"][key], BLUE, fmt=fmt, fill=YELLOW)
        put(ws, f"E{r}", note, GREEN)
        r += 1
    put(ws, "A11", "前瞻期(NTM)稀释股本 (M)", BOLD)
    put(ws, "B11", M["fwd_shares"], BLUE, fmt=FM_SH, fill=YELLOW)
    put(ws, "E11", _fwd_note(M), GREEN)
    # 每股盈利和 ROTE 都按归普通股算（老 valuation.json 没有这一项 = 0）
    put(ws, "A12", "优先股股息 (TTM, $M)", BOLD)
    put(ws, "B12", M.get("preferred_dividends") or 0, BLUE, fmt=FM_M)
    put(ws, "E12", "净利里归优先股等、不归普通股的部分；算 EPS 和 ROTE 前先扣掉", GREEN)

    put(ws, "A13", "关键事实（SEC XBRL / 财报原文，勿改）", H2, border=False)
    facts_rows = [
        ("TTM 总净收入 ($M)", d.get("rev0_musd", d["ttm"]["revenue"]),
         d.get("rev0_note") or "含净利息收入的总净收入口径"),
        ("TTM 税前利润 ($M)", d["ttm"]["pretax_income"],
         "银行不申报营业利润，以税前利润代之" + STALE),
        ("TTM 报告净利 ($M)", d["ttm"]["net_income"], "含一次性项目的账面口径" + STALE),
        ("TTM 调整后净利 ($M)", d["adj_ni"], d["adj_note"]),
        ("有形账面价值 TBV ($M)", M["tbv"],
         f"股东权益−商誉−无形资产{_pref_note}（XBRL {M['tbv_asof']} 时点）"),
        ("稀释股本 (M)", M["shares"], "最新期加权稀释股数"),
    ]
    r = 14   # 行号：rev=14 pretax=15 ni=16 adj=17 tbv=18 shares=19
    for label, v, note in facts_rows:
        put(ws, f"A{r}", label, BOLD)
        put(ws, f"B{r}", v, BLUE, fmt=FM_M if "股本" not in label else FM_SH)
        put(ws, f"E{r}", note, GREEN, wrap=True)
        r += 1
    put(ws, "A20", "TTM 调整后 EPS", BOLD)
    put(ws, "B20", "=(B17-B12)/B19", BLACK, fmt=FM_EPS)      # EPS 用加权稀释（GAAP 口径）
    put(ws, "A21", "每股 TBV", BOLD)
    # 分母指向 B23（时点流通股）而不是 B19（加权稀释）：与引擎 tbv_ps、ptbv_band 的
    # 历史序列三者同源，否则 verify_report 的「每股TBV」交叉核对会 FAIL。
    # 新增行放 23 而不是插进上面的事实块——插入会把 20/21/22 全部顶移，
    # 而下游 calc_rows 与 verify_report 都按绝对行号引用 $B$21。
    put(ws, "B21", "=B18/B23", BLACK, fmt=FM_PX)
    put(ws, "A22", "TTM ROTE（调整后）", BOLD)
    put(ws, "B22", "n.m." if TBV_NM else "=(B17-B12)/B18", BLACK, fmt=FM_PCT)
    put(ws, "A23", "时点流通股 (M)", BOLD)
    put(ws, "B23", M.get("tbv_shares") or M["shares"], BLUE, fmt=FM_SH)
    put(ws, "E23", "每股 TBV 的分母（"
        + ("us-gaap 时点流通股" if M.get("tbv_shares_basis") == "instant"
           else "⚠ 没有同期的时点流通股，退回加权稀释——增发季每股 TBV 会被高估")
        + "）。TBV 是时点存量，配加权平均稀释股数等于流量均值配存量；"
          "历史 P/TBV 带同样按时点股数计算，两者必须同源", GREEN, wrap=True)

    put(ws, "A24", "情景计算（公式）", H2, border=False)
    calc_rows = [
        (f"{FWD} 总净收入 ($M)", "=$B$14*(1+{c}4)", FM_M),
        (f"{FWD} 净利 ($M)", "={c}25*{c}5", FM_M),
        (f"{FWD} EPS", "=({c}26-$B$12)/$B$11", FM_EPS),
        ("PE 法目标价", "={c}27*{c}6", FM_PX),
        (f"{FWD} ROTE", "=({c}26-$B$12)/$B$18", FM_PCT),
        ("justified P/TBV = (ROTE−g)/(WACC−g)", "=({c}29-{c}9)/({c}8-{c}9)", FM_X2),
        ("P/TBV 法目标价", "=$B$21*{c}7", FM_PX),
        ("justified 参考价", "=$B$21*{c}30", FM_PX),
    ]
    if TBV_NM:
        calc_rows[4:] = [(label, "n.m.", fmt) for label, _, fmt in calc_rows[4:]]
    for j, (label, f, fmt) in enumerate(calc_rows):   # 行号 25-32
        rr = 25 + j
        put(ws, f"A{rr}", label, BOLD)
        for col in "BCD":
            put(ws, f"{col}{rr}", f.format(c=col), BLACK, fmt=fmt)

    # ---------- PTBV 敏感性 ----------
    ws = wb.create_sheet("PTBV敏感性")
    ws.column_dimensions["A"].width = 16
    for col in "BCDEF":
        ws.column_dimensions[col].width = 12
    put(ws, "A1", f"{T} justified P/TBV 参考价 = f(WACC, 永续g)（合理情景 ROTE）", TITLE, border=False)
    put(ws, "A2", "注：由 Python 估值引擎离线计算（每股 TBV × (ROTE−g)/(WACC−g)）；"
                  "改假设后以「情景假设」公式区为准", GREEN, border=False)
    sens = d["sensitivity"]
    # JSON 键是字符串，负 g（低永续增长情景）下字典序 ≠ 数值序，必须按 float 排
    gs = sorted({g for row in sens.values() for g in row}, key=float)
    put(ws, "A4", "WACC \\ 永续g", BOLD, fill=HDRFILL)
    for j, g in enumerate(gs):
        put(ws, f"{'BCDEF'[j]}4", float(g), BOLD, fmt=FM_PCT, fill=HDRFILL)
    for i, (w, row) in enumerate(sorted(sens.items(), key=lambda kv: float(kv[0]))):
        put(ws, f"A{5+i}", float(w), BOLD, fmt=FM_PCT, fill=HDRFILL)
        for j, g in enumerate(gs):
            put(ws, f"{'BCDEF'[j]}{5+i}", row[g], BLUE, fmt=FM_PX)

    # ---------- 历史数据 ----------
    ws = wb.create_sheet("历史数据")
    ws.column_dimensions["A"].width = 22
    for i in range(2, 11):
        ws.column_dimensions[get_column_letter(i)].width = 12
    put(ws, "A1", f"{T} 历史财务数据（SEC XBRL companyfacts）", TITLE, border=False)
    ha = d["history"]["annual"]
    n = len(ha["labels"])
    put(ws, "A3", "财年(期末) ($M)", BOLD, fill=HDRFILL)
    for j, lab in enumerate(ha["labels"]):
        put(ws, f"{get_column_letter(2+j)}3", lab, BOLD, fill=HDRFILL)
    for r_i, (label, key, fmt) in enumerate(
            [("总净收入", "rev", FM_M), ("税前利润", "op", FM_M),
             ("净利润", "ni", FM_M), ("稀释 EPS（每普通股）", "eps", FM_EPS)], start=4):
        put(ws, f"A{r_i}", label, BOLD)
        for j in range(n):
            put(ws, f"{get_column_letter(2+j)}{r_i}", dash(ha[key][j]), BLUE, fmt=fmt)
    put(ws, "A8", "净利率", BOLD)
    put(ws, "A9", "总净收入 YoY", BOLD)
    for j in range(n):
        col = get_column_letter(2 + j)
        put(ws, f"{col}8", calc(f"{col}6/{col}4", f"{col}6", f"{col}4"), BLACK, fmt=FM_PCT)
        if j > 0:
            p = get_column_letter(1 + j)
            put(ws, f"{col}9", calc(f"{col}4/{p}4-1", f"{col}4", f"{p}4"), BLACK, fmt=FM_PCT)
    hq = d["history"]["quarterly"]
    nq = len(hq["labels"])
    put(ws, "A12", "近八个季度 ($M)", BOLD, fill=HDRFILL)
    for j, lab in enumerate(hq["labels"]):
        put(ws, f"{get_column_letter(2+j)}12", lab, BOLD, fill=HDRFILL)
    for r_i, (label, key) in enumerate(
            [("总净收入", "rev"), ("税前利润", "op"), ("净利润", "ni")], start=13):
        put(ws, f"A{r_i}", label, BOLD)
        for j in range(nq):
            put(ws, f"{get_column_letter(2+j)}{r_i}", dash(hq[key][j]), BLUE, fmt=FM_M)
    put(ws, "A16", "净利率", BOLD)
    for j in range(nq):
        col = get_column_letter(2 + j)
        put(ws, f"{col}16", calc(f"{col}15/{col}13", f"{col}15", f"{col}13"), BLACK, fmt=FM_PCT)
    put(ws, "A18", "注：Q4 为年度减前三季推算；净利率波动大的季度多为拨备/一次性项目，见「摘要」注记。",
        GREEN, border=False)

    # ---------- 摘要 ----------
    ws = wb.create_sheet("摘要", 0)
    ws.column_dimensions["A"].width = 27
    for col in "BCDEF":
        ws.column_dimensions[col].width = 14
    ws.column_dimensions["H"].width = 72
    put(ws, "A1", f"{d['name']} / {T} 估值分析（金融股模式）", TITLE, border=False)
    put(ws, "A2", f"sec-filing-downloader + SEC XBRL · {d['date']} · 分析工具输出，不构成投资建议",
        GREEN, border=False)
    # 语义描述随版本走：fin v3 起有跨情景排序 + 亏损协议，再写死"沿用 v1"会对
    # 新报告说谎；渲染旧 valuation.json（≤v2）时保留旧提示
    caliber = ("方法：PE 法 + P/TBV 法（金融股不适用 FCFF DCF）"
               + (f"；口径：fin v{d['semantics_version']} 情景语义（g/nm/pe/ptbv 跨情景排序 + 亏损协议——"
                  "亏损/微利情景 PE 腿 n.m. 退出综合"
                  + ("；有形账面值和 EPS 按归普通股算）" if d["semantics_version"] >= 4 else "）")
                  if (d.get("semantics_version") or 1) >= 3 else
                  "；口径注意：本份为 fin v3 之前的旧语义（情景盈利×情景倍数，"
                  "无一致性联动）"))
    if M.get("adr_multiple", 1.0) != 1.0:
        caliber += f"；价格为 ADR（1 ADR = {_adr_label(M['adr_multiple'])} 普通股，股本已折算）"
    if M.get("currency", "USD") != "USD":
        caliber += f"；申报货币 {M['currency']}，已按现汇折算美元"
    put(ws, "A3", caliber, GREEN, border=False)

    put(ws, "A4", "现价（可改，涨跌幅联动）", BOLD)
    put(ws, "B4", M["price"], BLUE, fmt=FM_PX, fill=YELLOW)
    put(ws, "A5", "市值 ($M)", BOLD)
    put(ws, "B5", "=B4*'情景假设'!$B$19", BLACK, fmt=FM_M)
    put(ws, "A6", "每股 TBV", BOLD)
    put(ws, "B6", "='情景假设'!$B$21", GREEN, fmt=FM_PX)
    put(ws, "A7", "TTM ROTE（调整后）", BOLD)
    put(ws, "B7", "='情景假设'!$B$22", GREEN, fmt=FM_PCT)

    _vin = M.get("vintage") or {}
    if _vin:
        put(ws, "D4", "数据时效（价值投资第一检查项）", BOLD, fill=HDRFILL)
        put(ws, "E4", "", BOLD, fill=HDRFILL)
        put(ws, "D5", "最新报告期末", BOLD)
        put(ws, "E5", _vin["report_end"], BLACK)
        put(ws, "D6", "提交于", BOLD)
        put(ws, "E6", _vin["filed"], BLACK)
        put(ws, "D7", "距报告期(天)", BOLD)
        _c = put(ws, "E7", _vin["age_days"], BLACK, fmt="#,##0")
        if _vin["age_days"] > 120:
            _c.font = Font(name="Arial", color="CC0000", bold=True)
        if _vin.get("pending_8k_announced"):
            _c = put(ws, "D8", f"⚠ 业绩已公布({_vin['pending_8k_announced']} 8-K)", BOLD)
            _c.font = Font(name="Arial", color="CC0000", bold=True)
            _c = put(ws, "E8", "10-Q 未提交:以上定量指标仍基于上一报告期", BOLD)
            _c.font = Font(name="Arial", color="CC0000", bold=True)

    put(ws, "A9", "关键指标", H2, border=False)
    for cell, v in [("A10", "指标"), ("B10", "数值"), ("H10", "说明")]:
        put(ws, cell, v, BOLD, fill=HDRFILL)
    metrics = [
        ("TTM 调整后 EPS", "='情景假设'!$B$20", FM_EPS, d["adj_note"]),
        ("调整后 Trailing PE", '=IF(B11>0,B4/B11,"n.m.")', FM_X, "现价 / TTM 调整后 EPS；亏损时不适用"),
        (f"{FWD} EPS（合理）", "='情景假设'!$C$27", FM_EPS, "合理情景假设下的前瞻期(NTM) EPS"),
        ("Forward PE（合理）", '=IF(B13>0,B4/B13,"n.m.")', FM_X, ""),
        ("当前 P/TBV", "=IF('情景假设'!$B$21>0,B4/'情景假设'!$B$21,\"n.m.\")", FM_X2,
         "现价 / 每股有形账面价值"),
        ("justified P/TBV（合理）", "='情景假设'!$C$30", FM_X2,
         "(前瞻ROTE−永续g)/(WACC−永续g)，Gordon 公式交叉参考"),
    ]
    r = 11
    for label, v, fmt, note in metrics:
        put(ws, f"A{r}", label, BOLD)
        put(ws, f"B{r}", v, BLACK, fmt=fmt)
        put(ws, f"H{r}", note, GREEN, wrap=True)
        r += 1

    put(ws, "A19", "投资情景（两种方法 + 综合）", H2, border=False)
    for j, h in enumerate(["投资情景", "PE 法目标价", "P/TBV 法目标价",
                           "综合目标价", "距现价", "一年后目标价"]):
        put(ws, f"{get_column_letter(1+j)}20", h, BOLD, fill=HDRFILL)
    scen_rows = [("🚀 乐观 (Bull)", "D", "bull"), ("⚖️ 合理 (Base)", "C", "base"),
                 ("🛡️ 悲观 (Bear)", "B", "bear")]
    r = 21   # 行号：bull=21 base=22 bear=23
    _nm_rows = []
    for label, ac, key in scen_rows:
        put(ws, f"A{r}", label, BOLD)
        put(ws, f"B{r}", f"='情景假设'!${ac}$28", GREEN, fmt=FM_PX)
        put(ws, f"C{r}", f"='情景假设'!${ac}$31", GREEN, fmt=FM_PX)
        # 综合公式必须与引擎的 blend_methods 同构（fin v3 起亏损/微利情景 PE 腿
        # n.m.）：写死 AVERAGE(B:C) 会让 verify_report 的交叉核对假 FAIL。
        # 老 valuation.json（≤v2）无该键，回退旧行为（两腿全入）
        _bm = d["scenarios"][key].get("blend_methods") or ["pe", "ptbv"]
        _pairs = [(m, c_) for m, c_ in (("pe", "B"), ("ptbv", "C")) if m in _bm]
        _cells = [f"{c_}{r}" for _, c_ in _pairs]
        _nm_rows += [f"{label} 的 {n_}" for m, n_ in (("pe", "PE 法"), ("ptbv", "P/TBV 法")) if m not in _bm]
        _bw = d.get("blend_weights") or {}
        if any(abs(_bw.get(m, 1) - 1) > 1e-9 for m, _ in _pairs):
            _den = sum(_bw.get(m, 1) for m, _ in _pairs)
            _num = "+".join(f"{c_}{r}*{_bw.get(m, 1):g}" for m, c_ in _pairs)
            _f = f"=({_num})/{_den:g}" if _den > 0 else f"=AVERAGE({','.join(_cells)})"
        else:
            _f = f"=AVERAGE({','.join(_cells)})"
        c = put(ws, f"D{r}", _f, BLACK, fmt=FM_PX)
        c.fill = GREENFILL if r != 23 else REDFILL
        c.font = Font(name="Arial", bold=True, size=10)
        put(ws, f"E{r}", f"=D{r}/$B$4-1", BLACK, fmt=FM_PCT)
        put(ws, f"F{r}", f"=D{r}*(1+'情景假设'!${ac}$8)", BLACK, fmt=FM_PX)
        r += 1
    from openpyxl.formatting.rule import CellIsRule  # noqa: E402
    ws.conditional_formatting.add(
        "E21:E23", CellIsRule(operator="lessThan", formula=["0"],
                              font=Font(name="Arial", color="CC0000", bold=True)))
    ws.conditional_formatting.add(
        "E21:E23", CellIsRule(operator="greaterThan", formula=["0"],
                              font=Font(name="Arial", color="008000", bold=True)))
    _note24 = "注：一年后目标价 = 综合目标价 × (1+该情景 WACC)；justified P/TBV 为交叉参考不入综合"
    if _nm_rows:
        _note24 += ("；" + "、".join(_nm_rows)
                    + " n.m. 不入综合（亏损、微利，或有形账面值为负），该情景只剩另一条腿")
    put(ws, "A24", _note24, GREEN, border=False)
    _spread = " / ".join(f"{sc} {d['scenarios'][sc].get('method_spread') or '—'}x"
                         for sc in ("bear", "base", "bull"))
    put(ws, "A25", f"方法离散度（PE法 vs P/TBV法 max/min）：{_spread}——离散大时两法分歧大，"
                   "综合可信度降低", GREEN, border=False)
    # 诊断红旗区（0057 起 financials 有 warnings 通道：P/TBV 带检查）——与 standard
    # 相同的纪律：警告必须和 headline 数字同表出现，不能只活在引擎 stdout 里。
    # 全局块（0015）排最前：时效/期后事件是数据事实，读者先看它再看情景假设旗
    _row = 26
    _flags = ([("全局", lv, msg) for lv, msg in d.get("warnings_global") or []]
              + [(sc, lv, msg) for sc in ("bear", "base", "bull")
                 for lv, msg in d["scenarios"][sc].get("warnings", [])])
    if _flags:
        put(ws, f"A{_row}", "合理性红旗（engine diagnostics）：",
            Font(name="Arial", color="CC0000", bold=True, size=10), border=False)
        _row += 1
        for sc, lv, msg in _flags:
            put(ws, f"A{_row}", f"{'⛔' if lv == 'red' else '⚠'} [{sc}] {msg}",
                Font(name="Arial", color="CC0000" if lv == "red" else "B8860B", size=10),
                border=False)
            _row += 1
    put_notes(ws, _row)

    # ---------- 出处 ----------
    ws = wb.create_sheet("出处")
    ws.column_dimensions["A"].width = 30
    ws.column_dimensions["B"].width = 105
    put(ws, "A1", "数据出处与调整口径", TITLE, border=False)
    sources = [
        ("下载器 manifest", d["manifest"].strip()),
        ("XBRL companyfacts", f"https://data.sec.gov/api/xbrl/companyfacts/CIK*.json（{T}）"
                              "—— 总净收入/税前利润/净利/EPS/股东权益/商誉/无形资产/股本"),
        ("现价", f"yfinance {T} fast_info，{d['date']}：${M['price']}，市值 ${M['mcap']:,}M"),
        ("TTM 口径", "损益类=最近四个离散季度加总（Q4=年度-前三季）；无季度 XBRL 时退回最新财年"),
        ("调整后净利", d["adj_note"]),
        ("TBV 口径", f"股东权益−商誉−无形资产{_pref_note}，XBRL {M['tbv_asof']} 时点"),
        *_judge_row(),
        ("估值方法", "PE 法 + P/TBV 法（银行/券商 CFO 含贷款投放，FCFF DCF 不适用）；"
                    "justified P/TBV=(ROTE−g)/(WACC−g) 仅作交叉参考"),
        ("免责声明", "本报告为 sec-filing-downloader 项目的数据分析输出，"
                    "所有估值结果由假设驱动，不构成任何投资建议。"),
    ]
    r = 3
    for label, note in sources:
        put(ws, f"A{r}", label, BOLD)
        put(ws, f"B{r}", note, BLACK, wrap=True)
        r += 1

    os.makedirs(os.path.dirname(OUT) or ".", exist_ok=True)
    wb.save(OUT)
    print("saved:", OUT)
    sys.exit(0)

# ============================================================ 情景假设
ws = wb.active
ws.title = "情景假设"
ws.column_dimensions["A"].width = 30
for col in "BCD":
    ws.column_dimensions[col].width = 13
ws.column_dimensions["E"].width = 66

put(ws, "A1", f"{T} 情景假设与关键事实", TITLE, border=False)
put(ws, "A2", "黄色格 = 可调整的假设，改动后目标价公式自动重算；黑字 = 公式；出处见「出处」表。"
              "哪几种方法计入综合（主分部占比 85%、营业利润率 "
              f"{d['meta'].get('pe_opm_floor', 0.02):.1%} 这两条线）、反向 DCF、敏感性表、历史分位和红旗"
              "是引擎算好的，越过这些线请重跑", GREEN, border=False)
for cell, v in [("A3", "参数"), ("B3", "悲观 Bear"), ("C3", "合理 Base"), ("D3", "乐观 Bull"), ("E3", "依据（判断层，可人工复核）")]:
    put(ws, cell, v, BOLD, fill=HDRFILL)

params = [
    (f"{FWD} 营收增速 (vs TTM)", "g", FM_PCT, R["g"]),
    (f"{FWD} 营业利润率", "opm", FM_PCT, R["opm"]),
    ("正常化税率", "tax", FM_PCT, R.get("tax") or "推导见下方「TTM 调整后净利」的说明"),
    (f"目标 PE (对 {FWD} EPS)", "pe", '0"x"', R["pe"]),
    ("主分部 EV/EBIT 倍数", "m1", '0"x"', R["m1"]),
    ("次分部 EV/EBIT 倍数", "m2", '0"x"', R["rl"]),
    ("WACC", "wacc", FM_PCT, R["wacc"]),
    ("永续增长率", "tg", FM_PCT, "长期名义 GDP 附近"),
    ("DCF 起始增速 (第1年)", "g0", FM_PCT, "十年线性衰减起点，FCF利润率路径见 DCF 表"),
    ("DCF 第10年增速", "gN", FM_PCT, "线性衰减终点"),
]
r = 4
for label, key, fmt, note in params:
    put(ws, f"A{r}", label, BOLD)
    for col, sc in zip("BCD", ("bear", "base", "bull")):
        put(ws, f"{col}{r}", S[sc]["assumptions"][key], BLUE, fmt=fmt, fill=YELLOW)
    put(ws, f"E{r}", note, GREEN)
    r += 1
put(ws, "A14", "前瞻期(NTM)稀释股本 (M)", BOLD)
put(ws, "B14", d["meta"]["fwd_shares"], BLUE, fmt=FM_SH, fill=YELLOW)
put(ws, "E14", _fwd_note(d["meta"]), GREEN)
put(ws, "A15", "年化其他收益 ($M)", BOLD)
put(ws, "B15", d["other_income"], BLUE, fmt=FM_M, fill=YELLOW)
# other_income_note（0015）：校验层硬要求的推导口径（取自哪一行/剔了哪些一次性/
# 如何年化）此前被这里的通用文案顶掉——三处里唯一有出处的那句进不了报告。
# 老 valuation.json 无该字段时回退旧文案（与 rev0_note 的兼容手法一致）
put(ws, "E15", d.get("other_income_note") or "净利息及其他（正常化）；三情景共用",
    GREEN, wrap=True)
put(ws, "A16", "主分部利润占比", BOLD)
put(ws, "B16", d["meta"]["seg1_share"], BLUE, fmt=FM_PCT, fill=YELLOW)
put(ws, "E16", f"主分部={d['meta']['seg1']}；次分部={d['meta']['seg2']}", GREEN)

# 每股盈利是归普通股的；没有优先股的公司不出这一行
_pref = "-$B$17" if d["meta"].get("preferred_dividends") else ""
if _pref:
    put(ws, "A17", "优先股股息 (TTM, $M)", BOLD)
    put(ws, "B17", d["meta"]["preferred_dividends"], BLUE, fmt=FM_M)
    put(ws, "E17", "净利里归优先股等、不归普通股的部分；算 EPS 前先扣掉", GREEN)

put(ws, "A18", "关键事实（SEC XBRL / 财报原文，勿改）", H2, border=False)
facts_rows = [
    # 未取整的基准（老 valuation.json 没有）；显示格式仍是整数
    ("TTM 营收 ($M)", d.get("rev0_musd", d["ttm"]["revenue"]),
     d.get("rev0_note") or "XBRL 最近四个离散季度加总"),
    # override 生效时上一行的说明变成了营收的原文出处，"同上"会顺带宣称营业利润
    # 也来自滚动后的新闻稿——那时必须写回 XBRL 口径并标窗口
    ("TTM 营业利润 ($M)", d["ttm"]["op_income"],
     ("XBRL 最近四个离散季度加总" + STALE) if STALE else "同上"),
    ("TTM 报告净利 ($M)", d["ttm"]["net_income"], "含一次性项目的账面口径" + STALE),
    ("TTM 调整后净利 ($M)", d["adj_ni"], d["adj_note"]),
    ("TTM 经营现金流 ($M)", d["ttm"]["cfo"],
     "年度 + YTD 差额口径（10-Q现金流表为累计值）" + STALE),
    ("TTM 资本开支 ($M)", d["ttm"]["capex"], "同上"),
    (None, None, "CFO - Capex"),
    ("净现金 ($M)", d["meta"]["net_cash"], d["net_cash_note"]),
    ("稀释股本 (M)", d["meta"]["shares"], "最新季度加权稀释股数"),
]
r = 19
for label, v, note in facts_rows:
    if label is None:
        put(ws, f"A{r}", "TTM 自由现金流 ($M)", BOLD)
        put(ws, f"B{r}", "=B23-B24", BLACK, fmt=FM_M)
    else:
        put(ws, f"A{r}", label, BOLD)
        put(ws, f"B{r}", v, BLUE, fmt=FM_M if "股本" not in label else FM_SH)
    put(ws, f"E{r}", note, GREEN, wrap=True)
    r += 1
put(ws, "A28", "TTM 调整后 EPS", BOLD)
put(ws, "B28", f"=(B22{_pref})/B27" if _pref else "=B22/B27", BLACK, fmt=FM_EPS)
put(ws, "E28", "（调整后净利 − 优先股股息）/ 稀释股本" if _pref else "调整后净利 / 稀释股本", GREEN)
if HOLD:
    put(ws, "A29", "战略持股（折价+税后，$M）", BOLD)
    put(ws, "B29", HOLD, BLUE, fmt=FM_M)
    put(ws, "E29", f"账面 {_SH['carrying_musd']:,.0f}M → 折价（非上市 "
                   f"{_SH['discount']['private']:.0%}、上市不打折）、未实现收益按 {_SH['gain_tax']:.0%} 计税；"
                   "只加进 DCF 与 SOTP，PE 法不含。逐项："
                   + "；".join(f"{it['name']} {it['carrying_musd']:,.0f}→{it['net_musd']:,.0f}"
                              for it in _SH["items"] if it.get("counted")),
        GREEN, wrap=True)

put(ws, "A30", "情景计算（公式）", H2, border=False)
calc_rows = [
    (f"{FWD} 营收 ($M)", "=$B$19*(1+{c}4)", FM_M),
    (f"{FWD} 营业利润 ($M)", "={c}31*{c}5", FM_M),
    (f"{FWD} 净利 ($M)", "=({c}32+$B$15)*(1-{c}6)", FM_M),
    (f"{FWD} EPS", f"=({{c}}33{_pref})/$B$14" if _pref else "={c}33/$B$14", FM_EPS),
    ("PE 法目标价", "={c}34*{c}7", FM_PX),
]
for j, (label, f, fmt) in enumerate(calc_rows):
    rr = 31 + j
    put(ws, f"A{rr}", label, BOLD)
    for col in "BCD":
        put(ws, f"{col}{rr}", f.format(c=col), BLACK, fmt=fmt)

# ============================================================ DCF
ws = wb.create_sheet("DCF")
ws.column_dimensions["A"].width = 24
for col in "BCDEFGHIJK":
    ws.column_dimensions[col].width = 11
put(ws, "A1", f"{T} 十年两段式 FCFF DCF（基期=TTM营收；FCF利润率为可调输入）", TITLE, border=False)

COLS = "BCDEFGHIJK"
SCEN = [("悲观 Bear", "B", "bear", 3), ("合理 Base", "C", "base", 19), ("乐观 Bull", "D", "bull", 35)]
Y0 = 2027  # 第1年标签（NVDA FY28≈CY27 之类的差异在标签行说明，用 t+1..t+10 更通用）
for name, acol, key, r0 in SCEN:
    put(ws, f"A{r0}", f"—— {name} ——", H2, fill=HDRFILL)
    labels = ["年份 t+" + str(i + 1) for i in range(10)]
    put(ws, f"A{r0+1}", "预测期", BOLD)
    put(ws, f"A{r0+2}", "营收增速", BOLD)
    put(ws, f"A{r0+3}", "营收 ($M)", BOLD)
    put(ws, f"A{r0+4}", "FCF 利润率（可调）", BOLD)
    put(ws, f"A{r0+5}", "FCF ($M)", BOLD)
    put(ws, f"A{r0+6}", "折现值 ($M)", BOLD)
    for i, col in enumerate(COLS):
        put(ws, f"{col}{r0+1}", labels[i], BOLD, fill=HDRFILL)
        put(ws, f"{col}{r0+2}",
            f"='情景假设'!{acol}$12+('情景假设'!{acol}$13-'情景假设'!{acol}$12)*{i}/9",
            BLACK, fmt=FM_PCT)
        if i == 0:
            put(ws, f"{col}{r0+3}", f"='情景假设'!$B$19*(1+{col}{r0+2})", BLACK, fmt=FM_M)
        else:
            put(ws, f"{col}{r0+3}", f"={COLS[i-1]}{r0+3}*(1+{col}{r0+2})", BLACK, fmt=FM_M)
        put(ws, f"{col}{r0+4}", S[key]["assumptions"]["margins"][i], BLUE, fmt=FM_PCT, fill=YELLOW)
        put(ws, f"{col}{r0+5}", f"={col}{r0+3}*{col}{r0+4}", BLACK, fmt=FM_M)
        put(ws, f"{col}{r0+6}", f"={col}{r0+5}/POWER(1+'情景假设'!{acol}$10,{i+1})", BLACK, fmt=FM_M)
    tail = [
        ("显性期 PV 合计 ($M)", f"=SUM(B{r0+6}:K{r0+6})", FM_M),
        ("终值 ($M)", f"=K{r0+5}*(1+'情景假设'!{acol}11)/('情景假设'!{acol}10-'情景假设'!{acol}11)", FM_M),
        ("终值折现 ($M)", f"=B{r0+8}/POWER(1+'情景假设'!{acol}10,10)", FM_M),
        ("企业价值 EV ($M)", f"=B{r0+7}+B{r0+9}", FM_M),
        (("加：净现金 + 战略持股 ($M)", "='情景假设'!$B$26+'情景假设'!$B$29", FM_M) if HOLD
         else ("加：净现金 ($M)", "='情景假设'!$B$26", FM_M)),
        ("股权价值 ($M)", f"=B{r0+10}+B{r0+11}", FM_M),
        ("每股价值", f"=B{r0+12}/'情景假设'!$B$27", FM_PX),
    ]
    for j, (label, formula, fmt) in enumerate(tail):
        put(ws, f"A{r0+7+j}", label, BOLD)
        c = put(ws, f"B{r0+7+j}", formula, BLACK, fmt=fmt)
        if label == "每股价值":
            c.fill = GREENFILL
            c.font = Font(name="Arial", bold=True, size=10)

# 十年利润率是 DCF 里影响最大的假设，红旗也叫读者来看它的依据
if R.get("dcf_margin"):
    put(ws, "A51", "FCF 利润率依据：" + str(R["dcf_margin"]), GREEN, border=False)
put(ws, "A52", "敏感性分析（合理情景）：每股价值 = f(WACC, 永续增长率)", H2, border=False)
put(ws, "A53", "注：由 Python 估值引擎离线计算（同一公式）；改假设后以上方公式区为准", GREEN, border=False)
sens = d["sensitivity"]
# 同金融股分支：JSON 字符串键按 float 排，防负 g 时字典序错位
gs = sorted({g for row in sens.values() for g in row}, key=float)
put(ws, "A54", "WACC \\ 永续g", BOLD, fill=HDRFILL)
for j, g in enumerate(gs):
    put(ws, f"{'BCDEF'[j]}54", float(g), BOLD, fmt=FM_PCT, fill=HDRFILL)
for i, (w, row) in enumerate(sorted(sens.items(), key=lambda kv: float(kv[0]))):
    put(ws, f"A{55+i}", float(w), BOLD, fmt=FM_PCT, fill=HDRFILL)
    for j, g in enumerate(gs):
        put(ws, f"{'BCDEF'[j]}{55+i}", row[g], BLUE, fmt=FM_PX)

# ============================================================ 现价回报
def _ret_text(c):
    """隐含回报的一格 -> 数，或「低于 4.0%」「算不出」这样的文字。"""
    if c["state"] == "nm":
        return "算不出"
    return c["r"] if c["state"] is None else f"{'低于' if c['state'] == 'below' else '高于'} {c['r']:.1%}"


def _verdict(cell, c, need="$B$4"):
    """这一格比你要求的回报高还是低、差几个百分点。只知道上界或下界时，判得出才判。

    不写「达到 / 不够」：年化 9.2% 标「不够」会被读成坏结果，差多少才是有用的。"""
    if c["state"] is None:
        gap = f"ROUND(({cell}-{need})*100,1)"
        return (f'=IF(ISNUMBER({cell}),IF({gap}=0,"刚好达到",IF({gap}>0,"高 ","低 ")'
                f'&TEXT(ABS({gap}),"0.0")&" 个百分点"),"-")')
    if c["state"] == "nm":
        return "-"
    ok, word, a, b = (">=", "低", need, repr(c["r"])) if c["state"] == "below" else (
        "<=", "高", repr(c["r"]), need)
    return at_price_f(f'IF({need}{ok}{c["r"]!r},"至少{word} "&TEXT(({a}-{b})*100,"0.0")&" 个百分点","-")')


def _growth_note(need, bound, ours):
    """现价要求的起始增速比我们估计的高还是低。need 只是搜索边界时，判得出方向才判。"""
    if bound:
        sure = need >= ours if bound == "above" else need <= ours
        return ("要求更高，偏贵" if bound == "above" else "要求更低，偏便宜") if sure else "超出计算范围，判断不了"
    if abs(need - ours) <= 0.01:        # 差 1 个百分点以内，小于增速假设本身的误差
        return "差不多"
    return "要求更高，偏贵" if need > ours else "要求更低，偏便宜"


def at_price_f(expr):
    return f'=IF(\'摘要\'!$B$4={d["meta"]["price"]!r},{expr},"-")'


# 老 valuation.json 没有这个键，不出这张表
if d.get("implied_return"):
    from openpyxl.formatting.rule import FormulaRule
    _ir, _px = d["implied_return"], "'摘要'!$B$4"
    _rows, _nm = {r["growth"]: r for r in _ir["rows"]}, _ir.get("dcf_nm") or {}
    _names = {"zero": "零增长", "bear": "悲观", "base": "合理", "bull": "乐观"}
    _path = {k: "一直不增长" if k == "zero" else f"第 1 年 {r['g0'] * 100:.3g}%，第 10 年 {r['gN'] * 100:.3g}%" for k, r in _rows.items()}
    CENTER = Alignment(horizontal="center", vertical="center")
    WARN = Font(name="Arial", bold=True, color="C00000", size=10)

    def cell(ref, v, font=BLACK, **kw):
        put(ws, ref, v, font, **kw).alignment = CENTER

    ws = wb.create_sheet("现价回报")
    ws.sheet_view.showGridLines = False
    for col, w in zip("ABCDEF", (36, 26, 22, 20, 16, 22)):
        ws.column_dimensions[col].width = w
    put(ws, "A1", f"{T}：现价买入，长期平均每年赚多少", TITLE, border=False)
    _b = _rows["base"]["cells"]["base"]
    if "base" in _nm:
        put(ws, "A2", f"⚠ 下面的回报不要拿来做判断：{_nm['base'] or '自由现金流折现这条腿不成立'}", WARN, border=False)
    elif _b["state"] is None:
        put(ws, "A2", f'=IF(ISNUMBER($E$9),"按 ${d["meta"]["price"]:,.2f} 买入，合理情景下平均每年约赚 "&TEXT($E$9,"0.0%")'
                      '&"；你要求 "&TEXT($B$4,"0.0%")&"，"&$F$9,"改价后需重跑")', H2, border=False)
    else:
        put(ws, "A2", at_price(f"合理情景下的年化回报：{_ret_text(_b)}", _px), H2, border=False)
    put(ws, "A4", "你要求的年化回报", BOLD)
    cell("B4", S["base"]["assumptions"]["wacc"], BLUE, fmt=FM_PCT, fill=YELLOW)
    put(ws, "C4", "← 可以改，判断和颜色跟着变（默认 = 合理情景的 WACC）", GREEN, border=False)

    put(ws, "A6", "一、三种情景各赚多少", H2, border=False)
    for col, t in zip("ABCDEF", ("情景", "营收增速（逐年变化）", "10 年后营收",
                                 "第 10 年 FCF 利润率", "年化回报", "和你的要求比")):
        cell(f"{col}7", t, BOLD, fill=HDRFILL)
    for i, key in enumerate(("bear", "base", "bull"), 8):
        _c, _f = _rows[key]["cells"][key], BOLD if key == "base" else BLACK
        cell(f"A{i}", {"bear": "悲观（不是最坏情况）", "base": "合理（我们的估计）", "bull": "乐观"}[key], _f)
        cell(f"B{i}", _path[key], _f)
        cell(f"C{i}", S[key]["diagnostics"]["yrN_rev_multiple"] or "-", _f, fmt='"现在的 "0.0" 倍"')
        cell(f"D{i}", S[key]["assumptions"]["margins"][-1], _f, fmt=FM_PCT)
        cell(f"E{i}", at_price(_ret_text(_c), _px), _f, fmt=FM_PCT)
        cell(f"F{i}", "没有依据" if key in _nm else _verdict(f"$E${i}", _c), _f)

    put(ws, "A12", "二、反过来问：现价要求增长多快", H2, border=False)
    for col, t in zip("ABC", ("现价要求的起始增速", "我们估计的起始增速", "说明")):
        cell(f"{col}13", t, BOLD, fill=HDRFILL)
    _g, _bound = d["reverse_dcf"], d.get("reverse_dcf_bound")
    cell("A14", at_price({"above": f"高于 {_g:.0%}", "below": f"低于 {_g:.0%}"}.get(_bound, _g), _px), fmt=FM_PCT)
    cell("B14", S["base"]["assumptions"]["g0"], fmt=FM_PCT)
    cell("C14", "没有依据" if "base" in _nm else
         at_price(_growth_note(_g, _bound, S["base"]["assumptions"]["g0"]), _px))

    put(ws, "A16", "三、增长和利润率分开看" + ("" if _nm else "（绿 = 达到你的要求，红 = 低于要求）"), H2, border=False)
    cell("A17", "营收增速 ↓  /  利润率 →", BOLD, fill=HDRFILL)
    for col, key in zip("BCD", ("bear", "base", "bull")):
        cell(f"{col}17", f"{_names[key]} {S[key]['assumptions']['margins'][-1]:.1%}", BOLD, fill=HDRFILL)
    for i, key in enumerate(("zero", "bear", "base", "bull"), 18):
        cell(f"A{i}", f"{_names[key]}（{_path[key]}）" if key != "zero" else "一直不增长", BOLD, fill=HDRFILL)
        for col, m in zip("BCD", ("bear", "base", "bull")):
            cell(f"{col}{i}", at_price(_ret_text(_rows[key]["cells"][m]), _px), fmt=FM_PCT)
    if not _nm:
        # 条件格式的底色认 bgColor，用 GREENFILL 那种 fgColor 会一片白。文字格（「低于 4.0%」）不落在区间里，单独一条规则
        _ok, _no = PatternFill(bgColor="C6E7B8"), PatternFill(bgColor="F8CFCF")
        # 和上面「和你的要求比」一样按 0.1 个百分点取整，否则同一个 8.0% 上表「刚好达到」、下表标红
        for rule in (FormulaRule(formula=["AND(ISNUMBER(B18),ROUND(B18-$B$4,3)>=0)"], fill=_ok),
                     FormulaRule(formula=["AND(ISNUMBER(B18),ROUND(B18-$B$4,3)<0)"], fill=_no),
                     FormulaRule(formula=['AND(LEFT(B18,2)="低于",VALUE(MID(B18,4,9))<=$B$4)'], fill=_no),
                     FormulaRule(formula=['AND(LEFT(B18,2)="高于",VALUE(MID(B18,4,9))>=$B$4)'], fill=_ok)):
            ws.conditional_formatting.add("B18:D21", rule)
        for test, fill in (('OR(ISNUMBER(FIND("高",F8)),F8="刚好达到")', _ok), ('ISNUMBER(FIND("低",F8))', _no)):
            ws.conditional_formatting.add("F8:F10", FormulaRule(formula=[test], fill=fill))

    for i, t in enumerate(("看的时候记住",
                           "· 是长期平均，不是明年涨多少；假设错了，回报跟着错",
                           "· 悲观情景不是最坏情况，实际可能更差",
                           "· 负债高的公司，不等于股东回报；没扣股权激励，数字偏高",
                           "· 只作参考，不影响目标价；改了现价或假设要重跑"), 23):
        put(ws, f"A{i}", t, BOLD if i == 23 else GREEN, border=False)

# ============================================================ SOTP
ws = wb.create_sheet("SOTP")
ws.column_dimensions["A"].width = 30
ws.column_dimensions["B"].width = 46
for col in "CDE":
    ws.column_dimensions[col].width = 14
_sotp_title = f"{T} 分部加总 / 倍数法（基于 {FWD} 营业利润）"
if not d["meta"].get("sotp_in_blend", True):
    _sotp_title += " ——参考项，不入综合（主分部利润占比>=85%，与 PE 法为同一笔盈利）"
put(ws, "A1", _sotp_title, TITLE, border=False)
for cell, v in [("A3", "项目"), ("B3", "说明"), ("C3", "悲观"), ("D3", "合理"), ("E3", "乐观")]:
    put(ws, cell, v, BOLD, fill=HDRFILL)

AC = {"C": "B", "D": "C", "E": "D"}
rows = [
    (f"主分部营业利润 ($M)", d["meta"]["seg1"], "='情景假设'!{a}32*'情景假设'!$B$16", FM_M),
    ("主分部 EV/EBIT 倍数", "引用「情景假设」第8行", "='情景假设'!{a}8", '0"x"'),
    ("主分部估值 ($M)", "", "={c}4*{c}5", FM_M),
    ("次分部营业利润 ($M)", d["meta"]["seg2"], "='情景假设'!{a}32*(1-'情景假设'!$B$16)", FM_M),
    ("次分部倍数", "引用「情景假设」第9行", "='情景假设'!{a}9", '0"x"'),
    ("次分部估值 ($M)", "", "={c}7*{c}8", FM_M),
    (("净现金 + 战略持股 ($M)", "持股明细见「情景假设」第29行",
      "='情景假设'!$B$26+'情景假设'!$B$29", FM_M) if HOLD
     else ("净现金 ($M)", d["net_cash_note"][:44] + "…", "='情景假设'!$B$26", FM_M)),
    ("总权益价值 ($M)", "", "={c}6+{c}9+{c}10", FM_M),
    ("每股公允价值", "", "={c}11/'情景假设'!$B$27", FM_PX),
    ("现价", "可在「摘要」B4 修改", "='摘要'!$B$4", FM_PX),
    ("潜在收益", "", "={c}12/{c}13-1", FM_PCT),
]
for j, (label, desc, f, fmt) in enumerate(rows):
    rr = 4 + j
    put(ws, f"A{rr}", label, BOLD)
    put(ws, f"B{rr}", desc, GREEN)
    for col in "CDE":
        c = put(ws, f"{col}{rr}", f.format(a=AC[col], c=col), BLACK, fmt=fmt)
        if label == "每股公允价值":
            c.fill = GREENFILL
            c.font = Font(name="Arial", bold=True, size=10)

if R.get("sotp"):
    put(ws, "A20", "分部倍数依据：" + str(R["sotp"]), GREEN, border=False)

# ============================================================ 历史数据
ws = wb.create_sheet("历史数据")
ws.column_dimensions["A"].width = 22
for i in range(2, 11):
    ws.column_dimensions[get_column_letter(i)].width = 12
put(ws, "A1", f"{T} 历史财务数据（SEC XBRL companyfacts）", TITLE, border=False)

ha = d["history"]["annual"]
n = len(ha["labels"])
put(ws, "A3", "财年(期末) ($M)", BOLD, fill=HDRFILL)
for j, lab in enumerate(ha["labels"]):
    put(ws, f"{get_column_letter(2+j)}3", lab, BOLD, fill=HDRFILL)
for r_i, (label, key, fmt) in enumerate([("营收", "rev", FM_M), ("营业利润", "op", FM_M),
                                         ("净利润", "ni", FM_M), ("稀释 EPS（每普通股）", "eps", FM_EPS),
                                         ("经营现金流", "cfo", FM_M), ("资本开支", "capex", FM_M)], start=4):
    put(ws, f"A{r_i}", label, BOLD)
    for j in range(n):
        put(ws, f"{get_column_letter(2+j)}{r_i}", dash(ha[key][j]), BLUE, fmt=fmt)
put(ws, "A10", "自由现金流", BOLD)
put(ws, "A11", "营收 YoY", BOLD)
put(ws, "A12", "营业利润率", BOLD)
for j in range(n):
    col = get_column_letter(2 + j)
    put(ws, f"{col}10", calc(f"{col}8-{col}9", f"{col}8", f"{col}9"), BLACK, fmt=FM_M)
    if j > 0:
        p = get_column_letter(1 + j)
        put(ws, f"{col}11", calc(f"{col}4/{p}4-1", f"{col}4", f"{p}4"), BLACK, fmt=FM_PCT)
    put(ws, f"{col}12", calc(f"{col}5/{col}4", f"{col}5", f"{col}4"), BLACK, fmt=FM_PCT)

hq = d["history"]["quarterly"]
nq = len(hq["labels"])
put(ws, "A15", "近八个季度 ($M)", BOLD, fill=HDRFILL)
for j, lab in enumerate(hq["labels"]):
    put(ws, f"{get_column_letter(2+j)}15", lab, BOLD, fill=HDRFILL)
for r_i, (label, key) in enumerate([("营收", "rev"), ("营业利润", "op"), ("净利润", "ni")], start=16):
    put(ws, f"A{r_i}", label, BOLD)
    for j in range(nq):
        put(ws, f"{get_column_letter(2+j)}{r_i}", dash(hq[key][j]), BLUE, fmt=FM_M)
put(ws, "A19", "营业利润率", BOLD)
for j in range(nq):
    col = get_column_letter(2 + j)
    put(ws, f"{col}19", calc(f"{col}17/{col}16", f"{col}17", f"{col}16"), BLACK, fmt=FM_PCT)
put(ws, "A21", "注：期末日为各自财年/财季末；Q4 为年度减前三季推算。异常项见「摘要」注记。", GREEN, border=False)

# ============================================================ 摘要
if "现价回报" in wb.sheetnames:                 # 紧跟在摘要后面
    wb.move_sheet("现价回报", -wb.sheetnames.index("现价回报"))
ws = wb.create_sheet("摘要", 0)
ws.column_dimensions["A"].width = 27
for col in "BCDEFG":
    ws.column_dimensions[col].width = 14
ws.column_dimensions["H"].width = 72
put(ws, "A1", f"{d['name']} / {T} 估值分析", TITLE, border=False)
put(ws, "A2", f"sec-filing-downloader + SEC XBRL · {d['date']} · 分析工具输出，不构成投资建议", GREEN, border=False)
_caliber = "目标价口径：综合目标价 = 当前公允价值（锚定前瞻期 NTM 盈利与 DCF 现值，窗口见情景假设表）"
if d["meta"].get("adr_multiple", 1.0) != 1.0:
    _caliber += f"；价格为 ADR（1 ADR = {_adr_label(d['meta']['adr_multiple'])} 普通股，股本已折算）"
if d["meta"].get("currency", "USD") != "USD":
    _caliber += f"；申报货币 {d['meta']['currency']}，已按现汇折算美元"
put(ws, "A3", _caliber, GREEN, border=False)

put(ws, "A4", "现价（可改，涨跌幅联动）", BOLD)
put(ws, "B4", d["meta"]["price"], BLUE, fmt=FM_PX, fill=YELLOW)
put(ws, "A5", "市值 ($M)", BOLD)
put(ws, "B5", "=B4*'情景假设'!$B$27", BLACK, fmt=FM_M)
put(ws, "A6", "净现金 ($M)", BOLD)
put(ws, "B6", "='情景假设'!$B$26", GREEN, fmt=FM_M)
put(ws, "A7", "稀释股本 (M)", BOLD)
put(ws, "B7", "='情景假设'!$B$27", GREEN, fmt="#,##0")

_vin = d["meta"].get("vintage") or {}
if _vin:
    put(ws, "D4", "数据时效（价值投资第一检查项）", BOLD, fill=HDRFILL)
    put(ws, "E4", "", BOLD, fill=HDRFILL)
    put(ws, "D5", "最新报告期末", BOLD)
    put(ws, "E5", _vin["report_end"], BLACK)
    put(ws, "D6", "提交于", BOLD)
    put(ws, "E6", _vin["filed"], BLACK)
    put(ws, "D7", "距报告期(天)", BOLD)
    _c = put(ws, "E7", _vin["age_days"], BLACK, fmt="#,##0")
    if _vin["age_days"] > 120:
        _c.font = Font(name="Arial", color="CC0000", bold=True)
    if _vin.get("pending_8k_announced"):
        _c = put(ws, "D8", f"⚠ 业绩已公布({_vin['pending_8k_announced']} 8-K)", BOLD)
        _c.font = Font(name="Arial", color="CC0000", bold=True)
        _c = put(ws, "E8", "10-Q 未提交:以上定量指标仍基于上一报告期", BOLD)
        _c.font = Font(name="Arial", color="CC0000", bold=True)

put(ws, "A9", "关键指标", H2, border=False)
for cell, v in [("A10", "指标"), ("B10", "数值"), ("H10", "说明")]:
    put(ws, cell, v, BOLD, fill=HDRFILL)
metrics = [
    ("TTM 调整后 EPS", "='情景假设'!$B$28", FM_EPS, d["adj_note"]),
    ("调整后 Trailing PE", '=IF(B11>0,B4/B11,"n.m.")', FM_X, "现价 / TTM 调整后 EPS；亏损时不适用"),
    (f"{FWD} EPS（合理）", "='情景假设'!$C$34", FM_EPS, "合理情景假设下的前瞻期(NTM) EPS"),
    # base EPS<=0（近零利润守卫域）时 =B4/B13 会渲染负 PE 或 #DIV/0!——IF 判空，
    # 与 engine 的 fwd_pe=None 同一处置
    ("Forward PE（合理）", "=IF('情景假设'!$C$34<=0,\"n.m.\",B4/B13)", FM_X, ""),
    ("PEG（合理）", "=IF(AND(ISNUMBER(B14),'情景假设'!$C$4>0),B14/('情景假设'!$C$4*100),\"n.m.\")",
     "0.00", "Forward PE / 营收增速"),
    # TTM 营业利润为负时 EV/EBIT 是负倍数，会被当成"极便宜"读——与上面两格同一处置
    ("EV/EBIT (TTM)", "=IF('情景假设'!$B$20>0,(B5-B6)/'情景假设'!$B$20,\"n.m.\")", FM_X,
     "TTM 营业利润为负时不适用" + STALE),
    ("FCF 收益率 (TTM)", "='情景假设'!$B$25/B5", FM_PCT, STALE.lstrip("；")),
    ("反向 DCF 隐含增速（base 口径条件）",
     at_price({"above": f"高于 {d['reverse_dcf']:.0%}", "below": f"低于 {d['reverse_dcf']:.0%}"}
              .get(d.get("reverse_dcf_bound"), d["reverse_dcf"])), FM_PCT,
     "现价隐含的 DCF 起始增速（10年线性衰减）——条件于 base 的利润率路径与 WACC，"
     "base 假设错则此值同错；Python 引擎计算"
     + ("。反过来问「现价买入年化赚多少」见「现价回报」表" if d.get("implied_return") else "")
     + ("。答案在引擎的搜索范围（−20%~80%）以外" if d.get("reverse_dcf_bound") else "")),
]
# Rule of 40（fetch_facts 计算，engine 透传）：高倍数值不值得给的标尺——
# 静态值不联动（增速/利润率不在工作簿内），放 metrics 末行（第 19 行），
# 不移动任何 verify_report 交叉核对的单元格
_r40 = d.get("rule_of_40") or {}
if _r40.get("score_op") is not None or _r40.get("score_fcf") is not None:
    metrics.append((
        "Rule of 40（TTM）",
        _r40.get("score_op") if _r40.get("score_op") is not None else _r40["score_fcf"],
        "0.0",
        f"营收增速 {_r40.get('rev_g_ttm', 0):+.1%}"
        + (f" + 营业利润率 {_r40.get('opm_ttm', 0):.1%}" if _r40.get("opm_ttm") is not None
           else "（营业利润无数据，显示 FCF 口径）")
        + (f"；FCF 口径 {_r40['score_fcf']:.1f} 分" if _r40.get("score_fcf") is not None else "")
        + (f"（剔 SBC 后 {_r40['score_fcf_ex_sbc']:.1f}，SBC 占营收 "
           f"{_r40['sbc_margin_ttm']:.1%}）" if _r40.get("score_fcf_ex_sbc") is not None else "")
        + (f"。⚠ {_r40['caliber_note']}" if _r40.get("caliber_note") else "")
        + STALE + "。软件/平台类 >40 算优秀——分数低而倍数高 = 增速在烧钱换"))
r = 11
for label, v, fmt, note in metrics:
    put(ws, f"A{r}", label, BOLD)
    put(ws, f"B{r}", v, BLUE if isinstance(v, float) else BLACK, fmt=fmt)
    put(ws, f"H{r}", note, GREEN, wrap=True)
    r += 1

# v2：主分部利润占比 >= 0.85 时 SOTP 只作参考（与 PE 法同一笔盈利），综合 = PE/DCF 均值
_sotp_in = d["meta"].get("sotp_in_blend", True)
put(ws, "A20", "投资情景（三种方法 + 综合）" if _sotp_in
    else "投资情景（PE/DCF 综合；SOTP 为参考）", H2, border=False)
for j, h in enumerate(["投资情景", "PE 法目标价", "DCF 每股价值",
                       "SOTP 每股价值" if _sotp_in else "SOTP（参考，不入综合）",
                       "综合目标价", "距现价", "一年后目标价"]):
    put(ws, f"{get_column_letter(1+j)}21", h, BOLD, fill=HDRFILL)
scen_rows = [
    ("🚀 乐观 (Bull)", "D", "bull", "=DCF!$B$48", "=SOTP!$E$12"),
    ("⚖️ 合理 (Base)", "C", "base", "=DCF!$B$32", "=SOTP!$D$12"),
    ("🛡️ 悲观 (Bear)", "B", "bear", "=DCF!$B$16", "=SOTP!$C$12"),
]
r = 22
_nm_rows = []
for label, ac, key, dcf_f, sotp_f in scen_rows:
    put(ws, f"A{r}", label, BOLD)
    put(ws, f"B{r}", f"='情景假设'!${ac}$35", GREEN, fmt=FM_PX)
    put(ws, f"C{r}", dcf_f, GREEN, fmt=FM_PX)
    put(ws, f"D{r}", sotp_f, GREEN, fmt=FM_PX)
    # 综合公式必须与引擎的 blend_methods 同构：PE 腿 n.m. 的情景（近零/负利润
    # 守卫）不入综合，写死 AVERAGE(B:D) 会让 verify_report 的交叉核对假 FAIL。
    # 老 valuation.json 无该键，回退旧行为（pe+dcf+按降级开关的 sotp）
    _bm = (d["scenarios"][key].get("blend_methods")
           or ["pe", "dcf"] + (["sotp"] if _sotp_in else []))
    _pairs = [(m, c_) for m, c_ in (("pe", "B"), ("dcf", "C"), ("sotp", "D")) if m in _bm]
    _cells = [f"{c_}{r}" for _, c_ in _pairs]
    # 注释要如实说出哪条腿缺席：亏损情景 SOTP 腿也会被剔（op1<=0），只写"PE 腿"
    # 会让读表的人对不上 E 列公式。DCF 腿自 0023 起同样有 n.m. 通道（无现金流锚）
    _gone = [n_ for m, n_ in (("pe", "PE 法"), ("dcf", "DCF"), ("sotp", "SOTP"))
             if m not in _bm and (m != "sotp" or _sotp_in)]
    if _gone:
        _nm_rows.append(f"{label} 的 {'/'.join(_gone)}")
    # 权重非默认时综合=显式加权公式（与引擎 BLEND_W 同构），默认等权保持 AVERAGE
    _bw = d.get("blend_weights") or {}
    if any(abs(_bw.get(m, 1) - 1) > 1e-9 for m, _ in _pairs):
        _den = sum(_bw.get(m, 1) for m, _ in _pairs)
        _num = "+".join(f"{c_}{r}*{_bw.get(m, 1):g}" for m, c_ in _pairs)
        _bf = f"=({_num})/{_den:g}" if _den > 0 else f"=AVERAGE({','.join(_cells)})"
    else:
        _bf = f"=AVERAGE({','.join(_cells)})"
    c = put(ws, f"E{r}", _bf, BLACK, fmt=FM_PX)
    c.fill = GREENFILL if r != 24 else REDFILL
    c.font = Font(name="Arial", bold=True, size=10)
    put(ws, f"F{r}", f"=E{r}/$B$4-1", BLACK, fmt=FM_PCT)
    put(ws, f"G{r}", f"=E{r}*(1+'情景假设'!${ac}$10)", BLACK, fmt=FM_PX)
    r += 1
from openpyxl.formatting.rule import CellIsRule  # noqa: E402

ws.conditional_formatting.add(
    "F22:F24", CellIsRule(operator="lessThan", formula=["0"],
                          font=Font(name="Arial", color="CC0000", bold=True)))
ws.conditional_formatting.add(
    "F22:F24", CellIsRule(operator="greaterThan", formula=["0"],
                          font=Font(name="Arial", color="008000", bold=True)))
_note25 = "注：一年后目标价 = 综合目标价 × (1+该情景 WACC)，即公允价值按要求回报率滚动一年（未扣股息）"
if not _sotp_in:
    _note25 += f"；SOTP 不入综合（主分部利润占比 {d['meta']['seg1_share']:.0%} >= 85%，与 PE 法为同一笔盈利）"
if _nm_rows:
    _note25 += ("；" + "、".join(_nm_rows)
                + " n.m. 不入综合（近零/负利润、净负债超过企业价值、或 DCF 无现金流锚，"
                  "综合口径逐档不同，见红旗区）")
if HOLD:
    _pp = (S["base"].get("diagnostics") or {}).get("pe_plus_holdings")
    _note25 += (f"；DCF/SOTP 含战略持股每股 {_SH['per_share']}（PE 法不含"
                + (f"，PE 法+持股参考 base {_pp}" if _pp is not None else "") + "）")
put(ws, "A25", _note25, GREEN, border=False)
_mth = "三法" if _sotp_in else "PE/DCF 两法"
# 离散度后面跟上参与综合的腿区间（0023）：只报一个 max/min 比值，读者还是会把
# E 列那个点估计当精度读
_spread = " / ".join(
    f"{sc} {d['scenarios'][sc].get('method_spread') or '—'}x"
    + (f"（{d['scenarios'][sc]['blend_range'][0]:.1f}~"
       f"{d['scenarios'][sc]['blend_range'][1]:.1f}）"
       if d["scenarios"][sc].get("blend_range") else "")
    for sc in ("bear", "base", "bull"))
put(ws, "A26", f"方法离散度（同情景{_mth} max/min，括号内为参与综合的腿区间）：{_spread}"
               "——离散大说明各法分歧大，综合目标价可信度降低，"
               "应分别看各法并参考反向 DCF", GREEN, border=False)

# 价值交易区间：历史已实现 NTM PE 分位 × base 前瞻 EPS——与上方三情景互为对照
# （情景=基本面情景各自的公允价，bear 是 EPS↓×PE↓ 双压；这块回答「按该票自己的
# 历史倍数分布，base 盈利下会交易在哪个区间」）。PE 分位是引擎从 facts.pe_band
# 取的常量，价格行/距现价行是活公式（改 base EPS 或现价即联动）。
# 布局契约：块从 27 行起、价格行=起始行+3。verify_report 的检查列按同一 _qs 规则
# 动态推导（不再写死 D30），但行号仍以此为契约——改起始行须两边同步。
_row = 27
_tr = d.get("trading_range")
if _tr:
    # 标题带上盈利窗口：读者问"这个区间是多久的"，答案是盈利窗口那 12 个月，
    # 而不是"近3年"（那是倍数历史的长度）——两者此前挤在一个括号里必然被误读
    put(ws, f"A{_row}", "价值交易区间 —— 盈利窗口 "
        + (_tr.get("eps_window") or d["meta"].get("fwd_label") or "?")
        + f"（{_tr['window']}已实现 NTM PE 分位 × base 前瞻 EPS）",
        H2, border=False)
    _row += 1
    _qs = [q for q in ("10", "25", "50", "75", "90") if q in _tr["pe"]]
    put(ws, f"A{_row}", "历史 PE 分位", BOLD, fill=HDRFILL)
    for j, q in enumerate(_qs):
        put(ws, f"{get_column_letter(2+j)}{_row}", f"P{q}", BOLD, fill=HDRFILL)
    _row += 1
    put(ws, f"A{_row}", "PE (×)", BOLD)
    for j, q in enumerate(_qs):
        put(ws, f"{get_column_letter(2+j)}{_row}", _tr["pe"][q], BLUE, fmt=FM_X)
    _row += 1
    put(ws, f"A{_row}", "× base 前瞻 EPS", BOLD)
    for j in range(len(_qs)):
        col = get_column_letter(2 + j)
        put(ws, f"{col}{_row}", f"={col}{_row-1}*'情景假设'!$C$34", BLACK, fmt=FM_PX)
    _row += 1
    put(ws, f"A{_row}", "距现价", BOLD)
    for j in range(len(_qs)):
        col = get_column_letter(2 + j)
        put(ws, f"{col}{_row}", f"={col}{_row-1}/$B$4-1", BLACK, fmt=FM_PCT)
    _row += 1
    _sp = _tr.get("span") or {}
    put(ws, f"A{_row}", f"注：分位取自 {_tr['days']} 个交易日的逐日已实现 NTM PE"
                        + (f"，真实覆盖 {_sp['start']}~{_sp['end']}" if _sp.get("start") else "")
                        + (f"（止于 {_sp['lag_days']} 天前：ntm 口径要求该日之后满 4 个季度"
                           "已披露，最近约一年结构性无值——最近的倍数变化不在本分布内）"
                           if _sp.get("lag_days") else "")
                        + f"（basis={_tr['basis']}，一次性畸变窗口已双侧剔除"
                        + (f"；5年全窗中位 {_tr['full_window_p50']}x 供对照"
                           if _tr.get("full_window_p50") else "")
                        + "）。P25~P75 为核心区间——「按历史倍数该在哪交易」，"
                          "与上方情景估值（基本面公允价）分歧本身即是信号。",
        GREEN, border=False)
    _row += 1

    # ---- regime 失效红线（0010）：带外 + 滞后 >250 天时，区间的均值回归前提
    # 可能已失效（ISRG 实测 546~675 vs 现价 367 无任何警示）。红字置于区间块内，
    # 数字不改——注意不得动上方 27~30 行的布局契约（verify_report 钉着 {列}30）----
    if _tr.get("regime_note"):
        put(ws, f"A{_row}", "⛔ " + _tr["regime_note"],
            Font(name="Arial", color="CC0000", bold=True, size=10), border=False)
        _row += 1

    # ---- 现价当前位置 + 倍数回归归因（活公式：改现价/base EPS 即联动）----
    # 这是本块此前缺的另一半：目标 PE 锚在 P50 不代表便宜，市场当前付多少倍同样是
    # 事实。而且区间中位相对现价的涨幅按构造恒等于倍数回归幅度（EPS 消掉了）。
    if _tr.get("fwd_pe_now"):
        _c50 = get_column_letter(2 + _qs.index("50")) if "50" in _qs else "D"
        put(ws, f"A{_row}", "现价隐含前瞻倍数 (×)", BOLD)
        put(ws, f"B{_row}", "=$B$4/'情景假设'!$C$34", BLACK, fmt=FM_X)
        # 带外只给关系不给分位：_pctile_rank 把低于 P10 的一律截断成 10，
        # 直接显示会与"跌出下沿"的黄旗自相矛盾（PR #5 review）
        put(ws, f"C{_row}", at_price(_tr.get("fwd_pe_now_position") or ""), GREEN)
        put(ws, f"E{_row}", f"目标 PE {_tr['target_pe']:g}x", GREEN)
        put(ws, f"H{_row}", "价 ÷ base 前瞻 EPS。与本带同一分母概念（都是价÷未来12个月），"
                            "可直接比分位——不同于下方 trailing 对照", GREEN, wrap=True)
        _row += 1
        put(ws, f"A{_row}", "中位涨幅（纯倍数差距）", BOLD)
        put(ws, f"B{_row}", f"={_c50}30/$B$4-1", BLACK, fmt=FM_PCT)
        put(ws, f"H{_row}", "中位价/现价 − 1 = P50/现价隐含倍数 − 1 是恒等式："
                            "**给定同一个 base EPS 时**，现价与中位价用的是同一个分母，"
                            "两者之差只能是倍数之差，不能由盈利预测解释。"
                            "但这不等于「与盈利预测无关」——改 base EPS 会同比例移动"
                            "中位价（现价隐含倍数也随之变），本行数值会跟着变",
            GREEN, wrap=True)
        _row += 1

    # ---- 窗口内漂移：带子跨 3-5 年，regime 有没有在移动 ----
    _df = _tr.get("drift")
    if _df:
        put(ws, f"A{_row}", "窗口内漂移 (P50)", BOLD)
        put(ws, f"B{_row}", f"早段 {_df['early']['span']['start']}~{_df['early']['span']['end']}"
                            f"（{_df['early']['days']}天）", GREEN)
        put(ws, f"E{_row}", f"{_df['early']['p50']:.1f}x → {_df['late']['p50']:.1f}x"
                            f"（{_df['delta_pct']:+.1%}）", BLUE)
        put(ws, f"H{_row}", f"近段 {_df['late']['span']['start']}~{_df['late']['span']['end']}"
                            f"（{_df['late']['days']}天）。同一条带子内部的倍数中枢在移动时，"
                            "单一 P50 会把两个 regime 平均成一个看不出分歧的数", GREEN, wrap=True)
        _row += 1

    # ---- 双口径分位（0026）：两个读数并排，放在 trailing 明细之上 ----
    # 此前整张表只有一个分位数字，而它来自滞后一年的分布。四标的实测两者分歧很大
    # （GOOGL: NTM 第85百分位 vs trailing 低于P25），并排放才看得见。
    _tb = _tr.get("trailing_basis")
    if _tb:
        _ntm_lag = (_tr.get("span") or {}).get("lag_days")
        put(ws, f"A{_row}", "双口径分位（不可相减）", BOLD)
        put(ws, f"B{_row}", f"① NTM：{_tr.get('fwd_pe_now_position') or 'n/a'}"
                            + (f"（滞后 {_ntm_lag} 天）" if _ntm_lag else ""), BLUE)
        put(ws, f"E{_row}", f"② trailing：{_tb['current']:.1f}x {_tb['position']}"
                            + (f"（滞后 {_tb['lag_days']} 天）"
                               if _tb.get("lag_days") is not None else ""), BLUE)
        put(ws, f"H{_row}", "两者分母不同（未来12个月 vs 过去12个月），差着一个 EPS "
                            "增速因子，**不可相减、不可合并成一个数**。分别读："
                            "① 回答『相对一年前的前瞻估值分布贵不贵』，"
                            "② 回答『相对最近一年的估值水平贵不贵』。"
                            "两者分歧大 = 这一年里发生过重定价，而那正是 ① 看不见的。"
                            "注意 ② 的滞后也要看：畸变过滤器会剔掉含一次性损益的窗口，"
                            "带一次性重估的票（如持 Anthropic 股权的）两个口径会被"
                            "同一笔损益同时堵住", GREEN, wrap=True)
        _row += 1

    # ---- 营业线口径带（0031）：参考读数，放在双口径分位之下 ----
    _ob = _tr.get("op_band")
    if _ob:
        _eq = _ob.get("gaap_pe_equiv") or {}
        put(ws, f"A{_row}", "营业线口径带（参考，不是锚）", BOLD)
        put(ws, f"B{_row}", f"现价 {_ob['now_pe']:.1f}x → {_ob['now_position']}"
                            + (f"（滞后 {_ob['lag_days']} 天" if _ob.get("lag_days") else "")
                            + (f"，比 GAAP 带少 {_ob['lag_gain_days']} 天）"
                               if _ob.get("lag_gain_days") else
                               ("）" if _ob.get("lag_days") else "")), BLUE)
        put(ws, f"E{_row}", f"中枢价 {_ob['px']['50']}"
                            + (f"（≈ GAAP PE {_eq['50']:.1f}x）" if _eq.get("50") else "")
                            + f"；P25~P75 {_ob['px']['25']}~{_ob['px']['75']}", BLUE)
        put(ws, f"H{_row}", "分母 = 营业利润 ×(1−21%) ÷ 稀释股数：营业线以下的一次性项目"
                            "（养老金结算、税务结案、股权重估）不再打断分母，所以滞后通常比"
                            "上方 GAAP 带短、能看见更近的定价。21% 只是展示常数、在价格里"
                            "严格约掉；倍数**不可**与 GAAP PE 直接比，比较请看每股价格与"
                            "等价 GAAP PE。它不进任何腿、不改目标价——base PE 仍锚 GAAP 带",
            GREEN, wrap=True)
        _row += 1

    # ---- 无滞后 trailing 对照：补上主带看不见的最近一年 ----
    _tn = _tr.get("trailing_nolag")
    if _tn:
        _tnp = {str(k): v for k, v in (_tn.get("pctiles") or {}).items()}
        _g = _tr.get("trailing_ntm_eps_growth")
        _gap = _tn.get("gap_since_main_band")
        put(ws, f"A{_row}", "⚠ 无滞后对照（trailing 口径）", BOLD)
        put(ws, f"B{_row}", f"{_tn['span']['start']}~{_tn['span']['end']}", GREEN)
        put(ws, f"E{_row}", (f"P50 {_tnp['50']:.1f}x，最新 {_tn['current']:.1f}x"
                             if _tnp.get("50") else f"最新 {_tn['current']:.1f}x"), BLUE)
        put(ws, f"H{_row}", "trailing = 价 ÷ **过去** 12 个月 EPS，与上方 NTM 口径"
                            "（价 ÷ 未来 12 个月）差约一个增长率，**不可直接相减**"
                            + (f"。换算因子是 **EPS 增速**（建模 NTM EPS ÷ GAAP TTM EPS = "
                               f"{_g:+.0%}），不是营收增速——两者在利润率扩张/回购的票上"
                               f"会显著分叉。折成 NTM 可比口径约 "
                               f"{_tnp['50'] / (1 + _g):.1f}x"
                               "（⚠ 这是**点估计**：该因子随盈利周期摆动，取生产带里"
                               "trailing 与 NTM 都有值的重叠日实测，极差 1.5~3.8x、"
                               "逐年中位可在 0.7~2.2 之间跳。用它折算整段分布不成立，"
                               "只能当同一天的粗略对照——要比位置请看上方双口径分位）"
                               if _g is not None and _tnp.get("50") else "")
                            + (f"；主带盲区那段（{_gap['span']['start']}~{_gap['span']['end']}，"
                               f"{_gap['days']}天）trailing P50 {_gap['p50']:.1f}x"
                               + (f" ≈ NTM 可比 {_gap['p50'] / (1 + _g):.1f}x"
                                  if _g is not None else "")
                               if _gap else ""), GREEN, wrap=True)
        _row += 1
    _row += 1

# v2 诊断红旗区：engine diagnostics 的 red/yellow 警告逐条落进摘要——
# 警告和 headline 数字必须出现在同一张表上，不能只活在引擎 stdout 里。
# 全局块（0015）排最前：时效/期后事件/带滞后是三情景共有的数据事实，
# 此前全挂 base 下，bear/bull 读起来"干净"——九个评审 agent 共同点名的误导
_flags = ([("全局", lv, msg) for lv, msg in d.get("warnings_global") or []]
          + [(sc, lv, msg) for sc in ("bear", "base", "bull")
             for lv, msg in d["scenarios"][sc].get("warnings", [])])
if _flags:
    put(ws, f"A{_row}", "合理性红旗（engine v2 diagnostics——⛔ 项请判断层改过一次后仍没解决）：",
        Font(name="Arial", color="CC0000", bold=True, size=10), border=False)
    _row += 1
    for sc, lv, msg in _flags:
        put(ws, f"A{_row}", f"{'⛔' if lv == 'red' else '⚠'} [{sc}] {msg}",
            Font(name="Arial", color="CC0000" if lv == "red" else "B8860B", size=10),
            border=False)
        _row += 1

put_notes(ws, _row)

# ============================================================ 出处
ws = wb.create_sheet("出处")
ws.column_dimensions["A"].width = 30
ws.column_dimensions["B"].width = 105
put(ws, "A1", "数据出处与调整口径", TITLE, border=False)
# 战略持股（0033）：申报过就留一行出处（含未计入的项与原因），没申报则不出这一行
_SH_STATUS = {"counted": "已计入 DCF 与 SOTP",
              "over_cap": "申报账面值超过 XBRL 投资类科目上限，未计入",
              "unverified": "XBRL 无投资类科目可核对，未计入",
              "no_source": "申报金额在 XBRL 和财报原文里都找不到，未计入",
              "none_eligible": "申报项均已在净现金或营业利润里，未另加"}
_sh_rows = ([("战略持股", _SH_STATUS.get(_SH.get("status"), "") + "："
              + "；".join(f"{it['name']}（{it.get('reason') or '计入'}"
                         + (f"，核对：{it['evidence']}" if it.get("evidence") else "")
                         + (f"，上市状态按财报改为{'上市' if it['kind'] == 'public' else '非上市'}"
                            if it.get("declared_kind") else "") + "）"
                         for it in _SH.get("items") or []))] if _SH else [])
_FL = d.get("finance_lease") or {}
_fl_rows = ([("融资租赁负债", f"{_FL['liability_musd']:,}M（{_FL['asof']}，XBRL）。"
              + ("已在净现金里扣除" if _FL["in_net_cash"] else
                 f"未从净现金扣除；扣掉的话 DCF 每股少 {_FL['per_share']}，"
                 f"base 综合目标价约少 {_FL['blend_per_share']}"))] if _FL else [])
sources = [
    ("下载器 manifest", d["manifest"].strip()),
    ("XBRL companyfacts", f"https://data.sec.gov/api/xbrl/companyfacts/CIK*.json（{T}）—— 营收/营业利润/净利/EPS/CFO/Capex/现金/债务/股本"),
    ("现价", f"yfinance {T} fast_info，{d['date']}：${d['meta']['price']}，市值 ${d['meta']['mcap']:,}M"),
    ("TTM 口径", "损益类=最近四个离散季度加总（Q4=年度-前三季）；现金流类=最新年度+本财年YTD-上年同期YTD（10-Q现金流表为累计口径）"),
    ("调整后净利", d["adj_note"]),
    ("净现金", d["net_cash_note"]),
    *_fl_rows,
    *_sh_rows,
    # 与 adj_note/net_cash_note 同级的推导出处（0015）——老 valuation.json 缺字段时回退通用口径
    ("年化其他收益", d.get("other_income_note") or "净利息及其他（正常化）；三情景共用"),
    ("估值语义版本", (f"semantics_version={d.get('semantics_version', 1)}"
                     + ("（v5, 2026-12-26：v4 之上，天生薄利但年年为正的公司（药品分销、超市）按自己的历史"
                        "定界线，PE/DCF 腿不再一律按 2% 剔除；SOTP 腿算出负数时退出综合；EPS 扣优先股股息；"
                        f"config 声明版本 v{d.get('config_semantics_version', 1)}）"
                        if d.get("semantics_version", 1) >= 5 else
                        "（v4, 2026-09-06：v3 之上服务器前置注入十年 FCF 锚表、"
                        "OI&E 组件与税前−营业利润残差行、期后 filing 索引——"
                        "终值 margins 与 other_income 的锚来源改变；"
                        f"config 声明版本 v{d.get('config_semantics_version', 1)}；"
                        "注入前(≤v3)与注入后(v4) 样本不可直接混聚）"
                        if d.get("semantics_version", 1) >= 4 else
                        "（v3, 2026-08-14：v2 之上 base 目标 PE 默认锚历史 NTM 带"
                        "近3年子窗 P50、偏离 ±15% 须给证据；"
                        f"config 声明版本 v{d.get('config_semantics_version', 1)}；"
                        "锚前(≤v2)与锚后(v3) 的倍数假设与目标价水平不可直接对比）"
                        if d.get("semantics_version", 1) >= 3 else
                        "（v2, 2026-07-22：跨情景一致性规则 / SOTP 降级 / 诊断红旗；"
                        f"config 声明版本 v{d.get('config_semantics_version', 1)}；"
                        "v1 与 v2 的倍数假设与综合口径不可直接对比）"
                        if d.get("semantics_version", 1) >= 2 else
                        "（v1：情景盈利×情景倍数，三法均值，无一致性联动）"))),
    *_judge_row(),
    ("免责声明", "本报告为 sec-filing-downloader 项目的数据分析输出，所有估值结果由假设驱动，不构成任何投资建议。"),
]
r = 3
for label, note in sources:
    put(ws, f"A{r}", label, BOLD)
    put(ws, f"B{r}", note, BLACK, wrap=True)
    r += 1

os.makedirs(os.path.dirname(OUT) or ".", exist_ok=True)
wb.save(OUT)
print("saved:", OUT)
