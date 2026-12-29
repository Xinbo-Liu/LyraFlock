"""规范表格的完整行组编码；原表仍是一份材料，分组不拆单元格或增加表计数。

表头与正文的单元格完整范围必须位于原网格内；正文还须完整属于声明行列组。
重复表头是整表上下文，不受当前正文行列组的局部范围裁剪；组内同格不得兼任表头与正文。
同一材料的全部行组绑定同一原件与工作表，跨组复用的原格必须保持完整字段一致。
每个原格只归属一个主行组；参考表头可跨组复用，但不能重置主格归属或重复形成证据。
"""

from __future__ import annotations

import re
from collections.abc import Iterator, Mapping
from typing import Literal

from agent_contracts.knowledge.markdown_table import markdown_table_group_ranges_v1
from agent_contracts.knowledge.primitives import (
    KnowledgeContractError,
    canonical_json_bytes_v1,
    decode_canonical_json_object_v1,
)
from agent_contracts.runtime.spreadsheet_coordinates import (
    XLSX_MAXIMUM_COLUMN_V1,
    XLSX_MAXIMUM_ROW_V1,
    xlsx_cell_origin_v1,
    xlsx_physical_range_v1,
)

TABLE_ROW_SCHEMA_V1 = "kb.xlsx-row/1"
_FIELDS = frozenset(
    {
        "schema",
        "sheet",
        "sheet_ordinal",
        "row_start",
        "row_end",
        "column_start",
        "column_end",
        "headers",
        "cells",
        "source_digest",
        "formats",
    }
)

type _TableCellV1 = tuple[str, str, str | None, str, bool, int, int]

_NATIVE_CELL = re.compile(rb'\["([A-Z]{1,3}[1-9][0-9]{0,6})","(-?(?:0|[1-9][0-9]*)(?:\.[0-9]*[1-9])?)"')




def is_canonical_table_text_v1(text: str) -> bool:
    """识别本项目规范表格材料的唯一线格式前缀，不执行解析或把损坏表格降级成普通正文。"""
    return text.lstrip("\n").startswith('{"cells":')










def table_row_bytes_v1(value: Mapping[str, object]) -> bytes:
    """编码已核对的表头和完整原行；每格为地址、文本、原数值、格式、公式和跨度七元组。

    参数:
        value（Mapping[str, object]）表示已核原表身份、完整表头、单元格和显式行列范围的规范对象。

    返回:
        bytes: 保留全部原值与显式行列定位的规范 UTF-8 单组字节。
    """
    document = dict(value)
    expanded: dict[str, list[_TableCellV1]] = {}
    for key in ("headers", "cells"):
        items = document[key]
        if not isinstance(items, list):
            raise KnowledgeContractError("canonical_table_cell_fields_invalid")
        # 压缩前核原七字段；后置解码无法找回被真值或默认值省略吞掉的非法输入。
        expanded[key] = [_require_table_cell_v1(cell) for cell in items]
    formats = sorted({cell[3] for cells in expanded.values() for cell in cells})
    document["formats"] = formats
    for key in ("headers", "cells"):
        compact: list[list[object]] = []
        for cell in expanded[key]:
            address, text, literal, number_format, formula, row_span, col_span = cell
            flags = 1 if literal is not None else 2 if formula else 0
            item: list[object] = [address, text]
            index = formats.index(number_format)
            if (index, flags, row_span, col_span) != (0, 0, 1, 1):
                item.extend((index, flags))
            if (row_span, col_span) != (1, 1):
                item.extend((row_span, col_span))
            compact.append(item)
        document[key] = compact
    raw = canonical_json_bytes_v1(document)
    parse_table_row_v1(raw)
    return raw


