"""按 DOCX 部件、段落和表格位置读取显式超链接与静态字段。"""

from __future__ import annotations

from collections.abc import Iterator
from dataclasses import dataclass, field
from xml.etree import ElementTree

from agent_contracts.knowledge.primitives import KnowledgeContractError
from knowledge_base.application.import_processing.ooxml_package import OOXMLPackageV1
from knowledge_base.application.import_processing.source_links import SourceLinkV1, literal_hyperlink_field_v1

_WORD = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}"
_REL = "{http://schemas.openxmlformats.org/officeDocument/2006/relationships}id"
_LINK = "http://schemas.openxmlformats.org/officeDocument/2006/relationships/hyperlink"
_STORY_TAGS = frozenset(_WORD + name for name in (
    "body", "hdr", "ftr", "footnote", "endnote", "comment", "txbxContent", "docPartBody",
))
_INLINE_TAGS = frozenset((_WORD + "hyperlink", _WORD + "fldSimple"))
_MAXIMUM_LINKS_PER_PART = 100_000


@dataclass(slots=True)
class _WordField:
    """同一正文区域内的字段或显式链接；代码、缓存结果和 XML 闭合范围各自保存。"""
    location: tuple[tuple[str, str], ...]
    wrapper: ElementTree.Element | None = None
    target: tuple[str | None, str | None] | None = None
    instruction: list[str] = field(default_factory=list)
    text: list[str] = field(default_factory=list)
    displayed: bool = False
    dynamic: bool = False
    incomplete: bool = False


def docx_source_links_v1(package: OOXMLPackageV1) -> Iterator[SourceLinkV1]:
    """统一发布完整或受限链接；两种结果共用部件计数和来源位置规则。"""
    for part in sorted(package.word_parts()):
        link = 0
        for completed in _part_fields(package, part):
            target = completed.target or literal_hyperlink_field_v1("".join(completed.instruction))
            if target is None:
                continue
            if completed.incomplete:
                target = None, "字段未完整闭合，无法读取完整链接目标"
            elif completed.dynamic:
                target = None, "嵌套动态字段未求值，无法直接读取链接目标"
            link += 1
            if link > _MAXIMUM_LINKS_PER_PART:
                raise KnowledgeContractError("source_link_count_limit")
            yield SourceLinkV1("docx", "".join(completed.text), target[0],
                               completed.location + (("link", str(link)),), target[1])


def _finish_field(fields: list[_WordField], *, incomplete: bool = False) -> _WordField:
    """只将内层缓存结果交回外层结果区；地址指令不混入缓存文字。"""
    completed = fields.pop()
    completed.incomplete = incomplete
    if fields and fields[-1].displayed:
        fields[-1].text.extend(completed.text)
    return completed


def _part_fields(package: OOXMLPackageV1, part: str) -> Iterator[_WordField]:
    """单次消费 XML 事件；字段可跨段落，但独立正文区域和内联元素不相互续接。"""
    relations = {item.identifier: item for item in package.relationships(part)}
    paragraph = table = 0
    tables: list[list[int]] = []
    paragraphs: list[tuple[tuple[str, str], ...]] = []
    stories: list[list[_WordField]] = [[]]
    elements: list[ElementTree.Element] = []
    for event, item in package.xml_events(part):
        fields = stories[-1]
        if event == "start":
            elements.append(item)
            if item.tag in _STORY_TAGS:
                stories.append([])
            elif item.tag == _WORD + "tbl":
                table += 1
                tables.append([table, 0, 0])
            elif item.tag == _WORD + "tr" and tables:
                tables[-1][1] += 1
                tables[-1][2] = 0
            elif item.tag == _WORD + "tc" and tables:
                tables[-1][2] += 1
            elif item.tag == _WORD + "p":
                paragraph += 1
                location: tuple[tuple[str, str], ...] = (("part", part), ("paragraph", str(paragraph)))
                for ordinal, row, column in tables:
                    location += (("table", str(ordinal)), ("row", str(row)), ("column", str(column)))
                paragraphs.append(location)
            elif item.tag in _INLINE_TAGS and paragraphs:
                current = _WordField(paragraphs[-1], wrapper=item, displayed=True)
                if item.tag == _WORD + "fldSimple":
                    current.instruction.append(item.attrib.get(_WORD + "instr", ""))
                elif (relation_id := item.attrib.get(_REL)) is None:
                    current.target = None, "文档内部锚点：" + item.attrib.get(_WORD + "anchor", "未声明")
                else:
                    relation = relations.get(relation_id)
                    if relation is None or relation.relationship_type != _LINK or not relation.external:
                        raise KnowledgeContractError("source_link_relationship_invalid")
                    current.target = relation.target, None
                if fields and not fields[-1].displayed:
                    fields[-1].dynamic = True
                fields.append(current)
            elif item.tag == _WORD + "fldChar" and paragraphs:
                kind = item.attrib.get(_WORD + "fldCharType")
                if kind == "begin":
                    if fields and not fields[-1].displayed:
                        fields[-1].dynamic = True
                    fields.append(_WordField(paragraphs[-1]))
                elif fields and fields[-1].wrapper is None:
                    if kind == "separate":
                        fields[-1].displayed = True
                    elif kind == "end":
                        yield _finish_field(fields)
            continue
        if item.tag == _WORD + "instrText" and fields and not fields[-1].displayed:
            fields[-1].instruction.append(item.text or "")
        elif item.tag == _WORD + "t" and fields and fields[-1].displayed:
            fields[-1].text.append(item.text or "")
        elif item.tag in _INLINE_TAGS and paragraphs:
            while fields and fields[-1].wrapper is None:
                yield _finish_field(fields, incomplete=True)
            if fields and fields[-1].wrapper is item:
                yield _finish_field(fields)
        elif item.tag in _STORY_TAGS:
            while fields:
                yield _finish_field(fields, incomplete=True)
            stories.pop()
        elif item.tag == _WORD + "p":
            paragraphs.pop()
        elif item.tag == _WORD + "tbl":
            tables.pop()
        # 已消费节点脱离父节点，避免长文档保留大量空段落、run 或表格节点。
        elements.pop()
        if elements:
            elements[-1].remove(item)
        item.clear()
    while stories[0]:
        yield _finish_field(stories[0], incomplete=True)
