"""把 db/schema.sql 套用到 DATABASE_URL 指向的資料庫。

docker compose 首次啟動時會自動執行 schema.sql；這支腳本是給
「資料庫已存在但還沒有資料表」的情況用的。已有資料表時會直接報錯，不會覆蓋。

用法（在 backend/ 目錄下）：python -m scripts.init_db
"""

import psycopg

from app.config import PROJECT_ROOT, settings


def main() -> None:
    sql = (PROJECT_ROOT / "db" / "schema.sql").read_text(encoding="utf-8")
    with psycopg.connect(settings.database_url) as conn:
        conn.execute(sql)
    print("schema.sql 已套用")


if __name__ == "__main__":
    main()
