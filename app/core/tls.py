"""共用的 TLS 配置。

每建一个 httpx 客户端默认都要重读一遍证书包，约 175 毫秒（Windows 上量的），而且这段时间事件循环
是停住的。手机的报价、图标这些接口调用很密，所以证书包整个进程只读一次。
"""
from __future__ import annotations

import ssl
from functools import lru_cache

import httpx


@lru_cache(maxsize=1)
def context() -> ssl.SSLContext:
    return httpx.create_ssl_context()
