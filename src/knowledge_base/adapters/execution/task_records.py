"""任务持久记录 DTO 与规范 codec；不持有 FD、恢复锁或清理授权裁决。"""

from __future__ import annotations

import json
import re
from collections.abc import Mapping
from dataclasses import InitVar, dataclass
from datetime import UTC, datetime
from ipaddress import IPv4Address
from types import MappingProxyType
from typing import Final
from uuid import UUID

from agent_contracts.deployment.runtime_layout import (
    KNOWLEDGE_KBCTL_UID_V1,
    KNOWLEDGE_SERVICE_GID_V1,
    RUNTIME_GID,
    RUNTIME_UID,
)
from agent_contracts.knowledge.primitives import canonical_json_bytes_v1
from knowledge_base.domain.build.build_broker import (
    ImportBuildOperationKindV1,
)
from knowledge_base.domain.execution.local_launcher import (
    LocalLauncherFailure,
    OneShotDirectTaskTypeV1,
    OneShotTaskInputV1,
    parse_one_shot_task_input_v1,
)
from knowledge_base.domain.execution.service_endpoints import (
    KnowledgeServiceEndpointsV1,
    resolve_knowledge_service_endpoints_from_postgres_deletion_network_v1,
)
from knowledge_base.domain.execution.task_diagnostic import (
    TASK_DIAGNOSTIC_TYPES_V1,
)
from knowledge_base.domain.governance.outbox import (
    OutboxTaskTypeV1,
    QdrantControlActionV1,
)
from knowledge_base.domain.import_processing.import_operation_identity import ImportOperationIdentityV1
from knowledge_base.ports.local_launcher import (
    DIRECT_ONE_SHOT_SERVER_LABEL_FIELDS_V1,
    ONE_SHOT_SERVER_LABEL_FIELDS_V1,
    OneShotProducerProfileV1,
)
from runtime_control.container_identity import is_full_docker_container_id_v1
from runtime_control.docker import DockerNetworkPlanV1

_SHA256: Final[re.Pattern[str]] = re.compile(r"sha256:[0-9a-f]{64}")


_SAFE_ID: Final[re.Pattern[str]] = re.compile(r"[a-z0-9][a-z0-9_.-]{0,127}")


_RECOVERY_RECORD_FIELDS: Final[frozenset[str]] = ONE_SHOT_SERVER_LABEL_FIELDS_V1 | frozenset(
    {
        "schema_version",
        "producer_container_id",
        "started_boottime_ns",
        "image_reference",
        "producer_uid",
        "producer_gid",
        "has_request_file",
        "action_code",
        "secret_ids",
        "produced_secret_ids",
        "has_produced_secret_directory",
    }
)


_DIRECT_RECOVERY_RECORD_FIELDS_V1: Final[frozenset[str]] = frozenset(
    {
        "schema_version",
        "operation_ref",
        "launcher_invocation_ref",
        "host_boot_id",
        "owner_pid",
        "owner_starttime_ticks",
        "image_reference",
        "operation_kind",
        "server_labels",
        "runtime_file_names",
    }
)


_AUTHORITATIVE_OBSERVER_LABEL_KEY_V1: Final[str] = "com.lyraflock-kb.authoritative-observer-ref"


_AUTHORITATIVE_OBSERVER_REF_V1: Final[re.Pattern[str]] = re.compile(r"[0-9a-f]{32}")


_AUTHORITATIVE_OBSERVER_ACTIONS_V1: Final[frozenset[str]] = frozenset(
    {action.value for action in QdrantControlActionV1}
)


_AUTHORITATIVE_OBSERVER_OWNER_FIELDS_V1: Final[frozenset[str]] = frozenset(
    {
        "schema_version",
        "owner_kind",
        "observer_ref",
        "outbox_ref",
        "operation_ref",
        "attempt_count",
        "launcher_invocation_ref",
        "host_boot_id",
        "owner_pid",
        "owner_starttime_ticks",
        "action_code",
        "observer_uid",
        "observer_gid",
        "producer_container_id",
        "producer_image_reference",
        "producer_labels",
        "observer_image_reference",
        "observer_labels",
        "network_addresses",
    }
)


_DIRECT_RUNTIME_FILE_NAME_V1: Final[re.Pattern[str]] = re.compile(r"[a-z0-9][a-z0-9_.-]{0,127}")


@dataclass(frozen=True, slots=True)
class AdoptedCleanupV1:
    """数据库采用通知后持久保存的清理授权；原输入删除后仍可重建同一清理计划。"""

    task_input: OneShotTaskInputV1
    producer_context: Mapping[str, object]
    producer_record: Mapping[str, object]
    container_id: str

    @property
    def canonical_bytes(self) -> bytes:
        """只保留原密封上下文与 root 身份，不复制 Secret 或 worker 业务结果。"""
        return canonical_json_bytes_v1(
            {
                "schema_version": 1,
                "task_input": json.loads(self.task_input.canonical_bytes),
                "producer_context": self.producer_context,
                "producer_record": self.producer_record,
                "container_id": self.container_id,
            }
        )


