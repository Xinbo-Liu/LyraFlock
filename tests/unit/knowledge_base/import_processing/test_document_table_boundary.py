"""表格材料的边界、归档与回读保持完整结构，真实上限与缩放组合分别验证。"""

from __future__ import annotations

import tarfile
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from hashlib import sha256
from pathlib import Path
from types import SimpleNamespace
from xml.sax.saxutils import escape

import pytest

from agent_contracts.knowledge.primitives import canonical_json_bytes_v1, decode_canonical_json_object_v1
from agent_contracts.knowledge.table import (
    TABLE_ROW_SCHEMA_V1,
    table_row_bytes_v1,
    table_row_scalar_ranges_v1,
)
from knowledge_base.adapters.document_processing import docling_candidate as candidate
from knowledge_base.domain.build.build_input import CANONICAL_MATERIAL_MAXIMUM_BYTES_V1
from knowledge_base.domain.import_processing.imports import ImportMediaTypeV1
from knowledge_base.domain.query.rules import material_identifier_aliases_v1
from knowledge_base.workers import document_parser_once as worker
from knowledge_base.workers.document_tables import DocumentTableProjectionV1
from tests.unit.knowledge_base.import_processing._xlsx_test_support import write_xlsx_fixture_v1

_REAL_MAXIMUM = CANONICAL_MATERIAL_MAXIMUM_BYTES_V1
_MAXIMUM = 64 * 1024
_REFERENCE = "01940000-0000-7000-8000-000000000001"
_DIGEST = "sha256:" + "a" * 64


@pytest.mark.parametrize(("start", "end", "valid"), (
    (0, 5, True), (1, 4, True), (4, 5, True),
    (1, 3, False), (2, 4, False), (0, 6, False), (-1, 4, False),
))
def test_material_range_requires_complete_utf8_and_available_bytes(
    tmp_path: Path, start: int, end: int, valid: bool,
) -> None:
    """Windows 与 POSIX 同样拒绝切断码点、负偏移和越过原件的材料范围。"""
    path = tmp_path / "canonical.txt"
    path.write_bytes("a汉b".encode())
    assert candidate._range_is_strict_utf8(path, start=start, end=end) is valid


@pytest.fixture(autouse=True)
def _scaled_material_limit(monkeypatch: pytest.MonkeyPatch) -> None:
    """组合矩阵缩放唯一生产预算；不引入第二个运行时配置。"""

    assert _REAL_MAXIMUM == 8_388_608
    monkeypatch.setattr(worker, "CANONICAL_MATERIAL_MAXIMUM_BYTES_V1", _MAXIMUM)


@dataclass(frozen=True)
class _Table:
    """普通表输出只提供同一 Docling 节点，不参与产品的材料边界决策。"""

    text: str
    label: str = "table"

    def export_to_markdown(self, *, doc: object) -> str:
        return self.text


@dataclass(frozen=True)
class _Document:
    items: tuple[object, ...]

    def iterate_items(self) -> Iterable[object]:
        return self.items


def _row(text: str, *, row_ordinal: int = 1) -> str:
    return table_row_bytes_v1({
        "schema": TABLE_ROW_SCHEMA_V1, "source_digest": _DIGEST,
        "sheet": "Data", "sheet_ordinal": 1, "row_start": row_ordinal, "row_end": row_ordinal,
        "column_start": 1, "column_end": 1, "headers": [],
        "cells": [[f"A{row_ordinal}", text, None, "builtin:0", False, 1, 1]],
    }).decode("utf-8")


def _sized_cell(size: int, *, unicode_text: bool = False, row_ordinal: int = 1) -> str:
    """按指定的规范行组字节数填充单元格，兼用于缩放矩阵与真实上限节点。"""
    marker = "原文😀 DOC-24025 " if unicode_text else "DOC-24025 "
    padding = size - len(_row(marker, row_ordinal=row_ordinal).encode("utf-8"))
    assert padding >= 0
    return marker + "x" * padding


