"""呼叫外部服務（Groq、Gemini、Google）共用的重試：指數退避，最多 3 次。"""

import asyncio
from typing import Awaitable, Callable, TypeVar

T = TypeVar("T")

MAX_ATTEMPTS = 3
BACKOFF_BASE = 1.0   # 第 n 次失敗後等待 BACKOFF_BASE * 2**(n-1) 秒；測試時會改成 0
MAX_WAIT = 60.0


async def with_retry(
    call: Callable[[], Awaitable[T]],
    *,
    retry_after: Callable[[Exception], float | None] = lambda exc: None,
    should_retry: Callable[[Exception], bool] = lambda exc: True,
    max_attempts: int | None = None,
) -> T:
    """執行 call；失敗就退避後重試，最後一次仍失敗則把例外丟出去。

    retry_after：從例外讀出對方要求的等待秒數（例如 429 的 retry-after），沒有就回 None。
    should_retry：回 False 表示重試也沒用（例如 400 請求本身有問題），直接丟出。
    """
    attempts = max_attempts or MAX_ATTEMPTS
    for attempt in range(1, attempts + 1):
        try:
            return await call()
        except Exception as exc:
            if attempt == attempts or not should_retry(exc):
                raise
            wait = BACKOFF_BASE * 2 ** (attempt - 1)
            hinted = retry_after(exc)
            if hinted is not None and BACKOFF_BASE > 0:
                wait = max(wait, hinted + 1)   # 多等一秒，避免剛好又撞到上限
            await asyncio.sleep(min(wait, MAX_WAIT))
    raise RuntimeError("unreachable")
