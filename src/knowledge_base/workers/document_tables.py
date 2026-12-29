"""按 Docling 单元格生成带表头的完整行组，并以页序、版面和标题识别 PDF 续表。"""

from __future__ import annotations

import html
import math
from dataclasses import dataclass, replace

from agent_contracts.knowledge.primitives import KnowledgeContractError


@dataclass(frozen=True)
class _Cell:
    row: int
    column: int
    rows: int
    columns: int
    text: str
    header: bool


@dataclass(frozen=True)
class _PageTable:
    page: int
    left: float
    right: float
    top: float
    bottom: float
    width: float
    height: float
    columns: int
    column_bounds: tuple[tuple[float, float] | None, ...]
    headers: tuple[str, ...]
    title: str
    header_page: int


class DocumentTableProjectionV1:
    """每份文档持有一个顺序投影器；正文或新标题会终止上一表的续表关系。"""

    def __init__(self, document: object) -> None:
        self._document = document
        self._previous: _PageTable | None = None

    def observe(self, item: object, label: str) -> None:
        """忽略页眉页脚和重复表题，其余实际内容阻断跨页继承。"""
        if label in {"page_header", "page_footer"}:
            return
        text = str(getattr(item, "text", "")).strip()
        if label == "caption" and self._previous and text == self._previous.title:
            return
        self._previous = None

    def text(self, item: object) -> str | None:
        """缺少结构时交由原导出入口；存在结构时不以首条正文冒充表头。"""
        data = getattr(item, "data", None)
        raw_cells = getattr(data, "table_cells", None)
        if not isinstance(raw_cells, list) or not raw_cells:
            self._previous = None
            return None
        rows, columns = getattr(data, "num_rows", None), getattr(data, "num_cols", None)
        if type(rows) is not int or type(columns) is not int or rows <= 0 or columns <= 0:
            raise KnowledgeContractError("document_table_grid_invalid")
        cells = tuple(_cell(value, rows=rows, columns=columns) for value in raw_cells)
        title = _caption(item, self._document)
        location = _page_table(item, self._document, columns=columns, title=title)
        headers = _headers(cells, columns)
        previous = self._previous
        mapping = (_continuation_columns(previous, location)
                   if not any(headers) and not title and previous is not None and location is not None else None)
        # 合并格不能跨越被省略的列；该情况缺少足够结构证据，保留原网格。
        if mapping is not None and any(
            mapping[cell.column + cell.columns - 1] - mapping[cell.column] + 1 != cell.columns for cell in cells
        ):
            mapping = None
        continued = mapping is not None
        if continued:
            assert previous is not None and location is not None and mapping is not None
            cells = tuple(replace(cell, column=mapping[cell.column]) for cell in cells)
            bounds = list(previous.column_bounds)
            for original, mapped in enumerate(mapping):
                bounds[mapped] = location.column_bounds[original]
            columns = previous.columns
            location = replace(location, columns=columns, column_bounds=tuple(bounds))
            headers = previous.headers
            title = previous.title
            header_page = previous.header_page
        else:
            header_page = location.page if location else 0
        if location:
            self._previous = _PageTable(
                location.page, location.left, location.right, location.top, location.bottom,
                location.width, location.height, columns, location.column_bounds, headers, title, header_page,
            ) if any(headers) else None
        else:
            self._previous = None
        headings = headers if any(headers) else tuple(f"列 {index + 1}" for index in range(columns))
        description = title
        if location:
            suffix = f"第 {location.page} 页"
            if continued:
                suffix += f"，续表，表头见第 {header_page} 页"
            description = f"{title}（{suffix}）"
        return _row_groups(cells, columns=columns, headings=headings, description=description)


def _cell(value: object, *, rows: int, columns: int) -> _Cell:
    row, col = getattr(value, "start_row_offset_idx", None), getattr(value, "start_col_offset_idx", None)
    row_span, col_span = getattr(value, "row_span", None), getattr(value, "col_span", None)
    text, header = getattr(value, "text", None), getattr(value, "column_header", False)
    if (type(row) is not int or type(col) is not int or type(row_span) is not int or type(col_span) is not int
            or row < 0 or col < 0 or row_span <= 0 or col_span <= 0 or row + row_span > rows
            or col + col_span > columns or not isinstance(text, str) or type(header) is not bool):
        raise KnowledgeContractError("document_table_cell_invalid")
    return _Cell(row, col, row_span, col_span, text, header)


def _headers(cells: tuple[_Cell, ...], columns: int) -> tuple[str, ...]:
    levels: list[list[str]] = [[] for _ in range(columns)]
    for cell in sorted(cells, key=lambda value: (value.row, value.column)):
        if cell.header:
            for column in range(cell.column, cell.column + cell.columns):
                if cell.text and cell.text not in levels[column]:
                    levels[column].append(cell.text)
    return tuple(" / ".join(values) for values in levels)


def _caption(item: object, document: object) -> str:
    captions = getattr(item, "captions", ())
    values: list[str] = []
    for ref in captions:
        resolve = getattr(ref, "resolve", None)
        resolved = resolve(document) if callable(resolve) else None
        text = getattr(resolved, "text", None)
        if isinstance(text, str) and text.strip():
            values.append(" ".join(text.splitlines()))
    return " ".join(values)


