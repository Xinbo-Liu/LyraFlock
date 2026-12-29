"""原表节点、真实候选归档及材料回读共同保持完整结构，失败不发布部分结果。"""

from __future__ import annotations

import tarfile
import time
from collections.abc import Callable, Iterable, Iterator, Mapping
from functools import lru_cache
from hashlib import sha256
from pathlib import Path
from types import SimpleNamespace

import pytest

from agent_contracts.knowledge.primitives import decode_canonical_json_object_v1
from agent_contracts.knowledge.table import table_row_bytes_v1, table_row_scalar_ranges_v1
from knowledge_base.adapters.document_processing import docling_candidate as candidate
from knowledge_base.domain.build.build_input import CANONICAL_MATERIAL_MAXIMUM_BYTES_V1
from knowledge_base.domain.import_processing.imports import ImportMediaTypeV1
from knowledge_base.domain.query.rules import material_identifier_aliases_v1
from knowledge_base.workers import document_parser_once as worker

_MATERIAL_REF = "01940000-0000-7000-8000-000000000001"
_DIGEST = "sha256:" + "a" * 64
_REAL_MAXIMUM = CANONICAL_MATERIAL_MAXIMUM_BYTES_V1
_MAXIMUM = 64 * 1024


@pytest.fixture(autouse=True)
def _scaled_material_limit(monkeypatch: pytest.MonkeyPatch) -> None:
    """完整控制流使用缩放预算；生产常量本身仍固定为 8 MiB。"""

    assert _REAL_MAXIMUM == 8_388_608
    monkeypatch.setattr(worker, "CANONICAL_MATERIAL_MAXIMUM_BYTES_V1", _MAXIMUM)


class _Document:
    """仅提供 Docling 的遍历结果；节点处理、写入和回读均执行产品实现。"""

    def __init__(self, items: Iterable[object]) -> None:
        self.items = tuple(items)

    def iterate_items(self) -> Iterator[tuple[object, int]]:
        yield from ((item, 0) for item in self.items)


class _Table:
    """非 XLSX 表格提供已有的唯一 Markdown 导出接口。"""

    label = "table"

    def __init__(self, text: str) -> None:
        self.text = text

    def export_to_markdown(self, *, doc: object) -> str:
        assert isinstance(doc, _Document)
        return self.text


def test_table_export_failure_does_not_repeat_the_export() -> None:
    """表格导出内部的类型错误保留原失败，不再以另一种参数形式执行相同导出。"""
    class FailingTable:
        label = "table"
        calls = 0

        def export_to_markdown(self, doc: object) -> str:
            assert doc is document
            self.calls += 1
            raise TypeError("table export failed")

    table = FailingTable()
    document = _Document([table])
    with pytest.raises(TypeError, match="^table export failed$"):
        tuple(worker._iter_docling_nodes(document))
    assert table.calls == 1


def test_pdf_locator_requires_a_single_page_in_the_original_document() -> None:
    """多处来源必须在同一物理页；跨页、缺页和未知来源仍保留正确的规范节点。"""
    document = SimpleNamespace(
        pages={1: object(), 2: object(), 3: object()},
        iterate_items=lambda: (
            (SimpleNamespace(label="text", text="原文", prov=[SimpleNamespace(page_no=page) for page in pages]), 0)
            for pages in ((3, 3), (1, 2), (4,), (), (True,))
        ),
    )
    nodes = tuple(worker._iter_docling_nodes(document, media_type=ImportMediaTypeV1.TEXT_PDF))
    assert nodes[0].node_path == ("document", "pdf-page", "3", "text-000001")
    assert all(node.node_path == ("document", f"text-{index:06d}") for index, node in enumerate(nodes[1:], 2))


@lru_cache(maxsize=4)
def _canonical_table(size: int) -> str:
    """产生精确字节边界的规范行组；这是结构测试输入，不声称是 Excel 单格容量验收。"""
    value: dict[str, object] = {
        "schema": "kb.xlsx-row/1",
        "source_digest": _DIGEST,
        "sheet": "材料",
        "sheet_ordinal": 1,
        "row_start": 1,
        "row_end": 1,
        "column_start": 1,
        "column_end": 1,
        "headers": [],
        "cells": [["A1", "手册 DOC-24025 ", None, "builtin:0", False, 1, 1]],
    }
    initial = table_row_bytes_v1(value)
    cells = value["cells"]
    assert isinstance(cells, list)
    cells[0][1] += "x" * (size - len(initial))
    result = table_row_bytes_v1(value)
    assert len(result) == size
    return result.decode("utf-8")


