"""知识原文阅读的冻结材料目录、来源授权、范围身份与字符窗口合同。"""

from __future__ import annotations

import re
from collections.abc import Mapping
from dataclasses import dataclass, fields
from datetime import UTC, datetime
from enum import StrEnum
from hashlib import sha256
from typing import Literal, Self

from agent_contracts.foundation.references import validate_safe_reference_text
from agent_contracts.knowledge.context import (
    CurrentUserAccessSnapshotV1,
    KnowledgeScopeV1,
    knowledge_scope_accessible_v1,
)
from agent_contracts.knowledge.evidence import (
    BusinessTimeContextV1,
    ByteRangeV1,
    EvidenceLocatorV1,
)
from agent_contracts.knowledge.primitives import (
    KnowledgeContractError,
    canonical_json_bytes_v1,
    decode_canonical_json_object_v1,
    require_scalar_unicode_v1,
    require_uuidv7_v1,
)


def _digest(value: object) -> str:
    if not isinstance(value, str) or re.fullmatch(r"sha256:[0-9a-f]{64}", value) is None:
        raise KnowledgeContractError("analysis_digest_invalid")
    return value


class KnowledgeAnalysisFailureCode(StrEnum):
    """永久撤销、读取拒绝和无法判定分别处理，不能用失权掩盖服务错误。"""

    REVOKED = "revoked"
    PERMISSION_DENIED = "permission_denied"
    UNAVAILABLE = "unavailable"
    NOT_PUBLISHED = "not_published"
    TOO_BROAD = "too_broad"
    INVALID_CURSOR = "invalid_cursor"
    INTEGRITY_FAILED = "integrity_failed"
    DEADLINE_EXHAUSTED = "deadline_exhausted"


class KnowledgeAnalysisFailure(RuntimeError):
    """KB 端口只传递固定失败类型，不暴露被拒资料或外部诊断。"""

    def __init__(self, code: KnowledgeAnalysisFailureCode) -> None:
        self.code = code
        super().__init__(code.value)


def _text(value: object) -> str:
    if not isinstance(value, str):
        raise KnowledgeContractError("analysis_reference_invalid")
    try:
        return validate_safe_reference_text(value, "analysis_reference")
    except ValueError as error:
        raise KnowledgeContractError("analysis_reference_invalid") from error


def _locator_text(value: object) -> str:
    """沿用规范材料的原定位文本；其中的空格、工作表名和路径分隔符不属于 SafeRef。"""
    if not isinstance(value, str) or not value:
        raise KnowledgeContractError("analysis_locator_text_invalid")
    require_scalar_unicode_v1(value, field_name="stable_locator_ref")
    return value


def _integer(value: object, *, minimum: int = 0) -> int:
    if type(value) is not int or not minimum <= value <= (1 << 53) - 1:
        raise KnowledgeContractError("analysis_integer_invalid")
    return value


def _utc(value: object) -> datetime:
    if not isinstance(value, datetime) or value.utcoffset() != UTC.utcoffset(value):
        raise KnowledgeContractError("analysis_utc_invalid")
    return value.astimezone(UTC)


def _time(value: object) -> datetime:
    if not isinstance(value, str):
        raise KnowledgeContractError("analysis_time_invalid")
    try:
        return _utc(datetime.fromisoformat(value))
    except ValueError:
        raise KnowledgeContractError("analysis_time_invalid") from None


def _shape(
    value: Mapping[str, object],
    cls: type[
        AcceptedKnowledgeActorV1
        | FrozenKnowledgeAnalysisMaterialV1
        | FrozenKnowledgeAnalysisAccessSnapshotV1
        | KnowledgeAnalysisRangeV1
    ],
) -> None:
    if set(value) != {item.name for item in fields(cls)}:
        raise KnowledgeContractError("analysis_fields_invalid")


def _references(value: object) -> tuple[str, ...]:
    if not isinstance(value, tuple | list):
        raise KnowledgeContractError("analysis_references_invalid")
    refs = tuple(_text(item) for item in value)
    if refs != tuple(sorted(set(refs), key=lambda item: item.encode("utf-8"))):
        raise KnowledgeContractError("analysis_references_order_invalid")
    return refs


