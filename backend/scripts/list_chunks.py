"""列出段落 id，準備 RAG 評估題時用來查「正確的段落」是哪一個。

用法（在 backend/ 目錄下）：
  python -m scripts.list_chunks                 # 全部
  python -m scripts.list_chunks 雙因子           # 只列標題或內文包含這個詞的段落
"""

import sys

import psycopg

from app.config import settings


def main() -> None:
    keyword = sys.argv[1] if len(sys.argv) > 1 else None
    with psycopg.connect(settings.database_url) as conn:
        rows = conn.execute(
            """SELECT ch.id, s.name, d.filename, ch.page, ch.heading, ch.text
               FROM chunks ch
               JOIN documents d ON d.id = ch.document_id
               JOIN subjects s ON s.id = d.subject_id
               WHERE %(k)s::text IS NULL
                  OR ch.text ILIKE '%%' || %(k)s || '%%'
                  OR ch.heading ILIKE '%%' || %(k)s || '%%'
               ORDER BY d.id, ch.chunk_index""",
            {"k": keyword},
        ).fetchall()
    for cid, subject, filename, page, heading, text in rows:
        where = filename + (f" p.{page}" if page is not None else "")
        preview = " ".join(text.split())[:50]
        print(f"{cid:>5}  [{subject}] {where}｜{heading or '（無標題）'}\n       {preview}")
    print(f"\n共 {len(rows)} 段")


if __name__ == "__main__":
    main()
