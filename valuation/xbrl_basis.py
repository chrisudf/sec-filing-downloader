# -*- coding: utf-8 -*-
"""XBRL 期间和口径的公共判断，fetch_facts 和 pe_band 共用：一个季度有多长、哪份申报起换了口径、
没有单独报的季度怎么从累计数里补出来。全是纯函数。"""
import math
import statistics
from datetime import date, timedelta

# 相邻两个季度末的间隔。多数公司是 12–14 周；COST 的第四季、KR/ACI 的第一季是 16–17 周。
# 缺一季时间隔至少 160 天，上限 120 放不进来
Q_GAP_MIN, Q_GAP_MAX = 80, 120

RESTATED = 0.05      # 同一期前后两次申报差超过 5% 算「改过」
NUDGED = 0.002       # 相减配对时用的细门槛：BAC 2025 年报改税收抵免的记法，营收只动了 3%
MOVED_SHARE = 2 / 3  # 一份申报里能比的期多数都改了才算换口径，零星一两期是改错
MIX_MAX = 0.05       # 一个窗口里混着新旧口径时，估计误差不超过 5% 才出数


def days_between(a: str, b: str) -> int:
    return (date.fromisoformat(b) - date.fromisoformat(a)).days


def is_quarter(start: str, end: str) -> bool:
    """这段期间是不是一个季度：80–100 天（12–14 周），或 108–120 天（16–17 周）。

    中间的 101–107 天不收：没有公司的季度是 15 周，倒是有上市时单独报的一段零头
    （VIRT 2015-01-01～04-15，104 天）。108–120 天里也有零头，prepare 会先去掉。"""
    n = days_between(start, end)
    return Q_GAP_MIN <= n <= 100 or 108 <= n <= Q_GAP_MAX


def consecutive(ends) -> bool:
    """升序的期末两两相隔一个季度（中间没有缺季）。"""
    return all(Q_GAP_MIN <= days_between(a, b) <= Q_GAP_MAX for a, b in zip(ends, ends[1:]))


def is_proxy(form: str) -> bool:
    """委托书（Schedule 14A/14C：DEF 14A、PRE 14A、DEFA14A、DEFC14A…）。

    2023 年起的薪酬-业绩对照表（pay versus performance）在委托书里给近 5 个财年的
    NetIncomeLoss 打 XBRL。委托书 4 月才交、filed 晚于 10-K，「同期取 filed 最新」
    会让它压过 10-K——而它不是财报：114 票实测 257 行里 98 行是取整值，SCHW 的
    5 行整体错一千倍（按千美元入库：FY2023 净利 5,067,000）。年度净利错一千倍，
    Q4 = 年度 − 前三季 推出 −$6.4B，SCHW 的 TTM 净利从 ~$10.1B 变成 $1.25B。
    VZ/GM/CRWD 的则是把含少数股东的合并净利（= ProfitLoss）标成 NetIncomeLoss，
    Q4 推导把全年少数股东损益塞进 Q4（VZ TTM 净利多 $434M、+2.7%）。"""
    return "14A" in form or "14C" in form


def _without_stubs(facts: dict) -> dict:
    """去掉只出现过一次的 108–120 天期间。

    真正的 16–17 周季度每年同一个时候都有（KR、ACI 的第一季），季报还会带上去年同季。只有一次的
    是公司成立、合并那年的零头：TKO 的 2023-09-12～12-31 有 110 天，当成第四季的话，
    每股亏损 0.43 里有一截已经算在第三季里。"""
    length: dict = {}
    for tag in facts.values():
        for rows in tag["units"].values():
            for f in rows:
                if f.get("start") and (k := (f["start"], f["end"])) not in length:
                    length[k] = days_between(*k)
    long = {k for k, n in length.items() if 100 < n <= Q_GAP_MAX}
    stubs = {k for k in long
             if not any(350 <= abs(days_between(k[1], o[1])) <= 380 for o in long)}
    if not stubs:
        return facts
    return {name: {**tag, "units": {u: [f for f in rows if (f.get("start"), f["end"]) not in stubs]
                                    for u, rows in tag["units"].items()}}
            for name, tag in facts.items()}


