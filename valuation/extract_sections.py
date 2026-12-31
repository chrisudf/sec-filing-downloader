# -*- coding: utf-8 -*-
"""从 10-K/10-Q HTML 里定位估值判断层需要的关键章节，输出精简 JSON。

用法: python extract_sections.py [--text-out TEXT.json] OUT.json FILE1.htm [FILE2.htm ...]
（--text-out：另存每份财报的全文纯文本，引擎拿它核对战略持股金额的出处）
关键词由代码固定——分部表、税率、资本开支指引、流动性、其他收益（一次性项目线索）。
每个命中只保留前后一段文本，控制总量（LLM 判断层不需要全文）。
"""
import json
import re
import sys

from bs4 import BeautifulSoup

# v2（2026-07-22）：关键词分两个通道。fact = 财务事实/口径；risk = 恶化信号。
# risk 命中多为风险因素章节的假设性模板文（"可能发生减值"）或会计机制说明——
# A/B 实测（NVDA，5+5 sonnet 采样）显示不加区分地混入 8 条/8.5k 字符风险文本时
# 判断层无法稳定区分"模板披露"与"已发生事件"；打上 channel 标签后由 prompt 明确
# "无已发生金额不构成恶化证据"，保留对真实 going concern/信贷拨备的捕获能力。
KEYWORDS = [
    "Segment income", "reportable segments", "income (loss) from operations by segment",
    "effective tax rate", "one-time", "Other income (expense), net",
    # 0024：以下三条补的是「XBRL 算得出、附注才解释得清」的盲区，**必须排在
    # 靠前位置** —— fact 通道按列表顺序消耗预算，排在尾部的关键词会被前面的
    # 挤掉（首版就放在末尾，实测 META 只有 useful li 挤进来，另两条 0 命中）。
    # 会计估计变更（尤其服务器折旧年限）既不动 ni/op 比值（在营业线之内）、
    # 也不动 FCF（非现金），一次性探测器与 ANOM_K 季度离群检测**两个都看不见**
    # ——它是永久平滑的 run-rate 位移，每季等量，没有哪一季偏离中位。
    # 2026-09-19 实测同一个月两只票反向：AMZN 服务器 6→5 年（FY25 折旧 +1.4B、
    # 净利 -1.0B，"primarily impacted our AWS segment"）、META →5.5 年
    # （折旧 -2.92B、净利 +2.59B = +1.00/股 ≈ FY25 EPS 的 4.3%）。
    # ⚠️ 关键词的**特异性**比预算重要得多，这一条是 2026-09-19 四标的实测出来的：
    #   change in estimate   META 1 次 / AMZN 1 次 —— 那一次就是量化那句
    #   accounting estimate  META 12 次 / AMZN 6 次（多为小节标题与样板）
    #   useful li            META 32 次 / AMZN 16 次（绝大多数是政策样板）
    # MAX_HITS 取的是**前 N 次出现**不是最相关的 N 次，而 META 的量化披露排在
    # `useful li` 的第 8 次 —— 前 3 次全是交叉引用，一个数字都没有。实测：
    #   只抬预算到 200k            -> 三个目标数字一个都拿不到
    #   只按"含金额"给摘录排序      -> 拿到 1/3
    #   加这一条特异关键词（+3 字符）-> 拿到 2/3，覆盖率还从 9.2 升到 9.8
    # 结论：宽泛关键词靠预算砸不出量化披露，特异关键词一跳就到。加关键词时先数
    # 它在全文里出现几次——次数越少越值钱。
    # （首版误把 "change in estimate" 判成"匹配不上"并换成 "accounting estimate"，
    #   实际是它被排在列表末尾饿死了，0 命中的原因是预算不是拼写。）
    "change in estimate", "useful li", "accounting estimate", "free cash flow",
    "capital expenditures", "Cash, cash equivalents, and marketable securities",
    "Cash and marketable investments", "repurchase", "guidance", "expect revenue",
]
# 基本面恶化信号——价值投资场景下判断层必须看到这些（若存在），但走独立 risk 通道
KEYWORDS_RISK = [
    "impairment", "restructuring", "going concern", "material weakness",
    "provision for credit losses", "covenant",
]
# subsequent 通道（2026-08-31）：期后资本事件是 post_period_capital_events 这个
# **必填**字段的唯一事实来源，却此前没有任何关键词专门抓它——只能靠别的命中窗口
# 顺带扫到。AMZN 2026-08-31 实测：摘录正好断在
#   "...$13.7 billion invested in Q2 2026. Subsequent to June 30, 20"
# 金额落在 CTX_AFTER=900 之外，于是判断层拿不到原文里明写的
#   期后 OpenAI $21.3B、期后发债 $25.0B
# 只能抓它能看见的最后一个数字 $13.7B（且诚实标注"excerpt 未完整量化"）。
# **判断层没错，它的输入被截断了。**
# 先找附注标题「Subsequent Event」；「Subsequent to」后面得跟着日期或期末字样才算（AMZN 写
# 「Subsequent to June 30, 2026, we issued …」）。MSFT 10-K 2026-06-30 里前两次出现是高管简历的
# 「subsequent to her appointment」和收入确认的「subsequent to invoicing」，把这一格占满了
KEYWORDS_SUBSEQ = ["Subsequent Event", "Subsequent to"]
_SUBSEQ_DATED = re.compile(
    r"subsequent\s+to\s+(?:(?:the|our)\s+)?(?:(?:end|close)\s+of\b|(?:fiscal|calendar)\b|"
    r"(?:year|quarter|period|month)[-\s]*end|(?:balance\s+sheet|reporting)\s+(?:date|period)\b|"
    r"(?:jan|feb|mar|apr|may|jun|jul|aug|sep|oct|nov|dec)[a-z]*\.?\s+\d)", re.I)
