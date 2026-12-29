"""在稳定文件句柄上验证文件摘要、声明格式及原件结构。"""

from __future__ import annotations

import io
import os
import struct
import unicodedata
import zipfile
from collections.abc import Buffer, Mapping, Sequence
from dataclasses import dataclass
from enum import StrEnum
from hashlib import sha256
from typing import Final, Protocol
from urllib.parse import unquote
from xml.etree import ElementTree

from agent_contracts.knowledge.primitives import canonical_json_bytes_v1
from knowledge_base.application.import_processing.link_targets import static_link_target_allowed_v1
from knowledge_base.application.import_processing.ooxml_comments import validate_static_comment_vml_v1
from knowledge_base.application.import_processing.ooxml_package import (
    EMBEDDED_PACKAGE_RELATIONSHIP_TYPE,
    MAXIMUM_EMBEDDED_WORKBOOK_BYTES,
    OOXMLPackageV1,
    OOXMLPartError,
    PackageContentTypesV1,
    normalize_part_name_v1,
)
from knowledge_base.application.import_processing.safe_xml import XmlContentError
from knowledge_base.domain.foundation.canonical import is_sha256_v1
from knowledge_base.domain.import_processing.diagnostics import DocumentIssueV1
from knowledge_base.domain.import_processing.imports import ImportMediaTypeV1, ImportObjectV1
from knowledge_base.ports.imports import StableObjectReaderPort

__all__ = [
    "FileFormatDetectionResultV1",
    "FileFormatDetectionStateV1",
    "DeterministicFileFormatClassifierV1",
    "PDFStructureEvidenceV1",
    "PDFStructureVerificationError",
    "PDFStructureVerificationTimeout",
    "PDFStructureVerifierPort",
]

_PDF_HEADER: Final[bytes] = ImportMediaTypeV1.TEXT_PDF.header_prefix
_ZIP_LOCAL_HEADER: Final[bytes] = ImportMediaTypeV1.DOCX.header_prefix
_ZIP_EOCD: Final[bytes] = b"PK\x05\x06"
_ZIP_EOCD_MINIMUM_BYTES: Final[int] = 22
_ZIP_MAXIMUM_COMMENT_BYTES: Final[int] = 65_535
_ARCHIVE_MAXIMUM_MEMBERS: Final[int] = 10_000
_ARCHIVE_MAXIMUM_EXPANDED_BYTES: Final[int] = 1_073_741_824
_ARCHIVE_MAXIMUM_EXPANSION_RATIO: Final[int] = 100
_XML_CHUNK_BYTES: Final[int] = 65_536
_OOXML_MAXIMUM_PARSED_XML_BYTES: Final[int] = _ARCHIVE_MAXIMUM_EXPANDED_BYTES
_OOXML_MAXIMUM_SEMANTIC_ELEMENTS_PER_XML: Final[int] = _ARCHIVE_MAXIMUM_MEMBERS
_OOXML_MAXIMUM_RELATIONSHIPS: Final[int] = _ARCHIVE_MAXIMUM_MEMBERS
_CONTENT_TYPES_PART: Final[str] = "[Content_Types].xml"
_ROOT_RELATIONSHIPS_PART: Final[str] = "_rels/.rels"
_FORBIDDEN_RELATIONSHIP_TYPE_FINDINGS: Final[Mapping[str, str]] = {
    "activexcontrol": "ooxml_activex_detected",
    "activexcontrolbinary": "ooxml_activex_detected",
    "connection": "ooxml_external_relationship_detected",
    "connections": "ooxml_external_relationship_detected",
    "control": "ooxml_activex_detected",
    "externallink": "ooxml_external_relationship_detected",
    "externallinkpath": "ooxml_external_relationship_detected",
    "oleobject": "ooxml_ole_detected",
    "package": "ooxml_embedding_detected",
    "querytable": "ooxml_external_relationship_detected",
    "vbaproject": "ooxml_macro_detected",
    "vbaprojectsignature": "ooxml_macro_detected",
    "vbaprojectsignatureagile": "ooxml_macro_detected",
    "vbaprojectsignaturev3": "ooxml_macro_detected",
    "wordvbadata": "ooxml_macro_detected",
    "wordmacrocache": "ooxml_macro_detected",
    "xlmacrosheet": "ooxml_macro_detected",
    "xlintlmacrosheet": "ooxml_macro_detected",
}
# Office 能力按完整媒体类型识别，普通自定义 XML 的单词不能升级为执行能力。
_FORBIDDEN_CONTENT_TYPES: Final[Mapping[str, frozenset[str]]] = {
    "ooxml_macro_detected": frozenset(value.casefold() for value in (
        "application/vnd.ms-office.vbaProject", "application/vnd.ms-office.vbaProjectSignature",
        "application/vnd.ms-office.vbaProjectSignatureAgile", "application/vnd.ms-office.vbaProjectSignatureV3",
        "application/vnd.ms-word.vbaData+xml", "application/vnd.ms-word.macroCache+xml",
        "application/vnd.ms-word.document.macroEnabled.main+xml",
        "application/vnd.ms-word.template.macroEnabledTemplate.main+xml",
        "application/vnd.ms-excel.sheet.macroEnabled.main+xml",
        "application/vnd.ms-excel.template.macroEnabled.main+xml",
        "application/vnd.ms-excel.addin.macroEnabled.main+xml",
        "application/vnd.ms-excel.sheet.binary.macroEnabled.main",
        "application/vnd.ms-excel.macrosheet+xml", "application/vnd.ms-excel.macrosheet",
        "application/vnd.ms-excel.intlmacrosheet+xml", "application/vnd.ms-excel.intlmacrosheet",
        "application/vnd.ms-powerpoint.presentation.macroEnabled.main+xml",
        "application/vnd.ms-powerpoint.template.macroEnabled.main+xml",
        "application/vnd.ms-powerpoint.slideshow.macroEnabled.main+xml",
        "application/vnd.ms-powerpoint.addin.macroEnabled.main+xml",
    )),
    "ooxml_activex_detected": frozenset({
        "application/vnd.ms-office.activex", "application/vnd.ms-office.activex+xml",
        "application/vnd.openxmlformats-officedocument.activex",
        "application/vnd.openxmlformats-officedocument.activex+xml",
    }),
    "ooxml_ole_detected": frozenset({
        "application/vnd.openxmlformats-officedocument.oleobject", "application/x-ole-storage",
    }),
    "ooxml_embedding_detected": frozenset({
        "application/vnd.openxmlformats-officedocument.embedded-package", "application/octet-stream",
    }),
    "ooxml_external_relationship_detected": frozenset({
        "application/vnd.openxmlformats-officedocument.spreadsheetml.connections+xml",
        "application/vnd.openxmlformats-officedocument.spreadsheetml.externallink+xml",
        "application/vnd.openxmlformats-officedocument.spreadsheetml.querytable+xml",
        "application/vnd.ms-excel.connections", "application/vnd.ms-excel.externallink",
        "application/vnd.ms-excel.querytable",
    }),
}
_DOCX_MAIN_CONTENT_TYPE: Final[str] = "application/vnd.openxmlformats-officedocument.wordprocessingml.document.main+xml"
_XLSX_MAIN_CONTENT_TYPE: Final[str] = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet.main+xml"
_PRINTER_SETTINGS_CONTENT_TYPE: Final[str] = (
    "application/vnd.openxmlformats-officedocument.spreadsheetml.printerSettings"
)
_PRINTER_SETTINGS_RELATIONSHIP_TYPE: Final[str] = (
    "http://schemas.openxmlformats.org/officeDocument/2006/relationships/printerSettings"
)
_RELATIONSHIPS_CONTENT_TYPE: Final[str] = "application/vnd.openxmlformats-package.relationships+xml"
_RASTER_PART_TYPES: Final[Mapping[str, tuple[str, tuple[bytes, ...]]]] = {
    "png": ("image/png", (ImportMediaTypeV1.PNG.header_prefix,)),
    "jpg": ("image/jpeg", (ImportMediaTypeV1.JPEG.header_prefix,)),
    "jpeg": ("image/jpeg", (ImportMediaTypeV1.JPEG.header_prefix,)),
    "gif": ("image/gif", (b"GIF87a", b"GIF89a")),
    "bmp": ("image/bmp", (b"BM",)),
    "tif": ("image/tiff", (b"II*\x00", b"MM\x00*")),
    "tiff": ("image/tiff", (b"II*\x00", b"MM\x00*")),
}