def _native_source(path: Path, text: str, prefix: tuple[object, ...] = ()) -> _Document:
    """真实 ZIP/XML 原件配合 Docling 输出结构夹具，来源复核和行组编码不被替换。"""
    write_xlsx_fixture_v1(path, (("Data", (
        f'<row r="1"><c r="A1" t="inlineStr"><is><t>{escape(text)}</t></is></c></row>'
    )),))
    cell = SimpleNamespace(start_row_offset_idx=0, start_col_offset_idx=0,
        row_span=1, col_span=1, text=text, column_header=False)
    table = SimpleNamespace(label="table", data=SimpleNamespace(table_cells=[cell]), prov=[SimpleNamespace(
        page_no=1, bbox=SimpleNamespace(l=0, t=0, coord_origin=SimpleNamespace(value="TOPLEFT")))])
    return _Document((*prefix, table))


def _nodes(tmp_path: Path, size: int, *, native: bool, prefix: tuple[object, ...] = (), unicode_text: bool = False
           ) -> Iterable[candidate.DoclingCanonicalNodeV1]:
    text = _sized_cell(size, unicode_text=unicode_text)
    if native:
        path = tmp_path / "source.xlsx"
        return worker._iter_docling_nodes(
            _native_source(path, text, prefix), source_path=path, media_type=ImportMediaTypeV1.XLSX,
        )
    return worker._iter_docling_nodes(_Document((*prefix, _Table(_row(text)))))


def _write(tmp_path: Path, nodes: Iterable[candidate.DoclingCanonicalNodeV1]) -> tuple[Path, Mapping[str, object]]:
    output = tmp_path / "candidate.tar"
    result = candidate.write_docling_candidate_bundle_v1(
        output_path=output, source_object_ref=_REFERENCE, input_digest=_DIGEST,
        media_type=ImportMediaTypeV1.XLSX, probe_inventory_digest=_DIGEST,
        container_inventory_digest=_DIGEST, parser_identity_digest=_DIGEST, parser_policy_digest=_DIGEST,
        nodes=nodes, page_count=0, part_count=1, media_count=0,
        resource_usage_observer=lambda: candidate.DoclingParserResourceUsageV1(0, 0, 0, 0),
    )
    return output, result


def _readback(tmp_path: Path, output: Path, result: Mapping[str, object], *, expected_tables: int) -> list[bytes]:
    """实际读 tar，复算成员及 manifest 摘要，调用父侧范围验证，再逐材料核完整行组。"""
    raw = output.read_bytes()
    assert result["output_size_bytes"] == len(raw)
    assert result["output_digest"] == "sha256:" + sha256(raw).hexdigest()
    members: dict[str, bytes] = {}
    with tarfile.open(output, "r:") as archive:
        assert archive.getnames() == ["canonical.txt", "structure.json", "locator-map.json", "manifest.json"]
        for member in archive:
            source = archive.extractfile(member)
            assert source is not None
            with source:
                members[member.name] = source.read()
    manifest = dict(decode_canonical_json_object_v1(members["manifest.json"], field_name="manifest"))
    manifest_digest = manifest.pop("manifest_digest")
    assert manifest_digest == "sha256:" + sha256(canonical_json_bytes_v1(manifest)).hexdigest()
    inventory = manifest["member_inventory"]
    assert isinstance(inventory, list)
    for entry in inventory:
        payload = members[entry["name"]]
        assert entry["size_bytes"] == len(payload)
        assert entry["digest"] == "sha256:" + sha256(payload).hexdigest()
    body = members["canonical.txt"]
    body_path = tmp_path / "readback.txt"
    body_path.write_bytes(body)
    counts, materials = candidate._validate_structure_and_locators(
        structure=decode_canonical_json_object_v1(members["structure.json"], field_name="structure"),
        locator_map=decode_canonical_json_object_v1(members["locator-map.json"], field_name="locators"),
        canonical_path=body_path, canonical_size=len(body),
    )
    assert materials == manifest["material_candidates"]
    assert result["table_count"] == expected_tables
    completeness = manifest["parse_completeness_candidate"]
    assert isinstance(completeness, Mapping)
    assert counts["table_counts"] == completeness["table_counts"]
    tables: list[bytes] = []
    for material in materials:
        span = material["byte_range"]
        assert isinstance(span, Mapping)
        start, end = span["start_byte"], span["end_byte_exclusive"]
        assert isinstance(start, int) and isinstance(end, int)
        payload = body[start:end]
        assert 0 < len(payload) <= _MAXIMUM
        if material["material_kind"] == "table":
            text = payload.decode("utf-8")
            ranges = table_row_scalar_ranges_v1(text)
            assert ranges is not None
            assert "".join(text[start:end] for start, end in ranges) == text
            assert {alias["normalized_value"] for alias in material_identifier_aliases_v1(
                material_ref=_REFERENCE, text=text,
            )} == {"DOC-24025"}
            tables.append(payload)
    assert len(tables) == expected_tables
    assert not (tmp_path / ".candidate.tar.parts").exists()
    return tables