def prepare(facts: dict) -> dict:
    """取数之前的整理：去掉成立、合并那年的零头期间，补上没标的归母净利。返回新的 facts。"""
    return with_parent_net_income(_without_stubs(facts))


def without_full_year_quarters(facts: dict, tags) -> dict:
    """去掉这几个标签里「标成单季、其实是全年数」的行，返回新的 facts（没有就原样返回）。

    ORCL 2018–2022 年的年报把全年营收也标在了第四季的期间下（2022-05-31 那季 42,440M），
    照收的话四季之和是全年的 1.7 倍。前三季加起来几乎是 0 时不算 —— 减值这类科目，那一年
    可能真的只有第四季有数。"""
    bad = set()
    for unit in {u for t in tags for u in ((facts.get(t) or {}).get("units") or {})}:
        quarter: dict = {}
        year: dict = {}
        for t in tags:
            for f in ((facts.get(t) or {}).get("units") or {}).get(unit, ()):
                if f.get("start") and f.get("val") and not is_proxy(f.get("form") or ""):
                    n = days_between(f["start"], f["end"])
                    kind = year if 350 <= n <= 380 else quarter if Q_GAP_MIN <= n <= Q_GAP_MAX else {}
                    kind.setdefault(f["end"], set()).add(f["val"])
        for end in quarter.keys() & year.keys():
            for v in quarter[end] & year[end]:
                rest = sum(max(map(abs, q)) for k, q in quarter.items()
                           if 0 < days_between(k, end) < 340)
                if rest > 0.1 * abs(v):
                    bad.add((unit, end, v))
    if not bad:
        return facts

    def keep(unit, f):
        return (unit, f["end"], f.get("val")) not in bad or not f.get("start") \
            or not Q_GAP_MIN <= days_between(f["start"], f["end"]) <= Q_GAP_MAX

    return {**facts, **{t: {**facts[t], "units": {u: [f for f in rows if keep(u, f)]
                                                  for u, rows in facts[t]["units"].items()}}
                        for t in tags if t in facts}}


# --------------------------------------------------------------------------
# 换口径：剥离、出售业务之后的重述
# --------------------------------------------------------------------------
# 公司剥离一块业务后，新申报把列出来的以前各期改成「持续经营」口径，没列的期永远停在旧口径。
# HON 2026-10-22 的 10-Q 把去年第三季营收从 9,437M 改成 4,929M，而去年第四季、今年前两季
# 还是旧口径 —— 四季直接相加是 33.6B，比真实规模高六成。「同期取 filed 最新」管不了这个，
# 所以要先认出口径从哪份申报起变了，再保证相减、相加的几个数在同一段口径里。


def _ratio(v0: float, v1: float, tol: float = RESTATED) -> float | None:
    """同一期前后两次申报的倍数。正负号标反后来改过来的（STZ 2025 财年利息 −418.4M → 418.4M）
    不是换口径，算 1；其余变号、或一头是 0 的说不清，返回 None。"""
    if v0 * v1 > 0:
        return v1 / v0
    return 1.0 if v0 and v1 and abs(v1 / v0 + 1) <= tol else None


def _moved(ratio, tol: float = RESTATED) -> bool:
    return ratio is None or abs(ratio - 1) > tol


def _without_slips(seq: list) -> list:
    """去掉「改了又改回来」的中间值：那是某份申报标错了期间（BRK 2023-05 的 10-Q 把一个季度的
    摊销标成全年，下一份年报又恢复原值），不是换口径。"""
    return [x for i, x in enumerate(seq)
            if not (0 < i < len(seq) - 1 and _moved(_ratio(seq[i - 1][1], x[1]))
                    and not _moved(_ratio(seq[i - 1][1], seq[i + 1][1])))]


