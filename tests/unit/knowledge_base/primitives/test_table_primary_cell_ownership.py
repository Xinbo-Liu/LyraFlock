"""原生表格主格跨组只归属一次；参考表头可重复，全部消费者共用同一材料约束。"""

from __future__ import annotations

from collections.abc import Callable

import pytest

from agent_contracts.knowledge.primitives import KnowledgeContractError
from agent_contracts.knowledge.table import (
    TABLE_ROW_SCHEMA_V1,
    iter_table_row_frames_v1,
    parse_table_row_v1,
    table_row_bytes_v1,
    table_row_scalar_ranges_v1,
)
from agent_contracts.knowledge.table_reading import readable_material_text_v1
from knowledge_base.application.build.evidence_segmentation import (
    CanonicalSafeBoundaryPolicyV1,
    FixedProseSegmentationV1,
    FixedSegmentationUnverifiable,
)
from knowledge_base.domain.analysis.source_numbers import source_number_positions_v1
from knowledge_base.domain.analysis.table_rows import table_cell_texts_v1, table_retrieval_text_v1
from knowledge_base.domain.query.rules import material_identifier_aliases_v1
from tests.unit.knowledge_base.import_processing._xlsx_native_evidence_test_support import _ScalarTokenizer

_DIGEST = "sha256:" + "a" * 64


def _row(*cells: list[object], headers: tuple[list[object], ...] = ()) -> str:
    """生成分别合法的宽范围行组，材料级归属不能靠假定行号排序或范围不相交替代。"""
    return table_row_bytes_v1({
        "schema": TABLE_ROW_SCHEMA_V1, "source_digest": _DIGEST,
        "sheet": "Data𠀋", "sheet_ordinal": 1,
        "row_start": 1, "row_end": 5, "column_start": 1, "column_end": 5,
        "headers": list(headers), "cells": list(cells),
    }).decode("utf-8")


def _cell(address: str, text: str, *, numeric: bool = False, formula: bool = False) -> list[object]:
    """显式保留原地址、数值或公式来源，不从文本猜测类型。"""
    return [address, text, text if numeric else None, "General", formula, 1, 1]


def _frames(text: str) -> tuple[tuple[int, int, dict[str, object]], ...]:
    """材料级调用方必须完整消费分帧，不能把前缀当作整体已验证。"""
    return tuple(iter_table_row_frames_v1(text))


def _numbers(text: str) -> tuple[tuple[int, int, str], ...]:
    """使用独立来源摘要，测试不得退回普通 JSON 数字扫描。"""
    return tuple(source_number_positions_v1(text, material_kind="table", native_source_digest=_DIGEST))


def _aliases(text: str) -> tuple[dict[str, object], ...]:
    """别名入口也必须确认完整原表，不能因文本去重恰好掩盖主格重复。"""
    return material_identifier_aliases_v1(material_ref="018f0a12-3456-7000-8000-000000000001", text=text)


_READERS: tuple[Callable[[str], object], ...] = (
    _frames, table_row_scalar_ranges_v1, table_cell_texts_v1,
    table_retrieval_text_v1, readable_material_text_v1, _numbers, _aliases,
)


@pytest.mark.parametrize("reader", _READERS, ids=lambda reader: reader.__name__)
@pytest.mark.parametrize("primary", (
    _cell("A1", "DOC-12345"),
    _cell("A1", "100", numeric=True),
    _cell("A1", "100", formula=True),
    _cell("A1", ""),
), ids=("identifier", "native-number", "formula-display", "empty"))
@pytest.mark.parametrize("nonadjacent", (False, True))
def test_same_primary_cell_cannot_be_owned_by_two_frames(
    reader: Callable[[str], object], primary: list[object], nonadjacent: bool,
) -> None:
    """重复行分别合法、字段逐字相同，也不能把同一原格计入两个主行或两个数值位置。"""
    first, last = _row(primary), _row(primary, _cell("B3", "tail"))
    assert parse_table_row_v1(first.encode()) and parse_table_row_v1(last.encode())
    rows = [first, _row(_cell("B2", "middle")), last] if nonadjacent else [first, last]
    with pytest.raises(KnowledgeContractError, match="^canonical_table_cell_primary_duplicate$"):
        reader("\n\n".join(rows))


