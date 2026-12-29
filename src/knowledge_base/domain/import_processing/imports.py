"""不可变资料导入包、对象身份和规范字节的纯领域合同。"""

from __future__ import annotations

import unicodedata
import uuid
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime
from enum import StrEnum
from pathlib import PurePosixPath
from types import MappingProxyType
from typing import Final
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from agent_contracts.knowledge.primitives import (
    KnowledgeContractError,
    decode_canonical_json_object_v1,
    require_scalar_unicode_v1,
    require_uuidv7_v1,
)
from agent_contracts.knowledge.purpose import require_knowledge_use_context_v1
from knowledge_base.domain.foundation.canonical import (
    CanonicalSelfDigestObjectV1,
    parse_utc_v1,
    require_enum_text_v1,
    require_exact_fields_v1,
    require_nfc_text_v1,
    require_object_sequence_v1,
    require_sha256_v1,
    require_sorted_unique_texts_v1,
    require_uint_v1,
    require_utc_text_v1,
)
from knowledge_base.domain.governance.acl import validate_acl_policies_v1

__all__ = [
    "IMPORT_MEDIA_BY_SUFFIX",
    "MAX_IMPORT_FILE_BYTES",
    "PREPARED_SOURCE_FILENAMES",
    "ImmutableImportPackageV1",
    "ImportMediaTypeV1",
    "ImportObjectV1",
    "require_original_filename_v1",
]

_MANIFEST_FIELDS: Final[frozenset[str]] = frozenset(
    {
        "schema_version",
        "package_ref",
        "space_ref",
        "producer_identity_source",
        "producer_ref",
        "produced_at",
        "rights_bases",
        "rights_declarations",
        "lineage_declarations",
        "acl_policies",
        "objects",
        "manifest_digest",
    }
)
_OBJECT_FIELDS: Final[frozenset[str]] = frozenset(
    {
        "relative_path",
        "original_filename",
        "sha256",
        "size_bytes",
        "media_type",
        "source_object_ref",
        "source_ref",
        "source_version_ref",
        "rights_basis_ref",
        "classification_ref",
        "acl_policy_ref",
        "acl_policy_version",
        "acl_policy_digest",
        "source_lineage_ref",
        "citation_source_label",
        "citation_version_label",
        "citation_as_of_visibility",
        "business_effective_at",
        "business_timezone",
    }
)
_RIGHTS_BASIS_FIELDS: Final[frozenset[str]] = frozenset(
    {
        "basis_kind",
        "basis_ref",
        "evidence_digest",
        "evidence_location",
        "permitted_use",
        "provider_ref",
        "redistribution_mode",
        "schema_version",
        "valid_from",
        "valid_until",
    }
)
_RIGHTS_DECLARATION_FIELDS: Final[frozenset[str]] = frozenset(
    {
        "basis_ref",
        "content_owner_ref",
        "declaration_ref",
        "permitted_use",
        "rights_expires_at",
        "schema_version",
        "source_ref",
        "source_version_ref",
        "space_ref",
    }
)
_LINEAGE_FIELDS: Final[frozenset[str]] = frozenset(
    {
        "effective_at",
        "previous_source_version_ref",
        "relation_kind",
        "schema_version",
        "source_lineage_ref",
        "source_version_ref",
        "space_ref",
    }
)
_IDENTITY_SOURCES: Final[frozenset[str]] = frozenset({"workbench"})
_MAX_OBJECTS: Final[int] = 1_000
_MAX_PACKAGE_BYTES: Final[int] = 8_589_934_592
MAX_IMPORT_FILE_BYTES: Final[int] = 104_857_600


class ImportMediaTypeV1(StrEnum):
    """资料处理链按原件登记的媒体类型。"""

    TEXT_PDF = "text_pdf"
    DOCX = "docx"
    XLSX = "xlsx"
    PNG = "png"
    JPEG = "jpeg"

    @property
    def is_ooxml(self) -> bool:
        """标识需要按 OOXML 包关系读取的文档或工作簿。"""
        return self in {self.DOCX, self.XLSX}

    @property
    def is_image(self) -> bool:
        """区分图像原件与含页或部件结构的文档。"""
        return self in {self.PNG, self.JPEG}

    @property
    def header_prefix(self) -> bytes:
        """返回接收时核对的原件前缀；OOXML 子类型由后续结构读取确认。"""
        return _IMPORT_MEDIA_HEADER_PREFIXES[self]


