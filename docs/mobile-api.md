# 手机接口（`/api/m/*`）

给手机 app 用的一组接口：每屏一个请求，全部按登录用户取数。代码在
`app/mobile_service.py`（路由）、`app/mobile_view.py`（按用户的价值区重贴状态，纯函数）、
`app/mobile_store.py`（用户、token、各自的名单和价值区，SQLite）。

除最后两个财务接口外，只读 scanner 和 PE 批量表已经落盘的文件，不联网。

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
| GET | `/api/m/me/notify` | 推送：服务器开没开、我登记了几台设备、各类别开关 |
| PUT | `/api/m/me/notify` | 改类别开关和静音时段，只改给了的项 `{"calendar": true}`、`{"quiet": {"start": "22:00", "end": "07:30", "tz": "Australia/Brisbane"}}`；`{"quiet": null}` 取消 |
| PUT | `/api/m/me/devices` | 登记这台设备 `{"token": "ExponentPushToken[..]", "platform": "ios"}` |
| DELETE | `/api/m/me/devices/{token}` | 注销这台设备 |
| GET | `/api/m/financials/{ticker}?freq=&years=` | 财务图表：营收 / 利润 / 利润率 / EPS / 现金流 / 现金与债务 |
| GET | `/api/m/segments/{ticker}?freq=&years=` | 分部营收（首次要逐份解析申报，约 10–60 秒） |

请求头带 `Authorization: Bearer <token>`，没有或不对一律 401。

## 用户和 token

没有注册接口。在服务器上用命令行建（容器里就是 `docker compose exec sec-downloader ...`）：

```bash
python -m app.mobile_store add-user alice --owner   # 打印一次 token，之后查不回来
python -m app.mobile_store new-token alice          # 再发一个
python -m app.mobile_store revoke-tokens alice      # 作废这个用户的全部 token，并删掉他的推送设备
python -m app.mobile_store list-users
```

库里只存 token 的 SHA-256。库文件默认在 `jobs/mobile/mobile.db`（compose 里 `jobs` 是持久卷），
可以用环境变量 `MOBILE_DB` 改。

## 名单和价值区的规则

- **名单**：用户没改过就跟随默认名单（`watchlist.toml` 里的顺序），改 toml 后自动跟着变；
  第一次在 app 里改动时整份存成自己的。不在扫描名单里的票可以加，但只有空行。
- **价值区**：用户自己填的 > 默认（`watchlist.toml` 的 `value_zone`）> 没有。
  scanner 检出拆股后作废的默认区间（`zone_invalid`）不再给。
- **状态标签**按生效的价值区重贴。默认区间直接用 scanner 的结果；自己填的区间只在
  「收盘在 20 日线下、且不是右侧止损当天」时把 `PULLBACK` 改成 `LEFT_ZONE` / `NEAR_ZONE`，
  和 `scanner.next_state` 同一套判定。**改 scanner 的状态机或 `zone_position` 文案时要同步改
  `mobile_view.py`。**

## 推送

代码在 `app/mobile_push.py`。**默认不启动**，`MOBILE_PUSH=1` 才在服务启动时起一个轮询
（每分钟一轮）。只支持单进程部署，多个 worker 会各推一遍。

每来一份新扫描，按用户比出新发生的事，**一个用户一份扫描只推一条**：一件事时标题是代码、
点进去是那只票；多件事时合成「尾盘扫描：N 件新事」、点进去是动态页。

| 类别 | 报什么 | 默认 |
|---|---|---|
| `state` | 跌破 20 日线（右侧止损）、状态变了、进入价值区、跌破价值区下沿 | 开 |
| `filing` | 近 7 天 8-K 里要紧的两档 | 开 |
| `insider` | 内部人买入汇总的笔数或人数变了 | 开 |
| `calendar` | 财报 / 除息在 2 天内 | 关 |

几条规则：

- 状态和价值区位置是拿这次尾盘和**上一次尾盘记下的快照**比出来的，按用户自己的价值区算。
  所以自己填的区间也能报「进入价值区」（动态页不存历史，做不到）。开盘扫描不比状态。
- 用户刚登记设备的第一轮只记账不推。
- 用户关掉的类别照样记账，之后打开不补推旧事。
- 用户改了某只票的价值区，快照里这只票当场对齐到新区间，不会把「改区间导致的标签变化」
  当成行情推出去。
- **静音时段**：用户设的一段本地时间（可以跨午夜，按用户给的时区算，夏令时跟着当地走）。
  这段时间里有事要推就先不处理这份扫描，静音一结束照常发；中间又来了新扫描，攒下来的事
  合在一条里。没事可推的扫描照常记账。静音结束后最多晚一轮（一分钟）发出。
- **回执**：Expo 当下回的只是「收下了」。发出去满 15 分钟后再向 Expo 查一次真正的投递结果，
  查出设备已失效的删掉，别的错（证书不对、消息太大）写进日志。Expo 只留 24 小时。
- Expo 说设备失效（`DeviceNotRegistered`）就删掉这台设备。网络不通、429、5xx 不记账，
  下一轮整份重来；Expo 明确拒绝的请求不重试。

发送走 Expo 推送服务，不需要密钥（除非在 Expo 后台开了 enhanced push security，那时配
`EXPO_ACCESS_TOKEN`）。**通知内容（代码和事件标题）会经过 Expo 的服务器。**

## 不往外给的东西

scanner 结果里的 `notes` / `csp` / `leap` / `spread` / `ladder` / `rr25` / `optflow`、市场状态里的
`gate_lines` / `halt_csp`，以及持仓快照，都不出现在任何一个手机接口的返回里
（`tests/test_mobile_service.py::test_option_tickets_and_holdings_never_leave` 钉住这一条）。

## 环境变量

| 变量 | 默认 | 作用 |
|---|---|---|
| `MOBILE_DB` | `jobs/mobile/mobile.db` | 用户库路径 |
| `MOBILE_PUBLIC_DEFAULT_ZONES` | `1` | 设成 `0` 后，非 owner 用户看不到默认价值区，只剩自己填的 |
| `MOBILE_CORS_ORIGINS` | 空 | 逗号分隔的来源。只有用浏览器调试 app 的网页版时才需要 |
| `MOBILE_PUSH` | 空（不推） | 设成 `1` 才起推送轮询 |
| `MOBILE_PUSH_INTERVAL` | `60` | 轮询间隔（秒），最小 10 |
| `EXPO_ACCESS_TOKEN` | 空 | 只有在 Expo 后台开了 enhanced push security 才需要 |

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

- 动态不存历史，换一份扫描就换一批。
- 用户自己填的价值区没有「上一次的位置」可比，所以「进入价值区」这类事件只有默认区间能报。
- 没有注册，没有限流（token 是 32 字节随机数，暴力猜不现实，但上架前要加限流）。
