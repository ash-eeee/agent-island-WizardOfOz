"""抽概念與關係、合併。自己寫 prompt，不使用 LightRAG / GraphRAG 套件。"""

import json
import re
import unicodedata
from dataclasses import dataclass, field
from difflib import SequenceMatcher

from app import db, prompts
from app.config import settings
from app.services import llm

# 兩個概念名稱（正規化後）相似度達到這個值，就視為「非常接近」
SIMILAR_THRESHOLD = 0.8
MAX_CONCEPTS_PER_CHUNK = 8
MAX_OUTPUT_TOKENS = 4096


@dataclass
class Extracted:
    concepts: list[dict] = field(default_factory=list)   # {name, parent, description}
    relations: list[dict] = field(default_factory=list)  # {source, target, type}
    tokens_in: int = 0
    tokens_out: int = 0


# ---------------------------------------------------------------- 文字處理


def normalize_name(name: str) -> str:
    """小寫、去空白與標點，用來判斷是不是同一個概念。"""
    name = unicodedata.normalize("NFKC", name).lower()
    return re.sub(r"[\W_]+", "", name)


def parse_json(text: str) -> dict | None:
    """從模型輸出取出 JSON 物件；不合格式回 None。"""
    start, end = text.find("{"), text.rfind("}")
    if start == -1 or end <= start:
        return None
    try:
        data = json.loads(text[start : end + 1])
    except json.JSONDecodeError:
        return None
    if not isinstance(data, dict) or not isinstance(data.get("concepts"), list):
        return None
    return data


def _clean(data: dict) -> tuple[list[dict], list[dict]]:
    """整理模型輸出：去掉空的、重複的、格式不對的項目。"""
    concepts: list[dict] = []
    seen: set[str] = set()
    for c in data.get("concepts", []):
        if not isinstance(c, dict) or not isinstance(c.get("name"), str):
            continue
        name = c["name"].strip()
        key = normalize_name(name)
        if not key or key in seen:
            continue
        seen.add(key)
        parent = c.get("parent")
        parent = parent.strip() if isinstance(parent, str) else None
        if not parent or parent.lower() == "null" or normalize_name(parent) in ("", key):
            parent = None
        desc = c.get("description")
        concepts.append({
            "name": name,
            "parent": parent,
            "description": desc.strip() if isinstance(desc, str) and desc.strip() else None,
        })
        if len(concepts) >= MAX_CONCEPTS_PER_CHUNK:
            break

    relations: list[dict] = []
    for r in data.get("relations") or []:
        if not isinstance(r, dict):
            continue
        s, t, ty = r.get("source"), r.get("target"), r.get("type")
        if not all(isinstance(x, str) and x.strip() for x in (s, t, ty)):
            continue
        # 關係只能連接這一段列出的概念
        if normalize_name(s) in seen and normalize_name(t) in seen \
                and normalize_name(s) != normalize_name(t):
            relations.append({"source": s.strip(), "target": t.strip(), "type": ty.strip()})
    return concepts, relations


# ---------------------------------------------------------------- 呼叫模型


async def extract_chunk(subject: str, heading: str | None, text: str) -> Extracted | None:
    """對一個段落抽概念。JSON 解析失敗重試一次，再失敗回 None（呼叫端跳過該段並記錄）。"""
    prompt = prompts.render(
        "extract_concepts", subject=subject, heading=heading or "（無）", text=text
    )
    tokens_in = tokens_out = 0
    for _ in range(2):
        try:
            result = await llm.chat(
                settings.model_extract,
                [{"role": "user", "content": prompt}],
                json_mode=True,
                temperature=0,
                # gpt-oss 是推理模型：推理用掉的 token 也算在輸出上限裡，
                # 不壓低的話推理會把額度用光，最後輸出是空的
                reasoning_effort="low",
                max_completion_tokens=MAX_OUTPUT_TOKENS,
            )
        except llm.InvalidJSON:
            continue
        tokens_in += result.tokens_in
        tokens_out += result.tokens_out
        data = parse_json(result.text)
        if data is not None:
            concepts, relations = _clean(data)
            return Extracted(concepts, relations, tokens_in, tokens_out)
    return None


# ---------------------------------------------------------------- 寫入與合併


async def _upsert_concept(subject_id: int, name: str, description: str | None) -> int:
    """同一科目內 normalized_name 相同 → 同一個概念。已有說明就保留原本的。"""
    row = await db.fetch_one(
        """INSERT INTO concepts (subject_id, name, normalized_name, description)
           VALUES (%s, %s, %s, %s)
           ON CONFLICT (subject_id, normalized_name) DO UPDATE
              SET description = COALESCE(concepts.description, EXCLUDED.description)
           RETURNING id""",
        (subject_id, name, normalize_name(name), description),
    )
    return row["id"]


