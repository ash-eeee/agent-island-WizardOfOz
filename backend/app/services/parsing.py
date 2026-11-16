"""解析 PDF / DOCX / MD，並依標題切段。

流程：parse_file() → 一串 Block（標題或段落）→ chunk_blocks() → 一串 Chunk。
"""

import re
from collections import Counter
from dataclasses import dataclass
from pathlib import Path

MAX_TOKENS = 800
MAX_LEVEL = 3
HEADING_MAX_CHARS = 80


@dataclass
class Block:
    kind: str            # 'heading' 或 'para'
    text: str
    level: int = 0       # heading 才有：1 最大
    page: int | None = None
    block_no: int | None = None  # PDF 用：所在的文字區塊


@dataclass
class Chunk:
    heading: str | None  # 標題路徑，例如「第9章 > 9.2 激勵理論」
    text: str
    page: int | None
    token_count: int


class ParseError(Exception):
    pass


# ---------------------------------------------------------------- token 估算

_CJK = re.compile(r"[㐀-鿿豈-﫿぀-ヿ가-힯]")


def estimate_tokens(text: str) -> int:
    """粗估 token 數：中日韓文字一字一個，其餘約四個字元一個。"""
    cjk = len(_CJK.findall(text))
    other = len(re.sub(r"\s+", "", _CJK.sub("", text)))
    return cjk + (other + 3) // 4


# ---------------------------------------------------------------- Markdown

_MD_HEADING = re.compile(r"^(#{1,6})\s+(.+?)\s*#*\s*$")


def parse_markdown(text: str) -> list[Block]:
    blocks: list[Block] = []
    buf: list[str] = []
    in_fence = False

    def flush() -> None:
        if buf:
            blocks.append(Block("para", "\n".join(buf).strip()))
            buf.clear()

    for line in text.splitlines():
        if line.lstrip().startswith(("```", "~~~")):
            in_fence = not in_fence
            buf.append(line)
            continue
        m = None if in_fence else _MD_HEADING.match(line)
        if m:
            flush()
            blocks.append(Block("heading", m.group(2).strip(), level=len(m.group(1))))
        elif not line.strip() and not in_fence:
            flush()
        else:
            buf.append(line.rstrip())
    flush()
    return [b for b in blocks if b.text]


# ---------------------------------------------------------------- DOCX

_DOCX_HEADING = re.compile(r"^(?:heading|標題)\s*(\d)$", re.IGNORECASE)


def parse_docx(path: Path) -> list[Block]:
    import docx
    from docx.table import Table
    from docx.text.paragraph import Paragraph

    document = docx.Document(str(path))
    blocks: list[Block] = []
    for item in document.iter_inner_content():
        if isinstance(item, Paragraph):
            text = item.text.strip()
            if not text:
                continue
            style = (item.style.name or "") if item.style is not None else ""
            m = _DOCX_HEADING.match(style.strip())
            if m:
                blocks.append(Block("heading", text, level=int(m.group(1))))
            elif style.strip().lower() == "title":
                blocks.append(Block("heading", text, level=1))
            else:
                blocks.append(Block("para", text))
        elif isinstance(item, Table):
            rows = []
            for row in item.rows:
                cells = [c.text.strip() for c in row.cells]
                rows.append(" | ".join(cells))
            text = "\n".join(r for r in rows if r.strip(" |"))
            if text:
                blocks.append(Block("para", text))
    return blocks


# ---------------------------------------------------------------- PDF


def _join_lines(lines: list[str]) -> str:
    """把同一段的多行接起來：中文之間不加空白，其餘加一個空白。"""
    out = ""
    for line in lines:
        line = line.strip()
        if not line:
            continue
        if out and not (_CJK.match(out[-1]) or _CJK.match(line[0])):
            out += " "
        out += line
    return out


