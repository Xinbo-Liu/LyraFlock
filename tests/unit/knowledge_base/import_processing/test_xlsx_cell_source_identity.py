"""以真实 OOXML 原件核对候选单元格；不一致内容不得降级成为可检索正文。"""

from __future__ import annotations

import hashlib
import zipfile
from pathlib import Path
from types import SimpleNamespace as Node
from xml.sax.saxutils import escape

import pytest

from agent_contracts.knowledge.primitives import KnowledgeContractError
from agent_contracts.knowledge.table import parse_table_row_v1
from agent_contracts.knowledge.table_reading import readable_material_text_v1
from knowledge_base.domain.analysis.source_numbers import source_number_positions_v1
from knowledge_base.domain.analysis.table_rows import table_retrieval_text_v1
from knowledge_base.domain.query.rules import material_identifier_aliases_v1
from knowledge_base.workers.xlsx_provenance import XlsxCellProvenanceV1, open_xlsx_cell_provenance_v1
from tests.unit.knowledge_base.import_processing._xlsx_test_support import docling_table_v1, write_xlsx_fixture_v1


def _workbook(path: Path, cells: str, *, shared_strings: str | None = None) -> None:
    """写出一个工作表的真实原件；单元格类型、原值和字符串节点由用例显式给出。"""
    write_xlsx_fixture_v1(path, (("Data", f'<row r="1">{cells}</row>'),), shared_strings=shared_strings)


def _table(*values: str) -> Node:
    """候选只提供转换器的结构与显示文本，不替代原件读取、比较或行组编码。"""
    return docling_table_v1([
        Node(start_row_offset_idx=0, start_col_offset_idx=column, row_span=1, col_span=1,
             text=value, column_header=False)
        for column, value in enumerate(values)
    ])


def _cells(text: str) -> list[list[object]]:
    """从实际规范编码独立回读完整单元格，不直接检查未验证的候选对象。"""
    row = parse_table_row_v1(text.encode("utf-8"))
    cells = row["cells"]
    assert isinstance(cells, list)
    result: list[list[object]] = []
    for cell in cells:
        assert isinstance(cell, list)
        result.append(cell)
    return result


@pytest.mark.parametrize("address", ("XFE1", "A1048577"))
def test_source_cell_identity_rejects_a1_shape_outside_physical_grid(
    tmp_path: Path, address: str,
) -> None:
    """原 OOXML 地址即使语法可解析，也必须在读取整张工作表时拒绝物理网格外单元格。"""
    path = tmp_path / "source.xlsx"
    _workbook(path, f'<c r="{address}"><v>1</v></c>')
    with zipfile.ZipFile(path) as archive, pytest.raises(
        KnowledgeContractError, match="^xlsx_cell_identity_invalid$",
    ):
        XlsxCellProvenanceV1(archive).table_text(_table("1"))


@pytest.mark.parametrize(("original", "displayed"), (
    ("100", "999"), ("0", "1"), ("-2.5", "2.5"), ("1e2", "101"),
    ("0.0009", "0.0008"), ("1e-100", "0"),
))
def test_numeric_mismatch_cannot_be_downgraded_to_text(tmp_path: Path, original: str, displayed: str) -> None:
    """两个有限数已经证实不同，必须拒绝整份候选，不能只清空数值资格。"""
    path = tmp_path / "source.xlsx"
    _workbook(path, f'<c r="A1"><v>{original}</v></c>')
    with zipfile.ZipFile(path) as archive, pytest.raises(
        KnowledgeContractError, match="^xlsx_docling_cell_source_mismatch$",
    ):
        XlsxCellProvenanceV1(archive).table_text(_table(displayed))


@pytest.mark.parametrize(("original", "displayed", "canonical"), (
    ("100", "100.0", "100"), ("1e2", "100", "100"),
    ("-2.50", "-2.5", "-2.5"), ("-0", "0", "0"),
    ("0.00090000000000000001", "0.0009", "0.00090000000000000001"),
))
def test_equivalent_numeric_display_preserves_original_decimal(
    tmp_path: Path, original: str, displayed: str, canonical: str,
) -> None:
    """沿现有有限浮点显示等价合同恢复原十进制，不改为输出转换器舍入值。"""
    path = tmp_path / "source.xlsx"
    _workbook(path, f'<c r="A1"><v>{original}</v></c>')
    with zipfile.ZipFile(path) as archive:
        text = XlsxCellProvenanceV1(archive).table_text(_table(displayed))
    assert _cells(text) == [["A1", canonical, canonical, "builtin:0", False, 1, 1]]
    row = parse_table_row_v1(text.encode())
    assert row["source_digest"] == "sha256:" + hashlib.sha256(path.read_bytes()).hexdigest()


