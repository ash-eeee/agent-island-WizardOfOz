"""混合檢索。向量用假的（每段一個方向），關鍵字與圖譜用真的 PostgreSQL。"""

import asyncio

import pytest

from app import db
from app.services import graph, retrieval
from tests.conftest import seed_brain, unit_vector


def run_db(make_coro):
    """在單一 event loop 裡開連線池、跑完、關掉。"""
    async def main():
        await db.open_pool()
        try:
            return await make_coro()
        finally:
            await db.close_pool()
    return asyncio.run(main())


@pytest.fixture
def brain(client):
    seed_brain()


def test_rrf_equal_weights():
    merged = retrieval.rrf([[1, 2, 3], [2, 1], [2]])
    assert [i for i, _ in merged] == [2, 1, 3]
    assert merged[0][1] == pytest.approx(1 / 62 + 1 / 61 + 1 / 61)
    assert retrieval.rrf([[], []]) == []


def test_each_method_alone(brain, fake_ai):
    fake_ai.query_vector = unit_vector(1)     # 向量最接近第 2 段
    q = "雙因子理論是什麼？"
    vec, kw, (gr, concepts) = run_db(lambda: _three(q, None))
    assert vec[0] == 2                        # 向量
    assert kw[0] == 1                         # 關鍵字：第 1 段有「雙因子理論」
    # 圖譜：問題提到「雙因子理論」(概念 2)，相鄰的有保健因子、激勵理論；
    # 第 1 段同時被種子和相鄰概念提到，排第一
    assert gr[0] == 1 and concepts[1] == 2


async def _three(q, sid):
    return (await retrieval.vector_search(q, sid, 10),
            await retrieval.keyword_search(q, sid, 10),
            await retrieval.graph_search(q, sid, 10))


def test_search_merges_and_returns_sources(brain, fake_ai):
    fake_ai.query_vector = unit_vector(0)
    hits = run_db(lambda: retrieval.search("雙因子理論是什麼？"))
    assert hits[0].chunk_id == 1              # 三種方法都把它排第一
    assert hits[0].source() == {
        "chunk_id": 1, "concept_id": 2, "document": "OB_Ch09.pdf", "page": 12}
    assert hits[0].heading == "第9章 > 9.2 雙因子理論"
    assert hits[0].score > hits[1].score
    by_id = {h.chunk_id: h for h in hits}
    assert by_id[3].page is None and by_id[3].concept_id == 5


def test_search_can_filter_by_subject(brain, fake_ai):
    hits = run_db(lambda: retrieval.search("present perfect", subject_id=2))
    assert [h.chunk_id for h in hits] == [3]
    assert run_db(lambda: retrieval.search("   ")) == []
    assert run_db(lambda: retrieval.search("任何問題", subject_id=99)) == []


def test_graph_neighbors(brain):
    g = run_db(lambda: graph.load_graph(1))
    assert set(g.nodes) == {1, 2, 3, 4}
    assert g.has_edge(2, 1) and g.has_edge(2, 3) and g.has_edge(4, 1)   # 上下層也是邊
    assert graph.neighbors_of(g, [2]) == [1, 3]
    assert graph.neighbors_of(g, [2, 4]) == [1, 3]      # 1 和兩個種子都相鄰，排前面
    assert graph.neighbors_of(g, [999]) == []
