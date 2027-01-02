# -*- coding: utf-8 -*-
"""财务图表数据服务：把 fetch_facts 的 XBRL 序列重塑成图表用的对齐数组。

GET /api/financials/{ticker}?freq=quarterly|annual&years=N
返回 periods（期末+标签）与各科目等长数组（缺数为 null），
利润率、FCF、总债务等派生口径在这里算好，前端只管画。
"""
from __future__ import annotations

import asyncio
import json
import re
import sys
import time
from datetime import date, timedelta
from pathlib import Path

import httpx
from fastapi import APIRouter, Query

from app.core import edgar
from app.core.common import (FREQ_PATTERN, YEARS_MAX, YEARS_MIN, get_or_fetch,
                             period_label, validate_ticker)

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
from valuation.fetch_facts import FactsError, build_facts  # noqa: E402
from valuation.xbrl_basis import (Q_GAP_MAX, basis_split, consecutive,  # noqa: E402
                                  days_between)

router = APIRouter()

FACTS_TTL = 6 * 3600   # companyfacts 一天最多更新几次，6 小时内直接用缓存
CACHE_MAX = 256        # 防爬全量代码把内存吃满
_facts_cache: dict[str, tuple[float, tuple[dict, dict]]] = {}
_fetch_locks: dict[str, asyncio.Lock] = {}  # 按 ticker 加锁：防同票惊群，不同票并行

async def _facts_and_info(ticker: str, email: str) -> tuple[dict, dict]:
    async def fetch():
        # 先查公司信息：走 edgar 的 24h 缓存代码表拿 CIK，避免 build_facts
        # 再下载一遍 700KB 的 company_tickers.json
        info = await edgar.company_info(ticker, email)
        try:
            facts = await asyncio.to_thread(build_facts, ticker, email, info["cik"])
        except FactsError as e:
            raise edgar.EdgarError(502 if e.transient else 404, str(e))
        except (httpx.HTTPError, json.JSONDecodeError, KeyError,
                TypeError, ValueError) as e:
            raise edgar.EdgarError(502, f"SEC 数据请求失败：{type(e).__name__}，请稍后重试")
        # IFRS 外国发行人（20-F）2026-11-30 起放开（用户拍板）：此前整页报「暂不支持」，
        # 理由是规则按 us-gaap 写、只能画半张图。现在 SPEC_IFRS 补了毛利/研发/税前/
        # 所得税/分红/回购，仍缺的系列由 _ifrs_gaps 列出、页面标「缺」，EPS 标普通股口径
        return facts, info

    return await get_or_fetch(_facts_cache, _fetch_locks, ticker,
                              FACTS_TTL, CACHE_MAX, fetch)


def _nearest_instant(inst: dict, ends: list[str], window: int = 10) -> list:
    """资产负债表时点对齐到损益期末：优先同日，否则取窗口内最近的一天。"""
    keys = sorted(inst)
    out = []
    for e in ends:
        if e in inst:
            out.append(inst[e])
            continue
        ed = date.fromisoformat(e)
        best, best_gap = None, window + 1
        for k in keys:
            gap = abs((date.fromisoformat(k) - ed).days)
            if gap < best_gap:
                best, best_gap = inst[k], gap
        out.append(best)
    return out


def _add(*rows):
    """逐期相加，全部为 null 的期保持 null（区别于 0）。"""
    out = []
    for vals in zip(*rows):
        present = [v for v in vals if v is not None]
        out.append(sum(present) if present else None)
    return out


def _sub(a, b):
    return [x - y if x is not None and y is not None else None for x, y in zip(a, b)]


def _ratio(num, den):
    return [round(x / y, 4) if x is not None and y not in (None, 0) else None
            for x, y in zip(num, den)]


def _close(a, b, rel=0.005):
    return a is not None and b is not None and abs(a - b) <= rel * max(abs(a), abs(b))


