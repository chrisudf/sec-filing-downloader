# -*- coding: utf-8 -*-
"""SEC XBRL companyfacts 取数：年度+季度序列，自动推导 Q4，输出 TTM。

用法: python fetch_facts.py TICKER OUT.json EMAIL
也可作为模块导入: from valuation.fetch_facts import build_facts
- 损益类 TTM = 最近四个离散季度加总（校验连续、同一口径）；加不起来时用
  最新年度 + 本财年YTD - 上年同期YTD；都不行、或没有季度 XBRL 时退回最新财年并注明
- 现金流类 TTM = 最新年度 + 本财年YTD - 上年同期YTD（10-Q 现金流表是累计口径）
- 没有单独报的季度由同一标签的累计数相减补出（现金流科目全靠它）
- 剥离业务后的重述只改它列出来的几期：相加相减的数必须在同一段口径里，见 xbrl_basis
- 公司会更换 XBRL 标签，同一科目合并所有候选标签、同期取 filed 最新值

发行人适配（自动检测，输出 mode/taxonomy/currency 字段）：
- standard  : 美国经营性公司（us-gaap，报 OperatingIncomeLoss）
- financials: 银行/券商/fintech（us-gaap，营收=RevenuesNetOfInterestExpense，
              盈利=税前利润/净利，附股东权益/商誉/无形资产供 P/TBV 法）
- IFRS 外国发行人（ifrs-full，如 TSM）与非美元申报（如 ASML 的 EUR）：
  tag 映射 + 现汇折算美元（yfinance），历史序列按同一现汇折算（恒定汇率口径）
"""
import json
import math
import os
import sys
import time
import statistics
from datetime import date, datetime, timedelta, timezone

import httpx

try:  # 包内导入（app / 测试）；脚本直跑时 valuation/ 本身在 sys.path 上
    from valuation import filing_xbrl, sec_rate
    from valuation.xbrl_basis import (basis_breaks, basis_split, consecutive, days_between, era_of, eras,
                                      filed_between, gross_net_pairs, is_proxy, is_quarter,
                                      lists_all_costs, mix_error, prepare, revenue_rules,
                                      same_basis, solve_quarters, solved_quarters,
                                      split_multiple, untested, versions,
                                      without_full_year_quarters, MIX_MAX, Q_GAP_MIN,
                                      REVENUE_RULE_TAGS)
except ImportError:  # pragma: no cover
    import filing_xbrl
    import sec_rate
    from xbrl_basis import (basis_breaks, basis_split, consecutive, days_between, era_of, eras,
                            filed_between, gross_net_pairs, is_proxy, is_quarter,
                            lists_all_costs, mix_error, prepare, revenue_rules, same_basis,
                            solve_quarters, solved_quarters, split_multiple, untested, versions,
                            without_full_year_quarters, MIX_MAX, Q_GAP_MIN, REVENUE_RULE_TAGS)


# 科目注册表：每个科目一行内聚声明——tags=候选标签（合并时同期取 filed
# 最新）、i=资产负债表时点、y=现金流累计口径（季度靠 YTD 差分）、
# fill=只补缺不覆盖的回退、override=报表主线口径覆盖。
# 曾经的五个平行注册表（TAGS/INSTANT/FILL/OVERRIDE/YTD_FLOW）会漏改：
# 新时点科目忘加 INSTANT 不报错、只静默产出空序列
# split=随拆股变的科目：+1 是股数（拆股后变多，老口径要乘比例），−1 是每股科目
# （老口径要除以比例）。其余科目是金额，拆股不影响。见 detect_splits
# note=附注里的小科目：同一个标签在年报和季报里常指不同的东西，前三季都单独报过才用累计数
# 推第四季（KO 2024 年减值：前九个月 760M、全年标签下是 −81M，相减会造出 841M 的「转回」）
def _item(tags, i=False, y=False, fill=(), override=(), no_q4=False, split=0, note=False):
    return {"tags": list(tags), "instant": i, "ytd_flow": y,
            "fill": list(fill), "override": list(override), "no_q4": no_q4,
            "split": split, "note": note}


SPEC = {
    # 后两个覆盖公用事业等换标签的公司，否则窗口会锚定在十年前的陈旧
    # 序列上；银行的 RevenuesNetOfInterestExpense 走 override（必须压过
    # ASC 606 附注子集，不能平级合并——SOFI 曾少报 8 倍）
    "revenue": _item(["RevenueFromContractWithCustomerExcludingAssessedTax",
                      "Revenues", "SalesRevenueNet",
                      "RevenueFromContractWithCustomerIncludingAssessedTax",
                      "RegulatedAndUnregulatedOperatingRevenue"],
                     override=["RevenuesNetOfInterestExpense"]),
    "cogs": _item(["CostOfGoodsAndServicesSold", "CostOfRevenue",
                   "CostOfGoodsSold"]),
    "gross_profit": _item(["GrossProfit"]),
    "rnd": _item(["ResearchAndDevelopmentExpense"]),
    # SG&A：有的公司合并披露，有的拆成 销售营销+管理 两条，不能混进同一候选列表
    "sga": _item(["SellingGeneralAndAdministrativeExpense"]),
    "sm": _item(["SellingAndMarketingExpense"]),
    "ga": _item(["GeneralAndAdministrativeExpense"]),
    "opex": _item(["OperatingExpenses"]),
    "op_income": _item(["OperatingIncomeLoss"]),
    # 成本费用合计：只用来核对「营收−成本−研发−销管」推导的营业利润有没有漏掉大项
    "total_costs": _item(["CostsAndExpenses"]),
    "pretax_income": _item([
        "IncomeLossFromContinuingOperationsBeforeIncomeTaxesExtraordinaryItemsNoncontrollingInterest",
        "IncomeLossFromContinuingOperationsBeforeIncomeTaxesMinorityInterestAndIncomeLossFromEquityMethodInvestments"]),
    "income_tax": _item(["IncomeTaxExpenseBenefit"]),
    # 银行格式没有 OperatingExpenses，非利息支出是对应的费用合计（图表端回退用）
    "noninterest_expense": _item(["NoninterestExpense"]),
    # ---- 营业外/一次性项目组件（图表端拆解与标色用）----
    # 股权投资公允价值变动：GOOG 持 SpaceX/Anthropic 类股权的浮盈浮亏，
    # Q2'26 单季 +99B 把净利率推到 94%——必须单独拆出来标示
    "equity_inv_gain": _item(["EquitySecuritiesFvNiGainLoss",
                              "GainLossOnInvestments"], note=True),
    # 三个回退标签只补缺：GOOG 标 InterestIncomeOther，MSFT 的「Interest and dividends income」
    # 标 InvestmentIncomeNet。之前整列为空，判断层把 MSFT 的净利息猜成 +3,000M（TTM 实际 −154M）。
    # InvestmentIncomeNet 可能含投资损益（V 是 721M，利息加股息只有 573M），所以排最后。
    # COST 的 InterestAndOtherIncome 混着汇兑等其他收益，不收
    "interest_income": _item(["InvestmentIncomeInterest"], note=True,
                             fill=["InterestIncomeOther", "InvestmentIncomeInterestAndDividend",
                                   "InvestmentIncomeNet"]),
    "interest_expense_nonop": _item(["InterestExpense",
                                     "InterestExpenseNonoperating"], note=True),
    "fx_gain": _item(["ForeignCurrencyTransactionGainLossBeforeTax"], note=True),
    "other_nonop": _item(["OtherNonoperatingIncomeExpense"], note=True),
    # 私募股权「计量替代法」按可观察价上调（ASC 321）：AMZN 的 Anthropic 优先股
    # 重估（Q2'26 单季 +50.49B）记在利润表「Other income (expense), net」这一行
    # （= other_nonop），不在 EquitySecuritiesFvNiGainLoss 下（同季只有 1.3B）
    # —— 图表端靠它把 other_nonop 里的投资重估拆出来标一次性。GOOGL/NVDA/CRM
    # 反过来把它算在股权投资损益里，是否单列由图表端逐期判定（见
    # financials_service._private_equity_gain）。只取上调：下调/减值两个标签的
    # 符号约定各家不一（UBER/PYPL 正负混用），宁缺勿错
    "pe_upward_adj": _item(
        ["EquitySecuritiesWithoutReadilyDeterminableFairValueUpwardPriceAdjustmentAnnualAmount"],
        note=True),
    "restructuring": _item(["RestructuringCharges"], note=True),
    "impairment": _item(["GoodwillImpairmentLoss", "AssetImpairmentCharges",
                         "ImpairmentOfIntangibleAssetsExcludingGoodwill"], note=True),
    "litigation": _item(["LitigationSettlementExpense",
                         "LossContingencyLossInPeriod"], note=True),
    "disposal_gain": _item(["GainLossOnDispositionOfBusiness"], note=True),
    # AVGO 2019 年起季度净利润只标 ProfitLoss（含少数股东权益），
    # fill=只补缺不覆盖：主标签已有的期一律不动（估值管道基线稳定）。
    # 标了少数股东损益的先由 with_parent_net_income 换算成归母净利，轮不到 fill（IBKR）
    "net_income": _item(["NetIncomeLoss"],
                        fill=["ProfitLoss",
                              "NetIncomeLossAvailableToCommonStockholdersBasic"]),
    "eps_diluted": _item(["EarningsPerShareDiluted"], split=-1),
    "cfo": _item(["NetCashProvidedByUsedInOperatingActivities"], y=True),
    "capex": _item(["PaymentsToAcquirePropertyPlantAndEquipment",
                    "PaymentsToAcquirePropertyPlantAndEquipmentAndIntangibleAssets",
                    "PaymentsToAcquireProductiveAssets"], y=True),
    # 融资租赁本金偿付（0024）：DCF 终值锚的那张历史 FCF 利润率表用的是
    # CFO-capex，而融资租赁取得的设备**不进 capex**（非现金投资活动），本金
    # 偿付走筹资活动 —— 于是租得越多，FCF 看起来越好。发行人自己的口径常把它
    # 减掉：META 10-K 的 FCF 调节表就是 CFO - capex - 本项，2025 年差 2,524M
    # = 1.25pp FCF 率。取来只做对照不改口径（同 other_income_crosscheck）。
    # 老准则期（ASC 842 前）标 RepaymentsOfLongTermCapitalLeaseObligations。
    "finance_lease_principal": _item(
        ["FinanceLeasePrincipalPayments",
         "RepaymentsOfLongTermCapitalLeaseObligations"], y=True),
    # 融资租赁负债（时点）：只给图表端分辨「本金没单独标」和「根本没有融资租赁」。
    # 2026-10-23 实测 46 只：AAPL/MCD/T/DLR/AVGO 资产负债表上有这项负债，本金偿付
    # 却没单独打标签——缺标签不等于没有，不能当 0 扣。总额排第一；只标流动/非流动
    # 两半的期由 _lease_halves 相加（WMT 的 10-Q 就是，2026-10-31：5,939M + 893M）
    "finance_lease_liability": _item(
        ["FinanceLeaseLiability", "FinanceLeaseLiabilityNoncurrent",
         "FinanceLeaseLiabilityCurrent", "CapitalLeaseObligations",
         "CapitalLeaseObligationsNoncurrent", "CapitalLeaseObligationsCurrent"],
        i=True),
    # 股东回报与股权激励（图表端；现金流量表科目，10-Q 为累计口径）
    "buyback": _item(["PaymentsForRepurchaseOfCommonStock"], y=True),
    # PaymentsOfOrdinaryDividends 走 fill（只补缺不覆盖）：PFE **只**用这个标签，
    # 主列表两个全空 -> 分红整列为 None；GOOGL 2026-06-30 也只出现在它下面
    # （此前的期用 PaymentsOfDividends），不补就缺最新一季。
    # 不进主列表的原因：它与 PaymentsOfDividends/...CommonStock 在少数重叠期
    # 口径不同（普通股 vs 含优先股，MO 2007 两者差 2 倍），平级合并会让
    # "同期取 filed 最新"在两个口径间随机跳；fill 保证已有值的期一律不动。
    "dividends": _item(["PaymentsOfDividends", "PaymentsOfDividendsCommonStock"],
                       y=True, fill=["PaymentsOfOrdinaryDividends"]),
    # 股权激励（现金流量表加回项）：卖方 non-GAAP EPS 多半是剔了 SBC 的口径，
    # 而 SBC 是真实成本（稀释已体现在稀释股数里，费用还被剔一次）。取来供判断层
    # 做「SBC 调整后 PE」对照——AMZN/META 这类占净利两位数百分比。后两个是附注里的
    # 分配口径，只补缺：HON 把它们标成负数，单季值又先于主标签的累计差分被取用，
    # 平级合并时 TTM 成了 −17M（现金流量表是 +263M）
    "sbc": _item(["ShareBasedCompensation"], y=True,
                 fill=["AllocatedShareBasedCompensationExpense",
                       "ShareBasedCompensationArrangementByShareBasedPaymentAwardCompensationCost"]),
    # 无形资产摊销（0030）：SOTP 腿「摊销加回」诊断用——分部可比倍数多按摊销前
    # 利润报，op1 却是摊销后。IBM 在现金流量表按 YTD 申报（10-Q 累计），走 ytd_flow
    "amortization": _item(["AmortizationOfIntangibleAssets"], y=True),
    "cash": _item(["CashAndCashEquivalentsAtCarryingValue"], i=True),
    "st_securities": _item(["MarketableSecuritiesCurrent", "ShortTermInvestments",
                            "AvailableForSaleSecuritiesDebtSecuritiesCurrent"],
                           i=True),
    # 长期有价证券：AAPL 这类公司大头在这里，漏掉会把净现金算成净负债
    "lt_securities": _item(["MarketableSecuritiesNoncurrent",
                            "AvailableForSaleSecuritiesDebtSecuritiesNoncurrent",
                            "LongTermInvestments"], i=True),
    "lt_debt": _item(["LongTermDebtNoncurrent", "LongTermDebt"], i=True),
    # 短期债务两个口径分开给（相互不可加总合并），判断层参考后以 10-Q 原文为准
    "current_debt": _item(["DebtCurrent", "LongTermDebtCurrent"], i=True),
    "commercial_paper": _item(["CommercialPaper"], i=True),
    # ---- P/TBV 法（financials 模式）用的净资产口径。standard 模式一并取：
    # 多几个 key 不影响既有消费方，缺了则银行票整条 P/TBV 腿算不出 ----
    # 含少数股东的权益只补没有归母权益的期：两个标签同一期都报，平级合并会逐期跳口径
    # （VIRT 2026-06-30 归母 1,868M、合并 2,325M），和 pe_band.EQ_TAGS / EQ_FILL 同一规则
    "equity": _item(["StockholdersEquity"], i=True,
                    fill=["StockholdersEquityIncludingPortionAttributableToNoncontrollingInterest"]),
    "goodwill": _item(["Goodwill"], i=True),
    "intangibles": _item(["IntangibleAssetsNetExcludingGoodwill",
                          "FiniteLivedIntangibleAssetsNet"], i=True),
    # 优先股：在股东权益里、但不归普通股股东，有形账面值要减掉。各行标签不同（JPM 用第三个）。
    # 和 pe_band.PREF_TAGS 一致（同一测试钉住）
    "preferred_equity": _item(["PreferredStockValue", "PreferredStockValueOutstanding",
                               "PreferredStockIncludingAdditionalPaidInCapitalNetOfDiscount",
                               "PreferredStockIncludingAdditionalPaidInCapital"], i=True),
    # 归普通股的净利：和净利的差 = 优先股股息加上参与分配的那点，稀释 EPS 用的就是它
    "net_income_common": _item(["NetIncomeLossAvailableToCommonStockholdersBasic"]),
    # 时点流通股 = 每股 TBV 的正确分母。TBV 是时点存量，除以当季**加权平均**稀释
    # 股数等于拿流量均值配存量——增发季（SOFI 型一次性摊薄）加权数≈期末股数的
    # 一半，每股 TBV 会被高估近一倍。P/TBV 历史带自 0058 起已改用时点股数
    # （pe_band.ptbv_band），引擎当前点必须同源，否则「当前倍数 vs 历史锚」是两个口径。
    "shares_outstanding": _item(["CommonStockSharesOutstanding"], i=True),
    # ---- 以下为图表端专用口径。基线 key（上面的）候选列表一律不改动：
    # 它们喂给估值判断层，变了会静默改变已有输出 ----
    # NVDA 2026 起改用 DebtSecurities* 标签；单独给出、由图表端按期回填
    "debt_securities_st": _item(["DebtSecuritiesCurrent"], i=True),
    "debt_securities_lt": _item(["DebtSecuritiesNoncurrent"], i=True),
    # 债务四个不可混加的口径分开给，总债务的组合规则在图表端：
    # LongTermDebt(总口径) 含当期到期部分，不能与 DebtCurrent 直接相加；
    # KO 2024 起只标 LongTermDebtAndCapitalLeaseObligations
    "lt_debt_noncurrent": _item(["LongTermDebtNoncurrent",
                                 "LongTermDebtAndCapitalLeaseObligations"], i=True),
    "lt_debt_total": _item(["LongTermDebt"], i=True),
    "lt_debt_current": _item(["LongTermDebtCurrent",
                              "LongTermDebtAndCapitalLeaseObligationsCurrent"],
                             i=True),
    "debt_current": _item(["DebtCurrent"], i=True),
    "st_borrowings": _item(["ShortTermBorrowings", "OtherShortTermBorrowings"],
                           i=True),
    # NVDA 2026 起把「有价证券」拆成 债券+股票 两行，只跟债券腿会把
    # 投资组合画成缩水（实际 +18B）
    "equity_securities_st": _item(["EquitySecuritiesFvNi"], i=True),
    # SOFI 这类无分类资产负债表的银行把投资证券整行标成 OtherInvestments；
    # 该标签太泛，只在所有分类证券标签全空时才启用（服务端把关）
    "securities_unclassified": _item(["OtherInvestments"], i=True),
    # 保险公司的债券组合常只标 AFS 总口径（MET ~$316B），图表端按覆盖度选源
    "afs_securities_total": _item(["AvailableForSaleSecuritiesDebtSecurities"],
                                  i=True),
    # 战略持股的上限核对（0033，engine.holdings_xbrl_cap）：只当上限用，不进净现金、
    # 不喂判断层的净现金口径。非上市股权（计量替代法账面值）是 AMZN 的 Anthropic 优先股
    # 所在科目；几个科目之间可能互相包含，加总只会让上限更松
    "inv_nonmarketable_equity": _item(
        ["EquitySecuritiesWithoutReadilyDeterminableFairValueAmount"], i=True),
    "inv_equity_method": _item(["EquityMethodInvestments"], i=True),
    "inv_long_term": _item(["LongTermInvestments"], i=True),
    "inv_other_long_term": _item(["OtherLongTermInvestments"], i=True),
    # 计量替代法的累计调整（0034）：成本 ≈ 账面值 − 累计上调 + 累计下调/减值。判断层据此给
    # strategic_holdings 的 cost_basis_musd——没给成本时引擎按全额计税，GOOG 124.3B 实测
    # 因此多扣了约 10B（原文「Total initial cost」47,642M，正好等于这三项推出来的数）
    "inv_nonmarketable_up_cum": _item(
        ["EquitySecuritiesWithoutReadilyDeterminableFairValueUpwardPriceAdjustmentCumulativeAmount"],
        i=True),
    "inv_nonmarketable_down_cum": _item(
        ["EquitySecuritiesWithoutReadilyDeterminableFairValueDownwardPriceAdjustmentCumulativeAmount"],
        i=True),
    "inv_nonmarketable_impair_cum": _item(
        ["EquitySecuritiesWithoutReadilyDeterminableFairValueImpairmentLossCumulativeAmount"],
        i=True),
    # SOFI 2023 起资产负债表 Debt 行只标长短期合并口径；后三个覆盖
    # REIT/保险的无分类资产负债表（O $25B、MET $14.5B 曾整列 null）
    "debt_combined": _item(["DebtLongtermAndShorttermCombinedAmount",
                            "LongTermDebtAndCapitalLeaseObligationsIncludingCurrentMaturities",
                            "DebtAndCapitalLeaseObligations", "NotesPayable"],
                           i=True),
    # 在手订单（剩余履约义务 RPO）与预收款（合同负债）：只给图表用，不喂判断层。
    # 预收款四个口径分开给，整段窗口只用其中一个（financials_service._contract_liability）：
    # TSLA 的总口径标签只含一部分（3.87B，流动+非流动是 7.05B），混着补会画出假跳变；
    # COST 的会员费至今用老标签 DeferredRevenueCurrent
    "rpo": _item(["RevenueRemainingPerformanceObligation"], i=True),
    "contract_liab_total": _item(["ContractWithCustomerLiability"], i=True),
    "contract_liab_current": _item(["ContractWithCustomerLiabilityCurrent"], i=True),
    "contract_liab_noncurrent": _item(["ContractWithCustomerLiabilityNoncurrent"], i=True),
    "deferred_revenue_current": _item(["DeferredRevenueCurrent"], i=True),
    # 加权平均股本是均值不可加减：Q4=年度-前三季 会推出 -30B 的负股数
    # （原仓库就有的 bug，估值管道取序列末值时可能踩中）
    "shares_diluted": _item(["WeightedAverageNumberOfDilutedSharesOutstanding"],
                            no_q4=True, split=+1),
}

