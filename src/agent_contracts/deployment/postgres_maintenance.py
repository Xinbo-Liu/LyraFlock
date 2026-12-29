"""生产 PG 宿主维护配置的纯合同；发布器和固定代理共同校验，不读取秘密。"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import asdict, dataclass, fields
from pathlib import PurePosixPath

from agent_contracts.deployment.container_application import (
    ContainerApplicationRuntimeBindingV4,
    WorkbenchContainerBindingV1,
)
from agent_contracts.deployment.runtime_layout import LOCAL_CONTROL_PATH, OPERATION_LOCK_FILE_NAME
from agent_contracts.foundation.references import is_managed_storage_reference
from agent_contracts.foundation.strict_json import loads_strict_json
from agent_contracts.knowledge.primitives import canonical_json_bytes_v1, require_uuidv7_v1


@dataclass(frozen=True, slots=True)
class ApplicationPostgresMaintenanceConfigurationV1:
    """把 root 维护入口固定到原应用安装、独立维护角色及真实 PGDATA。"""
    application_instance_id: str
    database_id: str
    storage_generation: str
    deployment_run_ref: str
    core_maintenance_profile: str
    pgdata: str
    pgdata_device: int
    pgdata_inode: int
    state_root: str
    operation_lock: str
    lock_gid: int
    revocation_ledger: str
    governance_key_file: str
    installation_record_path: str

    def __post_init__(self) -> None:
        for value in (self.application_instance_id, self.database_id, self.storage_generation):
            if not is_managed_storage_reference(value):
                raise ValueError("application_maintenance_identity_invalid")
        require_uuidv7_v1(self.deployment_run_ref, field_name="deployment_run_ref")
        for name in ("core_maintenance_profile", "pgdata", "state_root", "operation_lock",
                     "revocation_ledger", "governance_key_file", "installation_record_path"):
            value = getattr(self, name)
            if (not isinstance(value, str) or not value.startswith("/") or value.startswith("//")
                    or str(PurePosixPath(value)) != value or ".." in PurePosixPath(value).parts
                    or "\\" in value or any(ord(character) < 32 for character in value)):
                raise ValueError("application_maintenance_path_invalid")
        for name in ("pgdata_device", "pgdata_inode", "lock_gid"):
            value = getattr(self, name)
            if type(value) is not int or value < (0 if name == "pgdata_device" else 1):
                raise ValueError("application_maintenance_resource_invalid")
        data, state = PurePosixPath(self.pgdata), PurePosixPath(self.state_root)
        if data.is_relative_to(state) or state.is_relative_to(data):
            raise ValueError("application_maintenance_volume_overlap")

    @classmethod
    def from_bytes(cls, raw: bytes) -> ApplicationPostgresMaintenanceConfigurationV1:
        """解析精确版本和字段闭集，拒绝旧安装配置或隐式路径。"""
        value = loads_strict_json(raw.decode("utf-8"))
        if (not isinstance(value, Mapping) or set(value) != {field.name for field in fields(cls)} | {"format"}
                or value["format"] != "lyraflockPostgresApplicationMaintenance/v1"):
            raise ValueError("application_maintenance_configuration_invalid")
        return cls(**{key: member for key, member in value.items() if key != "format"})

    def canonical_bytes(self) -> bytes:
        """序列化稳定安装字节，供固定 helper 与资源登记核对摘要。"""
        return canonical_json_bytes_v1({"format": "lyraflockPostgresApplicationMaintenance/v1", **asdict(self)})

    def require_installation(self, installation: ContainerApplicationRuntimeBindingV4) -> None:
        """核对维护配置仍属于同一部署、状态根和原操作锁。"""
        if (self.deployment_run_ref != installation.deployment_run_ref or self.state_root != installation.state_root
                or PurePosixPath(self.operation_lock) != PurePosixPath(installation.application_root)
                / LOCAL_CONTROL_PATH / OPERATION_LOCK_FILE_NAME):
            raise ValueError("application_maintenance_installation_changed")


@dataclass(frozen=True, slots=True)
class WorkbenchMaintenanceResourcesV1:
    """工作台数据所有者的无密钥安装记录，额外标明上传维护角色及其跨进程锁。"""

    core: ApplicationPostgresMaintenanceConfigurationV1
    generation_state_file: str
    upload_profile: str
    upload_lock: str

    def __post_init__(self) -> None:
        state = PurePosixPath(self.generation_state_file)
        if (not state.is_absolute() or ".." in state.parts
                or PurePosixPath(self.upload_profile).parent != PurePosixPath(self.core.core_maintenance_profile).parent
                or self.upload_profile == self.core.core_maintenance_profile
                or PurePosixPath(self.upload_lock).parent != PurePosixPath(self.core.revocation_ledger).parent
                or PurePosixPath(self.upload_lock).name != "upload-cleanup.lock"):
            raise ValueError("workbench_maintenance_resources_invalid")

    def canonical_bytes(self) -> bytes:
        return canonical_json_bytes_v1({
            "format": "lyraflockWorkbenchMaintenance/v1",
            "core": loads_strict_json(self.core.canonical_bytes().decode()),
            "generation_state_file": self.generation_state_file,
            "upload_profile": self.upload_profile, "upload_lock": self.upload_lock,
        })

    @classmethod
    def from_bytes(cls, raw: bytes) -> WorkbenchMaintenanceResourcesV1:
        value = loads_strict_json(raw.decode())
        paths = ("generation_state_file", "upload_profile", "upload_lock")
        if (not isinstance(value, Mapping) or set(value) != {"format", "core", *paths}
                or value["format"] != "lyraflockWorkbenchMaintenance/v1"
                or not all(isinstance(value[name], str) for name in paths)):
            raise ValueError("workbench_maintenance_resources_invalid")
        result = cls(ApplicationPostgresMaintenanceConfigurationV1.from_bytes(canonical_json_bytes_v1(value["core"])),
                     value["generation_state_file"], value["upload_profile"], value["upload_lock"])
        if result.canonical_bytes() != raw:
            raise ValueError("workbench_maintenance_resources_invalid")
        return result

    def require_installation(self, installation: WorkbenchContainerBindingV1) -> None:
        core = self.core
        expected = (core.application_instance_id, core.database_id, core.storage_generation,
                    core.deployment_run_ref, core.state_root, core.operation_lock, self.generation_state_file)
        actual = (installation.storage_instance, installation.database_id, installation.storage_generation,
                  installation.deployment_run_ref, installation.state_root, installation.operation_lock_path,
                  installation.generation_state_file)
        if actual != expected:
            raise ValueError("application_maintenance_installation_changed")