_OOXML_HEADER: Final = b"PK\x03\x04"
_IMPORT_MEDIA_HEADER_PREFIXES: Final = MappingProxyType({
    ImportMediaTypeV1.TEXT_PDF: b"%PDF-",
    ImportMediaTypeV1.DOCX: _OOXML_HEADER,
    ImportMediaTypeV1.XLSX: _OOXML_HEADER,
    ImportMediaTypeV1.PNG: b"\x89PNG\r\n\x1a\n",
    ImportMediaTypeV1.JPEG: b"\xff\xd8\xff",
})

IMPORT_MEDIA_BY_SUFFIX = MappingProxyType({
    ".pdf": ImportMediaTypeV1.TEXT_PDF, ".docx": ImportMediaTypeV1.DOCX, ".xlsx": ImportMediaTypeV1.XLSX,
    ".png": ImportMediaTypeV1.PNG, ".jpg": ImportMediaTypeV1.JPEG, ".jpeg": ImportMediaTypeV1.JPEG,
})
PREPARED_SOURCE_FILENAMES = frozenset("document" + suffix for suffix in IMPORT_MEDIA_BY_SUFFIX)


def require_original_filename_v1(value: object) -> str | None:
    """保留上传时的完整文件名；它是来源信息，不能作为存储路径、去重依据或版权声明。

    非上传导入方无法取得原名时显式传空，不从包内机器路径猜测。原 Unicode 拼写保持不变，
    引用名称的 NFC 和长度限制由引用字段单独处理。
    """
    if value is None:
        return None
    if (not isinstance(value, str) or not 1 <= len(value) <= 255 or not value.strip()
            or any(unicodedata.category(char) == "Cc" for char in value) or "/" in value or "\\" in value):
        raise KnowledgeContractError("import_original_filename_invalid")
    require_scalar_unicode_v1(value, field_name="original_filename")
    return value


