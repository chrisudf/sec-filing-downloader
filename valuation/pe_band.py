# -*- coding: utf-8 -*-
"""历史 PE 带：XBRL TTM EPS × yfinance 日收盘 -> 逐日 PE -> 分位数/σ 带 + 逆向匹配。

用法:
  python pe_band.py TICKER EMAIL [--years 5] [--match 23.5,31.5] [--out OUT.json]

  --years N       回看年数（默认 5）
  --match lo,hi   逆向工程：给定一组 PE 带，反查它对应的分位数/σ 倍数/覆盖率
  --out PATH      同时写出 JSON

产出三块：
  1. PE 分布统计 + 若干候选带（min/max、各分位、均值±kσ）及各自的历史覆盖率
  2. 逐财年实现 PE（低/中/高）——用来核对某条带子是否真的框住了每一年
  3. --match 的逆向匹配——回答「这组 PE 带是按什么规则定出来的」

七个会静默出错的地方，都已处理：
- **防前视**：某交易日的 PE 用「当天已经公告的」TTM EPS，按 XBRL 的 filed 日切换，
  不是按报告期末。用期末会让 PE 带假性收窄（把还没公布的业绩提前算进去）。
- **TTM EPS = TTM 净利 ÷ 四季平均稀释股数**：EPS 和加权平均股数都不可跨季加总
  （见 fetch_facts.py:244），净利可以——所以在分子上加总，分母取四季均值。
- **拆股归一**：yfinance 的 Close 已按拆股调整，XBRL 的股数未必（companyfacts 只在
  后续财报把该期做比较期时才追溯重述——重述是**逐条**的，不是整段的）。按每条记录
  自己的最新 filed 日判定口径：filed 早于拆股生效日的记录必为拆前口径，逐条回补；
  否则 AAPL 4:1 / AMZN 20:1 这类会把拆股前整段 PE 算错一个数量级。
- **分拆**：Yahoo 把公司分拆也记成「拆股」（HON 1.061、IBM 1.046），旧股价按它调低过，股数却没变。
  分拆日之前各期的每股数按同一比例折算，见 split_parts / spin_factor。
- **ADS**：有的公司按 10-Q 申报、在美国以 ADS 交易（ONC 1 ADS = 13 股），股价是每 ADS 的，申报的
  股数是普通股，见 ads_ratio。
- **股数量纲**：发行人 iXBRL 漏标 scale 时股数按「百万股」数字入库（MCD 2024 起
  732.3 而非 7.323 亿），逐期对 净利÷稀释EPS 校正，见 fix_share_scale。
- **一次性畸变双侧剔除**：near-zero 地板只挡分母塌缩，挡不住分母膨胀——巨额一次性
  收益（AMZN 2026Q2 $53.4B Anthropic 重估）会把实现 EPS 吹大、PE 假性变低，带子的
  min/P10 被拉低后 engine 的越界诊断恰好在最该响的票上失灵。按「单季净利偏离同窗
  中位季 > ANOM_K 倍」双侧判定并整窗剔除，照 near_zero 惯例留痕。
"""
import argparse
import bisect
import json
import math
import statistics
import sys
import time
from datetime import date, timedelta
from fractions import Fraction

import httpx

try:  # 包内导入（测试）；pe_rank / foreign_band 以平级模块 import 时 valuation/ 在 sys.path 上
    from valuation import filing_xbrl, sec_rate
    from valuation.xbrl_basis import (basis_breaks, eras, filed_between, is_proxy, is_quarter,
                                      gross_net_pairs, lists_all_costs, mix_error, prepare,
                                      revenue_rules, same_basis, solved_quarters,
                                      split_multiple, untested, without_full_year_quarters,
                                      MIX_MAX, Q_GAP_MAX, Q_GAP_MIN, REVENUE_RULE_TAGS)
except ImportError:  # pragma: no cover
    import filing_xbrl
    import sec_rate
    from xbrl_basis import (basis_breaks, eras, filed_between, is_proxy, is_quarter,
                            gross_net_pairs, lists_all_costs, mix_error, prepare,
                            revenue_rules, same_basis, solved_quarters, split_multiple,
                            untested, without_full_year_quarters, MIX_MAX, Q_GAP_MAX,
                            Q_GAP_MIN, REVENUE_RULE_TAGS)

# 口径 -> 序列字段名。必须是唯一定义处：compute_band 与 main 各写一份三元表达式时，
# 加 ntm 档只改了前者，CLI 在 --basis ntm 下把 trailing 的 PE 当成 NTM 打印出来
# （MSFT 末点显示 39.7x，实际应为 30.2x）——分布统计走 compute_band 未受影响，
# 但展示层的数直接是错的。
BASIS_KEY = {"forward": "pe_forward", "trailing": "pe_trailing", "ntm": "pe_ntm"}

# 指标维度（metric）正交于口径维度（basis）：eps -> pe_*（分母=每股净利），
# rps -> ps_*（分母=每股营收，P/S 带）。整套机械（filed 可知日/拆股归一/Q4 推导/
# 分位带/子窗/畸变剔除）对两个指标同构——P/S 带给近零利润票（COIN/微利期周期股）
# 提供 PE 失效时的参照，engine 的近零利润守卫消费它。

# 一次性畸变窗口判定：单季净利偏离同窗中位季超过 ANOM_K 倍（双侧）。校准点
# （AMZN 真实数据实测）：2026-06-30 窗口（2025Q3~2026Q2，末季含 ~$42B 税后
# Anthropic 重估）偏离 1.40 倍——1.5 恰好漏掉动机案例，故取 1.25；正常零售
# 季节性（Q4 高 ~40%）偏离 <0.5 倍，2023-2025 干净窗口实测 ≤0.4 倍，余量充足。
# 已知代价：4 季内利润 >3 倍的超高速 ramp（NVDA 2023 型）窗口可能被误标——
# 那类窗口本身 PE 离散度极大，剔除且留痕好过静默混入。判定只用净利自身的
# 截面形状，不引入营业利润等第二科目，保持模块零额外取数。
# 第二个已知代价：判定是「相对同窗中位季」的，窗口自身中位季趋零时（周期底/
# 微利期）任一正常季都能越过 1.25 倍门槛，整段谷底窗口会被剔。方向上与
# near-zero 地板一致（都认为分母不代表盈利能力），且全量留痕可核对，故不额外
# 加绝对量级门槛——真要放宽，改这里而不是调 K（K 是按畸变幅度校准的）。
ANOM_K = 1.25

NI_TAGS = ["NetIncomeLoss", "ProfitLossAttributableToOwnersOfParent"]
# 合并净利（含少数股东那份）只补没有归母净利的期。它在后来的季报里带得更久，和上面混在一起
# 「取 filed 最新」会盖掉归母：CHTR 2025Q1 归母 1,217M、合并 1,409M，RKT 2024 年差几十倍
NI_FILL = ["ProfitLoss"]
# 营收候选与 fetch_facts 两份 SPEC 逐字一致（同一测试钉住），否则 P/S 的分母和估值用的营收
# 不是一回事：SOFI 曾只取到手续费收入，P/S 高了七倍。总营收 tag 与分项 tag 同期并存时取大
# （CRCL：Revenues $2,747M vs 合同收入 $110M，取小静默错 25 倍）
REV_TAGS = ["RevenueFromContractWithCustomerExcludingAssessedTax", "Revenues",
            "SalesRevenueNet", "RevenueFromContractWithCustomerIncludingAssessedTax",
            "RegulatedAndUnregulatedOperatingRevenue",
            "Revenue", "RevenueFromContractsWithCustomers"]
REV_NET = ["RevenuesNetOfInterestExpense"]      # 金融公司扣掉利息支出后的净收入，有它以它为准
# TBV 组件 tag 与 fetch_facts 的 SPEC 一致（严格同源：engine 的
# tbv = equity − goodwill − intangibles 用的正是这套 tag 的时点值）。
# 含少数股东的权益只补没有归母权益的期：两个标签同一期都报，混着「取 filed 最新」会逐期跳口径
# （VIRT 2026-06-30 归母 1,868M、合并 2,325M）
EQ_TAGS = ["StockholdersEquity"]
EQ_FILL = ["StockholdersEquityIncludingPortionAttributableToNoncontrollingInterest"]
SHOUT_TAGS = ["CommonStockSharesOutstanding"]          # us-gaap 时点流通股
SHOUT_DEI = ["EntityCommonStockSharesOutstanding"]     # dei 封面页兜底
GW_TAGS = ["Goodwill"]
PREF_TAGS = ["PreferredStockValue", "PreferredStockValueOutstanding",
             "PreferredStockIncludingAdditionalPaidInCapitalNetOfDiscount",
             "PreferredStockIncludingAdditionalPaidInCapital"]
IT_TAGS = ["IntangibleAssetsNetExcludingGoodwill", "FiniteLivedIntangibleAssetsNet"]
SH_TAGS = ["WeightedAverageNumberOfDilutedSharesOutstanding",
           "AdjustedWeightedAverageShares", "WeightedAverageShares"]
# 营业线口径带（metric="opeps"，0031）的原料：营业利润申报优先，发行人停报/从未
# 申报的期按 rev − cogs − rnd − sga 推导——三个组件的候选列表与 fetch_facts.SPEC
# 逐字一致（tests/valuation/test_op_band.py 钉住），否则带子与引擎 op1 不是同一个营业利润
OP_TAGS = ["OperatingIncomeLoss"]
COGS_TAGS = ["CostOfGoodsAndServicesSold", "CostOfRevenue", "CostOfGoodsSold"]
RND_TAGS = ["ResearchAndDevelopmentExpense"]
SGA_TAGS = ["SellingGeneralAndAdministrativeExpense"]
# 核对有没有漏掉大项费用用（xbrl_basis.lists_all_costs），同样与 SPEC 逐字一致
COSTS_TAGS = ["CostsAndExpenses"]
PRETAX_TAGS = [
    "IncomeLossFromContinuingOperationsBeforeIncomeTaxesExtraordinaryItemsNoncontrollingInterest",
    "IncomeLossFromContinuingOperationsBeforeIncomeTaxesMinorityInterestAndIncomeLossFromEquityMethodInvestments"]
# 展示用常数税率：分母 = 营业利润 × (1 − OP_TAX) ÷ 股数，只为让倍数读起来像 PE。
# 同一常数同时用于带子与引擎的前瞻分母时，它在目标价里**严格约掉**（带子倍数 ∝
# 1/(1−t)、前瞻盈利 ∝ (1−t)）——不影响任何结论，所以不按发行人税率取。
# 必须与 engine.py 的 OP_TAX 一致（同一测试钉住）
OP_TAX = 0.21
# 稀释 EPS（股数兜底反推用）：US GAAP + IFRS。BasicAndDiluted = 基本与稀释相同时合报的标签
# （MO 2019–2020 的 10-Q 只报这个；不认它，股数可知日没法按 净利÷EPS 提前，见 backfill_shares_from_eps）
EPS_TAGS = ["EarningsPerShareDiluted", "DilutedEarningsLossPerShare", "EarningsPerShareBasicAndDiluted"]


class NoSecData(RuntimeError):
    """SEC 那边本来就没有这只票的数：代码表里查不到（多数 ETF、打错的代码、不向 SEC 申报的公司），
    或者没有 XBRL 财务数据。和限流、断网分开：那些过一会儿再试可能就有，这个再试也没有。"""


def hyphenated(ticker):
    """分级股的写法：用户写 BRK.B，SEC 的代码表和 Yahoo 都写 BRK-B。"""
    return ticker.replace(".", "-")


def _sec_json(url, headers, timeout, missing=None):
    """取 SEC 的 JSON。非 200 时说清楚状态码，不把错误页当 JSON 解析；404 且给了 missing -> NoSecData。"""
    sec_rate.wait()
    r = httpx.get(url, headers=headers, timeout=timeout)
    if r.status_code == 404 and missing:
        raise NoSecData(missing)
    if r.status_code != 200:
        raise RuntimeError(f"SEC 接口返回 {r.status_code}")
    return r.json()


_CIK_TTL = 6 * 3600
_cik_table: dict = {}       # {"at", "map"}：批量跑几十只票时 SEC 的代码表（约 1 MB）只下载一次


def resolve_cik(ticker, headers):
    """代码 -> CIK。查不到抛 NoSecData，不抛 SystemExit：SystemExit 不是 Exception 的子类，
    批量跑时一只票查不到会让整个任务当场退出（docs/lessons/engineering.md 2026-12-25）。"""
    if not _cik_table or time.monotonic() - _cik_table["at"] > _CIK_TTL:
        got = _sec_json("https://www.sec.gov/files/company_tickers.json", headers, 60)
        _cik_table.update(at=time.monotonic(), map=got)
    m = _cik_table["map"]
    names = {ticker, hyphenated(ticker)}
    for v in m.values():
        if v["ticker"].upper() in names:
            return int(v["cik_str"])
    raise NoSecData(f"SEC EDGAR 中未找到 {ticker}")


def pick(facts, tags, kind, units, prefer_max=False):
    """{期末: {"val","filed","first_filed"}}。

    val 取 filed **最新**（重述/换标签后的口径更准）；可知日取 filed **最早**。
    prefer_max（营收用）：同期同 filed 打平取较大者——总营收与分项 tag 并存时取小
    是静默错误（fetch_facts.pick 的 CRCL 教训，此处同规则）。
    两者必须分开：同一期会在后续财报里作为比较期反复出现，若拿最新 filed 当可知日，
    2024 年的季度会被标成 2026 年才可知，整条 PE 序列退化成「远古 EPS 除当期价格」。
    委托书（DEF 14A 等）的行不取：它不是财报，SCHW 的薪酬-业绩表净利整体错一千倍
    （见 xbrl_basis.is_proxy）。年度行本来也被下面的 fp=="FY" 挡住（委托书的 fp 是 null），
    这里显式写出来，不靠那个巧合。
    """
    rows = {}
    for tag in tags:
        if tag not in facts:
            continue
        for unit, entries in facts[tag]["units"].items():
            if unit not in units:
                continue
            for f in entries:
                _form = f.get("form") or ""
                if is_proxy(_form):
                    continue
                end, start = f.get("end"), f.get("start")
                if kind == "instant":
                    # 时点科目（权益/商誉/无形）：无 start，只有期末快照
                    if start is not None or end is None:
                        continue
                else:
                    if start is None or end is None:
                        continue
                    days = (date.fromisoformat(end) - date.fromisoformat(start)).days
                    if kind == "annual":
                        if not 350 <= days <= 380:
                            continue
                        # AMZN 这类公司每个季报都申报一条 twelve-months-ended，长度同样落在
                        # 350~380 天里（见 fetch_facts.py:221）。只按天数过滤会把 4 个季末
                        # 都当成财年末，财年边界被切成四段、每段只剩 60 多个交易日。
                        # 例外：10-K 里 fp 标成 Q4 的整年行（COST FY2019 原始 10-K 这么标，次年 10-K
                        # 才改标 FY）。只认 FY 会让该财年晚一年才「可知」，Q4 由年度推出，整年
                        # TTM 窗口被陈旧守卫剔掉（COST 2019-12~2020-10 共 209 天）
                        _fp = f.get("fp", "FY")
                        if _fp != "FY" and not (_fp == "Q4" and _form.startswith("10-K")):
                            continue
                    if kind == "quarterly" and not is_quarter(start, end):
                        continue
                filed, val = f.get("filed", ""), float(f["val"])
                r = rows.get(end)
                if r is None:
                    rows[end] = {"val": val, "filed": filed, "first_filed": filed}
                    continue
                if filed > r["filed"] or (prefer_max and filed == r["filed"]
                                          and val > r["val"]):
                    r["val"], r["filed"] = val, filed
                if filed and (not r["first_filed"] or filed < r["first_filed"]):
                    r["first_filed"] = filed
    return dict(sorted(rows.items()))