def _write(
    path: Path,
    nodes: Iterable[candidate.DoclingCanonicalNodeV1],
    observer: Callable[[], candidate.DoclingParserResourceUsageV1] | None = None,
    *,
    media_count: int = 0,
) -> Mapping[str, object]:
    """调用真实候选写入器，不替换分隔符、计数、资源限制或规范编码器。"""
    return candidate.write_docling_candidate_bundle_v1(
        output_path=path,
        source_object_ref=_MATERIAL_REF,
        input_digest=_DIGEST,
        media_type=ImportMediaTypeV1.DOCX,
        probe_inventory_digest=_DIGEST,
        container_inventory_digest=_DIGEST,
        parser_identity_digest=_DIGEST,
        parser_policy_digest=_DIGEST,
        nodes=nodes,
        page_count=0,
        part_count=1,
        media_count=media_count,
        resource_usage_observer=(
            observer if observer is not None else lambda: candidate.DoclingParserResourceUsageV1(1, 1, 1024, 1024)
        ),
    )


def _readback(path: Path, directory: Path) -> tuple[bytes, list[dict[str, object]], dict[str, object]]:
    """真实 tar 回读，核三个成员摘要、目录范围及表计数，再返回按目录重建的材料。"""
    with tarfile.open(path, "r:") as archive:
        names = archive.getnames()
        assert names == ["canonical.txt", "structure.json", "locator-map.json", "manifest.json"]
        contents: dict[str, bytes] = {}
        for member in archive.getmembers():
            stream = archive.extractfile(member)
            assert stream is not None
            contents[member.name] = stream.read()
    manifest = dict(decode_canonical_json_object_v1(contents["manifest.json"], field_name="manifest"))
    inventory = manifest.get("member_inventory")
    assert isinstance(inventory, list)
    for member in inventory:
        assert isinstance(member, Mapping)
        name = member.get("name")
        size_bytes = member.get("size_bytes")
        digest = member.get("digest")
        assert isinstance(name, str) and isinstance(size_bytes, int) and isinstance(digest, str)
        data = contents[name]
        assert size_bytes == len(data)
        assert digest == "sha256:" + sha256(data).hexdigest()
    canonical = contents["canonical.txt"]
    canonical_path = directory / "roundtrip.txt"
    canonical_path.write_bytes(canonical)
    counts, rows = candidate._validate_structure_and_locators(
        structure=decode_canonical_json_object_v1(contents["structure.json"], field_name="structure"),
        locator_map=decode_canonical_json_object_v1(contents["locator-map.json"], field_name="locators"),
        canonical_path=canonical_path,
        canonical_size=len(canonical),
    )
    assert list(rows) == manifest["material_candidates"]
    completeness = manifest.get("parse_completeness_candidate")
    assert isinstance(completeness, Mapping)
    assert counts == {key: completeness[key] for key in counts}
    return canonical, [dict(row) for row in rows], manifest


@pytest.mark.parametrize("images", [0, 2])
def test_image_limit_does_not_discard_complete_text(tmp_path: Path, images: int) -> None:
    from agent_contracts.knowledge.primitives import KnowledgeContractError
    from knowledge_base.domain.import_processing.document_parser import validate_text_parse_completeness_v1

    document = _Document([SimpleNamespace(label="text", text="完整部署文字。")])
    _write(tmp_path / "candidate.tar", worker._iter_docling_nodes(document), media_count=images)
    body, rows, manifest = _readback(tmp_path / "candidate.tar", tmp_path)
    assert body.decode() == "完整部署文字。" and len(rows) == 1
    completeness = manifest["parse_completeness_candidate"]
    assert isinstance(completeness, Mapping)
    validate_text_parse_completeness_v1(completeness)
    assert completeness["locator_reconstruction_count"] == 0
    for invalid_count in (False, 0.0):
        with pytest.raises(KnowledgeContractError, match="^document_parse_text_completeness_invalid$"):
            validate_text_parse_completeness_v1(dict(completeness) | {"locator_reconstruction_count": invalid_count})
    assert completeness["status"] == ("complete_with_known_limitations" if images else "complete")
    media = completeness["media_counts"]
    assert isinstance(media, Mapping)
    assert media["observed"] == media["skipped"] == images and media["parsed"] == 0
    assert completeness["degradation_codes"] == (["images_not_interpreted"] if images else [])
    invalid = dict(completeness) | {"media_counts": dict(media) | {"parsed": images, "skipped": 0}}
    if images:
        with pytest.raises(KnowledgeContractError):
            validate_text_parse_completeness_v1(invalid)