async def _is_ancestor(ancestor_id: int, concept_id: int) -> bool:
    """ancestor_id 是不是 concept_id 自己或它的上層（用來避免上下層繞成一圈）。"""
    row = await db.fetch_one(
        """WITH RECURSIVE up AS (
               SELECT id, parent_id, 1 AS depth FROM concepts WHERE id = %s
               UNION ALL
               SELECT c.id, c.parent_id, up.depth + 1
               FROM concepts c JOIN up ON c.id = up.parent_id
               WHERE up.depth < 50
           )
           SELECT 1 AS hit FROM up WHERE id = %s LIMIT 1""",
        (concept_id, ancestor_id),
    )
    return row is not None


async def _set_parent(child_id: int, parent_id: int) -> bool:
    """設定上層主題。已經有上層、或會繞成一圈時不動。"""
    if child_id == parent_id or await _is_ancestor(child_id, parent_id):
        return False
    changed = await db.execute(
        "UPDATE concepts SET parent_id = %s WHERE id = %s AND parent_id IS NULL",
        (parent_id, child_id),
    )
    return changed > 0


async def store_extraction(subject_id: int, chunk_id: int, ex: Extracted) -> list[int]:
    """把一個段落抽出的概念與關係寫進資料庫，回傳這一段提到的概念 id。"""
    ids: dict[str, int] = {}
    for c in ex.concepts:
        cid = await _upsert_concept(subject_id, c["name"], c["description"])
        ids[normalize_name(c["name"])] = cid
        await db.execute(
            """INSERT INTO concept_mentions (concept_id, chunk_id) VALUES (%s, %s)
               ON CONFLICT DO NOTHING""",
            (cid, chunk_id),
        )
    for c in ex.concepts:
        if c["parent"]:
            pid = ids.get(normalize_name(c["parent"])) or await _upsert_concept(
                subject_id, c["parent"], None
            )
            await _set_parent(ids[normalize_name(c["name"])], pid)
    for r in ex.relations:
        await db.execute(
            """INSERT INTO relations (source_id, target_id, relation_type, evidence_chunk_id)
               VALUES (%s, %s, %s, %s)
               ON CONFLICT (source_id, target_id, relation_type) DO NOTHING""",
            (ids[normalize_name(r["source"])], ids[normalize_name(r["target"])],
             r["type"], chunk_id),
        )
    return list(ids.values())


def similarity(a: str, b: str) -> float:
    return SequenceMatcher(None, a, b).ratio()


async def merge_similar(subject_id: int) -> int:
    """名稱非常接近的概念 → 合併到較大的那一個底下（設定 parent_id）。

    「較大」＝被較多段落提到的；一樣多時取名稱較短、較早建立的。
    只處理還沒有上層主題的概念，回傳這次設定了幾個。
    """
    rows = await db.fetch_all(
        """SELECT c.id, c.normalized_name, c.parent_id,
                  (SELECT COUNT(*) FROM concept_mentions m WHERE m.concept_id = c.id) AS mentions
           FROM concepts c WHERE c.subject_id = %s ORDER BY c.id""",
        (subject_id,),
    )

    def rank(r: dict) -> tuple:
        return (-r["mentions"], len(r["normalized_name"]), r["id"])

    merged = 0
    for i, a in enumerate(rows):
        for b in rows[i + 1 :]:
            if min(len(a["normalized_name"]), len(b["normalized_name"])) < 2:
                continue
            if similarity(a["normalized_name"], b["normalized_name"]) < SIMILAR_THRESHOLD:
                continue
            big, small = sorted((a, b), key=rank)
            if small["parent_id"] is None and await _set_parent(small["id"], big["id"]):
                small["parent_id"] = big["id"]
                merged += 1
    return merged


async def delete_orphans(subject_id: int) -> int:
    """刪掉沒有任何段落提到、也沒有下層概念的概念（刪除文件後呼叫）。重複到刪不動為止。"""
    total = 0
    while True:
        n = await db.execute(
            """DELETE FROM concepts c
               WHERE c.subject_id = %s
                 AND NOT EXISTS (SELECT 1 FROM concept_mentions m WHERE m.concept_id = c.id)
                 AND NOT EXISTS (SELECT 1 FROM concepts k WHERE k.parent_id = c.id)""",
            (subject_id,),
        )
        if n <= 0:
            return total
        total += n
