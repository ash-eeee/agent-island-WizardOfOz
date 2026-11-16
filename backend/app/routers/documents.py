from fastapi import APIRouter, File, Form, Response, UploadFile

from app import db, errors
from app.routers.subjects import get_or_create_subject
from app.services import ingest

router = APIRouter()


def _iso(row: dict, key: str) -> None:
    if row.get(key) is not None:
        row[key] = row[key].astimezone().isoformat(timespec="seconds")


@router.post("/documents", status_code=202)
async def upload_document(
    file: UploadFile = File(...),
    subject_id: int | None = Form(None),
    subject_name: str | None = Form(None),
) -> dict:
    # 新科目有填就用新的（和 v7 上傳面板一致），否則用選的既有科目
    if subject_name and subject_name.strip():
        subject = await get_or_create_subject(subject_name)
    elif subject_id is not None:
        subject = await db.fetch_one("SELECT id FROM subjects WHERE id = %s", (subject_id,))
        if subject is None:
            raise errors.not_found("找不到這個科目", scope="document")
    else:
        raise errors.bad_request("subject_id 和 subject_name 至少要給一個", scope="document")

    data = await file.read()
    return await ingest.create_document(data, file.filename or "", subject["id"])


@router.get("/documents")
async def list_documents(subject_id: int | None = None) -> list[dict]:
    rows = await db.fetch_all(
        """SELECT d.id, d.subject_id, d.filename, d.stage, d.uploaded_at,
                  (SELECT COUNT(DISTINCT m.concept_id)
                   FROM chunks c JOIN concept_mentions m ON m.chunk_id = c.id
                   WHERE c.document_id = d.id) AS concept_count
           FROM documents d
           WHERE (%(sid)s::int IS NULL OR d.subject_id = %(sid)s)
           ORDER BY d.uploaded_at, d.id""",
        {"sid": subject_id},
    )
    for r in rows:
        _iso(r, "uploaded_at")
    return rows


@router.get("/documents/{document_id}")
async def get_document(document_id: int) -> dict:
    doc = await db.fetch_one(
        "SELECT id, subject_id, filename, stage, error FROM documents WHERE id = %s",
        (document_id,),
    )
    if doc is None:
        raise errors.not_found("找不到這份文件", scope="document")
    doc["concepts"] = await db.fetch_all(
        """SELECT DISTINCT k.id, k.name
           FROM chunks c
           JOIN concept_mentions m ON m.chunk_id = c.id
           JOIN concepts k ON k.id = m.concept_id
           WHERE c.document_id = %s ORDER BY k.id""",
        (document_id,),
    )
    return doc


@router.delete("/documents/{document_id}", status_code=204)
async def delete_document(document_id: int) -> Response:
    await ingest.delete_document(document_id)
    return Response(status_code=204)
