"""大腦 API：知識圖譜、概念內容、出處段落。只讀資料庫，不呼叫 AI。"""

from fastapi import APIRouter

from app import db, errors

router = APIRouter()

PARENT_EDGE = "上層主題"
EXCERPT_CHARS = 120


def make_excerpt(text: str, name: str, size: int = EXCERPT_CHARS) -> str:
    """取出段落裡提到概念的那一小段；找不到概念名稱就取開頭。"""
    flat = " ".join(text.split())
    if len(flat) <= size:
        return flat
    pos = flat.lower().find(name.lower())
    start = 0 if pos < 0 else max(0, pos - size // 3)
    start = min(start, len(flat) - size)
    piece = flat[start : start + size]
    return ("…" if start > 0 else "") + piece + ("…" if start + size < len(flat) else "")


@router.get("/brain/graph")
async def graph(subject_id: int | None = None) -> dict:
    params = {"sid": subject_id}
    nodes = await db.fetch_all(
        """SELECT c.id, c.name, c.subject_id, s.color, c.parent_id
           FROM concepts c JOIN subjects s ON s.id = c.subject_id
           WHERE (%(sid)s::int IS NULL OR c.subject_id = %(sid)s)
           ORDER BY c.id""",
        params,
    )
    edges = await db.fetch_all(
        """SELECT r.source_id AS source, r.target_id AS target, r.relation_type AS type
           FROM relations r JOIN concepts c ON c.id = r.source_id
           WHERE (%(sid)s::int IS NULL OR c.subject_id = %(sid)s)
           ORDER BY r.id""",
        params,
    )
    # 上下層關係也畫成連線：下層 → 上層
    edges += [
        {"source": n["id"], "target": n["parent_id"], "type": PARENT_EDGE}
        for n in nodes if n["parent_id"] is not None
    ]
    return {"nodes": nodes, "edges": edges}


@router.get("/brain/concepts/{concept_id}")
async def concept(concept_id: int) -> dict:
    c = await db.fetch_one(
        """SELECT c.id, c.name, c.description, c.subject_id,
                  p.id AS parent_id, p.name AS parent_name
           FROM concepts c LEFT JOIN concepts p ON p.id = c.parent_id
           WHERE c.id = %s""",
        (concept_id,),
    )
    if c is None:
        raise errors.not_found("找不到這個概念", scope="brain")

    # 相鄰概念：有關係相連的（不分方向），加上自己的下層概念
    neighbors = await db.fetch_all(
        """SELECT id, name, type FROM (
               SELECT k.id, k.name, r.relation_type AS type, 0 AS grp, r.id AS ord
               FROM relations r JOIN concepts k ON k.id = r.target_id
               WHERE r.source_id = %(id)s
               UNION ALL
               SELECT k.id, k.name, r.relation_type, 0, r.id
               FROM relations r JOIN concepts k ON k.id = r.source_id
               WHERE r.target_id = %(id)s
               UNION ALL
               SELECT k.id, k.name, %(parent_edge)s, 1, k.id
               FROM concepts k WHERE k.parent_id = %(id)s
           ) n ORDER BY grp, ord""",
        {"id": concept_id, "parent_edge": PARENT_EDGE},
    )
    # 同一個概念只列一次（例如既有「包含」關係、又是下層概念）
    seen: set[int] = set()
    unique = []
    for n in neighbors:
        if n["id"] not in seen:
            seen.add(n["id"])
            unique.append(n)

    mentions = await db.fetch_all(
        """SELECT ch.id AS chunk_id, d.filename AS document, ch.page, ch.heading, ch.text
           FROM concept_mentions m
           JOIN chunks ch ON ch.id = m.chunk_id
           JOIN documents d ON d.id = ch.document_id
           WHERE m.concept_id = %s
           ORDER BY d.id, ch.chunk_index""",
        (concept_id,),
    )
    for m in mentions:
        m["excerpt"] = make_excerpt(m.pop("text"), c["name"])

    return {
        "id": c["id"],
        "name": c["name"],
        "description": c["description"],
        "subject_id": c["subject_id"],
        "parent": (
            {"id": c["parent_id"], "name": c["parent_name"]}
            if c["parent_id"] is not None else None
        ),
        "neighbors": unique,
        "mentions": mentions,
    }


@router.get("/chunks/{chunk_id}")
async def chunk(chunk_id: int) -> dict:
    row = await db.fetch_one(
        """SELECT ch.id, ch.document_id, d.filename AS document, ch.page, ch.heading, ch.text,
                  COALESCE((SELECT array_agg(m.concept_id ORDER BY m.concept_id)
                            FROM concept_mentions m WHERE m.chunk_id = ch.id),
                           '{}') AS concept_ids
           FROM chunks ch JOIN documents d ON d.id = ch.document_id
           WHERE ch.id = %s""",
        (chunk_id,),
    )
    if row is None:
        raise errors.not_found("找不到這個段落", scope="brain")
    return row