def test_real_eight_mib_table_node_boundary_once(monkeypatch: pytest.MonkeyPatch) -> None:
    """生产 8 MiB 上限只做一次真实节点烟测；组合语义由缩放矩阵覆盖。"""

    monkeypatch.setattr(worker, "CANONICAL_MATERIAL_MAXIMUM_BYTES_V1", _REAL_MAXIMUM)
    text = _sized_cell(_REAL_MAXIMUM)
    nodes = tuple(worker._iter_docling_nodes(_Document((_Table(_row(text)),))))
    assert len(nodes) == 1
    assert nodes[0].material_kind == "table"
    assert len(nodes[0].canonical_utf8) == _REAL_MAXIMUM


def _document_table(page: int, cells: list[tuple[int, int, str, bool]], *, top: int, bottom: int,
                    columns: int = 3, title: str = "") -> SimpleNamespace:
    """页边缘与列数是续表证据，文字可任意改变，避免按业务关键词识别。"""
    return SimpleNamespace(
        data=SimpleNamespace(num_cols=columns, num_rows=max(cell[0] for cell in cells) + 1,
            table_cells=[SimpleNamespace(start_row_offset_idx=row, start_col_offset_idx=column,
                row_span=1, col_span=1, text=text, column_header=header,
                bbox=SimpleNamespace(l=50 + column * 150, r=90 + column * 150))
                for row, column, text, header in cells]),
        prov=[SimpleNamespace(page_no=page, bbox=SimpleNamespace(l=40, r=560, t=top, b=bottom,
            coord_origin=SimpleNamespace(value="TOPLEFT")))],
        captions=[SimpleNamespace(resolve=lambda _document: SimpleNamespace(text=title))] if title else [],
    )


@pytest.mark.parametrize("break_kind,continued", [
    ("none", True), ("body", False), ("new-caption", False), ("page-gap", False),
    ("column-change", False), ("page-middle", False), ("column-layout", False),
])
def test_document_table_continuation_requires_structure_and_adjacency(break_kind: str, continued: bool) -> None:
    pages = {number: SimpleNamespace(size=SimpleNamespace(width=600, height=800)) for number in (1, 2, 3)}
    projector = DocumentTableProjectionV1(SimpleNamespace(pages=pages))
    first = _document_table(1, [(0, 0, "项目", True), (0, 1, "档位甲", True), (0, 2, "档位乙", True),
        (1, 0, "组织", False), (1, 1, "前页片段", False), (1, 2, "前页片段乙", False)],
        top=600, bottom=760, title="表甲 组织条件")
    projector.text(first)
    if break_kind == "body":
        projector.observe(SimpleNamespace(text="独立段落"), "text")
    else:
        projector.observe(SimpleNamespace(text="表甲 组织条件"), "caption")
        projector.observe(SimpleNamespace(text="页眉"), "page_header")
    second = _document_table(3 if break_kind == "page-gap" else 2,
        [(0, 1, "续文", False), (0, 2, "续文乙", False), (1, 0, "投入", False),
         (1, 1, "2%-4%", False), (1, 2, "4%-6%", False)],
        top=300 if break_kind == "page-middle" else 40, bottom=250,
        columns=4 if break_kind == "column-change" else 3,
        title="表乙 新条件" if break_kind == "new-caption" else "")
    if break_kind == "column-layout":
        second.data.table_cells[0].bbox.l += 50
        second.data.table_cells[0].bbox.r += 50
        second.data.table_cells[3].bbox.l += 50
        second.data.table_cells[3].bbox.r += 50
    text = projector.text(second)
    assert text is not None
    ranges = table_row_scalar_ranges_v1(text)
    assert ranges is not None and len(ranges) == 2
    assert "".join(text[start:end] for start, end in ranges) == text
    funding = text[slice(*ranges[1])]
    assert "2%-4%" in funding and "4%-6%" in funding
    assert ("档位甲" in funding and "档位乙" in funding) is continued
    assert ("表头见第 1 页" in funding) is continued
    assert "|  | 续文 | 续文乙 |" in text if continued else "续文" in text


