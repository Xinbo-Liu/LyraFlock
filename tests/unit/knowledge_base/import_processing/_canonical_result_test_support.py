"""扫描与解析替身共享的不可变字节和规范结果；不写数据库或改变业务状态。"""
from __future__ import annotations

import uuid
from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from hashlib import sha256
from typing import cast

from agent_contracts.knowledge.primitives import canonical_json_bytes_v1, new_uuidv7_v1
from knowledge_base.domain.import_processing.document_parser import TEXT_AND_MEDIA_COVERAGE_V2
from knowledge_base.domain.import_processing.imports import ImmutableImportPackageV1, ImportObjectV1
from knowledge_base.ports.document_processing import DocumentParseCandidateMetadataV1
from knowledge_base.ports.imports import CanonicalParseResultV1, ParsedMaterialV1

_UUID7_TIMESTAMP = 0x018F0A123456
_PROBE_DIGEST = "sha256:" + "7" * 64
_PARSER_DIGEST = "sha256:" + "8" * 64
_POLICY_DIGEST = "sha256:" + "9" * 64

def _uuid7(sequence: int) -> str:
    """生成按序稳定的规范 UUIDv7。"""

    value = (_UUID7_TIMESTAMP << 80) | (0x7 << 76) | ((sequence & 0xFFF) << 64)
    value |= (0b10 << 62) | sequence
    return str(uuid.UUID(int=value))


def _digest(value: bytes) -> str:
    """形成规范 SHA-256 文本。"""

    return f"sha256:{sha256(value).hexdigest()}"


def _sealed(value: Mapping[str, object], digest_field: str) -> tuple[bytes, bytes]:
    """形成完整对象与排除自身摘要字段后的规范字节。"""

    digest_input = dict(value)
    digest_input.pop(digest_field, None)
    digest_input_bytes = canonical_json_bytes_v1(digest_input)
    full = {**digest_input, digest_field: _digest(digest_input_bytes)}
    return canonical_json_bytes_v1(full), digest_input_bytes


class _MemoryReader:
    """测试用稳定只读字节句柄。"""

    def __init__(self, value: bytes) -> None:
        self.value = value

    @property
    def descriptor(self) -> int:
        return 0

    @property
    def size_bytes(self) -> int:
        return len(self.value)

    def iter_chunks(self, *, chunk_size: int = 1_048_576) -> Iterator[bytes]:
        for offset in range(0, len(self.value), chunk_size):
            yield self.value[offset : offset + chunk_size]

    def verify_unchanged(self) -> None:
        return


class _StoredContent:
    """每次打开都返回新稳定读取器的解析工作目录内容。"""

    def __init__(self, value: bytes, events: list[str], label: str) -> None:
        self.value = value
        self.events = events
        self.label = label

    @property
    def digest(self) -> str:
        return _digest(self.value)

    @property
    def size_bytes(self) -> int:
        return len(self.value)

    @contextmanager
    def open_reader(self) -> Iterator[_MemoryReader]:
        self.events.append(f"content-open:{self.label}")
        yield _MemoryReader(self.value)


class _Candidate:
    """模拟已由传输层核对 FD 摘要的 Docling 候选。"""

    def __init__(self, item: ImportObjectV1, value: bytes) -> None:
        self.value = value
        self.metadata = DocumentParseCandidateMetadataV1(
            source_object_ref=item.source_object_ref,
            input_digest=item.sha256,
            media_type=item.media_type,
            probe_inventory_digest=_PROBE_DIGEST,
            container_inventory_digest=None,
            parser_identity_digest=_PARSER_DIGEST,
            parser_policy_digest=_POLICY_DIGEST,
            output_digest=_digest(value),
            output_size_bytes=len(value),
            page_count=1,
            part_count=0,
            block_count=1,
            table_count=0,
            media_count=0,
            sheet_count=0,
            nonempty_cell_count=0,
            relationship_count=0,
        )

    @property
    def descriptor(self) -> int:
        return 0

    @property
    def size_bytes(self) -> int:
        return len(self.value)

    def iter_chunks(self, *, chunk_size: int = 1_048_576) -> Iterator[bytes]:
        yield from _MemoryReader(self.value).iter_chunks(chunk_size=chunk_size)

    def verify_unchanged(self) -> None:
        return


