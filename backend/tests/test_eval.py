"""RAG 評估：hit rate@k、MRR、CSV 匯入。"""

import io
import time

import psycopg
import pytest
from psycopg.rows import dict_row

from app.services import evaluation
from scripts import import_eval
from tests.conftest import TEST_URL, seed_brain, unit_vector


def query(sql, params=None):
    with psycopg.connect(TEST_URL, row_factory=dict_row) as conn:
        return conn.execute(sql, params).fetchall()


def wait_run(client, run_id, timeout=5.0):
    deadline = time.time() + timeout
    while time.time() < deadline:
        run = [r for r in client.get("/api/eval/runs").json() if r["id"] == run_id][0]
        if run["hit_rate"] is not None:
            return run
        time.sleep(0.02)
    raise AssertionError("評估沒有跑完")


def test_score_and_summarize():
    assert evaluation.score([7, 3, 9], [3, 99]) == (True, 2)
    assert evaluation.score([7, 3, 9], [1]) == (False, None)
    assert evaluation.score([], [1]) == (False, None)
    hit_rate, mrr = evaluation.summarize([1, 2, None, 4])
    assert hit_rate == 0.75 and mrr == pytest.approx((1 + 0.5 + 0 + 0.25) / 4)
    assert evaluation.summarize([]) == (0.0, 0.0)


CSV = """question,expected_chunk_ids,subject
雙因子理論是什麼？,1,組織行為
馬斯洛的需求有幾層？,2;1,1
present perfect 怎麼用？,3,
,,
這題的答案不在前面,3,組織行為
"""


def test_import_csv_and_run(client, fake_ai):
    seed_brain()
    rows = import_eval.parse_rows(io.StringIO(CSV))
    assert len(rows) == 4 and rows[1]["chunk_ids"] == [2, 1]        # 空白列略過
    with psycopg.connect(TEST_URL) as conn:
        assert import_eval.import_rows(conn, rows) == 4
    stored = query("SELECT subject_id, question, expected_chunk_ids FROM eval_questions ORDER BY id")
    assert [s["subject_id"] for s in stored] == [1, 1, None, 1]     # 科目可以用名稱或 id，或留空
    assert stored[1]["expected_chunk_ids"] == [2, 1]

    fake_ai.query_vector = unit_vector(0)      # 向量一律最接近第 1 段
    r = client.post("/api/eval/run", json={"top_k": 5})
    assert r.status_code == 202 and r.json() == {"id": 1}
    run = wait_run(client, 1)
    assert run["top_k"] == 5 and run["created_at"]
    # 第 4 題限定「組織行為」，但正確段落在英文科 → 找不到
    assert run["hit_rate"] == 0.75
    details = query("SELECT details FROM eval_runs")[0]["details"]["questions"]
    assert [d["hit"] for d in details] == [True, True, True, False]
    assert details[0]["rank"] == 1 and details[3]["rank"] is None
    assert details[0]["retrieved"][0] == 1 and details[0]["expected"] == [1]
    assert run["mrr"] == pytest.approx(sum(1 / d["rank"] for d in details if d["rank"]) / 4, abs=1e-4)

    # top_k=1：只看第一名
    run2 = wait_run(client, client.post("/api/eval/run", json={"top_k": 1}).json()["id"])
    assert all(len(d["retrieved"]) <= 1
               for d in query("SELECT details FROM eval_runs WHERE id = 2")[0]["details"]["questions"])
    assert run2["hit_rate"] <= run["hit_rate"] and run2["mrr"] == run2["hit_rate"]
    assert [r["id"] for r in client.get("/api/eval/runs").json()] == [2, 1]

    # --replace 會先清空
    with psycopg.connect(TEST_URL) as conn:
        import_eval.import_rows(conn, rows[:1], replace=True)
    assert len(query("SELECT 1 FROM eval_questions")) == 1


def test_import_rejects_bad_rows(client):
    seed_brain()
    with pytest.raises(ValueError, match="要有 question"):
        import_eval.parse_rows(io.StringIO("q,a\n1,2\n"))
    with pytest.raises(ValueError, match="第 2 列：question 是空的"):
        import_eval.parse_rows(io.StringIO("question,expected_chunk_ids\n,3\n"))
    with pytest.raises(ValueError, match="第 3 列"):
        import_eval.parse_rows(io.StringIO("question,expected_chunk_ids\n好,1\n壞,abc\n"))
    with psycopg.connect(TEST_URL) as conn:
        with pytest.raises(ValueError, match="段落 id \\[99\\] 不存在"):
            import_eval.import_rows(conn, [{"question": "x", "chunk_ids": [99], "subject": ""}])
        with pytest.raises(ValueError, match="找不到科目"):
            import_eval.import_rows(conn, [{"question": "x", "chunk_ids": [1], "subject": "物理"}])
    assert query("SELECT 1 FROM eval_questions") == []     # 有一題錯就整批不匯入


def test_eval_validation_and_failure(client, fake_ai, monkeypatch):
    assert client.post("/api/eval/run", json={"top_k": 5}).status_code == 409    # 還沒有評估題
    assert client.post("/api/eval/run", json={"top_k": 0}).status_code == 400
    assert client.post("/api/eval/run", json={"top_k": 51}).status_code == 400
    assert client.get("/api/eval/runs").json() == []

    seed_brain()
    with psycopg.connect(TEST_URL, autocommit=True) as conn:
        conn.execute("INSERT INTO eval_questions (question, expected_chunk_ids) VALUES ('q', '{1}')")
    from app import errors
    from app.services import embedding

    async def broken(text):
        raise errors.rate_limited("Gemini 額度暫時用完，稍後再試", scope="embedding")

    monkeypatch.setattr(embedding, "embed_query", broken)
    with client.websocket_connect("/ws") as ws:
        assert client.post("/api/eval/run", json={}).status_code == 202          # top_k 預設 5
        event = ws.receive_json()
    assert event["type"] == "error" and event["data"]["scope"] == "eval"
    run = client.get("/api/eval/runs").json()[0]
    assert run["hit_rate"] is None and run["top_k"] == 5
    assert "Gemini" in query("SELECT details FROM eval_runs")[0]["details"]["error"]
