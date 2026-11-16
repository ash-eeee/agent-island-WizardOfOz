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
    monkeypatch.setattr(settings, "google_client_secret_file", "")
    monkeypatch.setattr(settings, "frontend_origin", "http://127.0.0.1:5500")
    ingest.reset_state()


class FakeAI:
    """假的 Groq 與 Gemini。extract 可以換成自訂函式來控制抽出的概念。"""

    def __init__(self) -> None:
        self.llm_calls: list[dict] = []
        self.embed_calls: list[list[str]] = []
        self.extract = lambda prompt: {"concepts": [], "relations": []}
        self.embed_error: Exception | None = None
        # 串流對話的劇本：每一步是 {"tools": [(名稱, 參數 dict)]} 或 {"text": [片段, ...]}
        self.script: list[dict] = []
        self.stream_calls: list[dict] = []
        self.stream_delay = 0.0
        self.query_vector: list[float] | None = None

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


    async def embed_query(self, text):
        return self.query_vector or [1.0] + [0.0] * (settings.embedding_dim - 1)

    async def stream_chat(self, model, messages, *, tools=None, on_delta=None, **kwargs):
        import asyncio

        self.stream_calls.append(
            {"model": model, "messages": [dict(m) for m in messages], "tools": tools, **kwargs})
        if self.stream_delay:
            await asyncio.sleep(self.stream_delay)
        step = self.script.pop(0)
        if isinstance(step, Exception):
            raise step
        if "tools" in step:
            calls = [
                llm.ToolCall(f"call_{len(self.stream_calls)}_{i}", name,
                             args if isinstance(args, str) else json.dumps(args, ensure_ascii=False))
                for i, (name, args) in enumerate(step["tools"])
            ]
            return llm.StreamResult("", calls, 100, 10)
        for piece in step["text"]:
            await on_delta(piece)
        return llm.StreamResult("".join(step["text"]), [], 100, 20)


@pytest.fixture
def fake_ai(monkeypatch) -> FakeAI:
    fake = FakeAI()
    monkeypatch.setattr(llm, "chat", fake.chat)
    monkeypatch.setattr(embedding, "embed_documents", fake.embed_documents)
    monkeypatch.setattr(embedding, "embed_query", fake.embed_query)
    monkeypatch.setattr(llm, "stream_chat", fake.stream_chat)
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


def unit_vector(axis: int) -> list[float]:
    v = [0.0] * settings.embedding_dim
    v[axis] = 1.0
    return v


def seed_brain() -> None:
    """塞一份小小的大腦進測試資料庫：兩科、三段（各有不同方向的向量）、幾個概念。"""
    vec = lambda axis: embedding.to_pgvector(unit_vector(axis))
    with psycopg.connect(TEST_URL, autocommit=True) as conn:
        conn.execute("""
            INSERT INTO subjects (name, color) VALUES ('組織行為', '#5E9FE6'), ('英文', '#F2B81E');
            INSERT INTO documents (subject_id, filename, file_type, file_hash, storage_path, stage)
            VALUES (1, 'OB_Ch09.pdf', 'pdf', 'h1', '/x', 'done'), (2, 'Eng.md', 'md', 'h2', '/y', 'done');
        """)
        conn.execute(
            """INSERT INTO chunks (document_id, chunk_index, heading, text, page, embedding) VALUES
               (1, 0, '第9章 > 9.2 雙因子理論', '赫茲伯格提出雙因子理論，分成保健因子與激勵因子。', 12, %s::vector),
               (1, 1, '第9章 > 9.3 需求層次', '馬斯洛把需求分成五個層次，由生理需求到自我實現。', 15, %s::vector),
               (2, 0, NULL, 'The present perfect tense links past and present.', NULL, %s::vector)""",
            (vec(0), vec(1), vec(2)),
        )
        conn.execute("""
            INSERT INTO concepts (subject_id, name, normalized_name, description, parent_id) VALUES
              (1, '激勵理論', '激勵理論', NULL, NULL),
              (1, '雙因子理論', '雙因子理論', '分成兩類因素', 1),
              (1, '保健因子', '保健因子', '避免不滿意', 2),
              (1, '需求層次理論', '需求層次理論', '五個層次', 1),
              (2, 'Present perfect', 'presentperfect', NULL, NULL);
            INSERT INTO concept_mentions (concept_id, chunk_id) VALUES (2, 1), (3, 1), (4, 2), (5, 3);
            INSERT INTO relations (source_id, target_id, relation_type) VALUES (2, 3, '包含');
        """)


def wait_for_stage(client, document_id: int, timeout: float = 10.0) -> dict:
    """等背景處理跑完（done 或 failed）。"""
    deadline = time.time() + timeout
    while time.time() < deadline:
        doc = client.get(f"/api/documents/{document_id}").json()
        if doc["stage"] in ("done", "failed"):
            return doc
        time.sleep(0.05)
    raise AssertionError(f"文件 {document_id} 沒有在 {timeout} 秒內處理完")
