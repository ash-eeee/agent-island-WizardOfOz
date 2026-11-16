"""WebSocket 廣播：全專案唯一的 event bus。

所有模組都呼叫 emit(type, data)，由這裡廣播給所有 /ws 連線。
事件格式見 docs/api.md：{ "type": ..., "ts": ISO 8601, "data": {...} }
"""

import asyncio
from datetime import datetime
from typing import Any

from fastapi import WebSocket


def now_iso() -> str:
    """含時區的 ISO 8601 時間，例如 2026-11-16T11:02:00+08:00。"""
    return datetime.now().astimezone().isoformat(timespec="seconds")


class EventBus:
    def __init__(self) -> None:
        self._clients: set[WebSocket] = set()

    async def connect(self, ws: WebSocket) -> None:
        await ws.accept()
        self._clients.add(ws)

    def disconnect(self, ws: WebSocket) -> None:
        self._clients.discard(ws)

    @property
    def client_count(self) -> int:
        return len(self._clients)

    async def emit(self, type: str, data: dict[str, Any]) -> None:
        event = {"type": type, "ts": now_iso(), "data": data}
        clients = list(self._clients)
        if not clients:
            return
        results = await asyncio.gather(
            *(ws.send_json(event) for ws in clients), return_exceptions=True
        )
        # 送不出去的連線視為已斷線
        for ws, result in zip(clients, results):
            if isinstance(result, Exception):
                self.disconnect(ws)


bus = EventBus()


async def emit(type: str, data: dict[str, Any]) -> None:
    await bus.emit(type, data)
