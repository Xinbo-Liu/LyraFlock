"""链接原文、位置和数值职责共用同一记录，不访问目标或计算字段/公式。"""

from __future__ import annotations

import io
import zipfile
from pathlib import Path, PurePosixPath
from types import SimpleNamespace

import pytest

from agent_contracts.knowledge.evidence import ByteRangeV1, EvidenceLocatorV1
from agent_contracts.knowledge.primitives import KnowledgeContractError
from knowledge_base.application.import_processing.docx_links import docx_source_links_v1
from knowledge_base.application.import_processing.ooxml_package import OOXMLPackageV1
from knowledge_base.application.import_processing.source_links import SourceLinkV1
from knowledge_base.domain.analysis.source_numbers import source_number_positions_v1
from knowledge_base.domain.import_processing.imports import ImportMediaTypeV1
from knowledge_base.workers.document_parser_once import _iter_docling_nodes
from knowledge_base.workers.xlsx_provenance import XlsxCellProvenanceV1
from tests.unit.knowledge_base.import_processing._xlsx_test_support import write_xlsx_fixture_v1

_WORD = "http://schemas.openxmlformats.org/wordprocessingml/2006/main"
_REL = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"


def _docx_field(instruction: str, result: str, *, closed: bool = True) -> str:
    """生成带原缓存结果的复杂字段，不借助 Word 或计算字段。"""
    return (
        '<w:r><w:fldChar w:fldCharType="begin"/></w:r>'
        f'<w:r><w:instrText>{instruction}</w:instrText></w:r>'
        '<w:r><w:fldChar w:fldCharType="separate"/></w:r>' + result
        + ('<w:r><w:fldChar w:fldCharType="end"/></w:r>' if closed else '')
    )


def _read_docx_links(content: str, *, root: str = "document") -> tuple[SourceLinkV1, ...]:
    """构造单个 Word XML 部件并经过真实包索引和事件读取器。"""
    raw = io.BytesIO()
    content_type = "document.main" if root == "document" else root
    with zipfile.ZipFile(raw, "w") as archive:
        archive.writestr("[Content_Types].xml", (
            '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">'
            '<Default Extension="xml" '
            f'ContentType="application/vnd.openxmlformats-officedocument.wordprocessingml.{content_type}+xml"/>'
            '</Types>'
        ))
        archive.writestr(f"word/{root}.xml", f'<w:{root} xmlns:w="{_WORD}">{content}</w:{root}>')
    with zipfile.ZipFile(raw) as archive:
        return tuple(docx_source_links_v1(OOXMLPackageV1(archive)))


@pytest.mark.parametrize("nested_kind", ["complex", "simple"])
def test_docx_nested_result_keeps_literal_target_and_complete_display(nested_kind: str) -> None:
    """结果中的 PAGE 字段只提供缓存文字，不能把外层固定地址变成动态目标。"""
    nested = (_docx_field("PAGE", "<w:r><w:t>42</w:t></w:r>") if nested_kind == "complex" else
              '<w:fldSimple w:instr="PAGE"><w:r><w:t>42</w:t></w:r></w:fldSimple>')
    outer = _docx_field('HYPERLINK "https://example.com/report"',
                        '<w:r><w:t>报告第</w:t></w:r>' + nested + '<w:r><w:t>页</w:t></w:r>')

    links = _read_docx_links(f"<w:body><w:p>{outer}</w:p></w:body>")

    assert len(links) == 1
    assert links[0].target == "https://example.com/report"
    assert links[0].display_text == "报告第42页" and links[0].limitation is None


@pytest.mark.parametrize("nested_kind", ["complex", "simple"])
def test_docx_nested_instruction_does_not_expose_partial_target(nested_kind: str) -> None:
    """字段代码中嵌套结果参与地址构造；已有字符串前缀不能冒充完整目标。"""
    nested = (_docx_field("MERGEFIELD Target", '<w:r><w:t>42</w:t></w:r>') if nested_kind == "complex" else
              '<w:fldSimple w:instr="MERGEFIELD Target"><w:r><w:t>42</w:t></w:r></w:fldSimple>')
    field = (
        '<w:r><w:fldChar w:fldCharType="begin"/></w:r>'
        '<w:r><w:instrText>HYPERLINK "https://example.com/" </w:instrText></w:r>' + nested
        + '<w:r><w:fldChar w:fldCharType="separate"/></w:r><w:r><w:t>动态地址</w:t></w:r>'
        '<w:r><w:fldChar w:fldCharType="end"/></w:r>'
    )

    link, = _read_docx_links(f"<w:body><w:p>{field}</w:p></w:body>")

    assert link.target is None and link.limitation is not None
    assert link.display_text == "动态地址"