def basis_breaks(facts: dict, tags, unit_ok, hints=None, tol: float = RESTATED) -> list[dict]:
    """这个科目在哪几份申报里换了口径 -> [{"filed": 分界日, "ratio": 旧值大约变成几倍,
    "major": 是不是和营收同一天}]，按日期升序。

    证据是同一个标签、同一段期间在先后两份申报里的值（换标签不算：JEF、RJF 的毛收入和净收入
    是两个标签，本来就不等）。一份申报里能比的期有三分之二以上差了 5% 以上，就从它的申报日
    起算新口径；零星一两期对不上是改错（NVDA 2018-02 的 10-K 九期里错一期）。

    上一次换口径之后报过的期直接比。这份申报里只有更早报过的期时，变化多半就是上一次那回事
    （每份 10-Q 只带去年同季，旧口径的季度要到下一年才轮到重述），先扣掉已知的倍数，
    还差三分之一以上才算又换了一次。

    hints 是营收换口径的那几个申报日，营收自己不传。其余科目要么赶上其中一天，要么有两期以上
    改了才算：现金流量表一份 10-Q 只有一期可比，HBAN 改过一次九个月累计数，全年并没有跟着变。
    只改了一期的先记着，下一份申报也改了再从头一份算起（一季报只带一期，BLK 2026 年 5 月
    就换了费用分类，8 月才凑够两期）。它们各期改动的倍数也不一样（COIN 2026 年把客户资金移出
    经营现金流，全年 ×1.2、上半年 ×7.5），所以没赶上营收换口径时，跨过上一次分界的变化都
    当解释过了。ratio 说不清（正负号变了）时是 None。

    major 的那几次是剥离、出售业务，各期大致按同一个倍数变；其余是改会计政策或重新分类，
    各期改多少没有规律（TSLA 2025-04 改加密资产的记法，去年第一季净利 ×1.23，后三季几乎没动）。"""
    seen: dict = {}
    for tag in tags:
        for unit, rows in ((facts.get(tag) or {}).get("units") or {}).items():
            if not unit_ok(unit):
                continue
            periods: dict = {}
            for f in rows:
                if (f.get("start") is None or not f.get("filed") or f.get("val") is None
                        or is_proxy(f.get("form") or "")):
                    continue
                periods.setdefault((f["start"], f["end"]), {})[f["filed"]] = f["val"]
            for by_filed in periods.values():
                seq = _without_slips(sorted(by_filed.items()))
                for (f0, v0), (f1, v1) in zip(seq, seq[1:]):
                    if v0 or v1:
                        seen.setdefault(f1, []).append((f0, _ratio(v0, v1, tol)))
    out: list[dict] = []
    waiting: list = []          # 只改了一期、还不能定论的申报：[(申报日, 倍数), …]
    for filed in sorted(seen):
        last = out[-1]["filed"] if out else ""
        known_day = hints is None or filed in hints
        direct = [r for f0, r in seen[filed] if f0 >= last]
        moved, total = [r for r in direct if _moved(r, tol)], len(direct)
        if not direct and known_day and tol == RESTATED:
            for f0, r in seen[filed]:
                known = drift(f0, out)
                if _moved(r) and r is not None and known and not 2 / 3 <= r / known <= 1.5:
                    moved.append(r / known)
            total = len(seen[filed])
        if not total:
            continue
        if len(moved) < MOVED_SHARE * total:
            waiting = []
            continue
        waiting += [(filed, r) for r in moved]
        if known_day:
            waiting = [w for w in waiting if w[0] == filed]
        if known_day or len(waiting) >= 2:
            ratios = [r for _, r in waiting if r is not None]
            out.append({"filed": waiting[0][0], "major": known_day,
                        "ratio": statistics.median(ratios) if ratios else None})
            waiting = []
    return out


def era_of(filed: str, breaks) -> int:
    """这个申报日的数属于第几段口径（0 = 最早那段）。"""
    return sum(1 for b in breaks if b["filed"] <= filed)


def drift(filed: str, breaks) -> float | None:
    """这个申报日的数换算到最新口径大约要乘几倍；已经是最新口径返回 1，说不清返回 None。"""
    out = 1.0
    for b in breaks:
        if b["filed"] > filed:
            if b["ratio"] is None:
                return None
            out *= b["ratio"]
    return out


