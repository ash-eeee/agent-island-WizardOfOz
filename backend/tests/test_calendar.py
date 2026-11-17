"""行事曆、信箱確認流程、Tin Woodman 的暫停與接續、call_lion。Google 用假物件。"""

import time

import psycopg
import pytest
from psycopg.rows import dict_row

from app.services import calendar
from tests.conftest import TEST_URL, seed_brain

ASK = "/api/agents/tin/messages"
EVENT = {"title": "讀組織行為", "start": "2026-11-17T19:00:00+08:00",
         "end": "2026-11-17T21:00:00+08:00", "description": "第 9 章"}


def query(sql, params=None):
    with psycopg.connect(TEST_URL, row_factory=dict_row) as conn:
        return conn.execute(sql, params).fetchall()


class FakeGoogle:
    def __init__(self):
        self.events = {"g1": {"id": "g1", "summary": "實習",
                              "start": {"dateTime": "2026-11-09T08:00:00+08:00"},
                              "end": {"dateTime": "2026-11-09T12:00:00+08:00"}},
                       "g2": {"id": "g2", "summary": "校慶", "description": "全天",
                              "start": {"date": "2026-11-20"}, "end": {"date": "2026-11-21"}}}
        self.calls = []
        self.fail = None

    def _maybe_fail(self):
        if self.fail:
            raise self.fail

    def list(self, time_min, time_max):
        self.calls.append(("list", time_min, time_max))
        self._maybe_fail()
        return list(self.events.values())

    def get(self, event_id):
        return self.events[event_id]

    def insert(self, body):
        self._maybe_fail()
        self.calls.append(("insert", body))
        self.events["new1"] = {"id": "new1", **body}
        return self.events["new1"]

    def patch(self, event_id, body):
        self.calls.append(("patch", event_id, body))
        self.events[event_id] |= body
        return self.events[event_id]

    def delete(self, event_id):
        self.calls.append(("delete", event_id))
        del self.events[event_id]


@pytest.fixture
def google(client, monkeypatch):
    """已連接 Google 的狀態，行事曆是假的。"""
    fake = FakeGoogle()

    async def get_client():
        return fake

    monkeypatch.setattr(calendar, "get_client", get_client)
    with psycopg.connect(TEST_URL, autocommit=True) as conn:
        conn.execute("""INSERT INTO oauth_tokens (provider, token) VALUES ('google', '{"x": 1}')""")
    return fake


def collect(ws, until_state):
    events = []
    while not (events and events[-1]["type"] == "agent.status"
               and events[-1]["data"]["state"] == until_state):
        events.append(ws.receive_json())
    return events


def wait_status(run_id, statuses, timeout=5.0):
    deadline = time.time() + timeout
    while time.time() < deadline:
        s = query("SELECT status FROM agent_runs WHERE id = %s", (run_id,))[0]["status"]
        if s in statuses:
            return s
        time.sleep(0.02)
    raise AssertionError(f"run {run_id} 沒有變成 {statuses}")


def propose_call(**over):
    args = {"action": "create", "event": EVENT, "weekday": "二",
            "reason": "下週二晚上沒有行程"} | over
    return {"tools": [("calendar_propose", args)]}


# ---------------------------------------------------------------- 授權與月曆


def test_status_and_events_when_not_connected(client):
    assert client.get("/api/auth/google/status").json() == {"connected": False}
    assert client.get("/api/calendar/events", params={"month": "2026-11"}).json() == []
    assert client.get("/api/calendar/events", params={"month": "十一月"}).status_code == 400
    assert client.get("/api/auth/google/login", follow_redirects=False).status_code == 400


