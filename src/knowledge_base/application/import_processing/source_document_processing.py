"""按原始扫描、格式分类、无网络解析的固定顺序处理一个来源文件。"""

from __future__ import annotations

import hmac
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Protocol, runtime_checkable

from knowledge_base.application.import_processing.format_classifier import (
    FileFormatDetectionResultV1,
    FileFormatDetectionStateV1,
)
from knowledge_base.domain.foundation.canonical import is_sha256_v1
from knowledge_base.domain.import_processing.diagnostics import DocumentIssueV1, ImportDiagnosticV1
from knowledge_base.domain.import_processing.imports import ImportObjectV1
from knowledge_base.ports.document_processing import (
    DetectedDocumentFormatBindingV1,
    DocumentContentRejected,
    DocumentParseCandidateMetadataV1,
    DocumentParseCandidatePort,
    DocumentParserPort,
    DocumentProcessingFailure,
    MalwareScannerPort,
    MalwareScanResultV1,
    MalwareScanStageV1,
)
from knowledge_base.ports.imports import StableObjectReaderPort

__all__ = [
    "ClassifiedDocumentParseCandidateV1",
    "SourceDocumentProcessingRejected",
    "SourceDocumentProcessingUnverifiable",
    "SourceDocumentRawScanClassifyParseV1",
]


class _FormatClassifierPort(Protocol):
    """来源文件格式分类器在本用例中的最小调用面。"""

    def classify(
        self,
        *,
        reader: StableObjectReaderPort,
        item: ImportObjectV1,
    ) -> FileFormatDetectionResultV1:
        """返回由稳定文件句柄得到的格式与结构证据。"""

        ...


class SourceDocumentProcessingRejected(RuntimeError):
    """文件内容或格式明确不允许进入后续资料处理。"""

    def __init__(self, failure_codes: tuple[str, ...], *, diagnostics: tuple[ImportDiagnosticV1, ...] = ()) -> None:
        """保存规范排序的明确拒绝原因，供整包失败记录使用。

        参数:
            failure_codes（tuple[str, ...]）表示不含路径或正文的稳定拒绝码非空元组。
        """

        super().__init__(failure_codes[0])
        self.failure_codes = failure_codes
        self.diagnostics = diagnostics


class SourceDocumentProcessingUnverifiable(RuntimeError):
    """扫描、分类或解析边界不完整，不能把未知状态当作允许。"""

    def __init__(self, failure_code: str, *, diagnostics: tuple[ImportDiagnosticV1, ...] = ()) -> None:
        super().__init__(failure_code)
        self.diagnostics = diagnostics


@dataclass(frozen=True, slots=True)
class ClassifiedDocumentParseCandidateV1:
    """格式证据与同一来源绑定的流式解析候选。"""

    classification: FileFormatDetectionResultV1
    candidate: DocumentParseCandidatePort


@runtime_checkable
class _RuntimeDocumentParseCandidatePort(DocumentParseCandidatePort, Protocol):
    """为适配器返回值提供仅用于边界检查的运行时协议。"""


