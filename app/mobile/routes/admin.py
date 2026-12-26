# -*- coding: utf-8 -*-
"""手机接口 · 管理员：邀请码、用户列表、重置码、让人退出登录、停用、删号。

路由前缀 /api/m 在 app/mobile/api.py 里统一加；接口一览见那个文件的说明和 docs/mobile-api.md。
"""
from __future__ import annotations

import logging
from typing import Annotated

from fastapi import APIRouter, Depends
from fastapi import Path as PathParam
from pydantic import BaseModel

from app.core import edgar
from app.mobile import store
from app.mobile import stream as mobile_stream
from app.mobile.deps import owner_confirmed, owner_user

router = APIRouter()
log = logging.getLogger(__name__)


# --------------------------------------------------------------------------
# 管理员：邀请码、重置码、让人退出登录
# --------------------------------------------------------------------------

NOTE_MAX = 60


class InviteBody(BaseModel):
    note: str = ""
    permanent: bool = False


class InvitePatch(BaseModel):
    permanent: bool


@router.get("/admin/invites")
def admin_invites(user: dict = Depends(owner_user)):
    return {"invites": store.list_invites()[::-1], "days": store.INVITE_DAYS}   # 新的在前


@router.post("/admin/invites")
def admin_new_invite(body: InviteBody, user: dict = Depends(owner_confirmed)):
    note = body.note.strip()
    if len(note) > NOTE_MAX:
        raise edgar.EdgarError(400, f"备注最多 {NOTE_MAX} 个字")
    code = store.add_invite(note, permanent=body.permanent)
    inv = next(i for i in store.list_invites() if i["id"] == store.code_invite_id(code))
    return {**inv, "code": code}


@router.patch("/admin/invites/{iid}")
def admin_patch_invite(iid: str, body: InvitePatch, user: dict = Depends(owner_confirmed)):
    """没用过的码改成永久 / 改回按天过期（改回时仍从生成那天算，超过了就立刻失效）。"""
    if not store.set_invite_permanent(iid, body.permanent):
        raise edgar.EdgarError(404, "没有这个邀请码，或者已经用过了")
    return next(i for i in store.list_invites() if i["id"] == iid)


@router.delete("/admin/invites/{iid}")
def admin_revoke_invite(iid: str, user: dict = Depends(owner_confirmed)):
    if not store.revoke_invite(iid):
        raise edgar.EdgarError(404, "没有这个邀请码，或者已经用过了")
    return {"ok": True}


@router.get("/admin/users")
def admin_users(user: dict = Depends(owner_user)):
    return {"users": [{"id": u["id"], "name": u["name"], "is_owner": bool(u["is_owner"]),
                       "created": u["created"], "last_seen": u["last_seen"],
                       "sessions": u["tokens"], "devices": u["devices"],
                       "has_password": bool(u["has_password"]), "disabled": bool(u["disabled"]),
                       "me": u["id"] == user["id"]}
                      for u in store.list_users()],
            "token_idle_days": store.token_idle_days()}


Uid = Annotated[int, PathParam(ge=1, le=store.MAX_ID)]


def _target(uid: int) -> dict:
    target = next((u for u in store.list_users() if u["id"] == uid), None)
    if target is None:
        raise edgar.EdgarError(404, "没有这个用户")
    return target


@router.post("/admin/users/{uid}/reset-code")
def admin_reset_code(uid: Uid, user: dict = Depends(owner_confirmed)):
    target = _target(uid)
    if target["is_owner"] and uid != user["id"]:
        raise edgar.EdgarError(400, "不能给别的管理员生成重置码：在服务器上用命令行 set-password 改")
    if target["disabled"]:
        raise edgar.EdgarError(400, "这个账号已停用：先恢复，再给重置码")
    code = store.new_reset_code(uid)
    return {"code": code, "name": target["name"], "minutes": store.RESET_MINUTES}


async def _kick_streams(uid: int) -> None:
    """登录全被作废的人：连着的报价推送马上断开（不然要等 STREAM_RECHECK 才发现）。"""
    try:
        await mobile_stream.hub.kick_user(uid)
    except Exception as e:      # noqa: BLE001 —— 断不掉也不影响这次操作，最多晚几分钟
        log.warning("mobile stream kick: %s", e)


def _other_member(uid: int, me: dict, verb: str) -> dict:
    """停用 / 删除的对象：不能是自己，不能是别的管理员（管理员之间互相动不了，要动用命令行）。"""
    target = _target(uid)
    if uid == me["id"]:
        raise edgar.EdgarError(400, f"不能{verb}自己")
    if target["is_owner"]:
        raise edgar.EdgarError(400, f"不能{verb}别的管理员")
    return target


@router.post("/admin/users/{uid}/sign-out")
async def admin_sign_out(uid: Uid, user: dict = Depends(owner_confirmed)):
    if uid == user["id"]:
        raise edgar.EdgarError(400, "不能让自己退出：在设置里退出登录，或改密码")
    if _target(uid)["is_owner"]:
        raise edgar.EdgarError(400, "不能让别的管理员退出：在服务器上用命令行 revoke-tokens")
    revoked = store.sign_out_user(uid)
    await _kick_streams(uid)
    return {"ok": True, "revoked": revoked}


class DisableBody(BaseModel):
    disabled: bool


@router.post("/admin/users/{uid}/disable")
async def admin_disable(uid: Uid, body: DisableBody, user: dict = Depends(owner_confirmed)):
    """停用 / 恢复。停用 = 全部登录作废、推送设备摘掉、之后什么方式都登录不了；
    名单、价值区、设置留着。恢复后对方要重新登录。"""
    _other_member(uid, user, "停用")
    revoked = store.set_disabled(uid, body.disabled)
    if body.disabled:
        await _kick_streams(uid)
    return {"ok": True, "disabled": body.disabled, "revoked": revoked}


@router.post("/admin/users/{uid}/delete")
async def admin_delete(uid: Uid, user: dict = Depends(owner_confirmed)):
    """删号：和本人在 app 里删号删的是同一批东西，删了找不回来。"""
    _other_member(uid, user, "删除")
    name = store.admin_delete_user(uid)
    await _kick_streams(uid)
    return {"ok": True, "name": name}
