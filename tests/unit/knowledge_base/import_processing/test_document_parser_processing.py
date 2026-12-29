"""验证应用处理顺序，以及 Docling 任务只通过一次性文件描述符协议。"""

from __future__ import annotations

import os
import socket
import uuid
from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime
from hashlib import sha256
from typing import cast

import pytest

from knowledge_base.adapters.document_processing.document_parser import (
    DoclingDescriptorParserV1,
    DocumentParserExecutionFailure,
    DocumentParserProtocolFailure,
    PikepdfDescriptorStructureVerifierV1,
)
from knowledge_base.application.import_processing.format_classifier import (
    FileFormatDetectionResultV1,
    FileFormatDetectionStateV1,
)
from knowledge_base.application.import_processing.source_document_processing import (
    SourceDocumentProcessingRejected,
    SourceDocumentProcessingUnverifiable,
    SourceDocumentRawScanClassifyParseV1,
)
from knowledge_base.domain.import_processing.document_parser import DocumentParserActionV1
from knowledge_base.domain.import_processing.imports import IMPORT_MEDIA_BY_SUFFIX, ImportMediaTypeV1, ImportObjectV1
from knowledge_base.ports.document_processing import (
    DetectedDocumentFormatBindingV1,
    DoclingTaskExchangeV1,
    DocumentParseCandidateMetadataV1,
    MalwareScanResultV1,
    MalwareScanStageV1,
)
from knowledge_base.ports.imports import StableObjectReaderPort

_UUID7_TIMESTAMP = 0x018F0A123456
_SOURCE_DIGEST = "sha256:" + "1" * 64
_PROBE_DIGEST = "sha256:" + "2" * 64
_CONTAINER_DIGEST = "sha256:" + "3" * 64
_SCANNER_DIGEST = "sha256:" + "4" * 64
_SIGNATURE_DIGEST = "sha256:" + "5" * 64
_OPERATION_DIGEST = "sha256:" + "a" * 64
_PARSER_DIGEST = "sha256:" + "6" * 64
_POLICY_DIGEST = "sha256:" + "7" * 64
_BINDING_DIGEST = "sha256:" + "8" * 64
_OBSERVED_AT = datetime(2026, 8, 30, 8, 0, tzinfo=UTC)


def _uuid7(sequence: int) -> str:
    """生成稳定 UUIDv7 测试身份。"""

    value = (_UUID7_TIMESTAMP << 80) | (0x7 << 76) | ((sequence & 0xFFF) << 64)
    value |= (0b10 << 62) | sequence
    return str(uuid.UUID(int=value))


def _digest(value: bytes) -> str:
    """形成测试规范使用的 SHA-256 文本。"""

    return "sha256:" + sha256(value).hexdigest()


def _item(media_type: ImportMediaTypeV1, *, size_bytes: int = 41) -> ImportObjectV1:
    """按准入扩展名建立固定来源文件身份。"""

    suffix = next(suffix for suffix, selected in IMPORT_MEDIA_BY_SUFFIX.items() if selected is media_type)
    return ImportObjectV1(
        original_filename=None,
        relative_path="documents/source" + suffix,
        sha256=_SOURCE_DIGEST,
        size_bytes=size_bytes,
        media_type=media_type,
        source_object_ref=_uuid7(1),
        source_ref=_uuid7(2),
        source_version_ref=_uuid7(3),
        rights_basis_ref=_uuid7(4),
        classification_ref="public",
        acl_policy_ref=_uuid7(5),
        acl_policy_version=1,
        acl_policy_digest="sha256:" + "9" * 64,
        source_lineage_ref=_uuid7(6),
        citation_source_label="测试来源",
        citation_version_label="2026-08",
        citation_as_of_visibility="business_date",
        business_effective_at=None,
        business_timezone="Asia/Shanghai",
    )


class _MemoryReader:
    """仅供顺序单测使用的稳定读取端口替身，不模拟 SCM_RIGHTS。"""

    def __init__(self, size_bytes: int) -> None:
        self._size_bytes = size_bytes
        self.verify_count = 0

    @property
    def descriptor(self) -> int:
        return 77

    @property
    def size_bytes(self) -> int:
        return self._size_bytes

    def iter_chunks(self, *, chunk_size: int = 1_048_576) -> Iterator[bytes]:
        yield b"x" * min(self._size_bytes, chunk_size)

    def verify_unchanged(self) -> None:
        self.verify_count += 1


