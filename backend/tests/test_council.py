"""長老會議：5 位顧問 → 合併互評 → 主席，共 7 次呼叫。模型用假物件。"""

import time

import psycopg
from psycopg.rows import dict_row

from app import errors
from app.services import council
from tests.conftest import TEST_URL

VERDICT = {"agree": "值得做", "clash": "範圍大小", "blind_spots": "時間",
           "recommendation": "先做小的", "first_step": "今天列出三個功能"}
ORDER = ["first_principles", "executor", "contrarian", "expansionist", "outsider"]


def query(sql, params=None):
    with psycopg.connect(TEST_URL, row_factory=dict_row) as conn:
        return conn.execute(sql, params).fetchall()


def script():
    return [{"text": [f"{a} 的", "看法。"]} for a in ORDER] + [{"text": ["A 最強。", "D 盲點最大。"]}]


def collect(ws, until):
    events = []
    while not (events and events[-1]["type"] == "agent.status"
               and events[-1]["data"]["state"] == until):
        events.append(ws.receive_json())
    return events


def wait_session(client, sid, timeout=5.0):
    deadline = time.time() + timeout
    while time.time() < deadline:
        s = client.get(f"/api/council/{sid}").json()
        if s["status"] != "running":
            return s
        time.sleep(0.02)
    raise AssertionError("會議沒有結束")


def test_full_council(client, fake_ai):
    fake_ai.script = script()
    fake_ai.extract = lambda prompt: VERDICT
    with client.websocket_connect("/ws") as ws:
        r = client.post("/api/council", json={"question": "期末專題要不要加股票功能？"})
        assert r.status_code == 202 and r.json() == {"session_id": 1}
        events = collect(ws, "done")

    # 一共 7 次呼叫：6 次串流（5 顧問＋互評）＋1 次主席
    assert len(fake_ai.stream_calls) == 6 and len(fake_ai.llm_calls) == 1
    assert all(c["model"] == "groq:openai/gpt-oss-120b" for c in fake_ai.stream_calls)

    turns = [e["data"] for e in events if e["type"] == "council.turn"]
    # 發言順序從第一原理（巨大的頭）開始，接著互評、主席
    spoken = [t["advisor"] for t in turns if t["done"]]
    assert spoken == ORDER + ["reviewers", "chair"]
    assert [t["round"] for t in turns if t["done"]] == ["answer"] * 5 + ["review", "chair"]
    # 逐字：每位顧問有文字片段，最後一則 done=true
    fp = [t for t in turns if t["advisor"] == "first_principles"]
    assert [(t["text"], t["done"]) for t in fp] == [
        ("first_principles 的", False), ("看法。", False), ("", True)]
    # 發言前先轉圈圈
    states = [e["data"]["state"] for e in events if e["type"] == "agent.status"]
    assert states[0] == "thinking" and states.count("thinking") == 7 and states[-1] == "done"
    assert set(states) == {"thinking", "tool", "done"}
    assert all(e["data"]["agent"] == "wizard" for e in events if e["type"] == "agent.status")

    done = [e["data"] for e in events if e["type"] == "council.done"]
    assert done == [{"session_id": 1, "verdict": VERDICT}]
    assert [e["type"] for e in events].index("council.done") > max(
        i for i, e in enumerate(events) if e["type"] == "council.turn")

    # 每位顧問拿到自己的 prompt；互評看到的是匿名答案
    prompts_sent = [c["messages"][0]["content"] for c in fake_ai.stream_calls]
    assert "第一原理" in prompts_sent[0] and "反對者" in prompts_sent[2]
    assert all("期末專題要不要加股票功能？" in p for p in prompts_sent)
    review_prompt = prompts_sent[5]
    assert all(f"【{l}】" in review_prompt for l in "ABCDE")
    assert not any(label in review_prompt for label in ("第一原理", "執行者", "反對者", "擴張者", "局外人"))
    assert all(f"{a} 的看法。" in review_prompt for a in ORDER)
    # 主席看得到具名的答案與互評
    chair_prompt = fake_ai.llm_calls[0]["prompt"]
    assert "【反對者】" in chair_prompt and "A 最強。" in chair_prompt

    session = client.get("/api/council/1").json()
    assert session["status"] == "done" and session["verdict"] == VERDICT
    assert session["question"] == "期末專題要不要加股票功能？"
    assert [(t["round"], t["advisor"]) for t in session["turns"]] == (
        [("answer", a) for a in ORDER] + [("review", "reviewers"), ("chair", "chair")])
    assert session["turns"][0]["content"] == "first_principles 的看法。"
    # 互評結尾公布代號對應
    review = session["turns"][5]["content"]
    assert review.startswith("A 最強。D 盲點最大。") and "A＝" in review and "E＝" in review
    assert session["turns"][6]["content"].splitlines() == [
        "共識：值得做", "分歧：範圍大小", "盲點：時間", "建議：先做小的", "第一步：今天列出三個功能"]

    listed = client.get("/api/council").json()
    assert [(s["id"], s["status"]) for s in listed] == [(1, "done")] and listed[0]["created_at"]
    assert query("SELECT agent_id, status, tokens_in FROM agent_runs") == [
        {"agent_id": "wizard", "status": "done", "tokens_in": 610}]
    logs = [l["text"] for l in client.get("/api/logs", params={"agent": "wizard"}).json()]
    assert logs[0].startswith("召開長老會議：") and logs[-1] == "主席做出結論，會議結束"
    assert query("SELECT framed_question FROM council_sessions")[0]["framed_question"].startswith(
        "期末專題要不要加股票功能？")


