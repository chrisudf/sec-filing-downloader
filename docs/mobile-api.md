# 手机接口（`/api/m/*`）

给手机 app 用的一组接口：每屏一个请求，全部按登录用户取数。代码在
`app/mobile_service.py`（路由）、`app/mobile_view.py`（按用户的价值区重贴状态，纯函数）、
`app/mobile_store.py`（用户、token、各自的名单和价值区，SQLite）。

只读 scanner 和 PE 批量表已经落盘的文件，不联网。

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

请求头带 `Authorization: Bearer <token>`，没有或不对一律 401。

## 用户和 token

没有注册接口。在服务器上用命令行建（容器里就是 `docker compose exec sec-downloader ...`）：

```bash
python -m app.mobile_store add-user alice --owner   # 打印一次 token，之后查不回来
python -m app.mobile_store new-token alice          # 再发一个
python -m app.mobile_store revoke-tokens alice      # 作废这个用户的全部 token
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
- 没有推送，没有注册，没有限流（token 是 32 字节随机数，暴力猜不现实，但上架前要加限流）。
