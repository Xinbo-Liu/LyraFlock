"""核原生数值/公式来源和完整行分段，不把测试值当成业务注册表。"""

from __future__ import annotations

import errno
import os
import subprocess
import sys
import zipfile
from pathlib import Path
from types import SimpleNamespace as Node
from typing import Literal
from xml.sax.saxutils import escape

import pytest

from agent_contracts.knowledge.evidence import EvidenceBundle
from agent_contracts.knowledge.primitives import KnowledgeContractError
from agent_contracts.knowledge.table import parse_table_row_v1
from knowledge_base.application.build.evidence_segmentation import (
    CanonicalSafeBoundaryPolicyV1,
    FixedProseSegmentationV1,
)
from knowledge_base.workers import xlsx_provenance
from knowledge_base.workers.xlsx_provenance import (
    XlsxCellProvenanceV1,
    open_xlsx_cell_provenance_v1,
)
from tests.unit.knowledge_base.import_processing._xlsx_native_evidence_test_support import _ScalarTokenizer
from tests.unit.knowledge_base.import_processing._xlsx_test_support import write_xlsx_fixture_v1


def _workbook(path: Path, *, header: str = "Ratio") -> None:
    """构造标准 OOXML 原始十进制与公式缓存，未经过 openpyxl 数值重写。"""
    write_xlsx_fixture_v1(path, (("Data", (
        f'<row r="1"><c r="A1" t="inlineStr"><is><t>{escape(header)}</t></is></c></row>'
        '<row r="2"><c r="A2"><v>0.00090000000000000001</v></c></row>'
        '<row r="3"><c r="A3"><f>A2*100</f><v>0.09</v></c></row>'
    )),))


def _table(*, header: str = "Ratio") -> Node:
    """Docling 结构仅提供真实工作表、原位置和完整行，不提供业务结论。"""
    return Node(
        prov=[Node(page_no=1, bbox=Node(l=0, t=0, coord_origin=Node(value="TOPLEFT")))],
        data=Node(
            table_cells=[
                Node(
                    start_row_offset_idx=row,
                    start_col_offset_idx=0,
                    row_span=1,
                    col_span=1,
                    text=value,
                    column_header=row == 0,
                )
                for row, value in enumerate((header, "0.0009", "0.09"))
            ]
        ),
    )




def _row_cells(row: dict[str, object], field: str) -> list[list[object]]:
    """断言实际解析的单元格数组完整，不能把未知 JSON 值直接当作表格。"""
    values = row[field]
    assert isinstance(values, list)
    result: list[list[object]] = []
    for value in values:
        assert isinstance(value, list)
        result.append(value)
    return result


def test_native_decimal_formula_and_complete_rows_are_preserved(tmp_path: Path) -> None:
    """验证原生小数尾数、公式来源和完整行边界保留，超长单组明确失败。"""
    path = tmp_path / "source.xlsx"
    _workbook(path)
    with zipfile.ZipFile(path) as archive:
        text = XlsxCellProvenanceV1(archive).table_text(_table())
    rows = [parse_table_row_v1(line.encode()) for line in text.splitlines()]
    assert _row_cells(rows[1], "cells")[0][1:3] == ["0.00090000000000000001"] * 2
    assert _row_cells(rows[2], "cells")[0][2:5] == [None, "builtin:0", True]
    assert _row_cells(rows[1], "headers")[0][:2] == ["A1", "Ratio"]
    tokenizer = _ScalarTokenizer()
    service = FixedProseSegmentationV1(
        tokenizer=tokenizer, tokenizer_identity=tokenizer.identity, boundary_policy=CanonicalSafeBoundaryPolicyV1()
    )
    assert len(text) > 512
    segments = service.segment_table_cells(canonical_table_text=text)
    assert len(segments) == 3
    assert "".join(text[item.start_scalar : item.end_scalar] for item in segments) == text
    assert all(item.token_count <= 512 for item in segments)
    table = _table()
    table.data.table_cells[0].text = "x" * 700
    with zipfile.ZipFile(path) as archive, pytest.raises(KnowledgeContractError, match="mismatch"):
        XlsxCellProvenanceV1(archive).table_text(table)
    oversized = text.replace('"Ratio"', '"' + "x" * 600 + '"')
    from knowledge_base.domain.foundation.content import TableFragmentSegmentV1

    degraded = service.segment_table_cells(canonical_table_text=oversized)
    assert all(isinstance(item, TableFragmentSegmentV1) and item.token_count <= 512 for item in degraded)
    assert all(item.text == oversized[item.start_scalar:item.end_scalar] for item in degraded)
    assert any(isinstance(item, TableFragmentSegmentV1) and "x" * 100 in item.retrieval_text for item in degraded)
    assert all(isinstance(item, TableFragmentSegmentV1) and 'source_digest' not in item.retrieval_text
               and 'schema' not in item.retrieval_text for item in degraded)


