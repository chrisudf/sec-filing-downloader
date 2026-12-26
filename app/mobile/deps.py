# -*- coding: utf-8 -*-
"""手机接口的登录和限流依赖：current_user / owner_user / owner_confirmed / sec_user / auth_gate。"""
from __future__ import annotations

from fastapi import Depends, Header, Request

from app.core import edgar
from app.mobile import limit as mobile_limit
from app.mobile import store

# --------------------------------------------------------------------------
# 登录
# --------------------------------------------------------------------------

def current_user(authorization: str | None = Header(default=None)) -> dict:
    scheme, _, token = (authorization or "").partition(" ")
    user = store.user_for_token(token.strip()) if scheme.lower() == "bearer" else None
    if user is None:
        raise edgar.EdgarError(401, "未登录或 token 无效")
    throttle(mobile_limit.USER, str(user["id"]))
    # 当前这个 token 留着：退出登录、改密码要知道是哪一个。不会出现在任何返回里
    return {**user, "token": token.strip()}


def owner_user(user: dict = Depends(current_user)) -> dict:
    if not user["is_owner"]:
        raise edgar.EdgarError(403, "只有管理员能用")
    return user


REAUTH_NEEDED = "这一步要先确认是你本人（再输一次密码）。看不到输入框的话，把 app 更新到最新版"


def owner_confirmed(user: dict = Depends(owner_user)) -> dict:
    """管理员的写操作用这个：当前这个登录要在 REAUTH_MINUTES 分钟内确认过是本人
    （POST /me/reauth，或者刚用密码 / Google 登录）。管理员的 token 被人拿到时，
    不能直接拿它发邀请码、给人生成重置码、停用和删别人的号。
    既没密码也没绑 Google 的管理员（命令行建的号）没有可以拿来确认的东西，放行 ——
    这种号等于只靠 token 保护，最好给它设个密码。"""
    if not store.reauth_exempt(user["id"]) and not store.reauth_fresh(user["token"]):
        raise edgar.EdgarError(403, REAUTH_NEEDED, code="reauth_required")
    return user


def throttle(bucket: tuple, who: str, *, count: bool = True) -> None:
    """超了回 429。count=False：只看还有没有额度，先不扣。"""
    wait = mobile_limit.limiter.allow(bucket, who, count=count)
    if wait:
        raise edgar.EdgarError(429, f"请求太频繁，{int(wait) + 1} 秒后再试")


def sec_user(user: dict = Depends(current_user)) -> dict:
    """要去 SEC 取数的接口用这个：在普通额度之外再数一份更紧的。"""
    throttle(mobile_limit.SEC, str(user["id"]))
    return user


def auth_gate(request: Request) -> None:
    """注册和密码登录：还没有用户，按来源 IP 数。"""
    throttle(mobile_limit.AUTH, mobile_limit.client_ip(request))