def _median(arr):
    vals = sorted(v for v in arr if v is not None)
    return vals[len(vals) // 2] if vals else None


def _coverage(arr) -> int:
    return sum(v is not None for v in arr)


def _afs_is_superset(afs, classified, tol=0.98) -> bool:
    """AFS 总口径能不能当「证券合计」用：在两者同期都有值的每一期，AFS 都不能
    明显小于资产负债表的分类证券行。

    保险公司（MET/PGR）的 AFS 是整个债券组合，远大于零星的分类行，天然成立；
    AMZN 的 AvailableForSaleSecuritiesDebtSecurities 却只标了 **Anthropic 可转债**
    （23.7/45.8/42.2/97.9B，与 10-Q「estimated fair value of our convertible notes」
    逐字吻合），2025-09 那期 23.7B 还小于有价证券行 27.3B——一个比资产负债表
    证券行还小的"总口径"，只能是另一个科目（战略持股），不是证券合计。
    NVDA 2026 起把证券行拆成 债券+股票，AFS 只剩债券腿（39.5 vs 52.0），同理不能用。
    没有重叠期（纯保险/银行，分类行整列空）时无从反证，放行。"""
    pairs = [(a, c) for a, c in zip(afs, classified) if a is not None and c is not None]
    return all(a >= tol * c for a, c in pairs)


def _pick_securities(classified, unclassified, afs) -> list:
    """证券源整列选择（混着逐期取会跨口径）：
    ① AFS 总口径先过 _afs_is_superset，过不了就不是候选；
    ② 覆盖度门槛：只在覆盖期数 ≥ 最佳候选一半的源里比——此前直接取「非空
       中位数最大」，AMZN 季度图 4 期的 Anthropic 可转债（中位 45.8B）压过了
       12 期齐全的有价证券行（27.3B），8 个季度画成空白、最新一期多出 53B；
    ③ 合格者里再取非空中位数最大（原口径：MET 的 AFS ~$300B 胜过零星分类行，
       SOFI 的 OtherInvestments 胜过同覆盖的 AFS 子集）。
    候选顺序即并列时的优先级：分类行 > 无分类整行 > AFS。"""
    cands = [classified, unclassified]
    if _afs_is_superset(afs, classified):
        cands.append(afs)
    best = max(_coverage(c) for c in cands)
    if best == 0:
        return classified
    eligible = [c for c in cands if 2 * _coverage(c) >= best]
    return max(eligible, key=lambda a: _median(a) or 0)


def _private_equity_gain(upward, equity_gain, other_nonop, tol=0.98) -> list:
    """逐期判定「私募股权按可观察价上调」要不要作为独立的一次性项单列。

    同一笔重估，各家标在不同的汇总科目下（实测 15 只票）：
    - AMZN：落在利润表「Other income (expense), net」= other_nonop（Q2'26 other_nonop
      53.41B ⊇ 上调 50.49B，而股权投资损益只有 1.3B）→ 单列，否则图表把它当经常性
      的 other_nonop 放过，"剔一次性"净利率在 Q2'26 画成 30.7%（应约 11%）
    - GOOGL/NVDA 2026-07/CRM：算在 EquitySecuritiesFvNiGainLoss 里（eq ≥ 上调）→ 不单列，
      否则与 equity_inv_gain 重复计算
    - GOOGL 2022-06：eq 为负（有价股票浮亏抵消），other_nonop 只有 0.26B 装不下 0.91B
      的上调 → 只能在 eq 里，不单列（单比 eq 与上调的大小会误判成"不在 eq 里"）
    判据：other_nonop 装得下它 **且** 股权投资损益装不下它，才单列；
    拿不准一律不单列（漏标一期比同一笔钱算两遍好）。"""
    out = []
    for u, e, o in zip(upward, equity_gain, other_nonop):
        if u is None or u <= 0:
            out.append(None)
            continue
        in_eq = e is not None and e >= tol * u
        in_other = o is not None and o >= tol * u
        out.append(u if in_other and not in_eq else None)
    return out


def _st_borrowings_is_full_line(facts: dict) -> bool:
    """发行人是否把资产负债表「短期债务」**整行**标成 ShortTermBorrowings？

    us-gaap 定义里 ShortTermBorrowings 只是原始期限 <1 年的借款，不含一年内到期的
    长债，所以组合规则把它和 LongTermDebtCurrent 相加。IBM 不按定义用：2019 起它把
    整行 "Short-term debt"（=短期借款+商业票据+当期到期长债）标成 ShortTermBorrowings，
    附注里又用 LongTermDebtAndCapitalLeaseObligationsCurrent 把当期到期那笔再标一次
    → 相加后同一笔钱算两次，2019 年起每年多算 $4.7–7.8B（FY25 $67.7B vs 公司报 $61.3B）。

    判据扫全历史、在发行人层面下结论（单期无法区分"整行"与"恰好相等"）：
      ① 同期 DebtCurrent ≈ ShortTermBorrowings 且当期到期长债 > 0——DebtCurrent
         按定义含当期到期，两者相等说明这个发行人的 ShortTermBorrowings 就是整行
         （IBM 2018-12-31 两个标签并存且相等）；
      ② ≥2 期 ShortTermBorrowings ≈ 当期到期长债（两笔独立的钱多期逐一相等不是巧合；
         IBM 近 6 季里 5 季差额 < 0.05%）。
    都不成立时返回 False，保持原组合规则——按定义打标签的发行人不受影响。
    """
    sb = facts.get("st_borrowings_instant") or {}
    lc = facts.get("lt_debt_current_instant") or {}
    dc = facts.get("debt_current_instant") or {}
    if any(dc[d] and _close(dc[d], sb[d]) and (lc.get(d) or 0) > 0.01 * dc[d]
           for d in sb.keys() & dc.keys()):
        return True
    same = sum(1 for d in sb.keys() & lc.keys() if lc[d] and _close(sb[d], lc[d]))
    return same >= 2


def _total_debt(inst, st_full_line: bool = False) -> list:
    """总债务的组合规则（四个不可混加口径，见 fetch_facts 注释）：
    - 长期腿：优先真非流动口径；只有 LongTermDebt(含当期到期) 时用它，
      流动腿只补 CP/短借（当期到期已在总口径里，再加 DebtCurrent 会双计）
    - 流动腿：DebtCurrent（含 CP）优先，否则 当期到期+CP+短借 逐项拼
    - st_full_line（见 _st_borrowings_is_full_line）：ShortTermBorrowings 已是整行
      短期债务，流动腿直接取它，不再叠加当期到期/商业票据（IBM 的 CP 也在这行里）
    - 没有任何长期腿数据的期直接给 null：宁缺勿错（KO 换标签曾把
      42B 债务画成只剩 1B 商业票据的假去杠杆悬崖）"""
    noncur = inst("lt_debt_noncurrent")
    lt_total = inst("lt_debt_total")
    lt_cur = inst("lt_debt_current")
    debt_cur = inst("debt_current")
    cp = inst("commercial_paper")
    st_borrow = inst("st_borrowings")

    out = []
    rows = zip(noncur, lt_total, lt_cur, debt_cur, cp, st_borrow)
    for nc, lt, lc, dc, c, sb in rows:
        if nc is not None:
            cur = dc if dc is not None else None
            if cur is None and st_full_line and sb is not None:
                cur = max(sb, lc or 0)
            if cur is None:
                parts = [v for v in (lc, c, sb) if v is not None]
                cur = sum(parts) if parts else None
            out.append(nc + (cur or 0))
        elif lt is not None:
            if dc is not None and lc is not None:
                extra = max(dc - lc, 0)
            elif st_full_line and sb is not None:
                # 整行里的当期到期部分已在 LongTermDebt 总口径中；缺 lc 无法拆时
                # 宁可少算零星短借，也不把当期到期再加一遍
                extra = max(sb - lc, 0) if lc is not None else 0
            else:
                parts = [v for v in (c, sb) if v is not None]
                extra = sum(parts) if parts else 0
            out.append(lt + extra)
        else:
            out.append(None)
    # 最后的兜底：SOFI 2023 起资产负债表 Debt 行只标长短期合并口径
    combined = inst("debt_combined")
    return [t if t is not None else c for t, c in zip(out, combined)]


# 「近期」= TTM 末季往前约 15 个月：年报才标一次的科目（租赁附注只在 10-K 里）
# 最旧可以早到上个财年末，再加一个季度的申报滞后
FL_RECENT_DAYS = 460


def _finance_lease_status(facts: dict) -> dict | None:
    """TTM 窗口里融资租赁本金能不能扣：FCF 卡片与季度图的「扣融资租赁本金」
    只在近四季都单独标了才给数——缺一季就扣不全，把没扣的当成扣过比不画更误导。

    窗口取 TTM 经营现金流的末季往前四个季度（与 TTM FCF 同一窗口）；定不下来
    （无现金流 TTM、季度断档）返回 None，前端不出注记。否则 status 为：
    - ok：四季都有 → ttm_principal 为四季之和。YTD 差分偶有几十万美元的负数
      （RKLB 2024-09 −0.2M），原样相加、不取绝对值
    - incomplete：只有部分季度有（ORCL/MU/CRWV 型）→ missing 列出缺的季度
    - annual_only：一季都没有，近期却有年报值（WMT/HD/IBM/VZ 型，10-Q 不单列）
    - not_disclosed：本金没标，资产负债表却有融资租赁负债（AAPL/MCD/T 型）
    - none：两样都没有，不出注记（同估值引擎 fcf_caliber_warnings 的缺标签口径）
    """
    cfo = (facts.get("ttm") or {}).get("cfo") or {}
    end = cfo.get("end")
    if cfo.get("value") is None or not end:
        return None
    qs = sorted(k for k in (facts.get("cfo_quarterly") or {}) if k <= end)[-4:]
    if len(qs) < 4 or qs[-1] != end or not consecutive(qs):
        return None
    flq = facts.get("finance_lease_principal_quarterly") or {}
    have = [e for e in qs if e in flq]
    if len(have) == 4:
        return {"status": "ok", "ttm_principal": sum(flq[e] for e in qs),
                "quarters": qs}
    if have:
        return {"status": "incomplete",
                "missing": [period_label(e) for e in qs if e not in flq]}
    floor = (date.fromisoformat(end) - timedelta(days=FL_RECENT_DAYS)).isoformat()
    fla = facts.get("finance_lease_principal_annual") or {}
    recent = sorted(k for k in fla if k >= floor)
    if recent:
        return {"status": "annual_only", "fy_end": recent[-1],
                "fy_principal": fla[recent[-1]]}
    liab = facts.get("finance_lease_liability_instant") or {}
    recent = sorted(k for k, v in liab.items() if k >= floor and v and v > 0)
    if recent:
        return {"status": "not_disclosed", "liability_end": recent[-1],
                "liability": liab[recent[-1]]}
    return {"status": "none"}


# 外国发行人的年报表单（CNI 把年报装在 6-K 里交）；它们的季报走 6-K，多数不带 XBRL
FPI_FORMS = ("20-F", "40-F", "6-K")
# 季度序列止于最新财年末之前超过一个季度 = 季度视图缺最近的期：SHEL/BP/UL/AZN 这类
# 只有半年报 6-K 带 XBRL，最新季停在 2025-06 而年报已到 2025-12；BIDU/TM/CNI 只剩
# 2009–2020 的零星季度。10-Q 发行人的季度序列含推导 Q4、最新季 ≥ 财年末，Q4 推导
# 失败也只差 ~92 天，不会误判
Q_STALE_DAYS = 100


def _annual_only_reason(facts: dict) -> str | None:
    """季度视图画不了、年度可以时返回原因（接口带 code=annual_only，前端据此自动
    切到年度）；季度能画或年度也没有时返回 None，走原来的流程。纯函数。"""
    rq = facts.get("revenue_quarterly") or {}
    ra = facts.get("revenue_annual") or {}
    if not ra:
        return None
    t, form = facts["ticker"], facts.get("annual_form") or ""
    fpi = form in FPI_FORMS
    who = f"{t} 是外国发行人（年报 {form}）" if fpi else t
    if not rq:
        return (f"{who}，季报走 6-K、没有 XBRL，SEC 只有年度数据" if fpi
                else f"{t} 在 SEC XBRL 里只有年度营收数据，没有季度数据")
    mq, ma = max(rq), max(ra)
    if (date.fromisoformat(ma) - date.fromisoformat(mq)).days > Q_STALE_DAYS:
        return (f"{who}，季度 XBRL 只到 {period_label(mq)}，比最新年报"
                f"（{period_label(ma)}）还早" + ("（季报走 6-K，只有部分 6-K 带 XBRL）"
                                               if fpi else ""))
    return None


def _fx_note(facts: dict) -> dict | None:
    """非美元申报：fetch_facts 按取数时的现汇把所有期统一折成美元（恒定汇率），
    图表必须说出来——同一笔 ASML FY25 营收 €32.67B，10/16 显示 $36.7B、11/30 显示
    $35.7B，柱子的涨跌是本币口径的涨跌、不含汇率变动。美元申报返回 None。"""
    cur = facts.get("currency") or "USD"
    if cur == "USD":
        return None
    return {"currency": cur, "rate": facts.get("fx_to_usd"),
            "asof": facts.get("fx_asof")}


def _supplement_note(facts: dict) -> dict | None:
    """companyfacts 漏收最新年报、由 filing_xbrl 从申报原文 XBRL 补上的：图表要说出来
    （HDB 的 FY2026 20-F 07-29 交、SEC 接口到 11/30 仍没有）。没补返回 None。纯函数。"""
    sup = facts.get("filing_supplement") or {}
    if not sup.get("accession"):
        return None
    return {"form": sup["form"], "report_date": sup["report_date"], "filed": sup["filed"],
            "label": period_label(sup["report_date"])}


def _split_note(facts: dict, freq: str, ends: list[str]) -> dict | None:
    """窗口里有被换算到最新拆股口径的期间时，说明是哪几次拆股、换算了哪些期。

    每股收益和股本在 fetch_facts 里已经换算好（detect_splits）；图表要说出来 ——
    NVDA FY2022 的年报上印的是 3.85，这里画的是 0.39。没有换算返回 None。纯函数。"""
    adjusted = set((facts.get("split_adjusted") or {}).get(f"eps_diluted_{freq}") or ()) \
        | set((facts.get("split_adjusted") or {}).get(f"shares_diluted_{freq}") or ())
    hit = [e for e in ends if e in adjusted]
    if not hit:
        return None
    # 分界日在窗口第一期之后的拆股才可能动到窗口里的数
    events = [{"ratio": e["ratio"], "filed": e["filed"]}
              for e in facts.get("splits") or [] if e["filed"] > hit[0]]
    return {"events": events, "periods": hit}


def _adr_ratio(facts: dict) -> float | None:
    """外国发行人 1 ADS = ? 普通股（foreign_band 里人工核过 20-F 封面的那张表）。
    XBRL 的 EPS / 股数都是每普通股：TSM FY2025 NT$65.47 折 $1.99，而 Yahoo 看到的是每 ADS
    （×5 ≈ $10）——图上不说，一眼看着像算错。表里没有的返回 None（页面只说是普通股口径）。"""
    if (facts.get("annual_form") or "") not in FPI_FORMS:
        return None
    try:
        from valuation.foreign_band import ADR_RATIO
    except ImportError:  # pragma: no cover
        return None
    return ADR_RATIO.get(facts["ticker"])


# IFRS 发行人没有对应科目、整列为空时要在页面标「缺」的系列（2026-11-30 放开 IFRS 时
# 用户的要求：缺的标缺，不画半个数——尤其总债务：TSM 的债主要是公司债，现有规则不认，
# 空着不说会被看成没有负债）
IFRS_GAP_LABELS = (("balance", "total_debt", "总债务"), ("income", "sga", "销售管理费用"),
                   ("income", "gross_profit", "毛利"), ("income", "rnd", "研发"),
                   ("income", "pretax_income", "税前利润"), ("cashflow", "buyback", "回购"),
                   ("cashflow", "dividends", "分红"), ("cashflow", "sbc", "SBC"),
                   ("balance", "securities", "有价证券"))


def _ifrs_gaps(out: dict) -> list[str]:
    """窗口内整列为空的关键系列（中文名）。纯函数。"""
    return [label for grp, key, label in IFRS_GAP_LABELS
            if not any(v is not None for v in out[grp][key])]


def _ttm_eps(facts: dict) -> dict | None:
    """TTM 每股收益 = 四季直加（与 净利 ÷ 股本 略有差，注记说明），截止日必须和 TTM 营收、
    净利同一天。第四季常常推不出每股收益，以前会拿更早的四季顶上，和旁边的净利差着一两个季度，
    页面也没说。整张 TTM 表退回财年时用年报的每股收益。一期都没有返回 None。"""
    ttm = facts.get("ttm") or {}
    lead = next((e for e in (ttm.get("revenue") or {}, ttm.get("net_income") or {})
                 if e.get("value") is not None), {})
    end, q = lead.get("end") or "", facts.get("eps_diluted_quarterly") or {}
    a = facts.get("eps_diluted_annual") or {}
    if not q and not a:
        return None
    if lead.get("fiscal") and end in a:
        return {"value": round(a[end], 2), "end": end, "fiscal": True, "caveat": True,
                "note": lead.get("note")}
    last4 = [k for k in sorted(q) if k <= end][-4:]
    if len(last4) == 4 and last4[-1] == end and consecutive(last4):
        return {"value": round(sum(q[k] for k in last4), 2), "end": end, "quarters": last4,
                "note": "四季 EPS 直加"}
    if not end:
        return None
    if last4 and last4[-1] == end:
        return {"value": None, "error": "最近四季的每股收益不全"}
    return {"value": None, "error": f"口径滞后：最新期 {max([*q, *a])}"}


def ttm_notes(ttm: dict) -> list[str]:
    """最近十二个月那几个大数里，没出数的说原因、有话要交代的说清楚。一句话对应几个科目时合成
    一句。手机上的大数字旁边没有注记的位置，网页是每张卡片自己带。纯函数。"""
    said: dict = {}
    for key, label in (("revenue", "营收"), ("net_income", "净利"), ("cfo", "经营现金流"),
                       ("capex", "资本开支"), ("eps_diluted", "每股收益")):
        e = ttm.get(key) or {}
        text = e.get("error") if e.get("value") is None else e.get("note") if e.get("caveat") else None
        if text:
            said.setdefault((e.get("value") is None, text), []).append(label)
    return [f"最近十二个月的{'、'.join(labels)}" + (f"没有给数——{text}" if blank else f"：{text}")
            for (blank, text), labels in said.items()]


def _span(ends: list[str]) -> str:
    names = [period_label(e) for e in ends]
    return "、".join(names) if len(names) <= 4 else f"{names[0]} 到 {names[-1]} 这 {len(names)} 期"


def _notices(facts: dict, freq: str, ends: list[str], wanted: int) -> list[str]:
    """页面上那一行提示，每件事一句：缺季度、新旧口径混着、换过申报货币、数字对不上。
    只说和正在画的这几期有关的，没事就是空列表。纯函数。"""
    out = []
    holes = [(a, b) for a, b in zip(ends, ends[1:]) if days_between(a, b) > Q_GAP_MAX] \
        if freq == "quarterly" else []
    if holes and (facts.get("annual_form") or "") in FPI_FORMS:
        # 外国发行人的断档是「只有部分 6-K 带 XBRL」（PBR 近 3 年只有 4 季），
        # 不是重组——原因说错会把人带去查新旧 CIK
        out.append("该外国发行人的季度 XBRL 不连续（季报走 6-K，只有部分 6-K 带 "
                   "XBRL），趋势阅读需谨慎")
    elif holes:
        where = "、".join(f"{period_label(a)} 到 {period_label(b)}" for a, b in holes[-2:])
        out.append(f"{where} 之间缺季度数据"
                   + ("（可能是重组后的新申报主体）"       # 新控股壳：XOM 换 CIK 后历史很短
                      if len(facts.get("revenue_annual") or {}) < 4 else "") + "，趋势阅读需谨慎")
    split = basis_split(facts.get("revenue_basis"), freq, ends)
    if split:
        new_first = len(split["new"]) <= len(split["old"])
        out.append(f"公司在 {split['filed']} 的申报里按新口径重述了以前各期（剥离、并入业务后常见），"
                   f"图里 {_span(split['new' if new_first else 'old'])} 是"
                   + ("新口径，其余还是原来的" if new_first
                      else "原来的口径，其余是新的") + "，前后不能直接比")
    switch = facts.get("currency_switch")
    if switch and len(ends) < wanted:
        out.append(f"{period_label(switch['through'])} 及以前用 {switch['currency']} 申报，没有并进来")
    return out + list(facts.get("sanity") or ())


RPO_STALE_DAYS = 200        # 在手订单比最新一期旧这么多天 = 公司不再单独标总额（AMZN 停在 2020-06）
# 在手订单不到近 12 个月营收的 15%：大部分生意不在这个口径里（NVDA 约 1%；TSLA 10% 只有储能；
# V 12% 只有增值服务，支付网络按准则豁免）
RPO_THIN = 0.15
DEFERRED_MIN = 0.01         # 没有在手订单时，预收款至少占营收 1% 才值得单独画一张卡


def _year_ago(series: dict, end: str, tol: int = 20):
    """一年前那一期的值：按日期找（±20 天，容得下 52/53 周），不按位置往前数。"""
    t = date.fromisoformat(end) - timedelta(days=365)
    gap, key = min(((abs((date.fromisoformat(k) - t).days), k) for k in series), default=(999, None))
    return series[key] if gap <= tol else None


def _yoy(series: dict, ends: list[str], values: list) -> list:
    """逐期同比。拿全部历史找去年同期，所以窗口的第一年也有数；负基数和 0 基数不算。"""
    out = []
    for e, v in zip(ends, values):
        base = _year_ago(series, e)
        out.append(round(v / base - 1, 4) if v is not None and base is not None and base > 0 else None)
    return out


def _contract_liability(facts: dict, ends: list[str]) -> tuple[dict, list, str | None]:
    """预收款：四个口径里挑一个用到底，返回（全部历史, 窗口内逐期, 口径名）。

    先要最新一期有数，再比窗口里覆盖几期；打平时按下面的顺序。不逐期互补：
    总额和「仅一年内」差着非流动那一块，拼在一起会多出一个假台阶。"""
    def raw(name):
        return facts.get(name + "_instant") or {}

    cur, non = raw("contract_liab_current"), raw("contract_liab_noncurrent")
    options = [("total", {e: cur[e] + non[e] for e in cur if e in non}),
               ("total", raw("contract_liab_total")),
               ("current", cur),
               ("current", raw("deferred_revenue_current"))]
    best = ({}, [None] * len(ends), None)
    score = (False, 0)
    for basis, series in options:
        vals = _nearest_instant(series, ends)
        s = (vals[-1] is not None, _coverage(vals))
        if s > score:
            best, score = (series, vals, basis), s
    return best if score[0] else ({}, [None] * len(ends), None)


def _backlog_incomplete(facts: dict, ends: list[str]) -> bool:
    """companyfacts 里在手订单或预收款有缺：值得再翻各期申报（带维度的数它不收）。"""
    if facts.get("bank_format") or (facts.get("taxonomy") or "us-gaap") != "us-gaap":
        return False
    rpo = _nearest_instant(facts.get("rpo_instant") or {}, ends)
    return None in rpo or _contract_liability(facts, ends)[1][-1] is None


def _backlog(facts: dict, freq: str, ends: list[str], revenue: list,
             searched: bool = False) -> dict | None:
    """在手订单（RPO）与预收款。没有可画的就返回 None，页面不显示这张卡——不能画成 0。
    searched：各期申报也翻过了（backlog_service），说明文字据此区分「汇总没有」和「真没有」。"""
    if facts.get("bank_format"):
        return None
    rpo_all = facts.get("rpo_instant") or {}
    last = max(rpo_all, default=None)
    stopped = last is not None and (
        date.fromisoformat(ends[-1]) - date.fromisoformat(last)).days > RPO_STALE_DAYS
    rpo = [None] * len(ends) if stopped else _nearest_instant(rpo_all, ends)
    has_rpo = any(v is not None for v in rpo)
    liab_all, liab, basis = _contract_liability(facts, ends)

    # 近 12 个月营收：对齐到图上最新一期，不用 ttm（年度视图里两者差几个季度）
    tail = revenue[-1:] if freq == "annual" else revenue[-4:]
    ttm = sum(tail) if len(tail) == (1 if freq == "annual" else 4) and None not in tail else None

    def to_rev(v):
        return round(v / ttm, 4) if v is not None and ttm and ttm > 0 else None

    rpo_rev, liab_rev = to_rev(rpo[-1]), to_rev(liab[-1])
    if not has_rpo and (liab_rev is None or liab_rev < DEFERRED_MIN):
        return None
    notes = []
    thin = has_rpo and rpo_rev is not None and rpo_rev < RPO_THIN
    if stopped:
        notes.append(f"在手订单：SEC 汇总数据停在 {last}"
                     + ("，之后的申报里也没找到总额，这里不画" if searched else "，这里不画"))
    elif not has_rpo:
        notes.append(("SEC 汇总数据和各期申报的标签里都没有" if searched else "SEC 汇总数据里没有")
                     + "这家公司的在手订单总额，只画预收款")
    elif thin:
        # NVDA 10-Q 原文：只含「contracts greater than one year in length」，芯片订单多在一年内
        notes.append(f"别用它判断需求：在手订单只有近 12 个月营收的 {rpo_rev * 100:.1f}%。会计准则允许"
                     "公司不披露一部分合同（比如一年以内的），大部分生意很可能没算进来")
    gaps = [i for i, v in enumerate(rpo) if v is None]
    if has_rpo and gaps and gaps[-1] + 1 < len(ends):
        # MU 型：2026-05 才第一次报总额（此前 10-Q 只写「不重大」或一年以上那一小块）
        notes.append(f"在手订单从 {period_label(ends[gaps[-1] + 1])} 起才有连续数据，"
                     "空着的期是 SEC 数据里没有总额，不是 0")
    rev_all = facts.get("revenue_annual" if freq == "annual" else "revenue_quarterly") or {}
    return {"rpo": rpo, "deferred": liab, "deferred_basis": basis,
            "rpo_yoy": _yoy(rpo_all, ends, rpo), "deferred_yoy": _yoy(liab_all, ends, liab),
            "revenue_yoy": _yoy(rev_all, ends, revenue),
            "rpo_to_revenue": rpo_rev, "deferred_to_revenue": liab_rev,
            "note": "；".join(notes) or None, "thin": thin}


def _reshape(facts: dict, info: dict, freq: str, years: int) -> dict:
    if freq == "quarterly":
        why = _annual_only_reason(facts)
        if why:
            raise edgar.EdgarError(404, why, code="annual_only")
    suffix = "_quarterly" if freq == "quarterly" else "_annual"
    rev = facts["revenue" + suffix]
    if not rev:
        raise edgar.EdgarError(404, f"{facts['ticker']} 没有{('季度' if freq == 'quarterly' else '年度')}营收数据")
    # 陈旧守卫：营收序列若明显落后于净利/现金流（换了未收录的标签），
    # 宁可报错也不能把十年前的数据当最新画出来
    freshest = max((max(facts.get(k + suffix) or {"": ""})
                    for k in ("net_income", "cfo")), default="")
    if freshest and (date.fromisoformat(freshest) - date.fromisoformat(max(rev))).days > 400:
        raise edgar.EdgarError(
            422, f"{facts['ticker']} 的营收标签未收录（最新营收期 {max(rev)}，"
                 f"其他科目已到 {freshest}），图表暂不支持该公司")
    # 按期数截取而不是按天数窗口：53 周财年会让同一设置下不同公司差一根柱
    n = years if freq == "annual" else 4 * years
    ends = sorted(rev)[-n:]

    # 营收已按新口径重述、这个科目还没有的期空着：同一根柱子上除出来的利润率是错的
    mixed = (facts.get("mixed_basis") or {}).get(freq) or {}

    def dur(name):
        d, bad = facts.get(name + suffix) or {}, mixed.get(name, ())
        return [None if e in bad else d.get(e) for e in ends]

    def inst(name):
        return _nearest_instant(facts.get(name + "_instant") or {}, ends)

    revenue = dur("revenue")
    cogs = dur("cogs")
    gross = dur("gross_profit")
    # GrossProfit 很多公司不标，回退用 营收-营业成本；反过来，平时标成本的公司缺了哪一期
    # （HON 2024 年的成本没跟着营收重述，毛利重述了）用 营收-毛利
    gross, cogs = ([g if g is not None else (r - c if r is not None and c is not None else None)
                    for g, r, c in zip(gross, revenue, cogs)],
                   [c if c is not None or g is None or r is None else r - g
                    for g, r, c in zip(gross, revenue, cogs)]
                   if any(c is not None for c in cogs) else cogs)
    # 银行报表没有毛利概念：SOFI 恰好有条成本标签，硬算会得出 82% 的
    # 假毛利率（申报里不存在 gross profit 这一行），整列压掉
    if facts.get("bank_format"):
        cogs = [None] * len(ends)
        gross = [None] * len(ends)
    # SG&A 合并披露优先；拆开披露的公司用 销售营销+管理 合成
    sga = [s if s is not None else (sm + ga if sm is not None and ga is not None else None)
           for s, sm, ga in zip(dur("sga"), dur("sm"), dur("ga"))]
    op_income = dur("op_income")
    # 运营费用：披露值优先，缺了用 毛利-营业利润 倒推；银行格式两者皆无，
    # 退到非利息支出合计（SOFI 等的费用主体）
    nie = dur("noninterest_expense")
    opex = [o if o is not None
            else (g - oi if g is not None and oi is not None else n)
            for o, g, oi, n in zip(dur("opex"), gross, op_income, nie)]
    net_income = dur("net_income")

    eps = dur("eps_diluted")
    shares = dur("shares_diluted")
    ttm = dict(facts.get("ttm") or {})
    ttm_eps = _ttm_eps(facts)
    if ttm_eps:
        ttm["eps_diluted"] = ttm_eps

    ocf = dur("cfo")
    capex = dur("capex")  # PaymentsToAcquire* 是正数（流出）
    fcf = _sub(ocf, capex)
    buyback = dur("buyback")      # Payments* 均为正数（流出）
    dividends = dur("dividends")
    sbc = dur("sbc")              # 非现金加回项，正数
    # 扣融资租赁本金的 FCF：季度图与 TTM 卡片同一个门槛（近四季齐全）；年度图看
    # 窗口里最新一个财年标没标——仅年报披露的发行人，年度图正是它的数该出现的地方。
    # 银行格式整套不出：OCF 含贷款发放，前端本来就不给 FCF 卡片，扣除线没有可依附
    # 的口径（SOFI 年度图曾单独多出一条、与 FCF 柱几乎重合的线）。原始本金照给
    bank = bool(facts.get("bank_format"))
    fl_principal = dur("finance_lease_principal")
    fl = None if bank else _finance_lease_status(facts)
    if fl is not None:
        ttm["finance_lease"] = fl
    if bank:
        show_fl = False
    elif freq == "quarterly":
        show_fl = fl is not None and fl["status"] == "ok"
    else:
        show_fl = fl_principal[-1] is not None
    fcf_less_fl = _sub(fcf, fl_principal) if show_fl else [None] * len(ends)

    cash = inst("cash")
    # 证券类：基线口径优先。NVDA 2026 起把该行拆成 债券+股票 两个新标签，
    # 回填时两腿都要（只跟债券腿会把 +18B 的组合增长画成缩水）；
    # 股票腿只在债券腿同期存在（拆分特征成立）时并入，防附注级零散值漏入
    debt_st, eq_st = inst("debt_securities_st"), inst("equity_securities_st")
    st_fill = [d + (e or 0) if d is not None else None
               for d, e in zip(debt_st, eq_st)]
    st_sec = [a if a is not None else b
              for a, b in zip(inst("st_securities"), st_fill)]
    lt_sec = [a if a is not None else b
              for a, b in zip(inst("lt_securities"), inst("debt_securities_lt"))]
    securities = _pick_securities(_add(st_sec, lt_sec),
                                  inst("securities_unclassified"),
                                  inst("afs_securities_total"))

    out = {
        "ticker": facts["ticker"],
        "cik": facts["cik"],
        "bank_format": bool(facts.get("bank_format")),
        "warning": "；".join(_notices(facts, freq, ends, n)) or None,
        "fx": _fx_note(facts),
        "supplement": _supplement_note(facts),
        "name": info.get("name") or "",
        "fiscalYearEnd": info.get("fiscalYearEnd") or "",
        "freq": freq,
        "years": years,
        "periods": [{"end": e, "label": period_label(e)} for e in ends],
        "income": {
            "revenue": revenue,
            "cogs": cogs,
            "gross_profit": gross,
            "rnd": dur("rnd"),
            "sga": sga,
            "opex": opex,
            "op_income": op_income,
            # 逐期标记推导值（rev−cogs−rnd−sga，发行人未申报 OperatingIncomeLoss）
            "op_income_derived": [e in set((facts.get("op_income_derived") or {})
                                           .get(freq, ())) for e in ends],
            "pretax_income": dur("pretax_income"),
            "income_tax": dur("income_tax"),
            "net_income": net_income,
            "eps_diluted": eps,
            "shares_diluted": shares,
            "margins": {
                "gross": _ratio(gross, revenue),
                "operating": _ratio(op_income, revenue),
                "net": _ratio(net_income, revenue),
            },
        },
        "cashflow": {"ocf": ocf, "capex": capex, "fcf": fcf,
                     "buyback": buyback, "dividends": dividends, "sbc": sbc,
                     "finance_lease_principal": fl_principal,
                     "fcf_less_finance_lease": fcf_less_fl},
        "balance": {"cash": cash, "securities": securities,
                    "total_debt": _total_debt(inst, _st_borrowings_is_full_line(facts))},
        "backlog": _backlog(facts, freq, ends, revenue),
        "backlog_incomplete": _backlog_incomplete(facts, ends),
        # 营业外/一次性组件：前端拆解瀑布图的营业外损益并标记一次性主导的期
        "oneoff": {k: dur(k) for k in
                   ("equity_inv_gain", "interest_income", "interest_expense_nonop",
                    "fx_gain", "other_nonop", "restructuring", "impairment",
                    "litigation", "disposal_gain")}
                  | {"private_equity_gain": _private_equity_gain(
                      dur("pe_upward_adj"), dur("equity_inv_gain"), dur("other_nonop"))},
        "ttm": ttm,
        "taxonomy": facts.get("taxonomy") or "us-gaap",
        "adr_ratio": _adr_ratio(facts),
        "splits": _split_note(facts, freq, ends),
    }
    out["gaps"] = _ifrs_gaps(out) if out["taxonomy"] != "us-gaap" else []
    return out


@router.get("/api/financials/{ticker}")
async def financials(
    ticker: str,
    freq: str = Query(default="quarterly", pattern=FREQ_PATTERN),
    years: int = Query(default=3, ge=YEARS_MIN, le=YEARS_MAX),
):
    ticker = validate_ticker(ticker)
    email = edgar.contact_email()
    facts, info = await _facts_and_info(ticker, email)
    return _reshape(facts, info, freq, years)
