"""约束资料导入/索引构建控制容器、宿主代理与父工作容器的固定身份。"""

from __future__ import annotations

import hmac
import json
from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime
from enum import StrEnum
from hashlib import sha256
from types import MappingProxyType
from typing import Final
from uuid import UUID

from agent_contracts.knowledge.primitives import KnowledgeContractError, canonical_json_bytes_v1, require_uuidv7_v1
from knowledge_base.domain.build.build_reuse import BuildReuseBaseV1
from knowledge_base.domain.execution.local_launcher import OneShotDirectTaskTypeV1
from knowledge_base.domain.execution.storage_capacity import StorageCapacityProfileV1
from knowledge_base.domain.foundation.canonical import require_sha256_v1
from knowledge_base.domain.foundation.collection_identity import credential_collection_ref, retrieval_collection_ref
from knowledge_base.domain.governance.outbox import QDRANT_BUILD_SETUP_ACTION_CODES_V1

__all__ = [
    "IMPORT_BUILD_WORKER_GID_V1",
    "IMPORT_BUILD_WORKER_UID_V1",
    "ImportBuildIdentityContextBindingV1",
    "ImportBuildOperationKindV1",
    "ImportBuildWorkerInputV1",
    "ImportPackageIdentityContextBindingV1",
    "KnowledgeBuildIdentityContextBindingV1",
    "parse_import_build_worker_input_v1",
]

IMPORT_BUILD_WORKER_UID_V1: Final[int] = 10020
IMPORT_BUILD_WORKER_GID_V1: Final[int] = 10020

_SCHEMA_VERSION: Final[int] = 1
_MAXIMUM_BYTES: Final[int] = 65_536
_IMPORT_BINDING_FIELDS: Final[frozenset[str]] = frozenset({"operation_ref", "space_ref", "manifest_digest"})
_BUILD_BINDING_FIELDS: Final[frozenset[str]] = frozenset(
    {
        "operation_ref",
        "space_ref",
        "knowledge_version_ref",
        "attempt_ref",
        "source_snapshot_ref",
        "build_input_digest",
        "built_access_revision",
        "collection_ref",
        "writer_credential_ref",
        "credential_expires_at",
        "qdrant_setup_tasks",
    }
)
_WORKER_INPUT_FIELDS: Final[frozenset[str]] = frozenset(
    {
        "schema_version",
        "launcher_invocation_ref",
        "task_code",
        "candidate_lock_digest",
        "version_manifest_digest",
        "host_boot_id",
        "preclaim_boottime_ns",
        "profile_deadline_boottime_ns",
        "operation_deadline_boottime_ns",
        "operation_kind",
        "authority_binding",
        "authority_binding_digest",
        "input_digest",
        "storage_capacity_profile",
    }
)


class ImportBuildOperationKindV1(StrEnum):
    """同一父工作器唯一允许执行的两类数据库绑定操作。"""

    IMPORT_PACKAGE_PROCESSING = "import_package_processing"
    KNOWLEDGE_VERSION_BUILD = "knowledge_version_build"


