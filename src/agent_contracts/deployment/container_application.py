"""正式容器应用的维护绑定；部署器登记实例事实，知识生命周期只消费冻结身份。"""

from __future__ import annotations

import hashlib
import re
from collections.abc import Mapping
from dataclasses import asdict, dataclass, fields
from pathlib import PurePosixPath
from typing import ClassVar

from agent_contracts.deployment.layout import DEPLOYMENT_RELEASES_DIRECTORY
from agent_contracts.deployment.storage.generation import (
    StorageGenerationBindingProjection,
    StoragePhase,
    parse_storage_generation_state_bytes,
)
from agent_contracts.foundation.references import is_managed_storage_reference
from agent_contracts.knowledge.primitives import (
    KnowledgeContractError,
    canonical_json_bytes_v1,
    decode_canonical_json_object_v1,
    require_uuidv7_v1,
)

_FULL_ID = re.compile(r"[0-9a-f]{64}")
_DIGEST = re.compile(r"sha256:[0-9a-f]{64}")


def _absolute_path(value: str) -> PurePosixPath:
    path = PurePosixPath(value)
    if (not path.is_absolute() or value == "/" or value.startswith("//") or str(path) != value
            or ".." in path.parts or "\\" in value or any(ord(char) < 32 or ord(char) == 127 for char in value)):
        raise KnowledgeContractError("application_runtime_path_invalid")
    return path


def application_container_configuration_digest_v1(row: Mapping[str, object]) -> str:
    """摘要覆盖完整容器配置与挂载，排除正常变化的运行状态及挂载输出顺序。"""
    mounts = row.get("Mounts")
    if not isinstance(mounts, list) or any(
        not isinstance(item, Mapping) or not isinstance(item.get("Destination"), str) for item in mounts
    ):
        raise KnowledgeContractError("application_container_mounts_invalid")
    targets = [item["Destination"] for item in mounts]
    if len(targets) != len(set(targets)):
        raise KnowledgeContractError("application_container_mounts_invalid")
    immutable = {key: row[key] for key in ("Id", "Created", "Image", "Config", "HostConfig")}
    immutable["Mounts"] = sorted(mounts, key=lambda item: item["Destination"])
    return "sha256:" + hashlib.sha256(canonical_json_bytes_v1(immutable)).hexdigest()