# IFRS 外国发行人（20-F）：概念名映射到与 standard 相同的输出键，下游无感知。
# Q4 = 年度 - 前三季 只对可加总的流量科目成立，其余科目 no_q4。
SPEC_IFRS = {
    "revenue": _item(["Revenue", "RevenueFromContractsWithCustomers"]),
    "op_income": _item(["ProfitLossFromOperatingActivities"]),
    # 以下七项给财务图表（2026-11-30 放开 IFRS）：TSM 的 20-F 全用这些标准概念。
    # 没有它们图表只能画营收和利润，毛利率（看台积电最要紧的数）整列空
    "cogs": _item(["CostOfSales"]),
    "gross_profit": _item(["GrossProfit"]),
    "rnd": _item(["ResearchAndDevelopmentExpense"]),
    "pretax_income": _item(["ProfitLossBeforeTax"]),
    "income_tax": _item(["IncomeTaxExpenseContinuingOperations"]),
    "buyback": _item(["PaymentsToAcquireOrRedeemEntitysShares"], no_q4=True),
    "dividends": _item(["DividendsPaidClassifiedAsFinancingActivities", "DividendsPaid"],
                       no_q4=True),
    "net_income": _item(["ProfitLossAttributableToOwnersOfParent", "ProfitLoss"]),
    "eps_diluted": _item(["DilutedEarningsLossPerShare"], no_q4=True, split=-1),
    "cfo": _item(["CashFlowsFromUsedInOperatingActivities"], no_q4=True),
    "capex": _item(["PurchaseOfPropertyPlantAndEquipmentClassifiedAsInvestingActivities",
                    "PurchaseOfPropertyPlantAndEquipment",
                    "PurchaseOfPropertyPlantAndEquipmentIntangibleAssetsOtherThanGoodwillInvestmentPropertyAndOtherNoncurrentAssets"],
                   no_q4=True),
    "cash": _item(["CashAndCashEquivalents"], i=True),
    "lt_debt": _item(["NoncurrentBorrowings", "LongtermBorrowings"], i=True),
    "current_debt": _item(["CurrentBorrowings", "ShorttermBorrowings"], i=True),
    "equity": _item(["EquityAttributableToOwnersOfParent"], i=True, fill=["Equity"]),
    # 战略持股上限核对（0033）：IFRS 只有权益法这一项有稳定的标准概念
    "inv_equity_method": _item(["InvestmentsAccountedForUsingEquityMethod"], i=True),
    "shares_diluted": _item(["AdjustedWeightedAverageShares", "WeightedAverageShares"],
                            no_q4=True, split=+1),
}

# 兼容视图：估值管道、图表服务与测试引用的旧接口，全部由 SPEC 推导
TAGS = {k: v["tags"] for k, v in SPEC.items()}
INSTANT = {k for k, v in SPEC.items() if v["instant"]}
FILL_TAGS = {k: v["fill"] for k, v in SPEC.items() if v["fill"]}
OVERRIDE_TAGS = {k: v["override"] for k, v in SPEC.items() if v["override"]}
YTD_FLOW = {k for k, v in SPEC.items() if v["ytd_flow"]}

USD_UNITS = ("USD", "USD/shares", "shares")


class FactsError(ValueError):
    """取数失败（代码不存在 / 无可用税则数据等），信息可直接展示给用户。
    transient=True 表示上游瞬态错误（限速/维护），应映射 5xx 而非「没有数据」。"""

    def __init__(self, msg: str, transient: bool = False):
        self.transient = transient
        super().__init__(msg)


def _headers(email: str) -> dict:
    return {"User-Agent": f"sec-filing-downloader valuation ({email})"}


def resolve_cik(ticker: str, headers: dict) -> int:
    sec_rate.wait()
    r = httpx.get("https://www.sec.gov/files/company_tickers.json",
                  headers=headers, timeout=60)
    if r.status_code != 200:
        raise FactsError(f"SEC 代码表接口返回 {r.status_code}", transient=True)
    mapping = r.json()
    for v in mapping.values():
        if v["ticker"].upper() == ticker:
            return int(v["cik_str"])
    # 与「接口失败」严格分开（0020，DRAM 实测被读成取数问题）：映射本身取到了，
    # 只是没有这个代码——退市/改名/不申报 companyfacts 的 ETF 三类都长这样
    raise FactsError(
        f"SEC ticker 映射已取得（{len(mapping):,} 个代码）但无 {ticker}——"
        "可能已退市/改名，或是不进 ticker 映射的 ETF/基金/信托；"
        "若已知 CIK，可用 build_facts(ticker, email, cik=...) 绕过映射重试")


_is_proxy = is_proxy      # 委托书的行不是财报，判据和理由见 xbrl_basis


def pick(facts: dict, tag_names, kind, prefer_max=False, units=USD_UNITS, fx=1.0):
    """多候选 tag 合并：同期取 filed 最新值。只要值；要连 filed 日一起用 pick_rows。"""
    return {k: v["val"] for k, v in
            pick_rows(facts, tag_names, kind, prefer_max, units, fx).items()}


def pick_rows(facts: dict, tag_names, kind, prefer_max=False, units=USD_UNITS, fx=1.0):
    """多候选 tag 合并：同期取 filed 最新值，返回 {期: {"val", "filed"}}。

    prefer_max（仅营收使用）：同期同 filed 日打平时取较大者——总营收 tag 与其
    分项 tag（合同收入）可能同时申报（CRCL：Revenues $2,747M vs
    RevenueFromContractWithCustomer $110M），总营收 ⊇ 分项，取小值是静默错误。
    units/fx：非美元申报时按申报货币取单位并按现汇折算（股数不折算）。
    委托书的行不取（见 _is_proxy）。"""
    rows = {}
    for tag in tag_names:
        if tag not in facts:
            continue
        tag_units = facts[tag]["units"]
        unit = next((u for u in units if u in tag_units), None)
        if unit is None:
            continue
        scale = 1.0 if unit == "shares" else fx
        for f in tag_units[unit]:
            if _is_proxy(f.get("form") or ""):
                continue
            end, start = f.get("end"), f.get("start")
            if kind == "instant":
                if start is not None:
                    continue
                key = end
            else:
                if start is None:
                    continue
                if kind == "annual" and not 350 <= days_between(start, end) <= 380:
                    continue
                if kind == "quarterly" and not is_quarter(start, end):
                    continue
                key = (start, end) if kind == "ytd" else end
            filed = f.get("filed", "")
            val = f["val"] * scale
            if (key not in rows or filed > rows[key]["filed"]
                    or (prefer_max and filed == rows[key]["filed"]
                        and val > rows[key]["val"])):
                rows[key] = {"val": val, "filed": filed}
    return dict(sorted(rows.items()))


