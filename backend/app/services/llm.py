"""AISuite 包裝：呼叫 Groq、重試、token 計數。

AISuite 的 Groq provider 會把所有例外包成 LLMError（只剩字串），
所以要沿著 __cause__ / __context__ 找回原本的 groq 例外才能判斷是不是 429。
"""

from dataclasses import dataclass
from typing import Any

import aisuite

from app import errors
from app.config import settings
from app.services.retry import with_retry


@dataclass
class LLMResult:
    text: str
    tokens_in: int
    tokens_out: int
    message: Any  # 原始的 message 物件（之後 agent 迴圈要讀 tool_calls）


class InvalidJSON(Exception):
    """JSON 模式下，Groq 判定模型輸出不是合法 JSON（HTTP 400 json_validate_failed）。"""


_client: aisuite.Client | None = None


def _get_client() -> aisuite.Client:
    global _client
    if _client is None:
        if not settings.groq_api_key:
            raise errors.upstream_error("尚未設定 GROQ_API_KEY", scope="llm")
        _client = aisuite.Client({"groq": {"api_key": settings.groq_api_key}})
    return _client


def _root_causes(exc: BaseException):
    seen = set()
    while exc is not None and id(exc) not in seen:
        seen.add(id(exc))
        yield exc
        exc = exc.__cause__ or exc.__context__


def _status_code(exc: BaseException) -> int | None:
    for e in _root_causes(exc):
        code = getattr(e, "status_code", None)
        if isinstance(code, int):
            return code
    return None


def _retry_after(exc: Exception) -> float | None:
    """Groq 回 429 時會附 retry-after（秒）。"""
    for e in _root_causes(exc):
        response = getattr(e, "response", None)
        headers = getattr(response, "headers", None)
        if headers is not None:
            try:
                return float(headers.get("retry-after"))
            except (TypeError, ValueError):
                return None
    return None


def _to_api_error(exc: Exception) -> errors.ApiError:
    """Groq 的失敗轉成統一錯誤，訊息寫成使用者看得懂的話。"""
    code = _status_code(exc)
    if code == 429:
        return errors.rate_limited("Groq 額度暫時用完，稍後再試", scope="llm")
    if code in (401, 403):
        return errors.upstream_error("Groq 金鑰無效或沒有權限，請檢查 GROQ_API_KEY", scope="llm")
    if code is None:
        # 沒有 HTTP 狀態碼：真的連不上，或是串流途中 Groq 回報的錯誤（要把原因留下來）
        kinds = " ".join(type(e).__name__ for e in _root_causes(exc))
        if "Connection" in kinds or "Timeout" in kinds:
            return errors.upstream_error("連不上 Groq，請檢查網路", scope="llm")
        return errors.upstream_error(f"Groq 呼叫失敗：{exc}", scope="llm")
    return errors.upstream_error(f"Groq 呼叫失敗（{code}）：{exc}", scope="llm")


def _should_retry(exc: Exception) -> bool:
    """429、5xx、連線問題才重試；其他 4xx 是請求本身有問題，重試也沒用。"""
    code = _status_code(exc)
    return code is None or code == 429 or code >= 500


async def chat(
    model: str,
    messages: list[dict],
    *,
    json_mode: bool = False,
    temperature: float = 0.2,
    max_attempts: int | None = None,
    **kwargs: Any,
) -> LLMResult:
    """呼叫一次模型（不串流）。失敗會自動重試，最後仍失敗丟 ApiError（429 或 502）。"""
    client = _get_client()
    if json_mode:
        kwargs["response_format"] = {"type": "json_object"}

    async def call():
        return await client.chat.completions.acreate(
            model=model, messages=messages, temperature=temperature, **kwargs
        )

    try:
        response = await with_retry(
            call, retry_after=_retry_after, should_retry=_should_retry,
            max_attempts=max_attempts,
        )
    except errors.ApiError:
        raise
    except Exception as exc:
        if "json_validate_failed" in str(exc):
            raise InvalidJSON(str(exc)) from exc
        raise _to_api_error(exc) from exc

    message = response.choices[0].message
    usage = getattr(response, "usage", None)
    return LLMResult(
        text=message.content or "",
        tokens_in=getattr(usage, "prompt_tokens", 0) or 0,
        tokens_out=getattr(usage, "completion_tokens", 0) or 0,
        message=message,
    )


# ---------------------------------------------------------------- 串流
# AISuite 的 Groq provider 沒有實作串流，所以需要逐字輸出時直接用 groq 官方套件。
# agent 迴圈的每一次模型呼叫都可能是最後的回答，所以迴圈裡都走這一條。


@dataclass
class ToolCall:
    id: str
    name: str
    arguments: str  # JSON 字串


@dataclass
class StreamResult:
    text: str
    tool_calls: list[ToolCall]
    tokens_in: int
    tokens_out: int


_stream_client = None


def _get_stream_client():
    global _stream_client
    if _stream_client is None:
        if not settings.groq_api_key:
            raise errors.upstream_error("尚未設定 GROQ_API_KEY", scope="llm")
        from groq import AsyncGroq

        _stream_client = AsyncGroq(api_key=settings.groq_api_key, max_retries=0)
    return _stream_client


async def stream_chat(
    model: str,
    messages: list[dict],
    *,
    tools: list[dict] | None = None,
    on_delta=None,
    max_attempts: int | None = None,
    **kwargs: Any,
) -> StreamResult:
    """串流呼叫模型。文字片段一到就 await on_delta(片段)；工具呼叫會累積起來一起回傳。

    還沒送出任何文字前失敗會自動重試；已經開始輸出就不重試（不然前端會看到重複的字）。
    """
    client = _get_stream_client()
    model_id = model.split(":", 1)[1] if model.startswith("groq:") else model
    if tools:
        kwargs["tools"] = tools
    emitted = False

    async def call() -> StreamResult:
        nonlocal emitted
        stream = await client.chat.completions.create(
            model=model_id, messages=messages, stream=True, **kwargs
        )
        parts: list[str] = []
        calls: dict[int, ToolCall] = {}
        tokens_in = tokens_out = 0
        async for chunk in stream:
            usage = getattr(chunk, "usage", None) or getattr(
                getattr(chunk, "x_groq", None), "usage", None
            )
            if usage is not None:
                tokens_in = getattr(usage, "prompt_tokens", 0) or 0
                tokens_out = getattr(usage, "completion_tokens", 0) or 0
            if not chunk.choices:
                continue
            delta = chunk.choices[0].delta
            for tc in getattr(delta, "tool_calls", None) or []:
                call_ = calls.setdefault(tc.index, ToolCall("", "", ""))
                if tc.id:
                    call_.id = tc.id
                if tc.function and tc.function.name:
                    call_.name = tc.function.name
                if tc.function and tc.function.arguments:
                    call_.arguments += tc.function.arguments
            if getattr(delta, "content", None):
                parts.append(delta.content)
                emitted = True
                if on_delta is not None:
                    await on_delta(delta.content)
        return StreamResult(
            "".join(parts), [calls[i] for i in sorted(calls)], tokens_in, tokens_out
        )

    try:
        return await with_retry(
            call,
            retry_after=_retry_after,
            should_retry=lambda exc: not emitted and _should_retry(exc),
            max_attempts=max_attempts,
        )
    except errors.ApiError:
        raise
    except Exception as exc:
        raise _to_api_error(exc) from exc
