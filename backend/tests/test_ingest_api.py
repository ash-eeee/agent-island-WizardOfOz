"""科目 API 與上傳管線，從 HTTP 一路跑到資料庫。Groq、Gemini 用假物件。"""

import psycopg
from psycopg.rows import dict_row

from app import errors
from tests.conftest import TEST_URL, wait_for_stage

MD = """# 第9章 激勵

## 9.2 雙因子理論

雙因子理論把因素分成保健因子與激勵因子。

## 9.3 需求層次

馬斯洛的需求層次理論有五層。
"""


def query(sql: str, params=None) -> list[dict]:
    with psycopg.connect(TEST_URL, row_factory=dict_row) as conn:
        return conn.execute(sql, params).fetchall()


def extract_ob(prompt: str) -> dict:
    """依段落內容回傳固定的概念（假的 gpt-oss-20b）。"""
    passage = prompt.split("## 講義段落")[-1]
    if "保健因子" in passage:
        return {
            "concepts": [
                {"name": "雙因子理論", "parent": "激勵理論", "description": "分成兩類因素"},
                {"name": "保健因子", "parent": "雙因子理論", "description": "避免不滿意"},
            ],
            "relations": [{"source": "雙因子理論", "target": "保健因子", "type": "包含"}],
        }
    return {
        "concepts": [
            {"name": "需求層次理論", "parent": "激勵理論", "description": "五個層次"},
            {"name": "雙因子 理論", "parent": None, "description": "重複出現"},
        ],
        "relations": [],
    }


def upload(client, name="OB_Ch09.md", content=MD, **form):
    return client.post(
        "/api/documents",
        files={"file": (name, content.encode("utf-8"), "text/markdown")},
        data=form,
    )


# ---------------------------------------------------------------- 科目


def test_subjects_get_palette_colors_in_order(client):
    a = client.post("/api/subjects", json={"name": "組織行為"})
    b = client.post("/api/subjects", json={"name": "英文"})
    assert a.status_code == 201
    assert a.json() == {"id": 1, "name": "組織行為", "color": "#5E9FE6"}
    assert b.json()["color"] == "#F2B81E"
    assert client.get("/api/subjects").json() == [
        {"id": 1, "name": "組織行為", "color": "#5E9FE6", "document_count": 0},
        {"id": 2, "name": "英文", "color": "#F2B81E", "document_count": 0},
    ]


def test_subject_duplicate_and_bad_input(client):
    client.post("/api/subjects", json={"name": "英文"})
    assert client.post("/api/subjects", json={"name": "英文"}).status_code == 409
    r = client.post("/api/subjects", json={})
    assert r.status_code == 400 and r.json()["error"]["code"] == "BAD_REQUEST"
    assert client.post("/api/subjects", json={"name": "  "}).status_code == 400


# ---------------------------------------------------------------- 上傳管線


def test_upload_runs_whole_pipeline(client, fake_ai):
    fake_ai.extract = extract_ob
    with client.websocket_connect("/ws") as ws:
        r = upload(client, subject_name="組織行為")
        assert r.status_code == 202
        body = r.json()
        assert body == {"id": 1, "subject_id": 1, "filename": "OB_Ch09.md", "stage": "uploaded"}
        doc = wait_for_stage(client, 1)

        events = []
        while not (events and events[-1]["type"] == "agent.status"
                   and events[-1]["data"]["state"] == "done"):
            events.append(ws.receive_json())

    assert doc["stage"] == "done" and doc["error"] is None
    assert {c["name"] for c in doc["concepts"]} == {"雙因子理論", "保健因子", "需求層次理論"}

    # 進度事件依序送出
    stages = [e["data"]["stage"] for e in events if e["type"] == "document.progress"]
    assert stages == ["uploaded", "parsing", "chunking", "embedding", "extracting", "done"]
    statuses = [e["data"] for e in events if e["type"] == "agent.status"]
    assert statuses[0]["agent"] == "scarecrow" and statuses[0]["state"] == "tool"
    logs = [e["data"] for e in events if e["type"] == "log.append"]
    assert logs and all(l["who"] == "Scarecrow" and l["agent_id"] == "scarecrow" for l in logs)
    assert "3 個概念" in logs[-1]["text"] and logs[-1]["kind"] == "final"

    # 段落：依標題切、有向量、embedding 時把標題一起送
    chunks = query("SELECT heading, embedding IS NOT NULL AS has_vec FROM chunks ORDER BY chunk_index")
    assert [c["heading"] for c in chunks] == [
        "第9章 激勵 > 9.2 雙因子理論", "第9章 激勵 > 9.3 需求層次"]
    assert all(c["has_vec"] for c in chunks)
    assert fake_ai.embed_calls[0][0].startswith("第9章 激勵 > 9.2 雙因子理論\n")
    assert fake_ai.llm_calls[0]["model"] == "groq:openai/gpt-oss-20b"

    # 合併：「雙因子 理論」和「雙因子理論」是同一個；上層主題設成 parent_id
    concepts = {c["name"]: c for c in query("SELECT id, name, parent_id FROM concepts")}
    assert set(concepts) == {"雙因子理論", "保健因子", "需求層次理論", "激勵理論"}
    assert concepts["雙因子理論"]["parent_id"] == concepts["激勵理論"]["id"]
    assert concepts["保健因子"]["parent_id"] == concepts["雙因子理論"]["id"]
    assert concepts["激勵理論"]["parent_id"] is None
    mentions = query(
        """SELECT COUNT(*) AS n FROM concept_mentions m JOIN concepts c ON c.id = m.concept_id
           WHERE c.name = '雙因子理論'""")
    assert mentions[0]["n"] == 2                   # 兩段都提到
    assert len(query("SELECT 1 FROM relations")) == 1

    # 清單
    listed = client.get("/api/documents", params={"subject_id": 1}).json()
    assert listed[0]["concept_count"] == 3 and listed[0]["stage"] == "done"
    assert listed[0]["uploaded_at"][-6] in "+-"
    assert client.get("/api/documents", params={"subject_id": 99}).json() == []
    assert client.get("/api/subjects").json()[0]["document_count"] == 1
    run = query("SELECT status, tokens_in FROM agent_runs")[0]
    assert run == {"status": "done", "tokens_in": 20}


