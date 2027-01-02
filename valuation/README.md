# valuation/ — 估值引擎

三层架构：**数据层（XBRL，零 LLM）→ 计算层（本目录，确定性 Python）→ 判断层（LLM/人写 config 定假设，逐条注明出处）**。

## 流水线

```powershell
# 1. 取数（XBRL companyfacts -> facts.json，含 TTM）
python valuation\fetch_facts.py NVDA facts.json you@email.com

# 2. 判断层写 config.json（假设 + 出处），schema 见下

# 3. 引擎计算（PE 法 / 十年 FCFF DCF / SOTP + 反向 DCF + 敏感性）
#    要核对战略持股金额的出处，先导出财报全文，再把后三个文件都传给引擎：
#    python valuation\extract_sections.py --text-out filings_text.json sections.json A.htm B.htm
#    python valuation\engine.py config.json facts.json valuation.json manifest.csv sections.json filings_text.json
python valuation\engine.py config.json facts.json valuation.json [manifest.csv [sections.json [filings_text.json]]]

# 4. 生成六表 Excel（默认 reports/{T}_valuation_{date}.xlsx）
python valuation\build_report.py valuation.json

# 5. 独立验证（formulas 包重算 16~17 个关键单元格 vs 引擎，交易区间块在时多一项）
python valuation\verify_report.py valuation.json reports\NVDA_valuation_2026-07-17.xlsx
```

依赖：`pip install httpx openpyxl formulas yfinance`（yfinance 用于取现价）。

## config.json schema

```jsonc
{
  "ticker": "NVDA", "name": "NVIDIA (英伟达)", "date": "2026-07-17",
  "price": 207.40, "mcap": 5023435,        // $M，yfinance
  "shares": 24391, "fwd_shares": 24300,    // 百万股：最新稀释 / 前瞻期(NTM)估计
  "net_cash": 44000, "net_cash_note": "现金+短期证券-债务，出处…",
  "strategic_holdings": [                  // 必填（判断层输出时）；没有写 []。手写 config 可省略
    {"name": "某私营公司优先股", "kind": "private",   // private 打 20% 折价 / public 不打折
     "carrying_value_musd": 5000,          // 资产负债表账面值 $M，不是 持股比例×估值
     "carrying_components_musd": [4200, 800],  // 可选：账面值由几行原数加减而来时逐项写
     "cost_basis_musd": 1000,              // 可选；缺省按全额计 21% 未实现收益税
     "in_net_cash": false, "income_in_operating_income": false,   // 显式 false 才计入
     "source": "10-Q Note 4"}
  ],
  "strategic_holdings_note": "在哪份财报哪一节核对的",
  "adj_ni": 137831, "adj_note": "TTM 调整口径说明（还原/剔除了哪些一次性项）",
  "other_income": 2400,                    // 年化其他收益 $M
  "fwd_label": "NTM 2026-08~2027-07（横跨 FY2027 后段 + FY2028 前段）",
                                           // 服务器从 report_end 派生并覆盖——判断层不要输出；
                                           // 前瞻期恒为 NTM 而非财年（见 valuation_prompt.fwd_window）
                                           // 手写 config 时照此格式给一个说明性标签即可
  "seg1": "主分部名", "seg2": "次分部名", "seg1_share": 0.95,
  "semantics_version": 5,                  // 见下面各版本说明；v4（2026-09-06）：v3 之上服务器前置注入 FCF 锚表/OI&E 残差/期后 filing 索引
  "scenarios": {
    "bear|base|bull": {
      "g": 0.32,          // 前瞻期(NTM)营收增速 vs TTM
      "opm": 0.64, "tax": 0.16, "pe": 30,
      "m1": 24, "m2": 15, // 分部 EV/EBIT 倍数
      "wacc": 0.095, "tg": 0.03,
      "g0": 0.32, "gN": 0.05,             // DCF 十年线性衰减起止增速；gN∈(0,0.12]——
                                          // 终年增速必须为正，衰退终态建模进 margins 而非负 gN
      "margins": [0.46, ...],             // 十年 FCF 利润率路径（10 个值，上限 0.65 或 1.2×当前FCF率）
      "permanent_impairment": true,        // 可选：判断为永久受损（解锁低盈利×低倍数组合）
      "impairment_note": "原文出处"        // permanent_impairment 时必填
    }
  },
  "rationale": { "g|opm|pe|m1|rl|wacc|dcf_margin": "每条假设的依据" },
  "notes": ["写进报告摘要的判断层注记（一次性项目、风险、出处）"]
}
```

