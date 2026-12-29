"""解析任务具名候选必须由父进程从真实文件重建，而非采信控制帧。"""

from __future__ import annotations

import errno
import os
import stat
import tarfile
import uuid
from collections.abc import Iterable, Iterator
from dataclasses import replace
from datetime import UTC, datetime
from hashlib import sha256
from pathlib import Path
from typing import cast

import pytest

from agent_contracts.knowledge.embedded_workbook import EmbeddedWorkbookOriginV1
from agent_contracts.knowledge.primitives import canonical_json_bytes_v1, decode_canonical_json_object_v1
from agent_contracts.knowledge.table import TABLE_ROW_SCHEMA_V1, table_row_bytes_v1
from knowledge_base.adapters.document_processing import docling_candidate as docling_candidate_adapter
from knowledge_base.adapters.document_processing.docling_candidate import (
    DoclingCandidateBundleError,
    DoclingCanonicalNodeV1,
    DoclingParserResourceUsageV1,
    PosixDoclingCandidateValidationV1,
    write_docling_candidate_bundle_v1,
)
from knowledge_base.application.import_processing.claim_processor import (
    ImportClaimProcessorIntegrityError,
)
from knowledge_base.application.import_processing.content_safety import (
    CanonicalContentSafetyAnalyzerV1,
)
from knowledge_base.application.import_processing.format_classifier import (
    FileFormatDetectionResultV1,
    FileFormatDetectionStateV1,
)
from knowledge_base.domain.build.build_input import CANONICAL_MATERIAL_MAXIMUM_BYTES_V1
from knowledge_base.domain.execution.storage_capacity import StorageCapacitySnapshotV1, StorageCapacityUnavailable
from knowledge_base.domain.import_processing.imports import (
    ImmutableImportPackageV1,
    ImportMediaTypeV1,
    ImportObjectV1,
)
from knowledge_base.ports.document_processing import (
    DocumentParseCandidateMetadataV1,
    MalwareScanResultV1,
    MalwareScanStageV1,
)
from tests.unit.knowledge_base._storage_capacity_test_support import MutableStorageCapacityV1

_NOW = datetime(2026, 8, 31, 1, 2, 3, tzinfo=UTC)
_SOURCE_DIGEST = "sha256:" + "1" * 64
_PROBE_DIGEST = "sha256:" + "2" * 64
_CONTAINER_DIGEST = "sha256:" + "3" * 64
_PARSER_DIGEST = "sha256:" + "4" * 64
_POLICY_DIGEST = "sha256:" + "5" * 64
_CLASSIFIER_DIGEST = "sha256:" + "6" * 64
_SCANNER_DIGEST = "sha256:" + "7" * 64
_SIGNATURE_DIGEST = "sha256:" + "8" * 64
_BINDING_DIGEST = "sha256:" + "9" * 64
_UUID7_TIMESTAMP = 0x01990A123456


def _uuid7(sequence: int) -> str:
    value = (_UUID7_TIMESTAMP << 80) | (0x7 << 76) | ((sequence & 0xFFF) << 64)
    value |= (0b10 << 62) | sequence
    return str(uuid.UUID(int=value))


def _digest(value: bytes) -> str:
    return f"sha256:{sha256(value).hexdigest()}"


def _item(media_type: ImportMediaTypeV1) -> ImportObjectV1:
    suffix = {
        ImportMediaTypeV1.TEXT_PDF: "pdf",
        ImportMediaTypeV1.DOCX: "docx",
        ImportMediaTypeV1.XLSX: "xlsx",
        ImportMediaTypeV1.PNG: "png",
        ImportMediaTypeV1.JPEG: "jpg",
    }[media_type]
    return ImportObjectV1(
        original_filename=None,
        relative_path=f"documents/source.{suffix}",
        sha256=_SOURCE_DIGEST,
        size_bytes=128,
        media_type=media_type,
        source_object_ref=_uuid7(10),
        source_ref=_uuid7(11),
        source_version_ref=_uuid7(12),
        rights_basis_ref=_uuid7(13),
        classification_ref="public",
        acl_policy_ref=_uuid7(14),
        acl_policy_version=1,
        acl_policy_digest="sha256:" + "a" * 64,
        source_lineage_ref=_uuid7(15),
        citation_source_label="测试来源",
        citation_version_label="2026-08",
        citation_as_of_visibility="business_date",
        business_effective_at=None,
        business_timezone="Asia/Shanghai",
    )


