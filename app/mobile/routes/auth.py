# -*- coding: utf-8 -*-
"""手机接口 · 账号：我是谁、注册（邀请码 / 邮箱验证码）、密码登录、退出、登录设备、再确认本人、改密码、删号、
Google 登录和绑定、绑定邮箱、找回密码。

路由前缀 /api/m 在 app/mobile/api.py 里统一加；接口一览见那个文件的说明和 docs/mobile-api.md。
"""
from __future__ import annotations

import logging

from fastapi import APIRouter, BackgroundTasks, Depends, Request
from pydantic import BaseModel, Field

from app.core import edgar
from app.mobile import google as mobile_google
from app.mobile import limit as mobile_limit
from app.mobile import mail as mobile_mail
from app.mobile import store
from app.mobile.context import Ctx, scan_meta
from app.mobile.deps import auth_gate, current_user, throttle

router = APIRouter()
log = logging.getLogger(__name__)


def _public_user(user: dict) -> dict:
    # has_password / email / google（绑定的 Google 账号邮箱）：设置页据此显示改密码还是设密码、
    # 邮箱绑没绑、Google 绑没绑
    return {"name": user["name"], "is_owner": user["is_owner"], **store.account_info(user["id"])}


@router.get("/me")
def me(user: dict = Depends(current_user)):
    ctx = Ctx(user)
    return {"user": _public_user(user),
            "scan": scan_meta(ctx.scan), "default_zones": ctx.allow_default}


# --------------------------------------------------------------------------
# 账号：邀请码注册、密码登录、改密码、退出、删号
# --------------------------------------------------------------------------

class RegisterBody(BaseModel):
    invite: str = Field(..., max_length=100)
    username: str = Field(..., max_length=64)
    password: str = Field(..., max_length=400)


class SignupBody(BaseModel):
    invite: str = Field(..., max_length=100)
    username: str = Field(..., max_length=64)
    password: str = Field(..., max_length=400)
    email: str = Field(..., max_length=254)


class SignupVerifyBody(BaseModel):
    email: str = Field(..., max_length=254)
    code: str = Field(..., max_length=32)


class LoginBody(BaseModel):
    username: str = Field(..., max_length=64)
    password: str = Field(..., max_length=400)


class PasswordBody(BaseModel):
    old: str | None = Field(default=None, max_length=400)
    new: str = Field(..., max_length=400)
    id_token: str | None = Field(default=None, max_length=8192)     # 没设过密码的 Google 用户：重新用 Google 确认一次代替原密码


class DeleteBody(BaseModel):
    password: str | None = Field(default=None, max_length=400)
    id_token: str | None = Field(default=None, max_length=8192)     # 同上


class ResetBody(BaseModel):
    username: str = Field(..., max_length=254)      # 用户名或绑定的邮箱
    code: str = Field(..., max_length=32)
    password: str = Field(..., max_length=400)


def _account_error(e: store.AccountError) -> edgar.EdgarError:
    status = 429 if e.locked else {"account_disabled": 403, "busy": 503}.get(e.code, 400)
    return edgar.EdgarError(status, str(e), code=e.code)


@router.post("/auth/register", dependencies=[Depends(auth_gate)])
def register(body: RegisterBody):
    """老的直接注册。服务器开了邮件就只认先验邮箱的 /auth/register/start + verify，
    免得有人拿一个邀请码不验邮箱就开号；老版本 app 收到 need_email 提示升级。"""
    if mobile_mail.enabled():
        raise edgar.EdgarError(400, "现在注册要先验证邮箱：请把 app 升级到最新版再注册",
                               code="need_email")
    try:
        uid, token = store.register(body.invite, body.username, body.password)
    except store.AccountError as e:
        raise _account_error(e) from None
    user = {"id": uid, "name": store.normalize_name(body.username), "is_owner": False}
    return {"token": token, "user": _public_user(user)}


