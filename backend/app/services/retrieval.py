"""混合檢索：向量、關鍵字、圖譜各取 top-k，權重平分，用 RRF（k=60）合併。"""

from dataclasses import dataclass

from app import db
from app.services import embedding, graph
from app.services.extraction import normalize_name, similarity

TOP_K = 10
RRF_K = 60
KEYWORD_MIN = 0.1        # pg_trgm word_similarity 低於這個值就不算命中
CONCEPT_MIN = 0.5        # 問題和概念名稱的 word_similarity 門檻
SEED_WEIGHT, NEIGHBOR_WEIGHT = 1.0, 0.5


@dataclass
class Hit:
    chunk_id: int
    concept_id: int | None
    document: str
    page: int | None
    heading: str | None
    text: str
    score: float

    def source(self) -> dict:
        """出處格式，見 docs/api.md。"""
        return {"chunk_id": self.chunk_id, "concept_id": self.concept_id,
                "document": self.document, "page": self.page}


def rrf(rankings: list[list[int]], k: int = RRF_K) -> list[tuple[int, float]]:
    """Reciprocal Rank Fusion：每份排名的權重相同。回傳 (id, 分數)，分數高的在前。"""
    scores: dict[int, float] = {}
    for ranking in rankings:
        for rank, item in enumerate(ranking, start=1):
            scores[item] = scores.get(item, 0.0) + 1.0 / (k + rank)
    return sorted(scores.items(), key=lambda kv: (-kv[1], kv[0]))


# ---------------------------------------------------------------- 三種檢索


async def vector_search(query: str, subject_id: int | None, k: int) -> list[int]:
    vec = embedding.to_pgvector(await embedding.embed_query(query))
    rows = await db.fetch_all(
        """SELECT ch.id
           FROM chunks ch JOIN documents d ON d.id = ch.document_id
           WHERE ch.embedding IS NOT NULL
             AND (%(sid)s::int IS NULL OR d.subject_id = %(sid)s)
           ORDER BY ch.embedding <=> %(vec)s::vector
           LIMIT %(k)s""",
        {"sid": subject_id, "vec": vec, "k": k},
    )
    return [r["id"] for r in rows]


async def keyword_search(query: str, subject_id: int | None, k: int) -> list[int]:
    rows = await db.fetch_all(
        """SELECT id FROM (
               SELECT ch.id,
                      word_similarity(%(q)s, COALESCE(ch.heading, '') || ' ' || ch.text) AS sim
               FROM chunks ch JOIN documents d ON d.id = ch.document_id
               WHERE (%(sid)s::int IS NULL OR d.subject_id = %(sid)s)
           ) s
           WHERE sim >= %(min)s
           ORDER BY sim DESC, id
           LIMIT %(k)s""",
        {"q": query, "sid": subject_id, "min": KEYWORD_MIN, "k": k},
    )
    return [r["id"] for r in rows]


async def match_concepts(query: str, subject_id: int | None, limit: int = 5) -> list[int]:
    """找出和問題相關的概念：名稱出現在問題裡，或和問題的某一段很像。"""
    rows = await db.fetch_all(
        """SELECT id FROM (
               SELECT c.id, char_length(c.name) AS len,
                      (position(lower(c.name) IN lower(%(q)s)) > 0) AS inside,
                      word_similarity(c.name, %(q)s) AS sim
               FROM concepts c
               WHERE (%(sid)s::int IS NULL OR c.subject_id = %(sid)s)
           ) s
           WHERE inside OR sim >= %(min)s
           ORDER BY inside DESC, sim DESC, len DESC, id
           LIMIT %(limit)s""",
        {"q": query, "sid": subject_id, "min": CONCEPT_MIN, "limit": limit},
    )
    return [r["id"] for r in rows]


async def graph_search(
    query: str, subject_id: int | None, k: int
) -> tuple[list[int], dict[int, int]]:
    """相關概念＋相鄰概念 → 透過 concept_mentions 找段落。

    回傳（段落排名, {段落 id: 讓它被找到的概念 id}）。
    """
    seeds = await match_concepts(query, subject_id)
    if not seeds:
        return [], {}
    g = await graph.load_graph(subject_id)
    weights = {c: SEED_WEIGHT for c in seeds}
    for n in graph.neighbors_of(g, seeds):
        weights[n] = NEIGHBOR_WEIGHT

    rows = await db.fetch_all(
        "SELECT concept_id, chunk_id FROM concept_mentions WHERE concept_id = ANY(%s)",
        (list(weights),),
    )
    score: dict[int, float] = {}
    best: dict[int, int] = {}
    for r in rows:
        w = weights[r["concept_id"]]
        score[r["chunk_id"]] = score.get(r["chunk_id"], 0.0) + w
        cur = best.get(r["chunk_id"])
        if cur is None or (weights[cur], -cur) < (w, -r["concept_id"]):
            best[r["chunk_id"]] = r["concept_id"]
    ranking = sorted(score, key=lambda c: (-score[c], c))[:k]
    return ranking, {c: best[c] for c in ranking}


# ---------------------------------------------------------------- 合併


async def _pick_concepts(query: str, chunk_ids: list[int]) -> dict[int, int]:
    """幫每個段落挑一個代表概念（出處按鈕的掃把要飛到哪個節點）：名稱最接近問題的那個。"""
    rows = await db.fetch_all(
        """SELECT m.chunk_id, c.id, c.name
           FROM concept_mentions m JOIN concepts c ON c.id = m.concept_id
           WHERE m.chunk_id = ANY(%s) ORDER BY c.id""",
        (chunk_ids,),
    )
    q = normalize_name(query)
    picked: dict[int, tuple[float, int]] = {}
    for r in rows:
        name = normalize_name(r["name"])
        s = 2.0 if name and name in q else similarity(name, q)
        if r["chunk_id"] not in picked or s > picked[r["chunk_id"]][0]:
            picked[r["chunk_id"]] = (s, r["id"])
    return {chunk: cid for chunk, (_, cid) in picked.items()}


async def search(
    query: str, subject_id: int | None = None, top_k: int = TOP_K
) -> list[Hit]:
    """混合檢索，回傳合併後分數最高的 top_k 個段落（附出處）。

    三種方式各自至少取 TOP_K（10）個再合併；top_k 只決定最後回傳幾個。
    """
    query = query.strip()
    if not query:
        return []
    each = max(top_k, TOP_K)
    vec = await vector_search(query, subject_id, each)
    kw = await keyword_search(query, subject_id, each)
    gr, graph_concepts = await graph_search(query, subject_id, each)

    merged = rrf([vec, kw, gr])[:top_k]
    if not merged:
        return []
    ids = [cid for cid, _ in merged]
    rows = await db.fetch_all(
        """SELECT ch.id, d.filename, ch.page, ch.heading, ch.text
           FROM chunks ch JOIN documents d ON d.id = ch.document_id
           WHERE ch.id = ANY(%s)""",
        (ids,),
    )
    by_id = {r["id"]: r for r in rows}
    concepts = {**await _pick_concepts(query, ids), **graph_concepts}
    return [
        Hit(
            chunk_id=cid,
            concept_id=concepts.get(cid),
            document=by_id[cid]["filename"],
            page=by_id[cid]["page"],
            heading=by_id[cid]["heading"],
            text=by_id[cid]["text"],
            score=score,
        )
        for cid, score in merged if cid in by_id
    ]