@dataclass
class _CandidateFixture:
    """顺序与适配器单测使用的流式候选替身。"""

    payload: bytes = b"provisional"
    media_type: ImportMediaTypeV1 = ImportMediaTypeV1.TEXT_PDF
    closed: bool = False
    verify_count: int = 0

    @property
    def descriptor(self) -> int:
        """返回只用于协议委托断言的稳定描述符标识。"""

        return 79

    @property
    def metadata(self) -> DocumentParseCandidateMetadataV1:
        return DocumentParseCandidateMetadataV1(
            source_object_ref=_uuid7(1),
            input_digest=_SOURCE_DIGEST,
            media_type=self.media_type,
            probe_inventory_digest=_PROBE_DIGEST,
            container_inventory_digest=_CONTAINER_DIGEST if self.media_type.is_ooxml else None,
            parser_identity_digest=_PARSER_DIGEST,
            parser_policy_digest=_POLICY_DIGEST,
            output_digest=_digest(self.payload),
            output_size_bytes=len(self.payload),
            page_count=0 if self.media_type.is_ooxml else 1,
            part_count=int(self.media_type.is_ooxml),
            block_count=1,
            table_count=1 if self.media_type is ImportMediaTypeV1.XLSX else 0,
            media_count=int(self.media_type.is_image),
            sheet_count=1 if self.media_type is ImportMediaTypeV1.XLSX else 0,
            nonempty_cell_count=1 if self.media_type is ImportMediaTypeV1.XLSX else 0,
            relationship_count=int(self.media_type.is_ooxml),
        )

    @property
    def digest(self) -> str:
        return _digest(self.payload)

    @property
    def size_bytes(self) -> int:
        return len(self.payload)

    def iter_chunks(self, *, chunk_size: int = 1_048_576) -> Iterator[bytes]:
        for offset in range(0, len(self.payload), chunk_size):
            yield self.payload[offset : offset + chunk_size]

    def verify_unchanged(self) -> None:
        if self.closed:
            raise DocumentParserProtocolFailure("fixture_closed")
        self.verify_count += 1

    def close(self) -> None:
        self.closed = True


@dataclass
class _PipelineScanner:
    """记录调用顺序的扫描端口替身。"""

    calls: list[str]
    evidence: MalwareScanResultV1 | Exception

    def scan(
        self,
        *,
        reader: object,
        expected_digest: str,
        stage: MalwareScanStageV1,
    ) -> MalwareScanResultV1:
        del reader, expected_digest
        self.calls.append("scan")
        assert stage is MalwareScanStageV1.RAW
        if isinstance(self.evidence, Exception):
            raise self.evidence
        return self.evidence


@dataclass
class _PipelineClassifier:
    """记录调用顺序的确定性分类器替身。"""

    calls: list[str]
    evidence: FileFormatDetectionResultV1

    def classify(self, *, reader: object, item: ImportObjectV1) -> FileFormatDetectionResultV1:
        del reader, item
        self.calls.append("classify")
        return self.evidence


@dataclass
class _PipelineParser:
    """记录调用顺序并返回流式候选的解析端口替身。"""

    calls: list[str]
    candidate: _CandidateFixture

    @contextmanager
    def open_candidate(
        self,
        *,
        reader: object,
        item: ImportObjectV1,
        detected_format: DetectedDocumentFormatBindingV1,
    ) -> Iterator[_CandidateFixture]:
        del reader
        self.calls.append("parse")
        assert detected_format.media_type is item.media_type
        yield self.candidate


def _scan_evidence(*, size_bytes: int = 41, scanner_digest: str = _SCANNER_DIGEST) -> MalwareScanResultV1:
    """形成覆盖完整来源文件的干净证据。"""

    return MalwareScanResultV1(
        stage=MalwareScanStageV1.RAW,
        input_digest=_SOURCE_DIGEST,
        input_size_bytes=size_bytes,
        scanner_identity_digest=scanner_digest,
        malware_signature_operation_identity_digest=_OPERATION_DIGEST,
        signature_inventory_digest=_SIGNATURE_DIGEST,
        scanner_binding_record_digest=_BINDING_DIGEST,
        single_postgresql_observed_at=_OBSERVED_AT,
    )


