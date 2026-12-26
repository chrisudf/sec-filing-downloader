# -*- coding: utf-8 -*-
"""战略持股金额的出处核对：判断层报的每个金额，必须在 XBRL 投资类科目或财报全文里找得到。

背景（2026-12-15）：`carrying_value_musd` 直接加进 DCF 与 SOTP，此前只有「合计不超过
XBRL 投资类科目」这一道上限——上限以内的错数（编的、抄了上期的、差一个量级的）拦不住，
`source` 也只查非空。

为什么由程序去找，而不是让判断层抄一段原文：2026-11-02 那批留档的 7 笔持股，金额全部
出现在财报**全文**里，但只有 3 笔出现在喂给判断层的 SECTIONS 摘录里（其余是它照 FACTS 的
XBRL 数报的）。要求逐字引用会把对的数也拒掉。

纯函数、只用标准库，engine.py 与测试都直接 import。
"""
import re

# 数字前后这段里要有投资类字眼才算数——「营业利润增加 $12.4 billion」不能证明一笔
# $12.4B 的持股（MSFT FY26 10-K 实有其句）。前面放宽是因为表格的行名在数字左边
CTX_BEFORE, CTX_AFTER = 200, 60
# 精确到 $M 的五位以上表格数，碰巧撞上的概率极低，放宽去找表头：滚动表的期末行只写
# 「Balance at end of period」，表名在几行之前（NVDA 非上市股权 47,898 实测）
CTX_BEFORE_EXACT = 800
_CTX_RE = re.compile(
    r"equity (?:and other )?(?:investment|securit|method|interest|stake)|non-?\s?marketable|"
    r"marketable (?:equity )?securit|publicly[- ]held|measurement alternative|"
    r"readily determinable|preferred (?:stock|share)|convertible (?:note|preferred|debt)|"
    r"(?:strategic|private|other|long-term) investment|investments? in|invested|warrants?|"
    r"available-for-sale", re.I)
_NUM_RE = re.compile(
    r"(?<![\d.,])(\d{1,3}(?:,\d{3})+(?:\.\d+)?|\d+(?:\.\d+)?)(?![\d]|[.,]\d)"
    r"(?:\s*(billion|million|thousand)\b)?", re.I)
_USD_RE = re.compile(r"(?:US|U\.S\.|USD)\s*\$?\s*$")
# 股数、天数、准则编号不是金额：「purchased 500 shares of preferred stock」「ASC 815」。前面有 $ 的
# 一定是金额：表格压成一行后，后面紧跟的 Shares 是下一行的行名
_COUNT_AFTER = re.compile(r"\s*(?:%|(?:percent|shares?|days?|basis\s+points?|bps)\b)", re.I)
_REF_BEFORE = re.compile(r"(?:\b(?:ASC|ASU|Topic|Subtopic|Note|Rule|Section|Item)|S&P)\s*$", re.I)
_UNIT = {"billion": 1e9, "million": 1e6, "thousand": 1e3}
REL_TOL = 0.01          # 「$3.9 billion」这类约数最多容许的相对误差
FX_TOL = 0.001          # 非美元申报：原文是本币，按 FACTS 的同一个现汇折算后比，只差舍入
MAX_COMPONENTS = 6      # 拆项太多就能凑出任何数


def _isnum(v):
    return isinstance(v, (int, float)) and not isinstance(v, bool)


def table_multiplier(text):
    """这份财报表格里不带单位的数是什么量级 -> 1e6 / 1e3 / None（看不出来）。

    数 millions 和 thousands 两个词谁多（表头写法不一：in millions / Millions of dollars）；
    一样多算百万——「in millions, except number of shares, which are reflected in thousands」
    是常见表头。看错会差 1000 倍：千美元申报的公司，表里的
    2,865 是 $2.9M，不能拿来证明 $2,865M。"""
    m = len(re.findall(r"\bmillions\b", text, re.I))
    k = len(re.findall(r"\bthousands\b", text, re.I))
    if not m and not k:
        return None
    return 1e6 if m >= k else 1e3


