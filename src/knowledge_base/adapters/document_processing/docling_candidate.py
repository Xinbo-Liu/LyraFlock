"""验证一次性文档解析任务输出，并形成可原子提交的规范资料结果。

候选归档以 create-new 建立文件归属；失败只清理本次创建且仍绑定同一 inode 的输出。
节点分隔符计入材料的实际字节上限，任何超限均中止整份候选。
"""

from __future__ import annotations

import codecs
import hmac
import io
import os
import shutil
import stat
import tarfile
import unicodedata
from collections.abc import Callable, Iterable, Iterator, Mapping, Sequence
from contextlib import contextmanager, suppress
from dataclasses import dataclass
from datetime import UTC, datetime
from hashlib import sha256
from pathlib import Path
from typing import IO, Final

from agent_contracts.knowledge.embedded_workbook import EmbeddedWorkbookOriginV1
from agent_contracts.knowledge.primitives import (
    KnowledgeContractError,
    canonical_json_bytes_v1,
    decode_canonical_json_object_v1,
)
from knowledge_base.application.import_processing.claim_processor import (
    CanonicalParseResultValidationPort,
    CanonicalParseValidationSessionPort,
    ImportClaimProcessorIntegrityError,
)
from knowledge_base.application.import_processing.content_safety import (
    CanonicalContentSafetyCandidateV1,
    CanonicalSafetySegmentV1,
)
from knowledge_base.application.import_processing.format_classifier import (
    FileFormatDetectionResultV1,
    FileFormatDetectionStateV1,
)
from knowledge_base.domain.build.build_input import CANONICAL_MATERIAL_MAXIMUM_BYTES_V1
from knowledge_base.domain.foundation.canonical import CanonicalSelfDigestObjectV1, is_sha256_v1
from knowledge_base.domain.import_processing.document_parser import (
    DOCUMENT_PARSER_GID_V1,
    DOCUMENT_PARSER_UID_V1,
    IMAGES_NOT_INTERPRETED_V1,
    TEXT_AND_MEDIA_COVERAGE_V2,
    validate_text_parse_completeness_v1,
)
from knowledge_base.domain.import_processing.imports import (
    ImmutableImportPackageV1,
    ImportMediaTypeV1,
    ImportObjectV1,
)
from knowledge_base.domain.query.rules import material_identifier_aliases_v1
from knowledge_base.ports.document_processing import (
    DocumentParseCandidateMetadataV1,
    DocumentParseCandidatePort,
    MalwareScanResultV1,
    MalwareScanStageV1,
)
from knowledge_base.ports.imports import (
    CanonicalParseResultV1,
    ParsedMaterialV1,
    StableObjectReaderPort,
    StableStoredContentPort,
)
from knowledge_base.ports.storage_capacity import StorageCapacityObservationPort

__all__ = [
    "DoclingCandidateBundleError",
    "DoclingCanonicalNodeV1",
    "DoclingParserResourceUsageV1",
    "PosixDoclingCandidateValidationV1",
    "write_docling_candidate_bundle_v1",
]

_PROTOCOL_ID: Final[str] = "network_none_one_shot_docling_v1"
_CANONICAL_SCHEMA: Final[str] = "kb.canonical-document/1"
_MANIFEST_NAME: Final[str] = "manifest.json"
_CANONICAL_TEXT_NAME: Final[str] = "canonical.txt"
_STRUCTURE_NAME: Final[str] = "structure.json"
_LOCATOR_MAP_NAME: Final[str] = "locator-map.json"
_PAYLOAD_MEMBER_ORDER: Final[tuple[str, ...]] = (
    _CANONICAL_TEXT_NAME,
    _STRUCTURE_NAME,
    _LOCATOR_MAP_NAME,
)
_MEMBER_ORDER: Final[tuple[str, ...]] = (*_PAYLOAD_MEMBER_ORDER, _MANIFEST_NAME)
_CANONICAL_MAXIMUM_BYTES: Final[int] = 524_288_000
_METADATA_MAXIMUM_BYTES: Final[int] = 16_777_216
_BUNDLE_MAXIMUM_BYTES: Final[int] = 524_288_000
_MAXIMUM_NODES: Final[int] = 100_000
_CPU_TIME_MAXIMUM_MS: Final[int] = 1_200_000
_READ_CHUNK_BYTES: Final[int] = 1_048_576
_OPEN_NOFOLLOW: Final[int] = int(getattr(os, "O_NOFOLLOW", 0))
_OPEN_CLOEXEC: Final[int] = int(getattr(os, "O_CLOEXEC", 0))
_OPEN_BINARY: Final[int] = int(getattr(os, "O_BINARY", 0))
_SAFE_UINT_MAXIMUM: Final[int] = (1 << 53) - 1

_MANIFEST_FIELDS: Final[frozenset[str]] = frozenset(
    {
        "canonical_document_candidate",
        "manifest_digest",
        "material_candidates",
        "member_inventory",
        "output_inventory_digest",
        "parse_completeness_candidate",
        "protocol_id",
        "safety_scan_binding",
        "schema_version",
        "source_binding",
    }
)
_SOURCE_BINDING_FIELDS: Final[frozenset[str]] = frozenset(
    {
        "container_inventory_digest",
        "input_digest",
        "media_type",
        "parser_identity_digest",
        "parser_policy_digest",
        "probe_inventory_digest",
        "source_object_ref",
    }
)
_PARSE_CANDIDATE_FIELDS: Final[frozenset[str]] = frozenset(
    {
        "block_counts",
        "degradation_codes",
        "input_inventory_digest",
        "locator_reconstruction_count",
        "media_counts",
        "ocr_status",
        "page_counts",
        "part_counts",
        "resource_usage",
        "status",
        "table_counts",
        "termination_reason",
    }
)
_CANONICAL_CANDIDATE_FIELDS: Final[frozenset[str]] = frozenset(
    {"canonical_schema", "canonical_text_member", "locator_map_member", "structure_member"}
)
_MEMBER_FIELDS: Final[frozenset[str]] = frozenset({"digest", "name", "size_bytes"})
_SAFETY_BINDING_FIELDS: Final[frozenset[str]] = frozenset({"canonical_text_bytes", "canonical_text_digest"})
_COUNT_FIELDS: Final[frozenset[str]] = frozenset(
    {"duplicate", "empty", "observed", "parsed", "skipped", "unreadable", "unsupported"}
)
_RESOURCE_FIELDS: Final[frozenset[str]] = frozenset(
    {"cpu_time_ms", "elapsed_ms", "output_bytes", "peak_rss_bytes", "peak_temp_bytes"}
)
_STRUCTURE_FIELDS: Final[frozenset[str]] = frozenset({"nodes", "schema_id", "source_units"})
_NODE_FIELDS: Final[frozenset[str]] = frozenset({"byte_range", "material_kind", "node_ordinal", "node_path"})
_SOURCE_UNIT_FIELDS: Final[frozenset[str]] = frozenset({"ordinal", "outcome", "unit_kind"})
_LOCATOR_MAP_FIELDS: Final[frozenset[str]] = frozenset({"locators", "schema_id"})
_LOCATOR_FIELDS: Final[frozenset[str]] = frozenset({"byte_range", "locator_kind", "node_ordinal", "node_path"})
_BYTE_RANGE_FIELDS: Final[frozenset[str]] = frozenset({"end_byte_exclusive", "start_byte"})


class DoclingCandidateBundleError(RuntimeError):
    """解析候选的文件、模式、计数或身份无法由父进程复核。"""


@dataclass(frozen=True, slots=True)
class DoclingCanonicalNodeV1:
    """解析任务按稳定深度优先顺序输出的一份有界规范材料节点。"""

    material_kind: str
    node_path: tuple[str, ...]
    canonical_utf8: bytes
    embedded_workbook: EmbeddedWorkbookOriginV1 | None = None

    def __post_init__(self) -> None:
        """在工作任务写文件前拒绝空节点、未知类型和越界正文。"""

        if self.material_kind not in {"prose", "table"}:
            raise DoclingCandidateBundleError("docling_material_kind_invalid")
        if not self.node_path or any(not _valid_path_segment(value) for value in self.node_path):
            raise DoclingCandidateBundleError("docling_node_path_invalid")
        if not isinstance(self.canonical_utf8, bytes) or not (
            0 < len(self.canonical_utf8) <= CANONICAL_MATERIAL_MAXIMUM_BYTES_V1
        ):
            raise DoclingCandidateBundleError("docling_material_size_limit_exceeded")
        try:
            self.canonical_utf8.decode("utf-8", errors="strict")
        except UnicodeDecodeError:
            raise DoclingCandidateBundleError("docling_material_utf8_invalid") from None
        if self.embedded_workbook is not None:
            if self.material_kind != "table" or type(self.embedded_workbook) is not EmbeddedWorkbookOriginV1:
                raise DoclingCandidateBundleError("docling_embedded_workbook_invalid")
            self.embedded_workbook.require_table(self.canonical_utf8.decode("utf-8"))


@dataclass(frozen=True, slots=True)
class DoclingParserResourceUsageV1:
    """任务开始至归档有效载荷落盘后的资源候选；父进程仍按锁定上限核对。"""

    cpu_time_ms: int
    elapsed_ms: int
    peak_rss_bytes: int
    peak_temp_bytes: int

    def as_mapping(self, *, output_bytes: int) -> dict[str, int]:
        """形成不接受负数、布尔值或越界数值的固定字段集。

        参数:
            output_bytes（int）表示候选归档全部可变成员落盘后的精确字节数。

        返回:
            dict[str, int]: 经阶段资源上限验证的 CPU、历时、输出、常驻内存和临时空间计数。
        """

        values = {
            "cpu_time_ms": self.cpu_time_ms,
            "elapsed_ms": self.elapsed_ms,
            "output_bytes": output_bytes,
            "peak_rss_bytes": self.peak_rss_bytes,
            "peak_temp_bytes": self.peak_temp_bytes,
        }
        if any(type(value) is not int or not 0 <= value <= _SAFE_UINT_MAXIMUM for value in values.values()):
            raise DoclingCandidateBundleError("docling_resource_usage_invalid")
        if (
            self.cpu_time_ms > _CPU_TIME_MAXIMUM_MS
            or self.elapsed_ms > 600_000
            or output_bytes > _CANONICAL_MAXIMUM_BYTES
            or self.peak_rss_bytes > 8_589_934_592
            or self.peak_temp_bytes > 2_147_483_648
        ):
            raise DoclingCandidateBundleError("docling_resource_limit_exceeded")
        return values


