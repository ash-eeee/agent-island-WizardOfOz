"""上傳處理管線：uploaded → parsing → chunking → embedding → extracting → done。

每進入一個階段就更新 documents.stage 並送出 document.progress。
Scarecrow 是負責整理講義的角色：處理期間送出 agent.status，並寫工作日誌。
"""

import asyncio
import hashlib
from pathlib import Path

from app import db, errors
from app.agents import runs
from app.config import settings
from app.events import emit
from app.services import embedding, extraction, parsing

AGENT = "scarecrow"
# 整理講義時 agent.status 的 tool 名稱（見 docs/api.md 的工具表）
INGEST_TOOL = "build_brain"

_tasks: set[asyncio.Task] = set()
_lock: asyncio.Lock | None = None   # 一次只處理一份文件（也比較不會撞到免費額度）


def _get_lock() -> asyncio.Lock:
    global _lock
    if _lock is None:
        _lock = asyncio.Lock()
    return _lock


def reset_state() -> None:
    """換了 event loop 時（測試）重設。"""
    global _lock
    _lock = None
    _tasks.clear()


# ---------------------------------------------------------------- 上傳


async def create_document(
    data: bytes, filename: str, subject_id: int
) -> dict:
    """uploaded 階段：算 hash、擋重複、存檔、建立資料列，然後在背景開始處理。"""
    file_type = parsing.FILE_TYPES.get(Path(filename).suffix.lower())
    if file_type is None:
        raise errors.bad_request("只接受 PDF、DOCX、MD", scope="document")
    if not data:
        raise errors.bad_request("檔案是空的", scope="document")

    file_hash = hashlib.sha256(data).hexdigest()
    existing = await db.fetch_one(
        "SELECT stage FROM documents WHERE file_hash = %s", (file_hash,)
    )
    if existing:
        hint = (
            "這份檔案上次處理失敗，請先刪除再重新上傳"
            if existing["stage"] == "failed" else "這份檔案已經上傳過了"
        )
        raise errors.conflict(hint, scope="document")

    settings.upload_path.mkdir(parents=True, exist_ok=True)
    path = settings.upload_path / f"{file_hash}.{file_type}"
    await asyncio.to_thread(path.write_bytes, data)

    doc = await db.fetch_one(
        """INSERT INTO documents (subject_id, filename, file_type, file_hash, storage_path)
           VALUES (%s, %s, %s, %s, %s)
           RETURNING id, subject_id, filename, stage""",
        (subject_id, filename, file_type, file_hash, str(path)),
    )
    await _progress(doc["id"], subject_id, "uploaded")

    task = asyncio.create_task(process_document(doc["id"]))
    _tasks.add(task)
    task.add_done_callback(_tasks.discard)
    return doc


# ---------------------------------------------------------------- 管線


async def _progress(
    document_id: int, subject_id: int, stage: str, error: str | None = None
) -> None:
    await db.execute(
        "UPDATE documents SET stage = %s, error = %s WHERE id = %s",
        (stage, error, document_id),
    )
    await emit("document.progress", {
        "document_id": document_id, "subject_id": subject_id,
        "stage": stage, "error": error,
    })


async def process_document(document_id: int) -> None:
    async with _get_lock():
        doc = await db.fetch_one(
            """SELECT d.id, d.subject_id, d.filename, d.file_type, d.storage_path,
                      s.name AS subject
               FROM documents d JOIN subjects s ON s.id = d.subject_id
               WHERE d.id = %s""",
            (document_id,),
        )
        if doc is None:   # 還沒輪到就被刪掉了
            return
        run_id = await runs.start_run(AGENT)
        try:
            await _run_pipeline(doc, run_id)
        except Exception as exc:
            await _fail(doc, run_id, exc)