## v2 语义（semantics_version=2，2026-07-22）

三次 NVDA 实测运行 bear 综合在 \$29-\$77 间漂移（同财报同 prompt）、10 次受控采样
bear \$37-\$87，根因是判断层对连续参数的独立采样叠加"情景倍数×同情景盈利"的
周期双重计数。v2 改动：

- **一致性校验**（valuation_checks）：单参数边界、跨情景排序（g/opm/pe/m1/m2 须
  bear<=base<=bull）、反双重计数（盈利收缩>20% 时 pe/m1/m2 >= 0.6×base；扩张>25% 时
  <= 1.4×base；m2 仅真双分部参与，被亏损协议强制 0 的 m1/m2 不参与）、
  margins 谷底 >= 0.4×TTM FCF 利润率；`permanent_impairment=true`
  + `impairment_note` 可豁免（永久受损判断下低盈利×低倍数自洽）
- **SOTP 降级**（engine）：seg1_share >= 0.85 时 SOTP 只作参考不入综合
  （与 PE 法同一笔盈利计两次），综合 = PE/DCF 均值
- **诊断红旗**（engine 输出 diagnostics/warnings）：DCF 第10年营收 >8×TTM（起点 ≥$10B 时 base 年均 >15%、bull >20%，$2–10B 时 base >20% 也算）、
  终值占 EV >75%、隐含 P/FCF 界外 [5,90] 为 red（服务层打回判断层一次）；
  隐含 P/adj_ni 界外 [6,60]、方法离散 >2x、base 偏离现价 >±35% 为 yellow（报告红旗区展示）
- 引擎输出增加顶层 `semantics_version` 与 meta.sotp_in_blend；v1/v2 config 的
  倍数假设不可直接对比（v1 的 pe 语义相同但无联动约束）

## v3 语义（semantics_version=3，2026-08-14）

- **判断层 PE 锚**（valuation_prompt 注入）：base 目标 PE 默认锚历史已实现 NTM PE 带
  近 3 年子窗 P50，偏离 ±15% 须在 rationale.pe 给财报证据；bear/bull 参照 P25/P75 量级。
  engine.pe_band_check 的 base 中枢检查 = 子窗 [P10,P90] ∪ P50±15% 并集，与纪律同口径
- **pe 下限带证据自适应**：锚窗 P50×1.15<8 的低倍数票，校验下限自动放宽至
  max(4, 0.6×锚窗P10)（带子即证据）；无带子回退静态 8
- 锚改变 base PE 的产生方式与目标价水平：锚前(≤v2)/锚后(v3) 样本在 trend/compare 里
  按版本隔离，连续性锚跨版本自动失效重建
- **近零利润守卫**：情景 eps1<=0 或 opm<2% 时 PE 腿 n.m. 退出综合（blend_methods 记录），
  红旗区给 P/S 参考价（facts.ps_band，不入综合）；
- **DCF 现金流锚守卫**（0023）：TTM FCF <= 2% 营收（= 『DCF权益/TTM FCF』护栏跑不起来
  的同一条谓词）、或 dcf_ps<=0、或显式期现值非正时，DCF 腿 n.m. 退出综合。校验一条腿
  的护栏无法生效时，这条腿不该有投票权。dcf_ps 仍照算、照进 valuation.json 与 DCF 页；
