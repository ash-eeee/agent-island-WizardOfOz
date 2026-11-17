"""出題、交卷、錯題本、錯題重做。模型用假物件：依 prompt 內容回傳範圍或考卷。"""

import time

import psycopg
import pytest
from psycopg.rows import dict_row

from app.services import quiz
from tests.conftest import TEST_URL, seed_brain


def query(sql, params=None):
    with psycopg.connect(TEST_URL, row_factory=dict_row) as conn:
        return conn.execute(sql, params).fetchall()


def paper(start: int, count: int, answer="B", chunk=1) -> str:
    """照模板寫出 count 題。"""
    return "\n\n".join(
        f"## 第 {n} 題\n題目{n}：雙因子理論的哪個因素能帶來滿意？\n"
        f"(A) 薪資{n}\n(B) 成就感{n}\n(C) 公司政策{n}\n(D) 工作環境{n}\n"
        f"答案：{answer}\n解析：成就感屬於激勵因子。\n其他選項都是保健因子。\n"
        f"出處：OB_Ch09.pdf 第 12 頁\n考的概念：雙因子理論\n段落：{chunk}"
        for n in range(start, start + count)
    )


def fake_model(prompt: str):
    if "候選概念" in prompt:
        return {"concept_ids": [2, 3, 999]}          # 999 不在候選裡，要被濾掉
    import re
    count = int(re.search(r"出 (\d+) 題", prompt).group(1))
    start = int(re.search(r"題號從 (\d+) 開始", prompt).group(1))
    return paper(start, count)


def wait_quiz(client, quiz_id, done, timeout=5.0):
    """等到 done(quiz) 為真。"""
    deadline = time.time() + timeout
    while time.time() < deadline:
        q = client.get(f"/api/quizzes/{quiz_id}").json()
        if done(q):
            return q
        time.sleep(0.02)
    raise AssertionError(f"考卷 {quiz_id} 沒有等到預期的狀態：{q}")


def wait_lion_free(client):
    from app.agents import runs
    deadline = time.time() + 5
    while runs.lock_for("lion").locked() and time.time() < deadline:
        time.sleep(0.02)


def make_ready_quiz(client, fake_ai, n=3) -> dict:
    fake_ai.extract = fake_model
    qid = client.post("/api/quizzes", json={
        "subject_id": 1, "instruction": "考雙因子理論", "num_questions": n}).json()["id"]
    wait_quiz(client, qid, lambda q: q.get("proposed_scope"))
    wait_lion_free(client)
    assert client.put(f"/api/quizzes/{qid}/scope",
                      json={"concept_ids": [2], "num_questions": n}).status_code == 202
    ready = wait_quiz(client, qid, lambda q: q["status"] == "ready")
    wait_lion_free(client)
    return ready


# ---------------------------------------------------------------- 解析模板


def test_parse_questions():
    text = "前言廢話\n\n" + paper(1, 2) + """

## 第 3 題
這題少一個選項
(A) 一
(B) 二
(C) 三
答案：A
解析：x

## 第 4 題
全形括號也可以
（A） 一
（B） 二
（C） 三
（D） 四
答案：(d)
解析：因為四
出處：講義.md
考的概念：保健因子
"""
    qs = quiz.parse_questions(text)
    assert len(qs) == 3                                   # 第 3 題格式不完整，丟掉
    assert qs[0].stem.startswith("題目1") and qs[0].answer == "B" and qs[0].chunk_id == 1
    assert qs[0].options == {"A": "薪資1", "B": "成就感1", "C": "公司政策1", "D": "工作環境1"}
    assert qs[0].explanation == "成就感屬於激勵因子。\n其他選項都是保健因子。"
    assert qs[0].concept == "雙因子理論"
    assert qs[2].answer == "D" and qs[2].chunk_id is None and qs[2].source_line == "講義.md"
    assert quiz.parse_questions("完全不是考卷") == []


