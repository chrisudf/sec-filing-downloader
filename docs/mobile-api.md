# 手机接口（`/api/m/*`）

给手机 app 用的一组接口：每屏一个请求，全部按登录用户取数。代码在
`app/mobile/routes/`（路由，按账号 / 管理员 / 自选 / 个股数据分文件，`app/mobile/api.py` 合成一个）、`app/mobile/view.py`（按用户的价值区重贴状态，纯函数）、
`app/mobile/store.py`（用户、token、各自的名单和价值区，SQLite）。

自选、动态、个股卡片只读 scanner 和 PE 批量表已经落盘的文件，不联网。要联网的：财务、分部、内部人、增发去 SEC；
报价、走势图、图标去各自的上游（见下面各节），都有缓存。

财务接口会去 SEC 取数，和网页端 `/api/financials`、`/api/segments` 共用同一份缓存和同一套口径
（`financials_service._reshape`、`segments_service.segments`），这里只裁掉手机用不到的字段、
加上登录。口径要改就改那两个服务，手机和网页一起变。只有年度数据的外国发行人按季度要会回
404 + `code: "annual_only"`，app 收到后自动改要年度。

## 接口

| 方法 | 路径 | 用途 |
|---|---|---|
| GET | `/api/m/me` | 我是谁、最近一份扫描的时间 |
| GET | `/api/m/me/watchlist` | 自选页：名单、每只票一行、市场状态 |
| PUT | `/api/m/me/watchlist` | 整份替换名单 `{"tickers": [...]}` |
| DELETE | `/api/m/me/watchlist` | 回到默认名单 |
| PUT | `/api/m/me/zones/{ticker}` | 填自己的价值区 `{"lo": .., "hi": ..}` |
| DELETE | `/api/m/me/zones/{ticker}` | 清掉自己填的，回到默认区间 |
| GET | `/api/m/ticker/{ticker}` | 个股卡片 |
| GET | `/api/m/feed` | 动态：最近一份扫描里和我名单有关的事 |
| GET | `/api/m/feed?days=14` | 动态带历史：最近 N 天（1–14）各份扫描里的事，每条多 `ts`、`scan`，回应多 `history_days`、`history_from`、`history_truncated`（见下面「动态的历史」） |
| GET | `/api/m/company/{ticker}` | 加票前查一下这个代码 → `{"ticker", "name", "found", "in_scan", "table_loaded"}`；查不到不报错（ETF、指数可能不在表里），让不让加由用户定 |
| GET | `/api/m/company/search?q=apple&limit=10` | 按公司名或代码找票 → `{"results": [{"ticker", "name"}], "table_loaded"}`（见下面「按公司名找票」） |
| GET | `/api/m/quotes?tickers=A,B` | 实时报价：现价、涨跌、盘前 / 盘后价、交易时段（见下面「实时报价」） |
| WS | `/api/m/stream` | 推送报价：有成交就推，每秒最多一次（见下面「推送报价」） |
| GET | `/api/m/me/notify` | 推送：服务器开没开（`server_enabled`）、盘中提醒开没开（`alerts_enabled`）、我登记了几台设备、各类别开关（`prefs`，含 `zone_live`、`brief`）、静音时段 |
| PUT | `/api/m/me/notify` | 改类别开关和静音时段，只改给了的项 `{"calendar": true}`、`{"quiet": {"start": "22:00", "end": "07:30", "tz": "Australia/Brisbane"}}`；`{"quiet": null}` 取消 |
| GET | `/api/m/me/alerts` | 价格提醒 → `{"alerts": [{"id", "ticker", "kind": "above"\|"below", "price", "created", "triggered_at"}], "max": 50, "server_enabled"}`（见下面「盘中提醒」） |
| POST | `/api/m/me/alerts` | 加一条 `{"ticker", "kind", "price"}` → 同 GET；填得不对 400，满 50 条 400 `code=alert_limit`，和一条还在等的一模一样 400 `code=alert_duplicate` |
| DELETE | `/api/m/me/alerts/{id}` | 删一条 → 同 GET；不是自己的 / 没有回 404 |
| POST | `/api/m/me/alerts/{id}/rearm` | 触发过的重新打开，接着等 → 同 GET；没有回 404，已经有一条一样的在等回 400 `code=alert_duplicate` |
| PUT | `/api/m/me/devices` | 登记这台设备 `{"token": "ExponentPushToken[..]", "platform": "ios"}`；安卓可多带 `"fcm"`（Firebase 设备号，见「推送」） |
| DELETE | `/api/m/me/devices/{token}` | 注销这台设备 |
| GET | `/api/m/financials/{ticker}?freq=&years=` | 财务图表：营收 / 利润 / 利润率 / EPS / 现金流 / 现金与债务 |
| GET | `/api/m/segments/{ticker}?freq=&years=` | 分部营收（首次要逐份解析申报，约 10–60 秒）。每根轴除了 `series`、`total`，还带和 `periods` 等长的 `reconciled`（各项加起来等不等于总营收；没有总额可比时 `null`）、`derived`（这一季是年度减前三季推出来的），以及 `note`（对不上时的一句说明，没有就是 `null`） |
| GET | `/api/m/insider/{ticker}` | 内部人交易，近一年 → `{"ticker", "name", "since", "summary", "rows", "warning"}`。`rows` 每行 `date`、`filed`、`owner`、`role`、`kind`、`kind_label`、`shares`、`price`、`value`、`indirect`、`url`。和网页那张卡片同一份数据，不带股价序列；第一次要逐份读 Form 4 |
| GET | `/api/m/offering/{ticker}` | 增发和 ATM → `{"ticker", "headline", "lines", "caveats", "warning"}`：一句话、几行明细（`{"text", "url"}`）、注意事项。文案和网页端一致 |
| GET | `/api/m/chart/{ticker}?range=` | 价格走势，`range` = `3M` / `6M` / `1Y` / `5Y` → `{"ticker", "range", "dates", "close", "sma20", "sma200"}`，几个数组等长，均线不够长的地方是 `null`；取不到回 502 |
| GET | `/api/m/earnings/{ticker}` | 财报速看：最近一份业绩新闻稿的实际数、和预期差多少、要点；下次财报前的预期（见下面「财报速看」） |
| GET | `/api/m/13f/{ticker}` | 13F 大佬动向：跟踪的管理人上一季建 / 加 / 减 / 清（见下面「13F 大佬动向」）；数据还没生成回 503 |
| GET | `/api/m/logo/{ticker}` | 标的图标，128×128 PNG。**不用登录**；没有回 404 |

请求头带 `Authorization: Bearer <token>`，没有或不对一律 401（注册、密码登录和图标三个接口除外）。

账号相关：

| 方法 | 路径 | 用途 |
|---|---|---|
| POST | `/api/m/auth/register/start` | 邮箱注册第一步 `{"invite", "username", "password", "email"}`：查邀请码、用户名、邮箱都能用就发 6 位验证码到邮箱（30 分钟有效），**还不开号、不用掉邀请码** → `{"sent", "minutes"}` |
| POST | `/api/m/auth/register/verify` | 第二步 `{"email", "code"}`：码对了才开号（邮箱记成已验证）、用掉邀请码 → `{"token", "user"}`；同一个来源 IP 错 5 次停 15 分钟，总共错 20 次这次注册作废 |
| POST | `/api/m/auth/register` | 老的直接注册 `{"invite", "username", "password"}` → `{"token", "user"}`。服务器开了邮件时一律回 400 `code=need_email`（老版本 app 提示升级），没开邮件时照旧能用 |
| POST | `/api/m/auth/login` | 密码登录 `{"username", "password"}` → `{"token", "user"}` |
| POST | `/api/m/auth/logout` | 作废当前这个 token，它登记的推送设备一起摘掉 |
| GET | `/api/m/me/sessions` | 我在哪些设备上登录着 → `{"sessions": [{"id", "created", "last_used", "current"}]}`，最近用过的在前；`id` 是 token 摘要的前 12 位，`current` 标出发请求的这一台。`last_used` 一小时最多刷新一次 |
| DELETE | `/api/m/me/sessions/{id}` | 让那一台退出 → `{"ok": true}`；是当前这台回 400 `code=current_session`（用 `/auth/logout`）；没有这个编号回 404 |
| POST | `/api/m/me/sessions/revoke-others` | 除了这一台全部退出 → `{"ok", "revoked", "reregister"}`；`reregister` 为真时 app 要把本机的推送重新登记一次（见下面「登录设备」） |
| POST | `/api/m/me/reauth` | 再确认一次是本人 `{"password"}`（没密码、绑了 Google 的带 `{"id_token"}`）→ `{"ok", "minutes"}`：当前这个登录在 `minutes`（10）分钟内算「刚确认过」，管理员的写操作要它 |
| POST | `/api/m/me/password` | 改密码 `{"old", "new"}` → `{"ok", "reregister"}`；别的设备的 token 一并作废，推送登记一起摘（含升级前分不清是哪台的老登记；`reregister` 为真时 app 把本机重新登记一次，同 `revoke-others`） |
| POST | `/api/m/me/delete` | 删除账号 `{"password"}`（没设过密码的 Google 用户改带 `{"id_token"}`）；这个人的所有数据一并删掉 |
| POST | `/api/m/auth/reset` | 凭重置码（管理员给的或邮件收到的）设新密码 `{"username", "code", "password"}`（`username` 的值可以是用户名，也可以是绑定的邮箱） → `{"token", "user"}`；别的设备全部退出 |
| GET | `/api/m/auth/config` | 登录页开哪些按钮 → `{"google_client_id", "mail", "signup_email"}`，不用登录。`signup_email` 为真时注册走上面两步（老服务器没有这个字段） |
| POST | `/api/m/auth/google` | Google 登录 `{"id_token"}` → `{"token", "user"}`；没对应的账号回 409 `code=need_invite`，再带 `{"invite", "username"}` 开号 |
| POST | `/api/m/auth/forgot` | 忘记密码 `{"login": 用户名或邮箱}`：给绑定的邮箱发重置码；有没有这个人回应都一样 |
| POST | `/api/m/me/google` | 绑定 / 换绑 Google `{"id_token", "password"}`；没密码的人换绑时带 `"reauth_id_token"`（现在绑着的那个 Google 账号刚拿到的 ID token）代替密码 |
| POST | `/api/m/me/google/unlink` | 解绑 Google `{"password"}`（没密码的不能解绑） |
| POST | `/api/m/me/email` | 绑定 / 换绑邮箱 `{"email", "password"}`（没密码、绑了 Google 的带 `"id_token"` 代替）：发 6 位验证码 |
| POST | `/api/m/me/email/verify` | 填验证码 `{"code"}`，对了邮箱才生效 |
| POST | `/api/m/me/email/remove` | 解绑邮箱 `{"password"}`（或 `{"id_token"}`） |
| DELETE | `/api/m/me/google`、`/api/m/me/email` | 老版本 app 的解绑，带不了密码：只对既没密码也没绑 Google 的账号放行，其余回 400 `code=reauth_required` |