@dataclass(frozen=True, slots=True, repr=False)
class KnowledgeAnalysisRangeV1:
    """完整规范材料的阅读身份、原定位与字节长度；每个解析节点对应一个范围。"""

    material_ref: str
    content_digest: str
    locator_json: str
    content_size_bytes: int

    def __post_init__(self) -> None:
        require_uuidv7_v1(self.material_ref, field_name="material_ref")
        _digest(self.content_digest)
        _integer(self.content_size_bytes, minimum=1)
        _ = self.locator

    @property
    def locator(self) -> EvidenceLocatorV1:
        """原范围的规范业务定位；只解码已冻结元数据，不从引用显示文本推测位置。"""
        locator = decode_canonical_json_object_v1(self.locator_json.encode("utf-8"), field_name="analysis_locator")
        span = locator.get("byte_range")
        if not isinstance(span, Mapping) or set(span) != {"start_byte", "end_byte_exclusive"}:
            raise KnowledgeContractError("analysis_locator_range_invalid")
        if locator.get("locator_kind") != "canonical_node":
            raise KnowledgeContractError("analysis_locator_kind_invalid")
        numbers: list[int] = []
        for key in ("start_byte", "end_byte_exclusive"):
            number = span[key]
            if not isinstance(number, str) or re.fullmatch(r"0|[1-9][0-9]*", number) is None:
                raise KnowledgeContractError("analysis_locator_range_invalid")
            numbers.append(int(number))
        original_locator = EvidenceLocatorV1(dict(locator) | {"byte_range": ByteRangeV1(*numbers)})
        if canonical_json_bytes_v1(original_locator.to_object()).decode("utf-8") != self.locator_json:
            raise KnowledgeContractError("analysis_locator_identity_invalid")
        return original_locator

    def canonical_bytes(self) -> bytes:
        """原范围的规范编码，供冻结库存核验和正文输入身份计算共用。"""
        return canonical_json_bytes_v1({field.name: getattr(self, field.name) for field in fields(self)})


def knowledge_analysis_range_inventory_v1(units: tuple[KnowledgeAnalysisRangeV1, ...]) -> tuple[str, int]:
    """按范围的规范字节去重、排序并计算目录摘要和数量，不因重复记录增加覆盖。"""
    unique = sorted({unit.canonical_bytes().decode("utf-8") for unit in units})
    return "sha256:" + sha256(canonical_json_bytes_v1({"ranges": unique})).hexdigest(), len(unique)


@dataclass(frozen=True, slots=True)
class KnowledgeDocumentNumberV1:
    """原材料中的实际数值及原字节位置；上下文来自同窗可读文字，不推断单位。"""

    value: str
    start_byte: int
    end_byte: int
    source_context: str


@dataclass(frozen=True, slots=True)
class KnowledgeDocumentRowV1:
    """原生工作表行组在可读文本和规范材料中的位置，行号取自已校验的原件。"""

    sheet: str
    row: int
    character_start: int
    character_end: int
    start_byte: int
    end_byte: int
    content_digest: str
    cell_ranges: tuple[tuple[str, int, int], ...] = ()


@dataclass(frozen=True, slots=True)
class KnowledgeDocumentWindowV1:
    """完整原材料核验后的有界可读窗口；不借用检索证据 UUID 或令牌上限。"""

    original_range: KnowledgeAnalysisRangeV1
    source_label: str
    version_label: str
    text: str
    character_start: int
    total_characters: int
    numbers: tuple[KnowledgeDocumentNumberV1, ...] = ()
    rows: tuple[KnowledgeDocumentRowV1, ...] = ()

    def __post_init__(self) -> None:
        if (type(self.character_start) is not int
                or type(self.total_characters) is not int
                or not 0 <= self.character_start <= self.character_start + len(self.text) <= self.total_characters):
            raise KnowledgeContractError("knowledge_document_window_invalid")