@dataclass(frozen=True, slots=True)
class ImportObjectV1:
    """清单内一个来源文件的稳定身份、权利依据、分类、ACL、来源关系和引用显示字段。"""

    relative_path: str
    original_filename: str | None
    sha256: str
    size_bytes: int
    media_type: ImportMediaTypeV1
    source_object_ref: str
    source_ref: str
    source_version_ref: str
    rights_basis_ref: str | None
    classification_ref: str
    acl_policy_ref: str
    acl_policy_version: int
    acl_policy_digest: str
    source_lineage_ref: str
    citation_source_label: str
    citation_version_label: str
    citation_as_of_visibility: str
    business_effective_at: str | None
    business_timezone: str

    @classmethod
    def from_mapping(cls, value: Mapping[str, object], *, index: int) -> ImportObjectV1:
        """从精确字段集建立对象，拒绝路径、身份、时区、权利依据、分类、ACL、来源关系或引用显示字段不完整。

        参数:
            value（Mapping[str, object]）表示待执行结构、范围或标识格式校验的输入值。
            index（int）表示批次或材料在规范顺序中的零基位置。

        返回:
            ImportObjectV1: 返回字段闭包、类型和跨字段不变量均已验证的领域对象。
        """

        prefix = f"objects[{index}]"
        require_exact_fields_v1(value, _OBJECT_FIELDS, field_name=prefix)
        relative_path = _require_relative_path(value.get("relative_path"), field_name=f"{prefix}.relative_path")
        digest = require_sha256_v1(value.get("sha256"), field_name=f"{prefix}.sha256")
        size_bytes = require_uint_v1(
            value.get("size_bytes"), field_name=f"{prefix}.size_bytes", maximum=MAX_IMPORT_FILE_BYTES,
        )
        raw_media_type = value.get("media_type")
        if not isinstance(raw_media_type, str):
            raise KnowledgeContractError(f"{prefix}.media_type 不是可导入的文件类型")
        try:
            media_type = ImportMediaTypeV1(raw_media_type)
        except (TypeError, ValueError):
            raise KnowledgeContractError(f"{prefix}.media_type 不是可导入的文件类型") from None
        if IMPORT_MEDIA_BY_SUFFIX.get(PurePosixPath(relative_path).suffix.casefold()) != media_type:
            raise KnowledgeContractError(f"{prefix}.relative_path 的扩展名与声明格式不一致")
        business_effective_at = value.get("business_effective_at")
        if business_effective_at is not None:
            business_effective_at = require_utc_text_v1(
                business_effective_at,
                field_name=f"{prefix}.business_effective_at",
            )
        business_timezone = require_nfc_text_v1(
            value.get("business_timezone"),
            field_name=f"{prefix}.business_timezone",
            maximum_scalars=255,
        )
        try:
            ZoneInfo(business_timezone)
        except (ZoneInfoNotFoundError, ValueError):
            raise KnowledgeContractError(f"{prefix}.business_timezone 不在绑定时区数据库中") from None
        classification_ref = require_enum_text_v1(
            value.get("classification_ref"),
            {"public", "internal", "internal_confidential"},
            field_name=f"{prefix}.classification_ref",
        )
        citation_visibility = require_enum_text_v1(
            value.get("citation_as_of_visibility"),
            {"business_date", "hidden"},
            field_name=f"{prefix}.citation_as_of_visibility",
        )
        return cls(
            relative_path=relative_path,
            original_filename=require_original_filename_v1(value["original_filename"]),
            sha256=digest,
            size_bytes=size_bytes,
            media_type=media_type,
            source_object_ref=require_uuidv7_v1(
                value.get("source_object_ref"), field_name=f"{prefix}.source_object_ref",
            ),
            source_ref=require_uuidv7_v1(value.get("source_ref"), field_name=f"{prefix}.source_ref"),
            source_version_ref=require_uuidv7_v1(
                value.get("source_version_ref"), field_name=f"{prefix}.source_version_ref"
            ),
            rights_basis_ref=(None if value.get("rights_basis_ref") is None else
                              require_uuidv7_v1(value["rights_basis_ref"], field_name=f"{prefix}.rights_basis_ref")),
            classification_ref=classification_ref,
            acl_policy_ref=require_uuidv7_v1(value.get("acl_policy_ref"), field_name=f"{prefix}.acl_policy_ref"),
            acl_policy_version=require_uint_v1(
                value.get("acl_policy_version"),
                field_name=f"{prefix}.acl_policy_version",
                minimum=1,
            ),
            acl_policy_digest=require_sha256_v1(
                value.get("acl_policy_digest"), field_name=f"{prefix}.acl_policy_digest",
            ),
            source_lineage_ref=require_uuidv7_v1(
                value.get("source_lineage_ref"), field_name=f"{prefix}.source_lineage_ref"
            ),
            citation_source_label=require_nfc_text_v1(
                value.get("citation_source_label"),
                field_name=f"{prefix}.citation_source_label",
                maximum_scalars=80,
            ),
            citation_version_label=require_nfc_text_v1(
                value.get("citation_version_label"),
                field_name=f"{prefix}.citation_version_label",
                maximum_scalars=48,
            ),
            citation_as_of_visibility=citation_visibility,
            business_effective_at=business_effective_at,
            business_timezone=business_timezone,
        )