- **腿间倍数互校**（0023）：PE 腿目标权益换算回 EV/EBIT，与 SOTP 的 `seg1_share*m1+
  (1-seg1_share)*m2` 比，偏离 >±25% 打 🟡（AMZN 实测 +53%/+36%/+21%，META +5%/+8%/+9%）；
- **综合区间**（0023）：`scenarios[*].blend_range` = 参与综合的腿的 [min,max]，
  离散度黄旗与 Excel A26 都带上它——点估计不该被当成精度读；
- **双口径分位**（0026）：`trading_range.trailing_basis` 把 `trailing_nolag` 提成
  一等读数——NTM 口径结构性滞后约一年（四标的实测 305/325/415/423 天），trailing
  口径没有这个滞后且同样过滤。两者**并列不合并**：分母不同（未来12个月 vs 过去
  12个月），比值即 EPS 增速因子，实测极差 1.5~3.8x，单标量折算不成立，因此不提供
  任何折算或相减字段。trailing 侧自身的滞后也照报（带一次性重估的票会被同一笔
  损益把两个口径一起堵住）；
  `op1<=0` 时 SOTP 腿同样剔出（EV/EBIT 对负 EBIT 不成立）
- **未盈利标的**（2026-08-11）：opm 允许为负（下限 -1.0）；NTM 盈利为负的情景须给
  `tax=0`、`pe=0`、`m1=m2=0`（倍数法对负分子不成立），校验层强制、prompt 已写明。
  此前 `0 < opm` 与从负 FCF 率算出的空 margins 区间让这类标的必然两次 retry 后硬失败。
  引擎按上面的守卫剔腿，综合退化为 DCF；亏损情景跳过历史 PE 带比对（对已声明不适用
  的倍数比对只会产出必然的黄旗）。详见 `TUNING.md` 的「未盈利标的」
- **交易区间的口径标注**（2026-08-17）：这块最容易被误读，四件事现在都写在输出里
  （engine stdout / Excel 摘要 / 前端一行摘要三处同源）：
  1. **区间对应的是盈利窗口那 12 个月**（`trading_range.eps_window`，如
     `NTM 2026-07~2027-06`），不是"近3年"——后者是**倍数历史**的长度
  2. **倍数窗口的真实起止与滞后**（`.span`）：ntm 口径要求"该日之后满 4 个季度已披露"，
     所以**最近约一年结构性无值**。MSFT 实测标称"近3年"、实际覆盖 2023-08~2025-10、
     止于 293 天前——最近一年的倍数变化不在分布内
  3. **现价当前位置**（`.fwd_pe_now` = 价÷base 前瞻 EPS，与本带同一分母概念可直接比分位）
     与 **倍数回归归因**（`.mult_reversion_to_p50`）：区间中位相对现价的涨幅
     **按构造恒等于**倍数回归幅度（`px50/价 − 1 = P50/fwd_pe_now − 1`）。注意这句话
     成立的前提是**给定同一个 base EPS**——此时现价与中位价用同一个分母，两者之差
     只能是倍数之差、不能由盈利预测解释；但这**不等于**"与盈利预测无关"，改 base EPS
     会同比例移动中位价（`fwd_pe_now` 本身也是 价÷base EPS）。
     现价跌出 P10 / 冲破 P90 时打一条 🟡
  4. **窗口内漂移**（`.drift`）：同一条带子内"近一年观测"vs"更早观测"的 P50 分开给，
     期间 re-rating 过的票不会被平均成一个看不出分歧的中枢
