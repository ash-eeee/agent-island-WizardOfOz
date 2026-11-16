from fastapi import APIRouter
from pydantic import BaseModel

from app import db, errors

router = APIRouter()

# 固定色盤，和前端 v7 的 SCOL 相同；依序分配，用完從頭再來
PALETTE = ["#5E9FE6", "#F2B81E", "#E8705E", "#7F57D0",
           "#39B36A", "#D4537E", "#1D9E75", "#888780"]


class SubjectIn(BaseModel):
    name: str


async def get_or_create_subject(name: str, *, must_be_new: bool = False) -> dict:
    """依名稱取得科目，沒有就建立。must_be_new=True 時，已存在會回 409。"""
    name = name.strip()
    if not name:
        raise errors.bad_request("科目名稱不能是空的", scope="subject")
    existing = await db.fetch_one(
        "SELECT id, name, color FROM subjects WHERE name = %s", (name,)
    )
    if existing:
        if must_be_new:
            raise errors.conflict("已經有這個科目了", scope="subject")
        return existing
    count = await db.fetch_one("SELECT COUNT(*) AS n FROM subjects")
    color = PALETTE[count["n"] % len(PALETTE)]
    return await db.fetch_one(
        """INSERT INTO subjects (name, color) VALUES (%s, %s)
           ON CONFLICT (name) DO UPDATE SET name = EXCLUDED.name
           RETURNING id, name, color""",
        (name, color),
    )


@router.get("/subjects")
async def list_subjects() -> list[dict]:
    return await db.fetch_all(
        """SELECT s.id, s.name, s.color,
                  (SELECT COUNT(*) FROM documents d WHERE d.subject_id = s.id) AS document_count
           FROM subjects s ORDER BY s.id"""
    )


@router.post("/subjects", status_code=201)
async def create_subject(body: SubjectIn) -> dict:
    return await get_or_create_subject(body.name, must_be_new=True)
