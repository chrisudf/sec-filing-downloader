# -*- coding: utf-8 -*-
"""判断层 prompt 的事实块和元信息拼装（纯函数，无 IO）：NTM 前瞻窗、压缩财务事实、
PE 带元信息、交易区间、分部、期后 filing 索引。

从 valuation_service 拆出（2026-12）。
"""
from __future__ import annotations

from datetime import date, timedelta
from app.services.valuation_checks import SOTP_SEG1_CAP, _isnum, _seg_label
from valuation.xbrl_basis import basis_split


def _add_months(d: date, n: int) -> date:
    """加 n 个月，落在不存在的日期时退到当月最后一天（3-31 + 1月 -> 4-30）。

    **月末进月末**（end-of-month 约定，2026-08-17 修）：输入本身是所在月最后一天时，
    结果取目标月最后一天。此前只做"日不存在才回退"，于是 9-30 + 3月 = 12-30 而不是
    12-31——日历季末的公司做 PENDING_10Q 前滚一个季度后，TTM 末端差了一天，
    fwd_window 的财年对齐判据就认不出"NTM 正好是下一个完整财年"（实测
    Dec-FY 公司 Q3 前滚后被判 aligned=False，窗口写成 2026-12-31~2027-12-30）。
    非月末输入（AAPL 这类 52/53 周财历的 6-27）不受影响，行为逐位不变。

    只用 date/timedelta（不引 calendar）：tests/valuation/test_pure.py 按 AST 抽取本函数源码后
    在只注入这两个名字的命名空间里 exec，多一个模块级依赖就会 NameError。
    """
    def _eom(yy: int, mm: int) -> date:      # 该年月的最后一天
        return date(yy + (mm == 12), mm % 12 + 1, 1) - timedelta(days=1)

    y, m = divmod(d.year * 12 + (d.month - 1) + n, 12)
    m += 1
    last_out = _eom(y, m).day
    if d.day == _eom(d.year, d.month).day:
        return date(y, m, last_out)
    return date(y, m, min(d.day, last_out))

def fwd_window(ttm_end: str, fy_end: str, rolled_quarters: int = 0) -> dict:
    """推导本次估值的**前瞻期**，返回 {start, end, label, straddle, aligned}。

    为什么这是"事实"而不是"判断"
    ----------------------------
    engine.py 算的是 `rev1 = rev0 × (1+g)`，而 `rev0` 恒为 **TTM 营收**。
    所以前瞻期在数学上永远是「TTM 窗口末端起的未来 12 个月」(NTM)，
    **不是任何一个财年**——只有 report_end 恰好等于财年末时两者才重合。

    此前 fwd_label 由判断层自己填、prompt 又要求"按公司财年"，与 g 的
    "vs TTM"定义直接冲突。冲突只在 report_end ≠ 财年末时暴露：
    AMZN（12月财年）2026-06-30 报告期跑 3 次，1 次填 FY2026E、2 次填 FY2027E，
    差整整一年增长，g 跟着裂成 0.06/0.13/0.21，三个目标价完全不可比。
    MSFT 报告期恰是财年末，两定义重合，所以 4 次全稳——问题被掩盖了很久。

    既然完全可由 report_end 推导，它就属于"服务器注入的事实"（与 price/shares
    同类），不该经过 LLM。这样失败模式从构造上消失，无需 schema 校验与 retry。

    rolled_quarters
    ---------------
    PENDING_10Q（业绩 8-K 已出、10-Q 未交）时判断层被强制给 ttm_revenue_override，
    TTM 基准已前滚一个季度，窗口要跟着 +3 个月。外国发行人 XBRL 陈旧那条路径
    （stale_days>550）滚了几个季度无从得知，此处不滚并在 straddle 里注明——
    见 TODO「前瞻期口径」条，那是本函数已知的最大近似。
    """
    te = date.fromisoformat(ttm_end)
    if rolled_quarters:
        te = _add_months(te, 3 * rolled_quarters)
    start, end = te + timedelta(days=1), _add_months(te, 12)
    out = {"start": start.isoformat(), "end": end.isoformat()}

    # 财年末对齐判断：TTM 窗口正好是一个完整财年时，NTM 也就正好是下一个。
    #
    # 不能要求月-日**精确**相等（2026-08-17 修）：52/53 周财历的公司（AAPL 财年末
    # = 9 月最后一个周六）每年的财年末日期本身就在漂移，2025 是 09-27、2026 是
    # 09-26——精确比较会把"这份 TTM 就是完整 FY2026"判成不对齐，label 里写成横跨
    # 两个财年，判断层于是拿到一个自相矛盾的前瞻期口径。容差取 ±4 天：52/53 周
    # 财历相邻年度最多差 7 天但同向漂移通常 1-2 天，4 天足够覆盖且远小于一个季度，
    # 不会把真正横跨的窗口（差一个季度以上）误判成对齐。
    _aligned = False
    if fy_end:
        try:
            _fy = date.fromisoformat(fy_end)
            # 把财年末搬到 te 所在年份再比，避免跨年比较把 12-31 vs 01-01 算成差 364 天
            for _y in (te.year, te.year - 1, te.year + 1):
                try:
                    if abs((te - _fy.replace(year=_y)).days) <= 4:
                        _aligned = True
                        break
                except ValueError:
                    continue    # 2-29 搬到平年
        except ValueError:
            _aligned = fy_end[5:] == te.isoformat()[5:]
    if _aligned:
        out["aligned"] = True
        out["straddle"] = f"= FY{end.year} 完整财年"
    else:
        out["aligned"] = False
        if fy_end:
            fy_md = fy_end[5:]
            # 窗口起点/终点各自落在哪个财年（财年以其结束日命名）
            fy1 = start.year if start.isoformat()[5:] <= fy_md else start.year + 1
            fy2 = end.year if end.isoformat()[5:] <= fy_md else end.year + 1
            out["straddle"] = (f"横跨 FY{fy1} 后段 + FY{fy2} 前段"
                               if fy1 != fy2 else f"落在 FY{fy1} 之内")
        else:
            out["straddle"] = "财年末未知"
    out["label"] = f"NTM {start:%Y-%m}~{end:%Y-%m}（{out['straddle']}）"
    return out

