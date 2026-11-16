"""從環境變數讀設定。金鑰只存在專案根目錄的 .env，不寫在程式裡。"""

from pathlib import Path

from pydantic_settings import BaseSettings, SettingsConfigDict

# backend/app/config.py → 專案根目錄
PROJECT_ROOT = Path(__file__).resolve().parents[2]


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=PROJECT_ROOT / ".env",
        env_file_encoding="utf-8",
        extra="ignore",  # .env 裡還有 docker-compose 用的 POSTGRES_* 變數
    )

    database_url: str = "postgresql://oz:change-me@127.0.0.1:5432/oz_island"
    groq_api_key: str = ""
    gemini_api_key: str = ""
    google_client_secret_file: str = ""
    frontend_origin: str = "http://127.0.0.1:5500"
    upload_dir: str = "./uploads"

    # 模型 id（AISuite 的寫法是「provider:model」）
    model_main: str = "groq:openai/gpt-oss-120b"
    model_extract: str = "groq:openai/gpt-oss-20b"
    embedding_model: str = "gemini-embedding-001"
    embedding_dim: int = 768

    @property
    def upload_path(self) -> Path:
        """上傳目錄的絕對路徑；相對路徑以專案根目錄為準。"""
        p = Path(self.upload_dir)
        return p if p.is_absolute() else PROJECT_ROOT / p


settings = Settings()