def find_in_text(value_musd, text, fx=1.0):
    """全文里有没有这个金额（且挨着投资类字眼）-> 原文片段 | None。

    带单位的约数（$143.7 billion）按它写出来的精度比；表格里的数按申报单位换算，必须
    精确到 $M。"""
    if not text:
        return None
    want, mult = value_musd * 1e6, table_multiplier(text)
    for m in _NUM_RE.finditer(text):
        raw, word = m.group(1), (m.group(2) or "").lower()
        n = float(raw.replace(",", ""))
        if word:
            unit = _UNIT[word]
            tol = min(0.5 * 10 ** -len(raw.partition(".")[2]) * unit, REL_TOL * want)
        else:
            # 两位以内的裸数（页码、附注号、百分比）不当金额；四位以上没有千分位的是年份或编号
            digits = len(raw.replace(",", "").partition(".")[0])
            if mult is None or digits < 3 or (digits > 3 and "," not in raw):
                continue
            unit, tol = mult, 0.5e6
        got = n * unit
        if abs(fx - 1) < 1e-9 or _USD_RE.search(text[max(0, m.start() - 8):m.start()]):
            ok = abs(got - want) <= tol + 1
        else:       # 本币数必须折算后才对得上：直接相等说明判断层忘了换算
            ok = abs(got * fx - want) <= FX_TOL * want
        dollar = text[max(0, m.start() - 3):m.start()].rstrip().endswith("$")
        if not ok or (not dollar and _COUNT_AFTER.match(text, m.end())) \
                or _REF_BEFORE.search(text[max(0, m.start() - 12):m.start()]):
            continue
        wide = not word and len(raw.replace(",", "").partition(".")[0]) >= 5
        a = max(0, m.start() - (CTX_BEFORE_EXACT if wide else CTX_BEFORE))
        b = min(len(text), m.end() + CTX_AFTER)
        if _CTX_RE.search(text[a:b]):
            return text[max(0, m.start() - 90):min(len(text), m.end() + 20)].strip()
    return None


# 公允价值层级表的表头：Level 1/2/3（TSLA 写 Level I/II/III）三列挨着
_LEVEL_HEAD_RE = re.compile(
    r"Level\s*(?:1|I)\b.{0,40}?Level\s*(?:2|II)\b.{0,40}?Level\s*(?:3|III)\b", re.I)
_LISTING_ROW_RE = re.compile(_CTX_RE.pattern + r"|publicly[- ]traded", re.I)
_TOTAL_WORD = r"(?:fair\s+value|total|carrying\s+(?:value|amount)|balance)"
_CELL = r"(?:\$\s*)?(\d[\d,]*(?:\.\d+)?|[—–-])(?![\w.,])"
_HEAD_REACH = 3000      # 表头离持股那一行最远多少字符