def derive_q4(quarterly, annual):
    """Q4 = 年度 − 前三季，只对可加总的流量科目成立（净利可以，股数/EPS 不行）。"""
    for a_end, a in annual.items():
        ae = date.fromisoformat(a_end)
        in_year = {k: v for k, v in quarterly.items()
                   if 0 < (ae - date.fromisoformat(k)).days < 340}
        if len(in_year) == 3 and a_end not in quarterly:
            quarterly[a_end] = {"val": a["val"] - sum(v["val"] for v in in_year.values()),
                                "filed": a["filed"], "first_filed": a["first_filed"]}
    return dict(sorted(quarterly.items()))


def _group_rows(facts, tags, prefer_max, breaks):
    """一组同义标签 -> (annual, quarterly)，行与 pick 同形。规则见 flow_rows。"""
    kw = {"units": {"USD"}, "prefer_max": prefer_max}
    annual, quarterly = pick(facts, tags, "annual", **kw), pick(facts, tags, "quarterly", **kw)
    for lo, hi in eras(breaks):
        part = filed_between(facts, tags, lo, hi) if breaks else facts
        a, q = pick(part, tags, "annual", **kw), pick(part, tags, "quarterly", **kw)
        solved = solved_quarters(part, tags, ("USD",), prefer_max=prefer_max)
        for k, r in solved.items():
            if k not in a:
                q.setdefault(k, r)
        plain = derive_q4(dict(q), a)
        # 「年度 − 前三季」和同一标签的「年度 − 前九个月」对不上时用后者（见 fetch_facts._build_item）
        apart = {k for k in solved.keys() & a.keys() & plain.keys() - q.keys()
                 if abs(solved[k]["val"] - plain[k]["val"]) > 0.01 * abs(a[k]["val"])}
        for k, r in {**solved, **{k: r for k, r in plain.items() if k not in apart}}.items():
            if k not in quarterly and not (prefer_max and r["val"] <= 0):
                known = annual.get(k, r)["first_filed"]
                quarterly[k] = {**r, "first_filed": min(known, r["first_filed"])}
    return annual, quarterly


def flow_rows(facts, tags, prefer_max=False, hints=None, fill=(), override=()):
    """金额类科目 -> (annual, quarterly, breaks)，前两个的行与 pick 同形。

    没有单独报的季度由同一个标签的累计数补，第四季由年度减前三季补，两种相减都只在同一段口径里
    做（见 xbrl_basis）：JNJ 2021 财年的营收在剥离 Kenvue 后重述成 787 亿，前三季没有重述，
    混着减第四季只剩 98 亿，实际 248 亿。值取算得出来的最新口径，可知日仍是最早公布的那天。
    fill 只补 tags 没有的期，override 盖住同期的 tags；三组各算各的，相减不跨组。可知日取
    几组里最早的：PNC 的归母净利标签是后来的年报才补标的，这个数当季的季报里已经有了。
    hints 是营收换口径的申报日（见 basis_breaks），营收自己不传。"""
    facts = without_full_year_quarters(facts, [*tags, *fill, *override])
    proof = [t for t in (*tags, *override) if t in facts] or fill
    breaks = basis_breaks(facts, proof, lambda u: u == "USD", hints)
    annual, quarterly = {}, {}
    for group in (fill, tags, override):
        if any(t in facts for t in group):
            for out, new in zip((annual, quarterly),
                                _group_rows(facts, group, prefer_max, breaks)):
                for k, r in new.items():
                    known = min(r["first_filed"], out.get(k, r)["first_filed"])
                    out[k] = {**r, "first_filed": known}
    return dict(sorted(annual.items())), dict(sorted(quarterly.items())), breaks


def revenue_rows(facts):
    """营收的 (annual, quarterly, breaks)，和 fetch_facts 的营收序列同一套规则（revenue_rules）。"""
    facts = without_full_year_quarters(facts, REV_TAGS + REV_NET)
    out = flow_rows(facts, REV_TAGS, prefer_max=True, override=REV_NET)
    cache: dict = {}

    def one(tag, kind):
        if tag not in cache:
            cache[tag] = _group_rows(facts, [tag], False, []) if tag in facts else ({}, {})
        return cache[tag][kind == "quarterly"]

    kinds = ("annual", "quarterly")
    pairs, bank = gross_net_pairs(one, kinds), "NoninterestIncome" in facts
    for rows, kind in zip(out, kinds):
        revenue_rules(one, rows, kind, set(one(REV_NET[0], kind)), pairs, bank)
    return out


NI_COMMON = "NetIncomeLossAvailableToCommonStockholdersBasic"


def net_income_rows(facts, hints=()):
    """净利的 (annual, quarterly, breaks)。发过优先股的公司换成归普通股的净利——稀释 EPS 就是
    这么算的；大银行每年的优先股股息占净利 2%–5%，不扣的话 PE 偏低这么多。"""
    out = flow_rows(facts, NI_TAGS, hints=hints, fill=NI_FILL)
    if NI_COMMON not in facts or not any(t in facts for t in PREF_TAGS):
        return out
    com_a, com_q, _ = flow_rows(facts, [NI_COMMON], hints=hints)
    # 季报里不标归普通股净利的（花旗 2026 年起）：优先股还在的话，按上一份年报的差额平摊到季，
    # 不然同一条带子前几年扣了、最近几季没扣。fetch_facts._preferred_dividends_ttm 用同一个差额
    end = max((k for k in com_a if k in out[0]), default="")
    gap = out[0][end]["val"] - com_a[end]["val"] if end else 0
    pref = pick(facts, PREF_TAGS, "instant", {"USD"})
    live = bool(pref) and pref[max(pref)]["val"] > 0 and 0 < gap <= 0.15 * abs(out[0][end]["val"])
    for rows, common in ((out[0], com_a), (out[1], com_q)):
        for k, r in rows.items():
            c = common.get(k)
            # 差得多的不是优先股股息，是两个标签的合并范围不同
            if c and 0.85 * r["val"] <= c["val"] < r["val"]:
                rows[k] = {**r, "val": c["val"]}
            elif (not c and live and rows is out[1] and k > end and gap / 4 < 0.15 * r["val"]
                  and (date.fromisoformat(k) - date.fromisoformat(end)).days <= 400):
                rows[k] = {**r, "val": r["val"] - gap / 4}
    return out


def op_income_rows(facts):
    """营业利润的 (annual, quarterly) 行（与 pick 同形），税后展示口径 ×(1−OP_TAX)。

    为什么要营业线口径（0031）：GAAP 净利分母被营业线以下的一次性项目打断时，
    畸变过滤器会整窗剔除——IBM 2022/2024 两次养老金结算 + 2025Q4 税务结案让
    5 年窗口只剩 488 天、滞后 576 天，2025 年的重定价整段不在分布里；AMZN/GOOGL
    的 Anthropic 重估同理。这些项目都在营业线以下，换分母就免疫。
    推导规则与 fetch_facts._derive_op_income_series 相同：只补最后申报期之后的期，
    三个组件同期全在、同一段口径才算，漏了大项费用的公司（CVX）整个不推；推导期的可知日 =
    各组件可知日的最晚者（全部公布才算得出）。
    """
    rev_a, rev_q, rev_br = revenue_rows(facts)
    hints = {b["filed"] for b in rev_br}
    op_a, op_q, _ = flow_rows(facts, OP_TAGS, hints=hints)
    comps = [(*flow_rows(facts, t, hints=hints), untested(facts, t, lambda u: u == "USD", hints))
             for t in (COGS_TAGS, RND_TAGS, SGA_TAGS)]

    def _costs(i):
        """{期: 三项之和}，i 是 0 年度 / 1 季度"""
        rev = (rev_a, rev_q)[i]
        return {k: sum(c[i][k]["val"] for c in comps) for k, r in rev.items()
                if all(k in c[i] and same_basis(r, rev_br, c[i][k], c[2], c[3]) for c in comps)}

    pool = []
    for i, kind in enumerate(("annual", "quarterly")):
        total, pretax = (pick(facts, t, kind, {"USD"}) for t in (COSTS_TAGS, PRETAX_TAGS))
        pool += [((rev_a, rev_q)[i][k]["val"], c,
                  *(r[k]["val"] if k in r else None for r in (total, pretax)))
                 for k, c in _costs(i).items()]
    usable = lists_all_costs(pool)

    def _fill(op, i):
        rev, last = (rev_a, rev_q)[i], max(op, default="")
        for k, c in _costs(i).items() if usable else ():
            if k <= last:
                continue
            parts = [rev[k]] + [x[i][k] for x in comps]
            op[k] = {"val": rev[k]["val"] - c, "filed": max(p["filed"] for p in parts),
                     "first_filed": max(p["first_filed"] for p in parts)}
        return dict(sorted(op.items()))

    def _tax(rows):
        return {k: dict(v, val=v["val"] * (1 - OP_TAX)) for k, v in rows.items()}
    return _tax(_fill(op_a, 0)), _tax(_fill(op_q, 1))


def rows_by_era(facts, metric, breaks) -> list:
    """营收换过口径的公司，每段口径单独算一遍季度行 -> [{期末: 行}, …]，旧的在前。没换过是 []。

    算历史倍数要用当时的口径：JNJ 2022 年的股价里有 Kenvue，分母也该含 Kenvue；用剥离后
    重述的营收去除，P/S 会高出两成。"""
    if not breaks:
        return []
    tags = (REV_TAGS + REV_NET + list(REVENUE_RULE_TAGS) + OP_TAGS + COGS_TAGS + RND_TAGS
            + SGA_TAGS + COSTS_TAGS + PRETAX_TAGS)
    parts = [filed_between(facts, dict.fromkeys(tags), lo, hi)
             for lo, hi in reversed(eras(breaks))]
    return [(op_income_rows if metric == "opeps" else revenue_rows)(f)[1] for f in parts]


def derive_q4_avg(quarterly, annual):
    """加权平均股数的 Q4 = 4×FY均值 − 前三季之和。

    fetch_facts.py:244 说「加权股数不可加总」，指的是 年度−前三季 那个**和式**
    （会得到大负数）；股数是均值不是和，均值式 4×FY−Σ3 才成立。公司不报 Q4 10-Q，
    不补这一期的话每个滚动四季窗口都缺一角，TTM 序列会直接为空。

    调用前提：输入序列已过 normalize_splits——均值式要求 FY 与三个季度同口径，
    混用拆前/拆后口径会推出垃圾 Q4。gate 是口径归一失效时的兜底，×÷1.5 对数对称
    （旧值 0.5/2 宽到连 20:1 混口径都放行过）：单季 50% 级别的增发/回购跳变仍在
    容忍内，2:1 以上的残留口径混用会被拒掉；5:4 这类小比例混用 gate 拦不住，
    第一道防线是 normalize_splits 的逐条 filed 判定。
    """
    for a_end, a in annual.items():
        ae = date.fromisoformat(a_end)
        in_year = {k: v for k, v in quarterly.items()
                   if 0 < (ae - date.fromisoformat(k)).days < 340}
        if len(in_year) != 3 or a_end in quarterly:
            continue
        vals = [v["val"] for v in in_year.values()]
        q4 = 4 * a["val"] - sum(vals)
        if 2 / 3 * min(vals) < q4 < 1.5 * max(vals):  # 越界=口径不一致或数据异常，宁缺勿错
            quarterly[a_end] = {"val": q4, "filed": a["filed"],
                                "first_filed": a["first_filed"]}
    return dict(sorted(quarterly.items()))


def _simple_ratio(r, max_den=20):
    """离 r 最近的简单分数（r 或 1/r 的分母不超过 max_den）：2、1/8、3/2、1.05。"""
    big = float(Fraction(max(r, 1 / r)).limit_denominator(max_den))
    return big if r >= 1 else 1 / big


def _is_simple(r, max_den=20):
    return abs(_simple_ratio(r, max_den) / r - 1) < 1e-4


def _share_history(facts):
    """{(标签, 起, 止): [(申报日, 加权股数), ...]}：同一期历次申报的股数，按申报日排。"""
    seen: dict = {}
    for tag in (SH_TAGS[0], "WeightedAverageNumberOfSharesOutstandingBasic", *SH_TAGS[1:]):
        for r in ((facts.get(tag) or {}).get("units") or {}).get("shares", []):
            if r.get("start") and r.get("filed") and r["val"] > 0 and not is_proxy(r.get("form") or ""):
                seen.setdefault((tag, r["start"], r["end"]), []).append((r["filed"], float(r["val"])))
    return {k: sorted(v) for k, v in seen.items()}


def _shares_restated(history, lo, day, hi):
    """day 这天前后各报过一次的同一期，加权股数变成了几倍（中位）；没有前后两次可比 -> None。
    lo / hi 是前后两次股数口径变动的日子，不跨过它们比。day 前 4 天内申报的不用：可能已经按新股数重述
    （见 normalize_splits）。"""
    cut = (date.fromisoformat(day) - timedelta(days=4)).isoformat()
    out = []
    for rows in history.values():
        old, new = [x for x in rows if lo <= x[0] < cut], [x for x in rows if day <= x[0] < hi]
        if old and new:
            out.append(new[0][1] / old[-1][1])
    return statistics.median(out) if out else None