@pytest.mark.parametrize("displayed", ("nan", "inf", "-inf", "1e309"))
def test_nonfinite_numeric_display_remains_rejected(tmp_path: Path, displayed: str) -> None:
    """非有限显示值按非有限错误拒绝，与有限数值不等价的错误分类区分。"""
    path = tmp_path / "source.xlsx"
    _workbook(path, '<c r="A1"><v>100</v></c>')
    with zipfile.ZipFile(path) as archive, pytest.raises(
        KnowledgeContractError, match="^xlsx_numeric_display_nonfinite$",
    ):
        XlsxCellProvenanceV1(archive).table_text(_table(displayed))


def test_rejected_numeric_candidate_does_not_poison_same_source_retry(tmp_path: Path) -> None:
    """后一个单元格失配时不返回前缀；原件缓存仍能服务随后完整正确的候选。"""
    path = tmp_path / "source.xlsx"
    _workbook(path, '<c r="A1"><v>100</v></c><c r="B1"><v>200</v></c>')
    before = path.read_bytes()
    with zipfile.ZipFile(path) as archive:
        source = XlsxCellProvenanceV1(archive)
        with pytest.raises(KnowledgeContractError, match="^xlsx_docling_cell_source_mismatch$"):
            source.table_text(_table("100", "999"))
        cells = _cells(source.table_text(_table("100", "200")))
    assert [cell[1:3] for cell in cells] == [["100", "100"], ["200", "200"]]
    assert path.read_bytes() == before


def _text_workbook(path: Path, kind: str, value: str) -> None:
    """三种原生字符串表示均保留原类型，不把单元格文本当成布尔元数据。"""
    if kind == "inlineStr":
        _workbook(path, f'<c r="A1" t="inlineStr"><is><t>{value}</t></is></c>')
    elif kind == "s":
        _workbook(path, '<c r="A1" t="s"><v>0</v></c>', shared_strings=f'<si><t>{value}</t></si>')
    else:
        assert kind == "str"
        _workbook(path, f'<c r="A1" t="str"><v>{value}</v></c>')


@pytest.mark.parametrize("kind", ("inlineStr", "s", "str"))
@pytest.mark.parametrize(("original", "displayed"), (("0", "False"), ("1", "True")))
def test_string_cell_cannot_borrow_boolean_conversion(
    tmp_path: Path, kind: str, original: str, displayed: str,
) -> None:
    """字符串零和一不具有布尔来源；拒绝借用布尔转换放行不同正文。"""
    path = tmp_path / "source.xlsx"
    _text_workbook(path, kind, original)
    with zipfile.ZipFile(path) as archive, pytest.raises(
        KnowledgeContractError, match="^xlsx_docling_cell_source_mismatch$",
    ):
        XlsxCellProvenanceV1(archive).table_text(_table(displayed))


@pytest.mark.parametrize("kind", ("inlineStr", "s", "str"))
@pytest.mark.parametrize("original", ("0", "1"))
def test_string_zero_and_one_remain_strings(tmp_path: Path, kind: str, original: str) -> None:
    """真实文本零和一原样进入规范正文，不产生原生数值资格。"""
    path = tmp_path / "source.xlsx"
    _text_workbook(path, kind, original)
    with zipfile.ZipFile(path) as archive:
        cells = _cells(XlsxCellProvenanceV1(archive).table_text(_table(original)))
    assert cells == [["A1", original, None, "builtin:0", False, 1, 1]]