def _package(item: ImportObjectV1) -> ImmutableImportPackageV1:
    return ImmutableImportPackageV1(
        package_ref=_uuid7(1),
        space_ref=_uuid7(2),
        producer_identity_source="workbench",
        producer_ref="test:docling-candidate",
        produced_at="2026-08-31T01:00:00.000000Z",
        manifest_digest="sha256:" + "b" * 64,
        manifest_canonical_bytes=b"{}",
        manifest_digest_input_canonical_bytes=b"{}",
        objects=(item,),
        acl_policies=(),
        total_size_bytes=item.size_bytes,
    )


def _classification(item: ImportObjectV1) -> FileFormatDetectionResultV1:
    return FileFormatDetectionResultV1(
        status=FileFormatDetectionStateV1.ACCEPTED,
        source_byte_digest=item.sha256,
        declared_media_type=item.media_type,
        detected_media_type=item.media_type,
        finding_codes=(),
        probe_inventory_digest=_PROBE_DIGEST,
        container_inventory_digest=(_CONTAINER_DIGEST if item.media_type.is_ooxml else None),
    )


class _FileCandidate:
    """把真实候选 tar 保持为单链接稳定只读 FD。"""

    def __init__(self, *, path: Path, metadata: DocumentParseCandidateMetadataV1) -> None:
        self._descriptor = os.open(path, os.O_RDONLY)
        self._identity = os.fstat(self._descriptor)
        self.metadata = metadata

    @property
    def descriptor(self) -> int:
        self.verify_unchanged()
        return self._descriptor

    @property
    def size_bytes(self) -> int:
        return self._identity.st_size

    def iter_chunks(self, *, chunk_size: int = 1_048_576) -> Iterator[bytes]:
        offset = 0
        while offset < self.size_bytes:
            chunk = os.pread(self._descriptor, min(chunk_size, self.size_bytes - offset), offset)
            if not chunk:
                raise AssertionError("unexpected short read")
            offset += len(chunk)
            yield chunk

    def verify_unchanged(self) -> None:
        current = os.fstat(self._descriptor)
        assert stat.S_ISREG(current.st_mode)
        assert (
            current.st_dev,
            current.st_ino,
            current.st_size,
            current.st_mtime_ns,
            current.st_ctime_ns,
        ) == (
            self._identity.st_dev,
            self._identity.st_ino,
            self._identity.st_size,
            self._identity.st_mtime_ns,
            self._identity.st_ctime_ns,
        )

    def close(self) -> None:
        os.close(self._descriptor)


def _build_candidate(path: Path, media_type: ImportMediaTypeV1, *, embedded: bool = False) -> _FileCandidate:
    item = _item(media_type)
    page_count = int(not media_type.is_ooxml)
    part_count = int(media_type.is_ooxml)
    media_count = int(media_type.is_image)
    nodes = (
        DoclingCanonicalNodeV1(
            material_kind="prose",
            node_path=("document", "paragraph-000001"),
            canonical_utf8="这是第一段安全正文。".encode(),
        ),
        DoclingCanonicalNodeV1(
            material_kind="table" if media_type is ImportMediaTypeV1.XLSX else "prose",
            node_path=("document", "node-000002"),
            canonical_utf8="这是第二段安全正文。".encode(),
        ),
    )
    if media_type.is_image:
        # 两类像素材料走同一父验证入口，JPEG 用部分回执核对失败边界。
        marker = "visual-unit" if media_type is ImportMediaTypeV1.PNG else "visual-partial"
        location = ("document", "image", "1", marker, "1", "ocr", "reader", "2", "a" * 64, "1", "page", "1")
        nodes = (nodes[0], DoclingCanonicalNodeV1("prose", location, b"Visible text"))
    if embedded:
        payload = table_row_bytes_v1({
            "schema": TABLE_ROW_SCHEMA_V1, "source_digest": "sha256:" + "e" * 64,
            "sheet": "预算", "sheet_ordinal": 1, "row_start": 2, "row_end": 2,
            "column_start": 1, "column_end": 1, "headers": [],
            "cells": [["A2", "120", "120", "builtin:0", False, 1, 1]],
        })
        origin = EmbeddedWorkbookOriginV1.from_table(
            payload.decode(), source_part="word/document.xml", relationship_ref="rId4",
            reference_ordinal=12, part="attachments/budget.xlsx",
        )
        nodes = (nodes[0], DoclingCanonicalNodeV1("table", ("document", "embedded-1"), payload, origin))
    result = write_docling_candidate_bundle_v1(
        output_path=path,
        source_object_ref=item.source_object_ref,
        input_digest=item.sha256,
        media_type=media_type,
        probe_inventory_digest=_PROBE_DIGEST,
        container_inventory_digest=(_CONTAINER_DIGEST if media_type.is_ooxml else None),
        parser_identity_digest=_PARSER_DIGEST,
        parser_policy_digest=_POLICY_DIGEST,
        nodes=nodes,
        page_count=page_count,
        part_count=part_count,
        media_count=media_count,
        resource_usage_observer=lambda: DoclingParserResourceUsageV1(
            cpu_time_ms=12,
            elapsed_ms=34,
            peak_rss_bytes=4096,
            peak_temp_bytes=8192,
        ),
    )
    metadata = DocumentParseCandidateMetadataV1(
        source_object_ref=item.source_object_ref,
        input_digest=item.sha256,
        media_type=media_type,
        probe_inventory_digest=_PROBE_DIGEST,
        container_inventory_digest=(_CONTAINER_DIGEST if media_type.is_ooxml else None),
        parser_identity_digest=_PARSER_DIGEST,
        parser_policy_digest=_POLICY_DIGEST,
        # 故障注入替身：将受控运行时值收窄为当前受测边界所需的接口。
        output_digest=cast(str, result["output_digest"]),
        # 故障注入替身：将受控运行时值收窄为当前受测边界所需的接口。
        output_size_bytes=cast(int, result["output_size_bytes"]),
        page_count=page_count,
        part_count=part_count,
        block_count=2,
        table_count=1 if media_type is ImportMediaTypeV1.XLSX or embedded else 0,
        media_count=media_count,
        sheet_count=1 if media_type is ImportMediaTypeV1.XLSX or embedded else 0,
        nonempty_cell_count=1 if media_type is ImportMediaTypeV1.XLSX or embedded else 0,
        relationship_count=int(media_type.is_ooxml),
    )
    return _FileCandidate(path=path, metadata=metadata)