@pytest.mark.parametrize(("root", "story"), [("footnotes", "footnote"), ("endnotes", "endnote"),
                                             ("comments", "comment")])
def test_docx_incomplete_fields_cannot_continue_in_another_story(root: str, story: str) -> None:
    """独立批注或脚注共享 XML 部件，但不能共享未闭合字段状态。"""
    first = _docx_field('HYPERLINK "https://example.com/first"', '<w:r><w:t>第一条</w:t></w:r>', closed=False)
    second = '<w:r><w:t>第二条</w:t></w:r><w:r><w:fldChar w:fldCharType="end"/></w:r>'
    link, = _read_docx_links(
        f'<w:{story} w:id="1"><w:p>{first}</w:p></w:{story}>'
        f'<w:{story} w:id="2"><w:p>{second}</w:p></w:{story}>', root=root,
    )

    assert link.target is None and "未完整闭合" in (link.limitation or "")
    assert link.display_text == "第一条" and ("paragraph", "1") in link.location


def test_docx_textbox_stories_are_independent_and_outer_field_spans_paragraphs() -> None:
    """同深度文本框不能续接彼此，正文的跨段落字段仍可正常闭合。"""
    outer = _docx_field('HYPERLINK "https://example.com/outer"', '<w:r><w:t>前</w:t></w:r>', closed=False)
    inner = _docx_field('HYPERLINK "https://example.com/inner"', '<w:r><w:t>框内</w:t></w:r>', closed=False)
    content = (
        f'<w:body><w:p>{outer}<w:r><w:pict><w:txbxContent><w:p>{inner}</w:p></w:txbxContent></w:pict></w:r>'
        '<w:r><w:pict><w:txbxContent><w:p><w:r><w:t>另一框</w:t></w:r>'
        '<w:r><w:fldChar w:fldCharType="end"/></w:r></w:p></w:txbxContent></w:pict></w:r></w:p>'
        '<w:p><w:r><w:t>后</w:t></w:r><w:r><w:fldChar w:fldCharType="end"/></w:r></w:p></w:body>'
    )

    inner_link, outer_link = _read_docx_links(content)

    assert inner_link.target is None and inner_link.display_text == "框内"
    assert ("paragraph", "2") in inner_link.location
    assert outer_link.target == "https://example.com/outer" and outer_link.display_text == "前后"
    assert ("paragraph", "1") in outer_link.location


def test_docx_incomplete_fields_share_the_existing_link_limit(monkeypatch: pytest.MonkeyPatch) -> None:
    """小限额覆盖正常链接及故事结束时发布的未闭合链接，无需构造十万条内容。"""
    from knowledge_base.application.import_processing import docx_links

    monkeypatch.setattr(docx_links, "_MAXIMUM_LINKS_PER_PART", 2)
    complete = _docx_field('HYPERLINK "https://example.com/complete"', '<w:r><w:t>完整</w:t></w:r>')
    pending = _docx_field('HYPERLINK "https://example.com/pending"', '<w:r><w:t>未闭合</w:t></w:r>', closed=False)
    with pytest.raises(KnowledgeContractError, match="^source_link_count_limit$"):
        _read_docx_links(f"<w:body><w:p>{complete}{complete}{pending}</w:p></w:body>")


def test_docx_simple_field_closes_nested_state_and_preserves_long_cached_text() -> None:
    """XML 包装关闭后字段不再捕获后文；长缓存跨解析块时仍保留原字节对应文字。"""
    label = "原文" * 25_000
    pending = _docx_field("PAGE", f"<w:r><w:t>{label}</w:t></w:r>", closed=False)
    content = (
        '<w:body><w:p><w:fldSimple w:instr=\'HYPERLINK "https://example.com/report"\'>' + pending
        + '</w:fldSimple><w:r><w:t>外部正文</w:t></w:r>'
        '<w:r><w:fldChar w:fldCharType="end"/></w:r></w:p></w:body>'
    )
    link, = _read_docx_links(content)
    assert link.target == "https://example.com/report" and link.display_text == label