def _evidence_bundle(text: str, material_kind: Literal["prose", "table"]) -> EvidenceBundle:
    """构造完整原文身份；不提供业务标准或可被运行提取器读取的预期数值。"""
    from datetime import UTC, datetime
    from hashlib import sha256

    from agent_contracts.knowledge.evidence import (
        BusinessTimeContextV1,
        ByteRangeV1,
        Evidence,
        EvidenceLocatorV1,
        EvidenceRankingV1,
    )
    reference = "01940000-0000-7000-8000-000000000001"
    raw = text.encode("utf-8")
    item = Evidence(
        "CIT-01", reference, reference, reference, "测试资料", "测试版本", reference, material_kind, "public",
        BusinessTimeContextV1(None, "UTC", datetime(2030, 1, 1, tzinfo=UTC)),
        EvidenceLocatorV1({"locator_kind": "canonical_node", "node_ordinal": 1, "node_path": ("table",),
                          "byte_range": ByteRangeV1(0, len(raw))}),
        text, "sha256:" + sha256(raw).hexdigest(), ("fact.source",), EvidenceRankingV1(1, None, None, None, None))
    return EvidenceBundle("sha256:" + "1" * 64, (item,), 200)


def test_unregistered_workbook_numeric_values_keep_original_precision_and_position(tmp_path: Path) -> None:
    """任意新原件可引用原生数值；表头、公式缓存和编码中的行列号均不成为数值候选。"""
    from hashlib import sha256

    from agent_contracts.knowledge.evidence import GroundedGenerationInputV1
    from knowledge_base.application.query.facts import SourceNumericExtractorV1
    path = tmp_path / "arbitrary.xlsx"
    _workbook(path)
    with zipfile.ZipFile(path) as archive:
        text = XlsxCellProvenanceV1(archive).table_text(_table())
    bundle = _evidence_bundle(text, "table")
    source = "sha256:" + sha256(path.read_bytes()).hexdigest()
    bindings = {bundle.evidence[0].material_ref: (source, "xlsx")}
    extractor = SourceNumericExtractorV1()
    facts = extractor.extract(bundle, native_sources=bindings)
    assert len(facts) == 1 and facts[0].value_decimal == "0.00090000000000000001"
    position = facts[0].value_byte_range
    assert text.encode()[position.start_byte:position.end_byte_exclusive] == b"0.00090000000000000001"
    GroundedGenerationInputV1("原表报告的值是多少？", bundle, facts)
    assert facts == extractor.extract(bundle, native_sources=bindings)
    with pytest.raises(KnowledgeContractError, match="source_mismatch"):
        extractor.extract(bundle, native_sources={bundle.evidence[0].material_ref: ("sha256:" + "0" * 64, "xlsx")})


@pytest.mark.parametrize("file_format", ("docx", "text_pdf"))
def test_prose_numbers_preserve_original_context_without_invented_business_metadata(file_format: str) -> None:
    """普通正文保留十进制、千分位及原位置，不从当前时间、编号或空白字段补造业务期间。"""
    from dataclasses import replace

    from agent_contracts.knowledge.evidence import GroundedGenerationInputV1
    from knowledge_base.application.query.facts import SourceNumericExtractorV1
    text = ("预算 1,234.50 元；期限 14 天；小数 0.00090000000000000001；变动 −2.5；指数 6e3。"
            "编号 B-2026。Budget: 240. 超出规范容量的指数 1e128。")
    bundle = _evidence_bundle(text, "prose")
    facts = SourceNumericExtractorV1().extract(bundle, native_sources={
        bundle.evidence[0].material_ref: ("sha256:" + "9" * 64, file_format)})
    assert [fact.value_decimal for fact in facts] == ["1234.5", "14", "0.00090000000000000001", "-2.5", "6000", "240"]
    original = GroundedGenerationInputV1("预算和期限是多少？", bundle, facts)
    raw = original.canonical_bytes()
    assert b'"period_or_as_of":' not in raw and b'"unit_ref":' not in raw and b'"entity_ref":' not in raw
    with pytest.raises(KnowledgeContractError, match="source_value_mismatch"):
        replace(original, numeric_fact_candidates=(replace(facts[0], value_decimal="9"),))
    from agent_contracts.knowledge.evidence import ByteRangeV1
    with pytest.raises(KnowledgeContractError, match="source_value_mismatch"):
        replace(original, numeric_fact_candidates=(replace(facts[0], value_decimal="1",
            value_byte_range=ByteRangeV1(facts[0].value_byte_range.start_byte,
                                        facts[0].value_byte_range.start_byte + 1)),))