def test_login_and_callback_store_token(client, monkeypatch):
    class FakeFlow:
        credentials = type("C", (), {"to_json": lambda self: '{"refresh_token": "r"}'})()

        def authorization_url(self, **kw):
            assert kw == {"access_type": "offline", "prompt": "consent"}
            return "https://accounts.google.example/auth?x=1", "state123"

        def fetch_token(self, code):
            assert code == "abc"

    monkeypatch.setattr(calendar, "_make_flow", lambda: FakeFlow())
    r = client.get("/api/auth/google/login", follow_redirects=False)
    assert r.status_code == 302 and r.headers["location"].startswith("https://accounts.google.example")
    assert client.get("/api/auth/google/callback", params={"state": "wrong", "code": "abc"},
                      follow_redirects=False).status_code == 400
    assert client.get("/api/auth/google/callback", params={"error": "access_denied"},
                      follow_redirects=False).status_code == 400
    client.get("/api/auth/google/login", follow_redirects=False)
    r = client.get("/api/auth/google/callback", params={"state": "state123", "code": "abc"},
                   follow_redirects=False)
    assert r.status_code == 302 and r.headers["location"] == "http://127.0.0.1:5500"
    assert client.get("/api/auth/google/status").json() == {"connected": True}
    assert query("SELECT token FROM oauth_tokens")[0]["token"] == {"refresh_token": "r"}
    assert client.get("/api/health").json()["google"] == "connected"


def test_calendar_events(google, client):
    events = client.get("/api/calendar/events", params={"month": "2026-11"}).json()
    assert events == [
        {"id": "g1", "title": "實習", "start": "2026-11-09T08:00:00+08:00",
         "end": "2026-11-09T12:00:00+08:00", "description": None},
        {"id": "g2", "title": "校慶", "start": "2026-11-20", "end": "2026-11-21",
         "description": "全天"},
    ]
    _, time_min, time_max = google.calls[0]
    assert time_min.startswith("2026-11-01T00:00:00") and time_max.startswith("2026-12-01T00:00:00")
    assert calendar.month_range("2026-12")[1].startswith("2027-01-01")


# ---------------------------------------------------------------- 完整流程：提議 → 等待 → 允許 → 接續


def test_propose_wait_approve_resume(google, client, fake_ai):
    fake_ai.script = [
        {"tools": [("calendar_list", {"month": "2026-11"})]},
        propose_call(),
        {"text": ["已經幫您排好了，11/17 晚上 7 點到 9 點讀組織行為。"]},
    ]
    with client.websocket_connect("/ws") as ws:
        run_id = client.post(ASK, json={"text": "下週二晚上幫我排讀組織行為"}).json()["run_id"]
        events = collect(ws, "waiting")

        states = [(e["data"]["state"], e["data"]["tool"]) for e in events if e["type"] == "agent.status"]
        assert states == [("thinking", None), ("tool", "calendar_list"), ("thinking", None),
                          ("tool", "calendar_propose"), ("waiting", None)]
        created = [e["data"]["approval"] for e in events if e["type"] == "approval.created"][0]
        assert created == {
            "id": 1, "action": "create", "status": "pending", "created_at": created["created_at"],
            "proposed": EVENT, "final": None, "google_event_id": None,
            "reason": "下週二晚上沒有行程"}
        assert not any(c[0] == "insert" for c in google.calls)      # 還沒寫入 Google
        assert query("SELECT status FROM agent_runs")[0]["status"] == "waiting"
        assert client.get("/api/approvals", params={"status": "pending"}).json() == [created]
        assert "+08:00" in fake_ai.stream_calls[0]["messages"][0]["content"] or \
            "星期" in fake_ai.stream_calls[0]["messages"][0]["content"]

        # 等待期間 Tin 不算忙，可以再跟他說話（信箱是佇列）
        # 手動修改信件內容 → 存在 final
        r = client.patch("/api/approvals/1", json={
            "start": "2026-11-17T20:00:00+08:00", "end": "2026-11-17T22:00:00+08:00"})
        assert r.status_code == 200
        assert r.json()["final"] == EVENT | {"start": "2026-11-17T20:00:00+08:00",
                                             "end": "2026-11-17T22:00:00+08:00"}
        assert r.json()["proposed"] == EVENT

        r = client.post("/api/approvals/1/approve")
        assert r.status_code == 200
        assert r.json()["status"] == "approved" and r.json()["google_event_id"] == "new1"
        events = collect(ws, "done")

    # 用 final 寫入 Google
    assert ("insert", {"summary": "讀組織行為",
                       "start": {"dateTime": "2026-11-17T20:00:00+08:00"},
                       "end": {"dateTime": "2026-11-17T22:00:00+08:00"},
                       "description": "第 9 章"}) in google.calls
    kinds = [e["type"] for e in events]
    assert kinds.index("approval.updated") < kinds.index("message.done")
    # 接續時模型看得到「允許了」的工具結果
    resumed = fake_ai.stream_calls[-1]["messages"]
    assert resumed[-1]["role"] == "tool" and "approved" in resumed[-1]["content"]
    assert [m["role"] for m in resumed[-4:]] == ["assistant", "tool", "assistant", "tool"]
    msgs = client.get("/api/conversations/1/messages").json()
    assert msgs[-1]["content"].startswith("已經幫您排好了")
    assert query("SELECT status FROM agent_runs")[0]["status"] == "done"
    assert client.post("/api/approvals/1/approve").status_code == 409
    assert client.patch("/api/approvals/1", json={"title": "x"}).status_code == 409
    assert client.get("/api/approvals", params={"status": "pending"}).json() == []
    assert len(client.get("/api/approvals").json()) == 1
    logs = [l["text"] for l in client.get("/api/logs", params={"agent": "tin"}).json()]
    assert "看月曆：2026-11" in logs and "寫信提議新增行程：讀組織行為" in logs
    assert "停下來等 Dorothy 確認信件" in logs and "Dorothy 確認了，繼續處理" in logs