@pytest.mark.parametrize(("original", "displayed"), (("0", "False"), ("1", "True")))
def test_native_boolean_uses_source_type(tmp_path: Path, original: str, displayed: str) -> None:
    """只有原件显式布尔类型才具有对应显示值；布尔不能成为数值事实。"""
    path = tmp_path / "source.xlsx"
    _workbook(path, f'<c r="A1" t="b"><v>{original}</v></c>')
    with zipfile.ZipFile(path) as archive:
        cells = _cells(XlsxCellProvenanceV1(archive).table_text(_table(displayed)))
    assert cells == [["A1", displayed, None, "builtin:0", False, 1, 1]]


@pytest.mark.parametrize(("original", "displayed"), (
    ("0", "0"), ("1", "1"), ("0", "True"), ("1", "False"),
))
def test_boolean_candidate_must_match_decoded_source(tmp_path: Path, original: str, displayed: str) -> None:
    """布尔统一由原件解码后核对，候选不能选择原编码或相反逻辑值。"""
    path = tmp_path / "source.xlsx"
    _workbook(path, f'<c r="A1" t="b"><v>{original}</v></c>')
    with zipfile.ZipFile(path) as archive, pytest.raises(
        KnowledgeContractError, match="^xlsx_docling_cell_source_mismatch$",
    ):
        XlsxCellProvenanceV1(archive).table_text(_table(displayed))


def test_boolean_and_text_identity_are_independent_on_retry(tmp_path: Path) -> None:
    """同表布尔与文本逐格核原类型，错误候选不污染缓存或扩散到相邻格。"""
    path = tmp_path / "source.xlsx"
    _workbook(path, '<c r="A1" t="b"><v>1</v></c><c r="B1" t="inlineStr"><is><t>1</t></is></c>')
    with zipfile.ZipFile(path) as archive:
        source = XlsxCellProvenanceV1(archive)
        with pytest.raises(KnowledgeContractError, match="^xlsx_docling_cell_source_mismatch$"):
            source.table_text(_table("True", "True"))
        cells = _cells(source.table_text(_table("True", "1")))
    assert [cell[1:3] for cell in cells] == [["True", None], ["1", None]]


def test_source_type_rejection_preserves_stable_file_read_retry(tmp_path: Path) -> None:
    """稳定文件入口在类型失配时关闭原件，重新打开仍读取同一正确原文。"""
    path = tmp_path / "source.xlsx"
    _text_workbook(path, "inlineStr", "1")
    before = path.read_bytes()
    with (
        pytest.raises(KnowledgeContractError, match="^xlsx_docling_cell_source_mismatch$"),
        open_xlsx_cell_provenance_v1(path) as source,
    ):
        source.table_text(_table("True"))
    with open_xlsx_cell_provenance_v1(path) as source:
        assert _cells(source.table_text(_table("1")))[0][1:3] == ["1", None]
    assert path.read_bytes() == before


@pytest.mark.parametrize(
    ("cell_xml", "displayed", "failure_code"),
    (
        ('<c r="A1" t="b"><v>2</v></c>', "2", "xlsx_cell_type_invalid"),
        ('<c r="A1" t="unknown"><v>value</v></c>', "value", "xlsx_cell_type_invalid"),
        ('<c r="A1"><f>A2*100</f><v>invalid</v></c>', "anything", "xlsx_numeric_literal_invalid"),
    ),
)
def test_invalid_ooxml_cell_type_semantics_fail_before_candidate_text_can_match(
    tmp_path: Path, cell_xml: str, displayed: str, failure_code: str,
) -> None:
    """类型字段本身非法时，即使 Docling 文本恰好匹配原 v，也不能降级成普通正文。"""
    path = tmp_path / "source.xlsx"
    _workbook(path, cell_xml)
    with zipfile.ZipFile(path) as archive, pytest.raises(
        KnowledgeContractError, match=f"^{failure_code}$",
    ):
        XlsxCellProvenanceV1(archive).table_text(_table(displayed))