_FINDING_ORDER: Final[tuple[str, ...]] = (
    "declared_detected_mismatch",
    "unsupported_format",
    "pdf_header_invalid",
    "pdf_structure_invalid",
    "pdf_encrypted",
    "pdf_active_content",
    "pdf_embedded_content",
    "ooxml_zip_invalid",
    "ooxml_path_invalid",
    "ooxml_content_types_invalid",
    "ooxml_main_part_invalid",
    "ooxml_macro_detected",
    "ooxml_activex_detected",
    "ooxml_ole_detected",
    "ooxml_embedding_detected",
    "ooxml_external_relationship_detected",
    "archive_limit_exceeded",
    "polyglot_or_trailing_payload",
    "classifier_error",
    "classifier_timeout",
    "source_size_mismatch",
    "source_changed_before_classification",
    "source_changed_during_classification_read",
    "source_digest_mismatch",
    "source_changed_during_pdf_structure_check",
)
_FINDING_INDEX: Final[Mapping[str, int]] = {code: index for index, code in enumerate(_FINDING_ORDER)}


class FileFormatDetectionStateV1(StrEnum):
    """来源文件格式检测允许的三种内部状态。"""

    ACCEPTED = "accepted"
    REJECTED = "rejected"
    UNVERIFIABLE = "unverifiable"


@dataclass(frozen=True, slots=True)
class FileFormatDetectionResultV1:
    """分类器对稳定文件内容形成的确定性格式检测结果。"""

    status: FileFormatDetectionStateV1
    source_byte_digest: str | None
    declared_media_type: ImportMediaTypeV1
    detected_media_type: ImportMediaTypeV1 | None
    finding_codes: tuple[str, ...]
    probe_inventory_digest: str
    container_inventory_digest: str | None
    issues: tuple[DocumentIssueV1, ...] = ()

    @property
    def detected_format(self) -> ImportMediaTypeV1 | None:
        """机器格式与检测媒体类型同源，禁止形成第二套推断。

        返回:
            ImportMediaTypeV1 | None: 已确认的资料媒体类型；无法确认时为空。
        """

        return self.detected_media_type


@dataclass(frozen=True, slots=True)
class PDFStructureEvidenceV1:
    """锁定 PDF 工作器对深层对象图完成检查后返回的最小结果。"""

    structure_valid: bool
    encrypted: bool
    active_content: bool
    embedded_content: bool
    page_count: int
    structure_inventory_digest: str


class PDFStructureVerificationError(RuntimeError):
    """PDF 工作器无法给出可信结论。"""


class PDFStructureVerificationTimeout(PDFStructureVerificationError):
    """PDF 工作器超过固定分类时限。"""


class PDFStructureVerifierPort(Protocol):
    """锁定 PDF 深层结构工作器；实现不得改变共享文件偏移。"""

    def verify(
        self,
        *,
        reader: StableObjectReaderPort,
        item: ImportObjectV1,
    ) -> PDFStructureEvidenceV1:
        """检查加密、活动对象、嵌入对象、页数和交叉引用结构。

        参数:
            reader（StableObjectReaderPort）表示保持文件身份稳定且不共享游标的来源读取端口。
            item（ImportObjectV1）表示清单中当前 PDF 对象的长度、摘要和媒体声明。

        返回:
            PDFStructureEvidenceV1: 深层结构有效性、危险对象标志、页数和清单摘要。
        """

        ...