- **无滞后 trailing 对照**（`pe_band.trailing_nolag`）：补上主带结构性看不见的最近一年，
  含"主带盲区那一段"的单独分位。**分母口径不同**（trailing=价÷过去12个月），成长股
  系统性高出约一个增长率——MSFT 实测同一天 trailing 39.7 / ntm 30.2 = 1.316，恰好等于
  FY2026/FY2025 EPS 之比，是算术不是巧合。因此数据层只出原始数，engine 用
  **EPS 增速**（建模 NTM EPS ÷ **GAAP** TTM EPS，字段 `trailing_ntm_eps_growth`）折成
  NTM 可比口径并标注"仅量级对照"，**任何情况下不可与主带直接相减**。
  换算因子**不能用营收增速 g**：利润率、税率、其他收益、股数变化都会让 EPS 增速与
  营收增速显著分叉；分母也必须取 GAAP 口径（带子的分母是 `NetIncomeLoss`），
  用调整后 EPS 会引入第二重错配。拿不到正的 GAAP TTM EPS 时不做换算
- **blend 权重政策**：`VALUATION_BLEND_W_PE/_DCF/_SOTP/_PTBV`（默认等权，行为不变）；
  权重随 valuation.json 进 Excel 公式与 compare/trend——改权重=改口径
- **Rule of 40 注入**：营收 TTM 增速 + 营业利润率/FCF 口径（剔 SBC 变体）进 prompt
  元数据与摘要——高倍数值不值得给的对照标尺，不执法
- **financials v2（2026-08-14）**：base P/TBV 默认锚历史带（时点流通股分母）锚窗 P50
  ±15% 证据纪律；financials 情景开通 warnings 通道（P/TBV 带检查）

## v4 语义（semantics_version=4，2026-09-06）

- **数据前置注入**（valuation_prompt，只改注入不改引擎计算）：此前 prompt 许诺的
  数据服务器有却不给，判断层徒手拼数、引擎事后打旗。v4 起 FACTS 摘要注入：
  1. **年度 FCF 利润率表**（与 engine.hist_fcf_margins 同口径，含峰值/中位与
     实际覆盖财年、缺口逐年点名）——终值 margins 的锚
  2. **OI&E 组件矩阵 + 逐季「税前−营业利润」残差行**（只列实际存在的序列，
     缺失的显式点名）——other_income 的推导基
  3. **期后 filing 索引**（报告期后提交的 424B*/S-*/8-K/SC 13*/SCHEDULE 13*/10-*，服务器实查
     EDGAR submissions、不下载文档）——post_period_capital_events 核对的线索；
     取数失败降级为显式"索引不可用"，绝不连累估值任务
- 锚的来源改变 = 语义改变（与 v2→v3 同构）：注入前(≤v3)/注入后(v4) 样本在
  trend/compare 里按版本隔离，连续性锚跨版本自动失效重建一次（预期行为）。
  financials 模式不随 v4 动（其补课单独走 fin v3，见下节）。

## v5 语义（semantics_version=5，2026-12-26）

- **天生薄利的公司**：营业利润率、FCF 率低于 2% 就剔掉 PE / DCF 腿，这条线是给「接近不赚钱」的公司
  设的。麦克森十年都在 1.5% 上下，每股盈利三十多美元，两条腿都被剔光。现在近 5 个财年都为正、最差
  一年不低于中位数一半的公司，界线改成自己中位数的一半（`steady_thin_margin`）。历史要连到最近一个财年；只看申报的历史，
  不看情景假设，判断层改不动；实际用的数在 `meta.pe_opm_floor`
- **SOTP 腿算出负数时退出综合**：营业利润为正、净负债却超过分部估值之和（CHTR 的 bear 是 −178 美元）
- **每股盈利扣优先股股息**（ORCL 2026 年发了优先股）：历史 PE 带已按归普通股净利算，两边口径一致
- **三档综合价倒挂**打全局黄旗，写明各档用了哪几种方法；不打红旗，免得为了消旗去凑假设
- 反向 DCF 的答案在 −20%~80% 以外时带 `reverse_dcf_bound`，Excel 写「高于 80%」而不是停在边上的 80.0%
- 历史表里没申报的期是空（Excel 显示横线），不再写 0