CTX_BEFORE, CTX_AFTER, MAX_HITS, MAX_TOTAL = 150, 900, 3, 45_000
FRESH_MIN = 200      # 去掉和前面重复的部分后不到这么长，就不单列一条
# 期后段落常一口气列好几笔（AMZN 那两条相隔上千字符），900 不够；
# 预算从 per_file 里**预留**而不是外加，总量不变、不撑大 prompt。
CTX_AFTER_SUBSEQ, SUBSEQ_RESERVE = 1_400, 4_000
# risk 也要留配额：加了 subsequent 之后 fact 会先把 per_file 吃满，risk 直接掉到 0 条
# （AMZN 实测 2 -> 0）。risk 多是模板披露没错，但**静默吃掉一整个通道**和这一系列
# PR 在修的毛病是同一个。留一小格，让每个通道都有代表。
RISK_RESERVE = 2_500
# fact 也要有保底：file_total 是跨通道累计的，subsequent 的上限若只看
# SUBSEQ_RESERVE，多文件时（>=7 个文件 per_file<=6428）两条 "Subsequent to"
# 模板文（各 ~1.5k）就把 fact 的上限（per_file - RISK_RESERVE）整个垫掉
# ——流动性/现金通道被饿死，恰是这套分通道预算要保护的对象（运行期已复现
# 7/9/10 文件 fact=0）。不变量：**每个通道的预留在任意文件数下都要兑现**
# ——subsequent 的上限再被 per_file - RISK_RESERVE - FACT_MIN 封顶，
# per_file 太小时宁可牺牲 subsequent（它本就是可选段落，0 条是合法输出）。
FACT_MIN = 2_000

# other_info 通道（2026-12-17）：10-Q Item 5 / 10-K Item 9B「Other Information」是公司把
# 没单发 8-K 的重大事项写进定期报告的地方，没有固定关键词可抓。TSLA 10-Q 2026-09-30 实测：
# 董事会成立特别委员会研究与 SpaceX 的关系（含可能合并）只写在这里，判断层完全没看到。
# 这一节多数时候只有高管 10b5-1 减持计划的例行披露，按句滤掉，剩不下内容就不出这一条。
# 在 per_file **之外**另加：占用原预算的话，AMZN / TSLA 的 capital expenditures 摘录会被挤掉
# （实测），而 24 份 10-K/10-Q 里只有 5 份这一节有实质内容，prompt 最多长 2.5k 字符/份。
OTHER_INFO_MAX, OTHER_INFO_MIN = 2_500, 120
_OTHER_INFO_HEAD = re.compile(r"item\s*(?:5|9B)\s*[.:—–-]?\s*other\s+information\b\.?", re.I)
_OTHER_INFO_END = re.compile(r"\bitem\s*(?:6|9C)\b(?!\.\d)", re.I)
_OTHER_INFO_SPAN = 40_000       # 找不到下一节标题就不当作这一节（正文里的交叉引用）
_INSIDER_PLAN = re.compile(
    r"10b5-1|trading\s+(?:arrangement|plan)|affirmative\s+defense|Section\s+16\b|"
    r"Rule\s+16a-1|sell[- ]to[- ]cover|plan\s+participant", re.I)
