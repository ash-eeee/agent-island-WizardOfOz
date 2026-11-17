"""統一錯誤格式，並同時送出 WebSocket error 事件。

回應格式：{ "error": { "code": "...", "message": "..." } }
"""

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from starlette.exceptions import HTTPException as StarletteHTTPException

from app.events import emit


class ApiError(Exception):
    """所有 API 錯誤都丟這個。scope 是出錯的功能範圍，會放進 error 事件。"""

    def __init__(
        self,
        status: int,
        code: str,
        message: str,
        *,
        scope: str = "api",
        agent: str | None = None,
    ) -> None:
        super().__init__(message)
        self.status = status
        self.code = code
        self.message = message
        self.scope = scope
        self.agent = agent


def bad_request(message: str, **kw) -> ApiError:
    return ApiError(400, "BAD_REQUEST", message, **kw)


def not_found(message: str = "找不到資料", **kw) -> ApiError:
    return ApiError(404, "NOT_FOUND", message, **kw)


def conflict(message: str, **kw) -> ApiError:
    return ApiError(409, "CONFLICT", message, **kw)


def agent_busy(agent: str) -> ApiError:
    return ApiError(409, "AGENT_BUSY", "該角色正在工作", scope="agent", agent=agent)


def rate_limited(message: str, **kw) -> ApiError:
    return ApiError(429, "RATE_LIMITED", message, **kw)


def upstream_error(message: str, **kw) -> ApiError:
    return ApiError(502, "UPSTREAM_ERROR", message, **kw)


def internal_error(message: str = "系統出了點問題，請稍後再試", **kw) -> ApiError:
    return ApiError(500, "INTERNAL_ERROR", message, **kw)


def describe(exc: BaseException, what: str = "處理") -> tuple[str, str]:
    """把任何例外轉成（code, 給使用者看的訊息）。背景工作失敗時用。

    - ApiError：照它自己的 code 與訊息
    - 資料庫連不上：INTERNAL_ERROR
    - 其他（多半是程式的問題）：INTERNAL_ERROR，訊息附上原因方便除錯
    """
    if isinstance(exc, ApiError):
        return exc.code, exc.message
    if is_db_error(exc):
        return "INTERNAL_ERROR", "資料庫連不上，請確認 PostgreSQL 有啟動"
    return "INTERNAL_ERROR", f"{what}失敗：{exc}"


def is_db_error(exc: BaseException) -> bool:
    import psycopg
    import psycopg_pool

    return isinstance(exc, (psycopg.OperationalError, psycopg_pool.PoolTimeout))


def error_body(code: str, message: str) -> dict:
    return {"error": {"code": code, "message": message}}


async def emit_error(
    scope: str, code: str, message: str, agent: str | None = None
) -> None:
    """送出 error 事件。背景工作（沒有 HTTP 回應可回）出錯時也呼叫這個。"""
    data = {"scope": scope, "code": code, "message": message}
    if agent is not None:
        data["agent"] = agent
    await emit("error", data)


_STATUS_CODES = {400: "BAD_REQUEST", 404: "NOT_FOUND", 409: "CONFLICT",
                 429: "RATE_LIMITED", 500: "INTERNAL_ERROR", 502: "UPSTREAM_ERROR"}


def register_error_handlers(app: FastAPI) -> None:
    @app.exception_handler(ApiError)
    async def _api_error(request: Request, exc: ApiError) -> JSONResponse:
        # 角色正在忙不算出錯：前端只在對話框提示，不播 help! 動畫
        if exc.code != "AGENT_BUSY":
            await emit_error(exc.scope, exc.code, exc.message, exc.agent)
        return JSONResponse(error_body(exc.code, exc.message), status_code=exc.status)

    @app.exception_handler(RequestValidationError)
    async def _validation_error(
        request: Request, exc: RequestValidationError
    ) -> JSONResponse:
        # 欄位缺少或格式錯誤 → 400（FastAPI 預設是 422）
        first = exc.errors()[0] if exc.errors() else {}
        where = ".".join(str(p) for p in first.get("loc", []) if p != "body")
        message = f"欄位缺少或格式錯誤：{where}" if where else "欄位缺少或格式錯誤"
        await emit_error("api", "BAD_REQUEST", message)
        return JSONResponse(error_body("BAD_REQUEST", message), status_code=400)

    @app.exception_handler(StarletteHTTPException)
    async def _http_error(request: Request, exc: StarletteHTTPException) -> JSONResponse:
        # 框架自己丟的錯誤（例如不存在的路徑）：只統一格式，不觸發 help! 動畫
        code = _STATUS_CODES.get(exc.status_code, "BAD_REQUEST")
        return JSONResponse(error_body(code, str(exc.detail)), status_code=exc.status_code)

    @app.exception_handler(Exception)
    async def _unexpected(request: Request, exc: Exception) -> JSONResponse:
        # 沒預期到的錯誤（程式的問題、資料庫連不上）：一樣用統一格式，並送出 error 事件
        code, message = describe(exc)
        try:
            await emit_error("api", code, message)
        except Exception:
            pass
        return JSONResponse(error_body(code, message), status_code=500)