@router.post("/auth/login", dependencies=[Depends(auth_gate)])
def login(body: LoginBody, request: Request):
    try:
        # 连错锁定按「用户名 + 来源 IP」：只锁试密码的那个来源，本人在别处照常能登录
        user, token = store.login(body.username, body.password,
                                  ip=mobile_limit.client_ip(request))
    except store.AccountError as e:
        raise _account_error(e) from None
    return {"token": token, "user": _public_user(user)}


@router.post("/auth/reset", dependencies=[Depends(auth_gate)])
def reset_password(body: ResetBody, background: BackgroundTasks, request: Request):
    try:
        user, token = store.reset_password(body.username, body.code, body.password,
                                           ip=mobile_limit.client_ip(request))
    except store.AccountError as e:
        raise _account_error(e) from None
    # 重置码可能是管理员给的、也可能是别人拿到了他的邮箱：告诉本人一声
    _notify_mail(background, store.get_email(user["id"]),
                 mobile_mail.password_reset_text(user["name"], user["google_removed"]))
    return {"token": token, "user": _public_user(user)}


@router.post("/auth/logout")
def logout(user: dict = Depends(current_user)):
    store.revoke_token(user["token"])
    return {"ok": True}


# ---- 登录设备：看自己在哪些设备上登录着，让别的退出 ----

@router.get("/me/sessions")
def my_sessions(user: dict = Depends(current_user)):
    return {"sessions": store.list_sessions(user["id"], user["token"])}


@router.delete("/me/sessions/{sid}")
def revoke_session(sid: str, user: dict = Depends(current_user)):
    done = store.revoke_session(user["id"], sid.strip().lower(), current=user["token"])
    if done == "current":
        raise edgar.EdgarError(400, "这是你现在用的这台：要退出就用「退出登录」",
                               code="current_session")
    if done != "ok":
        raise edgar.EdgarError(404, "没有这个登录，可能已经退出了")
    return {"ok": True}


@router.post("/me/sessions/revoke-others")
def revoke_other_sessions(user: dict = Depends(current_user)):
    revoked, reregister = store.revoke_other_sessions(user["id"], user["token"])
    # reregister：摘掉了分不清是哪台的老推送登记，本机的可能也在里面 —— app 把本机重新登记一次
    return {"ok": True, "revoked": revoked, "reregister": reregister}


def _google_sub(id_token: str | None) -> str | None:
    return mobile_google.verify(id_token)["sub"] if id_token else None


def _reauth_throttle(user: dict, *given) -> None:
    """带了密码 / Google 凭据来再确认身份的请求，按用户另数一份很紧的额度：
    拿着偷来的 token 的人不能靠这些接口一分钟试两百多次密码。"""
    if any(g is not None for g in given):
        throttle(mobile_limit.REAUTH, str(user["id"]))


def _require_reauth(user: dict, password: str | None, id_token: str | None) -> None:
    """换绑 / 解绑邮箱和 Google 之前：再确认一次是本人（store.require_reauth）。"""
    _reauth_throttle(user, password, id_token)
    store.require_reauth(user["id"], password, _google_sub(id_token))


class ReauthBody(BaseModel):
    """再确认一次是本人：有密码的给 password；没设过密码、绑了 Google 的给刚重新登录拿到的 id_token。"""
    password: str | None = Field(default=None, max_length=200)
    id_token: str | None = Field(default=None, max_length=8192)


@router.post("/me/reauth")
def reauth(body: ReauthBody, user: dict = Depends(current_user)):
    """把当前这个登录记成「刚确认过是本人」，REAUTH_MINUTES 分钟内管理员的写操作不用再问。
    只认当前这一个 token，别的设备各确认各的。"""
    try:
        _require_reauth(user, body.password, body.id_token)
    except store.AccountError as e:
        raise _account_error(e) from None
    store.mark_reauth(user["token"])
    return {"ok": True, "minutes": store.REAUTH_MINUTES}