def _fcf_hist_lines(facts: dict) -> list[str]:
    """服务器实算的年度 FCF 利润率表（终值 margins 的锚）-> 注入 prompt 的行。

    prompt 清单 #5 命令判断层「锚在近十年 FCF 利润率区间」，而引擎
    （terminal_margin_warnings）与校验层（hist_fcf_margin）各自都算了这张表，
    唯独判断层一个数也拿不到——只能徒手从 FACTS 摘要外的口径拼凑，算错了
    引擎事后才打旗。窗口与 engine.hist_fcf_margins 严格同口径：revenue/cfo/capex
    三项齐全的财年取尾 10 个。覆盖缺口必须诚实标出：NVDA 的 capex_annual
    缺 FY13-21，只写「近十年」会让判断层高估这张表的覆盖。"""
    rev = facts.get("revenue_annual") or {}
    cfo = facts.get("cfo_annual") or {}
    cap = facts.get("capex_annual") or {}
    hist = []
    for k in sorted(rev):
        r, c, x = rev.get(k), cfo.get(k), cap.get(k)
        if all(_isnum(v) for v in (r, c, x)) and r:
            hist.append((k, r, c, x, (c - x) / r))
    window = hist[-10:]
    in_window = {h[0] for h in window}
    # 近 10 个营收财年里三项不齐的逐年点名缺什么——5 年覆盖不许被当成 10 年用
    gaps = []
    for k in sorted(rev)[-10:]:
        if k in in_window:
            continue
        miss = "/".join(n for n, v in (("cfo", cfo.get(k)), ("capex", cap.get(k)))
                        if not _isnum(v)) or "营收"
        gaps.append(f"{k[:4]}缺{miss}")
    if not window:
        return ["年度 FCF 利润率表（服务器实算）：无任何财年 revenue/cfo/capex 三项齐全"
                "——近十年 FCF 锚不可用，margins 路径须在 rationale.dcf_margin 写明替代依据"
                + (f"（{'; '.join(gaps)}）" if gaps else "")]
    lines = ["年度 FCF 利润率表（服务器实算 =(CFO−capex)÷营收，$M——终值 margins 的锚，"
             "引擎按同口径峰值打旗）:"]
    for k, r, c, x, m in window:
        lines.append(f"  {k}: 营收 {r/1e6:,.0f} / CFO {c/1e6:,.0f} / "
                     f"capex {x/1e6:,.0f} / FCF率 {m:.1%}")
    ms = sorted(m for *_, m in window)
    peak = max(window, key=lambda h: h[4])
    lines.append(f"  ← 覆盖 {len(window)} 个财年（{window[0][0]}~{window[-1][0]}）"
                 + (f"，缺口: {'; '.join(gaps)}——「近十年」按实际覆盖理解" if gaps else "")
                 + f"；峰值 {peak[4]:.1%}（{peak[0][:4]}）、中位 {ms[len(ms) // 2]:.1%}")
    return lines

# OI&E 组件的 (facts 键, 中文标签)。顺序即展示顺序，与 fetch_facts.SPEC 的
# 营业外组件区一一对应——加减组件两处要一起动
_OIE_KEYS = (("interest_income", "利息收入"),
             ("interest_expense_nonop", "利息支出(非经营)"),
             ("other_nonop", "其他非经营"),
             ("equity_inv_gain", "股权投资重估"),
             ("fx_gain", "汇兑损益"))

def _oie_lines(facts: dict) -> list[str]:
    """OI&E（营业外损益）组件矩阵 + 逐季「税前−营业利润」残差行 -> 注入 prompt 的行。

    other_income_note 的校验与 prompt 都要求推导「落在这些序列上」，此前却一个数
    也不注入；且组件标签覆盖极不均（AAPL 的 interest_income 整列为空），沉默会让
    判断层以为"说好的序列"都在。残差 = 税前 − 营业利润，是任何票都可推的
    other_income 推导基（实测多个判断层 agent 只能自己徒手减这两列）。
    不存在的序列显式点名——绝不许诺没有的数据。"""
    qkeys = list(facts.get("revenue_quarterly") or {})[-8:]   # 与「季度尾8」同窗同序
    akeys = list(facts.get("revenue_annual") or {})[-6:]

    def _fmt(v):
        return f"{v/1e6:+,.0f}" if _isnum(v) else "—"

    lines = ["OI&E 组件（营业外损益，$M——other_income 的推导基础）:"]
    pre_q = facts.get("pretax_income_quarterly") or {}
    op_q = facts.get("op_income_quarterly") or {}
    resid = []
    for k in qkeys:
        p, o = pre_q.get(k), op_q.get(k)
        resid.append(f"{k} {_fmt(p - o) if _isnum(p) and _isnum(o) else '?'}")
    resid_ok = any(not r.endswith("?") for r in resid)
    avail = [(k, lab) for k, lab in _OIE_KEYS
             if (facts.get(k + "_quarterly") or facts.get(k + "_annual"))]
    # 双缺口先裁（0022 C8）：残差与全部组件同时缺席时，旧文案两条 ⚠ 各指对方当
    # 回退（"以下方组件序列为准" vs "以残差行为准"）——互相甩锅，唯一可用的
    # 财报原文反而没被点名为主路径。回退指向必须只指真实存在的通道。
    if resid_ok:
        lines.append("  逐季残差 税前−营业利润（=利息+其他收益合计，最可靠的推导基）: "
                     + ", ".join(resid))
    elif avail:
        lines.append("  ⚠ 本票无 pretax_income XBRL 季度序列——残差行不可用，"
                     "other_income 推导以下方组件序列与财报原文为准")
    else:
        lines.append("  ⚠ 本票无 OI&E 结构化序列（税前利润残差行与全部组件序列均缺）"
                     "——other_income 需从财报原文推导，并在 other_income_note "
                     "写明原文出处；不要引用任何 XBRL 序列")
    if avail:
        lines.append("  组件序列（季8 列序同上；— = 该期无值）:")
        for k, lab in avail:
            q = facts.get(k + "_quarterly") or {}
            a = facts.get(k + "_annual") or {}
            lines.append(f"    {lab}[{k}] 季8: "
                         + " ".join(_fmt(q.get(kk)) for kk in qkeys)
                         + " | 年6: "
                         + " ".join(f"{kk[:4]}:{_fmt(a.get(kk))}" for kk in akeys))
    missing = [lab for k, lab in _OIE_KEYS
               if not (facts.get(k + "_quarterly") or facts.get(k + "_annual"))]
    # 双缺口时上面那条一致行已把话说完，缺失清单不再重复出（全缺 = 清单即全集）
    if missing and (resid_ok or avail):
        lines.append("  ⚠ 本票无以下 XBRL 序列：" + "、".join(missing)
                     + "——不要引用不存在的序列，推导以"
                     + ("残差行" if resid_ok else "上方组件序列")
                     + "与财报原文为准")
    return lines

