# -*- coding: utf-8 -*-
"""TickerWing 的介绍页和隐私政策（静态 HTML，不用登录）。

Google 登录的同意屏幕要发布到 Production，必须填首页和隐私政策两个链接。放在 /api/m/ 下面，
是因为站点前面的 Caddy 只对 /api/m/* 免 basic auth。

    GET /api/m/legal            介绍页（同意屏幕的「首页」）
    GET /api/m/legal/privacy    隐私政策
"""
from __future__ import annotations

from fastapi import APIRouter
from fastapi.responses import HTMLResponse

router = APIRouter(prefix="/api/m/legal")

UPDATED = "2026-12-06"

_STYLE = """
body{font:16px/1.65 -apple-system,BlinkMacSystemFont,"Segoe UI","PingFang SC","Microsoft YaHei",sans-serif;
max-width:720px;margin:0 auto;padding:32px 20px 64px;color:#1a1a1a;background:#fff}
h1{font-size:28px;margin:0 0 4px}h2{font-size:19px;margin:32px 0 8px}
p,li{color:#333}small,.muted{color:#777}a{color:#037047}ul{padding-left:22px}
@media (prefers-color-scheme:dark){body{background:#111;color:#eee}p,li{color:#ccc}}
"""


def _page(title: str, body: str) -> HTMLResponse:
    return HTMLResponse(
        f'<!DOCTYPE html><html lang="zh-CN"><head><meta charset="utf-8">'
        f'<meta name="viewport" content="width=device-width,initial-scale=1">'
        f"<title>{title}</title><style>{_STYLE}</style></head><body>{body}</body></html>",
        headers={"Cache-Control": "public, max-age=3600"})


@router.get("", response_class=HTMLResponse)
def home():
    return _page("TickerWing", """
<h1>TickerWing</h1>
<p class="muted">美股自选的整理工具 · 仅限受邀用户</p>
<p>TickerWing 是一个安卓 app，把你关注的美股整理在一屏里：价格、技术状态、价值区、PE 分位，
以及 SEC 申报、内部人交易、增发等公开信息，有变化时推送提醒。</p>
<p>目前只给受邀的家人朋友使用，注册需要管理员发的邀请码。</p>
<p>内容是公开数据的整理，不是投资建议。</p>
<p><a href="/api/m/legal/privacy">隐私政策</a></p>
""")


@router.get("/privacy", response_class=HTMLResponse)
def privacy():
    return _page("TickerWing 隐私政策", f"""
<h1>TickerWing 隐私政策</h1>
<p class="muted">更新于 {UPDATED}</p>

<h2>我们存什么</h2>
<ul>
<li><b>账号</b>：用户名；密码只存加盐的 scrypt 摘要，不存明文。</li>
<li><b>邮箱</b>（可选）：你自己绑定、验证过的邮箱，只用来发验证码和找回密码的重置码。</li>
<li><b>Google 登录</b>（可选）：你用 Google 登录或绑定 Google 时，我们只收 Google 给的账号编号和
已验证的邮箱，用来认出是你。不读你的通讯录、云端硬盘、Gmail 或其他任何 Google 数据。</li>
<li><b>你的设置</b>：自选名单、自己填的价值区、通知开关和静音时段。</li>
<li><b>设备</b>：开启通知时，这台设备的推送标识（Expo / Firebase），用来给你发提醒。</li>
<li><b>推送记录</b>：哪些提醒已经推过、上次推送时各只票的状态，用来不重复推送；以及推送服务的送达回执（几天后自动清掉）。</li>
<li><b>登录记录</b>：登录凭据的摘要和最近使用时间（90 天不用自动失效），以及密码连错的次数（防暴力破解）。</li>
</ul>
<p>我们不收集位置、通讯录、照片，不做广告追踪，不卖、不出租任何数据。</p>

<h2>交给谁处理</h2>
<ul>
<li>服务器托管在 DigitalOcean。</li>
<li>推送经 Expo 和 Google Firebase Cloud Messaging 发到你的手机。</li>
<li>验证码 / 重置码邮件经 Resend 发出。</li>
<li>Google 登录由 Google 完成身份验证。</li>
</ul>
<p>行情和公司数据是服务器去公开来源（SEC EDGAR 等）取的，取数时不带你的任何个人信息。</p>

<h2>保存多久、怎么删除</h2>
<p>数据在你的账号存在期间保存。你可以随时在 app 里「设置 → 删除账号」，服务器上你的账号、名单、
价值区、邮箱、Google 绑定、设备和通知设置会一并删除；之后只在每日备份里留存最多 30 天。
邮箱和 Google 也可以在「设置 → 登录方式」里单独解绑。</p>

<h2>联系</h2>
<p>有任何问题，联系邀请你使用的管理员。</p>
""")
