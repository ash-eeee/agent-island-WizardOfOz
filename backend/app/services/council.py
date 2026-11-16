"""長老會議（Wizard of Oz）。固定流程，不走 agent 迴圈。

1. 整理問題（framed_question，套模板，不呼叫 AI）
2. 五位顧問各自回答（5 次呼叫）
3. 合併互評：一次看完五個匿名答案（1 次呼叫）
4. 主席整合成 verdict（1 次呼叫）
合計 7 次 Groq 呼叫，依序送出 council.turn，最後送出 council.done。
"""

import asyncio
import json
import random

from app import db, errors, prompts
from app.agents import runs
from app.config import settings
from app.events import emit
from app.services import llm

AGENT = "wizard"
TOOL = "council"            # agent.status 的 tool 名稱
# 發言順序從「巨大的頭」開始（前端依 advisor 切換巫師形態）
ADVISORS = [
    ("first_principles", "第一原理"),
    ("executor", "執行者"),
    ("contrarian", "反對者"),
    ("expansionist", "擴張者"),
    ("outsider", "局外人"),
]
VERDICT_KEYS = ("agree", "clash", "blind_spots", "recommendation", "first_step")
VERDICT_LABELS = ("共識", "分歧", "盲點", "建議", "第一步")
MAX_QUESTION_CHARS = 1000
# 七次呼叫容易撞到每分鐘的額度：429 時多等幾次
MAX_ATTEMPTS = 6

_tasks: set[asyncio.Task] = set()


# ---------------------------------------------------------------- 開會


async def start(question: str) -> int:
    """建立會議並在背景開始。Wizard 正在開會就回 409 AGENT_BUSY。"""
    question = (question or "").strip()
    if not question:
        raise errors.bad_request("question 不能是空的", scope="council", agent=AGENT)
    if len(question) > MAX_QUESTION_CHARS:
        raise errors.bad_request(
            f"問題太長了（最多 {MAX_QUESTION_CHARS} 字）", scope="council", agent=AGENT)
    lock = runs.lock_for(AGENT)
    if lock.locked():
        raise errors.agent_busy(AGENT)
    await lock.acquire()
    try:
        framed = prompts.render("council_frame", question=question).strip()
        row = await db.fetch_one(
            "INSERT INTO council_sessions (question, framed_question) VALUES (%s, %s) RETURNING id",
            (question, framed),
        )
    except BaseException:
        lock.release()
        raise
    task = asyncio.create_task(_run(row["id"], framed))
    _tasks.add(task)
    task.add_done_callback(_tasks.discard)
    return row["id"]


async def _save_turn(session_id: int, round_: str, advisor: str, content: str) -> None:
    await db.execute(
        "INSERT INTO council_turns (session_id, round, advisor, content) VALUES (%s, %s, %s, %s)",
        (session_id, round_, advisor, content),
    )


async def _speak(
    session_id: int, run_id: int, round_: str, advisor: str, prompt: str,
    *, temperature: float, suffix: str = "",
) -> str:
    """一段逐字出現的發言：發言前轉圈圈，文字一到就送 council.turn，結束送 done=true。"""
    await runs.set_status(AGENT, "thinking", run_id=run_id)
    started = False

    async def turn(text: str, done: bool = False) -> None:
        await emit("council.turn", {
            "session_id": session_id, "round": round_, "advisor": advisor,
            "text": text, "done": done,
        })

    async def on_delta(piece: str) -> None:
        nonlocal started
        if not started:
            started = True
            await runs.set_status(AGENT, "tool", tool=TOOL, run_id=run_id)
        await turn(piece)

    result = await llm.stream_chat(
        settings.model_main, [{"role": "user", "content": prompt}], on_delta=on_delta,
        temperature=temperature, reasoning_effort="low", max_completion_tokens=2048,
        max_attempts=MAX_ATTEMPTS,
    )
    await runs.add_tokens(run_id, result.tokens_in, result.tokens_out)
    text = result.text.strip()
    if not text:
        raise errors.upstream_error("顧問沒有發言", scope="council", agent=AGENT)
    if suffix:
        await turn(suffix)
        text += suffix
    await turn("", done=True)
    await _save_turn(session_id, round_, advisor, text)
    return text


def parse_verdict(text: str) -> dict | None:
    start, end = text.find("{"), text.rfind("}")
    if start == -1 or end <= start:
        return None
    try:
        data = json.loads(text[start : end + 1])
    except json.JSONDecodeError:
        return None
    if not isinstance(data, dict):
        return None
    verdict = {k: str(data.get(k) or "").strip() for k in VERDICT_KEYS}
    return verdict if all(verdict.values()) else None


def verdict_text(verdict: dict) -> str:
    return "\n".join(f"{label}：{verdict[key]}" for key, label in zip(VERDICT_KEYS, VERDICT_LABELS))


