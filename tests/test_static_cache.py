# -*- coding: utf-8 -*-
"""静态文件要带 Cache-Control: no-cache，部署后浏览器才不会拿旧 JS 配新 HTML。"""
import pytest
from fastapi.testclient import TestClient

from app.main import app


@pytest.mark.parametrize("path", ["/", "/watchlist.html", "/watchlist.js", "/dashboard.js"])
def test_static_files_are_revalidated(path):
    client = TestClient(app)
    r = client.get(path)
    assert r.status_code == 200
    assert r.headers["cache-control"] == "no-cache"
    # 没变的文件回 304，头也要在：浏览器用 304 的头更新缓存条目
    again = client.get(path, headers={"If-None-Match": r.headers["etag"]})
    assert again.status_code == 304
    assert again.headers["cache-control"] == "no-cache"