def write_docling_candidate_bundle_v1(
    *,
    output_path: Path,
    source_object_ref: str,
    input_digest: str,
    media_type: ImportMediaTypeV1,
    probe_inventory_digest: str,
    container_inventory_digest: str | None,
    parser_identity_digest: str,
    parser_policy_digest: str,
    nodes: Iterable[DoclingCanonicalNodeV1],
    page_count: int,
    part_count: int,
    media_count: int,
    resource_usage_observer: Callable[[], DoclingParserResourceUsageV1],
) -> Mapping[str, object]:
    """流式写规范正文与具名元数据，再按固定顺序生成单一只读候选归档。

    本函数只形成工作任务候选，不生成数据库时间、解析结果引用、材料引用或安全
    结论。资源回调仅在惰性节点和可变体积归档成员全部落盘后调用一次；父进程
    必须重新读取归档中的每个字节，独立形成带自身摘要的正式解析结果。

    参数:
        output_path（Path）表示以 create-new 语义写入候选归档的绝对路径。
        source_object_ref（str）表示当前来源对象的规范 UUIDv7。
        input_digest（str）表示实际输入文件完整字节的 SHA-256 身份。
        media_type（ImportMediaTypeV1）表示分类器确认且解析器支持的文档媒体类型。
        probe_inventory_digest（str）表示文件格式探测证据清单摘要。
        container_inventory_digest（str | None）表示 OOXML 容器清单摘要；其他格式为空。
        parser_identity_digest（str）表示锁定解析器运行制品的整体摘要。
        parser_policy_digest（str）表示固定解析选项和资源限制的策略摘要。
        nodes（Iterable[DoclingCanonicalNodeV1]）表示解析器按来源顺序惰性产出的规范节点流。
        page_count（int）表示解析结果确认的页数。
        part_count（int）表示 OOXML 包语义部件数；PDF 可为零。
        media_count（int）表示解析结果确认的媒体对象数。
        resource_usage_observer（Callable[[], DoclingParserResourceUsageV1]）表示所有可变输出落盘后
            恰好读取一次的工作任务资源观察器。

    返回:
        Mapping[str, object]: 与已写只读候选归档逐字段一致的规范 manifest 对象。
    """

    _require_absolute_private_parent(output_path)
    _require_digest(input_digest, field_name="input_digest")
    _require_digest(probe_inventory_digest, field_name="probe_inventory_digest")
    if container_inventory_digest is not None:
        _require_digest(container_inventory_digest, field_name="container_inventory_digest")
    _require_digest(parser_identity_digest, field_name="parser_identity_digest")
    _require_digest(parser_policy_digest, field_name="parser_policy_digest")
    _require_uuidv7(source_object_ref, field_name="source_object_ref")
    if not isinstance(media_type, ImportMediaTypeV1):
        raise DoclingCandidateBundleError("docling_media_type_invalid")
    for name, count in (("page", page_count), ("part", part_count), ("media", media_count)):
        _require_uint(count, field_name=f"{name}_count")

    staging = output_path.parent / f".{output_path.name}.parts"
    try:
        staging.mkdir(mode=0o700)
    except OSError as error:
        raise DoclingCandidateBundleError("docling_candidate_staging_unavailable") from error
    owned_output: os.stat_result | None = None
    try:
        canonical_path = staging / _CANONICAL_TEXT_NAME
        structure_path = staging / _STRUCTURE_NAME
        locator_path = staging / _LOCATOR_MAP_NAME
        material_candidates, structure_nodes, locators, canonical_identity = _write_canonical_nodes(
            canonical_path,
            nodes,
        )
        if not material_candidates:
            raise DoclingCandidateBundleError("docling_materials_empty")
        recognized, ocr_status = _visual_coverage(structure_nodes, media_count)
        skipped_media = media_count - len(recognized)
        source_units = _source_units(
            page_count=page_count,
            part_count=part_count,
            block_count=len(structure_nodes),
            table_count=sum(node["material_kind"] == "table" for node in structure_nodes),
            media_count=media_count, recognized=recognized,
        )
        structure_bytes = canonical_json_bytes_v1(
            {"schema_id": "CanonicalStructureV1", "source_units": source_units, "nodes": structure_nodes}
        )
        locator_bytes = canonical_json_bytes_v1({"schema_id": "CanonicalLocatorMapV1", "locators": locators})
        _write_create_new(structure_path, (structure_bytes,))
        _write_create_new(locator_path, (locator_bytes,))
        member_inventory = [
            _member_identity(canonical_path, name=_CANONICAL_TEXT_NAME),
            _member_identity(structure_path, name=_STRUCTURE_NAME),
            _member_identity(locator_path, name=_LOCATOR_MAP_NAME),
        ]
        input_inventory_digest = _digest_bytes(
            canonical_json_bytes_v1(
                {
                    "container_inventory_digest": container_inventory_digest,
                    "input_digest": input_digest,
                    "media_type": media_type.value,
                    "probe_inventory_digest": probe_inventory_digest,
                    "source_object_ref": source_object_ref,
                }
            )
        )
        output_inventory_digest = _digest_bytes(
            canonical_json_bytes_v1(
                {
                    "material_candidates": material_candidates,
                    "member_inventory": member_inventory,
                }
            )
        )
        counts = _count_sets_from_source_units(source_units)

        def build_manifest_after_payload_write() -> bytes:
            """采样点不得早于惰性节点消费和三个可变体积归档成员落盘。"""

            resource_usage = resource_usage_observer()
            if not isinstance(resource_usage, DoclingParserResourceUsageV1):
                raise DoclingCandidateBundleError("docling_resource_usage_invalid")
            manifest_without_digest: dict[str, object] = {
                "canonical_document_candidate": {
                    "canonical_schema": _CANONICAL_SCHEMA,
                    "canonical_text_member": _CANONICAL_TEXT_NAME,
                    "locator_map_member": _LOCATOR_MAP_NAME,
                    "structure_member": _STRUCTURE_NAME,
                },
                "material_candidates": material_candidates,
                "member_inventory": member_inventory,
                "output_inventory_digest": output_inventory_digest,
                "parse_completeness_candidate": {
                    **counts,
                    "degradation_codes": [IMAGES_NOT_INTERPRETED_V1] if skipped_media else [],
                    "input_inventory_digest": input_inventory_digest,
                    "locator_reconstruction_count": 0,
                    "ocr_status": ocr_status,
                    "resource_usage": resource_usage.as_mapping(output_bytes=canonical_identity[1]),
                    "status": "complete_with_known_limitations" if skipped_media else "complete",
                    "termination_reason": "completed",
                },
                "protocol_id": _PROTOCOL_ID,
                "safety_scan_binding": {
                    "canonical_text_bytes": canonical_identity[1],
                    "canonical_text_digest": canonical_identity[0],
                },
                "schema_version": 1,
                "source_binding": {
                    "container_inventory_digest": container_inventory_digest,
                    "input_digest": input_digest,
                    "media_type": media_type.value,
                    "parser_identity_digest": parser_identity_digest,
                    "parser_policy_digest": parser_policy_digest,
                    "probe_inventory_digest": probe_inventory_digest,
                    "source_object_ref": source_object_ref,
                },
            }
            manifest_digest_input = canonical_json_bytes_v1(manifest_without_digest)
            manifest = {
                **manifest_without_digest,
                "manifest_digest": _digest_bytes(manifest_digest_input),
            }
            manifest_bytes = canonical_json_bytes_v1(manifest)
            if len(manifest_bytes) > _METADATA_MAXIMUM_BYTES:
                raise DoclingCandidateBundleError("docling_manifest_limit_exceeded")
            return manifest_bytes

        owned_output = _write_bundle(
            output_path=output_path,
            manifest_bytes_factory=build_manifest_after_payload_write,
            named_paths=(
                (_CANONICAL_TEXT_NAME, canonical_path),
                (_STRUCTURE_NAME, structure_path),
                (_LOCATOR_MAP_NAME, locator_path),
            ),
        )
        if _file_identity(output_path.stat(follow_symlinks=False)) != _file_identity(owned_output):
            raise DoclingCandidateBundleError("docling_candidate_output_identity_changed")
        bundle_identity = _member_identity(output_path, name="candidate.tar")
        bundle_size = _require_uint(
            bundle_identity["size_bytes"],
            field_name="candidate bundle size",
            minimum=1,
        )
        if bundle_size > _BUNDLE_MAXIMUM_BYTES:
            raise DoclingCandidateBundleError("docling_output_limit_exceeded")
        return {
            "block_count": len(structure_nodes),
            "media_count": media_count,
            "output_digest": bundle_identity["digest"],
            "output_size_bytes": bundle_identity["size_bytes"],
            "page_count": page_count,
            "part_count": part_count,
            "table_count": sum(node["material_kind"] == "table" for node in structure_nodes),
        }
    except BaseException:
        # _write_bundle 只移交完整归档；未曾创建、创建冲突或被替换的文件都不属于本次清理。
        if owned_output is not None:
            _remove_owned_bundle_v1(output_path, owned_output)
        raise
    finally:
        shutil.rmtree(staging, ignore_errors=True)