@pytest.mark.parametrize("alignment", ["left", "center", "right"])
def test_continuation_uses_text_alignment_instead_of_treating_text_box_as_grid(alignment: str) -> None:
    """文字变长会改变文字框边缘，但三种常见列对齐方式均不应丢失原表头。"""
    pages = {number: SimpleNamespace(size=SimpleNamespace(width=600, height=800)) for number in (1, 2)}
    projector = DocumentTableProjectionV1(SimpleNamespace(pages=pages))
    first = _document_table(1, [(0, 0, "甲", True), (0, 1, "乙", True), (0, 2, "丙", True),
        (1, 0, "短", False), (1, 1, "短", False), (1, 2, "短", False)], top=600, bottom=760)
    second = _document_table(2, [(0, 0, "更长的文字", False), (0, 1, "更长的文字", False),
        (0, 2, "更长的文字", False)], top=40, bottom=200)
    for cell in second.data.table_cells:
        cell.bbox.l -= 0 if alignment == "left" else 10 if alignment == "center" else 20
        cell.bbox.r += 20 if alignment == "left" else 10 if alignment == "center" else 0
    projector.text(first)
    text = projector.text(second)
    assert text is not None and "| 甲 | 乙 | 丙 |" in text and "表头见第 1 页" in text


@pytest.mark.parametrize("omitted", [0, 1, 2])
@pytest.mark.parametrize("ambiguous", [False, True])
def test_continuation_restores_only_uniquely_aligned_omitted_columns(omitted: int, ambiguous: bool) -> None:
    """省略空列不能让后续正文错配表头；位置有歧义时不继承，也不猜填原跨页单元格。"""
    pages = {number: SimpleNamespace(size=SimpleNamespace(width=600, height=800)) for number in (1, 2)}
    projector = DocumentTableProjectionV1(SimpleNamespace(pages=pages))
    first = _document_table(1, [(0, 0, "甲", True), (0, 1, "乙", True), (0, 2, "丙", True)],
                            top=600, bottom=760)
    kept = [index for index in range(3) if index != omitted]
    second = _document_table(2, [(0, index, f"续文{original}", False) for index, original in enumerate(kept)],
                             top=40, bottom=200, columns=2)
    for cell, original in zip(second.data.table_cells, kept, strict=True):
        cell.bbox.l, cell.bbox.r = 50 + original * 150, 90 + original * 150
    if ambiguous:
        first.data.table_cells[omitted].bbox = first.data.table_cells[kept[0]].bbox
    projector.text(first)
    text = projector.text(second)
    assert text is not None
    assert ("| 甲 | 乙 | 丙 |" in text) is not ambiguous
    if not ambiguous:
        expected = ["" if index == omitted else f"续文{index}" for index in range(3)]
        assert "| " + " | ".join(expected) + " |" in text
        assert "表头见第 1 页" in text


