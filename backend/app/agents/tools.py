"""各角色的工具：給模型看的定義（OpenAI function 格式）與實際執行。"""

import json
from dataclasses import dataclass, field
from datetime import date

from app import errors
from app.services import retrieval
from app.services.retrieval import Hit

SEARCH_RESULTS = 5        # search_brain 給模型看幾段
SEARCH_TEXT_CHARS = 600   # 每段最多給幾個字（免費額度每分鐘的 token 有限）

SCHEMAS: dict[str, dict] = {
    "search_brain": {
        "type": "function",
        "function": {
            "name": "search_brain",
            "description": "搜尋使用者上傳的講義，回傳最相關的段落（附 id、文件名稱、頁碼）。"
                           "回答任何和課程內容有關的問題前都要先呼叫。",
            "parameters": {
                "type": "object",
                "properties": {
                    "query": {"type": "string", "description": "要找的內容，用關鍵詞或一句話"},
                    "subject_id": {"type": ["integer", "null"],
                                   "description": "只找這個科目；不確定就不要填"},
                },
                "required": ["query"],
            },
        },
    },
    "get_concept": {
        "type": "function",
        "function": {
            "name": "get_concept",
            "description": "查看大腦裡一個概念的說明、上層主題、相鄰概念。",
            "parameters": {
                "type": "object",
                "properties": {"concept_id": {"type": "integer"}},
                "required": ["concept_id"],
            },
        },
    },
}


SCHEMAS["make_quiz"] = {
    "type": "function",
    "function": {
        "name": "make_quiz",
        "description": "幫使用者準備一份選擇題考卷：先擬出考試範圍，等使用者到黑板確認後才會真的出題。",
        "parameters": {
            "type": "object",
            "properties": {
                "subject_id": {"type": "integer", "description": "要考的科目"},
                "instruction": {"type": "string", "description": "想考的範圍與題型，例如「第 9 章激勵理論，偏應用題」"},
                "num_questions": {"type": "integer", "description": "題數，1–20；使用者沒說就用 5"},
            },
            "required": ["subject_id", "instruction", "num_questions"],
        },
    },
}
SCHEMAS["get_wrong_book"] = {
    "type": "function",
    "function": {
        "name": "get_wrong_book",
        "description": "查看使用者的錯題本：曾經答錯的題目、她選的答案、正確答案、是否已訂正。",
        "parameters": {
            "type": "object",
            "properties": {"subject_id": {"type": ["integer", "null"],
                                          "description": "只看這個科目；不填＝全部"}},
        },
    },
}


_EVENT_SCHEMA = {
    "type": ["object", "null"],
    "description": "行程內容。時間用含時區的 ISO 8601，例如 2026-11-17T19:00:00+08:00",
    "properties": {
        "title": {"type": "string"},
        "start": {"type": "string"},
        "end": {"type": "string"},
        "description": {"type": ["string", "null"]},
    },
}
SCHEMAS["calendar_list"] = {
    "type": "function",
    "function": {
        "name": "calendar_list",
        "description": "讀取 Google 行事曆某個月的所有行程（含每個行程的 id）。",
        "parameters": {
            "type": "object",
            "properties": {"month": {"type": "string", "description": "YYYY-MM，例如 2026-11"}},
            "required": ["month"],
        },
    },
}
SCHEMAS["calendar_propose"] = {
    "type": "function",
    "function": {
        "name": "calendar_propose",
        "description": "提出一項行事曆變更（新增、修改或刪除）。只會把信投進信箱等使用者確認，"
                       "不會直接寫入行事曆。",
        "parameters": {
            "type": "object",
            "properties": {
                "action": {"type": "string", "enum": ["create", "update", "delete"]},
                "event": _EVENT_SCHEMA,
                "weekday": {"type": ["string", "null"],
                            "enum": ["一", "二", "三", "四", "五", "六", "日", None],
                            "description": "event.start 那天是星期幾（新增、改時間時必填，用來核對日期）"},
                "google_event_id": {"type": ["string", "null"],
                                    "description": "update、delete 必填：calendar_list 回傳的行程 id"},
                "reason": {"type": "string", "description": "一句話說明為什麼這樣安排，會寫在信上"},
            },
            "required": ["action", "reason"],
        },
    },
}
SCHEMAS["call_lion"] = {
    "type": "function",
    "function": {
        "name": "call_lion",
        "description": "請 Lion 幫忙準備考卷，例如配合讀書行程出一份練習題。",
        "parameters": {
            "type": "object",
            "properties": {"instruction": {
                "type": "string", "description": "要請 Lion 做什麼，寫清楚科目、範圍、題數"}},
            "required": ["instruction"],
        },
    },
}


