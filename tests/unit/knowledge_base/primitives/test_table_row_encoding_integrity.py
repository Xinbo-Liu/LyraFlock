"""表格压缩编码必须保留已验证原字段，不能用规范输出掩盖非法或矛盾输入。"""

from __future__ import annotations

import json
from copy import deepcopy

import pytest

from agent_contracts.knowledge.primitives import KnowledgeContractError, canonical_json_bytes_v1
from agent_contracts.knowledge.table import TABLE_ROW_SCHEMA_V1, parse_table_row_v1, table_row_bytes_v1


def _row(field: str, cell: list[object]) -> dict[str, object]:
    """表头与正文复用同一源表身份，其字段类型在产品入口而非夹具中核验。"""
    return {
        "schema": TABLE_ROW_SCHEMA_V1, "source_digest": "sha256:" + "a" * 64,
        "sheet": "Data", "sheet_ordinal": 1, "row_start": 2, "row_end": 3,
        "column_start": 1, "column_end": 2,
        "headers": [cell] if field == "headers" else [],
        "cells": [["B2", "body", None, "builtin:0", False, 1, 1]] if field == "headers" else [cell],
    }


@pytest.mark.parametrize("field", ("headers", "cells"))
@pytest.mark.parametrize(
    ("index", "invalid"),
    ((3, 42), (3, None), (4, "false"), (4, 0), (4, 1), (4, []),
     (5, True), (5, 1.0), (6, True), (6, 1.0)),
    ids=("numeric-format", "missing-format", "text-formula", "zero-formula", "one-formula", "list-formula",
         "boolean-row-span", "float-row-span", "boolean-column-span", "float-column-span"),
)
def test_encoder_rejects_raw_types_before_truthiness_coercion_or_default_elision(
    field: str, index: int, invalid: object,
) -> None:
    """原值不能先被 str、真值判断或等价默认值折叠为另一种合法类型。"""
    cell: list[object] = ["A2", "text", None, "builtin:0", False, 1, 1]
    cell[index] = invalid
    value = _row(field, cell)
    before = deepcopy(value)
    with pytest.raises(KnowledgeContractError, match="^canonical_table_cell_invalid$"):
        table_row_bytes_v1(value)
    assert value == before


@pytest.mark.parametrize("field", ("headers", "cells"))
def test_encoder_cannot_turn_formula_cache_into_native_numeric_literal(field: str) -> None:
    """两个互斥标记均设置时拒绝，而不是采用原生数值标记并丢弃公式来源。"""
    value = _row(field, ["A2", "1", "1", "builtin:0", True, 1, 1])
    with pytest.raises(KnowledgeContractError, match="^canonical_table_cell_invalid$"):
        table_row_bytes_v1(value)


@pytest.mark.parametrize("field", ("headers", "cells"))
@pytest.mark.parametrize("cell", (
    ["A2", "ordinary", None, "builtin:0", False, 1, 1],
    ["A2", "0.00090000000000000001", "0.00090000000000000001", "builtin:0", False, 1, 1],
    ["A2", "0.09", None, "0.00%", True, 1, 1],
    ["A2", "merged", None, "@", False, 2, 2],
    ["A2", "0", "0", "", False, 1, 1],
))
def test_valid_cell_round_trip_preserves_all_seven_fields_and_original_input(field: str, cell: list[object]) -> None:
    """所有合法字段逐项保留，既有紧凑编码和空格式文本不被擅自改写。"""
    value = _row(field, cell)
    before = deepcopy(value)
    raw = table_row_bytes_v1(value)
    decoded = parse_table_row_v1(raw)
    assert decoded == before
    assert value == before
    assert table_row_bytes_v1(decoded) == raw


@pytest.mark.parametrize("field", ("headers", "cells"))
@pytest.mark.parametrize("invalid", (
    ["A2", "x"],
    ["A2", 1, None, "builtin:0", False, 1, 1],
    ["A2", "x", None, "builtin:0", False, 0, 1],
    ["bad-address", "x", None, "builtin:0", False, 1, 1],
))
def test_malformed_cells_still_fail_closed(field: str, invalid: list[object]) -> None:
    """共享校验不放松既有形状、文本、跨度与地址约束。"""
    with pytest.raises(KnowledgeContractError):
        table_row_bytes_v1(_row(field, invalid))


def test_literal_and_display_mismatch_retains_the_specific_contract_error() -> None:
    """类型合法仍须核原数值与正文一致，不让统一校验退化为类型检查。"""
    with pytest.raises(KnowledgeContractError, match="^canonical_table_numeric_text_mismatch$"):
        table_row_bytes_v1(_row("cells", ["A2", "1", "2", "builtin:0", False, 1, 1]))


@pytest.mark.parametrize("compact", (
    ["A2", "x", True, 0],
    ["A2", "x", 0, True],
    ["A2", "x", 0, 3],
    ["A2", "x", 0, 0, True, 2],
    ["A2", "x", 0, 0, 2, 1.0],
))
def test_decoder_independently_rejects_invalid_wire_fields(compact: list[object]) -> None:
    """不经编码器构造规范字节，证明读取端没有依赖生产端预先核验。"""
    value = _row("cells", compact)
    value["formats"] = ["builtin:0"]
    raw = json.dumps(value, sort_keys=True, separators=(",", ":")).encode("utf-8")
    with pytest.raises(KnowledgeContractError):
        parse_table_row_v1(raw)


def test_two_formats_keep_the_same_sorted_compact_encoding() -> None:
    """只调整验证顺序，不改变格式索引、标记位或最小线格式。"""
    value = _row("cells", ["A2", "1", "1", "z-format", False, 1, 1])
    value["headers"] = [["A1", "header", None, "a-format", False, 1, 1]]
    expected = {**value, "formats": ["a-format", "z-format"],
                "headers": [["A1", "header"]], "cells": [["A2", "1", 1, 1]]}
    assert table_row_bytes_v1(value) == canonical_json_bytes_v1(expected)