@dataclass(frozen=True, slots=True)
class ImportPackageIdentityContextBindingV1:
    """控制数据库一次读取所绑定的资料包操作、空间与规范清单摘要。"""

    operation_ref: str
    space_ref: str
    manifest_digest: str
    retry_previous_operation_ref: str | None = None
    _canonical_bytes: bytes = field(init=False, repr=False)
    _digest: str = field(init=False, repr=False)

    def __post_init__(self) -> None:
        """拒绝把路径、包目录名或调用方参数塞入密封派发计划。"""

        require_uuidv7_v1(self.operation_ref, field_name="operation_ref")
        require_uuidv7_v1(self.space_ref, field_name="space_ref")
        require_sha256_v1(self.manifest_digest, field_name="manifest_digest")
        if self.retry_previous_operation_ref is not None:
            require_uuidv7_v1(self.retry_previous_operation_ref, field_name="retry_previous_operation_ref")
            if self.retry_previous_operation_ref == self.operation_ref:
                raise KnowledgeContractError("重试必须使用新的操作引用")
        canonical = canonical_json_bytes_v1(self.to_json_object())
        object.__setattr__(self, "_canonical_bytes", canonical)
        object.__setattr__(self, "_digest", "sha256:" + sha256(canonical).hexdigest())

    @property
    def canonical_bytes(self) -> bytes:
        """返回初次三字段或含原失败引用的重试绑定规范字节。

        返回:
            bytes: 返回字段顺序稳定、可直接参与摘要计算的规范字节。
        """

        return self._canonical_bytes

    @property
    def digest(self) -> str:
        """返回覆盖完整资料导入绑定的 SHA-256。

        返回:
            str: 返回当前值对象规范内容的 SHA-256 摘要。
        """

        return self._digest

    def to_json_object(self) -> dict[str, object]:
        """生成密封父任务输入唯一允许的绑定对象。

        返回:
            dict[str, object]: 返回只含冻结字段且可直接规范 JSON 编码的对象。
        """

        document: dict[str, object] = {
            "operation_ref": self.operation_ref,
            "space_ref": self.space_ref,
            "manifest_digest": self.manifest_digest,
        }
        if self.retry_previous_operation_ref is not None:
            document["retry_previous_operation_ref"] = self.retry_previous_operation_ref
        return document


@dataclass(frozen=True, slots=True)
class KnowledgeBuildIdentityContextBindingV1:
    """控制数据库一次读取所绑定的构建、尝试与 Qdrant 前置任务身份。"""

    operation_ref: str
    space_ref: str
    knowledge_version_ref: str
    attempt_ref: str
    source_snapshot_ref: str
    build_input_digest: str
    built_access_revision: int
    collection_ref: str
    writer_credential_ref: str
    credential_expires_at: datetime
    qdrant_setup_tasks: Mapping[str, str]
    reuse_base: BuildReuseBaseV1 | None = None
    _canonical_bytes: bytes = field(init=False, repr=False)
    _digest: str = field(init=False, repr=False)

    def __post_init__(self) -> None:
        """拒绝非 UUIDv7、非预期集合名、非 UTC 时刻和不完整的两个前置任务。"""

        for name in (
            "operation_ref",
            "space_ref",
            "knowledge_version_ref",
            "attempt_ref",
            "writer_credential_ref",
        ):
            require_uuidv7_v1(getattr(self, name), field_name=name)
        require_sha256_v1(self.source_snapshot_ref, field_name="source_snapshot_ref")
        require_sha256_v1(self.build_input_digest, field_name="build_input_digest")
        if type(self.built_access_revision) is not int or not 0 < self.built_access_revision <= (1 << 63) - 1:
            raise KnowledgeContractError("built_access_revision 必须为正的有符号 64 位整数")
        expected_collection = retrieval_collection_ref(self.space_ref, self.attempt_ref)
        if self.collection_ref != expected_collection:
            raise KnowledgeContractError("collection_ref 与空间及构建尝试不一致")
        if self.reuse_base is not None:
            self.reuse_base.require_space(self.space_ref)
            if self.reuse_base.attempt_ref == self.attempt_ref:
                raise KnowledgeContractError("构建不能复用自身的未封存集合")
        if not isinstance(self.credential_expires_at, datetime) or self.credential_expires_at.tzinfo is not UTC:
            raise KnowledgeContractError("credential_expires_at 必须为 UTC 时刻")
        if not isinstance(self.qdrant_setup_tasks, Mapping):
            raise KnowledgeContractError("Qdrant 前置任务必须为固定映射")
        tasks = dict(self.qdrant_setup_tasks)
        if set(tasks) not in ({"writer_credential_issue"}, QDRANT_BUILD_SETUP_ACTION_CODES_V1):
            raise KnowledgeContractError("Qdrant 前置回执必须完整覆盖集合准备和凭据签发")
        for action_code, outbox_ref in tasks.items():
            if not isinstance(action_code, str):
                raise KnowledgeContractError("Qdrant 前置任务动作无效")
            require_uuidv7_v1(outbox_ref, field_name=f"{action_code}.outbox_ref")
        immutable_tasks = MappingProxyType(dict(sorted(tasks.items())))
        object.__setattr__(self, "qdrant_setup_tasks", immutable_tasks)
        canonical = canonical_json_bytes_v1(self.to_json_object())
        object.__setattr__(self, "_canonical_bytes", canonical)
        object.__setattr__(self, "_digest", "sha256:" + sha256(canonical).hexdigest())

    @property
    def canonical_bytes(self) -> bytes:
        """返回固定字段构建绑定的规范字节。

        返回:
            bytes: 返回字段顺序稳定、可直接参与摘要计算的规范字节。
        """

        return self._canonical_bytes

    @property
    def digest(self) -> str:
        """返回覆盖完整权威绑定的 SHA-256。

        返回:
            str: 返回当前值对象规范内容的 SHA-256 摘要。
        """

        return self._digest

    @property
    def credential_collection_ref(self) -> str:
        """返回冻结的每空间 Qdrant 凭据集合名。

        返回:
            str: 返回由空间 UUID 去除连字符后派生的固定凭据集合引用。
        """

        return credential_collection_ref(self.space_ref)

    def to_json_object(self) -> dict[str, object]:
        """生成密封任务输入唯一允许的绑定对象。

        返回:
            dict[str, object]: 返回只含冻结字段且可直接规范 JSON 编码的对象。
        """

        document: dict[str, object] = {
            "operation_ref": self.operation_ref,
            "space_ref": self.space_ref,
            "knowledge_version_ref": self.knowledge_version_ref,
            "attempt_ref": self.attempt_ref,
            "source_snapshot_ref": self.source_snapshot_ref,
            "build_input_digest": self.build_input_digest,
            "built_access_revision": str(self.built_access_revision),
            "collection_ref": self.collection_ref,
            "writer_credential_ref": self.writer_credential_ref,
            "credential_expires_at": _format_utc(self.credential_expires_at),
            "qdrant_setup_tasks": dict(self.qdrant_setup_tasks),
        }
        if self.reuse_base is not None:
            document["reuse_base"] = self.reuse_base.to_json_object()
        return document


