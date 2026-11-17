"""大腦 API。資料直接用 SQL 塞進測試資料庫。"""

import psycopg
import pytest

from app.routers.brain import make_excerpt
from tests.conftest import TEST_URL

SEED = """
INSERT INTO subjects (name, color) VALUES ('組織行為', '#5E9FE6'), ('英文', '#F2B81E');
INSERT INTO documents (subject_id, filename, file_type, file_hash, storage_path, stage)
VALUES (1, 'OB_Ch09.pdf', 'pdf', 'h1', '/x', 'done'), (2, 'Eng.md', 'md', 'h2', '/y', 'done');
INSERT INTO chunks (document_id, chunk_index, heading, text, page) VALUES
  (1, 0, '第9章 > 9.2 激勵理論', '雙因子理論把因素分成保健因子與激勵因子。', 12),
  (1, 1, '第9章 > 9.3 複習', '複習：雙因子理論。', 15),
  (2, 0, NULL, 'Present perfect tense.', NULL);
INSERT INTO concepts (subject_id, name, normalized_name, description, parent_id) VALUES
  (1, '激勵理論', '激勵理論', NULL, NULL),
  (1, '雙因子理論', '雙因子理論', '分成兩類因素', 1),
  (1, '保健因子', '保健因子', '避免不滿意', 2),
  (1, '激勵因子', '激勵因子', '帶來滿意', NULL),
  (2, 'Present perfect', 'presentperfect', NULL, NULL);
INSERT INTO concept_mentions (concept_id, chunk_id) VALUES (2, 1), (2, 2), (3, 1), (4, 1), (5, 3);
INSERT INTO relations (source_id, target_id, relation_type, evidence_chunk_id) VALUES
  (2, 3, '包含', 1), (4, 2, '屬於', 1);
"""


@pytest.fixture
def seeded(client):
    with psycopg.connect(TEST_URL, autocommit=True) as conn:
        conn.execute(SEED)
    return client


def test_graph_all_subjects(seeded):
    g = seeded.get("/api/brain/graph").json()
    assert len(g["nodes"]) == 5
    assert g["nodes"][1] == {
        "id": 2, "name": "雙因子理論", "subject_id": 1, "color": "#5E9FE6", "parent_id": 1}
    assert g["nodes"][4]["color"] == "#F2B81E"            # 節點依科目上色
    assert g["edges"] == [
        {"source": 2, "target": 3, "type": "包含"},
        {"source": 4, "target": 2, "type": "屬於"},
        {"source": 2, "target": 1, "type": "上層主題"},    # 上下層也畫成連線
        {"source": 3, "target": 2, "type": "上層主題"},
    ]


def test_graph_filtered_by_subject(seeded):
    g = seeded.get("/api/brain/graph", params={"subject_id": 2}).json()
    assert [n["name"] for n in g["nodes"]] == ["Present perfect"]
    assert g["edges"] == []
    assert seeded.get("/api/brain/graph", params={"subject_id": 99}).json() == {
        "nodes": [], "edges": []}


def test_concept_detail(seeded):
    c = seeded.get("/api/brain/concepts/2").json()
    assert c["id"] == 2 and c["name"] == "雙因子理論" and c["subject_id"] == 1
    assert c["description"] == "分成兩類因素"
    assert c["parent"] == {"id": 1, "name": "激勵理論"}
    # 兩個方向的關係都算相鄰；保健因子既是「包含」又是下層，只列一次
    assert c["neighbors"] == [
        {"id": 3, "name": "保健因子", "type": "包含"},
        {"id": 4, "name": "激勵因子", "type": "屬於"},
    ]
    assert c["mentions"] == [
        {"chunk_id": 1, "document": "OB_Ch09.pdf", "page": 12, "heading": "第9章 > 9.2 激勵理論",
         "excerpt": "雙因子理論把因素分成保健因子與激勵因子。"},
        {"chunk_id": 2, "document": "OB_Ch09.pdf", "page": 15, "heading": "第9章 > 9.3 複習",
         "excerpt": "複習：雙因子理論。"},
    ]


def test_parent_only_concept_lists_children_as_neighbors(seeded):
    c = seeded.get("/api/brain/concepts/1").json()
    assert c["parent"] is None and c["mentions"] == []
    assert c["neighbors"] == [{"id": 2, "name": "雙因子理論", "type": "上層主題"}]


def test_chunk(seeded):
    assert seeded.get("/api/chunks/1").json() == {
        "id": 1, "document_id": 1, "document": "OB_Ch09.pdf", "page": 12,
        "heading": "第9章 > 9.2 激勵理論",
        "text": "雙因子理論把因素分成保健因子與激勵因子。", "concept_ids": [2, 3, 4],
    }
    md = seeded.get("/api/chunks/3").json()
    assert md["page"] is None and md["heading"] is None and md["concept_ids"] == [5]


def test_not_found(seeded):
    for url in ("/api/brain/concepts/99", "/api/chunks/99"):
        r = seeded.get(url)
        assert r.status_code == 404 and r.json()["error"]["code"] == "NOT_FOUND"


def test_excerpt_centers_on_concept_name():
    text = "前" * 200 + "雙因子理論" + "後" * 200
    ex = make_excerpt(text, "雙因子理論", size=60)
    assert "雙因子理論" in ex and ex.startswith("…") and ex.endswith("…")
    assert len(ex) == 62
    assert make_excerpt("短短的\n一段", "x") == "短短的 一段"
    assert make_excerpt("字" * 200, "沒出現", size=50) == "字" * 50 + "…"