def test_document_table_row_span_and_literal_markup_keep_complete_groups() -> None:
    item = _document_table(1, [(0, 0, "项目", True), (0, 1, "要求", True), (0, 2, "备注", True),
        (1, 0, "跨行", False), (1, 1, "首行 | <tag>", False), (1, 2, "A\nB", False),
        (2, 1, "第二行", False), (2, 2, "C", False)], top=20, bottom=300)
    item.data.table_cells[3].row_span = 2
    text = DocumentTableProjectionV1(SimpleNamespace(pages={})).text(item)
    assert text is not None
    ranges = table_row_scalar_ranges_v1(text)
    assert ranges == ((0, len(text)),)
    assert "&#124; &lt;tag&gt;" in text and "A<br>B" in text and "第二行" in text


def test_header_only_table_keeps_its_material_and_archive_text(tmp_path: Path) -> None:
    """仅有表头的原表保留标题与合并表头，不增造正文行或减少解析表数。"""
    item = _document_table(1, [(0, 0, "交易 | 条件", True), (1, 0, "品种", True),
        (1, 1, "期限", True)], top=20, bottom=100, columns=2, title="表甲")
    item.label = "table"
    item.data.table_cells[0].col_span = 2
    document = _Document((SimpleNamespace(label="text", text="前言"), item))
    nodes = tuple(worker._iter_docling_nodes(document))
    expected = "表甲\n\n| 交易 &#124; 条件 / 品种 | 交易 &#124; 条件 / 期限 |\n| --- | --- |".encode()
    assert tuple(node.material_kind for node in nodes) == ("prose", "table")
    assert nodes[1].canonical_utf8 == expected
    output, result = _write(tmp_path, nodes)
    assert result["table_count"] == worker._document_kind_counts(document)[0] == 1
    with tarfile.open(output, "r:") as archive:
        source = archive.extractfile("canonical.txt")
        assert source is not None
        with source:
            assert source.read() == "前言\n".encode() + expected


@pytest.mark.parametrize("native", (False, True), ids=("generic-table", "native-xlsx"))
@pytest.mark.parametrize("size", (_MAXIMUM - 1, _MAXIMUM), ids=("below", "exact-limit"))
@pytest.mark.parametrize("unicode_text", (False, True), ids=("ascii", "unicode"))
def test_first_table_remains_one_complete_material_through_archive_and_readback(
    tmp_path: Path, native: bool, size: int, unicode_text: bool,
) -> None:
    output, result = _write(tmp_path, _nodes(tmp_path, size, native=native, unicode_text=unicode_text))
    tables = _readback(tmp_path, output, result, expected_tables=1)
    assert len(tables[0]) == size and not tables[0].startswith(b"\n")


@pytest.mark.parametrize("native", (False, True), ids=("generic-table", "native-xlsx"))
def test_later_table_reserves_exactly_the_writer_separator(tmp_path: Path, native: bool) -> None:
    prefix = (SimpleNamespace(label="text", text="前文"),)
    output, result = _write(tmp_path, _nodes(tmp_path, _MAXIMUM - 1, native=native, prefix=prefix))
    tables = _readback(tmp_path, output, result, expected_tables=1)
    assert len(tables[0]) == _MAXIMUM and tables[0].startswith(b"\n{")


@pytest.mark.parametrize("native", (False, True), ids=("generic-table", "native-xlsx"))
@pytest.mark.parametrize(("size", "after_text"), ((_MAXIMUM + 1, False), (_MAXIMUM, True), (_MAXIMUM + 1, True)))
@pytest.mark.parametrize("unicode_text", (False, True), ids=("ascii", "unicode"))
def test_oversized_table_is_rejected_before_any_fragment_and_candidate_is_removed(
    tmp_path: Path, native: bool, size: int, after_text: bool, unicode_text: bool,
) -> None:
    prefix = (SimpleNamespace(label="text", text="前文"),) if after_text else ()
    nodes = iter(_nodes(tmp_path, size, native=native, prefix=prefix, unicode_text=unicode_text))
    if after_text:
        assert next(nodes).material_kind == "prose"
    with pytest.raises(worker.DocumentParserRuntimeFailure, match="^docling_material_size_limit_exceeded$"):
        next(nodes)
    with pytest.raises(worker.DocumentParserRuntimeFailure, match="^docling_material_size_limit_exceeded$"):
        _write(tmp_path, _nodes(tmp_path, size, native=native, prefix=prefix, unicode_text=unicode_text))
    assert not (tmp_path / "candidate.tar").exists()
    assert not (tmp_path / ".candidate.tar.parts").exists()