ImportBuildIdentityContextBindingV1 = ImportPackageIdentityContextBindingV1 | KnowledgeBuildIdentityContextBindingV1


@dataclass(frozen=True, slots=True)
class ImportBuildWorkerInputV1:
    """由当前 launcher 基线、操作种类和数据库绑定形成的父工作输入。"""

    launcher_invocation_ref: str
    task_code: OneShotDirectTaskTypeV1
    candidate_lock_digest: str
    version_manifest_digest: str
    host_boot_id: str
    preclaim_boottime_ns: int
    profile_deadline_boottime_ns: int
    operation_deadline_boottime_ns: int
    operation_kind: ImportBuildOperationKindV1
    authority_binding: ImportBuildIdentityContextBindingV1
    storage_capacity_profile: StorageCapacityProfileV1 = StorageCapacityProfileV1.PRODUCTION
    schema_version: int = _SCHEMA_VERSION
    _canonical_bytes: bytes = field(init=False, repr=False)
    _input_digest: str = field(init=False, repr=False)

    def __post_init__(self) -> None:
        """在 broker 接收前固定所有字段和自摘要。"""

        require_uuidv7_v1(self.launcher_invocation_ref, field_name="launcher_invocation_ref")
        if self.task_code is not OneShotDirectTaskTypeV1.IMPORT_BUILD_WORKER:
            raise KnowledgeContractError("资料处理/索引构建 task_code 无效")
        require_sha256_v1(self.candidate_lock_digest, field_name="candidate_lock_digest")
        require_sha256_v1(self.version_manifest_digest, field_name="version_manifest_digest")
        _require_uuid(self.host_boot_id, field_name="host_boot_id")
        for name in (
            "preclaim_boottime_ns",
            "profile_deadline_boottime_ns",
            "operation_deadline_boottime_ns",
        ):
            value = getattr(self, name)
            if type(value) is not int or not 0 <= value <= (1 << 64) - 1:
                raise KnowledgeContractError(f"{name} 必须为 uint64")
        if self.profile_deadline_boottime_ns <= self.preclaim_boottime_ns:
            raise KnowledgeContractError("profile_deadline_boottime_ns 必须晚于 preclaim_boottime_ns")
        if not self.preclaim_boottime_ns < self.operation_deadline_boottime_ns <= self.profile_deadline_boottime_ns:
            raise KnowledgeContractError("operation_deadline_boottime_ns 越出 profile 边界")
        if not isinstance(self.operation_kind, ImportBuildOperationKindV1):
            raise KnowledgeContractError("operation_kind 类型无效")
        if not isinstance(self.storage_capacity_profile, StorageCapacityProfileV1):
            raise KnowledgeContractError("storage_capacity_profile 类型无效")
        expected_binding_type = (
            ImportPackageIdentityContextBindingV1
            if self.operation_kind is ImportBuildOperationKindV1.IMPORT_PACKAGE_PROCESSING
            else KnowledgeBuildIdentityContextBindingV1
        )
        if not isinstance(self.authority_binding, expected_binding_type):
            raise KnowledgeContractError("operation_kind 与 authority_binding 类型不一致")
        if type(self.schema_version) is not int or self.schema_version != _SCHEMA_VERSION:
            raise KnowledgeContractError("资料导入/索引构建工作输入版本无效")
        body = self._body()
        input_digest = "sha256:" + sha256(canonical_json_bytes_v1(body)).hexdigest()
        canonical = canonical_json_bytes_v1({**body, "input_digest": input_digest})
        object.__setattr__(self, "_input_digest", input_digest)
        object.__setattr__(self, "_canonical_bytes", canonical)

    @property
    def input_digest(self) -> str:
        """返回覆盖基线与数据库绑定的密封输入摘要。

        返回:
            str: 返回绑定本次工作者输入的 SHA-256 摘要。
        """

        return self._input_digest

    @property
    def canonical_bytes(self) -> bytes:
        """返回带自校验摘要的规范 JSON 字节。

        返回:
            bytes: 返回字段顺序稳定、可直接参与摘要计算的规范字节。
        """

        return self._canonical_bytes

    def _body(self) -> dict[str, object]:
        return {
            "schema_version": self.schema_version,
            "launcher_invocation_ref": self.launcher_invocation_ref,
            "task_code": self.task_code.value,
            "candidate_lock_digest": self.candidate_lock_digest,
            "version_manifest_digest": self.version_manifest_digest,
            "host_boot_id": self.host_boot_id,
            "preclaim_boottime_ns": str(self.preclaim_boottime_ns),
            "profile_deadline_boottime_ns": str(self.profile_deadline_boottime_ns),
            "operation_deadline_boottime_ns": str(self.operation_deadline_boottime_ns),
            "operation_kind": self.operation_kind.value,
            "storage_capacity_profile": self.storage_capacity_profile.value,
            "authority_binding": self.authority_binding.to_json_object(),
            "authority_binding_digest": self.authority_binding.digest,
        }


