"""识别完整 Markdown 表格组的连续文本范围；每组自带表头，不截断单元格。"""

from __future__ import annotations

import re

_SEPARATOR = re.compile(r"\|(?:\s*:?-{3,}:?\s*\|)+\s*$")


def markdown_table_group_ranges_v1(text: str) -> tuple[tuple[int, int], ...] | None:
    """识别完整文本中的带表头行组及可选单行说明；无法完整识别时返回 None，由调用方按整表处理。"""
    lines = text.splitlines(keepends=True)
    position = 0
    offset = 0
    result: list[tuple[int, int]] = []
    while position < len(lines):
        start = offset
        while position < len(lines) and not lines[position].strip():
            offset += len(lines[position])
            position += 1
        if position == len(lines):
            if result:
                result[-1] = (result[-1][0], len(text))
            break
        if not lines[position].lstrip().startswith("|"):
            offset += len(lines[position])
            position += 1
            while position < len(lines) and not lines[position].strip():
                offset += len(lines[position])
                position += 1
        if position + 2 >= len(lines):
            return None
        header = lines[position].strip()
        separator = lines[position + 1].strip()
        if not header.startswith("|") or not header.endswith("|") or not _SEPARATOR.fullmatch(separator):
            return None
        columns = separator.count("|")
        if header.count("|") != columns:
            return None
        offset += len(lines[position]) + len(lines[position + 1])
        position += 2
        rows = 0
        while position < len(lines) and lines[position].strip():
            row = lines[position].strip()
            if not row.startswith("|") or not row.endswith("|") or row.count("|") != columns:
                return None
            rows += 1
            offset += len(lines[position])
            position += 1
        if not rows:
            return None
        # 行尾与其后的空行可能属于同一 token，完整分隔符归前一组。
        while position < len(lines) and not lines[position].strip():
            offset += len(lines[position])
            position += 1
        result.append((start, offset))
    return tuple(result) if result else None
