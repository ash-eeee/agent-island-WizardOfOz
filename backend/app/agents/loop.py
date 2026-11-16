"""Agent 迴圈。自己寫，不用 AISuite 自動執行工具的模式：
每一步都要送出狀態、寫工作日誌，還要能暫停等使用者確認信件、之後再接著做。
"""

import asyncio
import json
import re
from dataclasses import asdict, dataclass, field
from datetime import datetime, timedelta
from functools import cache
from pathlib import Path

import yaml

from app import db, errors, prompts
from app.agents import runs, tools
from app.events import emit
from app.services import llm

MAX_STEPS = 6
HISTORY_MESSAGES = 10
FALLBACK_SOURCES = 3
GIVE_UP_TEXT = "我做不到"
# 使用者拒絕信件後存進對話紀錄的一句話（不呼叫 AI、不送到前端），
# 讓模型下次看得出這件事已經結束，不會重新提議
REJECTED_TEXT = "好的，這次就不動行事曆了。"
WEEKDAYS = "一二三四五六日"

CONFIG_PATH = Path(__file__).resolve().parents[2] / "config" / "agents.yaml"

_tasks: set[asyncio.Task] = set()


def spawn(coro) -> None:
    task = asyncio.create_task(coro)
    _tasks.add(task)
    task.add_done_callback(_tasks.discard)


@cache
def load_config() -> dict:
    return yaml.safe_load(CONFIG_PATH.read_text(encoding="utf-8")) or {}


# ---------------------------------------------------------------- 出處標記


class CiteFilter:
    """模型在回答裡用 [[段落 id]] 標出處。這裡在串流途中把標記拿掉，並記下被引用的 id。

    標記可能被切在兩個片段中間，所以遇到「[」要先留著，確定不是標記才放行。
    """

    _TAG = re.compile(r"^\[\[\s*(\d+)\s*\]\]")
    _MAYBE = re.compile(r"^\[(\[(\s*\d*\s*\]?)?)?$")

    def __init__(self) -> None:
        self.cited: list[int] = []
        self.text = ""       # 已放行的乾淨文字
        self._buf = ""

    def _out(self, s: str) -> str:
        self.text += s
        return s

    def feed(self, piece: str) -> str:
        self._buf += piece
        out = ""
        while self._buf:
            i = self._buf.find("[")
            if i == -1:
                out += self._out(self._buf)
                self._buf = ""
                break
            if i > 0:
                out += self._out(self._buf[:i])
                self._buf = self._buf[i:]
            m = self._TAG.match(self._buf)
            if m:
                cid = int(m.group(1))
                if cid not in self.cited:
                    self.cited.append(cid)
                self._buf = self._buf[m.end():]
            elif self._MAYBE.match(self._buf):
                break                      # 可能是還沒收完的標記，先留著
            else:
                out += self._out("[")
                self._buf = self._buf[1:]
        return out

    def flush(self) -> str:
        out, self._buf = self._buf, ""
        return self._out(out)


# ---------------------------------------------------------------- 迴圈的狀態


@dataclass
class State:
    """一次工作進行到哪裡。暫停等確認時整個存進資料庫，之後原樣接著做。"""

    messages: list[dict]
    sources: dict[str, dict] = field(default_factory=dict)   # 段落 id → 出處，依查到的順序
    steps: int = 0
    pending: dict[str, int] = field(default_factory=dict)    # tool_call_id → 等待中的信件 id


async def _history(conversation_id: int) -> list[dict]:
    rows = await db.fetch_all(
        """SELECT role, content FROM messages WHERE conversation_id = %s
           ORDER BY id DESC LIMIT %s""",
        (conversation_id, HISTORY_MESSAGES),
    )
    return [{"role": r["role"], "content": r["content"]} for r in reversed(rows)]


def date_table(today: datetime) -> str:
    """本週、下週、下下週每一天的日期與星期。模型自己換算「下週二」常算錯，直接給它查。"""
    monday = today.date() - timedelta(days=today.weekday())
    lines = []
    for week, label in enumerate(("本週", "下週", "下下週")):
        days = [monday + timedelta(days=week * 7 + i) for i in range(7)]
        lines.append(f"- {label}：" + "、".join(
            f"{d.month}/{d.day}（{WEEKDAYS[d.weekday()]}）" + ("＝今天" if d == today.date() else "")
            for d in days))
    return "\n".join(lines)


async def _system_prompt(cfg: dict) -> str:
    subjects = await db.fetch_all("SELECT id, name FROM subjects ORDER BY id")
    listing = "\n".join(f"- subject_id {s['id']}：{s['name']}" for s in subjects)
    now = datetime.now().astimezone()
    return prompts.render(
        cfg["system_prompt"],
        subjects=listing or "（還沒有任何科目）",
        now=f"{now.isoformat(timespec='minutes')}（星期{WEEKDAYS[now.weekday()]}）",
        dates=date_table(now),
    )


