"""资料包具体处理器必须完成真实边界复核后才允许提交目录。"""

from __future__ import annotations

import asyncio
import json
import threading
from collections.abc import AsyncIterator, Iterator, Mapping, Sequence
from contextlib import asynccontextmanager, contextmanager
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from typing import cast

import pytest

from knowledge_base.application.import_processing.claim_processor import (
    CanonicalParseValidationSessionPort,
    ImportClaimProcessingResourcesV1,
    KnowledgeImportClaimProcessorV1,
    UniqueImportClaimProcessorFactoryV1,
)
from knowledge_base.application.import_processing.content_safety import (
    CanonicalContentSafetyAnalyzerV1,
    CanonicalSafetySegmentV1,
)
from knowledge_base.application.import_processing.format_classifier import (
    FileFormatDetectionResultV1,
    FileFormatDetectionStateV1,
)
from knowledge_base.application.import_processing.source_document_processing import (
    SourceDocumentRawScanClassifyParseV1,
)
from knowledge_base.domain.build.build_input import CANONICAL_MATERIAL_MAXIMUM_BYTES_V1
from knowledge_base.domain.build.cas_publication import CasPublicationObjectV1
from knowledge_base.domain.import_processing.imports import (
    ImmutableImportPackageV1,
    ImportMediaTypeV1,
    ImportObjectV1,
)
from knowledge_base.ports.content import ContentAddressedStorePort
from knowledge_base.ports.document_processing import (
    DetectedDocumentFormatBindingV1,
    DocumentContentRejected,
    DocumentParseCandidatePort,
    MalwareScannerPort,
    MalwareScanResultV1,
    MalwareScanStageV1,
)
from knowledge_base.ports.imports import (
    CanonicalParseResultV1,
    ContentAddressedWriteResultV1,
    ImportCatalogRejected,
    ImportProcessingClaimV1,
    ImportProcessingStageV1,
    ImportTerminalStateV1,
    StableObjectReaderPort,
)
from knowledge_base.ports.operation_authority import OperationAuthorityRevoked, OperationAuthorityUnavailable
from tests.unit.knowledge_base.import_processing._canonical_result_test_support import (
    _Candidate,
    _digest,
    _MemoryReader,
    _parse_result,
    _sealed,
    _StoredContent,
    _uuid7,
)

_UUID7_TIMESTAMP = 0x018F0A123456
_NOW = datetime(2026, 8, 30, 8, 0, tzinfo=UTC)
_SCANNER_DIGEST = "sha256:" + "4" * 64
_SIGNATURE_DIGEST = "sha256:" + "5" * 64
_RAW_BINDING_DIGEST = "sha256:" + "6" * 64
_CANONICAL_BINDING_DIGEST = "sha256:" + "a" * 64
_OPERATION_DIGEST = "sha256:" + "b" * 64
_PROBE_DIGEST = "sha256:" + "7" * 64
_PARSER_DIGEST = "sha256:" + "8" * 64
_POLICY_DIGEST = "sha256:" + "9" * 64
_PARSER_IDENTITY_FAULTS: dict[str, object] = {
    "null_parser_identity": None,
    "empty_parser_identity": {},
    "malformed_parser_artifact": {"artifact_digest": "invalid", "coverage_contract": "text_and_media/v2"},
    "wrong_parser_coverage": {"artifact_digest": _PARSER_DIGEST, "coverage_contract": "text_only/v1"},
    "extra_parser_identity_field": {
        "artifact_digest": _PARSER_DIGEST, "coverage_contract": "text_and_media/v2", "extra": True,
    },
}


def _forbidden_content_reader(events: list[str]) -> _MemoryReader:
    """只在越界正文被错误打开时抛错，并保持上下文管理器的精确类型。"""

    events.append("oversized-material-read")
    raise AssertionError("越界材料不应被读取")


class _UnreadOversizedMaterial(_StoredContent):
    """声明为 8 MiB+1；正确实现必须在分配或读取正文前拒绝。"""

    @property
    def size_bytes(self) -> int:
        return CANONICAL_MATERIAL_MAXIMUM_BYTES_V1 + 1

    @contextmanager
    def open_reader(self) -> Iterator[_MemoryReader]:
        yield _forbidden_content_reader(self.events)