def _write_canonical_nodes(
    path: Path,
    nodes: Iterable[DoclingCanonicalNodeV1],
) -> tuple[list[dict[str, object]], list[dict[str, object]], list[dict[str, object]], tuple[str, int]]:
    """逐节点写正文并用真实偏移形成材料、结构和定位候选。"""

    digest = sha256()
    offset = 0
    candidates: list[dict[str, object]] = []
    structure_nodes: list[dict[str, object]] = []
    locators: list[dict[str, object]] = []
    descriptor = _open_create_new(path)
    try:
        for ordinal, node in enumerate(nodes, start=1):
            if ordinal > _MAXIMUM_NODES:
                raise DoclingCandidateBundleError("docling_node_inventory_limit_exceeded")
            if not isinstance(node, DoclingCanonicalNodeV1):
                raise DoclingCandidateBundleError("docling_node_invalid")
            payload = node.canonical_utf8
            if offset and not payload.startswith(b"\n"):
                payload = b"\n" + payload
            if len(payload) > CANONICAL_MATERIAL_MAXIMUM_BYTES_V1:
                raise DoclingCandidateBundleError("docling_material_size_limit_exceeded")
            start = offset
            _write_all(descriptor, payload)
            digest.update(payload)
            offset += len(payload)
            if offset > _CANONICAL_MAXIMUM_BYTES:
                raise DoclingCandidateBundleError("docling_canonical_output_limit_exceeded")
            byte_range = {"end_byte_exclusive": offset, "start_byte": start}
            locator: dict[str, object] = {
                "byte_range": byte_range,
                "locator_kind": "canonical_node",
                "node_ordinal": ordinal,
                "node_path": list(node.node_path),
            }
            structure_node: dict[str, object] = {
                "byte_range": byte_range,
                "material_kind": node.material_kind,
                "node_ordinal": ordinal,
                "node_path": list(node.node_path),
            }
            if node.embedded_workbook is not None:
                locator["embedded_workbook"] = node.embedded_workbook.to_object()
                structure_node["embedded_workbook"] = node.embedded_workbook.to_object()
            candidates.append(
                {
                    "byte_range": byte_range,
                    "material_kind": node.material_kind,
                    "node_ordinal": ordinal,
                    "parent_locator": locator,
                }
            )
            structure_nodes.append(structure_node)
            locators.append(locator)
        if offset == 0:
            raise DoclingCandidateBundleError("docling_canonical_output_empty")
        os.fsync(descriptor)
    except BaseException:
        with suppress(OSError):
            os.close(descriptor)
        with suppress(OSError):
            path.unlink()
        raise
    else:
        os.close(descriptor)
    return candidates, structure_nodes, locators, (_digest_hex(digest.hexdigest()), offset)


def _visual_coverage(nodes: Sequence[Mapping[str, object]], media_count: int) -> tuple[set[int], str]:
    """已读媒体必须具有受约束的来源、识别方法及实际正文位置。"""
    result: set[int] = set()
    partial = False
    for node in nodes:
        path = node["node_path"]
        if not isinstance(path, list) or len(path) < 12 or path[-9] not in ("visual-unit", "visual-partial"):
            continue
        ordinal = path[-8]
        if (not isinstance(ordinal, str) or not ordinal.isascii() or not ordinal.isdecimal()
                or not 1 <= int(ordinal) <= media_count or path[-7] not in ("ocr", "visual")):
            raise DoclingCandidateBundleError("docling_visual_locator_invalid")
        if path[-9] == "visual-unit":
            result.add(int(ordinal))
        else:
            partial = True
    return result, "host_recognized" if result else "host_partial" if partial else "disabled"


def _source_units(
    *, page_count: int, part_count: int, block_count: int, table_count: int, media_count: int, recognized: set[int]
) -> list[dict[str, object]]:
    """把工作任务已观察的每个结构登记为可由父进程重新计数的具名项。"""

    result: list[dict[str, object]] = []
    for kind, count in (
        ("page", page_count),
        ("part", part_count),
        ("block", block_count),
        ("table", table_count),
        ("media", media_count),
    ):
        for ordinal in range(1, count + 1):
            result.append(
                {
                    "ordinal": ordinal,
                    "outcome": "skipped" if kind == "media" and ordinal not in recognized else "parsed",
                    "unit_kind": kind,
                }
            )
    return result


def _count_sets_from_source_units(units: Sequence[Mapping[str, object]]) -> dict[str, object]:
    """仅按具名结构清单重算五类完整性计数。"""

    result: dict[str, object] = {}
    for kind in ("page", "part", "block", "table", "media"):
        selected = [unit for unit in units if unit["unit_kind"] == kind]
        result[f"{kind}_counts"] = {
            "duplicate": 0,
            "empty": 0,
            "observed": len(selected),
            "parsed": sum(unit["outcome"] == "parsed" for unit in selected),
            "skipped": sum(unit["outcome"] == "skipped" for unit in selected),
            "unreadable": 0,
            "unsupported": 0,
        }
    return result


def _write_bundle(
    *,
    output_path: Path,
    manifest_bytes_factory: Callable[[], bytes],
    named_paths: Sequence[tuple[str, Path]],
) -> os.stat_result:
    """先落盘归档有效载荷，再生成末尾 manifest，成功后移交完整输出的文件身份。

    资源度量覆盖三个可变体积成员的写入与同步；manifest 不能计入自身。只有
    create-new 成功的调用拥有部分归档清理责任，完整归档随后由外层完成身份验证。
    """

    try:
        raw = output_path.open("xb")
    except FileExistsError:
        raise DoclingCandidateBundleError("docling_candidate_output_exists") from None
    except OSError as error:
        raise DoclingCandidateBundleError("docling_candidate_bundle_write_failed") from error
    owned: os.stat_result | None = None
    try:
        with raw:
            owned = os.fstat(raw.fileno())
            with tarfile.open(fileobj=raw, mode="w", format=tarfile.USTAR_FORMAT) as archive:
                for name, path in named_paths:
                    identity = path.stat(follow_symlinks=False)
                    if not stat.S_ISREG(identity.st_mode) or identity.st_nlink != 1:
                        raise DoclingCandidateBundleError("docling_candidate_member_identity_invalid")
                    with path.open("rb") as source:
                        archive.addfile(_tar_info(name, identity.st_size), source)
                raw.flush()
                os.fsync(raw.fileno())
                manifest_bytes = manifest_bytes_factory()
                manifest_info = _tar_info(_MANIFEST_NAME, len(manifest_bytes))
                archive.addfile(manifest_info, io.BytesIO(manifest_bytes))
            raw.flush()
            os.fsync(raw.fileno())
            owned = os.fstat(raw.fileno())
    except BaseException as error:
        if owned is not None:
            _remove_owned_bundle_v1(output_path, owned)
        if isinstance(error, OSError | tarfile.TarError):
            raise DoclingCandidateBundleError("docling_candidate_bundle_write_failed") from error
        raise
    return owned


def _remove_owned_bundle_v1(path: Path, identity: os.stat_result) -> None:
    """仅回收仍绑定本次 create-new inode 的候选，原错误不被清理故障替换。

    工作目录的私有性由调用入口验证；出现名字替换时不扫描、不追踪其他名称或删除替换物。
    """
    with suppress(OSError):
        if os.path.samestat(identity, path.stat(follow_symlinks=False)):
            path.unlink()


def _tar_info(name: str, size_bytes: int) -> tarfile.TarInfo:
    """形成时间字段固定、无扩展头和无特权位的普通文件成员。"""

    info = tarfile.TarInfo(name=name)
    info.size = size_bytes
    info.mode = 0o400
    info.uid = DOCUMENT_PARSER_UID_V1
    info.gid = DOCUMENT_PARSER_GID_V1
    info.uname = ""
    info.gname = ""
    info.mtime = 0
    info.type = tarfile.REGTYPE
    return info


class PosixDoclingCandidateValidationV1(CanonicalParseResultValidationPort):
    """在领取专属目录内拆出候选，并从实际文件重建全部提交语义。"""

    def __init__(
        self,
        *,
        work_directory: Path,
        classifier_identity_digest: str,
        identity_ref_factory: Callable[[], str],
        storage_capacity: StorageCapacityObservationPort,
    ) -> None:
        """绑定唯一工作目录、分类器制品身份和 UUIDv7 身份来源。

        参数:
            work_directory（Path）表示当前领取专属且用于拆包后立即清理的绝对工作目录。
            classifier_identity_digest（str）表示父进程已核对的分类器制品 SHA-256 身份。
            identity_ref_factory（Callable[[], str]）表示为正式结果生成规范 UUIDv7 的唯一来源。
            storage_capacity（StorageCapacityObservationPort）表示父任务实际 CAS 数据挂载的即时容量；仅限制父验证落盘。
        """

        if not isinstance(work_directory, Path) or not work_directory.is_absolute():
            raise KnowledgeContractError("解析候选工作目录必须是绝对 Path")
        if os.name != "posix":
            raise KnowledgeContractError("解析候选稳定文件只支持 POSIX 生产边界")
        if not all(hasattr(os, name) for name in ("O_NOFOLLOW", "O_CLOEXEC", "pread")):
            raise KnowledgeContractError("解析候选稳定文件能力不可用")
        self._work_directory = work_directory
        self._classifier_identity_digest = _require_digest(
            classifier_identity_digest,
            field_name="classifier_identity_digest",
        )
        if not callable(identity_ref_factory):
            raise TypeError("解析候选身份工厂必须可调用")
        self._identity_ref_factory = identity_ref_factory
        self._storage_capacity = storage_capacity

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
        """只从稳定候选 FD 流式拆包；退出时清理本次创建的对象验证目录。

        参数:
            package（ImmutableImportPackageV1）表示当前领取的不可变资料包身份。
            item（ImportObjectV1）表示候选必须重新绑定的来源对象清单项。
            classification（FileFormatDetectionResultV1）表示父进程已验证的格式与容器证据。
            candidate（DocumentParseCandidatePort）表示由工作任务返回且尚未采信的稳定候选 FD。
            classified_at（datetime）表示分类完成并将进入正式结果的 UTC 数据库时间。

        产出:
            CanonicalParseValidationSessionPort: 从实际归档重建、仅在上下文内有效的验证会话。
        """

        _require_classification_and_candidate(
            package=package,
            item=item,
            classification=classification,
            candidate=candidate,
        )
        classified_at = _require_utc(classified_at, field_name="classified_at")
        object_directory = self._work_directory / f"parse-{item.source_object_ref}"
        self._storage_capacity.observe_capacity().require_persistent_write()
        try:
            object_directory.mkdir(mode=0o700)
        except OSError as error:
            raise DoclingCandidateBundleError("docling_validation_directory_unavailable") from error
        session: _ValidatedCandidateSessionV1 | None = None
        try:
            decoded = _decode_bundle_to_directory(
                candidate=candidate,
                directory=object_directory,
                storage_capacity=self._storage_capacity,
            )
            session = _build_validation_session(
                decoded=decoded,
                directory=object_directory,
                package=package,
                item=item,
                classification=classification,
                metadata=candidate.metadata,
                classified_at=classified_at,
                classifier_identity_digest=self._classifier_identity_digest,
                identity_ref_factory=self._identity_ref_factory,
                storage_capacity=self._storage_capacity,
            )
            yield session
        except ImportClaimProcessorIntegrityError:
            raise
        except (DoclingCandidateBundleError, KnowledgeContractError) as error:
            raise ImportClaimProcessorIntegrityError("解析候选不能形成完整规范结果") from error
        finally:
            if session is not None:
                session.close()
            _remove_validation_directory(object_directory)