def validate_analysis_material_metadata_v1(
    metadata: Mapping[str, object],
    identity: Mapping[str, object],
    *,
    content_size_bytes: int,
    document_size_bytes: int,
    license_expires_at: datetime | None,
) -> None:
    """核原目录的完整材料定位与原件格式，不从正文、显示标签或当前版本推断身份。"""
    if set(identity) != {"source_object_ref", "object_digest_hex", "media_type"}:
        raise KnowledgeContractError("analysis_source_identity_invalid")
    require_uuidv7_v1(identity["source_object_ref"], field_name="source_object_ref")
    digest = identity["object_digest_hex"]
    if not isinstance(digest, str) or re.fullmatch(r"[0-9a-f]{64}", digest) is None:
        raise KnowledgeContractError("analysis_source_identity_invalid")
    if identity["media_type"] not in ("text_pdf", "docx", "xlsx", "png", "jpeg"):
        raise KnowledgeContractError("analysis_source_identity_invalid")
    if set(metadata) != {"parent_locator", "classification_ref", "business_effective_at", "business_timezone"}:
        raise KnowledgeContractError("analysis_material_metadata_invalid")
    if not isinstance(metadata["classification_ref"], str) or metadata["classification_ref"] not in {
        "public",
        "internal",
        "internal_confidential",
    }:
        raise KnowledgeContractError("analysis_material_metadata_invalid")
    locator = metadata["parent_locator"]
    if not isinstance(locator, Mapping) or locator.get("locator_kind") != "canonical_node":
        raise KnowledgeContractError("analysis_material_locator_invalid")
    span = locator.get("byte_range")
    if not isinstance(span, Mapping) or set(span) != {"start_byte", "end_byte_exclusive"}:
        raise KnowledgeContractError("analysis_material_range_invalid")
    start, end = _integer(span["start_byte"]), _integer(span["end_byte_exclusive"])
    if end - start != content_size_bytes or not 0 <= start < end <= document_size_bytes:
        raise KnowledgeContractError("analysis_material_range_invalid")
    EvidenceLocatorV1(dict(locator) | {"byte_range": ByteRangeV1(start, end)})
    business_at = metadata["business_effective_at"]
    timezone = metadata["business_timezone"]
    if not isinstance(timezone, str):
        raise KnowledgeContractError("analysis_material_timezone_invalid")
    BusinessTimeContextV1(None if business_at is None else _time(business_at), timezone, license_expires_at)


@dataclass(frozen=True, slots=True, repr=False)
class AcceptedKnowledgeActorV1:
    """从真实当前 snapshot 取得完整 ACL 主体事实，排除 session、自然到期和短期摘要。"""

    identity_source: Literal["workbench"]
    user_account_ref: str
    organization_context_ref: str
    department_refs: tuple[str, ...]
    position_refs: tuple[str, ...]
    effective_scope_refs: tuple[str, ...]

    def __post_init__(self) -> None:
        identity_source: object = self.identity_source
        if type(identity_source) is not str or identity_source not in {"workbench"}:
            raise KnowledgeContractError("analysis_actor_invalid")
        _text(self.user_account_ref)
        _text(self.organization_context_ref)
        for refs in (self.department_refs, self.position_refs, self.effective_scope_refs):
            if type(refs) is not tuple:
                raise KnowledgeContractError("analysis_actor_mutable")
            _references(refs)

    @classmethod
    def from_snapshot(cls, snapshot: CurrentUserAccessSnapshotV1, *, now: datetime) -> Self:
        """按给定时刻核验当前快照的内容摘要与时效，提取 ACL 主体事实，不复制会话字段或延长有效期。"""
        snapshot.verify_at(now)
        return cls(
            snapshot.identity_source,
            snapshot.user_account_ref,
            snapshot.organization_context_ref,
            snapshot.department_refs,
            snapshot.position_refs,
            snapshot.effective_scope_refs,
        )

    @classmethod
    def from_object(cls, value: Mapping[str, object]) -> Self:
        """严格恢复原主体事实，不重建短期凭据或接受额外身份字段。"""
        _shape(value, cls)
        source = _text(value["identity_source"])
        if source not in {"workbench"}:
            raise KnowledgeContractError("analysis_actor_invalid")
        return cls(
            "workbench",
            _text(value["user_account_ref"]),
            _text(value["organization_context_ref"]),
            _references(value["department_refs"]),
            _references(value["position_refs"]),
            _references(value["effective_scope_refs"]),
        )