def split_parts(facts, splits, ads=1.0):
    """Yahoo 的拆股表 -> (真拆股 {日期: 股数变成几倍}, 分拆 [(日期 ISO, 旧股价被除以几)], 说明)。纯函数。

    Yahoo 把分拆也记成拆股：HON 2025-10-30 是 1.061、WDC 2025-02-24 是 1.323，旧收盘价都除过它，公司的
    股数一股没变。当成拆股去乘股数，分拆后重报过的期不乘、没重报的乘，两种口径混在一起。
    靠 SEC 的股数分辨：同一期在这天前后各报过一次，变了几倍就是真拆股那部分，剩下的是分拆。同一天又
    分拆又合股的能拆开：DD 2019-06-03 的 0.4725 = 三合一 × 1.4175。没有前后两次可比时看比例本身：
    2、1/8、1.05 这样的简单分数是拆股，1.061 不是。
    比例是简单分数、股数却没变：ADS 换股比改了（ads ≠ 1，或者比例是整倍数），按现在的换股比算就行，
    两边都不记。"""
    true, spins, notes, base = {}, [], [], ""
    days, history = sorted(splits), _share_history(facts)
    first = min((end for _, _, end in history), default="")
    for i, day in enumerate(days):
        r, iso = splits[day], day.isoformat()
        hi = days[i + 1].isoformat() if i + 1 < len(days) else "9999"
        s, plain = _shares_restated(history, base, iso, hi), _is_simple(r)
        if s is None:
            s = r if plain else 1.0
        elif abs(s / r - 1) <= 0.03 and abs(math.log(s / r)) <= abs(math.log(s)):
            s = r
        elif abs(s - 1) <= 0.02:
            s = 1.0
        else:
            near = _simple_ratio(s)
            s = near if abs(near / s - 1) <= 0.02 else r if plain else 1.0
        if s != 1:
            true[day] = s
            base = iso
        rest = r / s
        if abs(rest - 1) < 1e-6 or iso <= first:        # 早于第一期财报的分拆，谁也影响不到
            continue
        if s == 1 and (plain and ads != 1 or _is_simple(r, 1)):
            notes.append(f"{iso} {r:g}:1 — 申报的股数没变，应该是 ADS 换股比改了，不换算")
            continue
        spins.append((iso, rest))
        notes.append(f"{iso} 疑似分拆（Yahoo 记成 {r:g}:1 拆股，股数"
                     + ("没变" if s == 1 else f"只变成 {s:g} 倍") + f"）— 之前各期的每股数除以 {rest:.4g}，"
                     "和 Yahoo 调低过的旧股价同口径")
    return true, spins, notes


def spin_factor(end, row, spins, breaks=(), span=91):
    """这一期的利润（或净资产）要除以几，才和 Yahoo 调低过的旧股价同口径。纯函数。

    分拆日之前的期还含分出去的业务，除以分拆比例；分拆当季只含了一部分，按分拆前的天数折算
    （HON 2026-06-29 分拆，6 月季几乎整季都含）。span = 这一期多少天，时点数是 0。
    营收和营业利润在分拆后按剥离重述过的（那一行的申报日不早于换口径那天）已经不含了，不除；净利连终止
    经营一起报，从不重述，一律除。"""
    f = 1.0
    for day, r in spins:
        if any(day <= b["filed"] <= row["filed"] for b in breaks):
            continue
        before = (date.fromisoformat(day) - date.fromisoformat(end)).days + span    # 分拆前有几天
        f *= 1 + (r - 1) * (min(1.0, max(0.0, before / span)) if span else before > 0)
    return f


# 1 ADS = N 股普通股：按 10-Q 申报、在美国以 ADS 交易的公司。20-F 的公司不走这里（foreign_band.ADR_RATIO）。
# 封面上有这个字段，但不是每份都标（ONC 只有 2018-08 那一次），所以常见的先写在这里
ADS_RATIO = {"ONC": 13, "ZLAB": 10}
ADS_COVER_DAYS = 730    # 封面上的换股比只认这么多天内申报的：改成直接挂普通股以后，新的封面不会再写它


def ads_ratio(ticker, dei=None):
    """1 份在美国交易的 ADS 等于几股申报口径的普通股；直接挂普通股的公司是 1。纯函数。"""
    known = ADS_RATIO.get(ticker.upper())
    if known:
        return known
    since = (date.today() - timedelta(days=ADS_COVER_DAYS)).isoformat()
    rows = [r for u in ((dei or {}).get("EntityListingDepositoryReceiptRatio") or {})
            .get("units", {}).values() for r in u if r.get("val") and (r.get("filed") or "") >= since]
    return float(max(rows, key=lambda r: r.get("filed") or "")["val"]) if rows else 1.0


def normalize_splits(shares, splits):
    """XBRL 股数序列的拆股口径归一：filed 早于拆股生效日的记录必为拆前口径，逐条回补。

    判据是确定性的：会计准则（ASC 260）要求拆股后发出的报告对**所有列报期间**追溯
    重述加权股数，而一份在拆股生效前 filed 的文件不可能反映尚未发生的拆股——
    所以「该期最新 filed 日 vs 拆股日」逐条决定口径，不需要猜。

    旧实现按「拆股日前后各 2 期均值的跳变」整段判断，两个实测会咬人的洞：
    ① XBRL 重述是逐条的——拆股后的新报告只重述其比较期（±4 个季度左右），更老的
      期间永远停留在拆前口径。探测点（紧邻拆股日的期间）恰恰是最先被重述的，
      obs≈1 → 判「已重述」→ 更老的拆前期间整段漏掉（NVDA 2024-06 10:1 实测：
      ntm band min 5.1 vs 修复后 17.9，带子被静默拉宽）。
    ② 反向拆股（ratio<1）时「obs > ratio*0.75」恒真：已重述（obs≈1）同样满足
      0.1×0.75 的门槛，会把重述好的序列再乘 0.1，凭空错一个数量级。
    逐条判定天然覆盖两个象限与多次拆股（filed 早于两次拆股的记录依次吃到两个系数）。
    缺 filed 日的记录无法判定，保守不动并留痕。
    """
    notes = []
    for sd, ratio in sorted(splits.items(), reverse=True):
        sd_s = sd.isoformat()
        # yfinance 的拆股日是 ex-date（首个已调整交易日），ASC 260 的重述触发点是
        # 分配/生效日，可早 1-3 个日历日（NVDA 2024：分配周五 06-07，yfinance 06-10）。
        # 落在缝里 filed 的文件已重述却会被判成拆前——留 4 天缓冲：缝内口径不可判，
        # 保守不动并留痕（与缺 filed 同一处置），残留跳变哨兵兜底
        sd_cut = (sd - timedelta(days=4)).isoformat()
        fixed = skipped = ambiguous = 0
        for v in shares.values():
            filed = v.get("filed")
            if not filed:
                skipped += 1
                continue
            if sd_cut <= filed < sd_s:
                ambiguous += 1
                continue
            if filed < sd_cut:
                v["val"] *= ratio
                fixed += 1
        _amb = (f"；{ambiguous} 期 filed 落在拆股日前 4 天缓冲窗内（分配日/ex-date 缝隙，"
                "口径不可判）未动" if ambiguous else "")
        _skp = f"；{skipped} 期缺 filed 日未动" if skipped else ""
        if fixed:
            notes.append(f"{sd_s} {ratio:g}:1 拆股 — {fixed} 期最新 filed 早于拆股日"
                         "（拆前口径），已按比例回补" + _amb + _skp)
        else:
            notes.append(f"{sd_s} {ratio:g}:1 拆股 — 全部期间 filed 晚于拆股日"
                         "（XBRL 已追溯重述），无需调整" + _amb + _skp)
    return notes


def backfill_shares_from_eps(sh, ni, eps_rows):
    """稀释股数缺季用 净利÷稀释EPS 反推。

    双类股（GOOG 的 Class A/C）把加权稀释股数按股份类别打了 XBRL 维度，
    companyfacts 只保留无维度的合并口径——GOOG 实测 2019-2023 十八个季度
    有净利没股数，TTM 点只长出 7 个、NTM 配对仅 3 对，整条带子瘦成 61 天。
    净利与稀释 EPS 都有合并口径值，相除即隐含加权稀释股数。

    精度：EPS 两位小数舍入，误差 ≈ 0.005/|EPS|（重述后季度 EPS ~0.3-3 →
    0.2%~1.6%），对分位带足够；|EPS|<0.05 时舍入误差 >10%，不反推。
    口径：EPS 是每股科目，重述文件里已按拆股调整——隐含股数的拆股基准
    跟随 **EPS 条目的 filed 日**，normalize_splits 的逐条 filed 规则照常归一。

    已有股数但**可知日晚于净利与 EPS**（原始财报只有分类别股数，合并口径是一两年后的
    财报在比较期里补报的）：值照旧用申报的（更准），可知日提前到净利、EPS 都已公布的
    那天——当时靠 净利÷EPS 已能得到同一个数（差在 EPS 舍入内）。不提前的话 build_ttm_eps
    的 known 取窗口内最晚，GOOG 2022Q4–2024Q1 五个季度的股数被标成 2024-07~2025-04 才
    可知，2023-04 至 2025-04 两年的 TTM 全被陈旧守卫剔掉（498 天）。
    """
    added = 0
    for k, nv in ni.items():
        ev = eps_rows.get(k)
        if not ev or not ev.get("val") or abs(ev["val"]) < 0.05:
            continue
        if k in sh:
            known = max(nv.get("first_filed") or "", ev.get("first_filed") or "")
            if known and nv.get("first_filed") and ev.get("first_filed") \
                    and (sh[k].get("first_filed") or "") > known and nv["val"] / ev["val"] > 0:
                sh[k]["first_filed"] = known
            continue
        val = nv["val"] / ev["val"]
        if val <= 0:
            continue
        sh[k] = {"val": val, "filed": ev["filed"], "implied": True,
                 "first_filed": max(nv.get("first_filed") or "",
                                    ev.get("first_filed") or "")}
        added += 1
    return added


def align_implied_shares(sh, splits):
    """净利÷EPS 反推的股数，和一年内最近一期申报的股数正好差一个拆股比例时换过来（原地）。
    在 normalize_splits 之后跑：那边按申报日换算，管不了申报日骗人的 EPS（见 split_multiple）。"""
    pool = [(date.fromisoformat(k), k) for k, v in sh.items() if not v.get("implied")]
    for k, v in sh.items():
        near = _nearest(pool, k) if v.get("implied") and pool else None
        if near and abs((date.fromisoformat(near) - date.fromisoformat(k)).days) <= 366:
            later = [r for d, r in sorted(splits.items()) if d.isoformat() > k]
            v["val"] /= split_multiple(v["val"] / sh[near]["val"], later)


def share_scale_exp(val, implied, tol=1.5):
    """申报股数相对隐含股数的量纲偏差 -> 10 的幂次 e（0 = 同量纲或判不了）。

    MCD 实测（CIK 63908）：2024-02 的 10-K 起，加权稀释股数按「百万股」的表内
    数字直接标成 shares（732.3，不是 732,300,000）——tag 与 unit 都没变，只是
    iXBRL 的 scale 属性漏了。companyfacts 取 filed 最新值，2021 年以来的期间
    全被重述成错量纲，TTM EPS 算成 1,231 万、PE 全是 0.0x。

    判据：r = val / implied 落在 10^e × (1/tol, tol) 内、e 为非零的 3 的倍数
    （千/百万/十亿，scale 属性只会错这几档）。拆股口径差（2:1~20:1，叠加两次
    的 NVDA 4×10 = 40）落不进任何 10^±3 的 ±50% 容差带，不会被误当量纲错；
    EPS 两位小数的舍入误差在 |EPS|≥0.05 时 ≤10%，也远在容差内。
    """
    if not val or not implied or val <= 0 or implied <= 0:
        return 0
    r = val / implied
    e = 3 * round(math.log10(r) / 3)
    if e and 1 / tol < r / 10 ** e < tol:
        return e
    return 0


def unscale(val, e):
    """val ÷ 10^e。e<0 时乘整数 10^−e：除以 1e-06 会留浮点尾巴（718200000.0000001）。"""
    return val / 10 ** e if e > 0 else val * 10 ** -e


def _nearest(pool, k):
    """pool=[(date, 期末)] 里离期末 k 最近的那个期末。"""
    d = date.fromisoformat(k)
    return min(pool, key=lambda c: abs((c[0] - d).days))[1]


def fix_share_scale(sh, ni, eps_rows):
    """股数量纲校正（原地）-> [(period_end, e)]，val 已除以 10^e。

    第一个证人是同期 净利÷稀释EPS（与 backfill_shares_from_eps 同一隐含股数）。
    相邻期跳变单独不能当证人——它只说明两边口径不同，说不出哪边错。
    但只信 EPS 一个证人也会错：净利那边错量纲时，它会把**对的**股数改错（SCHW 实测：
    委托书的年度净利按千美元入库，EPS 证人说股数大了一千倍）。所以要第二个证人：
    最近一个「EPS 说没问题」的期的股数，与本期的**量级**差也得是 10^e（只比量级不卡
    ±50%：隔几年的真实股数变化在量级之内）。两个证人不一致就不动。整条序列都被
    EPS 判错（MCD 近几年就是）时没有第二个证人可问，照 EPS 改。
    无 EPS 可对的期（缺净利/EPS、|EPS|<0.05 舍入太粗、两证人不一致）最后对最近一个
    已定论期的股数：同一发行人相邻期差到 10^±3 级不可能是经营事件。
    必须在 normalize_splits 与 derive_q4_avg **之前**跑：Q4 均值式要求 FY 与三季
    同量纲，混量纲时 gate 会拒掉 Q4，滚动窗整段缺角（MCD 5 年窗 455 天陈旧点）。
    """
    exps = {}
    for k, sv in sh.items():
        nv, ev = ni.get(k), eps_rows.get(k)
        if not nv or not ev or not ev.get("val") or abs(ev["val"]) < 0.05:
            continue
        if nv["val"] / ev["val"] <= 0 or sv["val"] <= 0:   # 异号/非正：对不上
            continue
        exps[k] = share_scale_exp(sv["val"], nv["val"] / ev["val"])
    ok = [(date.fromisoformat(k), k) for k, e in exps.items() if not e]
    fixed = []
    for k, e in exps.items():
        if not e:
            continue
        if ok and 3 * round(math.log10(sh[k]["val"] / sh[_nearest(ok, k)]["val"]) / 3) != e:
            continue                                     # 两个证人不一致
        sh[k]["val"] = unscale(sh[k]["val"], e)
        fixed.append((k, e))
    settled = ok + [(date.fromisoformat(k), k) for k, _ in fixed]
    if settled:
        done = {k for _, k in settled}
        for k, sv in sh.items():
            if k in done:
                continue
            e = share_scale_exp(sv["val"], sh[_nearest(settled, k)]["val"])
            if e:
                sv["val"] = unscale(sv["val"], e)
                fixed.append((k, e))
    return sorted(fixed)


def _loo_worst(items):
    """leave-one-out 最大偏离：items=[(period_end, val)] -> (worst_ratio, anom_q, sign)。

    判据（0061）：逐季与"其余三季的中位"比。旧判据拿全窗四季中位当基准——窗内
    两季同向畸变时中位被拖走、偏离缩水到门槛之下（GOOG 2026H1 连续两季股权重估
    实测漏网：Q1'26 那扇窗 dev/median<1.25）。拿掉自己再取中位，三季里至多一季脏、
    中位必落在干净季上，单季/双季畸变同判据覆盖。sign 是偏离方向（+1 吹大 −1 打穿），
    季节性豁免要求跨年**同向**重现——方向翻转的不是季节结构。
    """
    anom_q, worst, sign = None, 0.0, 0
    for j, (k, x) in enumerate(items):
        others = [y for i2, (_, y) in enumerate(items) if i2 != j]
        med_o = statistics.median(others)
        if not med_o:
            continue
        r = abs(x - med_o) / abs(med_o)
        if r > worst:
            worst, anom_q, sign = r, k, (1 if x > med_o else -1)
    return worst, anom_q, sign