@dataclass(frozen=True, slots=True)
class _DecodedBundleV1:
    """父进程从真实归档成员重算出的文件身份与规范元数据。"""

    manifest: Mapping[str, object]
    canonical: _StablePathStoredContentV1
    structure_bytes: bytes
    locator_map_bytes: bytes
    member_inventory: tuple[Mapping[str, object], ...]


@dataclass(frozen=True, slots=True)
class _MaterialDraftV1:
    """已与规范正文范围和稳定定位绑定、等待父进程分配引用的材料。"""

    material_ref: str
    material_kind: str
    parent_locator: Mapping[str, object]
    content: _StablePathStoredContentV1


def _material_identifier_aliases_v1(draft: _MaterialDraftV1) -> tuple[Mapping[str, object], ...]:
    """只从同次已扫描且稳定的规范材料正文抽取标识，不采用解析器声明的别名。"""
    with draft.content.open_reader() as reader:
        raw = b"".join(reader.iter_chunks())
        if len(raw) != draft.content.size_bytes or _digest_hex(sha256(raw).hexdigest()) != draft.content.digest:
            raise DoclingCandidateBundleError("docling_material_alias_content_changed")
        aliases = material_identifier_aliases_v1(
            material_ref=draft.material_ref, text=raw.decode("utf-8", errors="strict")
        )
        reader.verify_unchanged()
    return aliases


class _ValidatedCandidateSessionV1(CanonicalParseValidationSessionPort):
    """保留父进程验证后的文件与候选，最终只绑定真实扫描和安全结果。"""

    def __init__(
        self,
        *,
        canonical_text: _StablePathStoredContentV1,
        materials: tuple[_MaterialDraftV1, ...],
        package: ImmutableImportPackageV1,
        item: ImportObjectV1,
        metadata: DocumentParseCandidateMetadataV1,
        classification: FileFormatDetectionResultV1,
        classified_at: datetime,
        classifier_identity_digest: str,
        file_format_detection_result_ref: str,
        document_parse_result_ref: str,
        canonical_document_ref: str,
        parse_candidate: Mapping[str, object],
        output_inventory_digest: str,
        structure_digest: str,
        locator_map_digest: str,
    ) -> None:
        self._canonical_text = canonical_text
        self._materials = materials
        self._package = package
        self._item = item
        self._metadata = metadata
        self._classification = classification
        self._classified_at = classified_at
        self._classifier_identity_digest = classifier_identity_digest
        self._file_format_detection_result_ref = file_format_detection_result_ref
        self._document_parse_result_ref = document_parse_result_ref
        self._canonical_document_ref = canonical_document_ref
        self._parse_candidate = parse_candidate
        self._output_inventory_digest = output_inventory_digest
        self._structure_digest = structure_digest
        self._locator_map_digest = locator_map_digest
        self._finalized = False
        self._closed = False

    @property
    def canonical_text(self) -> StableStoredContentPort:
        """返回从真实候选成员复制并重算摘要的完整规范正文。"""

        self._require_open()
        return self._canonical_text

    def iter_safety_segments(self) -> Iterable[CanonicalSafetySegmentV1]:
        """逐材料读取不超过 8 MiB 的精确正文，覆盖完整规范文档且不重排。"""

        self._require_open()
        for material in self._materials:
            yield CanonicalSafetySegmentV1(
                segment_ref=material.material_ref,
                canonical_utf8=_read_stored_content(material.content),
            )

    def finalize(
        self,
        *,
        canonical_scan: MalwareScanResultV1,
        safety: CanonicalContentSafetyCandidateV1,
        completed_at: datetime,
    ) -> CanonicalParseResultV1:
        """绑定第二次真实扫描和内容规则候选，生成格式检测、解析、规范文档及材料四类带自身摘要的结果对象。"""

        self._require_open()
        if self._finalized:
            raise ImportClaimProcessorIntegrityError("解析候选验证会话不得重复完成")
        self._finalized = True
        completed_at = _require_utc(completed_at, field_name="completed_at")
        if completed_at < self._classified_at:
            raise ImportClaimProcessorIntegrityError("解析完成时间早于分类时间")
        _require_canonical_scan_binding(canonical_scan, canonical=self._canonical_text)
        if not isinstance(safety, CanonicalContentSafetyCandidateV1) or safety.findings:
            raise ImportClaimProcessorIntegrityError("规范内容安全检查候选无效")
        item = self._item
        package = self._package
        file_format_detection_result = _sealed(
            {
                "classified_at": _utc_text(self._classified_at),
                "classifier_identity": {"artifact_digest": self._classifier_identity_digest},
                "container_inventory_digest": self._classification.container_inventory_digest,
                "declared_media_type": item.media_type.value,
                "detected_format": item.media_type.value,
                "detected_media_type": item.media_type.value,
                "finding_codes": [],
                "package_ref": package.package_ref,
                "probe_inventory_digest": self._classification.probe_inventory_digest,
                "reason": "accepted",
                "file_format_detection_result_ref": self._file_format_detection_result_ref,
                "source_byte_digest": item.sha256,
                "source_object_ref": item.source_object_ref,
                "status": "accepted",
            },
            digest_field="file_format_detection_result_digest",
            field_name="file format detection result",
        )
        document_parse_result = _sealed(
            {
                **self._parse_candidate,
                "completed_at": _utc_text(completed_at),
                "output_inventory_digest": self._output_inventory_digest,
                "package_ref": package.package_ref,
                "parser_identity": {
                    "artifact_digest": self._metadata.parser_identity_digest,
                    "coverage_contract": TEXT_AND_MEDIA_COVERAGE_V2,
                },
                "parser_policy_digest": self._metadata.parser_policy_digest,
                "document_parse_result_ref": self._document_parse_result_ref,
                "schema_version": 1,
                "source_object_ref": item.source_object_ref,
            },
            digest_field="document_parse_result_digest",
            field_name="document parse result",
        )
        content_safety_result_digest = _content_safety_result_digest(
            canonical_scan=canonical_scan,
            safety=safety,
        )
        canonical_object = _sealed(
            {
                "canonical_document_ref": self._canonical_document_ref,
                "canonical_schema": _CANONICAL_SCHEMA,
                "canonical_text_bytes": self._canonical_text.size_bytes,
                "canonical_text_digest": self._canonical_text.digest,
                "locator_map_digest": self._locator_map_digest,
                "document_parse_result_digest": document_parse_result.digest,
                "content_safety_result_digest": content_safety_result_digest,
                "source_byte_digest": item.sha256,
                "source_object_ref": item.source_object_ref,
                "structure_digest": self._structure_digest,
            },
            digest_field="canonical_document_digest",
            field_name="canonical document",
        )
        materials: list[ParsedMaterialV1] = []
        for draft in self._materials:
            material_object = _sealed(
                {
                    "acl_policy_ref": item.acl_policy_ref,
                    "business_effective_at": item.business_effective_at,
                    "business_timezone": item.business_timezone,
                    "canonical_document_ref": self._canonical_document_ref,
                    "classification_ref": item.classification_ref,
                    "content_digest": draft.content.digest,
                    "material_kind": draft.material_kind,
                    "material_ref": draft.material_ref,
                    "parent_locator": draft.parent_locator,
                    "source_version_ref": item.source_version_ref,
                },
                digest_field="material_digest",
                field_name="material",
            )
            materials.append(
                ParsedMaterialV1(
                    material_full_canonical_bytes=material_object.full_canonical_bytes,
                    material_digest_input_canonical_bytes=material_object.digest_input_canonical_bytes,
                    canonical_content=draft.content,
                    identifier_aliases=_material_identifier_aliases_v1(draft),
                )
            )
        return CanonicalParseResultV1(
            file_format_detection_result_full_canonical_bytes=(file_format_detection_result.full_canonical_bytes),
            file_format_detection_result_digest_input_canonical_bytes=(
                file_format_detection_result.digest_input_canonical_bytes
            ),
            document_parse_result_full_canonical_bytes=(document_parse_result.full_canonical_bytes),
            document_parse_result_digest_input_canonical_bytes=(document_parse_result.digest_input_canonical_bytes),
            canonical_document_result_full_canonical_bytes=canonical_object.full_canonical_bytes,
            canonical_document_result_digest_input_canonical_bytes=(canonical_object.digest_input_canonical_bytes),
            canonical_text=self._canonical_text,
            materials=tuple(materials),
        )

    def close(self) -> None:
        """标记会话关闭；精确文件由拥有该目录的外层上下文统一清除。"""

        self._closed = True

    def _require_open(self) -> None:
        if self._closed:
            raise ImportClaimProcessorIntegrityError("解析候选验证会话已关闭")


