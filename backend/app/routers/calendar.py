"""Google 授權、月曆（Tin Woodman's Cottage）、信箱（Mailbox）。"""

from fastapi import APIRouter
from fastapi.responses import RedirectResponse
from pydantic import BaseModel

from app import errors
from app.agents import loop
from app.config import settings
from app.services import calendar

router = APIRouter()


# ---------------------------------------------------------------- Google 授權


@router.get("/auth/google/status")
async def google_status() -> dict:
    return {"connected": await calendar.is_connected()}


@router.get("/auth/google/login")
async def google_login() -> RedirectResponse:
    return RedirectResponse(calendar.login_url(), status_code=302)


@router.get("/auth/google/callback")
async def google_callback(
    state: str | None = None, code: str | None = None, error: str | None = None
) -> RedirectResponse:
    if error or not state or not code:
        raise errors.bad_request(f"Google 授權沒有完成：{error or '缺少參數'}", scope="calendar")
    await calendar.handle_callback(state, code)
    return RedirectResponse(settings.frontend_origin, status_code=302)


# ---------------------------------------------------------------- 月曆


@router.get("/calendar/events")
async def calendar_events(month: str) -> list[dict]:
    """還沒連接時回傳空清單（是否連接看 /auth/google/status），不當成錯誤。"""
    calendar.month_range(month)          # 先檢查格式
    if not await calendar.is_connected():
        return []
    return await calendar.list_events(month)


# ---------------------------------------------------------------- 信箱


class ApprovalPatch(BaseModel):
    title: str | None = None
    start: str | None = None
    end: str | None = None
    description: str | None = None


@router.get("/approvals")
async def list_approvals(status: str | None = None) -> list[dict]:
    return await calendar.list_approvals(status)


@router.patch("/approvals/{approval_id}")
async def edit_approval(approval_id: int, body: ApprovalPatch) -> dict:
    # 只處理有送來的欄位
    return await calendar.edit(approval_id, body.model_dump(exclude_unset=True))


@router.post("/approvals/{approval_id}/approve")
async def approve(approval_id: int) -> dict:
    approval, run_id = await calendar.approve(approval_id)
    await loop.approval_decided(run_id)
    return approval


@router.post("/approvals/{approval_id}/reject")
async def reject(approval_id: int) -> dict:
    approval, run_id = await calendar.reject(approval_id)
    await loop.approval_decided(run_id)
    return approval