def _classification(
    media_type: ImportMediaTypeV1,
    *,
    status: FileFormatDetectionStateV1 = FileFormatDetectionStateV1.ACCEPTED,
    findings: tuple[str, ...] = (),
    declared_media_type: ImportMediaTypeV1 | None = None,
) -> FileFormatDetectionResultV1:
    """形成与来源对象一致的分类器证据。"""

    return FileFormatDetectionResultV1(
        status=status,
        source_byte_digest=_SOURCE_DIGEST,
        declared_media_type=declared_media_type or media_type,
        detected_media_type=media_type,
        finding_codes=findings,
        probe_inventory_digest=_PROBE_DIGEST,
        container_inventory_digest=_CONTAINER_DIGEST if media_type.is_ooxml else None,
    )


@pytest.mark.parametrize("media_type", list(ImportMediaTypeV1))
def test_all_formats_share_raw_scan_then_classify_then_parse(media_type: ImportMediaTypeV1) -> None:
    """验证所有支持格式统一执行原文扫描、分类再解析的固定顺序。"""
    calls: list[str] = []
    item = _item(media_type)
    reader = _MemoryReader(item.size_bytes)
    candidate = _CandidateFixture(media_type=media_type)
    service = SourceDocumentRawScanClassifyParseV1(
        malware_scanner=_PipelineScanner(calls, _scan_evidence()),
        format_classifier=_PipelineClassifier(calls, _classification(media_type)),
        document_parser=_PipelineParser(calls, candidate),
    )

    service.scan_raw(reader=reader, item=item)
    with service.open_classified_candidate(reader=reader, item=item) as opened:
        assert opened.candidate is candidate
        assert b"".join(opened.candidate.iter_chunks()) == b"provisional"

    assert calls == ["scan", "classify", "parse"]
    assert reader.verify_count == 5
    assert candidate.verify_count == 2


def test_partial_or_wrong_binding_scan_stops_before_classification() -> None:
    """验证扫描证据不完整或绑定错误时在格式分类前停止。"""
    item = _item(ImportMediaTypeV1.DOCX)
    for evidence in (
        _scan_evidence(size_bytes=item.size_bytes - 1),
        _scan_evidence(scanner_digest="sha256:" + "a" * 63),
    ):
        calls: list[str] = []
        service = SourceDocumentRawScanClassifyParseV1(
            malware_scanner=_PipelineScanner(calls, evidence),
            format_classifier=_PipelineClassifier(calls, _classification(item.media_type)),
            document_parser=_PipelineParser(calls, _CandidateFixture()),
        )
        with pytest.raises(SourceDocumentProcessingUnverifiable, match="raw_malware_scan_incomplete"):
            service.scan_raw(reader=_MemoryReader(item.size_bytes), item=item)
        assert calls == ["scan"]


@pytest.mark.parametrize(
    "finding",
    ["ooxml_macro_detected", "ooxml_external_relationship_detected"],
)
def test_classifier_forbidden_evidence_never_reaches_parser(finding: str) -> None:
    """验证分类器确认的禁止能力证据绝不会进入解析器。"""
    calls: list[str] = []
    item = _item(ImportMediaTypeV1.DOCX)
    service = SourceDocumentRawScanClassifyParseV1(
        malware_scanner=_PipelineScanner(calls, _scan_evidence()),
        format_classifier=_PipelineClassifier(
            calls,
            _classification(
                item.media_type,
                status=FileFormatDetectionStateV1.REJECTED,
                findings=(finding,),
            ),
        ),
        document_parser=_PipelineParser(calls, _CandidateFixture()),
    )

    reader = _MemoryReader(item.size_bytes)
    service.scan_raw(reader=reader, item=item)
    with (
        pytest.raises(SourceDocumentProcessingRejected) as raised,
        service.open_classified_candidate(reader=reader, item=item),
    ):
        pass

    assert raised.value.failure_codes == (finding,)
    assert raised.value.diagnostics[0].file == item.relative_path
    assert raised.value.diagnostics[0].stage == "classifying"
    assert raised.value.diagnostics[0].issue.reason_code == finding
    assert calls == ["scan", "classify"]


