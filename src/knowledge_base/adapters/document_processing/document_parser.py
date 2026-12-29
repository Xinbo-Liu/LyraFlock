"""验证一次性文档解析任务的中立结果，并向应用暴露稳定候选。"""

from __future__ import annotations

import hmac
from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from hashlib import sha256
from typing import Final

from agent_contracts.knowledge.primitives import KnowledgeContractError, canonical_json_bytes_v1
from knowledge_base.application.import_processing.format_classifier import (
    PDFStructureEvidenceV1,
    PDFStructureVerificationError,
    PDFStructureVerificationTimeout,
)
from knowledge_base.domain.foundation.canonical import is_sha256_v1
from knowledge_base.domain.import_processing.document_parser import DocumentParserActionV1
from knowledge_base.domain.import_processing.imports import ImportMediaTypeV1, ImportObjectV1
from knowledge_base.ports.document_processing import (
    DetectedDocumentFormatBindingV1,
    DoclingTaskTransportPort,
    DocumentParseCandidateMetadataV1,
    DocumentParseCandidatePort,
    DocumentParserOutputPort,
    DocumentParserPort,
    DocumentProcessingFailure,
)
from knowledge_base.ports.imports import StableObjectReaderPort

__all__ = [
    "DocumentParserExecutionFailure",
    "DocumentParserProtocolFailure",
    "DocumentParserTimeout",
    "DoclingDescriptorParserV1",
    "PikepdfDescriptorStructureVerifierV1",
]

_READ_CHUNK_BYTES: Final[int] = 1_048_576
_RAW_FILE_MAXIMUM_BYTES: Final[int] = 104_857_600
_DOCLING_TIMEOUT_SECONDS: Final[int] = 600
_PARSER_OUTPUT_MAXIMUM_BYTES: Final[int] = 524_288_000
_PDF_MAXIMUM_PAGES: Final[int] = 2_000
_XLSX_MAXIMUM_SHEETS: Final[int] = 200
_XLSX_MAXIMUM_NONEMPTY_CELLS: Final[int] = 1_000_000
_OOXML_MAXIMUM_RELATIONSHIPS: Final[int] = 10_000
_ARCHIVE_MAXIMUM_MEMBERS: Final[int] = 10_000
_ARCHIVE_MAXIMUM_EXPANDED_BYTES: Final[int] = 1_073_741_824
_ARCHIVE_MAXIMUM_EXPANSION_RATIO: Final[int] = 100
_SAFE_INTEGER_MAXIMUM: Final[int] = (1 << 53) - 1
_DIGEST_PREFIX: Final[str] = "sha256:"


class DocumentParserProtocolFailure(RuntimeError):
    """socket、FD、身份或控制结果不满足一次性文档解析协议。"""

    def __init__(self, failure_code: str) -> None:
        """只保存稳定失败码，不附带路径、凭据或 worker 原始输出。

        参数:
            failure_code（str）表示父应用可安全登记且不含敏感上下文的协议失败码。
        """

        super().__init__(failure_code)
        self.failure_code = failure_code


class DocumentParserExecutionFailure(DocumentProcessingFailure):
    """文档解析任务完成了受控拒绝或无法形成可继续候选。"""

class DocumentParserTimeout(DocumentParserExecutionFailure):
    """本地单调时钟确认文档解析任务越过固定阶段时限。"""


class _DocumentParseCandidateV1(DocumentParseCandidatePort):
    """向应用隐藏工作任务协议，只暴露中立流式候选。"""

    def __init__(
        self,
        *,
        metadata: DocumentParseCandidateMetadataV1,
        output: DocumentParserOutputPort,
    ) -> None:
        output.verify_unchanged()
        if output.size_bytes != metadata.output_size_bytes or not hmac.compare_digest(
            output.digest,
            metadata.output_digest,
        ):
            raise DocumentParserProtocolFailure("docling_output_identity_mismatch")
        self._metadata = metadata
        self._output = output

    @property
    def metadata(self) -> DocumentParseCandidateMetadataV1:
        """返回来源绑定和有界诊断计数。"""

        return self._metadata

    @property
    def descriptor(self) -> int:
        """转发已核验的只读输出 FD，供后续扫描与内容存储复用。"""

        self._require_output_identity()
        return self._output.descriptor

    @property
    def size_bytes(self) -> int:
        """返回与解析元数据一致的底层输出精确大小。"""

        self._require_output_identity()
        return self._output.size_bytes

    def iter_chunks(self, *, chunk_size: int = _READ_CHUNK_BYTES) -> Iterator[bytes]:
        """流式转发已经按真实 FD 核对的候选字节。"""

        self._require_output_identity()
        yield from self._output.iter_chunks(chunk_size=chunk_size)
        self._require_output_identity()

    def verify_unchanged(self) -> None:
        """要求底层输出 FD 身份仍与传输完成时一致。"""

        self._output.verify_unchanged()
        self._require_output_identity()

    def _require_output_identity(self) -> None:
        """保持控制元数据与实际稳定输出的摘要、大小精确一致。"""

        if self._output.size_bytes != self._metadata.output_size_bytes or not hmac.compare_digest(
            self._output.digest,
            self._metadata.output_digest,
        ):
            raise DocumentParserProtocolFailure("docling_output_identity_mismatch")