def _item(sequence: int, content: bytes) -> ImportObjectV1:
    """形成一项与测试载荷精确绑定的来源对象。"""

    return ImportObjectV1(
        original_filename=None,
        relative_path=f"documents/{sequence}.pdf",
        sha256=_digest(content),
        size_bytes=len(content),
        media_type=ImportMediaTypeV1.TEXT_PDF,
        source_object_ref=_uuid7(100 + sequence),
        source_ref=_uuid7(200 + sequence),
        source_version_ref=_uuid7(300 + sequence),
        rights_basis_ref=_uuid7(400 + sequence),
        classification_ref="public",
        acl_policy_ref=_uuid7(500 + sequence),
        acl_policy_version=1,
        acl_policy_digest="sha256:" + "a" * 64,
        source_lineage_ref=_uuid7(600 + sequence),
        citation_source_label=f"来源 {sequence}",
        citation_version_label="2026-08",
        citation_as_of_visibility="business_date",
        business_effective_at=None,
        business_timezone="Asia/Shanghai",
    )


def _package(items: tuple[ImportObjectV1, ...]) -> ImmutableImportPackageV1:
    """构造已由导入箱验证完毕的包领域对象。"""

    return ImmutableImportPackageV1(
        package_ref=_uuid7(1),
        space_ref=_uuid7(2),
        producer_identity_source="workbench",
        producer_ref="test:processor",
        produced_at="2026-08-30T08:00:00.000000Z",
        manifest_digest="sha256:" + "b" * 64,
        manifest_canonical_bytes=b"{}",
        manifest_digest_input_canonical_bytes=b"{}",
        objects=items,
        acl_policies=(),
        total_size_bytes=sum(item.size_bytes for item in items),
    )


class _PackageHandle:
    """按对象身份打开对应稳定来源字节。"""

    def __init__(self, package: ImmutableImportPackageV1, contents: Mapping[str, bytes], events: list[str]) -> None:
        self.package = package
        self.contents = contents
        self.events = events

    @contextmanager
    def open_object(self, item: ImportObjectV1) -> Iterator[_MemoryReader]:
        self.events.append(f"source-open:{item.source_object_ref}")
        yield _MemoryReader(self.contents[item.source_object_ref])

    def verify_tree_unchanged(self) -> None:
        self.events.append("tree-verified")


class _RawScanner:
    """记录原始扫描，或对指定对象给出明确拒绝。"""

    def __init__(
        self,
        events: list[str],
        *,
        reject: bool = False,
        started: threading.Event | None = None,
        release: threading.Event | None = None,
    ) -> None:
        self.events = events
        self.reject = reject
        self.started = started
        self.release = release

    def scan(
        self,
        *,
        reader: StableObjectReaderPort,
        expected_digest: str,
        stage: MalwareScanStageV1,
    ) -> MalwareScanResultV1:
        self.events.append("raw-scan")
        if self.started is not None:
            self.started.set()
        if self.release is not None:
            assert self.release.wait(timeout=5)
        if self.reject:
            raise DocumentContentRejected(("malware_detected",))
        return _scan(stage=stage, digest=expected_digest, size_bytes=reader.size_bytes)


class _Classifier:
    """返回与来源清单完全一致的确定性分类证据。"""

    def __init__(self, events: list[str]) -> None:
        self.events = events

    def classify(self, *, reader: StableObjectReaderPort, item: ImportObjectV1) -> FileFormatDetectionResultV1:
        del reader
        self.events.append("classify")
        return _classification(item)


def _classification(item: ImportObjectV1) -> FileFormatDetectionResultV1:
    """形成 accepted 分类证据。"""

    return FileFormatDetectionResultV1(
        status=FileFormatDetectionStateV1.ACCEPTED,
        source_byte_digest=item.sha256,
        declared_media_type=item.media_type,
        detected_media_type=item.media_type,
        finding_codes=(),
        probe_inventory_digest=_PROBE_DIGEST,
        container_inventory_digest=None,
    )


class _Parser:
    """为每个来源打开一个流式候选。"""

    def __init__(self, events: list[str], item: ImportObjectV1) -> None:
        self.events = events
        self.item = item

    @contextmanager
    def open_candidate(
        self,
        *,
        reader: StableObjectReaderPort,
        item: ImportObjectV1,
        detected_format: DetectedDocumentFormatBindingV1,
    ) -> Iterator[DocumentParseCandidatePort]:
        del reader, detected_format
        assert item is self.item
        self.events.append("docling-candidate")
        yield _Candidate(item, b"docling-candidate")


