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

---

## 2026-12-25 · 一只票查不到，整个 PE 任务当场退出：SystemExit 不是 Exception

### 现象

全仓库审查时发现：手机用户往自选里加一只 SEC 代码表里没有的代码（`BRK.B`、多数 ETF、打错的代码），
每天的 `valuation/pe_rank.py` 写完主表后，算到这只票就整个退出。别人加的票和 SPY/QQQ 的合成 PE 都不再更新；
只要这只票还在名单里，天天如此。`except Exception` 就写在外面，看上去是兜住了的。

### 机制

- `pe_band.resolve_cik` 查不到时抛 `SystemExit`（它原来只给命令行用，图省事），而 `SystemExit` 是
  `BaseException` 的子类，`except Exception` 接不住。
- `ref_table.fetch_consensus` 也抛 `SystemExit`，那一处早就踩过、写成了 `except (SystemExit, Exception)`；
  同一个函数里的另一处没跟着改。
- 同一段代码还有个反方向的洞：真被接住的失败（Yahoo 限流）会写成一行「取不到」，盖住昨天算好的数；
  全部失败时写出一张全空的新表，把好表顶掉，退出码还是 0。

### 为什么没早发现

- 测 `main()` 的用例都把 `collect` 整个换成假的，假的那个只会返回数据，从不抛异常。真的 `resolve_cik`
  没有任何测试走到过。
- 主表先落盘，网页那张表天天是新的；旧的是手机上别人加的票，没人会去对日期。
- 任务在 crontab 里跑，退出了只在日志里留一行。

### 改了什么

- `resolve_cik` 改抛 `NoSecData`（`RuntimeError` 的子类）；`BRK.B` 按 `BRK-B` 去查，Yahoo 那边同样。
- `collect` 把什么异常都变成一行 `skip`，包括 `SystemExit` 和没料到的（后者在日志里留完整堆栈）。
- 没取到的票沿用上一份里的那一行，带上原来的日期；一只都没取到就不写新表、退出码非 0。
- 新增 `tests/valuation/test_pe_rank_failures.py`：只把网络换成假的，其余都走真代码（在改之前的代码上跑是红的）。

### 可复用的规则

- **给库函数用的错误不要抛 `SystemExit`**，只在命令行入口转换。批量循环里兜底写 `except (SystemExit, Exception)`。
- **测批量任务时，假的只换到网络那一层**，并且至少放一条会失败的输入。把处理单条的函数整个换掉，
  等于没测「一条失败会怎样」。已固化为 `test_pe_rank_failures.py`。
- **每次整个覆盖的结果文件，写之前先想：这次全失败了会怎样。** 坏的新文件比没有新文件更糟。

---

## 2026-12-25（续）· 限制写了，但排在了要防的那件事后面

### 现象

全仓库审查时发现两处限制没起到该起的作用：请求限流和字段长度检查，排在整个请求体收完、解析完之后；
登录的「连错 5 次就锁」，次数是验完密码才写回去的，同时来的请求读到的都是同一个旧次数。

### 机制

- FastAPI 先读完并解析请求体，再跑依赖和字段校验。所以写成依赖的限流管不到「收」和「解析」这两步。
- 「读次数 → 花 0.2 秒算摘要 → 写回次数 + 1」中间没有锁，并发时后写的盖掉先写的。

### 为什么没早发现

- 测试都是一个接一个地发小请求，两个问题都要同时发、或者发大的才看得到。

### 改了什么

- `app/core/body_limit.py`：最外层的 ASGI 中间件，超过 64 KB 回 413，按实收字节数算；WebSocket 用 uvicorn 的
  `--ws-max-size`；账号接口的文本字段都加长度上限。
- `store.login` 先在写事务里把次数加一并提交，再验密码，验对了撤掉自己那一次；算摘要时不拿写锁。

### 可复用的规则

- **限制要排在它要防的那件事前面。** 加限制时先问：走到这一行之前，已经花掉了什么。
- **次数类的限制先占名额再做事**，做成了再退；不要做完才记。
- 已固化为 `tests/core/test_body_limit.py`、`test_deploy_flags.py::test_server_caps_websocket_messages`、
  `test_mobile_login_hardening.py::test_parallel_guesses_are_all_counted`。

---

## 2026-12-26 · 部分失败时，提示、缓存、停手三件事要一起改

**现象**：SEC 限流时，内部人那块写着「刷新可补齐」，刷新一小时都是同一份残缺结果；增发那块少读一份招股书，页面却写「最近
定价增发是去年」；代码表过期后刷新失败，整站 500，而内存里明明有昨天的表。

**机制**：每个取数函数都做了「单份失败就跳过」，但跳过之后没人管：结果照样按完整的缓存一小时，缺了哪份只在日志里，
对方已经在拒绝了还逐份往下试。各模块又各自掐间隔，几块卡片同时加载就超过 SEC 每秒 10 次的上限，自己招来限流。

**改了什么**：全进程共用一个 SEC 请求间隔（`valuation/sec_rate.py`）；没取全的结果只缓存 90 秒；连着几份失败就停手，
用已经取到的；缺的份数传到页面。SEC 出错统一转成一句中文，不再是光秃秃的 500。网页脚本加了能真跑起来的测试
（`tests/test_web_pages.py`），之前只查语法。

**教训**：
- **写「容错」时把三件事一起想**：用户看到什么、这份残缺结果留多久、对方在拒绝时还发不发。
- **限速要按对方怎么数来做**：SEC 按 IP 数，就只能有一个间隔，不能每个模块一个。

已固化为：tests/services/test_sec_requests.py、tests/valuation/test_fetch_insider.py、tests/services/test_offering_service.py。