def _same_fq(k1, k2, tol=45):
    """两个期末是否为不同年份的同一财季（相隔 ≈ n×365 天，n>=1）。

    tol=45：4-4-5 财历的季度末逐年漂移最多约一周、53 周年跳一周，45 天容差
    覆盖之余仍与相邻季度（±91 天）清晰分离。"""
    days = abs((date.fromisoformat(k2) - date.fromisoformat(k1)).days)
    if days < 300:
        return False
    rem = days % 365.25
    return rem <= tol or rem >= 365.25 - tol


def _consecutive(ends) -> bool:
    """相邻期末都是"一个季度"的间隔 -> 四季窗连续。

    上限 120 天而不是 100：COST 财年 12/12/12/16 周，第四季期末离第三季 112 天。
    旧上限 100 让每扇跨过第三→第四季这 112 天的窗都被丢掉，TTM 只剩「截至第三季」
    那一扇，年报出来后仍滞后一个季度、且 fresh 照样判真（2026-11-27 加 COST 时撞上）。
    120 仍远小于缺一季的间隔（≥160 天），连续性校验的本意不变。

    16 周季度直接申报在 10-Q 里的发行人（KR/ACI 的第一季）由 pick 的 is_quarter 收下。"""
    return all(Q_GAP_MIN <= (b - a).days <= Q_GAP_MAX for a, b in zip(ends, ends[1:]))


def _valid_windows(ni_q):
    """滚动四季窗迭代器（相邻期末一个季度间隔的连续性校验，见 _consecutive）。

    loo_outlier_map 与 loo_covered_periods 必须扫**同一批**窗口——各写一份窗口
    校验会在边界窗上判出两个答案（季节性密度闸的分母与分子随之错位）。"""
    qs = sorted(ni_q.items())
    for i in range(3, len(qs)):
        window = qs[i - 3:i + 1]
        if _consecutive([date.fromisoformat(k) for k, _ in window]):
            yield window


def _loo_all(items, anom_k):
    """窗内**每个** leave-one-out 偏离越界的季度 -> [(period_end, sign)]。

    与 _loo_worst 的分工：裁决单扇窗看最坏的那个季（argmax），但建
    季节性档案（omap）必须收全部越界季——只记 argmax 时，两个都属真季节
    结构的季度里较强的那个会赢下每一扇窗，较弱的永远进不了 omap，于是
    _window_verdict 剥掉冠军后把亚军当一次性事故，整扇窗被否（PR #16 评审）。"""
    out = []
    for j, (k, x) in enumerate(items):
        others = [y for i2, (_, y) in enumerate(items) if i2 != j]
        med_o = statistics.median(others)
        if not med_o:
            continue
        r = abs(x - med_o) / abs(med_o)
        if r > anom_k:
            out.append((k, 1 if x > med_o else -1))
    return out


def loo_outlier_map(ni_q, anom_k=ANOM_K):
    """全序列滚动四季窗扫一遍，记录**每个**「leave-one-out 偏离 > anom_k」的季度
    及其方向 -> {period_end: sign}。季节性豁免的原料：同一财季跨年反复成为同向
    离群季，是结构不是事故。

    一窗多季全收（不是只收 argmax）：两个季度都属真季节结构时，较强的那个会
    赢下每一扇窗，较弱的永远进不了 omap；_window_verdict 剥掉冠军后重跑，亚军
    因档案里查无跨年重现而被当成一次性事故，整扇窗被否——那个「循环处理窗内
    多个季节季」的设计就永远走不到第二轮（PR #16 评审）。"""
    omap = {}
    for window in _valid_windows(ni_q):
        for k, sign in _loo_all([(k, v["val"]) for k, v in window], anom_k):
            omap.setdefault(k, sign)
    return omap


def loo_covered_periods(ni_q):
    """出现在至少一扇完整四季窗里的期末集合——季节性密度闸的分母原料（0022 C1）。

    分母若数「同财季有数据的所有年份」，从未进过任何完整窗（相邻季缺失、结构上
    不可能被 loo_outlier_map 标记）的期末也会被算成「该重现而没重现」，密度被
    人为压低。只有可能被标记的期末才有资格进分母。"""
    covered = set()
    for window in _valid_windows(ni_q):
        covered.update(k for k, _ in window)
    return covered


def is_recurring_seasonal(anom_q, sign, omap, covered, min_recur=2):
    """离群季 anom_q 的形态是否为**结构性**季节重现 -> bool。

    稳定季节性（INTU 财年 Q3 占全年 60-70%、玩具股 Q4 重）在 leave-one-out 判据下
    峰值季占全年 > 2.25/5.25 ≈ 43% 就会让**每一扇** TTM 窗都被标畸变——三个口径
    全灭，compute_band 报「有效交易日仅 0 天」还把锅甩给披露滞后。一次性事件
    （AMZN Anthropic 重估、Rivian、税改）都是单窗/单期形态，同财季其他年份不会
    同向离群，照旧剔除。

    两道闸（0022 C1 补第二道）：
    ① 跨年同向重现 >= min_recur 次（原判据）；
    ② 密度：同财季**其他**年份里（分母只数进过完整四季窗的期末，见
       loo_covered_periods），同向离群的年份须占**至少一半**。真季节性本质上
       年年重现；商誉减值这类一次性项目结构性扎堆在同一财季（年度减值测试季）、
       却隔多年才来一次——14 年里 3 次 Q4 减值不是季节结构，修前它豁免掉当期
       减值季、TTM EPS 被打穿还标成「稳定季节性」。
    已知代价：① 连续 3 年以上的超高速 ramp（每年同一季都创阶跃）可能被当成季节性
    放行——那类窗口本就属"误标好过混入"的灰区；② 近年才形成的季节性（并购来的
    季节性业务）在其重现次数占到历史一半之前照旧被剔——方向与"误标好过混入"一致，
    且全量留痕（anom_windows）可核对。"""
    others = [k2 for k2 in covered if k2 != anom_q and _same_fq(anom_q, k2)]
    n = sum(1 for k2 in others if omap.get(k2) == sign)
    return n >= min_recur and 2 * n >= len(others)


# 爬升豁免：向上离群季的净利增量里，至少这个比例由营业利润的增量带来（都比「其余三季中位」，
# 营业利润用 op_income_rows 的税后口径）= 业务真实增长，不是营业线以下的一次性收益。
# 比金额不比倍数：刚转盈时有经营杠杆，净利倍数天然比营业利润大（TSLA 2021Q2 净利 ×3.2、
# 营业利润 ×2.2，按倍数会被误剔）。GOOG/AMZN 2026 的股权重估在营业线以下，营业利润几乎没动，照旧剔
RAMP_OP_FRAC = 0.5
RAMP_NEW_HIGH = 1.2
RAMP_REV = 1.1


def _op_backed(q, pool, op, frac=RAMP_OP_FRAC, ni_all=None, rev=None):
    """向上离群季 q 是不是「涨上去并保持住、由营业利润带起来」的爬升（只用窗内季度，不看未来）。纯函数。

    四个条件：q 之前窗内有季度（爬升要有起点）；q 之后的季度都不低于 q 之前那几季的中位（没跌回去）；
    创新高——q 的净利 ≥ 它之前 8 季最高值 × RAMP_NEW_HIGH（ni_all 给了且之前至少 4 季时才查。META 2019 型：
    FTC 罚款压低 Q1/Q2'19，Q4'19 恢复正常相对它们「跳升」、营业利润也跟着，但只比 2018 高点高 7%，是恢复
    不是爬升；NVDA 2023 是周期低谷后的爬升，Jul-23 是前高的 2 倍，算）；
    营收跟着涨——q 的营收 ≥ q 之前窗内季度营收中位 × RAMP_REV（rev 给了时查；缺数不豁免。MSTR 型：
    比特币公允价值变动记在营业利润里，营业利润和净利一起「爬升」，营收没动）；
    净利增量至少 frac 由营业利润增量带来。"""
    others = [k for k, _ in pool if k != q]
    if q not in op or any(k not in op for k in others):
        return False
    vals = dict(pool)
    before = [vals[k] for k in others if k < q]
    if not before:
        return False
    base = statistics.median(before)
    if any(vals[k] < base for k in others if k > q):
        return False
    if rev is not None:
        bk = [k for k in others if k < q]
        if q not in rev or any(k not in rev for k in bk):
            return False
        if rev[q]["val"] < RAMP_REV * statistics.median(rev[k]["val"] for k in bk):
            return False
    if ni_all:
        prior = [v["val"] for k, v in sorted(ni_all.items()) if k < q][-8:]
        if len(prior) >= 4 and vals[q] < RAMP_NEW_HIGH * max(prior):
            return False
    d_ni = vals[q] - statistics.median(vals[k] for k in others)
    d_op = op[q]["val"] - statistics.median(op[k]["val"] for k in others)
    return d_ni > 0 and d_op >= frac * d_ni


def _window_verdict(items, anom_k, omap, covered, op=None, trace=None, ni_all=None, rev=None):
    """整窗四季的畸变裁决 -> (anomalous, anom_q, seasonal_q)。

    季节性豁免此前只裁单一 argmax（0022 C0）：豁免掉季节峰值季之后，窗内**并存**
    的一次性畸变（偏离落在 anom_k 与峰值偏离之间）被顺带放行，窗口还被标成
    「稳定季节性保留」——合成复现：TTM EPS 吹大 25%、PE 少算 20%、零留痕。
    修法：argmax 属季节结构时把它从窗里拿掉、对剩余季度重跑 leave-one-out，
    亚军仍越界且自身不属季节结构时照旧整窗标畸变。循环处理"窗内多个季节季"；
    剩 <3 季时停止——2 季的 leave-one-out 退化为两点互比，没有干净中位可言。
    op（季度营业利润，与 ni 同形）给了时，向上离群且营业利润同步跳升的季（_op_backed）
    按真实增长处理：和季节季一样从窗里拿掉再看剩余季度，trace["ramp_q"] 留痕。"""
    seasonal_q = None
    pool = list(items)
    while len(pool) >= 3:
        worst, anom_q, sign = _loo_worst(pool)
        if not anom_q or worst <= anom_k:
            return False, None, seasonal_q
        if is_recurring_seasonal(anom_q, sign, omap, covered):
            seasonal_q = seasonal_q or anom_q
            pool = [(k, v) for k, v in pool if k != anom_q]
            continue
        if op and sign > 0 and _op_backed(anom_q, pool, op, ni_all=ni_all, rev=rev):
            if trace is not None:
                trace.setdefault("ramp_q", anom_q)
            pool = [(k, v) for k, v in pool if k != anom_q]
            continue
        return True, anom_q, seasonal_q
    return False, None, seasonal_q


def build_ttm_eps(ni_q, sh_q, anom_k=ANOM_K, omap=None, covered=None, op_q=None, rev_q=None,
                  breaks=(), era_q=(), spins=()):
    """滚动四季 TTM EPS，附「最早可知日」= 四个季度里最晚的 filed 日。

    附一次性畸变标记（anomalous）：单季净利偏离同窗中位季 > ANOM_K 倍即整窗标记。
    双侧判定——巨额一次性收益把 EPS 吹大（PE 假低）和巨额减值把 EPS 打穿（PE 假高）
    是同一种"分母不代表盈利能力"，near-zero 地板只挡得住后者的极端形态。标记不删点
    （删点会让 ntm 配对的 i+4 错位），由消费侧跳过并计数。
    季节性豁免（0008，0022 改由 _window_verdict 裁决）：离群季属季节结构时保留窗口
    并标 seasonal_q；豁免季节季后窗内仍有越界的一次性季则照旧整窗标畸变（C0），
    判据/密度闸/代价见 is_recurring_seasonal 与 _window_verdict 的 docstring。
    超高速 ramp（NVDA 2023、TSLA 2021 型）：给了 op_q 且营业利润同步跳升的不剔（_op_backed，
    2026-12-10 起；此前单年阶跃照剔）。没有 op_q 时行为不变。
    omap/covered 可由调用方传入复用（compute_band 的 FY 层豁免用同一套表），
    None 则自建；两者必须来自同一 ni_q。
    breaks/era_q（营收换口径的分界和 rows_by_era 的结果）给了时，四季从同一段口径里取，
    最早凑齐的那段优先；哪段都凑不齐、混着算又差 5% 以上的窗口不出（HON 2026-10 剥离后，
    近四季三旧一新，每股营收会高出六成）。
    spins（split_parts 的分拆）：分拆日之前的季度，利润除以 spin_factor，折成留下来的那部分业务的。
    除在每季的分子上，不乘在股数上：四季的股数是取平均的，横跨分拆日的窗口会差几个百分点。
    """
    pts, qs = [], sorted(ni_q.items())
    if anom_k and omap is None:
        omap = loo_outlier_map(ni_q, anom_k)
    if anom_k and covered is None:
        covered = loo_covered_periods(ni_q)
    for i in range(3, len(qs)):
        window = qs[i - 3:i + 1]
        if not _consecutive([date.fromisoformat(k) for k, _ in window]):
            continue
        if breaks:
            same = next((q for q in era_q if all(k in q for k, _ in window)), None)
            if same:
                window = [(k, {**same[k], "first_filed": min(same[k]["first_filed"],
                                                             v["first_filed"])}) for k, v in window]
            else:
                err = mix_error([v for _, v in window], sum(v["val"] for _, v in window), breaks)
                if err is None or err > MIX_MAX:
                    continue
        sh = [sh_q.get(k) for k, _ in window]
        if not all(sh):
            continue
        avg_sh = sum(s["val"] for s in sh) / 4
        if avg_sh <= 0:
            continue
        known = max(max(v["first_filed"] for _, v in window),
                    max(s["first_filed"] for s in sh))
        if not known:
            continue
        trace = {}
        if anom_k:
            anomalous, anom_q, seasonal_q = _window_verdict(
                [(k, v["val"]) for k, v in window], anom_k,
                omap or {}, covered or set(), op=op_q, trace=trace, ni_all=ni_q, rev=rev_q)
        else:
            anomalous, anom_q, seasonal_q = False, None, None
        cut = [spin_factor(k, v, spins, breaks) for k, v in window]
        ttm = sum(v["val"] / c for c, (_, v) in zip(cut, window))
        pts.append({"period_end": window[-1][0], "known_from": known, "spun": any(c != 1 for c in cut),
                    "ttm_ni": ttm, "avg_diluted_shares": avg_sh, "ttm_eps": ttm / avg_sh,
                    "anomalous": anomalous,
                    "anom_q": anom_q if anomalous else None,
                    # 被剔窗口不再列为"季节性保留"——seasonal_windows 的语义是
                    # 「被豁免 = 留在分布里」，剔了还挂季节标签会误导核对
                    "seasonal_q": seasonal_q if not anomalous else None,
                    "ramp_q": trace.get("ramp_q") if not anomalous else None})
    return sorted(pts, key=lambda p: p["known_from"])