# ---------------------------------------------------------------- 完整流程


def test_full_quiz_flow(client, fake_ai):
    seed_brain()
    fake_ai.extract = fake_model
    with client.websocket_connect("/ws") as ws:
        r = client.post("/api/quizzes", json={
            "subject_id": 1, "instruction": "考雙因子理論", "num_questions": 3})
        assert r.status_code == 202 and r.json() == {"id": 1, "status": "scoping"}
        events = []
        while not (events and events[-1]["type"] == "agent.status"
                   and events[-1]["data"]["state"] == "done"):
            events.append(ws.receive_json())

    upd = [e["data"] for e in events if e["type"] == "quiz.update"]
    assert upd == [{"quiz_id": 1, "status": "scoping", "proposed_scope": [
        {"concept_id": 2, "name": "雙因子理論", "checked": True},
        {"concept_id": 3, "name": "保健因子", "checked": True}]}]
    assert all(e["data"]["agent"] == "lion" for e in events if e["type"] == "agent.status")
    assert fake_ai.llm_calls[0]["model"] == "groq:openai/gpt-oss-120b"

    scoping = client.get("/api/quizzes/1").json()
    assert scoping["status"] == "scoping" and scoping["num_questions"] == 3
    assert scoping["proposed_scope"] == upd[0]["proposed_scope"]

    # 確認範圍：拿掉一個概念、改題數
    with client.websocket_connect("/ws") as ws:
        r = client.put("/api/quizzes/1/scope", json={"concept_ids": [2], "num_questions": 2})
        assert r.status_code == 202 and r.json() == {"id": 1, "status": "generating"}
        events = []
        while not (events and events[-1]["type"] == "agent.status"
                   and events[-1]["data"]["state"] == "done"):
            events.append(ws.receive_json())
    assert [e["data"]["status"] for e in events if e["type"] == "quiz.update"] == [
        "generating", "ready"]
    assert ("tool", "make_quiz") in [(e["data"]["state"], e["data"]["tool"])
                                     for e in events if e["type"] == "agent.status"]
    assert "講義段落" in fake_ai.llm_calls[-1]["prompt"] and "[段落 id 1]" in fake_ai.llm_calls[-1]["prompt"]

    # ready：不含答案、不含解析
    ready = client.get("/api/quizzes/1").json()
    assert ready["status"] == "ready" and ready["kind"] == "normal" and ready["num_questions"] == 2
    assert ready["questions"][0] == {
        "id": 1, "position": 1, "stem": "題目1：雙因子理論的哪個因素能帶來滿意？",
        "options": {"A": "薪資1", "B": "成就感1", "C": "公司政策1", "D": "工作環境1"}}
    assert "answer" not in str(ready) and "explanation" not in str(ready)
    assert query("SELECT concept_id FROM question_concepts") == [
        {"concept_id": 2}, {"concept_id": 2}]

    # 交卷：第 1 題答對，第 2 題沒作答（算錯）
    r = client.post("/api/quizzes/1/submit", json={"answers": {"1": "B"}})
    assert r.status_code == 200
    graded = r.json()
    assert graded["status"] == "graded" and graded["score"] == 50
    assert graded["results"] == [
        {"question_id": 1, "chosen": "B", "answer": "B", "is_correct": True,
         "explanation": "成就感屬於激勵因子。\n其他選項都是保健因子。",
         "source": {"chunk_id": 1, "document": "OB_Ch09.pdf", "page": 12}},
        {"question_id": 2, "chosen": None, "answer": "B", "is_correct": False,
         "explanation": "成就感屬於激勵因子。\n其他選項都是保健因子。",
         "source": {"chunk_id": 1, "document": "OB_Ch09.pdf", "page": 12}},
    ]
    again = client.get("/api/quizzes/1").json()
    assert again["score"] == 50 and again["results"] == graded["results"]
    # 批改不呼叫 AI，但 Lion 會記一筆日誌
    logs = client.get("/api/logs", params={"agent": "lion"}).json()
    assert logs[-1]["text"] == "批改完成：50 分（1 / 2）" and logs[-1]["kind"] == "final"
    assert client.post("/api/quizzes/1/submit", json={"answers": {}}).status_code == 409

    listed = client.get("/api/quizzes", params={"subject_id": 1}).json()
    assert [(q["id"], q["kind"], q["status"], q["score"], q["num_questions"]) for q in listed] == [
        (1, "normal", "graded", 50, 2)]
    assert client.get("/api/quizzes", params={"subject_id": 2}).json() == []