def test_reject_ends_flow_without_reproposing(google, client, fake_ai):
    fake_ai.script = [propose_call(), {"text": ["好的。"]}]
    with client.websocket_connect("/ws") as ws:
        run_id = client.post(ASK, json={"text": "排讀書"}).json()["run_id"]
        collect(ws, "waiting")
        r = client.post("/api/approvals/1/reject")
        assert r.status_code == 200 and r.json()["status"] == "rejected"
        events = collect(ws, "idle")                    # 直接回到閒置，不冒「!」
    assert not any(e["type"] in ("message.delta", "message.done") for e in events)
    assert len(fake_ai.stream_calls) == 1               # 沒有再呼叫模型＝不會重新提議
    assert google.calls == []
    assert query("SELECT status FROM agent_runs")[0]["status"] == "done"
    assert client.post("/api/approvals/1/reject").status_code == 409
    # 對話紀錄補一句，之後的對話模型看得出這件事已經結束
    client.post(ASK, json={"text": "謝謝"})
    wait_status(run_id + 1, ("done",))
    history = fake_ai.stream_calls[-1]["messages"]
    assert [m["role"] for m in history] == ["system", "user", "assistant", "user"]


def test_update_and_delete_letters(google, client, fake_ai):
    fake_ai.script = [
        {"tools": [("calendar_propose", {"action": "update", "google_event_id": "g1",
                                         "event": {"title": "實習（改期）"}, "reason": "改名"}),
                   ("calendar_propose", {"action": "delete", "google_event_id": "g2",
                                         "reason": "取消了"})]},
        {"text": ["都處理好了。"]},
    ]
    run_id = client.post(ASK, json={"text": "改一下"}).json()["run_id"]
    wait_status(run_id, ("waiting",))
    letters = client.get("/api/approvals").json()
    # 信上帶著現有行程的內容，才看得出要改、要刪的是哪一個
    assert letters[0]["proposed"] == {
        "title": "實習（改期）", "start": "2026-11-09T08:00:00+08:00",
        "end": "2026-11-09T12:00:00+08:00", "description": None}
    assert letters[1]["action"] == "delete" and letters[1]["proposed"]["title"] == "校慶"
    assert client.patch("/api/approvals/2", json={"title": "x"}).status_code == 409   # 刪除的信不能改

    client.post("/api/approvals/1/approve")
    assert query("SELECT status FROM agent_runs")[0]["status"] == "waiting"    # 還有一封沒決定
    client.post("/api/approvals/2/reject")
    wait_status(run_id, ("done",))
    assert ("patch", "g1", {"summary": "實習（改期）",
                            "start": {"dateTime": "2026-11-09T08:00:00+08:00"},
                            "end": {"dateTime": "2026-11-09T12:00:00+08:00"},
                            "description": ""}) in google.calls
    assert not any(c[0] == "delete" for c in google.calls)
    tool_msgs = [m["content"] for m in fake_ai.stream_calls[-1]["messages"] if m["role"] == "tool"]
    assert "approved" in tool_msgs[0] and "rejected" in tool_msgs[1]

    # 允許刪除
    fake_ai.script = [{"tools": [("calendar_propose", {
        "action": "delete", "google_event_id": "g2", "reason": "真的取消"})]}, {"text": ["刪掉了。"]}]
    run2 = client.post(ASK, json={"text": "還是刪掉"}).json()["run_id"]
    wait_status(run2, ("waiting",))
    client.post("/api/approvals/3/approve")
    wait_status(run2, ("done",))
    assert ("delete", "g2") in google.calls