def _page_table(item: object, document: object, *, columns: int, title: str) -> _PageTable | None:
    origins = getattr(item, "prov", None)
    pages = getattr(document, "pages", None)
    if not isinstance(origins, list) or len(origins) != 1 or not isinstance(pages, dict):
        return None
    page = getattr(origins[0], "page_no", None)
    page_item = pages.get(page)
    size = getattr(page_item, "size", None)
    bbox = getattr(origins[0], "bbox", None)
    values = tuple(getattr(bbox, field, None) for field in ("l", "r", "t", "b")) + (
        getattr(size, "width", None), getattr(size, "height", None),
    )
    coordinates = tuple(_coordinate(value) for value in values)
    if type(page) is not int or any(value is None for value in coordinates):
        return None
    left, right, top, bottom, width, height = (value for value in coordinates if value is not None)
    if width <= 0 or height <= 0 or right <= left:
        return None
    origin = getattr(getattr(bbox, "coord_origin", None), "value", None)
    if origin == "BOTTOMLEFT":
        top, bottom = height - top, height - bottom
    elif origin != "TOPLEFT":
        return None
    bounds: list[tuple[float, float] | None] = [None] * columns
    for cell in getattr(getattr(item, "data", None), "table_cells", ()):
        column = getattr(cell, "start_col_offset_idx", None)
        cell_box = getattr(cell, "bbox", None)
        start, end = (_coordinate(getattr(cell_box, name, None)) for name in ("l", "r"))
        if (type(column) is int and 0 <= column < columns and start is not None and end is not None
                and start < end and getattr(cell, "col_span", None) == 1):
            current = bounds[column]
            bounds[column] = (start, end) if current is None else (min(current[0], start), max(current[1], end))
    return _PageTable(page, left, right, top, bottom, width, height, columns, tuple(bounds), (), title, page)


def _coordinate(value: object) -> float | None:
    if isinstance(value, bool) or not isinstance(value, int | float) or not math.isfinite(value):
        return None
    return float(value)


def _continuation_columns(previous: _PageTable, current: _PageTable) -> tuple[int, ...] | None:
    """相邻页同宽续表按唯一列位置接续；解析器省略的空列仍保留空白，不补写正文。"""
    tolerance = min(previous.width, current.width) * 0.01
    if not (current.page == previous.page + 1 and current.columns <= previous.columns
            and abs(current.left - previous.left) <= tolerance
            and abs(current.right - previous.right) <= tolerance
            and abs(current.width - previous.width) <= tolerance
            and previous.bottom >= previous.height * 0.85 and current.top <= current.height * 0.15):
        return None
    mapping: list[int] = []
    for current_bounds in current.column_bounds:
        matches = [index for index, previous_bounds in enumerate(previous.column_bounds)
                   if _column_aligned(previous_bounds, current_bounds, tolerance)]
        if len(matches) != 1 or (mapping and matches[0] <= mapping[-1]):
            return None
        mapping.append(matches[0])
    return tuple(mapping)


def _column_aligned(first: tuple[float, float] | None, second: tuple[float, float] | None, tolerance: float) -> bool:
    """Docling 给出文字框而非网格边界；每列须保持左对齐、右对齐或居中位置之一。"""
    if first is None or second is None:
        return False
    return (abs(first[0] - second[0]) <= tolerance or abs(first[1] - second[1]) <= tolerance
            or abs((first[0] + first[1] - second[0] - second[1]) / 2) <= tolerance)


def _escaped(value: str) -> str:
    normalized = value.replace("\r\n", "\n").replace("\r", "\n")
    return html.escape(normalized, quote=False).replace("|", "&#124;").replace("\n", "<br>")


def _row_groups(
    cells: tuple[_Cell, ...], *, columns: int, headings: tuple[str, ...], description: str,
) -> str:
    """跨行单元格关联的原行成组；各组重复完整表头，保持一个原表材料和连续分段边界。"""
    bodies = sorted((cell for cell in cells if not cell.header), key=lambda cell: (cell.row, cell.column))
    header = "| " + " | ".join(_escaped(value) for value in headings) + " |\n"
    separator = "| " + " | ".join("---" for _ in range(columns)) + " |\n"
    prefix = (_escaped(description) + "\n\n" if description else "") + header + separator
    if not bodies:
        return prefix
    groups: list[str] = []
    position = 0
    while position < len(bodies):
        start = bodies[position].row
        end = start + bodies[position].rows
        members: list[_Cell] = []
        while position < len(bodies) and bodies[position].row < end:
            member = bodies[position]
            members.append(member)
            end = max(end, member.row + member.rows)
            position += 1
        lines: list[str] = []
        for row in range(start, end):
            values = [""] * columns
            occupied: set[int] = set()
            for cell in members:
                if cell.row <= row < cell.row + cell.rows:
                    for column in range(cell.column, cell.column + cell.columns):
                        if column in occupied:
                            raise KnowledgeContractError("document_table_cell_overlap")
                        occupied.add(column)
                        values[column] = _escaped(cell.text)
            lines.append("| " + " | ".join(values) + " |")
        groups.append(prefix + "\n".join(lines))
    return "\n\n".join(groups)