### 现价隐含年化回报（2026-12-30，**不占语义号**）

反向 DCF 固定 WACC、解起始增速；这张表固定增速和利润率、解折现率，回答「现价买入，长期年化赚多少」。
行 = 零增长 + 三情景的营收走势，列 = 三情景的 FCF 利润率路径，在「现价回报」表（紧跟摘要），字段是 `implied_return`。

怎么读（同一件事的两个方向）：

| | 问的是 | 偏贵的样子 |
|---|---|---|
| 反向 DCF 隐含增速 | 要撑住现价，营收起始增速得多快 | 高于我们假设的起始增速 |
| 隐含年化回报 | 按我们假设的增速走，现价买入平均每年赚多少 | 低于 WACC，或低于你要求的回报 |

1. 先看合理情景比自己要求的高还是低几个百分点（表里黄格可改，差距和颜色跟着变）
2. 再看悲观情景能不能接受（它不是最坏情况，实际可能更差）；三种情景隔得远，说明结果很靠增长判断
3. 这是长期平均，不是明年涨多少；假设错了，回报跟着错

例（AAPL，2026-12-29 收盘 $343.40）：现价要求起始增速 21%，我们假设 6%；按 6% 走年化约 6.0%，低于 WACC 8.5%，两边都说偏贵。

- 只作参考：不进综合、不打旗，目标价一分不变。金融股模式没有 DCF，也没有这张表
- 零增长那行的永续增速同样取 0
- 解出来的是整个企业的回报（市值 − 净现金 − 战略持股），负债高的公司不等于股东回报；FCF 没扣股权激励，偏高
- 搜索范围是永续增速 + 1pp 到 50%，以外写「低于 / 高于」；企业价值 ≤ 0、第 10 年利润率 ≤ 0、
  或现金流先正后负再转正（会有多个解）时写 n.m.
- DCF 腿没有现金流锚、被剔出综合时，表头换成红字警示（`implied_return.dcf_nm`）

### 分部对照（0023，2026-09-08，**不占语义号**）

管道此前从不取分部数据（facts.json 里一条分部字段都没有），判断层凭 SECTIONS
正文自拍 `seg1_share`，而它 `>= 0.85` 会让引擎把 SOTP 腿降级为参考项——
「本公司是单一业务」一句自我声明就能悄悄关掉一整条估值腿，校验层还只查 `0<=x<=1`。
MSFT 2026-09-08 实测就是这个形态（判断层 `seg1_share=1.0` 零理由，发行人按三分部
申报 44%/42%/14%）。

- **注入**：`build_segments` 取发行人自己申报的分部营收结构，作为「# 分部（发行人
  XBRL 申报）」块进 prompt（standard 模式）。取数失败/超时降级为显式的"无可用分部
  申报"，绝不连累估值任务——与期后 filing 索引同规格。
- **举证闸**（`_check_seg1_share`）：发行人多分部 + 最大分部营收占比 < 85% + 判断层
  给 `seg1_share >= 85%` + `rationale.sotp` 为空 → 拒收。**不做数值等式检查**：
  seg1_share 是营业利润占比、对照物是营收占比，两者合法地不同；要的是理由不是对齐。
- **呈现**（`engine.seg_share_crosscheck`）：两个口径差 >25pp 时进 `warnings_global`
  黄旗，并点明 SOTP 腿在不在综合里。

**为什么不升语义号**：v3/v4 改的是**每一个**标的的锚来源，而这条只在判断层原本
就与发行人申报矛盾时才改变输出（NVDA 94% vs 91.8%、AMZN 58% vs 57.9% 逐位不变）。
形态与 0018 幽灵 ADR 同类——修的是缺陷而非口径，同样不占语义号。真改变了综合腿集合
的那些运行，`compare.py` 的逐情景 `blend_methods` 警告本就会报。

### 战略持股（0033，2026-09-25，**不占语义号**）