@dataclass(frozen=True, slots=True)
class DirectRecoveryRecordV1:
    """以宿主身份、镜像引用、冻结 labels 和相对文件清单绑定 direct 操作。

    镜像引用保存 OCI 平台清单摘要；制品 label 保存候选制品描述的规范摘要。
    两者分别保留，恢复时必须同时与受信 owner 账本匹配。
    """

    operation_ref: str
    launcher_invocation_ref: str
    host_boot_id: str
    owner_pid: int
    owner_starttime_ticks: int
    image_reference: str
    operation_kind: ImportBuildOperationKindV1
    server_labels: Mapping[str, str]
    runtime_file_names: tuple[str, ...]

    def __post_init__(self) -> None:
        try:
            labels = _validate_direct_server_labels_v1(self.server_labels)
        except (TypeError, ValueError):
            labels = MappingProxyType({})
        if (
            not _is_uuidv7_v1(self.operation_ref)
            or not _is_uuidv7_v1(self.launcher_invocation_ref)
            or not _is_canonical_uuid_v1(self.host_boot_id)
            or type(self.owner_pid) is not int
            or not 1 < self.owner_pid <= (1 << 31) - 1
            or type(self.owner_starttime_ticks) is not int
            or self.owner_starttime_ticks <= 0
            or not isinstance(self.image_reference, str)
            or _SHA256.fullmatch(self.image_reference.rpartition("@")[2]) is None
            or not isinstance(self.operation_kind, ImportBuildOperationKindV1)
            or set(labels) != DIRECT_ONE_SHOT_SERVER_LABEL_FIELDS_V1
            or labels.get("operation_ref") != self.operation_ref
            or labels.get("launcher_invocation_ref") != self.launcher_invocation_ref
            or labels.get("host_boot_id") != self.host_boot_id
            or labels.get("task_code") != OneShotDirectTaskTypeV1.IMPORT_BUILD_WORKER.value
            or type(self.runtime_file_names) is not tuple
            or not self.runtime_file_names
            or len(set(self.runtime_file_names)) != len(self.runtime_file_names)
            or any(_DIRECT_RUNTIME_FILE_NAME_V1.fullmatch(name) is None for name in self.runtime_file_names)
            or (self.operation_kind is ImportBuildOperationKindV1.IMPORT_PACKAGE_PROCESSING)
            != ("document-processing-runtime-binding.json" in self.runtime_file_names)
        ):
            raise ValueError("direct recovery record")
        object.__setattr__(self, "server_labels", labels)

    @property
    def canonical_bytes(self) -> bytes:
        """输出 create 前一次写入的规范 JSON，不保存 Secret 或宿主自由路径。"""

        body = {
            "schema_version": 1,
            "operation_ref": self.operation_ref,
            "launcher_invocation_ref": self.launcher_invocation_ref,
            "host_boot_id": self.host_boot_id,
            "owner_pid": self.owner_pid,
            "owner_starttime_ticks": str(self.owner_starttime_ticks),
            "image_reference": self.image_reference,
            "operation_kind": self.operation_kind.value,
            "server_labels": dict(self.server_labels),
            "runtime_file_names": list(self.runtime_file_names),
        }
        if set(body) != _DIRECT_RECOVERY_RECORD_FIELDS_V1:
            raise RuntimeError("direct recovery record fields")
        return canonical_json_bytes_v1(body)


