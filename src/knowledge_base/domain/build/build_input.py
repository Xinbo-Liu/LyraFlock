"""索引构建工作器从控制存储获得的固定输入值对象。"""

from __future__ import annotations

import uuid
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from types import MappingProxyType

from agent_contracts.knowledge.primitives import (
    KnowledgeContractError,
    canonical_json_bytes_v1,
    decode_canonical_json_object_v1,
    require_scalar_unicode_v1,
)
from agent_contracts.knowledge.primitives import require_uuidv7_v1 as _require_uuidv7
from knowledge_base.domain.foundation.canonical import require_sha256_v1

__all__ = [
    "CANONICAL_MATERIAL_MAXIMUM_BYTES_V1",
    "BuildInputBindingV1",
    "BuildInputMaterialV1",
    "BuildInputPageV1",
]

_MATERIAL_KINDS = frozenset({"prose", "table"})
_PAGE_SIZE = 256
CANONICAL_MATERIAL_MAXIMUM_BYTES_V1 = 8_388_608


@dataclass(frozen=True, slots=True)
class BuildInputBindingV1:
    """一次索引构建固定绑定的资料快照、访问修订和知识版本。"""

    source_snapshot_ref: str
    build_input_digest: bytes
    built_access_revision: int
    operation_accepted_at: datetime
    knowledge_version_ref: str

    def __post_init__(self) -> None:
        """核对页间不得变化的索引构建身份。"""

        require_sha256_v1(self.source_snapshot_ref, field_name="source_snapshot_ref")
        _require_digest(self.build_input_digest, field_name="build_input_digest")
        _require_positive_int(self.built_access_revision, field_name="built_access_revision")
        accepted_at = _require_utc(self.operation_accepted_at, field_name="operation_accepted_at")
        _require_uuidv7(self.knowledge_version_ref, field_name="knowledge_version_ref")
        object.__setattr__(self, "operation_accepted_at", accepted_at)


@dataclass(frozen=True, slots=True)
class BuildInputMaterialV1:
    """已纳入固定资料快照的一项规范材料及其访问依据。"""

    material_ref: str
    source_ref: str
    source_version_ref: str
    source_version_digest: bytes
    rights_effective_at: datetime
    rights_expires_at: datetime | None
    business_effective_at: datetime | None
    business_timezone: str
    source_label: str
    version_label: str
    classification_ref: str
    canonical_document_ref: str
    content_object_ref: str
    canonical_digest: bytes
    canonical_size_bytes: int
    material_kind: str
    stable_locator_ref: str
    material_content_digest: bytes
    material_derivation_digest: bytes
    material_metadata: Mapping[str, object]
    acl_policy_ref: str
    acl_policy_version: int

    def __post_init__(self) -> None:
        """核对材料身份、摘要、时间、正文引用与访问策略。"""

        for field_name in (
            "material_ref",
            "source_ref",
            "source_version_ref",
            "canonical_document_ref",
            "acl_policy_ref",
        ):
            _require_uuidv7(getattr(self, field_name), field_name=field_name)
        for field_name in (
            "source_version_digest",
            "canonical_digest",
            "material_content_digest",
            "material_derivation_digest",
        ):
            _require_digest(getattr(self, field_name), field_name=field_name)
        rights_effective_at = _require_utc(self.rights_effective_at, field_name="rights_effective_at")
        rights_expires_at = (None if self.rights_expires_at is None else
                             _require_utc(self.rights_expires_at, field_name="rights_expires_at"))
        if rights_expires_at is not None and rights_effective_at >= rights_expires_at:
            raise KnowledgeContractError("材料授权生效时间必须早于失效时间")
        business_effective_at = self.business_effective_at
        if business_effective_at is not None:
            business_effective_at = _require_utc(business_effective_at, field_name="business_effective_at")
        for field_name in (
            "business_timezone",
            "source_label",
            "version_label",
            "classification_ref",
            "stable_locator_ref",
        ):
            _require_nonempty_text(getattr(self, field_name), field_name=field_name)
        require_sha256_v1(self.content_object_ref, field_name="content_object_ref")
        _require_positive_int(self.canonical_size_bytes, field_name="canonical_size_bytes")
        if self.canonical_size_bytes > CANONICAL_MATERIAL_MAXIMUM_BYTES_V1:
            raise KnowledgeContractError("单项规范材料不得超过固定 8 MiB 上限")
        if self.material_kind not in _MATERIAL_KINDS:
            raise KnowledgeContractError("material_kind 只能为 prose 或 table")
        metadata = _copy_json_mapping(self.material_metadata, field_name="material_metadata")
        _require_positive_int(self.acl_policy_version, field_name="acl_policy_version")
        object.__setattr__(self, "rights_effective_at", rights_effective_at)
        object.__setattr__(self, "rights_expires_at", rights_expires_at)
        object.__setattr__(self, "business_effective_at", business_effective_at)
        object.__setattr__(self, "material_metadata", metadata)