@dataclass(frozen=True, slots=True)
class ContainerApplicationRuntimeBindingV4:
    """同一知识实例唯一拥有的部署根、数据根、release 及两项实际容器配置。"""

    SCHEMA_VERSION: ClassVar[int] = 4

    deployment_run_ref: str
    deployment_root: str
    application_root: str
    release_root: str
    compose_project: str
    backend_container_id: str
    backend_image_reference: str
    backend_image_id: str
    gateway_container_id: str
    storage_state_digest: str
    backend_configuration_digest: str
    gateway_configuration_digest: str
    state_root: str
    control_helper: str
    control_helper_digest: str
    maintenance_configuration_digest: str

    def __post_init__(self) -> None:
        """只接受规范根、完整 ID 和配置摘要；镜像名称必须同时绑定实际不可变镜像 ID。"""
        require_uuidv7_v1(self.deployment_run_ref, field_name="deployment_run_ref")
        for value in (self.deployment_root, self.application_root, self.release_root,
                      self.state_root, self.control_helper):
            if not isinstance(value, str):
                raise KnowledgeContractError("application_runtime_path_invalid")
            _absolute_path(value)
        if (PurePosixPath(self.release_root).parent
                != PurePosixPath(self.deployment_root) / DEPLOYMENT_RELEASES_DIRECTORY
                or not isinstance(self.compose_project, str)
                or re.fullmatch(r"[a-z0-9][a-z0-9_-]{0,127}", self.compose_project) is None
                or any(not isinstance(value, str) or _FULL_ID.fullmatch(value) is None
                       for value in (self.backend_container_id, self.gateway_container_id))
                or self.backend_container_id == self.gateway_container_id
                or not isinstance(self.backend_image_reference, str)
                or re.fullmatch(r"[a-z0-9][a-z0-9._:/@-]{0,511}", self.backend_image_reference) is None
                or any(not isinstance(value, str) or _DIGEST.fullmatch(value) is None for value in (
                    self.backend_image_id, self.storage_state_digest,
                    self.backend_configuration_digest, self.gateway_configuration_digest,
                ))):
            raise KnowledgeContractError("application_runtime_binding_invalid")
        if (not PurePosixPath(self.state_root).is_relative_to(PurePosixPath(self.application_root))
                or not PurePosixPath(self.control_helper).is_relative_to(PurePosixPath(self.application_root))
                or any(_DIGEST.fullmatch(value) is None for value in (
                    self.control_helper_digest, self.maintenance_configuration_digest,
                ))):
            raise KnowledgeContractError("application_postgres_maintenance_binding_invalid")

    @classmethod
    def require_candidate_contract(cls, candidate: object) -> None:
        """知识制品与 PG 维护源码须声明同一容器绑定版本，不能仅凭文件存在获得发布资格。"""
        declaration = candidate
        for key in ("fixed_policies", "deployment", "environment_paths", "isolated_test",
                    "application_runtime_binding"):
            if not isinstance(declaration, Mapping):
                raise KnowledgeContractError("application_runtime_contract_invalid")
            declaration = declaration.get(key)
        if (not isinstance(declaration, Mapping) or declaration.get("runtime_kind") != "compose"
                or type(declaration.get("schema_version")) is not int
                or declaration["schema_version"] != cls.SCHEMA_VERSION):
            raise KnowledgeContractError("application_runtime_contract_invalid")

    @classmethod
    def from_bytes(cls, raw: bytes) -> ContainerApplicationRuntimeBindingV4:
        """按当前字段闭集解析容器绑定，实例身份由记录中的路径、ID 和摘要共同确定。"""
        value = decode_canonical_json_object_v1(raw, field_name="application runtime binding")
        names = {field.name for field in fields(cls)}
        if (set(value) != names | {"schema_version", "runtime_kind"}
                or type(value["schema_version"]) is not int or value["schema_version"] != cls.SCHEMA_VERSION
                or value["runtime_kind"] != "compose"):
            raise KnowledgeContractError("application_runtime_binding_fields_invalid")
        text_fields: dict[str, str] = {}
        for name in names:
            member = value[name]
            if not isinstance(member, str):
                raise KnowledgeContractError("application_runtime_binding_fields_invalid")
            text_fields[name] = member
        return cls(**text_fields)

    def to_object(self) -> Mapping[str, object]:
        """输出与发布器一致的规范字段，供任务恢复上下文保留原身份。"""
        return {"schema_version": self.SCHEMA_VERSION, "runtime_kind": "compose", **asdict(self)}

    def canonical_bytes(self) -> bytes:
        """返回持久记录和恢复上下文共同使用的规范字节。"""
        return canonical_json_bytes_v1(self.to_object())

    def require_storage_state(self, raw: bytes) -> StorageGenerationBindingProjection:
        """核对发布时的存储状态摘要，只接受同一生产实例的活动 PostgreSQL 代次。"""
        if "sha256:" + hashlib.sha256(raw).hexdigest() != self.storage_state_digest:
            raise KnowledgeContractError("application_storage_state_digest_mismatch")
        state = parse_storage_generation_state_bytes(raw)
        if (state.phase is not StoragePhase.ACTIVE or state.active is None
                or state.prepared is not None or state.active.deployment_kind != "production"):
            raise KnowledgeContractError("application_storage_state_not_current_active")
        return state.active


