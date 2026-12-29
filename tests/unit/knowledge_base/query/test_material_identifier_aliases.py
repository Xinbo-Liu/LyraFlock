"""资料标识只来自原单元格正文；规范编码的行列、格式和来源元数据不能成为别名。"""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from xml.sax.saxutils import escape

import pytest

import agent_contracts.knowledge.table as table_rows
from agent_contracts.knowledge.primitives import KnowledgeContractError
from agent_contracts.knowledge.query_request import KnowledgeQueryRoute
from agent_contracts.knowledge.table import (
    TABLE_ROW_SCHEMA_V1,
    table_row_bytes_v1,
    table_row_scalar_ranges_v1,
)
from knowledge_base.application.query.retrieval import classify_query_route_v1
from knowledge_base.domain.analysis.source_numbers import source_number_positions_v1
from knowledge_base.domain.query.rules import (
    extract_exact_identifiers_v1,
    identifier_type_v1,
    material_identifier_aliases_v1,
    qualified_identifier_text_v1,
    query_public_qualifiers_v1,
)
from knowledge_base.workers.xlsx_provenance import open_xlsx_cell_provenance_v1
from tests.unit.knowledge_base.import_processing._xlsx_test_support import write_xlsx_fixture_v1

_MATERIAL = "01940000-0000-7000-8000-000000000001"


def _row(text: str, *, row: int = 2, sheet: str = "Data", number_format: str = "builtin:0") -> str:
    """由实际规范编码器构造合法单元格与原行组，不预先删除元数据中的代码。"""
    return table_row_bytes_v1({
        "schema": TABLE_ROW_SCHEMA_V1, "source_digest": "sha256:" + "a" * 64,
        "sheet": sheet, "sheet_ordinal": 1, "row_start": row, "row_end": row,
        "column_start": 1, "column_end": 1, "headers": [],
        "cells": [[f"A{row}", text, None, number_format, False, 1, 1]],
    }).decode("utf-8")


def _values(text: str) -> set[object]:
    return {alias["normalized_value"] for alias in material_identifier_aliases_v1(material_ref=_MATERIAL, text=text)}


@pytest.mark.parametrize("metadata", (
    {"row": 240205},
    {"row": 999999},
    {"sheet": "DOC-240205"},
    {"number_format": '"123456789"'},
    {"row": 240205, "sheet": "DOC-123456", "number_format": "123456789"},
))
def test_structural_fields_do_not_generate_identifier_aliases(metadata: dict[str, object]) -> None:
    """材料提取不能扫描结构字段。"""
    row = metadata.get("row", 2)
    sheet, number_format = metadata.get("sheet", "Data"), metadata.get("number_format", "builtin:0")
    assert isinstance(row, int) and isinstance(sheet, str) and isinstance(number_format, str)
    text = _row("没有文档编号", row=row, sheet=sheet, number_format=number_format)
    if "DOC-" in text:
        assert extract_exact_identifiers_v1(text)  # 证明元数据包含合法编号，正文不能继承。
    assert _values(text) == set()


@pytest.mark.parametrize("separator", ("\n", "\t", "\r\n", "\u2028", "\u2029"))
def test_cell_escapes_do_not_hide_real_identifiers(separator: str) -> None:
    """JSON 的反斜线转义字母不得改变原单元格中的词边界。"""
    cell = "原文" + separator + "doc-240205"
    assert _values(_row(cell)) == {"DOC-240205"}


@pytest.mark.parametrize("code", ("DOC-A", "DOC-240205", "DOC-123456", "DOC-SZ123456", "DOC-123456789"))
def test_prose_and_original_cell_keep_the_same_stable_alias_identity(code: str) -> None:
    """仅分离结构字段，不修改既有识别规则、材料绑定和别名 UUID 算法。"""
    prose = material_identifier_aliases_v1(material_ref=_MATERIAL, text=code)
    encoded = material_identifier_aliases_v1(material_ref=_MATERIAL, text=_row(code, row=999999))
    assert encoded == prose