AMZN 的 Anthropic/OpenAI 持股（2026-09-24 面板审计估约 $18.7/股税后）此前不进任何
一条腿：FCFF 不含重估收益、EBIT 不含营业外、`net_cash` 只收现金与有价证券。

- **口径**（与本人确认）：按资产负债表**账面值**；非上市打 20% 折价、上市不打折；
  未实现收益按 21% 计税（没给成本按全额）；**只加进 DCF 与 SOTP** 的股权价值。
  PE 腿不动——`other_income` 可能已含权益法损益、历史倍数也含部分持股定价，加进去
  有重复计算风险；诊断里给 `pe_plus_holdings` 参考数，不进综合。
- **护栏按经营价值判**：DCF 的 n.m. 闸、P/FCF、终值占比都看不含持股的 `dcf_ps_operating`。
  持股不产生 FCF，不能把一条本该退出综合的腿抬回来。方法离散度、终值敏感性、
  `blend_p_adjni` 是进综合的腿/综合价的读数，随持股变。反向 DCF 与敏感性表同 DCF 腿口径。
- **拿不准一律不计入**：两个布尔必须显式 false；XBRL 没有投资类科目可核对 → 黄旗、
  不计入；申报账面值合计超过 XBRL 投资类科目合计（`holdings_xbrl_cap`，只当上限，科目时效
  以 `data_latest` 为锚）→ 红旗打回判断层一次，仍超则不计入。
- **金额要有出处**（`holdings_evidence.py`，2026-12-15）：服务里跑的估值会把财报全文传给引擎，
  每笔账面值必须对上 XBRL 投资类科目的最新一期，或出现在全文里且挨着投资类字眼（带单位的约数
  按它的精度比，最多差 1%；表格数按表头的 millions / thousands 换算）。只在较早的财报里找到 → 计入 + 黄旗。找不到、或只对上 XBRL
  往期的数 → 该项不计入 + 红旗打回一次。加减出来的账面值用 `carrying_components_musd` 逐项核对；
  期后追加投资只认原文，找不到 → 期后部分不计入 + 黄旗。`cost_basis_musd` **不核对**（多为推算）。
  核不出的：抄了同一张表里另一笔投资的数；XBRL 没标而原文并列了两期时抄了上期的数。
- **上市状态看财报，不看申报**（2026-12-17）：最新一份财报的公允价值层级表里，这笔持股只落在
  Level 1 → 按上市算（不折价），只落在 Level 3 → 按非上市算；和申报的 `kind` 相反时改按财报的
  并出黄旗，明细里留 `declared_kind`。Level 2、跨层、没有「合计 + 三层」四列表的都不判
  （AMZN/GOOG/META/MSFT/NVDA 的写法目前都不判，仍用申报值）。
- **成本从 XBRL 推**（0034）：计量替代法的累计上调/下调/减值有标准标签，FACTS 直接给
  「非上市股权成本 ≈ 账面值 − 累计上调 + 累计下调/减值」（三项须同一期末；下调与减值取较大值
  不相加）。GOOG 推出 47,642，与附注「Total initial cost」一致；没标累计上调的（AMZN）不推。
- **期后追加投资**（`post_period_investment_musd`）：报告期后才投的现金（AMZN 6/30 后又投
  OpenAI $21.3B）不进上限核对，只在 `post_period_capital_events` 里已确认从 net_cash 扣掉的
  额度内加回；否则期后部分不计入。
- **呈现**：`meta.strategic_holdings` 明细；Excel「情景假设」B29 + DCF/SOTP 的净现金行改为
  「净现金 + 战略持股」公式，`verify_report` 多核一格；`compare` 报每股持股值变化；
  趋势视图把「含持股」样本单独分组。

- **已知现象**：`check_configs` 回放 0033 之前留档的 config 会因缺 `strategic_holdings` 报 BLOCK——
  与 0025 之前的 config 缺 `accounting_estimate_changes` 同一形态，是新增必填字段，不是规则收紧。
  回归时按报错文案区分。