@dataclass(frozen=True, slots=True)
class AuthoritativeObserverOwnerV1:
    """独立 observer 的恢复授权；只保存固定身份、网络计划和可派生 runtime。"""

    observer_ref: str
    outbox_ref: str
    operation_ref: str
    attempt_count: int
    launcher_invocation_ref: str
    host_boot_id: str
    owner_pid: int
    owner_starttime_ticks: int
    action_code: str
    observer_uid: int
    observer_gid: int
    producer_container_id: str
    producer_image_reference: str
    producer_labels: Mapping[str, str]
    observer_image_reference: str
    observer_labels: Mapping[str, str]
    network_addresses: tuple[tuple[str, str], ...]
    application_owner: InitVar[tuple[int, int] | None] = None
    service_endpoints: InitVar[KnowledgeServiceEndpointsV1 | None] = None

    def __post_init__(
        self, application_owner: tuple[int, int] | None, service_endpoints: KnowledgeServiceEndpointsV1 | None,
    ) -> None:
        """核对恢复账户和网络；已安装实例必须绑定自身完整计划。"""
        try:
            producer_labels = _producer_labels_from_recovery_record_v1(self.producer_labels)
            observer_labels = _validate_authoritative_observer_labels_v1(
                self.observer_labels,
                observer_ref=self.observer_ref,
                producer_labels=producer_labels,
            )
            task_identity = _task_identity_from_record_v1(producer_labels)
            (
                DockerNetworkPlanV1.none_v1()
                if task_identity.task_code == OutboxTaskTypeV1.DELETION.value and not self.network_addresses
                else DockerNetworkPlanV1.static_addresses_v1(self.network_addresses)
            )
        except (TypeError, ValueError):
            raise ValueError("authoritative observer owner") from None
        if (
            _AUTHORITATIVE_OBSERVER_REF_V1.fullmatch(self.observer_ref) is None
            or task_identity.outbox_ref != self.outbox_ref
            or task_identity.operation_ref != self.operation_ref
            or task_identity.attempt_count != self.attempt_count
            or task_identity.host_boot_id != self.host_boot_id
            or task_identity.task_code
            not in {
                OutboxTaskTypeV1.QDRANT_CONTROL.value,
                OutboxTaskTypeV1.DELETION.value,
                OutboxTaskTypeV1.ACCESS_CHANGE_PUBLISH.value,
            }
            or producer_labels.get("launcher_invocation_ref") != self.launcher_invocation_ref
            or not _is_uuidv7_v1(self.outbox_ref)
            or not _is_uuidv7_v1(self.operation_ref)
            or not _is_uuidv7_v1(self.launcher_invocation_ref)
            or not _is_canonical_uuid_v1(self.host_boot_id)
            or type(self.owner_pid) is not int
            or not 1 < self.owner_pid <= (1 << 31) - 1
            or type(self.owner_starttime_ticks) is not int
            or self.owner_starttime_ticks <= 0
            or (
                # 普通治理删除没有动作字段；构建收尾保留删除合同中的来源动作。
                self.action_code not in {"", "delete_target"}
                if task_identity.task_code == OutboxTaskTypeV1.DELETION.value
                else self.action_code != ""
                if task_identity.task_code == OutboxTaskTypeV1.ACCESS_CHANGE_PUBLISH.value
                else self.action_code not in _AUTHORITATIVE_OBSERVER_ACTIONS_V1
            )
            or type(self.observer_uid) is not int
            or not 0 <= self.observer_uid <= (1 << 31) - 1
            or type(self.observer_gid) is not int
            or not 0 <= self.observer_gid <= (1 << 31) - 1
            or not is_full_docker_container_id_v1(self.producer_container_id)
            or any(
                not isinstance(image, str) or _SHA256.fullmatch(image.rpartition("@")[2]) is None
                for image in (self.producer_image_reference, self.observer_image_reference)
            )
            or type(self.network_addresses) is not tuple
            or (
                not _valid_deletion_observer_network_v1(
                    self.observer_uid,
                    self.observer_gid,
                    self.network_addresses,
                    application_owner=application_owner, service_endpoints=service_endpoints,
                )
                if task_identity.task_code == OutboxTaskTypeV1.DELETION.value
                else not self.network_addresses
            )
        ):
            raise ValueError("authoritative observer owner")
        object.__setattr__(self, "producer_labels", producer_labels)
        object.__setattr__(self, "observer_labels", observer_labels)

    @property
    def canonical_bytes(self) -> bytes:
        """输出不含 Secret/自由路径的规范 owner JSON。"""

        body = {
            "schema_version": 1,
            # 保留既有恢复账本的线格式标识；实际任务、UID 和能力仍逐项绑定冻结配置。
            "owner_kind": "qdrant_authoritative_observer",
            "observer_ref": self.observer_ref,
            "outbox_ref": self.outbox_ref,
            "operation_ref": self.operation_ref,
            "attempt_count": self.attempt_count,
            "launcher_invocation_ref": self.launcher_invocation_ref,
            "host_boot_id": self.host_boot_id,
            "owner_pid": self.owner_pid,
            "owner_starttime_ticks": str(self.owner_starttime_ticks),
            "action_code": self.action_code,
            "observer_uid": self.observer_uid,
            "observer_gid": self.observer_gid,
            "producer_container_id": self.producer_container_id,
            "producer_image_reference": self.producer_image_reference,
            "producer_labels": dict(self.producer_labels),
            "observer_image_reference": self.observer_image_reference,
            "observer_labels": dict(self.observer_labels),
            "network_addresses": [
                {"network_name": name, "ipv4_address": address} for name, address in self.network_addresses
            ],
        }
        if set(body) != _AUTHORITATIVE_OBSERVER_OWNER_FIELDS_V1:
            raise RuntimeError("authoritative observer owner fields")
        return canonical_json_bytes_v1(body)


@dataclass(frozen=True, slots=True)
class TaskDiagnosticOwnerV1:
    """当前只读诊断的恢复授权，不保存或代造原 producer 的容器与运行锚点。"""

    observer_ref: str
    outbox_ref: str
    operation_ref: str
    attempt_count: int
    launcher_invocation_ref: str
    host_boot_id: str
    owner_pid: int
    owner_starttime_ticks: int
    observer_image_reference: str
    observer_labels: Mapping[str, str]
    network_addresses: tuple[tuple[str, str], ...]
    observer_uid: int
    observer_gid: int

    def __post_init__(self) -> None:
        """核对同一实际诊断的固定标签，以及从已验证任务配置保存的账户和网络。"""
        labels = dict(self.observer_labels)
        fixed = {
            "outbox_ref": self.outbox_ref,
            "operation_ref": self.operation_ref,
            "attempt_count": str(self.attempt_count),
            "launcher_invocation_ref": self.launcher_invocation_ref,
            "host_boot_id": self.host_boot_id,
            "task_code": "kb-task-diagnostic",
            "original_task_code": labels.get("original_task_code"),
            _AUTHORITATIVE_OBSERVER_LABEL_KEY_V1: self.observer_ref,
        }
        digests = {
            "candidate_lock_digest",
            "version_manifest_digest",
            "producer_artifact_digest",
            "producer_profile_digest",
            "diagnostic_request_digest",
        }
        if (
            not all(
                _is_uuidv7_v1(value) for value in (self.outbox_ref, self.operation_ref, self.launcher_invocation_ref)
            )
            or not _is_canonical_uuid_v1(self.host_boot_id)
            or _AUTHORITATIVE_OBSERVER_REF_V1.fullmatch(self.observer_ref) is None
            or type(self.attempt_count) is not int
            or not 1 <= self.attempt_count <= (1 << 32) - 1
            or type(self.owner_pid) is not int
            or not 1 < self.owner_pid <= (1 << 31) - 1
            or type(self.owner_starttime_ticks) is not int
            or self.owner_starttime_ticks <= 0
            or not 0 < self.observer_uid <= (1 << 32) - 1
            or not 0 < self.observer_gid <= (1 << 32) - 1
            or type(self.observer_uid) is not int
            or type(self.observer_gid) is not int
            or set(labels) != set(fixed) | digests
            or any(labels[key] != value for key, value in fixed.items())
            or any(not isinstance(labels[key], str) or _SHA256.fullmatch(labels[key]) is None for key in digests)
            or _SHA256.fullmatch(self.observer_image_reference.rpartition("@")[2]) is None
            or labels.get("original_task_code") not in {item.value for item in TASK_DIAGNOSTIC_TYPES_V1}
            or len(self.network_addresses) != 1
            or any(
                _SAFE_ID.fullmatch(name) is None or str(IPv4Address(address)) != address
                for name, address in self.network_addresses
            )
        ):
            raise ValueError("access diagnostic owner")
        object.__setattr__(self, "observer_labels", MappingProxyType(labels))

    @property
    def canonical_bytes(self) -> bytes:
        """将诊断身份、观察器标签和网络地址编码为闭集规范 JSON。"""
        return canonical_json_bytes_v1(
            {
                "schema_version": 1,
                "owner_kind": "task_diagnostic",
                "observer_ref": self.observer_ref,
                "outbox_ref": self.outbox_ref,
                "operation_ref": self.operation_ref,
                "attempt_count": self.attempt_count,
                "launcher_invocation_ref": self.launcher_invocation_ref,
                "host_boot_id": self.host_boot_id,
                "owner_pid": self.owner_pid,
                "owner_starttime_ticks": str(self.owner_starttime_ticks),
                "observer_image_reference": self.observer_image_reference,
                "observer_labels": dict(self.observer_labels),
                "network_addresses": [
                    {"network_name": name, "ipv4_address": address} for name, address in self.network_addresses
                ],
                "observer_uid": self.observer_uid,
                "observer_gid": self.observer_gid,
            }
        )


