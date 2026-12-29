"""以真实 OOXML 原件验证数值显示拒绝、十进制保真和非数值显示的边界。"""

from __future__ import annotations

import zipfile
from dataclasses import dataclass
from hashlib import sha256
from pathlib import Path
from types import SimpleNamespace
from xml.sax.saxutils import escape

import pytest

from agent_contracts.knowledge.primitives import KnowledgeContractError
from agent_contracts.knowledge.table import parse_table_row_v1
from knowledge_base.workers.xlsx_provenance import open_xlsx_cell_provenance_v1
from tests.unit.knowledge_base.import_processing._xlsx_test_support import docling_table_v1, write_xlsx_fixture_v1


@dataclass(frozen=True, slots=True)
class _SourceCell:
    """原件字段和 Docling 显示分开保存，不在夹具中预先执行产品数值判断。"""

    raw: str
    displayed: str
    kind: str = "n"
    formula: str | None = None


def _source_and_table(path: Path, cells: tuple[_SourceCell, ...]) -> SimpleNamespace:
    """共用夹具只写真实 OOXML 外壳；本函数仍显式声明原单元格和 Docling 显示。"""
    rows: list[str] = []
    table_cells: list[SimpleNamespace] = []
    for index, cell in enumerate(cells, 1):
        body = (
            f"<is><t>{escape(cell.raw)}</t></is>"
            if cell.kind == "inlineStr"
            else ("" if cell.formula is None else f"<f>{escape(cell.formula)}</f>") + f"<v>{escape(cell.raw)}</v>"
        )
        rows.append(f'<row r="{index}"><c r="A{index}" t="{cell.kind}">{body}</c></row>')
        table_cells.append(SimpleNamespace(
            start_row_offset_idx=index - 1, start_col_offset_idx=0,
            row_span=1, col_span=1, text=cell.displayed, column_header=False,
        ))
    write_xlsx_fixture_v1(path, (("Data", "".join(rows)),))
    return docling_table_v1(table_cells)


@pytest.mark.parametrize("displayed", ("nan", "NaN", "+inf", "-inf", "Infinity", "1e309", "-1e309"))
def test_nonfinite_numeric_display_rejects_the_whole_table(tmp_path: Path, displayed: str) -> None:
    """前一行合法也不得返回部分结果，合同异常不能被浮点转换的 ValueError 捕获。"""
    path = tmp_path / "source.xlsx"
    table = _source_and_table(path, (_SourceCell("2", "2"), _SourceCell("1", displayed)))
    original = path.read_bytes()
    with (
        pytest.raises(KnowledgeContractError, match="^xlsx_numeric_display_nonfinite$"),
        open_xlsx_cell_provenance_v1(path) as provenance,
    ):
        provenance.table_text(table)
    assert path.read_bytes() == original


@pytest.mark.parametrize("raw", ("1e309", "-1e309"))
@pytest.mark.parametrize("displayed", ("inf", "1", "not a numeric display"))
def test_overflowing_native_projection_cannot_be_hidden_by_display_text(
    tmp_path: Path, raw: str, displayed: str,
) -> None:
    """原始十进制转浮点已非有限时立即拒绝，不借显示文本解析失败降级原始数值。"""
    path = tmp_path / "source.xlsx"
    table = _source_and_table(path, (_SourceCell(raw, displayed),))
    with (
        pytest.raises(KnowledgeContractError, match="^xlsx_numeric_display_nonfinite$"),
        open_xlsx_cell_provenance_v1(path) as provenance,
    ):
        provenance.table_text(table)


@pytest.mark.parametrize(
    ("raw", "displayed", "expected_text", "expected_literal"),
    (
        ("0.00090000000000000001", "0.0009", "0.00090000000000000001", "0.00090000000000000001"),
        ("6e3", "6000.0", "6000", "6000"),
        ("-2.5000", "-2.5", "-2.5", "-2.5"),
        ("-0.0", "0", "0", "0"),
        ("45292", "2024-01-01", "2024-01-01", None),
        ("0.09", "9%", "9%", None),
    ),
)
def test_finite_precision_and_formatted_display_semantics_are_preserved(
    tmp_path: Path, raw: str, displayed: str, expected_text: str, expected_literal: str | None,
) -> None:
    """正常数值保留原件精度，日期及比例显示仍不补造数值事实。"""
    path = tmp_path / "source.xlsx"
    table = _source_and_table(path, (_SourceCell(raw, displayed),))
    with open_xlsx_cell_provenance_v1(path) as provenance:
        text = provenance.table_text(table)
    row = parse_table_row_v1(text.encode("utf-8"))
    assert row["cells"] == [["A1", expected_text, expected_literal, "builtin:0", False, 1, 1]]
    assert row["source_digest"] == "sha256:" + sha256(path.read_bytes()).hexdigest()


