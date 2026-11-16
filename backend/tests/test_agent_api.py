"""Scarecrow 問答：agent 迴圈、串流、出處、對話紀錄、工作日誌。模型用劇本式的假物件。"""

import time

import psycopg
from psycopg.rows import dict_row

from app import errors
from app.agents.loop import CiteFilter
from tests.conftest import TEST_URL, seed_brain

ASK = "/api/agents/scarecrow/messages"


def query(sql, params=None):
    with psycopg.connect(TEST_URL, row_factory=dict_row) as conn:
        return conn.execute(sql, params).fetchall()


def collect(ws, until_state: str) -> list[dict]:
    """收 WebSocket 事件，直到 agent.status 出現指定的 state。"""
    events = []
    while not (events and events[-1]["type"] == "agent.status"
               and events[-1]["data"]["state"] == until_state):
        events.append(ws.receive_json())
    return events


def wait_run(run_id, timeout=5.0):
    deadline = time.time() + timeout
    while time.time() < deadline:
        row = query("SELECT status FROM agent_runs WHERE id = %s", (run_id,))[0]
        if row["status"] != "running":
            return row["status"]
        time.sleep(0.02)
    raise AssertionError("run 沒有結束")


# ---------------------------------------------------------------- CiteFilter


def test_cite_filter_strips_tags_even_when_split():
    f = CiteFilter()
    out = "".join(f.feed(p) for p in ["保健因子不足會不滿意[", "[4", "2]]。另外", "[[7]][[42]]", "結束"])
    out += f.flush()
    assert out == f.text == "保健因子不足會不滿意。另外結束"
    assert f.cited == [42, 7]


def test_cite_filter_keeps_normal_brackets():
    f = CiteFilter()
    out = "".join(f.feed(p) for p in ["陣列 a[0] 和 [", "註] 以及 [[不是數字]] 結尾["]) + f.flush()
    assert out == "陣列 a[0] 和 [註] 以及 [[不是數字]] 結尾["
    assert f.cited == []


def test_date_table_lists_three_weeks_from_monday():
    from datetime import datetime
    from app.agents.loop import date_table

    table = date_table(datetime(2026, 11, 16)).splitlines()     # 星期一
    assert table[0].startswith("- 本週：11/16（一）＝今天、11/17（二）")
    assert "11/24（二）" in table[1] and table[1].startswith("- 下週：11/23（一）")
    assert table[2].endswith("12/6（日）")
    assert date_table(datetime(2026, 11, 22)).splitlines()[0].endswith("11/22（日）＝今天")


# ---------------------------------------------------------------- 問答