@dataclass(frozen=True, slots=True)
class EngineTaskIdentityV1:
    """保存恢复和观察必需的服务器身份，不伪造已删除的业务输入。"""

    outbox_ref: str
    operation_ref: str
    attempt_count: int
    task_code: str
    candidate_lock_digest: str
    version_manifest_digest: str
    database_claimed_at: datetime
    host_boot_id: str
    preclaim_boottime_ns: int
    profile_deadline_boottime_ns: int
    input_digest: str

    def __post_init__(self) -> None:
        """验证恢复记录可以独立绑定原领取身份。"""

        if (
            not _is_uuidv7_v1(self.outbox_ref)
            or not _is_uuidv7_v1(self.operation_ref)
            or type(self.attempt_count) is not int
            or not 0 < self.attempt_count <= (1 << 32) - 1
            or _SAFE_ID.fullmatch(self.task_code) is None
            or _SHA256.fullmatch(self.candidate_lock_digest) is None
            or _SHA256.fullmatch(self.version_manifest_digest) is None
            or _SHA256.fullmatch(self.input_digest) is None
            or not _is_canonical_uuid_v1(self.host_boot_id)
        ):
            raise ValueError("engine task identity")
        _require_utc_v1(self.database_claimed_at)
        preclaim = _require_uint64_v1(self.preclaim_boottime_ns)
        deadline = _require_uint64_v1(self.profile_deadline_boottime_ns)
        if deadline <= preclaim:
            raise ValueError("engine task deadline")

    @classmethod
    def from_task_input(cls, task_input: OneShotTaskInputV1) -> EngineTaskIdentityV1:
        """从 broker 已验证的规范输入抽取恢复身份。"""

        return cls(
            outbox_ref=task_input.outbox_ref,
            operation_ref=task_input.operation_ref,
            attempt_count=task_input.attempt_count,
            task_code=task_input.task_code,
            candidate_lock_digest=task_input.candidate_lock_digest,
            version_manifest_digest=task_input.version_manifest_digest,
            database_claimed_at=task_input.database_claimed_at,
            host_boot_id=task_input.host_boot_id,
            preclaim_boottime_ns=task_input.preclaim_boottime_ns,
            profile_deadline_boottime_ns=task_input.profile_deadline_boottime_ns,
            input_digest=task_input.input_digest,
        )


def _valid_deletion_observer_network_v1(
    uid: int,
    gid: int,
    addresses: tuple[tuple[str, str], ...],
    *,
    application_owner: tuple[int, int] | None = None,
    service_endpoints: KnowledgeServiceEndpointsV1 | None = None,
) -> bool:
    """核对恢复观察器的无网账户或 PostgreSQL 固定网络身份。

    root、知识运行账户及当前 application_owner 均须无网络地址；PostgreSQL 观察仅接受
    固定 kbctl 服务身份与端点计划中的单一地址。
    """
    if (uid, gid) in {(0, 0), (RUNTIME_UID, RUNTIME_GID)} or (uid > 0 and gid > 0 and (uid, gid) == application_owner):
        return addresses == ()
    if (uid, gid) != (KNOWLEDGE_KBCTL_UID_V1, KNOWLEDGE_SERVICE_GID_V1) or len(addresses) != 1:
        return False
    try:
        resolve_knowledge_service_endpoints_from_postgres_deletion_network_v1(
            network=addresses[0][0],
            address=addresses[0][1], expected=service_endpoints,
        )
    except ValueError:
        return False
    return True


def _task_identity_from_record_v1(record: Mapping[str, object]) -> EngineTaskIdentityV1:
    """从 root 记录或服务器 labels 严格重建原领取身份。"""

    return EngineTaskIdentityV1(
        outbox_ref=_record_text_v1(record, "outbox_ref"),
        operation_ref=_record_text_v1(record, "operation_ref"),
        attempt_count=_decimal_uint32_v1(record.get("attempt_count")),
        task_code=_record_text_v1(record, "task_code"),
        candidate_lock_digest=_record_text_v1(record, "candidate_lock_digest"),
        version_manifest_digest=_record_text_v1(record, "version_manifest_digest"),
        database_claimed_at=_parse_utc_v1(_record_text_v1(record, "database_claimed_at")),
        host_boot_id=_record_text_v1(record, "host_boot_id"),
        preclaim_boottime_ns=_decimal_uint64_v1(record.get("preclaim_boottime_ns")),
        profile_deadline_boottime_ns=_decimal_uint64_v1(record.get("profile_deadline_boottime_ns")),
        input_digest=_record_text_v1(record, "input_digest"),
    )