def test_generates_in_batches_and_tops_up(client, fake_ai):
    seed_brain()
    ready = make_ready_quiz(client, fake_ai, n=7)
    assert [q["position"] for q in ready["questions"]] == list(range(1, 8))
    gen_prompts = [c["prompt"] for c in fake_ai.llm_calls if "講義段落" in c["prompt"]]
    assert len(gen_prompts) == 2 and "出 5 題" in gen_prompts[0] and "出 2 題" in gen_prompts[1]
    assert "不要重複" in gen_prompts[1]


@pytest.mark.parametrize("correct,total,score", [(1, 3, 33), (2, 3, 67), (1, 8, 13), (0, 2, 0), (2, 2, 100)])
def test_score_rounding(client, fake_ai, correct, total, score):
    seed_brain()
    ready = make_ready_quiz(client, fake_ai, n=total)
    answers = {str(q["id"]): "B" for q in ready["questions"][:correct]}
    assert client.post(f"/api/quizzes/{ready['id']}/submit",
                       json={"answers": answers}).json()["score"] == score


# ---------------------------------------------------------------- 錯題本


def test_wrong_book_and_retry(client, fake_ai):
    seed_brain()
    ready = make_ready_quiz(client, fake_ai, n=3)
    client.post("/api/quizzes/1/submit", json={"answers": {"1": "B", "2": "c", "3": "X"}})

    book = client.get("/api/wrong-book", params={"subject_id": 1}).json()
    assert [(b["question_id"], b["status"], b["last_chosen"]) for b in book] == [
        (2, "wrong", "C"), (3, "wrong", None)]          # 小寫會轉大寫；亂填的當沒作答
    assert book[0]["answer"] == "B" and book[0]["subject_id"] == 1
    assert book[0]["source"] == {"chunk_id": 1, "document": "OB_Ch09.pdf", "page": 12}
    assert book[0]["stem"] and book[0]["options"]["A"] and book[0]["first_wrong_at"]
    assert client.get("/api/wrong-book", params={"subject_id": 2}).json() == []

    # 重做：省略 question_ids＝全部還沒訂正的；用原題
    r = client.post("/api/wrong-book/retry", json={"subject_id": 1})
    assert r.status_code == 201 and r.json() == {"id": 2, "kind": "retry", "status": "ready"}
    retry = client.get("/api/quizzes/2").json()
    assert [q["id"] for q in retry["questions"]] == [2, 3]
    assert retry["questions"][0]["stem"] == ready["questions"][1]["stem"]
    assert query("SELECT COUNT(*) AS n FROM questions")[0]["n"] == 3     # 沒有產生新題目

    time.sleep(0.01)
    graded = client.post("/api/quizzes/2/submit", json={"answers": {"2": "B", "3": "A"}}).json()
    assert graded["score"] == 50
    book = client.get("/api/wrong-book").json()
    # 答對的留在錯題本，標成 corrected；你的答案仍顯示當初錯的那個
    assert [(b["question_id"], b["status"], b["last_chosen"]) for b in book] == [
        (2, "corrected", "C"), (3, "wrong", "A")]

    # 指定題目重做（已訂正的也可以再做）
    r = client.post("/api/wrong-book/retry", json={"subject_id": 1, "question_ids": [2]})
    assert r.status_code == 201
    assert client.post("/api/wrong-book/retry",
                       json={"subject_id": 1, "question_ids": [1]}).status_code == 400
    assert client.post("/api/wrong-book/retry", json={"subject_id": 99}).status_code == 404

    client.post("/api/quizzes/3/submit", json={"answers": {}})
    time.sleep(0.01)
    client.post("/api/wrong-book/retry", json={"subject_id": 1, "question_ids": [3]})
    client.post("/api/quizzes/4/submit", json={"answers": {"3": "B"}})
    r = client.post("/api/wrong-book/retry", json={"subject_id": 1})
    # 第 2 題重做時又錯了一次，但之前答對過 → 仍是 corrected；沒有還沒訂正的了
    assert r.status_code == 409 and "沒有還沒訂正" in r.json()["error"]["message"]
    kinds = [q["kind"] for q in client.get("/api/quizzes").json()]
    assert kinds.count("retry") == 3 and kinds.count("normal") == 1