def test_same_file_twice_is_conflict_and_emits_error(client):
    upload(client, subject_name="OB")
    wait_for_stage(client, 1)
    with client.websocket_connect("/ws") as ws:
        r = upload(client, name="另一個檔名.md", subject_name="OB")
        assert r.status_code == 409 and r.json()["error"]["code"] == "CONFLICT"
        assert ws.receive_json()["type"] == "error"


def test_upload_validation(client):
    assert upload(client).status_code == 400                       # 沒給科目
    assert upload(client, subject_id=99).status_code == 404        # 科目不存在
    assert upload(client, name="a.txt", subject_name="OB").status_code == 400
    assert upload(client, content="", subject_name="OB").status_code == 400
    assert client.get("/api/documents/123").status_code == 404
    assert query("SELECT 1 FROM documents") == []


def test_new_subject_name_wins_over_subject_id(client):
    client.post("/api/subjects", json={"name": "舊科目"})
    r = upload(client, subject_id=1, subject_name="新科目")
    assert r.json()["subject_id"] == 2


def test_failure_marks_document_failed_and_emits_error(client, fake_ai):
    fake_ai.embed_error = errors.rate_limited("Gemini 額度暫時用完，稍後再試", scope="embedding")
    with client.websocket_connect("/ws") as ws:
        upload(client, subject_name="OB")
        doc = wait_for_stage(client, 1)
        events = []
        while not (events and events[-1]["type"] == "agent.status"
                   and events[-1]["data"]["state"] == "idle"):
            events.append(ws.receive_json())
    assert doc["stage"] == "failed" and "Gemini" in doc["error"]
    err = [e["data"] for e in events if e["type"] == "error"][0]
    assert err["code"] == "RATE_LIMITED" and err["agent"] == "scarecrow"
    assert events[-1]["data"]["state"] == "idle"
    # 失敗的檔案再傳一次：409，並提示要先刪除
    fake_ai.embed_error = None
    r = upload(client, subject_name="OB")
    assert r.status_code == 409 and "先刪除再重新上傳" in r.json()["error"]["message"]
    assert query("SELECT status FROM agent_runs")[0]["status"] == "failed"
    assert any(e["type"] == "log.append" and e["data"]["kind"] == "error" for e in events)


def test_unparseable_chunk_is_skipped_not_fatal(client, fake_ai):
    fake_ai.extract = lambda prompt: "不是 JSON"
    upload(client, subject_name="OB")
    doc = wait_for_stage(client, 1)
    assert doc["stage"] == "done" and doc["concepts"] == []
    assert len(fake_ai.llm_calls) == 4             # 兩段，各重試一次


def test_delete_removes_only_this_documents_concepts(client, fake_ai, tmp_path):
    fake_ai.extract = extract_ob
    upload(client, subject_name="OB")
    wait_for_stage(client, 1)
    # 第二份文件只提到「雙因子理論」
    fake_ai.extract = lambda p: {"concepts": [{"name": "雙因子理論"}], "relations": []}
    upload(client, name="b.md", content="# 複習\n\n雙因子理論複習。\n", subject_id=1)
    wait_for_stage(client, 2)

    assert client.delete("/api/documents/1").status_code == 204
    names = {c["name"] for c in query("SELECT name FROM concepts")}
    # 「激勵理論」沒有段落提到，但還是「雙因子理論」的上層，所以留著
    assert names == {"雙因子理論", "激勵理論"}
    assert query("SELECT COUNT(*) AS n FROM chunks")[0]["n"] == 1
    assert len(list((tmp_path / "uploads").iterdir())) == 1
    assert client.delete("/api/documents/1").status_code == 404

    assert client.delete("/api/documents/2").status_code == 204
    assert query("SELECT 1 FROM concepts") == []
    # 刪掉之後可以重新上傳同一份
    assert upload(client, subject_id=1).status_code == 202
    wait_for_stage(client, 3)
