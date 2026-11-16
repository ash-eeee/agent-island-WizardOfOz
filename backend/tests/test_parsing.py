"""解析與切段。不需要資料庫。"""

import pytest

from app.services import parsing
from app.services.parsing import Block, chunk_blocks, estimate_tokens, parse_markdown

MD = """# 第9章 激勵

開場白。

## 9.2 激勵理論

雙因子理論由赫茲伯格提出。

保健因子不足會造成不滿意。

```python
# 這不是標題
```

### 9.2.1 需求層次

馬斯洛提出五個層次。

## 9.3 應用

工作設計。
"""


def test_markdown_headings_become_paths():
    chunks = chunk_blocks(parse_markdown(MD))
    assert [c.heading for c in chunks] == [
        "第9章 激勵",
        "第9章 激勵 > 9.2 激勵理論",
        "第9章 激勵 > 9.2 激勵理論 > 9.2.1 需求層次",
        "第9章 激勵 > 9.3 應用",
    ]
    assert "雙因子理論" in chunks[1].text and "保健因子" in chunks[1].text
    assert "# 這不是標題" in chunks[1].text       # 程式碼區塊裡的 # 不算標題
    assert all(c.page is None for c in chunks)


def test_long_section_is_split_by_paragraph_under_same_heading():
    blocks = [Block("heading", "長章節", level=1)] + [
        Block("para", "字" * 300) for _ in range(5)
    ]
    chunks = chunk_blocks(blocks, max_tokens=800)
    assert len(chunks) == 3                        # 600 + 600 + 300
    assert {c.heading for c in chunks} == {"長章節"}
    assert all(c.token_count <= 800 for c in chunks)


def test_single_huge_paragraph_is_split_by_sentence():
    text = "".join(f"這是第{i}句話，內容很長很長很長很長。" for i in range(200))
    chunks = chunk_blocks([Block("para", text)], max_tokens=200)
    assert len(chunks) > 1
    assert all(c.token_count <= 200 for c in chunks)
    assert "".join(c.text for c in chunks).replace("\n", "") == text
    assert all(c.text.endswith("。") for c in chunks)


def test_heading_level_skip_does_not_break_path():
    blocks = parse_markdown("# A\n\n### C\n\n內容\n\n## B\n\n內容二\n")
    chunks = chunk_blocks(blocks)
    assert [c.heading for c in chunks] == ["A > C", "A > B"]


def test_estimate_tokens():
    assert estimate_tokens("雙因子理論") == 5
    assert estimate_tokens("hello world!") == 3     # 11 個非空白字元 ≈ 3
    assert estimate_tokens("") == 0


def test_docx_heading_styles(tmp_path):
    import docx

    d = docx.Document()
    d.add_heading("第3章 動機", level=1)
    d.add_paragraph("引言段落。")
    d.add_heading("3.1 期望理論", level=2)
    d.add_paragraph("期望、工具、價值。")
    table = d.add_table(rows=1, cols=2)
    table.rows[0].cells[0].text = "因子"
    table.rows[0].cells[1].text = "例子"
    path = tmp_path / "a.docx"
    d.save(str(path))

    chunks = chunk_blocks(parsing.parse_file(path, "docx"))
    assert [c.heading for c in chunks] == ["第3章 動機", "第3章 動機 > 3.1 期望理論"]
    assert "因子 | 例子" in chunks[1].text


def test_pdf_headings_by_font_size_and_pages(tmp_path):
    import pymupdf

    pdf = pymupdf.open()
    p1 = pdf.new_page()
    p1.insert_text((72, 80), "Chapter 9 Motivation", fontsize=24)
    p1.insert_text((72, 130), "Motivation explains why people act.", fontsize=11)
    p1.insert_text((72, 150), "It has direction, intensity and persistence.", fontsize=11)
    p2 = pdf.new_page()
    p2.insert_text((72, 80), "9.2 Two-Factor Theory", fontsize=16)
    p2.insert_text((72, 130), "Hygiene factors prevent dissatisfaction.", fontsize=11)
    path = tmp_path / "a.pdf"
    pdf.save(str(path))
    pdf.close()

    chunks = chunk_blocks(parsing.parse_file(path, "pdf"))
    assert [(c.heading, c.page) for c in chunks] == [
        ("Chapter 9 Motivation", 1),
        ("Chapter 9 Motivation > 9.2 Two-Factor Theory", 2),
    ]
    assert "direction" in chunks[0].text


def test_empty_document_raises(tmp_path):
    path = tmp_path / "empty.md"
    path.write_text("# 只有標題\n", encoding="utf-8")
    with pytest.raises(parsing.ParseError):
        parsing.parse_file(path, "md")