class _SourceProcessors:
    """为每个对象创建不可复用的真实来源应用编排实例。"""

    def __init__(
        self,
        events: list[str],
        *,
        reject_index: int | None = None,
        started: threading.Event | None = None,
        release: threading.Event | None = None,
    ) -> None:
        self.events = events
        self.reject_index = reject_index
        self.started = started
        self.release = release
        self.index = 0

    @contextmanager
    def open_processor(self, *, item: ImportObjectV1) -> Iterator[SourceDocumentRawScanClassifyParseV1]:
        index = self.index
        self.index += 1
        yield SourceDocumentRawScanClassifyParseV1(
            malware_scanner=_RawScanner(
                self.events,
                reject=index == self.reject_index,
                started=self.started if index == 0 else None,
                release=self.release if index == 0 else None,
            ),
            format_classifier=_Classifier(self.events),
            document_parser=_Parser(self.events, item),
        )


class _CanonicalScanner:
    """扫描完整规范正文并返回同一 ClamAV 环境身份。"""

    def __init__(self, events: list[str]) -> None:
        self.events = events

    def scan(
        self,
        *,
        reader: StableObjectReaderPort,
        expected_digest: str,
        stage: MalwareScanStageV1,
    ) -> MalwareScanResultV1:
        self.events.append("canonical-scan")
        return _scan(stage=stage, digest=expected_digest, size_bytes=reader.size_bytes)


class _CanonicalScanners:
    """每个对象创建一个 canonical 扫描器。"""

    def __init__(self, events: list[str]) -> None:
        self.events = events

    @contextmanager
    def open_scanner(self, *, item: ImportObjectV1) -> Iterator[MalwareScannerPort]:
        del item
        yield _CanonicalScanner(self.events)


def _scan(*, stage: MalwareScanStageV1, digest: str, size_bytes: int) -> MalwareScanResultV1:
    """形成覆盖完整输入的干净扫描证据。"""

    observed_at = _NOW if stage is MalwareScanStageV1.RAW else _NOW + timedelta(seconds=2)
    return MalwareScanResultV1(
        stage=stage,
        input_digest=digest,
        input_size_bytes=size_bytes,
        scanner_identity_digest=_SCANNER_DIGEST,
        malware_signature_operation_identity_digest=_OPERATION_DIGEST,
        signature_inventory_digest=_SIGNATURE_DIGEST,
        scanner_binding_record_digest=(
            _RAW_BINDING_DIGEST if stage is MalwareScanStageV1.RAW else _CANONICAL_BINDING_DIGEST
        ),
        single_postgresql_observed_at=observed_at,
    )


