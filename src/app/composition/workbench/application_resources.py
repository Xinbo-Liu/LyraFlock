"""工作台实例的唯一宿主资源清单；所有可变名称和路径均由同一实例绑定派生。"""

from __future__ import annotations

import hashlib
import re
from pathlib import Path, PurePosixPath
from typing import Literal

from pydantic import ConfigDict, Field, field_validator, model_validator

from agent_contracts.deployment import runtime_layout
from agent_contracts.deployment.managed_sudo import WORKBENCH_SUDO_COMMANDS_V1, ManagedSudoCommandV1
from app.composition.workbench.runtime_binding import PostgresSecretPath, RuntimePostgresSecrets
from app.schemas.common import StrictSchema
from host_filesystem.path_safety import normalize_absolute_path


def workbench_host_environment() -> dict[str, str]:
    """宿主命令只接收受信 PATH、UTF-8 locale 与本机 Docker context，不继承调用者环境。"""
    return {
        "PATH": runtime_layout.HOST_CONTROL_SECURE_PATH_V1,
        "LANG": "C.UTF-8",
        "LC_ALL": "C.UTF-8",
        "DOCKER_CONTEXT": "default",
    }


class WorkbenchInstanceResources(StrictSchema):
    """登记候选或活动实例的目录、服务、账户与端口，供安装和运维精确定位资源。"""

    model_config = ConfigDict(extra="forbid", frozen=True)

    schema_version: Literal[1]
    instance_id: str
    config_root: Path
    runtime_root: Path
    data_root: Path
    postgres_data_root: Path
    postgres_data_device: int = Field(ge=0)
    postgres_data_inode: int = Field(ge=1)
    governance_root: Path
    backend_uid: int = Field(ge=1000, le=2147483647)
    backend_gid: int = Field(ge=1000, le=2147483647)
    gateway_uid: int = Field(ge=1000, le=2147483647)
    gateway_gid: int = Field(ge=1000, le=2147483647)
    listen_port: int = Field(ge=1024, le=65535)
    https_listen_port: int = Field(ge=1024, le=65535)
    database_admin_port: int = Field(ge=1024, le=65535)

    @field_validator("instance_id")
    @classmethod
    def require_instance_id(cls, value: str) -> str:
        """校验可安全派生单元名、账户名和路径组件的唯一实例标识。"""
        if re.fullmatch(r"[a-z][a-z0-9]*(?:-[a-z0-9]+)*", value) is None or not 8 <= len(value) <= 63:
            raise ValueError("workbench_instance_id_invalid")
        return value

    @field_validator("config_root", "runtime_root", "data_root", "postgres_data_root", "governance_root")
    @classmethod
    def require_root(cls, value: Path) -> Path:
        """拒绝控制字符和非规范绝对路径；实体身份由访问该资源的入口核对。"""
        if any(ord(character) < 32 or ord(character) == 127 for character in str(value)):
            raise ValueError("workbench_instance_root_invalid")
        if value != normalize_absolute_path(value, field_name="workbench_instance_root") or value.anchor == "//":
            raise ValueError("workbench_instance_root_invalid")
        return value

    @model_validator(mode="after")
    def require_isolation(self) -> WorkbenchInstanceResources:
        """核对各根均绑定本实例且互不包含，运行账户与监听端口分别隔离。"""
        roots = (self.config_root, self.runtime_root, self.data_root, self.postgres_data_root, self.governance_root)
        if any(self.instance_id not in path.parts for path in roots):
            raise ValueError("workbench_instance_root_unbound")
        if any(left.is_relative_to(right) for left in roots for right in roots if left != right) or len(
            set(roots)
        ) != len(roots):
            raise ValueError("workbench_instance_roots_overlap")
        if self.backend_uid == self.gateway_uid or self.backend_gid == self.gateway_gid:
            raise ValueError("workbench_instance_accounts_overlap")
        ports = (self.listen_port, self.https_listen_port, self.database_admin_port)
        if len(set(ports)) != len(ports):
            raise ValueError("workbench_instance_ports_overlap")
        return self

    @property
    def installation_path(self) -> Path:
        """返回本实例配置根下的唯一安装记录路径，供固定 helper 绑定。"""
        return self.config_root / "installation.json"

    @property
    def capacity_binding(self) -> Path:
        """容量采样固定绑定属于同一实例私有配置目录。"""
        return self.config_root / "postgres-capacity.json"

    @property
    def capacity_helper(self) -> Path:
        """返回本实例运行根内的固定 PostgreSQL 容量采样程序路径。"""
        return self.runtime_root / "libexec" / "sample-postgres-capacity"

    @property
    def capacity_service(self) -> Path:
        """以实例标识派生容量采样服务单元，避免候选复用全局名称。"""
        return Path(runtime_layout.SYSTEMD_UNIT_ROOT_PATH) / f"lyraflock-{self.instance_id}-postgres-capacity.service"

    @property
    def capacity_timer(self) -> Path:
        """返回与容量采样服务同名的定时器单元路径。"""
        return self.capacity_service.with_suffix(".timer")

    @property
    def revocation_ledger(self) -> Path:
        """定位本实例独立治理根内的加密资料撤销账本。"""
        return self.governance_root / "revocations.aesgcm"

    @property
    def deleted_conversations_ledger(self) -> Path:
        """与应用运行时共用唯一删除账本，发布和恢复不能登记另一份空账本。"""
        return self.data_root / runtime_layout.STORAGE_TOMBSTONE_LEDGER_PATH

    @property
    def governance_key_file(self) -> Path:
        """定位治理账本使用的 root 私有密钥，不读取密钥正文。"""
        return self.governance_root / "governance.key"

    @property
    def journal_namespace(self) -> str:
        """派生本实例专用日志命名空间，供应用和宿主 helper 共用。"""
        return f"lyraflock-{self.instance_id}-workbench"

    @property
    def tls_runtime_directory(self) -> str:
        """派生 HTTPS 服务的私有运行目录名，隔离证书运行状态。"""
        return f"lyraflock-{self.instance_id}-tls"

    @property
    def evaluation_unit_prefix(self) -> str:
        """派生本实例评测准备模板单元的固定前缀。"""
        return f"lyraflock-{self.instance_id}-evaluation-prepare@"

    @property
    def services(self) -> tuple[tuple[str, str, str], ...]:
        """返回后端和 HTTPS 两个固定角色的实例单元名及专用账户名。"""
        identity = hashlib.sha256(self.instance_id.encode("ascii")).hexdigest()[:16]
        return (
            ("backend", f"lyraflock-{self.instance_id}-workbench.service", f"lyraflock_{identity}_app"),
            ("gateway", f"lyraflock-{self.instance_id}-https.service", f"lyraflock_{identity}_tls"),
        )

    def service(self, role: Literal["backend", "gateway"]) -> tuple[str, str]:
        """按封闭角色集合读取对应的服务单元和账户，不接受外部名称。"""
        return next((unit, user) for name, unit, user in self.services if name == role)

    @property
    def upload_cleanup_lock(self) -> Path:
        """上传清理的 root 专用跨进程锁，与运行数据卷的共享租约独立。"""
        return self.governance_root / runtime_layout.STORAGE_UPLOAD_CLEANUP_LOCK_NAME

    @property
    def database_units(self) -> tuple[str, str]:
        """派生本实例数据库管理通道配对的 socket 与 service 单元名。"""
        return f"lyraflock-{self.instance_id}-db-admin.socket", f"lyraflock-{self.instance_id}-db-admin.service"

    @property
    def sudo_commands(self) -> tuple[ManagedSudoCommandV1, ...]:
        """四个固定角色只替换受信实例前缀，辅助程序参数仍由各自入口裁决。"""
        return tuple(
            ManagedSudoCommandV1(
                PurePosixPath(self.host_path(command.executable).as_posix()), command.arguments, command.denied
            )
            for command in WORKBENCH_SUDO_COMMANDS_V1
        )

    def render_sudo_rules(self, *, knowledge: bool = True) -> str:
        """安装和审计共享同一精确授权清单，不接受外部账户或命令字符串。"""
        principal = self.service("backend")[1]
        diagnostics = self.host_path(runtime_layout.WORKBENCH_DIAGNOSTICS_HELPER_PATH).as_posix()
        commands = (item for item in self.sudo_commands if knowledge or item.executable.as_posix() == diagnostics)
        return (
            f"Defaults:{principal} env_reset\n"
            f'Defaults:{principal} secure_path="{runtime_layout.HOST_CONTROL_SECURE_PATH_V1}"\n'
            + "".join(f"{principal} ALL=(root) NOPASSWD: {command.render()}\n" for command in commands)
        )

    def host_path(self, logical: PurePosixPath | Path) -> Path:
        """只映射已登记的逻辑工作台角色，不允许未知路径回落全局资源。"""
        path = PurePosixPath(logical.as_posix())
        if not path.is_absolute() or ".." in path.parts:
            raise ValueError("workbench_instance_path_role_invalid")
        mappings = (
            (runtime_layout.WORKBENCH_CONFIG_ROOT_PATH, self.config_root),
            (runtime_layout.WORKBENCH_LIBEXEC_ROOT_PATH, self.runtime_root / "libexec"),
            (runtime_layout.WORKBENCH_PYTHON_ENVIRONMENT_ROOT_PATH, self.runtime_root / "python"),
            (runtime_layout.WORKBENCH_FRONTEND_ARTIFACT_ROOT_PATH, self.runtime_root / "frontend"),
        )
        for prefix, actual in mappings:
            if path.is_relative_to(prefix):
                return actual / path.relative_to(prefix).as_posix()
        raise ValueError("workbench_instance_path_role_invalid")


class WorkbenchPostgresSecrets(RuntimePostgresSecrets):
    """安装器持有全部职责引用，维护操作按各自数据库角色选择凭据。"""

    ocr_reader: PostgresSecretPath
    ocr_maintenance: PostgresSecretPath
    identity_reader: PostgresSecretPath
    upload_reader: PostgresSecretPath
    upload_maintenance: PostgresSecretPath
    core_maintenance: PostgresSecretPath

    def paths(self) -> tuple[Path, ...]:
        """按模型职责顺序返回 Secret 路径，供安装预检核对隔离与权限。"""
        return tuple(getattr(self, name) for name in type(self).model_fields if name != "database_id")
