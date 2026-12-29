"""核对 Docling 单元格级表头投影与原网格坐标，不把同行正文提升为上下文。"""

from __future__ import annotations

import re
from pathlib import Path
from types import SimpleNamespace
from xml.sax.saxutils import escape

import pytest

from agent_contracts.knowledge.primitives import KnowledgeContractError
from agent_contracts.knowledge.table import parse_table_row_v1
from agent_contracts.knowledge.table_reading import readable_material_text_v1
from agent_contracts.runtime.spreadsheet_coordinates import XLSX_MAXIMUM_COLUMN_V1, XLSX_MAXIMUM_ROW_V1
from knowledge_base.workers.xlsx_provenance import open_xlsx_cell_provenance_v1
from tests.unit.knowledge_base.import_processing._xlsx_test_support import docling_table_v1, write_xlsx_fixture_v1


def _cell(
    row: int,
    column: int,
    text: str,
    *,
    header: bool = False,
    row_span: int = 1,
    column_span: int = 1,
) -> SimpleNamespace:
    """结构只声明原坐标和单元格角色，预期表头不由生产函数生成。"""
    return SimpleNamespace(
        start_row_offset_idx=row, start_col_offset_idx=column, text=text,
        row_span=row_span, col_span=column_span, column_header=header,
    )


def _source(
    path: Path, values: dict[str, tuple[str, str]], cells: list[SimpleNamespace],
    *, left: object = 0, top: object = 0, merge_ranges: tuple[str, ...] = (),
) -> SimpleNamespace:
    """原件地址与 Docling 偏移分别输入；共用夹具只负责 OOXML 包装和表对象外壳。"""
    encoded_rows: dict[int, list[str]] = {}
    for address, (kind, value) in values.items():
        content = f"<is><t>{escape(value)}</t></is>" if kind == "inlineStr" else f"<v>{escape(value)}</v>"
        row_match = re.search(r"[0-9]+$", address)
        assert row_match is not None
        encoded_rows.setdefault(int(row_match[0]), []).append(f'<c r="{address}" t="{kind}">{content}</c>')
    rows = "".join(f'<row r="{row}">{"".join(encoded_rows[row])}</row>' for row in sorted(encoded_rows))
    write_xlsx_fixture_v1(path, (("Data", rows),), merged_ranges=(merge_ranges,))
    return docling_table_v1(cells, left=left, top=top)


@pytest.mark.parametrize("ordinary", ("100", "2026", "not-a-header"))
@pytest.mark.parametrize("reverse_input", (False, True))
def test_only_marked_cells_become_repeated_header_context(
    tmp_path: Path, ordinary: str, reverse_input: bool,
) -> None:
    """同一行的未标记正文保留在 cells 中，但不能给后续行制造列标签。"""
    cells = [_cell(0, 0, "项目", header=True), _cell(0, 1, ordinary),
             _cell(1, 0, "余额"), _cell(1, 1, "200")]
    if reverse_input:
        cells.reverse()
    table = _source(tmp_path / "source.xlsx", {
        "A1": ("inlineStr", "项目"), "B1": ("inlineStr", ordinary),
        "A2": ("inlineStr", "余额"), "B2": ("n", "200"),
    }, cells)
    with open_xlsx_cell_provenance_v1(tmp_path / "source.xlsx") as provenance:
        text = provenance.table_text(table)
    first, second = (parse_table_row_v1(line.encode("utf-8")) for line in text.split("\n"))
    assert first["headers"] == []
    assert second["headers"] == [["A1", "项目", None, "builtin:0", False, 1, 1]]
    first_cells = first["cells"]
    assert isinstance(first_cells, list)
    assert any(cell[0:2] == ["B1", ordinary] for cell in first_cells)
    rendered = readable_material_text_v1(text)
    assert "A1 · 项目" in rendered and "A2 · 余额" in rendered
    assert "A2 · 项目：余额" not in rendered
    assert "B2 · 200" in rendered
    assert f"B2 · {ordinary}：200" not in rendered