@dataclass(frozen=True, slots=True)
class _OOXMLInspection:
    detected_media_type: ImportMediaTypeV1 | None
    finding_codes: tuple[str, ...]
    container_inventory_digest: str
    probe_details: Mapping[str, object]
    issues: tuple[DocumentIssueV1, ...] = ()


@dataclass(frozen=True, slots=True)
class _EOCDIdentity:
    offset: int
    central_directory_offset: int
    central_directory_size: int
    member_count: int


@dataclass(slots=True)
class _OOXMLInspectionBudget:
    """父包和直接子包共享展开、成员、关系及 XML 预算，不给附件另开额度。"""

    parsed_xml_bytes: int = 0
    expanded_bytes: int = 0
    member_count: int = 0
    relationship_count: int = 0

    def consume_archive(self, members: Sequence[zipfile.ZipInfo]) -> None:
        """嵌入包的压缩载荷和内部展开均消耗整个原件的预算。"""
        self.expanded_bytes += sum(member.file_size for member in members)
        self.member_count += len(members)
        if (self.expanded_bytes > _ARCHIVE_MAXIMUM_EXPANDED_BYTES
                or self.member_count > _ARCHIVE_MAXIMUM_MEMBERS):
            raise _ArchiveClassificationFailure("archive_limit_exceeded")

    def consume_relationship(self) -> None:
        """首次解析关系时计数，包内缓存命中不重复扣减。"""
        self.relationship_count += 1
        if self.relationship_count > _OOXML_MAXIMUM_RELATIONSHIPS:
            raise _ArchiveClassificationFailure("archive_limit_exceeded")

    def consume_xml_bytes(self, size_bytes: int) -> None:
        """在字节交给 XML 解析器前核对全包 1 GiB 累计上限。"""

        prospective = self.parsed_xml_bytes + size_bytes
        if prospective > _OOXML_MAXIMUM_PARSED_XML_BYTES:
            raise _ArchiveClassificationFailure("archive_limit_exceeded")
        self.parsed_xml_bytes = prospective

class _ArchiveClassificationFailure(RuntimeError):
    def __init__(self, *finding_codes: str, part: str | None = None, embedded: bool = False) -> None:
        super().__init__(finding_codes[0])
        self.finding_codes = _ordered_findings(finding_codes)
        self.issues = tuple(DocumentIssueV1(
            code, part, "embedded_workbook" if embedded else "document",
        ) for code in self.finding_codes)