@dataclass(frozen=True, slots=True)
class WorkbenchContainerBindingV1:
    """工作台发布器把两个 Compose 服务及其独有的活动数据库和上传目录绑定到同一 run。"""

    deployment_run_ref: str
    application_root: str
    compose_project: str
    backend_service: str
    gateway_service: str
    gateway_config_target: str
    gateway_server: str
    gateway_upstream: str
    backend_container_id: str
    gateway_container_id: str
    backend_image_id: str
    backend_image_reference: str
    backend_configuration_digest: str
    gateway_configuration_digest: str
    storage_state_digest: str
    storage_instance: str
    storage_generation: str
    database_id: str
    generation_state_file: str
    state_root: str
    upload_root: str
    operation_lock_path: str
    maintenance_configuration_digest: str

    def __post_init__(self) -> None:
        require_uuidv7_v1(self.deployment_run_ref, field_name="deployment_run_ref")
        root = _absolute_path(self.application_root)
        _absolute_path(self.gateway_config_target)
        state, uploads, lock, generation = map(_absolute_path, (
            self.state_root, self.upload_root, self.operation_lock_path, self.generation_state_file,
        ))
        if (not all(path.is_relative_to(root) and path != root for path in (state, uploads, lock, generation))
                or state.parent != uploads.parent or state.name != "state" or uploads.name != "uploads"
                or lock.is_relative_to(state.parent) or generation.is_relative_to(state.parent)
                or self.backend_service == self.gateway_service
                or self.backend_container_id == self.gateway_container_id
                or re.fullmatch(r"[a-z0-9][a-z0-9_-]{0,62}", self.gateway_server) is None
                or re.fullmatch(r"[a-zA-Z0-9.\[\]:-]+:[1-9][0-9]{0,4}", self.gateway_upstream) is None
                or any(re.fullmatch(r"[a-z0-9][a-z0-9_-]{0,127}", name) is None
                       for name in (self.compose_project, self.backend_service, self.gateway_service))
                or any(not is_managed_storage_reference(value)
                       for value in (self.storage_instance, self.storage_generation, self.database_id))
                or any(_FULL_ID.fullmatch(value) is None
                       for value in (self.backend_container_id, self.gateway_container_id))
                or re.fullmatch(r"[a-z0-9][a-z0-9._:/@-]{0,511}", self.backend_image_reference) is None
                or any(_DIGEST.fullmatch(value) is None for value in (
                    self.backend_image_id, self.backend_configuration_digest, self.gateway_configuration_digest,
                    self.storage_state_digest, self.maintenance_configuration_digest,
                ))):
            raise KnowledgeContractError("workbench_container_binding_invalid")

    @classmethod
    def from_object(cls, value: Mapping[str, object]) -> WorkbenchContainerBindingV1:
        names = {f.name for f in fields(cls)}
        if (set(value) != names | {"schema_version", "runtime_kind", "workload"}
                or type(value["schema_version"]) is not int or value["schema_version"] != 1
                or value["runtime_kind"] != "compose" or value["workload"] != "workbench"):
            raise KnowledgeContractError("workbench_container_binding_fields_invalid")
        strings = {name: member for name, member in value.items() if name in names and isinstance(member, str)}
        if strings.keys() != names:
            raise KnowledgeContractError("workbench_container_binding_fields_invalid")
        return cls(**strings)

    def to_object(self) -> Mapping[str, object]:
        return {"schema_version": 1, "runtime_kind": "compose", "workload": "workbench", **asdict(self)}

    def canonical_bytes(self) -> bytes:
        return canonical_json_bytes_v1(self.to_object())

    def require_storage_state(self, raw: bytes) -> StorageGenerationBindingProjection:
        if "sha256:" + hashlib.sha256(raw).hexdigest() != self.storage_state_digest:
            raise KnowledgeContractError("application_storage_state_digest_mismatch")
        state = parse_storage_generation_state_bytes(raw)
        active = state.active
        if (state.phase is not StoragePhase.ACTIVE or state.prepared is not None or active is None
                or (active.deployment_kind, active.instance_ref, active.database_id, active.generation_ref)
                != ("workbench", self.storage_instance, self.database_id, self.storage_generation)):
            raise KnowledgeContractError("application_storage_state_not_current_active")
        return active

    @classmethod
    def candidate_contract(cls) -> dict[str, object]:
        """供知识制品声明可核验的工作负载、原任务存储和独立证据。"""
        return {
            "runtime_kind": "compose", "workload": "workbench", "schema_version": 1,
            "record_fields": ["schema_version", "runtime_kind", "workload", *(field.name for field in fields(cls))],
            "storage_binding_source": "registered_active_workbench_postgres_state_and_upload_roots",
            "service_binding_source": "installed_compose_services_full_ids_and_configuration_digests",
            "maintenance_source": "workbench_owner_original_task_scoped_roles",
            "log_inventory_code": "validate_complete_original_container_streams_with_workbench_metadata",
        }


def parse_container_application_binding_v1(
    value: Mapping[str, object],
) -> ContainerApplicationRuntimeBindingV4 | WorkbenchContainerBindingV1:
    """旧生产记录继续使用 v4 的部署根和维护助手，工作台必须显式声明工作负载。"""
    if value.get("workload") == "workbench":
        return WorkbenchContainerBindingV1.from_object(value)
    return ContainerApplicationRuntimeBindingV4.from_bytes(canonical_json_bytes_v1(value))