@pytest.mark.parametrize("field", ("headers", "cells"))
@pytest.mark.parametrize("decode_directly", (False, True), ids=("writer", "reader"))
@pytest.mark.parametrize(
    ("address", "row_span", "col_span"),
    (("XFE2", 1, 1), ("ZZZ2", 1, 1), ("A1048577", 1, 1),
     ("A1048576", 2, 1), ("XFD2", 1, 2)),
    ids=("column-past-grid", "syntactic-column-only", "row-past-grid", "row-span-past-grid", "column-span-past-grid"),
)
def test_cell_extent_must_fit_physical_grid_before_encoding_or_readback(
    field: str, decode_directly: bool, address: str, row_span: int, col_span: int,
) -> None:
    """地址形状合法不等于原网格有效；表头和正文都必须验证合并单元格的完整终点。"""
    cell: list[object] = [address, "x", None, "builtin:0", False, row_span, col_span]
    value = _row(field, cell)
    if decode_directly:
        value["formats"] = ["builtin:0"]
        value[field] = [[address, "x"] if (row_span, col_span) == (1, 1)
                        else [address, "x", 0, 0, row_span, col_span]]
        if field == "headers":
            value["cells"] = [["B2", "body"]]
        with pytest.raises(KnowledgeContractError, match="^canonical_table_cell_range_invalid$"):
            parse_table_row_v1(canonical_json_bytes_v1(value))
    else:
        with pytest.raises(KnowledgeContractError, match="^canonical_table_cell_range_invalid$"):
            table_row_bytes_v1(value)


@pytest.mark.parametrize("decode_directly", (False, True), ids=("writer", "reader"))
@pytest.mark.parametrize(
    ("address", "row_span", "col_span", "column_start"),
    (("A1", 1, 1, 1), ("A99", 1, 1, 1), ("A3", 2, 1, 1),
     ("A2", 1, 1, 2), ("C2", 1, 1, 1), ("B2", 1, 2, 1)),
    ids=("before-rows", "after-rows", "cross-row-end", "before-columns", "after-columns", "cross-column-end"),
)
def test_body_cells_must_belong_wholly_to_the_declared_group(
    decode_directly: bool, address: str, row_span: int, col_span: int, column_start: int,
) -> None:
    """两个范围分别合法仍须核归属，不能把 A99 展示成第二至第三行，也不能拆断合并跨度。"""
    value = _row("cells", [address, "x", None, "builtin:0", False, row_span, col_span])
    value["column_start"] = column_start
    if decode_directly:
        value["formats"] = ["builtin:0"]
        value["cells"] = [[address, "x"] if (row_span, col_span) == (1, 1)
                          else [address, "x", 0, 0, row_span, col_span]]
        with pytest.raises(KnowledgeContractError, match="^canonical_table_cell_group_mismatch$"):
            parse_table_row_v1(canonical_json_bytes_v1(value))
    else:
        with pytest.raises(KnowledgeContractError, match="^canonical_table_cell_group_mismatch$"):
            table_row_bytes_v1(value)


@pytest.mark.parametrize("entry", ("reading", "material", "segmentation"))
def test_mismatched_group_is_not_rendered_or_segmented(entry: str) -> None:
    """直接进入预览或构建分段也必须拒绝已编码错位数据，不能依赖写入方预先校验。"""
    from agent_contracts.knowledge.table import table_row_scalar_ranges_v1
    from agent_contracts.knowledge.table_reading import readable_material_text_v1, table_row_reading_v1
    value = _row("cells", ["A99", "misplaced"])
    value["formats"] = ["builtin:0"]
    text = canonical_json_bytes_v1(value).decode("utf-8")
    with pytest.raises(KnowledgeContractError, match="^canonical_table_cell_group_mismatch$"):
        if entry == "reading":
            table_row_reading_v1(text)
        elif entry == "material":
            readable_material_text_v1(text)
        else:
            table_row_scalar_ranges_v1(text)


@pytest.mark.parametrize("merged", (False, True))
def test_grid_upper_corner_and_complete_merged_cell_are_accepted(merged: bool) -> None:
    """最后一格及到达最后一格的完整合并区域都合法，不把闭终点错误当成半开边界。"""
    address, span = ("XFC1048575", 2) if merged else ("XFD1048576", 1)
    value = _row("cells", [address, "edge", None, "builtin:0", False, span, span])
    value.update(row_start=1_048_577 - span, row_end=1_048_576, column_start=16_385 - span, column_end=16_384)
    original = deepcopy(value)
    raw = table_row_bytes_v1(value)
    assert parse_table_row_v1(raw) == original
    assert value == original
    assert table_row_bytes_v1(parse_table_row_v1(raw)) == raw


def test_header_context_may_lie_outside_body_group_in_both_axes() -> None:
    """重复表头属于同表上下文而非当前正文范围；稀疏行不能因此被拒绝或裁剪表头。"""
    from agent_contracts.knowledge.table_reading import table_row_reading_v1

    value = _row("cells", ["B2", "value", None, "builtin:0", False, 1, 1])
    value.update(row_start=2, row_end=2, column_start=2, column_end=2)
    value["headers"] = [["A1", "header", None, "builtin:0", False, 1, 4]]
    raw = table_row_bytes_v1(value)
    assert parse_table_row_v1(raw) == value
    reading = table_row_reading_v1(raw.decode("utf-8"))
    assert reading is not None and reading.has_header_context
    assert "A1 · header（跨 1 行、4 列）" in reading.text and "B2 · value" in reading.text
    assert "B2 · header：value" not in reading.text
