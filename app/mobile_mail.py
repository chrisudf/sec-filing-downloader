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