@dataclass(frozen=True, slots=True)
class ImmutableImportPackageV1:
    """经原字节、结构、容量、权利依据、声明、来源关系和 ACL 引用共同验证的不可变导入包。"""

    package_ref: str
    space_ref: str
    producer_identity_source: str
    producer_ref: str
    produced_at: str
    manifest_digest: str
    manifest_canonical_bytes: bytes
    manifest_digest_input_canonical_bytes: bytes
    objects: tuple[ImportObjectV1, ...]
    acl_policies: tuple[tuple[str, int, CanonicalSelfDigestObjectV1], ...]
    total_size_bytes: int

    @classmethod
    def from_canonical_bytes(cls, raw: bytes) -> ImmutableImportPackageV1:
        """从 manifest.json 原字节建立整包合同，不接受解码后再序列化的替代输入。

        参数:
            raw（bytes）表示尚未解码且必须先完成结构和边界校验的输入。

        返回:
            ImmutableImportPackageV1: 返回由规范字节解码并完成摘要约束验证的领域记录。
        """

        document = decode_canonical_json_object_v1(raw, field_name="manifest.json")
        require_exact_fields_v1(document, _MANIFEST_FIELDS, field_name="manifest.json")
        if type(document.get("schema_version")) is not int or document["schema_version"] != 1:
            raise KnowledgeContractError("manifest.json.schema_version 必须为整数 1")
        self_digest = CanonicalSelfDigestObjectV1.from_mapping(
            document,
            digest_field="manifest_digest",
            field_name="manifest.json",
        )
        package_ref = require_uuidv7_v1(document.get("package_ref"), field_name="manifest.json.package_ref")
        space_ref = require_uuidv7_v1(document.get("space_ref"), field_name="manifest.json.space_ref")
        producer_identity_source = require_enum_text_v1(
            document.get("producer_identity_source"), set(_IDENTITY_SOURCES),
            field_name="manifest.json.producer_identity_source",
        )
        producer_ref = require_nfc_text_v1(
            document.get("producer_ref"),
            field_name="manifest.json.producer_ref",
            maximum_scalars=256,
        )
        produced_at = require_utc_text_v1(document.get("produced_at"), field_name="manifest.json.produced_at")

        object_values = require_object_sequence_v1(
            document.get("objects"), field_name="manifest.json.objects", maximum=_MAX_OBJECTS
        )
        objects = tuple(ImportObjectV1.from_mapping(value, index=index) for index, value in enumerate(object_values))
        _validate_object_collection(objects)
        total_size_bytes = sum(item.size_bytes for item in objects)
        if total_size_bytes > _MAX_PACKAGE_BYTES:
            raise KnowledgeContractError("manifest.json 对象总字节超过 8 GiB")

        rights_bases = _validate_rights_bases(document.get("rights_bases"))
        rights_declarations = _validate_rights_declarations(document.get("rights_declarations"), space_ref=space_ref)
        lineage = _validate_lineage(document.get("lineage_declarations"), space_ref=space_ref)
        acl_policies = validate_acl_policies_v1(document.get("acl_policies"), space_ref=space_ref)
        _validate_governance_bindings(
            objects=objects,
            rights_bases=rights_bases,
            rights_declarations=rights_declarations,
            lineage=lineage,
            acl_policies=acl_policies,
        )
        return cls(
            package_ref=package_ref,
            space_ref=space_ref,
            producer_identity_source=producer_identity_source,
            producer_ref=producer_ref,
            produced_at=produced_at,
            manifest_digest=self_digest.digest,
            manifest_canonical_bytes=self_digest.full_canonical_bytes,
            manifest_digest_input_canonical_bytes=self_digest.digest_input_canonical_bytes,
            objects=objects,
            acl_policies=tuple(
                sorted(
                    (
                        policy_ref,
                        policy_version,
                        envelope,
                    )
                    for (policy_ref, policy_version, _digest), (envelope, _policy_kind) in acl_policies.items()
                )
            ),
            total_size_bytes=total_size_bytes,
        )

    def acl_validation_envelopes(self) -> list[dict[str, object]]:
        """按策略身份排序形成最终数据库事务所需的规范字节核验集合。

        返回:
            list[dict[str, object]]: 按规范顺序排列的 ACL 策略核验参数数组。
        """

        return [
            {
                "acl_policy_ref": policy_ref,
                "policy_version": policy_version,
                **envelope.validation_envelope(),
            }
            for policy_ref, policy_version, envelope in self.acl_policies
        ]


def _validate_object_collection(objects: tuple[ImportObjectV1, ...]) -> None:
    """验证对象排序、路径别名、身份唯一性，以及同一来源版本的来源、权利、分类、ACL、来源关系和引用字段一致。"""

    if not objects:
        raise KnowledgeContractError("manifest.json.objects 至少包含一个对象")
    paths = [item.relative_path for item in objects]
    if paths != sorted(paths, key=lambda value: value.encode("utf-8")):
        raise KnowledgeContractError("manifest.json.objects 未按 relative_path UTF-8 字节严格递增")
    if len(paths) != len(set(paths)) or len(paths) != len({value.casefold() for value in paths}):
        raise KnowledgeContractError("manifest.json.objects 路径存在逐字或大小写折叠别名")
    if len(objects) != len({item.source_object_ref for item in objects}):
        raise KnowledgeContractError("manifest.json.objects 的 source_object_ref 不唯一")
    version_bindings: dict[str, tuple[object, ...]] = {}
    source_bindings: dict[str, tuple[str, str]] = {}
    for item in objects:
        version_binding = (
            item.source_ref,
            item.rights_basis_ref,
            item.classification_ref,
            item.acl_policy_ref,
            item.acl_policy_version,
            item.acl_policy_digest,
            item.source_lineage_ref,
            item.citation_source_label,
            item.citation_version_label,
            item.citation_as_of_visibility,
            item.business_effective_at,
            item.business_timezone,
        )
        existing = version_bindings.setdefault(item.source_version_ref, version_binding)
        if existing != version_binding:
            raise KnowledgeContractError("同一 source_version_ref 的来源、权利、分类、ACL、来源关系或引用字段不一致")
        source_binding = (item.citation_source_label, item.classification_ref)
        if source_bindings.setdefault(item.source_ref, source_binding) != source_binding:
            raise KnowledgeContractError("同一 source_ref 的标签或分类不一致")