def listing_from_levels(value_musd, text, fx=1.0):
    """公允价值层级表里这一行落在哪一层 -> ("public"|"private", 原文片段) | None（判不了）。

    Level 1 = 有活跃市场报价，也就是已上市；Level 3 = 不可观察输入，按非上市。Level 2 不判：
    锁定期里的上市股和有可比交易的非上市股都可能在这一层。
    起因（2026-12-17 TSLA 实跑）：SpaceX 已 IPO，10-Q 列在 Level I，判断层仍标 private，
    被多打 20% 折价。只认「合计 + 三层」四格齐全、且只有一层非空的行，其余一律不判。"""
    mult = table_multiplier(text or "")
    if mult is None:
        return None
    want, heads = value_musd * 1e6, list(_LEVEL_HEAD_RE.finditer(text))
    for m in _NUM_RE.finditer(text):
        raw = m.group(1)
        if m.group(2) or len(raw.replace(",", "").partition(".")[0]) < 3:
            continue
        got = float(raw.replace(",", "")) * mult
        # 非美元申报的表格是本币，同 find_in_text：折算后只差舍入才算
        if abs(got * fx - want) > (0.5e6 + 1 if abs(fx - 1) < 1e-9 else FX_TOL * want):
            continue
        near = [h for h in heads if h.end() <= m.start() <= h.end() + _HEAD_REACH]
        if not near or not _LISTING_ROW_RE.search(_row_label(text, m.start())):
            continue
        # 一张表常并排两期（表头里 Level 1~3 出现两遍），列序看离得最近的那张表的第一组
        head = near[-1]
        for h in reversed(near[:-1]):
            if head.start() - h.end() > 60:
                break
            head = h
        total_first = re.search(_TOTAL_WORD + r"\s*$", text[max(0, head.start() - 30):head.start()], re.I)
        total_last = re.match(r"\s*" + _TOTAL_WORD, text[head.end():head.end() + 30], re.I)
        if not total_first and not total_last:
            continue
        # 从行名后的第一格读起：合计在后时，命中的数可能是某一层也可能是合计，只认第一次命中
        row = re.match(r"\s*".join([_CELL] * 4), text[_cell_start(text, m.start()):])
        if not row:
            continue
        cells = [None if c in "—–-" else float(c.replace(",", "")) for c in row.groups()]
        total, levels = (cells[0], cells[1:]) if total_first else (cells[3], cells[:3])
        filled = [i for i, c in enumerate(levels) if c]
        if len(filled) != 1 or total is None or levels[filled[0]] != total:
            continue
        kind = {0: "public", 2: "private"}.get(filled[0])
        if kind:
            return kind, text[max(0, m.start() - 60):m.end() + 20].strip()
    return None


def _row_label(text, pos):
    """pos 处那个数所在行的行名：上一行最后一格之后的文字（脚注号 (1) 不算一格）。"""
    before = re.sub(r"\(\s*\d{1,2}\s*\)", "", text[max(0, pos - 150):_cell_start(text, pos)])
    return re.split(r"\d[\d,.]*|(?<!\S)[—–-](?!\S)", before)[-1]


def _cell_start(text, pos):
    """pos 处的数往左退过同一行里紧挨着的空格（— 或 $），退到这一行的第一格。"""
    lead = re.search(r"(?:(?<!\S)(?:\$\s*)?[—–-]\s+)*(?:\$\s*)?$", text[max(0, pos - 30):pos])
    return pos - len(lead.group(0))


def find_in_xbrl(value_musd, facts, keys):
    """和 XBRL 投资类科目对 -> (科目, 期末, 是不是该科目的最新一期) | None。

    判断层拿到的就是这些数，差不到 $1M 才算同一个。先看各科目最新一期，再看往期——
    只对上往期的多半是抄错了列。"""
    old = None
    for k in keys:
        series = {e: v for e, v in ((facts or {}).get(k) or {}).items() if _isnum(v) and v > 0}
        if not series:
            continue
        latest = max(series)
        for e in sorted(series, reverse=True):
            if abs(series[e] / 1e6 - value_musd) < 1:
                if e == latest:
                    return k, e, True
                old = old or (k, e, False)
    return old


def _file_date(name):
    """下载器的文件名带期末日（AMZN_10-Q_2026-09-30.htm）-> "2026-09-30"；没有返回空串。"""
    m = re.search(r"\d{4}-\d{2}-\d{2}", name)
    return m.group(0) if m else ""


def check_amount(value_musd, facts, keys, texts, fx=1.0):
    """一个金额的出处 -> dict(ok, where, detail)。

    ok=False 两种：哪里都找不到；或者只对上 XBRL 某科目的**往期**数（抄错列）。"""
    if not _isnum(value_musd) or value_musd <= 0:
        return dict(ok=False, where=None, detail="金额不是正数")
    hit = find_in_xbrl(value_musd, facts, keys)
    if hit and hit[2]:
        return dict(ok=True, where="xbrl", detail=f"{hit[0].replace('_instant', '')} {hit[1]}")
    if hit:
        return dict(ok=False, where="stale",
                    detail=f"这是 XBRL {hit[0].replace('_instant', '')} 在 {hit[1]} 的数，不是最新一期")
    # 从最新一期往回找：新旧两份都有时引新的；只在旧的里有，说明可能是上期余额（older）
    files = sorted((texts or {}).items(), key=lambda kv: _file_date(kv[0]), reverse=True)
    # 「最新一期」只看 10-Q/10-K：8-K 的日期总比报告期末晚，算进来会把当期财报里的数全判成旧的
    newest = max([_file_date(f) for f, _ in files if "_8-K_" not in f]
                 or [_file_date(f) for f, _ in files], default="")
    for fn, text in files:
        snip = find_in_text(value_musd, text, fx)
        if snip:
            return dict(ok=True, where=fn, detail=snip,
                        older=_file_date(fn) < newest)
    return dict(ok=False, where=None, detail="XBRL 投资类科目和财报全文里都找不到这个金额")