def ttm_end(item: dict) -> str | None:
    """这个 TTM 数是截至哪天的十二个月。早先的留档没写，退到它加的最后一季。"""
    return item.get("end") or (item.get("quarters") or [None])[-1]

def _ttm_lines(facts: dict) -> list[str]:
    """TTM 一行数；没出数的写「缺」并说原因（以前印成 0，看不出是空缺还是真的零），口径有话
    要交代的（退回了财年、混着旧口径）也带上。最近八季营收新旧口径混着时单独说一句。"""
    ttm = facts["ttm"]
    vals = {k: v["value"] / 1e6 if v.get("value") is not None else "缺" for k, v in ttm.items()}
    end = ttm_end(ttm.get("revenue") or {})
    lines = [f"TTM（{f'截至 {end} 的十二个月，' if end else ''}$M）: {vals}"]
    for k, v in ttm.items():
        text = v.get("error") if v.get("value") is None else v.get("note") if v.get("caveat") else None
        if text:
            lines.append(f"  {k} TTM {'缺' if v.get('value') is None else '口径'}：{text}")
    if facts.get("preferred_dividends_ttm"):
        lines.append(f"  优先股股息等不归普通股的部分：TTM {facts['preferred_dividends_ttm'] / 1e6:,.0f}M。"
                     "引擎算每股盈利（和 ROTE）时自己扣，你给的净利和净利率一律用**扣它之前**的归母净利，不要再扣")
    split = basis_split(facts.get("revenue_basis"), "quarterly",
                        list(facts["revenue_quarterly"])[-8:])
    if split:
        lines.append(f"  营收口径: {split['filed']} 的申报按新口径（剥离、并入业务后）重述了以前各期，"
                     f"{'、'.join(split['old'])} 还是原来的口径，不能和其余各季直接比增速、利润率")
    return lines


def _m(v) -> str:
    """金额换成 $M；没有这个数写横线——写成 0 会被当成真的是零（营业利润 0、净利 366 亿 = 巨额一次性收益）。"""
    return f"{v/1e6:,.0f}" if _isnum(v) else "—"

def _compact_facts(facts: dict) -> str:
    """给判断层的事实摘要：年度尾6 + 季度尾8（含 净利/营业利润 比，暴露一次性项目）
    + 年度 FCF 利润率表 + OI&E 组件与残差行（v4 注入）。"""
    if facts.get("mode") == "financials":
        return _compact_facts_financials(facts)
    lines = []
    # 营业利润推导期（fetch_facts._derive_op_income_series）打 * ——判断层必须知道
    # 这些格子不是申报值；净利÷营业利润 比值与下方残差行也随之建立在推导值上
    der = facts.get("op_income_derived") or {}
    der_a, der_q = set(der.get("annual", ())), set(der.get("quarterly", ()))
    ann = list(facts["revenue_annual"].items())[-6:]
    lines.append("年度 (期末: 营收/营业利润/净利/稀释EPS, $M):")
    for k, _ in ann:
        lines.append(f"  {k}: {_m(facts['revenue_annual'].get(k))} / "
                     f"{_m(facts['op_income_annual'].get(k))}"
                     f"{'*' if k in der_a else ''} / "
                     f"{_m(facts['net_income_annual'].get(k))} / "
                     f"{facts['eps_diluted_annual'].get(k, '—')}")
    lines += _fcf_hist_lines(facts)
    lines.append("季度尾8 (期末: 营收/营业利润/净利 | 净利÷营业利润——比值异常=有一次性项目 | "
                 "opm_quarterly: 营业利润率 dev_med_bp dev_yoy_bp):")
    dev = {r["period_end"]: r for r in facts.get("opm_quarterly") or []}
    qtail = list(facts["revenue_quarterly"])[-8:]
    mixed = ((facts.get("mixed_basis") or {}).get("quarterly") or {}).get("op_income", ())
    for k in qtail:
        op = facts["op_income_quarterly"].get(k)
        ni = facts["net_income_quarterly"].get(k)
        ratio = f"{ni/op:.2f}" if op and _isnum(ni) else "n/a"
        d = dev.get(k)
        opm = " ".join([f"{d['opm']:.1%}"] + [f"{d[n]:+d}" if _isnum(d.get(n)) else "—"
                                              for n in ("dev_med_bp", "dev_yoy_bp")]) if d else "—"
        lines.append(f"  {k}: {_m(facts['revenue_quarterly'][k])} / {_m(op)}"
                     f"{'*' if k in der_q else ''}{'†' if k in mixed else ''} / {_m(ni)} | {ratio} | {opm}")
    if set(mixed) & set(qtail):
        lines.append("  † = 这一季营收已按新口径重述、营业利润还是原来的口径，两个数不能相除")
    if der_q & set(qtail) or der_a & {k for k, _ in ann}:
        lines.append("  * = 营业利润为推导值（营收−营业成本−研发−销售管理），发行人未申报 "
                     "OperatingIncomeLoss；可能漏掉公式外的营业项（IP 收入、单列摊销/重组），"
                     "比值与下方残差行同样基于推导值，异常时以 SECTIONS 利润表原文为准")
    lines += _oie_lines(facts)
    lines += _ttm_lines(facts)
    bs = []
    for label, key in (("现金", "cash_instant"), ("短期证券", "st_securities_instant"),
                       ("长期有价证券", "lt_securities_instant"), ("长期债务", "lt_debt_instant"),
                       ("流动债务", "current_debt_instant"), ("商业票据", "commercial_paper_instant")):
        end, v = list((facts.get(key) or {}).items() or [("", None)])[-1]
        bs.append(f"{label} {_m(v)}（{end}）" if end else f"{label} 无")
    lines.append("资产负债时点(XBRL, $M, 可能滞后,净现金以10-Q原文优先): " + ", ".join(bs))
    # 融资租赁（2026-12-25）：MSFT 把 $71.0B 放在「其他负债」里，不在任何债务科目，
    # 此前只有图表端读它，判断层和报告都不知道有这笔
    fl = facts.get("finance_lease_liability_instant") or {}
    if fl:
        _e, _v = list(fl.items())[-1]
        lines.append(f"融资租赁负债(XBRL): {_e} {_v / 1e6:,.0f}M ← 不要从 net_cash 扣，"
                     "引擎会单独列出扣掉后的影响（见净现金一条）")
    # 战略持股（0033）：引擎拿这些科目之和当 strategic_holdings 账面值的上限核对。
    # 几个科目可能互相包含，这里只列数，不代表它们都是战略持股、更不是净现金口径
    inv = []
    for label, key in (("非上市股权(计量替代法)", "inv_nonmarketable_equity_instant"),
                       ("权益法投资", "inv_equity_method_instant"),
                       ("长期投资", "inv_long_term_instant"),
                       ("其他长期投资", "inv_other_long_term_instant"),
                       ("AFS 债券合计", "afs_securities_total_instant"),
                       ("公允价值计量的股权", "equity_securities_st_instant")):
        d = facts.get(key) or {}
        if d:
            _e, _v = list(d.items())[-1]
            inv.append(f"{label} {_e} {_v / 1e6:,.0f}M")
    lines.append("投资类科目时点(XBRL，只用于核对 strategic_holdings 的上限，不是净现金口径): "
                 + ("、".join(inv) if inv
                    else "无——申报的战略持股无从核对，引擎不会计入"))
    # 上面「长期有价证券」取的是泛标签 LongTermInvestments 时（MSFT 实测：两者同为
    # 36,348M，即资产负债表 Equity investments 行，含权益法 12,000M 与非上市股权
    # 12,400M），按 prompt 口径算进 net_cash 的这一行里就有战略持股——不点明的话
    # 判断层会把同一笔钱在 strategic_holdings 里再报一遍
    _lt, _li = facts.get("lt_securities_instant") or {}, facts.get("inv_long_term_instant") or {}
    if _lt and _li and list(_lt.items())[-1] == list(_li.items())[-1]:
        lines.append("  ⚠ 「长期有价证券」取自泛标签 LongTermInvestments（常含权益法与非上市股权）："
                     "**不要整笔算进 net_cash**，只算 10-Q 原文写明是债券等有价证券的部分；"
                     "已算进去的战略持股必须标 in_net_cash=true")
    _nb = _nonmarketable_cost(facts)
    if _nb:
        lines.append(f"  非上市股权成本（XBRL 推算，{_nb['end']}）≈ 账面 {_nb['amount']:,.0f} − 累计上调 "
                     f"{_nb['up']:,.0f} + 累计下调/减值 {_nb['down']:,.0f} = {_nb['cost']:,.0f}M"
                     "——申报计量替代法这一块持股时用作 cost_basis_musd（只拆出其中一部分时按比例）")
    return "\n".join(lines)