def test_resource_usage_is_observed_after_lazy_nodes_and_archive_payload_write(tmp_path: Path) -> None:
    """度量覆盖惰性遍历与有效载荷归档写入，manifest 只生成一次且不回写。"""

    root = tmp_path / "resource-usage-boundary"
    _prepare_directory(root)
    output_path = root / "candidate.tar"
    events: list[str] = []

    def lazy_nodes() -> Iterator[DoclingCanonicalNodeV1]:
        events.append("node-consumed")
        yield DoclingCanonicalNodeV1(
            material_kind="prose",
            node_path=("document", "paragraph-000001"),
            canonical_utf8="真实资源边界。".encode(),
        )

    def observe_resources() -> DoclingParserResourceUsageV1:
        assert events == ["node-consumed"]
        assert output_path.stat().st_size > 0
        events.append("resource-observed")
        return DoclingParserResourceUsageV1(
            cpu_time_ms=12,
            elapsed_ms=34,
            peak_rss_bytes=4096,
            peak_temp_bytes=output_path.stat().st_size,
        )

    item = _item(ImportMediaTypeV1.TEXT_PDF)
    write_docling_candidate_bundle_v1(
        output_path=output_path,
        source_object_ref=item.source_object_ref,
        input_digest=item.sha256,
        media_type=item.media_type,
        probe_inventory_digest=_PROBE_DIGEST,
        container_inventory_digest=None,
        parser_identity_digest=_PARSER_DIGEST,
        parser_policy_digest=_POLICY_DIGEST,
        nodes=lazy_nodes(),
        page_count=1,
        part_count=0,
        media_count=0,
        resource_usage_observer=observe_resources,
    )

    assert events == ["node-consumed", "resource-observed"]
    with tarfile.open(output_path, mode="r:") as archive:
        assert archive.getnames() == [
            "canonical.txt",
            "structure.json",
            "locator-map.json",
            "manifest.json",
        ]
        manifest_stream = archive.extractfile("manifest.json")
        assert manifest_stream is not None
        manifest = decode_canonical_json_object_v1(manifest_stream.read(), field_name="manifest")
    unsigned_manifest = dict(manifest)
    manifest_digest = unsigned_manifest.pop("manifest_digest")
    assert manifest_digest == _digest(canonical_json_bytes_v1(unsigned_manifest))
    # 故障注入替身：将受控运行时值收窄为当前受测边界所需的接口。
    usage = cast(dict[str, object], cast(dict[str, object], manifest["parse_completeness_candidate"])["resource_usage"])
    # 故障注入替身：将受控运行时值收窄为当前受测边界所需的接口。
    assert cast(int, usage["peak_temp_bytes"]) > 0