def _producer_labels_from_recovery_record_v1(record: Mapping[str, object]) -> Mapping[str, str]:
    """从 producer owner 只抽取冻结十五项 labels，并拒绝缺值或控制字符。"""

    labels: dict[str, str] = {}
    for key in ONE_SHOT_SERVER_LABEL_FIELDS_V1:
        value = record.get(key)
        if key == "attempt_count" and type(value) is int:
            value = str(value)
        if not isinstance(value, str) or not value or any(ord(character) < 0x20 for character in value):
            raise ValueError("producer recovery labels")
        labels[key] = value
    if set(labels) != ONE_SHOT_SERVER_LABEL_FIELDS_V1:
        raise ValueError("producer recovery labels")
    return MappingProxyType(labels)


def _recovery_identifier_tuple_v1(record: Mapping[str, object], field_name: str) -> tuple[str, ...]:
    """解析账本中的固定标识闭集；保持登记顺序且拒绝重复。"""

    raw = record.get(field_name)
    if (
        not isinstance(raw, list)
        or any(not isinstance(item, str) or _SAFE_ID.fullmatch(item) is None for item in raw)
        or len(raw) != len(set(raw))
    ):
        raise ValueError("recovery identifier list")
    return tuple(raw)


def _parse_container_id_sidecar_v1(payload: bytes) -> str:
    """解析原子 sidecar 中唯一的换行结尾完整 Docker ID。"""

    try:
        decoded = payload.decode("ascii")
    except UnicodeDecodeError:
        raise ValueError("container id sidecar") from None
    if not decoded.endswith("\n") or decoded.count("\n") != 1:
        raise ValueError("container id sidecar")
    container_id = decoded.removesuffix("\n")
    if not is_full_docker_container_id_v1(container_id):
        raise ValueError("container id sidecar")
    return container_id


def _validate_authoritative_observer_labels_v1(
    value: Mapping[str, object],
    *,
    observer_ref: str,
    producer_labels: Mapping[str, str],
) -> Mapping[str, str]:
    """验证 observer 仅比 producer 多一个类型化项目命名空间 discriminator。"""

    expected_fields = ONE_SHOT_SERVER_LABEL_FIELDS_V1 | frozenset({_AUTHORITATIVE_OBSERVER_LABEL_KEY_V1})
    if not isinstance(value, Mapping) or set(value) != expected_fields:
        raise ValueError("authoritative observer labels")
    labels: dict[str, str] = {}
    for key in expected_fields:
        item = value.get(key)
        if not isinstance(item, str) or not item or any(ord(character) < 0x20 for character in item):
            raise ValueError("authoritative observer labels")
        labels[key] = item
    if labels[_AUTHORITATIVE_OBSERVER_LABEL_KEY_V1] != observer_ref or {
        key: labels[key] for key in ONE_SHOT_SERVER_LABEL_FIELDS_V1
    } != dict(producer_labels):
        raise ValueError("authoritative observer labels")
    return MappingProxyType(labels)


