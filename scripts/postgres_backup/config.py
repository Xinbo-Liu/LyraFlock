"""备份控制面只接受已登记的严格私密配置，不发现或回退到任何活动实例。"""

from __future__ import annotations

import hashlib
import json
import os
import re
import stat
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from app.filesystem.private_files import read_private_bytes
from app.infrastructure.postgres import PostgresProfile, load_postgres_profile
from app.infrastructure.storage.postgres_backup import BackupDestination, ContainerPostgresBackupTools
from app.infrastructure.storage.postgres_backup.archive import MAXIMUM_GCM_PLAINTEXT_BYTES, private_directory
from app.infrastructure.storage.postgres_backup.contracts import PostgresBackupError
from host_filesystem.path_safety import has_redirect_path_component


class Frozen(BaseModel):
    """未知字段、隐式类型强转和配置对象改写均被拒绝。"""

    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)


class Destination(Frozen):
    """目的路径与独立私密挂载登记共同绑定；正式配置仅接受已登记异机挂载。"""

    host_id: str
    registration_ref: str
    root: Path
    registration_file: Path

    def contract(self) -> BackupDestination:
        """交给基础层再次读取登记并核验当前真实挂载。"""
        return BackupDestination(self.host_id, self.registration_ref, self.root, self.registration_file)


class Tools(Frozen):
    """固定摘要容器及宿主工具路径；只能调用备份核心的两个固定PG工具。"""

    docker_executable: Path
    image: str
    network: str
    client_host: str
    client_hostaddr: str
    client_port: int = Field(ge=1, le=65535)
    container_prefix: str

    def contract(self) -> ContainerPostgresBackupTools:
        """将已验证配置交给每轮仍会独立检查的工具适配器。"""
        return ContainerPostgresBackupTools(**self.model_dump())


class Writers(Frozen):
    """全部文件/数据库写方的登记闭集；数据库容器不属于停写服务清单。"""

    systemd_units: tuple[str, ...]
    containers: tuple[str, ...]


class Restore(Frozen):
    """每轮从固定前缀与新引用派生独立目录/容器，保持来源数据库逻辑谱系。"""

    instance_prefix: str
    root: Path
    port: int = Field(ge=1024, le=65535)
    image: str
    container_prefix: str