def _nonmarketable_cost(facts: dict) -> dict | None:
    """计量替代法非上市股权的成本（$M）：账面值 − 累计上调 + 累计下调/减值（0034）。

    三个科目必须标在同一期末，否则不推（混期相减没有意义）。下调与减值两个标签可能
    互相包含（GOOG 的下调行写明 including impairments），取两者较大值而不是相加——
    宁可成本推低一点多扣点税，也不把同一笔减值加两次把成本推高。
    没标累计上调（AMZN 只标当期调整）就不推：返回 None，判断层照旧按附注原文找成本。"""
    amt = facts.get("inv_nonmarketable_equity_instant") or {}
    up = facts.get("inv_nonmarketable_up_cum_instant") or {}
    if not amt or not up:
        return None
    end, a = list(amt.items())[-1]
    u = up.get(end)
    if not _isnum(u) or not _isnum(a) or a <= 0:
        return None
    downs = [(facts.get(k) or {}).get(end) for k in ("inv_nonmarketable_down_cum_instant",
                                                      "inv_nonmarketable_impair_cum_instant")]
    d = max([abs(x) for x in downs if _isnum(x)], default=0.0)
    cost = a - u + d
    if cost <= 0:
        return None
    return {"end": end, "amount": a / 1e6, "up": u / 1e6, "down": d / 1e6, "cost": cost / 1e6}

def _compact_facts_financials(facts: dict) -> str:
    """金融股事实摘要：总净收入/税前/净利 + 净利率轨迹 + 权益/商誉/无形（TBV 原料）。"""
    lines = []
    ann = list(facts["revenue_annual"].items())[-6:]
    lines.append("年度 (期末: 总净收入/税前利润/净利/稀释EPS, $M | 净利率):")
    for k, _ in ann:
        rev = facts["revenue_annual"].get(k)
        ni = facts["net_income_annual"].get(k)
        nm = f"{ni/rev:.1%}" if rev and _isnum(ni) else "n/a"
        lines.append(f"  {k}: {_m(rev)} / {_m(facts['pretax_income_annual'].get(k))} / "
                     f"{_m(ni)} / {facts['eps_diluted_annual'].get(k, '—')} | {nm}")
    lines.append("季度尾8 (期末: 总净收入/税前/净利 | 净利率——观察拨备/一次性项目导致的波动):")
    for k in list(facts["revenue_quarterly"])[-8:]:
        rev = facts["revenue_quarterly"].get(k)
        ni = facts["net_income_quarterly"].get(k)
        nm = f"{ni/rev:.1%}" if rev and _isnum(ni) else "n/a"
        lines.append(f"  {k}: {_m(rev)} / {_m(facts['pretax_income_quarterly'].get(k))} / "
                     f"{_m(ni)} | {nm}")
    lines += _ttm_lines(facts)
    eq = facts.get("equity_instant") or {}
    gw = facts.get("goodwill_instant") or {}
    it = facts.get("intangibles_instant") or {}
    if eq:
        k, v = list(eq.items())[-1]
        gv = list(gw.values())[-1] if gw else 0
        iv = list(it.values())[-1] if it else 0
        # 和 engine 同一取法：离权益期末 400 天以内的最近一期
        pf = [x for e, x in sorted((facts.get("preferred_equity_instant") or {}).items())
              if abs((date.fromisoformat(e) - date.fromisoformat(k)).days) <= 400]
        pv = pf[-1] if pf else 0
        lines.append(f"资本（{k} 时点, $M）: 股东权益 {v/1e6:,.0f}, 商誉 {gv/1e6:,.0f}, "
                     f"无形资产 {iv/1e6:,.0f}, 优先股 {pv/1e6:,.0f} → 有形账面价值 TBV {(v-gv-iv-pv)/1e6:,.0f}"
                     "（引擎按此确定性计算，勿输出）")
    return "\n".join(lines)

