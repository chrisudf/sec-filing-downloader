# -*- coding: utf-8 -*-
"""手机 app 的接口：每屏一个请求，全部按登录用户取数。

    GET    /api/m/me                    我是谁 + 最近一份扫描的时间
    GET    /api/m/me/watchlist          Watchlist 页（名单 + 每只票一行 + 市场状态）
                                        表里还没有 PE 的票顺手排进后台现算（pe_ondemand）
    PUT    /api/m/me/watchlist          整份替换名单 {"tickers": [...]}
    DELETE /api/m/me/watchlist          回到默认名单
    PUT    /api/m/me/zones/{ticker}     填自己的价值区 {"lo": .., "hi": ..}
    DELETE /api/m/me/zones/{ticker}     清掉自己填的，回到默认区间
    GET    /api/m/ticker/{ticker}       个股卡片
    GET    /api/m/feed                  动态页（最近一份开盘 / 尾盘扫描里和我名单有关的事）
    GET    /api/m/feed?days=14          同上，但看最近 N 天各份扫描（服务器自己留的精简快照，见 mobile_history）
    GET    /api/m/quotes?tickers=A,B    实时报价（经服务器向 Yahoo 取，缓存 15 秒；见 mobile_quotes）
    GET    /api/m/chart/{ticker}?range=1Y  价格走势：日线收盘 + 20/200 日线（3M/6M/1Y/5Y；见 mobile_chart）
    WS     /api/m/stream                推送报价：有成交就推，每秒最多一次（协议见 mobile_stream）
    GET    /api/m/company/{ticker}      加票前查一下：SEC 的代码表里有没有、公司叫什么
    GET    /api/m/company/search?q=..   按公司名或代码找票 -> {"results": [{"ticker", "name"}], "table_loaded"}
    GET    /api/m/scan-tickers          给 watchlist-scanner 用：用户们加的、默认名单以外的票
                                        （不是用户 token，是 MOBILE_SCANNER_KEY）
    GET    /api/m/me/notify             推送：服务器开没开、我登记了几台设备、各类别的开关
    PUT    /api/m/me/notify             改类别开关 {"state": bool, "filing": .., "insider": .., "calendar": ..,
                                        "zone_live": .., "brief": ..}
                                        和静音时段 {"quiet": {"start": "22:00", "end": "07:30", "tz": ".."} | null}
    GET    /api/m/me/alerts             价格提醒 -> {"alerts": [{"id", "ticker", "kind", "price", "created",
                                        "triggered_at"}], "max", "server_enabled"}
    POST   /api/m/me/alerts             加一条 {"ticker", "kind": "above" | "below", "price"}
    DELETE /api/m/me/alerts/{id}        删一条
    POST   /api/m/me/alerts/{id}/rearm  触发过的重新打开
    PUT    /api/m/me/devices            登记这台设备 {"token": "ExponentPushToken[..]", "platform": "ios"}
                                        安卓可多带 "fcm": Firebase 设备号（有就直发，见 mobile_fcm）
    DELETE /api/m/me/devices/{token}    注销这台设备（退出登录时调）
    GET    /api/m/financials/{ticker}   财务图表：营收 / 利润 / 利润率 / EPS / 现金流 / 现金与债务
    GET    /api/m/segments/{ticker}     分部营收和客户集中度（首次要逐份解析申报，约 10-60 秒）
    GET    /api/m/insider/{ticker}      内部人交易明细（Form 4，近一年；首次约 10-60 秒）
    GET    /api/m/offering/{ticker}     最近一次定价增发和 ATM 额度（一句话 + 明细）
    GET    /api/m/13f/{ticker}          13F 大佬动向：跟踪的管理人上一季建 / 加 / 减 / 清（见 mobile_13f）
    GET    /api/m/earnings/{ticker}     财报速看：最近一份业绩新闻稿的实际数和预期差多少（见 mobile_earnings）

    POST   /api/m/auth/register/start   邮箱注册第一步 {"invite", "username", "password", "email"}：
                                        发 6 位验证码到邮箱，还不开号 -> {"sent", "minutes"}
    POST   /api/m/auth/register/verify  第二步 {"email", "code"}：码对了才开号 -> {"token", "user"}
    POST   /api/m/auth/register         老的直接注册（不验邮箱）：服务器开了邮件时回 400 code=need_email
    POST   /api/m/auth/login            密码登录 {"username", "password"} -> {"token", "user"}
    POST   /api/m/auth/logout           作废当前这个 token
    GET    /api/m/me/sessions           我在哪些设备上登录着 -> {"sessions": [{"id", "created", "last_used", "current"}]}
    DELETE /api/m/me/sessions/{id}      让那一台退出（当前这台用 logout）
    POST   /api/m/me/sessions/revoke-others  除了这一台全部退出 -> {"ok", "revoked", "reregister"}
    POST   /api/m/me/reauth             再确认一次是本人 {"password" | "id_token"} -> {"ok", "minutes"}
    POST   /api/m/me/password           改密码 {"old", "new"}，别的设备要重新登录
    POST   /api/m/me/delete             删除账号 {"password"}：这个人的所有数据一并删掉
    POST   /api/m/auth/reset            凭重置码（管理员给的或邮件收到的）设新密码 {"username", "code", "password"}
                                        （username 的值可以是用户名或绑定的邮箱）
                                        -> {"token", "user"}；别的设备全部退出
    GET    /api/m/auth/config           登录页开哪些按钮 -> {"google_client_id", "mail", "signup_email"}
    POST   /api/m/auth/google           Google 登录 {"id_token"} -> {"token", "user"}；还没账号时
                                        回 409 code=need_invite，再带 {"invite", "username"} 开号
    POST   /api/m/auth/forgot           忘记密码 {"login": 用户名或邮箱}：发重置码到绑定的邮箱
    POST   /api/m/me/google             绑定 / 换绑 Google {"id_token", "password" | "reauth_id_token"}
    POST   /api/m/me/google/unlink      解绑 Google {"password"}（要先有密码）
    POST   /api/m/me/email              绑定邮箱 {"email", "password" | "id_token"}：发验证码
    POST   /api/m/me/email/verify       填验证码 {"code"}
    POST   /api/m/me/email/remove       解绑邮箱 {"password" | "id_token"}
                                        （这几个都要再确认一次是本人，见 docs「敏感操作要再确认一次」；
                                        老 app 用的 DELETE /me/google、DELETE /me/email 只对没有
                                        密码也没绑 Google 的账号放行）
  管理员（is_owner）才能用的：
    GET    /api/m/admin/invites         邀请码列表（编号、备注、到期、谁用了）
    POST   /api/m/admin/invites         发一个邀请码 {"note"} -> {"code", ...}（明文只给这一次）
    DELETE /api/m/admin/invites/{id}    作废一个还没用的邀请码
    GET    /api/m/admin/users           用户列表（最后活跃、登录设备数）
    POST   /api/m/admin/users/{id}/reset-code   给这个人生成重置码 -> {"code", "name", "minutes"}
    POST   /api/m/admin/users/{id}/sign-out     让这个人所有设备退出登录
    POST   /api/m/admin/users/{id}/disable      停用 / 恢复 {"disabled": bool}
    POST   /api/m/admin/users/{id}/delete       删号
                                        （会改东西的几个要求当前登录 10 分钟内确认过是本人：
                                        POST /me/reauth，否则 403 code=reauth_required）

登录：请求头 Authorization: Bearer <token>。token 要么用 `python -m app.mobile.store` 发，
要么来自上面的注册 / 密码登录（auth 开头的两个不用带 token）。
站点前面的 Caddy basic_auth 要对 /api/m/* 放行（一个请求只能带一个 Authorization）。

前面这些只读 scanner 和 PE 批量表已经落盘的文件，不联网；只有最后两个财务接口会去 SEC 取数
（和网页端 /api/financials、/api/segments 共用同一份缓存和同一套口径，这里只是裁掉手机用不到的
字段、加上登录）。字段按白名单取：scanner 结果里的
notes / csp / leap / spread / ladder / rr25 / optflow 都不往外给 —— 手机端不出期权票，
也不显示持仓。

默认名单（用户没改过自己的名单时看到的）：MOBILE_DEFAULT_TICKERS（逗号分隔，按这个顺序）>
watchlist.toml 的名单。是实时跟随的，不在注册时复制；用户在 app 里改一次就存成自己的一份。

价值区：用户自己填的 > 默认（watchlist.toml 里的区间）> 没有。MOBILE_PUBLIC_DEFAULT_ZONES=0
时非 owner 用户看不到默认区间，只剩自己填的。状态标签按生效的价值区重贴，见 mobile_view。
"""
from __future__ import annotations

from fastapi import APIRouter

from app.mobile.routes import admin, auth, data, watchlist

# 顺序和拆开之前一样：FastAPI 按注册顺序匹配（/company/search 要在 /company/{ticker} 前面，
# 同在 watchlist 里）
router = APIRouter(prefix="/api/m")
for _part in (auth, admin, watchlist, data):
    router.include_router(_part.router)