async def _finish(
    agent: str, run_id: int, conversation_id: int, text: str,
    sources: list[dict] | None, status: str, log_text: str,
) -> None:
    row = await db.fetch_one(
        """INSERT INTO messages (conversation_id, role, content, sources)
           VALUES (%s, 'assistant', %s, %s::jsonb) RETURNING id""",
        (conversation_id, text,
         json.dumps(sources, ensure_ascii=False) if sources else None),
    )
    await emit("message.done", {
        "run_id": run_id, "conversation_id": conversation_id,
        "message_id": row["id"], "sources": sources,
    })
    await runs.add_step(run_id, agent, "final", log_text)
    await runs.finish_run(run_id, status)
    await runs.set_status(agent, "done", run_id=run_id)


async def _loop(
    agent: str, run_id: int, conversation_id: int, state: State | None = None
) -> str | None:
    """跑到給出最後的回答（回傳回答文字），或暫停等確認（回傳 None）。"""
    cfg = load_config()[agent]
    allowed = list(cfg.get("tools") or [])
    schemas = [tools.SCHEMAS[t] for t in allowed if t in tools.SCHEMAS]
    if state is None:
        state = State([{"role": "system", "content": await _system_prompt(cfg)}]
                      + await _history(conversation_id))
    messages = state.messages

    async def send_delta(text: str) -> None:
        if text:
            await emit("message.delta", {
                "run_id": run_id, "conversation_id": conversation_id,
                "agent": agent, "text": text,
            })

    while state.steps < MAX_STEPS:
        state.steps += 1
        await runs.set_status(agent, "thinking", run_id=run_id)
        cite = CiteFilter()

        async def on_delta(piece: str) -> None:
            await send_delta(cite.feed(piece))

        result = await llm.stream_chat(
            cfg["model"], messages, tools=schemas or None, on_delta=on_delta,
            temperature=0.2,
            reasoning_effort=cfg.get("reasoning_effort", "low"),
            max_completion_tokens=cfg.get("max_output_tokens", 2048),
        )
        await runs.add_tokens(run_id, result.tokens_in, result.tokens_out)

        if result.tool_calls:
            messages.append({
                "role": "assistant", "content": result.text or None,
                "tool_calls": [
                    {"id": tc.id, "type": "function",
                     "function": {"name": tc.name, "arguments": tc.arguments}}
                    for tc in result.tool_calls
                ],
            })
            for tc in result.tool_calls:
                await runs.set_status(agent, "tool", tool=tc.name, run_id=run_id)
                try:
                    preview = json.loads(tc.arguments or "{}")
                except ValueError:
                    preview = {}
                await runs.add_step(
                    run_id, agent, "tool_call",
                    tools.call_summary(tc.name, preview if isinstance(preview, dict) else {}),
                    tool=tc.name, payload={"arguments": tc.arguments},
                )
                _, out = await tools.execute(tc.name, tc.arguments, allowed, run_id)
                for h in out.hits:
                    state.sources.setdefault(str(h.chunk_id), h.source())
                await runs.add_step(
                    run_id, agent, "tool_result", out.summary, tool=tc.name,
                    payload={"chunk_ids": [h.chunk_id for h in out.hits]} if out.hits else None,
                )
                if out.approval_id is not None:
                    state.pending[tc.id] = out.approval_id    # 結果等使用者決定後才補上
                else:
                    messages.append(
                        {"role": "tool", "tool_call_id": tc.id, "content": out.content})
            if state.pending:
                await _pause(agent, run_id, state)
                return None
            continue

        # 沒有工具呼叫 → 這就是最後的回答
        await send_delta(cite.flush())
        text = cite.text.strip()
        if not text:
            raise errors.upstream_error("模型沒有給出回答", scope="agent", agent=agent)
        cited = [state.sources[str(c)] for c in cite.cited if str(c) in state.sources]
        # 模型忘了標出處時，退而用最相關的幾段
        sources = (cited or list(state.sources.values())[:FALLBACK_SOURCES]) or None
        log = f"回答完成，附 {len(sources)} 個出處" if sources else "回答完成"
        await _finish(agent, run_id, conversation_id, text, sources, "done", log)
        return text

    # 超過步數上限
    await send_delta(GIVE_UP_TEXT)
    await _finish(agent, run_id, conversation_id, GIVE_UP_TEXT, None, "step_limit",
                  f"超過 {MAX_STEPS} 步還沒完成，停止")
    return GIVE_UP_TEXT