def years_ago(n):
    """date.today() 往回 n 年。不用 replace(year=)——闰日运行时目标年 2/29 多半
    不存在，ValueError 会让整条带子在每个 2 月 29 日全天缺席。"""
    return date.today() - timedelta(days=round(365.25 * n))


def blank_redundant_windows(out, first):
    """长窗口和短窗口是同一段样本时把长窗口的分位置空。原地改 out，返回 out。纯函数。

    有效样本从 first 才开始：first 晚于 5 年窗口起点 -> 10y 里没有 5y 之外的数据，r10 与 r5
    是同一段样本（SOFI/HOOD 盈利才一两年、TSLA 2022 年前亏损/近零被剔）；晚于 3 年窗口起点
    -> r5 同理。重复的数摆出来像「10 年里也这么低」，留空更诚实。只看起点：样本中间被剔的段
    （GOOG/AMZN 的一次性畸变、数据缺口）不算年份不够。out["short"] = 被置空的窗口年数。"""
    out["first"] = first
    out["short"] = []
    if not first:
        return out
    for n, shorter in ((10, 5), (5, 3)):
        if first > years_ago(shorter).isoformat() and out.get(f"r{n}") is not None:
            out[f"r{n}"] = None
            out["short"].append(n)
    return out


def pctile(sv, p):
    k = (len(sv) - 1) * p / 100.0
    f = int(k)
    c = min(f + 1, len(sv) - 1)
    return sv[f] + (sv[c] - sv[f]) * (k - f)


def rank_of(sv, x):
    return 100.0 * bisect.bisect_left(sv, x) / len(sv)


def coverage(sv, lo, hi):
    return 100.0 * (bisect.bisect_right(sv, hi) - bisect.bisect_left(sv, lo)) / len(sv)


def load_inputs(ticker, email, years=5):
    """一次下载，供多份带子（pe/ps 指标）共用：companyfacts + yfinance 历史价 + 拆股表。

    compute_band 每次自行下载是已知病灶（2 个 SEC 请求 + 1 次 yfinance 历史价），
    多指标时代价翻倍还容易撞限速——fetch_facts 先 load 一次再喂给各 compute_band。
    hist 回看 years+1 年：inputs 只能喂给 years 不大于它的 compute_band。
    """
    ticker = ticker.upper()
    H = {"User-Agent": f"sec-filing-downloader pe_band ({email})"}
    cik = resolve_cik(ticker, H)
    resp = _sec_json(f"https://data.sec.gov/api/xbrl/companyfacts/CIK{cik:010d}.json", H, 90,
                     missing=f"SEC 没有 {ticker}（CIK {cik}）的 XBRL 财务数据")
    # companyfacts 落后于最新年报时并入那份年报自带的 XBRL（SEC 从 2026-04-09 起不收录
    # IFRS 20-F：TSM 停在 FY2024，foreign_band 的「20-F 之后 7 季年报未出」就是这么来的）
    resp = filing_xbrl.supplement(resp, cik, H)
    allf = resp["facts"]
    facts = allf.get("us-gaap") or allf.get("ifrs-full")
    if not facts:
        raise NoSecData(f"{ticker}（CIK {cik}）没有 us-gaap/ifrs-full 数据")
    raw_facts, facts = facts, prepare(facts)
    import yfinance as yf
    tk = yf.Ticker(hyphenated(ticker))
    hist = tk.history(period=f"{years + 1}y", auto_adjust=False)
    if hist.empty:
        raise RuntimeError(f"yfinance 取不到 {ticker} 价格")
    splits = {d.date(): float(r) for d, r in tk.splits.items() if r and float(r) != 1.0}
    # taxonomy 随 inputs 下传（0020）：报错分类要区分「外国发行人」与「历史太短」，
    # ifrs 是前者最强的形态证据。判据必须与上面 facts 的选择同为**真值**判断
    # （0022 C7）：空 us-gaap 桩 + 有数据的 ifrs-full 并存时，facts 取了 IFRS，
    # 按键存在判 taxonomy 会标成 us-gaap——外国发行人被分类成「历史太短」
    # 另一套 taxonomy（两套都有数时）：SONY/TM 在 FY2021 由 US GAAP 换 IFRS，facts 取了
    # us-gaap 就只到 2020/2021。pe_band 自己不用；foreign_band 拼年度 EPS 时要两套都看
    alt = allf.get("ifrs-full") if raw_facts is allf.get("us-gaap") else allf.get("us-gaap")
    return {"cik": cik, "facts": facts, "facts_alt": alt or {}, "dei": allf.get("dei") or {},
            "hist": hist, "splits": splits, "years": years,
            "taxonomy": "us-gaap" if allf.get("us-gaap") else "ifrs-full",
            "supplement": resp.get("_supplement")}


def build_trailing_nolag(unfiltered_rows, main_band_last_date, prefix="pe",
                         min_rows=60, window=252, min_gap=20):
    """无滞后 trailing 对照块——**必须**喂过滤前的全序列。

    主带（ntm 口径）结构性缺最近约一年：分母是"该日之后 12 个月实际实现的 EPS"，
    那个未来对最近的交易日还没发生。compute_band 里 `series = [s for s in series
    if key in s]` 会把这些天整段删掉，而它们在 trailing 口径下**是有值的**。
    所以这里接收的必须是过滤**之前**的 `_unfiltered`——传过滤后的 series 进来，
    产出的"无滞后对照"会和主带一样滞后，等于什么都没补上（既有的
    other_basis_median 正是这个坑）。

    抽成独立函数是为了能被哨兵用合成数据直接验：构造"最后一个 NTM 观测之后还有
    若干 trailing-only 行"的输入，断言 gap_since_main_band 抓到了那一段。
    """
    rows = [r for r in unfiltered_rows if r.get(f"{prefix}_trailing")]
    if len(rows) < min_rows:
        return None
    win = rows[-window:]
    vals = sorted(r[f"{prefix}_trailing"] for r in win)
    gap = [r for r in rows if r["date"] > main_band_last_date]
    return {
        "basis": "trailing", "note": "分母=过去12个月，与主带不同口径，不可直接相减",
        "span": {"start": win[0]["date"], "end": rows[-1]["date"]},
        "days": len(vals),
        "pctiles": {p: pctile(vals, p) for p in (25, 50, 75)},
        "current": rows[-1][f"{prefix}_trailing"],
        "current_date": rows[-1]["date"],
        # 主带盲区那一段单独给：这正是"最近一年倍数去哪了"的答案
        "gap_since_main_band": (
            {"span": {"start": gap[0]["date"], "end": gap[-1]["date"]},
             "days": len(gap),
             "p50": pctile(sorted(r[f"{prefix}_trailing"] for r in gap), 50)}
            if len(gap) >= min_gap else None)}


def _has_nonusd_units(facts, tags) -> bool:
    """非美元申报形态：给定 tag 下存在 USD 系以外的货币单位（ASML 的 EUR 等）。"""
    for t in tags:
        for u in (facts.get(t) or {}).get("units") or {}:
            if u not in ("USD", "shares") and "/" not in u:
                return True
    return False


def insufficient_q_msg(ticker, detail, taxonomy, facts, tags, n_annual, n_q,
                       n_num_q=None) -> str:
    """季度序列不足的报错分类（0020）。

    「外国发行人常无季度 XBRL」此前是唯一措辞——美股新上市票（年度 0 期 +
    2 个季度）也被诊断成外国发行人，实测把失败原因带偏。外国发行人措辞只给
    真正像外国发行人的形态：ifrs taxonomy / 非美元申报 / 有年度却无任何季度
    （20-F 年报节奏）；其余按「历史太短」呈现，并给出可行动的下一步。

    n_num_q（股数那一处传入，= 净利÷EPS 兜底所用的**净利**季度期数）：净利有长历史
    而股数一期都没有 = 股数/EPS 只按股份类别维度申报（伯克希尔 A/B 股：2016 年起
    companyfacts 里既无合并股数也无 EPS，净利÷EPS 兜底也没料）。这不是"新上市"，
    等多少 10-Q 都不会好——2026-11-27 加 BRK-B 时旧措辞把它说成"历史太短、待后续 10-Q"。
    外国形态先判（#45 评审）：伯克希尔型只从「历史太短」那一档里分出来，原本判成
    外国发行人的形态（ifrs / 非美元 / 有年度无季度）不受影响。走到这一档时 n_q==0
    已隐含年度股数也是 0 期——BRK 正是年度、季度都没有合并口径。"""
    foreign = (taxonomy == "ifrs-full" or _has_nonusd_units(facts, tags)
               or (n_annual > 0 and n_q == 0))
    if foreign:
        return (f"{ticker} 季度 XBRL 不足（{detail}）"
                "——外国发行人常无季度 XBRL，本工具需要季度序列")
    if n_q == 0 and n_num_q and n_num_q >= 8:
        return (f"{ticker} 季度 XBRL 不足（{detail}）"
                "——股数/EPS 只按股份类别维度申报（伯克希尔 A/B 股型），SEC 汇总接口无合并"
                "口径，TTM 带做不出来；看前瞻 PE")
    return (f"{ticker} 季度 XBRL 不足（{detail}）"
            "——历史太短（新上市发行人常见），带子需 >=4 个连续季度，"
            "待后续 10-Q 申报后再试")