async def _chair(session_id: int, run_id: int, question: str, answers: str, review: str) -> dict:
    await runs.set_status(AGENT, "thinking", run_id=run_id)
    prompt = prompts.render("council_chair", question=question, answers=answers, review=review)
    verdict = None
    for _ in range(2):      # JSON 不合格就再試一次
        try:
            result = await llm.chat(
                settings.model_main, [{"role": "user", "content": prompt}],
                json_mode=True, temperature=0.3, reasoning_effort="low",
                max_completion_tokens=2048, max_attempts=MAX_ATTEMPTS,
            )
        except llm.InvalidJSON:
            continue
        await runs.add_tokens(run_id, result.tokens_in, result.tokens_out)
        verdict = parse_verdict(result.text)
        if verdict:
            break
    if not verdict:
        raise errors.upstream_error("主席整理不出結論", scope="council", agent=AGENT)
    text = verdict_text(verdict)
    await runs.set_status(AGENT, "tool", tool=TOOL, run_id=run_id)
    await emit("council.turn", {"session_id": session_id, "round": "chair", "advisor": "chair",
                                "text": text, "done": True})
    await _save_turn(session_id, "chair", "chair", text)
    return verdict


async def _run(session_id: int, framed: str) -> None:
    run_id = None
    try:
        run_id = await runs.start_run(AGENT)
        await runs.add_step(run_id, AGENT, "thought", f"召開長老會議：{framed.splitlines()[0][:40]}")

        # 2. 五位顧問各自回答
        answers: dict[str, str] = {}
        for advisor, label in ADVISORS:
            answers[advisor] = await _speak(
                session_id, run_id, "answer", advisor,
                prompts.render(f"council_{advisor}", question=framed), temperature=0.7,
            )
            await runs.add_step(run_id, AGENT, "thought", f"{label}發言完畢")

        # 3. 合併互評：匿名、隨機對應 A–E
        order = [a for a, _ in ADVISORS]
        random.shuffle(order)
        letters = dict(zip("ABCDE", order))
        labels = dict(ADVISORS)
        anonymous = "\n\n".join(f"【{letter}】\n{answers[a]}" for letter, a in letters.items())
        mapping = "\n\n（" + "、".join(f"{l}＝{labels[a]}" for l, a in letters.items()) + "）"
        review = await _speak(
            session_id, run_id, "review", "reviewers",
            prompts.render("council_review", question=framed, answers=anonymous),
            temperature=0.3, suffix=mapping,     # 互評講完才公布代號是誰
        )
        await runs.add_step(run_id, AGENT, "thought", "互評完畢")

        # 4. 主席整合
        named = "\n\n".join(f"【{label}】\n{answers[a]}" for a, label in ADVISORS)
        verdict = await _chair(session_id, run_id, framed, named, review)
        await db.execute(
            "UPDATE council_sessions SET verdict = %s::jsonb, status = 'done' WHERE id = %s",
            (json.dumps(verdict, ensure_ascii=False), session_id),
        )
        await emit("council.done", {"session_id": session_id, "verdict": verdict})
        await runs.add_step(run_id, AGENT, "final", "主席做出結論，會議結束")
        await runs.finish_run(run_id, "done")
        await runs.set_status(AGENT, "done", run_id=run_id)
    except Exception as exc:
        if isinstance(exc, errors.ApiError):
            code, message = exc.code, exc.message
        else:
            code, message = "UPSTREAM_ERROR", f"會議中斷：{exc}"
        try:
            await db.execute(
                "UPDATE council_sessions SET status = 'failed' WHERE id = %s", (session_id,))
            if run_id is not None:
                await runs.add_step(run_id, AGENT, "error", message)
                await runs.finish_run(run_id, "failed", error=message)
        finally:
            await errors.emit_error("council", code, message, AGENT)
            await runs.set_status(AGENT, "idle", run_id=run_id)
    finally:
        runs.lock_for(AGENT).release()


# ---------------------------------------------------------------- 讀取


async def get_session(session_id: int) -> dict:
    row = await db.fetch_one(
        "SELECT id, question, status, verdict FROM council_sessions WHERE id = %s", (session_id,))
    if row is None:
        raise errors.not_found("找不到這場會議", scope="council")
    turns = await db.fetch_all(
        "SELECT round, advisor, content FROM council_turns WHERE session_id = %s ORDER BY id",
        (session_id,),
    )
    return {"id": row["id"], "question": row["question"], "status": row["status"],
            "turns": turns, "verdict": row["verdict"]}


async def list_sessions() -> list[dict]:
    rows = await db.fetch_all(
        "SELECT id, question, status, created_at FROM council_sessions ORDER BY id DESC")
    for r in rows:
        r["created_at"] = r["created_at"].astimezone().isoformat(timespec="seconds")
    return rows


async def fail_interrupted() -> int:
    """後端啟動時呼叫：上次開到一半就關掉的會議標成 failed。"""
    return await db.execute("UPDATE council_sessions SET status = 'failed' WHERE status = 'running'")