@dataclass(frozen=True, slots=True)
class BuildInputPageV1:
    """一次最多 256 项、按材料 UUID 字节严格递增的索引构建输入页。"""

    binding: BuildInputBindingV1
    materials: Sequence[BuildInputMaterialV1]
    next_after_material_ref: str | None = None

    def __post_init__(self) -> None:
        """核对固定绑定、页大小、材料顺序及权利时窗；业务日期只保留为原资料事实。"""

        if not isinstance(self.binding, BuildInputBindingV1):
            raise KnowledgeContractError("索引构建输入页缺少固定绑定")
        if isinstance(self.materials, str | bytes | bytearray | memoryview):
            raise KnowledgeContractError("索引构建输入页材料必须为序列")
        materials = tuple(self.materials)
        if not 1 <= len(materials) <= _PAGE_SIZE:
            raise KnowledgeContractError("索引构建输入页必须包含 1 到 256 项材料")
        previous_ref_bytes: bytes | None = None
        accepted_at = self.binding.operation_accepted_at
        for material in materials:
            if not isinstance(material, BuildInputMaterialV1):
                raise KnowledgeContractError("索引构建输入页包含非法材料")
            current_ref_bytes = uuid.UUID(material.material_ref).bytes
            if previous_ref_bytes is not None and current_ref_bytes <= previous_ref_bytes:
                raise KnowledgeContractError("材料引用必须按 UUID 字节严格递增且不得重复")
            previous_ref_bytes = current_ref_bytes
            if accepted_at < material.rights_effective_at or (
                material.rights_expires_at is not None and accepted_at >= material.rights_expires_at
            ):
                raise KnowledgeContractError("材料授权时间未覆盖构建操作接受时点")
        expected_next = materials[-1].material_ref if len(materials) == _PAGE_SIZE else None
        if self.next_after_material_ref != expected_next:
            raise KnowledgeContractError("索引构建输入下一页游标与固定页大小不一致")
        object.__setattr__(self, "materials", materials)


def _require_digest(value: object, *, field_name: str) -> bytes:
    """核对持久化二进制摘要已恢复为规范 32 字节值。"""

    if not isinstance(value, bytes) or len(value) != 32:
        raise KnowledgeContractError(f"{field_name} 必须为 32 字节摘要")
    return value


def _require_positive_int(value: object, *, field_name: str) -> int:
    """核对非布尔正整数。"""

    if type(value) is not int or value <= 0:
        raise KnowledgeContractError(f"{field_name} 必须为正整数")
    return value


def _require_utc(value: object, *, field_name: str) -> datetime:
    """返回偏移为零的 UTC 时间。"""

    if not isinstance(value, datetime) or value.tzinfo is None or value.utcoffset() != timedelta(0):
        raise KnowledgeContractError(f"{field_name} 必须为 UTC 时间")
    return value.astimezone(UTC)


def _require_nonempty_text(value: object, *, field_name: str) -> str:
    """核对非空且不含孤立代理项的文本。"""

    if not isinstance(value, str) or not value:
        raise KnowledgeContractError(f"{field_name} 必须为非空文本")
    require_scalar_unicode_v1(value, field_name=field_name)
    return value


def _copy_json_mapping(value: object, *, field_name: str) -> Mapping[str, object]:
    """规范编码并重新解码元数据，隔离调用方原对象的后续修改。"""

    if not isinstance(value, Mapping) or not all(isinstance(key, str) for key in value):
        raise KnowledgeContractError(f"{field_name} 必须为 JSON 对象")
    canonical = canonical_json_bytes_v1(value)
    copied = decode_canonical_json_object_v1(canonical, field_name=field_name)
    frozen = _freeze_json(copied)
    if not isinstance(frozen, Mapping):
        raise KnowledgeContractError(f"{field_name} 必须为 JSON 对象")
    return frozen


def _freeze_json(value: object) -> object:
    """递归固定重新解码的 JSON 对象，保持领域值不受调用方修改。"""

    if isinstance(value, Mapping):
        return MappingProxyType({str(key): _freeze_json(nested) for key, nested in value.items()})
    if isinstance(value, Sequence) and not isinstance(value, str | bytes | bytearray | memoryview):
        return tuple(_freeze_json(item) for item in value)
    return value
