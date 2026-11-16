"""Gemini embedding：gemini-embedding-001，768 維。"""

import math

from google import genai
from google.genai import types

from app import errors
from app.config import settings
from app.services.retry import with_retry

BATCH_SIZE = 20

_client: genai.Client | None = None


def _get_client() -> genai.Client:
    global _client
    if _client is None:
        if not settings.gemini_api_key:
            raise errors.upstream_error("尚未設定 GEMINI_API_KEY", scope="embedding")
        _client = genai.Client(api_key=settings.gemini_api_key)
    return _client


def _normalize(vec: list[float]) -> list[float]:
    # 768 維的輸出不是單位向量（只有 3072 維才是），自己正規化
    norm = math.sqrt(sum(x * x for x in vec))
    return [x / norm for x in vec] if norm else vec


async def _embed_batch(texts: list[str], task_type: str) -> list[list[float]]:
    client = _get_client()

    async def call():
        return await client.aio.models.embed_content(
            model=settings.embedding_model,
            contents=texts,
            config=types.EmbedContentConfig(
                task_type=task_type,
                output_dimensionality=settings.embedding_dim,
            ),
        )

    try:
        response = await with_retry(
            call,
            # 429、5xx、連線問題才重試；其他 4xx 是請求本身有問題
            should_retry=lambda exc: (c := getattr(exc, "code", None)) is None
            or not isinstance(c, int) or c == 429 or c >= 500,
        )
    except Exception as exc:
        if getattr(exc, "code", None) == 429:
            raise errors.rate_limited(
                "Gemini 額度暫時用完，稍後再試", scope="embedding"
            ) from exc
        raise errors.upstream_error(
            f"Gemini 呼叫失敗：{exc}", scope="embedding"
        ) from exc
    return [_normalize(list(e.values)) for e in response.embeddings]


async def embed_documents(texts: list[str]) -> list[list[float]]:
    """講義段落轉向量，批次送出。"""
    vectors: list[list[float]] = []
    for i in range(0, len(texts), BATCH_SIZE):
        vectors += await _embed_batch(texts[i : i + BATCH_SIZE], "RETRIEVAL_DOCUMENT")
    return vectors


async def embed_query(text: str) -> list[float]:
    """問題轉向量。"""
    return (await _embed_batch([text], "RETRIEVAL_QUERY"))[0]


def to_pgvector(vec: list[float]) -> str:
    """轉成 pgvector 接受的文字格式，SQL 裡用 %s::vector。"""
    return "[" + ",".join(f"{x:.7f}" for x in vec) + "]"