def _fwd_meta(fwd: dict | None, force_override: bool) -> str:
    """前瞻期(NTM)窗口的注入文案 -> prompt 段。纯函数（0014 抽出，可直接单测）。

    g 分母的契约必须跟着 override 走：PENDING_10Q / XBRL 落后于最新财报时
    校验层与引擎都强制以 ttm_revenue_override 为营收基准（rev0 整体换基），此前
    这里却硬写「TTM 即 FACTS 里的口径」——判断层照文档把 g 锚在旧 TTM 上，
    与 caliber 注入的「g 锚定在 override 基准上」自相矛盾，且 8-K 已滚进 override
    的那个季度会被再乘一次增速（前瞻窗口也已 +3 个月，两头都不该用旧分母）。
    force_override 与注入/强制 override 的门禁是同一个（valuation_service._rebase_reason）。
    """
    if not fwd:
        return ""
    denom = ("分母 = 你输出的 ttm_revenue_override（按财报原文前滚后的 TTM），"
             "**不是** FACTS 里的旧 TTM——校验层与引擎都按 override 整体换基"
             if force_override else "TTM 即 FACTS 里的口径")
    return (
        f"\n前瞻期(NTM)={fwd['start']}~{fwd['end']}（{fwd['straddle']}）"
        "\n  ← g / opm / tax / fwd_shares **全部针对这个 12 个月窗口**，不是某个财年。"
        f"\n  g 的定义 = 该窗口营收 ÷ TTM营收 − 1（{denom}）。"
        + ("\n  该窗口与公司财年重合，可直接套用财年指引。" if fwd["aligned"] else
           "\n  ⚠ 该窗口**不等于**任何一个财年：财报 guidance 与卖方一致预期都按财年给，"
           "必须先换算到这个窗口再定 g，不要直接搬用财年数字。")
        + "\n  fwd_label 由服务器生成，你不要输出该字段。")

def _op_band_meta(opb: dict | None, gaap_lag) -> str:
    """营业线口径带的参考行（0031）——只在带子成形时出，薄样本/缺席都不出。

    是**参考不是锚**：base PE 仍锚上面的 GAAP 带（锚纪律不变）。它的价值是滞后通常
    更短（营业线以下的一次性项目不再把窗口剔穿，IBM 576 → 336 天），看得见 GAAP 带
    看不见的那段定价——可以作为 rationale.pe / pe_regime_note 的证据。倍数与 GAAP PE
    分母不同，这里不让判断层去换算（它不算 EPS），换算由引擎写进报告。"""
    if not opb or opb.get("thin_coverage") or not opb.get("pctiles"):
        return ""
    rc = opb.get("recent") or {}
    pp = {str(k): v for k, v in (rc.get("pctiles") or opb["pctiles"]).items()}
    if not all(_isnum(pp.get(q)) for q in ("10", "25", "50", "75", "90")):
        return ""
    sp = opb.get("span") or {}
    win = f"近{rc['years']}年" if rc.get("pctiles") else f"近{opb.get('years')}年"
    lag = sp.get("lag_days")
    gain = (f"，比上面的 GAAP 带少滞后 {gaap_lag - lag} 天"
            if _isnum(gaap_lag) and _isnum(lag) and gaap_lag - lag > 30 else "")
    return (f"\n  参考（不是锚）· 营业线口径 NTM 带（分母=营业利润×(1−21%)÷稀释股数，"
            f"营业线以下的一次性项目免疫）{win}: "
            + " / ".join(f"P{q} {pp[q]:.1f}x" for q in ("10", "25", "50", "75", "90"))
            + (f"（止于 {sp.get('end')}，滞后 {lag} 天{gain}）" if lag else "")
            + "。21% 只是展示常数，倍数**不能**与 GAAP PE 直接比——引擎会按你的 base "
              "盈利把它换成每股价格与等价 GAAP PE 写进报告。base PE 仍锚 GAAP 带；"
              "若这条带看见的近期定价与 GAAP 带中枢明显不同，可作为 rationale.pe / "
              "pe_regime_note 的证据。")