def test_cpu_time_limit_is_shared_by_candidate_writer_and_parent_validator() -> None:
    """2 CPU × 600 秒边界可接受，多 1ms 时写端和父端都拒绝。"""

    boundary = DoclingParserResourceUsageV1(
        cpu_time_ms=1_200_000,
        elapsed_ms=600_000,
        peak_rss_bytes=8_589_934_592,
        peak_temp_bytes=2_147_483_648,
    ).as_mapping(output_bytes=128)
    docling_candidate_adapter._require_resource_usage(boundary, canonical_size=128)  # noqa: SLF001

    with pytest.raises(DoclingCandidateBundleError, match="docling_resource_limit_exceeded"):
        DoclingParserResourceUsageV1(
            cpu_time_ms=1_200_001,
            elapsed_ms=600_000,
            peak_rss_bytes=8_589_934_592,
            peak_temp_bytes=2_147_483_648,
        ).as_mapping(output_bytes=128)
    with pytest.raises(DoclingCandidateBundleError, match="docling_resource_usage_invalid"):
        docling_candidate_adapter._require_resource_usage(  # noqa: SLF001
            {**boundary, "cpu_time_ms": 1_200_001},
            canonical_size=128,
        )


def _prepare_directory(path: Path) -> None:
    path.mkdir(mode=0o700)
    os.chmod(path, 0o700)


@pytest.mark.skipif(os.name != "posix", reason="父验证需要 POSIX 稳定文件描述符")
@pytest.mark.parametrize("media_type,embedded", [
    *((media_type, False) for media_type in ImportMediaTypeV1), (ImportMediaTypeV1.DOCX, True),
])
def test_parent_rebuilds_complete_envelopes_from_real_named_bundle(
    tmp_path: Path,
    media_type: ImportMediaTypeV1,
    embedded: bool,
) -> None:
    """验证父进程从真实具名候选包重建完整材料结果对象。"""
    root = tmp_path / media_type.value
    _prepare_directory(root)
    work = root / "work"
    _prepare_directory(work)
    candidate = _build_candidate(root / "candidate.tar", media_type, embedded=embedded)
    item = _item(media_type)
    refs = iter(range(100, 200))
    validator = PosixDoclingCandidateValidationV1(
        storage_capacity=MutableStorageCapacityV1(),
        work_directory=work,
        classifier_identity_digest=_CLASSIFIER_DIGEST,
        identity_ref_factory=lambda: _uuid7(next(refs)),
    )
    try:
        with validator.open_validation(
            package=_package(item),
            item=item,
            classification=_classification(item),
            candidate=candidate,
            classified_at=_NOW,
        ) as session:
            safety = CanonicalContentSafetyAnalyzerV1().inspect(session.iter_safety_segments())
            scan = MalwareScanResultV1(
                stage=MalwareScanStageV1.CANONICAL,
                input_digest=session.canonical_text.digest,
                input_size_bytes=session.canonical_text.size_bytes,
                scanner_identity_digest=_SCANNER_DIGEST,
                malware_signature_operation_identity_digest="sha256:" + "a" * 64,
                signature_inventory_digest=_SIGNATURE_DIGEST,
                scanner_binding_record_digest=_BINDING_DIGEST,
                single_postgresql_observed_at=_NOW,
            )
            result = session.finalize(canonical_scan=scan, safety=safety, completed_at=_NOW)
            canonical = decode_canonical_json_object_v1(
                result.canonical_document_result_full_canonical_bytes,
                field_name="canonical",
            )
            assert canonical["canonical_text_digest"] == session.canonical_text.digest
            assert canonical["canonical_text_bytes"] == session.canonical_text.size_bytes
            assert len(result.materials) == 2
            if media_type.is_image:
                coverage = decode_canonical_json_object_v1(result.document_parse_result_full_canonical_bytes,
                                                           field_name="parse")
                assert coverage["ocr_status"] == (
                    "host_recognized" if media_type is ImportMediaTypeV1.PNG else "host_partial"
                )
                assert coverage["degradation_codes"] == (
                    [] if media_type is ImportMediaTypeV1.PNG else ["images_not_interpreted"]
                )
            if embedded:
                embedded_material = decode_canonical_json_object_v1(
                    result.materials[1].material_full_canonical_bytes, field_name="embedded material",
                )
                assert embedded_material["source_version_ref"] == item.source_version_ref
                assert embedded_material["acl_policy_ref"] == item.acl_policy_ref
                locator = embedded_material["parent_locator"]
                assert isinstance(locator, dict)
                origin = EmbeddedWorkbookOriginV1.from_object(locator["embedded_workbook"])
                assert (origin.part, origin.sheet, origin.row_start) == ("attachments/budget.xlsx", "预算", 2)
            reconstructed = b""
            for material in result.materials:
                with material.canonical_content.open_reader() as reader:
                    reconstructed += b"".join(reader.iter_chunks())
            with session.canonical_text.open_reader() as reader:
                assert reconstructed == b"".join(reader.iter_chunks())
    finally:
        candidate.close()
    assert tuple(work.iterdir()) == ()