def test_cells_remain_separate_and_repeated_headers_do_not_duplicate_aliases() -> None:
    """不拼接相邻字段形成不存在的代码；重复表头仍只产生原来的一个别名。"""
    header = ["A1", "标的 DOC-240205", None, "builtin:0", False, 1, 2]
    first = table_row_bytes_v1({
        "schema": TABLE_ROW_SCHEMA_V1, "source_digest": "sha256:" + "a" * 64,
        "sheet": "Data", "sheet_ordinal": 1, "row_start": 2, "row_end": 2,
        "column_start": 1, "column_end": 2,
        "headers": [header],
        "cells": [["A2", "240", None, "builtin:0", False, 1, 1],
                  ["B2", "206", None, "builtin:0", False, 1, 1]],
    }).decode("utf-8")
    second = table_row_bytes_v1({
        "schema": TABLE_ROW_SCHEMA_V1, "source_digest": "sha256:" + "a" * 64,
        "sheet": "Data", "sheet_ordinal": 1, "row_start": 3, "row_end": 3,
        "column_start": 1, "column_end": 2,
        "headers": [header],
        "cells": [["A3", "240", None, "builtin:0", False, 1, 1],
                  ["B3", "206", None, "builtin:0", False, 1, 1]],
    }).decode("utf-8")
    text = first + "\n" + second
    assert _values(text) == {"DOC-240205"}
    assert len(material_identifier_aliases_v1(material_ref=_MATERIAL, text=text)) == 1


@pytest.mark.parametrize("suffix", ("\nnot-json", "\n\n", "\r\n", "\n \n"))
def test_late_invalid_row_never_returns_partial_or_fallback_aliases(suffix: str) -> None:
    """原行组未完整通过解析不得返回前面已提取的别名，也不降级为扫描 JSON。"""
    text = _row("DOC-240205") + suffix
    with pytest.raises(KnowledgeContractError):
        table_row_scalar_ranges_v1(text)
    with pytest.raises(KnowledgeContractError):
        material_identifier_aliases_v1(material_ref=_MATERIAL, text=text)


@pytest.mark.parametrize("leading", ("", "\n", "\n\n"))
@pytest.mark.parametrize("trailing", ("", "\n"))
def test_alias_reader_preserves_existing_lf_framing(leading: str, trailing: str) -> None:
    """单元格提取与构建分段使用同一完整行组分帧，不另设宽松行切分。"""
    text = leading + _row("DOC-240205") + "\n\n" + _row("DOC-123456", row=3) + trailing
    assert table_row_scalar_ranges_v1(text) is not None
    assert _values(text) == {"DOC-240205", "DOC-123456"}


def test_material_alias_extraction_decodes_each_row_once(monkeypatch: pytest.MonkeyPatch) -> None:
    """共享分帧复用同一次解码，避免先算区间再逐行重复解析。"""
    text = _row("DOC-240205") + "\n" + _row("DOC-123456", row=3)
    original = table_rows.parse_table_row_v1
    calls: list[bytes] = []

    def counted(raw: bytes) -> dict[str, object]:
        calls.append(raw)
        return original(raw)

    monkeypatch.setattr(table_rows, "parse_table_row_v1", counted)
    assert _values(text) == {"DOC-240205", "DOC-123456"}
    assert calls == [line.encode("utf-8") for line in text.split("\n")]