@pytest.mark.parametrize("delta", (-1, 0))
def test_first_table_remains_one_complete_material_at_actual_byte_limit(tmp_path: Path, delta: int) -> None:
    """达到缩放预算的原表保持整体，普通正文保留分隔符的策略不能把它拆成两个表。"""
    text = _canonical_table(_MAXIMUM + delta)
    nodes = tuple(worker._iter_docling_nodes(_Document([_Table(text)])))
    assert len(nodes) == 1
    assert nodes[0].material_kind == "table"
    assert nodes[0].canonical_utf8 == text.encode("utf-8")
    result = _write(tmp_path / "candidate.tar", iter(nodes))
    assert result["table_count"] == 1 and result["block_count"] == 1
    canonical, rows, _manifest = _readback(tmp_path / "candidate.tar", tmp_path)
    assert canonical == nodes[0].canonical_utf8
    assert len(rows) == 1
    assert table_row_scalar_ranges_v1(canonical.decode("utf-8")) == ((0, len(text)),)
    assert [
        row["normalized_value"]
        for row in material_identifier_aliases_v1(material_ref=_MATERIAL_REF, text=canonical.decode("utf-8"))
    ] == ["DOC-24025"]


def test_later_table_counts_separator_inside_unchanged_material_limit(tmp_path: Path) -> None:
    """正文后的完整原表包含唯一前缀 LF，原范围完整覆盖且没有增表或丢字节。"""
    text = _canonical_table(_MAXIMUM - 1)
    document = _Document([SimpleNamespace(label="text", text="前言"), _Table(text)])
    result = _write(tmp_path / "candidate.tar", worker._iter_docling_nodes(document))
    assert result["table_count"] == 1 and result["block_count"] == 2
    canonical, rows, _manifest = _readback(tmp_path / "candidate.tar", tmp_path)
    assert canonical == "前言\n".encode() + text.encode("utf-8")
    span = rows[-1]["byte_range"]
    assert isinstance(span, Mapping)
    start_byte = span.get("start_byte")
    end_byte_exclusive = span.get("end_byte_exclusive")
    assert isinstance(start_byte, int) and isinstance(end_byte_exclusive, int)
    body = canonical[start_byte:end_byte_exclusive]
    assert len(body) == _MAXIMUM
    assert body == b"\n" + text.encode("utf-8")
    assert table_row_scalar_ranges_v1(body.decode("utf-8")) == ((0, len(text) + 1),)


def test_later_exact_limit_table_fails_whole_candidate_and_allows_clean_retry(tmp_path: Path) -> None:
    """分隔符导致超限时整体拒绝，不拆表、裁剪、删除原输入或残留成功候选。"""
    path = tmp_path / "candidate.tar"
    source = tmp_path / "input.docx"
    source.write_bytes(b"original input")
    text = _canonical_table(_MAXIMUM)
    document = _Document([SimpleNamespace(label="text", text="前言"), _Table(text)])
    with pytest.raises(worker.DocumentParserRuntimeFailure, match="^docling_material_size_limit_exceeded$"):
        _write(path, worker._iter_docling_nodes(document))
    assert not path.exists() and not (tmp_path / ".candidate.tar.parts").exists()
    assert source.read_bytes() == b"original input"
    smaller = _canonical_table(_MAXIMUM - 1)
    result = _write(path, worker._iter_docling_nodes(_Document([_Table(smaller)])))
    assert result["table_count"] == 1


@pytest.mark.parametrize("prefix", (False, True))
def test_oversized_rendered_table_is_rejected_before_returning_any_table_fragment(tmp_path: Path, prefix: bool) -> None:
    """所有表格类型使用同一结构原子约束，不只保护带 XLSX provenance 的路径。"""
    text = "T" * (_MAXIMUM + 1)
    items = ([SimpleNamespace(label="text", text="前言")] if prefix else []) + [_Table(text)]
    with pytest.raises(worker.DocumentParserRuntimeFailure, match="^docling_material_size_limit_exceeded$"):
        _write(tmp_path / "candidate.tar", worker._iter_docling_nodes(_Document(items)))
    assert not (tmp_path / "candidate.tar").exists()
    assert not (tmp_path / ".candidate.tar.parts").exists()