def _notify_mail(background: BackgroundTasks, to: str | None, subject_text: tuple[str, str]) -> None:
    """「你的账号刚被改了」的通知、找回密码的信：回应发出去以后再发，发不出去只记日志，不影响这次操作。
    没开通邮件、这个人没绑邮箱就不发。"""
    if not to or not mobile_mail.enabled():
        return

    def send():
        try:
            mobile_mail.send(to, *subject_text)
        except mobile_mail.MailError as e:
            log.warning("mobile mail (notice): %s", e)
    background.add_task(send)


@router.post("/me/password")
def change_password(body: PasswordBody, user: dict = Depends(current_user)):
    _reauth_throttle(user, body.old, body.id_token)
    try:
        reregister = store.change_password(user["id"], body.old, body.new,
                                           keep_token=user["token"],
                                           google_sub=_google_sub(body.id_token))
    except store.AccountError as e:
        raise _account_error(e) from None
    # reregister：同 /me/sessions/revoke-others，本机的老推送登记可能也被摘了
    return {"ok": True, "reregister": reregister}


@router.post("/me/delete")
def delete_account(body: DeleteBody, user: dict = Depends(current_user)):
    """POST 而不是 DELETE：要带密码，DELETE 带请求体有的代理会丢。"""
    _reauth_throttle(user, body.password, body.id_token)
    try:
        store.delete_account(user["id"], body.password, google_sub=_google_sub(body.id_token))
    except store.AccountError as e:
        raise _account_error(e) from None
    return {"ok": True}


# --------------------------------------------------------------------------
# Google 登录、绑定邮箱、邮件找回密码
# --------------------------------------------------------------------------

class GoogleBody(BaseModel):
    id_token: str = Field(..., max_length=8192)
    # 第一次用 Google 登录、还没有账号时才带：凭邀请码开号
    invite: str | None = Field(default=None, max_length=100)
    username: str | None = Field(default=None, max_length=64)
    # 只有 POST /me/google（绑定 / 换绑）用：再确认一次是本人。有密码的带 password；
    # 没密码的带 reauth_id_token —— 现在绑着的那个 Google 账号刚重新登录拿到的 ID token
    password: str | None = Field(default=None, max_length=200)
    reauth_id_token: str | None = Field(default=None, max_length=8192)


class EmailBody(ReauthBody):
    email: str = Field(..., max_length=254)


class CodeBody(BaseModel):
    code: str = Field(..., max_length=32)


class ForgotBody(BaseModel):
    login: str = Field(..., max_length=254)     # 用户名或绑定的邮箱


@router.get("/auth/config")
def auth_config():
    """登录页开哪些按钮：Google 登录（给 app 用的 Web 客户端 ID）、邮件找回。不用登录。"""
    # signup_email：注册要先验邮箱（走 /auth/register/start + verify）。老服务器没有这个字段，
    # app 据此决定走新注册还是老的 /auth/register
    mail = mobile_mail.enabled()
    return {"google_client_id": mobile_google.web_client_id(), "mail": mail, "signup_email": mail}


@router.post("/auth/google", dependencies=[Depends(auth_gate)])
def google_auth(body: GoogleBody, background: BackgroundTasks):
    """用 Google 登录。这个 Google 账号还没对应到人时：没带邀请码回 409 code=need_invite
    （app 接着问邀请码和用户名再调一次），带了就开号。"""
    try:
        g = mobile_google.verify(body.id_token)
        found = store.google_login(g["sub"], g["email"])
        if found is None:
            if not body.invite:
                raise edgar.EdgarError(409, "第一次用 Google 登录，需要邀请码", code="need_invite")
            uid, token = store.google_register(body.invite, body.username or "", g["sub"], g["email"])
            found = ({"id": uid, "name": store.normalize_name(body.username or ""),
                      "is_owner": False}, token)
    except store.AccountError as e:
        raise _account_error(e) from None
    user, token = found
    if user.get("google_linked"):       # 按邮箱自动绑上的，和手动绑一样告诉本人
        _notify_mail(background, store.get_email(user["id"]),
                     mobile_mail.google_linked_text(user["name"], g["email"]))
    return {"token": token, "user": _public_user(user)}


