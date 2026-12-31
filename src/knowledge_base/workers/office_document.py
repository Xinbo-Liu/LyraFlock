"""读取会话 Office 原件中的段落、单元格、图表和插图，保留其部件位置。"""

import io
import zipfile
from collections.abc import Iterator
from dataclasses import replace
from xml.etree import ElementTree

from agent_contracts.foundation.document_media import BINARY_INPUT_MAX_BYTES, DocumentPage, DocumentPassage
from agent_contracts.foundation.strict_json import JsonValue
from knowledge_base.application.import_processing.format_classifier import validate_office_stream
from knowledge_base.application.import_processing.ooxml_package import OOXMLPackageV1
from knowledge_base.domain.import_processing.imports import ImportMediaTypeV1
from knowledge_base.workers.chart_evidence import chart_evidence
from knowledge_base.workers.document_passages import passage_window, text_segments
from knowledge_base.workers.word_table_locations import WORD as _WORD
from knowledge_base.workers.word_table_locations import document_paragraphs
from knowledge_base.workers.xlsx_provenance import XlsxCellProvenanceV1


def _paragraph_text(paragraph: ElementTree.Element) -> str:
    """保留所属段落的文字与分隔符；嵌套文本框的段落单独定位。"""
    text: list[str] = []
    pending = list(reversed(paragraph))
    while pending:
        node = pending.pop()
        if node.tag == _WORD + "p":
            continue
        if node.tag == _WORD + "t":
            text.append(node.text or "")
        elif node.tag == _WORD + "tab":
            text.append("\t")
        elif node.tag == _WORD + "noBreakHyphen":
            text.append("\u2011")
        elif node.tag in (_WORD + "br", _WORD + "cr"):
            text.append("\n")
        pending.extend(reversed(node))
    return "".join(text)


def _word_display_heading(paragraph: ElementTree.Element, text: str) -> bool:
    """保留 Word 原件的段落大纲或独立加粗短行，供原文引用定位所属章节。"""
    if not text.strip() or len(text) > 120 or "\n" in text:
        return False
    level = paragraph.find(f"{_WORD}pPr/{_WORD}outlineLvl")
    if level is not None and level.get(_WORD + "val") in {"0", "1", "2", "3", "4", "5", "6", "7", "8"}:
        return True
    bold_text = "".join(t.text or "" for r in paragraph.iter(_WORD + "r")
                        if (b := r.find(f"{_WORD}rPr/{_WORD}b")) is not None
                        and b.get(_WORD + "val", "1") in {"1", "true", "on"} for t in r.findall(_WORD + "t"))
    return bold_text.strip() == text.strip()


def read_office_part(
    content: bytes, kind: ImportMediaTypeV1, page: int, image: int, offset: int,
) -> tuple[DocumentPage, bytes]:
    """读取指定正文或工作表的本次文字窗口，以及所选插图与原件位置。"""
    stream = io.BytesIO(content)
    validate_office_stream(stream, len(content), kind)
    with zipfile.ZipFile(stream) as archive:
        package = OOXMLPackageV1(archive)
        spreadsheet = kind is ImportMediaTypeV1.XLSX
        parts = package.displayed_parts(workbook=spreadsheet)
        book = XlsxCellProvenanceV1(archive, package=package) if spreadsheet else None
        if not 1 <= page <= len(parts):
            return DocumentPage((), len(parts), 0, limitations=("所选部件不存在。",)), b""
        part = parts[page - 1]
        sheet = next((item.name for item in package.workbook_sheets() if item.part == part), None) if book else None
        sheet_location: dict[str, JsonValue] = {"sheet": sheet} if sheet is not None else {}

        def native() -> Iterator[DocumentPassage]:
            if book:
                for name, address, display, cell, context in book.sheet_cells(page):
                    location: dict[str, JsonValue] = {"sheet": name, "cell": address, "formula_cache": cell.formula}
                    if context:
                        location["row_context"] = list(context)
                    if cell.cell_type in {"n", "d"} or not display.verbatim:
                        location.update(raw_value=cell.text[:1000], number_format=cell.number_format[:255])
                    if not display.verbatim:
                        location["display_status"] = "unverified"
                    yield from text_segments(display.text, location, verbatim=display.verbatim,
                                         numeric_value=display.numeric_value, numeric_unit=display.unit)
            else:
                section = 0
                for i, (paragraph, position) in enumerate(document_paragraphs(package.xml(part)), 1):
                    text = _paragraph_text(paragraph)
                    if not position and _word_display_heading(paragraph, text):
                        section = i
                    yield from text_segments(text, {"part": part, "paragraph": i,
                                               "paragraph_characters": len(text), **position,
                                               **({"section_paragraph": section} if section else {})})
            for point in chart_evidence(package, book, parts=package.displayed_charts(part)):
                yield from text_segments(point.text, {**sheet_location, "part": part,
                                                 "chart": point.part, "series": point.series},
                                     verbatim=False)

        passages, start_character, next_offset = passage_window(native(), offset)
        limits: tuple[str, ...] = ()
        if any(p.location.get("display_status") == "unverified" for p in passages):
            limits += ("部分单元格的显示格式未核实，已给出底层值和格式，不能作为显示原文引用。",)
        locations = tuple(package.pictures(part))
        result = DocumentPage(passages, len(parts), len(locations), limitations=limits,
            native_passage_count=len(passages), next_offset=next_offset, start_character=start_character)
        if not 1 <= image <= len(locations):
            return result, b""
        picture = locations[image - 1]
        target = picture.target
        location: dict[str, JsonValue] = {
            **sheet_location,
            "part": picture.part,
            "image_part": target,
            "image": image,
            "anchor": picture.anchor,
        }
        if picture.caption:
            result = replace(result, passages=(*passages,
                DocumentPassage(picture.caption[:4000], {**location, "method": "author_caption"})))
        media = package.content_types().effective(target)
        member = package.parts[target]
        if media not in {"image/png", "image/jpeg"} or member.file_size > BINARY_INPUT_MAX_BYTES:
            return replace(result, limitations=(*limits, "所选嵌入图像的格式或大小暂不支持。")), b""
        return replace(result, image_type=media, image_location=location), archive.read(member)