def quarterly_from_ytd(facts: dict, tag_names, units=USD_UNITS, fx=1.0) -> dict:
    """现金流科目的离散季度值：同一财年里相邻两期累计数相减（见 solve_quarters）。
    年度数与 YTD 同一个起点，所以 Q4 = FY - 前三季 YTD 也在里面。"""
    return {k: v["val"] for k, v in solved_quarters(facts, tag_names, units, fx).items()}


def _ttm_from_ytd(annual: dict, ytd: dict, fy_end="") -> dict | None:
    """最新年度 + 本财年 YTD − 上年同期 YTD。annual、ytd 是带 filed 的行；用到的行放在 "rows" 里，
    调用方据此核对口径。"""
    if not annual:
        return None
    a_end = max(annual)
    # AMZN 类公司按季直接申报 twelve-months-ended：该期间会通过「年度」过滤器并把
    # a_end 顶到最新季度末——此时 a_val 本身就是真实 TTM（原版在这里因找不到
    # 「财年后的 YTD」返回 None，导致 engine KeyError: cfo）
    direct_ttm = bool(fy_end) and a_end > fy_end
    base = {"value": annual[a_end]["val"], "end": a_end, "rows": [annual[a_end]]}
    cur = [k for k in ytd if 0 <= days_between(a_end, k[0]) <= 8 and k[1] > a_end]
    # 刚发完年报、尚无本财年 YTD 时，TTM 恰好等于最新年度
    if not cur:
        return {**base, "note": f"公司直接申报的 TTM（twelve months ended {a_end}）" if direct_ttm
                else f"= FY({a_end})（尚无本财年 YTD）"}
    s, e = max(cur, key=lambda k: k[1])
    span = days_between(s, e)
    prior = [k for k in ytd if abs(days_between(k[1], e) - 364) <= 10
             and abs(days_between(*k) - span) <= 10]
    if not prior:
        return {**base, "note": f"公司直接申报的 TTM（twelve months ended {a_end}）" if direct_ttm
                else f"= FY({a_end})（缺上年同期 YTD，退回最新年度口径）"}
    now, ago = ytd[(s, e)], ytd[prior[0]]
    return {"value": base["value"] + now["val"] - ago["val"], "end": e,
            "note": f"FY({a_end}) + YTD至{e} - 上年同期YTD", "rows": [annual[a_end], now, ago]}


def ttm_via_ytd(facts: dict, tag_names, annual, fy_end="", units=USD_UNITS, fx=1.0):
    r = _ttm_from_ytd({k: {"val": v, "filed": ""} for k, v in annual.items()},
                      pick_rows(facts, tag_names, "ytd", units=units, fx=fx), fy_end)
    return r and {k: v for k, v in r.items() if k != "rows"}


# --------------------------------------------------------------------------
# 拆股口径
# --------------------------------------------------------------------------
# 「同期取 filed 最新值」对每股科目和股数不够：拆股后的申报只重述它自己列报的那几期
# （10-K 三年、10-Q 去年同季），更早的期间再没人提起，永远停在拆前口径。NVDA 年度 EPS
# 曾是 FY2022 3.85（拆前）紧挨着 FY2023 0.17（拆后）；25 家实测里拆过股的 15 家全中。
#
# 拆股信息从申报自己身上取，不另找数据源：同一期在先后两份申报里的加权稀释股数
# 差了一个拆股量级的倍数，就是这两份申报之间拆过股。会计准则（ASC 260 / IAS 33）要求
# 拆股后发出的报告对所有列报期间追溯重述，而每份定期报告都带上年同期的比较数——
# 所以**拆股后的第一份定期报告一定会重述某个以前报过的期间**，它的 filed 日就是
# 口径分界：某一期的最新 filed 早于这一天，它就还是拆前口径。
SPLIT_MIN = 1.2      # 比值超过它（或小于它的倒数）才算拆股 / 合股量级
SPLIT_MAX = 200.0    # 再大是量纲错（漏标千 / 百万），那归 _fix_share_scale 管
_NICE_RATIOS = sorted({float(n) for n in range(2, 101)} | {1.25, 1.5, 2.5})


def _split_like(r: float) -> bool:
    return SPLIT_MIN <= r <= SPLIT_MAX or 1 / SPLIT_MAX <= r <= 1 / SPLIT_MIN


def _snap_ratio(r: float, tol: float) -> float | None:
    """贴到最近的「整」拆股比例（2:1、3:2、1:8 …），贴不上返回 None。"""
    mag = r if r >= 1 else 1 / r
    best = min(_NICE_RATIOS, key=lambda n: abs(n / mag - 1))
    if abs(best / mag - 1) > tol:
        return None
    return best if r >= 1 else 1 / best


# 找拆股比例用的股数概念，按这个顺序取：基本股数最干净 —— 稀释股数会因为会计口径变化
# 被额外重述（DXCM 2022 年 1 拆 4，同时改用新的可转债稀释算法，稀释股数重述了 4.29 倍，
# 基本股数正好 4.00 倍）。亏损期公司只报「基本和稀释」合一的那个概念，转盈利后改报两个，
# 比较数也跟着换概念（PANW 2022），所以三个概念要放在一起、按期间对齐
_SPLIT_SHARE_TAGS = ("WeightedAverageNumberOfSharesOutstandingBasic",
                     "WeightedAverageNumberOfShareOutstandingBasicAndDiluted",
                     "WeightedAverageShares")


def _restatement_ratios(facts: dict, tags, unit_ok, per_share: bool, min_abs: float):
    """同一期在相邻两份申报里的值之比 -> [(旧申报 filed, 新申报 filed, 比值)]。

    tags 有先后：同一期、同一份申报里几个概念都有值时取排在前面的。
    比值一律按「股数变成原来的几倍」的方向给：股数是 新/旧，每股科目是 旧/新。"""
    periods: dict = {}
    for rank, tag in enumerate(tags):
        for unit, rows in ((facts.get(tag) or {}).get("units") or {}).items():
            if not unit_ok(unit):
                continue
            for f in rows:
                if (f.get("start") is None or not f.get("filed") or not f.get("val")
                        or _is_proxy(f.get("form") or "")):
                    continue
                by_filed = periods.setdefault((unit, f["start"], f["end"]), {})
                if f["filed"] not in by_filed or rank < by_filed[f["filed"]][0]:
                    by_filed[f["filed"]] = (rank, f["val"])
    out = []
    for by_filed in periods.values():
        seq = sorted((filed, v) for filed, (_rank, v) in by_filed.items())
        for (f0, v0), (f1, v1) in zip(seq, seq[1:]):
            if v0 * v1 <= 0 or min(abs(v0), abs(v1)) < min_abs:
                continue
            r = v0 / v1 if per_share else v1 / v0
            if 1 / SPLIT_MAX <= r <= SPLIT_MAX:
                out.append((f0, f1, r))
    return out


def _share_filing_dates(facts: dict, tags) -> list:
    return sorted({f["filed"] for tag in tags
                   for rows in ((facts.get(tag) or {}).get("units") or {}).values()
                   for f in rows if f.get("filed") and f.get("start") is not None})