def test_table_formats_are_self_contained_and_do_not_accept_external_registry_indexes(tmp_path: Path) -> None:
    """同一表编码独立携带真实格式，读取不依赖发布代码里的外部原件编号。"""
    import json

    from agent_contracts.knowledge.primitives import canonical_json_bytes_v1
    path = tmp_path / "formats.xlsx"
    _workbook(path)
    with zipfile.ZipFile(path) as archive:
        encoded = XlsxCellProvenanceV1(archive).table_text(_table()).split("\n")[1]
    row = json.loads(encoded)
    assert row["formats"] == ["builtin:0"]
    row["formats"] = [0]
    with pytest.raises(KnowledgeContractError, match="formats_invalid"):
        parse_table_row_v1(canonical_json_bytes_v1(row))


@pytest.mark.parametrize("separator", ("", "\n", "\t", "\u0085", "\u2028", "\u2029"))
@pytest.mark.parametrize("trailing_lf", (False, True))
def test_native_unicode_text_remains_inside_complete_jsonl_rows(
    tmp_path: Path, separator: str, trailing_lf: bool,
) -> None:
    """原件与解析表同含 Unicode 分隔符时，构建按真实 LF 分帧且 scalar/UTF-8 范围完整连续。"""
    header = "原始" + separator + "表头"
    path = tmp_path / "source.xlsx"
    _workbook(path, header=header)
    with zipfile.ZipFile(path) as archive:
        text = XlsxCellProvenanceV1(archive).table_text(_table(header=header))
    if trailing_lf:
        text += "\n"
    tokenizer = _ScalarTokenizer()
    segments = FixedProseSegmentationV1(
        tokenizer=tokenizer, tokenizer_identity=tokenizer.identity, boundary_policy=CanonicalSafeBoundaryPolicyV1(),
    ).segment_table_cells(canonical_table_text=text)
    assert len(segments) == 3
    assert "".join(item.text for item in segments) == text
    raw = text.encode("utf-8")
    scalar_end = byte_end = 0
    for item in segments:
        assert item.start_scalar == scalar_end and item.start_byte == byte_end
        assert text[item.start_scalar:item.end_scalar] == item.text
        assert raw[item.start_byte:item.end_byte_exclusive] == item.text.encode("utf-8")
        parsed = parse_table_row_v1(item.text.rstrip("\n").encode("utf-8"))
        cells = _row_cells(parsed, "headers") + _row_cells(parsed, "cells")
        assert next(cell[1] for cell in cells if cell[0] == "A1") == header
        scalar_end, byte_end = item.end_scalar, item.end_byte_exclusive
    assert scalar_end == len(text) and byte_end == len(raw)


@pytest.mark.parametrize("padding", ("\n", "\n\n"))
def test_table_row_padding_never_creates_an_uncovered_scalar_gap(tmp_path: Path, padding: str) -> None:
    """已接受的组间空行必须属于后一个完整组，不能出现末尾相等但中间漏字节的范围。"""
    path = tmp_path / "source.xlsx"
    _workbook(path)
    with zipfile.ZipFile(path) as archive:
        rows = XlsxCellProvenanceV1(archive).table_text(_table()).split("\n")
    text = padding + ("\n" + padding).join(rows)
    tokenizer = _ScalarTokenizer()
    segments = FixedProseSegmentationV1(
        tokenizer=tokenizer, tokenizer_identity=tokenizer.identity, boundary_policy=CanonicalSafeBoundaryPolicyV1(),
    ).segment_table_cells(canonical_table_text=text)
    assert len(segments) == 3
    assert "".join(item.text for item in segments) == text
    assert all(left.end_scalar == right.start_scalar for left, right in zip(segments, segments[1:], strict=False))
    assert all(left.end_byte_exclusive == right.start_byte for left, right in zip(segments, segments[1:], strict=False))


