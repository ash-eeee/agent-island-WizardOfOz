"""出題（Lion）：scoping → 確認範圍 → generating → ready → 交卷 → graded。

只有選擇題（A–D）。批改是直接比對答案，不呼叫 AI。
"""

import asyncio
import json
import re
from dataclasses import dataclass

from app import db, errors, prompts
from app.agents import runs
from app.config import settings
from app.events import emit
from app.services import llm, retrieval
from app.services.extraction import normalize_name

AGENT = "lion"
MIN_QUESTIONS, MAX_QUESTIONS = 1, 20
MAX_CANDIDATES = 30          # scoping 時給模型挑的候選概念數
MAX_SCOPE = 12
BATCH_SIZE = 5               # 一次呼叫出幾題（免費額度每分鐘的 token 有限）
PASSAGES_PER_BATCH = 4
PASSAGE_CHARS = 600
LETTERS = ("A", "B", "C", "D")


def check_num_questions(n: int) -> int:
    if not isinstance(n, int) or not MIN_QUESTIONS <= n <= MAX_QUESTIONS:
        raise errors.bad_request(
            f"題數要在 {MIN_QUESTIONS} 到 {MAX_QUESTIONS} 之間", scope="quiz")
    return n


async def _update(quiz_id: int, status: str, **extra) -> None:
    await db.execute("UPDATE quizzes SET status = %s WHERE id = %s", (status, quiz_id))
    await emit("quiz.update", {"quiz_id": quiz_id, "status": status, **extra})


async def get_scope(quiz_id: int) -> list[dict]:
    rows = await db.fetch_all(
        """SELECT c.id AS concept_id, c.name
           FROM quiz_scope s JOIN concepts c ON c.id = s.concept_id
           WHERE s.quiz_id = %s ORDER BY c.id""",
        (quiz_id,),
    )
    return [{**r, "checked": True} for r in rows]


# ---------------------------------------------------------------- 1. scoping


async def create_quiz(subject_id: int, instruction: str, num_questions: int) -> dict:
    check_num_questions(num_questions)
    if not await db.fetch_one("SELECT 1 AS x FROM subjects WHERE id = %s", (subject_id,)):
        raise errors.not_found("找不到這個科目", scope="quiz")
    return await db.fetch_one(
        """INSERT INTO quizzes (subject_id, instruction, num_questions)
           VALUES (%s, %s, %s) RETURNING id, status""",
        (subject_id, (instruction or "").strip(), num_questions),
    )


async def _candidates(subject_id: int, instruction: str) -> list[dict]:
    """候選概念：和指令相關的段落提到的概念優先，不夠再補這一科最常被提到的。"""
    ids: list[int] = []
    if instruction:
        ids += await retrieval.match_concepts(instruction, subject_id)
        hits = await retrieval.search(instruction, subject_id)
        if hits:
            rows = await db.fetch_all(
                """SELECT m.concept_id, COUNT(*) AS n FROM concept_mentions m
                   WHERE m.chunk_id = ANY(%s) GROUP BY m.concept_id ORDER BY n DESC, m.concept_id""",
                ([h.chunk_id for h in hits],),
            )
            ids += [r["concept_id"] for r in rows]
    top = await db.fetch_all(
        """SELECT c.id FROM concepts c
           WHERE c.subject_id = %s
           ORDER BY (SELECT COUNT(*) FROM concept_mentions m WHERE m.concept_id = c.id) DESC, c.id
           LIMIT %s""",
        (subject_id, MAX_CANDIDATES),
    )
    ids += [r["id"] for r in top]
    ordered = list(dict.fromkeys(ids))[:MAX_CANDIDATES]
    if not ordered:
        return []
    rows = await db.fetch_all(
        """SELECT c.id, c.name, c.description FROM concepts c
           WHERE c.id = ANY(%s)
             AND EXISTS (SELECT 1 FROM concept_mentions m WHERE m.concept_id = c.id)""",
        (ordered,),
    )
    by_id = {r["id"]: r for r in rows}
    return [by_id[i] for i in ordered if i in by_id]   # 沒有段落提到的概念出不了題，不列


