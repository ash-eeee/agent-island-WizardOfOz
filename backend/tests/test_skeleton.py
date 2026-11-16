"""第 1 步骨架的測試：event bus、統一錯誤格式、/api/health、/ws。不需要真的資料庫。"""

import asyncio

import pytest
from fastapi.testclient import TestClient

from app import db, errors
from app.events import EventBus, bus
from app.main import app


class FakeWS:
    def __init__(self, broken: bool = False) -> None:
        self.sent: list[dict] = []
        self.broken = broken

    async def accept(self) -> None:
        pass

    async def send_json(self, event: dict) -> None:
        if self.broken:
            raise RuntimeError("連線已斷")
        self.sent.append(event)


@pytest.fixture
def client(monkeypatch):
    async def fake_ping(timeout: float = 2.0) -> bool:
        return True

    async def fake_fetch_one(sql, params=None):
        return None

    monkeypatch.setattr(db, "ping", fake_ping)
    monkeypatch.setattr(db, "fetch_one", fake_fetch_one)
    with TestClient(app) as c:
        yield c


def test_emit_broadcasts_and_drops_broken_clients():
    async def run():
        b = EventBus()
        good, bad = FakeWS(), FakeWS(broken=True)
        await b.connect(good)
        await b.connect(bad)
        await b.emit("agent.status", {"agent": "tin", "state": "thinking"})
        return b, good

    b, good = asyncio.run(run())
    assert b.client_count == 1
    event = good.sent[0]
    assert event["type"] == "agent.status"
    assert event["data"] == {"agent": "tin", "state": "thinking"}
    # ts 是含時區的 ISO 8601
    assert "T" in event["ts"] and event["ts"][-6] in "+-"


def test_health_shape(client):
    r = client.get("/api/health")
    assert r.status_code == 200
    body = r.json()
    assert set(body) == {"db", "groq", "gemini", "google"}
    assert body["db"] == "ok"
    assert body["google"] == "disconnected"


def test_unknown_route_uses_error_format(client):
    r = client.get("/api/nope")
    assert r.status_code == 404
    assert r.json()["error"]["code"] == "NOT_FOUND"


def test_api_error_returns_format_and_emits_ws_event(client):
    @app.get("/api/_test_busy")
    async def _boom():
        raise errors.agent_busy("lion")

    with client.websocket_connect("/ws") as ws:
        r = client.get("/api/_test_busy")
        assert r.status_code == 409
        assert r.json() == {"error": {"code": "AGENT_BUSY", "message": "該角色正在工作"}}
        event = ws.receive_json()
        assert event["type"] == "error"
        assert event["data"] == {
            "scope": "agent", "code": "AGENT_BUSY",
            "message": "該角色正在工作", "agent": "lion",
        }


def test_ws_disconnect_unregisters(client):
    with client.websocket_connect("/ws"):
        assert bus.client_count == 1
    # 離開 with 後連線關閉，bus 應該清掉它
    for _ in range(50):
        if bus.client_count == 0:
            break
        import time
        time.sleep(0.02)
    assert bus.client_count == 0