def component_error(item):
    """carrying_components_musd 的形状对不对 -> 错误说明 | None（没给也是 None）。"""
    parts = item.get("carrying_components_musd")
    if parts is None:
        return None
    if (not isinstance(parts, list) or not 2 <= len(parts) <= MAX_COMPONENTS
            or not all(_isnum(p) and p for p in parts)):
        return f"carrying_components_musd 须为 2~{MAX_COMPONENTS} 个非零数字（$M，减项写负数）或省略"
    cv = item.get("carrying_value_musd")
    if not _isnum(cv) or abs(sum(parts) - cv) > 1:
        return (f"carrying_components_musd 合计 {sum(parts):,.0f} 与 carrying_value_musd "
                f"{cv if not _isnum(cv) else format(cv, ',.0f')} 对不上")
    return None


def check_holding(item, facts, keys, texts, fx=1.0):
    """一笔持股申报的出处 -> dict(ok, detail, older, listing, listing_detail, post_ok, post_detail)。

    先按整数找；找不到而判断层给了 carrying_components_musd（账面值是附注里几行加减出来
    的，例如 Level 1 + Level 2），就要求每一项都找得到、合计对得上。
    older：只在较早的那份财报里找到。listing：最新一份财报的公允价值层级表显示它是
    public 还是 private，判不了为 None（见 listing_from_levels）。post_ok：没报期后追加投资时为 None。"""
    r = check_amount(item.get("carrying_value_musd"), facts, keys, texts, fx)
    if not r["ok"] and item.get("carrying_components_musd") is not None:
        err = component_error(item)
        if err:
            r = dict(ok=False, where=None, detail=err)
        else:
            parts = [(p, check_amount(abs(p), facts, keys, texts, fx))
                     for p in item["carrying_components_musd"]]
            bad = [f"{abs(p):,.0f}M：{c['detail']}" for p, c in parts if not c["ok"]]
            r = (dict(ok=False, where=None, detail="拆项里 " + "；".join(bad)) if bad else
                 dict(ok=True, where="components", older=any(c.get("older") for _, c in parts),
                      detail="拆项 " + "；".join(f"{p:+,.0f}M（{_src(c)}）" for p, c in parts)))
    out = dict(ok=r["ok"], detail=_src(r), older=bool(r.get("older")), listing=None,
               listing_detail=None, post_ok=None, post_detail=None)
    # 上市状态会变（IPO），只看最新一份；8-K 业绩稿没有层级表，日期又常比 10-Q 新，跳过它。
    # 金额都没对上就不用判了
    reports = [f for f in texts or {} if "_8-K_" not in f]
    if r["ok"] and reports:
        fn = max(reports, key=_file_date)
        hit = listing_from_levels(item["carrying_value_musd"], texts[fn], fx)
        if hit:
            out.update(listing=hit[0], listing_detail=f"{fn}：「…{hit[1]}…」")
    pp = item.get("post_period_investment_musd")
    if _isnum(pp) and pp > 0:
        # 期后投的钱不可能在报告期末的 XBRL 科目里，只认原文
        c = check_amount(pp, {}, (), texts, fx)
        out.update(post_ok=c["ok"], post_detail=_src(c))
    return out


def _src(c):
    return c["detail"] if c["where"] in (None, "stale", "components") else (
        f"XBRL {c['detail']}" if c["where"] == "xbrl" else f"{c['where']}：「…{c['detail']}…」")
