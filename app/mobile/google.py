# -*- coding: utf-8 -*-
"""Google 登录：校验 app 传上来的 Google ID token。

app 用原生 Google 登录拿到 ID token（JWT，Google 签名），原样交给服务器；服务器用
Google 公布的公钥验签名、过期时间、签发方，再看 aud 是不是我们的客户端 ID。
通过了就信 sub（Google 账号编号，永不变）和 email（email_verified 为真时）。

    MOBILE_GOOGLE_CLIENT_IDS   逗号分隔的 OAuth 客户端 ID；第一个是 Web 客户端，
                               app 拿它当 webClientId，ID token 的 aud 就是它。
                               不设 = 不开 Google 登录
"""
from __future__ import annotations

import os

import requests
from google.auth.transport.requests import Request
from google.oauth2 import id_token

from app.mobile.store import AccountError

_session = requests.Session()     # 复用连接；公钥每次都按 Google 给的缓存头取，量很小


def client_ids() -> list[str]:
    return [c.strip() for c in os.environ.get("MOBILE_GOOGLE_CLIENT_IDS", "").split(",")
            if c.strip()]


def web_client_id() -> str | None:
    ids = client_ids()
    return ids[0] if ids else None


def verify(token: str) -> dict:
    """验 ID token，返回 {"sub", "email"}（email 只在 Google 说验证过时才有值）。
    没开、token 不对、过期、不是给我们的，一律抛 AccountError。"""
    ids = client_ids()
    if not ids:
        raise AccountError("服务器没开 Google 登录")
    try:
        info = id_token.verify_oauth2_token(token, Request(session=_session), audience=ids,
                                            clock_skew_in_seconds=10)
    except Exception:       # 签名 / 过期 / aud / 格式不对，以及取 Google 公钥失败
        raise AccountError("Google 登录没通过，请重试") from None
    if info.get("iss") not in ("accounts.google.com", "https://accounts.google.com"):
        raise AccountError("Google 登录没通过，请重试")
    email = (info.get("email") or "").strip().lower() if info.get("email_verified") else ""
    return {"sub": str(info["sub"]), "email": email or None}
