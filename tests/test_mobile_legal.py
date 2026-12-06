# -*- coding: utf-8 -*-
"""介绍页和隐私政策：不用登录、是 HTML、互相链得到（Google 同意屏幕要这两个链接）。"""
from tests.test_mobile_service import env  # noqa: F401 —— fixture


def test_legal_pages_are_public_html(env):  # noqa: F811
    client, _, _ = env
    home = client.get("/api/m/legal")
    assert home.status_code == 200 and home.headers["content-type"].startswith("text/html")
    assert "/api/m/legal/privacy" in home.text
    privacy = client.get("/api/m/legal/privacy")
    assert privacy.status_code == 200 and "隐私政策" in privacy.text
    for must in ("删除账号", "Google", "Resend", "Firebase"):
        assert must in privacy.text