管理员（`is_owner`）才能用的，别人调回 403。**会改东西的那几个**（发 / 改 / 作废邀请码、生成重置码、
让人退出、停用、删除）还要求当前这个登录刚确认过是本人，否则回 403 + `code: "reauth_required"`
（见下面「管理员的写操作要先确认」）；两个 GET 不用：

| 方法 | 路径 | 用途 |
|---|---|---|
| GET | `/api/m/admin/invites` | 邀请码列表，新的在前：`id`（摘要前 12 位）、`note`、`created`、`permanent`、`expires`（永久码给 2100-01-01，老 app 照常比大小）、`used_by`、`used_at` |
| POST | `/api/m/admin/invites` | 发一个邀请码 `{"note": "给妈妈", "permanent": false}`（备注最多 60 字；`permanent` = 不过期，仍然只能注册一个账号）→ 同上一行的字段加 `code`。**明文只给这一次** |
| PATCH | `/api/m/admin/invites/{id}` | 没用过的码改成永久 / 改回按天过期 `{"permanent": true}` → 改后的这一条；改回时仍从生成那天算，超过了立刻失效；用过的或找不到回 404 |
| DELETE | `/api/m/admin/invites/{id}` | 作废一个还没用的邀请码；用过的或找不到回 404 |
| GET | `/api/m/admin/users` | 用户列表：`id`、`name`、`is_owner`、`created`、`last_seen`（最近用 token 的时间）、`sessions`（登录着的设备数）、`devices`（登记推送的设备数）、`has_password`、`disabled`（停用了没有）、`me` |
| POST | `/api/m/admin/users/{id}/reset-code` | 给这个人生成重置码 → `{"code", "name", "minutes"}`；之前没用的作废；停用的账号回 400（先恢复）；别的管理员回 400（在服务器上用命令行 `set-password`） |
| POST | `/api/m/admin/users/{id}/sign-out` | 让这个人所有设备退出登录、删掉他的推送设备（手机丢了时用）；不能对自己、对别的管理员用（400） |
| POST | `/api/m/admin/users/{id}/disable` | 停用 / 恢复 `{"disabled": true}` → `{"ok", "disabled", "revoked"}`。停用 = 全部登录作废、推送设备摘掉、没用的重置码和邮箱验证码作废，之后密码、Google、重置码都登录不了（403 `code=account_disabled`「账号已停用，找管理员」）；名单、价值区、设置留着，恢复后重新登录接着用。不能对自己、对别的管理员用（400） |
| POST | `/api/m/admin/users/{id}/delete` | 删号 → `{"ok", "name"}`：和本人在 app 里删号删的是同一批东西，找不回来。不能对自己、对别的管理员用（400） |
| GET | `/api/m/admin/earnings` | 财报速看的状态：轮询在不在跑、模型配了哪家、最近 10 份各自的结果和用量 |
| POST | `/api/m/admin/earnings/run` | `{"ticker"}`：现在就把这只票最近一份业绩 8-K 跑一遍（不推送）。配好 key 后用它确认整条链是通的 |

## 用户、token 和密码

两种进门方式，可以并存：

**自己用**：在服务器上用命令行建用户、发 token，app 里选「用 token」登录。

**给别人用**：发一个邀请码，对方在 app 里用邀请码注册、自己设用户名和密码，之后用密码登录。

```bash
python -m app.mobile.store add-user alice --owner   # 打印一次 token，之后查不回来
python -m app.mobile.store new-token alice          # 再发一个
python -m app.mobile.store revoke-tokens alice      # 作废这个用户的全部 token，并删掉他的推送设备
python -m app.mobile.store set-password alice       # 给命令行建的用户设密码（从终端读，不回显）
python -m app.mobile.store add-invite 给朋友      # 发一个邀请码：一次性，30 天内有效
python -m app.mobile.store add-invite --permanent 给家人   # 永久有效（仍然只能注册一个账号）
python -m app.mobile.store make-permanent ID      # 没用过的码改成永久；make-expiring 改回 30 天（ID 见 list-invites）
python -m app.mobile.store list-invites
python -m app.mobile.store list-users
python -m app.mobile.store backup /app/jobs/backup-tmp/x.db   # 在线备份 + 完整性检查
```

（容器里就是 `docker compose exec sec-downloader python -m app.mobile.store ...`。）

规则：

- 用户名 3–32 位，字母、数字和 `. _ -`，不分大小写。密码 8–200 位，不强求大小写和符号。
- token 和邀请码只存 SHA-256；密码存 scrypt（每人一个随机盐）。参数是 N=2^15、r=8、p=3
  （OWASP 现行建议里的一档，一次约 32 MB 内存、0.2 秒，同时最多算两个），跟着每条记录存在
  `credentials.kdf` 里。老库里的是 N=2^14、r=8、p=1 算的：照样能登录，本人下次用密码登录
  成功时顺手按现行参数重算，不用谁动手。以后要再调，改 `mobile_store.KDF` 一行。
- 每登录一次发一个新 token（一台设备一个）。退出登录作废当前这一个；改密码作废别的设备的；
  也可以在「登录设备」里单独让某一台退出（`/me/sessions`）。
- 同一个来源 IP 对同一个用户名密码连错 5 次，这个来源锁 15 分钟（锁着的时候密码对也不行）。
  只锁试密码的那个来源：按用户名锁的话，知道用户名的人随便输几次错密码就能把本人一直挡在
  外面。另有一道兜底防换着 IP 试：一个用户名 15 分钟里不分来源总共错 50 次，所有来源都停到
  这一窗结束（429），这期间本人可以走邮件找回 —— 重置成功会把这些计数清零。来源 IP 的认法
  和限流一样（`MOBILE_TRUST_PROXY`）：服务在反向代理后面却没开它的话，所有人看起来是同一个
  来源，就退回到按用户名锁。用户名不存在和密码不对回同一句话，邀请码不存在 / 用过 / 过期
  也回同一句话。次数在验密码之前就先记上，验对了再撤掉，所以同时发很多个请求也多试不了。
- 验密码要排队（同时最多算两个），排了 3 秒还没轮到就回 503「服务器正忙」，不算密码输错。
- token 闲置 90 天（`MOBILE_TOKEN_IDLE_DAYS`）没用过就作废，要重新登录；用一次就续上。
  它登记的推送设备一起摘掉：三个月没打开过 app 的手机不再收通知，打开重新登录就好。
  「最近用过」一小时最多记一次。
- **忘了密码**：管理员在 app 的设置 → 管理里给他生成一个重置码（8 位，去掉了 0/O/1/I/L 这类
  容易看错的字符，不分大小写），发给他；他在登录页「忘记密码」里填用户名、重置码、新密码。
  重置码 15 分钟有效、只能用一次，一个人同时只有一个有效的。同一个来源 IP 输错 5 次停这个来源
  15 分钟（429），码不作废，各个来源互不影响。重新生成一个就从头数。
  改了密码、换了或解绑了邮箱，没用的重置码一起作废。
  重置成功后他别的设备全部退出，连错锁定清零；邮箱和账号邮箱不同的 Google 绑定也解掉（通知邮件里
  会说），要用就重新绑一次。重置码只存 SHA-256。
- 删号要再输一次密码，删掉这个人的名单、价值区、设备、通知设置和推送记账。命令行建的、
  没设过密码的账号不能在 app 里删。

为什么还是邀请码而不是开放注册：开放注册等于谁都能来占服务器的 SEC 配额和 Yahoo 的个人使用额度。
Google 登录只是换一种进门方式，第一次用 Google 登录的新人照样要邀请码。

### Google 登录

app 用原生 Google 登录拿到 ID token 交给服务器，`app/mobile/google.py` 用 Google 的公钥验签名、
过期、签发方，`aud` 必须在 `MOBILE_GOOGLE_CLIENT_IDS` 里。通过后认 `sub`（Google 账号编号）；
`email` 只在 Google 说验证过时才用。对应到人的顺序：绑过这个 `sub` 的人 → 没绑过但邮箱和某人
**验证过**的邮箱相同（两边都验证过，当成本人，顺手绑上）→ 都没有就要邀请码开号（不设密码，
Google 邮箱记成他的邮箱）。按邮箱自动绑上的会给账号邮箱发一封通知；这个人自己解绑过 Google、或者
已经绑着另一个 Google 账号时不自动绑，回 400 让他先用原来的方式登录，再到「设置 → 登录方式」里绑。没密码的人改密码 / 删号 / 换绑时重新用 Google 确认一次代替密码；没设密码不能
解绑 Google（不然再也登不进来）。

### 绑定邮箱和邮件找回

邮箱要先发 6 位验证码（30 分钟有效，错 5 次作废，一分钟内不重发）填对了才生效，一个邮箱只能绑
一个人。忘记密码时填用户名或邮箱，服务器给绑定的邮箱发重置码（和管理员生成的是同一种码、同样
15 分钟有效），之后照旧走 `/auth/reset`。找不到人、没绑邮箱、发信失败，回应都一样，不让人试出谁有
账号；信在回应之后才发，快慢也一样。发信走 Resend（`app/mobile/mail.py`），没配 key 时这几个接口回 503，app 里显示未开通，
管理员重置码照常能用。