def test_declared_media_type_mismatch_fails_before_parser() -> None:
    """验证声明格式与识别结果不一致时在解析前失败。"""
    calls: list[str] = []
    item = _item(ImportMediaTypeV1.DOCX)
    service = SourceDocumentRawScanClassifyParseV1(
        malware_scanner=_PipelineScanner(calls, _scan_evidence()),
        format_classifier=_PipelineClassifier(
            calls,
            _classification(item.media_type, declared_media_type=ImportMediaTypeV1.XLSX),
        ),
        document_parser=_PipelineParser(calls, _CandidateFixture()),
    )

    reader = _MemoryReader(item.size_bytes)
    service.scan_raw(reader=reader, item=item)
    with (
        pytest.raises(SourceDocumentProcessingUnverifiable, match="identity_mismatch"),
        service.open_classified_candidate(reader=reader, item=item),
    ):
        pass
    assert calls == ["scan", "classify"]


def test_parser_candidate_cannot_switch_source_classification_identity() -> None:
    """验证解析候选不能替换父流程锁定的源分类身份。"""
    calls: list[str] = []
    item = _item(ImportMediaTypeV1.TEXT_PDF)
    service = SourceDocumentRawScanClassifyParseV1(
        malware_scanner=_PipelineScanner(calls, _scan_evidence()),
        format_classifier=_PipelineClassifier(calls, _classification(item.media_type)),
        document_parser=_PipelineParser(
            calls,
            _CandidateFixture(media_type=ImportMediaTypeV1.DOCX),
        ),
    )

    reader = _MemoryReader(item.size_bytes)
    service.scan_raw(reader=reader, item=item)
    with (
        pytest.raises(SourceDocumentProcessingUnverifiable, match="document_parser_identity_mismatch"),
        service.open_classified_candidate(reader=reader, item=item),
    ):
        pass
    assert calls == ["scan", "classify", "parse"]


@dataclass
class _FixtureTransport:
    """单元适配器替身：只记录无路径参数，不模拟 socket 或容器。"""

    action_code: DocumentParserActionV1
    result: Mapping[str, object]
    output: _CandidateFixture | None = None
    arguments: Mapping[str, object] | None = None

    def exchange(
        self,
        *,
        reader: object,
        arguments: Mapping[str, object],
        expect_output: bool,
    ) -> DoclingTaskExchangeV1:
        del reader
        self.arguments = dict(arguments)
        assert expect_output is (self.action_code is DocumentParserActionV1.DOCLING_PARSE)
        return DoclingTaskExchangeV1(result=dict(self.result), output=self.output)


def _parser_result(item: ImportObjectV1, payload: bytes) -> dict[str, object]:
    """形成只表达任务完成和有界诊断计数的解析控制结果。"""

    return {
        "state": "candidate_ready",
        "input_digest": item.sha256,
        "media_type": item.media_type.value,
        "parser_identity_digest": _PARSER_DIGEST,
        "parser_policy_digest": _POLICY_DIGEST,
        "output_digest": _digest(payload),
        "output_size_bytes": len(payload),
        "page_count": 0 if item.media_type.is_ooxml else 1,
        "part_count": int(item.media_type.is_ooxml),
        "block_count": 1,
        "table_count": 1 if item.media_type is ImportMediaTypeV1.XLSX else 0,
        "media_count": int(item.media_type.is_image),
        "sheet_count": 1 if item.media_type is ImportMediaTypeV1.XLSX else 0,
        "nonempty_cell_count": 1 if item.media_type is ImportMediaTypeV1.XLSX else 0,
        "relationship_count": int(item.media_type.is_ooxml),
    }