async def run_scoping(quiz_id: int, run_id: int) -> list[dict]:
    """提出考試範圍，存進 quiz_scope，送出 quiz.update（status 仍為 scoping）。"""
    quiz = await db.fetch_one(
        """SELECT q.id, q.subject_id, q.instruction, q.num_questions, s.name AS subject
           FROM quizzes q JOIN subjects s ON s.id = q.subject_id WHERE q.id = %s""",
        (quiz_id,),
    )
    await runs.set_status(AGENT, "tool", tool="search_brain", run_id=run_id)
    await runs.add_step(run_id, AGENT, "tool_call",
                        f"查大腦：{quiz['subject']} {quiz['instruction'] or '全部範圍'}",
                        tool="search_brain")
    candidates = await _candidates(quiz["subject_id"], quiz["instruction"])
    if not candidates:
        raise errors.conflict("這一科還沒有可以出題的講義，請先上傳", scope="quiz", agent=AGENT)

    await runs.set_status(AGENT, "thinking", run_id=run_id)
    prompt = prompts.render(
        "quiz_scope",
        subject=quiz["subject"],
        instruction=quiz["instruction"] or "（沒有指定，考這一科的重點）",
        num_questions=str(quiz["num_questions"]),
        candidates="\n".join(
            f"- id {c['id']}：{c['name']}" + (f"（{c['description']}）" if c["description"] else "")
            for c in candidates
        ),
    )
    chosen: list[int] = []
    try:
        result = await llm.chat(
            settings.model_main, [{"role": "user", "content": prompt}],
            json_mode=True, temperature=0, reasoning_effort="low", max_completion_tokens=2048,
        )
        await runs.add_tokens(run_id, result.tokens_in, result.tokens_out)
        data = _loose_json(result.text) or {}
        valid = {c["id"] for c in candidates}
        chosen = [i for i in data.get("concept_ids") or [] if isinstance(i, int) and i in valid]
    except llm.InvalidJSON:
        pass
    if not chosen:   # 模型沒挑出來：用最相關的幾個候選
        chosen = [c["id"] for c in candidates[: max(3, quiz["num_questions"])]]
    chosen = list(dict.fromkeys(chosen))[:MAX_SCOPE]

    await _save_scope(quiz_id, chosen)
    scope = await get_scope(quiz_id)
    await runs.add_step(run_id, AGENT, "tool_result",
                        "擬好範圍：" + "、".join(s["name"] for s in scope))
    await emit("quiz.update", {"quiz_id": quiz_id, "status": "scoping", "proposed_scope": scope})
    return scope


def _loose_json(text: str) -> dict | None:
    start, end = text.find("{"), text.rfind("}")
    if start == -1 or end <= start:
        return None
    try:
        data = json.loads(text[start : end + 1])
    except json.JSONDecodeError:
        return None
    return data if isinstance(data, dict) else None


async def _save_scope(quiz_id: int, concept_ids: list[int]) -> None:
    await db.execute("DELETE FROM quiz_scope WHERE quiz_id = %s", (quiz_id,))
    for cid in concept_ids:
        await db.execute(
            "INSERT INTO quiz_scope (quiz_id, concept_id) VALUES (%s, %s) ON CONFLICT DO NOTHING",
            (quiz_id, cid),
        )


# ---------------------------------------------------------------- 2. 確認範圍


async def confirm_scope(quiz_id: int, concept_ids: list[int], num_questions: int) -> None:
    """使用者確認範圍與題數 → status 變成 generating。之後由呼叫端在背景跑 run_generating。"""
    check_num_questions(num_questions)
    quiz = await db.fetch_one(
        "SELECT id, subject_id, status FROM quizzes WHERE id = %s", (quiz_id,))
    if quiz is None:
        raise errors.not_found("找不到這份考卷", scope="quiz")
    if quiz["status"] != "scoping" or not await get_scope(quiz_id):
        raise errors.conflict("這份考卷現在不能確認範圍", scope="quiz")
    ids = list(dict.fromkeys(concept_ids))
    if not ids:
        raise errors.bad_request("至少要勾一個概念", scope="quiz")
    ok = await db.fetch_all(
        "SELECT id FROM concepts WHERE id = ANY(%s) AND subject_id = %s",
        (ids, quiz["subject_id"]),
    )
    if len(ok) != len(ids):
        raise errors.bad_request("範圍裡有不屬於這一科的概念", scope="quiz")
    await _save_scope(quiz_id, ids)
    await db.execute(
        "UPDATE quizzes SET num_questions = %s WHERE id = %s", (num_questions, quiz_id))
    await _update(quiz_id, "generating")


