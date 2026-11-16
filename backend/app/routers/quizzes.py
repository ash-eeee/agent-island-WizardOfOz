"""出題（Lion 讀書洞）與錯題本。"""

from fastapi import APIRouter
from pydantic import BaseModel

from app import errors
from app.agents import runs
from app.services import quiz

router = APIRouter()


class QuizIn(BaseModel):
    subject_id: int
    instruction: str = ""
    num_questions: int


class ScopeIn(BaseModel):
    concept_ids: list[int]
    num_questions: int


class SubmitIn(BaseModel):
    answers: dict[str, str | None] = {}


class RetryIn(BaseModel):
    subject_id: int
    question_ids: list[int] | None = None


async def _take_lion() -> None:
    """出題是 Lion 的工作：他在忙就回 409 AGENT_BUSY。拿到的鎖由背景工作結束時釋放。"""
    lock = runs.lock_for(quiz.AGENT)
    if lock.locked():
        raise errors.agent_busy(quiz.AGENT)
    await lock.acquire()


@router.post("/quizzes", status_code=202)
async def create_quiz(body: QuizIn) -> dict:
    await _take_lion()
    try:
        created = await quiz.create_quiz(body.subject_id, body.instruction, body.num_questions)
    except BaseException:
        runs.lock_for(quiz.AGENT).release()
        raise
    quiz.start_background(created["id"], quiz.run_scoping)
    return created


@router.get("/quizzes")
async def list_quizzes(subject_id: int | None = None) -> list[dict]:
    return await quiz.list_quizzes(subject_id)


@router.get("/quizzes/{quiz_id}")
async def get_quiz(quiz_id: int) -> dict:
    return await quiz.get_quiz(quiz_id)


@router.put("/quizzes/{quiz_id}/scope", status_code=202)
async def confirm_scope(quiz_id: int, body: ScopeIn) -> dict:
    await _take_lion()
    try:
        await quiz.confirm_scope(quiz_id, body.concept_ids, body.num_questions)
    except BaseException:
        runs.lock_for(quiz.AGENT).release()
        raise
    quiz.start_background(quiz_id, quiz.run_generating)
    return {"id": quiz_id, "status": "generating"}


@router.post("/quizzes/{quiz_id}/submit")
async def submit(quiz_id: int, body: SubmitIn) -> dict:
    return await quiz.submit(quiz_id, body.answers)


@router.get("/wrong-book")
async def wrong_book(subject_id: int | None = None) -> list[dict]:
    return await quiz.wrong_book(subject_id)


@router.post("/wrong-book/retry", status_code=201)
async def retry(body: RetryIn) -> dict:
    return await quiz.create_retry(body.subject_id, body.question_ids)