### 敏感操作要再确认一次

改密码、删号一直要原密码。绑定 / 换绑 / 解绑邮箱和 Google 也一样：只拿着登录 token 不够。
原因是这几样改了以后就能走「忘记密码」（把重置码发到自己绑上去的邮箱）或「用 Google 登录」
把号整个拿走，等于绕过了改密码要原密码那道关 —— 手机没锁屏被人拿到、或者 token 泄露时就是这样。

- 有密码的人带 `password`；没设过密码、绑了 Google 的人带刚重新登录拿到的 Google ID token
  （`/me/email`、`/me/email/remove` 里叫 `id_token`；`/me/google` 里 `id_token` 已经是要绑上来的
  那个账号，所以叫 `reauth_id_token`）。重绑同一个 Google 账号什么都没变，不用再确认。
- 没带：400 + `code: "reauth_required"`；带了不对：400 + `code: "reauth_failed"`。app 按 `code`
  决定是弹出输密码的框还是提示密码不对。
- 既没密码也没绑 Google 的账号（命令行建的、只用 token 登录）没有东西可以验，不设这道关。
  **管理员的号建议设个密码**（`set-password`），这道关才对它生效。
- 带凭据来确认身份的请求（上面几个加上改密码、删号）按用户另数一份额度：10 分钟 10 次。
  拿着偷来的 token 的人不能靠它们试密码。
- 改动之后发通知邮件（开通了邮件、而且这个人绑着邮箱时）：邮箱被换掉 / 解绑 → 发到**原来的**
  邮箱；绑定 / 换绑 / 解绑 Google、密码被重置码改掉 → 发到绑定的邮箱。回应发出去以后才发信，
  发不出去只记日志，不影响这次操作。发到原来邮箱的那两种写的是「找管理员」：邮箱已经换掉，「忘记密码」
  的信不会再发到那里。通知里提到别的邮箱时只写 `a***@example.com`。

### 登录设备

每登录一次发一个 token，一个 token 就是一台「登录着的设备」。`GET /me/sessions` 列出来，可以单独
让某一台退出，或者一次把别的全退掉（手机丢了、在别人电脑上登过）。服务器不知道设备型号，只有
登录时间和最近用的时间，app 按这两个时间让人认。

推送登记跟着走：`PUT /me/devices` 现在会记下是哪个登录报上来的，那个登录被作废（单独退出、
「别的全部退出」、改密码、重置密码、退出登录）时这条登记一起摘掉 —— 退出了的设备不该接着收这个
账号的通知。升级之前登记的没记这一项，分不清是哪台的：单独退出一台时不动它们；「别的全部退出」
时一起摘掉（和管理员「让他退出」一个口径），本机那条可能也在里面，所以回应里 `reregister` 为真时
app 要把本机重新登记一次（再调一次 `PUT /me/devices`）。每台设备打开新版 app 重新登记一次以后，
就都记上了。

被退出的设备上，报价推送的 WebSocket 最多 5 分钟后断开（`STREAM_RECHECK`，和退出登录、改密码
一样）；管理员让人退出、停用、删号是马上断（4401）。

### 管理员的写操作要先确认

管理员的 token 被人拿到（手机没锁屏、token 泄露）时，不能直接拿它发邀请码、给别人生成重置码、
停用和删别人的号。这些接口要求**当前这个登录**在 10 分钟内确认过是本人：

- `POST /me/reauth` 带密码（没设过密码、绑了 Google 的带刚重新登录拿到的 `id_token`），对了就记在
  这个 token 上（`tokens.reauth_at`，存库：服务重启、多个 worker 都认）。错误和上一节一样：没带
  400 `reauth_required`，不对 400 `reauth_failed`，额度也是那一份（10 分钟 10 次）。
- 刚用密码 / Google / 重置码登录（或刚注册）换来的 token 直接算确认过，10 分钟内不用再输。
  老版本 app 没有确认的界面：重新登录一次，10 分钟内照常能用管理页。
- 没确认过或过期了：403 + `code: "reauth_required"`。app 弹输密码的框 → `/me/reauth` → 重试。
- 只认确认的那一个 token，别的设备各确认各的。
- 既没密码也没绑 Google 的管理员（命令行建的号）没有东西可以确认，放行。这种号只靠 token 保护，
  **建议给管理员设个密码**（`python -m app.mobile.store set-password 名字`），这道关才生效。

停用和恢复也可以在服务器上用命令行做：`python -m app.mobile.store disable-user 名字` /
`enable-user 名字`（管理员互相停用不了，要停用管理员只能走这里）。

备份：`python -m app.mobile.store backup 路径` 在线备份一份（服务照跑）并做完整性检查；droplet 上
每天怎么跑见 [手册](manual.zh-CN.md)「部署到 droplet」。备份之前先清掉过期的东西：没完成的注册、过期的连错记录
（带着来源 IP）、邀请码上已删号的用户名（写成「已删除」）。隐私政策里的「一天左右」靠的就是它。

库文件默认在 `jobs/mobile/mobile.db`（compose 里 `jobs` 是持久卷），可以用环境变量 `MOBILE_DB` 改。

## 名单和价值区的规则

- **名单**：用户没改过就跟随默认名单（`watchlist.toml` 里的顺序），改 toml 后自动跟着变；
  第一次在 app 里改动时整份存成自己的。不在扫描名单里的票可以加，但只有空行。
- **价值区**：用户自己填的 > 默认（`watchlist.toml` 的 `value_zone`）> 没有。
  scanner 检出拆股后作废的默认区间（`zone_invalid`）不再给。
- **状态标签**按生效的价值区重贴。默认区间直接用 scanner 的结果；自己填的区间只在
  「收盘在 20 日线下、且不是右侧止损当天」时把 `PULLBACK` 改成 `LEFT_ZONE` / `NEAR_ZONE`，
  和 `scanner.next_state` 同一套判定。**改 scanner 的状态机或 `zone_position` 文案时要同步改
  `mobile_view.py`。**

## 动态的历史

`GET /api/m/feed` 不带参数时和以前一样：只看最近一份扫描，换一份扫描就换一批，回应里也没有新
字段。带 `days=N` 时看最近 N 天各份扫描：

```
GET /api/m/feed?days=14
{"scan": {…最近一份扫描，和不带 days 时一样…},
 "items": [{"id", "kind", "ticker", "date", "title", "detail", "tier", "url",
            "ts": 1795813200,                         // 这件事第一次出现的那份扫描的时间（Unix 秒）
            "scan": "2026-11-27T16:00:00-05:00"}],    // 同一份扫描的时间文字（generated_et）
 "history_days": 14,                                  // 实际用的窗口
 "history_from": 1794840300,                          // 算进来的最早一份扫描的时间；一份都没有是 null
 "history_truncated": false}                          // 超过 500 条时只回最新的 500 条，这里是 true
```

- `days` 1–14；大于 14 按 14 算，小于 1 回 422。老服务器不认识这个参数，回应里没有
  `history_days` —— app 据此知道有没有历史。
- **同一件事只留最早那次**：按 `id` 去重（`id` 对同一件事跨扫描不变，推送也靠它），`ts` / `scan`
  是它第一次出现的那份扫描。财报提醒从进 7 天窗口那天起每份扫描都有，只算第一次；「低于价值区
  下沿」的 `id` 带日期，一直在下沿以下的票每天一条。
- **财报日 / 除息日改了的只留新的**：那天之前最后一份取到日历的扫描说的是别的日期，旧的那条就去掉。
- 排序和不带 `days` 一样：按事情的日期（`date`）新到旧，同一天里要紧的在前。
- 最近一份扫描不管多旧都算进来，所以带 `days` 的结果不会比不带的少。

历史从哪来：scanner 每次扫描都覆盖 `reports/latest-open.json` / `latest-close.json`，带日期的只有
给人看的 `.md`。所以服务器自己留：启动后每两分钟看一眼这两个文件的修改时间，变了就把算动态
要用的那几个字段（状态、收盘价、申报摘要、内部人汇总、财报 / 除息日）存一份，一份扫描一个 JSON，
同一次扫描 scanner 会写两遍（见 contracts.md 第 2 节），第二遍内容变了就换掉第一遍留的。
放在 `MOBILE_FEED_HISTORY_DIR`（默认用户库旁边的 `jobs/mobile/feed-history/`，在持久卷里）。
名单两百只票时一份约 100–300 KB，留 14 天最多二十几个文件、几 MB，过期的写新文件时顺手删。
期权票、notes 这些本来就不往手机给的不存。`MOBILE_FEED_HISTORY=0` 关掉（不再留新的）。

**按现在的名单和现在的价值区重算**：留下来的是扫描，不是每个人当时看到的动态。请求时拿这个人
现在的名单、现在的价值区（自己填的 > 现在 `watchlist.toml` 里的默认）对着每一份重算。好处是
刚加进名单的票马上能看到它前几天的申报和状态变化，删掉的票不再出现；代价是改过价值区以后，
「低于下沿」和按价值区贴的状态变化按新区间重判，和当时推送里说的可能对不上。

限制：

- 只有部署这个功能以后的扫描才有历史，之前的补不回来；刚部署时 `history_from` 就是部署后的
  第一份扫描。
- 服务停着的时候 scanner 跑过两份同一时段的扫描，前一份就丢了。
- 只有名单里的票、而且 scanner 当时扫了它，才有它的历史：今天才加的、scanner 以前没扫过的票
  没有以前的事。

## 按公司名找票

`GET /api/m/company/search?q=…&limit=10`：不用先知道代码怎么写。`q` 去掉首尾空白后 1–40 个字符
（不合回 400），`limit` 1–20（默认 10，超出回 422）。回 `{"results": [{"ticker", "name"}], "table_loaded"}`。