def parse_table_row_v1(raw: bytes) -> dict[str, object]:
    """同一编码在构建分段和查询事实提取时独立回读，未知列或缺失来源均拒绝。

    参数:
        raw（bytes）表示原编码的完整规范 UTF-8 字节，不做字符修补或宽松 JSON 解码。

    返回:
        dict[str, object]: 已验规范编码并展开原生单元格七元组的完整对象。
    """
    value = dict(decode_canonical_json_object_v1(raw, field_name="canonical_table_row"))
    if set(value) != _FIELDS or value["schema"] != TABLE_ROW_SCHEMA_V1:
        raise KnowledgeContractError("canonical_table_row_fields_invalid")
    if not isinstance(value["sheet"], str) or not value["sheet"]:
        raise KnowledgeContractError("canonical_table_sheet_invalid")
    sheet_ordinal = value["sheet_ordinal"]
    if type(sheet_ordinal) is not int or not 1 <= sheet_ordinal <= 200:
        raise KnowledgeContractError("canonical_table_row_range_invalid")
    row_start, row_end = _table_axis_range_v1(value, axis="row", maximum=XLSX_MAXIMUM_ROW_V1)
    column_start, column_end = _table_axis_range_v1(value, axis="column", maximum=XLSX_MAXIMUM_COLUMN_V1)
    if (
        not isinstance(value["source_digest"], str)
        or re.fullmatch(r"sha256:[0-9a-f]{64}", value["source_digest"]) is None
    ):
        raise KnowledgeContractError("canonical_table_source_digest_invalid")
    formats = value.pop("formats")
    if (
        not isinstance(formats, list)
        or not formats
        or any(not isinstance(x, str) for x in formats)
        or sorted(set(formats)) != formats
    ):
        raise KnowledgeContractError("canonical_table_formats_invalid")
    addresses: set[str] = set()
    for name in ("headers", "cells"):
        cells = value[name]
        if not isinstance(cells, list) or (name == "cells" and not cells):
            raise KnowledgeContractError("canonical_table_cells_invalid")
        expanded: list[list[object]] = []
        for cell in cells:
            if not isinstance(cell, list) or len(cell) not in {2, 4, 6}:
                raise KnowledgeContractError("canonical_table_cell_fields_invalid")
            address, text = cell[:2]
            format_index, flags = cell[2:4] if len(cell) >= 4 else (0, 0)
            if len(cell) == 4 and (format_index, flags) == (0, 0):
                raise KnowledgeContractError("canonical_table_cell_encoding_not_minimal")
            if (
                type(format_index) is not int
                or not 0 <= format_index < len(formats)
                or type(flags) is not int
                or flags not in {0, 1, 2}
            ):
                raise KnowledgeContractError("canonical_table_cell_encoding_invalid")
            row_span, col_span = cell[4:] if len(cell) == 6 else (1, 1)
            if len(cell) == 6 and (row_span, col_span) == (1, 1):
                raise KnowledgeContractError("canonical_table_cell_span_encoding_invalid")
            number_format, formula, literal = formats[format_index], flags == 2, text if flags == 1 else None
            checked = _require_table_cell_v1([address, text, literal, number_format, formula, row_span, col_span])
            if checked[0] in addresses:
                raise KnowledgeContractError("canonical_table_cell_invalid")
            if name == "cells":
                row, column = _canonical_cell_origin_v1(checked[0])
                if not (
                    row_start <= row and row + checked[5] - 1 <= row_end
                    and column_start <= column and column + checked[6] - 1 <= column_end
                ):
                    raise KnowledgeContractError("canonical_table_cell_group_mismatch")
            addresses.add(checked[0])
            expanded.append(list(checked))
        value[name] = expanded
    return value


def _require_table_cell_v1(value: object) -> _TableCellV1:
    """编码原字段与解码展开字段共用七元组合同，不转换类型或选择互斥来源标记。"""
    if not isinstance(value, list) or len(value) != 7:
        raise KnowledgeContractError("canonical_table_cell_fields_invalid")
    address, text, literal, number_format, formula, row_span, col_span = value
    if (
        not isinstance(address, str)
        or not isinstance(text, str)
        or (literal is not None and not isinstance(literal, str))
        or not isinstance(number_format, str)
        or type(formula) is not bool
        or (formula and literal is not None)
        or type(row_span) is not int
        or not 1 <= row_span <= XLSX_MAXIMUM_ROW_V1
        or type(col_span) is not int
        or not 1 <= col_span <= XLSX_MAXIMUM_COLUMN_V1
    ):
        raise KnowledgeContractError("canonical_table_cell_invalid")
    row, column = _canonical_cell_origin_v1(address)
    if xlsx_physical_range_v1(row, column, row_span=row_span, column_span=col_span) is None:
        raise KnowledgeContractError("canonical_table_cell_range_invalid")
    if literal is not None and text != literal:
        raise KnowledgeContractError("canonical_table_numeric_text_mismatch")
    return address, text, literal, number_format, formula, row_span, col_span


def _canonical_cell_origin_v1(address: object) -> tuple[int, int]:
    """复用共享 A1 解析，只在本合同边界映射为既有规范表格错误。"""
    origin = xlsx_cell_origin_v1(address)
    if origin is None:
        raise KnowledgeContractError("canonical_table_cell_invalid")
    return origin