def _validate_rights_bases(value: object) -> dict[str, tuple[datetime, datetime | None, tuple[str, ...]]]:
    """验证权利依据固定字段、允许用途及有效窗口；到期时间可为空。"""

    rows = require_object_sequence_v1(value, field_name="manifest.json.rights_bases", maximum=_MAX_OBJECTS, minimum=0)
    result: dict[str, tuple[datetime, datetime | None, tuple[str, ...]]] = {}
    previous_ref: bytes | None = None
    for index, row in enumerate(rows):
        prefix = f"rights_bases[{index}]"
        require_exact_fields_v1(row, _RIGHTS_BASIS_FIELDS, field_name=prefix)
        if row.get("schema_version") != "kb.source-rights-basis/1":
            raise KnowledgeContractError(f"{prefix}.schema_version 不受支持")
        basis_ref = require_uuidv7_v1(row.get("basis_ref"), field_name=f"{prefix}.basis_ref")
        basis_ref_bytes = uuid.UUID(basis_ref).bytes
        if previous_ref is not None and basis_ref_bytes <= previous_ref:
            raise KnowledgeContractError("rights_bases 未按 basis_ref UUID 字节严格递增")
        previous_ref = basis_ref_bytes
        require_enum_text_v1(
            row.get("basis_kind"),
            {"license", "contract", "owner_permission", "publication_terms"},
            field_name=f"{prefix}.basis_kind",
        )
        require_sha256_v1(row.get("evidence_digest"), field_name=f"{prefix}.evidence_digest")
        for field in ("evidence_location", "provider_ref"):
            require_nfc_text_v1(row.get(field), field_name=f"{prefix}.{field}", maximum_scalars=512)
        uses = require_sorted_unique_texts_v1(
            row.get("permitted_use"), field_name=f"{prefix}.permitted_use", maximum=32,
        )
        for use_context in uses:
            require_knowledge_use_context_v1(use_context)
        require_enum_text_v1(
            row.get("redistribution_mode"),
            {"none", "organization_only", "authenticated_platform_sharing_and_demonstration"},
            field_name=f"{prefix}.redistribution_mode",
        )
        valid_from = parse_utc_v1(row.get("valid_from"), field_name=f"{prefix}.valid_from")
        raw_until = row.get("valid_until")
        valid_until = None if raw_until is None else parse_utc_v1(raw_until, field_name=f"{prefix}.valid_until")
        if valid_until is not None and valid_until <= valid_from:
            raise KnowledgeContractError(f"{prefix} 的 valid_until 必须晚于 valid_from")
        result[basis_ref] = (valid_from, valid_until, uses)
    return result


def _validate_rights_declarations(
    value: object,
    *,
    space_ref: str,
) -> dict[str, tuple[str, str, datetime, str]]:
    """验证每个来源版本只有一份权利声明且与空间一致。"""

    rows = require_object_sequence_v1(
        value, field_name="manifest.json.rights_declarations", maximum=_MAX_OBJECTS, minimum=0,
    )
    result: dict[str, tuple[str, str, datetime, str]] = {}
    previous_key: tuple[bytes, bytes] | None = None
    for index, row in enumerate(rows):
        prefix = f"rights_declarations[{index}]"
        require_exact_fields_v1(row, _RIGHTS_DECLARATION_FIELDS, field_name=prefix)
        if row.get("schema_version") != "kb.source-rights-declaration/1":
            raise KnowledgeContractError(f"{prefix}.schema_version 不受支持")
        if require_uuidv7_v1(row.get("space_ref"), field_name=f"{prefix}.space_ref") != space_ref:
            raise KnowledgeContractError(f"{prefix}.space_ref 与包空间不一致")
        source_ref = require_uuidv7_v1(row.get("source_ref"), field_name=f"{prefix}.source_ref")
        version_ref = require_uuidv7_v1(row.get("source_version_ref"), field_name=f"{prefix}.source_version_ref")
        basis_ref = require_uuidv7_v1(row.get("basis_ref"), field_name=f"{prefix}.basis_ref")
        require_uuidv7_v1(row.get("declaration_ref"), field_name=f"{prefix}.declaration_ref")
        require_nfc_text_v1(row.get("content_owner_ref"), field_name=f"{prefix}.content_owner_ref", maximum_scalars=256)
        use_context = require_knowledge_use_context_v1(row.get("permitted_use"))
        expires_at = parse_utc_v1(row.get("rights_expires_at"), field_name=f"{prefix}.rights_expires_at")
        key = (uuid.UUID(source_ref).bytes, uuid.UUID(version_ref).bytes)
        if previous_key is not None and key <= previous_key:
            raise KnowledgeContractError("rights_declarations 未按来源与版本 UUID 字节严格递增")
        previous_key = key
        if version_ref in result:
            raise KnowledgeContractError("rights_declarations.source_version_ref 不唯一")
        result[version_ref] = (source_ref, basis_ref, expires_at, use_context)
    return result