# 减持计划的后续句子不再提 10b5-1，只能靠这些松一点的说法认；增发（ATM）和并购条款也会用到
# 它们，所以句子里有发行/并购字眼时不滤
_INSIDER_PLAN_LOOSE = re.compile(
    r"\bRSUs?\b|\bvest(?:s|ed|ing)?\b|shares\s+(?:that\s+may|to)\s+be\s+sold|"
    r"(?:sale|sell)\b.{0,60}\bup\s+to\b|\bnet\s+shares\b|aggregate\s+(?:number|of\s+up)|"
    r"plan(?:[’']s)?\s+(?:will|provides|specifies|maximum)|"
    r"arrangement[’']s\s+expiration|first\s+trade|\bAdoption\s+\d", re.I)
_DEAL = re.compile(
    r"at[- ]the[- ]market|sales\s+agent|(?:sales|purchase|merger|credit|loan)\s+agreement|offering|"
    r"underwrit|merger|acqui(?:re|sition)|business\s+combination|private\s+placement|"
    r"\$\s*[\d.,]+\s*(?:billion|million)", re.I)
_SENT_MIN = 40      # 「Mr.」「Andrew R.」这类断句碎片


def _is_insider_plan(sentence):
    return bool(_INSIDER_PLAN.search(sentence)
                or _INSIDER_PLAN_LOOSE.search(sentence) and not _DEAL.search(sentence))


def other_information(text):
    """Other Information 一节里除高管减持计划之外的内容；没有就返回空串。

    标题会出现好几次（目录、正文里的交叉引用、正文），真正的那一节在最后。"""
    body = ""
    for m in _OTHER_INFO_HEAD.finditer(text):
        end = _OTHER_INFO_END.search(text, m.end(), min(len(text), m.end() + _OTHER_INFO_SPAN))
        if end:
            body = text[m.end():end.start()].strip()
    kept = " ".join(x for x in re.split(r"(?<=[.;•])\s+(?=[A-Z“\"(])", body)
                    if len(x) >= _SENT_MIN and not _is_insider_plan(x))
    return kept if len(kept) >= OTHER_INFO_MIN else ""


# segment 通道（2026-12-25）：分部利润表。MSFT 10-Q 2026-09-30 实测：表在 Note 16 和 MD&A 里各有
# 一张，"reportable segments" 的前 3 次命中都没扫到它，两个模型都只能猜 seg1_share（88% / 92%，
# 实际 88.3%）。表头用词各家不同，不靠关键词，靠财报自己的 iXBRL 标签：某张表里有「分部」轴上的
# 利润类事实，就是这张表。和 other_info 一样在 per_file **之外**另加，不挤别的摘录。
SEGMENT_MAX, SEGMENT_TABLES = 3_000, 2
_SEG_PROFIT = re.compile(r"Profit|OperatingIncome|IncomeLoss|Contribution", re.I)
_SEG_NOT_PROFIT = re.compile(r"Comprehensive", re.I)     # 别加 Tax：税前利润的标签里就有它


def segment_tables(soup):
    """财报里至少两个分部报了利润的表（按出现顺序）-> 纯文本列表。没有 iXBRL 标签就返回空。

    要在摘掉 ix:header 之前调用：分部轴写在那里面的 context 里。"""
    members = {}
    for c in soup.find_all(re.compile(r"(?:^|:)context$")):
        for m in c.find_all(re.compile(r"(?:^|:)explicitmember$")):
            if (m.get("dimension") or "").endswith("StatementBusinessSegmentsAxis"):
                members[c.get("id")] = m.get_text(strip=True)
    tables = {}
    for x in soup.find_all("ix:nonfraction") if members else ():
        member, name = members.get(x.get("contextref")), x.get("name") or ""
        if not member or not _SEG_PROFIT.search(name) or _SEG_NOT_PROFIT.search(name):
            continue
        table = x.find_parent("table")
        if table is not None:
            tables.setdefault(id(table), (table, set()))[1].add(member)
    out, used = [], 0
    for table, found in tables.values():
        if len(found) < 2 or len(out) == SEGMENT_TABLES:
            continue
        text = re.sub(r"\s+", " ", table.get_text(" ", strip=True))
        if out and used + len(text) > SEGMENT_MAX:
            break
        if len(text) > SEGMENT_MAX:
            text = text[:SEGMENT_MAX] + "…[表未完，已截断]"
        if text not in out:
            out.append(text)
            used += len(text)
    return out


