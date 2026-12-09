# LESSONS · 测试、重构、工程流程

格式和写法见 [LESSONS.md](../../LESSONS.md)。按日期从早到晚。

---

## 2026-10-19 · 增发 patch：pytest 1028 条全绿，财务图表页一行 JS 都没跑

### 现象

「最近定价增发 + ATM」一行的 patch（基座 a98398c，#35）打到 main（e76c940）上，三处文本冲突解完，
pytest 1028 passed。打开 `dashboard.html?ticker=RKLB`：代码框是空的，一个请求都没发，图表、内部人
卡片、增发行全空。控制台：`Uncaught SyntaxError: Identifier 'fmtShares' has already been declared`。

### 机制

patch 在 `dashboard.js` 顶层加了 `function fmtShares(n)`（万股/亿股，空值返回 null）；#36 的内部人
卡片早就有 `const fmtShares = (v) => …`（千分位整数，空值返回「—」）。同一作用域里 `function` 和
`const` 同名是解析期错误：整份脚本在执行前就被拒，**坏的不只是增发那一行，是整页**。两个函数口径
不同，不能合并成一个。

### 为什么没早发现

- patch 作者在 a98398c 上验证：那时还没有内部人卡片，没有重名，页面实测正常。
- `git apply --3way` 只对文本冲突报警。两个 `fmtShares` 相隔约 380 行，各自落在没冲突的区域，
  git 看不出这是语义冲突。
- pytest 全是 Python，`static/*.js` 不在任何测试的覆盖面里。「全绿」对前端没有任何信息量。

### 改了什么

- patch 的两个格式化函数改名 `fmtSharesCn` / `fmtUsdCn`（顺带避开和全局 `fmtUSD` 只差大小写）。
- 新增 `tests/test_static_js.py`：`static/*.js` 逐个跑 `node --check`，没有 node 时跳过。
  变异检查（临时副本）：把重名放回去、或留一行冲突标记，测试都会挂；对照组通过。

### 可复用的规则

- **合并前端改动后，「pytest 全绿」只说明 Python 没坏。** 前端至少要过一次语法检查，再在浏览器里
  打开一次页面、看一眼控制台。
- **基座落后的 patch，文本冲突解完还要查语义冲突**：顶层同名函数、重复的元素 id、同一个 state 字段。
  `dashboard.js` 是多张卡片共用一个顶层作用域，新卡片的辅助函数要起不会撞名的名字。

---

## 2026-12-09 · 拆包时 try 里的延迟导入留着旧路径，测试几乎抓不到

### 现象

`app/` 拆成 core / services / mobile 三个子包时，`valuation/pe_rank.py` 在函数里
`from app import mobile_store`（外面包着 try/except，失败只打一行「这次不算额外的票」）。
如果这行没改，线上每天的 PE 批量表会悄悄不算手机用户加的票，网页和 import 都不报错。
这次只因为恰好有一个用例走到了这条分支才变红。

### 原因

- 函数体里的 import 只在走到那一行时才执行；包在 try/except 里，失败被当成「数据源暂时不可用」。
- 跨包引用（valuation/、scripts/ → app/）不在 app/ 里，按 app/ 搜旧名字时容易漏。

### 可复用的规则

- 挪模块之后，全仓库（不只 app/）按旧的点分路径和 `from app import 旧名` 各搜一遍。
- 已固化为：`tests/test_import_paths.py` 按语法树核对全仓库每一条 `from app...` 导入
  （含函数里的延迟导入），模块或名字不存在就红。

---

## 2026-12-09（续）· 按语法树拆文件时，`a, b = 0.08, 0.01` 这种常量会被漏掉

### 现象

把 valuation_service 的 ADR 校准函数搬到 valuation_adr.py 时，`_ADR_FRAC_TOL_SIMPLE,
_ADR_FRAC_TOL_TIGHT = 0.08, 0.01` 这一行留在了原文件，搬走的函数里这两个名字成了未定义。
那条分支只在 ADR 比例落进分数窗口时才会走到，测试和 import 检查都不会立刻变红。

### 原因

拆分脚本只认 `名字 = 值` 的赋值；左边是元组的赋值没被算成「定义了这两个名字」，依赖图里也就没有它们。

### 可复用的规则

- 拆完跑一遍 pyflakes：未定义名字、没用到的 import 都会列出来（这次就是这样抓到的）。
- 再逐条核对原文件的每个顶层语句在新文件里出现且只出现一次（按源码原文比对）。
