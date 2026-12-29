"""来源 XML 按语法事件拒绝 DTD，普通声明字面量不能阻断工作簿来源链。"""

from __future__ import annotations

import io
import zipfile
from collections.abc import Iterator
from contextlib import contextmanager

import pytest

from agent_contracts.knowledge.primitives import KnowledgeContractError
from knowledge_base.application.import_processing.ooxml_package import OOXMLPackageV1
from knowledge_base.workers.xlsx_provenance import XlsxCellProvenanceV1

_MAIN = "http://schemas.openxmlformats.org/spreadsheetml/2006/main"
_REL = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"
_PACKAGE = "http://schemas.openxmlformats.org/package/2006/relationships"
_MEMBER = "xl/sharedStrings.xml"


@contextmanager
def _archive(members: dict[str, bytes]) -> Iterator[zipfile.ZipFile]:
    """构造只在内存存活的原生 ZIP；测试结束关闭所有句柄，不生成磁盘资产。"""
    with io.BytesIO() as source:
        with zipfile.ZipFile(source, "w", compression=zipfile.ZIP_DEFLATED) as archive:
            for name, raw in members.items():
                archive.writestr(name, raw)
        source.seek(0)
        with zipfile.ZipFile(source) as archive:
            yield archive


def _reader(archive: zipfile.ZipFile) -> XlsxCellProvenanceV1:
    """仅为成员读取边界绑定真实归档；完整工作簿用例仍走正常构造器。"""
    reader = XlsxCellProvenanceV1.__new__(XlsxCellProvenanceV1)
    reader._archive = archive
    reader._package = OOXMLPackageV1(archive)
    return reader


@pytest.mark.parametrize("word", ["DOCTYPE", "ENTITY"])
@pytest.mark.parametrize("context", ["comment", "processing_instruction", "cdata", "escaped"])
def test_declaration_words_in_non_declaration_contexts_are_not_rejected(word: str, context: str) -> None:
    """只依据 XML 语法区分声明和正文，保留正文中逐字出现的声明示例。"""
    literal = f"<!{word} example>"
    fragments = {
        "comment": (f"<!-- {literal} --><value>原值</value>", "原值"),
        "processing_instruction": (f"<?example {literal}?><value>原值</value>", "原值"),
        "cdata": (f"<value><![CDATA[{literal}]]></value>", literal),
        "escaped": (f"<value>&lt;!{word} example&gt;</value>", literal),
    }
    fragment, expected = fragments[context]
    with _archive({_MEMBER: ("<root>" + fragment + "</root>").encode()}) as archive:
        assert _reader(archive)._xml(_MEMBER).findtext("value") == expected


@pytest.mark.parametrize("declaration", [
    '<!DOCTYPE root>',
    '<!DOCTYPE root SYSTEM "file:///must-not-be-read.dtd">',
    '<!DOCTYPE root PUBLIC "example" "https://invalid.example/unreachable.dtd">',
    '<!DOCTYPE root [<!ENTITY hidden "expanded">]>',
    '<!DOCTYPE root [<!ENTITY % hidden SYSTEM "file:///must-not-be-read.dtd">%hidden;]>',
    '<!DOCTYPE root [<!ENTITY a "x"><!ENTITY b "&a;&a;">]>',
])
@pytest.mark.parametrize(
    "prefix",
    (
        pytest.param("", id="no-prefix"),
        pytest.param("<!--" + "x" * 65536 + "-->", id="long-comment-prefix"),
    ),
)
def test_actual_doctype_is_rejected_before_any_source_content_is_adopted(declaration: str, prefix: str) -> None:
    """内部、外部及参数实体声明均失败关闭；长注释前缀不能藏起真正的 DTD。"""
    raw = (prefix + declaration + "<root>原值</root>").encode()
    with _archive({_MEMBER: raw}) as archive, pytest.raises(
        KnowledgeContractError, match="^xlsx_provenance_xml_invalid$"
    ):
        _reader(archive)._xml(_MEMBER)


@pytest.mark.parametrize("raw", [
    b"<root>&undeclared;</root>",
    b'<!ENTITY example "value"><root/>',
    b"<root>",
    b"<root>\xff</root>",
    b"<root>\x00</root>",
    b"<!doctype root><root/>",
    b'<?xml version="1.0" encoding="UTF-16"?><root/>',
])
def test_malformed_or_mismatched_encoding_keeps_the_existing_error_contract(raw: bytes) -> None:
    """语法错误、未知实体、非法编码和 NUL 不因取消字符串黑名单而获准进入。"""
    with _archive({_MEMBER: raw}) as archive, pytest.raises(
        KnowledgeContractError, match="^xlsx_provenance_xml_invalid$"
    ):
        _reader(archive)._xml(_MEMBER)