# lease 通道（2026-12-25）：已签约、尚未开始的租约不在资产负债表上，XBRL 也常没有，只写在附注里。
# MSFT 10-Q 2026-09-30 有 $364.6B，摘录完全没扫到。多数写「not (yet) commenced」，
# Oracle 写「$263 billion of additional lease commitments … not reflected on our … balance sheets」；同一个数在 MD&A
# 和附注各写一次，还有无关的小额预付款，所以按窗口里最大的金额排，取前 LEASE_HITS 段。也不占 per_file。
LEASE_HITS, LEASE_BEFORE, LEASE_AFTER = 2, 250, 400
_LEASE_FUTURE = re.compile(
    r"\bnot\s+(?:yet\s+)?commenced\b"
    r"|\badditional\s+(?:\w+\s+){0,3}leases?\s+(?:commitments|obligations)\b"
    r"(?=.{0,300}?\bnot\s+(?:yet\s+)?(?:been\s+)?(?:reflected|recorded|recognized|included)\b)", re.I | re.S)
_LEASE_AMOUNT = re.compile(r"\$\s*([\d,.]*\d)\s*(billion|million)|(?<![\d.,$])(\d{1,3}(?:,\d{3})+)(?![\d.])", re.I)


def future_leases(text):
    """尚未开始的租约段落（带金额的），最多 LEASE_HITS 段。"""
    found = []
    for m in _LEASE_FUTURE.finditer(text):
        a, b = max(0, m.start() - LEASE_BEFORE), min(len(text), m.end() + LEASE_AFTER)
        snippet = text[a:b]
        if not re.search(r"\bleases?\b", snippet, re.I):
            continue
        size = max((float(n.replace(",", "")) * (1000 if unit.lower() == "billion" else 1) if n
                    else float(bare.replace(",", ""))
                    for n, unit, bare in _LEASE_AMOUNT.findall(snippet)), default=0)
        if size:
            found.append((size, a, b, snippet))
    out = []
    for size, a, b, snippet in sorted(found, key=lambda x: -x[0]):
        if len(out) < LEASE_HITS and all(b <= x or a >= y for x, y, _ in out):
            out.append((a, b, snippet))
    return [s for _, _, s in out]


# holding 通道（2026-12-31）：战略持股的附注说明。TSLA 2026-12-17 实跑：10-Q 写明 SpaceX 普通股就是
# 原来的 xAI 优先股、已经 IPO，摘录里一句都没有，判断层把它写成私募、又把 xAI 当成另一笔待交割的投资。
# 数值有程序按层级表纠正，文字没有。按句挑：说投资、带金额、且写明是哪类股权的；有这种句子时再收
# 讲被投公司 IPO / 层级转移的脚注。只看最新一份定期报告——旧报告里的金额和状态会误导。不占 per_file。
HOLDING_MAX, HOLDING_SENT = 2_500, 900
_HOLD_INVEST = re.compile(r"\binvest(?:ed|ing|ments?)\b", re.I)
_HOLD_KIND = re.compile(
    r"common\s+stock|preferred\s+(?:stock|shares?)|convertible\s+(?:notes?|preferred|debt)|"
    r"equity\s+(?:method|investments?|interest|stake|securities)|non-?marketable|minority|ownership\s+interest"
    r"|(?-i:\binvestments?\s+in\s+[A-Z][A-Za-z]*[A-Z.][A-Za-z.]*)", re.I)     # investment in OpenAI / SpaceX
_HOLD_AMOUNT = re.compile(r"\$\s*[\d,.]*\d\s*(?:billion|million)", re.I)
_HOLD_LISTED = re.compile(
    r"initial\s+public\s+offering|\bIPO\b|"
    r"transfer(?:red)?\b.{0,80}\bLevel\s*(?:1|2|3|I{1,3})\b", re.I)