class DeterministicFileFormatClassifierV1:
    """按 PDF、OOXML 固定顺序识别真实结构并对照清单声明。"""

    def __init__(self, *, pdf_structure_verifier: PDFStructureVerifierPort | None = None) -> None:
        """绑定可选 PDF 深层结构验证器，OOXML 检查始终由本分类器完成。

        参数:
            pdf_structure_verifier（PDFStructureVerifierPort | None）表示对 PDF 对象图执行有界核验的可选工作器端口。
        """

        self._pdf_structure_verifier = pdf_structure_verifier

    def classify(
        self,
        *,
        reader: StableObjectReaderPort,
        item: ImportObjectV1,
    ) -> FileFormatDetectionResultV1:
        """读取稳定句柄并返回内部证据；绝不接受调用方路径。

        参数:
            reader（StableObjectReaderPort）表示能够独立分段读取并复核未变化的来源对象。
            item（ImportObjectV1）表示清单锁定的对象长度、摘要和声明媒体类型。

        返回:
            FileFormatDetectionResultV1: 内容探针与深层结构证据共同决定的接受、拒绝或不可验证结果。
        """

        if reader.size_bytes != item.size_bytes:
            return _evidence(
                item=item,
                source_digest=None,
                detected=None,
                status=FileFormatDetectionStateV1.UNVERIFIABLE,
                findings=("source_size_mismatch",),
                probe_details={"observed_size_bytes": reader.size_bytes},
            )
        try:
            reader.verify_unchanged()
        except Exception:
            return _evidence(
                item=item,
                source_digest=None,
                detected=None,
                status=FileFormatDetectionStateV1.UNVERIFIABLE,
                findings=("source_changed_before_classification",),
                probe_details={"pre_digest_identity_matches": False},
            )
        try:
            source_digest, header, tail = _read_source_identity(reader)
        except Exception:
            try:
                reader.verify_unchanged()
            except Exception:
                finding = "source_changed_during_classification_read"
            else:
                finding = "classifier_error"
            return _evidence(
                item=item,
                source_digest=None,
                detected=None,
                status=FileFormatDetectionStateV1.UNVERIFIABLE,
                findings=(finding,),
                probe_details={"source_read_completed": False},
            )
        if source_digest != item.sha256:
            return _evidence(
                item=item,
                source_digest=source_digest,
                detected=_detect_header(header),
                status=FileFormatDetectionStateV1.UNVERIFIABLE,
                findings=("source_digest_mismatch",),
                probe_details={"source_digest_matches_manifest": False},
            )
        try:
            reader.verify_unchanged()
        except Exception:
            return _evidence(
                item=item,
                source_digest=source_digest,
                detected=_detect_header(header),
                status=FileFormatDetectionStateV1.UNVERIFIABLE,
                findings=("source_changed_during_classification_read",),
                probe_details={"post_digest_identity_matches": False},
            )
        if header.startswith(_PDF_HEADER):
            return self._classify_pdf(
                reader=reader,
                item=item,
                source_digest=source_digest,
                tail=tail,
            )
        if header.startswith(_ZIP_LOCAL_HEADER):
            return self._classify_ooxml(reader=reader, item=item, source_digest=source_digest)
        detected = _detect_header(header)
        if detected is not None and detected.is_image:
            matched = detected is item.media_type
            return _evidence(
                item=item, source_digest=source_digest, detected=detected,
                status=FileFormatDetectionStateV1.ACCEPTED if matched else FileFormatDetectionStateV1.REJECTED,
                findings=() if matched else ("declared_detected_mismatch",),
                probe_details={"image_header_hex": header[:8].hex()},
            )
        findings: list[str] = ["unsupported_format"]
        if item.media_type is ImportMediaTypeV1.TEXT_PDF:
            findings.append("pdf_header_invalid")
        return _evidence(
            item=item,
            source_digest=source_digest,
            detected=None,
            status=FileFormatDetectionStateV1.REJECTED,
            findings=findings,
            probe_details={"header_prefix_hex": header[:8].hex()},
        )

    def _classify_pdf(
        self,
        *,
        reader: StableObjectReaderPort,
        item: ImportObjectV1,
        source_digest: str,
        tail: bytes,
    ) -> FileFormatDetectionResultV1:
        detected = ImportMediaTypeV1.TEXT_PDF
        base_probe: dict[str, object] = {
            "pdf_tail_hex": tail.hex(),
        }
        verifier = self._pdf_structure_verifier
        if verifier is None:
            return _evidence(
                item=item,
                source_digest=source_digest,
                detected=detected,
                status=FileFormatDetectionStateV1.UNVERIFIABLE,
                findings=("pdf_structure_invalid",),
                probe_details=base_probe,
            )
        try:
            structure = verifier.verify(reader=reader, item=item)
        except PDFStructureVerificationTimeout:
            return _evidence(
                item=item,
                source_digest=source_digest,
                detected=detected,
                status=FileFormatDetectionStateV1.UNVERIFIABLE,
                findings=("classifier_timeout",),
                probe_details=base_probe,
            )
        except PDFStructureVerificationError:
            return _evidence(
                item=item,
                source_digest=source_digest,
                detected=detected,
                status=FileFormatDetectionStateV1.UNVERIFIABLE,
                findings=("pdf_structure_invalid",),
                probe_details=base_probe,
            )
        except Exception:
            return _evidence(
                item=item,
                source_digest=source_digest,
                detected=detected,
                status=FileFormatDetectionStateV1.UNVERIFIABLE,
                findings=("classifier_error",),
                probe_details=base_probe,
            )
        if not _valid_pdf_structure_evidence(structure):
            return _evidence(
                item=item,
                source_digest=source_digest,
                detected=detected,
                status=FileFormatDetectionStateV1.UNVERIFIABLE,
                findings=("classifier_error",),
                probe_details=base_probe,
            )
        try:
            reader.verify_unchanged()
        except Exception:
            return _evidence(
                item=item,
                source_digest=source_digest,
                detected=detected,
                status=FileFormatDetectionStateV1.UNVERIFIABLE,
                findings=("source_changed_during_pdf_structure_check",),
                probe_details=base_probe,
            )
        base_probe.update(
            {
                "page_count": structure.page_count,
                "structure_inventory_digest": structure.structure_inventory_digest,
                "structure_valid": structure.structure_valid,
            }
        )
        findings: list[str] = []
        if not structure.structure_valid or not 1 <= structure.page_count <= 2_000:
            findings.append("pdf_structure_invalid")
        if structure.encrypted:
            findings.append("pdf_encrypted")
        if structure.active_content:
            findings.append("pdf_active_content")
        if structure.embedded_content:
            findings.append("pdf_embedded_content")
        if item.media_type is not detected:
            findings.append("declared_detected_mismatch")
        return _evidence(
            item=item,
            source_digest=source_digest,
            detected=detected,
            status=(FileFormatDetectionStateV1.REJECTED if findings else FileFormatDetectionStateV1.ACCEPTED),
            findings=findings,
            probe_details=base_probe,
        )

    def _classify_ooxml(
        self,
        *,
        reader: StableObjectReaderPort,
        item: ImportObjectV1,
        source_digest: str,
    ) -> FileFormatDetectionResultV1:
        try:
            inspection = _inspect_ooxml(reader)
            reader.verify_unchanged()
        except _ArchiveClassificationFailure as exc:
            return _evidence(
                item=item,
                source_digest=source_digest,
                detected=None,
                status=FileFormatDetectionStateV1.REJECTED,
                findings=exc.finding_codes,
                issues=exc.issues,
                probe_details={"archive_inspection_completed": False},
            )
        except Exception:
            return _evidence(
                item=item,
                source_digest=source_digest,
                detected=None,
                status=FileFormatDetectionStateV1.UNVERIFIABLE,
                findings=("classifier_error",),
                probe_details={"archive_inspection_completed": False},
            )
        findings = list(inspection.finding_codes)
        if inspection.detected_media_type is not item.media_type:
            findings.append("declared_detected_mismatch")
        return _evidence(
            item=item,
            source_digest=source_digest,
            detected=inspection.detected_media_type,
            status=(FileFormatDetectionStateV1.REJECTED if findings else FileFormatDetectionStateV1.ACCEPTED),
            findings=findings,
            issues=inspection.issues,
            probe_details=inspection.probe_details,
            container_inventory_digest=inspection.container_inventory_digest,
        )


def _read_source_identity(reader: StableObjectReaderPort) -> tuple[str, bytes, bytes]:
    digest = sha256()
    header = bytearray()
    tail = bytearray()
    observed_size = 0
    for chunk in reader.iter_chunks():
        if not chunk:
            raise OSError("stable_reader_empty_chunk")
        observed_size += len(chunk)
        digest.update(chunk)
        if len(header) < 16:
            header.extend(chunk[: 16 - len(header)])
        tail.extend(chunk)
        if len(tail) > 32:
            del tail[:-32]
    if observed_size != reader.size_bytes:
        raise OSError("stable_reader_size_changed")
    return f"sha256:{digest.hexdigest()}", bytes(header), bytes(tail)


def _valid_pdf_structure_evidence(value: PDFStructureEvidenceV1) -> bool:
    return (
        isinstance(value, PDFStructureEvidenceV1)
        and type(value.structure_valid) is bool
        and type(value.encrypted) is bool
        and type(value.active_content) is bool
        and type(value.embedded_content) is bool
        and type(value.page_count) is int
        and value.page_count >= 0
        and is_sha256_v1(value.structure_inventory_digest)
    )