@pytest.mark.parametrize(
    ("invalid", "position"),
    (("\n\n", "trailing"), ("\nnot-json", "trailing"), ("\r\n", "trailing"),
     (" ", "between"), ("\t", "between"), ("\r", "between"),
     ("\u0085", "between"), ("\u2028", "between"), ("\u2029", "between")),
)
def test_native_row_framing_rejects_invalid_content(tmp_path: Path, invalid: str, position: str) -> None:
    """行间非空空白必须过原规范解析，不能在构建时吞并后留给查询失败；尾部覆盖同样严格。"""
    from agent_contracts.knowledge.table import table_row_scalar_ranges_v1

    path = tmp_path / "source.xlsx"
    _workbook(path)
    with zipfile.ZipFile(path) as archive:
        text = XlsxCellProvenanceV1(archive).table_text(_table())
    if position == "between":
        first, separator, remaining = text.partition("\n")
        assert separator
        text = first + "\n" + invalid + "\n" + remaining
    else:
        text += invalid
    with pytest.raises(KnowledgeContractError):
        table_row_scalar_ranges_v1(text)


@pytest.mark.skipif(sys.platform != "linux", reason="需要真实 Linux FIFO 与进程文件描述符观察")
def test_native_xlsx_fifo_is_rejected_before_blocking_open(tmp_path: Path) -> None:
    """无写端 FIFO 必须被原身份检查拒绝；子进程超时仅隔离旧阻塞路径，不作为性能断言。"""
    path = tmp_path / "source.xlsx"
    os.mkfifo(path)
    program = """
import os
import sys
from pathlib import Path
assert sys.flags.no_site
from agent_contracts.knowledge.primitives import KnowledgeContractError
from knowledge_base.workers.xlsx_provenance import open_xlsx_cell_provenance_v1
before = set(os.listdir('/proc/self/fd'))
try:
    with open_xlsx_cell_provenance_v1(Path(sys.argv[1])):
        raise AssertionError('FIFO was accepted as XLSX source')
except KnowledgeContractError as error:
    assert str(error) == 'xlsx_source_identity_invalid'
assert set(os.listdir('/proc/self/fd')) == before
"""
    result = subprocess.run(
        [sys.executable, "-B", "-S", "-c", program, str(path)],
        env={**os.environ, "PYTHONPATH": os.pathsep.join(sys.path)},
        capture_output=True, text=True, timeout=5, check=False,
    )
    assert result.returncode == 0, result.stderr


@pytest.mark.skipif(os.name != "posix", reason="需要 POSIX 硬链接和打开期间替换文件的语义")
@pytest.mark.parametrize("case", ("regular", "bad-zip", "hardlink", "caller-error", "replacement"))
def test_native_xlsx_source_keeps_identity_checks_and_closes_descriptor(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, case: str,
) -> None:
    """真实原件、损坏包、硬链接、调用异常和路径替换共用原读取器且全部归还输入 FD。"""
    path = tmp_path / "source.xlsx"
    _workbook(path)
    with zipfile.ZipFile(path) as archive:
        expected = XlsxCellProvenanceV1(archive).table_text(_table())
    if case == "bad-zip":
        path.write_bytes(b"not a ZIP archive")
    elif case == "hardlink":
        os.link(path, tmp_path / "other.xlsx")
    descriptors: list[int] = []
    real_open = os.open

    def observe_open(source_path: Path, flags: int) -> int:
        """只记录真实源文件打开的句柄，不替代操作系统类型、链接或读取检查。"""
        descriptor = real_open(source_path, flags)
        descriptors.append(descriptor)
        return descriptor

    def read_source() -> None:
        """从公开上下文读取真实表格，并在既定边界注入调用退出或名字替换。"""
        with open_xlsx_cell_provenance_v1(path) as source:
            assert source.table_text(_table()) == expected
            if case == "caller-error":
                raise RuntimeError("caller interrupted")
            if case == "replacement":
                replacement = tmp_path / "replacement.xlsx"
                _workbook(replacement)
                replacement.replace(path)

    monkeypatch.setattr(xlsx_provenance, "os", Node(**{**vars(os), "open": observe_open}))
    try:
        if case == "bad-zip":
            with pytest.raises(KnowledgeContractError, match="^xlsx_source_invalid$"):
                read_source()
        elif case == "hardlink":
            with pytest.raises(KnowledgeContractError, match="xlsx_source_identity_invalid"):
                read_source()
        elif case == "caller-error":
            with pytest.raises(RuntimeError, match="caller interrupted"):
                read_source()
        elif case == "replacement":
            with pytest.raises(KnowledgeContractError, match="xlsx_source_identity_changed"):
                read_source()
        else:
            read_source()
    finally:
        assert len(descriptors) == 1
        with pytest.raises(OSError) as closed:
            os.fstat(descriptors[0])
        assert closed.value.errno == errno.EBADF