def _pdf_structure_result(
    item: ImportObjectV1,
    *,
    parse_exit_code: int | None = 0,
    page_count: int = 1,
    encrypted: bool = False,
    active_content: bool = False,
    embedded_content: bool = False,
    structure_valid: bool = True,
    object_inventory_digest: str | None = _PROBE_DIGEST,
    object_count: int | None = None,
) -> dict[str, object]:
    """形成父进程仍须重新推导结构状态的最小 PDF 结构结果。"""

    return {
        "active_content": active_content,
        "embedded_content": embedded_content,
        "encrypted": encrypted,
        "input_digest": item.sha256,
        "input_size_bytes": item.size_bytes,
        "page_count": page_count,
        "pdf_structure_parse_exit_code": parse_exit_code,
        "pdf_structure_runtime_identity_digest": _PARSER_DIGEST,
        "pdf_structure_object_count": (
            10 if object_count is None and object_inventory_digest is not None else object_count or 0
        ),
        "pdf_structure_object_inventory_digest": object_inventory_digest,
        "state": "checked",
        "structure_valid": structure_valid,
    }


def test_pikepdf_adapter_recomputes_structure_record_and_sends_only_fixed_policy() -> None:
    """验证 pikepdf 适配器重算结构记录且只发送固定策略。"""
    item = _item(ImportMediaTypeV1.TEXT_PDF)
    transport = _FixtureTransport(
        DocumentParserActionV1.PDF_STRUCTURE_VERIFY,
        _pdf_structure_result(item, page_count=7),
    )
    evidence = PikepdfDescriptorStructureVerifierV1(
        transport=transport,
        pdf_structure_runtime_identity_digest=_PARSER_DIGEST,
    ).verify(reader=_MemoryReader(item.size_bytes), item=item)

    assert evidence.structure_valid
    assert evidence.page_count == 7
    assert evidence.structure_inventory_digest.startswith("sha256:")
    assert transport.arguments == {
        "attempt_recovery": False,
        "input_digest": item.sha256,
        "input_size_bytes": item.size_bytes,
        "pdf_maximum_pages": 2_000,
        "pdf_structure_runtime_identity_digest": _PARSER_DIGEST,
    }


@pytest.mark.parametrize(
    ("changes", "expected"),
    [
        pytest.param(
            {
                "parse_exit_code": None,
                "encrypted": True,
                "object_inventory_digest": None,
                "page_count": 0,
                "structure_valid": False,
            },
            (False, True, False, False, 0),
            id="encrypted",
        ),
        pytest.param(
            {
                "parse_exit_code": 3,
                "object_inventory_digest": None,
                "page_count": 37,
                "structure_valid": False,
            },
            (False, False, False, False, 37),
            id="syntax-warning",
        ),
        pytest.param(
            {"parse_exit_code": 2, "object_inventory_digest": None, "page_count": 2_001,
             "structure_valid": False},
            (False, False, False, False, 2_001), id="page-limit",
        ),
        pytest.param(
            {"active_content": True, "embedded_content": True},
            (True, False, True, True, 1),
            id="active-and-embedded",
        ),
    ],
)
def test_pikepdf_adapter_preserves_policy_findings_without_parser_success_claim(
    changes: Mapping[str, object],
    expected: tuple[bool, bool, bool, bool, int],
) -> None:
    """验证 pikepdf 保留政策发现，但不会据此伪造解析成功。"""
    item = _item(ImportMediaTypeV1.TEXT_PDF)
    result = _pdf_structure_result(
        item,
        # 故障注入替身：将受控运行时值收窄为当前受测边界所需的接口。
        parse_exit_code=cast(int | None, changes.get("parse_exit_code", 0)),
        # 故障注入替身：将受控运行时值收窄为当前受测边界所需的接口。
        page_count=cast(int, changes.get("page_count", 1)),
        # 故障注入替身：将受控运行时值收窄为当前受测边界所需的接口。
        encrypted=cast(bool, changes.get("encrypted", False)),
        # 故障注入替身：将受控运行时值收窄为当前受测边界所需的接口。
        active_content=cast(bool, changes.get("active_content", False)),
        # 故障注入替身：将受控运行时值收窄为当前受测边界所需的接口。
        embedded_content=cast(bool, changes.get("embedded_content", False)),
        # 故障注入替身：将受控运行时值收窄为当前受测边界所需的接口。
        structure_valid=cast(bool, changes.get("structure_valid", True)),
        # 故障注入替身：将受控运行时值收窄为当前受测边界所需的接口。
        object_inventory_digest=cast(
            str | None,
            changes.get("object_inventory_digest", _PROBE_DIGEST),
        ),
    )
    evidence = PikepdfDescriptorStructureVerifierV1(
        transport=_FixtureTransport(DocumentParserActionV1.PDF_STRUCTURE_VERIFY, result),
        pdf_structure_runtime_identity_digest=_PARSER_DIGEST,
    ).verify(reader=_MemoryReader(item.size_bytes), item=item)

    assert (
        evidence.structure_valid,
        evidence.encrypted,
        evidence.active_content,
        evidence.embedded_content,
        evidence.page_count,
    ) == expected