@pytest.mark.parametrize("ignored", (
    SimpleNamespace(label="picture"), SimpleNamespace(label="group"), SimpleNamespace(label="text", text=" \n\t"),
))
def test_skipped_items_do_not_consume_the_first_material_budget(tmp_path: Path, ignored: object) -> None:
    output, result = _write(tmp_path, _nodes(tmp_path, _MAXIMUM, native=False, prefix=(ignored,)))
    assert len(_readback(tmp_path, output, result, expected_tables=1)[0]) == _MAXIMUM


def test_two_adjacent_tables_preserve_count_and_full_ranges(tmp_path: Path) -> None:
    first, second = _row(_sized_cell(_MAXIMUM)), _row(_sized_cell(_MAXIMUM - 1))
    document = _Document((_Table(first), _Table(second)))
    assert worker._document_kind_counts(document) == (2, 0)
    nodes = worker._iter_docling_nodes(document)
    output, result = _write(tmp_path, nodes)
    tables = _readback(tmp_path, output, result, expected_tables=2)
    assert tables == [first.encode("utf-8"), b"\n" + second.encode("utf-8")]


def test_table_never_calls_prose_splitter(monkeypatch: pytest.MonkeyPatch) -> None:
    def forbidden(_value: str) -> Iterable[bytes]:
        raise AssertionError("table entered prose splitter")
    monkeypatch.setattr(worker, "_split_utf8_materials", forbidden)
    nodes = tuple(worker._iter_docling_nodes(_Document((_Table("|a|b|"),))))
    assert len(nodes) == 1 and nodes[0].canonical_utf8 == b"|a|b|"


@pytest.mark.parametrize("text", ("x" * (_MAXIMUM + 1), "x" * (_MAXIMUM - 2) + "😀尾"),
                         ids=("ascii", "multibyte"))
def test_prose_keeps_original_utf8_split_and_writer_budget(text: str) -> None:
    nodes = tuple(worker._iter_docling_nodes(_Document((SimpleNamespace(label="text", text=text),))))
    assert len(nodes) == 2
    assert b"".join(node.canonical_utf8 for node in nodes) == text.encode("utf-8")
    assert all(node.material_kind == "prose" and len(node.canonical_utf8) <= _MAXIMUM - 1 for node in nodes)
    assert all(node.canonical_utf8.decode("utf-8") for node in nodes)


def test_multirow_table_at_limit_keeps_one_material_and_all_row_frames(tmp_path: Path) -> None:
    """一个表可有多行组，但不能把材料字节上限解释为任意行内截断或新增原表。"""
    first = _row("DOC-24025", row_ordinal=1)
    remaining = _MAXIMUM - len(first.encode("utf-8")) - 1
    second = _row(
        _sized_cell(remaining, unicode_text=True, row_ordinal=2),
        row_ordinal=2,
    )
    body = first + "\n" + second
    assert len(body.encode("utf-8")) == _MAXIMUM
    output, result = _write(tmp_path, worker._iter_docling_nodes(_Document((_Table(body),))))
    tables = _readback(tmp_path, output, result, expected_tables=1)
    assert tables == [body.encode("utf-8")]
    assert len(table_row_scalar_ranges_v1(body) or ()) == 2