def compute_band(ticker, email, years=5, basis="forward", include_series=False,
                 metric="eps", inputs=None):
    """算出历史 PE/P.S 分布，返回纯数据 dict（不打印）。

    供 CLI 与 fetch_facts.py 共用——engine.py 是零联网的确定性计算层，
    带子必须由数据层算好塞进 facts.json，不能让引擎自己去取。
    metric="eps"（PE 带，默认）、"rps"（P/S 带，分母=每股营收）或 "opeps"
    （营业线口径带，分母=营业利润×(1−OP_TAX)÷股数，见 op_income_rows）；
    inputs=load_inputs(...) 可复用已下载数据，None 则自行下载。
    """
    ticker = ticker.upper()
    if inputs is None:
        inputs = load_inputs(ticker, email, years)
    elif inputs.get("years", years) < years:
        raise RuntimeError("inputs 的价格窗口比请求的 years 短，请重新 load_inputs")
    facts, hist = inputs["facts"], inputs["hist"]
    ads = ads_ratio(ticker, inputs.get("dei"))
    splits, spins, spin_notes = split_parts(facts, inputs["splits"], ads)
    cik = inputs["cik"]
    NUM_TAGS, P, NUM_WORD = {"eps": (NI_TAGS + NI_FILL, "pe", "净利"),
                             "rps": (REV_TAGS, "ps", "营收"),
                             "opeps": (REV_TAGS, "peop", "营业利润")}[metric]
    # 一次性畸变守卫按利润类分母生效（净利 / 营业利润），营收不做（见下方注释）
    ANOM_ON = metric in ("eps", "opeps")

    rev_a, rev_q, rev_br = revenue_rows(facts)
    if metric == "opeps":
        ni_a, ni_q = op_income_rows(facts)
        if not ni_q and inputs.get("taxonomy") != "ifrs-full" and len(rev_q) >= 8:
            raise RuntimeError(f"{ticker} 没有申报营业利润，也推不出来（成本、研发、销管三项不齐，"
                               "或者还有大项费用没列在里面）")
    elif metric == "rps":
        ni_a, ni_q = rev_a, rev_q
    else:
        ni_a, ni_q, _ = net_income_rows(facts, {b["filed"] for b in rev_br})
    if len(ni_q) < 4:
        raise RuntimeError(insufficient_q_msg(
            ticker, f"{NUM_WORD} {len(ni_q)} 期", inputs.get("taxonomy"),
            facts, NUM_TAGS, len(ni_a), len(ni_q)))
    # 年度序列可以为空（首个完整财年年报未出的新上市发行人：有季度 XBRL、FY 长度
    # 行 0 期，SPCX 型）——此前一路走到财年边界表才 fy_ends[-1] IndexError，
    # 数据形态问题必须以「样本不足」级别的干净 RuntimeError 呈现，不是崩栈
    if not ni_a:
        raise RuntimeError(f"{ticker} 年度{NUM_WORD} 0 期——新上市发行人常见"
                           "（首个完整财年年报未出），待首个完整财年后可用")
    sh_a = pick(facts, SH_TAGS, "annual", {"shares"})
    sh_q = pick(facts, SH_TAGS, "quarterly", {"shares"})
    # 股数兜底（0060）：反推的分子必须是净利（与 EPS 同分子），与本带 metric 无关。
    # 兜底在归一之前——隐含条目带 EPS 侧的 filed 日，逐条拆股规则照常适用
    eps_q = pick(facts, EPS_TAGS, "quarterly", {"USD/shares"})
    eps_a = pick(facts, EPS_TAGS, "annual", {"USD/shares"})
    if metric == "eps":
        ni4sh_a, ni4sh_q = ni_a, ni_q
    else:
        ni4sh_a, ni4sh_q, _ = net_income_rows(facts, {b["filed"] for b in rev_br})
    # 量纲校正在兜底之前：只改申报值，兜底补进来的隐含股数天然是对的量纲
    scl_q = fix_share_scale(sh_q, ni4sh_q, eps_q)
    scl_a = fix_share_scale(sh_a, ni4sh_a, eps_a)
    imp_q = backfill_shares_from_eps(sh_q, ni4sh_q, eps_q)
    imp_a = backfill_shares_from_eps(sh_a, ni4sh_a, eps_a)
    # 归一必须在 derive_q4_avg **之前**：Q4 = 4×FY − Σ3Q 的均值式要求 FY 与三个
    # 季度同口径。旧顺序（先推导后归一）在拆股年会先用混口径推出垃圾 Q4、
    # 再对垃圾整段乘系数——两步各错一次
    split_notes = normalize_splits(sh_q, splits)
    normalize_splits(sh_a, splits)
    align_implied_shares(sh_q, splits)
    if scl_q or scl_a:
        _scl = sorted(scl_q + scl_a)
        _exps = "/".join(f"10^{e}" for e in sorted({e for _, e in _scl}))
        split_notes.append(f"股数量纲: {len(scl_q)} 个季度 + {len(scl_a)} 个财年的加权稀释股数"
                           f"是同期 净利÷稀释EPS 的 {_exps} 倍（{_scl[0][0]}~{_scl[-1][0]}，"
                           "XBRL scale 属性漏标），已校正到隐含量纲")
    if imp_q or imp_a:
        split_notes.append(f"股数兜底: {imp_q} 个季度 + {imp_a} 个财年由 净利÷稀释EPS 反推"
                           "（股数 XBRL 仅按股份类别维度申报，companyfacts 无合并口径；"
                           "EPS 舍入误差 ~0.2-1.6%）")
    split_notes += spin_notes
    sh_q = derive_q4_avg(sh_q, sh_a)
    if ads != 1:
        for v in (*sh_q.values(), *sh_a.values()):
            v["val"] /= ads
        split_notes.append(f"1 ADS = {ads:g} 股普通股：股价是每 ADS 的，每股数已折成每 ADS")
    if len(sh_q) < 4:
        raise RuntimeError(insufficient_q_msg(
            ticker, f"{NUM_WORD} {len(ni_q)} 期/股数 {len(sh_q)} 期",
            inputs.get("taxonomy"), facts, SH_TAGS, len(sh_a), len(sh_q),
            # 伯克希尔型判据看兜底用的净利，不看本带分子（rps/opeps 时是营收/营业利润）
            n_num_q=len(ni4sh_q)))
    # 残留口径跳变哨兵：逐条 filed 规则的兜底（yfinance 拆股日偏差、罕见的不重述
    # 再申报都会在相邻期股数上留下台阶）。只留痕不修数——修数需要能定位口径边界，
    # 启发式做不到，上面的教训就是这么来的
    # 百倍以上的台阶例外：不是增发回购、也不是拆股归一残留，是 fix_share_scale 没有
    # 锚可对的量纲错。它不能只留痕——错量纲那一侧的 PE 差 10^3~10^6 倍，近零地板
    # 还会把**对的**那一侧当"分母塌缩"剔掉（MCD 修前：147 天真值被剔、留下一带 0.0x），
    # 而哪一侧错判不了，只能整条不出
    _sq = sorted(sh_q.items())
    for (k1, v1), (k2, v2) in zip(_sq, _sq[1:]):
        r = v2["val"] / v1["val"] if v1["val"] else 0
        if r and not 0.01 < r < 100:
            raise RuntimeError(
                f"{ticker} {k1}→{k2} 相邻期股数跳变 {r:.3g}x——百倍以上不是经营事件，"
                "疑似 XBRL 股数量纲错（scale 漏标）且无同期 净利÷稀释EPS 可校正，"
                "哪一段是错量纲判不了，PE 带不出")
        if r and not 2 / 3 < r < 1.5:
            split_notes.append(f"⚠ {k1}→{k2} 相邻期股数跳变 {r:.3g}x——若非大额增发/"
                               "回购/并购，拆股口径归一可能有残留，请核对该期 filed 与拆股日")

    # 畸变守卫只对 eps 生效：ANOM_K=1.25 按净利一次性损益校准（AMZN 1.40x），
    # 营收没有"一次性膨胀"的常见类似物，极端季节性票（游戏/税务软件 Q4 >2.25×
    # 中位是常态结构）会被整段误剔——P/S 带宁可保留全部窗口。
    # _omap/_cov 在窗口层与 FY 层之间共享：季节性豁免两层必须同一判据，各建一张表
    # 会在边界窗上判出两个答案
    # opeps 同样开：营业线**以内**的一次性（重组、诉讼和解、减值）照旧由它剔除，
    # 换分母只免疫营业线以下的那一类
    _omap = loo_outlier_map(ni_q) if ANOM_ON else {}
    _cov = loo_covered_periods(ni_q) if ANOM_ON else set()
    # 爬升豁免只给净利带：opeps 带的分子就是营业利润，拿它自证会把营业线以内的一次性也放行
    _op_q = _rev_q = None
    if metric == "eps":
        try:
            _op_q = op_income_rows(facts)[1] or None
            _rev_q = rev_q or None
        except Exception:      # 营业利润/营收取不齐（金融股等）：不豁免，行为同以前
            _op_q = _rev_q = None
        if not _rev_q:
            _op_q = None       # 没有营收就判不了爬升，不豁免
    # 净利不随剥离重述（终止经营也算在净利里），按口径取数只给营收和营业利润
    _br = rev_br if metric != "eps" else []
    pts = build_ttm_eps(ni_q, sh_q, anom_k=(ANOM_K if ANOM_ON else None),
                        omap=_omap, covered=_cov, op_q=_op_q, rev_q=_rev_q,
                        breaks=_br, era_q=rows_by_era(facts, metric, _br), spins=spins)
    if not pts:
        raise RuntimeError(f"{ticker} 无法构造连续四季 TTM EPS")

    # forward 口径：用「该财年最终实现的」EPS 反算当年每一天的 PE。
    # 这是**刻意**用后见之明——它不是交易信号，而是在回答「这只票在某财年里，
    # 按该财年真实 EPS 算，实际交易在什么倍数区间」。要复刻「财年交易区间」这类
    # 预测，需要的历史分布正是它；用滚动 TTM 口径去比会系统性差一个增长率。
    eps_fy = {e: ni_a[e]["val"] / spin_factor(e, ni_a[e], spins, _br, 365) / sh_a[e]["val"]
              for e in ni_a if e in sh_a and sh_a[e]["val"] > 0 and ni_a[e]["val"] > 0}
    fy_ends = sorted(ni_a)
    # 亏损年 PE 无意义，整年从分布里剔除——不说出来的话会被当成"数据缺了一段"
    dropped = [e for e in fy_ends if e not in eps_fy and e >= str(date.today().year - years)]
    # 财年层面的一次性畸变（forward 口径的对应物）：FY 含畸变季则该年实现 EPS 同样
    # 不代表盈利能力，与亏损年同等处置——整年剔除并单独留痕。
    # 季节性豁免与窗口层同一判据同一张 _omap（0008）：稳定季节性票的**每一个** FY
    # 都含 >1.25x 离群季，不豁免则 forward 口径整段剔穿
    anom_fys, seasonal_fys = [], []
    for e in (list(eps_fy) if ANOM_ON else []):
        ae = date.fromisoformat(e)
        qkv = [(k, v["val"]) for k, v in ni_q.items()
               if 0 <= (ae - date.fromisoformat(k)).days < 340]
        if len(qkv) != 4:
            continue
        # 与 build_ttm_eps 同一裁决（财年 = 固定四季窗）：豁免季节季后仍有越界的
        # 一次性季则整年照剔（C0 的 FY 层同型泄漏）
        _anom, _, _seas = _window_verdict(qkv, ANOM_K, _omap, _cov)
        if _anom:
            del eps_fy[e]
            anom_fys.append(e)
        elif _seas:
            seasonal_fys.append(e)

    def fy_of(d):
        i = bisect.bisect_left(fy_ends, d)
        return fy_ends[i] if i < len(fy_ends) else None

    # ntm 口径：某期末之后 12 个月**实际实现**的 EPS = 4 个季度后那一点的 TTM EPS。
    # 这是与 engine 严格同源的口径——engine 算 rev1 = TTM×(1+g)，前瞻期恒为 NTM
    # 而非财年（见 valuation_prompt.fwd_window 的 docstring）。forward 口径按财年
    # 切，只在 report_end = 财年末时才与 engine 重合（MSFT 是，AMZN 的 Q2 报告期
    # 不是）。要让 engine 的目标 PE 与历史分位严格可比，就得用这一档。
    by_end = sorted(pts, key=lambda p: p["period_end"])
    ntm_after, ntm_anom = {}, set()
    for i in range(len(by_end) - 4):
        a, b = by_end[i], by_end[i + 4]
        da = date.fromisoformat(a["period_end"])
        db = date.fromisoformat(b["period_end"])
        if 350 <= (db - da).days <= 380 and b["ttm_eps"] > 0:
            # ntm 的分母是未来窗口 b：b 含一次性畸变季（如 AMZN 2026Q2 的重估收益）
            # 时该分母不代表盈利能力，整段映射剔除并在消费侧按天计数
            if b.get("anomalous"):
                ntm_anom.add(a["period_end"])
            else:
                ntm_after[a["period_end"]] = b["ttm_eps"]

    start = years_ago(years).isoformat()
    knowns = [p["known_from"] for p in pts]
    series = []
    anom_days = {"trailing": 0, "ntm": 0}
    now_pt = None
    stale_days = 0
    nan_close_days = 0
    # 陈旧点守卫：Q4 被 sanity gate 拒掉时 build_ttm_eps 会跳过含缺口的 4 个窗口，
    # bisect 回退拿到的可能是 5 个季度前的点——「宁缺勿错」的缺必须真缺，
    # 拿陈旧 EPS 除当期价格混进分布比缺一段更糟。>210 天（约缺一个季度以上）跳过留痕
    STALE_DAYS = 210
    for ts, row in hist.iterrows():
        d = ts.date().isoformat()
        if d < start:
            continue
        px = float(row["Close"])
        # NaN 收盘（yfinance 偶发空行/停牌残行，KO/AAPL 实测）必须在源头剔掉：
        # NaN 既 truthy 又过不了任何比较，下游全部失守——混进分布 pstdev 直接抛
        # AttributeError（整条带子死于 pe_band_error），落在 trailing 尾段则
        # trailing_nolag.current=NaN 一路流进 prompt/stdout 渲染成「nanx」。留痕计数
        if math.isnan(px):
            nan_close_days += 1
            continue
        rec = {"date": d, "close": px}
        i = bisect.bisect_right(knowns, d) - 1
        if i >= 0 and (date.fromisoformat(d)
                       - date.fromisoformat(pts[i]["period_end"])).days > STALE_DAYS:
            stale_days += 1
            i = -1
        now_pt = pts[i] if i >= 0 else None      # 循环走完 = 最新收盘那天已公布的那扇窗
        if i >= 0 and pts[i]["ttm_eps"] > 0:
            if pts[i].get("anomalous"):
                anom_days["trailing"] += 1
            else:
                rec[f"{P}_trailing"] = px / pts[i]["ttm_eps"]
                rec["ttm_eps"] = pts[i]["ttm_eps"]
                rec["ttm_period"] = pts[i]["period_end"]
        if i >= 0:
            # ntm 不再嵌套在 ttm_eps>0 之下：分母是未来窗口的 EPS，与当前已知 TTM
            # 是否为正无关（负 TTM 期恰是周期底，realized-NTM 视角本应有值）
            if pts[i]["period_end"] in ntm_anom:
                anom_days["ntm"] += 1
            else:
                ntm_eps = ntm_after.get(pts[i]["period_end"])
                if ntm_eps:
                    rec[f"{P}_ntm"] = px / ntm_eps
                    rec["ntm_eps"] = ntm_eps
        fy = fy_of(d)
        if fy and fy in eps_fy:
            rec[f"{P}_forward"] = px / eps_fy[fy]
            rec["fy_eps"] = eps_fy[fy]
            rec["fy"] = fy
        if any(k in rec for k in (f"{P}_trailing", f"{P}_forward", f"{P}_ntm")):
            series.append(rec)

    key = f"{P}_{basis}"
    # 对照档固定选 trailing（唯一一档不依赖后见之明，任何标的都必然有值）
    other = f"{P}_trailing" if basis != "trailing" else f"{P}_forward"
    # 过滤**之前**留一份全序列：下面 `key in s` 会把 ntm 口径无值的天（=最近约一年）
    # 整段删掉，而 trailing 口径在那些天是有值的。既有的 other_basis_median 算在
    # 过滤之后，因此同样带着滞后——想要一条"能看到最近一年"的对照必须用这份。
    _unfiltered = series
    series = [s for s in series if key in s]
    if len(series) < 60:
        raise RuntimeError(
            f"{ticker} {basis} 口径有效交易日仅 {len(series)} 天，样本不足"
            + ("（forward 口径需要该财年已披露年报，本财年至今必然缺）"
               if basis == "forward" else
               "（ntm 口径需要该日之后满 4 个季度已披露，最近一年必然缺）"
               if basis == "ntm" else ""))

    # 分母趋零时 PE 无信息量：AMZN 2022 年滚动 EPS 逼近零，ntm 口径下算出 300x
    # 这类数——不是"贵"，是除以了一个接近 0 的数。均值/σ/max 会被单点带飞，而
    # engine.pe_band_check 正是用 min/max 判"该票从未出现过的倍数"，被污染就失效。
    # 规则：剔除 EPS < 窗口内 EPS 中位数 25% 的交易日（此时 PE 已是中位倍数的 4 倍
    # 以上，纯由分母塌缩造成）。forward 口径按亏损财年整年剔除是同一思路的离散版。
    # P/S 不剔：营收只会慢慢变大，低于中位 25% 的是高成长公司的早年，不是塌缩。剔了 10 年分位会变样，
    # 页面上又看不出来（TSLA 曾少 97 天）
    EPS_KEY = {f"{P}_forward": "fy_eps", f"{P}_trailing": "ttm_eps",
               f"{P}_ntm": "ntm_eps"}[key]
    eps_all = sorted(s[EPS_KEY] for s in series if s.get(EPS_KEY)) if metric != "rps" else []
    near_zero = []
    if eps_all:
        floor = 0.25 * pctile(eps_all, 50)
        near_zero = [s["date"] for s in series if (s.get(EPS_KEY) or 0) < floor]
        if near_zero:
            series = [s for s in series if (s.get(EPS_KEY) or 0) >= floor]
    if len(series) < 60:
        raise RuntimeError(f"{ticker} {basis} 口径剔除盈利塌缩期后仅剩 {len(series)} 天，样本不足")

    pes = [s[key] for s in series]
    other_pes = sorted(s[other] for s in series if other in s)
    sv = sorted(pes)
    mean, sd_ = statistics.mean(pes), statistics.pstdev(pes)
    cur = series[-1]

    pcts = {p: pctile(sv, p) for p in (1, 5, 10, 25, 50, 75, 90, 95, 99)}

    # 窗口真实起止 + 滞后天数：调用方（报告/前端）此前只拿到 days 与 years，于是把
    # "近5年/近3年"当成了窗口跨度。ntm 口径**结构性**缺最近约 12 个月（某日的分母是
    # 该日之后 4 个季度实现的 EPS，那个未来还没发生），MSFT 实测全窗止于 10 个月前。
    # 不把真实日期报出去，读者就无法知道"最近一年的倍数不在这条带子里"。
    span = {"start": series[0]["date"], "end": series[-1]["date"],
            "lag_days": (date.today() - date.fromisoformat(series[-1]["date"])).days}

    # 窗口内漂移：同一条带子里"最近一年的观测"与"更早的观测"分开给 P50。带子跨 3-5 年，
    # 期间发生过 re-rating 的票会被平均成一个看不出分歧的中枢——分段后 regime 是否在
    # 移动直接可见。按观测点数切（≈252 个交易日 = 1 年），不足两段就不出。
    drift = None
    if len(series) >= 2 * 252:
        _late, _early = series[-252:], series[:-252]
        drift = {
            "late": {"span": {"start": _late[0]["date"], "end": _late[-1]["date"]},
                     "days": len(_late), "p50": pctile(sorted(s[key] for s in _late), 50)},
            "early": {"span": {"start": _early[0]["date"], "end": _early[-1]["date"]},
                      "days": len(_early), "p50": pctile(sorted(s[key] for s in _early), 50)}}
        drift["delta_pct"] = (drift["late"]["p50"] / drift["early"]["p50"] - 1
                              if drift["early"]["p50"] else None)

    # 无滞后 trailing 对照：补上主带子结构性看不见的最近一年。**分母口径不同**
    # （trailing = 价÷过去12个月，主带 ntm = 价÷未来12个月），成长股 trailing 系统性
    # 高出约一个增长率——MSFT 实测同一天 trailing 39.7 / ntm 30.2 = 1.316，恰好等于
    # FY2026/FY2025 EPS 之比 1.316，是算术不是巧合。因此这里只出**纯数据**：换算成
    # 可比口径需要一个前瞻增速，那是判断层的输入，由 engine 用 base g 完成并标注。
    # 必须喂 _unfiltered（过滤前）——传 series 进去等于产出一条和主带同样滞后的
    # "无滞后对照"，那正是 other_basis_median 的坑。函数 docstring 里也钉了这条。
    trailing_nolag = (build_trailing_nolag(_unfiltered, series[-1]["date"], P)
                      if basis != "trailing" else None)

    # 近 3 年子窗分位：5 年全窗把 2021 零利率 regime 的倍数原样计入（AMZN 全窗
    # P50≈31x 比手工参考带的中位还高），直接拿全窗 P50 当锚会把泡沫期抬进锚里。
    # 子窗按日历日切——ntm 口径最近一年天然无实现值，子窗实际覆盖会更短，days
    # 如实报告；样本 <60 天不出，宁缺勿错。供 engine 交易区间/判断层 PE 锚优先取用。
    RECENT_YEARS = 3
    recent = None
    if years > RECENT_YEARS:
        rstart = years_ago(RECENT_YEARS).isoformat()
        _rrows = [s for s in series if s["date"] >= rstart]
        rsv = sorted(s[key] for s in _rrows)
        # 子窗与全窗同一覆盖门槛（250 天）：GOOG 实测全窗兜底修回 490 天后，
        # 子窗仍只剩 ~60 天被污染的尾巴——60 天的 P50 拿去当锚比没有锚更糟。
        # 子窗不够厚就回退全窗（消费侧的 recent→pctiles 回退链天然接住）
        if len(rsv) >= 250:
            recent = {"years": RECENT_YEARS, "days": len(rsv),
                      "min": rsv[0], "max": rsv[-1],
                      # 子窗同样要报真实起止：标称"近3年"、ntm 口径下实际覆盖
                      # 常常只有 2 年出头且止于一年前（MSFT 实测 2023-08~2025-10）
                      "span": {"start": _rrows[0]["date"], "end": _rrows[-1]["date"],
                               "lag_days": (date.today()
                                            - date.fromisoformat(_rrows[-1]["date"])).days},
                      "pctiles": {p: pctile(rsv, p) for p in (10, 25, 50, 75, 90)}}

    bounds = [(fy_ends[i - 1] if i else "0000-00-00", fy_ends[i]) for i in range(len(fy_ends))]
    bounds.append((fy_ends[-1], "9999-99-99"))
    fy_rows = []
    for lo_d, hi_d in bounds:
        seg = sorted(s[key] for s in series if lo_d < s["date"] <= hi_d)
        if len(seg) < 20:
            continue
        fy_rows.append({"fy_end": hi_d if hi_d != "9999-99-99" else "本财年至今",
                        "low": seg[0], "median": pctile(seg, 50),
                        "high": seg[-1], "days": len(seg)})

    # 覆盖率门槛：有效天数不足一个财年（<250 交易日）时，分布不代表"该票的历史"，
    # 锚/交易区间/中枢检查在消费侧全部停用（看 thin_coverage 字段）。双类股股数
    # 维度化导致的原料缺口（GOOG 实测 5 年仅 61 天）、新上市、长停牌都会踩到——
    # 薄样本照出不误（排查用），但不给它锚的话语权。
    out = {
        "ticker": ticker, "cik": cik, "basis": basis, "metric": metric,
        "years": years, "days": len(series), "thin_coverage": len(series) < 250,
        "mean": mean, "median": pcts[50], "stdev": sd_, "min": sv[0], "max": sv[-1],
        "pctiles": pcts, "recent": recent, "fiscal_years": fy_rows, "current": cur,
        # 真实窗口起止/滞后、窗口内漂移、无滞后 trailing 对照（见各自构造处的注释）
        "span": span, "drift": drift, "trailing_nolag": trailing_nolag,
        "other_basis": other.split("_")[1],
        # 注意：other_basis_median 算在 `key in s` 过滤**之后**，因此与主带同样带滞后。
        # 要无滞后的 trailing 参照请用 trailing_nolag
        "other_basis_median": (pctile(other_pes, 50) if other_pes else None),
        "split_notes": split_notes, "dropped_fys": dropped,
        "anom_windows": [{"period_end": p["period_end"], "quarter": p["anom_q"],
                          "ttm_eps": p["ttm_eps"], "known_from": p["known_from"]}
                         for p in by_end if p.get("anomalous")],
        # 季节性豁免的窗口/财年单独留痕：被豁免 = 保留在分布里，读者要能核对
        # "为什么这票的 Q4 高峰没被当畸变剔掉"
        "seasonal_windows": [{"period_end": p["period_end"], "quarter": p["seasonal_q"]}
                            for p in by_end if p.get("seasonal_q")],
        "seasonal_fys": seasonal_fys,
        "anom_days": anom_days, "anom_fys": anom_fys, "stale_days": stale_days,
        "nan_close_days": nan_close_days,
        "near_zero_days": len(near_zero),
        "near_zero_range": ([near_zero[0], near_zero[-1]] if near_zero else None),
        "candidates": [{"name": n, "lo": lo, "hi": hi, "mid": (lo + hi) / 2,
                        "coverage_pct": coverage(sv, lo, hi)}
                       for n, lo, hi in (("最低 / 最高", sv[0], sv[-1]),
                                         ("P5 / P95", pcts[5], pcts[95]),
                                         ("P10 / P90", pcts[10], pcts[90]),
                                         ("P25 / P75", pcts[25], pcts[75]),
                                         ("均值 ±1.0σ", mean - sd_, mean + sd_),
                                         ("均值 ±1.5σ", mean - 1.5 * sd_, mean + 1.5 * sd_),
                                         ("均值 ±2.0σ", mean - 2 * sd_, mean + 2 * sd_))],
    }
    if basis == "trailing":
        # 最新收盘那天已公布的 TTM 窗口，不管它进没进分布。current 是「末个有效点」，亏损 / 畸变 /
        # 近零的窗口被剔以后会停在几个月甚至几年前（MSTR 停在 2020-07）；pe_rank 靠这一项分清
        # 「现在是亏损」和「停在哪天」。数据断档（> STALE_DAYS）时是 None
        out["latest_window"] = ({k: now_pt[k] for k in ("period_end", "known_from", "ttm_eps")}
                                if now_pt else None)
        # 最新窗口里有按分拆比例折算过的季度：是估计值，表上要说一句
        out["spin_in_ttm"] = ({"date": spins[-1][0], "ratio": spins[-1][1]}
                              if now_pt and now_pt.get("spun") else None)
    if include_series:
        out["series"] = series
    out["_sorted"] = sv
    return out


