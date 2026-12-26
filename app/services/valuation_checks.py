# -*- coding: utf-8 -*-
"""判断层 config 的 schema / 经济学校验（纯函数，无 IO）。

从 valuation_service 拆出（2026-12）：服务层只管任务调度和跑脚本，校验规则单独一个文件，
valuation/check_configs.py 也直接用这里的函数离线复核存量 config。
"""
from __future__ import annotations

import re

from valuation.holdings_evidence import component_error


# PE 锚口径声明（0029）的合法取值——必须与 engine.py 的 PE_REGIMES 逐字一致
# （tests/valuation/test_regime_gate.py 钉住）：校验层放行的值引擎却不认，red 永远消不掉
PE_REGIMES = ("band", "recent", "blend")

def _scenario_eps(d: dict, s: dict, rev0: float) -> float:
    """与 engine.py 同式的情景 FY(下一财年) EPS——一致性规则用，不做估值。"""
    ni = (rev0 * (1 + s["g"]) * s["opm"] + d["other_income"]) * (1 - s["tax"])
    return ni / d["fwd_shares"]

def _check_rev_override(d: dict) -> None:
    """ttm_revenue_override 的类型/配对校验——两个模式共用。

    engine 会拿它整体替换情景营收基准（rev0），无出处的覆盖等于让判断层
    静默改写事实层，所以 note 是硬要求。曾经这段只长在 standard 路径上，
    financials 提前 return 直接跳过——共用一个函数是为了不再漂移。"""
    if "ttm_revenue_override" not in d:
        return
    if not _isnum(d["ttm_revenue_override"]) or d["ttm_revenue_override"] <= 0:
        raise ValueError("ttm_revenue_override 必须是正数（$M）")
    if not d.get("ttm_revenue_note"):
        raise ValueError("提供 ttm_revenue_override 时必须附 ttm_revenue_note（出处）")

def _fcfm_for_validation(fcfm: float | None, override,
                         xbrl_rev_m: float | None) -> float | None:
    """校验用 TTM FCF 利润率的口径闸（0019）。

    ttm_revenue_override 只换营收基准；TTM cfo/capex 仍停在旧 XBRL 窗口。override
    偏离 XBRL TTM 营收 >10% 时（TSM 实测：旧口径 FCF 率 19.6% vs 真实 25.8%），
    margins 谷底下限（0.4×当前）与上界（1.2×当前）都锚在过期分母上——把陈旧的
    「当前」当锚比没有锚更糟。此时返回 None，_validate_judgment 自动落回历史年度
    FCF 利润率中位锚（prompt 已在 0013 写明该回退）。<=10% 的偏差属正常季度滚动，
    照用当前 TTM。override 为垃圾值时原样放行——_check_rev_override 会拒绝它，
    这里不抢校验层的活。"""
    if fcfm is None or not _isnum(override) or not override or not xbrl_rev_m:
        return fcfm
    if abs(override / xbrl_rev_m - 1) > 0.10:
        return None
    return fcfm

