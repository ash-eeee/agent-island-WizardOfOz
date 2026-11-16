from fastapi import APIRouter

from app import db
from app.config import settings

router = APIRouter()


async def _google_connected() -> bool:
    try:
        row = await db.fetch_one(
            "SELECT 1 AS ok FROM oauth_tokens WHERE provider = %s", ("google",)
        )
        return row is not None
    except Exception:
        return False


@router.get("/health")
async def health() -> dict[str, str]:
    db_ok = await db.ping()
    return {
        "db": "ok" if db_ok else "error",
        "groq": "configured" if settings.groq_api_key else "missing",
        "gemini": "configured" if settings.gemini_api_key else "missing",
        "google": "connected" if db_ok and await _google_connected() else "disconnected",
    }