COVER_LAG, COVER_BACK = 75, 100     # 封面股数的日期：季末之后 75 天内，或者往前 100 天内
COVER_JUMP = 0.05


SHARES_NEAR = 550       # 天


def _drop_misscaled(*pools):
    """原地删掉量级标错的股数：和前后 SHARES_NEAR 天里各来源股数的中位差 100 倍以上的。
    HBAN 2015-03 封面写成 8,090 亿股（实际 8 亿），CRM 有一期封面是 134 股。-> 删掉的 [(期, 值)]。"""
    pts = [(date.fromisoformat(k).toordinal(), v["val"]) for rows in pools for k, v in rows.items() if v["val"] > 0]
    out = []
    for rows in pools:
        for k in list(rows):
            n, x = date.fromisoformat(k).toordinal(), rows[k]["val"]
            mid = statistics.median_low(v for d, v in pts if abs(d - n) <= SHARES_NEAR) if x > 0 else 0
            if x <= 0 or not 0.01 < x / mid < 100:
                out.append((k, x))
                del rows[k]
    return sorted(out)


def _shares_for(e, spot, cover, avg):
    """季末 e 配哪个股数 -> (行, 哪一种) 或 (None, None)。纯函数。

    先用资产负债表上同一天的流通股（spot）。没有就用财报封面的（cover，日期在季末之后几周）：和权益出自同一
    份申报，取季末之后最早的一条；后面没有才往前找。封面可能已经含季末之后才发的股：和上一季的封面差
    COVER_JUMP 以上、而当季加权股数（avg）和上一季几乎一样时，变动在季末之后，用上一季的（"late"）。
    都没有才用加权稀释股数（"avg"）。"""
    if e in spot:
        return spot[e], "spot"
    day = date.fromisoformat(e)
    gap = {k: (date.fromisoformat(k) - day).days for k in cover}
    after = min((k for k, n in gap.items() if 0 < n <= COVER_LAG), default=None)
    before = max((k for k, n in gap.items() if -COVER_BACK <= n <= 0), default=None)
    if after and before:
        a, b, w = cover[after]["val"], cover[before]["val"], (avg.get(e) or {}).get("val")
        if w and abs(a / b - 1) > COVER_JUMP and abs(w / b - 1) <= 0.02:
            return cover[before], "late"
    if after or before:
        return cover[after or before], "cover"
    old = max((k for k in spot if 0 < (day - date.fromisoformat(k)).days <= COVER_BACK), default=None)
    if old:
        return spot[old], "spot"
    return (avg[e], "avg") if e in avg and avg[e]["val"] > 0 else (None, None)