class SourceDocumentRawScanClassifyParseV1:
    """所有支持格式共用原始扫描、分类和解析三个内容处理阶段。

    原始扫描和解析由两个显式方法分开，使包级数据库阶段能在全部对象完成原始
    扫描后才进入解析。返回对象仍是流式候选；规范化内容复扫、内容安全检查、
    正式文档解析结果和内容存储属于后续阶段，不能在这里提前采信。
    """

    def __init__(
        self,
        *,
        malware_scanner: MalwareScannerPort,
        format_classifier: _FormatClassifierPort,
        document_parser: DocumentParserPort,
    ) -> None:
        """绑定必须依次调用且自行验证当前运行身份的三个窄端口。

        参数:
            malware_scanner（MalwareScannerPort）表示流式扫描完整原始对象的 ClamAV 端口。
            format_classifier（_FormatClassifierPort）表示从稳定句柄识别并深验文件格式的端口。
            document_parser（DocumentParserPort）表示为已确认格式打开无网络解析候选的端口。
        """

        self._malware_scanner = malware_scanner
        self._format_classifier = format_classifier
        self._document_parser = document_parser
        self._raw_scan_binding: tuple[str, str, int, MalwareScanResultV1] | None = None
        self._parse_opened = False

    def scan_raw(
        self,
        *,
        reader: StableObjectReaderPort,
        item: ImportObjectV1,
    ) -> MalwareScanResultV1:
        """完整扫描一个来源对象，并保存后续解析必须复核的字节身份。

        参数:
            reader（StableObjectReaderPort）表示保持来源文件身份稳定的流式读取端口。
            item（ImportObjectV1）表示清单锁定的来源对象引用、长度和 SHA-256。

        返回:
            MalwareScanResultV1: 覆盖完整原始对象且与预期摘要绑定的恶意内容扫描结果。
        """

        if self._raw_scan_binding is not None:
            raise SourceDocumentProcessingUnverifiable("raw_malware_scan_reused")
        reader.verify_unchanged()
        scan = self._malware_scanner.scan(
            reader=reader,
            expected_digest=item.sha256,
            stage=MalwareScanStageV1.RAW,
        )
        self._require_complete_raw_scan(scan, reader=reader, item=item)
        reader.verify_unchanged()
        self._raw_scan_binding = (
            item.source_object_ref,
            item.sha256,
            item.size_bytes,
            scan,
        )
        return scan

    @contextmanager
    def open_classified_candidate(
        self,
        *,
        reader: StableObjectReaderPort,
        item: ImportObjectV1,
    ) -> Iterator[ClassifiedDocumentParseCandidateV1]:
        """在已完成原始扫描后分类并打开同一来源的流式解析候选。

        参数:
            reader（StableObjectReaderPort）表示与原始扫描阶段相同且仍未变化的来源句柄。
            item（ImportObjectV1）表示当前句柄必须匹配的清单来源对象。

        产出:
            ClassifiedDocumentParseCandidateV1: 仅产生一个格式已确认并保持打开的解析候选。
        """

        binding = self._raw_scan_binding
        if binding is None:
            raise SourceDocumentProcessingUnverifiable("raw_malware_scan_missing")
        if self._parse_opened:
            raise SourceDocumentProcessingUnverifiable("document_parse_reused")
        source_object_ref, source_digest, source_size, _scan = binding
        if (
            source_object_ref != item.source_object_ref
            or not hmac.compare_digest(source_digest, item.sha256)
            or source_size != item.size_bytes
            or reader.size_bytes != item.size_bytes
        ):
            raise SourceDocumentProcessingUnverifiable("raw_malware_scan_binding_mismatch")
        self._parse_opened = True
        reader.verify_unchanged()
        classification = self._format_classifier.classify(reader=reader, item=item)
        classification_binding = self._require_accepted_classification(classification, item=item)
        reader.verify_unchanged()

        with self._open_parser_candidate(
            reader=reader,
            item=item,
            detected_format=classification_binding,
        ) as candidate:
            if not isinstance(candidate, _RuntimeDocumentParseCandidatePort):
                raise SourceDocumentProcessingUnverifiable("document_parser_result_invalid")
            self._require_candidate_identity(
                candidate.metadata,
                item=item,
                detected_format=classification_binding,
            )
            candidate.verify_unchanged()
            try:
                yield ClassifiedDocumentParseCandidateV1(
                    classification=classification,
                    candidate=candidate,
                )
            finally:
                candidate.verify_unchanged()
                reader.verify_unchanged()

    @contextmanager
    def _open_parser_candidate(
        self, *, reader: StableObjectReaderPort, item: ImportObjectV1,
        detected_format: DetectedDocumentFormatBindingV1,
    ) -> Iterator[DocumentParseCandidatePort]:
        """由父进程给安全解析诊断绑定清单文件，不相信子进程自报文件路径。"""
        try:
            with self._document_parser.open_candidate(
                reader=reader, item=item, detected_format=detected_format,
            ) as candidate:
                yield candidate
        except DocumentContentRejected as error:
            if error.issue is None:
                raise
            raise SourceDocumentProcessingRejected(error.failure_codes, diagnostics=(
                ImportDiagnosticV1("parsing", item.relative_path, error.issue),
            )) from error
        except DocumentProcessingFailure as error:
            issue = error.issue or DocumentIssueV1("document_parser_task_failed")
            raise SourceDocumentProcessingUnverifiable(error.failure_code, diagnostics=(
                ImportDiagnosticV1("parsing", item.relative_path, issue),
            )) from error

    @staticmethod
    def _require_candidate_identity(
        metadata: DocumentParseCandidateMetadataV1,
        *,
        item: ImportObjectV1,
        detected_format: DetectedDocumentFormatBindingV1,
    ) -> None:
        """拒绝解析候选与来源文件或格式分类证据换绑。"""

        if not isinstance(metadata, DocumentParseCandidateMetadataV1):
            raise SourceDocumentProcessingUnverifiable("document_parser_metadata_invalid")
        if (
            not is_sha256_v1(metadata.input_digest)
            or not is_sha256_v1(metadata.probe_inventory_digest)
            or (
                metadata.container_inventory_digest is not None
                and not is_sha256_v1(metadata.container_inventory_digest)
            )
            or not is_sha256_v1(metadata.parser_identity_digest)
            or not is_sha256_v1(metadata.parser_policy_digest)
            or not is_sha256_v1(metadata.output_digest)
            or type(metadata.output_size_bytes) is not int
            or metadata.output_size_bytes <= 0
            or metadata.source_object_ref != item.source_object_ref
            or not hmac.compare_digest(metadata.input_digest, item.sha256)
            or metadata.media_type is not item.media_type
            or not hmac.compare_digest(
                metadata.probe_inventory_digest,
                detected_format.probe_inventory_digest,
            )
            or metadata.container_inventory_digest != detected_format.container_inventory_digest
        ):
            raise SourceDocumentProcessingUnverifiable("document_parser_identity_mismatch")

    def _require_complete_raw_scan(
        self,
        scan: MalwareScanResultV1,
        *,
        reader: StableObjectReaderPort,
        item: ImportObjectV1,
    ) -> None:
        """拒绝扫描阶段、输入身份或本次运行证据不完整的结果。"""

        if not isinstance(scan, MalwareScanResultV1):
            raise SourceDocumentProcessingUnverifiable("raw_malware_scan_result_invalid")
        if (
            scan.stage is not MalwareScanStageV1.RAW
            or scan.input_size_bytes != reader.size_bytes
            or scan.input_size_bytes != item.size_bytes
            or not _is_utc_datetime(scan.single_postgresql_observed_at)
            or not hmac.compare_digest(scan.input_digest, item.sha256)
            or not all(
                is_sha256_v1(value)
                for value in (
                    scan.scanner_identity_digest,
                    scan.malware_signature_operation_identity_digest,
                    scan.signature_inventory_digest,
                    scan.scanner_binding_record_digest,
                )
            )
        ):
            raise SourceDocumentProcessingUnverifiable("raw_malware_scan_incomplete")

    @staticmethod
    def _require_accepted_classification(
        classification: FileFormatDetectionResultV1,
        *,
        item: ImportObjectV1,
    ) -> DetectedDocumentFormatBindingV1:
        """只把无发现码且与清单完全一致的 accepted 证据交给解析器。"""

        if not isinstance(classification, FileFormatDetectionResultV1):
            raise SourceDocumentProcessingUnverifiable("format_classification_result_invalid")
        if classification.status is FileFormatDetectionStateV1.REJECTED:
            codes = classification.finding_codes or ("format_rejected",)
            issues = classification.issues or tuple(DocumentIssueV1(code) for code in classification.finding_codes)
            raise SourceDocumentProcessingRejected(codes, diagnostics=tuple(
                ImportDiagnosticV1("classifying", item.relative_path, issue) for issue in issues[:16]
            ))
        if classification.status is not FileFormatDetectionStateV1.ACCEPTED:
            issues = classification.issues or (DocumentIssueV1("classifier_error"),)
            raise SourceDocumentProcessingUnverifiable("format_classification_unverifiable", diagnostics=tuple(
                ImportDiagnosticV1("classifying", item.relative_path, issue) for issue in issues[:16]
            ))
        container_required = item.media_type.is_ooxml
        if (
            classification.finding_codes
            or classification.declared_media_type is not item.media_type
            or classification.detected_media_type is not item.media_type
            or classification.source_byte_digest is None
            or not hmac.compare_digest(classification.source_byte_digest, item.sha256)
            or not is_sha256_v1(classification.probe_inventory_digest)
            or (classification.container_inventory_digest is not None) is not container_required
            or (
                classification.container_inventory_digest is not None
                and not is_sha256_v1(classification.container_inventory_digest)
            )
        ):
            raise SourceDocumentProcessingUnverifiable("format_classification_identity_mismatch")
        return DetectedDocumentFormatBindingV1(
            media_type=classification.detected_media_type,
            source_byte_digest=classification.source_byte_digest,
            probe_inventory_digest=classification.probe_inventory_digest,
            container_inventory_digest=classification.container_inventory_digest,
        )


def _is_utc_datetime(value: object) -> bool:
    """判断扫描时间是否为 PostgreSQL 适配器返回的零偏移时间值。"""

    return isinstance(value, datetime) and value.tzinfo is not None and value.utcoffset() == timedelta(0)