class _ValidationSession:
    """模拟精确模式验证器保存的可重复流式解析结果。"""

    def __init__(
        self,
        *,
        package: ImmutableImportPackageV1,
        item: ImportObjectV1,
        events: list[str],
        malformed: str | None,
        oversized_material: bool,
    ) -> None:
        self.package = package
        self.item = item
        self.events = events
        text = b"x" if malformed == "boolean_canonical_size" else b"This is a safe public paragraph."
        self.canonical_text = _StoredContent(text, events, "canonical")
        material_type = _UnreadOversizedMaterial if oversized_material else _StoredContent
        self.material_text = material_type(self.canonical_text.value, events, "material")
        self.material_ref = _uuid7(700 + int(item.relative_path.split("/")[-1].split(".")[0]))
        self.malformed = malformed

    def iter_safety_segments(self) -> Iterator[CanonicalSafetySegmentV1]:
        self.events.append("content-safety")
        yield CanonicalSafetySegmentV1(
            segment_ref=self.material_ref,
            canonical_utf8=self.material_text.value,
        )

    def finalize(
        self,
        *,
        canonical_scan: MalwareScanResultV1,
        safety: object,
        completed_at: datetime,
    ) -> CanonicalParseResultV1:
        del canonical_scan, safety
        assert completed_at == _NOW
        self.events.append("result-finalize")
        result = _parse_result(
            package=self.package,
            item=self.item,
            canonical=self.canonical_text,
            material=self.material_text,
            material_ref=self.material_ref,
            schema_version=True if self.malformed == "boolean_schema_version" else 1,
            canonical_text_bytes=True if self.malformed == "boolean_canonical_size" else None,
            material_kind=[] if self.malformed == "array_material_kind" else "prose",
        )
        if self.malformed is not None and self.malformed in _PARSER_IDENTITY_FAULTS:
            parsed = json.loads(result.document_parse_result_full_canonical_bytes)
            parsed["parser_identity"] = _PARSER_IDENTITY_FAULTS[self.malformed]
            parse_full, parse_input = _sealed(parsed, "document_parse_result_digest")
            canonical = json.loads(result.canonical_document_result_full_canonical_bytes)
            canonical["document_parse_result_digest"] = json.loads(parse_full)["document_parse_result_digest"]
            canonical_full, canonical_input = _sealed(canonical, "canonical_document_digest")
            result = replace(
                result,
                document_parse_result_full_canonical_bytes=parse_full,
                document_parse_result_digest_input_canonical_bytes=parse_input,
                canonical_document_result_full_canonical_bytes=canonical_full,
                canonical_document_result_digest_input_canonical_bytes=canonical_input,
            )
        if self.malformed != "malformed_result":
            return result
        return replace(
            result,
            file_format_detection_result_full_canonical_bytes=b"{}",
            file_format_detection_result_digest_input_canonical_bytes=b"{}",
        )


class _ParseValidation:
    """记录验证器确实消费 Docling 候选而非凭空返回成功。"""

    def __init__(
        self,
        events: list[str],
        *,
        malformed: str | None = None,
        oversized_material: bool = False,
    ) -> None:
        self.events = events
        self.malformed = malformed
        self.oversized_material = oversized_material

    @contextmanager
    def open_validation(
        self,
        *,
        package: ImmutableImportPackageV1,
        item: ImportObjectV1,
        classification: FileFormatDetectionResultV1,
        candidate: DocumentParseCandidatePort,
        classified_at: datetime,
    ) -> Iterator[CanonicalParseValidationSessionPort]:
        assert classification.status is FileFormatDetectionStateV1.ACCEPTED
        assert classified_at == _NOW
        assert b"".join(candidate.iter_chunks()) == b"docling-candidate"
        self.events.append("candidate-validated")
        yield _ValidationSession(
            package=package,
            item=item,
            events=self.events,
            malformed=self.malformed,
            oversized_material=self.oversized_material,
        )


class _Store:
    """保存实际字节，并要求调用方随后重新打开正式对象。"""

    def __init__(self, events: list[str], *, shallow: bool = False) -> None:
        self.events = events
        self.values: dict[str, bytes] = {}
        self.shallow = shallow

    def write(
        self,
        *,
        reader: StableObjectReaderPort,
        expected_digest: str,
        expected_size_bytes: int,
    ) -> ContentAddressedWriteResultV1:
        self.events.append("cas-write")
        value = b"".join(reader.iter_chunks())
        assert len(value) == expected_size_bytes
        assert _digest(value) == expected_digest
        if not self.shallow:
            self.values[expected_digest] = value
        return ContentAddressedWriteResultV1(expected_digest, expected_digest, expected_size_bytes)

    @contextmanager
    def open(
        self,
        *,
        expected_digest: str,
        expected_size_bytes: int,
    ) -> Iterator[StableObjectReaderPort]:
        self.events.append("cas-readback")
        if self.shallow:
            raise RuntimeError("shallow store has no durable object")
        value = self.values[expected_digest]
        assert len(value) == expected_size_bytes
        yield _MemoryReader(value)


class _Stores:
    """只允许打开当前包空间的内容存储。"""

    def __init__(self, events: list[str], *, shallow: bool = False) -> None:
        self.store = _Store(events, shallow=shallow)

    @contextmanager
    def open_space(self, *, space_ref: str) -> Iterator[ContentAddressedStorePort]:
        assert space_ref == _uuid7(2)
        yield self.store


