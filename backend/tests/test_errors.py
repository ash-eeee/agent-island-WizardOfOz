"""第 8 步：錯誤處理。每一種失敗都要是統一格式，並送出 WebSocket error 事件。"""

import asyncio

import psycopg
import pytest
from fastapi.testclient import TestClient

from app import db, errors
from app.config import settings
from app.services import embedding, llm, retry


def test_describe():
    assert errors.describe(errors.rate_limited("額度用完")) == ("RATE_LIMITED", "額度用完")
    assert errors.describe(psycopg.OperationalError("x")) == (
        "INTERNAL_ERROR", "資料庫連不上，請確認 PostgreSQL 有啟動")
    assert errors.describe(ValueError("壞了"), "出題") == ("INTERNAL_ERROR", "出題失敗：壞了")


def test_unexpected_error_uses_unified_format_and_emits_event(client, monkeypatch):
    from app.main import app
    from app.routers import subjects

    async def boom(*a, **k):
        raise RuntimeError("程式壞了")

    monkeypatch.setattr(db, "fetch_all", boom)
    with TestClient(app, raise_server_exceptions=False) as c:
        with c.websocket_connect("/ws") as ws:
            r = c.get("/api/subjects")
            assert r.status_code == 500
            assert r.json() == {"error": {"code": "INTERNAL_ERROR", "message": "處理失敗：程式壞了"}}
            event = ws.receive_json()
    assert event["type"] == "error" and event["data"]["code"] == "INTERNAL_ERROR"


def test_database_down_is_reported_quickly(monkeypatch):
    """資料庫沒開：後端照樣啟動，health 回報 error，其他 API 回統一格式的 500。"""
    monkeypatch.setattr(settings, "database_url", "postgresql://x:y@127.0.0.1:1/nothing")
    from app.main import app

    async def fast_fetch_all(sql, params=None):      # 不用真的等 5 秒
        async with db.pool().connection(timeout=0.3) as conn:
            return await (await conn.execute(sql, params)).fetchall()

    monkeypatch.setattr(db, "fetch_all", fast_fetch_all)
    with TestClient(app, raise_server_exceptions=False) as c:
        health = c.get("/api/health").json()
        assert health["db"] == "error" and health["google"] == "disconnected"
        r = c.get("/api/subjects")
        assert r.status_code == 500
        assert r.json()["error"] == {
            "code": "INTERNAL_ERROR", "message": "資料庫連不上，請確認 PostgreSQL 有啟動"}


def test_validation_error_names_the_field(client):
    r = client.post("/api/quizzes", json={"subject_id": "abc", "num_questions": 5})
    assert r.status_code == 400
    assert r.json()["error"] == {"code": "BAD_REQUEST", "message": "欄位缺少或格式錯誤：subject_id"}
    r = client.post("/api/subjects", content="不是 JSON", headers={"Content-Type": "application/json"})
    assert r.status_code == 400 and r.json()["error"]["code"] == "BAD_REQUEST"
    assert client.delete("/api/subjects").status_code == 405     # 框架的錯誤也是統一格式
    assert "error" in client.delete("/api/subjects").json()


class FakeGeminiError(Exception):
    def __init__(self, code):
        self.code = code


@pytest.mark.parametrize("code,attempts,expected", [
    (429, 3, "RATE_LIMITED"), (503, 3, "UPSTREAM_ERROR"), (400, 1, "UPSTREAM_ERROR")])
def test_gemini_errors(monkeypatch, code, attempts, expected):
    calls = {"n": 0}

    class Models:
        async def embed_content(self, **kw):
            calls["n"] += 1
            raise FakeGeminiError(code)

    fake = type("C", (), {"aio": type("A", (), {"models": Models()})()})()
    monkeypatch.setattr(embedding, "_get_client", lambda: fake)
    with pytest.raises(errors.ApiError) as e:
        asyncio.run(embedding.embed_query("問題"))
    assert e.value.code == expected and calls["n"] == attempts


def test_missing_keys_are_clear_errors(monkeypatch):
    monkeypatch.setattr(settings, "groq_api_key", "")
    monkeypatch.setattr(settings, "gemini_api_key", "")
    monkeypatch.setattr(llm, "_client", None)
    monkeypatch.setattr(llm, "_stream_client", None)
    monkeypatch.setattr(embedding, "_client", None)
    for call in (lambda: llm.chat("groq:x", []), lambda: llm.stream_chat("groq:x", []),
                 lambda: embedding.embed_query("x")):
        with pytest.raises(errors.ApiError) as e:
            asyncio.run(call())
        assert e.value.code == "UPSTREAM_ERROR" and "尚未設定" in e.value.message


def test_retry_backoff_waits_and_honours_hint(monkeypatch):
    waits = []

    async def fake_sleep(s):
        waits.append(s)

    monkeypatch.setattr(retry, "BACKOFF_BASE", 1.0)
    monkeypatch.setattr(retry.asyncio, "sleep", fake_sleep)

    async def always_fail():
        raise RuntimeError("x")

    with pytest.raises(RuntimeError):
        asyncio.run(retry.with_retry(always_fail))
    assert waits == [1.0, 2.0]                         # 指數退避，最多 3 次
    waits.clear()
    with pytest.raises(RuntimeError):
        asyncio.run(retry.with_retry(always_fail, retry_after=lambda e: 7, max_attempts=4))
    assert waits == [8, 8, 8]                          # 對方要求等 7 秒 → 多等 1 秒
    waits.clear()
    with pytest.raises(RuntimeError):
        asyncio.run(retry.with_retry(always_fail, retry_after=lambda e: 999))
    assert waits == [60.0, 60.0]                       # 最多等 60 秒