@pytest.mark.parametrize("header_first", (False, True))
def test_one_primary_owner_can_be_before_or_after_repeated_header_references(header_first: bool) -> None:
    """同格先被引用再出现原主行仍合法；引用不占主格名额，也不删除原表头正文。"""
    header = _cell("A1", "DOC-12345")
    owner = _row(header)
    references = [
        _row(_cell("B2", "100", numeric=True), headers=(header,)),
        _row(_cell("B3", "100", numeric=True), headers=(header,)),
    ]
    text = "\n" + "\n\n".join([*references, owner] if header_first else [owner, *references]) + "\n"
    ranges = table_row_scalar_ranges_v1(text)
    assert ranges is not None and len(ranges) == 3
    assert "".join(text[start:end] for start, end in ranges) == text
    retrieval = table_retrieval_text_v1(text)
    assert retrieval.count("DOC-12345") == 1 and retrieval.count("100") == 2
    positions = _numbers(text)
    assert isinstance(positions, tuple) and len(positions) == 2
    assert len(_aliases(text)) == 1
    assert readable_material_text_v1(text).count("A1 · DOC-12345") == 3


def test_reference_only_subset_does_not_require_owner_outside_the_current_material() -> None:
    """单个检索证据可只含参考表头，不要求扫描当前文本以外的原表主行。"""
    header = _cell("A1", "context")
    text = _row(_cell("B2", "100", numeric=True), headers=(header,))
    assert table_retrieval_text_v1(text) == "Data𠀋\n100"
    assert "A1 · context" in readable_material_text_v1(text)
    assert len(_numbers(text)) == 1


def test_reference_between_duplicate_owners_cannot_reset_ownership() -> None:
    """改换角色再回到主格也不能重置材料级归属，不能只检查相邻行。"""
    cell = _cell("A1", "100", numeric=True)
    text = "\n".join((_row(cell), _row(_cell("B2", "middle"), headers=(cell,)), _row(cell)))
    with pytest.raises(KnowledgeContractError, match="^canonical_table_cell_primary_duplicate$"):
        table_retrieval_text_v1(text)


def test_duplicate_tail_cannot_publish_prefix_numeric_candidates() -> None:
    """数值生成器在第一项发布前验完整材料，末行重复不能让前缀候选已被采用。"""
    row = _row(_cell("A1", "100", numeric=True))
    candidates = source_number_positions_v1(row + "\n" + row, material_kind="table", native_source_digest=_DIGEST)
    with pytest.raises(KnowledgeContractError, match="^canonical_table_cell_primary_duplicate$"):
        next(candidates)
    assert len(_numbers(row)) == 1


def test_conflicting_identity_retains_the_existing_failure_precedence() -> None:
    """同一原格的字段冲突仍先报告来源身份错误，不被新增归属分类掩盖。"""
    text = _row(_cell("A1", "100", numeric=True)) + "\n" + _row(_cell("A1", "200", numeric=True))
    with pytest.raises(KnowledgeContractError, match="^canonical_table_cell_source_mismatch$"):
        table_retrieval_text_v1(text)


def test_segmentation_rejects_duplicate_primary_before_building_evidence_units() -> None:
    """构建入口整体拒绝坏材料，不创建重复单元或把错误改记为超长结构。"""
    tokenizer = _ScalarTokenizer()
    service = FixedProseSegmentationV1(
        tokenizer=tokenizer, tokenizer_identity=tokenizer.identity,
        boundary_policy=CanonicalSafeBoundaryPolicyV1(),
    )
    row = _row(_cell("A1", "100", numeric=True))
    with pytest.raises(FixedSegmentationUnverifiable, match="^table_row_groups_invalid$"):
        service.segment_table_cells(canonical_table_text=row + "\n" + row)
    assert len(service.segment_table_cells(canonical_table_text=row)) == 1
