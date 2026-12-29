"""数值定位必须消费完整原表合同；坏尾组不能泄露前缀候选或绕过整表身份。"""

from __future__ import annotations

import pytest

import agent_contracts.knowledge.table as table_rows
from agent_contracts.foundation.numeric import source_decimal_at_v1
from agent_contracts.knowledge.primitives import KnowledgeContractError
from agent_contracts.knowledge.table import TABLE_ROW_SCHEMA_V1, table_row_bytes_v1
from knowledge_base.domain.analysis.source_numbers import source_number_positions_v1

_SOURCE = "sha256:" + "a" * 64


def _row(cells: list[list[object]], *, headers: list[list[object]] | None = None) -> dict[str, object]:
    """显式七字段行组，允许用例自行设置来源、角色与完整跨度。"""
    return {
        "schema": TABLE_ROW_SCHEMA_V1, "source_digest": _SOURCE,
        "sheet": "数据", "sheet_ordinal": 1,
        "row_start": 1, "row_end": 8, "column_start": 1, "column_end": 5,
        "headers": headers if headers is not None else [], "cells": cells,
    }


def _material(*rows: dict[str, object]) -> str:
    """由生产编码器生成合法单组，再验证消费端的整份材料约束。"""
    return "\n".join(table_row_bytes_v1(row).decode("utf-8") for row in rows)


@pytest.mark.parametrize(("field", "replacement"), (
    ("source_digest", "sha256:" + "b" * 64), ("sheet", "另一张表"), ("sheet_ordinal", 2),
))
def test_numeric_reader_rejects_mixed_identity_before_first_candidate(field: str, replacement: object) -> None:
    """即使调用方只请求第一个候选，后组不同源也须先拒绝，不能泄露已读前缀。"""
    first = _row([["B2", "10", "10", "General", False, 1, 1]])
    later = _row([["C3", "11", "11", "General", False, 1, 1]])
    later[field] = replacement
    with pytest.raises(KnowledgeContractError, match="^canonical_table_row_source_mismatch$"):
        next(source_number_positions_v1(_material(first, later), material_kind="table", native_source_digest=_SOURCE))


@pytest.mark.parametrize("first_role", ("headers", "cells"))
@pytest.mark.parametrize("changed", (
    ["A1", "另一个值", None, "General", False, 1, 1],
    ["A1", "100", "100", "General", False, 1, 1],
    ["A1", "100", None, "General", True, 1, 1],
    ["A1", "100", None, "0.00", False, 1, 1],
    ["A1", "100", None, "General", False, 2, 1],
    ["A1", "100", None, "General", False, 1, 2],
), ids=("text", "numeric", "formula", "format", "rows", "columns"))
def test_numeric_reader_rejects_nonadjacent_cell_conflict(first_role: str, changed: list[object]) -> None:
    """中间组未携带原格，不得重置表头或正文的七字段来源身份。"""
    first = _row([["B2", "10", "10", "General", False, 1, 1]])
    items = first[first_role]
    assert isinstance(items, list)
    items.append(["A1", "100", None, "General", False, 1, 1])
    middle = _row([["C3", "11", "11", "General", False, 1, 1]])
    later = _row([["D4", "12", "12", "General", False, 1, 1]], headers=[changed])
    with pytest.raises(KnowledgeContractError, match="^canonical_table_cell_source_mismatch$"):
        next(source_number_positions_v1(_material(first, middle, later), material_kind="table",
                                        native_source_digest=_SOURCE))


@pytest.mark.parametrize("tail", ("\n\n", "\n{", "\nnot-json"), ids=("uncovered-lf", "truncated", "plain"))
def test_numeric_reader_rejects_bad_tail_before_first_candidate(tail: str) -> None:
    """末尾覆盖错误和坏 JSON 不能在第一个候选之后才暴露。"""
    text = _material(_row([["B2", "10", "10", "General", False, 1, 1]])) + tail
    with pytest.raises(KnowledgeContractError):
        next(source_number_positions_v1(text, material_kind="table", native_source_digest=_SOURCE))


def test_numeric_position_failure_does_not_emit_prefix() -> None:
    """后组原数值无法定位时，前组候选也不能提前发布。"""
    first = _row([["B2", "10", "10", "General", False, 1, 1]])
    later = _row([["C3", "not-numeric", "not-numeric", "General", False, 1, 1]])
    with pytest.raises(KnowledgeContractError, match="^knowledge_numeric_position_missing$"):
        next(source_number_positions_v1(_material(first, later), material_kind="table", native_source_digest=_SOURCE))