def _detect_header(header: bytes) -> ImportMediaTypeV1 | None:
    for media_type in (ImportMediaTypeV1.TEXT_PDF, ImportMediaTypeV1.PNG, ImportMediaTypeV1.JPEG):
        if header.startswith(media_type.header_prefix):
            return media_type
    return None


def validate_office_stream(stream: io.BufferedIOBase, size_bytes: int, expected: ImportMediaTypeV1) -> None:
    """私有附件与知识导入共用真实 OPC 类型、部件、关系及展开预算。"""
    result = _inspect_ooxml_stream(stream, size_bytes, budget=_OOXMLInspectionBudget(), embedded=False)
    if result.detected_media_type is not expected or result.finding_codes:
        raise ValueError("document_format_unavailable")
    stream.seek(0)


def _inspect_ooxml(reader: StableObjectReaderPort) -> _OOXMLInspection:
    with io.BufferedReader(_PreadRaw(reader.descriptor, reader.size_bytes), buffer_size=65_536) as stream:
        return _inspect_ooxml_stream(stream, reader.size_bytes, budget=_OOXMLInspectionBudget(), embedded=False)


def _inspect_ooxml_stream(
    stream: io.BufferedIOBase, size_bytes: int, *, budget: _OOXMLInspectionBudget, embedded: bool,
) -> _OOXMLInspection:
    """原件与内嵌标准包共用同一 ZIP、内容类型和能力核验，最多展开一层附件。"""
    try:
        eocd = _require_unique_eocd(stream, size_bytes)
        _validate_raw_central_directory(stream, eocd)
        with zipfile.ZipFile(stream, mode="r") as archive:
            members = archive.infolist()
            if not members:
                raise _ArchiveClassificationFailure("ooxml_zip_invalid")
            budget.consume_archive(members)
            package = OOXMLPackageV1(
                archive, on_xml_bytes=budget.consume_xml_bytes, on_relationship=budget.consume_relationship,
                maximum_metadata_entries=_OOXML_MAXIMUM_SEMANTIC_ELEMENTS_PER_XML,
                maximum_relationships=_OOXML_MAXIMUM_RELATIONSHIPS, xml_chunk_bytes=_XML_CHUNK_BYTES,
            )
            normalized_members = package.members
            if any(member.flag_bits & 0x1 or member.compress_type not in {
                zipfile.ZIP_STORED, zipfile.ZIP_DEFLATED,
            } for member in members):
                raise _ArchiveClassificationFailure("ooxml_zip_invalid")
            if min(member.header_offset for member in members) != 0:
                raise _ArchiveClassificationFailure("polyglot_or_trailing_payload")
            expanded_bytes = sum(member.file_size for member in members)
            compressed_bytes = sum(member.compress_size for member in members)
            if expanded_bytes > _ARCHIVE_MAXIMUM_EXPANDED_BYTES:
                raise _ArchiveClassificationFailure("archive_limit_exceeded")
            for member in members:
                if member.file_size > _ARCHIVE_MAXIMUM_EXPANDED_BYTES:
                    raise _ArchiveClassificationFailure("archive_limit_exceeded")
                if member.file_size and (
                    member.compress_size == 0
                    or member.file_size > member.compress_size * _ARCHIVE_MAXIMUM_EXPANSION_RATIO
                ):
                    raise _ArchiveClassificationFailure("archive_limit_exceeded")
            part_names = frozenset(package.parts)
            member_digests, member_prefixes = _stream_member_digests(archive, normalized_members)
            if _CONTENT_TYPES_PART not in part_names or _ROOT_RELATIONSHIPS_PART not in part_names:
                raise _ArchiveClassificationFailure("ooxml_content_types_invalid")
            content_types = package.content_types()
            main_part = package.main_part()
            detected = _detect_ooxml_type(main_part, content_types)
            embedded_references = (
                package.embedded_workbooks() if detected is ImportMediaTypeV1.DOCX and not embedded else ()
            )
            embedded_parts = frozenset(reference.part for reference in embedded_references)
            relationship_findings, passive_parts = _validate_relationships(
                package, detected, content_types, embedded_parts=embedded_parts,
            )
            findings = _find_forbidden_ooxml_parts(
                part_names, content_types, passive_parts | embedded_parts, member_prefixes, package.parts,
            )
            findings.extend(relationship_findings)
            issues = [
                DocumentIssueV1(code, _finding_part(package, code, passive_parts | embedded_parts, member_prefixes))
                for code in _ordered_findings(findings)
            ]
            if any(prefix.startswith(_ZIP_LOCAL_HEADER) and part not in embedded_parts
                   for part, prefix in member_prefixes.items()):
                findings.append("ooxml_embedding_detected")
            for part in sorted(embedded_parts):
                if package.parts[part].file_size > MAXIMUM_EMBEDDED_WORKBOOK_BYTES:
                    raise _ArchiveClassificationFailure("archive_limit_exceeded")
                # ZipExtFile 的 seek 会反复展开；有界读取一次，后续验证和目录定位共用内存流。
                try:
                    with io.BytesIO(archive.read(package.parts[part])) as child:
                        inspection = _inspect_ooxml_stream(
                            child, package.parts[part].file_size, budget=budget, embedded=True,
                        )
                except _ArchiveClassificationFailure as error:
                    inner = error.issues[0].part
                    raise _ArchiveClassificationFailure(
                        *error.finding_codes, part=part + ("!" + inner if inner else ""), embedded=True,
                    ) from error
                findings.extend(inspection.finding_codes)
                issues.extend(DocumentIssueV1(
                    issue.reason_code, part + ("!" + issue.part if issue.part else ""), "embedded_workbook",
                ) for issue in inspection.issues)
                if inspection.detected_media_type is not ImportMediaTypeV1.XLSX:
                    findings.append("ooxml_embedding_detected")
            package.validate_xml_parts()
            inventory_rows = [
                {
                    "compress_size": member.compress_size,
                    "compress_type": member.compress_type,
                    "crc32": f"{member.CRC:08x}",
                    "file_size": member.file_size,
                    "flag_bits": member.flag_bits,
                    "header_offset": member.header_offset,
                    "path": path,
                    "raw_path": member.filename,
                    "kind": "directory" if member.is_dir() else "file",
                    "sha256": member_digests[path],
                }
                for path, member in sorted(normalized_members.items(), key=lambda pair: pair[0].encode("utf-8"))
            ]
            container_digest = _sha256_canonical({"members": inventory_rows})
            return _OOXMLInspection(
                detected_media_type=detected,
                finding_codes=_ordered_findings(findings),
                container_inventory_digest=container_digest,
                probe_details={
                    "compressed_bytes": compressed_bytes,
                    "expanded_bytes": expanded_bytes,
                    "member_count": len(members),
                    "main_part": main_part,
                },
                issues=tuple(issues[:16]),
            )
    except _ArchiveClassificationFailure:
        raise
    except XmlContentError as error:
        code = "archive_limit_exceeded" if str(error).endswith("_limit") else "ooxml_zip_invalid"
        raise _ArchiveClassificationFailure(code) from error
    except ValueError as error:
        code = str(error) if str(error) in _FINDING_INDEX else "ooxml_zip_invalid"
        raise _ArchiveClassificationFailure(
            code, part=error.part if isinstance(error, OOXMLPartError) else None,
        ) from error
    except (zipfile.BadZipFile, OSError, RuntimeError, KeyError, ElementTree.ParseError, EOFError):
        raise _ArchiveClassificationFailure("ooxml_zip_invalid") from None