@dataclass(frozen=True, slots=True, repr=False)
class FrozenKnowledgeAnalysisMaterialV1:
    """采用版本中的完整规范材料与文档身份；读取对象来自封存 canonical tree，不能改读 CAS。"""

    material_ref: str
    source_ref: str
    source_version_ref: str
    source_version_digest: str
    material_kind: Literal["prose", "table"]
    stable_locator_ref: str
    content_object_ref: str
    content_size_bytes: int
    derivation_digest: str
    material_metadata_json: str
    canonical_document_ref: str
    canonical_document_digest: str
    canonical_document_object_ref: str
    canonical_document_size_bytes: int
    structural_inventory_digest: str
    canonical_document_source_identity_json: str
    acl_policy_ref: str
    acl_policy_version: int
    acl_policy_digest: str
    binding_access_revision: int
    rights_basis_ref: str
    rights_declaration_ref: str
    license_expires_at: datetime | None
    original_ordinal: int

    def __post_init__(self) -> None:
        for name in (
            "material_ref",
            "source_ref",
            "source_version_ref",
            "canonical_document_ref",
            "acl_policy_ref",
            "rights_basis_ref",
            "rights_declaration_ref",
        ):
            require_uuidv7_v1(getattr(self, name), field_name=name)
        for name in (
            "source_version_digest",
            "content_object_ref",
            "derivation_digest",
            "canonical_document_digest",
            "canonical_document_object_ref",
            "structural_inventory_digest",
            "acl_policy_digest",
        ):
            _digest(getattr(self, name))
        metadata = decode_canonical_json_object_v1(
            self.material_metadata_json.encode("utf-8"),
            field_name="material_metadata",
        )
        identity = decode_canonical_json_object_v1(
            self.canonical_document_source_identity_json.encode("utf-8"),
            field_name="document_source_identity",
        )
        _locator_text(self.stable_locator_ref)
        material_kind: object = self.material_kind
        if type(material_kind) is not str or material_kind not in {"prose", "table"}:
            raise KnowledgeContractError("analysis_material_kind_invalid")
        if not 1 <= _integer(self.content_size_bytes, minimum=1) <= 8_388_608:
            raise KnowledgeContractError("analysis_material_size_invalid")
        _integer(self.canonical_document_size_bytes, minimum=1)
        _integer(self.acl_policy_version, minimum=1)
        _integer(self.binding_access_revision, minimum=1)
        _integer(self.original_ordinal)
        if self.license_expires_at is not None:
            _utc(self.license_expires_at)
        validate_analysis_material_metadata_v1(
            metadata,
            identity,
            content_size_bytes=self.content_size_bytes,
            document_size_bytes=self.canonical_document_size_bytes,
            license_expires_at=self.license_expires_at,
        )

    def to_object(self) -> dict[str, object]:
        """编码原材料身份和微秒许可期限，不复制材料正文。"""
        value: dict[str, object] = {field.name: getattr(self, field.name) for field in fields(self)}
        value["license_expires_at"] = (None if self.license_expires_at is None else
                                       self.license_expires_at.isoformat(timespec="microseconds"))
        return value

    @property
    def business_time(self) -> BusinessTimeContextV1:
        """读取和评阅复用原材料业务日期与许可期限；此值本身不授予当前读取权限。"""
        metadata = decode_canonical_json_object_v1(
            self.material_metadata_json.encode("utf-8"), field_name="material_metadata")
        business_at, timezone = metadata["business_effective_at"], metadata["business_timezone"]
        if not isinstance(timezone, str):
            raise KnowledgeContractError("analysis_material_timezone_invalid")
        return BusinessTimeContextV1(None if business_at is None else _time(business_at),
                                     timezone, self.license_expires_at)

    @property
    def document_range(self) -> KnowledgeAnalysisRangeV1:
        """由已核完整材料生成唯一阅读范围；不借用检索身份、分词预算或当前目录。"""
        metadata = decode_canonical_json_object_v1(
            self.material_metadata_json.encode("utf-8"), field_name="material_metadata")
        parent = metadata["parent_locator"]
        assert isinstance(parent, Mapping)
        span = parent["byte_range"]
        assert isinstance(span, Mapping)
        locator = EvidenceLocatorV1(dict(parent) | {"byte_range": ByteRangeV1(
            _integer(span["start_byte"]), _integer(span["end_byte_exclusive"]),
        )})
        return KnowledgeAnalysisRangeV1(
            material_ref=self.material_ref, content_digest=self.content_object_ref,
            locator_json=canonical_json_bytes_v1(locator.to_object()).decode("utf-8"),
            content_size_bytes=self.content_size_bytes,
        )

    @classmethod
    def from_object(cls, value: Mapping[str, object]) -> Self:
        """校验完整字段与规范身份后恢复原冻结材料。"""
        _shape(value, cls)
        kind = _text(value["material_kind"])
        if kind not in {"prose", "table"}:
            raise KnowledgeContractError("analysis_material_kind_invalid")
        return cls(
            material_ref=_string(value["material_ref"]),
            source_ref=_string(value["source_ref"]),
            source_version_ref=_string(value["source_version_ref"]),
            source_version_digest=_string(value["source_version_digest"]),
            material_kind="prose" if kind == "prose" else "table",
            stable_locator_ref=_string(value["stable_locator_ref"]),
            content_object_ref=_string(value["content_object_ref"]),
            content_size_bytes=_integer(value["content_size_bytes"]),
            derivation_digest=_string(value["derivation_digest"]),
            material_metadata_json=_string(value["material_metadata_json"]),
            canonical_document_ref=_string(value["canonical_document_ref"]),
            canonical_document_digest=_string(value["canonical_document_digest"]),
            canonical_document_object_ref=_string(value["canonical_document_object_ref"]),
            canonical_document_size_bytes=_integer(value["canonical_document_size_bytes"]),
            structural_inventory_digest=_string(value["structural_inventory_digest"]),
            canonical_document_source_identity_json=_string(value["canonical_document_source_identity_json"]),
            acl_policy_ref=_string(value["acl_policy_ref"]),
            acl_policy_version=_integer(value["acl_policy_version"]),
            acl_policy_digest=_string(value["acl_policy_digest"]),
            binding_access_revision=_integer(value["binding_access_revision"]),
            rights_basis_ref=_string(value["rights_basis_ref"]),
            rights_declaration_ref=_string(value["rights_declaration_ref"]),
            license_expires_at=None if value["license_expires_at"] is None else _time(value["license_expires_at"]),
            original_ordinal=_integer(value["original_ordinal"]),
        )