class PikepdfDescriptorStructureVerifierV1:
    """通过隔离的 pikepdf 对象模型深检 PDF，并由父进程重算结构检查摘要。"""

    def __init__(
        self,
        *,
        transport: DoclingTaskTransportPort,
        pdf_structure_runtime_identity_digest: str,
    ) -> None:
        """绑定已由镜像构建记录核对的 PDF 结构运行时整体身份。

        参数:
            transport（DoclingTaskTransportPort）表示只执行 PDF 深层结构检查的密封 FD 任务通道。
            pdf_structure_runtime_identity_digest（str）表示 pikepdf 及依赖制品整体的 SHA-256 身份。
        """

        self._transport = transport
        self._pdf_structure_runtime_identity_digest = _require_digest(
            pdf_structure_runtime_identity_digest,
            field_name="pdf_structure_runtime_identity_digest",
        )

    def verify(
        self,
        *,
        reader: StableObjectReaderPort,
        item: ImportObjectV1,
    ) -> PDFStructureEvidenceV1:
        """不接收路径；只接受与当前来源摘要、大小和结构运行时身份一致的结果。

        参数:
            reader（StableObjectReaderPort）表示绑定当前来源身份且可稳定偏移读取的只读描述符。
            item（ImportObjectV1）表示提供预期摘要、大小与媒体类型的来源清单项。

        返回:
            PDFStructureEvidenceV1: 由工作任务事实和父进程重算清单共同证明的 PDF 结构证据。
        """

        if self._transport.action_code is not DocumentParserActionV1.PDF_STRUCTURE_VERIFY:
            raise PDFStructureVerificationError("pdf_structure_action_binding_mismatch")
        if item.media_type is not ImportMediaTypeV1.TEXT_PDF:
            raise PDFStructureVerificationError("pdf_structure_media_type_mismatch")
        if reader.size_bytes != item.size_bytes or not 0 < reader.size_bytes <= _RAW_FILE_MAXIMUM_BYTES:
            raise PDFStructureVerificationError("pdf_structure_input_limit_exceeded")
        try:
            exchange = self._transport.exchange(
                reader=reader,
                arguments={
                    "attempt_recovery": False,
                    "input_digest": item.sha256,
                    "input_size_bytes": item.size_bytes,
                    "pdf_maximum_pages": _PDF_MAXIMUM_PAGES,
                    "pdf_structure_runtime_identity_digest": self._pdf_structure_runtime_identity_digest,
                },
                expect_output=False,
            )
        except DocumentParserTimeout as error:
            raise PDFStructureVerificationTimeout("pdf_structure_timeout") from error
        except (DocumentParserExecutionFailure, DocumentParserProtocolFailure) as error:
            raise PDFStructureVerificationError("pdf_structure_unverifiable") from error
        if exchange.output is not None:
            exchange.output.close()
            raise PDFStructureVerificationError("pdf_structure_unexpected_output")
        try:
            return self._validate_result(exchange.result, item=item)
        except (KnowledgeContractError, DocumentParserProtocolFailure) as error:
            raise PDFStructureVerificationError("pdf_structure_result_unverifiable") from error

    def _validate_result(
        self,
        value: Mapping[str, object],
        *,
        item: ImportObjectV1,
    ) -> PDFStructureEvidenceV1:
        """从固定字段重新推导结构状态，拒绝 worker 自报成功与事实不一致。"""

        _require_exact_fields(
            value,
            {
                "active_content",
                "embedded_content",
                "encrypted",
                "input_digest",
                "input_size_bytes",
                "page_count",
                "pdf_structure_parse_exit_code",
                "pdf_structure_runtime_identity_digest",
                "pdf_structure_object_count",
                "pdf_structure_object_inventory_digest",
                "state",
                "structure_valid",
            },
            field_name="PDF structure result",
        )
        if (
            value["state"] != "checked"
            or value["input_digest"] != item.sha256
            or value["input_size_bytes"] != item.size_bytes
            or value["pdf_structure_runtime_identity_digest"] != self._pdf_structure_runtime_identity_digest
        ):
            raise DocumentParserProtocolFailure("pdf_structure_result_identity_mismatch")
        encrypted = _require_boolean(value["encrypted"], field_name="encrypted")
        active = _require_boolean(value["active_content"], field_name="active_content")
        embedded = _require_boolean(value["embedded_content"], field_name="embedded_content")
        reported_valid = _require_boolean(value["structure_valid"], field_name="structure_valid")
        page_count = _require_nonnegative_integer(value["page_count"], field_name="PDF structure page_count")
        raw_exit_code = value["pdf_structure_parse_exit_code"]
        parse_exit_code = (
            None
            if raw_exit_code is None
            else _require_nonnegative_integer(raw_exit_code, field_name="PDF structure parse exit code")
        )
        object_count = _require_nonnegative_integer(
            value["pdf_structure_object_count"],
            field_name="PDF structure object_count",
        )
        raw_inventory = value["pdf_structure_object_inventory_digest"]
        inventory_digest = (
            None
            if raw_inventory is None
            else _require_digest(raw_inventory, field_name="pdf_structure_object_inventory_digest")
        )
        derived_valid = (
            parse_exit_code == 0 and inventory_digest is not None and 0 < page_count <= 2_000
            and 0 < object_count <= 1_000_000
        )
        if reported_valid is not derived_valid:
            raise DocumentParserProtocolFailure("pdf_structure_result_state_mismatch")
        if encrypted:
            valid_shape = (
                parse_exit_code is None
                and inventory_digest is None
                and page_count == 0
                and object_count == 0
                and not active
                and not embedded
            )
        elif parse_exit_code in {2, 3}:
            valid_shape = (
                inventory_digest is None and page_count <= (1 << 53) - 1
                and object_count == 0 and not active and not embedded
            )
        else:
            valid_shape = (
                parse_exit_code == 0
                and inventory_digest is not None
                and 0 < page_count <= 2_000
                and 0 < object_count <= 1_000_000
            )
        if not valid_shape:
            raise DocumentParserProtocolFailure("pdf_structure_result_shape_invalid")
        inventory = {
            "active_content": active,
            "embedded_content": embedded,
            "encrypted": encrypted,
            "input_digest": item.sha256,
            "page_count": page_count,
            "pdf_structure_parse_exit_code": parse_exit_code,
            "pdf_structure_runtime_identity_digest": self._pdf_structure_runtime_identity_digest,
            "pdf_structure_object_count": object_count,
            "pdf_structure_object_inventory_digest": inventory_digest,
            "structure_valid": derived_valid,
        }
        return PDFStructureEvidenceV1(
            structure_valid=derived_valid,
            encrypted=encrypted,
            active_content=active,
            embedded_content=embedded,
            page_count=page_count,
            structure_inventory_digest=_sha256_digest(canonical_json_bytes_v1(inventory)),
        )