class ManagedBackupBinding(Frozen):
    """单一显式应用实例与备份/恢复资源；敏感材料只保存私密文件引用。"""

    format: Literal["lyraflockManagedPostgresBackup/v1"]
    instance_id: str
    deployment_kind: Literal["production", "workbench"]
    source_host_id: str
    code_root: Path
    python_executable: Path
    backup_profile_file: Path
    maintenance_profile_files: dict[Literal["app_core", "wb_upload", "wb_ocr"], Path]
    source_admin_profile_file: Path
    key_file: Path
    ledger_path: Path
    revocation_path: Path
    uploads_root: Path
    workspace_root: Path
    receipts_root: Path
    operation_lock: Path
    resources_manifest: Path
    destination: Destination
    tools: Tools
    writers: Writers
    restore: Restore
    maximum_plaintext_bytes: int = Field(ge=1024 * 1024, le=MAXIMUM_GCM_PLAINTEXT_BYTES)
    command_timeout_seconds: int = Field(ge=30, le=7200)

    @field_validator("instance_id", "source_host_id")
    @classmethod
    def safe_reference(cls, value: str) -> str:
        """标识不能变成命令选项、路径片段或自由shell输入。"""
        if re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_.-]{7,62}", value) is None:
            raise ValueError("postgres_backup_binding_reference_invalid")
        return value

    @model_validator(mode="after")
    def resources(self) -> ManagedBackupBinding:
        """候选根与来源、制品和私有工作根隔离；所有写方名称必须携带当前实例身份。"""
        from agent_contracts.deployment.postgres_roles import application_role_contracts

        domains = {domain for domain, purpose in application_role_contracts(self.deployment_kind).values()
                   if purpose == "maintenance"}
        if set(self.maintenance_profile_files) != domains:
            raise ValueError("postgres_backup_maintenance_profiles_required")
        paths = [
            self.code_root,
            self.backup_profile_file,
            self.source_admin_profile_file,
            self.key_file,
            self.ledger_path,
            self.revocation_path,
            self.workspace_root,
            self.receipts_root,
            self.operation_lock,
            self.resources_manifest,
            self.destination.root,
            self.destination.registration_file,
            self.restore.root,
            self.tools.docker_executable,
            *self.maintenance_profile_files.values(),
        ]
        paths.append(self.uploads_root)
        if any(not path.is_absolute() or has_redirect_path_component(path) for path in paths):
            raise ValueError("postgres_backup_binding_path_invalid")
        if not self.python_executable.is_absolute() or has_redirect_path_component(self.python_executable.parent):
            raise ValueError("postgres_backup_python_binding_invalid")
        roots = [self.workspace_root, self.receipts_root, self.restore.root, self.destination.root]
        roots.append(self.uploads_root)
        if len(set(roots)) != len(roots) or any(a.is_relative_to(b) for a in roots for b in roots if a != b):
            raise ValueError("postgres_backup_binding_roots_overlap")
        if not self.writers.systemd_units and not self.writers.containers:
            raise ValueError("postgres_backup_writer_inventory_required")
        for value in (*self.writers.systemd_units, *self.writers.containers):
            if self.instance_id not in value or re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_.-]{0,126}", value) is None:
                raise ValueError("postgres_backup_writer_binding_invalid")
        if len(set(self.writers.systemd_units)) != len(self.writers.systemd_units) or len(
            set(self.writers.containers)
        ) != len(self.writers.containers):
            raise ValueError("postgres_backup_writer_duplicate")
        if self.restore.port == self.tools.client_port or self.restore.image != self.tools.image:
            raise ValueError("postgres_restore_resource_collision")
        for value in (self.restore.instance_prefix, self.restore.container_prefix):
            if re.fullmatch(r"[a-z][a-z0-9-]{7,39}", value) is None or value == self.instance_id:
                raise ValueError("postgres_restore_prefix_invalid")
        return self

    def source(self) -> PostgresProfile:
        """专用REPLICATION配置必须仍属于登记来源，不能由路径换绑到其他实例。"""
        profile = load_postgres_profile(self.backup_profile_file)
        if profile.instance_id != self.instance_id or profile.purpose != "backup" or profile.domain != "app_ops":
            raise PostgresBackupError("postgres_backup_source_profile_mismatch")
        return profile


def load_binding(path: Path) -> ManagedBackupBinding:
    """配置摘要必须预先登记到同实例资源清单，修改配置不是隐式扩大宿主权限。"""
    raw = read_private_bytes(path, purpose="PostgreSQL受管备份绑定", max_bytes=64 * 1024)
    if os.name != "posix" or path.stat().st_uid != 0:
        raise PostgresBackupError("postgres_backup_root_owned_linux_binding_required")
    binding = ManagedBackupBinding.model_validate_json(raw)
    for entry in (binding.code_root, *binding.code_root.parents):
        info = entry.stat()
        if info.st_uid != 0 or info.st_mode & 0o022:
            raise PostgresBackupError("postgres_backup_code_root_not_root_owned")
    # venv解释器可以是系统Python的链接；它的父链和最终目标均不能由业务身份替换。
    for entry in (binding.python_executable.parent, *binding.python_executable.parent.parents):
        info = entry.stat()
        if not stat.S_ISDIR(info.st_mode) or info.st_uid != 0 or info.st_mode & 0o022:
            raise PostgresBackupError("postgres_backup_python_not_root_owned")
    interpreter = binding.python_executable.stat()
    if not stat.S_ISREG(interpreter.st_mode) or interpreter.st_uid != 0 or interpreter.st_mode & 0o022:
        raise PostgresBackupError("postgres_backup_python_not_root_owned")
    resources = json.loads(read_private_bytes(binding.resources_manifest, purpose="PostgreSQL备份资源登记"))
    expected = {
        "path": str(path),
        "sha256": hashlib.sha256(raw).hexdigest(),
        "systemd_units": list(binding.writers.systemd_units),
        "containers": list(binding.writers.containers),
    }
    if resources.get("instance_id") != binding.instance_id or resources.get("backup_binding") != expected:
        raise PostgresBackupError("postgres_backup_host_resource_registration_mismatch")
    for root in (binding.workspace_root, binding.receipts_root, binding.restore.root, binding.operation_lock.parent):
        private_directory(root)
    binding.source()
    return binding