def mix_error(rows, total: float, breaks) -> float | None:
    """这几个数不在同一段口径里时，合计大约差多少（占合计的比例）。同一段口径是 0，
    估不出来是 None。"""
    newest = max(r["filed"] for r in rows)
    known = [b for b in breaks if b["filed"] <= newest]
    err = 0.0
    for r in rows:
        k = drift(r["filed"], known)
        if k is None:
            return None
        err += abs(r["val"] * (k - 1))
    if not err:
        return 0.0
    return err / abs(total) if total else None


def untested(facts: dict, tags, unit_ok, days) -> set:
    """这几个换口径的日子里，哪几天前后没有同一期的数可比 —— 不知道这个科目动没动。
    毛利常常只在年报里标，HON 2026-10 剥离后的季报里就没有它。"""
    left = set(days)
    for tag in tags:
        for unit, rows in ((facts.get(tag) or {}).get("units") or {}).items():
            filed: dict = {}
            for f in rows if left and unit_ok(unit) else ():
                if f.get("start") and f.get("filed") and not is_proxy(f.get("form") or ""):
                    filed.setdefault((f["start"], f["end"]), []).append(f["filed"])
            left -= {d for d in left if any(min(v) < d <= max(v) for v in filed.values())}
    return left


def same_basis(row_a: dict, breaks_a, row_b: dict, breaks_b, unknown=()) -> bool:
    """两个科目同一期的数是不是同一段口径：都经历过的那几次换口径，要么两行都在之前、要么都在
    之后。只有一边重述过时不能相除相减 —— JNJ 2022 年第一季营收已按剥离后重述、成本没有，
    照除毛利率是 62%，实际 69%。unknown 是说不清动没动的那几天（见 untested），按动了算。"""
    shared = ({b["filed"] for b in breaks_a} & {b["filed"] for b in breaks_b}) | set(unknown)
    return all((d > row_a["filed"]) == (d > row_b["filed"]) for d in shared)


def basis_split(basis: dict | None, freq: str, ends) -> dict | None:
    """这几期营收里新旧口径混着时 -> {"filed": 最近那次改口径的申报日, "new": [期末…],
    "old": [期末…]}；同一段口径返回 None。basis 是 fetch_facts 输出的 revenue_basis。"""
    era = {e: n for e in ends if (n := ((basis or {}).get(freq) or {}).get(e)) is not None}
    if len(set(era.values())) < 2:
        return None
    top = max(era.values())
    return {"filed": basis["breaks"][top - 1]["filed"],
            "new": [e for e, n in era.items() if n == top],
            "old": [e for e, n in era.items() if n < top]}


def eras(breaks) -> list[tuple[str, str]]:
    """各段口径的申报日范围 [起, 止)，新的在前。没换过口径就是一整段。"""
    edges = [""] + [b["filed"] for b in breaks] + ["~"]      # "~" 排在任何日期之后
    return list(zip(edges, edges[1:]))[::-1]


def filed_between(facts: dict, tags, lo: str, hi: str) -> dict:
    """只留这几个标签在 [lo, hi) 之间申报的行，结构不变，可以直接喂给取数函数。"""
    out = {}
    for tag in tags:
        if tag not in facts:
            continue
        units = {u: [f for f in rows if lo <= (f.get("filed") or "") < hi]
                 for u, rows in facts[tag]["units"].items()}
        out[tag] = {**facts[tag], "units": {u: rows for u, rows in units.items() if rows}}
    return out


# --------------------------------------------------------------------------
# 从累计数补出没有单独报的季度
# --------------------------------------------------------------------------


def versions(facts: dict, tags, units, scale: float = 1.0, prefer_max: bool = False) -> dict:
    """每段期间历次申报的值：{(起, 止): [{"val", "filed"}, …]}，旧的在前。

    units 是可接受的单位，每个标签取排在前面的那个；同一天有两个值时留先出现的标签，
    prefer_max（营收）时留大的。委托书的行不算。"""
    out: dict = {}
    for tag in tags:
        by_unit = (facts.get(tag) or {}).get("units") or {}
        unit = next((u for u in units if u in by_unit), None)
        for f in by_unit.get(unit, ()):
            if f.get("start") and not is_proxy(f.get("form") or ""):
                val, filed = f["val"] * scale, f.get("filed") or ""
                seen = out.setdefault((f["start"], f["end"]), {})
                if filed not in seen or (prefer_max and val > seen[filed]):
                    seen[filed] = val
    return {k: [{"val": v[d], "filed": d} for d in sorted(v)] for k, v in out.items()}