class DoclingDescriptorParserV1(DocumentParserPort):
    """把已分类来源文件交给无网络解析任务，并只返回流式未采信候选。"""

    def __init__(
        self,
        *,
        transport: DoclingTaskTransportPort,
        parser_identity_digest: str,
        parser_policy_digest: str,
    ) -> None:
        """绑定已通过环境核对的解析器制品与解析策略摘要。

        参数:
            transport（DoclingTaskTransportPort）表示只执行文档解析的密封 FD 任务通道。
            parser_identity_digest（str）表示解析器、模型与依赖制品的整体 SHA-256 身份。
            parser_policy_digest（str）表示固定解析选项和资源上限的策略 SHA-256 身份。
        """

        self._transport = transport
        self._parser_identity_digest = _require_digest(parser_identity_digest, field_name="parser_identity_digest")
        self._parser_policy_digest = _require_digest(parser_policy_digest, field_name="parser_policy_digest")

    @contextmanager
    def open_candidate(
        self,
        *,
        reader: StableObjectReaderPort,
        item: ImportObjectV1,
        detected_format: DetectedDocumentFormatBindingV1,
    ) -> Iterator[DocumentParseCandidatePort]:
        """不传路径；核对真实输出摘要，但不采信 worker 自报的材料或完整性。

        参数:
            reader（StableObjectReaderPort）表示绑定当前来源身份且可稳定偏移读取的只读描述符。
            item（ImportObjectV1）表示提供预期摘要、大小与媒体类型的来源清单项。
            detected_format（DetectedDocumentFormatBindingV1）表示父进程确认的格式与容器证据绑定。

        产出:
            DocumentParseCandidatePort: 只在上下文内持有工作任务输出 FD 的未采信流式候选。
        """

        if self._transport.action_code is not DocumentParserActionV1.DOCLING_PARSE:
            raise DocumentParserProtocolFailure("docling_action_binding_mismatch")
        _require_detected_format_binding(detected_format, item=item)
        if reader.size_bytes != item.size_bytes or reader.size_bytes > _RAW_FILE_MAXIMUM_BYTES:
            raise DocumentParserExecutionFailure("docling_input_limit_exceeded")
        exchange = self._transport.exchange(
            reader=reader,
            arguments={
                "source_object_ref": item.source_object_ref,
                "input_digest": item.sha256,
                "input_size_bytes": item.size_bytes,
                "media_type": item.media_type.value,
                "probe_inventory_digest": detected_format.probe_inventory_digest,
                "container_inventory_digest": detected_format.container_inventory_digest,
                "parser_identity_digest": self._parser_identity_digest,
                "parser_policy_digest": self._parser_policy_digest,
                "pdf_maximum_pages": _PDF_MAXIMUM_PAGES,
                "xlsx_maximum_sheets": _XLSX_MAXIMUM_SHEETS,
                "xlsx_maximum_nonempty_cells": _XLSX_MAXIMUM_NONEMPTY_CELLS,
                "archive_maximum_members": _ARCHIVE_MAXIMUM_MEMBERS,
                "archive_maximum_expanded_bytes": _ARCHIVE_MAXIMUM_EXPANDED_BYTES,
                "archive_maximum_expansion_ratio": _ARCHIVE_MAXIMUM_EXPANSION_RATIO,
                "file_timeout_seconds": _DOCLING_TIMEOUT_SECONDS,
                "canonical_output_maximum_bytes": _PARSER_OUTPUT_MAXIMUM_BYTES,
                "ocr_enabled": False,
                "plugins_enabled": False,
                "runtime_download_enabled": False,
            },
            expect_output=True,
        )
        output = exchange.output
        if output is None:
            raise DocumentParserProtocolFailure("docling_output_missing")
        try:
            metadata = _validate_parser_result_metadata(
                exchange.result,
                item=item,
                detected_format=detected_format,
                parser_identity_digest=self._parser_identity_digest,
                parser_policy_digest=self._parser_policy_digest,
            )
            candidate = _DocumentParseCandidateV1(metadata=metadata, output=output)
            candidate.verify_unchanged()
            yield candidate
            candidate.verify_unchanged()
        finally:
            output.close()


