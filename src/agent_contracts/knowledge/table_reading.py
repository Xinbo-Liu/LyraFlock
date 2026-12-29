"""把核验过的电子表格行投影为可读单元格，保留原坐标和公式显示值。"""

from collections.abc import Mapping
from dataclasses import dataclass

import agent_contracts.knowledge.table as knowledge_table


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
    subject = f"{row['sheet']}，第 {row['row_start']}—{row['row_end']} 行"
    lines: list[str] = []
    positions: list[tuple[str, int, int]] = []
    offset = len(subject) + 1
    for values, label in ((headers, "参考单元格（按原坐标）："), (cells, "本行单元格：")):
        if not values:
            continue
        if headers:
            lines.append(label)
            offset += len(label) + 1
        for address, value, _literal, _format, formula, rows, columns in values:
            suffix = "（公式显示值）" if formula else ""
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


def readable_material_text_v1(text: str) -> str:
    """预览、拟稿和证据核对共用可读表达；每个规范行组只解析一次并完整核验整份材料。"""
    if not knowledge_table.is_canonical_table_text_v1(text):
        return text
    readings = [
        parsed_table_row_reading_v1(row)
        for _start, _end, row in knowledge_table.iter_table_row_frames_v1(text)
    ]
    return "\n\n".join(item.text for item in readings)