def _hist_fcfm_median(facts: dict) -> float | None:
    """历史年度 FCF 利润率中位——margins 谷底/上界的备用锚。

    与 engine.hist_fcf_margins 同口径（年度 CFO−capex ÷ 营收），取最近 10 个
    可算财年的中位。抽成函数（0022 C4）：此前只内联在 _pipeline 里，回归工具
    check_configs 根本拿不到这个锚——产线按历史中位放行的 config 被工具用陈旧
    TTM 锚 BLOCK，违反它自己「回归工具比产线严=假警报」的不变量。产线与工具
    必须共用同一实现。"""
    hm = []
    for k in sorted(facts.get("revenue_annual") or {}):
        r = (facts.get("revenue_annual") or {}).get(k)
        c = (facts.get("cfo_annual") or {}).get(k)
        x = (facts.get("capex_annual") or {}).get(k)
        if all(_isnum(v) for v in (r, c, x)) and r:
            hm.append((c - x) / r)
    if not hm:
        return None
    hm = sorted(hm[-10:])
    return hm[len(hm) // 2]

def _isnum(x):
    """数字判据：**排除 bool**，也排除 NaN 和无穷大（json.loads 认得它们）。

        isinstance(True, (int, float))  ->  True    # Python 里 bool 是 int 的子类
        _isnum(True)                    ->  False   # 本函数存在的全部理由

    不排除的后果：JSON 里写 `"net_cash_impact_musd": true` 会悄悄通过校验、
    `float(True)` 变成 1.0、再被渲染成 "+1M"。校验器与引擎的金额/序列判断
    本来全踩这个洞（Copilot 在 PR #14 上点出两处，全仓实有 17 处，数处早于本轮）。

    ⚠️ 这段 docstring 自己被误伤过：批量把 `isinstance(..., (int, float))` 换成
    `_isnum(...)` 的正则扫全文件，把这里作为**反例**引用的 isinstance 也改了，
    于是解释变成了字面相反的意思（Copilot 在 PR #15 上点出）。
    改这类东西时正则不要扫注释和文档串。
    """
    return isinstance(x, (int, float)) and not isinstance(x, bool) and abs(x) < float("inf")

def check_scale(d: dict, *, shares: tuple, ttm_rev: float, fx: float = 1.0) -> None:
    """单位写错（写成十亿、写成元、外币没折美元）时数字本身合法，目标价却会差几倍到几百倍。

    shares：当前稀释股数、市值 ÷ 现价（百万股），接近任何一个就行——刚上市的公司两者能差几倍。
    fx：1 单位申报货币折多少美元。营收涨到 3 倍以上可以是真的（Nebius 2026 年前三季滚出来是 FY2025 的
    4.1 倍），所以只有「没折美元」解释得通，或者差到 20 倍以上（单位错），才算写错。"""
    fwd, refs = d["fwd_shares"], [x for x in shares if x and x > 0]
    if refs and not any(0.5 <= fwd / x <= 2 for x in refs):
        raise ValueError(f"fwd_shares={fwd:,.6g} 与当前股数 {refs[0]:,.6g} 差 2 倍以上：单位是百万股，"
                         "ADR 按元数据注明的口径")
    ov = d.get("ttm_revenue_override")
    ratio = ov / ttm_rev if ov and ttm_rev > 0 else 1
    if not 1 / 3 <= ratio <= 20 or ratio > 3 and 1 / 3 <= ratio * fx <= 3:
        raise ValueError(f"ttm_revenue_override={ov:,.6g} 是 FACTS 的 TTM 营收 {ttm_rev:,.6g} 的 {ratio:.3g} 倍："
                         "单位是百万美元，外币要先折成美元")

TG_MIN, TG_MAX = -0.02, 0.05      # 两份 prompt 写的是同一组数

def _check_wacc_tg(sc: str, s: dict, wacc_max: float) -> None:
    for k in ("wacc", "tg"):
        if not _isnum(s[k]):
            raise ValueError(f"{sc}.{k} 必须是数字")
    if not 0.05 <= s["wacc"] <= wacc_max:
        raise ValueError(f"{sc}.wacc 越界（需在 [0.05, {wacc_max:g}]）")
    if not TG_MIN <= s["tg"] <= TG_MAX:
        raise ValueError(f"{sc}.tg 越界（永续增速需在 [{TG_MIN:g}, {TG_MAX:g}]，长期不会快过名义 GDP）")
    if s["wacc"] - s["tg"] < 0.045:
        raise ValueError(f"{sc}: wacc-tg 需 >= 0.045")

def _check_text(d: dict) -> None:
    """说明类字段必须是一段文字。写成对象或数组的，要到做 Excel 那步才崩——模型的钱已经付了，
    也不会再给它一次改的机会。没写（null）的由各字段自己的必填检查管。"""
    def must(name, v):
        if v is not None and not isinstance(v, str):
            raise ValueError(f"{name} 必须是一段文字，不能是 {type(v).__name__}")
    for k, v in d.items():
        if k.endswith("_note") or k in ("seg1", "seg2"):
            must(k, v)
    for k, v in d["rationale"].items():
        must(f"rationale.{k}", v)
    if not all(isinstance(v, str) for v in d["notes"]):
        raise ValueError("notes 的每一条都必须是一段文字")
    for k in ("post_period_capital_events", "accounting_estimate_changes", "strategic_holdings"):
        rows = d.get(k) or []
        if not isinstance(rows, list) or not all(isinstance(e, dict) for e in rows):
            raise ValueError(f"{k} 必须是对象数组")
        for i, e in enumerate(rows):
            for kk in ("name", "note", "source", "subject", "date", "effective_date", "eps_impact"):
                must(f"{k}[{i}].{kk}", e.get(kk))
    if not isinstance(d["scenarios"], dict):
        raise ValueError("scenarios 必须是对象")
    extra = set(d["scenarios"]) - {"bear", "base", "bull"}
    if extra:
        raise ValueError(f"scenarios 只能有 bear/base/bull，多了 {'、'.join(sorted(map(str, extra)))}")

def _validate_judgment(d: dict, mode: str = "standard",
                       rev0: float | None = None,
                       fcf_margin: float | None = None,
                       band: dict | None = None,
                       hist_fcf_margin: float | None = None,
                       seg_facts: dict | None = None) -> None:
    """LLM 输出的硬校验：结构、边界、margins 长度。不合格直接拒绝重试。

    v2（semantics_version=2, 2026-07-22）新增：
    - 单参数边界（pe/m1/m2/g/g0/gN/margins）——standard 模式此前为零检查，
      是实测跑间漂移（NVDA bear 综合 $29-$77）的直接放大器
    - 跨情景排序（g/opm/pe/m1 须 bear<=base<=bull）
    - 反双重计数：情景盈利已收缩(扩张)时禁止再叠加谷底(峰值)倍数——
      市场对可修复的周期谷底给看穿周期的倍数；判断为永久受损时可设
      permanent_impairment=true + impairment_note（原文出处）豁免
    - margins 谷底下限 0.4×当前 TTM FCF 利润率（同一豁免）
    rev0/fcf_margin/band 由调用方从 facts 传入；为 None 时跳过对应规则。"""
    if mode == "financials":
        _validate_judgment_financials(d)
        return
    # fwd_label 已移出判断层（2026-08-06）：它可由 report_end 纯日期推导，属服务器
    # 注入的事实（见 fwd_window 的 docstring）。仍在此必填会让"要求不要输出"与
    # "缺字段就重试"互相打架，每次运行必然两轮 retry 后失败。
    # other_income_note 与 net_cash_note/adj_note 同级（2026-08-31）：此前
    # other_income 是 need 里**唯一**不用交推导的事实类字段，于是它成了唯一
    # 没有锚的数——AMZN 同日、同财报、同输入的两次运行，其他假设全部靠连续性
    # 机制逐字沿用，唯独它从 1500 漂到 1000（-33%），把 base 推了 0.15%。
    need = ("fwd_shares", "net_cash", "net_cash_note", "adj_ni", "adj_note",
            "other_income", "other_income_note", "seg1", "seg2", "seg1_share",
            "scenarios", "rationale", "notes")
    for k in need:
        if k not in d:
            raise ValueError(f"缺少字段 {k}")
    if not _isnum(d["fwd_shares"]) or d["fwd_shares"] <= 0:
        raise ValueError("fwd_shares 必须为正数（百万股）")
    if not _isnum(d["other_income"]):
        raise ValueError("other_income 必须是数字（$M）")
    # 类型墙（0014）：need 只保证键存在——net_cash="约 5,000"（字符串）、adj_note=null
    # 会穿过校验，烧完 LLM 调用后才崩在 engine（dcf 的 net_cash 加法）/build_report
    # （adj_note[:40] 切片）。financials 分支的 adj_ni _isnum 注释点名的正是这个失败
    # 模式，standard 一直没补。note 类字段镜像 other_income_note 的非空字符串检查。
    for _k in ("net_cash", "adj_ni"):
        if not _isnum(d[_k]):
            raise ValueError(f"{_k} 必须是数字（$M）")
    for _k in ("net_cash_note", "adj_note"):
        if not str(d.get(_k) or "").strip():
            raise ValueError(f"{_k} 必填且须为非空字符串（口径与出处）")
    if not str(d.get("other_income_note") or "").strip():
        raise ValueError(
            "other_income_note 必填：写清从财报哪一行取（通常是『Interest and "
            "other, net』或等价行）、剔除了哪些一次性项目、如何年化。"
            "FACTS 的「OI&E 组件」区已列出本票实际可用的组件序列与逐季 "
            "税前−营业利润 残差行，推导要落在这些数上（标注不可用的序列不要引用）")
    if not _isnum(d["seg1_share"]) or not 0 <= d["seg1_share"] <= 1:
        raise ValueError("seg1_share 必须是 0-1 的数字")
    # 期后资本事件（可选，2026-08-31）：报告期末之后发生的增发/回购/并购/分拆。
    # 引擎**不**用它自动调 net_cash——那需要 buyback/dividends 的 XBRL 抽取可靠，
    # 而实测 META/GOOG 的 buyback、PFE 的 dividends 存在整季空值，自动化会在最
    # 需要它的标的上静默失效。这里只做"声明并留痕"：写了就在红旗区列出并要求
    # 确认 net_cash 已含；龄 >45 天又没写，红旗区提示去核对。
    ppce = d.get("post_period_capital_events")
    if ppce is not None:
        if not isinstance(ppce, list):
            raise ValueError("post_period_capital_events 必须是数组（确认无事件则写 []）")
        for i, e in enumerate(ppce):
            if not isinstance(e, dict) or not {"date", "kind", "amount_musd", "note"} <= set(e):
                raise ValueError(
                    f"post_period_capital_events[{i}] 须含 date/kind/amount_musd/note"
                    "（amount_musd：现金流入为正、流出为负，单位 $M）")
            if not _isnum(e["amount_musd"]):
                raise ValueError(f"post_period_capital_events[{i}].amount_musd 必须是数字（$M）")
            # net_cash_impact_musd 可选但强烈建议：amount_musd 是现金流向，
            # 对 net_cash（现金−负债）的影响未必相同——发债现金 +X、债务 +X、
            # 净现金 0。缺了引擎不会替你猜，只会把合计标成"现金流向、非净现金影响"。
            if ("net_cash_impact_musd" in e
                    and not _isnum(e["net_cash_impact_musd"])):
                raise ValueError(
                    f"post_period_capital_events[{i}].net_cash_impact_musd 必须是数字（$M）"
                    "——该笔对 net_cash(现金−负债) 的影响，与 amount_musd(现金流向) 未必相同")
            # reflected_in_net_cash（v4）可选：布尔确认「该笔最终影响已计入 net_cash」。
            # 有金额的事件全带 true 时引擎把"请确认已计入"黄旗降级为 info 留痕行。
            # 引擎只认布尔 True——"true"（字符串）会静默不生效，宁可在这里拒绝
            if ("reflected_in_net_cash" in e
                    and not isinstance(e["reflected_in_net_cash"], bool)):
                raise ValueError(
                    f"post_period_capital_events[{i}].reflected_in_net_cash "
                    "必须是布尔 true/false（不接受字符串）")
            if not str(e.get("note") or "").strip():
                raise ValueError(f"post_period_capital_events[{i}].note 必填（原文出处）")
    if not isinstance(d.get("finance_lease_in_net_cash", False), bool):
        raise ValueError("finance_lease_in_net_cash 必须是布尔值（没扣就不写）")
    # accounting_estimate_changes（0025，**必填**）：会计估计变更（服务器折旧年限最
    # 典型）既不动「净利 vs 营业利润」比值（在营业线之内）、也不动 FCF（非现金），
    # 一次性探测器与 PE 带的 ANOM_K 季度离群检测**两个都看不见**——它是永久平滑的
    # run-rate 位移，每季等量，没有哪一季偏离中位。只能靠读附注。
    # 2026-09-19 实测同一个月两只票反向：AMZN 服务器 6→5 年（FY25 折旧 +1.4B、
    # 净利 −1.0B）、META →5.5 年（折旧 −2.92B、净利 +2.59B = +1.00/股 ≈ FY25 EPS
    # 的 4.3%）——而当时正拿两家 opm 并排比、拿 AWS 39% 利润率定 m1。
    # 一律必填（含写 []）：一句"本期无变更"成本极低，而按 capex 强度设门槛既要先
    # 定义门槛、又会漏掉非资本密集但改了估计的标的（保险/信用损失）。
    aec = d.get("accounting_estimate_changes")
    if aec is None:
        raise ValueError(
            "accounting_estimate_changes 必填（确认无变更则写 []，并在 "
            "accounting_estimate_note 里说明查了哪里）——会计估计变更改变 opm 与 EPS "
            "却不动净利/营业利润比值，机械探测器看不见，只能靠读附注")
    if not isinstance(aec, list):
        raise ValueError("accounting_estimate_changes 必须是数组（确认无变更则写 []）")
    for i, e in enumerate(aec):
        if not isinstance(e, dict) or not {"effective_date", "subject", "note"} <= set(e):
            raise ValueError(
                f"accounting_estimate_changes[{i}] 须含 effective_date/subject/note"
                "（subject 如 'servers and network assets 折旧年限 6→5 年'）")
        for k in ("depreciation_impact_musd", "net_income_impact_musd"):
            if k in e and not _isnum(e[k]):
                raise ValueError(f"accounting_estimate_changes[{i}].{k} 必须是数字（$M）")
        if not str(e.get("note") or "").strip():
            raise ValueError(f"accounting_estimate_changes[{i}].note 必填（原文出处）")
    # note 无条件必填——写 [] 时它就是"查过、确认没有"的唯一凭据。没有它，
    # "没变更"和"没查"不可分辨（与 net_cash_note / adj_note / other_income_note 同例）
    if not str(d.get("accounting_estimate_note") or "").strip():
        raise ValueError(
            "accounting_estimate_note 必填：写明在哪份财报的哪一节核对了会计估计变更"
            "（10-K 的 Summary of Significant Accounting Policies / Change in "
            "Accounting Estimate、10-Q 对应附注）。写 [] 时这句是唯一凭据")
    # strategic_holdings（0033，**必填**，没有就写 []）：非经营性战略持股（AMZN 的
    # Anthropic/OpenAI 型）。引擎只把它加进 DCF 与 SOTP，按账面值、非上市打 20% 折价、
    # 未实现收益按 21% 计税。必填的理由与 accounting_estimate_changes 相同：写 [] 是
    # "查过、没有"的唯一凭据。这里只管形状；账面值与 XBRL 投资类科目的上限对账在
    # 引擎（超了打 red 打回一次）。两个布尔必须显式给——引擎只认显式 false 才计入
    sh = d.get("strategic_holdings")
    if sh is None:
        raise ValueError(
            "strategic_holdings 必填（没有写 []，并在 strategic_holdings_note 里说明查了哪里）"
            "——非经营性战略持股不在 FCF、营业利润和净现金里，漏报就是整块价值没算")
    if not isinstance(sh, list):
        raise ValueError("strategic_holdings 必须是数组（没有则写 []）")
    _sh_keys = {"name", "kind", "carrying_value_musd", "in_net_cash",
                "income_in_operating_income", "source"}
    for i, e in enumerate(sh):
        if not isinstance(e, dict) or not _sh_keys <= set(e):
            raise ValueError(
                f"strategic_holdings[{i}] 须含 name/kind/carrying_value_musd/in_net_cash/"
                "income_in_operating_income/source")
        if e["kind"] not in ("private", "public"):
            raise ValueError(f"strategic_holdings[{i}].kind 必须是 private 或 public")
        if not _isnum(e["carrying_value_musd"]) or e["carrying_value_musd"] <= 0:
            raise ValueError(
                f"strategic_holdings[{i}].carrying_value_musd 必须是正数（$M，资产负债表账面值，"
                "不是 持股比例×最新一轮估值）")
        for _k in ("in_net_cash", "income_in_operating_income"):
            if not isinstance(e[_k], bool):
                raise ValueError(f"strategic_holdings[{i}].{_k} 必须是布尔 true/false")
        for _k in ("cost_basis_musd", "post_period_investment_musd"):
            _v = e.get(_k)
            if _v is not None and (not _isnum(_v) or _v < 0):
                raise ValueError(f"strategic_holdings[{i}].{_k} 须为非负数字（$M）或省略")
        if not str(e.get("source") or "").strip():
            raise ValueError(f"strategic_holdings[{i}].source 必填（财报附注出处）")
        _err = component_error(e)
        if _err:
            raise ValueError(f"strategic_holdings[{i}].{_err}")
    if not str(d.get("strategic_holdings_note") or "").strip():
        raise ValueError(
            "strategic_holdings_note 必填：写明在哪份财报的哪一节核对了投资/持股"
            "（10-Q 的 Investments / Fair Value 附注、资产负债表 Other assets 明细）。"
            "写 [] 时这句是唯一凭据")
    # ppce_note（v4）可选：期后事件与 net_cash 的对账说明一句话，引擎附在 info 行后
    if "ppce_note" in d and not isinstance(d["ppce_note"], str):
        raise ValueError("ppce_note 必须是字符串（期后事件对账的一句话说明）")
    # pe_regime（0029）可选；一旦给出必须是三选一 + 带证据的 note。引擎在「双口径
    # 冲突」时要求它（缺了打 red 打回一次），这里只管形状
    if "pe_regime" in d or "pe_regime_note" in d:
        if d.get("pe_regime") not in PE_REGIMES:
            raise ValueError(f"pe_regime 必须是 {'/'.join(PE_REGIMES)} 之一"
                             "（band=沿用历史带中枢 / recent=按最近一年定价 / blend=折中）")
        if len(str(d.get("pe_regime_note") or "").strip()) < 10:
            raise ValueError("pe_regime_note 必填：写明为什么选这个口径，"
                             "引用两个口径的具体倍数与财报/定价证据")
    # build_report.py 直接取这些 rationale 键，缺了会在花完 LLM 调用后才崩，这里提前拒绝
    if not isinstance(d["rationale"], dict):
        raise ValueError("rationale 必须是对象")
    for k in ("g", "opm", "pe", "m1", "rl", "wacc"):
        if k not in d["rationale"]:
            raise ValueError(f"rationale 缺少 {k}")
    if not isinstance(d["notes"], list) or not d["notes"]:
        raise ValueError("notes 必须是非空数组")
    _check_text(d)
    # 分部对照闸（0023）：放在 rationale 结构校验之后——本闸的出路就是让判断层
    # 往 rationale.sotp 里写理由，rationale 还不是 dict 时先报那个更根本的错
    _check_seg1_share(d, seg_facts)
    _check_rev_override(d)
    # pe 下限的 band 证据放行：锚纪律命令 base 默认锚子窗 P50，而历史 P50×1.15 < 8
    # 的低倍数票（汽车/能源类，GM/F 历史 NTM P50 约 4.5~7）上，[8,60] 静态下限与锚
    # 互相矛盾——唯一合法值 pe=8 必然吃黄旗或烧光 retry。带子本身就是"该票长期在
    # 8x 以下交易"的证据：此时下限放宽到 max(4, 0.6×锚窗P10)——低于历史 P10 打六折
    # 仍属崩盘定价，照旧走 permanent_impairment 通道。带子缺失时回退静态 8。
    #
    # thin_coverage 必须同门槛（PR #3 review）：0059 起「<250 天的分布没有锚的话语权」
    # 在 band_meta 注入 / pe_band_check / 交易区间 / 中枢检查四处都停用了薄带子，
    # 唯独这里漏了——一个 60 天的低倍数薄样本能把硬下限从 8 放宽到 4，而同一个
    # 带子在 prompt 里被明说"本次无历史锚"。放行与"带子算证据"必须是同一个闸门。
    pe_floor = 8.0
    _bp = ({} if (band or {}).get("thin_coverage") else
           ((band or {}).get("recent") or {}).get("pctiles") or (band or {}).get("pctiles") or {})
    if "10" in _bp and "50" in _bp and _bp["50"] * 1.15 < 8:
        pe_floor = max(4.0, round(0.6 * _bp["10"], 1))
    for sc in ("bear", "base", "bull"):
        if sc not in d["scenarios"]:
            raise ValueError(f"缺少情景 {sc}")
        s = d["scenarios"][sc]
        for k in ("g", "opm", "tax", "pe", "m1", "m2", "wacc", "tg", "g0", "gN", "margins"):
            if k not in s:
                raise ValueError(f"{sc} 缺少 {k}")
        if len(s["margins"]) != 10:
            raise ValueError(f"{sc}.margins 必须恰好 10 个值")
        # 上界随当前实际 FCF 利润率放宽（特许权/授权类公司 TTM FCF 率本身可 >65%，
        # 静态上界会连"维持现状"的路径都拒绝，两次 retry 撞同一堵墙后硬失败）。
        # `> 0` 不可省：烧钱标的 TTM FCF 率为负（RKLB 实测 -48%），只判真值会算出
        # m_cap = 1.2 × -0.48 = -0.58，与下界 -0.3 组成**空区间**——任何输出都过不了，
        # 两次 retry 后必然硬失败，报错文案还写着一个看不出矛盾的"上界"。
        # 0022（评审 C2/C12）：fcf_margin 为 None（0019 的 override >10% 偏差口径闸，
        # 或回归工具缺 facts）时，上界与谷底下限**一致地**改锚历史年度中位——此前
        # 只有下限换锚、上界静默塌回 0.65，真实 FCF 率 >0.54 的高利润率票连「维持
        # 现状」的 margins 都被拒，两次 retry 撞同一堵墙。负 TTM FCF（烧钱标的）
        # 仍固定 0.65（prompt 契约明写「<=0 固定 0.65」，不在本次换锚范围）。
        if fcf_margin and fcf_margin > 0:
            m_anchor, m_anchor_src = fcf_margin, "当前 TTM FCF 利润率"
        elif fcf_margin is None and hist_fcf_margin and hist_fcf_margin > 0:
            m_anchor, m_anchor_src = hist_fcf_margin, "历史年度 FCF 利润率中位"
        else:
            m_anchor, m_anchor_src = None, ""
        m_cap = max(0.65, min(0.9, 1.2 * m_anchor)) if m_anchor else 0.65
        # 上界含等号，与 prompt / TUNING.md 的 (-0.3, cap] 一致：模型给恰好等于上界
        # 的值（如 0.65）不该被误拒触发无谓 retry。拒绝文案点名本次上界锚在哪
        # （C12：自愿 override 换锚在 prompt 期不可知，retry 必须从拒绝文案获知）
        if not all(_isnum(m) and -0.3 < m <= m_cap for m in s["margins"]):
            raise ValueError(
                f"{sc}.margins 必须是 (-0.3, {m_cap:.2f}] 内的数字（FCF 利润率；上界锚="
                + (f"{m_anchor_src}({m_anchor:.0%})×1.2" if m_anchor else "静态 0.65")
                + "）")
        _check_wacc_tg(sc, s, 0.2)
        # opm 下界为 -1.0 而非 0（2026-08-11）：结构性未盈利标的（RKLB TTM 营业利润率
        # -29%）在 NTM 窗口内不可能翻正，`0 < opm` 让判断层无论怎么答都被拒，两次
        # retry 后硬失败——这不是漂移防线，是把整类标的挡在门外。亏损照实建模，
        # 失效的估值腿由下面的 pe/m1/m2 = 0 显式声明（引擎据此把腿剔出综合）。
        if not -1.0 < s["opm"] < 0.95 or not 0 <= s["tax"] < 0.5:
            raise ValueError(f"{sc}: opm/tax 越界（opm 需在 (-1.0, 0.95)、tax 在 [0, 0.5)）")
        # NTM 盈利符号：PE 法与 SOTP 在盈利为负时数学上失效（负 EPS × 正倍数 = 负目标价，
        # 会静默混进综合）。rev0 缺失时退回按 opm 判断（引擎 op1 与 opm 同号）。
        _rev1 = rev0 * (1 + s["g"]) if rev0 else None
        _op1 = _rev1 * s["opm"] if _rev1 is not None else None
        _pretax1 = _op1 + d["other_income"] if _op1 is not None else None
        _loss_ni = _pretax1 <= 0 if _pretax1 is not None else s["opm"] <= 0
        _loss_op = _op1 <= 0 if _op1 is not None else s["opm"] <= 0
        _imp = (s.get("permanent_impairment") is True
                and str(s.get("impairment_note") or "").strip() != "")
        if _loss_ni:
            # 亏损情景下税率必须为 0：引擎的 ni1 = 税前 × (1-tax) 会把亏损按税率**缩小**，
            # 等于给亏损打折——递延所得税资产不是当期现金流，不在本模型口径内
            if s["tax"] != 0:
                raise ValueError(f"{sc}: NTM 税前为负（营业利润率 {s['opm']:.1%}），"
                                 "tax 必须为 0——(1-tax) 会把亏损按税率缩小")
            if s["pe"] != 0:
                raise ValueError(f"{sc}: NTM 盈利为负，目标 PE 必须写 0（PE 法不适用；"
                                 "负 EPS × 正倍数 = 负目标价）。引擎会把该腿剔出综合")
        elif not (4 if _imp else pe_floor) <= s["pe"] <= 60:
            raise ValueError(
                f"{sc}.pe 需在 [{pe_floor:g}, 60]——低于下限的『目标 PE』属于崩盘/永久受损"
                "定价，须设 permanent_impairment=true + impairment_note（下限放宽至 4）"
                + ("" if pe_floor != 8.0 else
                   "；历史 NTM 带子窗 P50×1.15<8 的低倍数票下限会自动放宽至 max(4, 0.6×子窗P10)"))
        if _loss_op:
            if s["m1"] != 0 or s["m2"] != 0:
                raise ValueError(f"{sc}: NTM 营业利润为负，m1/m2 必须写 0"
                                 "（EV/EBIT 对负 EBIT 不适用）。引擎会把 SOTP 腿剔出综合")
        elif not 0 <= s["m1"] <= 60 or not 0 <= s["m2"] <= 60:
            raise ValueError(f"{sc}.m1/m2 需在 [0, 60]")
        for k in ("g", "g0"):
            if not -0.35 < s[k] < 0.9:
                raise ValueError(f"{sc}.{k} 需在 (-0.35, 0.9)")
        if not 0 < s["gN"] <= 0.12:
            raise ValueError(f"{sc}.gN 需在 (0, 0.12]")

    # ---- v2 跨情景一致性（拦『所有参数同取极端』与周期双重计数）----
    sb, ss, su = d["scenarios"]["bear"], d["scenarios"]["base"], d["scenarios"]["bull"]
    for k in ("g", "opm", "pe", "m1", "m2"):
        if not sb[k] <= ss[k] <= su[k]:
            raise ValueError(f"情景排序：{k} 必须 bear <= base <= bull")
    # margins 是 DCF 腿的**全部**输入，与标量参数同权重，但 v2 只排序了标量。
    # 实测坑（INTC 2026-08-30）：net_cash 停在 10-Q 旧时点 → bear 的 P/FCF 红旗是假的
    # → 判断层为消红旗把 bear.margins 从 2%→7% 上修成 4%→11%，越过了 base 的 3%→14%，
    # 前四年 bear >= base。gate 复审只看 red 红旗、不重跑排序，自相矛盾的假设直接进报告。
    # 长度已在上方强制为 10，zip 不会静默截断。
    for _t, (_mb, _ms, _mu) in enumerate(zip(sb["margins"], ss["margins"], su["margins"]), 1):
        if not _mb <= _ms <= _mu:
            raise ValueError(
                f"情景排序：margins 第 {_t} 年必须 bear <= base <= bull"
                f"（现为 {_mb:.0%} / {_ms:.0%} / {_mu:.0%}）。"
                "若 bear 谷底是被『>= 0.4×TTM FCF 利润率』的下限顶上来的，"
                "正确修法是抬高 base/bull 的路径，不是让 bear 越过 base")

    def _exempt(s):
        return (s.get("permanent_impairment") is True
                and str(s.get("impairment_note") or "").strip() != "")

    if rev0:
        eps = {n: _scenario_eps(d, d["scenarios"][n], rev0)
               for n in ("bear", "base", "bull")}

        def _forced_zero_keys(s):
            """亏损协议（上方逐情景块）强制写 0 的倍数键——同一判据同一式。

            0022（评审 C3）：0013 的 prompt 明写「营业亏损叠加大额利息收入可以
            税前为正——此时 m1/m2 仍须写 0，而 pe 照常规边界给」，而反双重计数
            此前对这个 split 形态照打「请上调 bear.m1」——上调又被「营业利润为负，
            m1/m2 必须写 0」拒绝，诚实配置无解、两次 retry 烧光后硬失败。被协议
            钉死为 0 的键不是判断层的假设，剔出双重计数检查。pe 无需在此豁免：
            pe=0 只在税前为负时强制，而那时情景 EPS 也为负，eps>0 闸已跳过。"""
            _r1 = rev0 * (1 + s["g"])
            return {"m1", "m2"} if _r1 * s["opm"] <= 0 else set()

        if eps["base"] > 0:
            r_bear, r_bull = eps["bear"] / eps["base"], eps["bull"] / eps["base"]
            # 比较两侧任一方被强制 0 都跳过：base 被强制 0 时比例检查同样失去意义
            # （bear 0<0.6×0 恒假无害，但 bull >1.4×0 会把合法的正倍数误判成双重计数）
            _skip_bear = _forced_zero_keys(sb) | _forced_zero_keys(ss)
            _skip_bull = _forced_zero_keys(su) | _forced_zero_keys(ss)
            # m2 仅在真双分部（次分部倍数非 0）时参与——它在 seg1_share<0.85 时
            # 承担近半 SOTP 权重，同样是独立采样漂移通道
            for key in (("pe", "m1", "m2") if sb.get("m2", 0) > 0 else ("pe", "m1")):
                # 亏损情景的倍数按规定写 0（见上），此时 r<0.8 与「倍数 < 0.6×base」
                # 恒同时成立——反双重计数会把"倍数腿已声明失效"误报成漂移
                if (eps["bear"] > 0 and r_bear < 0.8 and key not in _skip_bear
                        and sb[key] < 0.6 * ss[key] and not _exempt(sb)):
                    raise ValueError(
                        f"bear 双重计数：情景盈利已较 base 收缩至 {r_bear:.0%}，{key} 又 "
                        f"< 0.6×base——谷底盈利×谷底倍数会把周期惩罚计两次。请上调 bear.{key}"
                        "（市场对可修复的谷底给看穿周期的倍数），或判断为永久受损时设 "
                        "permanent_impairment=true 并在 impairment_note 给原文出处")
                if (eps["bull"] > 0 and r_bull > 1.25 and key not in _skip_bull
                        and su[key] > 1.4 * ss[key]):
                    raise ValueError(
                        f"bull 双重计数：情景盈利已较 base 扩张至 {r_bull:.0%}，{key} 又 "
                        f"> 1.4×base——景气顶点市场收敛倍数而非扩张。请下调 bull.{key}")
    # 锚的选择（2026-08-31）：capex 周期股的当期 FCF 可以为负（AMZN TTM −1.5%），
    # 原写法 `fcf_margin > 0.02` 不成立就**整条规则跳过**——而 FCF 为负恰恰是 DCF
    # 最不可靠的时候，护栏在最需要它的时候关掉了。负/近零时退到历史年度中位数
    # （AMZN 八个财年中位 5.4%），两者都不可用才真正放行。
    anchor, anchor_src = None, ""
    if fcf_margin and fcf_margin > 0.02:
        anchor, anchor_src = fcf_margin, "当前 TTM FCF 利润率"
    elif hist_fcf_margin and hist_fcf_margin > 0.02:
        anchor, anchor_src = hist_fcf_margin, "历史年度 FCF 利润率中位"
    if anchor:
        floor = 0.4 * anchor
        for n in ("bear", "base", "bull"):
            s = d["scenarios"][n]
            if min(s["margins"]) < floor and not _exempt(s):
                raise ValueError(
                    f"{n}.margins 谷底 {min(s['margins']):.0%} < 0.4×{anchor_src}"
                    f"({anchor:.0%})——比腰斩更深的常态化路径属于永久受损假设，"
                    "请抬高谷底或设 permanent_impairment=true + impairment_note")

def _validate_judgment_financials(d: dict) -> None:
    """金融股（银行/券商/fintech）判断层校验：P/E + P/TBV 假设集，无 DCF margins。

    v3（fin semantics_version=3, 2026-09-06）：standard 在 v2 就补的两道墙
    financials 一直没有——SOFI 实测一次运行零警告发货。
    - 跨情景排序（g/nm/pe/ptbv 须 bear<=base<=bull）：此前 bear.pe>bull.pe、
      倒挂的 g 全部放行，正是 v2 给 standard 修掉的那类漂移放大器
    - 亏损协议：nm 旧下界 0 让「刚扭亏 fintech 的 P20 bear 现实上是亏损」无法
      表达，prompt 还推着模型『压到微利』——假微利 × 15-30x PE 会静默混进综合
      （standard 的 COIN 微利除法事故同型，见 engine.py 近零利润守卫）。v3 起
      nm 下界放宽到 -0.5，nm<=0 的情景必须 pe=0（引擎把 PE 腿标 n.m. 剔出综合，
      综合退化为 P/TBV 单腿）；0<nm<1% 的微利由引擎打黄旗，不在此拒绝。"""
    # fwd_label 同 standard：已改为服务器注入，不再向判断层索要
    need = ("fwd_shares", "adj_ni", "adj_note", "scenarios", "rationale", "notes")
    for k in need:
        if k not in d:
            raise ValueError(f"缺少字段 {k}")
    # 顶层数值校验（与 standard 一致）：engine financials 分支直接 ni1/fwd_shares、
    # adj_ni/shares——fwd_shares 若为 "100"（字符串）会 TypeError、为 0 会 ZeroDivisionError，
    # 在花完 LLM 调用后才在引擎阶段崩，这里提前拒绝
    if not _isnum(d["fwd_shares"]) or d["fwd_shares"] <= 0:
        raise ValueError("fwd_shares 必须为正数（百万股）")
    if not _isnum(d["adj_ni"]):
        raise ValueError("adj_ni 必须是数字（$M）")
    if not str(d.get("adj_note") or "").strip():
        raise ValueError("adj_note 必填且须为非空字符串（口径与出处）")
    if not isinstance(d["rationale"], dict):
        raise ValueError("rationale 必须是对象")
    for k in ("g", "nm", "pe", "ptbv", "wacc"):
        if k not in d["rationale"]:
            raise ValueError(f"rationale 缺少 {k}")
    if not isinstance(d["notes"], list) or not d["notes"]:
        raise ValueError("notes 必须是非空数组")
    _check_text(d)
    _check_rev_override(d)
    for sc in ("bear", "base", "bull"):
        if sc not in d["scenarios"]:
            raise ValueError(f"缺少情景 {sc}")
        s = d["scenarios"][sc]
        for k in ("g", "nm", "pe", "ptbv", "wacc", "tg"):
            if k not in s or not _isnum(s[k]):
                raise ValueError(f"{sc} 缺少数值字段 {k}")
        if not -0.5 < s["g"] < 1.5:
            raise ValueError(f"{sc}.g 越界（需在 (-0.5, 1.5)）")
        # 下界 -0.5：比「总净收入的一半都亏掉」更深的 NTM 亏损属于崩溃定价，
        # 不是情景假设——与 standard 的 opm 下界哲学一致
        if not -0.5 < s["nm"] < 0.6:
            raise ValueError(f"{sc}.nm（净利率）需在 (-0.5, 0.6)")
        if s["nm"] <= 0:
            # 亏损情景：负 EPS × 正倍数 = 负目标价会静默混进综合。倍数腿失效
            # 必须显式声明（与 standard 亏损时 pe=0 的约定同构）
            if s["pe"] != 0:
                raise ValueError(
                    f"{sc}: NTM 净利率为负或零（{s['nm']:.1%}），目标 pe 必须写 0"
                    "（PE 法不适用；负 EPS × 正倍数 = 负目标价）。引擎会把该腿剔出综合")
        elif not 1 <= s["pe"] <= 60:
            raise ValueError(f"{sc}.pe 需在 [1, 60]")
        if not 0.2 <= s["ptbv"] <= 8:
            raise ValueError(f"{sc}.ptbv 需在 [0.2, 8]")
        _check_wacc_tg(sc, s, 0.25)

    # ---- v3 跨情景一致性（镜像 standard 的 v2 块）：拦『所有参数同取极端』----
    # 亏损协议与排序自洽：亏损情景 pe=0 天然 <= 盈利情景的正 pe，无须豁免
    sb, ss, su = d["scenarios"]["bear"], d["scenarios"]["base"], d["scenarios"]["bull"]
    for k in ("g", "nm", "pe", "ptbv"):
        if not sb[k] <= ss[k] <= su[k]:
            raise ValueError(f"情景排序：{k} 必须 bear <= base <= bull")

# SOTP 降级线：必须与 engine.py 的 SOTP_SEG1_CAP 逐位一致（seg1_share >= 它就把
# SOTP 腿踢出综合）。两处各写一份会让"校验层放行的 config 在引擎里静默关腿"，
# test_seg_crosscheck 从 engine 源码里抠出常量把两边钉在一起。
SOTP_SEG1_CAP = 0.85

def _seg_label(m: str) -> str:
    """XBRL 分部成员名 -> 可读标签：剥 Member 后缀 + 驼峰拆词。只做展示层美化，
    原 token 一并给出——判断层要能拿它回财报里核对。"""
    s = re.sub(r"(Segment)?Member$", "", str(m))
    return re.sub(r"(?<=[a-z])(?=[A-Z])", " ", s) or str(m)

def _check_seg1_share(d: dict, sf: dict | None) -> None:
    """seg1_share 与发行人 XBRL 分部申报的对照闸（0023）。

    只拦一种形态：发行人按多分部申报、最大分部营收占比低于 SOTP 降级线，而判断层
    声明 seg1_share >= 降级线且**不给任何理由**——此时 SOTP 腿被静默踢出综合，
    而校验层原先只查 0<=x<=1，一个字的证据都不要。

    不做数值等式检查：seg1_share 是营业利润占比、这张表是营收占比，两者合法地不同
    （MSFT 的 More Personal Computing 利润率远低于 Intelligent Cloud）。要的是
    **理由**，不是逼判断层去对齐一个口径不同的数。反方向（声明的集中度显著低于
    营收集中度）不拦——那只会让 SOTP 留在综合里，多一条腿是保守方向，由引擎的
    黄旗呈现即可。
    """
    if not sf or sf["top_share"] >= SOTP_SEG1_CAP or d["seg1_share"] < SOTP_SEG1_CAP:
        return
    if str((d.get("rationale") or {}).get("sotp") or "").strip():
        return
    raise ValueError(
        f"seg1_share={d['seg1_share']:.0%} >= {SOTP_SEG1_CAP:.0%} 会把 SOTP 腿降级为"
        f"参考项（退出综合），但发行人按 {sf['n']} 个分部申报、最大分部营收占比只有 "
        f"{sf['top_share']:.1%}（{sf['period']}）："
        + "、".join(f"{_seg_label(m)} {v / sf['total']:.0%}"
                    for m, v in sf["members"][:4])
        + "。利润集中度高于营收集中度是可能的，但必须在 rationale.sotp 里写明依据"
          "（分部营业利润率差异、总部费用分摊口径等，给财报出处）；"
          "否则请按实际分部结构给 seg1_share 与 seg2。")