def _validate_parser_result_metadata(
    value: Mapping[str, object],
    *,
    item: ImportObjectV1,
    detected_format: DetectedDocumentFormatBindingV1,
    parser_identity_digest: str,
    parser_policy_digest: str,
) -> DocumentParseCandidateMetadataV1:
    """只核对任务完成、来源绑定和冻结资源上限，不形成正式完整性结论。"""

    _require_exact_fields(
        value,
        {
            "state",
            "input_digest",
            "media_type",
            "parser_identity_digest",
            "parser_policy_digest",
            "output_digest",
            "output_size_bytes",
            "page_count",
            "part_count",
            "block_count",
            "table_count",
            "media_count",
            "sheet_count",
            "nonempty_cell_count",
            "relationship_count",
        },
        field_name="Docling result",
    )
    if value["state"] == "timeout":
        raise DocumentParserTimeout("docling_parse_timeout")
    if value["state"] != "candidate_ready":
        raise DocumentParserExecutionFailure("docling_parse_unverifiable")
    if (
        value["input_digest"] != item.sha256
        or value["media_type"] != item.media_type.value
        or value["parser_identity_digest"] != parser_identity_digest
        or value["parser_policy_digest"] != parser_policy_digest
    ):
        raise DocumentParserProtocolFailure("docling_result_identity_mismatch")
    output_digest = _require_digest(value["output_digest"], field_name="Docling output_digest")
    output_size = _require_nonnegative_integer(value["output_size_bytes"], field_name="Docling output_size_bytes")
    pages = _require_nonnegative_integer(value["page_count"], field_name="Docling page_count")
    parts = _require_nonnegative_integer(value["part_count"], field_name="Docling part_count")
    blocks = _require_nonnegative_integer(value["block_count"], field_name="Docling block_count")
    tables = _require_nonnegative_integer(value["table_count"], field_name="Docling table_count")
    media = _require_nonnegative_integer(value["media_count"], field_name="Docling media_count")
    sheets = _require_nonnegative_integer(value["sheet_count"], field_name="Docling sheet_count")
    cells = _require_nonnegative_integer(value["nonempty_cell_count"], field_name="Docling nonempty_cell_count")
    relationships = _require_nonnegative_integer(value["relationship_count"], field_name="Docling relationship_count")
    if relationships > _OOXML_MAXIMUM_RELATIONSHIPS:
        raise DocumentParserExecutionFailure("docling_relationship_limit_exceeded")
    if item.media_type is ImportMediaTypeV1.TEXT_PDF:
        valid = 1 <= pages <= _PDF_MAXIMUM_PAGES and parts == 0 and sheets == 0 and cells == 0 and relationships == 0
    elif item.media_type.is_image:
        valid = pages == media == 1 and parts == sheets == cells == relationships == tables == 0
    elif item.media_type is ImportMediaTypeV1.DOCX:
        # 直接嵌入的 XLSX 共享原 Word 的资源预算和候选身份。
        valid = (pages == 0 and parts > 0 and sheets <= _XLSX_MAXIMUM_SHEETS
                 and cells <= _XLSX_MAXIMUM_NONEMPTY_CELLS and (sheets > 0 or cells == 0))
    else:
        valid = (
            pages == 0
            and parts == sheets
            and 1 <= sheets <= _XLSX_MAXIMUM_SHEETS
            and cells <= _XLSX_MAXIMUM_NONEMPTY_CELLS
        )
    # 图片不形成文字块；媒体数量与规范文字块独立，表格仍属于规范块。
    if not valid or blocks < 1 or tables > blocks:
        raise DocumentParserExecutionFailure("docling_structure_limit_exceeded")
    return DocumentParseCandidateMetadataV1(
        source_object_ref=item.source_object_ref,
        input_digest=item.sha256,
        media_type=item.media_type,
        probe_inventory_digest=detected_format.probe_inventory_digest,
        container_inventory_digest=detected_format.container_inventory_digest,
        parser_identity_digest=parser_identity_digest,
        parser_policy_digest=parser_policy_digest,
        output_digest=output_digest,
        output_size_bytes=output_size,
        page_count=pages,
        part_count=parts,
        block_count=blocks,
        table_count=tables,
        media_count=media,
        sheet_count=sheets,
        nonempty_cell_count=cells,
        relationship_count=relationships,
    )