@pytest.mark.parametrize(("target", "part"), [
    ("https://example.com/2026?a=42", "word/document.xml"),
    ("http://example.com/1", "content/main.xml"),
    ("mailto:team@example.com", "content/main.xml"),
])
def test_docx_explicit_and_field_links_keep_text_target_and_position(target: str, part: str) -> None:
    raw = io.BytesIO()
    with zipfile.ZipFile(raw, "w") as archive:
        archive.writestr("[Content_Types].xml", (
            '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">'
            '<Default Extension="xml" '
            'ContentType="application/vnd.openxmlformats-officedocument.wordprocessingml.document.main+xml"/>'
            '<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>'
            '</Types>'
        ))
        archive.writestr("_rels/.rels", (
            '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
            f'<Relationship Id="main" Type="{_REL}/officeDocument" Target="{part}"/>'
            '</Relationships>'
        ))
        archive.writestr(part, (
            f'<w:document xmlns:w="{_WORD}" xmlns:r="{_REL}"><w:body><w:tbl><w:tr><w:tc><w:p>'
            '<w:hyperlink r:id="link"><w:r><w:t>报告 2026</w:t></w:r></w:hyperlink>'
            f'<w:fldSimple w:instr=\'HYPERLINK "{target}"\'><w:r><w:t>字段文字</w:t></w:r></w:fldSimple>'
            '<w:r><w:fldChar w:fldCharType="begin"/></w:r>'
            f'<w:r><w:instrText> HYPERLINK "{target}" </w:instrText></w:r>'
            '<w:r><w:fldChar w:fldCharType="separate"/></w:r><w:r><w:t>复杂字段</w:t></w:r>'
            '<w:r><w:fldChar w:fldCharType="end"/></w:r></w:p></w:tc></w:tr></w:tbl></w:body></w:document>'
        ))
        path = PurePosixPath(part)
        archive.writestr(str(path.parent / "_rels" / (path.name + ".rels")), (
            '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
            f'<Relationship Id="link" Type="{_REL}/hyperlink" Target="{target}" TargetMode="External"/>'
            '</Relationships>'
        ))
    with zipfile.ZipFile(raw) as archive:
        links = tuple(docx_source_links_v1(OOXMLPackageV1(archive)))
    assert [link.display_text for link in links] == ["报告 2026", "字段文字", "复杂字段"]
    assert all(link.target == target for link in links)
    assert all(("part", part) in link.location and ("table", "1") in link.location for link in links)
    assert all(("paragraph", "1") in link.location and ("column", "1") in link.location for link in links)


def test_xlsx_formula_targets_are_literal_and_raw_cells_are_unchanged(tmp_path: Path) -> None:
    path = tmp_path / "links.xlsx"
    write_xlsx_fixture_v1(path, (("资料", (
        '<row r="1"><c r="A1"><v>42.5</v></c>'
        '<c r="B1" t="str"><f>HYPERLINK("https://example.com/2026", "报告 2026")</f><v>报告 2026</v></c>'
        '<c r="C1" t="str"><f>HYPERLINK(A2, "动态")</f><v>动态</v></c></row>'
    )),))
    with zipfile.ZipFile(path) as archive:
        provenance = XlsxCellProvenanceV1(archive)
        links = tuple(provenance.source_links())
        cells = provenance._sheet(1)[1]
    assert cells["A1"].literal == "42.5"
    assert cells["B1"].formula and cells["B1"].literal is None
    assert links[0].display_text == "报告 2026" and links[0].target == "https://example.com/2026"
    assert links[1].target is None and links[1].limitation is not None
    assert ("cell", "B1") in links[0].location and ("sheet", "资料") in links[0].location
    document = SimpleNamespace(iterate_items=lambda: iter(()))
    nodes = tuple(_iter_docling_nodes(document, source_path=path, media_type=ImportMediaTypeV1.XLSX))
    assert [node.material_kind for node in nodes] == ["table", "prose", "prose"]
    assert nodes[1].node_path == links[0].node_path
    assert "https://example.com/2026" in nodes[1].canonical_utf8.decode()


def test_link_numbers_are_excluded_by_locator_without_changing_prose_numbers() -> None:
    link = SourceLinkV1("pdf", "报告 2026", "https://example.com/42", (("page", "3"), ("annotation", "1")))
    content = link.text()
    locator = EvidenceLocatorV1({"locator_kind": "canonical_node", "node_ordinal": 1,
                                 "node_path": link.node_path, "byte_range": ByteRangeV1(0, len(content.encode()))})
    assert tuple(source_number_positions_v1(content, material_kind="prose", locator=locator)) == ()
    assert [value for _, _, value in source_number_positions_v1(
        "报告 2026；金额 42.5", material_kind="prose")] == ["2026", "42.5"]


@pytest.mark.parametrize("target", ["file:///etc/passwd", "javascript:alert(1)", "\\\\host\\document", "ftp://example.com"])
def test_non_document_link_protocols_are_restricted(target: str) -> None:
    with pytest.raises(KnowledgeContractError, match="source_link_protocol_restricted"):
        SourceLinkV1("docx", "文字", target, (("part", "word/document.xml"), ("paragraph", "1")))