def test_ask_scarecrow_full_flow(client, fake_ai):
    seed_brain()
    fake_ai.script = [
        {"tools": [("search_brain", {"query": "雙因子理論", "subject_id": 1})]},
        {"text": ["雙因子理論分成", "保健因子與激勵因子[[", "1]]。", "我腦袋只有稻草，但這段記得很清楚。"]},
    ]
    with client.websocket_connect("/ws") as ws:
        r = client.post(ASK, json={"text": "雙因子理論是什麼？"})
        assert r.status_code == 202
        assert r.json() == {"run_id": 1, "conversation_id": 1}
        events = collect(ws, "done")

    # 狀態：thinking → tool(search_brain) → thinking → done
    states = [(e["data"]["state"], e["data"]["tool"]) for e in events if e["type"] == "agent.status"]
    assert states == [("thinking", None), ("tool", "search_brain"), ("thinking", None), ("done", None)]

    # 逐字輸出：出處標記不會出現在文字裡
    deltas = [e["data"] for e in events if e["type"] == "message.delta"]
    answer = "".join(d["text"] for d in deltas)
    assert answer == "雙因子理論分成保健因子與激勵因子。我腦袋只有稻草，但這段記得很清楚。"
    assert len(deltas) >= 3 and deltas[0]["agent"] == "scarecrow" and deltas[0]["run_id"] == 1

    done = [e["data"] for e in events if e["type"] == "message.done"][0]
    assert done["sources"] == [
        {"chunk_id": 1, "concept_id": 2, "document": "OB_Ch09.pdf", "page": 12}]
    assert done["conversation_id"] == 1

    logs = [(e["data"]["kind"], e["data"]["tool"], e["data"]["text"])
            for e in events if e["type"] == "log.append"]
    assert logs[0] == ("tool_call", "search_brain", "查大腦：雙因子理論")
    assert logs[1][0] == "tool_result" and "段相關內容" in logs[1][2]
    assert logs[2] == ("final", None, "回答完成，附 1 個出處")

    # 對話紀錄
    msgs = client.get("/api/conversations/1/messages").json()
    assert [(m["role"], m["content"]) for m in msgs] == [
        ("user", "雙因子理論是什麼？"), ("assistant", answer)]
    assert msgs[0]["sources"] is None and msgs[1]["sources"] == done["sources"]
    assert msgs[1]["id"] == done["message_id"]
    convs = client.get("/api/agents/scarecrow/conversations").json()
    assert convs[0]["title"] == "雙因子理論是什麼？" and convs[0]["message_count"] == 2

    # 給模型的東西：system prompt 有科目清單、有工具、第二次呼叫帶著工具結果
    first, second = fake_ai.stream_calls
    assert first["model"] == "groq:openai/gpt-oss-120b"
    assert "subject_id 1：組織行為" in first["messages"][0]["content"]
    assert {t["function"]["name"] for t in first["tools"]} == {"search_brain", "get_concept"}
    tool_msg = second["messages"][-1]
    assert tool_msg["role"] == "tool" and '"id": 1' in tool_msg["content"]
    assert query("SELECT status, tokens_in, tokens_out FROM agent_runs")[0] == {
        "status": "done", "tokens_in": 200, "tokens_out": 30}

    # 工作日誌 API
    all_logs = client.get("/api/logs").json()
    assert [l["kind"] for l in all_logs] == ["tool_call", "tool_result", "final"]
    assert all_logs[0]["who"] == "Scarecrow" and all_logs[0]["run_id"] == 1
    assert client.get("/api/logs", params={"agent": "lion"}).json() == []
    assert len(client.get("/api/logs", params={"limit": 2}).json()) == 2
    assert client.get("/api/logs", params={"agent": "toto"}).status_code == 400


def test_uncited_answer_falls_back_to_top_hits_and_chat_has_no_sources(client, fake_ai):
    seed_brain()
    fake_ai.script = [
        {"tools": [("search_brain", {"query": "雙因子理論"})]},
        {"text": ["沒有標出處的回答"]},
        {"text": ["哈囉！"]},
    ]
    r1 = client.post(ASK, json={"text": "雙因子理論？"}).json()
    wait_run(r1["run_id"])
    r2 = client.post(ASK, json={"text": "嗨"}).json()
    wait_run(r2["run_id"])
    msgs = client.get("/api/conversations/1/messages").json()
    assert r2["conversation_id"] == 1                     # 省略 conversation_id＝沿用最近的話題
    assert 1 <= len(msgs[1]["sources"]) <= 3 and msgs[1]["sources"][0]["chunk_id"] == 1
    assert msgs[3]["content"] == "哈囉！" and msgs[3]["sources"] is None
    # 第二次提問時，模型看得到前面的對話
    history = fake_ai.stream_calls[-1]["messages"]
    assert [m["role"] for m in history] == ["system", "user", "assistant", "user"]


def test_history_is_limited_to_last_ten_messages(client, fake_ai):
    for i in range(7):
        fake_ai.script = [{"text": [f"答{i}"]}]
        wait_run(client.post(ASK, json={"text": f"問{i}"}).json()["run_id"])
    sent = fake_ai.stream_calls[-1]["messages"]
    assert len(sent) == 1 + 10 and sent[-1]["content"] == "問6"


