"""XLSX provenance 对损坏归档、工作簿身份和 OOXML 整数字段统一失败关闭。"""

from __future__ import annotations

import zipfile
from pathlib import Path
from types import SimpleNamespace

import pytest

from agent_contracts.knowledge.primitives import KnowledgeContractError
from agent_contracts.knowledge.table import parse_table_row_v1
from knowledge_base.workers.xlsx_provenance import open_xlsx_cell_provenance_v1
from tests.unit.knowledge_base.import_processing._xlsx_test_support import (
    docling_table_v1,
    write_xlsx_fixture_v1,
)

_PACKAGE_REL_NS = "http://schemas.openxmlformats.org/package/2006/relationships"
_OFFICE_REL_NS = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"
_SPREADSHEET_NS = "http://schemas.openxmlformats.org/spreadsheetml/2006/main"


def _rewrite_member(path: Path, name: str, content: str | None) -> None:
    """重写单个 ZIP 成员；空内容参数表示删除成员，不改变其他真实归档字节。"""
    with zipfile.ZipFile(path) as archive:
        members = {item: archive.read(item) for item in archive.namelist()}
    if content is None:
        members.pop(name)
    else:
        members[name] = content.encode("utf-8")
    with zipfile.ZipFile(path, "w") as archive:
        for member, raw in members.items():
            archive.writestr(member, raw)


def _table(text: str = "1") -> SimpleNamespace:
    """只提供一个 Docling 单元格；工作簿结构仍由生产 provenance 读取和验证。"""
    return docling_table_v1([
        SimpleNamespace(
            start_row_offset_idx=0,
            start_col_offset_idx=0,
            row_span=1,
            col_span=1,
            text=text,
            column_header=False,
        )
    ])


def _one_sheet(path: Path, cell_xml: str = '<c r="A1"><v>1</v></c>') -> None:
    """写出单工作表真实 OOXML，调用用例只覆盖待验证字段。"""
    write_xlsx_fixture_v1(path, (("Data", f'<row r="1">{cell_xml}</row>'),))


def test_sparse_styled_rows_keep_original_coordinates_without_indexing_blanks(tmp_path: Path) -> None:
    """大量仅带样式的空白行不会耗尽来源单元格预算，末端原地址仍可核验。"""
    path = tmp_path / "sparse.xlsx"
    rows = "".join(f'<row r="{row}"><c r="A{row}" s="0"/></row>' for row in range(1, 10_001))
    rows += '<row r="10002"><c r="C10002"><v>42.50</v></c></row>'
    write_xlsx_fixture_v1(path, (("Data", rows),))
    with open_xlsx_cell_provenance_v1(path) as provenance:
        sheet, cells = provenance._sheet(1)
        assert sheet == "Data"
        assert tuple(cells) == ("C10002",)
        assert cells["C10002"].literal == "42.5"


def test_non_zip_source_is_mapped_to_controlled_source_error(tmp_path: Path) -> None:
    """扩展名不能把任意普通文件升级为 XLSX；BadZipFile 不得逃出来源边界。"""
    path = tmp_path / "source.xlsx"
    path.write_bytes(b"not-an-xlsx-archive")
    with (
        pytest.raises(KnowledgeContractError, match="^xlsx_source_invalid$"),
        open_xlsx_cell_provenance_v1(path),
    ):
        pass


@pytest.mark.parametrize("member", ("xl/workbook.xml", "xl/_rels/workbook.xml.rels"))
def test_missing_required_xml_member_is_controlled_provenance_failure(
    tmp_path: Path, member: str,
) -> None:
    """缺少工作簿或关系真源时统一拒绝，不泄漏 ZipFile KeyError。"""
    path = tmp_path / "source.xlsx"
    _one_sheet(path)
    _rewrite_member(path, member, None)
    code = "xlsx_relationship_target_invalid" if member == "xl/workbook.xml" else "xlsx_sheet_provenance_unavailable"
    with (
        pytest.raises(KnowledgeContractError, match=f"^{code}$"),
        open_xlsx_cell_provenance_v1(path),
    ):
        pass


