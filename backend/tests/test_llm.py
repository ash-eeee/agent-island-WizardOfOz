"""llm.chat 的重試與錯誤轉換；extraction 的純函式。不需要資料庫、不呼叫真的 Groq。"""

import asyncio
from types import SimpleNamespace

import pytest

from app import errors
from app.services import extraction, llm


class FakeRateLimit(Exception):
    status_code = 429


def _fake_client(outcomes: list):
    """outcomes 依序是每次呼叫的結果：例外就丟出，字串就當成回答。"""
    calls = {"n": 0}

    async def acreate(**kwargs):
        out = outcomes[calls["n"]]
        calls["n"] += 1
        if isinstance(out, Exception):
            # 模擬 AISuite：把原本的例外包成只有字串的錯誤
            try:
                raise out
            except Exception:
                raise RuntimeError("An error occurred")
        return SimpleNamespace(
            choices=[SimpleNamespace(message=SimpleNamespace(content=out))],
            usage=SimpleNamespace(prompt_tokens=7, completion_tokens=3),
        )

    client = SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(acreate=acreate)))
    return client, calls


def test_chat_retries_then_succeeds(monkeypatch):
    client, calls = _fake_client([ValueError("boom"), ValueError("boom"), "好"])
    monkeypatch.setattr(llm, "_get_client", lambda: client)
    result = asyncio.run(llm.chat("groq:x", [{"role": "user", "content": "hi"}]))
    assert (result.text, result.tokens_in, result.tokens_out) == ("好", 7, 3)
    assert calls["n"] == 3


def test_chat_gives_up_after_three_attempts_with_429(monkeypatch):
    client, calls = _fake_client([FakeRateLimit()] * 3)
    monkeypatch.setattr(llm, "_get_client", lambda: client)
    with pytest.raises(errors.ApiError) as e:
        asyncio.run(llm.chat("groq:x", []))
    assert (e.value.status, e.value.code) == (429, "RATE_LIMITED")
    assert calls["n"] == 3


def test_chat_other_failure_is_upstream_error(monkeypatch):
    client, _ = _fake_client([ValueError("x")] * 3)
    monkeypatch.setattr(llm, "_get_client", lambda: client)
    with pytest.raises(errors.ApiError) as e:
        asyncio.run(llm.chat("groq:x", []))
    assert (e.value.status, e.value.code) == (502, "UPSTREAM_ERROR")


def test_chat_does_not_retry_bad_request(monkeypatch):
    class BadRequest(Exception):
        status_code = 400

    client, calls = _fake_client([BadRequest()] * 3)
    monkeypatch.setattr(llm, "_get_client", lambda: client)
    with pytest.raises(errors.ApiError):
        asyncio.run(llm.chat("groq:x", []))
    assert calls["n"] == 1


def test_extract_chunk_treats_groq_json_rejection_as_bad_json(monkeypatch):
    calls = []

    async def fake_chat(model, messages, **kw):
        calls.append(kw)
        if len(calls) == 1:
            raise llm.InvalidJSON("json_validate_failed")
        return llm.LLMResult('{"concepts": [{"name": "A理論"}]}', 1, 1, None)

    monkeypatch.setattr(llm, "chat", fake_chat)
    ex = asyncio.run(extraction.extract_chunk("OB", None, "內文"))
    assert [c["name"] for c in ex.concepts] == ["A理論"]
    assert calls[0]["reasoning_effort"] == "low"


def test_invalid_key_message(monkeypatch):
    class Unauthorized(Exception):
        status_code = 401

    client, calls = _fake_client([Unauthorized()])
    monkeypatch.setattr(llm, "_get_client", lambda: client)
    with pytest.raises(errors.ApiError) as e:
        asyncio.run(llm.chat("groq:x", []))
    assert "GROQ_API_KEY" in e.value.message and calls["n"] == 1


def test_normalize_name():
    n = extraction.normalize_name
    assert n(" Two-Factor  Theory ") == n("two factor theory") == "twofactortheory"
    assert n("雙因子理論（Herzberg）") == "雙因子理論herzberg"
    assert n("ＡＢＣ") == "abc"          # 全形轉半形


def test_parse_json_tolerates_wrapping():
    good = '{"concepts": [{"name": "A"}], "relations": []}'
    assert extraction.parse_json(good)["concepts"][0]["name"] == "A"
    assert extraction.parse_json(f"```json\n{good}\n```") is not None
    assert extraction.parse_json("抱歉，我無法") is None
    assert extraction.parse_json('{"concepts": "不是陣列"}') is None
    assert extraction.parse_json('{"concepts": [') is None


def test_similarity_threshold_examples():
    s, t = extraction.similarity, extraction.SIMILAR_THRESHOLD
    assert s("雙因子理論", "雙因子理論模型") >= t
    assert s("保健因子", "激勵因子") < t
    assert s("期望理論", "公平理論") < t


def test_extract_chunk_retries_once_on_bad_json(monkeypatch):
    replies = ["這不是 JSON", '{"concepts": [{"name": "期望理論", "parent": "null", '
               '"description": "..."}, {"name": "期望 理論"}], '
               '"relations": [{"source": "期望理論", "target": "不存在", "type": "包含"}]}']

    async def fake_chat(model, messages, **kw):
        return llm.LLMResult(replies.pop(0), 1, 1, None)

    monkeypatch.setattr(llm, "chat", fake_chat)
    ex = asyncio.run(extraction.extract_chunk("OB", "第9章", "內文"))
    assert [c["name"] for c in ex.concepts] == ["期望理論"]   # 重複的只留一個
    assert ex.concepts[0]["parent"] is None                   # "null" 字串視為沒有
    assert ex.relations == []                                 # 連到沒列出的概念 → 丟掉
    assert ex.tokens_in == 2


def test_extract_chunk_returns_none_after_two_bad_replies(monkeypatch):
    async def fake_chat(model, messages, **kw):
        return llm.LLMResult("還是不是 JSON", 1, 1, None)

    monkeypatch.setattr(llm, "chat", fake_chat)
    assert asyncio.run(extraction.extract_chunk("OB", None, "內文")) is None