def _parse_authoritative_observer_owner_v1(
    payload: bytes,
    *,
    application_owner: tuple[int, int] | None = None,
    service_endpoints: KnowledgeServiceEndpointsV1 | None = None,
) -> AuthoritativeObserverOwnerV1 | TaskDiagnosticOwnerV1:
    """严格解析 observer owner；拒绝字段漂移、非规范 JSON 和自由路径。"""

    document = json.loads(payload)
    if isinstance(document, Mapping) and document.get("owner_kind") == "task_diagnostic":
        raw_networks = document.get("network_addresses")
        labels = document.get("observer_labels")
        if not isinstance(raw_networks, list) or not isinstance(labels, Mapping):
            raise ValueError("access diagnostic owner")
        diagnostic_networks: list[tuple[str, str]] = []
        for row in raw_networks:
            if not isinstance(row, Mapping) or set(row) != {"network_name", "ipv4_address"}:
                raise ValueError("access diagnostic network")
            diagnostic_networks.append((_record_text_v1(row, "network_name"), _record_text_v1(row, "ipv4_address")))
        diagnostic = TaskDiagnosticOwnerV1(
            observer_ref=_record_text_v1(document, "observer_ref"),
            outbox_ref=_record_text_v1(document, "outbox_ref"),
            operation_ref=_record_text_v1(document, "operation_ref"),
            attempt_count=_decimal_uint32_v1(document.get("attempt_count")),
            launcher_invocation_ref=_record_text_v1(document, "launcher_invocation_ref"),
            host_boot_id=_record_text_v1(document, "host_boot_id"),
            owner_pid=_decimal_uint32_v1(document.get("owner_pid")),
            owner_starttime_ticks=_decimal_uint64_v1(document.get("owner_starttime_ticks")),
            observer_image_reference=_record_text_v1(document, "observer_image_reference"),
            observer_labels=labels,
            network_addresses=tuple(diagnostic_networks),
            observer_uid=_decimal_uint_v1(document.get("observer_uid"), maximum=(1 << 31) - 1),
            observer_gid=_decimal_uint_v1(document.get("observer_gid"), maximum=(1 << 31) - 1),
        )
        if diagnostic.canonical_bytes != payload:
            raise ValueError("access diagnostic owner fields or canonical bytes")
        return diagnostic
    if (
        not isinstance(document, Mapping)
        or set(document) != _AUTHORITATIVE_OBSERVER_OWNER_FIELDS_V1
        or type(document.get("schema_version")) is not int
        or document.get("schema_version") != 1
        or document.get("owner_kind") != "qdrant_authoritative_observer"
        or canonical_json_bytes_v1(document) != payload
    ):
        raise ValueError("authoritative observer owner")
    producer_labels = document.get("producer_labels")
    observer_labels = document.get("observer_labels")
    raw_networks = document.get("network_addresses")
    if (
        not isinstance(producer_labels, Mapping)
        or not isinstance(observer_labels, Mapping)
        or not isinstance(raw_networks, list)
    ):
        raise ValueError("authoritative observer owner")
    networks: list[tuple[str, str]] = []
    for row in raw_networks:
        if not isinstance(row, Mapping) or set(row) != {"network_name", "ipv4_address"}:
            raise ValueError("authoritative observer owner")
        name = row.get("network_name")
        address = row.get("ipv4_address")
        if not isinstance(name, str) or not isinstance(address, str):
            raise ValueError("authoritative observer owner")
        networks.append((name, address))
    return AuthoritativeObserverOwnerV1(
        observer_ref=_record_text_v1(document, "observer_ref"),
        outbox_ref=_record_text_v1(document, "outbox_ref"),
        operation_ref=_record_text_v1(document, "operation_ref"),
        attempt_count=_decimal_uint32_v1(document.get("attempt_count")),
        launcher_invocation_ref=_record_text_v1(document, "launcher_invocation_ref"),
        host_boot_id=_record_text_v1(document, "host_boot_id"),
        owner_pid=_decimal_uint32_v1(document.get("owner_pid")),
        owner_starttime_ticks=_decimal_uint64_v1(document.get("owner_starttime_ticks")),
        action_code=_record_text_v1(document, "action_code", allow_empty=True),
        observer_uid=_decimal_uint_v1(document.get("observer_uid"), maximum=(1 << 31) - 1),
        observer_gid=_decimal_uint_v1(document.get("observer_gid"), maximum=(1 << 31) - 1),
        producer_container_id=_record_text_v1(document, "producer_container_id"),
        producer_image_reference=_record_text_v1(document, "producer_image_reference"),
        producer_labels=producer_labels,
        observer_image_reference=_record_text_v1(document, "observer_image_reference"),
        observer_labels=observer_labels,
        network_addresses=tuple(networks),
        application_owner=application_owner, service_endpoints=service_endpoints,
    )


def _parse_direct_recovery_record_v1(payload: bytes) -> DirectRecoveryRecordV1:
    """严格解析 create 前账本；非规范 JSON、增减字段和自由路径均拒绝。"""

    document = json.loads(payload)
    if not isinstance(document, Mapping) or set(document) != _DIRECT_RECOVERY_RECORD_FIELDS_V1:
        raise ValueError("direct recovery record fields")
    if (type(document.get("schema_version")) is not int or document.get("schema_version") != 1
            or canonical_json_bytes_v1(document) != payload):
        raise ValueError("direct recovery record encoding")
    raw_labels = document.get("server_labels")
    raw_runtime_names = document.get("runtime_file_names")
    if (
        not isinstance(raw_labels, Mapping)
        or any(not isinstance(key, str) or not isinstance(value, str) for key, value in raw_labels.items())
        or not isinstance(raw_runtime_names, list)
        or any(not isinstance(item, str) for item in raw_runtime_names)
    ):
        raise ValueError("direct recovery record values")
    return DirectRecoveryRecordV1(
        operation_ref=_record_text_v1(document, "operation_ref"),
        launcher_invocation_ref=_record_text_v1(document, "launcher_invocation_ref"),
        host_boot_id=_record_text_v1(document, "host_boot_id"),
        owner_pid=_decimal_uint32_v1(document.get("owner_pid")),
        owner_starttime_ticks=_decimal_uint64_v1(document.get("owner_starttime_ticks")),
        image_reference=_record_text_v1(document, "image_reference"),
        operation_kind=ImportBuildOperationKindV1(_record_text_v1(document, "operation_kind")),
        server_labels={
            key: value for key, value in raw_labels.items() if isinstance(key, str) and isinstance(value, str)
        },
        runtime_file_names=tuple(item for item in raw_runtime_names if isinstance(item, str)),
    )


def _direct_recovery_import_identity_v1(record: DirectRecoveryRecordV1) -> ImportOperationIdentityV1:
    """从已验真的 direct 账本重建 broker operation 的唯一领域身份。"""

    if record.operation_kind is not ImportBuildOperationKindV1.IMPORT_PACKAGE_PROCESSING:
        raise ValueError("direct recovery operation kind")
    return ImportOperationIdentityV1(
        operation_ref=record.operation_ref,
        parent_started_boottime_ns=_decimal_uint64_v1(record.server_labels.get("preclaim_boottime_ns")),
        parent_deadline_boottime_ns=_decimal_uint64_v1(record.server_labels.get("operation_deadline_boottime_ns")),
    )