def _phonetic_workbook(
    path: Path, kind: str, rich: bool, *, visible: str = "供应方 DOC-12345", phonetic: str = "注音 DOC-24025 999",
) -> None:
    """真实原件把可见文本与 rPh 注音分开，旁边保留独立原生小数供下游数值链核对。"""
    if rich:
        pieces = (visible[:3], visible[3:])
        text = "".join(f'<r><t xml:space="preserve">{escape(piece)}</t></r>' for piece in pieces)
    else:
        text = f'<t xml:space="preserve">{escape(visible)}</t>'
    text += f'<rPh sb="0" eb="3"><t>{escape(phonetic)}</t></rPh>'
    numeric = '<c r="B1"><v>0.240205</v></c>'
    if kind == "s":
        _workbook(path, '<c r="A1" t="s"><v>0</v></c>' + numeric, shared_strings=f'<si>{text}</si>')
    else:
        assert kind == "inlineStr"
        _workbook(path, f'<c r="A1" t="inlineStr"><is>{text}</is></c>' + numeric)


@pytest.mark.parametrize("kind", ("inlineStr", "s"))
@pytest.mark.parametrize("rich", (False, True), ids=("plain", "rich-runs"))
def test_phonetic_annotation_never_becomes_retrieval_text_or_document_alias(
    tmp_path: Path, kind: str, rich: bool,
) -> None:
    """原件→来源复核→规范行→检索、预览、别名与数值位置共用正确正文，不把注音拼入事实。"""
    path = tmp_path / "phonetic.xlsx"
    _phonetic_workbook(path, kind, rich)
    original = path.read_bytes()
    source_digest = "sha256:" + hashlib.sha256(original).hexdigest()
    with open_xlsx_cell_provenance_v1(path) as source:
        text = source.table_text(_table("供应方 DOC-12345", "0.240205"))
    assert _cells(text) == [
        ["A1", "供应方 DOC-12345", None, "builtin:0", False, 1, 1],
        ["B1", "0.240205", "0.240205", "builtin:0", False, 1, 1],
    ]
    assert parse_table_row_v1(text.encode())["source_digest"] == source_digest
    assert table_retrieval_text_v1(text) == "Data\n供应方 DOC-12345\t0.240205"
    assert "注音" not in readable_material_text_v1(text)
    aliases = material_identifier_aliases_v1(material_ref="01940000-0000-7000-8000-000000000001", text=text)
    assert tuple(item["normalized_value"] for item in aliases) == ("DOC-12345",)
    positions = tuple(source_number_positions_v1(text, material_kind="table", native_source_digest=source_digest))
    assert len(positions) == 1
    start, end, value = positions[0]
    assert value == "0.240205" and text.encode()[start:end] == b"0.240205"
    assert path.read_bytes() == original


@pytest.mark.parametrize("kind", ("inlineStr", "s"))
@pytest.mark.parametrize("rich", (False, True), ids=("plain", "rich-runs"))
@pytest.mark.parametrize("displayed", ("供应方 DOC-12345注音 DOC-24025 999", "错误供应方"),
                         ids=("annotation-injected", "visible-mismatch"))
def test_phonetic_metadata_cannot_authorize_wrong_display_and_retry_is_clean(
    tmp_path: Path, kind: str, rich: bool, displayed: str,
) -> None:
    """拼入注音和修改可见正文都拒绝；同一来源后续正确候选不继承错误文本或失效缓存。"""
    path = tmp_path / "phonetic.xlsx"
    _phonetic_workbook(path, kind, rich)
    with open_xlsx_cell_provenance_v1(path) as source:
        with pytest.raises(KnowledgeContractError, match="^xlsx_docling_cell_source_mismatch$"):
            source.table_text(_table(displayed, "0.240205"))
        assert _cells(source.table_text(_table("供应方 DOC-12345", "0.240205")))[0][1] == "供应方 DOC-12345"


@pytest.mark.parametrize("kind", ("inlineStr", "s"))
@pytest.mark.parametrize("rich", (False, True), ids=("plain", "rich-runs"))
def test_visible_text_equal_to_phonetic_text_is_not_deleted(tmp_path: Path, kind: str, rich: bool) -> None:
    """依据 XML 节点职责取正文，不按注音字符串替换正文，真实内容出现相同文字仍保留。"""
    path = tmp_path / "phonetic.xlsx"
    _phonetic_workbook(path, kind, rich, visible="供应方", phonetic="供应方")
    with open_xlsx_cell_provenance_v1(path) as source:
        assert _cells(source.table_text(_table("供应方", "0.240205")))[0][1] == "供应方"