# 自己的股票、别人投自己、损益和现金流的变动说明都不是「持有什么」
_HOLD_NOT = re.compile(
    r"repurchase|per\s+share|stock-based|compensation|dividend|\bour\s+(?:IPO|initial|common|preferred|Class)|"
    r"invest(?:ed|ments?)\s+in\s+(?:the\s+Company|us)\b|"
    r"(?:increased?(?!\s+(?:our|its)\s+(?:\w+\s+)?(?:investment|stake|ownership|interest))|decreased?|offset)\b.{0,80}\b(?:due|driven|by)\b|"
    r"hypothetical|mostly\s+consisted|debt\s+securities\s+(?:by|and)\b|depositary|unrecognized\s+tax|"
    r"Company(?:[’']s)?\s+Common\s+Stock|we\s+disposed", re.I)


def holding_notes(text):
    """战略持股的附注句子（按原文顺序拼起来），没有就返回空串。"""
    sents = [s for s in re.split(r"(?<=[.;])\s+(?=[A-Z“\"(])", text)
             if _SENT_MIN <= len(s) <= HOLDING_SENT and not _HOLD_NOT.search(s)
             and len(re.findall(r"\d{1,3}(?:,\d{3})+", s)) <= 6]     # 数字太多的是压平的表格
    # 先收写明投了什么、或上市/换股状态的，再收只有账面值的
    ranked = [(0 if re.search(r"\binvested\b|\bformerly\b", s, re.I) else 1, i)
              for i, s in enumerate(sents)
              if _HOLD_INVEST.search(s) and _HOLD_KIND.search(s) and _HOLD_AMOUNT.search(s)]
    if not ranked:
        return ""
    have = {i for _, i in ranked}
    ranked += [(0, i) for i, s in enumerate(sents) if i not in have and _HOLD_LISTED.search(s)
               and re.search(r"\b(?:shares|investments?)\b", s, re.I)]
    kept, used = set(), 0
    for _, i in sorted(ranked):
        if sents[i] not in {sents[j] for j in kept} and used + len(sents[i]) <= HOLDING_MAX:
            kept.add(i)
            used += len(sents[i])
    return " … ".join(sents[i] for i in sorted(kept))


def newest_periodic(names):
    """文件名里日期最新的那份 10-Q/10-K/20-F（6-K、8-K 不算）；没有返回 None。"""
    dated = [(m.group(1), n) for n in names
             if (m := re.search(r"_(?:10-[KQ]|20-F|40-F)(?:/A)?_(\d{4}-\d\d-\d\d)", n))]
    return max(dated)[1] if dated else None


# income 通道（2026-12-26）：外国公司的 6-K 多数不带 XBRL，TTM 要由模型按原文前滚，可按关键词截的摘录
# 里往往一个营收数都没有（台积电 2026-11 的合并财报 13.5 万字，11 段全没有）。认「营收」后面紧跟一串
# 金额的那一行，连表头一起取；不靠 <table>，ASML、特斯拉的报表是定位排版的文字，一张表都没有。
# 先取带累计数（前六/九个月）的，前滚要用。只给 6-K 和 8-K 新闻稿用，也不占 per_file。
INCOME_HITS, INCOME_CTX = 2, 700
_REV_ROW = re.compile(
    r"(?<![A-Za-z])(?<!of )(?<!deferred )(?<!unearned )(?:total\s+)?(?:(?:net|operating|consolidated)\s+)*"
    r"(?:revenues?|sales|turnover)\b(?:\s*\((?:notes?[^)]{0,40}|[a-z]{1,8})\))?([^A-Za-z]{8,200})", re.I)
_AMOUNT = re.compile(r"(?<![\d,.])(?!20\d\d\b)(?:\d[\d,.]*[,.]\d+|\d{3,})(?![\d,.]*\s*%)")
_CUMULATIVE = re.compile(
    r"\b(?:six|nine|twelve)[\s-]+months?|half[\s-]*year|first\s+(?:half|nine|six)|\b[69]M\b|"
    r"year[\s-]to[\s-]date|\bYTD\b|Q1\s*[–-]\s*Q[23]|January\s+1\b", re.I)


def income_rows(text):
    """利润表里营收那一行和它前后的文字，最多 INCOME_HITS 段。一行至少三个金额，免得收进正文里的句子。"""
    found = []
    for m in _REV_ROW.finditer(text):
        if len(_AMOUNT.findall(m.group(1))) >= 3:
            a, b = max(0, m.start() - INCOME_CTX), min(len(text), m.start() + INCOME_CTX)
            found.append((not _CUMULATIVE.search(text[a:m.start()]), a, b))
    out = []
    for _, a, b in sorted(found):
        if len(out) < INCOME_HITS and all(b <= x or a >= y for x, y in out):
            out.append((a, b))
    return [text[a:b] for a, b in out]


