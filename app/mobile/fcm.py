# -*- coding: utf-8 -*-
"""安卓推送的直发通道：不经 Expo，直接调 Firebase（FCM HTTP v1）发「通知消息」。

为什么要有这一条：Expo 发到安卓的是数据消息，要先把 app 叫醒、由 app 自己弹通知。
小米 / 红米（HyperOS）这类系统会冻住后台的 app，消息到了也弹不出来，要等用户打开 app
才一起冒出来（2026-12 红米 Note 15 实测）。通知消息由 app 里的 Firebase 库
直接弹出来，不用等 app 的界面和 JS 起来；进程被系统回收了也行（模拟器实测）。红米冻住时
放不放行，以真机为准。app 被用户从最近任务里划掉（小米当作强行停止）时两种都收不到。

只在两样都有时才用：
  - 服务器配了服务账号密钥：FCM_SERVICE_ACCOUNT = 密钥 JSON 的路径（不进仓库、不进镜像）
  - 设备登记时报了 Firebase 设备号（新版 app 才报，见 mobile_store.devices.fcm）
缺一样就照旧走 Expo。直发失败（除了「设备号失效」）也退回 Expo 再发一次，宁可晚不可丢。

https://firebase.google.com/docs/cloud-messaging/send/v1-api
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
import threading
import time
from pathlib import Path

import httpx

from app.core import tls

log = logging.getLogger("mobile_fcm")

SCOPE = "https://www.googleapis.com/auth/firebase.messaging"
SEND_URL = "https://fcm.googleapis.com/v1/projects/{project}/messages:send"
CHANNEL = "alerts"          # app 建的高重要性渠道（会弹横幅）；老的 default 渠道不弹
CONCURRENCY = 8             # v1 一次一条，同时发几条
TOKEN_MARGIN = 300          # access token 离过期不到这么多秒就换

_lock = threading.Lock()
_creds = None


def key_path() -> Path | None:
    p = os.environ.get("FCM_SERVICE_ACCOUNT", "").strip()
    return Path(p) if p else None


def configured() -> bool:
    p = key_path()
    return bool(p and p.is_file())


def _credentials():
    global _creds
    if _creds is None:
        from google.oauth2 import service_account   # 没配直发时不需要这个包
        _creds = service_account.Credentials.from_service_account_file(str(key_path()),
                                                                       scopes=[SCOPE])
    return _creds


def access() -> tuple[str, str]:
    """(project_id, access token)。token 快过期才去谷歌换新的。同步、会联网。"""
    from google.auth.transport.requests import Request
    with _lock:
        c = _credentials()
        if not c.valid or (c.expiry and c.expiry.timestamp() - time.time() < TOKEN_MARGIN):
            c.refresh(Request())
        return c.project_id, c.token


def message(fcm: str, msg: dict) -> dict:
    """把 Expo 格式的一条通知（title / body / data）换成 FCM v1 的通知消息。纯函数。

    一律高优先级：通知消息都是用户看得见的，谷歌允许；普通优先级在省电时会被压着。"""
    data = {k: v if isinstance(v, str) else json.dumps(v, ensure_ascii=False)
            for k, v in (msg.get("data") or {}).items()}
    return {"message": {
        "token": fcm,
        "notification": {"title": msg.get("title", ""), "body": msg.get("body", "")},
        "data": data,
        "android": {"priority": "high",
                    "notification": {"channel_id": CHANNEL, "default_sound": True}},
    }}


async def _post(client: httpx.AsyncClient, project: str, token: str, body: dict):
    r = await client.post(SEND_URL.format(project=project), json=body,
                          headers={"authorization": f"Bearer {token}"})
    try:
        return r.status_code, r.json()
    except ValueError:
        return r.status_code, {}


def _error_code(body: dict) -> str | None:
    """v1 的错误码在 error.details[].errorCode（UNREGISTERED 等），没有就用 error.status。"""
    err = body.get("error") or {}
    for d in err.get("details") or []:
        if isinstance(d, dict) and d.get("errorCode"):
            return d["errorCode"]
    return err.get("status")


async def send(items: list[tuple[str, dict]], post=None) -> dict:
    """items = [(Firebase 设备号, Expo 格式的通知)]。返回
    {"ok": [设备号], "dead": [失效的设备号], "fallback": [要退回 Expo 的设备号], "errors": [说明]}。

    dead 只认 UNREGISTERED（app 卸了 / 设备号换了）。别的错误（鉴权、限流、5xx、
    请求格式）都退回 Expo：可能是我们这边的问题，不能因此把设备号清掉。
    post 只给测试用：async (project, token, body) -> (status, json)。"""
    out = {"ok": [], "dead": [], "fallback": [], "errors": []}
    if not items:
        return out
    try:
        project, token = await asyncio.to_thread(access)
    except Exception as e:  # noqa: BLE001 —— 密钥坏了 / 连不上谷歌：整批退回 Expo
        out["fallback"] = [f for f, _ in items]
        out["errors"].append(f"拿不到 Firebase 授权: {type(e).__name__}")
        return out

    sem = asyncio.Semaphore(CONCURRENCY)
    async with httpx.AsyncClient(timeout=15, verify=tls.context()) as client:
        send_one = post or (lambda p, t, b: _post(client, p, t, b))

        async def one(fcm: str, msg: dict):
            async with sem:
                try:
                    status, body = await send_one(project, token, message(fcm, msg))
                except (httpx.HTTPError, OSError) as e:
                    return fcm, None, f"连不上 Firebase: {type(e).__name__}"
            if status == 200:
                return fcm, "ok", None
            code = _error_code(body)
            if code == "UNREGISTERED":
                return fcm, "dead", None
            return fcm, None, f"Firebase 拒绝 ({status}: {code or '无说明'})"

        for fcm, result, err in await asyncio.gather(*(one(f, m) for f, m in items)):
            if result:
                out[result].append(fcm)
            else:
                out["fallback"].append(fcm)
                out["errors"].append(err)
    return out