def test_unmarked_numeric_cell_keeps_native_precision_without_becoming_a_header(tmp_path: Path) -> None:
    """未标记的普通数值保留原地址、原行位置和原生十进制文本，不进入表头上下文。"""
    literal = "0.00090000000000000001"
    table = _source(tmp_path / "source.xlsx", {
        "A1": ("inlineStr", "名称"), "B1": ("n", literal), "B2": ("n", "2"),
    }, [_cell(0, 0, "名称", header=True), _cell(0, 1, "0.0009"), _cell(1, 1, "2")])
    with open_xlsx_cell_provenance_v1(tmp_path / "source.xlsx") as provenance:
        first, second = (parse_table_row_v1(line.encode()) for line in provenance.table_text(table).split("\n"))
    first_cells = first["cells"]
    assert isinstance(first_cells, list)
    assert first_cells[1] == ["B1", literal, literal, "builtin:0", False, 1, 1]
    assert second["headers"] == [["A1", "名称", None, "builtin:0", False, 1, 1]]


def test_merged_header_preserves_actual_span_without_promoting_adjacent_body(tmp_path: Path) -> None:
    """推定表头保留原地址和合并跨度，不能将它自动作为下行单元格的业务标签。"""
    table = _source(tmp_path / "source.xlsx", {
        "A1": ("inlineStr", "合并表头"), "C1": ("inlineStr", "说明"),
        "B2": ("n", "2"), "C2": ("n", "3"),
    }, [_cell(0, 0, "合并表头", header=True, column_span=2), _cell(0, 2, "说明"),
        _cell(1, 1, "2"), _cell(1, 2, "3")], merge_ranges=("A1:B1",))
    with open_xlsx_cell_provenance_v1(tmp_path / "source.xlsx") as provenance:
        text = provenance.table_text(table)
    second = parse_table_row_v1(text.split("\n")[1].encode())
    assert second["headers"] == [["A1", "合并表头", None, "builtin:0", False, 1, 2]]
    rendered = readable_material_text_v1(text)
    assert "A1 · 合并表头（跨 1 行、2 列）" in rendered
    assert "B2 · 2" in rendered and "C2 · 3" in rendered
    assert "B2 · 合并表头：2" not in rendered


def test_blank_row_block_header_does_not_turn_a_prior_number_into_a_field_name(tmp_path: Path) -> None:
    """Docling 可把空行后的块首行标成表头；共享阅读投影必须保留两行事实而不拼接含义。"""
    table = _source(tmp_path / "source.xlsx", {"D4": ("n", "24"), "D5": ("n", "5000")},
                    [_cell(0, 0, "24", header=True), _cell(1, 0, "5000")], left=3, top=3)
    with open_xlsx_cell_provenance_v1(tmp_path / "source.xlsx") as provenance:
        text = provenance.table_text(table)
    second = parse_table_row_v1(text.split("\n")[1].encode())
    assert second["headers"] == [["D4", "24", "24", "builtin:0", False, 1, 1]]
    assert second["cells"] == [["D5", "5000", "5000", "builtin:0", False, 1, 1]]
    rendered = readable_material_text_v1(text)
    assert "D4 · 24" in rendered and "D5 · 5000" in rendered
    assert "24：5000" not in rendered


@pytest.mark.parametrize("all_headers", (False, True))
def test_uniform_header_rows_preserve_prior_context_and_do_not_duplicate_members(
    tmp_path: Path, all_headers: bool,
) -> None:
    """完整表头行和无表头行保留原语义，首组不重复自己的单元格。"""
    table = _source(tmp_path / "source.xlsx", {
        "A1": ("inlineStr", "H1"), "B1": ("inlineStr", "H2"), "A2": ("n", "1"), "B2": ("n", "2"),
    }, [_cell(0, 0, "H1", header=all_headers), _cell(0, 1, "H2", header=all_headers),
        _cell(1, 0, "1"), _cell(1, 1, "2")])
    with open_xlsx_cell_provenance_v1(tmp_path / "source.xlsx") as provenance:
        first, second = (parse_table_row_v1(line.encode()) for line in provenance.table_text(table).split("\n"))
    assert first["headers"] == []
    assert second["headers"] == (first["cells"] if all_headers else [])


def test_empty_marked_cell_does_not_promote_nonempty_neighbour(tmp_path: Path) -> None:
    """被忽略的空表头不能把同排剩余正文间接提升为表头上下文。"""
    table = _source(tmp_path / "source.xlsx", {"B1": ("n", "1"), "B2": ("n", "2")},
                    [_cell(0, 0, "", header=True), _cell(0, 1, "1"), _cell(1, 1, "2")])
    with open_xlsx_cell_provenance_v1(tmp_path / "source.xlsx") as provenance:
        rows = (parse_table_row_v1(line.encode()) for line in provenance.table_text(table).split("\n"))
    assert all(row["headers"] == [] for row in rows)


