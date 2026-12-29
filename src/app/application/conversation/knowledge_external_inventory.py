"""应用维护消费的宿主运行实例与外部日志观察；仅形状验证，不赋予停止容器或读取文件的权限。"""

from __future__ import annotations

import re
from collections.abc import Mapping
from dataclasses import asdict, dataclass, fields
from datetime import datetime, timedelta
from uuid import UUID

from agent_contracts.foundation.references import is_managed_storage_reference
from agent_contracts.knowledge.primitives import KnowledgeContractError, require_uuidv7_v1
from agent_contracts.observability.retained_streams import MAX_RETAINED_BYTES
from app.application.conversation.knowledge_maintenance import ApplicationKnowledgeDeletionBindingV1

_DIGEST = re.compile(r"sha256:[0-9a-f]{64}")
_FULL_ID = re.compile(r"[0-9a-f]{64}")


@dataclass(frozen=True, slots=True)
class ApplicationRuntimeContainerInventoryV1:
    """同一运行容器的稳定配置与完整 retained logs 观察，不保留日志内容。"""

    service_code: str
    container_id: str
    image_id: str
    configuration_digest: str
    log_content_digest: str
    log_byte_count: int
    log_record_count: int
    state: str
    process_id: int
    log_validation: str

    def __post_init__(self) -> None:
        """拒绝未运行进程、不完整日志、未登记服务或无法证明无正文的观察。"""
        if (self.service_code not in {"backend", "gateway"}
                or not isinstance(self.container_id, str) or _FULL_ID.fullmatch(self.container_id) is None
                or self.state != "running" or type(self.process_id) is not int or self.process_id <= 0
                or self.log_validation != "complete_registered_metadata_only"):
            raise KnowledgeContractError("application_external_container_invalid")
        for value in (self.image_id, self.configuration_digest, self.log_content_digest):
            _require_digest(value)
        if (type(self.log_byte_count) is not int or type(self.log_record_count) is not int
                or not 0 <= self.log_record_count <= self.log_byte_count <= MAX_RETAINED_BYTES
                or (self.log_byte_count == 0) != (self.log_record_count == 0)):
            raise KnowledgeContractError("application_external_log_inventory_invalid")

    @property
    def runtime_identity(self) -> str:
        """完整容器 ID 只标识 Docker 实例，不与原生服务身份混用。"""
        return self.container_id


@dataclass(frozen=True, slots=True)
class ApplicationRuntimeServiceInventoryV1:
    """原生服务的原启动身份、运行状态和完整日志检查，不使用容器字段代替。"""

    service_code: str
    service_unit: str
    invocation_id: str
    configuration_digest: str
    log_content_digest: str
    log_byte_count: int
    log_record_count: int
    state: str
    process_id: int
    log_validation: str

    def __post_init__(self) -> None:
        """仅接受同一启动身份且仍运行的原服务，日志必须经过应用格式校验。"""
        if (self.service_code not in {"backend", "gateway"}
                or not isinstance(self.service_unit, str)
                or re.fullmatch(r"[A-Za-z0-9_.@-]+\.service", self.service_unit) is None
                or not isinstance(self.invocation_id, str)
                or re.fullmatch(r"[0-9a-f]{32}", self.invocation_id) is None
                or self.invocation_id == "0" * 32
                or self.state != "running" or type(self.process_id) is not int or self.process_id <= 0
                or self.log_validation != "complete_registered_metadata_only"):
            raise KnowledgeContractError("application_external_service_invalid")
        for value in (self.configuration_digest, self.log_content_digest):
            _require_digest(value)
        if (type(self.log_byte_count) is not int or type(self.log_record_count) is not int
                or not 0 <= self.log_record_count <= self.log_byte_count <= 9_007_199_254_740_991
                or (self.log_byte_count == 0) != (self.log_record_count == 0)):
            raise KnowledgeContractError("application_external_log_inventory_invalid")

    @property
    def runtime_identity(self) -> str:
        """单元和原启动 ID 共同限定实际运行实例。"""
        return self.service_unit + ":" + self.invocation_id


