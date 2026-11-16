"""Oz Island 後端入口：FastAPI app、CORS、路由、/ws。

啟動：uvicorn app.main:app --host 127.0.0.1 --port 8000
"""

from contextlib import asynccontextmanager

from fastapi import FastAPI, WebSocket, WebSocketDisconnect
from fastapi.middleware.cors import CORSMiddleware

from app import db
from app.config import settings
from app.errors import register_error_handlers
from app.events import bus
from app.routers import (agents, brain, calendar, council, documents, eval, health, logs,
                         quizzes, subjects)
from app.agents import loop
from app.services import council as council_service
from app.services import ingest


@asynccontextmanager
async def lifespan(app: FastAPI):
    settings.upload_path.mkdir(parents=True, exist_ok=True)
    await db.open_pool()
    try:
        # 上次沒處理完就關掉的文件標成 failed
        await ingest.fail_interrupted()
        await loop.fail_interrupted()
        await council_service.fail_interrupted()
    except Exception:
        pass  # 資料庫還沒開時不擋啟動，由 /api/health 回報
    yield
    await db.close_pool()


app = FastAPI(title="Oz Island API", lifespan=lifespan)

# CORS 只允許前端的來源
app.add_middleware(
    CORSMiddleware,
    allow_origins=[settings.frontend_origin],
    allow_methods=["*"],
    allow_headers=["*"],
)

register_error_handlers(app)

app.include_router(health.router, prefix="/api")
app.include_router(subjects.router, prefix="/api")
app.include_router(documents.router, prefix="/api")
app.include_router(brain.router, prefix="/api")
app.include_router(agents.router, prefix="/api")
app.include_router(logs.router, prefix="/api")
app.include_router(quizzes.router, prefix="/api")
app.include_router(calendar.router, prefix="/api")
app.include_router(council.router, prefix="/api")
app.include_router(eval.router, prefix="/api")


@app.websocket("/ws")
async def ws_endpoint(ws: WebSocket) -> None:
    """後端單向推送。這裡只負責維持連線；收到的訊息一律忽略。"""
    await bus.connect(ws)
    try:
        while True:
            await ws.receive_text()
    except WebSocketDisconnect:
        pass
    finally:
        bus.disconnect(ws)
