"""XLSX A1 地址与列名转换只有一个领域实现，类型收窄与物理网格边界保持分离。"""

from __future__ import annotations

import pytest

from agent_contracts.knowledge.primitives import KnowledgeContractError
from agent_contracts.knowledge.table import TABLE_ROW_SCHEMA_V1, table_row_bytes_v1
from agent_contracts.runtime.spreadsheet_coordinates import (
    XLSX_MAXIMUM_COLUMN_V1,
    XLSX_MAXIMUM_ROW_V1,
    xlsx_cell_origin_v1,
    xlsx_column_name_v1,
    xlsx_physical_range_v1,
)


@pytest.mark.parametrize(
    ("address", "expected"),
    (("A1", (1, 1)), ("Z9", (9, 26)), ("AA10", (10, 27)),
     ("XFD1048576", (XLSX_MAXIMUM_ROW_V1, XLSX_MAXIMUM_COLUMN_V1)), ("XFE2", (2, 16_385))),
)
def test_cell_origin_parses_one_a1_algorithm_without_hiding_physical_bounds(
    address: str, expected: tuple[int, int],
) -> None:
    assert xlsx_cell_origin_v1(address) == expected


@pytest.mark.parametrize("invalid", (None, True, 1, "", "a1", "A0", "A01", "AAAA1", "A10485760", "A1x"))
def test_cell_origin_rejects_non_a1_shape_without_coercion(invalid: object) -> None:
    assert xlsx_cell_origin_v1(invalid) is None


@pytest.mark.parametrize(
    ("index", "name"),
    ((1, "A"), (26, "Z"), (27, "AA"), (702, "ZZ"), (703, "AAA"), (XLSX_MAXIMUM_COLUMN_V1, "XFD")),
)
def test_column_name_is_exact_inverse_inside_physical_grid(index: int, name: str) -> None:
    assert xlsx_column_name_v1(index) == name
    assert xlsx_cell_origin_v1(name + "1") == (1, index)


@pytest.mark.parametrize("invalid", (None, True, 1.0, 0, -1, XLSX_MAXIMUM_COLUMN_V1 + 1))
def test_column_name_rejects_type_or_grid_overflow(invalid: object) -> None:
    assert xlsx_column_name_v1(invalid) is None


@pytest.mark.parametrize(
    ("row", "column", "row_span", "column_span", "expected"),
    (
        (1, 1, 1, 1, (1, 1, 1, 1)),
        (10, 20, 2, 3, (10, 11, 20, 22)),
        (
            XLSX_MAXIMUM_ROW_V1,
            XLSX_MAXIMUM_COLUMN_V1,
            1,
            1,
            (XLSX_MAXIMUM_ROW_V1, XLSX_MAXIMUM_ROW_V1, XLSX_MAXIMUM_COLUMN_V1, XLSX_MAXIMUM_COLUMN_V1),
        ),
    ),
)
def test_physical_range_returns_exact_closed_grid_range(
    row: int,
    column: int,
    row_span: int,
    column_span: int,
    expected: tuple[int, int, int, int],
) -> None:
    assert xlsx_physical_range_v1(
        row, column, row_span=row_span, column_span=column_span
    ) == expected


@pytest.mark.parametrize(
    ("row", "column", "row_span", "column_span"),
    (
        (True, 1, 1, 1),
        (1, False, 1, 1),
        (1, 1, True, 1),
        (1, 1, 1, False),
        (0, 1, 1, 1),
        (1, 0, 1, 1),
        (XLSX_MAXIMUM_ROW_V1 + 1, 1, 1, 1),
        (1, XLSX_MAXIMUM_COLUMN_V1 + 1, 1, 1),
        (XLSX_MAXIMUM_ROW_V1, 1, 2, 1),
        (1, XLSX_MAXIMUM_COLUMN_V1, 1, 2),
        (1, 1, 0, 1),
        (1, 1, 1, 0),
        (1, 1, XLSX_MAXIMUM_ROW_V1 + 1, 1),
        (1, 1, 1, XLSX_MAXIMUM_COLUMN_V1 + 1),
    ),
)
def test_physical_range_rejects_type_start_or_span_overflow(
    row: object, column: object, row_span: object, column_span: object,
) -> None:
    assert xlsx_physical_range_v1(
        row, column, row_span=row_span, column_span=column_span
    ) is None


def test_canonical_table_preserves_existing_physical_grid_error_classification() -> None:
    value = {
        "schema": TABLE_ROW_SCHEMA_V1,
        "source_digest": "sha256:" + "a" * 64,
        "sheet": "Data",
        "sheet_ordinal": 1,
        "row_start": 2,
        "row_end": 2,
        "column_start": 1,
        "column_end": XLSX_MAXIMUM_COLUMN_V1,
        "headers": [],
        "cells": [["XFE2", "outside", None, "builtin:0", False, 1, 1]],
    }
    with pytest.raises(KnowledgeContractError, match="^canonical_table_cell_range_invalid$"):
        table_row_bytes_v1(value)
