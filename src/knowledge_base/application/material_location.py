"""材料片段的原文定位；检索装包、观测与评测拟稿共用同一范围校验。"""

from collections.abc import Mapping

from agent_contracts.knowledge.evidence import ByteRangeV1, EvidenceLocatorV1
from agent_contracts.knowledge.primitives import KnowledgeContractError
from agent_contracts.knowledge.query_result import KnowledgeResultReason
from knowledge_base.application.query.relations import query_object_field_v1
from knowledge_base.domain.query.models import KnowledgeQueryFailure


def material_segment_locator_v1(
    metadata: Mapping[str, object], *, content_byte_range: Mapping[str, object],
) -> EvidenceLocatorV1:
    """先核父节点与片段原始范围，再计算原文偏移；不能用有效子区间掩盖损坏的父定位。"""
    locator = dict(query_object_field_v1(metadata, "parent_locator"))
    parent = _material_byte_range_v1(query_object_field_v1(locator, "byte_range"))
    content = _material_byte_range_v1(content_byte_range)
    if content.end_byte_exclusive > parent.end_byte_exclusive - parent.start_byte:
        raise KnowledgeQueryFailure(KnowledgeResultReason.INTEGRITY_FAILED)
    locator["byte_range"] = ByteRangeV1(
        parent.start_byte + content.start_byte, parent.start_byte + content.end_byte_exclusive,
    )
    return EvidenceLocatorV1(locator)


def _material_byte_range_v1(value: Mapping[str, object]) -> ByteRangeV1:
    """原始整数字段直接交给共享半开 uint64 合同，格式与范围错误统一归为完整性失败。"""
    start, end = value.get("start_byte"), value.get("end_byte_exclusive")
    if type(start) is not int or type(end) is not int:
        raise KnowledgeQueryFailure(KnowledgeResultReason.INTEGRITY_FAILED)
    try:
        return ByteRangeV1(start, end)
    except KnowledgeContractError as error:
        raise KnowledgeQueryFailure(KnowledgeResultReason.INTEGRITY_FAILED) from error
