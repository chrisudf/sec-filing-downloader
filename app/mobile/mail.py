# -*- coding: utf-8 -*-
"""手机账号的事务邮件（绑定邮箱的验证码、找回密码的重置码），经 Resend 发。

    RESEND_API_KEY    Resend 的 API key（re_ 开头）。不设 = 不发邮件，
                      app 里「绑定邮箱」「邮件找回」显示未开通
    MOBILE_MAIL_FROM  发件人，如 "TickerWing <no-reply@mail.example.com>"；
                      域名要先在 Resend 里验证过
"""
from __future__ import annotations

import os

import requests

API = "https://api.resend.com/emails"


class MailError(RuntimeError):
    pass


def enabled() -> bool:
    return bool(os.environ.get("RESEND_API_KEY") and os.environ.get("MOBILE_MAIL_FROM"))


def send(to: str, subject: str, text: str) -> None:
    if not enabled():
        raise MailError("邮件没开通")
    try:
        r = requests.post(API, timeout=15, json={
            "from": os.environ["MOBILE_MAIL_FROM"], "to": [to], "subject": subject, "text": text},
            headers={"Authorization": f"Bearer {os.environ['RESEND_API_KEY']}"})
    except requests.RequestException as e:
        raise MailError(f"邮件发送失败：{type(e).__name__}") from None
    if r.status_code >= 300:
        # 回应正文可能带收件人地址，日志只留状态码
        raise MailError(f"邮件发送失败：HTTP {r.status_code}")


def verify_text(code: str, minutes: int) -> tuple[str, str]:
    return (f"TickerWing 邮箱验证码 {code}",
            f"你在 TickerWing 里绑定这个邮箱，验证码是：\n\n    {code}\n\n"
            f"{minutes} 分钟内有效。不是你本人操作的话，忽略这封邮件就行。\n")


def signup_text(code: str, minutes: int) -> tuple[str, str]:
    return (f"TickerWing 注册验证码 {code}",
            f"你在用这个邮箱注册 TickerWing，验证码是：\n\n    {code}\n\n"
            f"{minutes} 分钟内有效，填对了账号才会建好。不是你本人操作的话，忽略这封邮件就行。\n")


def reset_text(name: str, code: str, minutes: int) -> tuple[str, str]:
    return (f"TickerWing 重置密码：{code}",
            f"有人（希望是你）在 TickerWing 里给用户 {name} 申请了重置密码。重置码是：\n\n"
            f"    {code}\n\n{minutes} 分钟内有效，回到 app 里填上它、再设一个新密码。\n"
            "不是你本人操作的话，忽略这封邮件，密码不会变。\n")


# 下面几封是「你的账号刚被改了」的通知：发到改动之前的邮箱。不是本人操作的话，这是他唯一
# 能知道的机会（改的人拿着登录 token 和密码，app 里不会有任何提示）。

_NOT_ME = ("不是你本人操作的话，说明有人拿到了你的密码或登录着的手机：马上在登录页点「忘记密码」"
           "重设密码（别的设备会全部退出，邮箱和账号邮箱不同的 Google 登录也会解绑），或者找管理员。\n")
# 邮箱已经不在本人手里时，「忘记密码」的信会发到别人那里：只能找管理员
_NOT_ME_ADMIN = ("不是你本人操作的话，说明有人拿到了你的密码或登录着的手机：马上找管理员要一个重置码"
                 "重设密码（别的设备会全部退出），登录后到「设置 → 登录方式」把邮箱换回来，绑着不认识的 "
                 "Google 也解绑掉。这时点「忘记密码」没有用，重置码不会再发到这个邮箱。\n")


def email_changed_text(name: str, new_email: str) -> tuple[str, str]:
    return ("TickerWing：绑定的邮箱被换掉了",
            f"用户 {name} 绑定的邮箱刚刚从这个地址换成了 {mask(new_email)}，"
            f"以后找回密码的邮件会发到新地址。\n\n" + _NOT_ME_ADMIN)


def email_removed_text(name: str) -> tuple[str, str]:
    return ("TickerWing：绑定的邮箱被解绑了",
            f"用户 {name} 刚刚解绑了这个邮箱，以后不能再用它找回密码。\n\n" + _NOT_ME_ADMIN)


def google_linked_text(name: str, google_email: str | None) -> tuple[str, str]:
    who = mask(google_email) if google_email else "一个 Google 账号"
    return ("TickerWing：绑定了 Google 登录",
            f"用户 {name} 刚刚绑定了 {who}，以后用它点一下就能登录这个账号。\n\n" + _NOT_ME)


def google_unlinked_text(name: str) -> tuple[str, str]:
    return ("TickerWing：解绑了 Google 登录",
            f"用户 {name} 刚刚解绑了 Google 登录，以后只能用用户名和密码登录。\n\n" + _NOT_ME)


def password_reset_text(name: str, google_removed: bool = False) -> tuple[str, str]:
    also = ("绑着的 Google 登录邮箱和账号邮箱不同，也一起解绑了：是你自己绑的话，到「设置 → 登录方式」"
            "里重新绑一次。\n\n" if google_removed else "")
    return ("TickerWing：密码被重置了",
            f"用户 {name} 的密码刚刚用重置码改掉了，别的设备已经全部退出登录。\n\n" + also + _NOT_ME)


def mask(email: str) -> str:
    """a***@example.com：通知里提到另一个邮箱时不把它整个写出来。"""
    local, _, domain = email.partition("@")
    return f"{local[:1]}***@{domain}" if domain else "***"