@dataclass(frozen=True, slots=True)
class ApplicationStagingInventoryV1:
    """原生上传原治理范围的独立回读，同时绑定数据库身份、持久修订和真实关系/WAL证明。"""

    root_device: str
    root_inode: str
    database_identity_digest: str
    governance_operation_ref: str
    scope_digest: str
    relation_rewrite_inventory_digest: str
    physical_inventory_digest: str
    wal_retired_through: str
    cleanup_revision: int
    record_inventory_digest: str
    entry_inventory_digest: str
    remaining_matches: int
    independent_read: bool

    def __post_init__(self) -> None:
        """仅允许真实完成的有界存储检查，不能用缺省字段补成功。"""
        require_uuidv7_v1(self.governance_operation_ref, field_name="governance_operation_ref")
        for value in (self.database_identity_digest, self.scope_digest, self.relation_rewrite_inventory_digest,
                      self.physical_inventory_digest, self.record_inventory_digest, self.entry_inventory_digest):
            _require_digest(value)
        if (any(not isinstance(value, str) or re.fullmatch(r"0|[1-9][0-9]{0,19}", value) is None
                for value in (self.root_device, self.root_inode))
                or type(self.remaining_matches) is not int or self.remaining_matches != 0
                or type(self.cleanup_revision) is not int or self.cleanup_revision < 1
                or self.independent_read is not True
                or not isinstance(self.wal_retired_through, str)
                or re.fullmatch(r"[0-9A-F]{24}", self.wal_retired_through) is None):
            raise KnowledgeContractError("application_staging_inventory_invalid")

    @classmethod
    def from_object(cls, value: object) -> ApplicationStagingInventoryV1:
        """解码安装自有暂存的固定证明，不接受附加路径或自由说明。"""
        if not isinstance(value, Mapping) or set(value) != {field.name for field in fields(cls)}:
            raise KnowledgeContractError("application_staging_inventory_fields_invalid")
        return cls(**dict(value))


@dataclass(frozen=True, slots=True)
class ApplicationExternalDeletionObservationV1:
    """同一次受信宿主观察的原任务、安装、实际卷和运行中的容器或原生服务。"""

    outbox_ref: str
    task_input_digest: str
    obligation_ref: str
    installation_digest: str
    host_boot_id: str
    storage_generation: str
    storage_instance: str
    volume_device: str
    volume_inode: str
    backend: ApplicationRuntimeContainerInventoryV1 | ApplicationRuntimeServiceInventoryV1
    gateway: ApplicationRuntimeContainerInventoryV1 | ApplicationRuntimeServiceInventoryV1
    observed_at: datetime
    staging: ApplicationStagingInventoryV1 | None = None

    def __post_init__(self) -> None:
        """必须是同一次原任务下完整两服务和原卷，不接受重复实例或缺失观测时刻。"""
        for name in ("outbox_ref", "obligation_ref"):
            require_uuidv7_v1(getattr(self, name), field_name=name)
        for value in (self.task_input_digest, self.installation_digest):
            _require_digest(value)
        try:
            boot_id = str(UUID(self.host_boot_id))
        except (ValueError, TypeError, AttributeError):
            raise KnowledgeContractError("application_external_boot_invalid") from None
        if (boot_id != self.host_boot_id
                or not is_managed_storage_reference(self.storage_generation)
                or not is_managed_storage_reference(self.storage_instance)
                or any(not isinstance(value, str) or re.fullmatch(r"0|[1-9][0-9]{0,19}", value) is None
                       for value in (self.volume_device, self.volume_inode))
                or type(self.backend) not in {
                    ApplicationRuntimeContainerInventoryV1, ApplicationRuntimeServiceInventoryV1,
                }
                or type(self.gateway) is not type(self.backend)
                or self.backend.service_code != "backend" or self.gateway.service_code != "gateway"
                or self.backend.runtime_identity == self.gateway.runtime_identity
                or (isinstance(self.backend, ApplicationRuntimeServiceInventoryV1) and self.staging is None)
                or (self.staging is not None and not isinstance(self.staging, ApplicationStagingInventoryV1))
                or not isinstance(self.observed_at, datetime) or self.observed_at.utcoffset() != timedelta(0)):
            raise KnowledgeContractError("application_external_observation_invalid")

    def verify_for(self, binding: ApplicationKnowledgeDeletionBindingV1, *, storage_generation: str,
                   volume_device: int, volume_inode: int, host_boot_id: str, started_at: datetime) -> None:
        """在共享运行租约内重新核对宿主观察的原义务、代次、卷和同 boot 的观察时刻。

        参数:
            binding（ApplicationKnowledgeDeletionBindingV1）表示原已领取且发布生效的治理义务。
            storage_generation（str）表示组合根从原存储状态绑定的代次。
            volume_device（int）表示本次实际核验的状态卷设备号。
            volume_inode（int）表示本次实际核验的状态卷 inode。
            host_boot_id（str）表示本进程从内核实际读取的 boot 标识。
            started_at（datetime）表示实际维护开始的 UTC。
        """
        if (self.obligation_ref != binding.obligation_ref or self.storage_generation != storage_generation
                or (self.staging is not None
                    and self.staging.governance_operation_ref != binding.governance_operation_ref)
                or (self.volume_device, self.volume_inode) != (str(volume_device), str(volume_inode))
                or self.host_boot_id != host_boot_id
                or not (binding.effective_at <= self.observed_at <= started_at
                        < self.observed_at + timedelta(minutes=5))):
            raise KnowledgeContractError("application_external_observation_binding_invalid")

    def stable_inventory(self) -> dict[str, object]:
        """返回用于两进程独立比较的稳定事实；日志持续追加及无关上传不改变清理范围的身份。

        返回:
            dict[str, object]: 原任务、运行配置与范围内无残留的稳定身份，不包含正文或动态观察时间。
        """
        result = {name: value for name, value in asdict(self).items() if name not in {"observed_at", "staging"}}
        for role in ("backend", "gateway"):
            result[role] = {name: value for name, value in asdict(getattr(self, role)).items()
                            if name not in {"log_content_digest", "log_byte_count", "log_record_count"}}
        if self.staging is not None:
            result["staging"] = asdict(self.staging)
        return result

    @classmethod
    def from_object(cls, value: Mapping[str, object]) -> ApplicationExternalDeletionObservationV1:
        """从宿主固定只读文件重建闭集观察，不忽略额外字段或补成功默认值。

        参数:
            value（Mapping[str, object]）表示实际读取且已绑定原任务的宿主 JSON 对象。

        返回:
            ApplicationExternalDeletionObservationV1: 显式两服务、规范时间及完整原任务身份。
        """
        expected = {field.name for field in fields(cls)}
        if set(value) not in (expected, expected - {"staging"}):
            raise KnowledgeContractError("application_external_fields_invalid")
        strings: dict[str, str] = {}
        for name, member in value.items():
            if name not in {"backend", "gateway", "staging"}:
                if not isinstance(member, str):
                    raise KnowledgeContractError("application_external_fields_invalid")
                strings[name] = member
        timestamp = strings["observed_at"]
        if re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}\.[0-9]{6}Z", timestamp) is None:
            raise KnowledgeContractError("application_external_time_invalid")
        return cls(
            strings["outbox_ref"], strings["task_input_digest"], strings["obligation_ref"],
            strings["installation_digest"], strings["host_boot_id"], strings["storage_generation"],
            strings["storage_instance"], strings["volume_device"], strings["volume_inode"],
            _runtime_from_object(value["backend"]), _runtime_from_object(value["gateway"]),
            datetime.fromisoformat(timestamp[:-1] + "+00:00"),
            None if "staging" not in value else ApplicationStagingInventoryV1.from_object(value["staging"]),
        )