def _parse_result(
    *,
    package: ImmutableImportPackageV1,
    item: ImportObjectV1,
    canonical: _StoredContent,
    material: _StoredContent,
    material_ref: str,
    schema_version: object = 1,
    canonical_text_bytes: object = None,
    material_kind: object = "prose",
) -> CanonicalParseResultV1:
    """生成摘要及引用一致的解析结果；可替换目标字段以验证应用边界。"""

    format_full, format_input = _sealed(
        {
            "classified_at": "2026-08-30T08:01:00.000000Z",
            "classifier_identity": {"artifact_digest": "sha256:" + "c" * 64},
            "container_inventory_digest": None,
            "declared_media_type": item.media_type.value,
            "detected_format": item.media_type.value,
            "detected_media_type": item.media_type.value,
            "finding_codes": [],
            "package_ref": package.package_ref,
            "probe_inventory_digest": _PROBE_DIGEST,
            "reason": "accepted",
            "file_format_detection_result_ref": new_uuidv7_v1(),
            "source_byte_digest": item.sha256,
            "source_object_ref": item.source_object_ref,
            "status": "accepted",
        },
        "file_format_detection_result_digest",
    )
    empty_counts = {
        "duplicate": 0,
        "empty": 0,
        "observed": 0,
        "parsed": 0,
        "skipped": 0,
        "unreadable": 0,
        "unsupported": 0,
    }
    one_count = {**empty_counts, "observed": 1, "parsed": 1}
    parse_full, parse_input = _sealed(
        {
            "block_counts": one_count,
            "completed_at": "2026-08-30T08:01:00.000000Z",
            "degradation_codes": [],
            "input_inventory_digest": "sha256:" + "d" * 64,
            "locator_reconstruction_count": 0,
            "media_counts": empty_counts,
            "ocr_status": "disabled",
            "output_inventory_digest": "sha256:" + "e" * 64,
            "package_ref": package.package_ref,
            "page_counts": one_count,
            "parser_identity": {
                "artifact_digest": _PARSER_DIGEST,
                "coverage_contract": TEXT_AND_MEDIA_COVERAGE_V2,
            },
            "parser_policy_digest": _POLICY_DIGEST,
            "part_counts": empty_counts,
            "document_parse_result_ref": new_uuidv7_v1(),
            "resource_usage": {
                "cpu_time_ms": 1,
                "elapsed_ms": 2,
                "output_bytes": canonical.size_bytes,
                "peak_rss_bytes": 1024,
                "peak_temp_bytes": 1024,
            },
            "schema_version": schema_version,
            "source_object_ref": item.source_object_ref,
            "status": "complete",
            "table_counts": empty_counts,
            "termination_reason": "completed",
        },
        "document_parse_result_digest",
    )
    # 故障注入替身：将受控运行时值收窄为当前受测边界所需的接口。
    parse_digest = cast(str, _decode(parse_full)["document_parse_result_digest"])
    canonical_ref = new_uuidv7_v1()
    canonical_full, canonical_input = _sealed(
        {
            "canonical_document_ref": canonical_ref,
            "canonical_schema": "kb.canonical-document/1",
            "canonical_text_bytes": canonical.size_bytes if canonical_text_bytes is None else canonical_text_bytes,
            "canonical_text_digest": canonical.digest,
            "locator_map_digest": "sha256:" + "1" * 64,
            "document_parse_result_digest": parse_digest,
            "content_safety_result_digest": "sha256:" + "2" * 64,
            "source_byte_digest": item.sha256,
            "source_object_ref": item.source_object_ref,
            "structure_digest": "sha256:" + "3" * 64,
        },
        "canonical_document_digest",
    )
    material_full, material_input = _sealed(
        {
            "acl_policy_ref": item.acl_policy_ref,
            "business_effective_at": item.business_effective_at,
            "business_timezone": item.business_timezone,
            "canonical_document_ref": canonical_ref,
            "classification_ref": item.classification_ref,
            "content_digest": material.digest,
            "material_kind": material_kind,
            "material_ref": material_ref,
            "parent_locator": {
                "locator_kind": "canonical_node",
                "node_ordinal": 1,
                "node_path": ["document", "paragraph-000001"],
                "byte_range": {"start_byte": 0, "end_byte_exclusive": material.size_bytes},
            },
            "source_version_ref": item.source_version_ref,
        },
        "material_digest",
    )
    return CanonicalParseResultV1(
        file_format_detection_result_full_canonical_bytes=format_full,
        file_format_detection_result_digest_input_canonical_bytes=format_input,
        document_parse_result_full_canonical_bytes=parse_full,
        document_parse_result_digest_input_canonical_bytes=parse_input,
        canonical_document_result_full_canonical_bytes=canonical_full,
        canonical_document_result_digest_input_canonical_bytes=canonical_input,
        canonical_text=canonical,
        materials=(
            ParsedMaterialV1(
                material_full_canonical_bytes=material_full,
                material_digest_input_canonical_bytes=material_input,
                canonical_content=material,
                identifier_aliases=(),
            ),
        ),
    )


def _decode(value: bytes) -> Mapping[str, object]:
    """只供夹具读取自身生成的规范 JSON。"""

    import json

    decoded = json.loads(value)
    assert isinstance(decoded, dict)
    # 故障注入替身：将受控运行时值收窄为当前受测边界所需的接口。
    return cast(Mapping[str, object], decoded)