def _read_at(stream: io.BufferedIOBase, size: int, offset: int) -> bytes:
    """在当前私有流定位；顶层流自身使用 pread，不改变稳定原件的共享偏移。"""
    stream.seek(offset)
    return stream.read(size)


def _require_unique_eocd(stream: io.BufferedIOBase, size_bytes: int) -> _EOCDIdentity:
    tail_size = min(size_bytes, _ZIP_EOCD_MINIMUM_BYTES + _ZIP_MAXIMUM_COMMENT_BYTES)
    tail = _read_at(stream, tail_size, size_bytes - tail_size)
    if len(tail) != tail_size:
        raise _ArchiveClassificationFailure("ooxml_zip_invalid")
    valid_offsets: list[int] = []
    signature_count = 0
    search_at = 0
    while True:
        relative = tail.find(_ZIP_EOCD, search_at)
        if relative < 0:
            break
        signature_count += 1
        remaining = len(tail) - relative
        if remaining >= _ZIP_EOCD_MINIMUM_BYTES:
            comment_length = struct.unpack_from("<H", tail, relative + 20)[0]
            if relative + _ZIP_EOCD_MINIMUM_BYTES + comment_length == len(tail):
                valid_offsets.append(relative)
        search_at = relative + 1
    if len(valid_offsets) != 1:
        finding = "polyglot_or_trailing_payload" if signature_count else "ooxml_zip_invalid"
        raise _ArchiveClassificationFailure(finding)
    relative = valid_offsets[0]
    disk_number, central_disk, disk_members, total_members, central_size, central_offset = struct.unpack_from(
        "<HHHHII", tail, relative + 4
    )
    if (
        disk_number != 0
        or central_disk != 0
        or disk_members != total_members
        or total_members == 0xFFFF
        or central_size == 0xFFFFFFFF
        or central_offset == 0xFFFFFFFF
    ):
        raise _ArchiveClassificationFailure("ooxml_zip_invalid")
    absolute = size_bytes - tail_size + relative
    if central_offset + central_size != absolute:
        raise _ArchiveClassificationFailure("polyglot_or_trailing_payload")
    return _EOCDIdentity(
        offset=absolute,
        central_directory_offset=central_offset,
        central_directory_size=central_size,
        member_count=total_members,
    )


def _validate_raw_central_directory(stream: io.BufferedIOBase, eocd: _EOCDIdentity) -> None:
    """直接核对 ZIP 原始成员名，避免宿主 ``os.sep`` 改写反斜杠。"""

    offset = eocd.central_directory_offset
    end = offset + eocd.central_directory_size
    aliases: set[str] = set()
    observed_members = 0
    while offset < end:
        fixed = _read_at(stream, 46, offset)
        if len(fixed) != 46 or fixed[:4] != b"PK\x01\x02":
            raise _ArchiveClassificationFailure("ooxml_zip_invalid")
        flag_bits = struct.unpack_from("<H", fixed, 8)[0]
        name_length, extra_length, comment_length = struct.unpack_from("<HHH", fixed, 28)
        record_size = 46 + name_length + extra_length + comment_length
        if name_length == 0 or offset + record_size > end:
            raise _ArchiveClassificationFailure("ooxml_zip_invalid")
        raw_name = _read_at(stream, name_length, offset + 46)
        if len(raw_name) != name_length or b"\\" in raw_name or b"\x00" in raw_name:
            raise _ArchiveClassificationFailure("ooxml_path_invalid")
        encoding = "utf-8" if flag_bits & 0x800 else "cp437"
        try:
            decoded = raw_name.decode(encoding, errors="strict")
        except UnicodeDecodeError:
            raise _ArchiveClassificationFailure("ooxml_path_invalid") from None
        _path, alias = _normalize_member_path(decoded)
        if alias in aliases:
            raise _ArchiveClassificationFailure("ooxml_path_invalid")
        aliases.add(alias)
        observed_members += 1
        offset += record_size
    if offset != end or observed_members != eocd.member_count:
        raise _ArchiveClassificationFailure("ooxml_zip_invalid")