def parse_import_build_worker_input_v1(payload: bytes) -> ImportBuildWorkerInputV1:
    """解析父工作输入，并拒绝未知字段、重复键、摘要或规范字节不一致。

    参数:
        payload（bytes）表示待解析、规范化并做字段闭包校验的原始载荷。

    返回:
        ImportBuildWorkerInputV1: 返回通过字段闭包、摘要、期限和权威绑定校验的工作器输入。
    """

    document = _decode_object(payload)
    if set(document) != _WORKER_INPUT_FIELDS:
        raise KnowledgeContractError("资料导入/索引构建工作输入字段不一致")
    operation_kind = _operation_kind(document.get("operation_kind"))
    binding_object = _required_mapping(document, "authority_binding")
    if operation_kind is ImportBuildOperationKindV1.IMPORT_PACKAGE_PROCESSING:
        if set(binding_object) not in (
            _IMPORT_BINDING_FIELDS,
            _IMPORT_BINDING_FIELDS | {"retry_previous_operation_ref"},
        ):
            raise KnowledgeContractError("资料导入权威绑定字段不一致")
        binding: ImportBuildIdentityContextBindingV1 = ImportPackageIdentityContextBindingV1(
            operation_ref=_required_text(binding_object, "operation_ref"),
            space_ref=_required_text(binding_object, "space_ref"),
            manifest_digest=_required_text(binding_object, "manifest_digest"),
            retry_previous_operation_ref=(
                _required_text(binding_object, "retry_previous_operation_ref")
                if "retry_previous_operation_ref" in binding_object else None
            ),
        )
    else:
        if set(binding_object) not in (_BUILD_BINDING_FIELDS, _BUILD_BINDING_FIELDS | {"reuse_base"}):
            raise KnowledgeContractError("索引构建权威绑定字段不一致")
        tasks = _required_mapping(binding_object, "qdrant_setup_tasks")
        binding = KnowledgeBuildIdentityContextBindingV1(
            operation_ref=_required_text(binding_object, "operation_ref"),
            space_ref=_required_text(binding_object, "space_ref"),
            knowledge_version_ref=_required_text(binding_object, "knowledge_version_ref"),
            attempt_ref=_required_text(binding_object, "attempt_ref"),
            source_snapshot_ref=_required_text(binding_object, "source_snapshot_ref"),
            build_input_digest=_required_text(binding_object, "build_input_digest"),
            built_access_revision=_parse_positive_decimal(
                binding_object.get("built_access_revision"),
                field_name="built_access_revision",
            ),
            collection_ref=_required_text(binding_object, "collection_ref"),
            writer_credential_ref=_required_text(binding_object, "writer_credential_ref"),
            credential_expires_at=_parse_utc(_required_text(binding_object, "credential_expires_at")),
            qdrant_setup_tasks={str(key): _required_text(tasks, str(key)) for key in tasks if isinstance(key, str)},
            reuse_base=(
                BuildReuseBaseV1.from_object(_required_mapping(binding_object, "reuse_base"))
                if "reuse_base" in binding_object else None
            ),
        )
    value = ImportBuildWorkerInputV1(
        launcher_invocation_ref=_required_text(document, "launcher_invocation_ref"),
        task_code=_direct_task_type(document.get("task_code")),
        candidate_lock_digest=_required_text(document, "candidate_lock_digest"),
        version_manifest_digest=_required_text(document, "version_manifest_digest"),
        host_boot_id=_required_text(document, "host_boot_id"),
        preclaim_boottime_ns=_parse_uint64_decimal(
            document.get("preclaim_boottime_ns"),
            field_name="preclaim_boottime_ns",
        ),
        profile_deadline_boottime_ns=_parse_uint64_decimal(
            document.get("profile_deadline_boottime_ns"),
            field_name="profile_deadline_boottime_ns",
        ),
        operation_deadline_boottime_ns=_parse_uint64_decimal(
            document.get("operation_deadline_boottime_ns"),
            field_name="operation_deadline_boottime_ns",
        ),
        operation_kind=operation_kind,
        storage_capacity_profile=StorageCapacityProfileV1(_required_text(document, "storage_capacity_profile")),
        authority_binding=binding,
        schema_version=_required_int(document, "schema_version"),
    )
    supplied_binding_digest = _required_text(document, "authority_binding_digest")
    supplied_input_digest = _required_text(document, "input_digest")
    if not hmac.compare_digest(supplied_binding_digest, value.authority_binding.digest):
        raise KnowledgeContractError("资料导入/索引构建权威绑定摘要不一致")
    if not hmac.compare_digest(supplied_input_digest, value.input_digest):
        raise KnowledgeContractError("资料导入/索引构建工作输入摘要不一致")
    if not hmac.compare_digest(payload, value.canonical_bytes):
        raise KnowledgeContractError("资料导入/索引构建工作输入不是规范字节")
    return value