@pytest.mark.parametrize("codepoint", range(32), ids=lambda value: f"u{value:04x}")
def test_canonical_text_preserves_exact_control_code_policy(codepoint: int) -> None:
    """逐一核对 C0 码点在首、中、尾的裁决；裁剪不能掩盖原本应拒绝的控制码。"""

    character = chr(codepoint)
    allowed = {9: "\t", 10: "\n", 13: "\n"}
    for source in (character + "正文", "前" + character + "后", "正文" + character):
        if codepoint not in allowed:
            with pytest.raises(worker.DocumentParserRuntimeFailure, match="^docling_canonical_control_character$"):
                worker._normalize_canonical_text(source)
        else:
            expected = "前" + allowed[codepoint] + "后" if source.startswith("前") else "正文"
            assert worker._normalize_canonical_text(source) == expected


@pytest.mark.parametrize(("source", "expected"), (
    pytest.param(" \t e\u0301\r\n中文\r尾 \t ", "é\n中文\n尾", id="nfc-and-newlines"),
    pytest.param("\r\n\t ", "", id="empty-after-trim"),
    pytest.param("前\x7f\x80\x85\x9f后", "前\x7f\x80\x85\x9f后", id="del-and-c1-unchanged"),
    pytest.param("前\u2028\u2029\u200b\ufeff后", "前\u2028\u2029\u200b\ufeff后", id="unicode-separators-unchanged"),
    pytest.param("😀\U0010ffff", "😀\U0010ffff", id="supplementary-scalars"),
    pytest.param("\u00a0正文\u3000", "正文", id="unicode-trim"),
    pytest.param("前\r\r\n后", "前\n\n后", id="carriage-return-order"),
))
def test_canonical_text_keeps_normalization_order_and_unicode_policy(source: str, expected: str) -> None:
    """仅替换控制码扫描，NFC、CRLF/CR、首尾空白及非 C0 文本语义不得变化。"""

    assert worker._normalize_canonical_text(source) == expected


@pytest.mark.parametrize("label", ("text", "table"))
def test_canonical_text_rejects_late_control_before_yielding_any_material(label: str) -> None:
    """超过一个材料预算的末端控制码仍须先被完整检查，不能先产出合法前缀。"""

    text = "x" * (_MAXIMUM + 1) + "\x1f"
    item = _Table(text) if label == "table" else SimpleNamespace(label=label, text=text)
    nodes = worker._iter_docling_nodes(_Document((item,)))
    with pytest.raises(worker.DocumentParserRuntimeFailure, match="^docling_canonical_control_character$"):
        next(nodes)


@pytest.mark.parametrize("source", ("\ud800", "\udfff", "\ud800\udc00"), ids=("high", "low", "pair"))
def test_canonical_text_keeps_surrogate_failure_at_strict_utf8_boundary(source: str) -> None:
    """代理码点不能被扫描器清洗或拼接放行，仍由原严格 UTF-8 编码边界拒绝。"""

    assert worker._normalize_canonical_text(source) == source
    with pytest.raises(UnicodeEncodeError):
        tuple(worker._iter_docling_nodes(_Document((_Table(source),))))


def test_canonical_text_scans_each_normalized_input_once_without_caching(monkeypatch: pytest.MonkeyPatch) -> None:
    """同文重试与后续坏文本都重新调用真实区间搜索，不用计时阈值掩盖逐字符回归。"""

    original = worker._CANONICAL_CONTROL_CHARACTER_PATTERN
    scanned: list[str] = []

    class ObservedSearch:
        """只记录完整输入；是否匹配仍交由生产正则决定。"""

        def search(self, text: str) -> object:
            scanned.append(text)
            return original.search(text)

    monkeypatch.setattr(worker, "_CANONICAL_CONTROL_CHARACTER_PATTERN", ObservedSearch())
    for _ in range(2):
        assert worker._normalize_canonical_text(" e\u0301\r\n尾 ") == "é\n尾"
    with pytest.raises(worker.DocumentParserRuntimeFailure, match="^docling_canonical_control_character$"):
        worker._normalize_canonical_text(" e\u0301\r\n尾\x1f ")
    assert scanned == [" é\n尾 ", " é\n尾 ", " é\n尾\x1f "]