def _stream_member_digests(
    archive: zipfile.ZipFile,
    members: Mapping[str, zipfile.ZipInfo],
) -> tuple[dict[str, str], dict[str, bytes]]:
    """流式验证成员、展开长度和 CRC，复用起始字节识别被动媒体。"""

    digests: dict[str, str] = {}
    prefixes: dict[str, bytes] = {}
    for path, member in members.items():
        digest = sha256()
        observed = 0
        prefix = bytearray()
        with archive.open(member, mode="r") as source:
            while True:
                chunk = source.read(_XML_CHUNK_BYTES)
                if not chunk:
                    break
                observed += len(chunk)
                if observed > member.file_size:
                    raise _ArchiveClassificationFailure("ooxml_zip_invalid")
                if len(prefix) < 88:
                    prefix.extend(chunk[: 88 - len(prefix)])
                digest.update(chunk)
        if observed != member.file_size:
            raise _ArchiveClassificationFailure("ooxml_zip_invalid")
        prefixes[path] = bytes(prefix)
        digests[path] = f"sha256:{digest.hexdigest()}"
    return digests, prefixes


def _normalize_member_path(value: str) -> tuple[str, str]:
    try:
        return normalize_part_name_v1(value)
    except ValueError as error:
        raise _ArchiveClassificationFailure("ooxml_path_invalid") from error


def _has_control_characters(value: str) -> bool:
    return any(unicodedata.category(character) in {"Cc", "Cf"} for character in value)


def _detect_ooxml_type(
    main_part: str | None,
    content_types: PackageContentTypesV1,
) -> ImportMediaTypeV1 | None:
    """根关系选定唯一主部件，内容类型决定格式；目录与扩展名不替代身份。"""
    if main_part is None:
        return None
    return {
        _DOCX_MAIN_CONTENT_TYPE: ImportMediaTypeV1.DOCX,
        _XLSX_MAIN_CONTENT_TYPE: ImportMediaTypeV1.XLSX,
    }.get(content_types.effective(main_part))


def _find_forbidden_ooxml_parts(
    part_names: frozenset[str],
    content_types: PackageContentTypesV1,
    passive_parts: frozenset[str],
    member_prefixes: Mapping[str, bytes],
    parts: Mapping[str, zipfile.ZipInfo],
) -> list[str]:
    findings: list[str] = []
    folded_content_types = frozenset(
        content_types.effective(path).casefold()
        for path in part_names
    )
    findings.extend(code for code, types in _FORBIDDEN_CONTENT_TYPES.items() if types & folded_content_types)
    if any(
        not _passive_ooxml_part(path, content_types, passive_parts, member_prefixes[path], parts[path].file_size)
        for path in part_names
    ):
        findings.append("ooxml_embedding_detected")
    return findings


def _finding_part(
    package: OOXMLPackageV1, code: str, passive_parts: frozenset[str], prefixes: Mapping[str, bytes],
) -> str | None:
    """从触发该能力的真实部件或所属关系定位，不把外部 URI 当作文件位置。"""
    types = package.content_types()
    for part in sorted(package.parts):
        if types.effective(part).casefold() in _FORBIDDEN_CONTENT_TYPES.get(code, frozenset()):
            return part
        if code == "ooxml_embedding_detected" and not _passive_ooxml_part(
            part, types, passive_parts, prefixes[part], package.parts[part].file_size,
        ):
            return part
    for source in sorted(package.relationship_sources()):
        for relation in package.relationships(source):
            if (_forbidden_relationship_type_finding(relation.relationship_type) == code
                    or (code == "ooxml_external_relationship_detected" and relation.external)):
                return source or package.main_part()
    return package.main_part()


def _passive_ooxml_part(
    path: str, content_types: PackageContentTypesV1,
    passive_parts: frozenset[str], prefix: bytes, size_bytes: int,
) -> bool:
    """非 XML 部件接纳已核关系的被动资源、标准子包及带签名的图片，不渲染或 OCR。"""

    if path == _CONTENT_TYPES_PART or path in passive_parts:
        return True
    content_type = content_types.effective(path).casefold()
    if path.endswith(".rels"):
        return content_type == _RELATIONSHIPS_CONTENT_TYPE
    if content_type in {"application/xml", "text/xml"} or content_type.endswith("+xml"):
        return True
    if content_type in {"image/emf", "image/x-emf"}:
        return (
            len(prefix) >= 88 and struct.unpack_from("<I", prefix)[0] == 1
            and 88 <= struct.unpack_from("<I", prefix, 4)[0] <= size_bytes
            and prefix[40:44] == b" EMF" and struct.unpack_from("<I", prefix, 48)[0] == size_bytes
            and struct.unpack_from("<I", prefix, 52)[0] > 0
        )
    return any(content_type == media_type and any(prefix.startswith(signature) for signature in signatures)
               for media_type, signatures in _RASTER_PART_TYPES.values())