def test_duplicate_workbook_relationship_id_is_rejected_before_sheet_binding(tmp_path: Path) -> None:
    """关系 ID 是工作表引用主键，重复项不得以后写覆盖前写的方式重新解释工作表。"""
    path = tmp_path / "source.xlsx"
    write_xlsx_fixture_v1(
        path,
        (
            ("Data", '<row r="1"><c r="A1"><v>1</v></c></row>'),
            ("Other", '<row r="1"><c r="A1"><v>2</v></c></row>'),
        ),
    )
    _rewrite_member(
        path,
        "xl/_rels/workbook.xml.rels",
        f'<Relationships xmlns="{_PACKAGE_REL_NS}">'
        f'<Relationship Id="rId1" Type="{_OFFICE_REL_NS}/worksheet" Target="worksheets/sheet1.xml"/>'
        f'<Relationship Id="rId1" Type="{_OFFICE_REL_NS}/worksheet" Target="worksheets/sheet2.xml"/>'
        "</Relationships>",
    )
    with (
        pytest.raises(KnowledgeContractError, match="^xlsx_relationship_target_invalid$"),
        open_xlsx_cell_provenance_v1(path),
    ):
        pass


def test_sheet_reference_must_point_to_a_worksheet_relationship(tmp_path: Path) -> None:
    """工作表 r:id 不能借用其他关系类型指向同名 XML 成员。"""
    path = tmp_path / "source.xlsx"
    _one_sheet(path)
    _rewrite_member(
        path,
        "xl/_rels/workbook.xml.rels",
        f'<Relationships xmlns="{_PACKAGE_REL_NS}">'
        f'<Relationship Id="rId1" Type="{_OFFICE_REL_NS}/styles" Target="worksheets/sheet1.xml"/>'
        "</Relationships>",
    )
    with (
        pytest.raises(KnowledgeContractError, match="^xlsx_sheet_provenance_unavailable$"),
        open_xlsx_cell_provenance_v1(path),
    ):
        pass


@pytest.mark.parametrize("duplicate", ("name", "target"))
def test_sheet_identity_cannot_alias_an_existing_name_or_member(
    tmp_path: Path, duplicate: str,
) -> None:
    """工作表名和实际 worksheet 成员均须一一对应，不能给同一来源制造第二 ordinal 身份。"""
    path = tmp_path / "source.xlsx"
    write_xlsx_fixture_v1(
        path,
        (
            ("Data", '<row r="1"><c r="A1"><v>1</v></c></row>'),
            ("Other", '<row r="1"><c r="A1"><v>2</v></c></row>'),
        ),
    )
    if duplicate == "name":
        with zipfile.ZipFile(path) as archive:
            workbook = archive.read("xl/workbook.xml").decode("utf-8")
        _rewrite_member(path, "xl/workbook.xml", workbook.replace('name="Other"', 'name="Data"'))
    else:
        with zipfile.ZipFile(path) as archive:
            relationships = archive.read("xl/_rels/workbook.xml.rels").decode("utf-8")
        _rewrite_member(
            path,
            "xl/_rels/workbook.xml.rels",
            relationships.replace('Target="worksheets/sheet2.xml"', 'Target="worksheets/sheet1.xml"'),
        )
    with (
        pytest.raises(KnowledgeContractError, match="^xlsx_sheet_provenance_unavailable$"),
        open_xlsx_cell_provenance_v1(path),
    ):
        pass


@pytest.mark.parametrize(
    ("cell_xml", "failure_code"),
    (
        ('<c r="A1" s="invalid"><v>1</v></c>', "xlsx_cell_format_invalid"),
        ('<c r="A1" t="s"><v>invalid</v></c>', "xlsx_shared_string_invalid"),
    ),
)
def test_malformed_cell_indices_do_not_leak_integer_conversion_errors(
    tmp_path: Path, cell_xml: str, failure_code: str,
) -> None:
    """样式与共享字符串索引属于不可信 OOXML uint32；非法词法统一映射为来源合同错误。"""
    path = tmp_path / "source.xlsx"
    if 't="s"' in cell_xml:
        write_xlsx_fixture_v1(
            path,
            (("Data", f'<row r="1">{cell_xml}</row>'),),
            shared_strings="<si><t>value</t></si>",
        )
    else:
        _one_sheet(path, cell_xml)
    with (
        pytest.raises(KnowledgeContractError, match=f"^{failure_code}$"),
        open_xlsx_cell_provenance_v1(path) as provenance,
    ):
        provenance.table_text(_table())