class _Session:
    """记录五态推进、失败和最终提交的顺序。"""

    def __init__(self, events: list[str]) -> None:
        self.events = events
        self.current_claim = ImportProcessingClaimV1(
            space_ref=_uuid7(2),
            import_package_ref=_uuid7(1),
            processing_stage=ImportProcessingStageV1.IDENTITY_CHECK.value,
            processing_revision=1,
            processing_claim_ref=_uuid7(3),
            processing_claim_expires_at=_NOW + timedelta(minutes=5),
            processing_operation_ref=_uuid7(4),
        )
        self.failed: tuple[ImportTerminalStateV1, tuple[str, ...]] | None = None
        self.committed: tuple[Mapping[str, object], ...] | None = None

    async def register_publication(self, *, objects: Sequence[CasPublicationObjectV1]) -> None:
        assert objects and tuple(sorted(objects)) == tuple(objects)
        self.events.append("publish-register")

    async def advance(self, next_stage: ImportProcessingStageV1) -> ImportProcessingClaimV1:
        self.events.append(f"stage:{next_stage.value}")
        previous = self.current_claim
        self.current_claim = ImportProcessingClaimV1(
            space_ref=previous.space_ref,
            import_package_ref=previous.import_package_ref,
            processing_stage=next_stage.value,
            processing_revision=previous.processing_revision + 1,
            processing_claim_ref=previous.processing_claim_ref,
            processing_claim_expires_at=previous.processing_claim_expires_at,
            processing_operation_ref=previous.processing_operation_ref,
        )
        return self.current_claim

    async def fail(
        self,
        terminal_state: ImportTerminalStateV1,
        failure_codes: Sequence[str],
        *, diagnostics: Sequence[object] = (),
    ) -> None:
        self.events.append(f"failed:{terminal_state.value}")
        self.failed = (terminal_state, tuple(failure_codes))
        self.diagnostics = tuple(diagnostics)

    async def commit(
        self,
        *,
        manifest_digest_input_canonical_bytes: bytes,
        acl_policy_validation_bytes: Sequence[Mapping[str, object]],
        object_results: Sequence[Mapping[str, object]],
    ) -> Mapping[str, object]:
        del manifest_digest_input_canonical_bytes, acl_policy_validation_bytes
        self.events.append("catalog-commit")
        self.committed = tuple(object_results)
        return {"state": "accepted"}


def _resources(
    events: list[str],
    *,
    reject_index: int | None = None,
    malformed: str | None = None,
    oversized_material: bool = False,
    shallow_store: bool = False,
    started: threading.Event | None = None,
    release: threading.Event | None = None,
) -> ImportClaimProcessingResourcesV1:
    """组合一次领取使用的全部窄端口夹具。"""

    sequence = iter(range(1100, 1200))
    return ImportClaimProcessingResourcesV1(
        source_processors=_SourceProcessors(
            events,
            reject_index=reject_index,
            started=started,
            release=release,
        ),
        parse_validation=_ParseValidation(
            events,
            malformed=malformed,
            oversized_material=oversized_material,
        ),
        canonical_scanners=_CanonicalScanners(events),
        safety_analyzer=CanonicalContentSafetyAnalyzerV1(),
        content_stores=_Stores(events, shallow=shallow_store),
        result_ref_factory=lambda: _uuid7(next(sequence)),
    )


@pytest.mark.parametrize("revoked", [True, False])
def test_actor_revocation_and_identity_source_outage_have_distinct_outcomes(
    monkeypatch: pytest.MonkeyPatch, revoked: bool,
) -> None:
    """确定失权终止整包；临时身份源故障可重试，两者都不采用目录。"""
    events: list[str] = []
    item = _item(1, b"source-1")
    handle = _PackageHandle(_package((item,)), {item.source_object_ref: b"source-1"}, events)
    session = _Session(events)

    async def reject(**_values: object) -> Mapping[str, object]:
        if revoked:
            raise OperationAuthorityRevoked()
        raise OperationAuthorityUnavailable()

    monkeypatch.setattr(session, "commit", reject)
    asyncio.run(KnowledgeImportClaimProcessorV1(resources=_resources(events)).process(package=handle, session=session))
    assert session.committed is None
    assert session.failed == (
        (ImportTerminalStateV1.FAILED_TERMINAL, ("operation_actor_unavailable",)) if revoked else
        (ImportTerminalStateV1.FAILED_RETRYABLE, ("operation_authority_unavailable",))
    )