def _find(text, kw, ctx_after):
    """关键词前 MAX_HITS 次出现的位置。期后事项的两个词先挑带金额的：标题在目录和审计说明里也会出现。"""
    found = [m.span() for m in re.finditer(re.escape(kw), text, re.IGNORECASE)
             if kw != "Subsequent to" or _SUBSEQ_DATED.match(text, m.start())]
    if kw in KEYWORDS_SUBSEQ:
        found.sort(key=lambda s: not re.search(r"\$\s*\d", text[s[0]:s[1] + ctx_after]))
    return found[:MAX_HITS]


def _fresh(spans, start, end, ctx_after):
    """这次命中里还没摘过的那一段 -> (a, b)；前面的摘录已经够用就返回 None。

    几个关键词常落在同一段话里：MSFT 10-K 2026-06-30 的摘录有三成是重复的，把后面的关键词挤掉了。"""
    a, b = max(0, start - CTX_BEFORE), end + ctx_after
    for x, y in sorted(spans):
        if x <= start < y:
            if y - end >= ctx_after / 2:
                return None
            a = max(a, y)
        elif x <= a < y:
            a = y
        elif start < x < b:
            b = x
    return (a, b) if b - a >= FRESH_MIN else None


def collect_hits(text, per_file):
    """在一份财报正文里按通道抓摘录 -> (hits, 已用字符数)。

    other_info 是整节内容（通常为空），不占 per_file，放在最前；其余通道顺序即优先级：
    subsequent 先行且**自带预留配额**（它是必填字段 post_period_capital_events 的唯一来源，
    被 fact/risk 挤掉就等于那个字段没数据），然后 fact（财务事实），最后 risk（多为模板披露）。
    抽成函数是为了能直接单测——此前整段逻辑写在模块级，改动只能靠跑真财报验证。
    """
    hits, file_total, full, spans = [], 0, False, []
    # budget 是对累计 file_total 的封顶：subsequent 除了自己的预留，还必须给
    # fact（FACT_MIN）和 risk（RISK_RESERVE）留出位置，否则多文件小 per_file
    # 时后两个通道从数学上就进不来（见 FACT_MIN 处的不变量说明）
    for channel, kws, ctx_after, budget in (
            ("subsequent", KEYWORDS_SUBSEQ, CTX_AFTER_SUBSEQ,
             min(SUBSEQ_RESERVE, max(0, per_file - RISK_RESERVE - FACT_MIN))),
            ("fact", KEYWORDS, CTX_AFTER, max(0, per_file - RISK_RESERVE)),
            ("risk", KEYWORDS_RISK, CTX_AFTER, per_file)):
        for kw in kws:
            for start, end in _find(text, kw, ctx_after):
                fresh = _fresh(spans, start, end, ctx_after)
                if not fresh:
                    continue
                snippet = text[fresh[0]:fresh[1]]
                # 配额在追加前检查：追加后再查会让每个文件超额最多一个 snippet，
                # 多附件场景下累计突破 MAX_TOTAL。subsequent 额外受自己的预留封顶，
                # 免得某份财报里 "Subsequent to" 满天飞时把 fact 通道饿死。
                if file_total + len(snippet) > budget:
                    full = True
                    break
                hits.append({"keyword": kw, "channel": channel, "text": snippet})
                spans.append(fresh)
                file_total += len(snippet)
            if full:
                # 预算打满时**后面的关键词一个字都没扫过**，而此前这里直接 break、
                # 判断层只看到"这些关键词没命中"——与"真的没有这段披露"不可分辨
                # （0024 实测：新加的三条排在末尾，META 只挤进来一条）。把未扫的
                # 关键词作为一条 hit 写回去，让缺口可见。用 hits 而不是改返回签名，
                # 是因为判断层读的就是 hits，且 9 处调用点/测试都按二元组解包。
                _rest = kws[kws.index(kw):]
                if _rest:
                    hits.append({
                        "keyword": "_budget", "channel": channel,
                        "text": f"[预算截断] {channel} 通道用满 {budget:,} 字符，"
                                f"以下关键词未扫描：{', '.join(_rest)}。"
                                "命中为空不代表财报里没有这段披露，"
                                "用得上的话在 notes 里写明没有核实到。"})
                break
        # 用满某个通道自己的配额不代表整份预算用完——只有 risk（最后一个通道，
        # 配额就是 per_file）撑满才是真的到顶
        full = False if channel in ("subsequent", "fact") else full
        if full:
            break
    other = other_information(text)
    if other:
        if len(other) > OTHER_INFO_MAX:
            other = other[:OTHER_INFO_MAX] + "…[本节未完，已截断]"
        hits.insert(0, {"keyword": "Other Information", "channel": "other_info", "text": other})
        file_total += len(other)
    return hits, file_total