def _string(value: object) -> str:
    """读取字符串字段；规范身份及字段含义由目标冻结对象的构造校验一次。"""
    if not isinstance(value, str):
        raise KnowledgeContractError("analysis_metadata_invalid")
    return value


@dataclass(frozen=True, slots=True, repr=False)
class FrozenKnowledgeAnalysisAccessSnapshotV1:
    """冻结时核验的范围、目录、ACL 和许可事实；不保存用户凭据，后续采用和当前成员读取仍核授权。"""

    scope_json: str
    space_ref: str
    knowledge_version_ref: str
    attempt_ref: str
    retrieval_manifest_ref: str
    retrieval_manifest_digest: str
    freshness_snapshot_ref: str
    freshness_snapshot_digest: str
    source_version_universe_digest: str
    accepted_access_revision: int
    authorized_at: datetime
    actor: AcceptedKnowledgeActorV1
    materials: tuple[FrozenKnowledgeAnalysisMaterialV1, ...]
    original_range_inventory_digest: str
    original_range_count: int
    schema_version: int = 1

    def __post_init__(self) -> None:
        if type(self.schema_version) is not int or self.schema_version != 1:
            raise KnowledgeContractError("analysis_authority_schema_invalid")
        scope = KnowledgeScopeV1.from_canonical_bytes(self.scope_json.encode("utf-8"))
        if type(self.actor) is not AcceptedKnowledgeActorV1 or type(self.materials) is not tuple or not self.materials:
            raise KnowledgeContractError("analysis_authority_components_invalid")
        # 范围保留资料所属组织，原主体保留认证组织；跨组织许可沿共享空间边界核验。
        if not knowledge_scope_accessible_v1(
            scope, self.actor.organization_context_ref, self.actor.effective_scope_refs,
        ):
            raise KnowledgeContractError("analysis_authority_organization_invalid")
        for name in (
            "space_ref",
            "knowledge_version_ref",
            "attempt_ref",
            "retrieval_manifest_ref",
            "freshness_snapshot_ref",
        ):
            require_uuidv7_v1(getattr(self, name), field_name=name)
        for name in (
            "retrieval_manifest_digest",
            "freshness_snapshot_digest",
            "source_version_universe_digest",
            "original_range_inventory_digest",
        ):
            _digest(getattr(self, name))
        _integer(self.accepted_access_revision, minimum=1)
        _integer(self.original_range_count, minimum=1)
        _utc(self.authorized_at)
        if any(type(item) is not FrozenKnowledgeAnalysisMaterialV1 for item in self.materials):
            raise KnowledgeContractError("analysis_authority_material_invalid")
        if (
            len({item.material_ref for item in self.materials}) != len(self.materials)
            or tuple(item.original_ordinal for item in self.materials) != tuple(range(len(self.materials)))
            or any(item.binding_access_revision > self.accepted_access_revision for item in self.materials)
        ):
            raise KnowledgeContractError("analysis_authority_material_order_invalid")
        if knowledge_analysis_range_inventory_v1(tuple(item.document_range for item in self.materials)) != (
            self.original_range_inventory_digest, self.original_range_count,
        ):
            raise KnowledgeContractError("analysis_authority_inventory_mismatch")
        self.require_live(self.authorized_at)

    @property
    def license_expires_at(self) -> datetime | None:
        """返回冻结材料中最早的有限许可截止；全部长期有效时返回空值。"""
        return min((item.license_expires_at for item in self.materials if item.license_expires_at is not None),
                   default=None)

    def require_live(self, now: datetime) -> None:
        """在实际使用时拒绝达到原资料许可截止的授权。"""
        instant = _utc(now)
        expiry = self.license_expires_at
        if expiry is not None and instant >= expiry:
            raise KnowledgeContractError("analysis_authority_license_unavailable")

    def canonical_bytes(self) -> bytes:
        """编码原主体、规范目录及材料全集的唯一冻结授权身份。"""
        value: dict[str, object] = {field.name: getattr(self, field.name) for field in fields(self)}
        value["actor"] = {field.name: getattr(self.actor, field.name) for field in fields(self.actor)}
        value["authorized_at"] = self.authorized_at.isoformat(timespec="microseconds")
        value["materials"] = [item.to_object() for item in self.materials]
        return canonical_json_bytes_v1(value)

    @classmethod
    def from_canonical_bytes(cls, raw: bytes) -> Self:
        """严格解码规范授权字节并核对完整冻结资料与范围身份。"""
        value = decode_canonical_json_object_v1(raw, field_name="analysis_authority")
        _shape(value, cls)
        actor, materials = value["actor"], value["materials"]
        if (
            not isinstance(actor, dict)
            or not isinstance(materials, list)
            or any(not isinstance(item, dict) for item in materials)
        ):
            raise KnowledgeContractError("analysis_authority_components_invalid")
        parsed = tuple(FrozenKnowledgeAnalysisMaterialV1.from_object(item) for item in materials)
        result = cls(
            scope_json=_string(value["scope_json"]),
            space_ref=_text(value["space_ref"]),
            knowledge_version_ref=_text(value["knowledge_version_ref"]),
            attempt_ref=_text(value["attempt_ref"]),
            retrieval_manifest_ref=_text(value["retrieval_manifest_ref"]),
            retrieval_manifest_digest=_digest(value["retrieval_manifest_digest"]),
            freshness_snapshot_ref=_text(value["freshness_snapshot_ref"]),
            freshness_snapshot_digest=_digest(value["freshness_snapshot_digest"]),
            source_version_universe_digest=_digest(value["source_version_universe_digest"]),
            accepted_access_revision=_integer(value["accepted_access_revision"]),
            authorized_at=_time(value["authorized_at"]),
            actor=AcceptedKnowledgeActorV1.from_object(actor),
            materials=parsed,
            original_range_inventory_digest=_digest(value["original_range_inventory_digest"]),
            original_range_count=_integer(value["original_range_count"]),
            schema_version=_integer(value["schema_version"]),
        )
        if result.canonical_bytes() != raw:
            raise KnowledgeContractError("analysis_authority_noncanonical")
        return result