- 查的是内存里已有的两张表：SEC 的公司代码表（约一万家）和 Nasdaq 的代码目录（补 ETF）。
  **不为搜索联网** —— app 是边打字边查的。两张表在打开自选页（`/me/watchlist`）和查单个代码
  （`/company/{ticker}`）时顺手加载、24 小时刷新一次；服务刚重启、还没人打开过自选页时两张都
  没有，回 `table_loaded: false` 和空结果，app 退回直接填代码。
- 排序：代码一模一样 → 代码以它开头 → 名字以它开头 → 名字里某个词以它开头 → 名字里包含。
  同一档里按 SEC 那份表的顺序（大致是市值从大到小），所以搜 `a` 先出 AAPL、AMZN 而不是按字母。
- 不分大小写；代码里的 `.` 和 `-` 当成一样（`brk.b` 找得到 `BRK-B`）。同一只票两张表都有时只回
  一条，用 SEC 的写法和名字。名字是表里的原样（多数是英文全大写），不翻译。
- 只是找代码用的：回来的票不保证扫描器能扫、有价值区或 PE，加进名单以后和手填代码一样处理。
- 走普通额度（每人每分钟 240 次），app 这边要做输入防抖。

## 别的用户加的票

用户可以加默认名单（`watchlist.toml`）以外的票。要让这些票有数据，scanner 得知道它们：

1. 这边配 `MOBILE_SCANNER_KEY`（一串随机字符），`GET /api/m/scan-tickers` 才存在。它回所有用户
   自己名单里、默认名单以外的代码（看的人多的在前，最多 200 个），只有代码，没有是谁加的。
2. watchlist-scanner 那边配 `SCAN_EXTRA_TICKERS_URL`（这个接口的完整地址）和
   `SCAN_EXTRA_TICKERS_KEY`（同一串），每次扫描前来取，给这些票各算一份轻量结果
   （价格、状态、财报日、成交量分布；不拉期权链），写进 `latest-*.json` 的 `extra_results`。
   名单最前面的 40 只另外查近 7 天的申报和内部人买入，形状和主名单的一样。
   它们不进 scanner 的邮件报告。
3. 这边读扫描结果时把 `extra_results` 并进来（同一个代码以主名单的为准），所以加了这只票的
   用户在自选、卡片、动态里都能看到它；价值区由用户自己填。卡片上的申报和内部人直接从这只票的
   结果里取（`ticker_card_service.events_block`，主名单和额外的票同一段代码）。

新加的票要等下一次扫描才有数据。两边任何一边没配，一切照旧，只是这些票一直是空行。

**PE 分位** 是另一条线：`valuation/pe_rank.py` 跑完主表之后，接着给这些票算（直接读用户库，
不走上面的接口；最多 80 只，看的人多的在前），结果单独写 `reports/pe_rank/pe_rank_extra_日期.json`。
主表 `pe_rank_日期.json` 不变 —— 那是网页 `/watchlist.html` 那张，别人加的票不出现在上面。
手机接口读的时候把两份并起来（`app/mobile/context.py` 的 `merge_pe`：同一个代码以主表为准，主表那行只是一句
「取不到」而另一份有数时用有数的）。
`--no-extras` 关掉；`--tickers` 的手工跑法不带。ETF 和 SEC 代码表里没有的代码，在这份里是一条说明原因的
`skip` 行。限流、断网这类「这次没取到」的票沿用上一份的行（`valuation.asof` 是那天的日期，`notes` 第一条
写明原因，最多沿用 7 天）；上一份里也没有的写一条原因，但现算过、有数的结果优先于它。
`valuation` 里的 `ttm_pe` 和分位只给说的是现在的数。最近四季合计亏损：为空，`ttm_loss` 为真；当前 TTM 窗口
被剔（一次性大额项目、接近零、数据断档）：为空，`ttm_stale` 是上一次有效的日期。两种情况 `notes` 里都有一句说明。
P/S（`ps`、`ps_r10`）停在旧日期时同样为空。

PE 每个交易日收盘后更新一次。新加的票不用等：取名单、改名单、看自己名单里的个股卡片时，
表里（主表 + extra + 现算那份）还没有的票立刻排进后台现算（`app/services/pe_ondemand.py`：后台线程一次
起一个 `pe_rank.py --ondemand A,B` 子进程，每只约 5–10 秒），结果并进
`reports/pe_rank/pe_rank_ondemand.json`（每行自带日期，留 7 天；优先级排在主表和 extra 之后，
第二天的定时任务会把这些票算进 extra）。算的时候自选行带 `pe_pending: true`、卡片的
`valuation` 是 `{"pending": true, "missing": "正在算…"}`，app 看到就隔几秒重取一次。
队列上限 30 只；整批失败的票一小时内不再排，退回「还没算过这只票的 PE」。
`MOBILE_PE_ONDEMAND=0` 关掉（测试默认关，见 `tests/conftest.py`）；没配 SEC 邮箱时也不排。

## 实时报价

代码在 `app/mobile/quotes.py`。自选页在前台时每 15 秒来取一次，休市时 5 分钟一次，app 切到后台就停。
扫描结果一天只有几份，这个接口让价格、涨跌和价值区的位置跟着行情走；状态标签、PE、财报日还是扫描里的。

- 数据源是 Yahoo 的图表接口（不用 cookie）。一只票取两份：1 分钟线（现价、盘前盘后、时段，缓存 15 秒）
  和近 5 天日线（昨收，缓存 10 分钟；换了交易日马上重取，开盘前存下的昨收不会用到开盘后）。
  1 分钟线 meta 里的 `previousClose` 不准，昨收只认日线
- 缓存是所有用户共用的：多少人开着自选页，每只票每 15 秒最多问上游一次。取不到的票 1 分钟内不再问；
  5 分钟内取到过的，这次没取到就先接着给那一份（`time` 是那时的，20 秒后再试）
- 最近 7 天有拆股 / 合股的多一个 `split`：`{"day": "2026-12-28", "ratio": 10}`（1 股变成几股），平时没有这个键
- 去上游另有全局上限（每分钟 600 次），超了这一轮回 null，app 显示扫描里的价
- 一次最多 60 只；`BRK.B` 这种按 Yahoo 的写法换成 `BRK-B` 去取

```json
{"quotes": {"NVDA": {"price": 151.72, "prev_close": 156.67, "change": -4.95, "change_pct": -3.16,
                     "time": 1796245200, "market": "pre",
                     "ext": {"session": "pre", "price": 147.39, "change_pct": -2.85, "time": 1796304197}},
            "ZZZZQ": null},
 "source": "yahoo"}
```

Yahoo 这个接口不是正式开放的，条款只允许个人使用。自己用没问题；开放给别人之前要换成有授权的源，
只改 `mobile_quotes.py` 里取数那两个函数，接口和 app 都不用动。

## 推送报价

代码在 `app/mobile/stream.py`（协议写在文件头）。上面那个接口最快 15 秒一跳；这个是 WebSocket，
有成交就推，每台手机每秒最多收一次、只收这一秒里变了的票。app 在自选页时连上，离开页面或切到
后台就断；连不上或被断开就退回上面的 15 秒轮询。

- 服务器整个进程只连一条 Yahoo 推送流（`wss://streamer.finance.yahoo.com`），订阅所有在线用户
  名单的并集，断了按 1 → 60 秒退避重连。多少台手机在看，上游都只有这一条连接
- 上游可以换成 Finnhub：`MOBILE_STREAM_SOURCE=finnhub` + `FINNHUB_TOKEN`。免费 key 全进程最多订 50 只、
  条款只许个人使用（商用档要另买，见 finnhub.io/pricing）；成交不带时段，按纽约钟点算盘前 / 常规 / 盘后，
  夜盘和周末的成交丢掉；`BTC-USD` 这类代码换成币安的 `BINANCE:BTCUSDT`。底子仍然是 Yahoo 的 `get_quotes`。
  一个 key 同时只能开一条连接，本机调试和线上别共用；选了 finnhub 没给 token，`/api/m/stream` 按 4403 拒绝
- 推送消息只有价和时间。底子（昨收、交易时段）还是 `get_quotes` 取的，推送流连着时每 60 秒、
  断着时每 15 秒校一次 —— 断流期间连着的手机照样 15 秒一跳
- 新的一天常规时段的第一笔成交，昨收顺移成前一天的收盘（盘前取的底子里昨收还是前天的）。
  `BTC-USD` 这类全天交易的按 UTC 换日，和 Yahoo 一样
- token 放在连上后的第一条消息里，不放 URL（URL 会进访问日志）。每 5 分钟重查一次 token，
  退出登录 / 改密码后别的设备上的推送会断
- 上限：同时 200 个连接、每个用户 3 个、上游最多订阅 500 只（所有人的名单加起来超了，换名单会收到 error）；换名单的消息和普通请求共用每个用户
  每分钟 240 次的额度
- 中枢的状态在进程内存里，所以 uvicorn 只能跑一个 worker（Dockerfile 现在就是）。Caddy 的
  `reverse_proxy` 自己会转 WebSocket，不用另配

```
手机 -> {"token": "..."}
手机 -> {"tickers": ["NVDA", "BRK.B"]}
服务器 -> {"type": "quotes", "live": true, "quotes": {"NVDA": {…和 /api/m/quotes 同形…}, "BRK.B": …}}
服务器 -> {"type": "quotes", "live": true, "quotes": {"NVDA": {…}}}      之后只推变了的
服务器 -> {"type": "status", "live": false}                               上游断了
```

关闭码：4401 token 不对或失效，4403 服务器关了推送（`MOBILE_STREAM=0`），4429 连接太多，
1003 发来的不是 JSON。和 `/api/m/quotes` 一样是 Yahoo 的非正式接口，只适合自己用。

## 标的图标

代码在 `app/mobile/logo.py`。app 不直接去图标站取，都找这个接口要：

- 上游只看得到服务器在取哪些代码，看不出是哪台手机、谁的名单。
- 上游的图不整齐（有的带底色，有的透明底，白色标志放白底上看不见）。这里统一整理成
  128×128 不透明方图：透明底的标志缩到中间，按标志深浅配白底或深底；本来带底色的铺满。
  整理要用 Pillow（`requirements.txt` 里加了）；没装的话原样转发。
