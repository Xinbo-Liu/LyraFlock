"""提取原文数值及 UTF-8 字节位置，供运行时数值候选和待确认评测草稿共用。"""

from __future__ import annotations

from collections.abc import Iterator
from typing import Literal

from agent_contracts.foundation.numeric import source_decimal_v1, text_number_positions
from agent_contracts.knowledge.evidence import EvidenceLocatorV1
from agent_contracts.knowledge.primitives import KnowledgeContractError
from agent_contracts.knowledge.source_links import is_source_link_locator_v1
from agent_contracts.knowledge.table import (
    is_canonical_table_text_v1,
    iter_table_row_frames_v1,
    table_row_numeric_positions_v1,
)


def is_visual_interpretation_v1(locator: EvidenceLocatorV1) -> bool:
    """从规范视觉节点的固定尾部识别模型解读；作者说明、OCR 与图表原值保留原文语义。"""
    location = locator.to_object()
    path = location.get("node_path")
    return (
        location.get("locator_kind") == "canonical_node"
        and isinstance(path, list)
        and len(path) >= 12
        and path[0] == "document"
        and path[-9] in ("visual-unit", "visual-partial")
        and path[-7] == "visual"
    )


def is_derived_document_material_v1(locator: EvidenceLocatorV1 | None) -> bool:
    """来源说明、图表和图像解析材料保留为检索上下文，不作为独立业务数值或评测标准。"""
    if is_source_link_locator_v1(locator):
        return True
    location = locator.to_object() if locator is not None else {}
    path = location.get("node_path")
    return (
        location.get("locator_kind") == "canonical_node"
        and isinstance(path, list)
        and len(path) >= 3
        and path[0] == "document"
        and (path[1] in ("chart", "picture", "image") or "visual-unit" in path or "visual-partial" in path)
    )


def source_number_positions_v1(text: str, *, material_kind: Literal["prose", "table"],
                               native_source_digest: str | None = None,
                               locator: EvidenceLocatorV1 | None = None,
                               ) -> Iterator[tuple[int, int, str]]:
    """按原文顺序返回字节区间和实际值，不推断业务实体、单位、日期或倍率。

    原生表格必须提供独立取得的文件摘要；缺少绑定时不降级扫描规范 JSON。
    链接元数据、重复表头和公式显示缓存不生成候选；正文和原格仍按原值处理。
    普通正文增量计算 UTF-8 偏移，完整数值之外的表达式不截取部分值。
    """
    if is_derived_document_material_v1(locator):
        return
    if material_kind == "table" and is_canonical_table_text_v1(text):
        if native_source_digest is not None:
            yield from _native_positions(text, source_digest=native_source_digest)
        return
    if native_source_digest is not None:
        return
    yield from text_number_positions(text)


def _native_positions(text: str, *, source_digest: str) -> Iterator[tuple[int, int, str]]:
    """复用整表来源与分帧合同；全部行组和数值位置验明后才发布候选。"""
    offset = 0
    positions: list[tuple[int, int, str]] = []
    for start, end, row in iter_table_row_frames_v1(text):
        if row["source_digest"] != source_digest:
            raise KnowledgeContractError("knowledge_numeric_source_mismatch")
        # 分帧区间连续覆盖原文；只编码当前组，保留空 LF 和多字节原字符的真实位置。
        raw = text[start:end].encode("utf-8")
        for _address, start_byte, end_byte, literal in table_row_numeric_positions_v1(raw, row):
            value = source_decimal_v1(literal)
            if value is not None:
                positions.append((offset + start_byte, offset + end_byte, value))
        offset += len(raw)
    # 不能边验边发布；后组来源、原格或文本覆盖失败时，前缀候选一并失效。
    yield from positions