@pytest.mark.parametrize("row", (2, 240205))
@pytest.mark.parametrize(("cell_text", "expected"), (
    ("无标识正文", ()), ("代码\nDOC-123456", ("DOC-123456",)),
    ("收益率 0.240205", ()), ("净值 0.123456789", ()),
    ("order_240205", ()), ("240205_internal", ()),
    ("３240205", ()), ("240205３", ()),
    ("净值 0.240205；标的 DOC-123456", ("DOC-123456",)),
))
def test_real_workbook_projection_to_material_aliases_has_no_structural_identifiers(
    tmp_path: Path, row: int, cell_text: str, expected: tuple[str, ...],
) -> None:
    """真实 ZIP/XML→来源复核→规范行组→别名提取，Docling 只用表输出结构夹具。"""
    path = tmp_path / "source.xlsx"
    write_xlsx_fixture_v1(path, (("Data", f'<row r="{row}">'
        f'<c r="A{row}" t="inlineStr"><is><t>{escape(cell_text)}</t></is></c></row>'),))
    cell = SimpleNamespace(start_row_offset_idx=0, start_col_offset_idx=0,
        row_span=1, col_span=1, text=cell_text, column_header=False)
    table = SimpleNamespace(data=SimpleNamespace(table_cells=[cell]), prov=[SimpleNamespace(page_no=1,
        bbox=SimpleNamespace(l=0, t=row - 1, coord_origin=SimpleNamespace(value="TOPLEFT")))])
    with open_xlsx_cell_provenance_v1(path) as provenance:
        canonical = provenance.table_text(table)
    assert _values(canonical) == set(expected)
    assert extract_exact_identifiers_v1(cell_text) == expected


@pytest.mark.parametrize("text", (
    "收益率 0.240205", "净值 -1.123456789", "数值 .240205", "数值 1,234.240205",
    "order_240205", "240205_internal", "order_DOC-240205", "DOC-240205_internal",
    "３240205", "240205３", "٣123456789", "123456789𝟛",
))
def test_identifier_fragments_do_not_enter_queries_or_material_aliases(text: str) -> None:
    """小数、其他标识和混合数字不能截成代码；查询与材料正文消费同一完整 token 规则。"""
    assert extract_exact_identifiers_v1(text) == ()
    assert _values(text) == set()
    assert _values(_row(text)) == set()


@pytest.mark.parametrize("code", ("DOC-A", "doc-240205", "doc-123456", "doc-SZ123456", "DOC-123456789"))
@pytest.mark.parametrize(("before", "after"), (("", ""), ("标的（", "）"), ("𠮷\n", "；到期")))
def test_complete_identifier_keeps_public_qualifier_roundtrip(code: str, before: str, after: str) -> None:
    """显式资料号保留唯一身份，正常中文与标点邻接仍可形成同一公开消歧查询。"""
    expected = code.upper()
    text = before + code + after
    assert extract_exact_identifiers_v1(text) == (expected,)
    assert _values(text) == {expected}
    assert _values(_row(text)) == {expected}
    qualified = qualified_identifier_text_v1(expected, "公开来源", "公开版本")
    assert qualified is not None
    assert extract_exact_identifiers_v1(qualified) == (expected,)
    assert query_public_qualifiers_v1(qualified) == ("公开来源", "公开版本")


@pytest.mark.parametrize("decimal", ("0.240205", "-1.123456789", "10.240205"))
def test_native_numeric_value_and_identifier_have_independent_material_roles(decimal: str) -> None:
    """同一规范行中代码仍建别名、小数仍建数值位置，不能为修复误路由丢掉原数值。"""
    source = "sha256:" + "a" * 64
    text = table_row_bytes_v1({
        "schema": TABLE_ROW_SCHEMA_V1, "source_digest": source,
        "sheet": "数据", "sheet_ordinal": 1, "row_start": 2, "row_end": 2,
        "column_start": 1, "column_end": 2, "headers": [],
        "cells": [["A2", "DOC-123456", None, "General", False, 1, 1],
                  ["B2", decimal, decimal, "0.000000", False, 1, 1]],
    }).decode("utf-8")
    assert _values(text) == {"DOC-123456"}
    positions = tuple(source_number_positions_v1(text, material_kind="table", native_source_digest=source))
    assert len(positions) == 1
    start, end, value = positions[0]
    assert value == decimal
    assert text.encode("utf-8")[start:end].decode("utf-8") == decimal


