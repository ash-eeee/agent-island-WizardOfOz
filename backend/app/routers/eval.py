"""RAG 評估。"""

from fastapi import APIRouter
from pydantic import BaseModel

from app.services import evaluation

router = APIRouter()


class EvalIn(BaseModel):
    top_k: int = 5


@router.post("/eval/run", status_code=202)
async def run_eval(body: EvalIn) -> dict:
    return {"id": await evaluation.start(body.top_k)}


@router.get("/eval/runs")
async def list_runs() -> list[dict]:
    return await evaluation.list_runs()
