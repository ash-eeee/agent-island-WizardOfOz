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
            call, retry_after=_retry_after, should_retry=_should_retry
        )
    except errors.ApiError:
        raise
    except Exception as exc:
        if _status_code(exc) == 429:
            raise errors.rate_limited("Groq 額度暫時用完，稍後再試", scope="llm") from exc
        if "json_validate_failed" in str(exc):
            raise InvalidJSON(str(exc)) from exc
        raise errors.upstream_error(f"Groq 呼叫失敗：{exc}", scope="llm") from exc

    message = response.choices[0].message
    usage = getattr(response, "usage", None)
    return LLMResult(
        text=message.content or "",
        tokens_in=getattr(usage, "prompt_tokens", 0) or 0,
        tokens_out=getattr(usage, "completion_tokens", 0) or 0,
        message=message,
    )