def parse_pdf(path: Path) -> list[Block]:
    """依字體大小與粗體判斷標題層級，並記錄頁碼。"""
    import pymupdf

    # 先收集每一行：(頁碼, 區塊編號, 文字, 字體大小, 是否全粗體)
    lines: list[tuple[int, int, str, float, bool]] = []
    size_chars: Counter[float] = Counter()
    with pymupdf.open(str(path)) as pdf:
        for page_no, page in enumerate(pdf, start=1):
            data = page.get_text("dict")
            for block_no, block in enumerate(data.get("blocks", [])):
                if block.get("type") != 0:
                    continue
                for line in block.get("lines", []):
                    spans = [s for s in line.get("spans", []) if s["text"].strip()]
                    if not spans:
                        continue
                    text = "".join(s["text"] for s in line["spans"]).strip()
                    size = round(max(s["size"] for s in spans) * 2) / 2
                    bold = all(
                        (s["flags"] & 16) or "bold" in s["font"].lower() for s in spans
                    )
                    lines.append((page_no, block_no, text, size, bold))
                    size_chars[size] += len(text)

    if not lines:
        raise ParseError("解析不到文字（可能是掃描的圖片 PDF）")

    body_size = size_chars.most_common(1)[0][0]

    def heading_kind(text: str, size: float, bold: bool) -> float | None:
        """是標題就回傳用來排層級的大小，否則 None。"""
        if len(text) > HEADING_MAX_CHARS:
            return None
        if size >= body_size * 1.15:
            return size
        if bold and size >= body_size and len(text) <= 40:
            return body_size  # 和內文一樣大的粗體：最低一層
        return None

    heading_sizes = sorted(
        {h for (_, _, t, s, b) in lines if (h := heading_kind(t, s, b)) is not None},
        reverse=True,
    )
    level_of = {s: min(i + 1, MAX_LEVEL) for i, s in enumerate(heading_sizes)}

    blocks: list[Block] = []
    para: list[str] = []
    para_key: tuple[int, int] | None = None

    def flush() -> None:
        nonlocal para_key
        if para and para_key is not None:
            text = _join_lines(para)
            if text:
                blocks.append(Block("para", text, page=para_key[0]))
        para.clear()
        para_key = None

    for page_no, block_no, text, size, bold in lines:
        h = heading_kind(text, size, bold)
        if h is not None:
            flush()
            # 同一個區塊裡連續的標題行（標題太長換行）接成一個
            last = blocks[-1] if blocks else None
            if (
                last is not None and last.kind == "heading"
                and last.page == page_no and last.level == level_of[h]
                and last.block_no == block_no
            ):
                last.text = _join_lines([last.text, text])
            else:
                blocks.append(Block("heading", text, level=level_of[h],
                                    page=page_no, block_no=block_no))
            continue
        if para_key != (page_no, block_no):
            flush()
            para_key = (page_no, block_no)
        para.append(text)
    flush()
    return blocks


# ---------------------------------------------------------------- 切段

_SENTENCE_END = re.compile(r"(?<=[。！？!?；;\n])|(?<=\.)\s")


def _split_long(text: str, max_tokens: int) -> list[str]:
    """單一段落超過上限時，依句子切；句子本身還是太長就硬切。"""
    pieces: list[str] = []
    cur = ""
    for sentence in (s for s in _SENTENCE_END.split(text) if s and s.strip()):
        while estimate_tokens(sentence) > max_tokens:
            cut = max(1, len(sentence) * max_tokens // estimate_tokens(sentence))
            if cur:
                pieces.append(cur)
                cur = ""
            pieces.append(sentence[:cut])
            sentence = sentence[cut:]
        if cur and estimate_tokens(cur + sentence) > max_tokens:
            pieces.append(cur)
            cur = sentence
        else:
            cur += sentence
    if cur.strip():
        pieces.append(cur)
    return [p.strip() for p in pieces if p.strip()]


def chunk_blocks(blocks: list[Block], max_tokens: int = MAX_TOKENS) -> list[Chunk]:
    """依標題切段；同一標題下太長時再依段落切開。"""
    chunks: list[Chunk] = []
    path: list[str] = []            # 目前的標題路徑
    cur: list[str] = []
    cur_page: int | None = None
    cur_tokens = 0

    def heading() -> str | None:
        return " > ".join(path) if path else None

    def flush() -> None:
        nonlocal cur_page, cur_tokens
        if cur:
            text = "\n\n".join(cur)
            chunks.append(Chunk(heading(), text, cur_page, estimate_tokens(text)))
        cur.clear()
        cur_page, cur_tokens = None, 0

    for block in blocks:
        if block.kind == "heading":
            flush()
            level = max(1, block.level)
            # 層級跳號（例如 # 之後直接 ###）時，不留空位
            path[:] = path[: min(level - 1, len(path))] + [block.text]
            continue
        for piece in _split_long(block.text, max_tokens) if estimate_tokens(
            block.text
        ) > max_tokens else [block.text]:
            tokens = estimate_tokens(piece)
            if cur and cur_tokens + tokens > max_tokens:
                flush()
            if not cur:
                cur_page = block.page
            cur.append(piece)
            cur_tokens += tokens
    flush()
    return chunks


# ---------------------------------------------------------------- 入口

FILE_TYPES = {".pdf": "pdf", ".docx": "docx", ".md": "md"}


def parse_file(path: Path, file_type: str) -> list[Block]:
    if file_type == "pdf":
        blocks = parse_pdf(path)
    elif file_type == "docx":
        blocks = parse_docx(path)
    elif file_type == "md":
        blocks = parse_markdown(path.read_text(encoding="utf-8", errors="replace"))
    else:
        raise ParseError(f"不支援的格式：{file_type}")
    if not any(b.kind == "para" for b in blocks):
        raise ParseError("文件裡沒有可用的內文")
    return blocks
