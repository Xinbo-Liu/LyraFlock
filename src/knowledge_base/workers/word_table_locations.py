"""按 Word 原件的表格网格定位文字，保留嵌套表、横向跨度和纵向合并。"""

from collections.abc import Iterator
from xml.etree.ElementTree import Element

from pydantic import JsonValue

WORD = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}"


def _children(parent: Element, tag: str) -> Iterator[Element]:
    """展开内容控件等包装元素，遇到下一层表格结构即停止。"""
    pending = list(reversed(parent))
    while pending:
        node = pending.pop()
        if node.tag == WORD + tag:
            yield node
        elif node.tag not in (WORD + "tbl", WORD + "tr", WORD + "tc", WORD + "p"):
            pending.extend(reversed(node))


def _grid_value(element: Element, path: str, default: int) -> int:
    item = element.find(path, {"w": WORD[1:-1]})
    if item is None:
        return default
    value = int(item.get(WORD + "val", str(default)))
    if not default <= value <= 32767:
        raise ValueError("word_table_grid_invalid")
    return value


def document_paragraphs(root: Element) -> Iterator[tuple[Element, dict[str, JsonValue]]]:
    """在原段落顺序中附上最内层单元格位置，空格、合并和嵌表不挤占相邻列。"""
    cells: dict[Element, dict[str, JsonValue]] = {}
    for table_number, table in enumerate(root.iter(WORD + "tbl"), 1):
        previous: dict[tuple[int, int], dict[str, JsonValue]] = {}
        for row_number, row in enumerate(_children(table, "tr"), 1):
            column = 1 + _grid_value(row, "w:trPr/w:gridBefore", 0)
            merged: dict[tuple[int, int], dict[str, JsonValue]] = {}
            for cell in _children(row, "tc"):
                span = _grid_value(cell, "w:tcPr/w:gridSpan", 1)
                location: dict[str, JsonValue] = {"table": table_number, "row": row_number, "column": column}
                if span > 1:
                    location["column_span"] = span
                merge = cell.find(WORD + "tcPr/" + WORD + "vMerge")
                if merge is not None:
                    key = (column, span)
                    origin = location if merge.get(WORD + "val") == "restart" else previous.get(key)
                    if origin is not None:
                        merged[key] = origin
                        start = origin["row"]
                        assert isinstance(start, int)
                        origin["row_span"] = row_number - start + 1
                        if origin is not location:
                            location["merged_from_row"] = start
                cells[cell] = location
                column += span
            previous = merged
    stack: list[tuple[Element, dict[str, JsonValue]]] = [(root, {})]
    while stack:
        node, location = stack.pop()
        location = cells.get(node, location)
        if node.tag == WORD + "p":
            yield node, location
        stack.extend((child, location) for child in reversed(node))
