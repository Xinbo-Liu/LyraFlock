"""规范行组只允许一个地址对应一份原格；编码、回读与正文投影共用来源合同。"""

from __future__ import annotations

from collections.abc import Callable

import pytest

from agent_contracts.knowledge.primitives import KnowledgeContractError, canonical_json_bytes_v1
from agent_contracts.knowledge.table import (
    TABLE_ROW_SCHEMA_V1,
    parse_table_row_v1,
    table_row_bytes_v1,
    table_row_scalar_ranges_v1,
)
from agent_contracts.knowledge.table_reading import readable_material_text_v1, table_row_reading_v1
from knowledge_base.domain.analysis.table_rows import table_cell_texts_v1


def _document(*, headers: list[list[object]], cells: list[list[object]]) -> dict[str, object]:
    """声明足以容纳测试跨度的原行组；每个用例仍须显式提供真实七字段。"""
    return {
        "schema": TABLE_ROW_SCHEMA_V1, "sheet": "数据", "sheet_ordinal": 1,
        "source_digest": "sha256:" + "a" * 64,
        "row_start": 1, "row_end": 3, "column_start": 1, "column_end": 3,
        "headers": headers, "cells": cells,
    }


def _decode(text: str) -> object:
    """直接回读持久化字节，避免生产编码器先行拒绝而掩盖消费入口漏洞。"""
    return parse_table_row_v1(text.encode("utf-8"))


_READERS: tuple[Callable[[str], object], ...] = (
    _decode, table_row_reading_v1, table_row_scalar_ranges_v1,
    table_cell_texts_v1, readable_material_text_v1,
)


@pytest.mark.parametrize("header", (
    ["A1", "100", None, "General", False, 1, 1],
    ["A1", "相反内容", None, "General", False, 1, 1],
    ["A1", "100", "100", "General", False, 1, 1],
    ["A1", "100", None, "General", True, 1, 1],
    ["A1", "100", None, "0.00", False, 1, 1],
    ["A1", "100", None, "General", False, 2, 1],
    ["A1", "100", None, "General", False, 1, 2],
), ids=("identical", "text", "numeric", "formula", "format", "row-span", "column-span"))
def test_encoder_rejects_one_address_in_both_roles(header: list[object]) -> None:
    """一个行组不能同时把同格作为表头和正文，无论正文或来源属性是否相同。"""
    row = _document(headers=[header], cells=[["A1", "100", None, "General", False, 1, 1]])
    with pytest.raises(KnowledgeContractError, match="^canonical_table_cell_invalid$"):
        table_row_bytes_v1(row)


@pytest.mark.parametrize("reader", _READERS, ids=lambda reader: reader.__name__)
@pytest.mark.parametrize("header_text", ("正文", "伪表头"), ids=("same", "conflict"))
def test_persisted_duplicate_cannot_bypass_decoder(
    reader: Callable[[str], object], header_text: str,
) -> None:
    """直接构造规范 wire，逐个验证解码、分段、别名和预览不接受跨角色重复格。"""
    wire = _document(headers=[["A1", header_text]], cells=[["A1", "正文"]])
    wire["formats"] = ["General"]
    text = canonical_json_bytes_v1(wire).decode("utf-8")
    with pytest.raises(KnowledgeContractError, match="^canonical_table_cell_invalid$"):
        reader(text)


@pytest.mark.parametrize("role", ("headers", "cells"))
def test_same_role_duplicates_remain_invalid(role: str) -> None:
    """扩大地址作用域不能破坏原有的同列表重复检测。"""
    wire = _document(headers=[["A1", "表头"]], cells=[["A2", "正文"]])
    items = wire[role]
    assert isinstance(items, list)
    items.append(list(items[0]))
    wire["formats"] = ["General"]
    with pytest.raises(KnowledgeContractError, match="^canonical_table_cell_invalid$"):
        parse_table_row_v1(canonical_json_bytes_v1(wire))


def test_distinct_addresses_keep_full_header_context() -> None:
    """相同文本可属于不同格；外部跨列表头不受正文局部行列范围裁剪。"""
    headers: list[list[object]] = [["A1", "同文", None, "General", False, 1, 2]]
    cells: list[list[object]] = [["B2", "同文", None, "General", False, 1, 1]]
    row = _document(headers=headers, cells=cells)
    row.update(row_start=2, row_end=2, column_start=2, column_end=2)
    raw = table_row_bytes_v1(row)
    decoded = parse_table_row_v1(raw)
    assert decoded["headers"] == headers
    assert decoded["cells"] == cells
    text = raw.decode("utf-8")
    reading = table_row_reading_v1(text)
    assert reading is not None and reading.has_header_context
    assert reading.header_addresses == frozenset({"A1"})
    assert reading.cell_addresses == frozenset({"B2"})
    assert "A1 · 同文" in reading.text and "B2 · 同文" in reading.text
    assert "B2 · 同文：同文" not in reading.text
    assert table_cell_texts_v1(text) == ("同文",)
    assert table_row_scalar_ranges_v1(text) == ((0, len(text)),)
    assert readable_material_text_v1(text) == reading.text


_MATERIAL_READERS: tuple[Callable[[str], object], ...] = (
    table_row_scalar_ranges_v1, table_cell_texts_v1, readable_material_text_v1,
)