def _runtime_from_object(
    value: object,
) -> ApplicationRuntimeContainerInventoryV1 | ApplicationRuntimeServiceInventoryV1:
    """按实际运行形态解码闭集观察，不把服务名、启动 ID 伪装为容器身份。"""
    native = isinstance(value, Mapping) and "service_unit" in value
    inventory_type = ApplicationRuntimeServiceInventoryV1 if native else ApplicationRuntimeContainerInventoryV1
    if not isinstance(value, Mapping) or set(value) != {
        field.name for field in fields(inventory_type)
    }:
        raise KnowledgeContractError("application_external_container_fields_invalid")
    strings: dict[str, str] = {}
    integers: dict[str, int] = {}
    for name, member in value.items():
        if name in {"log_byte_count", "log_record_count", "process_id"}:
            if type(member) is not int:
                raise KnowledgeContractError("application_external_container_fields_invalid")
            integers[name] = member
        else:
            if not isinstance(member, str):
                raise KnowledgeContractError("application_external_container_fields_invalid")
            strings[name] = member
    if native:
        return ApplicationRuntimeServiceInventoryV1(
            strings["service_code"], strings["service_unit"], strings["invocation_id"],
            strings["configuration_digest"], strings["log_content_digest"],
            integers["log_byte_count"], integers["log_record_count"], strings["state"],
            integers["process_id"], strings["log_validation"],
        )
    return ApplicationRuntimeContainerInventoryV1(
        strings["service_code"], strings["container_id"], strings["image_id"], strings["configuration_digest"],
        strings["log_content_digest"], integers["log_byte_count"], integers["log_record_count"], strings["state"],
        integers["process_id"], strings["log_validation"],
    )


def _require_digest(value: object) -> None:
    """只接受带算法前缀的规范 SHA-256，不补默认空摘要。"""
    if not isinstance(value, str) or _DIGEST.fullmatch(value) is None:
        raise KnowledgeContractError("application_external_digest_invalid")