def test_conversations(client, fake_ai):
    fake_ai.script = [{"text": ["一"]}, {"text": ["二"]}, {"text": ["三"]}]
    a = client.post(ASK, json={"text": "第一個話題"}).json()
    wait_run(a["run_id"])
    b = client.post(ASK, json={"text": "這是一個很長很長很長很長很長很長很長的新話題",
                               "new_conversation": True}).json()
    wait_run(b["run_id"])
    assert (a["conversation_id"], b["conversation_id"]) == (1, 2)
    c = client.post(ASK, json={"text": "回到第一個", "conversation_id": 1}).json()
    wait_run(c["run_id"])
    assert c["conversation_id"] == 1
    convs = client.get("/api/agents/scarecrow/conversations").json()
    assert [(v["id"], v["message_count"]) for v in convs] == [(2, 2), (1, 4)]
    assert convs[0]["title"].endswith("…") and len(convs[0]["title"]) == 21
    assert client.post(ASK, json={"text": "x", "conversation_id": 99}).status_code == 404
    assert client.get("/api/conversations/99/messages").status_code == 404
    assert client.get("/api/agents/wizard/conversations").json() == []


def test_validation(client):
    assert client.post(ASK, json={"text": "  "}).status_code == 400
    assert client.post(ASK, json={}).status_code == 400
    assert client.post("/api/agents/toto/messages", json={"text": "hi"}).status_code == 404
    r = client.post("/api/agents/wizard/messages", json={"text": "hi"})
    assert r.status_code == 400 and "還沒開放" in r.json()["error"]["message"]
    assert query("SELECT 1 FROM agent_runs") == []


def test_agent_busy(client, fake_ai):
    fake_ai.stream_delay = 0.3
    fake_ai.script = [{"text": ["慢慢回答"]}, {"text": ["第二次"]}]
    first = client.post(ASK, json={"text": "第一題"}).json()
    busy = client.post(ASK, json={"text": "第二題"})
    assert busy.status_code == 409 and busy.json()["error"]["code"] == "AGENT_BUSY"
    assert wait_run(first["run_id"]) == "done"
    # 做完之後就可以再問
    again = client.post(ASK, json={"text": "第二題"})
    assert again.status_code == 202 and wait_run(again.json()["run_id"]) == "done"
    assert len(query("SELECT 1 FROM messages WHERE role = 'user'")) == 2


def test_step_limit(client, fake_ai):
    seed_brain()
    fake_ai.script = [{"tools": [("search_brain", {"query": "雙因子"})]}] * 6
    with client.websocket_connect("/ws") as ws:
        client.post(ASK, json={"text": "一直查"})
        events = collect(ws, "done")
    assert len(fake_ai.stream_calls) == 6
    assert query("SELECT status FROM agent_runs")[0]["status"] == "step_limit"
    assert client.get("/api/conversations/1/messages").json()[-1]["content"] == "我做不到"
    assert "".join(e["data"]["text"] for e in events if e["type"] == "message.delta") == "我做不到"


def test_failure_emits_error_and_frees_the_agent(client, fake_ai):
    fake_ai.script = [errors.rate_limited("Groq 額度暫時用完，稍後再試", scope="llm"),
                      {"text": ["好了"]}]
    with client.websocket_connect("/ws") as ws:
        r = client.post(ASK, json={"text": "會失敗"}).json()
        events = collect(ws, "idle")
    err = [e["data"] for e in events if e["type"] == "error"][0]
    assert err == {"scope": "agent", "code": "RATE_LIMITED",
                   "message": "Groq 額度暫時用完，稍後再試", "agent": "scarecrow"}
    assert any(e["type"] == "log.append" and e["data"]["kind"] == "error" for e in events)
    assert query("SELECT status, error FROM agent_runs")[0]["status"] == "failed"
    assert not any(e["type"] == "message.done" for e in events)
    assert wait_run(client.post(ASK, json={"text": "再試"}).json()["run_id"]) == "done"


def test_bad_tool_arguments_do_not_crash(client, fake_ai):
    fake_ai.script = [
        {"tools": [("search_brain", "{壞掉的 JSON"), ("fly_broom", {}), ("get_concept", {"concept_id": 99})]},
        {"text": ["查不到"]},
    ]
    wait_run(client.post(ASK, json={"text": "測試"}).json()["run_id"])
    results = [m["content"] for m in fake_ai.stream_calls[-1]["messages"] if m["role"] == "tool"]
    assert len(results) == 3 and all("error" in c for c in results)
    assert query("SELECT status FROM agent_runs")[0]["status"] == "done"
