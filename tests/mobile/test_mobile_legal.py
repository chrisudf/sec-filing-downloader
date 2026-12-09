# -*- coding: utf-8 -*-
"""介绍页、隐私政策、删除账号说明：不用登录、是 HTML、互相链得到。

Google 同意屏幕要前两个链接；应用商店要隐私政策，Google Play 另要一个不装 app 也打得开的删号说明。"""
import pytest

from app.mobile import legal as mobile_legal
from tests.mobile.test_mobile_service import env  # noqa: F401 —— fixture


def test_legal_pages_are_public_html(env):  # noqa: F811
    client, _, _ = env
    home = client.get("/api/m/legal")
    assert home.status_code == 200 and home.headers["content-type"].startswith("text/html")
    assert "/api/m/legal/privacy" in home.text
    privacy = client.get("/api/m/legal/privacy")
    assert privacy.status_code == 200 and "隐私政策" in privacy.text
    for must in ("删除账号", "Google", "Resend", "Firebase"):
        assert must in privacy.text


def test_delete_page_is_public_and_linked(env):  # noqa: F811
    client, _, _ = env
    page = client.get("/api/m/legal/delete")
    assert page.status_code == 200 and page.headers["content-type"].startswith("text/html")
    # Play 要求：页面上有 app 的名字，说清楚怎么删、删什么、留什么留多久
    for must in ("TickerWing", "删除账号", "永久删除账号", "自选名单", "备份", "30 天"):
        assert must in page.text
    # 介绍页和隐私政策都链得到它
    assert "/api/m/legal/delete" in client.get("/api/m/legal").text
    assert "/api/m/legal/delete" in client.get("/api/m/legal/privacy").text


def test_pages_do_not_name_one_platform(env):  # noqa: F811
    """iOS 也要用同一套页面，不能写成「安卓 app」。"""
    client, _, _ = env
    for path in ("/api/m/legal", "/api/m/legal/privacy", "/api/m/legal/delete"):
        assert "安卓 app" not in client.get(path).text


def test_contact_falls_back_to_admin_when_no_email(env, monkeypatch):  # noqa: F811
    client, _, _ = env
    monkeypatch.delenv("MOBILE_CONTACT_EMAIL", raising=False)
    for path in ("/api/m/legal", "/api/m/legal/privacy", "/api/m/legal/delete"):
        text = client.get(path).text
        assert "联系邀请你使用的管理员" in text and "mailto:" not in text


def test_contact_email_from_env(env, monkeypatch):  # noqa: F811
    client, _, _ = env
    monkeypatch.setenv("MOBILE_CONTACT_EMAIL", " support@example.com ")
    for path in ("/api/m/legal", "/api/m/legal/privacy", "/api/m/legal/delete"):
        text = client.get(path).text
        assert 'href="mailto:support@example.com"' in text
        assert "联系邀请你使用的管理员" not in text


@pytest.mark.parametrize("bad", ["", "not-an-email", "a@b", 'x"><script>@example.com', "a b@example.com"])
def test_bad_contact_email_is_ignored(monkeypatch, bad):
    monkeypatch.setenv("MOBILE_CONTACT_EMAIL", bad)
    assert mobile_legal.contact_email() is None