def _validate_direct_server_labels_v1(value: Mapping[str, object]) -> Mapping[str, str]:
    """验证 direct 容器全部冻结 labels 的字段、格式和单调时间关系。"""

    if not isinstance(value, Mapping) or set(value) != DIRECT_ONE_SHOT_SERVER_LABEL_FIELDS_V1:
        raise ValueError("direct labels")
    labels: dict[str, str] = {}
    for key in DIRECT_ONE_SHOT_SERVER_LABEL_FIELDS_V1:
        item = value.get(key)
        if not isinstance(item, str) or not item or any(ord(character) < 0x20 for character in item):
            raise ValueError("direct labels")
        labels[key] = item
    if (
        labels["task_code"] != OneShotDirectTaskTypeV1.IMPORT_BUILD_WORKER.value
        or not _is_uuidv7_v1(labels["operation_ref"])
        or not _is_uuidv7_v1(labels["launcher_invocation_ref"])
        or not _is_canonical_uuid_v1(labels["host_boot_id"])
        or any(
            _SHA256.fullmatch(labels[field_name]) is None
            for field_name in (
                "candidate_lock_digest",
                "version_manifest_digest",
                "input_digest",
                "producer_artifact_digest",
                "producer_profile_digest",
            )
        )
    ):
        raise ValueError("direct labels")
    preclaim = _decimal_uint64_v1(labels["preclaim_boottime_ns"])
    profile_deadline = _decimal_uint64_v1(labels["profile_deadline_boottime_ns"])
    operation_deadline = _decimal_uint64_v1(labels["operation_deadline_boottime_ns"])
    if profile_deadline <= preclaim or operation_deadline <= preclaim:
        raise ValueError("direct labels")
    return MappingProxyType(labels)


def _record_text_v1(record: Mapping[str, object], field_name: str, *, allow_empty: bool = False) -> str:
    """读取无控制字符的恢复字段；仅明确允许的可选动作接受空字符串。"""

    value = record.get(field_name)
    if (
        not isinstance(value, str)
        or (not value and not allow_empty)
        or any(ord(character) < 0x20 for character in value)
    ):
        raise ValueError(field_name)
    return value


def _decimal_uint32_v1(value: object) -> int:
    """读取记录整数或 labels 规范十进制 uint32。"""

    parsed = _decimal_uint_v1(value, maximum=(1 << 32) - 1)
    if parsed == 0:
        raise ValueError("uint32")
    return parsed


def _decimal_uint64_v1(value: object) -> int:
    """读取记录整数或 labels 规范十进制 uint64。"""

    return _decimal_uint_v1(value, maximum=(1 << 64) - 1)


def _decimal_uint_v1(value: object, *, maximum: int) -> int:
    """禁止 bool、符号和前导零形成多义数字身份。"""

    if type(value) is int:
        parsed = value
    elif isinstance(value, str) and value.isascii() and value.isdecimal():
        parsed = int(value)
        if str(parsed) != value:
            raise ValueError("decimal uint")
    else:
        raise ValueError("decimal uint")
    if not 0 <= parsed <= maximum:
        raise ValueError("decimal uint")
    return parsed


def _strict_int_v1(value: object, field_name: str, *, allow_zero: bool = False) -> int:
    """读取严格整数；只有已选定本地清理身份的调用点可以显式接纳 UID/GID 0。"""

    if type(value) is not int or not (0 if allow_zero else 1) <= value <= 86_400:
        raise ValueError(field_name)
    return value


def _parse_utc_v1(value: str) -> datetime:
    """解析规范 UTC 微秒文本。"""

    if not value.endswith("Z"):
        raise ValueError("UTC")
    return _require_utc_v1(datetime.fromisoformat(value[:-1] + "+00:00"))


def _format_utc_v1(value: datetime) -> str:
    """格式化固定微秒 UTC 文本。"""

    return _require_utc_v1(value).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def _require_utc_v1(value: datetime) -> datetime:
    """要求 aware UTC datetime。"""

    if not isinstance(value, datetime) or value.utcoffset() != UTC.utcoffset(value):
        raise ValueError("UTC datetime")
    return value.astimezone(UTC)


def _is_uuidv7_v1(value: object) -> bool:
    """判断规范 UUIDv7。"""

    try:
        parsed = UUID(str(value))
    except (ValueError, AttributeError):
        return False
    return isinstance(value, str) and parsed.version == 7 and str(parsed) == value


def _is_canonical_uuid_v1(value: object) -> bool:
    """判断小写连字号 UUID。"""

    try:
        parsed = UUID(str(value))
    except (ValueError, AttributeError):
        return False
    return isinstance(value, str) and str(parsed) == value


def _require_uint64_v1(value: object) -> int:
    """读取 uint64。"""

    if type(value) is not int or not 0 <= value <= (1 << 64) - 1:
        raise ValueError("uint64")
    return value