@pytest.mark.parametrize("leading", ("", "\n\n"), ids=("no-leading", "leading"))
@pytest.mark.parametrize("separator", ("\n", "\n\n"), ids=("single-lf", "blank-lf"))
@pytest.mark.parametrize("trailing", ("", "\n"), ids=("no-trailing", "trailing"))
def test_shared_frames_preserve_utf8_positions(leading: str, separator: str, trailing: str) -> None:
    """中文、多字节字符、格内分隔符与空 LF 均保持真实位置，不提取公式、纯文本或重复表头。"""
    headers: list[list[object]] = [["A1", "期间\u2028名称\u2029𠮷", None, "General", False, 1, 2],
                                 ["C1", "100", "100", "General", False, 1, 1]]
    first = _row([["B2", "-10.005", "-10.005", "0.00", False, 1, 1],
                  ["C2", "999", None, "General", True, 1, 1]], headers=headers)
    second = _row([["B3", "0.00001", "0.00001", "General", False, 1, 1],
                   ["C3", "888", None, "General", False, 1, 1]], headers=headers)
    text = leading + separator.join(_material(row) for row in (first, second)) + trailing
    positions = tuple(source_number_positions_v1(text, material_kind="table", native_source_digest=_SOURCE))
    assert [value for _start, _end, value in positions] == ["-10.005", "0.00001"]
    raw = text.encode("utf-8")
    for start, end, value in positions:
        assert raw[start:end] == value.encode("ascii")
    assert positions[0][1] < positions[1][0]


def test_native_reader_requires_independent_matching_digest() -> None:
    """内部来源一致仍不等于外部绑定真实，独立来源摘要校验保持生效。"""
    text = _material(_row([["B2", "10", "10", "General", False, 1, 1]]))
    with pytest.raises(KnowledgeContractError, match="^knowledge_numeric_source_mismatch$"):
        next(source_number_positions_v1(text, material_kind="table", native_source_digest="sha256:" + "b" * 64))


def test_failed_material_does_not_poison_next_call() -> None:
    """来源记忆和暂存候选仅属于当前材料；失败后的合法调用不得继承旧状态。"""
    first = _row([["B2", "10", "10", "General", False, 1, 1]])
    later = _row([["C3", "11", "11", "General", False, 1, 1]])
    later["sheet"] = "另一张表"
    with pytest.raises(KnowledgeContractError):
        tuple(source_number_positions_v1(_material(first, later), material_kind="table", native_source_digest=_SOURCE))
    assert [value for _, _, value in source_number_positions_v1(
        _material(later), material_kind="table", native_source_digest=_SOURCE)] == ["11"]


def test_native_reader_decodes_each_row_once_through_shared_contract(monkeypatch: pytest.MonkeyPatch) -> None:
    """监测真实解码次数，不替换行为；数值消费不得另设解码循环或重复解析各行。"""
    first = _row([["B2", "10", "10", "General", False, 1, 1]])
    second = _row([["C3", "11", "11", "General", False, 1, 1]])
    text = _material(first, second)
    original = table_rows.parse_table_row_v1
    calls: list[bytes] = []

    def read(raw: bytes) -> dict[str, object]:
        calls.append(raw)
        return original(raw)

    monkeypatch.setattr(table_rows, "parse_table_row_v1", read)
    assert len(tuple(source_number_positions_v1(text, material_kind="table", native_source_digest=_SOURCE))) == 2
    assert calls == [line.encode("utf-8") for line in text.split("\n")]


@pytest.mark.parametrize("leading", ("", "\n\n"), ids=("direct", "leading-lf"))
@pytest.mark.parametrize("cell", (
    ["B2", "10", "10", "General", False, 1, 1],
    ["B2", "999", None, "General", True, 1, 1],
    ["B2", "888", None, "General", False, 1, 1],
    ["B2", "普通正文", None, "General", False, 1, 1],
), ids=("native-number", "formula", "numeric-text", "metadata-only"))
def test_unbound_native_material_never_falls_back_to_text(leading: str, cell: list[object]) -> None:
    """缺少独立绑定时，原值、公式、表头和元数据都不得借普通文本扫描获得数值资格。"""
    text = leading + _material(_row([cell], headers=[["A1", "777", "777", "General", False, 1, 1]]))
    assert tuple(source_number_positions_v1(text, material_kind="table")) == ()
    assert tuple(source_number_positions_v1(text, material_kind="table", native_source_digest=None)) == ()


@pytest.mark.parametrize("text", ('{"cells":[["B2","999"]]', '\n{"cells":999,"schema":"wrong"}'))
def test_unbound_damaged_native_text_does_not_generate_candidates(text: str) -> None:
    """原生前缀的损坏编码也不能因摘要缺失而降级扫描其中的数字。"""
    assert tuple(source_number_positions_v1(text, material_kind="table")) == ()