def _band_meta(mode: str, facts: dict) -> str:
    """历史带锚注入文案（standard=NTM PE 带 / financials=P/TBV 带）。

    此前 band 只做 engine 事后 check，目标 PE 由判断层自由拍——与「前瞻 EPS ×
    历史 PE 带」类参考基准相比，base 水平会系统性漂移（漂移方向随判断层口味，
    且无证据可审计）。注入分位数并要求默认锚近 3 年子窗 P50：全窗把 2021 零利率
    regime 原样计入（AMZN 全窗 P50≈31x），直接锚全窗会把泡沫倍数抬进锚。
    与连续性纪律同哲学：无证据不偏离。
    三种形态都必须有话（0008）：有带给锚；thin_coverage 给「本次无历史锚」；
    带**整体缺席**（构建失败：外国发行人无季度 XBRL——TSM 实测、季节性剔穿、
    新上市）此前 band_meta=''，判断层既无锚也不知道无锚，自由发挥还以为有历史
    背书——缺席与薄覆盖同等处置，并把 pe_band_error 的原因一起给出。
    纯函数（mode+facts 进、文案出），便于直接单测。
    """
    band_meta = ""
    _b = facts.get("pe_band") or {}
    if mode == "standard" and _b.get("thin_coverage"):
        # 覆盖不足：不给锚（薄样本的 P50 没有话语权），但显式告诉判断层"没有锚"——
        # 沉默会让它自由发挥还以为有历史背书
        band_meta = (f"\n历史 NTM PE 带覆盖不足（仅 {_b.get('days')} 个交易日/"
                     f"{_b.get('years')} 年，原始数据缺口）——**本次无历史锚**：目标 PE 按"
                     "基本面第一性与可比经验判断，并在 rationale.pe 写明定价依据。")
    elif mode == "standard" and _b.get("pctiles"):
        _rc = _b.get("recent") or {}
        _rp = _rc.get("pctiles") or {}

        def _pfmt(pp):
            return " / ".join(f"P{q} {pp[str(q)]:.1f}x" for q in (10, 25, 50, 75, 90)
                              if str(q) in pp)
        _anchor_win = f"近{_rc['years']}年" if _rp else f"近{_b['years']}年"
        band_meta = (
            f"\n历史已实现 NTM PE 带（与上述前瞻期同口径，basis={_b['basis']}，"
            "一次性畸变窗口已剔除）："
            f"\n  全窗近{_b['years']}年: {_pfmt(_b['pctiles'])}（{_b['days']}天）"
            + (f"\n  近{_rc['years']}年子窗: {_pfmt(_rp)}（{_rc['days']}天）" if _rp else "")
            + f"\n  ← base 情景目标 PE **默认锚{_anchor_win} P50**；bear/bull 参照"
              " P25/P75 量级再叠加各自情景的盈利假设（量级参照，不受下述 ±15% 纪律"
              "约束）。**base** 偏离 P50 ±15% 以上必须在 rationale.pe 给出财报证据"
              "（增长/利润率结构变化、资本回报变化等），『保守起见』类无证据折价"
              "不接受——那会系统性压低所有标的。"
              "\n  若下方给出「上一次运行的假设（连续性基准）」，连续性优先——"
              "本锚只约束首次基线与失锚重建。")
        # 高倍数票的锚-上界死锁（0013）：锚纪律命令 base 锚锚窗 P50，而校验层硬上界
        # pe<=60（TSLA 锚窗 P50 ~230x、ISRG 61.6x 实测）——照锚必被拒、照上界又吃
        # 带偏离黄旗，两条纪律打架烧光 retry。上界不动（>60x 的"目标 PE"更多是动量
        # 而非估值），死锁从两端拆：这里预告封顶指令，engine.pe_band_check 对封顶值
        # 豁免偏离旗（同一条件，两处必须同门槛 60）
        _a50 = (_rp if _rp else _b["pctiles"]).get("50")
        if _isnum(_a50) and _a50 > 60:
            band_meta += (
                f"\n  ⚠ 锚窗 P50 {_a50:.1f}x 超出校验上界 pe<=60——按上界 60 封顶给出，"
                "并在 rationale.pe 说明封顶事实；封顶导致的带下沿偏离引擎已豁免，"
                "不追究，不要为凑纪律去压低其他假设。")
        # 滞后必须告知判断层（2026-08-17）：ntm 口径要求"该日之后满 4 个季度已披露"，
        # 最近约一年结构性无值。此前只把天数注进去，锚看起来像"截至今天的近3年"，
        # 于是判断层在市场已经重新定价的标的上照旧锚旧中枢却毫不知情（MSFT 实测：
        # 锚 P50 30.1x，而市场最近 10 个月付的 NTM 可比倍数只有 ~22x）。
        # 这里只给事实（滞后天数 + 无滞后 trailing 对照），不放松 ±15% 纪律——
        # "市场已重定价"是一类**合法证据**，但仍要在 rationale.pe 里写出来。
        _sp = _b.get("span") or {}
        if _sp.get("lag_days"):
            band_meta += (
                f"\n  ⚠ 本带止于 {_sp['end']}（滞后 {_sp['lag_days']} 天）："
                "ntm 口径的分母是「该日之后 12 个月**实际实现**的 EPS」，那个未来对最近"
                "约一年的交易日还没发生，因此**最近约一年的倍数不在本分布内**。")
            _tn = _b.get("trailing_nolag") or {}
            _tnp = {str(k): v for k, v in (_tn.get("pctiles") or {}).items()}
            # NaN 兜底（源头已在 pe_band 剔除 NaN 收盘；这里防旧 facts.json 回放）：
            # NaN 是 truthy，裸 truthiness 闸门会把「最新 nanx」注进判断层 prompt。
            # x == x 是唯一可靠的 NaN 判据（band_lag_warnings 同法）
            _tn50 = _tnp.get("50")
            _tn50 = _tn50 if _isnum(_tn50) and _tn50 == _tn50 else None
            _tncur = _tn.get("current")
            _tncur = _tncur if _isnum(_tncur) and _tncur == _tncur else None
            if _tn50:
                band_meta += (
                    f"\n    无滞后对照（trailing 口径，价÷过去12个月，{_tn['span']['start']}~"
                    f"{_tn['span']['end']}）：P50 {_tn50:.1f}x"
                    + (f"，最新 {_tncur:.1f}x" if _tncur is not None else "（最新值缺失）")
                    + "。"
                    "**不可与上面的 NTM 分位直接相减**——trailing 分母是过去 12 个月的"
                    "已实现 GAAP EPS，NTM 分位的分母是未来 12 个月的 EPS。"
                    "换算需要除以 **EPS 增速因子**（该情景 NTM EPS ÷ 当前 TTM EPS），"
                    "**不是营收增速 g**——利润率、税率、其他收益、股数变化"
                    "都会让 EPS 增速与营收增速显著分叉（利润率扩张叠加回购的票尤其）。"
                    "**TTM EPS 用剔除一次性后的口径**（你的 adj_ni 减去优先股股息，÷ 稀释股数）："
                    "trailing 带本身已剔除畸变窗口，拿含一次性的 GAAP TTM EPS 去比会系统性"
                    "失真——IBM 实测含 2025Q4 税收利得的 $11.25 让现价 trailing 看着像"
                    " 20.5x（≈带中枢、\"锚未过时\"），按调整后是 25.3x，结论相反。"
                    "两个口径的现价倍数引擎都会算好并写进报告。")
                _gap = _tn.get("gap_since_main_band")
                if _gap:
                    band_meta += (f"\n    本带盲区那一段（{_gap['span']['start']}~"
                                  f"{_gap['span']['end']}）trailing P50 {_gap['p50']:.1f}x。")
            band_meta += ("\n    → 若折算后显示市场近一年的定价已明显偏离本带中枢，"
                          "那是**锚可能已过时**的证据：此时偏离 P50 属于有证据的偏离，"
                          "请在 rationale.pe 写明「近一年 regime 变化」并给出财报/定价依据。"
                          "反之若两者量级一致，锚照常适用。"
                          "\n    → **口径冲突闸（0029）**：若现价前瞻倍数落在本带高位（≥P60）"
                          "而 trailing 最新值低于其 P25——或反过来 ≤P40 与高于 P75——"
                          "引擎判为「双口径方向冲突」，要求你对 PE 锚口径表态："
                          "pe_regime = band（沿用本带中枢，等于假设重定价全部回吐）/ "
                          "recent（按最近一年定价）/ blend（折中），并在 pe_regime_note "
                          "引用两组倍数与证据；缺了会被打回一次。预判到这种形态可直接给出。")
        band_meta += _op_band_meta(facts.get("op_band"), _sp.get("lag_days"))
    elif mode == "standard":
        # 带整体缺席（fetch_facts 已在 pe_band_error 留痕）：与 thin_coverage 同等
        # 显式告知，附失败原因——判断层看得见"为什么没有锚"才不会把缺席当背书
        _err = facts.get("pe_band_error") or "原因未记录，见 fetch_facts 日志"
        band_meta = (f"\n本次无历史 PE 锚（带子未生成：{_err}）：目标 PE 按基本面"
                     "第一性与可比经验判断，并在 rationale.pe 写明定价依据。")
    # financials 的锚是 P/TBV 带（图3 的教科书结论：银行 E 带杠杆带周期，估值锚
    # 是 P/B 系）——与 standard 的 PE 锚同一纪律结构，锚 s["ptbv"]
    _tb = facts.get("ptbv_band") or {}
    if mode == "financials" and _tb.get("thin_coverage"):
        band_meta = (f"\n历史 P/TBV 带覆盖不足（仅 {_tb.get('days')} 个交易日）——本次无历史锚："
                     "目标 P/TBV 按 ROTE/资本回报第一性判断，并在 rationale.ptbv 写明依据。")
    elif mode == "financials" and _tb.get("pctiles"):
        _rc2 = _tb.get("recent") or {}
        _rp2 = _rc2.get("pctiles") or {}

        def _pfmt2(pp):
            return " / ".join(f"P{q} {pp[str(q)]:.2f}x" for q in (10, 25, 50, 75, 90)
                              if str(q) in pp)
        _aw2 = f"近{_rc2['years']}年" if _rp2 else f"近{_tb['years']}年"
        band_meta = (
            f"\n历史 P/TBV 带（trailing 口径，分母=当日已知每股有形账面价值，"
            "与引擎 tbv_ps 同构）："
            f"\n  全窗近{_tb['years']}年: {_pfmt2(_tb['pctiles'])}（{_tb['days']}天）"
            + (f"\n  近{_rc2['years']}年子窗: {_pfmt2(_rp2)}（{_rc2['days']}天）" if _rp2 else "")
            + f"\n  ← base 情景目标 P/TBV **默认锚{_aw2} P50**；bear/bull 参照 P25/P75"
              " 量级再叠加各自情景的 ROTE/信贷假设。**base** 偏离 P50 ±15% 以上必须在"
              " rationale.ptbv 给出财报证据（ROTE 结构变化、信贷周期位置、资本行动等）。"
              "\n  若下方给出「上一次运行的假设（连续性基准）」，连续性优先。")
        # fin 的锚-上界死锁预告（0022 C9，镜像 standard 的 pe<=60 预告，同门槛 8）：
        # 高 ROTE 票锚窗 P50 可超过校验硬上界 ptbv<=8——照锚必被拒、烧掉一次
        # retry。engine.pe_band_check 的 hard_cap=8 豁免早已就位（0013），此前
        # 只有 standard 有预告端，fin 的封顶指令一直缺席，engine.py:539 的
        # 「与 band_meta 封顶预告同门槛」对 fin 是空话。
        _a50f = (_rp2 if _rp2 else _tb["pctiles"]).get("50")
        if _isnum(_a50f) and _a50f > 8:
            band_meta += (
                f"\n  ⚠ 锚窗 P50 {_a50f:.2f}x 超出校验上界 ptbv<=8——按上界 8 封顶给出，"
                "并在 rationale.ptbv 说明封顶事实；封顶导致的带下沿偏离引擎已豁免，"
                "不追究，不要为凑纪律去压低其他假设。")
    elif mode == "financials":
        _err = facts.get("ptbv_band_error") or "原因未记录，见 fetch_facts 日志"
        band_meta = (f"\n本次无历史 P/TBV 锚（带子未生成：{_err}）：目标 P/TBV 按 "
                     "ROTE/资本回报第一性判断，并在 rationale.ptbv 写明依据。")
    # fin 的 PE 腿信息锚（0022 C13）：engine 自 0005 起对 fin 各情景的 s["pe"] 跑
    # pe_band_check（pe_band 对 fin facts 本就生成），而 fin prompt 只有泛可比
    # 区间（成长 fintech 15-30x）——检查与锚不在同一场对话里，regime 已切换的票
    # 每次运行都吃一条无法预辩护的中枢黄旗。这里把带子亮给判断层：**只作信息
    # 参照**，P/TBV 仍是主锚（银行估值惯例），pe 不受 ±15% 锚纪律约束。
    if mode == "financials":
        _pb = facts.get("pe_band") or {}
        _pbr = (_pb.get("recent") or {}).get("pctiles") or {}
        _pbp = _pbr or _pb.get("pctiles") or {}
        if _pbp and not _pb.get("thin_coverage"):
            _pbw = (f"近{(_pb.get('recent') or {})['years']}年子窗" if _pbr
                    else f"近{_pb.get('years')}年全窗")
            band_meta += (
                f"\n历史已实现 NTM PE 带（信息参照——P/TBV 仍是主锚）：{_pbw} "
                + " / ".join(f"P{q} {_pbp[str(q)]:.1f}x" for q in (10, 25, 50, 75, 90)
                             if str(q) in _pbp)
                + "\n  ← 引擎会按此带对各情景 pe 做界外/中枢检查（base 界外打黄旗）；"
                  "pe 明显偏离子窗 P50 时请在 rationale.pe 写明依据"
                  "（regime 变化、盈利结构切换等），带内则无须额外辩护。")
    return band_meta