def test_project_identifier_uses_exact_route_and_distinct_alias_type() -> None:
    """项目编号由正文和真实单元格提取，公开来源选择可以往返。"""
    code = "XQ-2047-A"
    assert extract_exact_identifiers_v1("编号 xq-2047-a") == (code,)
    assert identifier_type_v1(code) == "project_code"
    assert classify_query_route_v1(f"编号 {code} 的计划装机容量") == (
        KnowledgeQueryRoute.EXACT_IDENTIFIER, (code,),
    )
    for text in (f"唯一编号：{code}", _row(code)):
        aliases = material_identifier_aliases_v1(material_ref=_MATERIAL, text=text)
        assert len(aliases) == 1
        assert aliases[0]["identifier_type"] == "project_code"
        assert aliases[0]["extraction_rule_ref"] == "project_code_v1"
    question = f"编号 {code} 的计划装机容量是多少？"
    qualified = qualified_identifier_text_v1(code, "星桥 PDF", "当前版", question_text=question)
    assert qualified is not None
    assert qualified.startswith(question + " 来源=")
    assert query_public_qualifiers_v1(qualified) == ("星桥 PDF", "当前版")
    assert qualified_identifier_text_v1(code, "星桥 PDF", "当前版", question_text="XQ-2047-A 和 YL-3188-B") is None
    assert qualified_identifier_text_v1(code, "星桥 PDF", "当前版", question_text=question + "\n另一行") is None


@pytest.mark.parametrize("text", (
    "prefix_XQ-2047-A", "XQ-2047-A_suffix", "XQ-2047-A-OLD", "Q-2047-A",
    "XQ-２０４７-A", "XQ-2047-A2", "XQ-2047-AB",
    "İQ-2047-A", "ıQ-2047-A", "ſQ-2047-A", "KQ-2047-A", "123456.İB",
))
def test_project_identifier_fragments_do_not_create_aliases(text: str) -> None:
    """混合 token、非 ASCII 字母数字及不完整编号不进入精确索引。"""
    assert extract_exact_identifiers_v1(text) == ()
    assert _values(text) == set()
    assert _values(_row(text)) == set()


def test_multiple_project_identifiers_do_not_choose_one() -> None:
    """同时出现两个项目编号时保持混合路径，不擅自选择一份资料。"""
    assert classify_query_route_v1("XQ-2047-A 与 YL-3188-B") == (KnowledgeQueryRoute.HYBRID, ())


@pytest.mark.parametrize("text", (
    "工单 123456 的负责人是谁", "客户 123456789", "123456.IB", "123456.SH", "金额 123456.00",
    "DOC-123456-EXT", "DOC-123456９", "DOC-" + "X" * 33,
))
def test_plain_numbers_and_partial_codes_use_hybrid_search(text: str) -> None:
    """普通编号、金额及资料中的行业代码不形成专属别名或精确分流。"""
    from agent_contracts.knowledge.query_request import KnowledgeQueryRoute
    from knowledge_base.application.query.retrieval import classify_query_route_v1

    assert classify_query_route_v1(text) == (KnowledgeQueryRoute.HYBRID, ())
    assert _values(text) == set() and _values(_row(text)) == set()


def test_explicit_document_code_route_and_material_alias_use_one_identity() -> None:
    """同一资料号去重，多个不同编号保留混合检索。"""
    from agent_contracts.knowledge.query_request import KnowledgeQueryRoute
    from knowledge_base.application.query.retrieval import classify_query_route_v1

    text = "工单 123456 对应 doc-AX123 和 DOC-AX123"
    assert classify_query_route_v1(text) == (KnowledgeQueryRoute.EXACT_IDENTIFIER, ("DOC-AX123",))
    assert classify_query_route_v1(text + " 与 DOC-002") == (KnowledgeQueryRoute.HYBRID, ())
    alias, = material_identifier_aliases_v1(material_ref=_MATERIAL, text=text)
    assert (alias["identifier_type"], alias["normalized_value"]) == ("document_code", "DOC-AX123")
