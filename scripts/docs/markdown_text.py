"""从 Markdown 语法节点提取可见文字、标题层级和文档内唯一的章节锚点。"""

import re
import unicodedata
from collections.abc import Iterable, Iterator
from itertools import pairwise

from markdown_it.token import Token


def inline_text(inline: Token) -> str:
    """保留文字、行内代码与图片的替代文字，用空格连接换行。"""
    pieces: list[str] = []
    for token in inline.children or ():
        if token.type in {"text", "code_inline"}:
            pieces.append(token.content)
        elif token.type in {"softbreak", "hardbreak"}:
            pieces.append(" ")
        elif token.type == "image":
            pieces.append(inline_text(token))
    return "".join(pieces)


def iter_heading_sections(tokens: Iterable[Token]) -> Iterator[tuple[int, int, str]]:
    """按源码顺序交付标题，在基础锚点或数字后缀重名时选用下一个空闲值。"""
    used: set[str] = set()
    suffixes: dict[str, int] = {}
    for heading, inline in pairwise(tokens):
        if heading.type != "heading_open" or heading.map is None:
            continue
        text = inline_text(inline).strip().casefold()
        kept = "".join(char for char in text if char in " -_" or unicodedata.category(char)[0] not in "CPS")
        base = re.sub(r"\s+", "-", kept).strip("-")
        if not base:
            continue
        slug = base
        suffix = suffixes.get(base, 1)
        while slug in used:
            slug = f"{base}-{suffix}"
            suffix += 1
        suffixes[base] = suffix
        used.add(slug)
        yield heading.map[0] + 1, int(heading.tag[1:]), slug
