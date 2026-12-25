# -*- coding: utf-8 -*-
"""请求体大小上限。

FastAPI 先把整个请求体收完、解析完，才轮到限流和登录检查，所以上限要放在最外面这一层。
这个应用没有上传文件的接口，最大的正常请求（绑定 Google：两个 ID token）约 16 KB。
WebSocket 单条消息的上限是 uvicorn 的启动参数（Dockerfile 的 --ws-max-size），不归这里管。
"""
from __future__ import annotations

from starlette.exceptions import HTTPException
from starlette.responses import JSONResponse

MAX_BODY = 64 * 1024
TOO_BIG = "请求内容太大"


class BodyLimit:
    """纯 ASGI 中间件。带 Content-Length 且超了的直接回 413，一个字节都不收；
    分块传输没有这个头，所以再按实际收到的字节数查一遍。"""

    def __init__(self, app, limit: int = MAX_BODY):
        self.app, self.limit = app, limit

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            return await self.app(scope, receive, send)
        length = next((v for k, v in scope["headers"] if k == b"content-length"), b"")
        if length.isdigit() and int(length) > self.limit:
            return await JSONResponse({"detail": TOO_BIG}, status_code=413)(scope, receive, send)
        got = 0

        async def counted():
            nonlocal got
            message = await receive()
            if message["type"] == "http.request":
                got += len(message.get("body", b""))
                if got > self.limit:        # 在路由读请求体时抛出，由应用的异常处理回 413
                    raise HTTPException(413, TOO_BIG)
            return message

        await self.app(scope, counted, send)