def _minus(whole: list, part: list) -> dict:
    """两段累计数相减。两边各有好几版时取前后脚申报的一对：part 用后面还跟着 whole 的最新
    一版，whole 用紧跟其后的第一版。BAC 2013 年净利在 2016 年重述成 10,539M、九个月的数从没
    重述，拿最新的全年去减，第四季只剩 2,547M，实际 3,439M。"""
    w, p = next(((w, p) for p in reversed(part) for w in whole if w["filed"] >= p["filed"]),
                (whole[-1], part[-1]))
    return {"val": w["val"] - p["val"], "filed": max(w["filed"], p["filed"]),
            "first_filed": max(r[0].get("first_filed", r[0]["filed"]) for r in (whole, part))}


def solve_quarters(spans: dict) -> dict:
    """versions() 的结果 -> {季末: 行}：同一财年的累计数和单季数互相补。

    - 后一期累计 − 前一期累计 = 中间那一季（全年 − 前九个月 = 第四季）；
    - 上半年累计 − 第二季 = 第一季。TAP 2026 年第一季的 10-Q 不在 companyfacts 里，
      只能这样补出来。

    行是 {"val", "filed", "first_filed"}，first_filed 是两个数都公布了的那天（那天起才算得出）。
    只能喂同一个标签、同一段口径的数，跨标签相减得到的是两种口径之差。"""
    by_start: dict = {}
    for (s, e), rows in spans.items():
        by_start.setdefault(s, {})[e] = rows
    for (qs, qe), q in sorted(spans.items(), key=lambda kv: kv[0][1], reverse=True):
        if not is_quarter(qs, qe):
            continue
        prev_end = (date.fromisoformat(qs) - timedelta(days=1)).isoformat()
        for s, ents in by_start.items():
            if s < qs and qe in ents and s < prev_end and \
                    not any(abs(days_between(e, prev_end)) <= 10 for e in ents):
                ents[prev_end] = [_minus(ents[qe], q)]
    out: dict = {}
    for s, ents in by_start.items():
        prev = None
        for e in sorted(ents):
            if prev is None:
                if is_quarter(s, e):
                    out[e] = {"first_filed": ents[e][0]["filed"], **ents[e][-1]}
            elif Q_GAP_MIN <= days_between(prev, e) <= Q_GAP_MAX:
                out[e] = _minus(ents[e], ents[prev])
            prev = e
    return dict(sorted(out.items()))


def solved_quarters(facts: dict, tags, units, scale: float = 1.0,
                    prefer_max: bool = False) -> dict:
    """各标签拿自己的累计数和单季数补出季度，再合并（同期取 filed 最新，prefer_max 时同一天取大）。

    每个标签先在同一段口径里找能相减的两个数，口径按 NUDGED 细分：BAC 2025 年报的全年营收是
    新记法，九个月的数到 2026 年 10 月才按新记法重报，要等它；没有才退回前后脚申报的一对。"""
    out: dict = {}
    for tag in tags:
        if tag not in facts:
            continue
        rows: dict = {}
        cuts = eras(basis_breaks(facts, [tag], lambda u: u in units, tol=NUDGED))
        for lo, hi in cuts if len(cuts) > 1 else ():
            part = filed_between(facts, [tag], lo, hi)
            for k, r in solve_quarters(versions(part, [tag], units, scale)).items():
                rows.setdefault(k, r)
        for k, r in solve_quarters(versions(facts, [tag], units, scale)).items():
            rows.setdefault(k, r)
        for k, r in rows.items():
            cur = out.get(k)
            if cur is None or r["filed"] > cur["filed"] or (
                    prefer_max and r["filed"] == cur["filed"] and r["val"] > cur["val"]):
                out[k] = r
    return dict(sorted(out.items()))