def test_pikepdf_adapter_rejects_parser_structure_success_not_supported_by_facts() -> None:
    """验证结构事实不支持时拒绝解析器声称的成功结果。"""
    item = _item(ImportMediaTypeV1.TEXT_PDF)
    result = _pdf_structure_result(
        item,
        parse_exit_code=3,
        page_count=0,
        structure_valid=True,
        object_inventory_digest=None,
    )
    with pytest.raises(Exception, match="pdf_structure_result_unverifiable"):
        PikepdfDescriptorStructureVerifierV1(
            transport=_FixtureTransport(DocumentParserActionV1.PDF_STRUCTURE_VERIFY, result),
            pdf_structure_runtime_identity_digest=_PARSER_DIGEST,
        ).verify(reader=_MemoryReader(item.size_bytes), item=item)


def _classification_binding(item: ImportObjectV1) -> DetectedDocumentFormatBindingV1:
    """形成解析端口要求的分类摘要绑定。"""

    return DetectedDocumentFormatBindingV1(
        media_type=item.media_type,
        source_byte_digest=item.sha256,
        probe_inventory_digest=_PROBE_DIGEST,
        container_inventory_digest=_CONTAINER_DIGEST if item.media_type.is_ooxml else None,
    )


@pytest.mark.parametrize(("media_type", "media_count"), [
    (media, count) for media in ImportMediaTypeV1 for count in ((1,) if media.is_image else (0, 2))
])
def test_parser_adapter_returns_only_streaming_provisional_candidate(
    media_type: ImportMediaTypeV1,
    media_count: int,
) -> None:
    """验证解析器适配器只返回经流式读取形成的临时候选。"""
    item = _item(media_type)
    payload = b"provisional-parser-output"
    output = _CandidateFixture(payload=payload, media_type=media_type)
    transport = _FixtureTransport(
        DocumentParserActionV1.DOCLING_PARSE,
        _parser_result(item, payload) | {"media_count": media_count},
        output=output,
    )
    parser = DoclingDescriptorParserV1(
        transport=transport,
        parser_identity_digest=_PARSER_DIGEST,
        parser_policy_digest=_POLICY_DIGEST,
    )

    with parser.open_candidate(
        reader=_MemoryReader(item.size_bytes),
        item=item,
        detected_format=_classification_binding(item),
    ) as candidate:
        stable_candidate: StableObjectReaderPort = candidate
        assert stable_candidate.descriptor == output.descriptor
        assert stable_candidate.size_bytes == len(payload)
        assert b"".join(stable_candidate.iter_chunks(chunk_size=7)) == payload
        assert candidate.metadata.output_digest == _digest(payload)
        assert candidate.metadata.output_size_bytes == stable_candidate.size_bytes
        assert candidate.metadata.media_count == media_count
        assert transport.arguments is not None
        assert transport.arguments["file_timeout_seconds"] == 600
        assert transport.arguments["ocr_enabled"] is False
        assert "relative_path" not in transport.arguments

    assert output.closed


@pytest.mark.parametrize(
    "metadata_change",
    [
        pytest.param({"output_digest": _digest(b"other")}, id="digest"),
        pytest.param({"output_size_bytes": 1}, id="size"),
    ],
)
def test_parser_rejects_metadata_that_differs_from_stable_output(
    metadata_change: Mapping[str, object],
) -> None:
    """候选建立前必须把已认证控制元数据与实际输出再次绑定。"""

    item = _item(ImportMediaTypeV1.DOCX)
    payload = b"provisional-parser-output"
    output = _CandidateFixture(payload=payload)
    result = {**_parser_result(item, payload), **metadata_change}
    parser = DoclingDescriptorParserV1(
        transport=_FixtureTransport(DocumentParserActionV1.DOCLING_PARSE, result, output=output),
        parser_identity_digest=_PARSER_DIGEST,
        parser_policy_digest=_POLICY_DIGEST,
    )

    with (
        pytest.raises(DocumentParserProtocolFailure, match="docling_output_identity_mismatch"),
        parser.open_candidate(
            reader=_MemoryReader(item.size_bytes),
            item=item,
            detected_format=_classification_binding(item),
        ),
    ):
        pass
    assert output.closed


