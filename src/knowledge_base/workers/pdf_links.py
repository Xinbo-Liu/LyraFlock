"""在原 PDF 页和注释矩形中读取静态 URI 链接，不渲染、不 OCR、不访问目标。"""

from __future__ import annotations

import math
from collections.abc import Callable, Iterator
from pathlib import Path

from agent_contracts.knowledge.primitives import KnowledgeContractError
from knowledge_base.application.import_processing.source_links import SourceLinkV1


def pdf_source_links_v1(path: Path, *, check_deadline: Callable[[], object]) -> Iterator[SourceLinkV1]:
    """pikepdf 定位真实链接注释，PDFium 仅提取其矩形覆盖的原文本。"""
    import pikepdf
    import pypdfium2

    with pikepdf.open(path, attempt_recovery=False) as document, pypdfium2.PdfDocument(path) as text_document:
        if len(document.pages) != len(text_document):
            raise KnowledgeContractError("source_link_page_mismatch")
        count = 0
        for page_number, page in enumerate(document.pages, 1):
            check_deadline()
            annotations = page.obj.get("/Annots", [])
            text_page = None
            native_page = None
            try:
                for ordinal, annotation in enumerate(annotations, 1):
                    if not isinstance(annotation, pikepdf.Dictionary):
                        raise KnowledgeContractError("source_link_annotation_invalid")
                    if annotation.get("/Subtype") != pikepdf.Name.Link:
                        continue
                    action = annotation.get("/A")
                    if not isinstance(action, pikepdf.Dictionary) or action.get("/S") != pikepdf.Name.URI:
                        continue
                    target = action.get("/URI")
                    if not isinstance(target, pikepdf.String):
                        raise KnowledgeContractError("source_link_target_invalid")
                    rectangle = annotation.get("/Rect")
                    if not isinstance(rectangle, pikepdf.Array) or len(rectangle) != 4:
                        raise KnowledgeContractError("source_link_location_invalid")
                    coordinates = tuple(float(value) for value in rectangle)
                    if (any(not math.isfinite(value) for value in coordinates)
                            or coordinates[0] > coordinates[2] or coordinates[1] > coordinates[3]):
                        raise KnowledgeContractError("source_link_location_invalid")
                    if native_page is None:
                        native_page = text_document[page_number - 1]
                        text_page = native_page.get_textpage()
                    assert text_page is not None
                    label = text_page.get_text_bounded(*coordinates, errors="strict").strip()
                    if not isinstance(label, str):
                        raise KnowledgeContractError("source_link_text_invalid")
                    count += 1
                    if count > 100_000:
                        raise KnowledgeContractError("source_link_count_limit")
                    yield SourceLinkV1(
                        "pdf", label, str(target), (("page", str(page_number)), ("annotation", str(ordinal))),
                        None if label else "该链接矩形中没有可提取文字，未启用 OCR",
                    )
            finally:
                if text_page is not None:
                    text_page.close()
                if native_page is not None:
                    native_page.close()