@router.post("/me/google")
def link_google(body: GoogleBody, background: BackgroundTasks,
                user: dict = Depends(current_user)):
    """绑定 Google；已经绑着一个时是换绑。绑上以后用那个 Google 账号点一下就能登录，
    所以要再确认一次是本人：只拿着登录 token 的人不能给账号加一条自己的进门路。"""
    try:
        g = mobile_google.verify(body.id_token)
        if g["sub"] != store.google_subject(user["id"]):     # 重绑同一个账号什么都没变，不用再确认
            _require_reauth(user, body.password, body.reauth_id_token)
        before = store.get_email(user["id"])
        store.link_google(user["id"], g["sub"], g["email"])
    except store.AccountError as e:
        raise _account_error(e) from None
    _notify_mail(background, before, mobile_mail.google_linked_text(user["name"], g["email"]))
    return {"user": _public_user(user)}


def _unlink_google(user: dict, body: ReauthBody | None, background: BackgroundTasks) -> dict:
    try:
        # 先说「还没设密码」：这种人解绑了就再也登不进来，让他再确认一次身份没有意义
        if not store.has_password(user["id"]) and store.google_subject(user["id"]):
            raise store.AccountError("你还没设密码，解绑后就登录不了：先在「改密码」里设一个")
        if body is None:
            if not store.reauth_exempt(user["id"]):
                raise store.AccountError(OLD_APP_REAUTH, code="reauth_required")
        else:
            _require_reauth(user, body.password, body.id_token)
        store.unlink_google(user["id"])
    except store.AccountError as e:
        raise _account_error(e) from None
    _notify_mail(background, store.get_email(user["id"]),
                 mobile_mail.google_unlinked_text(user["name"]))
    return {"user": _public_user(user)}


# 老版本 app 用 DELETE 解绑，带不了密码：对有密码 / 绑了 Google 的账号一律拒绝
OLD_APP_REAUTH = "解绑前要再确认一次是你本人，这个版本的 app 做不了：更新 app 后再试"


@router.post("/me/google/unlink")
def unlink_google_confirmed(body: ReauthBody, background: BackgroundTasks,
                            user: dict = Depends(current_user)):
    """解绑 Google（要先有密码），带密码再确认一次。"""
    return _unlink_google(user, body, background)


@router.delete("/me/google")
def unlink_google(background: BackgroundTasks, user: dict = Depends(current_user)):
    """老版本 app 的解绑。只对既没密码也没绑 Google 的账号（没有可解绑的）放行，其余要走
    POST /me/google/unlink。"""
    return _unlink_google(user, None, background)


def _send(to: str, subject_text: tuple[str, str]) -> None:
    try:
        mobile_mail.send(to, *subject_text)
    except mobile_mail.MailError as e:
        log.warning("mobile mail: %s", e)
        raise edgar.EdgarError(503, "邮件暂时发不出去，稍后再试") from None


@router.post("/auth/register/start", dependencies=[Depends(auth_gate)])
def register_start(body: SignupBody, request: Request):
    """邮箱注册第一步：邀请码、用户名、邮箱都能用就发验证码，填对了（/auth/register/verify）才开号。"""
    if not mobile_mail.enabled():
        raise edgar.EdgarError(503, "服务器还没开通邮件")
    # 真要发信了才扣额度：邀请码、用户名填错几次，不该让同一个家里的人一小时不能注册
    who = mobile_limit.client_ip(request)
    throttle(mobile_limit.MAIL, who, count=False)
    try:
        email, code = store.start_signup(body.invite, body.username, body.password, body.email)
    except store.AccountError as e:
        raise _account_error(e) from None
    try:
        throttle(mobile_limit.MAIL, who)
        _send(email, mobile_mail.signup_text(code, store.EMAIL_CODE_MINUTES))
    except edgar.EdgarError:
        store.drop_signup(email, code)
        raise
    return {"sent": email, "minutes": store.EMAIL_CODE_MINUTES}