- 取到的存在用户库旁边的 `logos/` 目录，30 天后重取；上游明确没有的记 3 天，超时或出错的
  5 分钟内不再问（这两样只记在内存里，不写文件）。上游挂了不影响别的接口，app 那边显示字母方块。

这个接口不用登录（网页上的图片标签带不了 token，图标也不是谁的数据），所以有三道闸：
按来源 IP 每分钟 600 次；要去上游取的，同一个来源每分钟最多 60 次，所有人加起来最多 120 次。

**图标是各家公司的商标。** 默认上游是一个公开的免费地址，没有授权条款，自己用没问题，
对外分发前要换成有授权的源，`MOBILE_LOGO_URL` 改成它的地址模板即可（`{ticker}` 换成代码），
例如 logo.dev 的 `https://img.logo.dev/ticker/{ticker}?token=...&format=png&size=128`。
设成空就整个关掉。

## 13F 大佬动向

代码在 `app/mobile/f13.py`，管理人名单在 `app/mobile/f13_managers.json`（照 Dataroma 跟踪的那批人整理，
另补了 5 家成长 / 科技向的：Duquesne（Druckenmiller）、Coatue、Altimeter、D1、Whale Rock；
CIK 逐个在 EDGAR 核对过；Scion 2025 年起不再申报，没放进来。量化和多策略（Citadel、
Millennium、Renaissance、Two Sigma）以及 Soros 这类换手快、对冲多的不放：季末快照里的加减
多半是噪声）。分两半：

- **批量**：`python -m app.mobile.f13`，每天跑一次。逐家取 SEC 的 13F-HR（当前季和上一季），
  CUSIP 经 OpenFIGI 换成代码，写 `reports/f13/latest.json`。申报按 accession 缓存在
  `jobs/f13/filings/`，CUSIP 映射缓存在 `jobs/f13/cusip_map.json`，所以平常一天只是每家一个
  submissions 请求。**头一次**要映射两千多个 CUSIP：不带 key 约 10–20 分钟（OpenFIGI 每分钟
  25 次、每次 10 个），设 `OPENFIGI_API_KEY`（免费注册）后几十秒。
- **接口**：只读那份文件，按代码算动作。拆股在这里修：问一次 Yahoo 两个季末之间的拆股，
  上一季股数乘上拆股比例再比（按季缓存在内存）；没查到当没拆算，回 `split.checked=false`，
  app 会提示比例可能不准。

口径：

- **当前季** = 截止日（季末后 45 天，碰周末 / 联邦假日顺延）已经**过去**的最近一季；截止日
  当天不换，大家都在那天晚上才交。之后才补报的，第二天批量跑到时自动加进来。
- 当前季没交 13F-HR 的（交 13F-NT、还没报）和上一季没有的（没法比）这季不算，
  `reported` 是算进来的家数。
- 取数失败（SEC / 网络出错）记成 `error`，和没交的 `not_filed` 分开；超过一成的家取数失败时
  这一份不发布，保留上一份 `latest.json`，批量以非零退出（看 cron 日志）。
- 证券类型只算普通股、ADR、REIT、基金 / ETF（OpenFIGI 把 ETF 归在 Mutual Fund）、合伙份额；
  权证、优先股等不算。
- 只要普通股数（`SH`）：期权行（`putCall`）和债券（`PRN`）丢掉。同一代码的几个 CUSIP 合并。
  GOOG 和 GOOGL 是两只票，各算各的。
- 修订：原件打底，`RESTATEMENT` 整份替换，`NEW HOLDINGS` 补上原来没有的行（原来已有的 CUSIP 用修订的数覆盖、不相加：
  不少家把整份重报标成 NEW HOLDINGS，相加会让组合翻倍），只改封面的不动。
- 小变动（`minor`）：加减不到 5%，或者这个仓位两季都不到组合的 0.1%（几百股的试探仓，
  建了清了都算）。照样列出，但不进家数、不进结论，app 默认折叠。
- 排序按「这笔动作占组合多少」：股数变化 × 本季价 ÷ 本季组合市值。

返回：

```json
{"ticker": "GOOG", "period": "2026-09-30", "prev_period": "2026-06-30",
 "next_deadline": "2027-02-16", "tracked": 87, "reported": 76, "holders": 41,
 "counts": {"new": 2, "add": 13, "reduce": 40, "sold": 0, "hold": 1, "minor": 9},
 "summary": "减持的家数是增持的 2.7 倍",
 "split": {"factor": 1.0, "checked": true},
 "top": [{"manager": "Daniel Loeb", "firm": "Third Point", "action": "reduce",
          "pct": -82.93, "minor": false, "weight": 0.8, "impact": 3.9, "shares": 175000}],
 "actions": [...]}
```

`action` 是 `new` / `add` / `reduce` / `sold` / `hold`；`pct` 是股数变化（建仓为 null，清仓 -100）；
`weight` 是占这家组合的百分比（清仓的给上一季的）。上面的数字是示意。

**抢先看（`early`）**：下一季的季末已经过了、截止日还没到的那段申报期里，有些家会提前交。
这几家单独放在 `early`，用他们的下一季和**他们自己的**当前季比（当前季没交或取数出错的不算），
**不进上面的 `counts` / `summary`**——只有一部分人交了，混进去会把两季搅在一起。
拆股按当前季末到下一季末查。不在申报期里、或者批量是老版本时是 `null`。到截止日之后整体换季，
这些家就进了主表。

```json
"early": {"period": "2026-12-31", "deadline": "2027-02-16", "filed": 9, "holders": 5,
          "counts": {"new": 1, "add": 1, "reduce": 2, "sold": 0, "hold": 1, "minor": 0},
          "summary": "减持的家数是增持的 2 倍", "split": {"factor": 1.0, "checked": true},
          "top": [...], "actions": [...]}
```

`filed` 是已交而且能比的家数；`actions` 的字段和上面一样。批量用 `--today YYYY-MM-DD` 可以按某天
回放（只认那天之前交的申报），用来核对抢先看。

**数据源只用 SEC（公有领域）和 OpenFIGI（免费的代码映射）。** ibkr-portfolio 的 13F 面板是爬
Dataroma 的，那边只给自己看；这里是多用户 app，不转发别人网站的数据。

定时（droplet root crontab，布里斯班时间每天 12:00 = 美东前一天晚上 21:00 / 22:00，截止日
当晚交的第二天就进来）：

```
0 12 * * * cd /opt/sec-filing-downloader/deploy && docker compose exec -T sec-downloader python -m app.mobile.f13 >> /root/logs/sec-13f.log 2>&1
```

## 财报速看

公司的业绩新闻稿一到 SEC，就取下来让大模型读，抽出各项数字和要点，和事先存好的一致预期比，
推到手机、放进个股页和动态页。代码在 `app/mobile/earnings.py`（盯、取、存、推）、
`app/services/earnings_extract.py`（提示词、校验、判定，纯函数）、`app/core/llm.py`（调哪家模型）。

**默认不启动**，`MOBILE_EARNINGS=1` 才在服务启动时起轮询（和推送一样只支持单进程部署）。
不开时接口照常在，只是没有内容。

### 一份速看怎么来的

1. **事先存预期**：每个工作日美东中午给名单里每只票存一次一致预期（yfinance：本季和下季的
   营收、EPS）。财报一出 Yahoo 就把「本季」换成下一季，所以必须提前存；比的时候用文件到 SEC
   之前存下的最后一份（不超过 14 天）。
2. **盯申报列表**：日历上今天前后一天要出财报的公司，在盘前（06:00–09:35）和盘后
   （16:00–18:30，美东）每 10 秒读一次；其余公司窗口内每 5 分钟、窗口外每 30 分钟读一次，
   兜住日历不准和临时公告。只认 8-K 里带 2.02 条目（业绩）的。
3. **取新闻稿**：8-K 的 EX-99.1 附件（按 SEC 申报页的 Type 列认，不按文件名），转成文字。SEC 忙或断线时
   隔 5、15、45 秒各再试一次；只有看到了附件清单、里面确实没有，才算「没找到新闻稿附件」。
4. **模型填表**：让模型按固定的 JSON 表填数字（每个数字带原文片段）、指引、要点、一句话摘要。
5. **程序校验和判定**：每个数字必须能在它给的原文片段里找到、片段必须能在新闻稿里找到，
   对不上的丢掉；原文里是负数、填的没带负号的也丢；要点的出处在原文里找不到的也丢。超预期 / 不及 / 符合是程序算的
   （营收差 0.5% 以内算符合；EPS 到分相同或差 1% 以内算符合；指引差 1% 以内算符合），不由模型判断。EPS 用 GAAP 还是
   调整后，看哪一个和预期的同比基数对得上。
6. **存盘、推送**：按 SEC 的 accession 号存一个文件（`jobs/earnings/filings/`），之后谁来看都读它，
   不再调模型。同一家公司的几个代码（GOOG / GOOGL）交的是同一份 8-K，共用这一个文件（`tickers`）。

处理到一半服务重启：下次启动自动重来一次，还断就标成失败，等管理员手动跑。重跑失败不会盖掉原来
完整的那份。

没配模型、模型失败、新闻稿是图片时照样存一份、照样推一条「XX 业绩已公布」带事先存好的预期，
只是没有实际数；配好以后管理员可以重跑。

### 能比的和不能比的

| 项目 | 实际数 | 预期 |
|---|---|---|
| 营收、EPS | 新闻稿 | 有（yfinance 的一致预期） |
| 下季营收 / EPS 指引 | 新闻稿（给了才有） | 有（下季的一致预期） |
| 毛利率、营业利润、净利润 | 新闻稿 | **没有**——免费数据源不给，只列实际数和同比 |
| 板块营收和营业利润 | 新闻稿；没给利润的等 10-Q | **没有**——免费数据源不给，只和去年同期比 |

**一次性项目**：公司只给 GAAP EPS、又在新闻稿里写明了某个特殊项目影响多少钱一股（税收优惠、退款、诉讼）时，
程序把它剔掉再和预期比，标题、推送和判定都用剔除后的。去年同期也有的同类项目（比如每年第一季的股权薪酬税收优惠）
不剔。没写每股金额的不自己算。公司自己给了 non-GAAP 的不做这一步。