def test_google_failure_on_approve(google, client, fake_ai):
    fake_ai.script = [propose_call()]
    with client.websocket_connect("/ws") as ws:
        run_id = client.post(ASK, json={"text": "排"}).json()["run_id"]
        collect(ws, "waiting")
        google.fail = RuntimeError("boom")
        r = client.post("/api/approvals/1/approve")
        assert r.status_code == 200 and r.json()["status"] == "failed"
        events = collect(ws, "idle")
    err = [e["data"] for e in events if e["type"] == "error"][0]
    assert err["scope"] == "calendar" and err["code"] == "UPSTREAM_ERROR" and err["agent"] == "tin"
    assert query("SELECT status FROM agent_runs")[0]["status"] == "failed"
    assert query("SELECT error FROM approvals")[0]["error"].startswith("Google 行事曆呼叫失敗")


def test_validation(google, client, fake_ai):
    fake_ai.script = [
        {"tools": [
            ("calendar_propose", {"action": "create", "event": {"title": "少了時間"}, "reason": "x"}),
            ("calendar_propose", {"action": "create", "reason": "x", "weekday": "二", "event": EVENT | {
                "end": "2026-11-17T18:00:00+08:00"}}),
            ("calendar_propose", {"action": "update", "event": {"title": "沒給 id"}, "reason": "x"}),
            ("calendar_propose", {"action": "explode", "reason": "x"}),
            ("calendar_list", {"month": "下個月"}),
            ("calendar_propose", {"action": "create", "reason": "x", "weekday": "五", "event": {
                "title": "整天", "start": "2026-11-20", "end": "2026-11-21"}}),
            ("calendar_propose", {"action": "create", "reason": "x", "weekday": "二", "event": EVENT | {
                "end": "2026-11-18T01:00:00+08:00"}}),
            # 日期和星期對不上（11/17 是星期二）、或沒填星期 → 退回
            ("calendar_propose", {"action": "create", "reason": "x", "weekday": "四", "event": EVENT}),
            ("calendar_propose", {"action": "create", "reason": "x", "event": EVENT}),
        ]},
        {"text": ["抱歉，我弄錯了。"]},
    ]
    run_id = client.post(ASK, json={"text": "亂排"}).json()["run_id"]
    wait_status(run_id, ("done",))
    tool_msgs = [m["content"] for m in fake_ai.stream_calls[-1]["messages"] if m["role"] == "tool"]
    assert len(tool_msgs) == 9 and all("error" in m for m in tool_msgs)
    assert "2026-11-17 是星期二" in tool_msgs[7] and "2026-11-17 是星期二" in tool_msgs[8]
    assert "不能是整天的行程" in tool_msgs[5] and "同一天" in tool_msgs[6]
    assert "結束時間要在開始時間之後" in tool_msgs[1]
    assert query("SELECT 1 FROM approvals") == []          # 一封信都沒建立，也沒有暫停

    assert client.patch("/api/approvals/99", json={"title": "x"}).status_code == 404
    assert client.post("/api/approvals/99/approve").status_code == 404
    assert client.get("/api/approvals", params={"status": "weird"}).status_code == 400

    fake_ai.script = [propose_call()]
    run2 = client.post(ASK, json={"text": "排"}).json()["run_id"]
    wait_status(run2, ("waiting",))
    assert client.patch("/api/approvals/1", json={}).status_code == 400
    assert client.patch("/api/approvals/1", json={"title": "  "}).status_code == 400
    assert client.patch("/api/approvals/1", json={"end": "不是時間"}).status_code == 400
    assert client.patch("/api/approvals/1", json={"end": "2026-11-17T10:00:00+08:00"}).status_code == 400
    assert client.patch("/api/approvals/1", json={"description": None}).json()["final"]["description"] is None


