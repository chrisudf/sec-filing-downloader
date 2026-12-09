# 路线图 / TODO

按领域分在 `docs/todo/` 下；这里只留已完成的 v0.1 和部署。下表的「未完成」是该节 `- [ ]` 的条数。

| 节 | 文件 | 未完成 |
|---|---|---|
| 📦 v0.2 — 文件体验增强 | [web](docs/todo/web.md) | 7 |
| 📊 v0.3 — 财务数据提取（估值的地基） | [valuation](docs/todo/valuation.md) | 2 |
| 🎯 v0.4.5 — 基本面变化追踪（价值投资主线） | [valuation](docs/todo/valuation.md) | 3 |
| 💰 v0.4 — 估值分析 | [valuation](docs/todo/valuation.md) | 12 |
| 🤖 判断层多 LLM 支持 | [valuation](docs/todo/valuation.md) | 4 |
| 🔍 v0.4.1 — 「XBRL 算得出、附注才解释得清」的盲区（2026-09-19 立项） | [valuation](docs/todo/valuation.md) | 1 |
| 📐 v0.4.2 — PE 带滞后（2026-09-19 查清，下一个 PR） | [valuation](docs/todo/valuation.md) | 2 |
| 🧾 v0.4.3 — IBM 暴露的数据缺口（2026-09-23） | [valuation](docs/todo/valuation.md) | 6 |
| 🧾 v0.4.4 — AMZN 面板审计（2026-09-24） | [valuation](docs/todo/valuation.md) | 7 |
| 📋 watchlist PE 分位批量表（`valuation/pe_rank.py`，2026-09-24） | [valuation](docs/todo/valuation.md) | 7 |
| 🧮 XBRL 股数量纲错（MCD，2026-09-29，见 LESSONS.md） | [valuation](docs/todo/valuation.md) | 3 |
| 🌐 ADR 比例标定（2026-09-30，SKM/GOTU/HDB 核 20-F 封面） | [valuation](docs/todo/valuation.md) | 4 |
| 🌍 外国发行人财务图表（2026-11-30，TSM / ASML 看不了） | [web](docs/todo/web.md) | 7 |
| 🕵️ 内部人交易卡片（2026-10-05，`feat/insider-card`） | [web](docs/todo/web.md) | 12 |
| 🏗️ FCF 扣融资租赁本金（2026-10-23，`feat/fcf-finance-lease`） | [valuation](docs/todo/valuation.md) | 2 |
| ⏸️ 暂缓：财报速报 + 持仓风险提醒（2026-12-04 定，PR #47 不合并） | [mobile](docs/todo/mobile.md) | 4 |
| 📈 财报速看：评测集 + 对比上季指引（2026-12-07 记，建议先 5 后 4，顺序未定） | [mobile](docs/todo/mobile.md) | 2 |
| 📵 TickerWing 公开上架前：去掉实时行情（2026-12-05 定） | [mobile](docs/todo/mobile.md) | 1 |

## ✅ v0.1 — 搜索 · 下载 · 重命名（已完成）

- [x] ticker → CIK 查询（SEC company_tickers.json，24h 缓存）
- [x] 公司信息卡：名称 / 交易所 / 官网 / 投资者网站 / 最新财报日期
- [x] 10-K / 10-Q / 20-F / 6-K 按季度区间批量下载（支持"到最新"）
- [x] 超出最近 1000 条提交时自动拉取历史分页
- [x] 统一重命名 `代码_表单_报告期.htm` + zip 打包 + manifest.csv 溯源
- [x] SEC 合规：User-Agent 带邮箱、0.12s 请求间隔、单次 60 文件上限
- [x] 深色单页前端（中文，无构建步骤）
- [x] 快捷模式「最新一份 / 最新两份」（默认最新一份，每种类型各取最新 N 份）

## 🚀 v0.5 — 部署与产品化

- [ ] 部署到 Railway / Fly.io（参考站即 Railway）
- [ ] 简单访问控制（密码或邀请码）
- [ ] 请求日志与失败重试
- [ ] 移动端适配微调
- [ ] （可选）Stripe 付费墙，复刻参考站商业模式