async def _guarded(
    agent: str, run_id: int, conversation_id: int, state: State | None = None
) -> str | None:
    """跑迴圈；出錯時把 run 標成 failed、寫日誌、送出 error 事件。不處理鎖。"""
    try:
        return await _loop(agent, run_id, conversation_id, state)
    except Exception as exc:
        if isinstance(exc, errors.ApiError):
            code, message = exc.code, exc.message
        else:
            code, message = "UPSTREAM_ERROR", f"處理失敗：{exc}"
        try:
            await runs.add_step(run_id, agent, "error", message)
            await runs.finish_run(run_id, "failed", error=message)
        finally:
            await errors.emit_error("agent", code, message, agent)
            await runs.set_status(agent, "idle", run_id=run_id)
        return None


async def run(agent: str, run_id: int, conversation_id: int) -> None:
    """跑一次 agent 工作。呼叫前必須已經拿到 runs.lock_for(agent)；這裡結束時釋放。"""
    try:
        await _guarded(agent, run_id, conversation_id)
    finally:
        runs.lock_for(agent).release()


async def run_child(agent: str, run_id: int, conversation_id: int) -> str | None:
    """被另一個角色呼叫時用（例如 Tin 的 call_lion）。鎖由呼叫端管理。"""
    return await _guarded(agent, run_id, conversation_id)


# ---------------------------------------------------------------- 暫停與接續


async def _pause(agent: str, run_id: int, state: State) -> None:
    await runs.add_step(
        run_id, agent, "thought", "停下來等 Dorothy 確認信件",
        payload={"resume_state": asdict(state)},
    )
    await db.execute("UPDATE agent_runs SET status = 'waiting' WHERE id = %s", (run_id,))
    await runs.set_status(agent, "waiting", run_id=run_id)


async def approval_decided(run_id: int | None) -> None:
    """一封信被允許或拒絕之後呼叫：這個 run 的信都決定了，就接著做或結束。"""
    if run_id is None:
        return
    run_row = await db.fetch_one(
        "SELECT agent_id, conversation_id, status FROM agent_runs WHERE id = %s", (run_id,))
    if run_row is None or run_row["status"] != "waiting":
        return
    letters = await db.fetch_all(
        "SELECT id, status, error FROM approvals WHERE run_id = %s", (run_id,))
    if any(a["status"] == "pending" for a in letters):
        return
    # 搶先把狀態改掉，避免兩封信同時決定時接續兩次
    if not await db.execute(
        "UPDATE agent_runs SET status = 'running' WHERE id = %s AND status = 'waiting'",
        (run_id,),
    ):
        return
    agent, conversation_id = run_row["agent_id"], run_row["conversation_id"]

    failed = [a for a in letters if a["status"] == "failed"]
    if failed:      # 寫入 Google 失敗：error 事件已經由 approve 送出
        message = failed[0]["error"] or "寫入行事曆失敗"
        await runs.add_step(run_id, agent, "error", message)
        await runs.finish_run(run_id, "failed", error=message)
        await runs.set_status(agent, "idle", run_id=run_id)
        return
    if all(a["status"] == "rejected" for a in letters):
        # 拒絕 → 流程結束，不重新提議，直接回到閒置（不冒「!」）
        if conversation_id is not None:
            await db.execute(
                "INSERT INTO messages (conversation_id, role, content) VALUES (%s, 'assistant', %s)",
                (conversation_id, REJECTED_TEXT),
            )
        await runs.add_step(run_id, agent, "final", "Dorothy 拒絕了，流程結束")
        await runs.finish_run(run_id, "done")
        await runs.set_status(agent, "idle", run_id=run_id)
        return
    spawn(_resume(agent, run_id, conversation_id, {a["id"]: a["status"] for a in letters}))


async def _resume(
    agent: str, run_id: int, conversation_id: int, decisions: dict[int, str]
) -> None:
    lock = runs.lock_for(agent)
    await lock.acquire()          # 角色正在忙別的事就等他做完
    try:
        row = await db.fetch_one(
            """SELECT payload FROM run_steps
               WHERE run_id = %s AND payload ? 'resume_state' ORDER BY id DESC LIMIT 1""",
            (run_id,),
        )
        state = State(**row["payload"]["resume_state"])
        for call_id, approval_id in state.pending.items():
            if decisions.get(approval_id) == "approved":
                content = {"status": "approved", "message": "Dorothy 允許了，已經寫入行事曆"}
            else:
                content = {"status": "rejected", "message": "Dorothy 拒絕了這一封，不要重新提議"}
            state.messages.append({
                "role": "tool", "tool_call_id": call_id,
                "content": json.dumps(content, ensure_ascii=False),
            })
        state.pending = {}
        await runs.add_step(run_id, agent, "thought", "Dorothy 確認了，繼續處理")
        await _guarded(agent, run_id, conversation_id, state)
    finally:
        lock.release()


async def fail_interrupted() -> int:
    """後端啟動時呼叫：上次跑到一半就關掉的工作標成 failed（等確認中的不動，之後還能接續）。"""
    return await db.execute(
        """UPDATE agent_runs SET status = 'failed', error = '後端重新啟動，工作中斷',
                                 ended_at = now()
           WHERE status = 'running'"""
    )