def _material(*rows: dict[str, object]) -> str:
    """拼接分别通过唯一编码器的完整行组，专门检验单行之外的材料合同。"""
    return "\n".join(table_row_bytes_v1(row).decode("utf-8") for row in rows)


@pytest.mark.parametrize("reader", _MATERIAL_READERS, ids=lambda reader: reader.__name__)
@pytest.mark.parametrize(("field", "replacement"), (
    ("source_digest", "sha256:" + "b" * 64), ("sheet", "另一张表"), ("sheet_ordinal", 2),
))
def test_material_rejects_mixed_source_identity(
    reader: Callable[[str], object], field: str, replacement: object,
) -> None:
    """行组分别合法也不能把另一来源或工作表拼入同一原生材料。"""
    first = _document(headers=[], cells=[["A1", "首行", None, "General", False, 1, 1]])
    second = _document(headers=[], cells=[["A2", "后行", None, "General", False, 1, 1]])
    second[field] = replacement
    text = _material(first, second)
    with pytest.raises(KnowledgeContractError, match="^canonical_table_row_source_mismatch$"):
        reader(text)


@pytest.mark.parametrize("reader", _MATERIAL_READERS, ids=lambda reader: reader.__name__)
@pytest.mark.parametrize("first_role", ("headers", "cells"))
@pytest.mark.parametrize("changed", (
    ["A1", "另一个值", None, "General", False, 1, 1],
    ["A1", "100", "100", "General", False, 1, 1],
    ["A1", "100", None, "General", True, 1, 1],
    ["A1", "100", None, "0.00", False, 1, 1],
    ["A1", "100", None, "General", False, 2, 1],
    ["A1", "100", None, "General", False, 1, 2],
), ids=("text", "numeric", "formula", "format", "row-span", "column-span"))
def test_material_rejects_conflicting_repeated_cell(
    reader: Callable[[str], object], first_role: str, changed: list[object],
) -> None:
    """同格跨组转成表头后仍须保留七字段身份，不能被分段边界重置。"""
    original: list[object] = ["A1", "100", None, "General", False, 1, 1]
    first = _document(headers=[], cells=[["B2", "中间值", None, "General", False, 1, 1]])
    items = first[first_role]
    assert isinstance(items, list)
    items.append(original)
    second = _document(headers=[changed], cells=[["B3", "后值", None, "General", False, 1, 1]])
    with pytest.raises(KnowledgeContractError, match="^canonical_table_cell_source_mismatch$"):
        reader(_material(first, second))


@pytest.mark.parametrize("reader", _MATERIAL_READERS, ids=lambda reader: reader.__name__)
def test_material_remembers_nonadjacent_cell_identity(reader: Callable[[str], object]) -> None:
    """中间行不携带该表头也不能擦掉首次身份；失败不返回已读前缀或污染下一次读取。"""
    first = _document(headers=[["A1", "原值", None, "General", False, 1, 1]],
                      cells=[["B1", "首行", None, "General", False, 1, 1]])
    middle = _document(headers=[], cells=[["B2", "中间行", None, "General", False, 1, 1]])
    last = _document(headers=[], cells=[["A1", "不同值", None, "General", False, 1, 1]])
    with pytest.raises(KnowledgeContractError, match="^canonical_table_cell_source_mismatch$"):
        reader(_material(first, middle, last))
    last["cells"] = [["A1", "原值", None, "General", False, 1, 1]]
    assert reader(_material(first, middle, last)) is not None
    last["source_digest"] = "sha256:" + "b" * 64
    assert reader(_material(last)) is not None


def test_repeated_cells_compare_expanded_formats_and_preserve_frames() -> None:
    """同格可跨组复用；格式索引变化不是身份变化，Unicode 分隔符和空 LF 保持原范围。"""
    header: list[object] = ["A1", "期间\u2028与\u2029名称", None, "General", False, 1, 2]
    first = _document(headers=[], cells=[header])
    second = _document(headers=[header], cells=[["B2", "100", "100", "0.00", False, 1, 1]])
    third = _document(headers=[header], cells=[["B3", "101", "101", "General", False, 1, 1]])
    frames = [table_row_bytes_v1(row).decode("utf-8") for row in (first, second, third)]
    text = "\n" + "\n\n".join(frames) + "\n"
    ranges = table_row_scalar_ranges_v1(text)
    assert ranges is not None and len(ranges) == 3
    assert "".join(text[start:end] for start, end in ranges) == text
    for (start, end), frame in zip(ranges, frames, strict=True):
        assert text[start:end].strip("\n") == frame
    assert table_cell_texts_v1(text) == (header[1], "100", "101")
    reading = readable_material_text_v1(text)
    assert str(header[1]) in reading and "B2" in reading and "B3" in reading


@pytest.mark.parametrize(("text", "grouped"), (
    ("普通正文，不包含表格。", False), ("| 表头 |\n| --- |\n| 正文 |", True),
))
def test_plain_text_material_remains_outside_native_contract(text: str, grouped: bool) -> None:
    """Markdown 可以按完整行组切分，但与普通正文一样不冒充原生单元格，展示仍保留原文。"""
    assert table_row_scalar_ranges_v1(text) == (((0, len(text)),) if grouped else None)
    assert table_cell_texts_v1(text) is None
    assert readable_material_text_v1(text) == text