def _decode_object(payload: bytes) -> Mapping[str, object]:
    if not isinstance(payload, bytes) or not 0 < len(payload) <= _MAXIMUM_BYTES:
        raise KnowledgeContractError("知识构建 broker 数据大小无效")
    try:
        value = json.loads(payload.decode("utf-8", errors="strict"), object_pairs_hook=_unique_object)
    except (UnicodeDecodeError, json.JSONDecodeError):
        raise KnowledgeContractError("知识构建 broker 数据不是严格 JSON") from None
    if not isinstance(value, Mapping):
        raise KnowledgeContractError("知识构建 broker 数据必须为对象")
    return value


def _unique_object(pairs: list[tuple[str, object]]) -> dict[str, object]:
    result: dict[str, object] = {}
    for key, value in pairs:
        if key in result:
            raise KnowledgeContractError("知识构建 broker 数据含重复字段")
        result[key] = value
    return result


def _required_mapping(value: Mapping[str, object], field_name: str) -> Mapping[str, object]:
    result = value.get(field_name)
    if not isinstance(result, Mapping):
        raise KnowledgeContractError(f"{field_name} 必须为对象")
    return result


def _required_text(value: Mapping[str, object], field_name: str) -> str:
    result = value.get(field_name)
    if not isinstance(result, str) or not result:
        raise KnowledgeContractError(f"{field_name} 必须为非空文本")
    return result


