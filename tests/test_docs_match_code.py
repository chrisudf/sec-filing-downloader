# -*- coding: utf-8 -*-
"""手机接口和 docs/mobile-api.md 对得上：每个接口都写了，写了的都还在。"""
import re
from pathlib import Path

from app.main import app

DOC = (Path(__file__).resolve().parent.parent / "docs" / "mobile-api.md").read_text(encoding="utf-8")


def _norm(path: str) -> str:
    return re.sub(r"\{[^}]*\}", "{}", path.split("?")[0])


def test_every_phone_endpoint_is_documented_and_exists():
    real = {_norm(p) for p in app.openapi()["paths"] if p.startswith("/api/m")}
    written = {_norm(p) for p in re.findall(r"/api/m(?:/[\w{}.-]+)+[^\s`|]*", DOC)}
    assert real - written == set(), "没写进 docs/mobile-api.md"
    # openapi 里没有 WebSocket
    assert written - real - {"/api/m/stream"} == set(), "文档里写着、代码里没有"