def _validate_relationships(
    package: OOXMLPackageV1,
    detected: ImportMediaTypeV1 | None,
    content_types: PackageContentTypesV1,
    *, embedded_parts: frozenset[str] = frozenset(),
) -> tuple[list[str], frozenset[str]]:
    """按实际关系核对能力；工作表、批注和打印设置均绑定存在的部件。"""
    findings: list[str] = []
    worksheet_parts = (
        frozenset(sheet.part for sheet in package.workbook_sheets())
        if detected is ImportMediaTypeV1.XLSX else frozenset()
    )
    passive_parts: set[str] = set()
    relationship_sources = frozenset(package.relationship_sources())
    word_parts = frozenset(package.word_parts()) if detected is ImportMediaTypeV1.DOCX else frozenset()
    for source_part in sorted(relationship_sources):
        relationships = package.relationships(source_part)
        comments = tuple(item for item in relationships if item.relationship_type.endswith("/comments"))
        printers = 0
        drawings = 0
        for relation in relationships:
            kind, target = relation.relationship_type, relation.target
            forbidden = _forbidden_relationship_type_finding(kind)
            if forbidden is not None and not (
                kind == EMBEDDED_PACKAGE_RELATIONSHIP_TYPE and not relation.external
                and (source_part in word_parts or source_part in package.chart_parts()) and target in embedded_parts
            ):
                findings.append(forbidden)
            if relation.external:
                if not (
                    kind == "http://schemas.openxmlformats.org/officeDocument/2006/relationships/hyperlink"
                    and (source_part in worksheet_parts or source_part in word_parts)
                    and static_link_target_allowed_v1(target)
                ):
                    findings.append("ooxml_external_relationship_detected")
                continue
            if kind == _PRINTER_SETTINGS_RELATIONSHIP_TYPE:
                printers += 1
                if (source_part not in worksheet_parts or printers > 1
                        or target in passive_parts
                        or target in relationship_sources or package.parts[target].file_size == 0
                        or content_types.effective(target) != _PRINTER_SETTINGS_CONTENT_TYPE):
                    findings.append("ooxml_embedding_detected")
                else:
                    passive_parts.add(target)
            if kind == "http://schemas.openxmlformats.org/officeDocument/2006/relationships/vmlDrawing":
                drawings += 1
                if (source_part not in worksheet_parts or drawings > 1 or len(comments) != 1
                        or comments[0].external or target in passive_parts
                        or content_types.effective(target)
                        != "application/vnd.openxmlformats-officedocument.vmlDrawing"
                        or content_types.effective(comments[0].target)
                        != "application/vnd.openxmlformats-officedocument.spreadsheetml.comments+xml"):
                    findings.append("ooxml_embedding_detected")
                    continue
                validate_static_comment_vml_v1(
                    package, worksheet=source_part, comments=comments[0].target, drawing=target,
                    relationship_id=relation.identifier,
                )
                passive_parts.add(target)
    if detected is None:
        findings.append("ooxml_main_part_invalid")
    return findings, frozenset(passive_parts)


def _forbidden_relationship_type_finding(value: str) -> str | None:
    """按 Office 关系命名空间与能力名识别，不能只相信目标路径或内容类型。"""

    try:
        decoded = unquote(value, errors="strict").rstrip("/")
    except UnicodeDecodeError:
        raise _ArchiveClassificationFailure("ooxml_main_part_invalid") from None
    if not decoded or _has_control_characters(decoded):
        raise _ArchiveClassificationFailure("ooxml_main_part_invalid")
    separator = max(decoded.rfind("/"), decoded.rfind("#"), decoded.rfind(":"))
    local_name = decoded[separator + 1 :].casefold()
    if not local_name:
        raise _ArchiveClassificationFailure("ooxml_main_part_invalid")
    if decoded[:separator + 1].casefold() not in {
        "http://schemas.microsoft.com/office/2006/relationships/",
        "http://schemas.openxmlformats.org/officedocument/2006/relationships/",
        "http://purl.oclc.org/ooxml/officedocument/relationships/",
    }:
        return None
    return _FORBIDDEN_RELATIONSHIP_TYPE_FINDINGS.get(local_name)


class _PreadRaw(io.RawIOBase):
    """用位置读取为 ``zipfile`` 提供 seek，不改变共享文件偏移。"""

    def __init__(self, descriptor: int, size_bytes: int) -> None:
        super().__init__()
        self._descriptor = descriptor
        self._size_bytes = size_bytes
        self._offset = 0

    def readable(self) -> bool:
        return True

    def seekable(self) -> bool:
        return True

    def tell(self) -> int:
        return self._offset

    def seek(self, offset: int, whence: int = os.SEEK_SET) -> int:
        if whence == os.SEEK_SET:
            target = offset
        elif whence == os.SEEK_CUR:
            target = self._offset + offset
        elif whence == os.SEEK_END:
            target = self._size_bytes + offset
        else:
            raise ValueError("unsupported whence")
        if target < 0:
            raise ValueError("negative seek position")
        self._offset = target
        return target

    def readinto(self, buffer: Buffer) -> int:
        if self._offset >= self._size_bytes:
            return 0
        target = memoryview(buffer)
        requested = min(len(target), self._size_bytes - self._offset)
        chunk = _pread(self._descriptor, requested, self._offset)
        if len(chunk) != requested:
            raise OSError("stable_reader_short_pread")
        target[:requested] = chunk
        self._offset += requested
        return requested


def _pread(descriptor: int, size: int, offset: int) -> bytes:
    pread = getattr(os, "pread", None)
    if not callable(pread):
        raise OSError("pread_unavailable")
    result = pread(descriptor, size, offset)
    if not isinstance(result, bytes):
        raise OSError("pread_invalid_result")
    return result


def _ordered_findings(values: Sequence[str]) -> tuple[str, ...]:
    unique = set(values)
    unknown = unique.difference(_FINDING_INDEX)
    if unknown:
        raise ValueError(f"unknown classification findings: {sorted(unknown)!r}")
    return tuple(sorted(unique, key=_FINDING_INDEX.__getitem__))


def _sha256_canonical(value: Mapping[str, object]) -> str:
    return f"sha256:{sha256(canonical_json_bytes_v1(value)).hexdigest()}"


def _evidence(
    *,
    item: ImportObjectV1,
    source_digest: str | None,
    detected: ImportMediaTypeV1 | None,
    status: FileFormatDetectionStateV1,
    findings: Sequence[str],
    probe_details: Mapping[str, object],
    container_inventory_digest: str | None = None,
    issues: Sequence[DocumentIssueV1] = (),
) -> FileFormatDetectionResultV1:
    ordered = _ordered_findings(findings)
    probe_digest = _sha256_canonical(
        {
            "container_inventory_digest": container_inventory_digest,
            "declared_media_type": item.media_type.value,
            "detected_media_type": None if detected is None else detected.value,
            "finding_codes": list(ordered),
            "issues": [issue.to_object() for issue in issues],
            "probe_details": dict(probe_details),
            "source_byte_digest": source_digest,
            "source_size_bytes": item.size_bytes,
        }
    )
    return FileFormatDetectionResultV1(
        status=status,
        source_byte_digest=source_digest,
        declared_media_type=item.media_type,
        detected_media_type=detected,
        finding_codes=ordered,
        probe_inventory_digest=probe_digest,
        container_inventory_digest=container_inventory_digest,
        issues=tuple(issues),
    )