async def _run_pipeline(doc: dict, run_id: int) -> None:
    doc_id, subject_id, name = doc["id"], doc["subject_id"], doc["filename"]

    async def log(kind: str, text: str) -> None:
        await runs.add_step(run_id, AGENT, kind, text)

    await runs.set_status(AGENT, "tool", tool=INGEST_TOOL, run_id=run_id)

    # parsing
    await _progress(doc_id, subject_id, "parsing")
    await log("thought", f"開始整理《{name}》")
    blocks = await asyncio.to_thread(
        parsing.parse_file, Path(doc["storage_path"]), doc["file_type"]
    )

    # chunking
    await _progress(doc_id, subject_id, "chunking")
    chunks = parsing.chunk_blocks(blocks)
    if not chunks:
        raise parsing.ParseError("文件裡沒有可用的內文")
    await log("thought", f"依標題切成 {len(chunks)} 段")

    # embedding
    await _progress(doc_id, subject_id, "embedding")
    vectors = await embedding.embed_documents(
        [f"{c.heading}\n{c.text}" if c.heading else c.text for c in chunks]
    )
    chunk_ids: list[int] = []
    for i, (c, vec) in enumerate(zip(chunks, vectors)):
        row = await db.fetch_one(
            """INSERT INTO chunks (document_id, chunk_index, heading, text, page,
                                   token_count, embedding)
               VALUES (%s, %s, %s, %s, %s, %s, %s::vector) RETURNING id""",
            (doc_id, i, c.heading, c.text, c.page, c.token_count,
             embedding.to_pgvector(vec)),
        )
        chunk_ids.append(row["id"])
    await log("thought", f"{len(chunks)} 段都轉成向量了")

    # extracting
    await _progress(doc_id, subject_id, "extracting")
    concept_ids: set[int] = set()
    skipped = 0
    for chunk_id, c in zip(chunk_ids, chunks):
        ex = await extraction.extract_chunk(doc["subject"], c.heading, c.text)
        if ex is None:
            skipped += 1
            await log("error", f"第 {chunk_ids.index(chunk_id) + 1} 段抽不出概念，跳過")
            continue
        await runs.add_tokens(run_id, ex.tokens_in, ex.tokens_out)
        concept_ids.update(await extraction.store_extraction(subject_id, chunk_id, ex))
    merged = await extraction.merge_similar(subject_id)

    # done
    await _progress(doc_id, subject_id, "done")
    summary = f"《{name}》整理好了：{len(chunks)} 段、{len(concept_ids)} 個概念"
    if merged:
        summary += f"，合併了 {merged} 個相近的概念"
    if skipped:
        summary += f"（{skipped} 段跳過）"
    await log("final", summary)
    await runs.finish_run(run_id, "done")
    await runs.set_status(AGENT, "done", run_id=run_id)


async def _fail(doc: dict, run_id: int, exc: Exception) -> None:
    if isinstance(exc, errors.ApiError):
        code, message = exc.code, exc.message
    elif isinstance(exc, parsing.ParseError):
        code, message = "BAD_REQUEST", str(exc)
    else:
        code, message = "UPSTREAM_ERROR", f"處理失敗：{exc}"
    # 文件可能在處理途中被刪掉；這裡的寫入失敗就算了
    try:
        await _progress(doc["id"], doc["subject_id"], "failed", message)
        await runs.add_step(run_id, AGENT, "error", f"《{doc['filename']}》處理失敗：{message}")
        await runs.finish_run(run_id, "failed", error=message)
    finally:
        await errors.emit_error("document", code, message, AGENT)
        await runs.set_status(AGENT, "idle", run_id=run_id)


# ---------------------------------------------------------------- 其他


async def fail_interrupted() -> int:
    """後端啟動時呼叫：上次還沒處理完就關掉的文件標成 failed。"""
    return await db.execute(
        """UPDATE documents SET stage = 'failed', error = '後端重新啟動，處理中斷；請刪除後重新上傳'
           WHERE stage NOT IN ('done', 'failed')"""
    )


async def delete_document(document_id: int) -> None:
    doc = await db.fetch_one(
        "SELECT id, subject_id, stage, storage_path FROM documents WHERE id = %s",
        (document_id,),
    )
    if doc is None:
        raise errors.not_found("找不到這份文件", scope="document")
    if doc["stage"] not in ("done", "failed"):
        raise errors.conflict("這份文件還在處理中，處理完才能刪除", scope="document")
    # 段落、向量、concept_mentions 由外鍵連帶刪除
    await db.execute("DELETE FROM documents WHERE id = %s", (document_id,))
    await extraction.delete_orphans(doc["subject_id"])
    await asyncio.to_thread(Path(doc["storage_path"]).unlink, True)
