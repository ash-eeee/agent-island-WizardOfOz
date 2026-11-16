"""psycopg 3 連線池與查詢輔助函式。直接寫 SQL，不用 ORM。

所有查詢一律用參數化（%s 或 %(name)s），不要用字串拼接。
"""

from typing import Any, Sequence

from psycopg.rows import dict_row
from psycopg_pool import AsyncConnectionPool

from app.config import settings

Params = Sequence[Any] | dict[str, Any] | None

_pool: AsyncConnectionPool | None = None


async def open_pool() -> None:
    """啟動時呼叫。不等待連線成功：資料庫還沒開時後端仍可啟動，由 /api/health 回報。"""
    global _pool
    _pool = AsyncConnectionPool(
        settings.database_url,
        min_size=1,
        max_size=10,
        open=False,
        timeout=5,          # 拿不到連線最多等 5 秒，不要讓請求卡住
        kwargs={"row_factory": dict_row},
        # 取用連線前先檢查還活著（例如資料庫容器重啟過），壞掉的會自動換新
        check=AsyncConnectionPool.check_connection,
    )
    await _pool.open(wait=False)


async def close_pool() -> None:
    global _pool
    if _pool is not None:
        await _pool.close()
        _pool = None


def pool() -> AsyncConnectionPool:
    if _pool is None:
        raise RuntimeError("資料庫連線池尚未開啟")
    return _pool


async def fetch_all(sql: str, params: Params = None) -> list[dict[str, Any]]:
    async with pool().connection() as conn:
        cur = await conn.execute(sql, params)
        return await cur.fetchall()


async def fetch_one(sql: str, params: Params = None) -> dict[str, Any] | None:
    async with pool().connection() as conn:
        cur = await conn.execute(sql, params)
        return await cur.fetchone()


async def execute(sql: str, params: Params = None) -> int:
    """執行不回傳資料的 SQL，回傳受影響的列數。"""
    async with pool().connection() as conn:
        cur = await conn.execute(sql, params)
        return cur.rowcount


async def ping(timeout: float = 2.0) -> bool:
    """資料庫是否連得上。"""
    try:
        async with pool().connection(timeout=timeout) as conn:
            await conn.execute("SELECT 1")
        return True
    except Exception:
        return False