def test_create_without_description_still_has_the_field(google, client, fake_ai):
    event = {k: v for k, v in EVENT.items() if k != "description"}
    fake_ai.script = [propose_call(event=event)]
    wait_status(client.post(ASK, json={"text": "排"}).json()["run_id"], ("waiting",))
    assert client.get("/api/approvals").json()[0]["proposed"] == event | {"description": None}


def test_tin_when_google_not_connected(client, fake_ai):
    fake_ai.script = [
        {"tools": [("calendar_list", {"month": "2026-11"}), propose_call()["tools"][0]]},
        {"text": ["請先到我的小屋連接 Google 行事曆。"]},
    ]
    run_id = client.post(ASK, json={"text": "排讀書"}).json()["run_id"]
    wait_status(run_id, ("done",))
    tool_msgs = [m["content"] for m in fake_ai.stream_calls[-1]["messages"] if m["role"] == "tool"]
    assert all("尚未連接 Google 行事曆" in m for m in tool_msgs)
    assert query("SELECT 1 FROM approvals") == []


# ---------------------------------------------------------------- call_lion


def test_call_lion_creates_child_run(google, client, fake_ai):
    seed_brain()
    fake_ai.extract = lambda p: {"concept_ids": [2]}
    fake_ai.script = [
        {"tools": [("call_lion", {"instruction": "組織行為第 9 章出 3 題"})]},
        # ↓ 這兩步是 Lion 的子 run
        {"tools": [("make_quiz", {"subject_id": 1, "instruction": "第 9 章", "num_questions": 3})]},
        {"text": ["範、範圍擬好了，請到黑板確認。"]},
        # ↓ 回到 Tin
        {"text": ["Lion 已經把考試範圍擬好了，請到讀書洞的黑板確認。"]},
    ]
    with client.websocket_connect("/ws") as ws:
        run_id = client.post(ASK, json={"text": "請 Lion 出題"}).json()["run_id"]
        events = []
        while not (events and events[-1]["type"] == "agent.status"
                   and events[-1]["data"] == {"agent": "tin", "state": "done", "tool": None,
                                              "run_id": run_id}):
            events.append(ws.receive_json())
    runs = query("SELECT id, agent_id, parent_run_id, status FROM agent_runs ORDER BY id")
    assert runs == [
        {"id": 1, "agent_id": "tin", "parent_run_id": None, "status": "done"},
        {"id": 2, "agent_id": "lion", "parent_run_id": 1, "status": "done"},
    ]
    agents_seen = {e["data"]["agent"] for e in events if e["type"] == "agent.status"}
    assert agents_seen == {"tin", "lion"}
    assert any(e["type"] == "quiz.update" for e in events)
    tin_tool_msg = fake_ai.stream_calls[-1]["messages"][-1]["content"]
    assert "範圍擬好了" in tin_tool_msg
    lion_conv = client.get("/api/agents/lion/conversations").json()[0]
    assert lion_conv["title"].startswith("Tin Woodman：") and lion_conv["message_count"] == 2
    assert client.get("/api/quizzes/1").json()["status"] == "scoping"