def detect_splits(facts: dict, spec=None) -> list[dict]:
    """从重述痕迹里找出拆股 / 合股：[{"filed": 口径分界日, "ratio": 股数变成几倍,
    "support": 佐证的期数, "source": "shares" | "eps"}]，按分界日升序。纯函数。

    先看加权股数（重述是精确的倍数），再看稀释 EPS（两位小数，比值有舍入噪声，
    只用来佐证，或在没有股数的发行人身上补位 —— GOOGL 双类股的股数带维度，
    companyfacts 里 2019–2022 年没有）。逐条证据处理、新口径申报日早的在前：

      - 这条证据跨过的已知拆股，比例连乘起来正好解释它 → 佐证 +1
      - 解释不了、它跨过的区间里又没有已知拆股 → 新发现一次，分界日 = 新口径申报日
        （按日期排过序，所以是第一份出现新口径的申报）
      - 解释不了、区间里已有拆股 → 丢掉。这是隔了很多年才再次列报的期间碰上别的
        重述，硬解成一次拆股会把夹在中间的期间乘两遍

    留下的条件（宁可漏、不可错 —— 漏了只是维持原样）：
      - 比例是整的（2:1、3:2、1:8 …，误差 2% 内）且佐证 ≥2 期。并购换股、SPAC 合并
        也会追溯重述股数，但比例不整（SIRI 2024 是 0.0931），那不是这里要处理的
      - 只有 EPS 证据的，还要求分界日前两年内这家公司没报过任何加权股数。报了股数而
        股数没变，那 EPS 的变化就不是拆股：富国银行 2021 年改会计政策，2020 年各季
        EPS 重述了约 1.5 倍，股数一股没变"""
    spec = SPEC if spec is None else spec
    share_tags = list(dict.fromkeys(_SPLIT_SHARE_TAGS + tuple(spec["shares_diluted"]["tags"])))
    sh = _restatement_ratios(facts, share_tags, lambda u: u == "shares", False, 1.0)
    # EPS 太小时舍入误差盖过比例：0.82 → 0.08 算出来是 10.25，0.02 → 0.00 没法算
    eps = _restatement_ratios(facts, spec["eps_diluted"]["tags"],
                              lambda u: u.endswith("/shares"), True, 0.1)
    events: list[dict] = []
    for source, items, tol in (("shares", sh, 0.03), ("eps", eps, 0.12)):
        for old, new, ratio in sorted(items, key=lambda x: (x[1], x[0])):
            inside = [e for e in events if old < e["filed"] <= new]
            known = 1.0
            for e in inside:
                known *= e["ratio"]
            resid = ratio / known
            if abs(resid - 1) <= tol:
                for e in inside:
                    e["support"] += 1
                    if e["source"] == source:          # 同一来源的比值才放一起取中位数
                        e["seen"].append(ratio / (known / e["ratio"]))
            elif not inside and _split_like(resid):
                events.append({"filed": new, "ratio": resid, "support": 1,
                               "source": source, "seen": [resid]})
    share_dates = _share_filing_dates(facts, share_tags)
    out = []
    for e in sorted(events, key=lambda e: e["filed"]):
        seen = sorted(e.pop("seen"))
        snapped = _snap_ratio(seen[len(seen) // 2], 0.02 if e["source"] == "shares" else 0.06)
        if snapped is None or e["support"] < 2:
            continue
        if e["source"] == "eps":
            since = (date.fromisoformat(e["filed"]) - timedelta(days=730)).isoformat()
            if any(since <= d < e["filed"] for d in share_dates):
                continue
        e["ratio"] = snapped
        out.append(e)
    return out


def _to_latest_basis(rows: dict, splits, direction: int) -> list:
    """把还停在拆前口径的期间换算到最新口径，返回换算过的期。

    一期的最新 filed 早于某次拆股的分界日，它就没被那次拆股重述过；早于两次就吃两个比例。"""
    touched = []
    for key, row in rows.items():
        factor = 1.0
        for e in splits:
            if row["filed"] and row["filed"] < e["filed"]:
                factor *= e["ratio"]
        if factor != 1.0:
            row["val"] = row["val"] * factor if direction > 0 else row["val"] / factor
            touched.append(key)
    return touched


def _lease_halves(facts: dict, units=USD_UNITS, fx=1.0) -> dict:
    """没标融资租赁负债总额、但流动和非流动两半都标了的期 -> {期末: 两半之和}。"""
    out = {}
    for total, *halves in (("CapitalLeaseObligations", "CapitalLeaseObligationsNoncurrent",
                            "CapitalLeaseObligationsCurrent"),
                           ("FinanceLeaseLiability", "FinanceLeaseLiabilityNoncurrent",
                            "FinanceLeaseLiabilityCurrent")):
        whole = pick(facts, [total], "instant", units=units, fx=fx)
        a, b = (pick(facts, [t], "instant", units=units, fx=fx) for t in halves)
        out |= whole | {k: a[k] + b[k] for k in a.keys() & b.keys() - whole.keys()}
    return out


def _merge_view(facts: dict, name: str, item: dict, units, fx, splits, split_log,
                bank: bool, parts=None) -> dict:
    """把一个科目的候选标签合并成一套数：{"annual", "quarterly", "q4", "ytd"}，每组都是
    {期: {"val", "filed"}}（ytd 的键是 (起, 止)）。另有 "group"：年度和季度各期来自第几个
    标签组，用来判断相减的几个数是不是同一个标签。

    主标签同期取 filed 最新 → fill 只补缺 → override 覆盖 → 营收的特殊规则。季度没有单独报的，
    用同一个标签的累计数相减补上；这样补出来的第四季单放在 q4 里，只在「年度 − 前三季」做不了时
    才用。parts 是按口径切开的几份 facts（新的在前），相减只在每一份里做；没换过口径就是整份。"""
    pm = name == "revenue"
    parts = parts or [facts]

    def solved(tag_names, prefer_max=False):
        rows: dict = {}
        for part in parts:
            got = solved_quarters(part, tag_names, units, fx, prefer_max)
            if item["ytd_flow"]:
                got = {**solve_quarters(versions(part, tag_names, units, fx, prefer_max)), **got}
            for k, v in got.items():
                rows.setdefault(k, v)
        return rows

    def get(tag_names, kind):
        rows = pick_rows(facts, tag_names, kind, pm, units, fx)
        if splits and item["split"] and kind != "ytd":
            touched = _to_latest_basis(rows, splits, item["split"])
            if touched and split_log is not None:
                split_log.setdefault(f"{name}_{kind}", set()).update(touched)
        return rows

    # (标签组, 是否覆盖)。同一组里单独报的季度优先于累计数补的；上一组补出来的又优先于下一组
    # 单独报的：现金流科目的 10-Q 只有累计口径，先补齐主标签，再轮到回退标签。
    # 补数**绝不跨组相减**：主列表与回退标签口径可能不同（普通股 vs 含优先股）。GOOGL
    # 2026-06-30 的分红 H1 只在 OrdinaryDividends 下、Q1 只在 PaymentsOfDividends 下，
    # 故意不补 —— 宁可缺一期，不要一个看起来合理的错数。组内先各标签自己减；现金流科目的
    # 主列表是同义标签，再允许合并后相减（SOFI 2026Q3 的 capex 换了标签，前两季在旧标签下）
    groups = [(item["tags"], False)] + [([t], False) for t in item["fill"]] \
        + [([t], True) for t in item["override"]]
    out: dict = {"annual": {}, "quarterly": {}, "q4": {}, "ytd": {}}
    by_override: dict = {"annual": set(), "quarterly": set(), "ytd": set()}
    group: dict = {"annual": {}, "quarterly": {}, "ytd": {}}
    reported = set()                       # 单独报过的季度

    def put(kind, rows, over, n):
        for k, v in rows.items():
            if over or k not in out[kind]:
                out[kind][k] = v
                group[kind][k] = n
            if over:
                by_override[kind].add(k)

    for n, (tag_names, over) in enumerate(groups):
        for kind in ("annual", "ytd"):
            put(kind, get(tag_names, kind), over, n)
        q = get(tag_names, "quarterly")
        reported |= q.keys()
        extra = {} if item["no_q4"] or item["split"] else solved(tag_names, pm)
        if item["note"]:
            extra = {k: v for k, v in extra.items() if k in out["annual"]}
        put("quarterly", {**extra, **q}, over, n)
    if pm:
        cache: dict = {}

        def one(tag, kind):
            if (tag, kind) not in cache:
                rows = pick_rows(facts, [tag], kind, units=units, fx=fx)
                if kind == "quarterly":
                    reported.update(rows)
                    rows = {**solved([tag]), **rows}
                cache[tag, kind] = rows
            return cache[tag, kind]

        kinds = ("annual", "quarterly", "ytd")
        gross_net = gross_net_pairs(one, kinds)
        for kind in kinds:
            revenue_rules(one, out[kind], kind, by_override[kind], gross_net, bank)
    if not item["ytd_flow"]:
        for k in [k for k in out["quarterly"] if k in out["annual"] and k not in reported]:
            out["q4"][k] = out["quarterly"].pop(k)
    return {**out, "group": group}


def _build_item(facts: dict, name: str, spec=None, units=USD_UNITS, fx=1.0, splits=None,
                split_log=None, bank=False, hints=()) -> dict:
    """单科目的 年度 / 季度 序列，连同口径信息：

      annual / quarterly  {期末: {"val", "filed"}}
      derived             推导出来的第四季（年度 − 前三季，或年度 − 前九个月）
      ytd                 {(起, 止): 行}，累计数；TTM 走累计差时用
      breaks              换口径的分界（见 xbrl_basis.basis_breaks），没换过是 []
      untested            营收换口径的日子里，看不出这个科目动没动的那几天

    换过口径的公司，展示的各期仍是「filed 最新」，但**相减只在同一段口径里做**：DD 2023 年的
    营收在 2026-02 重述成 6,614M，前三季没有重述、合计 9,170M，直接相减得到 −2,556M；用当年
    第一版年报的 12,068M 减才是 2,898M。新口径里四个数齐就用新的，不齐退到上一段。
    hints 是营收换口径的申报日（见 basis_breaks）。"""
    item = (SPEC if spec is None else spec)[name]
    tags = item["tags"] + item["fill"] + item["override"]
    additive = not item["no_q4"] and not item["split"]
    if additive:
        facts = without_full_year_quarters(facts, tags)
    # 证据只看主标签：JEF 的 sbc 走 ShareBasedCompensation，回退标签 2023 年改过定义，与它无关
    proof = [t for t in item["tags"] + item["override"] if t in facts] or tags
    breaks = basis_breaks(facts, proof, lambda u: u in units,
                          None if name == "revenue" else hints) if additive else []

    def merged(f, parts=None):
        return _merge_view(f, name, item, units, fx, splits, split_log, bank, parts)

    if breaks:
        every = tags + (list(REVENUE_RULE_TAGS) if name == "revenue" else [])
        parts = [filed_between(facts, dict.fromkeys(every), lo, hi) for lo, hi in eras(breaks)]
        views = [merged(part) for part in parts]
        latest = merged(facts, parts)
    else:
        latest = merged(facts)
        views = [latest]
    quarterly, derived = dict(latest["quarterly"]), set()
    for v in views:
        for k, row in v["quarterly"].items():
            quarterly.setdefault(k, row)
        if item["no_q4"]:
            continue
        for a_end, a in v["annual"].items():
            if a_end in quarterly:
                continue
            three = [k for k in v["quarterly"] if 0 < days_between(k, a_end) < 340]
            whole = {v["group"]["quarterly"].get(k) for k in three} == \
                {v["group"]["annual"].get(a_end)} and len(three) == 3
            rest = a["val"] - sum(v["quarterly"][k]["val"] for k in three)
            if item["note"] and sum(0 < days_between(k, a_end) < 340
                                    for k in latest["quarterly"]) != 3:
                continue
            # 平时用「年度 − 前三季」，四季加起来正好等于全年。前三季不齐、来自别的标签、或和同一
            # 标签的「年度 − 前九个月」对不上（年度后来重述过，前三季没有）时，用后者：
            # 那两个数是前后脚申报的
            q4 = v["q4"].get(a_end)
            if q4 and not (whole and abs(q4["val"] - rest) <= 0.01 * abs(a["val"])):
                row = q4
            elif len(three) == 3:
                row = {"val": rest, "filed": a["filed"]}
            else:
                continue
            if name == "revenue" and row["val"] <= 0:
                continue                 # 营收不会是负数：四个数还是没对上口径
            quarterly[a_end] = row
            derived.add(a_end)
    return {"annual": latest["annual"], "quarterly": dict(sorted(quarterly.items())),
            "derived": derived, "ytd": latest["ytd"], "breaks": breaks,
            "untested": untested(facts, proof, lambda u: u in units, hints) if additive else set()}


def assemble_series(facts: dict, name: str, spec=None, units=USD_UNITS,
                    fx=1.0, splits=None, split_log=None, bank=False) -> tuple[dict, dict]:
    """单科目的 (年度, 季度) 序列，只要数值。规则见 _merge_view 和 _build_item；护栏全在那两处，
    测试直接喂手写 facts。

    splits（detect_splits 的结果）：每股科目和股数在取数这一步就换算到最新拆股口径，
    必须赶在 Q4 推导之前 —— Q4 = 年度 − 前三季 要求四个数同口径。换算过哪些期记进
    split_log[科目_频率]。"""
    it = _build_item(facts, name, spec, units, fx, splits, split_log, bank)
    return ({k: v["val"] for k, v in it["annual"].items()},
            {k: v["val"] for k, v in it["quarterly"].items()})


def _share_scale_exp(val, implied, tol=1.5) -> int:
    """申报股数相对隐含股数的量纲偏差 -> 10 的幂次 e（0 = 同量纲或判不了）。

    与 pe_band.share_scale_exp 逐字同判据（tests/valuation/test_share_scale.py 钉住两处一致）：
    r = val/implied 落在 10^e×(1/tol, tol)、e 为非零的 3 的倍数。拆股口径差
    （≤40 倍）落不进任何 10^±3 的 ±50% 带，不会被误当量纲错。"""
    if not val or not implied or val <= 0 or implied <= 0:
        return 0
    r = val / implied
    e = 3 * round(math.log10(r) / 3)
    if e and 1 / tol < r / 10 ** e < tol:
        return e
    return 0


def _unscale(val, e):
    """val ÷ 10^e（同 pe_band.unscale：e<0 乘整数，免得留 718200000.0000001 的尾巴）。"""
    return val / 10 ** e if e > 0 else val * 10 ** -e


def _fix_share_scale(out: dict) -> None:
    """稀释股数量纲校正（原地）：逐期对 净利÷稀释EPS，差 10^±3/6/9 倍即除回去。

    MCD（CIK 63908）2024-02 的 10-K 起把加权稀释股数按「百万股」表内数字标成
    shares（732.3 而非 732,300,000），tag/unit 都没变。不校正时三处下游全错：
    估值管道 shares_ord = 0.0007 百万股，被 _adr_calibration 当成 1 ADR = 10^-6 股；
    图表「稀释股本」在 2023 年断崖；_guard_derived_q4_eps 的隐含 EPS 差百万倍，
    把 FY2021 起每个 Q4 EPS 都当拆股混口径删掉。
    两个证人（与 pe_band.fix_share_scale 同规则，理由见那边 docstring）：EPS 说差
    10^e，且最近一个 EPS 说没问题的期的股数量级也差 10^e，才改——只信 EPS 会在
    净利错量纲时把对的股数改错。无 EPS 可对/两证人不一致的期最后对最近一个已定论期。
    校正过的期记进 shares_diluted_rescaled，与 op_income_derived 同样留痕。

    |EPS| < 0.05 不当证人（两位小数舍入误差 >10%）——舍入发生在**申报货币**里，而
    pick 已按现汇把 EPS 折成美元，地板必须折回去判：ENIC 申报 2.1 CLP/股、折后
    $0.0021，按美元判会让弱币种发行人整条序列都没有 EPS 证人（ENIC 股数按千股入库
    69,166,557，应为 691.7 亿，因此从没被查过）。"""
    def _near(pool, k):
        d = date.fromisoformat(k)
        return min(pool, key=lambda c: abs((c[0] - d).days))[1]

    eps_floor = 0.05 * (out.get("fx_to_usd") or 1.0)
    rescaled = {}
    for suffix in ("quarterly", "annual"):
        sh = out.get("shares_diluted_" + suffix) or {}
        ni = out.get("net_income_" + suffix) or {}
        eps = out.get("eps_diluted_" + suffix) or {}
        exps = {}
        for k, v in sh.items():
            if ni.get(k) is None or not eps.get(k) or abs(eps[k]) < eps_floor:
                continue
            if ni[k] / eps[k] <= 0 or v <= 0:     # 异号/非正：对不上
                continue
            exps[k] = _share_scale_exp(v, ni[k] / eps[k])
        ok = [(date.fromisoformat(k), k) for k, e in exps.items() if not e]
        fixed = {}
        for k, e in exps.items():
            if not e:
                continue
            if ok and 3 * round(math.log10(sh[k] / sh[_near(ok, k)]) / 3) != e:
                continue                                  # 两个证人不一致
            sh[k] = _unscale(sh[k], e)
            fixed[k] = e
        settled = ok + [(date.fromisoformat(k), k) for k in fixed]
        if settled:
            done = {k for _, k in settled}
            for k, v in sh.items():
                if k in done:
                    continue
                e = _share_scale_exp(v, sh[_near(settled, k)])
                if e:
                    sh[k] = _unscale(v, e)
                    fixed[k] = e
        if fixed:
            rescaled[suffix] = dict(sorted(fixed.items()))
    if rescaled:
        out["shares_diluted_rescaled"] = rescaled


def _align_eps_to_shares(out: dict, splits) -> None:
    """申报日在拆股之后、数还是拆股之前的每股收益，换到最新口径（原地，见 split_multiple）。
    换过的期并进 split_adjusted，图表照样注明。"""
    sh_a = out.get("shares_diluted_annual") or {}
    for suffix in ("quarterly", "annual") if splits else ():
        eps, ni, sh = (out.get(f"{n}_{suffix}") or {}
                       for n in ("eps_diluted", "net_income", "shares_diluted"))
        moved = []
        for k, v in eps.items():
            shares = sh.get(k) or sh_a.get(k)          # 第四季没有单独报的股数，用全年的
            if not v or not shares or not ni.get(k):
                continue
            f = split_multiple(v / (ni[k] / shares), [e["ratio"] for e in splits if e["filed"] > k])
            if f != 1.0:
                eps[k] = v / f
                moved.append(k)
        if moved:
            log = out.setdefault("split_adjusted", {})
            log["eps_diluted_" + suffix] = sorted({*log.get("eps_diluted_" + suffix, ()), *moved})


def _guard_derived_q4_eps(out: dict, suspects=None) -> None:
    """财年末季 EPS 的拆股口径守卫（NVDA 2024-06 10:1 拆股实测）。

    companyfacts 每个季度帧来自「最后一份报告该期的申报」：拆股当年，
    早季度帧可能停在拆前口径而年度/晚季度帧已是拆后口径，
    Q4 = 年度 − 前三季 会混用两种口径相减——NVDA Q4 FY24 推导出
    −0.25（真实 +0.49：1.19 − (0.82拆前 + 0.25 + 0.37)）。

    EPS 本就不满足「年度=四季相加」（加权股本逐季变化），推导值只是
    近似——必须经 净利 ÷ 年度稀释股本 的隐含 EPS 交叉核对：符号翻转
    或相对偏差超 35%（绝对差 5 美分以内豁免，容纳银行优先股股利等
    口径差）即置空。宁缺勿错：图表缺一根柱诚实，画一根错柱有毒。

    suspects：只核对这些期（推导出来的，和拆股之前申报、可能没换算的）；None = 财年末季
    全查。公司自己申报的第四季不该拿全年股数去否定：TKO 2025Q4 报 −0.08、当年 IPO 的公司
    全年加权股数只有第四季的一半，都曾被删。"""
    eps_q = out.get("eps_diluted_quarterly") or {}
    eps_a = out.get("eps_diluted_annual") or {}
    ni_q = out.get("net_income_quarterly") or {}
    sh_a = out.get("shares_diluted_annual") or {}
    for end in [e for e in eps_q if e in eps_a and (suspects is None or e in suspects)]:
        ni, sh, eps = ni_q.get(end), sh_a.get(end), eps_q[end]
        if ni is None or not sh:
            continue
        implied = ni / sh
        if abs(eps - implied) <= 0.05:
            continue
        if eps * implied < 0 or \
                abs(eps - implied) > 0.35 * max(abs(implied), abs(eps)):
            del eps_q[end]


def _newest_end(facts: dict, tag: str) -> str:
    if tag not in facts:
        return ""
    return max((f.get("end", "") for u in facts[tag]["units"].values() for f in u),
               default="")


def _companyfacts(ticker: str, cik: int, headers: dict) -> dict:
    """缺可用税则时重试一次排除偶发坏响应，再由调用方区分真实原因报错。
    companyfacts 落后于最新年报时并入那份年报自带的 XBRL（见 filing_xbrl：SEC 从
    2026-04-09 起不收录 IFRS 20-F，TSM 停在 FY2024）。测试替换整个函数，不会联网补数。"""
    resp: dict = {}
    for attempt in range(2):
        sec_rate.wait()
        r = httpx.get(f"https://data.sec.gov/api/xbrl/companyfacts/CIK{cik:010d}.json",
                      headers=headers, timeout=90)
        if r.status_code == 404:
            raise FactsError(f"SEC 没有 {ticker} 的 XBRL companyfacts 数据")
        if r.status_code != 200:
            raise FactsError(f"SEC companyfacts 接口返回 {r.status_code}（稍后重试）",
                             transient=True)
        resp = r.json()
        if "us-gaap" in resp["facts"] or "ifrs-full" in resp["facts"]:
            break
        if attempt == 0:
            time.sleep(2)
    return filing_xbrl.supplement(resp, cik, headers)


# 信托/基金类实体名 token：GLD（SPDR GOLD TRUST）实测——商品信托无损益表 XBRL，
# 旧报错只有一句「重组旧 CIK」假设，把真实原因整个盖掉。名字就在 companyfacts
# payload 里，不为 SIC 多打一次 submissions 接口
_FUND_NAME_TOKENS = ("TRUST", "FUND", "ETF")


def _no_revenue_reason(resp: dict, ticker: str, cik: int) -> str:
    """companyfacts 里找不到任何营收概念时的分类报错（0020）。纯函数可单测。

    三种形态分开说，原因按可能性排序——单一的「重组旧 CIK」假设在实测里
    4/6 个失败被带偏：①实体名含 TRUST/FUND/ETF 直接定性；②taxonomy 整体
    缺席；③taxonomy 在但营收概念探测全空（探测过的 tag 列出来，可核对）。"""
    name = str(resp.get("entityName") or "?")
    head = f"{ticker}（CIK {cik}，{name}）"
    words = set(name.upper().replace(",", " ").replace(".", " ").split())
    if words & set(_FUND_NAME_TOKENS):
        return (head + " 实体名含 TRUST/FUND/ETF——商品信托/基金类发行人无经营营收"
                "（申报不含损益表 XBRL），不适配本估值框架；其价格跟踪标的资产，"
                "请按资产本身分析")
    present = [t for t in ("us-gaap", "ifrs-full") if t in (resp.get("facts") or {})]
    if not present:
        return (head + " 无 us-gaap/ifrs-full taxonomy。按可能性排序：①基金/信托类"
                "载体不申报财务报表 XBRL；②ticker 映射指向重组后的新实体，历史财务"
                "留在旧 CIK 下——可在 https://www.sec.gov/cgi-bin/browse-edgar "
                "按公司名搜旧实体确认")
    probed = (SPEC["revenue"]["tags"] + SPEC["revenue"]["override"]
              + SPEC_IFRS["revenue"]["tags"])
    return (head + f" 有 {'/'.join(present)} taxonomy 但无营收概念"
            f"（探测了这些 tag：{', '.join(probed)}）。按可能性排序：①信托/基金/"
            "持牌载体无经营营收；②重组后的新实体，历史财务留在旧 CIK 下"
            "（EDGAR 按公司名搜旧实体确认）")


def _pick_taxonomy(resp: dict, ticker: str, cik: int) -> tuple[dict, str]:
    """税则按「谁的营收数据更新」选择：SONY/TM 等公司中途从 US GAAP 切到
    IFRS，companyfacts 里两个税则并存，无脑取 us-gaap 会拿到停更多年的旧数据。"""
    all_facts = resp["facts"]

    def newest(tax, tags):
        if tax not in all_facts:
            return ""
        g = all_facts[tax]
        return max((f.get("end", "") for t in tags if t in g
                    for u in g[t]["units"].values() for f in u), default="")

    gaap = newest("us-gaap", SPEC["revenue"]["tags"] + SPEC["revenue"]["override"])
    ifrs = newest("ifrs-full", SPEC_IFRS["revenue"]["tags"])
    if gaap and gaap >= ifrs:
        return all_facts["us-gaap"], "us-gaap"
    if ifrs:
        return all_facts["ifrs-full"], "ifrs-full"
    raise FactsError(_no_revenue_reason(resp, ticker, cik))


# 券商类经营收入标签——broker 签名的形态证据（0021）。companyfacts 里没有 SIC，
# 不为分类多打一次 submissions 接口：这些标签在经营性公司几乎不出现，且签名还
# 叠加「营业利润缺席/停报」硬条件，误路由面被压到极窄
_BROKER_TAGS = ("InterestAndDividendIncomeOperating",
                "BrokerageCommissionsRevenue",
                "InterestIncomeExpenseNet")


def _detect_mode(facts: dict, taxonomy: str) -> tuple[str, dict]:
    """发行人模式检测：银行/券商申报 RevenuesNetOfInterestExpense、不报
    （或早已停报）营业利润。us-gaap 两种模式共用同一份 SPEC——银行口径由
    revenue 的 override 与 equity/goodwill/intangibles 时点科目覆盖，mode
    只决定核心损益科目、Rule of 40 与现金流 TTM 是否适用。"""
    if taxonomy != "us-gaap":
        return "standard", SPEC_IFRS
    rn_end = _newest_end(facts, "RevenuesNetOfInterestExpense")
    op_end = _newest_end(facts, "OperatingIncomeLoss")
    if rn_end and (not op_end or
                   (date.fromisoformat(rn_end) - date.fromisoformat(op_end)).days > 400):
        return "financials", SPEC
    # 券商签名（0021，HOOD 实测漏检）：利润表是「总收入 − 总运营费用 → 税前」，
    # 既无 OperatingIncomeLoss 也无银行的 RevenuesNetOfInterestExpense——两个既有
    # 签名都不认，误落 standard 后因缺营业利润被判「不适配」。Revenues（券商的
    # Total net revenues，语义即净收入）与税前利润同步新鲜 + 券商标签在场即路由
    # financials：fin 模式的营收主列表本就含 Revenues，P/E+P/TBV 对券商成立；
    # 券商 CFO 含客户资金摆动，standard 的 DCF 腿本来就不该碰（fin 不出 CFO TTM）。
    # OperatingIncomeLoss 新鲜的经营性公司不受影响；停报营业利润的经营性公司
    # （COHR 型）无券商标签，走 standard 的推导回退（_derive_op_income_ttm）
    rev_end = max((_newest_end(facts, t) for t in
                   ("Revenues", "RevenueFromContractWithCustomerExcludingAssessedTax")),
                  default="")
    pre_end = max((_newest_end(facts, t) for t in SPEC["pretax_income"]["tags"]),
                  default="")

    def _fresh(end_s: str) -> bool:
        """与本分支其余条件同一时效窗：距营收锚 <=400 天算新鲜。"""
        return bool(end_s and rev_end) and (date.fromisoformat(rev_end)
                                            - date.fromisoformat(end_s)).days <= 400

    # 券商标签也过时效闸（0022 C17）：此前 presence-anywhere（历史上出现过即算），
    # 与旁边逐条 date-gated 的 rev/pretax/op 条件不对称——带着一枚陈年 broker tag
    # 的经营性公司（UHT 实测今天就持 InterestIncomeExpenseNet）一旦改列报停掉
    # OperatingIncomeLoss，会被静默按银行估值（P/TBV 框架、fin prompt、CFO/capex
    # 全压掉，零警告）。
    broker_end = max((_newest_end(facts, t) for t in _BROKER_TAGS), default="")
    # 经营性公司的推导救援优先（0022 C17）：_detect_mode 跑在 _derive_op_income_ttm
    # 之前，路由 financials 会**结构性**关掉 standard 分支里的 op = rev−cogs−rnd−sga
    # 救援。rev/cogs/rnd/sga 组件全新鲜说明利润表仍是经营性列报（券商不报 cogs），
    # COHR 型停报票必须留在 standard 吃救援，即便它恰好带着新鲜的 broker tag。
    _deriv_fresh = all(
        _fresh(max((_newest_end(facts, t) for t in SPEC[n]["tags"]), default=""))
        for n in ("cogs", "rnd", "sga"))
    if (_fresh(broker_end) and rev_end and pre_end and not _deriv_fresh
            and (not op_end or (date.fromisoformat(rev_end)
                                - date.fromisoformat(op_end)).days > 400)
            and (date.fromisoformat(rev_end)
                 - date.fromisoformat(pre_end)).days <= 400):
        return "financials", SPEC
    return "standard", SPEC


def _annual_ends_by_unit(facts: dict, tags) -> dict[str, set]:
    """{货币: {年度期末, …}}，委托书的行不算。"""
    out: dict[str, set] = {}
    for tag in tags:
        for unit, rows in ((facts.get(tag) or {}).get("units") or {}).items():
            if unit == "shares" or "/" in unit:
                continue
            out.setdefault(unit, set()).update(
                f["end"] for f in rows
                if f.get("start") and f.get("end") and not is_proxy(f.get("form") or "")
                and 350 <= days_between(f["start"], f["end"]) <= 380)
    return {u: ends for u, ends in out.items() if ends}


def _detect_currency(facts: dict, revenue_tags) -> str:
    """申报货币 = 年度营收报到最近的那个；一样近再比年数，还一样取 USD（部分 20-F 附带
    便利折算的 USD 列）。非美元按现汇折算。

    先比新旧：DEO 从 FY2024 起改用美元申报，英镑的年数更多，按年数选会让序列永远停在
    2023-06-30。"""
    ends = _annual_ends_by_unit(facts, revenue_tags)
    if not ends:
        return "USD"
    return max(ends, key=lambda u: (max(ends[u]), len(ends[u]), u == "USD"))


def _currency_switch(facts: dict, revenue_tags, currency: str) -> dict | None:
    """换过申报货币时，更早的年份只有旧货币的数，没有并进来 -> {"currency": 旧货币, "through":
    旧货币独有的最后一个年度期末}。没换过返回 None。"""
    ends = _annual_ends_by_unit(facts, revenue_tags)
    first = min(ends.get(currency) or {""})
    older = {u: [e for e in es if e < first] for u, es in ends.items() if u != currency}
    older = {u: max(es) for u, es in older.items() if es}
    if not older:
        return None
    unit = max(older, key=older.get)
    return {"currency": unit, "through": older[unit]}


def annual_form(facts: dict, revenue_tags) -> str:
    """最新一期年度营收行来自哪种表单（10-K / 20-F / 40-F / 6-K…，修正版去掉 /A）。

    图表端靠它解释「季度视图为什么画不了」：外国发行人年报交 20-F / 40-F（CNI 把年报
    装在 6-K 里交），季报走 6-K，而 6-K 多数不带 XBRL → companyfacts 只有年度数据
    （2026-11 实测 50 只：TSM/ASML 等 31 只季度全空，SHEL/BP/UL 只有零星半年报季度）。
    同期末取 filed 最新；委托书的行不算；没有年度行返回 ""。纯函数。"""
    best = ("", "", "")
    for tag in revenue_tags:
        if tag not in facts:
            continue
        for unit, rows in facts[tag]["units"].items():
            if unit == "shares" or "/" in unit:
                continue
            for f in rows:
                s, e, form = f.get("start"), f.get("end"), f.get("form") or ""
                if not s or not e or _is_proxy(form):
                    continue
                if not 350 <= days_between(s, e) <= 380:
                    continue
                if (e, f.get("filed", "")) > best[:2]:
                    best = (e, f.get("filed", ""), form)
    return best[2].removesuffix("/A")


def income_items(mode: str) -> tuple:
    """核心损益科目：缺任何一项都说明该发行人不适配当前估值框架。"""
    return ("revenue", "pretax_income", "net_income") if mode == "financials" \
        else ("revenue", "op_income", "net_income")


# --------------------------------------------------------------------------
# TTM
# --------------------------------------------------------------------------
Q_STALE_DAYS = 100   # 营收比别的核心科目旧这么多天以上 = 营收自己断更了


def _ttm_item(it: dict, end: str, flow: bool = False) -> dict:
    """一个科目截至 end 的最近十二个月：{"value", "end", "quarters" 或 "note"}；算不出是
    {"value": None, "error": 原因}，因为口径对不上而不出的另带 "mixed": True。note 里有话
    非看不可的（混着旧口径、两种算法对不上、退回了财年）带 "caveat": True，消费方据此决定显不显示。

    两种算法：最近四季相加；最新年度 + 本财年累计 − 上年同期累计。现金流科目（flow）先用
    后一种，10-Q 的现金流量表只有累计数；其余先相加，季度缺了再用累计数。正好截止在财年末时
    四季就是全年，直接用年报的数。用到的几个数不在同一段口径里时先估误差：RKT 只差 1.4%，
    照出并注明；HON 差六成，不出。会计准则变更那类小重述（breaks 里 major 为 False）不拦，
    但只要窗口跨过去就注明。两种算法都算得出又差 5% 以上的也注明，那是口径混了而申报里
    看不出来。"""
    q = it["quarterly"]
    last4 = [k for k in q if k <= end][-4:]
    by_quarter = by_ytd = None
    if len(last4) == 4 and last4[-1] == end and consecutive(last4):
        rows = [it["annual"][end]] if end in it["annual"] else [q[k] for k in last4]
        by_quarter = {"value": sum(r["val"] for r in rows), "end": end, "quarters": last4,
                      "rows": rows}
    r = _ttm_from_ytd({k: v for k, v in it["annual"].items() if k <= end},
                      {k: v for k, v in it["ytd"].items() if k[1] <= end},
                      it.get("fy_end", ""))
    if r and r["end"] == end:
        by_ytd = r
    mixed = None
    apart = abs(by_quarter["value"] - by_ytd["value"]) if by_quarter and by_ytd else 0.0
    for r in ((by_ytd, by_quarter) if flow else (by_quarter, by_ytd)):
        if not r:
            continue
        rows = r.pop("rows")
        err = mix_error(rows, r["value"], [b for b in it["breaks"] if b["major"]])
        if err is not None and err <= MIX_MAX:
            notes = [r.get("note")]
            soft = mix_error(rows, r["value"], it["breaks"])
            if soft != 0:
                r["caveat"] = True
                since = it["breaks"][-1]["filed"]
                notes.append(f"其中有 {since} 改口径之前报的数"
                             + (f"，影响约 {soft:.1%}" if soft and soft <= MIX_MAX else ""))
            if apart > MIX_MAX * abs(r["value"]):
                other = by_quarter if r is by_ytd else by_ytd
                r["caveat"] = True
                notes.append(f"{'四季相加' if r is by_ytd else '按累计数算'}是 "
                             f"{other['value'] / 1e6:,.0f}M，两种算法对不上，用之前先对原文")
            if any(notes):
                r["note"] = "；".join(filter(None, notes))
            return r
        mixed = r
    if mixed:
        b = [b for b in it["breaks"] if b["major"]][-1]
        size = f"（同一期约为原来的 {b['ratio']:.2f} 倍）" if b["ratio"] else ""
        return {"value": None, "mixed": True,
                "error": f"口径不一致：{b['filed']} 的申报重述了以前各期{size}，"
                         "窗口里还有旧口径的数，相加没有意义"}
    return {"value": None, "error": _gap_error(max(max(q, default=""), max(it["annual"], default="")), end)}


def _gap_error(last: str, end: str) -> str:
    """这个科目为什么凑不出截至 end 的十二个月：真落后才说滞后；最新一期就在 end 的是中间缺季，
    或者刚上市、还没报满四季。"""
    if not last:
        return "无季度亦无年度数据"
    return f"口径滞后：最新期 {last}" if last < end else "最近四季凑不齐（中间缺季，或申报还不满一年）"


def _ttm_table(items: dict, core, others=()) -> dict:
    """各科目的 TTM，全部截止到同一天 —— 营收能算到的最近一天。并排展示、互相相除的数
    必须同一个窗口：某科目断更（COHR 的营业利润曾停在 2024）就空着，不拿旧窗口的凑。

    季度用不了时整张表退回最新财年：没有季度 XBRL（多数外国发行人）、季度早停更了
    （HMC 只到 2022 年，年报到 2025 年）、最近四季凑不齐、年报刚重述过而前三季还是旧口径
    （IBM 2022-02 剥离后第四季推不出来，财年本身就是最新的十二个月）。这时每项带 "fiscal": True。
    营收自己断更时（UBS 停在 2021，净利到 2025）改按数据最新的核心科目定截止日，
    空着的是营收。"""
    def newest(name, *kinds):
        return max((max(items[name][k], default="") for k in kinds or ("quarterly", "annual")),
                   default="")

    lead = max(core, key=newest)
    if not newest("revenue") or not newest(lead) \
            or days_between(newest("revenue"), newest(lead)) <= Q_STALE_DAYS:
        lead = "revenue"
    q_end, a_end = newest(lead, "quarterly"), newest(lead, "annual")
    end, why = q_end, ""
    if not q_end:
        end, why = a_end, "无季度 XBRL，TTM 退回最新财年"
    elif a_end and days_between(q_end, a_end) >= Q_GAP_MIN:
        end, why = a_end, f"季度数据只到 {q_end}，TTM 用最新财年"
    elif a_end:
        first = _ttm_item(items[lead], q_end)
        if first["value"] is None and not first.get("mixed"):
            end, why = a_end, "最近四季凑不齐，TTM 退回最新财年"
    out = {}
    for name in (*core, *others):
        it = items[name]
        if not why:
            out[name] = _ttm_item({**it, "fy_end": a_end}, end, flow=name in ("cfo", "capex"))
        elif end in it["annual"]:
            out[name] = {"value": it["annual"][end]["val"], "end": end, "fiscal": True,
                         "caveat": True, "note": f"= FY({end})（{why}）"}
        else:
            out[name] = {"value": None, "error": _gap_error(newest(name), end)}
    _flag_odd_totals(out)
    return out


def _preferred_dividends_ttm(items: dict, ttm: dict, preferred: dict) -> float | None:
    """最近十二个月净利里不归普通股的部分（主要是优先股股息）；没有或对不上时 None。
    差额超过净利的 15% 不是优先股股息（多半是两个标签的合并范围不同），不用。
    preferred = 优先股金额的时点序列；从没标过优先股的公司不算，和 pe_band.net_income_rows 一致。"""
    ni = ttm.get("net_income") or {}
    if not ni.get("value") or "net_income_common" not in items or not preferred:
        return None
    it, whole = items["net_income_common"], items["net_income"]["annual"]
    if ni.get("fiscal"):
        common = (it["annual"].get(ni["end"]) or {}).get("val")
    else:
        a_end = max(it["annual"], default="")
        common = _ttm_item({**it, "fy_end": a_end}, ni["end"]).get("value")
    if common is not None:
        gap = ni["value"] - common
        return gap if 0 < gap <= 0.15 * abs(ni["value"]) else None
    # 季报里不标归普通股净利的（花旗 2026 年起）：优先股还在的话，用不超过一年多的上一份年报的差额
    end = max((k for k in it["annual"] if k in whole), default="")
    last = max(preferred)
    if not end or preferred[last] <= 0 or any(
            (date.fromisoformat(ni["end"]) - date.fromisoformat(k)).days > 400 for k in (end, last)):
        return None
    gap = whole[end]["val"] - it["annual"][end]["val"]
    return gap if 0 < gap <= 0.15 * abs(whole[end]["val"]) else None


def _flag_odd_totals(ttm: dict) -> None:
    """营收合计是负数就不出：多半取错了标签。原地改写。净利比营收还大的照出，由 sanity_notes 提醒。"""
    rev = ttm.get("revenue") or {}
    if (rev.get("value") or 0) < 0:
        ttm["revenue"] = {"value": None, "error": f"合计是负数（{rev['value'] / 1e6:,.0f}M），多半取错了标签"}


# --------------------------------------------------------------------------
# 营业利润的推导
# --------------------------------------------------------------------------
_OP_COSTS = ("cogs", "rnd", "sga")


def _op_income_fits(out: dict, suffix: str) -> dict:
    """「营收 − 成本 − 研发 − 销管」推出的营业利润 {期: 值}。漏了大项费用的公司（见
    xbrl_basis.lists_all_costs）一期都不推；四个数不在同一段口径里的期也不推。"""
    def known(sfx):
        rev, *costs = (out.get(f"{n}_{sfx}") or {} for n in ("revenue", *_OP_COSTS))
        return {k: (rev[k], sum(c[k] for c in costs)) for k in rev if all(k in c for c in costs)}

    pool = []
    for sfx in ("quarterly", "annual"):
        total, pretax = (out.get(f"{n}_{sfx}") or {} for n in ("total_costs", "pretax_income"))
        pool += [(r, c, total.get(k), pretax.get(k)) for k, (r, c) in known(sfx).items()]
    if not lists_all_costs(pool):
        return {}
    mixed = (out.get("mixed_basis") or {}).get(suffix) or {}
    skip = {k for n in _OP_COSTS for k in mixed.get(n, ())}
    return {k: r - c for k, (r, c) in known(suffix).items() if k not in skip}


def _derive_op_income_ttm(out: dict, ttm: dict) -> None:
    """营业利润 TTM 的自下而上推导回退（0021，COHR 救援）。原地改写 ttm。

    发行人停报 OperatingIncomeLoss（改列报）时，TTM 锚定检查把 op_income 置
    None、整票被判不适配——但 rev/cogs/rnd/sga 若在**同一 TTM 窗口**（营收锚的
    4 个季度）全部在场，营业利润可推导：op = rev − cogs − rnd − sga
    （COHR 验证：7,118.2 − 4,449.1 − 723.0 − 1,044.6 ≈ 901.5M）。推导值打
    derived 标记 + note——服务层据此在 prompt 注入口径提示（可能含未单列的
    摊销/重组项，判断层须与利润表原文核对）。任一组件缺任一窗口季度、或明显漏了大项
    费用（见 _op_income_fits）即放弃、维持既有 hard fail：宁可拒绝，不造一个看起来
    合理的错数。"""
    op = ttm.get("op_income") or {}
    rev = ttm.get("revenue") or {}
    if op.get("value") is not None or op.get("mixed") or "quarters" not in rev:
        return
    window = rev["quarters"]
    fits = _op_income_fits(out, "quarterly")
    if any(k not in fits for k in window):
        return
    ttm["op_income"] = {
        "value": sum(fits[k] for k in window), "end": window[-1],
        "quarters": list(window), "derived": True,
        "note": "推导值 = rev − cogs − rnd − sga（OperatingIncomeLoss 停报/滞后），"
                "可能含未单列的摊销/重组项"}


def _derive_op_income_series(out: dict) -> None:
    """营业利润**逐期序列**的推导回填（_derive_op_income_ttm 只补了 TTM）。原地改写 out。

    不标 OperatingIncomeLoss 的发行人（IBM 从来不列"营业利润"这一行；COHR 是中途
    停报）此前 op_income_quarterly/annual 整列为空，下游三处静默失明：
      - _opm_series 返回空 → 0025 (c) 的季度利润率异动检查对它不存在；
      - _compact_facts 按 .get(k, 0) 把每季营业利润印成 0、净利÷营业利润全是 n/a
        → 判断层「比值异常=有一次性项目」那条必做检查也瞎了；
      - valuation.json 的 history.op、图表端营业利润/利润率整列为 0 或 null。
    与 TTM 推导同一公式、同一规矩：逐期 rev − cogs − rnd − sga，三个组件同期全在、
    也没漏大项费用才算，缺一不补；申报值永不覆盖。推导出的期记进 op_income_derived，
    消费方据此标注"推导值"——判断层和图表都必须知道这不是申报数。

    只补**最后一个申报期之后**的期（从未申报 = 全部）：申报序列中间的空洞不填。
    发行人自己的营业利润常含公式外的行（其他营业费用、单列摊销），推导值与申报值
    交错排列会在 opm 序列里造出假的利润率跳变——停报之后/从未申报时没有这个问题。
    """
    derived: dict[str, list[str]] = {}
    for suffix in ("quarterly", "annual"):
        op = out.get("op_income_" + suffix)
        if op is None:
            continue
        last_reported = max(op, default="")
        added = {k: v for k, v in _op_income_fits(out, suffix).items() if k > last_reported}
        if added:
            out["op_income_" + suffix] = dict(sorted({**op, **added}.items()))
            derived[suffix] = sorted(added)
    if derived:
        out["op_income_derived"] = derived


def _drop_unsure_interest(out: dict, primary: dict) -> None:
    """回退标签补的利息收入，和别的行重复、或没法核对的期去掉。primary 是主标签自己的序列，不动。

    V、AVGO 的「其他非经营」本来就含利息收入：V FY2023 税前 − 营业利润 = 37M，正好等于
    681 − 利息支出 644，再单列 745M 就算了两遍；缺利息支出时看不出来，也不要。没有营业利润的（银行、券商）核不了，那里的
    InterestIncomeOther 往往只是利息里的一小项（HOOD），也不要。"""
    for suffix in ("annual", "quarterly"):
        rows = out.get("interest_income_" + suffix) or {}
        pre, op, ie, on = (out.get(f"{n}_{suffix}") or {} for n in
                           ("pretax_income", "op_income", "interest_expense_nonop", "other_nonop"))
        for k in [k for k in rows if k not in primary[suffix]]:
            if pre.get(k) is None or op.get(k) is None or (
                    on.get(k) is not None and (
                        ie.get(k) is None
                        or abs(pre[k] - op[k] - on[k] + ie[k]) <= 0.1 * abs(rows[k]))):
                del rows[k]


def classify_core_gaps(out: dict) -> list[str]:
    """核心科目 TTM 缺数的适配性分类（0020）-> problems 行。纯函数可单测。

    此前一句「该发行人未申报对应科目」盖住所有形态，实测 4/6 个失败诊断被带偏：
    COHR 是 op_income 停在 2024-06-30 之后**停报**（营收照常申报 143 期，发行人
    改了列报口径）；新上市票是**历史不足**（XBRL 只有 2 季，等 10-Q 即可）——
    都不是「未申报」。逐核心概念给出最后申报期，报错本身就是诊断。"""
    ttm = out["ttm"]
    missing = [k for k in income_items(out["mode"])
               if (ttm.get(k) or {}).get("value") is None]
    if not missing:
        return []
    # 新上市发行人：年度 0 期且季度 <4——不是没申报，是历史还不够构成 TTM
    ann = out.get("revenue_annual") or {}
    q = out.get("revenue_quarterly") or {}
    if not ann and len(q) < 4:
        ends = "、".join(sorted(q)) or "—"
        return [f"新上市发行人：XBRL 仅 {len(q)} 季（期末：{ends}），"
                "TTM 需 4 个连续季度——待后续 10-Q 申报后再试"]
    per = []
    # 「停报」的对照锚 = 全票最新数据期末（UV1）：概念最新期与锚同步却凑不齐 TTM 的，
    # 是**新开始申报、期数不足**（或中间有缺口），不是停报——刚开始报某概念的发行人
    # 被告知"发行人改了列报口径"会把诊断带向完全相反的方向
    anchor = out.get("data_latest") or max(
        max(out.get("revenue_annual") or {}, default=""),
        max(out.get("revenue_quarterly") or {}, default=""))
    for k in missing:
        if (ttm.get(k) or {}).get("mixed"):          # 有数，但新旧口径加不到一起
            per.append(f"  · {k}: {ttm[k]['error']}（等下一份年报给出新口径的全年数再试）")
            continue
        # 诊断的是**申报**史：推导回填的期（_derive_op_income_series）不算申报，
        # 否则从未报过营业利润的发行人会被说成"停报"或"期数不足"
        skip = out.get(k + "_derived") or {}
        a = {p: v for p, v in (out.get(k + "_annual") or {}).items()
             if p not in set(skip.get("annual", ()))}
        qq = {p: v for p, v in (out.get(k + "_quarterly") or {}).items()
              if p not in set(skip.get("quarterly", ()))}
        n = len(a) + len(qq)
        if not n:
            per.append(f"  · {k}: 从未申报该概念"
                       "（保险/部分能源与REIT/外国银行的科目体系暂不支持）")
            continue
        last = max(list(a) + list(qq))
        if anchor and last >= anchor:
            per.append(f"  · {k}: 历史有 {n} 期、最新一期 {last} 与全票数据锚同步"
                       "（仍在申报，非停报）——期数不足或中间有缺口，凑不齐连续"
                       " 4 季 TTM，待后续申报累积后再试")
        else:
            per.append(f"  · {k}: 历史有 {n} 期、最后一期 {last} 之后停报"
                       "（发行人改了列报口径，非从未申报）")
    return ["核心损益科目 TTM 无数据：" + ", ".join(missing) + "\n" + "\n".join(per)]


def _opm_series(out: dict, n: int = 12) -> list:
    """季度营业利润率 + 两种偏离口径 -> [{period_end, opm, dev_med_bp, dev_yoy_bp}, ...]。

    补的是 0024 的盲区：判断层现有的一次性判据是「净利 vs 营业利润」，那是**两条
    损益行的比值，只能看见营业线以下的东西**。营业线之内的（诉讼和解、重组、出口
    管制减记、折旧年限变更）比值根本不动。四标的实测：

        NVDA 2025-04-27  ni/op 0.87（正常） opm −1309bp   H20 出口管制减记
        META 2026-06-30  ni/op 0.84（正常） opm −1009bp   AI 投入 + 遣散费

    两条都被现有判据完全漏掉。

    **刻意只出数据、不出黄旗**（2026-09-19 裁决）：高增长标的的正常利润率爬坡
    幅度远大于一次性项目——同一批数据里 NVDA 2023Q3 是 +3223bp、META 2023Q3
    +1743bp，全是真实经营扩张。任何固定 bp 阈值在这类标的上都是噪声发生器。
    判据留给判断层：prompt 要求它对异常季度去 SECTIONS 找解释，与 ni/op 同一套
    做法。**这条序列的价值是"让它看得见"，不是"替它判"。**

    同时给两个口径，因为它们漏的东西不同：
      dev_med_bp  相对前四季中位——抓突变，但会被季节性打扰
      dev_yoy_bp  相对去年同季——季节性自消，但会被去年的一次性污染
    两个都异常才值得看；只有一个异常多半是季节性或基期问题。
    """
    rev, op = out.get("revenue_quarterly") or {}, out.get("op_income_quarterly") or {}
    skip = ((out.get("mixed_basis") or {}).get("quarterly") or {}).get("op_income", ())
    ks = [k for k in sorted(rev) if k in op and rev[k] and k not in skip]
    ser = []
    for j, k in enumerate(ks):
        m = op[k] / rev[k]
        prev = [op[x] / rev[x] for x in ks[max(0, j - 4):j] if rev[x]]
        row = {"period_end": k, "opm": round(m, 4)}
        if len(prev) >= 3:
            row["dev_med_bp"] = round((m - statistics.median(prev)) * 10000)
        if j >= 4 and rev[ks[j - 4]]:
            row["dev_yoy_bp"] = round((m - op[ks[j - 4]] / rev[ks[j - 4]]) * 10000)
        ser.append(row)
    return ser[-n:]


def _rule_of_40(out: dict, ttm: dict, rev_item: dict | None = None) -> dict:
    """Rule of 40：营收增速 + 利润率，「高倍数值不值得给」的标尺（软件/平台业
    惯例：>40 分算优秀——增速是在换未来利润还是单纯烧钱）。营收增速 = TTM vs
    上一个 TTM（最近 8 个离散季度，逐 gap 校验），比单季 YoY 稳；利润率给两个
    口径：营业利润率（主）与 FCF 利润率——FCF 把 SBC 加了回来（SBC 是真实
    成本），剔 SBC 变体一并给出。非核心项：任何一项算不出只留空，不阻断取数。

    rev_item（_build_item 的营收）给了就核对口径：八季里新旧口径混着时，增速比的是
    两种口径，不出。"""
    ro40: dict = {}
    rev_e = ttm.get("revenue") or {}
    if rev_e.get("fiscal"):        # 整张表退回了财年，季度不能代表现在
        return ro40
    q8 = list(out["revenue_quarterly"].items())[-8:]
    if len(q8) == 8 and consecutive([k for k, _ in q8]):
        cur4 = sum(v for _, v in q8[4:])
        prev4 = sum(v for _, v in q8[:4])
        mix = mix_error([rev_item["quarterly"][k] for k, _ in q8], cur4 + prev4,
                        rev_item["breaks"]) if rev_item else 0.0
        if prev4 > 0 and mix is not None and mix <= MIX_MAX:
            ro40["rev_g_ttm"] = round(cur4 / prev4 - 1, 4)
    # 利润率的分子分母必须同窗：截止日相同才除。现金流「退回最新年度」的变体是旧窗，
    # 留 caliber_note 一起展示，不静默
    rev = rev_e.get("value")
    if rev:
        op_e = ttm.get("op_income") or {}
        cfo_e, cap_e = ttm.get("cfo") or {}, ttm.get("capex") or {}
        sbc_e = ttm.get("sbc") or {}
        if op_e.get("value") is not None and op_e.get("end") == rev_e.get("end"):
            ro40["opm_ttm"] = round(op_e["value"] / rev, 4)
        if cfo_e.get("value") is not None and cap_e.get("value") is not None:
            ro40["fcf_margin_ttm"] = round((cfo_e["value"] - cap_e["value"]) / rev, 4)
            stale_cf = [n for n in (cfo_e.get("note"), cap_e.get("note"))
                        if n and "退回" in n]
            if stale_cf:
                ro40["caliber_note"] = ("FCF 口径含退回旧财年的现金流项，"
                                        "与 TTM 营收窗口不一致，FCF 分仅供参考")
        if sbc_e.get("value") is not None and sbc_e.get("end") == rev_e.get("end"):
            ro40["sbc_margin_ttm"] = round(sbc_e["value"] / rev, 4)
    if "rev_g_ttm" in ro40:
        if "opm_ttm" in ro40:
            ro40["score_op"] = round(100 * (ro40["rev_g_ttm"] + ro40["opm_ttm"]), 1)
        if "fcf_margin_ttm" in ro40:
            ro40["score_fcf"] = round(100 * (ro40["rev_g_ttm"]
                                             + ro40["fcf_margin_ttm"]), 1)
            if "sbc_margin_ttm" in ro40:
                ro40["score_fcf_ex_sbc"] = round(
                    100 * (ro40["rev_g_ttm"] + ro40["fcf_margin_ttm"]
                           - ro40["sbc_margin_ttm"]), 1)
    return ro40


# 图表和提示词会拿去和营收相除相减的科目
_VS_REVENUE = _OP_COSTS + ("gross_profit", "sm", "ga", "opex", "total_costs", "op_income",
                           "pretax_income", "income_tax", "net_income")


def _basis_summary(it: dict) -> dict | None:
    """营收换过口径时，每一期属于第几段：{"breaks": [{"filed", "ratio", "major"}…],
    "quarterly": {期末: 段号}, "annual": {期末: 段号}}，0 是最早那段。没换过返回 None。"""
    if not it["breaks"]:
        return None
    return {"breaks": it["breaks"],
            **{s: {k: era_of(r["filed"], it["breaks"]) for k, r in it[s].items()}
               for s in ("quarterly", "annual")}}


def _mixed_basis(items: dict) -> dict:
    """营收和其他损益科目不在同一段口径里的期：{"quarterly": {科目: [期末…]}, "annual": …}。
    图表把它们空着（同一期营收是剥离后的、成本是剥离前的，画出来就是错的利润率），推导营业
    利润时跳过。看不出动没动的也算不在；净利除外，它含终止经营，不随剥离重述。"""
    rev = items["revenue"]
    out: dict = {"quarterly": {}, "annual": {}}
    for name in _VS_REVENUE:
        it = items.get(name)
        if not it or not rev["breaks"]:
            continue
        unknown = it["untested"] if name != "net_income" else ()
        for s in out:
            bad = [k for k, r in it[s].items() if k in rev[s]
                   and not same_basis(rev[s][k], rev["breaks"], r, it["breaks"], unknown)]
            if bad:
                out[s][name] = bad
    return out


def sanity_notes(out: dict) -> list[str]:
    """几条便宜的常识检查 -> 提示（中文，直接给人看）。只提示、不改数：每条都有正当的例外，
    但碰上了多半是标签取错或口径混了，先对原文再用。"""
    notes = []
    ttm = out.get("ttm") or {}
    val = {k: (v or {}).get("value") for k, v in ttm.items()}
    rev, ni = val.get("revenue"), val.get("net_income")
    if rev and ni and ni > rev > 0:
        notes.append(f"TTM 净利（{ni / 1e6:,.0f}M）大于营收（{rev / 1e6:,.0f}M），"
                     "通常是投资或剥离收益，也可能是营收没取全，用之前先对原文")
    for suffix, label, n in (("quarterly", "季度", 12), ("annual", "年度", 5)):
        bad = [k for k, v in list((out.get("revenue_" + suffix) or {}).items())[-n:] if v < 0]
        if bad:
            notes.append(f"{label}营收出现负数（{'、'.join(bad)}）")
    q = (ttm.get("net_income") or {}).get("quarters") or ()
    eps, sh = (out.get(n) or {} for n in ("eps_diluted_quarterly", "shares_diluted_quarterly"))
    shares = [sh[k] for k in q if k in sh]
    if ni and shares and all(k in eps for k in q):
        said, made = sum(eps[k] for k in q), ni / (sum(shares) / len(shares))
        floor = 0.1 * (out.get("fx_to_usd") or 1.0)       # 近零时比值没有意义
        # 差一倍以上才提：优先股股利大的公司（MSTR）本来就差五六成
        if abs(said) >= floor and not 0.5 <= made / said <= 2:
            notes.append(f"最近四季申报的每股收益合计 {said:.2f}，净利 ÷ 股数是 {made:.2f}，"
                         "差得太多，用之前先对原文")
    return notes


def build_facts(ticker: str, email: str, cik: int | None = None) -> dict:
    """cik 可选：服务端已有缓存的 ticker->CIK 映射时直接传入，省一次 700KB 下载。"""
    ticker = ticker.upper()
    headers = _headers(email)
    if cik is None:
        cik = resolve_cik(ticker, headers)
    resp = _companyfacts(ticker, cik, headers)
    sup = resp.get("_supplement")
    if sup and sup.get("accession"):
        print(f"{ticker}: companyfacts 最新年度期末 {sup['companyfacts_latest']}，落后于 "
              f"{sup['form']}（期末 {sup['report_date']}，{sup['filed']} 交）——已并入该申报"
              f"自带的 XBRL {sup['rows']} 行", file=sys.stderr)
    elif sup:
        print(f"警告: {ticker} 读最新年报 XBRL 失败（{sup.get('error')}），按 companyfacts "
              "原样取数", file=sys.stderr)
    facts, taxonomy = _pick_taxonomy(resp, ticker, cik)
    facts = prepare(facts)
    mode, spec = _detect_mode(facts, taxonomy)

    revenue_tags = spec["revenue"]["tags"] + spec["revenue"]["override"]
    currency = _detect_currency(facts, revenue_tags)
    fx, fx_asof = 1.0, None
    if currency != "USD":
        import yfinance as yf
        try:
            fx = float(yf.Ticker(f"{currency}USD=X").fast_info["lastPrice"])
        except Exception as e:  # noqa: BLE001 —— Yahoo 抛什么都算取汇率失败
            # 非美元申报发行人的整份序列都按这个汇率折算，取不到就没有可用输出。
            # 归一成 FactsError(transient) 而不是让 TypeError/网络异常裸奔：
            # CLI 得到可读报错，服务端由既有的 transient 分支映射 502 而非 500
            raise FactsError(f"{currency}/USD 现汇取不到"
                             f"（{type(e).__name__}: {e}）——请稍后重试", transient=True)
        # 取汇率的时刻：图表页要写明「按哪天的汇率折算」（同一笔 FY25 营收 €32.67B，
        # 10/16 显示 $36.7B、11/30 显示 $35.7B，页面原先不说）
        fx_asof = datetime.now(timezone.utc).isoformat(timespec="minutes")
        print(f"{ticker} 申报货币 {currency}，按现汇 {fx:.5f} 折算美元"
              "（历史序列为恒定汇率口径）", file=sys.stderr)
    units = (currency, f"{currency}/shares", "shares")

    out = {"ticker": ticker, "cik": cik, "mode": mode, "taxonomy": taxonomy,
           "currency": currency, "fx_to_usd": fx, "fx_asof": fx_asof,
           "currency_switch": _currency_switch(facts, revenue_tags, currency),
           "annual_form": annual_form(facts, revenue_tags),
           # 补了哪份年报的 XBRL（filing_xbrl.supplement）：图表据此注明「这一年取自申报原文」
           "filing_supplement": sup,
           # 银行报表格式（损益表第一行是 Total net revenue）：
           # 没有毛利概念，图表端据此不硬算毛利率
           "bank_format": "RevenuesNetOfInterestExpense" in facts}
    # 拆股：每股科目和股数换算到最新口径（见 detect_splits）。检测到的拆股和换算过的期
    # 都留在输出里，图表据此注明
    splits = detect_splits(facts, spec)
    split_log: dict = {}
    items: dict = {}
    for name, item in spec.items():
        if item["instant"]:
            rows = pick(facts, item["tags"], "instant", units=units, fx=fx)
            for tag in item["fill"]:            # 只补主标签没有的期
                rows = {**pick(facts, [tag], "instant", units=units, fx=fx), **rows}
            out[name + "_instant"] = dict(sorted(rows.items()))
            if name == "finance_lease_liability":
                out[name + "_instant"] |= _lease_halves(facts, units, fx)
            continue
        # 营收排在最前面：它换口径的日子是判断其余科目的依据
        hints = {b["filed"] for b in items["revenue"]["breaks"]} if items else ()
        it = items[name] = _build_item(facts, name, spec, units, fx, splits=splits,
                                       split_log=split_log, bank=mode == "financials",
                                       hints=hints)
        for suffix in ("annual", "quarterly"):
            out[f"{name}_{suffix}"] = {k: v["val"] for k, v in it[suffix].items()}
    out["splits"] = splits
    out["split_adjusted"] = {k: sorted(v) for k, v in sorted(split_log.items())}

    # 量纲校正必须在 Q4 EPS 守卫之前：守卫拿年度股数算隐含 EPS
    _fix_share_scale(out)
    _align_eps_to_shares(out, splits)
    eps = items["eps_diluted"]
    last_split = max((sp["filed"] for sp in splits), default="")
    _guard_derived_q4_eps(out, eps["derived"] | {k for k, r in eps["quarterly"].items()
                                                 if r["filed"] < last_split})

    # sbc 参与 TTM 但不进核心科目：缺失只应留空、不该让整只票判为不适配。
    # 银行的 CFO 含贷款投放，不是自由现金流口径，financials 模式不出
    ttm = _ttm_table(items, income_items(mode), (("sbc",) if "sbc" in spec else ())
                     + (("cfo", "capex") if mode == "standard" else ()))
    out["revenue_basis"] = _basis_summary(items["revenue"])
    out["mixed_basis"] = _mixed_basis(items)
    if mode == "standard":
        # 营业利润停报的自下而上推导回退（0021）——组件不齐则保持 None，
        # 由 classify_core_gaps 按「停报」分类报错
        _derive_op_income_ttm(out, ttm)
        # 逐期序列放在 TTM 之后：TTM 仍走上面的推导分支并带 derived 标记，
        # 这里只补历史序列，给 opm 序列/prompt/图表用
        _derive_op_income_series(out)
    if out.get("interest_income_annual") or out.get("interest_income_quarterly"):
        # 要用推导补齐后的营业利润，所以排在它后面
        own = _build_item(facts, "interest_income", {"interest_income": {**spec["interest_income"], "fill": []}},
                          units, fx, bank=mode == "financials",
                          hints={b["filed"] for b in items["revenue"]["breaks"]})
        _drop_unsure_interest(out, own)
    out["ttm"] = ttm
    pref = _preferred_dividends_ttm(items, ttm, out.get("preferred_equity_instant") or {})
    if pref:
        out["preferred_dividends_ttm"] = pref
    # 看全部核心科目：UBS 的营收标签停在 2021 年，净利报到 2025 年
    out["data_latest"] = max(max(out[f"{n}_{s}"], default="") for n in income_items(mode)
                             for s in ("annual", "quarterly"))
    if mode == "standard":
        ro40 = _rule_of_40(out, ttm, items["revenue"])
        if ro40:
            out["rule_of_40"] = ro40
    # opm 序列与 rule_of_40 同属"派生给判断层看"的量，算不出就留空不阻断取数
    try:
        _os = _opm_series(out)
        if _os:
            out["opm_quarterly"] = _os
    except Exception as e:                                   # noqa: BLE001
        out["opm_quarterly_error"] = f"{type(e).__name__}: {e}"
    out["sanity"] = sanity_notes(out)
    return out


def _add_bands(out: dict, ticker: str, email: str) -> None:
    """历史「已实现前瞻 PE」分布：供 engine.py 的目标 PE 越界诊断（pe_band_check）。
    引擎是零联网的确定性计算层，带子必须在数据层备好。属非核心项：任何失败只记
    pe_band_error 不阻断取数——但要留痕，不静默。VALUATION_NO_PE_BAND=1 可关闭。
    只有 CLI（估值管道）走这里：图表端 build_facts 不消费带子，也不该付这份下载。"""
    from pe_band import compute_band, compute_ptbv_band, load_inputs
    try:
        # 一次下载（companyfacts + yfinance 历史价 + 拆股表），PE/PS 两份带子共用——
        # compute_band 各自下载会翻倍 SEC/yfinance 请求且容易撞限速
        inputs = load_inputs(ticker, email, years=5)
    except Exception as e:
        out["pe_band_error"] = f"{type(e).__name__}: {e}"
        print(f"警告: 带子数据未取到（{out['pe_band_error']}）——PE/PS 带本次不生成",
              file=sys.stderr)
        return
    try:
        # basis="ntm"：必须与 engine 的前瞻期同源。engine 算 rev1 = TTM×(1+g)，
        # 前瞻期恒为 NTM 而非财年（见 valuation_prompt.fwd_window）。用 forward
        # （按财年切）只在 report_end = 财年末时才对，AMZN/META 这类 12 月财年公司
        # 在 Q1/Q2/Q3 报告期会系统性错位，pe_vs_history 的分位数就不可信。
        band = compute_band(ticker, email, years=5, basis="ntm", inputs=inputs)
        band.pop("_sorted", None)
        out["pe_band"] = band
        # 口径/年数一律从 band 自身字段拼：写死字符串会在换 basis 时静默说谎
        # （曾切到 ntm 后仍打印 "forward"，排查与回归对比都会被带偏）
        print(f"PE带({band['basis']},{band['years']}y): 中位 {band['median']:.1f}x  区间 "
              f"{band['min']:.1f}~{band['max']:.1f}x  {band['days']} 个交易日"
              + ("  ⚠覆盖不足,锚停用" if band.get("thin_coverage") else ""))
    except Exception as e:
        out["pe_band_error"] = f"{type(e).__name__}: {e}"
        print(f"警告: PE 带未生成（{out['pe_band_error']}）——目标 PE 越界诊断本次不生效",
              file=sys.stderr)
    # P/TBV 带（financials 模式）：金融股的估值锚是 P/B 系（E 带杠杆带周期，
    # 一个坏账周期就能打没；净资产相对稳定）——repo 的 financials 模式本来就按
    # P/TBV 建，带子给它历史分位锚。trailing 口径（TBV 是存量，无「已实现 NTM」
    # 语义），消费方 = engine ptbv_band_check + 判断层 P/TBV 锚注入。
    if out["mode"] == "financials":
        try:
            tb = compute_ptbv_band(ticker, email, years=5, inputs=inputs)
            out["ptbv_band"] = tb
            print(f"P/TBV带(trailing,{tb['years']}y): 中位 {tb['median']:.2f}x  区间 "
                  f"{tb['min']:.2f}~{tb['max']:.2f}x  {tb['days']} 个交易日")
        except Exception as e:
            out["ptbv_band_error"] = f"{type(e).__name__}: {e}"
            print(f"警告: P/TBV 带未生成（{out['ptbv_band_error']}）——目标 P/TBV "
                  "越界诊断本次不生效", file=sys.stderr)
    # P/S 带（standard 模式）：同一套机械、分母换每股营收。近零利润票（COIN/
    # 微利期周期股）PE 带与 PE 腿一起失效，PS 是那个域的教科书参照——engine
    # 的近零利润守卫拿它给参考价。金融股不出（营收=总净收入口径，PS 无惯例）。
    if out["mode"] == "standard":
        try:
            psb = compute_band(ticker, email, years=5, basis="ntm",
                               metric="rps", inputs=inputs)
            psb.pop("_sorted", None)
            out["ps_band"] = psb
            print(f"P/S带({psb['basis']},{psb['years']}y): 中位 {psb['median']:.2f}x  区间 "
                  f"{psb['min']:.2f}~{psb['max']:.2f}x  {psb['days']} 个交易日")
        except Exception as e:
            out["ps_band_error"] = f"{type(e).__name__}: {e}"
            print(f"警告: P/S 带未生成（{out['ps_band_error']}）——近零利润参照本次不生效",
                  file=sys.stderr)
        # 营业线口径带（0031）：分母=营业利润×(1−21%)÷股数，营业线以下的一次性项目
        # 免疫——GAAP 带被养老金结算/税务结案/股权重估整窗剔穿时（IBM 滞后 576 天），
        # 它仍看得见最近的定价。参考读数、不是锚（engine.op_band_reading）
        try:
            opb = compute_band(ticker, email, years=5, basis="ntm",
                               metric="opeps", inputs=inputs)
            opb.pop("_sorted", None)
            out["op_band"] = opb
            print(f"营业线PE带({opb['basis']},{opb['years']}y): 中位 {opb['median']:.1f}x  "
                  f"区间 {opb['min']:.1f}~{opb['max']:.1f}x  {opb['days']} 个交易日  "
                  f"止于 {opb['span']['end']}（滞后 {opb['span']['lag_days']} 天）")
        except Exception as e:
            out["op_band_error"] = f"{type(e).__name__}: {e}"
            print(f"警告: 营业线口径带未生成（{out['op_band_error']}）——本次无该参考读数",
                  file=sys.stderr)


def main() -> None:
    ticker, out_path, email = sys.argv[1].upper(), sys.argv[2], sys.argv[3]
    try:
        out = build_facts(ticker, email)
    except FactsError as e:
        raise SystemExit(str(e))

    ro40 = out.get("rule_of_40") or {}
    if "score_op" in ro40:
        print(f"Rule of 40: 营收增速 {ro40.get('rev_g_ttm', 0):+.1%} + "
              f"OPM {ro40.get('opm_ttm', 0):.1%} = {ro40['score_op']:.0f} 分"
              + (f"（FCF 口径 {ro40['score_fcf']:.0f}"
                 + (f"，剔 SBC {ro40['score_fcf_ex_sbc']:.0f}"
                    if "score_fcf_ex_sbc" in ro40 else "") + "）"
                 if "score_fcf" in ro40 else ""))
    if os.environ.get("VALUATION_NO_PE_BAND") != "1":
        _add_bands(out, ticker, email)

    with open(out_path, "w", encoding="utf-8") as f:
        json.dump(out, f, ensure_ascii=False, indent=1)
    ttm, q = out["ttm"], out["revenue_quarterly"]
    print(f"{ticker} (CIK {out['cik']}): mode={out['mode']} taxonomy={out['taxonomy']} "
          f"currency={out['currency']} 年度 {len(out['revenue_annual'])} 期, "
          f"季度 {len(q)} 期, 最新 {out['data_latest'] or '-'}")
    print("TTM:", {k: v.get("value") for k, v in ttm.items()})

    # ---- 适配性诊断：能修的已自动路由（financials/IFRS/非美元），剩下的给可诊断的报错。
    # 分类（新上市/停报/从未申报）见 classify_core_gaps（0020）
    problems, warnings = [], []
    problems += classify_core_gaps(out)
    for suffix, fixed in (out.get("shares_diluted_rescaled") or {}).items():
        ks = sorted(fixed)
        exps = "/".join(f"10^{e}" for e in sorted(set(fixed.values())))
        warnings.append(f"稀释股数 {len(ks)} 期（{suffix}，{ks[0]}~{ks[-1]}）XBRL 量纲错"
                        f"（申报值是 净利÷稀释EPS 的 {exps} 倍，scale 属性漏标），已校正")
    warnings += out.get("sanity") or []
    sw = out.get("currency_switch")
    if sw:
        warnings.append(f"{sw['through']} 及以前用 {sw['currency']} 申报，没有并入（现用 "
                        f"{out['currency']}）")
    basis = basis_split(out["revenue_basis"], "quarterly", list(q)[-12:])
    if basis:
        warnings.append(f"{basis['filed']} 的申报重述了以前各期营收，没重述的季度还是旧口径"
                        f"（最近一季 {basis['old'][-1]}），前后不能直接比")
    for k, e in out["ttm"].items():
        if e.get("caveat") or e.get("mixed"):
            warnings.append(f"{k} TTM：{e.get('note') or e.get('error')}")
    if out["mode"] == "financials" and not out.get("equity_instant"):
        problems.append("缺股东权益时点数据，P/TBV 法无法计算")
    if out["data_latest"]:
        staleness = (date.today() - date.fromisoformat(out["data_latest"])).days
        if staleness > 550:
            warnings.append(f"最新申报期为 {out['data_latest']}（{staleness} 天前）——"
                            "外国发行人 6-K 无 XBRL 时结构化数据只到上一份年报，"
                            "判断层请以财报原文章节里的最新季度数字为准")
    for w in warnings:
        print(f"警告: {w}", file=sys.stderr)
    if problems:
        print(f"\n{ticker} 不适配当前估值框架：", file=sys.stderr)
        for p in problems:
            print(f"- {p}", file=sys.stderr)
        sys.exit(1)


if __name__ == "__main__":
    main()