@router.post("/auth/register/verify", dependencies=[Depends(auth_gate)])
def register_verify(body: SignupVerifyBody, request: Request):
    try:
        user, token = store.confirm_signup(body.email, body.code, ip=mobile_limit.client_ip(request))
    except store.AccountError as e:
        raise _account_error(e) from None
    return {"token": token, "user": _public_user(user)}


@router.post("/me/email")
def start_email(body: EmailBody, user: dict = Depends(current_user)):
    """要绑这个邮箱：发 6 位验证码过去，填对了才生效。"""
    if not mobile_mail.enabled():
        raise edgar.EdgarError(503, "服务器还没开通邮件")
    try:
        # 绑上新邮箱就能走「忘记密码」把号拿走：发验证码之前先确认是本人
        _require_reauth(user, body.password, body.id_token)
    except store.AccountError as e:
        raise _account_error(e) from None
    throttle(mobile_limit.MAIL, str(user["id"]), count=False)
    try:
        email, code = store.start_email_verify(user["id"], body.email)
    except store.AccountError as e:
        raise _account_error(e) from None
    try:
        throttle(mobile_limit.MAIL, str(user["id"]))
        _send(email, mobile_mail.verify_text(code, store.EMAIL_CODE_MINUTES))
    except edgar.EdgarError:
        store.drop_email_code(user["id"], code)
        raise
    return {"sent": email, "minutes": store.EMAIL_CODE_MINUTES}


@router.post("/me/email/verify")
def verify_email(body: CodeBody, background: BackgroundTasks,
                 user: dict = Depends(current_user)):
    before = store.get_email(user["id"])
    try:
        email = store.confirm_email(user["id"], body.code)
    except store.AccountError as e:
        raise _account_error(e) from None
    if before and before != email:
        _notify_mail(background, before, mobile_mail.email_changed_text(user["name"], email))
    return {"user": _public_user(user)}


def _remove_email(user: dict, body: ReauthBody | None, background: BackgroundTasks) -> dict:
    try:
        if body is None:
            if not store.reauth_exempt(user["id"]):
                raise store.AccountError(OLD_APP_REAUTH, code="reauth_required")
        else:
            _require_reauth(user, body.password, body.id_token)
    except store.AccountError as e:
        raise _account_error(e) from None
    before = store.get_email(user["id"])
    store.remove_email(user["id"])
    _notify_mail(background, before, mobile_mail.email_removed_text(user["name"]))
    return {"user": _public_user(user)}


@router.post("/me/email/remove")
def remove_email_confirmed(body: ReauthBody, background: BackgroundTasks,
                           user: dict = Depends(current_user)):
    """解绑邮箱，带密码（没密码的带 Google 的 id_token）再确认一次。"""
    return _remove_email(user, body, background)


@router.delete("/me/email")
def remove_email(background: BackgroundTasks, user: dict = Depends(current_user)):
    """老版本 app 的解绑。只对既没密码也没绑 Google 的账号放行，其余要走 POST /me/email/remove。"""
    return _remove_email(user, None, background)


@router.post("/auth/forgot", dependencies=[Depends(auth_gate)])
def forgot(body: ForgotBody, request: Request, background: BackgroundTasks):
    """忘记密码：给这个用户名 / 邮箱绑定的邮箱发重置码，之后走 /auth/reset。
    有没有这个人、绑没绑邮箱，回应都一样（不让人试出谁有账号）：额度一律先扣，信在回应之后发。"""
    if not mobile_mail.enabled():
        raise edgar.EdgarError(503, "服务器还没开通邮件，找管理员要重置码")
    throttle(mobile_limit.MAIL, mobile_limit.client_ip(request))
    found = store.start_email_reset(body.login)
    if found:
        email, name, code = found
        _notify_mail(background, email, mobile_mail.reset_text(name, code, store.RESET_MINUTES))
    return {"ok": True, "minutes": store.RESET_MINUTES}