# ---------------------------------------------------------------- 3. generating


@dataclass
class ParsedQuestion:
    stem: str
    options: dict[str, str]
    answer: str
    explanation: str
    source_line: str = ""
    chunk_id: int | None = None
    concept: str = ""


_Q_SPLIT = re.compile(r"^#{1,3}\s*第\s*\d+\s*題\s*$", re.MULTILINE)
_OPTION = re.compile(r"^[(（]([A-D])[)）]\s*(.+)$")
_FIELD = re.compile(r"^(答案|解析|出處|段落|考的概念)\s*[:：]\s*(.*)$")


def parse_questions(text: str) -> list[ParsedQuestion]:
    """把模型照模板寫的考卷解析成題目；格式不完整的題目直接丟掉。"""
    questions: list[ParsedQuestion] = []
    for block in _Q_SPLIT.split(text)[1:]:
        stem: list[str] = []
        options: dict[str, str] = {}
        fields: dict[str, str] = {}
        current: str | None = None      # 目前在哪個欄位（解析可能有好幾行）
        for raw in block.strip().splitlines():
            line = raw.strip()
            if not line:
                continue
            if (m := _FIELD.match(line)):
                current = m.group(1)
                fields[current] = m.group(2).strip()
            elif current is None and (m := _OPTION.match(line)):
                options[m.group(1)] = m.group(2).strip()
            elif current is None and not options:
                stem.append(line)
            elif current is not None:
                fields[current] += "\n" + line
        answer = fields.get("答案", "").strip().strip("()（）")[:1].upper()
        if not stem or set(options) != set(LETTERS) or answer not in LETTERS:
            continue
        digits = re.search(r"\d+", fields.get("段落", ""))
        questions.append(ParsedQuestion(
            stem="\n".join(stem), options={k: options[k] for k in LETTERS}, answer=answer,
            explanation=fields.get("解析", "").strip(),
            source_line=fields.get("出處", "").strip(),
            chunk_id=int(digits.group()) if digits else None,
            concept=fields.get("考的概念", "").strip(),
        ))
    return questions


async def _passages(quiz_id: int) -> list[dict]:
    """範圍內的概念出現過的段落，提到越多範圍內概念的排越前面。"""
    return await db.fetch_all(
        """SELECT ch.id, d.filename, ch.page, ch.heading, ch.text, COUNT(*) AS n
           FROM quiz_scope s
           JOIN concept_mentions m ON m.concept_id = s.concept_id
           JOIN chunks ch ON ch.id = m.chunk_id
           JOIN documents d ON d.id = ch.document_id
           WHERE s.quiz_id = %s
           GROUP BY ch.id, d.filename, ch.page, ch.heading, ch.text
           ORDER BY n DESC, ch.id""",
        (quiz_id,),
    )


def _resolve_source(q: ParsedQuestion, passages: list[dict]) -> int | None:
    """題目的出處段落：優先用「段落」那一行的 id，沒有就用文件名稱＋頁碼對。"""
    by_id = {p["id"]: p for p in passages}
    if q.chunk_id in by_id:
        return q.chunk_id
    page = re.search(r"第\s*(\d+)\s*頁", q.source_line)
    for p in passages:
        if p["filename"] in q.source_line and (
            page is None or p["page"] == int(page.group(1))
        ):
            return p["id"]
    return passages[0]["id"] if passages else None


async def _generate_batch(
    quiz: dict, scope: list[dict], passages: list[dict],
    count: int, start: int, existing: list[str], run_id: int,
) -> list[ParsedQuestion]:
    avoid = ""
    if existing:
        avoid = "下面這些已經出過了，不要重複：" + "；".join(s[:40] for s in existing)
    prompt = prompts.render(
        "quiz_generate",
        count=str(count), start=str(start), subject=quiz["subject"],
        instruction=quiz["instruction"] or "（沒有特別要求）",
        concepts="、".join(s["name"] for s in scope),
        avoid=avoid,
        template=prompts.load("quiz_template").strip(),
        passages="\n\n".join(
            f"[段落 id {p['id']}] {p['filename']}"
            + (f" 第 {p['page']} 頁" if p["page"] is not None else "")
            + (f"｜{p['heading']}" if p["heading"] else "")
            + f"\n{p['text'][:PASSAGE_CHARS]}"
            for p in passages
        ),
    )
    result = await llm.chat(
        settings.model_main, [{"role": "user", "content": prompt}],
        temperature=0.4, reasoning_effort="low", max_completion_tokens=4096,
    )
    await runs.add_tokens(run_id, result.tokens_in, result.tokens_out)
    return parse_questions(result.text)[:count]