**为什么不升语义号**：没申报（缺键或 `[]`）的运行逐位不变（引擎 JSON、stdout、Excel
逐格对拍过），只改变确实持有非经营性股权的少数标的；持股计入与否在 compare/trend 里
按自己的字段隔离，不需要让所有标的的历史一起断代。

## financials v3 语义（fin semantics_version=3，2026-09-06）

SOFI 实测一次 financials 运行零警告发货——standard 在 v2 就补的护栏 financials
一条都没有。fin v3 补课：

- **跨情景排序**（_validate_judgment_financials）：g / nm / pe / ptbv 须
  bear<=base<=bull——此前 bear.pe > bull.pe、倒挂的 g 全部放行（正是 v2 给
  standard 修掉的漂移放大器）
- **亏损协议**：nm 下界从 0 放宽到 -0.5；nm<=0 的情景必须 pe=0。旧下界让
  「刚扭亏 fintech 的 P20 bear 现实上是亏损」无法表达，prompt 还推着模型
  『压到微利』——假微利 × 15-30x PE 静默进综合（standard 的 COIN 微利除法
  事故同型）。引擎把 nm<=0 / eps1<=0 的 PE 腿标 n.m. 剔出综合（blend_methods
  记录），综合退化为 P/TBV 单腿；**微利守卫**：0<nm<1% 同样 n.m.（黄旗）
- Excel 综合公式与引擎 blend_methods 同构（PE 腿 n.m. 时 verify_report 不假 FAIL）
- **基线护栏补齐**（engine fin 分支此前在所有 base 级护栏之前 return）：
  时效检查（vintage_warnings——银行/券商/fintech 恰是 10-Q 滞后重灾区，fin 无
  net_cash，锚退到 TBV 口径）、base 综合偏离现价 ±35% 黄旗、方法离散度 >2x 黄旗、
  目标 PE 的历史带比对（pe_band 对 fin facts 本就生成，此前只查了 P/TBV 腿）
- **连续性锚持久化**：写路径去掉 mode=="standard" 门禁（load 路径早就支持 fin
  语义，写路径不写=fin 自动连续性结构性 no-op），gate-clean 判据不变
- 综合目标价的产生方式结构性改变：fin v2 样本与 v3 在 trend/compare 里按版本
  隔离，连续性锚跨版本自动失效重建一次（预期行为）

## financials v4 语义（fin semantics_version=4，2026-12-26）

- **都按归普通股算**：有形账面值减优先股（GS 占权益 12%），每股盈利和 ROTE 减优先股股息
  （`preferred_dividends_ttm` = 净利 − 归普通股净利；季报不标的公司，如花旗，用上一份年报的差额）。
  历史 PE / P/TBV 带同一口径。判断层给的 adj_ni、nm 是扣股息之前的归母净利，由引擎统一扣
- **每股有形账面值的分母**要和权益同期、大于 0，按 ADR 比例折算；不合格就退回加权稀释股数并打黄旗
  （IBKR 的时点股数停在 2015 年，HOOD 最后一期是 0，以前直接崩溃）
- **有形账面值为负、或不到股价的 1/25**（靠收购长大的券商）：P/TBV 腿退出综合

## 判断层检查清单（写 config 前必做）

1. **一次性项目**：逐季对比净利 vs 营业利润，异常季度去财报里找原因（税务法案、投资重估、
   减值、出口管制费用），调整后再算 TTM EPS
2. **分部数据**：10-K/10-Q 的 Segment 附注（XBRL companyfacts 没有分部数据）
3. **净现金**：XBRL 的 instant 标签常滞后，以最新 10-Q 的流动性章节原文为准
4. **周期股**（内存/油气等）：bear 必须建模完整下行段；PE 用峰值利润低倍数
5. **前瞻信息**：资本开支指引、客户预付款、产能投放时点——都在 10-Q MD&A 里