# --------------------------------------------------------------------------
# 申报日看不出来的拆股口径
# --------------------------------------------------------------------------


def split_multiple(ratio: float, ratios, tol: float = 0.12) -> float:
    """ratio 正好是一次拆股的比例、或连着几次的乘积（或它的倒数）时返回那个倍数，否则返回 1。

    按申报日判断拆股口径（拆股之后交的就是新口径）有例外：ISRG 2022-02 的年报在 3:1 拆股之后
    才交，2020 年各季的每股收益却还是拆股前的（第一季 2.62，按股数算是 0.87）。拿净利 ÷ 股数
    去对，正好差一个拆股比例的才换算。ratios 只能给这一期**结束之后**发生的拆股：COHR 2024
    财年扣掉优先股股利后的每股亏损碰巧接近净利 ÷ 股数的 2 倍，它 2011 年拆过 2:1，与此无关。"""
    if ratio <= 0:
        return 1.0
    rs = list(ratios)
    for i in range(len(rs)):
        for j in range(i + 1, len(rs) + 1):
            m = math.prod(rs[i:j])
            for f in (m, 1 / m):
                if abs(f - 1) > 2 * tol and abs(ratio / f - 1) <= tol:
                    return f
    return 1.0


# --------------------------------------------------------------------------
# 营收该取哪个标签
# --------------------------------------------------------------------------
_SALES_TAGS = ("RevenueFromContractWithCustomerExcludingAssessedTax",
               "RevenueFromContractWithCustomerIncludingAssessedTax", "Revenues", "SalesRevenueNet")
_EXCISE_TAG = "ExciseAndSalesTaxes"
_TOTAL_REVENUE_TAGS = ("Revenues", "RevenuesNetOfInterestExpense")
_BANK_PARTS = ("InterestIncomeExpenseNet", "NoninterestIncome")
REVENUE_RULE_TAGS = tuple(dict.fromkeys(
    _SALES_TAGS + (_EXCISE_TAG,) + _TOTAL_REVENUE_TAGS + _BANK_PARTS))


def _is_excise(gross: float, net: float, tax: float) -> bool:
    return 0 < net < gross and tax > 0 and abs(gross - net - tax) <= 0.02 * tax


def gross_net_pairs(one, kinds) -> set:
    """这家公司的哪两个销售额标签是「含税、不含税」的关系：至少有一期两者之差正好是消费税。"""
    return {(a, b) for a in _SALES_TAGS for b in _SALES_TAGS for kind in kinds
            for k, tax in one(_EXCISE_TAG, kind).items()
            if k in one(a, kind) and k in one(b, kind)
            and _is_excise(one(a, kind)[k]["val"], one(b, kind)[k]["val"], tax["val"])}


def revenue_rules(one, rows: dict, kind: str, by_override: set, gross_net: set,
                  bank: bool) -> None:
    """营收各标签合并之后的三条修正（原地）。one(标签, kind) 给出单个标签的行，by_override 是
    用金融公司净收入（RevenuesNetOfInterestExpense）写入的期。"""
    # ① 含税和不含税销售额两个标签都标了：差额正好是消费税时取不含税的。只看大小会错 ——
    #    XYL 这类公司两个标签不是含税关系；TAP 又把两个标签用反了，只能靠税额认
    net = set()
    for k, row in rows.items():
        for hi, lo in gross_net:
            h, low = one(hi, kind).get(k), one(lo, kind).get(k)
            tax = one(_EXCISE_TAG, kind).get(k)
            if h and low and h["val"] == row["val"] and \
                    (tax is None or _is_excise(h["val"], low["val"], tax["val"])):
                rows[k] = low
                net.add(k)
    # ② 子集守卫：保险等行业把 ASC 606 附注子集标在 RFCWC 下（MET 曾因此少报 31.6 倍），
    #    同期 Revenues 显著更大时以其为准。override 写入的期不动：JEF 的净收入 4.7B 会被
    #    毛收入 7.4B 盖回去，同一条序列里 2022 是净、2023 是毛
    for k, full in one("Revenues", kind).items():
        if k in rows and k not in by_override and k not in net \
                and rows[k]["val"] < 0.8 * full["val"]:
            rows[k] = full
    # ③ 没标总营收的银行：剩下的 ASC 606 标签只是手续费收入（MTB 1.7B，净利却有 3.0B）。
    #    总收入 = 净利息收入 + 非息收入（MTB 2021–2023 年和它自己标的 Revenues 完全相等）；
    #    凑不齐就不出这一期
    if bank and one(_BANK_PARTS[1], kind):
        nii, other = (one(t, kind) for t in _BANK_PARTS)
        totals = [one(t, kind) for t in _TOTAL_REVENUE_TAGS]
        for k in rows.keys() | (nii.keys() & other.keys()):
            if any(k in t for t in totals):
                continue
            if k in nii and k in other:
                rows[k] = {f: nii[k][f] + other[k][f] if f == "val" else max(nii[k][f], other[k][f])
                           for f in nii[k]}
            else:
                rows.pop(k, None)