async def run_generating(quiz_id: int, run_id: int) -> int:
    """依模板出題，存進 questions / quiz_items，status 變成 ready。回傳實際出了幾題。"""
    quiz = await db.fetch_one(
        """SELECT q.id, q.subject_id, q.instruction, q.num_questions, s.name AS subject
           FROM quizzes q JOIN subjects s ON s.id = q.subject_id WHERE q.id = %s""",
        (quiz_id,),
    )
    scope = await get_scope(quiz_id)
    passages = await _passages(quiz_id)
    if not passages:
        raise errors.conflict("範圍內的概念沒有對應的講義段落", scope="quiz", agent=AGENT)
    concept_ids = {normalize_name(s["name"]): s["concept_id"] for s in scope}

    await runs.set_status(AGENT, "thinking", run_id=run_id)
    await runs.add_step(run_id, AGENT, "thought", "想想要出哪些概念")
    await runs.set_status(AGENT, "tool", tool="make_quiz", run_id=run_id)
    await runs.add_step(run_id, AGENT, "tool_call",
                        f"在黑板上寫字：出 {quiz['num_questions']} 題", tool="make_quiz")

    wanted = quiz["num_questions"]
    made: list[tuple[ParsedQuestion, int | None]] = []
    batch_no = 0
    # 每批換一組段落；格式壞掉的題目會被丟掉，所以多給一次補題的機會
    max_batches = -(-wanted // BATCH_SIZE) + 1
    while len(made) < wanted and batch_no < max_batches:
        offset = (batch_no * PASSAGES_PER_BATCH) % len(passages)
        batch_passages = (passages[offset:] + passages[:offset])[:PASSAGES_PER_BATCH]
        count = min(BATCH_SIZE, wanted - len(made))
        parsed = await _generate_batch(
            quiz, scope, batch_passages, count, len(made) + 1,
            [q.stem for q, _ in made], run_id,
        )
        seen = {normalize_name(q.stem) for q, _ in made}
        for q in parsed:
            if normalize_name(q.stem) not in seen:
                seen.add(normalize_name(q.stem))
                made.append((q, _resolve_source(q, batch_passages)))
        batch_no += 1
    made = made[:wanted]
    if not made:
        raise errors.upstream_error("Lion 出不出題目，請再試一次", scope="quiz", agent=AGENT)

    for position, (q, chunk_id) in enumerate(made, start=1):
        row = await db.fetch_one(
            """INSERT INTO questions (origin_quiz_id, stem, options, answer, explanation,
                                      source_chunk_id)
               VALUES (%s, %s, %s::jsonb, %s, %s, %s) RETURNING id""",
            (quiz_id, q.stem, json.dumps(q.options, ensure_ascii=False), q.answer,
             q.explanation or None, chunk_id),
        )
        await db.execute(
            "INSERT INTO quiz_items (quiz_id, question_id, position) VALUES (%s, %s, %s)",
            (quiz_id, row["id"], position),
        )
        cid = concept_ids.get(normalize_name(q.concept))
        if cid is not None:
            await db.execute(
                "INSERT INTO question_concepts (question_id, concept_id) VALUES (%s, %s)",
                (row["id"], cid),
            )
    await db.execute(
        "UPDATE quizzes SET num_questions = %s WHERE id = %s", (len(made), quiz_id))
    await runs.add_step(run_id, AGENT, "tool_result", f"考卷出好了，共 {len(made)} 題",
                        tool="make_quiz")
    await _update(quiz_id, "ready")
    return len(made)


async def fail(quiz_id: int) -> None:
    await _update(quiz_id, "failed")


_tasks: set[asyncio.Task] = set()


def start_background(quiz_id: int, stage) -> None:
    """在背景跑 run_scoping 或 run_generating。呼叫前必須已經拿到 Lion 的鎖；跑完會釋放。"""
    task = asyncio.create_task(_background(quiz_id, stage))
    _tasks.add(task)
    task.add_done_callback(_tasks.discard)


async def _background(quiz_id: int, stage) -> None:
    run_id = None
    try:
        run_id = await runs.start_run(AGENT)
        await stage(quiz_id, run_id)
        await runs.finish_run(run_id, "done")
        await runs.set_status(AGENT, "done", run_id=run_id)
    except Exception as exc:
        code, message = errors.describe(exc, "出題")
        try:
            await fail(quiz_id)
            if run_id is not None:
                await runs.add_step(run_id, AGENT, "error", message)
                await runs.finish_run(run_id, "failed", error=message)
        finally:
            await errors.emit_error("quiz", code, message, AGENT)
            await runs.set_status(AGENT, "idle", run_id=run_id)
    finally:
        runs.lock_for(AGENT).release()


# ---------------------------------------------------------------- 4. 讀取、交卷


def _source(row: dict) -> dict | None:
    if row.get("source_chunk_id") is None:
        return None
    return {"chunk_id": row["source_chunk_id"], "document": row["document"], "page": row["page"]}


_QUESTION_SQL = """
    SELECT q.id, i.position, q.stem, q.options, q.answer, q.explanation,
           q.source_chunk_id, d.filename AS document, ch.page
    FROM quiz_items i
    JOIN questions q ON q.id = i.question_id
    LEFT JOIN chunks ch ON ch.id = q.source_chunk_id
    LEFT JOIN documents d ON d.id = ch.document_id
    WHERE i.quiz_id = %s ORDER BY i.position
"""


async def _results(quiz_id: int) -> list[dict]:
    questions = await db.fetch_all(_QUESTION_SQL, (quiz_id,))
    attempts = {
        a["question_id"]: a for a in await db.fetch_all(
            "SELECT question_id, chosen, is_correct FROM attempts WHERE quiz_id = %s",
            (quiz_id,))
    }
    return [
        {
            "question_id": q["id"],
            "chosen": attempts.get(q["id"], {}).get("chosen"),
            "answer": q["answer"],
            "is_correct": attempts.get(q["id"], {}).get("is_correct", False),
            "explanation": q["explanation"],
            "source": _source(q),
        }
        for q in questions
    ]


async def get_quiz(quiz_id: int) -> dict:
    quiz = await db.fetch_one(
        "SELECT id, subject_id, kind, status, num_questions, score FROM quizzes WHERE id = %s",
        (quiz_id,),
    )
    if quiz is None:
        raise errors.not_found("找不到這份考卷", scope="quiz")
    out = {k: quiz[k] for k in ("id", "subject_id", "kind", "status", "num_questions")}
    if quiz["status"] == "scoping":
        out["proposed_scope"] = await get_scope(quiz_id) or None   # 還在想範圍時是 null
    elif quiz["status"] in ("ready", "graded"):
        # 題目：不含答案、不含解析
        out["questions"] = [
            {"id": q["id"], "position": q["position"], "stem": q["stem"], "options": q["options"]}
            for q in await db.fetch_all(_QUESTION_SQL, (quiz_id,))
        ]
        if quiz["status"] == "graded":
            out["score"] = quiz["score"]
            out["results"] = await _results(quiz_id)
    return out


async def submit(quiz_id: int, answers: dict[str, str]) -> dict:
    """整份交卷。沒作答的題目算錯。直接比對答案，不呼叫 AI。"""
    quiz = await db.fetch_one("SELECT id, status FROM quizzes WHERE id = %s", (quiz_id,))
    if quiz is None:
        raise errors.not_found("找不到這份考卷", scope="quiz")
    if quiz["status"] != "ready":
        raise errors.conflict(
            "這份考卷已經交過了" if quiz["status"] == "graded" else "這份考卷還不能交卷",
            scope="quiz")
    questions = await db.fetch_all(_QUESTION_SQL, (quiz_id,))
    correct = 0
    for q in questions:
        chosen = answers.get(str(q["id"]))
        chosen = chosen.strip().upper() if isinstance(chosen, str) else None
        if chosen not in LETTERS:
            chosen = None
        is_correct = chosen == q["answer"]
        correct += is_correct
        await db.execute(
            """INSERT INTO attempts (quiz_id, question_id, chosen, is_correct)
               VALUES (%s, %s, %s, %s)""",
            (quiz_id, q["id"], chosen, is_correct),
        )
    total = len(questions)
    # 答對題數 ÷ 總題數 × 100，四捨五入（不用 round()，它是四捨六入五成雙）
    score = (correct * 200 + total) // (2 * total) if total else 0
    await db.execute(
        "UPDATE quizzes SET score = %s, submitted_at = now() WHERE id = %s", (score, quiz_id))
    await _update(quiz_id, "graded")
    # 批改不呼叫 AI，但 Lion 還是記一筆日誌、頭上冒「!」（他正在忙別的事就不打斷）
    run_id = await runs.start_run(AGENT)
    await runs.add_step(run_id, AGENT, "final", f"批改完成：{score} 分（{correct} / {total}）")
    await runs.finish_run(run_id, "done")
    if not runs.lock_for(AGENT).locked():
        await runs.set_status(AGENT, "done", run_id=run_id)
    return {"id": quiz_id, "status": "graded", "score": score, "results": await _results(quiz_id)}


async def list_quizzes(subject_id: int | None) -> list[dict]:
    rows = await db.fetch_all(
        """SELECT id, kind, status, score, num_questions, created_at FROM quizzes
           WHERE (%(sid)s::int IS NULL OR subject_id = %(sid)s) ORDER BY id DESC""",
        {"sid": subject_id},
    )
    for r in rows:
        r["created_at"] = r["created_at"].astimezone().isoformat(timespec="seconds")
    return rows


# ---------------------------------------------------------------- 5. 錯題本


async def wrong_book(subject_id: int | None) -> list[dict]:
    rows = await db.fetch_all(
        """SELECT w.question_id, w.subject_id, w.status, q.stem, q.options, q.answer,
                  q.explanation, w.first_wrong_at,
                  q.source_chunk_id, d.filename AS document, ch.page,
                  (SELECT a.chosen FROM attempts a
                   WHERE a.question_id = w.question_id AND NOT a.is_correct
                   ORDER BY a.answered_at DESC, a.id DESC LIMIT 1) AS last_chosen
           FROM wrong_book w
           JOIN questions q ON q.id = w.question_id
           LEFT JOIN chunks ch ON ch.id = q.source_chunk_id
           LEFT JOIN documents d ON d.id = ch.document_id
           WHERE (%(sid)s::int IS NULL OR w.subject_id = %(sid)s)
           ORDER BY w.first_wrong_at, w.question_id""",
        {"sid": subject_id},
    )
    return [
        {
            "question_id": r["question_id"], "subject_id": r["subject_id"], "status": r["status"],
            "stem": r["stem"], "options": r["options"], "last_chosen": r["last_chosen"],
            "answer": r["answer"], "explanation": r["explanation"], "source": _source(r),
            "first_wrong_at": r["first_wrong_at"].astimezone().isoformat(timespec="seconds"),
        }
        for r in rows
    ]


async def create_retry(subject_id: int, question_ids: list[int] | None) -> dict:
    """錯題重做：用原題、不改寫，直接是 ready 的考卷。"""
    if not await db.fetch_one("SELECT 1 AS x FROM subjects WHERE id = %s", (subject_id,)):
        raise errors.not_found("找不到這個科目", scope="quiz")
    book = await db.fetch_all(
        """SELECT question_id, status FROM wrong_book WHERE subject_id = %s
           ORDER BY first_wrong_at, question_id""",
        (subject_id,),
    )
    if question_ids is None:
        ids = [b["question_id"] for b in book if b["status"] == "wrong"]
        if not ids:
            raise errors.conflict("這一科沒有還沒訂正的錯題", scope="quiz")
    else:
        ids = list(dict.fromkeys(question_ids))
        in_book = {b["question_id"] for b in book}
        if not ids or any(i not in in_book for i in ids):
            raise errors.bad_request("有題目不在這一科的錯題本裡", scope="quiz")
    quiz = await db.fetch_one(
        """INSERT INTO quizzes (subject_id, kind, num_questions, status)
           VALUES (%s, 'retry', %s, 'ready') RETURNING id, kind, status""",
        (subject_id, len(ids)),
    )
    for position, qid in enumerate(ids, start=1):
        await db.execute(
            "INSERT INTO quiz_items (quiz_id, question_id, position) VALUES (%s, %s, %s)",
            (quiz["id"], qid, position),
        )
    return quiz
