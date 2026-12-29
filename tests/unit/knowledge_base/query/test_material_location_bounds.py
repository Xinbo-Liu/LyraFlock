"""原文定位先核原始父区间，不能通过偏移运算把损坏元数据变成合法引用。"""

from __future__ import annotations

from copy import deepcopy

import pytest

from agent_contracts.knowledge.query_result import KnowledgeResultReason
from knowledge_base.application.material_location import material_segment_locator_v1
from knowledge_base.domain.query.models import KnowledgeQueryFailure

_LOCATOR = {"locator_kind": "canonical_node", "node_ordinal": 1, "node_path": ["document", "text-000001"]}


@pytest.mark.parametrize(
    ("parent", "content"),
    (
        ((-10, 10), (15, 20)),
        ((0, 1 << 64), (1, 2)),
    ),
    ids=("negative-parent-hidden-by-offset", "overflowing-parent-hidden-by-small-child"),
)
def test_invalid_parent_is_rejected_even_when_absolute_child_looks_valid(
    parent: tuple[int, int], content: tuple[int, int],
) -> None:
    """父起点为负或终点溢出都必须拒绝，不能只核计算得到的子区间。"""
    metadata = {"parent_locator": {
        **deepcopy(_LOCATOR),
        "byte_range": {"start_byte": parent[0], "end_byte_exclusive": parent[1]},
    }}
    with pytest.raises(KnowledgeQueryFailure) as caught:
        material_segment_locator_v1(
            metadata, content_byte_range={"start_byte": content[0], "end_byte_exclusive": content[1]},
        )
    assert caught.value.reason is KnowledgeResultReason.INTEGRITY_FAILED


@pytest.mark.parametrize(
    ("parent", "content", "expected"),
    (
        ((0, 10), (0, 10), (0, 10)),
        ((10, 30), (5, 9), (15, 19)),
        (((1 << 64) - 11, (1 << 64) - 1), (0, 10), ((1 << 64) - 11, (1 << 64) - 1)),
    ),
    ids=("whole-parent", "interior-segment", "uint64-upper-bound"),
)
def test_valid_ranges_preserve_exact_absolute_offsets_and_input_metadata(
    parent: tuple[int, int], content: tuple[int, int], expected: tuple[int, int],
) -> None:
    """严格父范围校验不截断 uint64，不改写父节点或调用方原始字典。"""
    metadata = {"parent_locator": {
        **deepcopy(_LOCATOR),
        "byte_range": {"start_byte": parent[0], "end_byte_exclusive": parent[1]},
    }}
    before = deepcopy(metadata)
    relative = {"start_byte": content[0], "end_byte_exclusive": content[1]}
    result = material_segment_locator_v1(metadata, content_byte_range=relative).to_object()

    assert result["byte_range"] == {"start_byte": str(expected[0]), "end_byte_exclusive": str(expected[1])}
    assert result["locator_kind"] == _LOCATOR["locator_kind"]
    assert metadata == before
    assert relative == {"start_byte": content[0], "end_byte_exclusive": content[1]}


@pytest.mark.parametrize("invalid_parent", (False, True), ids=("content", "parent"))
@pytest.mark.parametrize(
    "invalid_range",
    (
        {"start_byte": True, "end_byte_exclusive": 10},
        {"start_byte": 0, "end_byte_exclusive": "10"},
        {"start_byte": 0},
        {"end_byte_exclusive": 10},
        {"start_byte": 5, "end_byte_exclusive": 5},
        {"start_byte": 6, "end_byte_exclusive": 5},
    ),
    ids=("boolean", "numeric-text", "missing-end", "missing-start", "empty", "reversed"),
)
def test_parent_and_content_share_strict_range_contract(
    invalid_parent: bool, invalid_range: dict[str, object],
) -> None:
    """父区间与子区间使用同一类型和半开范围约束，不用字符串中转修补字段。"""
    parent: dict[str, object] = {"start_byte": 0, "end_byte_exclusive": 10}
    content: dict[str, object] = {"start_byte": 0, "end_byte_exclusive": 2}
    if invalid_parent:
        parent = invalid_range
    else:
        content = invalid_range
    metadata = {"parent_locator": {**_LOCATOR, "byte_range": parent}}
    with pytest.raises(KnowledgeQueryFailure) as caught:
        material_segment_locator_v1(metadata, content_byte_range=content)
    assert caught.value.reason is KnowledgeResultReason.INTEGRITY_FAILED


def test_relative_child_cannot_extend_beyond_parent_length() -> None:
    """两个区间分别合法仍须核归属，不能只依赖各自的 ByteRange 合同。"""
    metadata = {"parent_locator": {
        **_LOCATOR, "byte_range": {"start_byte": 10, "end_byte_exclusive": 20},
    }}
    with pytest.raises(KnowledgeQueryFailure) as caught:
        material_segment_locator_v1(metadata, content_byte_range={"start_byte": 1, "end_byte_exclusive": 11})
    assert caught.value.reason is KnowledgeResultReason.INTEGRITY_FAILED