# --------------------------------------------------------------------------
# 推导营业利润之前，先看有没有漏掉大项费用
# --------------------------------------------------------------------------
UNLISTED_MAX = 0.10      # 没列进三项的费用通常超过营收的一成，就不推导


def lists_all_costs(periods) -> bool:
    """这家公司能不能用「营收 − 成本 − 研发 − 销管」推营业利润：三项之外没有大额费用才行。
    periods 是 [(营收, 三项之和, 成本费用合计, 税前利润), …]，后两个没有就给 None；季度年度放一起。

    CVX 的折旧、其他税费、勘探费都单列，照减得出 75.3B（营业利润率 40%），税前利润其实只有
    19.7B。看的是漏掉的费用占营收比例的**中位数**：逐期看会误伤有一次性项目的那几期
    （IBM 2022 年的养老金结算，COHR 2025 年二季度的减值）。优先用成本费用合计
    （CostsAndExpenses）比三项多出多少；从来没标的，用推导值和税前利润之差。
    两样都没有就没法核对，返回 True 照旧推导。"""
    for col in (2, 3):
        gaps = [((p[2] if col == 2 else p[0] - p[3]) - p[1]) / p[0]
                for p in periods if p[0] and p[col] is not None]
        if gaps:
            return statistics.median(gaps) <= UNLISTED_MAX
    return True


# --------------------------------------------------------------------------
# 归母净利
# --------------------------------------------------------------------------


def with_parent_net_income(facts: dict) -> dict:
    """没标归母净利（NetIncomeLoss）的期，用「合并净利 − 少数股东损益」补上，返回新的 facts。

    IBKR 从来不标 NetIncomeLoss，上市公司只占合并净利的两成多（2026Q3：1,348M 里的 314M），
    拿合并净利当归母净利会高估四倍。这个等式是利润表的最后一步，在同时标了三项的 72 期上
    一分不差（COHR、KR、PNC、JEF）。两个数要出自同一份申报；已经标了的期不动。"""
    src = [(facts.get(t) or {}).get("units") or {} for t in
           ("ProfitLoss", "NetIncomeLossAttributableToNoncontrollingInterest")]
    have = (facts.get("NetIncomeLoss") or {}).get("units") or {}
    units = {}
    for unit, whole in src[0].items():
        minority = {(f.get("start"), f["end"], f.get("filed")): f["val"]
                    for f in src[1].get(unit, ()) if not is_proxy(f.get("form") or "")}
        reported = {(f.get("start"), f["end"]) for f in have.get(unit, ())
                    if not is_proxy(f.get("form") or "")}
        extra = [{**f, "val": f["val"] - minority[k]} for f in whole
                 if (k := (f.get("start"), f["end"], f.get("filed"))) in minority
                 and k[:2] not in reported and not is_proxy(f.get("form") or "")]
        if extra:
            units[unit] = list(have.get(unit, ())) + extra
    if not units:
        return facts
    return {**facts, "NetIncomeLoss": {**(facts.get("NetIncomeLoss") or {}),
                                       "units": {**have, **units}}}