def _trading_range_payload(mode: str, facts: dict, val: dict):
    """RESULT 载荷的 trading_range 块 -> (dict | None, 缺席原因 | None)。

    trading_range 为 null 时前端/下游此前只看到一个 null——为什么没有区间
    （带子构建失败？覆盖不足？base PE 腿 n.m.？financials 本就没有？）只活在
    引擎红旗区，RESULT 的消费者看不见。缺席原因必须跟着缺席走。纯函数可单测。
    """
    _tr = val.get("trading_range")
    if _tr and _tr.get("px"):
        return (dict(lo=_tr["px"].get("25"), mid=_tr["px"].get("50"),
                     hi=_tr["px"].get("75"), window=_tr["window"],
                     # 盈利窗口 + 倍数窗口真实起止/滞后：只写"近3年PE带"
                     # 会被读成区间的时间跨度（实测确实被这么问了）
                     eps_window=_tr.get("eps_window"),
                     span=_tr.get("span"),
                     # 现价当前位置与倍数回归归因——区间中位的涨幅按构造
                     # 全部来自倍数回归，不写出来读者看不见
                     fwd_pe_now=_tr.get("fwd_pe_now"),
                     # 带外只给关系不给截断分位（PR #5 review）
                     fwd_pe_now_position=_tr.get("fwd_pe_now_position"),
                     target_pe=_tr.get("target_pe"),
                     mult_reversion=_tr.get("mult_reversion_to_p50"),
                     # regime 失效红线（带外 + 带子滞后 >250 天，engine 置）：
                     # 均值回归前提可能已失效——载荷消费者必须能看到
                     regime_note=_tr.get("regime_note")), None)
    if mode == "financials":
        note = "financials 模式无交易区间（估值锚为 P/TBV，非 PE 分位）"
    elif facts.get("pe_band_error"):
        note = f"无历史 PE 带（{facts['pe_band_error']}）——区间无法构造"
    elif (facts.get("pe_band") or {}).get("thin_coverage"):
        note = (f"历史 PE 带覆盖不足（{(facts.get('pe_band') or {}).get('days')} 天"
                "<250）——区间停用")
    else:
        note = "base PE 腿 n.m. 或带子缺分位——区间停用（详见报告红旗区）"
    return None, note

