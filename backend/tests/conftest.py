"""測試共用設定。

- 所有測試都連到獨立的測試資料庫 oz_island_test（每次測試前重建），不會碰到開發用的資料。
- Groq、Gemini 一律用假物件替代。
- 資料庫沒開時，需要資料庫的測試會自動跳過。
"""

import json
import time
from urllib.parse import urlsplit, urlunsplit

import psycopg
import pytest
from fastapi.testclient import TestClient

from app.config import PROJECT_ROOT, settings
from app.services import embedding, ingest, llm, retry

TEST_DB = "oz_island_test"
DEV_URL = settings.database_url
_parts = urlsplit(DEV_URL)
TEST_URL = urlunsplit(_parts._replace(path=f"/{TEST_DB}"))


@pytest.fixture(scope="session")
def test_db_ready() -> bool:
    """建立乾淨的測試資料庫並套用 schema。連不上 PostgreSQL 就回 False。"""
    try:
        with psycopg.connect(DEV_URL, autocommit=True, connect_timeout=3) as conn:
            conn.execute(f'DROP DATABASE IF EXISTS "{TEST_DB}" WITH (FORCE)')
            conn.execute(f'CREATE DATABASE "{TEST_DB}"')
        with psycopg.connect(TEST_URL, autocommit=True) as conn:
            conn.execute((PROJECT_ROOT / "db" / "schema.sql").read_text(encoding="utf-8"))
        return True
    except psycopg.OperationalError:
        return False


@pytest.fixture(autouse=True)
def _isolate(monkeypatch, tmp_path):
    """任何測試都不可以連到開發資料庫、寫到真的上傳目錄、或真的等待重試。"""
    monkeypatch.setattr(settings, "database_url", TEST_URL)
    monkeypatch.setattr(settings, "upload_dir", str(tmp_path / "uploads"))
    monkeypatch.setattr(retry, "BACKOFF_BASE", 0)
    ingest.reset_state()


class FakeAI:
    """假的 Groq 與 Gemini。extract 可以換成自訂函式來控制抽出的概念。"""

    def __init__(self) -> None:
        self.llm_calls: list[dict] = []
        self.embed_calls: list[list[str]] = []
        self.extract = lambda prompt: {"concepts": [], "relations": []}
        self.embed_error: Exception | None = None

    async def chat(self, model, messages, **kwargs):
        prompt = messages[-1]["content"]
        self.llm_calls.append({"model": model, "prompt": prompt, **kwargs})
        out = self.extract(prompt)
        text = out if isinstance(out, str) else json.dumps(out, ensure_ascii=False)
        return llm.LLMResult(text=text, tokens_in=10, tokens_out=5, message=None)

    async def embed_documents(self, texts):
        if self.embed_error:
            raise self.embed_error
        self.embed_calls.append(list(texts))
        return [[1.0] + [0.0] * (settings.embedding_dim - 1) for _ in texts]


@pytest.fixture
def fake_ai(monkeypatch) -> FakeAI:
    fake = FakeAI()
    monkeypatch.setattr(llm, "chat", fake.chat)
    monkeypatch.setattr(embedding, "embed_documents", fake.embed_documents)
    return fake


@pytest.fixture
def client(test_db_ready, fake_ai):
    """連到測試資料庫的 API client；每個測試開始前清空所有資料表。"""
    if not test_db_ready:
        pytest.skip("PostgreSQL 沒有啟動（docker compose up -d）")
    with psycopg.connect(TEST_URL, autocommit=True) as conn:
        conn.execute(
            """TRUNCATE subjects, conversations, agent_runs, approvals, oauth_tokens,
                        council_sessions, eval_runs RESTART IDENTITY CASCADE"""
        )
    from app.main import app

    with TestClient(app) as c:
        yield c


def wait_for_stage(client, document_id: int, timeout: float = 10.0) -> dict:
    """等背景處理跑完（done 或 failed）。"""
    deadline = time.time() + timeout
    while time.time() < deadline:
        doc = client.get(f"/api/documents/{document_id}").json()
        if doc["stage"] in ("done", "failed"):
            return doc
        time.sleep(0.05)
    raise AssertionError(f"文件 {document_id} 沒有在 {timeout} 秒內處理完")