@pytest.mark.parametrize(
    ("media_type", "changes", "failure_code"),
    [
        pytest.param(ImportMediaTypeV1.TEXT_PDF, {"page_count": 2_001}, "structure_limit"),
        pytest.param(ImportMediaTypeV1.XLSX, {"sheet_count": 201}, "structure_limit"),
        pytest.param(ImportMediaTypeV1.DOCX, {"relationship_count": 10_001}, "relationship_limit"),
        pytest.param(ImportMediaTypeV1.DOCX, {"table_count": 2}, "structure_limit"),
        pytest.param(ImportMediaTypeV1.DOCX, {"state": "complete"}, "parse_unverifiable"),
        pytest.param(ImportMediaTypeV1.PNG, {"media_count": 0}, "structure_limit"),
        pytest.param(ImportMediaTypeV1.JPEG, {"media_count": 2}, "structure_limit"),
    ],
)
def test_parser_partial_or_over_limit_result_closes_output(
    media_type: ImportMediaTypeV1,
    changes: Mapping[str, object],
    failure_code: str,
) -> None:
    """验证解析结果不完整或超限时关闭输出句柄并失败。"""
    item = _item(media_type)
    payload = b"provisional"
    output = _CandidateFixture(payload=payload)
    result = {**_parser_result(item, payload), **changes}
    parser = DoclingDescriptorParserV1(
        transport=_FixtureTransport(DocumentParserActionV1.DOCLING_PARSE, result, output=output),
        parser_identity_digest=_PARSER_DIGEST,
        parser_policy_digest=_POLICY_DIGEST,
    )

    with (
        pytest.raises(DocumentParserExecutionFailure, match=failure_code),
        parser.open_candidate(
            reader=_MemoryReader(item.size_bytes),
            item=item,
            detected_format=_classification_binding(item),
        ),
    ):
        pass
    assert output.closed


@pytest.mark.skipif(
    os.name != "posix" or not hasattr(socket, "SO_PEERCRED"),
    reason="需要 Linux SO_PEERCRED 合同",
)
@pytest.mark.parametrize(
    ("pid", "uid", "gid", "accepted"),
    [(123, 10020, 10020, True), (0, 10020, 10020, True),
     (-1, 10020, 10020, False), (0, 10023, 10020, False), (0, 10020, 10023, False)],
)
def test_document_parser_worker_rejects_unauthorized_parent_peer(
    pid: int, uid: int, gid: int, accepted: bool,
) -> None:
    """跨 namespace 的零 PID 仍核真实身份，拒绝负 PID 或任一错误 UID/GID。

    参数:
        pid（int）表示内核 peer PID 的正值、不可见零值或非法负值。
        uid（int）表示实际 peer UID，必须等于唯一父工作身份。
        gid（int）表示实际 peer GID，不能以正确 UID 替代组身份。
        accepted（bool）表示这组内核身份是否符合原认证边界。
    """

    import struct

    from knowledge_base.workers import document_parser_once as worker_module

    class _UnauthorizedPeerSocket:
        @staticmethod
        def getsockopt(_level: int, _kind: int, _size: int) -> bytes:
            return struct.pack("3i", pid, uid, gid)

    if accepted:
        # 故障注入替身：只实现 getsockopt，以受控内核身份覆盖跨 namespace 的零 PID 投影。
        worker_module._require_parent_peer(cast(socket.socket, _UnauthorizedPeerSocket()))
        return

    with pytest.raises(
        worker_module.DocumentParserRuntimeFailure,
        match="document_parser_parent_not_permitted",
    ):
        # 故障注入替身：将受控运行时值收窄为当前受测边界所需的接口。
        worker_module._require_parent_peer(cast(socket.socket, _UnauthorizedPeerSocket()))