def test_wizard_message_starts_council(client, fake_ai):
    fake_ai.script = script()
    fake_ai.extract = lambda prompt: VERDICT
    r = client.post("/api/agents/wizard/messages", json={"text": "要不要去實習？"})
    assert r.status_code == 202 and r.json() == {"run_id": None, "session_id": 1}
    # 開會中再問 → AGENT_BUSY
    busy = client.post("/api/council", json={"question": "另一題"})
    assert busy.status_code == 409 and busy.json()["error"]["code"] == "AGENT_BUSY"
    assert wait_session(client, 1)["status"] == "done"
    # 會議不存成對話串：Wizard 的捲軸看的是 /api/council
    assert client.get("/api/agents/wizard/conversations").json() == []


def test_failure_marks_session_failed(client, fake_ai):
    fake_ai.script = script()[:2] + [errors.rate_limited("Groq 額度暫時用完，稍後再試", scope="llm")]
    with client.websocket_connect("/ws") as ws:
        client.post("/api/council", json={"question": "會失敗的會議"})
        events = collect(ws, "idle")
    err = [e["data"] for e in events if e["type"] == "error"][0]
    assert err == {"scope": "council", "code": "RATE_LIMITED",
                   "message": "Groq 額度暫時用完，稍後再試", "agent": "wizard"}
    session = client.get("/api/council/1").json()
    assert session["status"] == "failed" and session["verdict"] is None
    assert len(session["turns"]) == 2                    # 已經講完的發言有留下來
    assert not any(e["type"] == "council.done" for e in events)
    # 失敗後可以再開一場
    fake_ai.script = script()
    fake_ai.extract = lambda prompt: VERDICT
    assert client.post("/api/council", json={"question": "再來一次"}).status_code == 202
    assert wait_session(client, 2)["status"] == "done"


def test_chair_retries_bad_json_then_fails(client, fake_ai):
    fake_ai.script = script()
    fake_ai.extract = lambda prompt: {"agree": "只有一項"}
    client.post("/api/council", json={"question": "主席壞掉"})
    assert wait_session(client, 1)["status"] == "failed"
    assert len(fake_ai.llm_calls) == 2


def test_validation(client):
    assert client.post("/api/council", json={"question": "  "}).status_code == 400
    assert client.post("/api/council", json={}).status_code == 400
    assert client.post("/api/council", json={"question": "字" * 1001}).status_code == 400
    assert client.get("/api/council/99").status_code == 404
    assert client.get("/api/council").json() == []


def test_parse_verdict():
    good = '前言 {"agree": "a", "clash": "b", "blind_spots": "c", "recommendation": "d", "first_step": "e"} 後記'
    assert council.parse_verdict(good) == dict(zip(council.VERDICT_KEYS, "abcde"))
    assert council.parse_verdict('{"agree": "a"}') is None
    assert council.parse_verdict("不是 JSON") is None