def _require_detected_format_binding(
    value: DetectedDocumentFormatBindingV1,
    *,
    item: ImportObjectV1,
) -> None:
    """解析前再次确认格式、来源摘要及容器盘点摘要形态。"""

    if not isinstance(value, DetectedDocumentFormatBindingV1):
        raise KnowledgeContractError("detected document format binding 无效")
    _require_digest(value.source_byte_digest, field_name="detected_format.source_byte_digest")
    _require_digest(value.probe_inventory_digest, field_name="detected_format.probe_inventory_digest")
    if value.container_inventory_digest is not None:
        _require_digest(
            value.container_inventory_digest,
            field_name="detected_format.container_inventory_digest",
        )
    expected_container = item.media_type.is_ooxml
    if (
        value.media_type is not item.media_type
        or value.source_byte_digest != item.sha256
        or (value.container_inventory_digest is not None) is not expected_container
    ):
        raise DocumentParserProtocolFailure("docling_detected_format_binding_mismatch")


def _sha256_digest(value: bytes) -> str:
    """形成带算法前缀的完整字节摘要。"""

    return _DIGEST_PREFIX + sha256(value).hexdigest()


def _require_digest(value: object, *, field_name: str) -> str:
    """返回规范小写 SHA-256 文本。"""

    if not is_sha256_v1(value):
        raise KnowledgeContractError(f"{field_name} 必须是规范 SHA-256 文本")
    return value


def _require_nonnegative_integer(value: object, *, field_name: str) -> int:
    """返回 JSON 安全范围内的非布尔无符号整数。"""

    if type(value) is not int or not 0 <= value <= _SAFE_INTEGER_MAXIMUM:
        raise DocumentParserProtocolFailure(f"{field_name}_invalid")
    return value


def _require_boolean(value: object, *, field_name: str) -> bool:
    """返回真实 JSON 布尔值，拒绝整数及其他 truthy 值。"""

    if type(value) is not bool:
        raise DocumentParserProtocolFailure(f"PDF structure {field_name}_invalid")
    return value


def _require_exact_fields(
    value: Mapping[str, object],
    expected: set[str],
    *,
    field_name: str,
) -> None:
    """拒绝缺字段、额外字段和兼容扩展。"""

    if set(value) != expected:
        raise DocumentParserProtocolFailure(f"{field_name}_fields_invalid")
