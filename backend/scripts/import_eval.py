"""從 CSV 匯入 RAG 評估題到 eval_questions。

CSV 要有標題列，欄位：
  question            問題
  expected_chunk_ids  正確的段落 id；多個用分號或空白隔開，例如 12;15
  subject             （選填）科目名稱或 subject_id；留空＝不限科目

用法（在 backend/ 目錄下）：
  python -m scripts.import_eval eval.csv            # 加到現有的評估題後面
  python -m scripts.import_eval eval.csv --replace  # 先清空再匯入

段落 id 可以用 python -m scripts.list_chunks 查。
"""

import argparse
import csv
import re
import sys

import psycopg

from app.config import settings


def parse_rows(lines) -> list[dict]:
    """讀 CSV，回傳 [{question, chunk_ids, subject}]。格式有問題就丟 ValueError（指出第幾列）。"""
    reader = csv.DictReader(lines)
    fields = {(f or "").strip() for f in (reader.fieldnames or [])}
    if not {"question", "expected_chunk_ids"} <= fields:
        raise ValueError("CSV 第一列要有 question 和 expected_chunk_ids 兩個欄位")
    rows = []
    for n, raw in enumerate(reader, start=2):
        row = {(k or "").strip(): (v or "").strip() for k, v in raw.items()}
        if not any(row.values()):
            continue
        if not row["question"]:
            raise ValueError(f"第 {n} 列：question 是空的")
        ids = [x for x in re.split(r"[;,\s]+", row["expected_chunk_ids"]) if x]
        if not ids or not all(x.isdigit() for x in ids):
            raise ValueError(f"第 {n} 列：expected_chunk_ids 要是數字，多個用分號隔開")
        rows.append({"question": row["question"], "chunk_ids": [int(x) for x in ids],
                     "subject": row.get("subject", "")})
    return rows


def import_rows(conn, rows: list[dict], replace: bool = False) -> int:
    subjects = {r[1]: r[0] for r in conn.execute("SELECT id, name FROM subjects")}
    subject_ids = set(subjects.values())
    chunk_ids = {r[0] for r in conn.execute("SELECT id FROM chunks")}
    prepared = []
    for i, row in enumerate(rows, start=1):
        s = row["subject"]
        if not s:
            subject_id = None
        elif s in subjects:
            subject_id = subjects[s]
        elif s.isdigit() and int(s) in subject_ids:
            subject_id = int(s)
        else:
            raise ValueError(f"第 {i} 題：找不到科目「{s}」")
        missing = [c for c in row["chunk_ids"] if c not in chunk_ids]
        if missing:
            raise ValueError(f"第 {i} 題：段落 id {missing} 不存在")
        prepared.append((subject_id, row["question"], row["chunk_ids"]))
    if replace:
        conn.execute("DELETE FROM eval_questions")
    for item in prepared:
        conn.execute(
            "INSERT INTO eval_questions (subject_id, question, expected_chunk_ids) VALUES (%s, %s, %s)",
            item,
        )
    return len(prepared)


def main() -> None:
    parser = argparse.ArgumentParser(description="匯入 RAG 評估題")
    parser.add_argument("csv_path")
    parser.add_argument("--replace", action="store_true", help="先清空現有的評估題")
    args = parser.parse_args()
    try:
        with open(args.csv_path, encoding="utf-8-sig", newline="") as f:
            rows = parse_rows(f)
        with psycopg.connect(settings.database_url) as conn:
            n = import_rows(conn, rows, args.replace)
    except (ValueError, OSError) as exc:
        sys.exit(f"匯入失敗：{exc}")
    print(f"匯入了 {n} 題")


if __name__ == "__main__":
    main()
