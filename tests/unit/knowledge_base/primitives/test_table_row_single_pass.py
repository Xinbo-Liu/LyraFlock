"""规范表格识别与可读投影共用唯一格式判定，并保证每个行组只解码一次。"""

from __future__ import annotations

import pytest

import agent_contracts.knowledge.table as knowledge_table
from agent_contracts.knowledge.primitives import KnowledgeContractError
from agent_contracts.knowledge.table import TABLE_ROW_SCHEMA_V1, table_row_bytes_v1
from agent_contracts.knowledge.table_reading import readable_material_text_v1, table_row_reading_v1
from knowledge_base.domain.analysis import table_rows


def _row(row: int, address: str, text: str) -> str:
    return table_row_bytes_v1({
        "schema": TABLE_ROW_SCHEMA_V1,
        "source_digest": "sha256:" + "a" * 64,
        "sheet": "Data",
        "sheet_ordinal": 1,
        "row_start": row,
        "row_end": row,
        "column_start": 1,
        "column_end": 1,
        "headers": [],
        "cells": [[address, text, None, "builtin:0", False, 1, 1]],
    }).decode("utf-8")


def test_canonical_table_marker_has_one_domain_predicate() -> None:
    canonical = _row(1, "A1", "value")
    assert knowledge_table.is_canonical_table_text_v1(canonical)
    assert knowledge_table.is_canonical_table_text_v1("\n" + canonical)
    assert not knowledge_table.is_canonical_table_text_v1("ordinary prose")
    assert not knowledge_table.is_canonical_table_text_v1('{"schema":"other"}')


def test_readable_material_decodes_each_frame_once(monkeypatch: pytest.MonkeyPatch) -> None:
    text = _row(1, "A1", "first") + "\n" + _row(2, "A2", "second")
    original = knowledge_table.parse_table_row_v1
    calls: list[bytes] = []

    def counted(raw: bytes) -> dict[str, object]:
        calls.append(raw)
        return original(raw)

    monkeypatch.setattr(knowledge_table, "parse_table_row_v1", counted)
    rendered = readable_material_text_v1(text)

    assert len(calls) == 2
    assert "A1 · first" in rendered
    assert "A2 · second" in rendered


def test_single_row_reading_still_uses_same_parsed_projection(monkeypatch: pytest.MonkeyPatch) -> None:
    text = _row(1, "A1", "value")
    original = knowledge_table.parse_table_row_v1
    calls = 0

    def counted(raw: bytes) -> dict[str, object]:
        nonlocal calls
        calls += 1
        return original(raw)

    monkeypatch.setattr(knowledge_table, "parse_table_row_v1", counted)
    reading = table_row_reading_v1(text)

    assert calls == 1
    assert reading is not None and "A1 · value" in reading.text


def test_retrieval_indexes_primary_cells_once_and_keeps_original_values(monkeypatch: pytest.MonkeyPatch) -> None:
    """参考格仍在原证据中，但不会变成后续行的检索内容；同值原格不能按文本去重。"""
    first = _row(1, "A1", "context")
    second = table_row_bytes_v1({
        "schema": TABLE_ROW_SCHEMA_V1, "source_digest": "sha256:" + "a" * 64,
        "sheet": "Data", "sheet_ordinal": 1, "row_start": 2, "row_end": 2,
        "column_start": 1, "column_end": 5,
        "headers": [["A1", "context", None, "builtin:0", False, 1, 1]],
        "cells": [["A2", "0007", None, "builtin:0", False, 1, 1],
                  ["B2", "", None, "builtin:0", False, 1, 1],
                  ["C2", "0.0100", "0.0100", "builtin:0", False, 1, 1],
                  ["D2", "same", None, "builtin:0", False, 1, 1],
                  ["E2", "same", None, "builtin:0", False, 1, 1]],
    }).decode()
    original = knowledge_table.parse_table_row_v1
    calls: list[bytes] = []

    def counted(raw: bytes) -> dict[str, object]:
        calls.append(raw)
        return original(raw)

    monkeypatch.setattr(knowledge_table, "parse_table_row_v1", counted)
    assert table_rows.table_retrieval_text_v1(first + "\n" + second) == "Data\ncontext\n0007\t\t0.0100\tsame\tsame"
    assert len(calls) == 2
    assert table_rows.table_retrieval_text_v1(second) == "Data\n0007\t\t0.0100\tsame\tsame"
    assert "A1 · context" in readable_material_text_v1(second)
    assert table_rows.table_retrieval_text_v1("| original | table |") == "| original | table |"


def test_retrieval_does_not_ignore_invalid_reference_or_tail() -> None:
    """不参与检索的参考格仍受完整编码校验，坏尾组不能返回前半段。"""
    text = _row(1, "A1", "value")
    for damaged in (text + "\n{}", text.replace('"headers":[]', '"headers":[["A0","bad"]]')):
        with pytest.raises(KnowledgeContractError):
            table_rows.table_retrieval_text_v1(damaged)
