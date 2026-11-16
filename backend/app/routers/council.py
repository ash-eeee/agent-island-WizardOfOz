"""長老會議（Wizard of Oz、Crystal Ball）。"""

from fastapi import APIRouter
from pydantic import BaseModel

from app.services import council

router = APIRouter()


class CouncilIn(BaseModel):
    question: str


@router.post("/council", status_code=202)
async def start_council(body: CouncilIn) -> dict:
    return {"session_id": await council.start(body.question)}


@router.get("/council")
async def list_councils() -> list[dict]:
    return await council.list_sessions()


@router.get("/council/{session_id}")
async def get_council(session_id: int) -> dict:
    return await council.get_session(session_id)