def test_unchanged_update_is_rejected_after_catalog_conflict(monkeypatch: pytest.MonkeyPatch) -> None:
    """目录拒绝同一来源的无依据重复更新后，记录终态并释放处理资源。"""
    events: list[str] = []
    item = _item(1, b"source-1")
    handle = _PackageHandle(_package((item,)), {item.source_object_ref: b"source-1"}, events)
    session = _Session(events)

    async def duplicate(**_values: object) -> Mapping[str, object]:
        raise ImportCatalogRejected("import_content_already_exists")

    monkeypatch.setattr(session, "commit", duplicate)
    processor = KnowledgeImportClaimProcessorV1(resources=_resources(events))
    asyncio.run(processor.process(package=handle, session=session))
    assert session.committed is None
    assert session.failed == (ImportTerminalStateV1.REJECTED, ("import_content_already_exists",))
    assert not any(thread.name.startswith("kb-import-claim") for thread in threading.enumerate())


def test_parse_results_are_distinct_when_material_references_share_the_last_byte() -> None:
    """同尾号的不同材料须能在同一空间分别落库。"""
    content = _StoredContent(b"text", [], "canonical")
    refs: set[str] = set()
    for sequence in (1, 257):
        item = _item(sequence, b"source")
        result = _parse_result(package=_package((item,)), item=item, canonical=content,
                               material=content, material_ref=_uuid7(sequence))
        detection = json.loads(result.file_format_detection_result_full_canonical_bytes)
        refs.add(detection["file_format_detection_result_ref"])
        refs.add(json.loads(result.document_parse_result_full_canonical_bytes)["document_parse_result_ref"])
        refs.add(json.loads(result.canonical_document_result_full_canonical_bytes)["canonical_document_ref"])
    assert len(refs) == 6


@pytest.mark.parametrize("object_count", [1, 2])
def test_processor_runs_fixed_stages_and_reads_back_all_cas_before_commit(object_count: int) -> None:
    """验证处理器按固定阶段执行，并在整包提交前回读全部内容对象。"""
    events: list[str] = []
    contents = {index: f"source-{index}".encode() for index in range(1, object_count + 1)}
    items = tuple(_item(index, contents[index]) for index in contents)
    package = _package(items)
    handle = _PackageHandle(
        package,
        {item.source_object_ref: contents[index] for index, item in enumerate(items, start=1)},
        events,
    )
    session = _Session(events)

    asyncio.run(KnowledgeImportClaimProcessorV1(resources=_resources(events)).process(package=handle, session=session))

    assert session.failed is None
    assert session.committed is not None and len(session.committed) == object_count
    for object_result in session.committed:
        # 故障注入替身：将受控运行时值收窄为当前受测边界所需的接口。
        raw_scan_result = cast(Mapping[str, object], object_result["raw_malware_scan_result"])
        # 故障注入替身：将受控运行时值收窄为当前受测边界所需的接口。
        canonical_scan_result = cast(Mapping[str, object], object_result["canonical_malware_scan_result"])
        assert raw_scan_result["malware_signature_operation_identity_digest"] == _OPERATION_DIGEST
        assert canonical_scan_result["malware_signature_operation_identity_digest"] == _OPERATION_DIGEST
        assert raw_scan_result["single_postgresql_observed_at"] == "2026-08-30T08:00:00.000000Z"
        assert canonical_scan_result["single_postgresql_observed_at"] == "2026-08-30T08:00:02.000000Z"
    assert [event for event in events if event.startswith("stage:")] == [
        "stage:malware_scan",
        "stage:parse",
        "stage:content_scan",
        "stage:catalog_commit",
    ]
    assert events.index("raw-scan") < events.index("classify") < events.index("docling-candidate")
    assert (
        events.index("canonical-scan")
        < events.index("content-safety")
        < events.index("publish-register")
        < events.index("cas-write")
    )
    assert events.index("cas-readback") < events.index("catalog-commit")