**板块拆分**：新闻稿里的由模型填、程序核对——各板块营收加起来要等于总营收（差 2% 以内），少一块、重一块、
数抄错了板块，整套不要。新闻稿没给板块利润的，轮询看到同一期末的 10-Q 后从它的 XBRL 里取经营分部的营收和
营业利润补上（不调模型）；取不成隔一小时再试，最多 5 次。第四季度没有 10-Q，补不了。

外国发行人（TSM、ASML 这类交 6-K 的）不处理。

### `GET /api/m/earnings/{ticker}`

只读已经存好的文件，不联网、不调模型。

```json
{
  "ticker": "NVDA",
  "watching": true,            // 服务器开没开 MOBILE_EARNINGS
  "llm": true,                 // 服务器配没配模型
  "upcoming": {                // 下次财报前的预期；没存过是 null
    "date": "2027-02-24", "taken_at": "2026-12-07T17:00:03+00:00",
    "revenue": "$65.20B", "eps": "2.88", "analysts": 41
  },
  "brief": {                   // 最近处理完的一份；没有是 null。它没抽出数字、而前 10 天内有完整的，给完整的
    "accession": "0001045810-26-000088", "company": "NVIDIA CORP",
    "ticker": "NVDA",          // 总是请求里的那个代码
    "form": "8-K", "filed": "2026-11-17", "accepted_at": "2026-11-17T21:20:51+00:00",
    "status": "complete",      // 不是 complete 时 rows 为空，title / body 里是预期和原因
    "title": "NVDA Q3 FY2027 财报",
    "body": "营收 $57.01B 超预期 +3.6% · EPS 2.68（non-GAAP） 超预期 +6.1%",
    "report_type": "quarterly_results", "fiscal_period": "Q3 FY2027",
    "summary": "一句话摘要（模型写的）",
    "rows": [
      {"key": "revenue", "label": "营收", "actual": "$57.01B", "expected": "$55.00B",
       "diff": "+3.6%", "verdict": "beat", "verdict_text": "超预期", "yoy": "+20.0%",
       "primary": true}
    ],
    "points": [{"text": "数据中心营收同比增长 66%", "quote": "原文那一句"}],
    "highlights": [{"label": "数据中心营收", "raw": "51.2", "unit": "B", "quote": "原文那一句"}],
    "segments": {              // 板块拆分，按营收从大到小；没有是 null
      "source": "新闻稿",       // 或 "10-Q"
      "rows": [
        {"key": "Agents and Infra", "label": "智能体与基础设施",
         "revenue": "$76.80B", "revenue_share": 83.2, "revenue_yoy": "+24.5%",
         "profit": "$40.56B", "profit_share": 88.3, "profit_yoy": "+24.0%",   // 没给利润时都是 null
         "margin": "52.8%", "margin_change": "-0.2 个百分点"}
      ],
      "note": "板块没有公开的市场预期，只和去年同期比。"
    },
    "notes": ["给人看的说明，比如 EPS 用的是调整后口径"],
    "sources": [{"label": "本期营收", "raw": "57,006", "quote": "Revenue | $57,006 | $47,505"}],
    "urls": {"index": "SEC 申报页", "exhibit": "新闻稿原文"},
    "consensus_at": "2026-11-17T17:00:00+00:00",
    "model": "claude-opus-5-5"
  }
}
```

`rows` 里先是营收和 EPS，然后是毛利率、营业利润、净利润（有就列），最后是指引。`verdict` 是
`beat` / `miss` / `inline` / `null`（没有预期可比）。数字都已经排好版，app 不用再算。
剔除过一次性项目时多一行 `core_eps`，判定在这一行；公布的 GAAP EPS 那一行 `verdict` 是 null、`verdict_text` 是
「含一次性」。`profit_share` 在有板块亏损时是 null（占比没有意义）。
`primary` 为假的行（另一个口径的 EPS 和毛利率、营业利润、净利润、营收和 EPS 以外的指引）app 默认收在
「更多指标」里。
用量、失败原因、被校验丢掉的字段只在管理接口里。

推送的 `data` 是 `{"url": "/ticker/COST", "focus": "brief"}`：app 打开个股页后滚到速看那张卡片（`focus` 见
下面「推送 · 点开看哪张卡片」）。

动态页（`/api/m/feed`）里最近 7 天的速看各占一条：`kind` 是 `brief`，`id` 是 `brief:{accession}`。名单里
同时有 GOOG 和 GOOGL 的人也只有一条，用名单里排前面的那个代码。

### 推送

类别 `brief`（默认开）。登记了设备、名单里有这只票、开着这一类的人各一条，标题和正文就是上面的
`title` / `body`，点进去是那只票（同一家公司两个代码都在名单里时只推一条）。文件到 SEC 超过 6 小时才发现的（重启、补录）不推。落在静音
时段里的先排着，静音结束再发；排了超过一天的不发了。要 `MOBILE_PUSH=1`。

### 用哪家模型

`app/core/llm.py` 一个入口，三种接法，换一家只改环境变量：

| `LLM_PROVIDER` | 是什么 | 必填 |
|---|---|---|
| `anthropic` | Claude，官方 SDK | `ANTHROPIC_API_KEY`（或 `LLM_API_KEY`）。模型默认 `claude-opus-5-5` |
| `openai` | OpenAI，官方 SDK | `OPENAI_API_KEY`（或 `LLM_API_KEY`）+ `LLM_MODEL` |
| `compatible` | 任何说 OpenAI 接口的服务：自己起的 Ollama / vLLM / LM Studio，或 Together、Groq、DeepSeek、OpenRouter | `LLM_BASE_URL` + `LLM_MODEL`；要 key 的再给 `LLM_API_KEY` |

`LLM_PROVIDER` 不设时看有哪把 key（先 Anthropic 后 OpenAI）。例子：

```
# Claude
ANTHROPIC_API_KEY=...

# OpenAI
OPENAI_API_KEY=...
LLM_MODEL=<模型名>

# 本机 Ollama 起的开源模型
LLM_PROVIDER=compatible
LLM_BASE_URL=http://host.docker.internal:11434/v1
LLM_MODEL=<模型名>

# 托管的开源模型（以 OpenRouter 为例）
LLM_PROVIDER=compatible
LLM_BASE_URL=https://openrouter.ai/api/v1
LLM_API_KEY=...
LLM_MODEL=<模型名>
```

还可以配一个后备（`LLM_FALLBACK_PROVIDER` / `_MODEL` / `_API_KEY` / `_BASE_URL`）：首选没成功时
换它再试一次，可以是同一家的另一个模型，也可以是另一家。

`compatible` 的服务不一定支持按 JSON Schema 输出：默认先按 Schema 要，服务回 400 / 422 就退到
普通 JSON 模式，再不行只靠提示词。不管哪种，回答都当成不可信的输入过一遍第 5 步的校验。
小的开源模型常见的问题是漏填、填错单位，结果是那几项被丢掉、显示「没抽到」，不会显示错的数。

配好以后先确认是通的（各调一次模型）：

```
docker compose exec sec-downloader python -m app.core.llm                   # 只问模型一句
docker compose exec sec-downloader python -m app.mobile.earnings NVDA  # 跑一只票最近一份，打印结果
```

或者在 app 的管理页点「跑一遍」（`POST /api/m/admin/earnings/run`）。

**新闻稿全文会发给配的那家模型服务。**内容本身是公开文件，不含用户数据。

### 花多少

一份新闻稿转成文字一般 1–4 万字符，一次调用进去约 1–3 万 token、出来 2–4 千 token。一只票一个季度
一次，名单 100 只票一年约 400 次。具体多少钱看用哪个模型，以那家的价目为准。
`MOBILE_EARNINGS_BACKFILL=1` 会在第一次见到每只票时把它最近一份也跑一遍（每只票多一次调用），
默认关。

### 出事了怎么知道

服务器或进程挂了什么都发不出来，所以另有一条带外的心跳：`MOBILE_EARNINGS_HEARTBEAT_URL` 配一个
心跳服务（healthchecks.io 这类）的地址，轮询正常时每 5 分钟报一次平安；连续 3 轮一家公司的
申报列表都没读成（被 SEC 限流、断网）就不报，由那边按「好久没收到」来告警。

## 推送

代码在 `app/mobile/push.py`。**默认不启动**，`MOBILE_PUSH=1` 才在服务启动时起一个轮询
（每分钟一轮）。只支持单进程部署，多个 worker 会各推一遍。

每来一份新扫描，按用户比出新发生的事，**一个用户一份扫描只推一条**：一件事时标题是代码、
点进去是那只票；多件事时合成「尾盘扫描：N 件新事」、点进去是动态页。

**点开看哪张卡片**：点进去是个股页的通知，`data` 里另有 `focus`，app 打开后滚到那张卡片。动态的每一条
也带同名字段，从动态页点进个股页时一样用。

| `focus` | 哪张卡片 | 哪些事 |
|---|---|---|
| `zone` | 价值区 | 进入 / 接近价值区、跌破下沿、区间是拆股前的 |
| `alerts` | 价格提醒 | 价格提醒 |
| `tech` | 位置（距 20 日线……） | 收盘跌破 20 日线 |
| `events` | 近 7 天申报 | 8-K |
| `insider` | 内部人交易 | 内部人买入 |
| `brief` | 财报速看 | 财报速看 |
| 没有（动态里是 `null`） | 停在页面顶部 | 别的状态变化、财报日、除息日：要看的就在顶部 |

定位单独放在 `focus`，别接到 `url` 后面：app 只认固定格式的地址，装着旧版的手机点了会完全没反应。
app 不认识的 `focus` 当没有，照常打开页面。