@pytest.mark.skipif(os.name != "posix", reason="父验证需要 POSIX 稳定文件描述符")
@pytest.mark.parametrize("blocked_observation", [1, 2, 5], ids=["directory", "member", "material"])
def test_parent_capacity_drop_blocks_new_candidate_files_and_cleans_owned_work(
    tmp_path: Path,
    blocked_observation: int,
) -> None:
    """候选目录、成员和材料新建前分别跌档，已创建的本次验证文件仍完整清理。"""

    work = tmp_path / "work"
    _prepare_directory(work)
    candidate = _build_candidate(tmp_path / "candidate.tar", ImportMediaTypeV1.TEXT_PDF)
    item = _item(ImportMediaTypeV1.TEXT_PDF)
    refs = iter(range(200, 300))

    class FallingCapacity:
        """按边界调用次数模拟真实解析返回后的容量下降。"""

        def __init__(self) -> None:
            self.calls = 0

        def observe_capacity(self) -> StorageCapacitySnapshotV1:
            self.calls += 1
            return (
                StorageCapacitySnapshotV1(None, None)
                if self.calls >= blocked_observation
                else MutableStorageCapacityV1().snapshot
            )

    capacity = FallingCapacity()
    validator = PosixDoclingCandidateValidationV1(
        storage_capacity=capacity,
        work_directory=work,
        classifier_identity_digest=_CLASSIFIER_DIGEST,
        identity_ref_factory=lambda: _uuid7(next(refs)),
    )
    try:
        with (
            pytest.raises(StorageCapacityUnavailable),
            validator.open_validation(
                package=_package(item),
                item=item,
                classification=_classification(item),
                candidate=candidate,
                classified_at=_NOW,
            ),
        ):
            pytest.fail("低容量不得完成父验证持久写")
    finally:
        candidate.close()
    assert capacity.calls == blocked_observation
    assert tuple(work.iterdir()) == ()