@pytest.mark.parametrize("cell", (
    _SourceCell("NaN", "NaN", kind="inlineStr"),
    _SourceCell("0.09", "0.09", formula="A2*100"),
))
def test_literal_text_and_formula_displays_do_not_become_numeric_facts(tmp_path: Path, cell: _SourceCell) -> None:
    """文本 NaN 不是数值来源，公式缓存也不因显示可转浮点而成为原生数值。"""
    path = tmp_path / "source.xlsx"
    table = _source_and_table(path, (cell,))
    with open_xlsx_cell_provenance_v1(path) as provenance:
        text = provenance.table_text(table)
    assert parse_table_row_v1(text.encode("utf-8"))["cells"] == [
        ["A1", cell.displayed, None, "builtin:0", cell.formula is not None, 1, 1],
    ]


def _two_sheet_source(
    path: Path, *, failure: str | None, reverse: bool,
) -> tuple[SimpleNamespace, SimpleNamespace]:
    """复用原件构造入口，第二表先含近似同值原生数，再在后续真实 XML 单元格失败。"""
    from copy import deepcopy

    first = _source_and_table(path, (_SourceCell("0.00090000000000000001", "0.0009"),))
    with zipfile.ZipFile(path) as archive:
        members = {name: archive.read(name) for name in archive.namelist()}
    ns = 'xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main"'
    sheets = [
        '<sheet name="Data" sheetId="1" r:id="rId1"/>',
        '<sheet name="Other" sheetId="2" r:id="rId2"/>',
    ]
    if reverse:
        sheets.reverse()
    members["xl/workbook.xml"] = (
        f'<workbook {ns} xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships">'
        f'<sheets>{"".join(sheets)}</sheets></workbook>'
    ).encode()
    relationship_type = "http://schemas.openxmlformats.org/officeDocument/2006/relationships/worksheet"
    members["xl/_rels/workbook.xml.rels"] = (
        '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
        f'<Relationship Id="rId1" Type="{relationship_type}" Target="worksheets/sheet1.xml"/>'
        f'<Relationship Id="rId2" Type="{relationship_type}" Target="worksheets/sheet2.xml"/></Relationships>'
    ).encode()
    invalid_cells = {
        "duplicate": '<c r="A1"><v>2</v></c>',
        "style": '<c r="A2" s="99"><v>2</v></c>',
        "shared-string": '<c r="A2" t="s"><v>99</v></c>',
        "number": '<c r="A2"><v>invalid</v></c>',
    }
    invalid = "" if failure is None else invalid_cells.get(failure, "")
    second_xml = (
        f'<worksheet {ns}><sheetData><row r="1"><c r="A1"><v>0.00090000000000000002</v></c>'
        f'{invalid}</row></sheetData></worksheet>'
    )
    if failure == "xml":
        second_xml = second_xml.removesuffix('</worksheet>')
    members["xl/worksheets/sheet2.xml"] = second_xml.encode()
    with zipfile.ZipFile(path, "w") as archive:
        for name, raw in members.items():
            archive.writestr(name, raw)
    second = deepcopy(first)
    first.prov[0].page_no = 2 if reverse else 1
    second.prov[0].page_no = 1 if reverse else 2
    return first, second


_SHEET_FAILURES = (
    ("duplicate", "xlsx_cell_identity_invalid"),
    ("style", "xlsx_cell_format_invalid"),
    ("shared-string", "xlsx_shared_string_invalid"),
    ("number", "xlsx_numeric_literal_invalid"),
    ("xml", "xlsx_provenance_xml_invalid"),
)