def _build_validation_session(
    *,
    decoded: _DecodedBundleV1,
    directory: Path,
    package: ImmutableImportPackageV1,
    item: ImportObjectV1,
    classification: FileFormatDetectionResultV1,
    metadata: DocumentParseCandidateMetadataV1,
    classified_at: datetime,
    classifier_identity_digest: str,
    identity_ref_factory: Callable[[], str],
    storage_capacity: StorageCapacityObservationPort,
) -> _ValidatedCandidateSessionV1:
    """从实际文件、结构和定位重建候选，并分配不由工作任务控制的引用。"""

    manifest = decoded.manifest
    source = _mapping(manifest["source_binding"], field_name="source_binding")
    _require_exact_fields(source, _SOURCE_BINDING_FIELDS, field_name="source_binding")
    if (
        source["source_object_ref"] != item.source_object_ref
        or source["input_digest"] != item.sha256
        or source["media_type"] != item.media_type.value
        or source["probe_inventory_digest"] != classification.probe_inventory_digest
        or source["container_inventory_digest"] != classification.container_inventory_digest
        or source["parser_identity_digest"] != metadata.parser_identity_digest
        or source["parser_policy_digest"] != metadata.parser_policy_digest
    ):
        raise DoclingCandidateBundleError("docling_source_binding_mismatch")

    parse_candidate = _mapping(
        manifest["parse_completeness_candidate"],
        field_name="parse_completeness_candidate",
    )
    _require_exact_fields(parse_candidate, _PARSE_CANDIDATE_FIELDS, field_name="parse_completeness_candidate")
    try:
        validate_text_parse_completeness_v1(parse_candidate)
    except KnowledgeContractError as error:
        raise DoclingCandidateBundleError("docling_parse_not_complete") from error
    input_inventory_digest = _digest_bytes(
        canonical_json_bytes_v1(
            {
                "container_inventory_digest": classification.container_inventory_digest,
                "input_digest": item.sha256,
                "media_type": item.media_type.value,
                "probe_inventory_digest": classification.probe_inventory_digest,
                "source_object_ref": item.source_object_ref,
            }
        )
    )
    if parse_candidate["input_inventory_digest"] != input_inventory_digest:
        raise DoclingCandidateBundleError("docling_input_inventory_digest_mismatch")
    _require_resource_usage(parse_candidate["resource_usage"], canonical_size=decoded.canonical.size_bytes)

    structure = _decode_metadata(decoded.structure_bytes, field_name="canonical structure")
    locator_map = _decode_metadata(decoded.locator_map_bytes, field_name="canonical locator map")
    counted, candidates = _validate_structure_and_locators(
        structure=structure,
        locator_map=locator_map,
        canonical_path=decoded.canonical.path,
        canonical_size=decoded.canonical.size_bytes,
    )
    for key in ("page_counts", "part_counts", "block_counts", "table_counts", "media_counts", "ocr_status"):
        if parse_candidate[key] != counted[key]:
            raise DoclingCandidateBundleError("docling_structure_count_mismatch")
    _require_metadata_count_binding(metadata, item=item, counted=counted)
    manifest_candidates = manifest["material_candidates"]
    if manifest_candidates != candidates:
        raise DoclingCandidateBundleError("docling_material_candidates_mismatch")
    output_inventory_digest = _digest_bytes(
        canonical_json_bytes_v1(
            {
                "material_candidates": candidates,
                "member_inventory": list(decoded.member_inventory),
            }
        )
    )
    if manifest["output_inventory_digest"] != output_inventory_digest:
        raise DoclingCandidateBundleError("docling_output_inventory_digest_mismatch")
    _validate_safety_binding(manifest["safety_scan_binding"], canonical=decoded.canonical)
    canonical_candidate = _mapping(
        manifest["canonical_document_candidate"],
        field_name="canonical_document_candidate",
    )
    _require_exact_fields(
        canonical_candidate,
        _CANONICAL_CANDIDATE_FIELDS,
        field_name="canonical_document_candidate",
    )
    if canonical_candidate != {
        "canonical_schema": _CANONICAL_SCHEMA,
        "canonical_text_member": _CANONICAL_TEXT_NAME,
        "locator_map_member": _LOCATOR_MAP_NAME,
        "structure_member": _STRUCTURE_NAME,
    }:
        raise DoclingCandidateBundleError("docling_canonical_candidate_invalid")

    generated_refs = [_new_ref(identity_ref_factory, field_name="validation ref") for _ in range(3 + len(candidates))]
    if len(set(generated_refs)) != len(generated_refs):
        raise DoclingCandidateBundleError("docling_validation_ref_reused")
    format_ref, parse_ref, canonical_ref, *material_refs = generated_refs
    materials: list[_MaterialDraftV1] = []
    with decoded.canonical.open_reader() as canonical_reader:
        for sequence, (material_ref, candidate_row) in enumerate(
            zip(sorted(material_refs), candidates, strict=True),
            start=1,
        ):
            byte_range = _mapping(candidate_row["byte_range"], field_name="material byte_range")
            material_kind = candidate_row["material_kind"]
            if not isinstance(material_kind, str) or material_kind not in {"prose", "table"}:
                raise DoclingCandidateBundleError("docling_material_kind_invalid")
            storage_capacity.observe_capacity().require_persistent_write()
            content = _copy_material_range(
                source=canonical_reader,
                destination=directory / f"material-{sequence:06d}.txt",
                start_byte=_require_uint(byte_range["start_byte"], field_name="material start_byte"),
                end_byte_exclusive=_require_uint(
                    byte_range["end_byte_exclusive"],
                    field_name="material end_byte_exclusive",
                    minimum=1,
                ),
            )
            materials.append(
                _MaterialDraftV1(
                    material_ref=material_ref,
                    material_kind=material_kind,
                    parent_locator=_mapping(candidate_row["parent_locator"], field_name="parent_locator"),
                    content=content,
                )
            )
    return _ValidatedCandidateSessionV1(
        canonical_text=decoded.canonical,
        materials=tuple(materials),
        package=package,
        item=item,
        metadata=metadata,
        classification=classification,
        classified_at=classified_at,
        classifier_identity_digest=classifier_identity_digest,
        file_format_detection_result_ref=format_ref,
        document_parse_result_ref=parse_ref,
        canonical_document_ref=canonical_ref,
        parse_candidate=parse_candidate,
        output_inventory_digest=output_inventory_digest,
        structure_digest=_digest_bytes(decoded.structure_bytes),
        locator_map_digest=_digest_bytes(decoded.locator_map_bytes),
    )


def _decode_bundle_to_directory(
    *,
    candidate: DocumentParseCandidatePort,
    directory: Path,
    storage_capacity: StorageCapacityObservationPort,
) -> _DecodedBundleV1:
    """按固定顺序读取四个普通成员，不调用 tar 解压路径逻辑。"""

    candidate.verify_unchanged()
    try:
        duplicated = os.dup(candidate.descriptor)
    except OSError as error:
        raise DoclingCandidateBundleError("docling_candidate_descriptor_invalid") from error
    manifest_bytes: bytes | None = None
    identities: list[Mapping[str, object]] = []
    canonical: _StablePathStoredContentV1 | None = None
    structure_bytes: bytes | None = None
    locator_bytes: bytes | None = None
    try:
        with os.fdopen(duplicated, "rb", closefd=True) as raw:
            duplicated = -1
            try:
                with tarfile.open(fileobj=raw, mode="r|") as archive:
                    for expected_name in _MEMBER_ORDER:
                        member = archive.next()
                        if member is None:
                            raise DoclingCandidateBundleError("docling_candidate_member_missing")
                        _require_tar_member(member, expected_name=expected_name)
                        stream = archive.extractfile(member)
                        if stream is None:
                            raise DoclingCandidateBundleError("docling_candidate_member_unreadable")
                        if expected_name == _MANIFEST_NAME:
                            if not 0 < member.size <= _METADATA_MAXIMUM_BYTES:
                                raise DoclingCandidateBundleError("docling_manifest_limit_exceeded")
                            manifest_bytes = _read_exact_stream(stream, member.size)
                            continue
                        maximum = (
                            _CANONICAL_MAXIMUM_BYTES
                            if expected_name == _CANONICAL_TEXT_NAME
                            else _METADATA_MAXIMUM_BYTES
                        )
                        if not 0 < member.size <= maximum:
                            raise DoclingCandidateBundleError("docling_candidate_member_limit_exceeded")
                        path = directory / expected_name
                        storage_capacity.observe_capacity().require_persistent_write()
                        identity = _copy_tar_member(
                            stream=stream,
                            path=path,
                            expected_size=member.size,
                            require_utf8=expected_name == _CANONICAL_TEXT_NAME,
                        )
                        identities.append(
                            {"digest": identity.digest, "name": expected_name, "size_bytes": identity.size_bytes}
                        )
                        if expected_name == _CANONICAL_TEXT_NAME:
                            canonical = identity
                        elif expected_name == _STRUCTURE_NAME:
                            structure_bytes = _read_stored_content(identity)
                        else:
                            locator_bytes = _read_stored_content(identity)
                    if archive.next() is not None:
                        raise DoclingCandidateBundleError("docling_candidate_member_unexpected")
            except (tarfile.TarError, EOFError) as error:
                raise DoclingCandidateBundleError("docling_candidate_tar_invalid") from error
    finally:
        if duplicated >= 0:
            os.close(duplicated)
    candidate.verify_unchanged()
    if manifest_bytes is None or canonical is None or structure_bytes is None or locator_bytes is None:
        raise DoclingCandidateBundleError("docling_candidate_member_missing")
    manifest = _decode_manifest(manifest_bytes)
    expected_inventory = manifest["member_inventory"]
    if expected_inventory != identities:
        raise DoclingCandidateBundleError("docling_member_inventory_mismatch")
    return _DecodedBundleV1(
        manifest=manifest,
        canonical=canonical,
        structure_bytes=structure_bytes,
        locator_map_bytes=locator_bytes,
        member_inventory=tuple(identities),
    )


