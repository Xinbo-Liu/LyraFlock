"""原文阅读按规范材料组织范围与可读窗口；检索切片不决定原文覆盖。"""

from __future__ import annotations

import json
from hashlib import sha256

from agent_contracts.knowledge.analysis import (
    FrozenKnowledgeAnalysisMaterialV1,
    KnowledgeAnalysisFailure,
    KnowledgeAnalysisFailureCode,
    KnowledgeAnalysisRangeV1,
    KnowledgeDocumentNumberV1,
    KnowledgeDocumentRowV1,
    KnowledgeDocumentWindowV1,
)
from knowledge_base.domain.analysis.table_rows import readable_material_numbers_v1


def document_material_ranges_v1(
    materials: tuple[FrozenKnowledgeAnalysisMaterialV1, ...],
) -> tuple[KnowledgeAnalysisRangeV1, ...]:
    """按冻结材料顺序生成完整原范围，不经过检索分词。"""
    return tuple(material.document_range for material in materials)


def document_text_window_v1(
    *, material: FrozenKnowledgeAnalysisMaterialV1, original_range: KnowledgeAnalysisRangeV1,
    raw: bytes, source_label: str, version_label: str, character_start: int, character_limit: int,
    content_anchor: tuple[int, int, str] | None = None,
) -> KnowledgeDocumentWindowV1:
    """验证完整材料和可选引用锚点，再投影窗口及数值；显示字符位置与规范材料字节位置分别保留。"""
    if (original_range != material.document_range
            or len(raw) != material.content_size_bytes
            or "sha256:" + sha256(raw).hexdigest() != material.content_object_ref):
        raise KnowledgeAnalysisFailure(KnowledgeAnalysisFailureCode.INTEGRITY_FAILED)
    if content_anchor is not None:
        start, end, digest = content_anchor
        if not 0 <= start < end <= len(raw) or "sha256:" + sha256(raw[start:end]).hexdigest() != digest:
            raise KnowledgeAnalysisFailure(KnowledgeAnalysisFailureCode.INTEGRITY_FAILED)
    identity = json.loads(material.canonical_document_source_identity_json)
    native_rows: list[KnowledgeDocumentRowV1] = []
    readable, numbers, anchor = readable_material_numbers_v1(
        raw.decode("utf-8", errors="strict"), material_kind=material.material_kind, locator=original_range.locator,
        source_byte_anchor=None if content_anchor is None else content_anchor[0],
        native_source_digest="sha256:" + identity["object_digest_hex"] if identity["media_type"] == "xlsx" else None,
        native_rows=native_rows,
    )
    if content_anchor is not None:
        if anchor is None:
            raise KnowledgeAnalysisFailure(KnowledgeAnalysisFailureCode.INTEGRITY_FAILED)
        character_start = anchor
    if (type(character_start) is not int or not 0 <= character_start <= len(readable)
            or type(character_limit) is not int or not 1 <= character_limit <= 16000):
        raise KnowledgeAnalysisFailure(KnowledgeAnalysisFailureCode.INVALID_CURSOR)
    # 原游标或检索锚点落在数值内部时回到该值起点；实际显示位置随窗口返回。
    for first, last, *_ in numbers:
        if first < character_start < last:
            character_start = first
            break
    end = min(len(readable), character_start + character_limit)
    for first, last, *_ in numbers:
        if first < end < last:
            # 优先把完整值留给下一窗；窗首单个数值超过目标时完整交付，仍受十进制长度约束。
            end = first if first > character_start else last
            break
    return KnowledgeDocumentWindowV1(
        original_range, source_label, version_label, readable[character_start:end], character_start, len(readable),
        tuple(KnowledgeDocumentNumberV1(value, raw_start, raw_end,
            readable[max(character_start, first - 60):min(end, last + 60)])
            for first, last, raw_start, raw_end, value in numbers if character_start <= first < last <= end),
        tuple(row for row in native_rows if row.character_start < end and row.character_end > character_start),
    )
