"""把核验过的电子表格行投影为可读单元格，保留原坐标和公式显示值。"""

from collections.abc import Mapping, Sequence
from dataclasses import dataclass

import agent_contracts.knowledge.table as knowledge_table
from agent_contracts.runtime.spreadsheet_coordinates import xlsx_cell_origin_v1

_HEADERS = "参考单元格（按原坐标）："
_CELLS = "本行单元格："
_FORMULA = "（公式显示值）"


def _subject(sheet: object, first: object, last: object) -> str:
    return f"{sheet}，第 {first}—{last} 行"


@dataclass(frozen=True, slots=True)
class TableRowReadingV1:
    """原行和解析器上下文的可读投影；保留坐标，不把推定表头当作已确认字段。"""

    text: str
    subject: str
    has_header_context: bool
    cell_addresses: frozenset[str]
    header_addresses: frozenset[str]
    cell_text_ranges: tuple[tuple[str, int, int], ...]
    single_row: bool


def table_row_reading_v1(text: str) -> TableRowReadingV1 | None:
    """解读一个完整原生行组；普通文本表格保持原样，规范表格的坏编码不得降级展示。"""
    if not knowledge_table.is_canonical_table_text_v1(text):
        return None
    return parsed_table_row_reading_v1(knowledge_table.parse_table_row_v1(text.strip("\n").encode("utf-8")))


def parsed_table_row_reading_v1(row: Mapping[str, object]) -> TableRowReadingV1:
    """把唯一解析入口已展开的行组投影为可读文本，不重新解释线格式。"""
    headers, cells = row["headers"], row["cells"]
    assert isinstance(headers, list) and isinstance(cells, list)
    # XLSX 列头标记来自解析器的表块首行规则，不证明该格内容是后续行的字段名。
    subject = _subject(row["sheet"], row["row_start"], row["row_end"])
    lines: list[str] = []
    positions: list[tuple[str, int, int]] = []
    offset = len(subject) + 1
    for values, label in ((headers, _HEADERS), (cells, _CELLS)):
        if not values:
            continue
        if headers:
            lines.append(label)
            offset += len(label) + 1
        for address, value, _literal, _format, formula, rows, columns in values:
            suffix = _FORMULA if formula else ""
            span = f"（跨 {rows} 行、{columns} 列）" if (rows, columns) != (1, 1) else ""
            prefix = f"{address} · "
            line = f"{prefix}{value}{suffix}{span}"
            positions.append((address, offset + len(prefix), offset + len(prefix) + len(value)))
            lines.append(line)
            offset += len(line) + 1
    return TableRowReadingV1(
        subject + "\n" + "\n".join(lines),
        subject,
        bool(headers),
        frozenset(cell[0] for cell in cells),
        frozenset(cell[0] for cell in headers),
        tuple(positions),
        row["row_start"] == row["row_end"] and all(
            (rows, columns) == (1, 1) for group in (headers, cells) for *_, rows, columns in group),
    )


def single_row_excerpts_v1(
    text: str, sheet: str, row: int, ranges: Sequence[object],
) -> tuple[tuple[str, int, int], ...] | None:
    """逐段核对完整单行投影，返回含地址的摘录区间。值内可有换行和仿坐标文本，不按行拆值。"""
    subject = _subject(sheet, row, row)
    if not text.startswith(subject):
        return None
    offset = len(subject)
    excerpts: list[tuple[str, int, int]] = []
    seen: set[str] = set()
    body = False
    for cell in ranges:
        if not isinstance(cell, list) or len(cell) != 3:
            return None
        address, first, last = cell
        if (not isinstance(address, str) or address in seen or not (pos := xlsx_cell_origin_v1(address))
                or type(first) is not int or type(last) is not int or not offset < first <= last <= len(text)
                or pos[0] > row or body and pos[0] != row):
            return None
        # 有参照格时，参照区和数据区各有一个标题。无参照格时，两者都省略。
        separator = "\n"
        if not seen and pos[0] < row:
            separator += _HEADERS + "\n"
        elif seen and not body and pos[0] == row:
            separator += _CELLS + "\n"
        if text[offset:first] != f"{separator}{address} · ":
            return None
        seen.add(address)
        body = pos[0] == row
        if text[first:last].strip():
            excerpts.append((address, offset + len(separator), last))
        offset = last + len(_FORMULA) if text.startswith(_FORMULA, last) else last
    # 连续阅读可以保留行组之间的两个换行符。
    return tuple(excerpts) if body and text[offset:] in ("", "\n\n") else None


def readable_material_text_v1(text: str) -> str:
    """预览、拟稿和证据核对共用可读表达；每个规范行组只解析一次并完整核验整份材料。"""
    if not knowledge_table.is_canonical_table_text_v1(text):
        return text
    readings = [
        parsed_table_row_reading_v1(row)
        for _start, _end, row in knowledge_table.iter_table_row_frames_v1(text)
    ]
    return "\n\n".join(item.text for item in readings)