@pytest.mark.parametrize(
    ("failure_kind", "expected_state"),
    [
        ("explicit_reject", ImportTerminalStateV1.REJECTED),
        ("malformed_result", ImportTerminalStateV1.FAILED_TERMINAL),
        ("boolean_schema_version", ImportTerminalStateV1.FAILED_TERMINAL),
        ("boolean_canonical_size", ImportTerminalStateV1.FAILED_TERMINAL),
        *((case, ImportTerminalStateV1.FAILED_TERMINAL) for case in _PARSER_IDENTITY_FAULTS),
        ("array_material_kind", ImportTerminalStateV1.FAILED_TERMINAL),
        ("oversized_material", ImportTerminalStateV1.FAILED_TERMINAL),
        ("shallow_store", ImportTerminalStateV1.FAILED_RETRYABLE),
    ],
)
def test_any_object_or_dependency_failure_prevents_whole_package_commit(
    failure_kind: str,
    expected_state: ImportTerminalStateV1,
) -> None:
    """验证任一对象或依赖失败都会阻止整个导入包提交。"""
    events: list[str] = []
    contents = {1: b"source-one", 2: b"source-two"}
    items = tuple(_item(index, contents[index]) for index in (1, 2))
    handle = _PackageHandle(
        _package(items),
        {item.source_object_ref: contents[index] for index, item in enumerate(items, start=1)},
        events,
    )
    session = _Session(events)
    resources = _resources(
        events,
        reject_index=1 if failure_kind == "explicit_reject" else None,
        malformed=failure_kind,
        oversized_material=failure_kind == "oversized_material",
        shallow_store=failure_kind == "shallow_store",
    )

    asyncio.run(KnowledgeImportClaimProcessorV1(resources=resources).process(package=handle, session=session))

    assert session.failed is not None and session.failed[0] is expected_state
    if expected_state is ImportTerminalStateV1.FAILED_TERMINAL:
        assert session.failed == (expected_state, ("import_result_integrity_failed",))
    assert session.committed is None
    assert "catalog-commit" not in events
    if failure_kind != "shallow_store":
        assert "cas-write" not in events
    if failure_kind == "oversized_material":
        assert "oversized-material-read" not in events


