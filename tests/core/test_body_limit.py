# -*- coding: utf-8 -*-
"""请求体大小上限（app/core/body_limit.py），以及账号接口的文本字段都有长度上限。不联网。"""
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from pydantic import BaseModel

from app.core.body_limit import MAX_BODY, BodyLimit
from app.main import app as real_app
from app.mobile.routes import auth


class Note(BaseModel):
    text: str


@pytest.fixture
def client():
    app = FastAPI()
    app.add_middleware(BodyLimit)
    app.state.seen = []

    @app.post("/note")
    def note(body: Note):
        app.state.seen.append(len(body.text))
        return {"n": len(body.text)}

    @app.get("/ping")
    def ping():
        return "pong"
    with TestClient(app) as c:
        yield c


def _json(size):
    """正好 size 字节的 {"text": "aaa…"}。"""
    return b'{"text":"' + b"a" * (size - 11) + b'"}'


HEAD = {"Content-Type": "application/json"}


def test_body_up_to_the_limit_passes(client):
    r = client.post("/note", content=_json(MAX_BODY), headers=HEAD)
    assert r.status_code == 200 and r.json() == {"n": MAX_BODY - 11}
    assert client.get("/ping").json() == "pong"


@pytest.mark.parametrize("chunked", [False, True])
def test_body_over_the_limit_is_413(client, chunked):
    data = _json(MAX_BODY + 1)
    # 传生成器 = 分块传输，没有 Content-Length
    content = (data[i:i + 8192] for i in range(0, len(data), 8192)) if chunked else data
    r = client.post("/note", content=content, headers=HEAD)
    assert r.status_code == 413 and r.json() == {"detail": "请求内容太大"}
    assert client.app.state.seen == []


def test_declared_length_is_refused_without_reading_the_body():
    import asyncio
    sent = []

    async def never(*_):
        raise AssertionError("不该去读请求体，也不该进到应用里")

    async def send(m):
        sent.append(m)
    scope = {"type": "http", "headers": [(b"content-length", str(MAX_BODY + 1).encode())]}
    asyncio.run(BodyLimit(never)(scope, never, send))
    assert sent[0]["status"] == 413


def test_the_app_uses_it():
    # 不进 with：不跑 lifespan，不起后台任务
    r = TestClient(real_app).post("/api/m/auth/login", content=_json(MAX_BODY + 1), headers=HEAD)
    assert r.status_code == 413


def test_every_text_field_of_the_account_forms_has_a_length():
    bodies = [c for c in vars(auth).values()
              if isinstance(c, type) and issubclass(c, BaseModel) and c is not BaseModel]
    assert len(bodies) >= 10
    for c in bodies:
        for name, p in c.model_json_schema()["properties"].items():
            kinds = [k for k in p.get("anyOf", [p]) if k.get("type") == "string"]
            assert all("maxLength" in k for k in kinds), f"{c.__name__}.{name} 没有长度上限"