def compute_ptbv_band(ticker, email, years=5, inputs=None):
    """金融股历史 P/TBV 带（trailing 口径：当日已知最新每股有形账面价值）。

    与 compute_band 输出 schema 兼容（pctiles/recent/min/max/days/basis/metric），
    供 engine 金融股分支的带检查与判断层 P/TBV 锚注入。只有 trailing 口径——
    TBV 是存量不是流量，"已实现 NTM"对它没有 PE/PS 那样的意义；银行估值惯例
    也是当前 P/TBV vs 自身历史。时点科目免 TTM 加总与 Q4 推导，比 PE 带简单：
    每股 TBV = (权益 − 优先股 − 商誉 − 无形)/时点流通股（与 engine.tbv_ps 同构，股数怎么配见 _shares_for），
    可知日 = 各组件 first_filed 最大值。近零/负权益期照 near-zero 惯例剔除留痕。
    """
    ticker = ticker.upper()
    if inputs is None:
        inputs = load_inputs(ticker, email, years)
    elif inputs.get("years", years) < years:
        raise RuntimeError("inputs 的价格窗口比请求的 years 短，请重新 load_inputs")
    facts, hist = inputs["facts"], inputs["hist"]
    ads = ads_ratio(ticker, inputs.get("dei"))
    splits, spins, spin_notes = split_parts(facts, inputs["splits"], ads)

    eq = {**pick(facts, EQ_FILL, "instant", {"USD"}), **pick(facts, EQ_TAGS, "instant", {"USD"})}
    gw = pick(facts, GW_TAGS, "instant", {"USD"})
    it = pick(facts, IT_TAGS, "instant", {"USD"})
    pref = pick(facts, PREF_TAGS, "instant", {"USD"})
    # 分母 = **时点流通股**：TBV 是时点存量，除以当季加权平均是拿流量均值配存量——增发季（SOFI 型
    # 一次性摊薄）加权数≈新股数的一半，每股 TBV 会被高估近一倍，带子整段失真。逐季各配各的
    # （_shares_for）：JPM 的 us-gaap 时点股数只有年末有，整条带子只用它的话二、三季度全丢。
    # 三种股数都按逐条 filed 规则做拆股归一；加权稀释只作最后兜底并留痕
    spot, cover = ({k: v for k, v in pick(src, tags, "instant", {"shares"}).items() if v["val"] > 0}
                   for src, tags in ((facts, SHOUT_TAGS), (inputs.get("dei") or {}, SHOUT_DEI)))
    w_a, w_q = (pick(facts, SH_TAGS, kind, {"shares"}) for kind in ("annual", "quarterly"))
    # 整段都按千股、百万股填的：和 compute_band 一样，先用同期 净利÷稀释EPS 校正
    ni_a, ni_q, _ = net_income_rows(facts)
    for rows, ni, kind in ((w_a, ni_a, "annual"), (w_q, ni_q, "quarterly")):
        fix_share_scale(rows, ni, pick(facts, EPS_TAGS, kind, {"USD/shares"}))
    split_notes = normalize_splits(cover or spot or w_q, splits)
    for rows in ((spot, w_q, w_a) if cover else (w_q, w_a) if spot else (w_a,)):
        normalize_splits(rows, splits)
    avg = derive_q4_avg(w_q, w_a)
    bad = _drop_misscaled(spot, cover, avg)
    if bad:
        split_notes.append(f"股数量纲: {len(bad)} 期和前后各期差 100 倍以上，不用（"
                           + "、".join(f"{k} {x:.3g} 股" for k, x in bad[-3:]) + "）")
    if len(eq) < 4 or len(spot) + len(cover) + len(avg) < 4:
        raise RuntimeError(f"{ticker} XBRL 不足（权益 {len(eq)} 期/股数 "
                           f"{max(len(spot), len(cover), len(avg))} 期），P/TBV 带需要季度级时点序列")

    # 商誉/无形 carry-forward：银行的余额表科目通常每季都报，但个别标的只在 10-K
    # 报无形——缺季按 0 处理会让 TBV 逐季跳台阶，且与 engine「取最新时点值」的
    # 口径相悖。取 ≤ 该期末的最近一期，其 first_filed 计入可知日；真无历史才是 0
    _gw_items = sorted(gw.items())
    _it_items = sorted(it.items())
    _pf_items = sorted(pref.items())

    def _carry(items, e, max_days=None):
        prev = None
        for k, x in items:
            if k <= e:
                if max_days is None or (date.fromisoformat(e) - date.fromisoformat(k)).days <= max_days:
                    prev = x
            else:
                break
        return prev or {"val": 0.0, "first_filed": ""}

    pts, by_avg, late = [], [], []
    for e, v in sorted(eq.items()):
        gwv = _carry(_gw_items, e)
        itv = _carry(_it_items, e)
        # 优先股只在年报里标的公司（BAC）沿用上一份；停用多年的旧标签不沿用（和引擎一样 400 天）
        pfv = _carry(_pf_items, e, 400)
        tbv = v["val"] - gwv["val"] - itv["val"] - pfv["val"]
        s_, how = _shares_for(e, spot, cover, avg)
        if s_ is None:
            continue
        if how == "avg":
            by_avg.append(e)
        elif how == "late":
            late.append(e)
        known = max(x for x in (v["first_filed"], gwv.get("first_filed") or "",
                                itv.get("first_filed") or "", pfv.get("first_filed") or "",
                                s_["first_filed"]) if x)
        pts.append({"period_end": e, "known_from": known,
                    "tbv_ps": tbv / spin_factor(e, v, spins, span=0) / (s_["val"] / ads)})
    pts.sort(key=lambda p: p["known_from"])
    if not pts:
        raise RuntimeError(f"{ticker} 无法构造每股 TBV 序列")
    split_notes += spin_notes
    if ads != 1:
        split_notes.append(f"1 ADS = {ads:g} 股普通股：每股 TBV 已折成每 ADS")
    # 只说窗口里的那几期：更早的没有股数也影响不到带子
    used = [p["period_end"] for p in pts if p["period_end"] >= years_ago(years).isoformat()]
    by_avg, late = ([e for e in es if used and e >= used[0]] for es in (by_avg, late))
    shares_basis = "weighted_avg_fallback" if len(by_avg) * 2 > len(used) else "instant"
    if by_avg:
        split_notes.append(f"⚠ {len(by_avg)} 期没有时点流通股 XBRL（{by_avg[0]}~{by_avg[-1]}），分母退回加权"
                           "稀释股数——增发季的每股 TBV 会被高估，带子仅供参考")
    if late:
        split_notes.append(f"⚠ {'、'.join(late[-3:])} 封面股数比上一季多了或少了 5% 以上，而当季加权股数"
                           "和上一季一样：变动发生在季末之后，仍用上一季的封面股数")

    start = years_ago(years).isoformat()
    knowns = [p["known_from"] for p in pts]
    series = []
    stale_days = 0
    nan_close_days = 0
    neg_days = []
    for ts, row in hist.iterrows():
        d = ts.date().isoformat()
        if d < start:
            continue
        px = float(row["Close"])
        if math.isnan(px):
            nan_close_days += 1  # 同 compute_band：NaN 收盘在源头剔除并留痕
            continue
        i = bisect.bisect_right(knowns, d) - 1
        if i >= 0 and (date.fromisoformat(d)
                       - date.fromisoformat(pts[i]["period_end"])).days > 210:
            stale_days += 1     # 数据缺口时 bisect 会回退到跨季旧点，陈旧分母不入分布
            continue
        if i >= 0 and pts[i]["tbv_ps"] <= 0:
            neg_days.append(d)  # 负/零 TBV 期照 near-zero 惯例留痕，不静默消失
            continue
        if i >= 0:
            series.append({"date": d, "close": px, "ptbv": px / pts[i]["tbv_ps"],
                           "tbv_ps": pts[i]["tbv_ps"], "period_end": pts[i]["period_end"]})
    if len(series) < 60:
        raise RuntimeError(f"{ticker} P/TBV 有效交易日仅 {len(series)} 天，样本不足")

    tps = sorted(x["tbv_ps"] for x in series)
    floor = 0.25 * pctile(tps, 50)
    near_zero = [x["date"] for x in series if x["tbv_ps"] < floor]
    if near_zero:
        series = [x for x in series if x["tbv_ps"] >= floor]
    if len(series) < 60:
        raise RuntimeError(f"{ticker} 剔除权益趋零期后仅剩 {len(series)} 天，样本不足")

    vals = [x["ptbv"] for x in series]
    sv = sorted(vals)
    pcts = {p: pctile(sv, p) for p in (1, 5, 10, 25, 50, 75, 90, 95, 99)}
    recent = None
    RECENT_YEARS = 3
    if years > RECENT_YEARS:
        rstart = years_ago(RECENT_YEARS).isoformat()
        rsv = sorted(x["ptbv"] for x in series if x["date"] >= rstart)
        if len(rsv) >= 250:   # 子窗与全窗同一覆盖门槛，理由见 compute_band
            recent = {"years": RECENT_YEARS, "days": len(rsv),
                      "min": rsv[0], "max": rsv[-1],
                      "pctiles": {p: pctile(rsv, p) for p in (10, 25, 50, 75, 90)}}
    cur = series[-1]
    return {
        "ticker": ticker, "cik": inputs["cik"], "basis": "trailing", "metric": "tbvps",
        "years": years, "days": len(series), "thin_coverage": len(series) < 250,
        "mean": statistics.mean(vals), "median": pcts[50], "stdev": statistics.pstdev(vals),
        "min": sv[0], "max": sv[-1], "pctiles": pcts, "recent": recent, "current": cur,
        "split_notes": split_notes, "shares_basis": shares_basis,
        "stale_days": stale_days, "nan_close_days": nan_close_days,
        "neg_equity_days": len(neg_days),
        "neg_equity_range": ([neg_days[0], neg_days[-1]] if neg_days else None),
        "near_zero_days": len(near_zero),
        "near_zero_range": ([near_zero[0], near_zero[-1]] if near_zero else None),
    }


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("ticker")
    ap.add_argument("email")
    ap.add_argument("--years", type=int, default=5)
    ap.add_argument("--basis", choices=("forward", "trailing", "ntm"), default="forward",
                    help="forward=按该财年已实现EPS（复刻「财年交易区间」用这个）；"
                         "trailing=按当日已公告的滚动TTM EPS；"
                         "ntm=按该日已知最新TTM期末之后12个月实现的EPS"
                         "（与 engine 的前瞻期严格同源；较日历日起算最多滞后一季）")
    ap.add_argument("--metric", choices=("eps", "rps", "opeps"), default="eps",
                    help="eps=PE 带（默认）；rps=P/S 带（分母=每股营收，"
                         "近零利润票的参照——PE 失效的域换 PS 是教科书答案）；"
                         "opeps=营业线口径带（分母=营业利润×(1−21%%)÷股数，"
                         "营业线以下的一次性项目免疫）")
    ap.add_argument("--match")
    ap.add_argument("--out")
    a = ap.parse_args()

    try:
        b = compute_band(a.ticker, a.email, a.years, a.basis,
                         include_series=bool(a.out), metric=a.metric)
    except RuntimeError as e:
        raise SystemExit(str(e))
    sv = b.pop("_sorted")
    P, LBL, EW, NUMW = {"eps": ("pe", "PE", "EPS", "净利"),
                        "rps": ("ps", "P/S", "每股营收", "营收"),
                        "opeps": ("peop", "营业线 PE", "每股税后营业利润",
                                  "营业利润")}[a.metric]
    mean, sd_, cur, key = b["mean"], b["stdev"], b["current"], f"{P}_{a.basis}"

    basis_desc = {"forward": f"forward（分母 = 该财年最终实现的{EW}）",
                  "trailing": f"trailing（分母 = 当日已公告的滚动四季{EW}）",
                  "ntm": f"ntm（分母 = 该日已知最新 TTM 期末之后 12 个月实现的{EW}，"
                         "与 engine 前瞻期同源）"}[a.basis]
    print(f"\n=== {b['ticker']} 历史 {LBL} 带 · {basis_desc} ===")
    print(f"近 {a.years} 年，{b['days']} 个交易日 | XBRL CIK {b['cik']} | "
          "价格 yfinance 日收盘（拆股调整）")
    for n in b["split_notes"]:
        print(f"  拆股: {n}")
    if a.basis == "forward" and b["dropped_fys"]:
        print(f"  剔除: 财年 {', '.join(b['dropped_fys'])} {NUMW}为负或缺股数，"
              f"{LBL} 无意义，整年不计入分布")
    if a.basis == "forward" and b["anom_fys"]:
        print(f"  剔除: 财年 {', '.join(b['anom_fys'])} 含单季一次性畸变"
              f"（偏离同年中位季 >{ANOM_K}x），实现{EW}不代表盈利能力，整年不计入")
    if a.basis == "forward" and b.get("seasonal_fys"):
        print(f"  保留: 财年 {', '.join(b['seasonal_fys'])} 的离群季属稳定季节性"
              "（同一财季跨年同向重现 >=2 次），非一次性畸变，整年照常计入")
    if b["anom_windows"] and a.basis in ("trailing", "ntm"):
        _tail = "、".join(f"{w['period_end']}(畸变季 {w['quarter']})"
                          for w in b["anom_windows"][-3:])
        # 窗口数是全 XBRL 历史口径（META 的 3 个全在 2012-13），天数才是本次
        # --years 窗口内的实际影响——两个数不同源，写在一起必须说清，否则
        # "剔除 26 个窗口却只影响 0 天"会被当成 bug 排查
        print(f"  剔除: 全历史 {len(b['anom_windows'])} 个 TTM 窗口含单季一次性畸变"
              f"（末几个: {_tail}）——影响本窗 trailing {b['anom_days']['trailing']} 天 / "
              f"ntm {b['anom_days']['ntm']} 天；巨额一次性损益会把实现{EW}吹大、"
              f"{LBL} 假性变低，双侧剔除")
    if b.get("seasonal_windows") and a.basis in ("trailing", "ntm"):
        print(f"  保留: 全历史 {len(b['seasonal_windows'])} 个 TTM 窗口的离群季属"
              "稳定季节性（同一财季跨年同向重现 >=2 次）——季节结构不是一次性畸变，"
              "窗口照常计入分布")
    if b.get("stale_days"):
        print(f"  剔除: {b['stale_days']} 个交易日的最近已知点距该日 >210 天（数据缺口/"
              "Q4 推导被拒）——陈旧分母不入分布")
    if b.get("nan_close_days"):
        print(f"  剔除: {b['nan_close_days']} 个交易日收盘价为 NaN（yfinance 空行/"
              "停牌残行）——不入分布")
    if b["near_zero_days"]:
        r = b["near_zero_range"]
        print(f"  剔除: {b['near_zero_days']} 个交易日的{EW}低于窗口中位数的 25%"
              f"（{r[0]}~{r[1]}）——分母趋零，{LBL} 无信息量")
    if a.basis == "ntm":
        print(f"  末点: {cur['date']} 收盘 {cur['close']:.2f} / 其后12个月实现{EW} "
              f"{cur['ntm_eps']:.2f} = {LBL} {cur[key]:.1f}x，处第 {rank_of(sv, cur[key]):.0f} 百分位")
        print("       （ntm 序列止于「最近一个满 4 季度已披露」的日子；这是刻意的后见之明，"
              "用途是给 engine 的目标 PE 提供同口径历史分布，不是交易信号）")
    elif a.basis == "forward":
        print(f"  末点: {cur['date']} 收盘 {cur['close']:.2f} / FY{cur['fy']} 实现{EW} "
              f"{cur['fy_eps']:.2f} = {LBL} {cur[key]:.1f}x，处第 {rank_of(sv, cur[key]):.0f} 百分位")
        print(f"       （forward 序列止于最近一个已披露年报的财年末；本财年至今无实现{EW}，"
              "要看当下位置请加 --basis trailing）")
    else:
        print(f"  最新: {cur['date']} 收盘 {cur['close']:.2f} / TTM {EW} {cur['ttm_eps']:.2f} "
              f"（{cur['ttm_period']} 期末）= {LBL} {cur[key]:.1f}x，"
              f"处第 {rank_of(sv, cur[key]):.0f} 百分位")
    print(f"\n分布: 均值 {mean:.2f}  中位数 {b['median']:.2f}  σ {sd_:.2f}  "
          f"最低 {b['min']:.2f}  最高 {b['max']:.2f}")
    if b.get("recent"):
        rc, rp = b["recent"], b["recent"]["pctiles"]
        print(f"  近{rc['years']}年子窗({rc['days']}天): "
              f"P10 {rp[10]:.2f}  P25 {rp[25]:.2f}  P50 {rp[50]:.2f}  "
              f"P75 {rp[75]:.2f}  P90 {rp[90]:.2f}"
              "  ← 锚定/交易区间建议用这组（全窗把 2021 regime 原样计入）")
    if b["other_basis_median"]:
        print(f"  对照 {b['other_basis']} 口径中位数 {b['other_basis_median']:.2f}"
              f"（两者之比 {b['other_basis_median'] / b['median']:.2f}x ≈ 期间 EPS 增速，"
              "两个口径的带子不可混用）")
    print(f"  注意：均值 ≠ 中位数 ≠ (min+max)/2。{LBL} 序列右偏时 (min+max)/2 会系统性偏高。")
    print(f"  (min+max)/2 = {(b['min'] + b['max']) / 2:.2f}   vs   真中位数 {b['median']:.2f}")

    print(f"\n{'候选带':<14}{'下沿':>8}{'上沿':>8}{'中点':>8}{'半宽%':>8}{'覆盖率':>9}")
    for c in b["candidates"]:
        print(f"{c['name']:<14}{c['lo']:>8.2f}{c['hi']:>8.2f}{c['mid']:>8.2f}"
              f"{100 * (c['hi'] - c['mid']) / c['mid']:>7.1f}%{c['coverage_pct']:>8.1f}%")

    # 逐财年实现 PE：某条带子是否真框住了每一年，只能这样核对
    print(f"\n{'财年(期末)':<14}{'最低' + LBL:>9}{'中位' + LBL:>9}{'最高' + LBL:>9}{'天数':>7}")
    for f in b["fiscal_years"]:
        print(f"{f['fy_end']:<14}{f['low']:>9.2f}{f['median']:>9.2f}"
              f"{f['high']:>9.2f}{f['days']:>7}")

    if a.match:
        lo, hi = (float(x) for x in a.match.split(","))
        mid = (lo + hi) / 2
        k_lo = (mean - lo) / sd_ if sd_ else 0
        k_hi = (hi - mean) / sd_ if sd_ else 0
        cov = coverage(sv, lo, hi)
        fy_in = sum(1 for f in b["fiscal_years"] if f["low"] >= lo and f["high"] <= hi)
        print(f"\n=== 逆向匹配 [{lo}, {hi}] ===")
        print(f"  下沿 {lo} → 第 {rank_of(sv, lo):.1f} 百分位 = 均值 − {k_lo:.2f}σ")
        print(f"  上沿 {hi} → 第 {rank_of(sv, hi):.1f} 百分位 = 均值 + {k_hi:.2f}σ")
        print(f"  中点 {mid:.2f}（真中位数 {b['median']:.2f}，均值 {mean:.2f}），"
              f"半宽 ±{100 * (hi - mid) / mid:.1f}%")
        print(f"  覆盖率 {cov:.1f}% 的交易日 | 完整框住 {fy_in}/{len(b['fiscal_years'])} 个财年")
        print(f"  对称性: {'σ 对称' if abs(k_lo - k_hi) < 0.15 else 'σ 不对称——不是均值±kσ 规则'}")
        b["match"] = {"lo": lo, "hi": hi, "mid": mid, "k_lo": k_lo, "k_hi": k_hi,
                      "pct_lo": rank_of(sv, lo), "pct_hi": rank_of(sv, hi),
                      "coverage_pct": cov, "fy_contained": fy_in,
                      "fy_total": len(b["fiscal_years"])}

    if a.out:
        json.dump(b, open(a.out, "w", encoding="utf-8"), ensure_ascii=False, indent=1)
        print(f"\n已写出 {a.out}")


if __name__ == "__main__":
    sys.exit(main())