@dataclass
class ToolOutput:
    content: str                 # 給模型看的結果
    summary: str                 # 工作日誌的一行
    hits: list[Hit] = field(default_factory=list)   # search_brain 找到的段落（之後當出處）
    approval_id: int | None = None   # 有值＝建立了一封信，工作要暫停等使用者確認


def call_summary(name: str, args: dict) -> str:
    """工具呼叫在工作日誌上的一行中文。"""
    if name == "search_brain":
        return f"查大腦：{args.get('query', '')}"
    if name == "get_concept":
        return f"查看概念 #{args.get('concept_id', '?')}"
    if name == "make_quiz":
        return f"準備出題：{args.get('instruction', '')}（{args.get('num_questions', '?')} 題）"
    if name == "get_wrong_book":
        return "翻錯題本"
    if name == "calendar_list":
        return f"看月曆：{args.get('month', '')}"
    if name == "calendar_propose":
        verb = {"create": "新增", "update": "修改", "delete": "刪除"}.get(args.get("action"), "變更")
        title = (args.get("event") or {}).get("title") if isinstance(args.get("event"), dict) else None
        return f"寫信提議{verb}行程" + (f"：{title}" if title else "")
    if name == "call_lion":
        return f"去請 Lion 幫忙：{args.get('instruction', '')}"
    return f"使用工具 {name}"


async def _search_brain(args: dict, run_id: int) -> ToolOutput:
    query = str(args.get("query") or "").strip()
    if not query:
        return ToolOutput('{"error": "query 不能是空的"}', "沒有給搜尋內容")
    subject_id = args.get("subject_id")
    subject_id = subject_id if isinstance(subject_id, int) else None
    hits = (await retrieval.search(query, subject_id))[:SEARCH_RESULTS]
    if not hits and subject_id is not None:
        # 模型可能猜錯科目：不分科目再找一次
        hits = (await retrieval.search(query, None))[:SEARCH_RESULTS]
    if not hits:
        return ToolOutput("[]", "沒有找到相關內容")
    content = json.dumps(
        [{"id": h.chunk_id, "document": h.document, "page": h.page,
          "heading": h.heading, "text": h.text[:SEARCH_TEXT_CHARS]} for h in hits],
        ensure_ascii=False,
    )
    return ToolOutput(content, f"找到 {len(hits)} 段相關內容", hits)


async def _get_concept(args: dict, run_id: int) -> ToolOutput:
    from app.routers import brain

    try:
        c = await brain.concept(int(args.get("concept_id")))
    except (TypeError, ValueError, errors.ApiError):
        return ToolOutput('{"error": "找不到這個概念"}', "找不到這個概念")
    slim = {
        "id": c["id"], "name": c["name"], "description": c["description"],
        "parent": c["parent"], "neighbors": c["neighbors"],
    }
    return ToolOutput(json.dumps(slim, ensure_ascii=False), f"讀了「{c['name']}」的內容")


async def _make_quiz(args: dict, run_id: int) -> ToolOutput:
    """建立考卷並擬好範圍（在目前這個 run 裡直接做）。真的出題要等使用者確認範圍。"""
    from app.services import quiz

    def err(message: str) -> ToolOutput:
        return ToolOutput(json.dumps({"error": message}, ensure_ascii=False), message)

    try:
        created = await quiz.create_quiz(
            args.get("subject_id"), str(args.get("instruction") or ""), args.get("num_questions"))
    except errors.ApiError as exc:
        return err(exc.message)
    try:
        scope = await quiz.run_scoping(created["id"], run_id)
    except errors.ApiError as exc:
        await quiz.fail(created["id"])
        return err(exc.message)
    content = {
        "quiz_id": created["id"], "status": "scoping",
        "proposed_scope": [s["name"] for s in scope],
        "next": "請使用者到黑板確認範圍與題數，確認後才會開始出題",
    }
    return ToolOutput(json.dumps(content, ensure_ascii=False), f"範圍擬好了，等 Dorothy 確認")


