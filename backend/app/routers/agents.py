"""四位主角的對話。可用的角色看 config/agents.yaml；還沒設定的角色回 400。"""

from fastapi import APIRouter
from pydantic import BaseModel

from app import db, errors
from app.agents import loop, runs

router = APIRouter()

AGENT_IDS = ("scarecrow", "tin", "lion", "wizard")
TITLE_CHARS = 20


class MessageIn(BaseModel):
    text: str
    conversation_id: int | None = None
    new_conversation: bool = False


def _check_agent(agent_id: str) -> None:
    if agent_id not in AGENT_IDS:
        raise errors.not_found("沒有這個角色", scope="agent")


def _iso(row: dict, key: str = "created_at") -> dict:
    row[key] = row[key].astimezone().isoformat(timespec="seconds")
    return row


async def _resolve_conversation(agent_id: str, body: MessageIn, text: str) -> int:
    if body.conversation_id is not None and not body.new_conversation:
        row = await db.fetch_one(
            "SELECT id FROM conversations WHERE id = %s AND agent_id = %s",
            (body.conversation_id, agent_id),
        )
        if row is None:
            raise errors.not_found("找不到這個話題", scope="agent", agent=agent_id)
        return row["id"]
    if not body.new_conversation:
        row = await db.fetch_one(
            "SELECT id FROM conversations WHERE agent_id = %s ORDER BY id DESC LIMIT 1",
            (agent_id,),
        )
        if row is not None:
            return row["id"]
    title = text if len(text) <= TITLE_CHARS else text[:TITLE_CHARS] + "…"
    row = await db.fetch_one(
        "INSERT INTO conversations (agent_id, title) VALUES (%s, %s) RETURNING id",
        (agent_id, title),
    )
    return row["id"]


@router.post("/agents/{agent_id}/messages", status_code=202)
async def send_message(agent_id: str, body: MessageIn) -> dict:
    _check_agent(agent_id)
    text = body.text.strip()
    if not text:
        raise errors.bad_request("text 不能是空的", scope="agent", agent=agent_id)
    if agent_id == "wizard":
        # Wizard 不走 agent 迴圈：啟動長老會議，等同 POST /api/council
        from app.services import council

        return {"run_id": None, "session_id": await council.start(text)}
    if agent_id not in loop.load_config():
        raise errors.bad_request("這個角色還沒開放", scope="agent", agent=agent_id)

    lock = runs.lock_for(agent_id)
    if lock.locked():
        raise errors.agent_busy(agent_id)
    await lock.acquire()          # 沒人拿著，所以立刻拿到；由 loop.run 結束時釋放
    try:
        conversation_id = await _resolve_conversation(agent_id, body, text)
        await db.execute(
            "INSERT INTO messages (conversation_id, role, content) VALUES (%s, 'user', %s)",
            (conversation_id, text),
        )
        run_id = await runs.start_run(agent_id, conversation_id=conversation_id)
    except BaseException:
        lock.release()
        raise

    loop.spawn(loop.run(agent_id, run_id, conversation_id))
    return {"run_id": run_id, "conversation_id": conversation_id}


@router.get("/agents/{agent_id}/conversations")
async def list_conversations(agent_id: str) -> list[dict]:
    _check_agent(agent_id)
    rows = await db.fetch_all(
        """SELECT c.id, c.title, c.created_at,
                  (SELECT COUNT(*) FROM messages m WHERE m.conversation_id = c.id) AS message_count
           FROM conversations c WHERE c.agent_id = %s ORDER BY c.id DESC""",
        (agent_id,),
    )
    return [_iso(r) for r in rows]


@router.get("/conversations/{conversation_id}/messages")
async def list_messages(conversation_id: int) -> list[dict]:
    if not await db.fetch_one("SELECT 1 AS x FROM conversations WHERE id = %s", (conversation_id,)):
        raise errors.not_found("找不到這個話題", scope="agent")
    rows = await db.fetch_all(
        """SELECT id, role, content, sources, created_at FROM messages
           WHERE conversation_id = %s ORDER BY id""",
        (conversation_id,),
    )
    return [_iso(r) for r in rows]