# 期后 filing 索引只留资本结构类表单：424B*（增发定价）/S-*（注册）/8-K（事件）/
# SC 13*（大额持股变动，2024-12 起 EDGAR 改叫 SCHEDULE 13*）/10-*（定期报告与修订）。
# Form 3/4/144 之类高频噪音会把 cap 吃光
_PPCE_FORM_PREFIXES = ("424B", "S-", "SC 13", "SCHEDULE 13", "8-K", "10-")

def _postperiod_filing_index(rows: list[dict], periodic_end: str, cap: int = 30) -> str:
    """报告期后的资本结构类 filing 一行索引——ppce（期后资本事件）核对的线索。

    prompt 检查清单 #3 命令判断层「距报告期 >45 天必须查 8-K/424B」，此前却一份
    filing 清单也不给——实测 4/9 个判断层 agent 只能自己去 curl EDGAR。只做过滤
    与排版的纯函数：取数（edgar.recent_filings）与失败降级在 _pipeline。
    过滤按 filingDate > 报告期末——报告期内的事件已在财报正文里，不重复列。
    8-K 附 items（2.02=业绩、1.01=重大协议、3.02=非注册增发、8.01=其他），一眼可分类。"""
    hits = [r for r in rows or []
            if (r.get("filingDate") or "") > periodic_end
            and str(r.get("form") or "").strip().startswith(_PPCE_FORM_PREFIXES)]
    # 外国公司没有 8-K，期后的发债、回购、并购都写在 6-K 里；6-K 不带条目号，月营收、人事公告
    # 又多，全列出来看不出哪份要紧，所以只说有几份——不能让人以为「没有就是没发生」
    six = [r["filingDate"] for r in rows or []
           if r.get("form") == "6-K" and (r.get("filingDate") or "") > periodic_end]
    foreign = (f"外国公司的期后事项写在 6-K 里，本索引不含：{periodic_end} 之后交过 {len(six)} 份 6-K"
               f"（最近 {max(six)}）。摘录里没有的事项不能当作没发生，在 notes 里写明没有核实到" if six else "")
    if not hits:
        return foreign or (f"报告期 {periodic_end} 之后无上述类型的新 filing——期后若真有增发/"
                           "回购/并购/分红宣告，应已出现在这里")
    hits.sort(key=lambda r: (r.get("filingDate") or "", r.get("accessionNumber") or ""),
              reverse=True)
    lines = []
    for r in hits[:cap]:
        form = str(r.get("form") or "").strip()
        seg = f"  {r.get('filingDate')} {form}"
        items = str(r.get("items") or "").strip()
        if form.startswith("8-K") and items:
            seg += f" items={items}"
        if form.startswith("10-") and r.get("reportDate"):
            seg += f" 期末={r['reportDate']}"
        lines.append(seg)
    head = (f"共 {len(hits)} 份（新→旧"
            + (f"，仅列最近 {cap} 份" if len(hits) > cap else "") + "）:")
    return "\n".join([head, *lines] + ([f"  {foreign}"] if foreign else []))

def _segment_facts(seg: dict | None) -> dict | None:
    """segments payload -> 最新一期分部营收结构。纯函数（可直接单测）。

    取 axes.segment 里最新的那一期（优先季度，缺则年度）。返回 None 表示
    "没有可用的分部申报"——单一分部发行人与取数失败都归到这里，两者对下游的
    处置相同：没有对照物就不判罚（不能拿缺数当证据反过来指控判断层）。
    """
    axis = ((seg or {}).get("axes") or {}).get("segment") or {}
    for freq in ("quarterly", "annual"):
        rows = axis.get(freq) or {}
        if not rows:
            continue
        k = max(rows)
        members = {m: v for m, v in ((rows[k].get("members") or {}).items())
                   if _isnum(v) and v > 0}
        # 单成员不算分部结构（有些发行人只标一个 member 占位）
        if len(members) < 2:
            continue
        total = sum(members.values())
        if not total:
            continue
        return {"period": k, "freq": freq, "total": total, "n": len(members),
                "top_share": max(members.values()) / total,
                "members": sorted(members.items(), key=lambda x: -x[1])}
    return None

def _segment_lines(sf: dict | None) -> str:
    """分部事实 -> 注入 prompt 的块。纯函数。

    判断层此前只能从 SECTIONS 正文里翻分部表，而 seg1_share >= 0.85 会让引擎把
    SOTP 腿降级为参考项——「本公司是单一业务」这一句自我声明就能悄悄关掉一整条
    估值腿，校验层还只查 0<=x<=1。MSFT 2026-09-08 实测正是这个形态：判断层给
    seg1="Microsoft 整体（软件/云一体化）"、seg1_share=1.0、rationale 里零理由，
    而发行人自己按三个分部申报（Intelligent Cloud 43.7% / Productivity 42.0% /
    More Personal Computing 14.3%）。修法与 PE 锚同构：先注入发行人自己申报的
    事实，再要求偏离给证据。
    """
    if not sf:
        return ("# 分部（发行人 XBRL 申报）\n"
                "本票无可用的分部营收申报（单一分部发行人，或分部数据取数失败）"
                "——seg1/seg2/seg1_share 按 SECTIONS 的分部表判断\n\n")
    lines = [f"# 分部（发行人 XBRL 申报，{sf['period']} "
             f"{'季度' if sf['freq'] == 'quarterly' else '年度'}营收，$M）",
             f"发行人自己按 {sf['n']} 个分部申报，营收占比："]
    for m, v in sf["members"]:
        lines.append(f"  {_seg_label(m)} [{m}]: {v / 1e6:,.0f}  {v / sf['total']:.1%}")
    lines.append(f"  ← 最大分部营收占比 {sf['top_share']:.1%}。**这是营收口径**，而 "
                 "seg1_share 要的是**营业利润**占比——两者可以显著不同（低利润率"
                 "分部拉低利润占比是常态），所以这张表是参照不是答案。")
    if sf["top_share"] < SOTP_SEG1_CAP:
        lines.append(
            f"  ⚠ 发行人按多分部申报且最大分部营收占比 {sf['top_share']:.1%} < "
            f"{SOTP_SEG1_CAP:.0%}。若你仍给出 seg1_share >= {SOTP_SEG1_CAP:.0%}"
            "（这会让引擎把 SOTP 腿降级为参考项、整条腿退出综合），**必须在 "
            "rationale.sotp 里写明利润为何比营收更集中**（分部营业利润率差异、"
            "总部费用分摊口径等，给财报出处）——无理由的高集中度声明会被校验层拒收。")
    return "\n".join(lines) + "\n\n"