def _validate_lineage(value: object, *, space_ref: str) -> dict[str, tuple[str, str, str | None]]:
    """验证每个来源版本只有一项追加关系声明。"""

    rows = require_object_sequence_v1(value, field_name="manifest.json.lineage_declarations", maximum=_MAX_OBJECTS)
    result: dict[str, tuple[str, str, str | None]] = {}
    refs: set[str] = set()
    previous_version: bytes | None = None
    for index, row in enumerate(rows):
        prefix = f"lineage_declarations[{index}]"
        require_exact_fields_v1(row, _LINEAGE_FIELDS, field_name=prefix)
        if row.get("schema_version") != "kb.source-lineage/1":
            raise KnowledgeContractError(f"{prefix}.schema_version 不受支持")
        if require_uuidv7_v1(row.get("space_ref"), field_name=f"{prefix}.space_ref") != space_ref:
            raise KnowledgeContractError(f"{prefix}.space_ref 与包空间不一致")
        version_ref = require_uuidv7_v1(row.get("source_version_ref"), field_name=f"{prefix}.source_version_ref")
        lineage_ref = require_uuidv7_v1(row.get("source_lineage_ref"), field_name=f"{prefix}.source_lineage_ref")
        relation = require_enum_text_v1(
            row.get("relation_kind"),
            {"initial", "replaces", "corrects", "supplements", "reparses"},
            field_name=f"{prefix}.relation_kind",
        )
        previous = row.get("previous_source_version_ref")
        if relation == "initial":
            if previous is not None:
                raise KnowledgeContractError(f"{prefix} initial 关系不得包含前序版本")
            previous_ref = None
        else:
            previous_ref = require_uuidv7_v1(
                previous,
                field_name=f"{prefix}.previous_source_version_ref",
            )
        require_utc_text_v1(row.get("effective_at"), field_name=f"{prefix}.effective_at")
        version_bytes = uuid.UUID(version_ref).bytes
        if previous_version is not None and version_bytes <= previous_version:
            raise KnowledgeContractError("lineage_declarations 未按 source_version_ref UUID 字节严格递增")
        previous_version = version_bytes
        if lineage_ref in refs:
            raise KnowledgeContractError("lineage_declarations 的关系引用不唯一")
        refs.add(lineage_ref)
        result[version_ref] = (lineage_ref, relation, previous_ref)
    return result