| 类别 | 报什么 | 默认 |
|---|---|---|
| `state` | 跌破 20 日线（右侧止损）、状态变了、进入价值区、跌破价值区下沿 | 开 |
| `filing` | 近 7 天 8-K 里要紧的两档 | 开 |
| `insider` | 有新报上来的内部人买入（按「谁、哪天买的、那天第几笔」认；老的滚出 180 天窗口、修正申报都不算） | 开 |
| `calendar` | 财报 / 除息在 2 天内 | 关 |
| `zone_live` | 盘中现价进入自己的价值区 / 跌破下沿（不等尾盘扫描；要服务器开 `MOBILE_ALERTS`，见「盘中提醒」） | 关 |
| `brief` | 财报速看：业绩新闻稿一到 SEC 就推（不跟着扫描走，见「财报速看」） | 开 |

几条规则：

- 状态和价值区位置是拿这次尾盘和**上一次尾盘记下的快照**比出来的，按用户自己的价值区算。
  所以自己填的区间也能报「进入价值区」（动态页每份扫描各算各的，不和上一份比，做不到）。开盘扫描不比状态。
- 用户刚登记设备的第一轮只记账不推。刚加进名单的票第一次也只记：价值区和趋势状态、内部人买入、
  扫描那天以前交的申报。申报和内部人各算各的，真查到了才算记过。
- 用户自己加的票比主名单晚几分钟：scanner 一次扫描写两遍，第二遍才有它们这次的结果（见 contracts.md 第 2 节）。
- 这次没取到行情的票沿用上一次的快照，不推「变成数据不足」，恢复那天照常和之前的比。
- 价值区是拆股前填的：不比位置，动态页有一条「请重新设」。见过的拆股存在用户库里，重启不会忘；
  拆股后到尾盘扫描都没人取过这只票的报价时这边还不知道，「跌破价值区下沿」后面会加一句先核对。
- 用户关掉的类别照样记账，之后打开不补推旧事。
- 用户改了某只票的价值区，快照里这只票当场对齐到新区间，不会把「改区间导致的标签变化」
  当成行情推出去。
- **静音时段**：用户设的一段本地时间（可以跨午夜，按用户给的时区算，夏令时跟着当地走）。
  这段时间里有事要推就先不处理这份扫描，静音一结束照常发；中间又来了新扫描，攒下来的事
  合在一条里。没事可推的扫描照常记账。静音结束后最多晚一轮（一分钟）发出。
- **回执**：Expo 当下回的只是「收下了」。发出去满 15 分钟后再向 Expo 查一次真正的投递结果，
  查出设备已失效的删掉，别的错（证书不对、消息太大）写进日志。Expo 只留 24 小时。
- Expo 说设备失效（`DeviceNotRegistered`）就删掉这台设备。网络不通、429、5xx 不记账，
  下一轮整份重来；Expo 明确拒绝的请求不重试。请求发出去了却没等到回应的（读超时、连接中途断开），
  Expo 可能已经收下，只再发一次就记账。

发送走 Expo 推送服务，不需要密钥（除非在 Expo 后台开了 enhanced push security，那时配
`EXPO_ACCESS_TOKEN`）。**通知内容（代码和事件标题）会经过 Expo 的服务器。**

### 盘中提醒：价格提醒和现价进价值区

代码在 `app/mobile/alerts.py`。扫描一天只有开盘、尾盘两份，这两样等不了，所以服务器自己盘中取
报价来比。**默认不启动**：`MOBILE_PUSH=1` 而且 `MOBILE_ALERTS=1` 才起（发送、回执都用上面那一套）。
没开时接口照常能增删提醒，`GET /me/alerts` 回 `server_enabled: false`、`GET /me/notify` 回
`alerts_enabled: false`，app 据此提示「服务器没开，不会响」。同样只支持单进程部署。

**价格提醒**：`{"ticker", "kind": "above" | "below", "price"}`，每人最多 50 条（触发过的也算，
删掉或重新打开）。`above` 是现价 ≥ 设的价，`below` 是现价 ≤ 设的价。触发一次就记下 `triggered_at`、
不再推；要再等一次，`POST /me/alerts/{id}/rearm`。建的时候（或重新打开时）现价已经在那一边的，
下一轮就触发。票不用在自己的名单里。价格 0 到一百万之间，存四位小数。

**拆股 / 合股**：设的价和自己填的区间不自动换算（分拆上市在 Yahoo 那里也登记成拆股，换错了更糟）。
在拆股前设的提醒，推一条「你设的 80.00 是拆股前的价，请重设」并记成已触发；自己填的区间说一次请重设，
之后不再比，改了才接着看。拆股当天开盘前 Yahoo 还没登记，这时照常推，但价格和上次差出近一倍的，后面加一句
「先核对是不是拆股或合股」。

**`zone_live`**（通知类别，默认关，`PUT /me/notify {"zone_live": true}`）：名单里有价值区的票，
现价从上方进到区内推「进入价值区」，从区内或上方掉到下沿以下推「跌破价值区下沿」。同一只票同一个
方向纽约时间一天最多一次（在边上来回穿不会连着响）。第一次看到这只票、或者价值区改过（自己改、
默认区间改）、关掉之后重新打开，都只记位置不报。从下沿以下回到区内不算「进入」（和尾盘那条一个口径）。尾盘扫描的
「进入价值区」照常另推一条 —— 那是收盘确认，归 `state`。老版本 app 只读写它认识的类别，
`prefs` 里多一个键不影响它。

检查循环：

- **什么时候**：每分钟一轮（`MOBILE_ALERTS_INTERVAL`，最小 30 秒）；只在纽约时间工作日
  4:00–20:00（盘前到盘后，按 `America/New_York` 算，夏令时自动跟）取报价。节假日不认：那天
  没有新成交，拿到的价太旧，不会触发。
- **看哪些票**：所有人还在等的价格提醒的票 ∪ 开了 `zone_live`（而且登记了设备）的人名单里有
  价值区的票。一轮最多 150 只，超了先保价格提醒（先建的在前），其余这一轮不看，记一条日志。
- **用哪个价**：和 app 报价同一个来源（`mobile_quotes`，共用 15 秒缓存）。盘前 / 盘后有成交就用
  那一笔，否则用常规时段最新价；这一笔成交超过 15 分钟没更新就不用 —— 盘前还没成交时拿到的是
  昨天的收盘价，不能当现价去触发。通知里写明是「盘前 / 盘中 / 盘后」。
- **Yahoo 的轮询量**：一只没缓存的票一轮一次请求，另加每 10 分钟一次日线（昨收）。只有自己
  一个人、三十只票时约每分钟 33 次、一天（16 小时）约 3 万次；顶到 150 只上限是每分钟约 165 次、
  一天约 16 万次，占全局额度（每分钟 600 次，和 app 的报价共用）的四分之一多。这是 Yahoo 的
  非正式接口，量大了可能被限流或封 IP：人多了以后要么调大间隔，要么换有授权的行情源。
- **怎么发**：一个用户一轮合成一条。只有一只票的事，标题是代码、点开是那只票（`/ticker/XXX`，
  滚到价格提醒或价值区那张卡片）；
  好几只票，标题是「N 条盘中提醒」、点开是动态页（`/feed`）—— app 只认这两种跳转。一律高优先级。
- **静音时段里触发的**：价格提醒照样当场记成已触发（价格是那时候到的），通知先留着，静音结束后的
  那一轮把攒下的合成一条补推，文字说的是触发那一刻的价和时段。补推不依赖开盘：静音在收盘后才
  结束也照常发。`zone_live` 同样处理。推送服务暂时不通也是留着下一轮再发。留了超过 24 小时还没
  发出去的丢掉；触发时这个人一台设备都没有的不留。

### 安卓直发（Firebase）

Expo 发到安卓的是数据消息：要先把 app 叫醒，由 app 自己弹通知。小米 / 红米（HyperOS）这类
系统会冻住后台的 app，消息到了也弹不出来，要等用户打开 app 才一起冒出来（2026-12 红米
Note 15 实测；开了自启动、省电不限制、在最近任务里锁住都不管用）。

所以安卓设备登记时报了 Firebase 设备号（新版 app 带 `fcm` 字段），服务器又配了服务账号密钥
（`FCM_SERVICE_ACCOUNT`）时，改成直接调 Firebase 发**通知消息**：由 app 里的 Firebase 库
直接弹出来，不用等 app 的界面和 JS 起来（进程被系统回收了也行，模拟器实测）。代码在 `app/mobile/fcm.py`。

- 一律高优先级，发到 app 建的 `alerts` 渠道（高重要性，会弹横幅）。
- Firebase 说设备号失效（`UNREGISTERED`）就清掉这一列，这台设备回到只走 Expo；
  这一次也照样交给 Expo 再发。
- 别的失败（拿不到授权、限流、5xx、请求格式不对）整条退回 Expo，不清设备号。
- 没配密钥、密钥文件不存在、设备没报设备号：照旧全走 Expo。
- app 被用户从最近任务里划掉（小米当作强行停止）时两种都收不到，这是系统的规矩。
- 直发不经 Expo，没有回执这一步：Firebase 当场就告诉成功还是失败。

密钥是 Firebase 控制台「项目设置 → 服务账号」生成的 JSON，**不进仓库、不进镜像**：
放在 droplet 的 `deploy/secrets/fcm.json`（`chmod 600`），compose 只读挂到容器的 `/secrets`。

## 介绍页、隐私政策和删除账号说明

代码在 `app/mobile/legal.py`，三个静态页面，不用登录：

| 路径 | 用在哪 |
|---|---|
| `/api/m/legal` | 介绍页，带联系方式。Google 登录同意屏幕的「首页」；App Store 的 Support URL 也可以填它 |
| `/api/m/legal/privacy` | 隐私政策。Google 同意屏幕、App Store、Google Play 都要这个链接；app 的登录页和设置 → 关于也链到它 |
| `/api/m/legal/delete` | 怎么删除账号和数据。Google Play「数据安全」表单要一个不装 app 也打得开的删号说明 |

页面上写了什么就得做到什么：改了 `mobile_store` 里删号删哪些表、备份留多久、接了新的第三方服务，要同步改这里
（`UPDATED` 也改）。删除账号说明里「管理员核对后 30 天内删除」是对用户的承诺，管理员在 app 的管理页里删。
加了 Sign in with Apple 以后，隐私政策的「我们存什么」「交给谁处理」要补上 Apple 那一条。

