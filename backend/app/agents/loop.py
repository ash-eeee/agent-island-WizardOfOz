"""Agent 迴圈。自己寫，不用 AISuite 自動執行工具的模式：
每一步都要送出狀態、寫工作日誌，之後還要能暫停等確認。
"""

import json
import re
from functools import cache
from pathlib import Path

import yaml

from app import db, errors, prompts
from app.agents import runs, tools
from app.events import emit
from app.services import llm
from app.services.retrieval import Hit

MAX_STEPS = 6
HISTORY_MESSAGES = 10
FALLBACK_SOURCES = 3
GIVE_UP_TEXT = "我做不到"

CONFIG_PATH = Path(__file__).resolve().parents[2] / "config" / "agents.yaml"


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


# ---------------------------------------------------------------- 迴圈


async def _history(conversation_id: int) -> list[dict]:
    rows = await db.fetch_all(
        """SELECT role, content FROM messages WHERE conversation_id = %s
           ORDER BY id DESC LIMIT %s""",
        (conversation_id, HISTORY_MESSAGES),
    )
    return [{"role": r["role"], "content": r["content"]} for r in reversed(rows)]


async def _system_prompt(cfg: dict) -> str:
    subjects = await db.fetch_all("SELECT id, name FROM subjects ORDER BY id")
    listing = "\n".join(f"- subject_id {s['id']}：{s['name']}" for s in subjects)
    return prompts.render(cfg["system_prompt"], subjects=listing or "（還沒有任何科目）")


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


async def _loop(agent: str, run_id: int, conversation_id: int) -> None:
    cfg = load_config()[agent]
    allowed = list(cfg.get("tools") or [])
    schemas = [tools.SCHEMAS[t] for t in allowed if t in tools.SCHEMAS]
    messages = [{"role": "system", "content": await _system_prompt(cfg)}]
    messages += await _history(conversation_id)
    found: dict[int, Hit] = {}     # 這次查到的所有段落，依查到的順序

    async def send_delta(text: str) -> None:
        if text:
            await emit("message.delta", {
                "run_id": run_id, "conversation_id": conversation_id,
                "agent": agent, "text": text,
            })

    for _ in range(MAX_STEPS):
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
                    args_preview = json.loads(tc.arguments or "{}")
                except ValueError:
                    args_preview = {}
                await runs.add_step(
                    run_id, agent, "tool_call",
                    tools.call_summary(tc.name, args_preview if isinstance(args_preview, dict) else {}),
                    tool=tc.name, payload={"arguments": tc.arguments},
                )
                _, out = await tools.execute(tc.name, tc.arguments, allowed, run_id)
                for h in out.hits:
                    found.setdefault(h.chunk_id, h)
                await runs.add_step(
                    run_id, agent, "tool_result", out.summary, tool=tc.name,
                    payload={"chunk_ids": [h.chunk_id for h in out.hits]} if out.hits else None,
                )
                messages.append({"role": "tool", "tool_call_id": tc.id, "content": out.content})
            continue

        # 沒有工具呼叫 → 這就是最後的回答
        await send_delta(cite.flush())
        text = cite.text.strip()
        if not text:
            raise errors.upstream_error("模型沒有給出回答", scope="agent", agent=agent)
        cited = [found[c] for c in cite.cited if c in found]
        # 模型忘了標出處時，退而用最相關的幾段
        hits = cited or list(found.values())[:FALLBACK_SOURCES]
        sources = [h.source() for h in hits] or None
        log = f"回答完成，附 {len(sources)} 個出處" if sources else "回答完成"
        await _finish(agent, run_id, conversation_id, text, sources, "done", log)
        return

    # 超過步數上限
    await send_delta(GIVE_UP_TEXT)
    await _finish(agent, run_id, conversation_id, GIVE_UP_TEXT, None, "step_limit",
                  f"超過 {MAX_STEPS} 步還沒完成，停止")


async def run(agent: str, run_id: int, conversation_id: int) -> None:
    """跑一次 agent 工作。呼叫前必須已經拿到 runs.lock_for(agent)；這裡結束時釋放。"""
    try:
        await _loop(agent, run_id, conversation_id)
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
    finally:
        runs.lock_for(agent).release()