def _required_int(value: Mapping[str, object], field_name: str) -> int:
    result = value.get(field_name)
    if type(result) is not int:
        raise KnowledgeContractError(f"{field_name} 必须为整数")
    return result


def _operation_kind(value: object) -> ImportBuildOperationKindV1:
    """把严格 JSON 文本收窄为父工作器闭集操作种类。"""

    if not isinstance(value, str):
        raise KnowledgeContractError("operation_kind 必须为文本")
    try:
        return ImportBuildOperationKindV1(value)
    except ValueError:
        raise KnowledgeContractError("operation_kind 不在父工作器闭集中") from None


def _direct_task_type(value: object) -> OneShotDirectTaskTypeV1:
    """把严格 JSON 文本收窄为直接 producer 任务代码。"""

    if not isinstance(value, str):
        raise KnowledgeContractError("task_code 必须为文本")
    try:
        return OneShotDirectTaskTypeV1(value)
    except ValueError:
        raise KnowledgeContractError("task_code 不在直接 producer 集合") from None


def _parse_uint64_decimal(value: object, *, field_name: str) -> int:
    if (
        not isinstance(value, str)
        or not value.isascii()
        or not value.isdecimal()
        or (len(value) > 1 and value.startswith("0"))
    ):
        raise KnowledgeContractError(f"{field_name} 必须为规范 uint64 十进制文本")
    result = int(value)
    if result > (1 << 64) - 1:
        raise KnowledgeContractError(f"{field_name} 超过 uint64")
    return result


def _parse_positive_decimal(value: object, *, field_name: str) -> int:
    if not isinstance(value, str) or not value.isascii() or not value.isdecimal() or value.startswith("0"):
        raise KnowledgeContractError(f"{field_name} 必须为正十进制文本")
    result = int(value)
    if result > (1 << 63) - 1:
        raise KnowledgeContractError(f"{field_name} 超过有符号 64 位整数上界")
    return result


def _require_uuid(value: object, *, field_name: str) -> str:
    if not isinstance(value, str):
        raise KnowledgeContractError(f"{field_name} 必须为规范 UUID")
    try:
        parsed = UUID(value)
    except ValueError:
        raise KnowledgeContractError(f"{field_name} 必须为规范 UUID") from None
    if str(parsed) != value:
        raise KnowledgeContractError(f"{field_name} 必须为规范小写 UUID")
    return value


def _format_utc(value: datetime) -> str:
    return value.strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def _parse_utc(value: str) -> datetime:
    try:
        parsed = datetime.strptime(value, "%Y-%m-%dT%H:%M:%S.%fZ").replace(tzinfo=UTC)
    except ValueError:
        raise KnowledgeContractError("credential_expires_at 不是规范 UTC 时刻") from None
    return parsed