def _decode_manifest(value: bytes) -> Mapping[str, object]:
    """证明候选 manifest 是固定字段、自身摘要正确的规范 JSON。"""

    try:
        manifest = decode_canonical_json_object_v1(value, field_name="docling candidate manifest")
        sealed = CanonicalSelfDigestObjectV1.from_mapping(
            manifest,
            digest_field="manifest_digest",
            field_name="docling candidate manifest",
        )
    except KnowledgeContractError as error:
        raise DoclingCandidateBundleError("docling_candidate_manifest_invalid") from error
    if sealed.full_canonical_bytes != value:
        raise DoclingCandidateBundleError("docling_candidate_manifest_not_canonical")
    _require_exact_fields(manifest, _MANIFEST_FIELDS, field_name="candidate manifest")
    if (type(manifest["schema_version"]) is not int or manifest["schema_version"] != 1
            or manifest["protocol_id"] != _PROTOCOL_ID):
        raise DoclingCandidateBundleError("docling_candidate_protocol_mismatch")
    members = manifest["member_inventory"]
    if not isinstance(members, list) or len(members) != 3:
        raise DoclingCandidateBundleError("docling_member_inventory_invalid")
    for index, member in enumerate(members):
        row = _mapping(member, field_name=f"member_inventory[{index}]")
        _require_exact_fields(row, _MEMBER_FIELDS, field_name=f"member_inventory[{index}]")
        if row["name"] != _PAYLOAD_MEMBER_ORDER[index]:
            raise DoclingCandidateBundleError("docling_member_inventory_order_invalid")
        _require_digest(row["digest"], field_name="member digest")
        _require_uint(row["size_bytes"], field_name="member size", minimum=1)
    return manifest


def _validate_structure_and_locators(
    *,
    structure: Mapping[str, object],
    locator_map: Mapping[str, object],
    canonical_path: Path,
    canonical_size: int,
) -> tuple[Mapping[str, object], list[Mapping[str, object]]]:
    """从结构清单重新计数，并逐范围证明材料覆盖完整 UTF-8 正文。"""

    _require_exact_fields(structure, _STRUCTURE_FIELDS, field_name="canonical structure")
    _require_exact_fields(locator_map, _LOCATOR_MAP_FIELDS, field_name="canonical locator map")
    if structure["schema_id"] != "CanonicalStructureV1" or locator_map["schema_id"] != "CanonicalLocatorMapV1":
        raise DoclingCandidateBundleError("docling_canonical_metadata_schema_invalid")
    units_raw = structure["source_units"]
    nodes_raw = structure["nodes"]
    locators_raw = locator_map["locators"]
    if (
        not isinstance(units_raw, list)
        or not isinstance(nodes_raw, list)
        or not isinstance(locators_raw, list)
        or not nodes_raw
        or len(nodes_raw) != len(locators_raw)
        or len(nodes_raw) > _MAXIMUM_NODES
    ):
        raise DoclingCandidateBundleError("docling_canonical_metadata_inventory_invalid")
    unit_rows: list[Mapping[str, object]] = []
    expected_ordinals: dict[str, int] = {kind: 1 for kind in ("page", "part", "block", "table", "media")}
    outcomes = {key: 0 for key in _COUNT_FIELDS}
    per_kind: dict[str, dict[str, int]] = {
        kind: outcomes.copy() for kind in ("page", "part", "block", "table", "media")
    }
    for index, raw in enumerate(units_raw):
        row = _mapping(raw, field_name=f"source_units[{index}]")
        _require_exact_fields(row, _SOURCE_UNIT_FIELDS, field_name=f"source_units[{index}]")
        kind = row["unit_kind"]
        outcome = row["outcome"]
        if (
            not isinstance(kind, str)
            or not isinstance(outcome, str)
            or kind not in per_kind
            or outcome not in _COUNT_FIELDS - {"observed"}
        ):
            raise DoclingCandidateBundleError("docling_source_unit_invalid")
        ordinal = _require_uint(row["ordinal"], field_name="source unit ordinal", minimum=1)
        if ordinal != expected_ordinals[kind]:
            raise DoclingCandidateBundleError("docling_source_unit_ordinal_invalid")
        expected_ordinals[kind] += 1
        per_kind[kind][outcome] += 1
        per_kind[kind]["observed"] += 1
        unit_rows.append(row)
    counted: dict[str, object] = {
        f"{kind}_counts": per_kind[kind] for kind in ("page", "part", "block", "table", "media")
    }
    for kind, row in per_kind.items():
        if (
            any(row[name] for name in ("unsupported", "unreadable"))
            or (kind != "media" and row["skipped"] != 0)
            or (kind == "media" and row["parsed"] + row["skipped"] != row["observed"])
        ):
            raise DoclingCandidateBundleError("docling_source_unit_incomplete")

    candidates: list[Mapping[str, object]] = []
    expected_start = 0
    table_nodes = 0
    for index, (node_raw, locator_raw) in enumerate(zip(nodes_raw, locators_raw, strict=True), start=1):
        node = _mapping(node_raw, field_name=f"nodes[{index - 1}]")
        locator = _mapping(locator_raw, field_name=f"locators[{index - 1}]")
        optional = frozenset({"embedded_workbook"}) if "embedded_workbook" in node else frozenset()
        _require_exact_fields(node, _NODE_FIELDS | optional, field_name=f"nodes[{index - 1}]")
        _require_exact_fields(locator, _LOCATOR_FIELDS | optional, field_name=f"locators[{index - 1}]")
        if (
            type(node["node_ordinal"]) is not int
            or node["node_ordinal"] != index
            or locator["locator_kind"] != "canonical_node"
            or canonical_json_bytes_v1({key: value for key, value in node.items() if key != "material_kind"})
            != canonical_json_bytes_v1({key: value for key, value in locator.items() if key != "locator_kind"})
            or not isinstance(node["material_kind"], str)
            or node["material_kind"] not in {"prose", "table"}
        ):
            raise DoclingCandidateBundleError("docling_node_locator_mismatch")
        path = node["node_path"]
        if not isinstance(path, list) or not path or any(not _valid_path_segment(value) for value in path):
            raise DoclingCandidateBundleError("docling_node_path_invalid")
        byte_range = _mapping(node["byte_range"], field_name="node byte_range")
        _require_exact_fields(byte_range, _BYTE_RANGE_FIELDS, field_name="node byte_range")
        start = _require_uint(byte_range["start_byte"], field_name="start_byte")
        end = _require_uint(byte_range["end_byte_exclusive"], field_name="end_byte_exclusive", minimum=1)
        if (
            start != expected_start
            or end <= start
            or end > canonical_size
            or end - start > CANONICAL_MATERIAL_MAXIMUM_BYTES_V1
            or not _range_is_strict_utf8(canonical_path, start=start, end=end)
        ):
            raise DoclingCandidateBundleError("docling_material_byte_range_invalid")
        expected_start = end
        if node["material_kind"] == "table":
            table_nodes += 1
        if optional:
            if node["material_kind"] != "table":
                raise DoclingCandidateBundleError("docling_embedded_workbook_invalid")
            origin = EmbeddedWorkbookOriginV1.from_object(node["embedded_workbook"])
            with canonical_path.open("rb") as source:
                source.seek(start)
                origin.require_table(source.read(end - start).decode("utf-8"))
        candidates.append(
            {
                "byte_range": dict(byte_range),
                "material_kind": node["material_kind"],
                "node_ordinal": index,
                "parent_locator": dict(locator),
            }
        )
    if expected_start != canonical_size:
        raise DoclingCandidateBundleError("docling_material_coverage_incomplete")
    if per_kind["block"]["observed"] != len(candidates) or per_kind["table"]["observed"] != table_nodes:
        raise DoclingCandidateBundleError("docling_structure_count_mismatch")
    reconstructed, counted["ocr_status"] = _visual_coverage([_mapping(node, field_name="node") for node in nodes_raw],
                                         per_kind["media"]["observed"])
    if reconstructed != {
        row["ordinal"] for row in unit_rows if row["unit_kind"] == "media" and row["outcome"] == "parsed"
    }:
        raise DoclingCandidateBundleError("docling_visual_coverage_mismatch")
    return counted, candidates


def _require_metadata_count_binding(
    metadata: DocumentParseCandidateMetadataV1,
    *,
    item: ImportObjectV1,
    counted: Mapping[str, object],
) -> None:
    """把控制帧的有界诊断与归档内逐项结构清单交叉核对。"""

    page_count = _require_observed_count_v1(counted, "page")
    part_count = _require_observed_count_v1(counted, "part")
    block_count = _require_observed_count_v1(counted, "block")
    table_count = _require_observed_count_v1(counted, "table")
    media_count = _require_observed_count_v1(counted, "media")
    if item.media_type is ImportMediaTypeV1.TEXT_PDF:
        valid = metadata.page_count == page_count and page_count > 0 and part_count == 0
    elif item.media_type.is_image:
        valid = page_count == metadata.page_count == media_count == 1 and part_count == table_count == 0
    elif item.media_type is ImportMediaTypeV1.DOCX:
        valid = metadata.page_count == 0 and part_count > 0
    else:
        valid = metadata.page_count == 0 and metadata.sheet_count == part_count and 0 < part_count <= 200
    if (
        not valid
        or metadata.part_count != part_count
        or metadata.block_count != block_count
        or metadata.table_count != table_count
        or metadata.media_count != media_count
    ):
        raise DoclingCandidateBundleError("docling_metadata_count_mismatch")


def _require_classification_and_candidate(
    *,
    package: ImmutableImportPackageV1,
    item: ImportObjectV1,
    classification: FileFormatDetectionResultV1,
    candidate: DocumentParseCandidatePort,
) -> None:
    """拆包前把候选、包、来源对象和格式分类精确换绑。"""

    if item not in package.objects or classification.status is not FileFormatDetectionStateV1.ACCEPTED:
        raise DoclingCandidateBundleError("docling_validation_binding_invalid")
    metadata = candidate.metadata
    if not isinstance(metadata, DocumentParseCandidateMetadataV1):
        raise DoclingCandidateBundleError("docling_candidate_metadata_invalid")
    if (
        metadata.source_object_ref != item.source_object_ref
        or metadata.input_digest != item.sha256
        or metadata.media_type is not item.media_type
        or metadata.probe_inventory_digest != classification.probe_inventory_digest
        or metadata.container_inventory_digest != classification.container_inventory_digest
        or metadata.output_size_bytes != candidate.size_bytes
        or not is_sha256_v1(metadata.output_digest)
        or not is_sha256_v1(metadata.parser_identity_digest)
        or not is_sha256_v1(metadata.parser_policy_digest)
    ):
        raise DoclingCandidateBundleError("docling_candidate_metadata_binding_mismatch")