@pytest.mark.skipif(os.name != "posix", reason="父验证需要 POSIX 稳定文件描述符")
@pytest.mark.parametrize(("mutation", "expected_code"), (
    ("byte-tamper", "docling_member_inventory_mismatch"),
    ("invalid-utf8", "docling_canonical_text_utf8_invalid"),
    ("truncated-utf8", "docling_canonical_text_utf8_invalid"),
    ("array-material-kind", "docling_node_locator_mismatch"),
    ("object-material-kind", "docling_node_locator_mismatch"),
    ("boolean-node-ordinal", "docling_node_locator_mismatch"),
    ("boolean-locator-ordinal", "docling_node_locator_mismatch"),
    ("boolean-locator-range", "docling_node_locator_mismatch"),
    ("boolean-embedded-ordinal", "docling_node_locator_mismatch"),
    ("decomposed-node-path", "docling_node_path_invalid"),
    ("control-node-path", "docling_node_path_invalid"),
))
def test_parent_rejects_invalid_bundle_members_and_closes_canonical_file(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    mutation: str,
    expected_code: str,
) -> None:
    """父验证拒绝无效成员正文、结构与定位，并关闭正文 FD、清除本次验证目录。"""
    root = tmp_path / "tamper"
    _prepare_directory(root)
    work = root / "work"
    _prepare_directory(work)
    path = root / "candidate.tar"
    write_nodes = docling_candidate_adapter._write_canonical_nodes

    def mutate_structure(
        path: Path, nodes: Iterable[DoclingCanonicalNodeV1],
    ) -> tuple[list[dict[str, object]], list[dict[str, object]], list[dict[str, object]], tuple[str, int]]:
        """只替换结构或定位字段，真实写入器继续生成成员、清单及输出摘要。"""
        result = write_nodes(path, nodes)
        _, structure_nodes, locators, _ = result
        if mutation == "array-material-kind":
            structure_nodes[0]["material_kind"] = []
        elif mutation == "object-material-kind":
            structure_nodes[0]["material_kind"] = {}
        elif mutation == "boolean-node-ordinal":
            structure_nodes[0]["node_ordinal"] = True
        elif mutation == "boolean-locator-ordinal":
            locators[0]["node_ordinal"] = True
        elif mutation == "boolean-locator-range":
            byte_range = locators[0]["byte_range"]
            assert isinstance(byte_range, dict)
            locators[0]["byte_range"] = {**byte_range, "start_byte": False}
        elif mutation == "boolean-embedded-ordinal":
            origin = locators[1]["embedded_workbook"]
            assert isinstance(origin, dict)
            locators[1]["embedded_workbook"] = {**origin, "sheet_ordinal": True}
        elif mutation in {"decomposed-node-path", "control-node-path"}:
            node_path = ["document", "Cafe\u0301" if mutation == "decomposed-node-path" else "x\x80y"]
            structure_nodes[0]["node_path"] = node_path
            locators[0]["node_path"] = node_path
        return result

    embedded = mutation == "boolean-embedded-ordinal"
    media_type = ImportMediaTypeV1.DOCX if embedded else ImportMediaTypeV1.TEXT_PDF
    with monkeypatch.context() as writer_patch:
        writer_patch.setattr(docling_candidate_adapter, "_write_canonical_nodes", mutate_structure)
        original = _build_candidate(path, media_type, embedded=embedded)
    metadata = original.metadata
    original.close()
    if mutation in {"byte-tamper", "invalid-utf8", "truncated-utf8"}:
        with tarfile.open(path, mode="r:") as archive:
            member = archive.getmember("canonical.txt")
        with path.open("r+b") as stream:
            stream.seek(member.offset_data)
            current = stream.read(1)
            assert current
            stream.seek(member.offset_data)
            if mutation == "byte-tamper":
                stream.write(bytes([current[0] ^ 0x01]))
            elif mutation == "invalid-utf8":
                stream.write(b"\xff")
            else:
                stream.write(b"x" * (member.size - 1) + b"\xe4")
            stream.flush()
            os.fsync(stream.fileno())
    payload = path.read_bytes()
    forged = replace(
        metadata,
        output_digest=_digest(payload),
        output_size_bytes=len(payload),
    )
    candidate = _FileCandidate(path=path, metadata=forged)
    item = _item(media_type)
    canonical_path = work / f"parse-{item.source_object_ref}" / "canonical.txt"
    created_descriptors: list[int] = []
    create_new = docling_candidate_adapter._open_create_new

    def record_created(path: Path) -> int:
        descriptor = create_new(path)
        if path == canonical_path:
            created_descriptors.append(descriptor)
        return descriptor

    monkeypatch.setattr(docling_candidate_adapter, "_open_create_new", record_created)
    refs = iter(range(200, 300))
    validator = PosixDoclingCandidateValidationV1(
        storage_capacity=MutableStorageCapacityV1(),
        work_directory=work,
        classifier_identity_digest=_CLASSIFIER_DIGEST,
        identity_ref_factory=lambda: _uuid7(next(refs)),
    )
    try:
        with (
            pytest.raises(ImportClaimProcessorIntegrityError) as failure,
            validator.open_validation(
                package=_package(item),
                item=item,
                classification=_classification(item),
                candidate=candidate,
                classified_at=_NOW,
            ),
        ):
            pytest.fail("无效归档不得产生验证会话")
    finally:
        candidate.close()
    cause = failure.value.__cause__
    assert isinstance(cause, DoclingCandidateBundleError)
    assert str(cause) == expected_code
    assert tuple(work.iterdir()) == ()
    assert len(created_descriptors) == 1
    with pytest.raises(OSError) as closed:
        os.fstat(created_descriptors[0])
    assert closed.value.errno == errno.EBADF


def test_worker_rejects_material_over_eight_mib_before_output(tmp_path: Path) -> None:
    """验证工作进程在产生输出前拒绝超过八 MiB 的单项材料。"""
    root = tmp_path / "oversize"
    _prepare_directory(root)
    with pytest.raises(DoclingCandidateBundleError, match="docling_material_size_limit_exceeded"):
        DoclingCanonicalNodeV1(
            material_kind="prose",
            node_path=("document", "oversize"),
            canonical_utf8=b"x" * (CANONICAL_MATERIAL_MAXIMUM_BYTES_V1 + 1),
        )
    assert not (root / "candidate.tar").exists()
