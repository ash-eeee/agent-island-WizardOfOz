"""各角色的工具：給模型看的定義（OpenAI function 格式）與實際執行。"""

import json
from dataclasses import dataclass, field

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
                    "subject_id": {"type": "integer", "description": "只找這個科目；不確定就不要填"},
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


@dataclass
class ToolOutput:
    content: str                 # 給模型看的結果
    summary: str                 # 工作日誌的一行
    hits: list[Hit] = field(default_factory=list)   # search_brain 找到的段落（之後當出處）


def call_summary(name: str, args: dict) -> str:
    """工具呼叫在工作日誌上的一行中文。"""
    if name == "search_brain":
        return f"查大腦：{args.get('query', '')}"
    if name == "get_concept":
        return f"查看概念 #{args.get('concept_id', '?')}"
    return f"使用工具 {name}"


async def _search_brain(args: dict) -> ToolOutput:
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


async def _get_concept(args: dict) -> ToolOutput:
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


_EXECUTORS = {"search_brain": _search_brain, "get_concept": _get_concept}


async def execute(name: str, arguments: str, allowed: list[str]) -> tuple[dict, ToolOutput]:
    """執行一次工具呼叫，回傳（解析後的參數, 結果）。參數壞掉或工具不存在不會丟例外，讓模型自己修正。"""
    try:
        args = json.loads(arguments or "{}")
        if not isinstance(args, dict):
            raise ValueError
    except ValueError:
        return {}, ToolOutput('{"error": "參數不是合法的 JSON 物件"}', "工具參數格式錯誤")
    if name not in allowed or name not in _EXECUTORS:
        return args, ToolOutput('{"error": "沒有這個工具"}', f"沒有 {name} 這個工具")
    return args, await _EXECUTORS[name](args)