@pytest.mark.parametrize(
    "styles",
    (
        '<cellXfs count="1"><xf numFmtId="invalid"/></cellXfs>',
        '<numFmts count="2"><numFmt numFmtId="165" formatCode="A"/>'
        '<numFmt numFmtId="165" formatCode="B"/></numFmts><cellXfs count="1"><xf numFmtId="0"/></cellXfs>',
    ),
)
def test_malformed_or_ambiguous_style_identifiers_fail_closed(
    tmp_path: Path, styles: str,
) -> None:
    """样式 ID 解析与自定义格式主键都只有一种解释，不允许 ValueError 或后写覆盖。"""
    path = tmp_path / "source.xlsx"
    write_xlsx_fixture_v1(
        path,
        (("Data", '<row r="1"><c r="A1"><v>1</v></c></row>'),),
        styles=styles,
    )
    with (
        pytest.raises(KnowledgeContractError, match="^xlsx_cell_format_invalid$"),
        open_xlsx_cell_provenance_v1(path),
    ):
        pass


def test_uint32_lexical_normalization_preserves_supported_ooxml_forms(tmp_path: Path) -> None:
    """合法前导零和正号归一到同一整数与格式身份，不把词法差异带入规范表格。"""
    path = tmp_path / "source.xlsx"
    write_xlsx_fixture_v1(
        path,
        (("Data", '<row r="1"><c r="A1" t="s" s="+000"><v>+000</v></c></row>'),),
        shared_strings="<si><t>value</t></si>",
        styles='<cellXfs count="1"><xf numFmtId="+000"/></cellXfs>',
    )
    with open_xlsx_cell_provenance_v1(path) as provenance:
        text = provenance.table_text(_table("value"))
    row = parse_table_row_v1(text.encode("utf-8"))
    assert row["cells"] == [["A1", "value", None, "builtin:0", False, 1, 1]]


def test_unrelated_shared_strings_member_cannot_bypass_workbook_relationships(tmp_path: Path) -> None:
    """存在同名 ZIP 成员不代表 workbook 已绑定它；未引用 sharedStrings 不能提供单元格正文。"""
    path = tmp_path / "source.xlsx"
    write_xlsx_fixture_v1(
        path,
        (("Data", '<row r="1"><c r="A1" t="s"><v>0</v></c></row>'),),
        shared_strings="<si><t>value</t></si>",
    )
    with zipfile.ZipFile(path) as archive:
        relationships = archive.read("xl/_rels/workbook.xml.rels").decode("utf-8")
    marker = (
        f'<Relationship Id="rId2" Type="{_OFFICE_REL_NS}/sharedStrings" '
        'Target="sharedStrings.xml"/>'
    )
    _rewrite_member(path, "xl/_rels/workbook.xml.rels", relationships.replace(marker, ""))
    with (
        pytest.raises(KnowledgeContractError, match="^xlsx_shared_string_invalid$"),
        open_xlsx_cell_provenance_v1(path) as provenance,
    ):
        provenance.table_text(_table("value"))


def test_duplicate_singleton_relationship_type_is_rejected(tmp_path: Path) -> None:
    """sharedStrings 和 styles 都是 workbook 单例关系，重复类型不能靠任一成员择优。"""
    path = tmp_path / "source.xlsx"
    write_xlsx_fixture_v1(
        path,
        (("Data", '<row r="1"><c r="A1" t="s"><v>0</v></c></row>'),),
        shared_strings="<si><t>value</t></si>",
    )
    with zipfile.ZipFile(path) as archive:
        relationships = archive.read("xl/_rels/workbook.xml.rels").decode("utf-8")
        members = {name: archive.read(name) for name in archive.namelist()}
    duplicate = (
        f'<Relationship Id="rId3" Type="{_OFFICE_REL_NS}/sharedStrings" '
        'Target="sharedStrings-copy.xml"/>'
    )
    relationships = relationships.replace("</Relationships>", duplicate + "</Relationships>")
    members["xl/_rels/workbook.xml.rels"] = relationships.encode("utf-8")
    members["xl/sharedStrings-copy.xml"] = members["xl/sharedStrings.xml"]
    with zipfile.ZipFile(path, "w") as archive:
        for name, raw in members.items():
            archive.writestr(name, raw)
    with (
        pytest.raises(KnowledgeContractError, match="^xlsx_relationship_target_invalid$"),
        open_xlsx_cell_provenance_v1(path),
    ):
        pass