@pytest.mark.parametrize("axis", ("l", "t"))
@pytest.mark.parametrize("coordinate", (False, True, float("inf"), float("-inf"), float("nan"), -1, 0.5, "0", None))
def test_invalid_origins_raise_controlled_contract_error_before_source_lookup(
    tmp_path: Path, axis: str, coordinate: object, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """拒绝布尔、非有限和非整数坐标，不能泄漏转换异常或读取错误工作表。"""
    table = _source(tmp_path / "source.xlsx", {"A1": ("n", "1")}, [_cell(0, 0, "1")])
    setattr(table.prov[0].bbox, axis, coordinate)
    with open_xlsx_cell_provenance_v1(tmp_path / "source.xlsx") as provenance:
        def unexpected_sheet(_ordinal: int) -> None:
            raise AssertionError("invalid origin reached source lookup")
        monkeypatch.setattr(provenance, "_sheet", unexpected_sheet)
        with pytest.raises(KnowledgeContractError, match="^xlsx_docling_origin_invalid$"):
            provenance.table_text(table)


@pytest.mark.parametrize("left", (1, 1.0))
@pytest.mark.parametrize("top", (1, 1.0))
def test_integral_origin_is_converted_once_and_keeps_exact_source_address(
    tmp_path: Path, left: int | float, top: int | float,
) -> None:
    """Docling 合法整数浮点坐标与整数等价，偏移仍指向原件 B2 而不是从 A1 补值。"""
    table = _source(tmp_path / "source.xlsx", {"B2": ("n", "3.1400")},
                    [_cell(0, 0, "3.14")], left=left, top=top)
    with open_xlsx_cell_provenance_v1(tmp_path / "source.xlsx") as provenance:
        row = parse_table_row_v1(provenance.table_text(table).encode())
    assert row["row_start"] == row["row_end"] == 2
    assert row["cells"] == [["B2", "3.14", "3.14", "builtin:0", False, 1, 1]]


def test_docling_blank_cell_outside_last_row_is_rejected_before_projection(tmp_path: Path) -> None:
    """越界空白格也属于非法来源几何，不能因不进入规范正文而静默消失。"""
    table = _source(
        tmp_path / "source.xlsx",
        {"A1": ("n", "1")},
        [_cell(0, 0, "")],
        top=XLSX_MAXIMUM_ROW_V1,
    )
    with open_xlsx_cell_provenance_v1(tmp_path / "source.xlsx") as provenance, pytest.raises(
        KnowledgeContractError, match="^xlsx_docling_cell_invalid$",
    ):
        provenance.table_text(table)


@pytest.mark.parametrize(
    ("address", "left", "top", "row_span", "column_span"),
    (
        ("A1048576", 0, XLSX_MAXIMUM_ROW_V1 - 1, 2, 1),
        ("XFD1", XLSX_MAXIMUM_COLUMN_V1 - 1, 0, 1, 2),
    ),
)
def test_docling_span_cannot_cross_physical_grid(
    tmp_path: Path,
    address: str,
    left: int,
    top: int,
    row_span: int,
    column_span: int,
) -> None:
    """起点仍合法时，跨出最后一行或最后一列的跨度也必须在来源投影前拒绝。"""
    table = _source(
        tmp_path / "source.xlsx",
        {address: ("inlineStr", "")},
        [_cell(0, 0, "", row_span=row_span, column_span=column_span)],
        left=left,
        top=top,
    )
    with open_xlsx_cell_provenance_v1(tmp_path / "source.xlsx") as provenance, pytest.raises(
        KnowledgeContractError, match="^xlsx_docling_cell_invalid$",
    ):
        provenance.table_text(table)


def test_docling_exact_last_grid_cell_remains_valid(tmp_path: Path) -> None:
    """XFD1048576 是唯一物理网格边界，不得因越界治理误拒绝合法末格。"""
    table = _source(
        tmp_path / "source.xlsx",
        {"XFD1048576": ("n", "1")},
        [_cell(0, 0, "1")],
        left=XLSX_MAXIMUM_COLUMN_V1 - 1,
        top=XLSX_MAXIMUM_ROW_V1 - 1,
    )
    with open_xlsx_cell_provenance_v1(tmp_path / "source.xlsx") as provenance:
        row = parse_table_row_v1(provenance.table_text(table).encode())
    assert row["row_start"] == row["row_end"] == XLSX_MAXIMUM_ROW_V1
    assert row["column_end"] == XLSX_MAXIMUM_COLUMN_V1
    assert row["cells"] == [["XFD1048576", "1", "1", "builtin:0", False, 1, 1]]