def _validate_safety_binding(value: object, *, canonical: _StablePathStoredContentV1) -> None:
    row = _mapping(value, field_name="safety_scan_binding")
    _require_exact_fields(row, _SAFETY_BINDING_FIELDS, field_name="safety_scan_binding")
    if row != {
        "canonical_text_bytes": canonical.size_bytes,
        "canonical_text_digest": canonical.digest,
    }:
        raise DoclingCandidateBundleError("docling_safety_scan_binding_mismatch")


def _require_resource_usage(value: object, *, canonical_size: int) -> None:
    row = _mapping(value, field_name="resource_usage")
    _require_exact_fields(row, _RESOURCE_FIELDS, field_name="resource_usage")
    values = {key: _require_uint(row[key], field_name=f"resource_usage.{key}") for key in _RESOURCE_FIELDS}
    if (
        values["cpu_time_ms"] > _CPU_TIME_MAXIMUM_MS
        or values["elapsed_ms"] > 600_000
        or values["output_bytes"] != canonical_size
        or values["peak_rss_bytes"] > 8_589_934_592
        or values["peak_temp_bytes"] > 2_147_483_648
    ):
        raise DoclingCandidateBundleError("docling_resource_usage_invalid")


def _require_canonical_scan_binding(
    value: MalwareScanResultV1,
    *,
    canonical: _StablePathStoredContentV1,
) -> None:
    if (
        not isinstance(value, MalwareScanResultV1)
        or value.stage is not MalwareScanStageV1.CANONICAL
        or value.input_digest != canonical.digest
        or value.input_size_bytes != canonical.size_bytes
        or not all(
            is_sha256_v1(item)
            for item in (
                value.scanner_identity_digest,
                value.malware_signature_operation_identity_digest,
                value.signature_inventory_digest,
                value.scanner_binding_record_digest,
            )
        )
    ):
        raise ImportClaimProcessorIntegrityError("规范扫描未绑定候选完整正文")


def _content_safety_result_digest(
    *,
    canonical_scan: MalwareScanResultV1,
    safety: CanonicalContentSafetyCandidateV1,
) -> str:
    """把实际 ClamAV 身份和父进程规则结果绑定为不可替换的安全摘要。"""

    return _digest_bytes(
        canonical_json_bytes_v1(
            {
                "canonical_scan": {
                    "scanner_binding_record_digest": canonical_scan.scanner_binding_record_digest,
                    "input_digest": canonical_scan.input_digest,
                    "input_size_bytes": canonical_scan.input_size_bytes,
                    "malware_signature_operation_identity_digest": (
                        canonical_scan.malware_signature_operation_identity_digest
                    ),
                    "scanner_identity_digest": canonical_scan.scanner_identity_digest,
                    "signature_inventory_digest": canonical_scan.signature_inventory_digest,
                    "stage": canonical_scan.stage.value,
                },
                "content_safety": {
                    "finding_inventory_digest": safety.finding_inventory_digest,
                    "findings": [],
                    "input_inventory_digest": safety.input_inventory_digest,
                    "normalized_scalar_count": safety.normalized_scalar_count,
                },
                "schema_version": 1,
            }
        )
    )


class _StablePathStoredContentV1(StableStoredContentPort):
    """由父进程创建、每次以只读稳定句柄重新打开的工作目录文件。"""

    def __init__(self, *, path: Path, digest: str, size_bytes: int) -> None:
        self.path = path
        self._digest = _require_digest(digest, field_name="stored content digest")
        self._size_bytes = _require_uint(size_bytes, field_name="stored content size", minimum=1)

    @property
    def digest(self) -> str:
        return self._digest

    @property
    def size_bytes(self) -> int:
        return self._size_bytes

    @contextmanager
    def open_reader(self) -> Iterator[StableObjectReaderPort]:
        """用 O_NOFOLLOW 打开同一单链接普通文件并在退出前再次核对。"""

        flags = os.O_RDONLY | _OPEN_NOFOLLOW | _OPEN_CLOEXEC | _OPEN_BINARY
        try:
            descriptor = os.open(self.path, flags)
        except OSError as error:
            raise DoclingCandidateBundleError("docling_stored_content_open_failed") from error
        reader: _StablePathReaderV1 | None = None
        try:
            reader = _StablePathReaderV1(
                descriptor=descriptor,
                expected_digest=self._digest,
                expected_size=self._size_bytes,
            )
            descriptor = -1
            yield reader
            reader.verify_unchanged()
        finally:
            if reader is not None:
                reader.close()
            elif descriptor >= 0:
                os.close(descriptor)


class _StablePathReaderV1(StableObjectReaderPort):
    """对独占只读 FD 使用偏移读取并固定完整 fstat 身份。"""

    def __init__(self, *, descriptor: int, expected_digest: str, expected_size: int) -> None:
        self._descriptor = descriptor
        self._closed = False
        self._identity = _file_identity(os.fstat(descriptor))
        if not stat.S_ISREG(self._identity[2]) or self._identity[5] != 1 or self._identity[6] != expected_size:
            raise DoclingCandidateBundleError("docling_stored_content_identity_invalid")
        digest, size = _digest_descriptor(descriptor, expected_size=expected_size)
        if size != expected_size or not hmac.compare_digest(digest, expected_digest):
            raise DoclingCandidateBundleError("docling_stored_content_digest_mismatch")

    @property
    def descriptor(self) -> int:
        self.verify_unchanged()
        return self._descriptor

    @property
    def size_bytes(self) -> int:
        return self._identity[6]

    def iter_chunks(self, *, chunk_size: int = _READ_CHUNK_BYTES) -> Iterator[bytes]:
        if type(chunk_size) is not int or not 0 < chunk_size <= CANONICAL_MATERIAL_MAXIMUM_BYTES_V1:
            raise KnowledgeContractError("稳定解析内容读取块大小无效")
        self.verify_unchanged()
        offset = 0
        while offset < self.size_bytes:
            requested = min(chunk_size, self.size_bytes - offset)
            chunk = os.pread(self._descriptor, requested, offset)
            if not chunk or len(chunk) > requested:
                raise DoclingCandidateBundleError("docling_stored_content_short_read")
            offset += len(chunk)
            yield chunk
        self.verify_unchanged()

    def verify_unchanged(self) -> None:
        if self._closed:
            raise DoclingCandidateBundleError("docling_stored_content_closed")
        try:
            current = _file_identity(os.fstat(self._descriptor))
        except OSError as error:
            raise DoclingCandidateBundleError("docling_stored_content_identity_invalid") from error
        if current != self._identity:
            raise DoclingCandidateBundleError("docling_stored_content_identity_changed")

    def close(self) -> None:
        if not self._closed:
            self._closed = True
            os.close(self._descriptor)


def _copy_tar_member(
    *,
    stream: IO[bytes],
    path: Path,
    expected_size: int,
    require_utf8: bool,
) -> _StablePathStoredContentV1:
    """从 tar 成员流式复制到新文件，核对大小、摘要与 UTF-8 完整性。"""

    descriptor = _open_create_new(path)
    digest = sha256()
    observed = 0
    decoder = codecs.getincrementaldecoder("utf-8")(errors="strict") if require_utf8 else None
    try:
        while observed < expected_size:
            chunk = stream.read(min(_READ_CHUNK_BYTES, expected_size - observed))
            if not chunk:
                raise DoclingCandidateBundleError("docling_candidate_member_short_read")
            observed += len(chunk)
            digest.update(chunk)
            if decoder is not None:
                decoder.decode(chunk, final=False)
            _write_all(descriptor, chunk)
        if stream.read(1):
            raise DoclingCandidateBundleError("docling_candidate_member_grew")
        if decoder is not None:
            decoder.decode(b"", final=True)
        os.fsync(descriptor)
    except BaseException as error:
        with suppress(OSError):
            os.close(descriptor)
        with suppress(OSError):
            path.unlink()
        if isinstance(error, UnicodeDecodeError):
            raise DoclingCandidateBundleError("docling_canonical_text_utf8_invalid") from None
        raise
    else:
        os.close(descriptor)
    if observed != expected_size:
        raise DoclingCandidateBundleError("docling_candidate_member_short_read")
    return _StablePathStoredContentV1(
        path=path,
        digest=_digest_hex(digest.hexdigest()),
        size_bytes=observed,
    )


def _copy_material_range(
    *,
    source: StableObjectReaderPort,
    destination: Path,
    start_byte: int,
    end_byte_exclusive: int,
) -> _StablePathStoredContentV1:
    """借用已验真的稳定 reader 流式复制半开范围，来源句柄由调用方关闭。"""

    size = end_byte_exclusive - start_byte
    if not 0 < size <= CANONICAL_MATERIAL_MAXIMUM_BYTES_V1:
        raise DoclingCandidateBundleError("docling_material_size_limit_exceeded")
    descriptor = _open_create_new(destination)
    digest = sha256()
    observed = 0
    try:
        offset = start_byte
        while offset < end_byte_exclusive:
            requested = min(_READ_CHUNK_BYTES, end_byte_exclusive - offset)
            chunk = os.pread(source.descriptor, requested, offset)
            if len(chunk) != requested:
                raise DoclingCandidateBundleError("docling_material_range_short_read")
            _write_all(descriptor, chunk)
            digest.update(chunk)
            offset += len(chunk)
            observed += len(chunk)
        source.verify_unchanged()
        os.fsync(descriptor)
    except BaseException:
        with suppress(OSError):
            os.close(descriptor)
        with suppress(OSError):
            destination.unlink()
        raise
    else:
        os.close(descriptor)
    if observed != size:
        raise DoclingCandidateBundleError("docling_material_range_short_read")
    return _StablePathStoredContentV1(
        path=destination,
        digest=_digest_hex(digest.hexdigest()),
        size_bytes=observed,
    )


