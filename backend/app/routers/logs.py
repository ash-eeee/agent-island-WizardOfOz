"""工作日誌（Dorothy 的家）：run_steps 就是日誌。"""

from fastapi import APIRouter, Query

from app import db, errors
from app.agents.runs import AGENT_NAMES

router = APIRouter()


@router.get("/logs")
async def list_logs(
    agent: str | None = None, limit: int = Query(100, ge=1, le=500)
) -> list[dict]:
    """最近的 limit 筆，依時間由舊到新。agent 省略＝全部。"""
    if agent is not None and agent not in AGENT_NAMES:
        raise errors.bad_request("沒有這個角色", scope="logs")
    rows = await db.fetch_all(
        """SELECT s.id, s.created_at, r.agent_id, s.kind, s.tool_name, s.summary, s.run_id
           FROM run_steps s JOIN agent_runs r ON r.id = s.run_id
           WHERE (%(agent)s::text IS NULL OR r.agent_id = %(agent)s)
           ORDER BY s.id DESC LIMIT %(limit)s""",
        {"agent": agent, "limit": limit},
    )
    return [
        {
            "id": r["id"],
            "t": r["created_at"].astimezone().isoformat(timespec="seconds"),
            "who": AGENT_NAMES.get(r["agent_id"], r["agent_id"]),
            "agent_id": r["agent_id"],
            "kind": r["kind"],
            "tool": r["tool_name"],
            "text": r["summary"],
            "run_id": r["run_id"],
        }
        for r in reversed(rows)
    ]
