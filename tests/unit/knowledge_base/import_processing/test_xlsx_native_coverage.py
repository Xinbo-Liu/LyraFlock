"""Docling 丢失原生 XLSX 坐标时，规范材料仍完整保存来源。"""

from __future__ import annotations

import zipfile
from pathlib import Path
from types import SimpleNamespace as Node

from agent_contracts.knowledge.table import parse_table_row_v1
from knowledge_base.adapters.document_processing.docling_candidate import DoclingCanonicalNodeV1
from knowledge_base.domain.import_processing.imports import ImportMediaTypeV1
from knowledge_base.workers.document_parser_once import _iter_docling_nodes
from tests.unit.knowledge_base.import_processing._xlsx_test_support import docling_table_v1, write_xlsx_fixture_v1


def _cell(row: int, column: int, text: str) -> Node:
    return Node(start_row_offset_idx=row, start_col_offset_idx=column, row_span=1, col_span=1,
                text=text, column_header=False)


def _document(table: Node) -> Node:
    table.label = "table"
    return Node(iterate_items=lambda: (table,))


def _rows(nodes: tuple[DoclingCanonicalNodeV1, ...]) -> list[dict[str, object]]:
    return [parse_table_row_v1(line) for node in nodes if node.material_kind == "table"
            for line in node.canonical_utf8.splitlines()]


def _cells(row: dict[str, object]) -> list[list[object]]:
    cells = row["cells"]
    assert isinstance(cells, list) and all(isinstance(cell, list) for cell in cells)
    return cells


def test_native_cells_omitted_by_docling_keep_original_columns_and_formula(tmp_path: Path) -> None:
    """跨过大片空行和样式空格，补回真正的 T/U/X 列并维持原公式身份。"""
    path = tmp_path / "sparse.xlsx"
    write_xlsx_fixture_v1(path, (("Data",
        '<row r="1"><c r="A1" t="inlineStr"><is><t>ID</t></is></c></row>'
        '<row r="2"><c r="A2"><v>1</v></c><c r="F2" t="s"><v>2</v></c>'
        '<c r="T2" t="s"><v>0</v></c><c r="U2"><f>1+2</f><v>3</v></c>'
        '<c r="X2" t="s"><v>1</v></c></row>'
        '<row r="1043398"><c r="X1043398" s="0"/></row>'),),
        shared_strings="<si><t>原值一</t></si><si><t>原值二</t></si><si><t></t></si>",
        styles='<cellXfs><xf numFmtId="0"/></cellXfs>')
    document = _document(docling_table_v1((_cell(0, 0, "ID"), _cell(1, 0, "1"), _cell(1, 5, ""))))

    nodes = tuple(_iter_docling_nodes(document, source_path=path, media_type=ImportMediaTypeV1.XLSX))
    assert [node.material_kind for node in nodes] == ["table", "table"]
    rows = _rows(nodes)
    actual = {cell[0]: cell for row in rows for cell in _cells(row)}
    assert set(actual) == {"A1", "A2", "F2", "T2", "U2", "X2"}
    assert actual["F2"][1] == ""
    assert actual["T2"][1] == "原值一"
    assert actual["U2"][1:5] == ["3", None, "builtin:0", True]
    assert actual["X2"][1] == "原值二"
    assert rows[-1]["row_start"] == rows[-1]["row_end"] == 2


def test_merged_title_converted_to_prose_retains_coordinate_and_span(tmp_path: Path) -> None:
    """正文标题的 A1:F1 合并关系不能随 Docling 表格遗漏而消失。"""
    path = tmp_path / "merged.xlsx"
    write_xlsx_fixture_v1(path, (("Data",
        '<row r="1"><c r="A1" t="inlineStr"><is><t>表标题</t></is></c></row>'
        '<row r="2"><c r="A2"><v>7</v></c></row>'),))
    with zipfile.ZipFile(path) as archive:
        members = {item.filename: archive.read(item) for item in archive.infolist()}
    sheet = "xl/worksheets/sheet1.xml"
    members[sheet] = members[sheet].replace(
        b"</worksheet>", b'<mergeCells count="1"><mergeCell ref="A1:F1"/></mergeCells></worksheet>',
    )
    with zipfile.ZipFile(path, "w") as archive:
        for name, raw in members.items():
            archive.writestr(name, raw)
    table = docling_table_v1((_cell(0, 0, "7"),), top=1)
    document = Node(iterate_items=lambda: (Node(label="text", text="表标题"), table))
    table.label = "table"

    nodes = tuple(_iter_docling_nodes(document, source_path=path, media_type=ImportMediaTypeV1.XLSX))
    assert [node.material_kind for node in nodes] == ["prose", "table", "table"]
    rows = _rows(nodes)
    title = next(cell for row in rows for cell in _cells(row) if cell[0] == "A1")
    assert title == ["A1", "表标题", None, "builtin:0", False, 1, 6]
    assert len([cell for row in rows for cell in _cells(row) if cell[0] == "A1"]) == 1


def test_native_merge_is_preserved_without_a_physical_anchor_or_docling_cell(tmp_path: Path) -> None:
    """原工作表的空合并起点不会因解析器漏格而消失，解析器跨度也不覆盖原件。"""
    path = tmp_path / "blank-merge.xlsx"
    write_xlsx_fixture_v1(path, (("Data", '<row r="1"><c r="A1"><v>1</v></c></row>'),))
    with zipfile.ZipFile(path) as archive:
        members = {item.filename: archive.read(item) for item in archive.infolist()}
    sheet = "xl/worksheets/sheet1.xml"
    members[sheet] = members[sheet].replace(
        b"</worksheet>", b'<mergeCells count="1"><mergeCell ref="C13:D13"/></mergeCells></worksheet>',
    )
    with zipfile.ZipFile(path, "w") as archive:
        for name, raw in members.items():
            archive.writestr(name, raw)
    parsed_cell = _cell(0, 0, "1")
    parsed_cell.row_span = 3
    parsed_cell.col_span = 2
    nodes = tuple(_iter_docling_nodes(
        _document(docling_table_v1((parsed_cell,))), source_path=path, media_type=ImportMediaTypeV1.XLSX,
    ))
    actual = {cell[0]: cell for row in _rows(nodes) for cell in _cells(row)}
    assert actual["A1"][5:] == [1, 1]
    assert actual["C13"] == ["C13", "", None, "builtin:0", False, 1, 2]