## 不往外给的东西

scanner 结果里的 `notes` / `csp` / `leap` / `spread` / `ladder` / `rr25` / `optflow`、市场状态里的
`gate_lines` / `halt_csp`，以及持仓快照，都不出现在任何一个手机接口的返回里
（`tests/mobile/test_mobile_service.py::test_option_tickets_and_holdings_never_leave` 钉住这一条）。

## 限流

请求体最多 64 KB（整个服务都一样，`app/core/body_limit.py`），超了回 413；`/stream` 单条消息同样是 64 KB
（Dockerfile 里 uvicorn 的 `--ws-max-size`），超了断开，关闭码 1009。

超了回 429 和要等几秒。代码在 `app/mobile/limit.py`。

| 档 | 按什么数 | 上限 | 管哪些请求 |
|---|---|---|---|
| 注册 / 登录 | 来源 IP | 每分钟 20 次 | `/auth/register`（含 `/start`、`/verify`）、`/auth/login`、`/auth/google`、`/auth/reset`、`/auth/forgot` |
| 邮件 | 用户（找回、注册按来源 IP） | 每小时 5 封 | `/me/email`、`/auth/forgot`、`/auth/register/start` |
| 再确认身份 | 用户 | 10 分钟 10 次 | 带了密码 / Google 凭据的 `/me/password`、`/me/delete`、`/me/email`、`/me/email/remove`、`/me/google`、`/me/google/unlink` |
| 普通 | 用户 | 每分钟 240 次 | 登录后的所有请求 |
| 取数 | 用户 | 每分钟 30 次 | 财务、分部、内部人、增发（要去 SEC 的那几个） |
| 图标 | 来源 IP | 每分钟 600 次 | `/logo/{ticker}` |
| 模型 | 用户 | 每 10 分钟 6 次 | `/admin/earnings/run`（每次调一回模型，要花钱） |

取数那一档单独数、上限低：服务器对 SEC 用的是同一个联系邮箱、同一份 10 次 / 秒的额度，
一个人刷不能连累所有人。密码登录另有按「用户名 + 来源 IP」的连错锁定和按用户名的总上限（见上面「规则」），
和按 IP 的这道各管各的。

## 环境变量

| 变量 | 默认 | 作用 |
|---|---|---|
| `MOBILE_DB` | `jobs/mobile/mobile.db` | 用户库路径 |
| `MOBILE_TOKEN_IDLE_DAYS` | `90` | token 闲置这么多天没用就作废；`0` = 永不过期 |
| `MOBILE_DEFAULT_TICKERS` | 空（跟 watchlist.toml） | 逗号分隔，没改过自己名单的用户看到的默认名单（按这个顺序，最多 50 个，多的截掉）。实时跟随，不在注册时复制；里面 scanner 没有的票会经 `/scan-tickers` 交给 scanner 一起扫 |
| `MOBILE_PUBLIC_DEFAULT_ZONES` | `1` | 设成 `0` 后，非 owner 用户看不到默认价值区，只剩自己填的 |
| `MOBILE_TRUST_PROXY` | 空 | 设成 `1` 后限流和密码连错锁定按 `X-Forwarded-For` 认来源 IP。只有服务只能经反向代理访问时才能开（compose 里已开） |
| `MOBILE_CORS_ORIGINS` | 空 | 逗号分隔的来源。只有用浏览器调试 app 的网页版时才需要 |
| `MOBILE_SCANNER_KEY` | 空（不启用） | watchlist-scanner 来取「别的用户加的票」用的密钥 |
| `MOBILE_LOGO_URL` | 一个公开的免费地址 | 图标上游的地址模板，`{ticker}` 换成代码。设成空 = 不给图标 |
| `MOBILE_CONTACT_EMAIL` | 空 | 介绍页、隐私政策、删除账号说明里的联系邮箱。不设就写「联系邀请你使用的管理员」。上架前要设（见「介绍页、隐私政策和删除账号说明」） |
| `MOBILE_STREAM` | `1` | 设成 `0` 关掉推送报价（`/api/m/stream` 一连上就以 4403 断开，app 退回轮询） |
| `MOBILE_STREAM_SOURCE` | `yahoo` | 推送报价的上游：`yahoo` 或 `finnhub` |
| `FINNHUB_TOKEN` | 空 | `MOBILE_STREAM_SOURCE=finnhub` 时必填；放 `.env`，不进仓库 |
| `MOBILE_FEED_HISTORY` | 空（开） | 设成 `0` 不再留动态的历史快照（已留的照常能查） |
| `MOBILE_FEED_HISTORY_DIR` | 用户库旁边的 `feed-history/` | 动态历史快照放哪 |
| `MOBILE_PUSH` | 空（不推） | 设成 `1` 才起推送轮询 |
| `MOBILE_PUSH_INTERVAL` | `60` | 轮询间隔（秒），最小 10 |
| `MOBILE_ALERTS` | 空（不开） | 设成 `1`（而且 `MOBILE_PUSH=1`）才起盘中提醒的检查循环：价格提醒和 `zone_live` |
| `MOBILE_ALERTS_INTERVAL` | `60` | 盘中提醒多久取一轮报价（秒），最小 30 |
| `EXPO_ACCESS_TOKEN` | 空 | 只有在 Expo 后台开了 enhanced push security 才需要 |
| `FCM_SERVICE_ACCOUNT` | compose 里是 `/secrets/fcm.json` | Firebase 服务账号密钥的路径。文件不存在 = 不直发，全走 Expo |
| `MOBILE_GOOGLE_CLIENT_IDS` | 空（不开 Google 登录） | 逗号分隔的 OAuth 客户端 ID，第一个是 Web 客户端（app 用它当 webClientId，ID token 的 aud 就是它） |
| `RESEND_API_KEY` | 空（不发邮件） | Resend 的 API key；和下一个都设了才开绑定邮箱和邮件找回 |
| `MOBILE_MAIL_FROM` | 空 | 发件人，如 `TickerWing <no-reply@mail.example.com>`，域名要先在 Resend 验证 |
| `MOBILE_EARNINGS` | 空（不盯） | 设成 `1` 才起财报速看的轮询 |
| `MOBILE_EARNINGS_BACKFILL` | 空 | 设成 `1`：第一次见到一只票时把它最近一份业绩 8-K 也跑一遍（不推送），个股页一上线就有内容；每只票多调一次模型 |
| `MOBILE_EARNINGS_TICKERS` | 空（默认名单 + watchlist.toml + 用户们加的票，最多 300 只） | 逗号分隔，整个覆盖要盯的名单。试跑时可以只填两三只 |
| `MOBILE_EARNINGS_HEARTBEAT_URL` | 空 | 心跳服务的地址，轮询正常时每 5 分钟 GET 一次 |
| `LLM_PROVIDER` | 空（看有哪把 key） | `anthropic` / `openai` / `compatible`，见「财报速看 · 用哪家模型」 |
| `LLM_MODEL` | anthropic 是 `claude-opus-5-5`，另两种必填 | 模型名 |
| `LLM_API_KEY` | 空 | key；不设时 anthropic 读 `ANTHROPIC_API_KEY`、openai 读 `OPENAI_API_KEY`。放 `.env`，不进仓库 |
| `LLM_BASE_URL` | 空 | 接口地址，`compatible` 必填 |
| `LLM_EFFORT` / `LLM_JSON_MODE` / `LLM_MAX_TOKENS` / `LLM_TIMEOUT` | 见 `app/core/llm.py` 开头 | 思考力度、怎么要 JSON、回答上限、超时（秒，默认 180） |
| `LLM_FALLBACK_PROVIDER` / `_MODEL` / `_API_KEY` / `_BASE_URL` | 空 | 后备模型：首选没成功时换它再试一次 |
| `OPENFIGI_API_KEY` | 空 | 13F 批量把 CUSIP 换成代码时用。不设也能跑，只是头一次慢（见「13F 大佬动向」） |

## 部署要改的一处

站点现在整个在 Caddy 的 `basic_auth` 后面。一个请求只能带一个 `Authorization` 头，app 带的是
Bearer token，所以 Caddy 要对 `/api/m/*` 放行（这组接口自己验 token），其余路径照旧：

```caddyfile
@mobile path /api/m/*
handle @mobile {
    reverse_proxy sec-downloader:8756
}
handle {
    basic_auth { ... }
    reverse_proxy sec-downloader:8756
}
```

这段在 ibkr-portfolio 那套 Caddyfile 里改，不在本仓库。写法按现有 Caddyfile 的结构调整，
上面只是示意，没有在线上验证过。

## 已知限制

- 动态的历史最多 14 天，而且是按现在的名单和价值区重算的（见「动态的历史」）；不带 `days` 时
  仍然只有最近一份扫描。
- 用户自己填的价值区没有「上一次的位置」可比，所以「进入价值区」这类事件只有默认区间能报。
- 没绑邮箱的账号不能自助找回密码（要找管理员生成重置码）。
- 盘中提醒靠每分钟取一次报价：两轮之间一闪而过的价（冲到又回来）看不到；报价源是 Yahoo 的
  非正式接口。
- 限流的计数在进程内存里：单进程部署没问题，多进程要换成共享存储。
- 实时报价用的 Yahoo 接口只限个人使用，也没有服务保证；被限流时那一轮显示扫描里的价。
- 财报速看只管交 8-K 的公司；毛利率、营业利润这些没有预期可比；预期来自 Yahoo，和彭博 / FactSet
  的口径会有出入；模型抽出来的数字过了程序校验才显示，但要点和摘要是模型写的，要紧的事看原文。
- 图标的默认上游没有授权条款，图的质量也参差（个别 ETF 给的是发行商的标志）。
- 额外的票多了以后跑表会变慢：PE 每只约 10 秒（上限 80 只），申报和内部人第一次要翻一年的
  Form 4（上限 40 只）。超出上限的票没有这几项，不会报错。