# ---------------------------------------------------------------- 錯誤情況


def test_subject_without_material_fails(client, fake_ai):
    client.post("/api/subjects", json={"name": "空科目"})
    with client.websocket_connect("/ws") as ws:
        client.post("/api/quizzes", json={"subject_id": 1, "instruction": "", "num_questions": 5})
        events = []
        while not (events and events[-1]["type"] == "agent.status"
                   and events[-1]["data"]["state"] == "idle"):
            events.append(ws.receive_json())
    err = [e["data"] for e in events if e["type"] == "error"][0]
    assert err["scope"] == "quiz" and err["agent"] == "lion" and "還沒有可以出題的講義" in err["message"]
    assert client.get("/api/quizzes/1").json()["status"] == "failed"
    assert fake_ai.llm_calls == []


def test_unparseable_paper_fails_quiz(client, fake_ai):
    seed_brain()
    fake_ai.extract = lambda p: {"concept_ids": [2]} if "候選概念" in p else "我不會出題"
    client.post("/api/quizzes", json={"subject_id": 1, "instruction": "x", "num_questions": 2})
    wait_quiz(client, 1, lambda q: q.get("proposed_scope"))
    wait_lion_free(client)
    client.put("/api/quizzes/1/scope", json={"concept_ids": [2], "num_questions": 2})
    assert wait_quiz(client, 1, lambda q: q["status"] in ("failed", "ready"))["status"] == "failed"


def test_scope_falls_back_when_model_picks_nothing(client, fake_ai):
    seed_brain()
    fake_ai.extract = lambda p: "不是 JSON"
    client.post("/api/quizzes", json={"subject_id": 1, "instruction": "雙因子理論", "num_questions": 2})
    q = wait_quiz(client, 1, lambda q: q.get("proposed_scope"))
    assert q["proposed_scope"][0]["name"] in ("雙因子理論", "保健因子", "需求層次理論")


def test_validation_and_states(client, fake_ai):
    seed_brain()
    post = lambda **b: client.post("/api/quizzes", json=b)
    assert post(subject_id=1, instruction="x", num_questions=0).status_code == 400
    assert post(subject_id=1, instruction="x", num_questions=21).status_code == 400
    assert post(subject_id=99, instruction="x", num_questions=5).status_code == 404
    assert post(instruction="x").status_code == 400
    assert client.get("/api/quizzes/99").status_code == 404
    assert client.post("/api/quizzes/99/submit", json={"answers": {}}).status_code == 404
    wait_lion_free(client)

    fake_ai.extract = fake_model
    post(subject_id=1, instruction="考雙因子理論", num_questions=2)
    wait_quiz(client, 1, lambda q: q.get("proposed_scope"))
    wait_lion_free(client)
    put = lambda **b: client.put("/api/quizzes/1/scope", json=b)
    assert client.post("/api/quizzes/1/submit", json={"answers": {}}).status_code == 409   # 還沒出好
    assert put(concept_ids=[], num_questions=2).status_code == 400          # 至少勾一個
    assert put(concept_ids=[5], num_questions=2).status_code == 400         # 別科的概念
    assert put(concept_ids=[2], num_questions=0).status_code == 400
    assert put(concept_ids=[2], num_questions=2).status_code == 202
    wait_quiz(client, 1, lambda q: q["status"] == "ready")
    wait_lion_free(client)
    assert put(concept_ids=[2], num_questions=2).status_code == 409         # 已經出好了
    assert client.put("/api/quizzes/99/scope",
                      json={"concept_ids": [2], "num_questions": 2}).status_code == 404


