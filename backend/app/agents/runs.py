"""agent_runs / run_steps 的寫入，以及隨之送出的 WebSocket 事件。

每寫一筆 run_steps 就送出 log.append；狀態改變時送出 agent.status。
"""

import asyncio
import json
from typing import Any

from app import db
from app.events import emit

# 工作日誌上顯示的名字
AGENT_NAMES = {
    "scarecrow": "Scarecrow",
    "tin": "Tin Woodman",
    "lion": "Lion",
    "wizard": "Wizard of Oz",
}


# 同一角色同時只能跑一個工作：每個角色一把鎖
_locks: dict[str, asyncio.Lock] = {}


def lock_for(agent: str) -> asyncio.Lock:
    if agent not in _locks:
        _locks[agent] = asyncio.Lock()
    return _locks[agent]


def reset_locks() -> None:
    """換了 event loop 時（測試）重設。"""
    _locks.clear()


async def set_status(
    agent: str, state: str, *, tool: str | None = None, run_id: int | None = None
) -> None:
    await emit(
        "agent.status", {"agent": agent, "state": state, "tool": tool, "run_id": run_id}
    )


async def start_run(
    agent: str,
    *,
    conversation_id: int | None = None,
    parent_run_id: int | None = None,
) -> int:
    row = await db.fetch_one(
        """INSERT INTO agent_runs (agent_id, conversation_id, parent_run_id)
           VALUES (%s, %s, %s) RETURNING id""",
        (agent, conversation_id, parent_run_id),
    )
    return row["id"]


async def add_step(
    run_id: int,
    agent: str,
    kind: str,
    summary: str,
    *,
    tool: str | None = None,
    payload: dict[str, Any] | None = None,
) -> int:
    """寫一筆 run_steps（＝工作日誌的一行）並送出 log.append。"""
    row = await db.fetch_one(
        """INSERT INTO run_steps (run_id, step_no, kind, tool_name, summary, payload)
           VALUES (%s,
                   (SELECT COALESCE(MAX(step_no), 0) + 1 FROM run_steps WHERE run_id = %s),
                   %s, %s, %s, %s::jsonb)
           RETURNING id, created_at""",
        (run_id, run_id, kind, tool, summary,
         json.dumps(payload, ensure_ascii=False) if payload is not None else None),
    )
    await emit("log.append", {
        "id": row["id"],
        "t": row["created_at"].astimezone().isoformat(timespec="seconds"),
        "who": AGENT_NAMES.get(agent, agent),
        "agent_id": agent,
        "kind": kind,
        "tool": tool,
        "text": summary,
        "run_id": run_id,
    })
    return row["id"]


async def finish_run(run_id: int, status: str, *, error: str | None = None) -> None:
    await db.execute(
        "UPDATE agent_runs SET status = %s, error = %s, ended_at = now() WHERE id = %s",
        (status, error, run_id),
    )


async def add_tokens(run_id: int, tokens_in: int, tokens_out: int) -> None:
    await db.execute(
        """UPDATE agent_runs SET tokens_in = tokens_in + %s, tokens_out = tokens_out + %s
           WHERE id = %s""",
        (tokens_in, tokens_out, run_id),
    )