@pytest.mark.parametrize("encoding", ["utf-8", "utf-8-sig", "utf-16", "utf-16-le", "utf-16-be"])
def test_unicode_xml_bytes_preserve_visible_text(encoding: str) -> None:
    """合法 UTF-8 和 UTF-16 原始字节经过共同解析器，中文和转义语义一致。"""
    with _archive({_MEMBER: "<root>中文 &amp; 原值</root>".encode(encoding)}) as archive:
        assert _reader(archive)._xml(_MEMBER).text == "中文 & 原值"


def _workbook() -> dict[str, bytes]:
    """生成实际关系链、样式和共享字符串；无需 Docling、模型或数据库。"""
    return {
        "_rels/.rels": (
            f'<Relationships xmlns="{_PACKAGE}"><Relationship Id="main" '
            f'Type="{_REL}/officeDocument" Target="xl/workbook.xml"/></Relationships>'
        ).encode(),
        "xl/workbook.xml": (
            f'<workbook xmlns="{_MAIN}" xmlns:r="{_REL}"><sheets>'
            '<sheet name="来源" sheetId="1" r:id="sheet"/></sheets></workbook>'
        ).encode(),
        "xl/_rels/workbook.xml.rels": (
            f'<Relationships xmlns="{_PACKAGE}">'
            f'<Relationship Id="sheet" Type="{_REL}/worksheet" Target="worksheets/sheet.xml"/>'
            f'<Relationship Id="strings" Type="{_REL}/sharedStrings" Target="sharedStrings.xml"/>'
            f'<Relationship Id="styles" Type="{_REL}/styles" Target="styles.xml"/>'
            '</Relationships>'
        ).encode(),
        "xl/styles.xml": f'<styleSheet xmlns="{_MAIN}"><cellXfs><xf numFmtId="0"/></cellXfs></styleSheet>'.encode(),
        _MEMBER: f'<sst xmlns="{_MAIN}"><si><t>原值</t></si></sst>'.encode(),
        "xl/worksheets/sheet.xml": (
            f'<worksheet xmlns="{_MAIN}"><sheetData><row r="1">'
            '<c r="A1" t="s"><v>0</v></c></row></sheetData></worksheet>'
        ).encode(),
    }


@pytest.mark.parametrize("member", tuple(_workbook()))
def test_harmless_comment_does_not_break_any_workbook_provenance_member(member: str) -> None:
    """完整构造和工作表读取共用成员入口，任意部件注释均不改变原单元格身份。"""
    members = _workbook()
    members[member] = b'<!-- literal <!DOCTYPE example> and <!ENTITY example "value"> -->' + members[member]
    with _archive(members) as archive:
        reader = XlsxCellProvenanceV1(archive)
        sheet, cells = reader._sheet(1)
        assert sheet == "来源"
        assert cells["A1"].text == "原值"
        assert cells["A1"].literal is None


@pytest.mark.parametrize("kind", ["shared", "inline"])
def test_cdata_literal_survives_the_complete_native_cell_source_chain(kind: str) -> None:
    """共享与内联字符串都保留同一可见来源文本，不能误判为 DTD 或过滤正文。"""
    members = _workbook()
    text = '<![CDATA[<!DOCTYPE example><!ENTITY item "原值">]]>'
    if kind == "shared":
        members[_MEMBER] = f'<sst xmlns="{_MAIN}"><si><t>{text}</t></si></sst>'.encode()
    else:
        members["xl/worksheets/sheet.xml"] = (
            f'<worksheet xmlns="{_MAIN}"><sheetData><row r="1">'
            f'<c r="A1" t="inlineStr"><is><t>{text}</t></is></c></row></sheetData></worksheet>'
        ).encode()
    with _archive(members) as archive:
        reader = XlsxCellProvenanceV1(archive)
        assert reader._sheet(1)[1]["A1"].text == '<!DOCTYPE example><!ENTITY item "原值">'


@pytest.mark.parametrize("member", tuple(_workbook()))
def test_actual_doctype_in_any_member_rejects_the_workbook(member: str) -> None:
    """各部件中的真实声明都不能被注释放行规则绕过。"""
    members = _workbook()
    members[member] = b'<!DOCTYPE example [<!ENTITY example "value">]>' + members[member]
    with _archive(members) as archive, pytest.raises(
        KnowledgeContractError, match="^xlsx_provenance_xml_invalid$"
    ):
        XlsxCellProvenanceV1(archive)._sheet(1)


def test_missing_and_empty_archive_members_remain_rejected() -> None:
    """成员存在性和正长度限制与 XML 语义检查分别保持原职责。"""
    with _archive({_MEMBER: b""}) as archive:
        reader = _reader(archive)
        with pytest.raises(KnowledgeContractError, match="^xlsx_provenance_member_limit$"):
            reader._xml(_MEMBER)
        with pytest.raises(KnowledgeContractError, match="^xlsx_provenance_xml_invalid$"):
            reader._xml("missing.xml")