@pytest.mark.parametrize("text", ("正文 123", '{"count":123}', ""))
def test_native_binding_requires_native_material(text: str) -> None:
    """带有原生来源绑定的非原生正文维持无候选，不新增反向降级路径。"""
    assert tuple(source_number_positions_v1(text, material_kind="table", native_source_digest=_SOURCE)) == ()


@pytest.mark.parametrize(("text", "tokens", "values"), (
    ("损益 −1,234.50；调整 +2.50", ("−1,234.50", "+2.50"), ("-1234.5", "2.5")),
    ("𠮷利差 1.25e-3 / 0", ("1.25e-3", "0"), ("0.00125", "0")),
    ('{"count":12,"ratio":2.5}', ("12", "2.5"), ("12", "2.5")),
    ("字段 A12B 1_000 1.2.3", (), ()),
    ("值 0.00 −0.0 +0", ("0.00", "−0.0", "+0"), ("0", "0", "0")),
    ("", (), ()),
), ids=("signed", "exponent", "ordinary-json", "unsupported", "zero", "empty"))
def test_plain_text_numbers_keep_original_positions(
    text: str, tokens: tuple[str, ...], values: tuple[str, ...],
) -> None:
    """非原生正文保留原十进制规则和 UTF-8 位置，不把来源限制推广到普通 JSON 或文本。"""
    positions = tuple(source_number_positions_v1(text, material_kind="prose"))
    assert tuple(value for _, _, value in positions) == values
    raw = text.encode("utf-8")
    assert tuple(raw[start:end].decode("utf-8") for start, end, _ in positions) == tokens


@pytest.mark.parametrize("digit", ("٣", "３", "𝟛"), ids=("two-byte", "three-byte", "four-byte"))
@pytest.mark.parametrize("shape", ("prefix", "suffix", "decimal", "grouping"))
def test_plain_numeric_fragments_next_to_unicode_digits_are_rejected(digit: str, shape: str) -> None:
    """正文提取和字节回读都拒绝混合数字中的局部 ASCII 值，不猜测或转换 Unicode 数字。"""
    fragments = {"prefix": digit + "12", "suffix": "12" + digit,
                 "decimal": "12." + digit, "grouping": "12," + digit}
    text = "原文" + fragments[shape] + "万元"
    raw = text.encode("utf-8")
    start = raw.index(b"12")
    assert tuple(source_number_positions_v1(text, material_kind="prose")) == ()
    assert source_decimal_at_v1(raw, start, start + 2) is None


@pytest.mark.parametrize("sign", ("﹣", "－", "﹢", "＋"),
                         ids=("small-minus", "fullwidth-minus", "small-plus", "fullwidth-plus"))
def test_unsupported_numeric_sign_is_not_discarded(sign: str) -> None:
    """不支持的正负号不能被丢弃后把剩余数字当成独立正数。"""
    text = "收益率" + sign + "12%"
    raw = text.encode("utf-8")
    start = raw.index(b"12")
    assert tuple(source_number_positions_v1(text, material_kind="prose")) == ()
    assert source_decimal_at_v1(raw, start, start + 2) is None


@pytest.mark.parametrize(("token", "expected"), (
    ("-12", "-12"), ("−12", "-12"), ("+12", "12"),
    ("−1,234.50", "-1234.5"), ("1.25e-3", "0.00125"), ("-0.00", "0"),
))
@pytest.mark.parametrize(("before", "after"), (("", ""), ("𠮷金额", "元𠮷"), ("备注é", ".结束")))
def test_supported_numbers_match_between_source_scan_and_byte_readback(
    token: str, expected: str, before: str, after: str,
) -> None:
    """合法符号、指数、零和千位分组保持原值与 UTF-8 位置，不把多字节单位误判为数字。"""
    text = before + token + after
    start = len(before.encode("utf-8"))
    end = start + len(token.encode("utf-8"))
    assert tuple(source_number_positions_v1(text, material_kind="prose")) == ((start, end, expected),)
    assert source_decimal_at_v1(text.encode("utf-8"), start, end) == expected


@pytest.mark.parametrize(("raw", "start", "end"), (
    (b"\xff12", 1, 3), (b"12\xff", 0, 2), (b"\x8012", 1, 3),
    (b"12\x80", 0, 2), (b"\xf0\x80\x80\x8012", 4, 6),
    (b"12\xf4\x90\x80\x80", 0, 2),
))
def test_byte_numeric_readback_rejects_invalid_adjacent_scalar(raw: bytes, start: int, end: int) -> None:
    """邻接码点不完整或非法时不忽略坏字节，不让 ASCII 子串形成可采用数值。"""
    assert source_decimal_at_v1(raw, start, end) is None