def test_lion_busy(client, fake_ai):
    seed_brain()
    import asyncio
    orig = fake_ai.chat

    async def slow_chat(model, messages, **kw):
        await asyncio.sleep(0.3)
        return await orig(model, messages, **kw)

    from app.services import llm
    llm.chat = slow_chat           # fake_ai fixture 的 monkeypatch 會在測試結束時還原
    fake_ai.extract = fake_model
    assert client.post("/api/quizzes", json={
        "subject_id": 1, "instruction": "x", "num_questions": 2}).status_code == 202
    busy = client.post("/api/quizzes", json={"subject_id": 1, "instruction": "y", "num_questions": 2})
    assert busy.status_code == 409 and busy.json()["error"]["code"] == "AGENT_BUSY"
    assert client.post("/api/agents/lion/messages", json={"text": "嗨"}).status_code == 409
    wait_quiz(client, 1, lambda q: q.get("proposed_scope"))
    wait_lion_free(client)
    assert len(query("SELECT 1 FROM quizzes")) == 1


# ---------------------------------------------------------------- 對 Lion 說「出 3 題」


def test_lion_chat_starts_quiz(client, fake_ai):
    seed_brain()
    fake_ai.extract = fake_model
    fake_ai.script = [
        {"tools": [("make_quiz", {"subject_id": 1, "instruction": "激勵理論", "num_questions": 3})]},
        {"text": ["我、我把範圍擬好了，請到黑板確認。"]},
    ]
    with client.websocket_connect("/ws") as ws:
        client.post("/api/agents/lion/messages", json={"text": "出 3 題激勵理論"})
        events = []
        while not (events and events[-1]["type"] == "agent.status"
                   and events[-1]["data"]["state"] == "done"):
            events.append(ws.receive_json())
    upd = [e["data"] for e in events if e["type"] == "quiz.update"]
    assert upd[0]["status"] == "scoping" and upd[0]["proposed_scope"]
    tool_msg = fake_ai.stream_calls[-1]["messages"][-1]["content"]
    assert '"quiz_id": 1' in tool_msg and "雙因子理論" in tool_msg
    assert "subject_id 1：組織行為" in fake_ai.stream_calls[0]["messages"][0]["content"]
    wait_lion_free(client)
    # 之後照一般流程確認範圍 → 出題
    assert client.put("/api/quizzes/1/scope",
                      json={"concept_ids": [2], "num_questions": 3}).status_code == 202
    assert len(wait_quiz(client, 1, lambda q: q["status"] == "ready")["questions"]) == 3
    wait_lion_free(client)


def test_lion_tools_report_errors_to_the_model(client, fake_ai):
    fake_ai.script = [
        {"tools": [("make_quiz", {"subject_id": 99, "instruction": "x", "num_questions": 3}),
                   ("get_wrong_book", {})]},
        {"text": ["找、找不到那一科…"]},
    ]
    client.post("/api/agents/lion/messages", json={"text": "出題"})
    deadline = time.time() + 5
    while len(fake_ai.stream_calls) < 2 and time.time() < deadline:
        time.sleep(0.02)
    tool_msgs = [m["content"] for m in fake_ai.stream_calls[-1]["messages"] if m["role"] == "tool"]
    assert "找不到這個科目" in tool_msgs[0] and '"total": 0' in tool_msgs[1]
    wait_lion_free(client)