def html_to_text(html, soup=None):
    """HTML -> 平文本。先摘除 iXBRL 的 ix:hidden / ix:header 子树再 get_text：
    里面是 XBRL context/unit/隐藏事实的标签汤，成员名与期间日期会被 get_text
    拍成 "msft:ShareRepurchaseProgram... 2026-04-01 2026-06-30" 这类文本——
    实测（GOOG/MSFT/TSLA/TSM）repurchase/restructuring/risk 通道整个被
    context 引用堆污染成假命中。只删 ix 命名空间的容器，正文 prose 原样保留。

    吞文护栏（0022 UV2）：ix:hidden/ix:header 未闭合时，lxml 的容错解析会把
    **文档其余全部内容**嵌进该未闭合子树，decompose 连正文一起静默吞掉——
    判断层拿到的 SECTIONS 是空的还不报错。合法的 ix 容器只是页头一小块元数据，
    摘除量不可能过半：摘除后文本少于原文一半即回退不摘除（接受标签汤污染假命中
    的已知代价，好过整份财报消失）。"""
    soup = soup or BeautifulSoup(html, "lxml")
    ix = soup.find_all(re.compile(r"^ix:(hidden|header)$", re.I))
    if not ix:
        return re.sub(r"\s+", " ", soup.get_text(" ", strip=True))
    full = soup.get_text(" ", strip=True)
    for tag in ix:
        tag.decompose()
    text = soup.get_text(" ", strip=True)
    if len(text) < 0.5 * len(full):
        text = full
    return re.sub(r"\s+", " ", text)


out = {}
texts = {}
total = 0
args = sys.argv[1:]
text_out = None
if args[:1] == ["--text-out"]:
    text_out, args = args[1], args[2:]
files = args[1:]
# 预算按文件平分（总量不变）：全局先到先得会让排序靠前的文件挤占后面的——
# 两份财报打不满 45k，但 6-K 多附件场景（最多 1+8 个文件）会让后面的文件拿不到配额，
# 而判断层的净现金规则恰恰优先要最新 10-Q 的流动性章节
per_file = MAX_TOTAL // max(1, len(files))
for path in files:
    with open(path, encoding="utf-8", errors="ignore") as f:
        soup = BeautifulSoup(f.read(), "lxml")
    segments = segment_tables(soup)      # 先于 html_to_text：它会摘掉 ix:header
    text = html_to_text(None, soup)
    hits, file_total = collect_hits(text, per_file)
    hits[:0] = [{"keyword": "Segment profit table", "channel": "segment", "text": t}
                for t in segments]
    leases = future_leases(text)
    hits += [{"keyword": "Leases not yet commenced", "channel": "lease", "text": t} for t in leases]
    name = path.replace("\\", "/").rsplit("/", 1)[-1]
    income = income_rows(text) if re.search(r"_[68]-K_", name) else []
    hits += [{"keyword": "Revenue rows", "channel": "income", "text": t} for t in income]
    file_total += sum(map(len, segments + leases + income))
    total += file_total
    out[name] = hits
    texts[name] = text

newest = newest_periodic(out)
notes = holding_notes(texts[newest]) if newest else ""
if notes:
    out[newest].append({"keyword": "Strategic holdings notes", "channel": "holding", "text": notes})
    total += len(notes)

json.dump(out, open(args[0], "w", encoding="utf-8"), ensure_ascii=False, indent=1)
if text_out:
    with open(text_out, "w", encoding="utf-8") as f:
        json.dump(texts, f, ensure_ascii=False)
print(f"sections -> {args[0]} ({total:,} chars from {len(files)} files)")