def test_cleanup_failure_still_reaps_claim_thread_and_keeps_committed_result(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """关闭内容存储失败仍须回收原工作线程，不能伪造第二个数据库终态。"""
    workers: list[threading.Thread] = []
    original_open = _Stores.open_space

    @contextmanager
    def failing_close(self: _Stores, *, space_ref: str) -> Iterator[ContentAddressedStorePort]:
        """仅在存储上下文退出时注入清理失败。"""
        with original_open(self, space_ref=space_ref) as store:
            workers.append(threading.current_thread())
            yield store
        raise OSError("content store cleanup failed")

    monkeypatch.setattr(_Stores, "open_space", failing_close)
    events: list[str] = []
    item = _item(1, b"source")
    handle = _PackageHandle(_package((item,)), {item.source_object_ref: b"source"}, events)
    session = _Session(events)
    processor = KnowledgeImportClaimProcessorV1(resources=_resources(events))

    async def scenario() -> None:
        with pytest.raises(OSError, match="content store cleanup failed"):
            await processor.process(package=handle, session=session)
        await processor.close()

    asyncio.run(scenario())
    assert workers and all(not worker.is_alive() for worker in workers)
    assert session.committed is not None and session.failed is None
    assert events.count("catalog-commit") == 1


class _ResourceFactory:
    """记录取消后领取资源上下文何时完成清理。"""

    def __init__(self, resources: ImportClaimProcessingResourcesV1, events: list[str]) -> None:
        self.resources = resources
        self.events = events

    @asynccontextmanager
    async def open_unique_resources(
        self,
        *,
        operation_ref: str,
        package_ref: str,
        claim_ref: str,
    ) -> AsyncIterator[ImportClaimProcessingResourcesV1]:
        del operation_ref, package_ref, claim_ref
        self.events.append("resources-open")
        try:
            yield self.resources
        finally:
            self.events.append("resources-cleaned")


@pytest.mark.parametrize("boundary", ["raw-scan", "cas-write"])
@pytest.mark.parametrize("cancel_count", [1, 4])
def test_cancel_waits_for_inflight_file_boundary_then_cleans_unique_claim(
    monkeypatch: pytest.MonkeyPatch,
    boundary: str,
    cancel_count: int,
) -> None:
    """取消只等待当前文件边界，随后禁止新扫描或 CAS 写入并清理本次 claim。"""
    async def scenario() -> None:
        events: list[str] = []
        started = threading.Event()
        release = threading.Event()
        content = b"source"
        items = (_item(1, content), _item(2, content))
        handle = _PackageHandle(_package(items), {item.source_object_ref: content for item in items}, events)
        resources = _resources(
            events,
            started=started if boundary == "raw-scan" else None,
            release=release if boundary == "raw-scan" else None,
        )
        if boundary == "cas-write":
            original_write = _Store.write

            def blocking_write(
                self: _Store,
                *,
                reader: StableObjectReaderPort,
                expected_digest: str,
                expected_size_bytes: int,
            ) -> ContentAddressedWriteResultV1:
                """在第一个 CAS 写入边界等待主协程发出取消。"""

                started.set()
                assert release.wait(timeout=5)
                return original_write(
                    self, reader=reader, expected_digest=expected_digest, expected_size_bytes=expected_size_bytes,
                )

            monkeypatch.setattr(_Store, "write", blocking_write)
        factory = UniqueImportClaimProcessorFactoryV1(_ResourceFactory(resources, events))
        session = _Session(events)

        async with factory.open_unique_claim(
            operation_ref=_uuid7(4),
            package_ref=_uuid7(1),
            claim_ref=_uuid7(3),
        ) as processor:
            task = asyncio.create_task(processor.process(package=handle, session=session))
            assert await asyncio.to_thread(started.wait, 2)
            try:
                for _ in range(cancel_count):
                    task.cancel()
                    await asyncio.sleep(0)
                assert not task.done()
                assert "resources-cleaned" not in events
            finally:
                release.set()
            with pytest.raises(asyncio.CancelledError):
                await task
        assert events[-1] == "resources-cleaned"
        assert events.count(boundary) == 1
        assert session.committed is None

    asyncio.run(scenario())


@pytest.mark.parametrize("canceled", [False, True])
def test_publication_registration_unknown_or_canceled_never_writes_cas(
    monkeypatch: pytest.MonkeyPatch,
    canceled: bool,
) -> None:
    """耐久登记没有确定回执时停止发布；取消保持原语义，不伪造失败结论。"""
    events: list[str] = []
    item = _item(1, b"source")
    handle = _PackageHandle(_package((item,)), {item.source_object_ref: b"source"}, events)
    session = _Session(events)

    async def unknown(*, objects: Sequence[CasPublicationObjectV1]) -> None:
        assert objects
        events.append("publish-register-unknown")
        if canceled:
            raise asyncio.CancelledError
        raise ConnectionError("publication commit receipt lost")

    monkeypatch.setattr(session, "register_publication", unknown)
    processor = KnowledgeImportClaimProcessorV1(resources=_resources(events))
    if canceled:
        with pytest.raises(asyncio.CancelledError):
            asyncio.run(processor.process(package=handle, session=session))
        assert session.failed is None
    else:
        asyncio.run(processor.process(package=handle, session=session))
        assert session.failed is not None and session.failed[0] is ImportTerminalStateV1.FAILED_RETRYABLE
    assert "publish-register-unknown" in events
    assert "cas-write" not in events and session.committed is None


def test_partial_cas_publication_failure_does_not_commit_or_delete_shared_content(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """整组登记先完成，部分写失败只记录原失败，不由生产者自行删除共享对象。"""
    events: list[str] = []
    item = _item(1, b"source")
    handle = _PackageHandle(_package((item,)), {item.source_object_ref: b"source"}, events)
    session = _Session(events)
    original = _Store.write
    writes = 0

    def fail_second(
        self: _Store,
        *,
        reader: StableObjectReaderPort,
        expected_digest: str,
        expected_size_bytes: int,
    ) -> ContentAddressedWriteResultV1:
        nonlocal writes
        writes += 1
        if writes == 2:
            raise OSError("partial CAS publication")
        return original(self, reader=reader, expected_digest=expected_digest, expected_size_bytes=expected_size_bytes)

    monkeypatch.setattr(_Store, "write", fail_second)
    asyncio.run(KnowledgeImportClaimProcessorV1(resources=_resources(events)).process(package=handle, session=session))
    assert writes == 2 and events.count("publish-register") == 1
    assert events.index("publish-register") < events.index("cas-write")
    assert session.committed is None and session.failed is not None
    assert session.failed[0] is ImportTerminalStateV1.FAILED_RETRYABLE