def _validate_governance_bindings(
    *,
    objects: tuple[ImportObjectV1, ...],
    rights_bases: Mapping[str, tuple[datetime, datetime | None, tuple[str, ...]]],
    rights_declarations: Mapping[str, tuple[str, str, datetime, str]],
    lineage: Mapping[str, tuple[str, str, str | None]],
    acl_policies: Mapping[tuple[str, int, str], tuple[CanonicalSelfDigestObjectV1, str]],
) -> None:
    """要求权利依据、权利声明、来源关系和 ACL 策略与来源版本及资料对象形成双向精确集合。"""

    version_refs = {item.source_version_ref for item in objects}
    confirmed_versions = {item.source_version_ref for item in objects if item.rights_basis_ref is not None}
    if set(rights_declarations) != confirmed_versions or set(lineage) != version_refs:
        raise KnowledgeContractError("权利声明或来源关系集合与对象来源版本集合不完全相等")
    used_bases = {item.rights_basis_ref for item in objects if item.rights_basis_ref is not None}
    if set(rights_bases) != used_bases:
        raise KnowledgeContractError("权利依据集合与对象引用集合不完全相等")
    used_policies = {(item.acl_policy_ref, item.acl_policy_version, item.acl_policy_digest) for item in objects}
    if set(acl_policies) != used_policies:
        raise KnowledgeContractError("ACL 策略集合与对象引用三元组不完全相等")
    version_sources = {item.source_version_ref: item.source_ref for item in objects}
    for item in objects:
        # 未确认使用条件的版本可以分析；缺少完整声明时不能伪造依据或有效期。
        if item.rights_basis_ref is not None:
            source_ref, basis_ref, rights_expires_at, use_context = rights_declarations[item.source_version_ref]
            if source_ref != item.source_ref or basis_ref != item.rights_basis_ref:
                raise KnowledgeContractError("对象的来源或权利依据与声明不一致")
            valid_from, valid_until, permitted_uses = rights_bases[basis_ref]
            if use_context not in permitted_uses:
                raise KnowledgeContractError("权利声明用途不在对应依据的允许范围内")
            if rights_expires_at <= valid_from or (valid_until is not None and rights_expires_at > valid_until):
                raise KnowledgeContractError("权利声明到期时间不在依据有效窗口内")
        lineage_ref, _relation, _previous_ref = lineage[item.source_version_ref]
        if lineage_ref != item.source_lineage_ref:
            raise KnowledgeContractError("对象的来源关系引用与声明不一致")
        _envelope, policy_kind = acl_policies[(item.acl_policy_ref, item.acl_policy_version, item.acl_policy_digest)]
        if item.classification_ref == "internal_confidential" and policy_kind != "restricted":
            raise KnowledgeContractError("internal_confidential 对象必须绑定 restricted ACL")
    _validate_source_lineage_chains(version_sources=version_sources, lineage=lineage)


def _validate_source_lineage_chains(
    *,
    version_sources: Mapping[str, str],
    lineage: Mapping[str, tuple[str, str, str | None]],
) -> None:
    """验证每个来源在包内形成单根、无环、无分叉且只有一个头部的追加链。"""

    for source_ref in sorted(set(version_sources.values()), key=lambda value: uuid.UUID(value).bytes):
        versions = {version for version, source in version_sources.items() if source == source_ref}
        roots: list[str] = []
        child_by_parent: dict[str, str] = {}
        for version in versions:
            _lineage_ref, relation, previous = lineage[version]
            if previous is None:
                if relation != "initial":
                    raise KnowledgeContractError("无前序来源版本只能使用 initial 关系")
                roots.append(version)
                continue
            if previous == version:
                raise KnowledgeContractError("来源版本关系不得自环")
            if previous in version_sources and version_sources[previous] != source_ref:
                raise KnowledgeContractError("来源版本前序不得跨来源")
            if previous not in versions:
                roots.append(version)
                continue
            if uuid.UUID(previous).bytes >= uuid.UUID(version).bytes:
                raise KnowledgeContractError("包内前序来源版本必须早于当前版本")
            if previous in child_by_parent:
                raise KnowledgeContractError("来源版本关系不得分叉")
            child_by_parent[previous] = version
        if len(roots) != 1:
            raise KnowledgeContractError("同一来源在包内必须恰有一个链首")
        if sum(version not in child_by_parent for version in versions) != 1:
            raise KnowledgeContractError("同一来源在包内必须恰有一个最终头部")
        visited: set[str] = set()
        current = roots[0]
        while current not in visited:
            visited.add(current)
            next_version = child_by_parent.get(current)
            if next_version is None:
                break
            current = next_version
        if visited != versions:
            raise KnowledgeContractError("来源版本关系包含环或不连续分支")


def _require_relative_path(value: object, *, field_name: str) -> str:
    """返回 NFC、正斜杠分段且不能逃逸包根的相对路径。"""

    path = require_nfc_text_v1(value, field_name=field_name, maximum_scalars=4_096)
    if path.startswith("/") or "\\" in path:
        raise KnowledgeContractError(f"{field_name} 必须使用相对 POSIX 路径")
    segments = path.split("/")
    if any(segment in {"", ".", ".."} for segment in segments):
        raise KnowledgeContractError(f"{field_name} 包含空段、点段或父目录段")
    return path