@pytest.mark.parametrize("reverse", (False, True), ids=("ascending", "descending"))
@pytest.mark.parametrize(("failure", "failure_code"), _SHEET_FAILURES)
def test_failed_sheet_switch_never_reuses_partial_cells_as_previous_sheet(
    tmp_path: Path, reverse: bool, failure: str, failure_code: str,
) -> None:
    """同源文件摘要不会区分工作表缓存；失败后再读原表须保留原表小数尾数和完整身份。"""
    path = tmp_path / "two-sheets.xlsx"
    first, second = _two_sheet_source(path, failure=failure, reverse=reverse)
    with open_xlsx_cell_provenance_v1(path) as provenance:
        before = provenance.table_text(first)
        assert parse_table_row_v1(before.encode())["cells"] == [
            ["A1", "0.00090000000000000001", "0.00090000000000000001", "builtin:0", False, 1, 1],
        ]
        for _ in range(2):
            with pytest.raises(KnowledgeContractError, match=f"^{failure_code}$"):
                provenance.table_text(second)
            assert provenance.table_text(first) == before


@pytest.mark.parametrize("reverse", (False, True), ids=("ascending", "descending"))
@pytest.mark.parametrize(("failure", "failure_code"), _SHEET_FAILURES)
def test_first_sheet_failure_does_not_poison_later_valid_reads(
    tmp_path: Path, reverse: bool, failure: str, failure_code: str,
) -> None:
    """尚无缓存时的失败同样不得创建有效身份，下一次有效读取仍走实际原件。"""
    path = tmp_path / "two-sheets.xlsx"
    first, second = _two_sheet_source(path, failure=failure, reverse=reverse)
    with open_xlsx_cell_provenance_v1(path) as provenance:
        with pytest.raises(KnowledgeContractError, match=f"^{failure_code}$"):
            provenance.table_text(second)
        row = parse_table_row_v1(provenance.table_text(first).encode())
        assert row["sheet"] == "Data"
        assert row["sheet_ordinal"] == first.prov[0].page_no
        assert row["cells"] == [
            ["A1", "0.00090000000000000001", "0.00090000000000000001", "builtin:0", False, 1, 1],
        ]


@pytest.mark.parametrize("reverse", (False, True), ids=("ascending", "descending"))
def test_successful_sheet_switch_and_cache_reuse_keep_native_values(
    tmp_path: Path, reverse: bool,
) -> None:
    """两个可转成同一浮点数的原生值仍按各自工作表恢复，不取消单表缓存或复用错误标签。"""
    path = tmp_path / "two-sheets.xlsx"
    first, second = _two_sheet_source(path, failure=None, reverse=reverse)
    with open_xlsx_cell_provenance_v1(path) as provenance:
        for table, expected, sheet in (
            (first, "0.00090000000000000001", "Data"),
            (first, "0.00090000000000000001", "Data"),
            (second, "0.00090000000000000002", "Other"),
            (second, "0.00090000000000000002", "Other"),
            (first, "0.00090000000000000001", "Data"),
        ):
            row = parse_table_row_v1(provenance.table_text(table).encode())
            assert row["sheet"] == sheet
            assert row["sheet_ordinal"] == table.prov[0].page_no
            assert row["cells"] == [["A1", expected, expected, "builtin:0", False, 1, 1]]


@pytest.mark.parametrize(("failure", "failure_code"), _SHEET_FAILURES)
def test_failed_sheet_is_never_published_as_cache_hit(tmp_path: Path, failure: str, failure_code: str) -> None:
    """同一坏表连续访问必须每次重新验证并拒绝，不能在解析前提前发布有效缓存身份。"""
    path = tmp_path / "two-sheets.xlsx"
    first, second = _two_sheet_source(path, failure=failure, reverse=False)
    with open_xlsx_cell_provenance_v1(path) as provenance:
        for _ in range(2):
            with pytest.raises(KnowledgeContractError, match=f"^{failure_code}$"):
                provenance.table_text(second)
        row = parse_table_row_v1(provenance.table_text(first).encode())
        assert row["sheet"] == "Data"
        assert row["cells"] == [
            ["A1", "0.00090000000000000001", "0.00090000000000000001", "builtin:0", False, 1, 1],
        ]


def test_valid_numeric_formula_cache_is_verified_but_never_promoted_to_literal(tmp_path: Path) -> None:
    """公式 t=n 的缓存值先满足原生十进制合同，但输出仍只保留 formula 标记和显示文本。"""
    path = tmp_path / "source.xlsx"
    table = _source_and_table(path, (_SourceCell("0.0900", "9%", formula="A2*100"),))
    with open_xlsx_cell_provenance_v1(path) as provenance:
        row = parse_table_row_v1(provenance.table_text(table).encode("utf-8"))
    assert row["cells"] == [["A1", "9%", None, "builtin:0", True, 1, 1]]