@pytest.mark.parametrize("scalar", ("中", "😀"))
def test_prose_still_uses_utf8_safe_chunks_instead_of_table_atomicity(scalar: str) -> None:
    """不通过禁止所有分块修复表格；普通长正文保持原 UTF-8 分段及完整串接。"""
    text = scalar * (_MAXIMUM // len(scalar.encode("utf-8")) + 1)
    nodes = tuple(worker._iter_docling_nodes(_Document([SimpleNamespace(label="text", text=text)])))
    assert len(nodes) == 2 and all(node.material_kind == "prose" for node in nodes)
    assert b"".join(node.canonical_utf8 for node in nodes) == text.encode("utf-8")
    assert all(0 < len(node.canonical_utf8) <= _MAXIMUM - 1 for node in nodes)
    for node in nodes:
        node.canonical_utf8.decode("utf-8", errors="strict")


def test_skipped_nodes_do_not_consume_material_ordinal_or_separator(tmp_path: Path) -> None:
    """图像和无正文分组不产生材料，后续首表仍使用首节点字节边界。"""
    text = _canonical_table(_MAXIMUM)
    document = _Document([SimpleNamespace(label="picture"), SimpleNamespace(label="group"), _Table(text)])
    result = _write(tmp_path / "candidate.tar", worker._iter_docling_nodes(document))
    assert result["table_count"] == result["block_count"] == 1
    canonical, rows, _manifest = _readback(tmp_path / "candidate.tar", tmp_path)
    assert canonical == text.encode("utf-8") and rows[0]["node_ordinal"] == 1


def _native_workbook(work: Path, size: int) -> tuple[Path, _Document]:
    """用 512 个小于 32767 字符的真实单元格构造边界表，避免靠超大单格制造集成案例。"""
    from xml.sax.saxutils import escape

    from agent_contracts.runtime.spreadsheet_coordinates import xlsx_column_name_v1

    texts = ["手册 DOC-24025"] + ["v"] * 511
    column_names = [xlsx_column_name_v1(index + 1) for index in range(len(texts))]
    assert all(name is not None for name in column_names)
    addresses = [f"{name}1" for name in column_names]

    def row_bytes() -> bytes:
        return table_row_bytes_v1(
            {
                "schema": "kb.xlsx-row/1",
                "source_digest": _DIGEST,
                "sheet": "Data",
                "sheet_ordinal": 1,
                "row_start": 1,
                "row_end": 1,
                "column_start": 1,
                "column_end": len(texts),
                "headers": [],
                "cells": [
                    [address, text, None, "builtin:0", False, 1, 1]
                    for address, text in zip(addresses, texts, strict=True)
                ],
            }
        )

    remaining = size - len(row_bytes())
    for index in range(len(texts)):
        amount = min(remaining, 32767 - len(texts[index]))
        # 包含真正多字节正文，再用 ASCII 填充不足三个字节的尾部。
        texts[index] += "中" * (amount // 3) + "x" * (amount % 3)
        remaining -= amount
    assert remaining == 0 and len(row_bytes()) == size
    assert all(len(text) <= 32767 for text in texts)
    from tests.unit.knowledge_base.import_processing._xlsx_test_support import write_xlsx_fixture_v1

    source = work / "input.xlsx"
    xml_cells = "".join(
        f'<c r="{address}" t="inlineStr"><is><t>{escape(text)}</t></is></c>'
        for address, text in zip(addresses, texts, strict=True)
    )
    write_xlsx_fixture_v1(source, (("Data", f'<row r="1">{xml_cells}</row>'),))
    cells = [
        SimpleNamespace(
            start_row_offset_idx=0, start_col_offset_idx=index, row_span=1, col_span=1, text=text, column_header=False
        )
        for index, text in enumerate(texts)
    ]
    table = SimpleNamespace(
        label="table",
        data=SimpleNamespace(table_cells=cells),
        prov=[
            SimpleNamespace(page_no=1, bbox=SimpleNamespace(l=0, t=0, coord_origin=SimpleNamespace(value="TOPLEFT")))
        ],
    )
    return source, _Document([table])


def _arguments(source: Path) -> dict[str, object]:
    """冻结协议参数，源码大小上限不为测试改小；源摘要来自刚创建的真实原件。"""
    return {
        "archive_maximum_expanded_bytes": 1_073_741_824,
        "archive_maximum_expansion_ratio": 100,
        "archive_maximum_members": 10_000,
        "canonical_output_maximum_bytes": 524_288_000,
        "file_timeout_seconds": 600,
        "ocr_enabled": False,
        "pdf_maximum_pages": 2_000,
        "plugins_enabled": False,
        "runtime_download_enabled": False,
        "xlsx_maximum_nonempty_cells": 1_000_000,
        "xlsx_maximum_sheets": 200,
        "input_digest": "sha256:" + sha256(source.read_bytes()).hexdigest(),
        "input_size_bytes": source.stat().st_size,
        "source_object_ref": _MATERIAL_REF,
        "parser_identity_digest": _DIGEST,
        "parser_policy_digest": _DIGEST,
        "probe_inventory_digest": _DIGEST,
        "container_inventory_digest": _DIGEST,
        "media_type": "xlsx",
    }


@pytest.mark.skipif(not hasattr(time, "CLOCK_BOOTTIME"), reason="完整解析运行入口使用 Linux boot-time 时钟")
@pytest.mark.parametrize(("delta", "prefix"), ((-1, False), (0, False), (-1, True), (0, True), (1, False)))
def test_xlsx_run_docling_preserves_table_or_rejects_whole_candidate(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    delta: int,
    prefix: bool,
) -> None:
    """仅转换器输出使用替身；真实工作表读取、完整编排、归档、资源采样及目录回读全部执行。"""
    work = tmp_path / "work"
    work.mkdir(mode=0o700)
    source, document = _native_workbook(work, _MAXIMUM + delta)
    if prefix:
        document = _Document([SimpleNamespace(label="text", text="前言"), *document.items])
    arguments = _arguments(source)
    original_digest = arguments["input_digest"]
    monkeypatch.setattr(worker, "_WORK_ROOT", work)
    conversion_calls: list[Path] = []

    def convert(*, input_path: Path, media_type: ImportMediaTypeV1, **_context: object) -> object:
        assert input_path == source and media_type is ImportMediaTypeV1.XLSX
        conversion_calls.append(input_path)
        return SimpleNamespace(document=document, status=SimpleNamespace(name="SUCCESS"))

    monkeypatch.setattr(worker, "_convert_with_docling", convert)
    output = work / "candidate.tar"
    deadline = time.clock_gettime_ns(time.CLOCK_BOOTTIME) + 120_000_000_000
    if delta + int(prefix) > 0:
        with pytest.raises(worker.DocumentParserRuntimeFailure) as caught:
            worker._run_docling(input_path=source, output_path=output, arguments=arguments, deadline_ns=deadline)
        # 原表与前置分隔符合并预算在节点产生前拒绝，固定失败码不再延迟到归档层。
        assert caught.value.failure_code == "docling_material_size_limit_exceeded"
        assert list(work.iterdir()) == [source]
    else:
        result = worker._run_docling(input_path=source, output_path=output, arguments=arguments, deadline_ns=deadline)
        assert result["state"] == "candidate_ready" and result["table_count"] == 1
        assert result["block_count"] == 1 + int(prefix)
        assert result["nonempty_cell_count"] == 512 and result["sheet_count"] == 1
        assert result["output_digest"] == "sha256:" + sha256(output.read_bytes()).hexdigest()
        canonical, rows, _manifest = _readback(output, tmp_path)
        span = rows[-1]["byte_range"]
        assert isinstance(span, Mapping)
        start_byte = span.get("start_byte")
        end_byte_exclusive = span.get("end_byte_exclusive")
        assert type(start_byte) is int and type(end_byte_exclusive) is int
        body = canonical[start_byte:end_byte_exclusive]
        assert len(body) == _MAXIMUM + delta + int(prefix)
        decoded = body.decode("utf-8")
        assert table_row_scalar_ranges_v1(decoded) == ((0, len(decoded)),)
        row = decode_canonical_json_object_v1(body.lstrip(b"\n"), field_name="source row")
        cells = row.get("cells")
        assert isinstance(cells, list)
        assert row["source_digest"] == original_digest and len(cells) == 512
        assert not (work / ".candidate.tar.parts").exists()
    assert conversion_calls == [source]
    assert "sha256:" + sha256(source.read_bytes()).hexdigest() == original_digest