def require_producer_owner_envelope_v1(
    record: Mapping[str, object],
) -> EngineTaskIdentityV1:
    """不依赖 RPC profile，验证 startup 回收所需的完整 owner 闭集。"""

    try:
        secret_ids = _recovery_identifier_tuple_v1(record, "secret_ids")
        produced_secret_ids = _recovery_identifier_tuple_v1(record, "produced_secret_ids")
        action_value = record.get("action_code")
        task_identity = _task_identity_from_record_v1(record)
        image_reference = _record_text_v1(record, "image_reference")
        producer_uid = _strict_int_v1(
            record.get("producer_uid"),
            "producer_uid",
            allow_zero=task_identity.task_code == OutboxTaskTypeV1.DELETION.value,
        )
        producer_gid = _strict_int_v1(
            record.get("producer_gid"),
            "producer_gid",
            allow_zero=task_identity.task_code == OutboxTaskTypeV1.DELETION.value,
        )
        if (
            set(record) != _RECOVERY_RECORD_FIELDS
            or type(record.get("schema_version")) is not int
            or record.get("schema_version") != 1
            or record.get("producer_container_id") is not None
            or record.get("started_boottime_ns") is not None
            or action_value is not None
            and not isinstance(action_value, str)
            or action_value is not None
            and _SAFE_ID.fullmatch(action_value) is None
            or not _is_uuidv7_v1(_record_text_v1(record, "launcher_invocation_ref"))
            or not (0 if task_identity.task_code == OutboxTaskTypeV1.DELETION.value else 1)
            <= producer_uid
            <= (1 << 31) - 1
            or not (0 if task_identity.task_code == OutboxTaskTypeV1.DELETION.value else 1)
            <= producer_gid
            <= (1 << 31) - 1
            or type(record.get("has_request_file")) is not bool
            or type(record.get("has_produced_secret_directory")) is not bool
            or _SHA256.fullmatch(image_reference.rpartition("@")[2]) is None
            or _SHA256.fullmatch(_record_text_v1(record, "producer_artifact_digest")) is None
            or len(set(secret_ids)) != len(secret_ids)
            or len(set(produced_secret_ids)) != len(produced_secret_ids)
            or task_identity.task_code
            not in {
                OutboxTaskTypeV1.QDRANT_CONTROL.value,
                OutboxTaskTypeV1.DELETION.value,
                OutboxTaskTypeV1.ACCESS_CHANGE_PUBLISH.value,
                OutboxTaskTypeV1.RELEASE_EVALUATION.value,
            }
            or record.get("host_boot_id") != task_identity.host_boot_id
            or record.get("outbox_ref") != task_identity.outbox_ref
            or record.get("operation_ref") != task_identity.operation_ref
        ):
            raise ValueError("producer owner identity")
        _producer_labels_from_recovery_record_v1(record)
        return task_identity
    except (KeyError, TypeError, ValueError):
        raise LocalLauncherFailure("broker_reconcile_identity_ambiguous") from None


def producer_recovery_record_bytes_v1(
    task: EngineTaskIdentityV1,
    profile: OneShotProducerProfileV1,
    *,
    image_reference: str,
    producer_uid: int,
    producer_gid: int,
    launcher_invocation_ref: str,
    action_code: str | None,
    secret_ids: tuple[str, ...],
    produced_secret_ids: tuple[str, ...],
    has_produced_secret_directory: bool,
    has_request_file: bool,
) -> bytes:
    """形成 create 前即可发布的不可变 producer owner，不伪造容器或启动时间。"""

    if not _is_uuidv7_v1(launcher_invocation_ref):
        raise LocalLauncherFailure("broker_recovery_record_invalid")
    body = {
        "schema_version": 1,
        "attempt_count": task.attempt_count,
        "candidate_lock_digest": task.candidate_lock_digest,
        "version_manifest_digest": task.version_manifest_digest,
        "input_digest": task.input_digest,
        "launcher_invocation_ref": launcher_invocation_ref,
        "operation_ref": task.operation_ref,
        "outbox_ref": task.outbox_ref,
        "producer_container_id": None,
        "producer_artifact_digest": profile.producer_artifact_digest,
        "producer_profile_digest": profile.producer_profile_digest,
        "image_reference": image_reference,
        "producer_uid": producer_uid,
        "producer_gid": producer_gid,
        "has_request_file": has_request_file,
        "task_code": profile.task_type.value,
        "task_result_profile_id": profile.task_result_profile_id,
        "host_boot_id": task.host_boot_id,
        "database_claimed_at": _format_utc_v1(task.database_claimed_at),
        "preclaim_boottime_ns": str(task.preclaim_boottime_ns),
        "started_boottime_ns": None,
        "profile_deadline_boottime_ns": str(task.profile_deadline_boottime_ns),
        "action_code": action_code,
        "secret_ids": list(secret_ids),
        "produced_secret_ids": list(produced_secret_ids),
        "has_produced_secret_directory": has_produced_secret_directory,
    }
    if set(body) != _RECOVERY_RECORD_FIELDS:
        raise LocalLauncherFailure("broker_recovery_record_invalid")
    return canonical_json_bytes_v1(body)


def parse_adopted_cleanup_v1(raw: bytes, *, outbox_ref: str) -> AdoptedCleanupV1:
    """严格读原清理收据；与磁盘 owner/sidecar 的重绑仍由引擎负责。"""
    document = json.loads(raw)
    if (
        not isinstance(document, Mapping)
        or set(document)
        != {
            "schema_version",
            "task_input",
            "producer_context",
            "producer_record",
            "container_id",
        }
        or type(document["schema_version"]) is not int
        or document["schema_version"] != 1
        or canonical_json_bytes_v1(document) != raw
    ):
        raise ValueError("cleanup envelope")
    original = parse_one_shot_task_input_v1(canonical_json_bytes_v1(document["task_input"]))
    context, record = document["producer_context"], document["producer_record"]
    container_id = document["container_id"]
    if not isinstance(context, Mapping) or not isinstance(record, Mapping):
        raise ValueError("cleanup context")
    identity = require_producer_owner_envelope_v1(record)
    if (
        original.outbox_ref != outbox_ref
        or EngineTaskIdentityV1.from_task_input(original) != identity
        or not isinstance(container_id, str)
        or not is_full_docker_container_id_v1(container_id)
        or any(
            context.get(key) != record.get(key)
            for key in ("producer_artifact_digest", "producer_profile_digest", "task_result_profile_id")
        )
    ):
        raise ValueError("cleanup identity")
    receipt = AdoptedCleanupV1(original, context, record, container_id)
    if receipt.canonical_bytes != raw:
        raise ValueError("cleanup bytes")
    return receipt