def test_byte_numeric_readback_keeps_a_bounded_context() -> None:
    """远离当前区间的字节不参与局部读取，禁止为每个候选重新解码整份材料。"""
    before = b"\xff" + b" " * 65_536
    raw = before + b"12" + b" " * 65_536 + b"\xff"
    assert source_decimal_at_v1(raw, len(before), len(before) + 2) == "12"


@pytest.mark.parametrize(("text", "start", "end"), (
    ("−12", 1, 5), ("−12", 0, 2), ("12３", 0, 3),
    ("123", 0, 2), ("1.25e-3", 0, 4), ("-12", 1, 3),
))
def test_byte_numeric_readback_rejects_cut_codepoints_and_existing_partial_values(
    text: str, start: int, end: int,
) -> None:
    """Unicode 边界处理不放松既有负号、指数、整数和区间截断拒绝规则。"""
    assert source_decimal_at_v1(text.encode("utf-8"), start, end) is None


def test_readable_window_numbers_bind_primary_cells_and_original_bytes() -> None:
    """显示窗口与原字节各有坐标；参考格、公式、行列编号均不生成数值事实。"""
    from agent_contracts.knowledge.evidence import ByteRangeV1, EvidenceLocatorV1
    from knowledge_base.domain.analysis.table_rows import readable_material_numbers_v1
    first = _row([["B2", "0.0025", "0.0025", "0.00%", False, 1, 1],
                  ["C2", "888", None, "General", True, 1, 1]],
                 headers=[["A1", "2025", "2025", "General", False, 1, 1]])
    last = _row([["D4", "42", "42", "General", False, 1, 1]])
    text = _material(first, last)
    raw = text.encode()
    readable, numbers, _anchor = readable_material_numbers_v1(text, material_kind="table", native_source_digest=_SOURCE,
        locator=EvidenceLocatorV1({"locator_kind": "canonical_node", "node_ordinal": 1, "node_path": ("table",),
                                  "byte_range": ByteRangeV1(0, len(raw))}))
    assert [value for _, _, _, _, value in numbers] == ["0.0025", "42"]
    for first_char, last_char, first_byte, last_byte, value in numbers:
        assert readable[first_char:last_char] == raw[first_byte:last_byte].decode() == value
    assert "2025" in readable and "888（公式显示值）" in readable


def test_native_read_anchor_resolves_the_matched_row_in_display_coordinates() -> None:
    """后行命中定位到含坐标和参考格的完整阅读行，不复用 JSON 原字节偏移作为显示偏移。"""
    from agent_contracts.knowledge.evidence import ByteRangeV1, EvidenceLocatorV1
    from knowledge_base.domain.analysis.table_rows import readable_material_numbers_v1
    first = _row([["B2", "说明" * 300, None, "General", False, 1, 1]])
    last = _row([["D4", "42", "42", "General", False, 1, 1]])
    text = _material(first, last)
    raw = text.encode()
    start = raw.index(b'"D4"')
    readable, _, anchor = readable_material_numbers_v1(text, material_kind="table", native_source_digest=_SOURCE,
        locator=EvidenceLocatorV1({"locator_kind": "canonical_node", "node_ordinal": 1,
                                  "node_path": ("table",), "byte_range": ByteRangeV1(0, len(raw))}),
        source_byte_anchor=start)
    assert anchor is not None and anchor > 0
    assert readable[anchor:].startswith("数据，第 1—8 行")
    assert "D4 · 42" in readable[anchor:] and "说明" not in readable[anchor:]


@pytest.mark.parametrize(("literal", "expected"), (("10", "10"), ("0.001", "0.001"),
                                                   ("1" * 129, None), ("0." + "0" * 129 + "1", None)))
def test_native_reading_uses_the_same_numeric_values_as_retrieval(literal: str, expected: str | None) -> None:
    """原文与检索共用十进制边界；表示规范化不改变原字节，超限值保留正文而不生成候选。"""
    from agent_contracts.knowledge.evidence import ByteRangeV1, EvidenceLocatorV1
    from knowledge_base.domain.analysis.table_rows import readable_material_numbers_v1
    text = _material(_row([["B2", literal, literal, "General", False, 1, 1]]))
    raw = text.encode()
    readable, numbers, _ = readable_material_numbers_v1(text, material_kind="table", native_source_digest=_SOURCE,
        locator=EvidenceLocatorV1({"locator_kind": "canonical_node", "node_ordinal": 1,
                                  "node_path": ("table",), "byte_range": ByteRangeV1(0, len(raw))}))
    assert literal in readable
    assert [value for _, _, _, _, value in numbers] == ([] if expected is None else [expected])
    assert tuple((start, end, value) for _, _, start, end, value in numbers) == tuple(
        source_number_positions_v1(text, material_kind="table", native_source_digest=_SOURCE))
