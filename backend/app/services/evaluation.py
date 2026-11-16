"""RAG 評估：對每一道評估題跑混合檢索，計算 hit rate@k 與 MRR。

- hit rate@k：前 k 個結果裡有沒有任何一個正確段落（有的題數 ÷ 總題數）
- MRR：第一個正確段落排在第幾名，取倒數後平均（前 k 個都沒中算 0）
"""

import asyncio
import json

from app import db, errors
from app.services import retrieval

MAX_TOP_K = 50
_tasks: set[asyncio.Task] = set()


def score(retrieved: list[int], expected: list[int]) -> tuple[bool, int | None]:
    """回傳（有沒有命中, 第一個正確段落的名次；沒中是 None）。"""
    wanted = set(expected)
    for rank, chunk_id in enumerate(retrieved, start=1):
        if chunk_id in wanted:
            return True, rank
    return False, None


def summarize(ranks: list[int | None]) -> tuple[float, float]:
    """名次清單 → (hit_rate, mrr)。"""
    if not ranks:
        return 0.0, 0.0
    hits = sum(r is not None for r in ranks)
    mrr = sum(1.0 / r for r in ranks if r is not None) / len(ranks)
    return hits / len(ranks), mrr


async def start(top_k: int) -> int:
    if not isinstance(top_k, int) or not 1 <= top_k <= MAX_TOP_K:
        raise errors.bad_request(f"top_k 要在 1 到 {MAX_TOP_K} 之間", scope="eval")
    count = await db.fetch_one("SELECT COUNT(*) AS n FROM eval_questions")
    if not count["n"]:
        raise errors.conflict("還沒有評估題，請先用 scripts/import_eval.py 匯入", scope="eval")
    row = await db.fetch_one("INSERT INTO eval_runs (top_k) VALUES (%s) RETURNING id", (top_k,))
    task = asyncio.create_task(_run(row["id"], top_k))
    _tasks.add(task)
    task.add_done_callback(_tasks.discard)
    return row["id"]


async def _run(run_id: int, top_k: int) -> None:
    try:
        questions = await db.fetch_all(
            "SELECT id, subject_id, question, expected_chunk_ids FROM eval_questions ORDER BY id")
        details, ranks = [], []
        for q in questions:
            hits = await retrieval.search(q["question"], q["subject_id"], top_k)
            retrieved = [h.chunk_id for h in hits]
            hit, rank = score(retrieved, q["expected_chunk_ids"])
            ranks.append(rank)
            details.append({
                "question_id": q["id"], "question": q["question"],
                "expected": q["expected_chunk_ids"], "retrieved": retrieved,
                "hit": hit, "rank": rank,
            })
        hit_rate, mrr = summarize(ranks)
        await db.execute(
            "UPDATE eval_runs SET hit_rate = %s, mrr = %s, details = %s::jsonb WHERE id = %s",
            (hit_rate, mrr, json.dumps({"questions": details}, ensure_ascii=False), run_id),
        )
    except Exception as exc:
        code, message = errors.describe(exc, "評估")
        await db.execute(
            "UPDATE eval_runs SET details = %s::jsonb WHERE id = %s",
            (json.dumps({"error": message}, ensure_ascii=False), run_id),
        )
        await errors.emit_error("eval", code, message)


async def list_runs() -> list[dict]:
    """hit_rate、mrr 是 null 表示還在跑（或失敗）。"""
    rows = await db.fetch_all(
        "SELECT id, top_k, hit_rate, mrr, created_at FROM eval_runs ORDER BY id DESC")
    for r in rows:
        r["created_at"] = r["created_at"].astimezone().isoformat(timespec="seconds")
        for key in ("hit_rate", "mrr"):
            if r[key] is not None:
                r[key] = round(r[key], 4)
    return rows