def _table_axis_range_v1(
    value: Mapping[str, object], *, axis: Literal["row", "column"], maximum: int,
) -> tuple[int, int]:
    """从原整数字段形成闭区间，不通过字符串或浮点中转掩盖类型和边界。"""
    start, end = value[f"{axis}_start"], value[f"{axis}_end"]
    if type(start) is not int or type(end) is not int or not 1 <= start <= maximum or not 1 <= end <= maximum:
        raise KnowledgeContractError("canonical_table_row_range_invalid")
    if end < start:
        raise KnowledgeContractError(f"canonical_table_{axis}_range_invalid")
    return start, end


def table_row_scalar_ranges_v1(text: str) -> tuple[tuple[int, int], ...] | None:
    """识别原格行组或自带表头的完整 Markdown 表格组，不在单元格内部切分。

    原格 JSON 行组仅由 LF 分隔，字符串内的 Unicode 分隔符属于原单元格；组间空 LF 行随下一组保留。
    Markdown 行组将完整行尾及空行归前组，避免拆开分词器合并编码的分隔符。

    参数:
        text（str）表示完整原生行组编码或带表头的 Markdown 表格文本。

    返回:
        tuple[tuple[int, int], ...] | None: 完整组的半开 scalar 区间；Markdown 行组无法完整识别时返回 None。
            原生行组编码损坏时抛出 KnowledgeContractError，不回退为普通文本。
    """
    if not is_canonical_table_text_v1(text):
        return markdown_table_group_ranges_v1(text)
    return tuple((start, end) for start, end, _row in iter_table_row_frames_v1(text))




def iter_table_row_frames_v1(text: str) -> Iterator[tuple[int, int, dict[str, object]]]:
    """分段、正文与数值定位共用完整原表合同；每组只解码一次。

    返回原文本中连续覆盖的半开 scalar 区间和已展开行组，空 LF 随下组保留。
    调用方必须消费至结束才能确认整份材料，不得在尾组校验前发布不可撤回的结果。
    """
    source_identity: tuple[object, object, object] | None = None
    source_cells: dict[str, tuple[object, ...]] = {}
    primary_cells: set[str] = set()
    offset = covered_end = 0
    for line in text.split("\n"):
        end = min(len(text), offset + len(line) + 1)
        if line:
            row = parse_table_row_v1(line.encode("utf-8"))
            identity = (row["source_digest"], row["sheet_ordinal"], row["sheet"])
            if source_identity is None:
                source_identity = identity
            elif identity != source_identity:
                raise KnowledgeContractError("canonical_table_row_source_mismatch")
            for name in ("headers", "cells"):
                cells = row[name]
                assert isinstance(cells, list)
                for cell in cells:
                    assert isinstance(cell, list) and isinstance(cell[0], str)
                    # 格式索引属于单组压缩字典；比较已展开原格，不把编码位置当成原件身份。
                    cell_identity = tuple(cell)
                    if source_cells.setdefault(cell[0], cell_identity) != cell_identity:
                        raise KnowledgeContractError("canonical_table_cell_source_mismatch")
                    # 同一原格的引用可重复，主格归属只能登记一次；不能让各出口分别去重掩盖坏材料。
                    if name == "cells":
                        if cell[0] in primary_cells:
                            raise KnowledgeContractError("canonical_table_cell_primary_duplicate")
                        primary_cells.add(cell[0])
            start, covered_end = covered_end, end
            yield start, end, row
        offset = end
    if not covered_end or covered_end != len(text):
        raise KnowledgeContractError("canonical_table_row_coverage_invalid")


def table_row_numeric_positions_v1(
    raw: bytes, row: Mapping[str, object],
) -> tuple[tuple[str, int, int, str], ...]:
    """从已验完整行组定位原数值格；原件真实性由读取或候选形成的 owner 独立核验。

    返回相对当前组的原字节范围，不扫描元数据、表头或公式显示缓存。
    """
    cells = row["cells"]
    assert isinstance(cells, list)
    values = {cell[0]: cell[2] for cell in cells if cell[2] is not None and not cell[4]}
    seen: set[str] = set()
    positions: list[tuple[str, int, int, str]] = []
    for match in _NATIVE_CELL.finditer(raw):
        address, literal = match[1].decode("ascii"), match[2].decode("ascii")
        if values.get(address) != literal:
            continue
        if address in seen:
            raise KnowledgeContractError("knowledge_numeric_position_ambiguous")
        seen.add(address)
        positions.append((address, match.start(2), match.end(2), literal))
    if seen != set(values):
        raise KnowledgeContractError("knowledge_numeric_position_missing")
    return tuple(positions)
