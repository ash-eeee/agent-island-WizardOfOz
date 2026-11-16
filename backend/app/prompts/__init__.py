"""所有 prompt 都是這個目錄下獨立的 .md 檔，不寫死在程式裡。"""

from functools import cache
from pathlib import Path

_DIR = Path(__file__).parent


@cache
def load(name: str) -> str:
    return (_DIR / f"{name}.md").read_text(encoding="utf-8")


def render(name: str, **values: str) -> str:
    """把 {key} 換成對應的值。不用 str.format，因為 prompt 裡有 JSON 的大括號。"""
    text = load(name)
    for key, value in values.items():
        text = text.replace("{" + key + "}", value)
    return text