async def _get_wrong_book(args: dict, run_id: int) -> ToolOutput:
    from app.services import quiz

    subject_id = args.get("subject_id")
    book = await quiz.wrong_book(subject_id if isinstance(subject_id, int) else None)
    slim = [
        {"question_id": b["question_id"], "status": b["status"], "stem": b["stem"][:120],
         "chosen": b["last_chosen"], "answer": b["answer"]}
        for b in book[:10]
    ]
    content = {"total": len(book),
               "not_corrected": sum(b["status"] == "wrong" for b in book), "questions": slim}
    return ToolOutput(json.dumps(content, ensure_ascii=False), f"錯題本裡有 {len(book)} 題")


def _err(message: str) -> ToolOutput:
    return ToolOutput(json.dumps({"error": message}, ensure_ascii=False), message)


async def _calendar_list(args: dict, run_id: int) -> ToolOutput:
    from app.services import calendar

    try:
        events = await calendar.list_events(str(args.get("month") or ""))
    except errors.ApiError as exc:
        return _err(exc.message)
    return ToolOutput(json.dumps(events, ensure_ascii=False), f"月曆上有 {len(events)} 個行程")


async def _calendar_propose(args: dict, run_id: int) -> ToolOutput:
    """只建立信件，不寫入 Google。回傳的 approval_id 會讓迴圈暫停等確認。"""
    from app.services import calendar

    if not await calendar.is_connected():
        return _err("尚未連接 Google 行事曆")
    event = args.get("event")
    # 模型換算「下週四」這類日期常算錯：要它同時填星期幾，對不上就退回重填
    start = event.get("start") if isinstance(event, dict) else None
    if args.get("action") != "delete" and isinstance(start, str) and len(start) >= 10:
        try:
            actual = "一二三四五六日"[date.fromisoformat(start[:10]).weekday()]
        except ValueError:
            return _err("event.start 的日期格式錯誤")
        if args.get("weekday") != actual:
            return _err(f"日期和星期對不上：{start[:10]} 是星期{actual}。請查日期對照表，"
                        f"把 event 的日期和 weekday 改成一致後再提議一次")
    try:
        approval = await calendar.propose(
            str(args.get("action") or ""), event if isinstance(event, dict) else None,
            args.get("google_event_id") or None, args.get("reason"), run_id,
        )
    except errors.ApiError as exc:
        return _err(exc.message)
    return ToolOutput("", "把信投進信箱，等 Dorothy 確認", approval_id=approval["id"])


async def _call_lion(args: dict, run_id: int) -> ToolOutput:
    """建立子 run（parent_run_id 指向目前的 run），讓 Lion 用他自己的工具處理。"""
    from app import db
    from app.agents import loop, runs

    instruction = str(args.get("instruction") or "").strip()
    if not instruction:
        return _err("沒有說要請 Lion 做什麼")
    lock = runs.lock_for("lion")
    if lock.locked():
        return _err("Lion 正在忙，晚點再請他")
    await lock.acquire()
    try:
        conv = await db.fetch_one(
            "INSERT INTO conversations (agent_id, title) VALUES ('lion', %s) RETURNING id",
            (("Tin Woodman：" + instruction)[:24],),
        )
        await db.execute(
            "INSERT INTO messages (conversation_id, role, content) VALUES (%s, 'user', %s)",
            (conv["id"], f"（Tin Woodman 轉達 Dorothy 的請求）{instruction}"),
        )
        child = await runs.start_run("lion", conversation_id=conv["id"], parent_run_id=run_id)
        reply = await loop.run_child("lion", child, conv["id"])
    finally:
        lock.release()
    if reply is None:
        return _err("Lion 沒有完成")
    return ToolOutput(json.dumps({"lion_reply": reply}, ensure_ascii=False), "Lion 回覆了")


_EXECUTORS = {
    "search_brain": _search_brain, "get_concept": _get_concept,
    "make_quiz": _make_quiz, "get_wrong_book": _get_wrong_book,
    "calendar_list": _calendar_list, "calendar_propose": _calendar_propose,
    "call_lion": _call_lion,
}


async def execute(
    name: str, arguments: str, allowed: list[str], run_id: int
) -> tuple[dict, ToolOutput]:
    """執行一次工具呼叫，回傳（解析後的參數, 結果）。參數壞掉或工具不存在不會丟例外，讓模型自己修正。"""
    try:
        args = json.loads(arguments or "{}")
        if not isinstance(args, dict):
            raise ValueError
    except ValueError:
        return {}, ToolOutput('{"error": "參數不是合法的 JSON 物件"}', "工具參數格式錯誤")
    if name not in allowed or name not in _EXECUTORS:
        return args, ToolOutput('{"error": "沒有這個工具"}', f"沒有 {name} 這個工具")
    return args, await _EXECUTORS[name](args, run_id)