def _range_is_strict_utf8(path: Path, *, start: int, end: int) -> bool:
    """在独占描述符内定位并解码实际范围，证明起止均落在 UTF-8 码点边界。"""

    descriptor = os.open(path, os.O_RDONLY | _OPEN_NOFOLLOW | _OPEN_CLOEXEC | _OPEN_BINARY)
    decoder = codecs.getincrementaldecoder("utf-8")(errors="strict")
    try:
        os.lseek(descriptor, start, os.SEEK_SET)
        offset = start
        while offset < end:
            chunk = os.read(descriptor, min(_READ_CHUNK_BYTES, end - offset))
            if not chunk:
                return False
            decoder.decode(chunk, final=False)
            offset += len(chunk)
        decoder.decode(b"", final=True)
        return offset == end
    except (UnicodeDecodeError, OSError):
        return False
    finally:
        os.close(descriptor)


def _read_stored_content(value: _StablePathStoredContentV1) -> bytes:
    """只读取已先验受元数据上限约束的单一文件或材料。"""

    if value.size_bytes > _METADATA_MAXIMUM_BYTES and value.path.name != _CANONICAL_TEXT_NAME:
        raise DoclingCandidateBundleError("docling_metadata_limit_exceeded")
    result = bytearray()
    with value.open_reader() as reader:
        for chunk in reader.iter_chunks():
            result.extend(chunk)
    if len(result) != value.size_bytes:
        raise DoclingCandidateBundleError("docling_stored_content_short_read")
    return bytes(result)


def _remove_validation_directory(path: Path) -> None:
    """先拒绝子目录和链接，再回收当前验证目录的直接子项及目录本身。"""

    if not path.exists():
        return
    try:
        children = tuple(path.iterdir())
        if any(child.is_dir() or child.is_symlink() for child in children):
            raise DoclingCandidateBundleError("docling_validation_cleanup_identity_invalid")
        for child in children:
            child.unlink()
        path.rmdir()
    except DoclingCandidateBundleError:
        raise
    except OSError as error:
        raise DoclingCandidateBundleError("docling_validation_cleanup_failed") from error


def _decode_metadata(value: bytes, *, field_name: str) -> Mapping[str, object]:
    try:
        decoded = decode_canonical_json_object_v1(value, field_name=field_name)
    except KnowledgeContractError as error:
        raise DoclingCandidateBundleError("docling_canonical_metadata_invalid") from error
    if canonical_json_bytes_v1(decoded) != value:
        raise DoclingCandidateBundleError("docling_canonical_metadata_not_canonical")
    return decoded


def _sealed(
    value: Mapping[str, object],
    *,
    digest_field: str,
    field_name: str,
) -> CanonicalSelfDigestObjectV1:
    digest_input = canonical_json_bytes_v1(value)
    full = {**value, digest_field: _digest_bytes(digest_input)}
    try:
        return CanonicalSelfDigestObjectV1.from_mapping(
            full,
            digest_field=digest_field,
            field_name=field_name,
        )
    except KnowledgeContractError as error:
        raise ImportClaimProcessorIntegrityError(f"{field_name} 不能形成规范自身摘要对象") from error


def _member_identity(path: Path, *, name: str) -> dict[str, object]:
    """从单链接普通文件实际字节形成成员身份。"""

    try:
        identity = path.stat(follow_symlinks=False)
        if not stat.S_ISREG(identity.st_mode) or identity.st_nlink != 1 or identity.st_size <= 0:
            raise DoclingCandidateBundleError("docling_candidate_member_identity_invalid")
        digest = sha256()
        observed = 0
        with path.open("rb") as source:
            while chunk := source.read(_READ_CHUNK_BYTES):
                observed += len(chunk)
                digest.update(chunk)
    except DoclingCandidateBundleError:
        raise
    except OSError as error:
        raise DoclingCandidateBundleError("docling_candidate_member_read_failed") from error
    if observed != identity.st_size:
        raise DoclingCandidateBundleError("docling_candidate_member_identity_changed")
    return {"digest": _digest_hex(digest.hexdigest()), "name": name, "size_bytes": observed}


def _read_exact_stream(stream: IO[bytes], size_bytes: int) -> bytes:
    result = bytearray()
    while len(result) < size_bytes:
        chunk = stream.read(min(_READ_CHUNK_BYTES, size_bytes - len(result)))
        if not chunk:
            raise DoclingCandidateBundleError("docling_candidate_member_short_read")
        result.extend(chunk)
    if stream.read(1):
        raise DoclingCandidateBundleError("docling_candidate_member_grew")
    return bytes(result)


def _require_tar_member(member: tarfile.TarInfo, *, expected_name: str) -> None:
    if (
        member.name != expected_name
        or not member.isreg()
        or member.linkname
        or member.pax_headers
        or member.uid != DOCUMENT_PARSER_UID_V1
        or member.gid != DOCUMENT_PARSER_GID_V1
        or member.uname
        or member.gname
        or member.mtime != 0
        or stat.S_IMODE(member.mode) != 0o400
    ):
        raise DoclingCandidateBundleError("docling_candidate_member_invalid")


def _open_create_new(path: Path) -> int:
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | _OPEN_NOFOLLOW | _OPEN_CLOEXEC | _OPEN_BINARY
    try:
        # Windows 将只读 mode 映射为文件属性，导致本次私有 staging 无法在结束时删除。
        return os.open(path, flags, 0o600 if os.name == "nt" else 0o400)
    except OSError as error:
        raise DoclingCandidateBundleError("docling_candidate_file_create_failed") from error


def _write_create_new(path: Path, chunks: Iterable[bytes]) -> None:
    descriptor = _open_create_new(path)
    try:
        for chunk in chunks:
            _write_all(descriptor, chunk)
        os.fsync(descriptor)
    except BaseException:
        with suppress(OSError):
            os.close(descriptor)
        with suppress(OSError):
            path.unlink()
        raise
    else:
        os.close(descriptor)


def _write_all(descriptor: int, value: bytes) -> None:
    offset = 0
    while offset < len(value):
        written = os.write(descriptor, value[offset:])
        if written <= 0:
            raise DoclingCandidateBundleError("docling_candidate_file_write_failed")
        offset += written


def _digest_descriptor(descriptor: int, *, expected_size: int) -> tuple[str, int]:
    digest = sha256()
    offset = 0
    while offset < expected_size:
        chunk = os.pread(descriptor, min(_READ_CHUNK_BYTES, expected_size - offset), offset)
        if not chunk:
            break
        digest.update(chunk)
        offset += len(chunk)
    return _digest_hex(digest.hexdigest()), offset


def _file_identity(value: os.stat_result) -> tuple[int, ...]:
    return (
        value.st_dev,
        value.st_ino,
        value.st_mode,
        value.st_uid,
        value.st_gid,
        value.st_nlink,
        value.st_size,
        value.st_mtime_ns,
    ) + ((value.st_ctime_ns,) if os.name == "posix" else ())


def _require_absolute_private_parent(path: Path) -> None:
    if not isinstance(path, Path) or not path.is_absolute() or path.name in {"", ".", ".."}:
        raise DoclingCandidateBundleError("docling_candidate_output_path_invalid")
    try:
        parent = path.parent.stat(follow_symlinks=False)
    except OSError as error:
        raise DoclingCandidateBundleError("docling_candidate_parent_unavailable") from error
    if not stat.S_ISDIR(parent.st_mode) or (os.name == "posix" and stat.S_IMODE(parent.st_mode) & 0o077):
        raise DoclingCandidateBundleError("docling_candidate_parent_permissions_invalid")


def _mapping(value: object, *, field_name: str) -> Mapping[str, object]:
    if not isinstance(value, Mapping):
        raise DoclingCandidateBundleError(f"{field_name}_invalid")
    result: dict[str, object] = {}
    for key, item in value.items():
        if not isinstance(key, str):
            raise DoclingCandidateBundleError(f"{field_name}_invalid")
        result[key] = item
    return result


def _require_exact_fields(value: Mapping[str, object], fields: frozenset[str], *, field_name: str) -> None:
    if frozenset(value) != fields:
        raise DoclingCandidateBundleError(f"{field_name}_fields_invalid")


def _require_observed_count_v1(counted: Mapping[str, object], kind: str) -> int:
    """从结构计数映射读取并验证一种已观察数量。"""

    field_name = f"{kind}_counts"
    row = _mapping(counted[field_name], field_name=field_name)
    return _require_uint(row["observed"], field_name=f"{field_name} observed")


def _require_uint(value: object, *, field_name: str, minimum: int = 0) -> int:
    if type(value) is not int or not minimum <= value <= _SAFE_UINT_MAXIMUM:
        raise DoclingCandidateBundleError(f"{field_name}_invalid")
    return value


def _require_digest(value: object, *, field_name: str) -> str:
    if not is_sha256_v1(value):
        raise DoclingCandidateBundleError(f"{field_name}_invalid")
    return value


def _require_uuidv7(value: object, *, field_name: str) -> str:
    import uuid

    if not isinstance(value, str):
        raise DoclingCandidateBundleError(f"{field_name}_invalid")
    try:
        parsed = uuid.UUID(value)
    except ValueError:
        raise DoclingCandidateBundleError(f"{field_name}_invalid") from None
    if parsed.version != 7 or parsed.variant != uuid.RFC_4122 or str(parsed) != value:
        raise DoclingCandidateBundleError(f"{field_name}_invalid")
    return value


def _new_ref(factory: Callable[[], str], *, field_name: str) -> str:
    try:
        return _require_uuidv7(factory(), field_name=field_name)
    except Exception as error:
        if isinstance(error, DoclingCandidateBundleError):
            raise
        raise DoclingCandidateBundleError("docling_validation_ref_factory_failed") from error


def _require_utc(value: datetime, *, field_name: str) -> datetime:
    if not isinstance(value, datetime) or value.tzinfo is None or value.utcoffset() != UTC.utcoffset(value):
        raise DoclingCandidateBundleError(f"{field_name}_invalid")
    return value


def _utc_text(value: datetime) -> str:
    return value.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def _valid_path_segment(value: object) -> bool:
    return (
        isinstance(value, str)
        and 0 < len(value) <= 255
        and value == value.strip()
        and unicodedata.normalize("NFC", value) == value
        and all(unicodedata.category(character) != "Cc" for character in value)
        and "/" not in value
        and "\\" not in value
    )


def _digest_bytes(value: bytes) -> str:
    return _digest_hex(sha256(value).hexdigest())


def _digest_hex(value: str) -> str:
    return f"sha256:{value}"
