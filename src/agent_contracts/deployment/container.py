"""登记镜像构建、Compose 运行、容器文件系统与运维入口的不可变契约。

本模块从部署配置和 release 输入目录派生容器执行闭集；它不读取宿主环境、不执行镜像构建，也不
管理部署事务或活动 release 状态。
"""

from __future__ import annotations

import re
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import PurePosixPath
from typing import Final, Literal, get_args

from agent_contracts.deployment.configuration import (
    DEPLOYMENT_INPUT_SPECS,
    DeploymentInputSpec,
)
from agent_contracts.deployment.release import (
    DeploymentReleaseInputSpec,
    deployment_release_input_specs_by_digest_key,
)
from agent_contracts.deployment.repository_path import (
    is_canonical_deployment_repository_path,
)
from agent_contracts.deployment.runtime_layout import (
    CONTAINER_APPLICATION_ROOT,
    CONTAINER_SECRET_ROOT_PATH,
    RUNTIME_GID,
    RUNTIME_UID,
)
from agent_contracts.runtime_topology import RuntimeServiceRole

CONTAINER_EXECUTION_OUTPUT_MAX_BYTES_V1: Final[int] = 4_194_304

DeploymentServiceRole = Literal["backend", "gateway"]


OPERATOR_ENTRY_ARGUMENT: Final[str] = "--operator"


OPERATOR_CONTRACT_PROBE_ARGUMENT: Final[str] = "--contract-probe"


OPERATOR_CONTRACT_PROBE_OUTPUT: Final[str] = "lyraflockOperatorEntry/v1"


_THREE_PART_VERSION_PATTERN: Final[re.Pattern[str]] = re.compile(
    r"(?:0|[1-9][0-9]*)\.(?:0|[1-9][0-9]*)\.(?:0|[1-9][0-9]*)"
)
_CONTAINER_STAGE_ALIAS_PATTERN: Final[re.Pattern[str]] = re.compile(r"[A-Za-z][A-Za-z0-9._-]*")
_CONTAINER_ENVIRONMENT_ASSIGNMENT_PATTERN: Final[re.Pattern[str]] = re.compile(r"[A-Z][A-Z0-9_]*=.+")


DEPLOYMENT_SERVICE_ROLES: Final[tuple[DeploymentServiceRole, ...]] = get_args(DeploymentServiceRole)
if tuple(role.value for role in RuntimeServiceRole) != DEPLOYMENT_SERVICE_ROLES:
    raise RuntimeError("部署服务职责闭集未与运行拓扑角色保持同序")

DEPLOYMENT_IMAGE_BUILD_COMMIT_LABEL: Final[str] = "org.opencontainers.image.revision"
DEPLOYMENT_IMAGE_BUILD_TIME_LABEL: Final[str] = "org.opencontainers.image.created"
DEPLOYMENT_IMAGE_ROLE_LABEL: Final[str] = "com.lyraflock.image.role"
DEPLOYMENT_IMAGE_RECIPE_DIGEST_LABEL: Final[str] = "com.lyraflock.image.recipe-digest"
DEPLOYMENT_IMAGE_COMMON_IDENTITY_LABELS: Final[frozenset[str]] = frozenset(
    {
        DEPLOYMENT_IMAGE_BUILD_COMMIT_LABEL,
        DEPLOYMENT_IMAGE_BUILD_TIME_LABEL,
        DEPLOYMENT_IMAGE_ROLE_LABEL,
        DEPLOYMENT_IMAGE_RECIPE_DIGEST_LABEL,
    }
)


@dataclass(frozen=True)
class DeploymentExternalImageBinding:
    """一个 Dockerfile 外部基础镜像到供应链锁定项的单向投影。"""

    build_argument: str
    supply_chain_key: str
    toolchain_version_field: str | None = None


# PostgreSQL 是独立运行制品，不伪装成 HTTP 服务或 Dockerfile 基础镜像。
APPLICATION_POSTGRES_IMAGE_KEY: Final[str] = "application_postgres"
APPLICATION_POSTGRES_IMAGE: Final[str] = (
    "postgres@"
    "sha256:6cac465fdb2d06f43c6ea5460c735aeab0040349dde4999a13b5f50ac48cf774"
)
# 与锁定镜像声明的 VOLUME 根一致，避免 Docker 为父目录额外创建匿名卷。
APPLICATION_POSTGRES_DATA_DIRECTORY: Final[str] = "/var/lib/postgresql"
DEPLOYMENT_RUNTIME_EXTERNAL_IMAGE_KEYS: Final[frozenset[str]] = frozenset({APPLICATION_POSTGRES_IMAGE_KEY})


@dataclass(frozen=True)
class DeploymentSourceToolBinding:
    """一个源码构建工具到供应链锁定版本及 Docker 参数的单向投影。"""

    build_argument: str
    supply_chain_key: str
    source_reference_prefix: str

    @property
    def docker_reference(self) -> str:
        """生成 Dockerfile 必须消费的无版本源码引用。

        返回:
            str: 由源码前缀和构建参数占位符组成的单向投影。
        """

        return f"{self.source_reference_prefix}${{{self.build_argument}}}"

    def accepts_version(self, value: object) -> bool:
        """判断未信任值是否为源码工具允许的规范三段版本。

        参数:
            value（object）表示供应链清单中的未信任字段。

        返回:
            bool: 字段为无前导零的三段数值版本时返回真。
        """

        return isinstance(value, str) and _THREE_PART_VERSION_PATTERN.fullmatch(value) is not None


@dataclass(frozen=True)
class DeploymentContainerRuntimeSpec:
    """非服务镜像的最小容器运行身份。"""

    user: str
    working_directory: str
    entrypoint: tuple[str, ...]
    command: tuple[str, ...]
    path_entries: tuple[str, ...]
    static_environment: tuple[str, ...]

    def __post_init__(self) -> None:
        """校验运行身份不含重复目录、空命令或非绝对容器路径。"""

        if (
            re.fullmatch(r"(?:0|[1-9][0-9]*):(?:0|[1-9][0-9]*)", self.user) is None
            or not self.working_directory.startswith("/")
            or not self.entrypoint
            or not self.command
            or any(not isinstance(argument, str) or not argument for argument in (*self.entrypoint, *self.command))
            or not self.path_entries
            or len(self.path_entries) != len(set(self.path_entries))
            or any(not path.startswith("/") or "\\" in path for path in self.path_entries)
            or len(self.static_environment) != len(set(self.static_environment))
            or any("=" not in item or item.startswith("=") for item in self.static_environment)
        ):
            raise ValueError("部署容器运行身份非法")

    @property
    def path_environment(self) -> str:
        """生成容器 ``PATH`` 的单向跨语言投影。

        返回:
            str: 按登记顺序用冒号连接的绝对目录。
        """

        return ":".join(self.path_entries)


@dataclass(frozen=True)
class DeploymentTmpfsMountSpec:
    """一个长期服务的有界内存文件系统挂载。"""

    target: PurePosixPath
    size_mebibytes: int
    mode: int

    def __post_init__(self) -> None:
        """校验挂载目标、容量与 POSIX mode。"""

        if (
            not isinstance(self.target, PurePosixPath)
            or not self.target.is_absolute()
            or ".." in self.target.parts
            or type(self.size_mebibytes) is not int
            or not 1 <= self.size_mebibytes <= 1024
            or type(self.mode) is not int
            or not 0 < self.mode <= 0o1777
        ):
            raise ValueError("Compose tmpfs 挂载规格非法")

    @property
    def compose_value(self) -> str:
        """返回 Compose 长语法规范化前的单向字符串投影。

        返回:
            str: 包含目标、容量、运行身份、mode 和固定最小权限选项的 tmpfs 条目。
        """

        return (
            f"{self.target}:rw,noexec,nosuid,nodev,"
            f"size={self.size_mebibytes}m,"
            f"uid={RUNTIME_UID},gid={RUNTIME_GID},mode={self.mode:04o}"
        )


@dataclass(frozen=True)
class DeploymentHealthcheckSpec:
    """backend 无凭据健康探针的命令与稳定时序。"""

    command: tuple[str, ...]
    interval_seconds: int
    timeout_seconds: int
    retries: int
    start_period_seconds: int

    def __post_init__(self) -> None:
        """校验健康探针命令和全部正整数时序。"""

        if (
            not isinstance(self.command, tuple)
            or not self.command
            or any(not isinstance(argument, str) or not argument for argument in self.command)
            or any(
                type(value) is not int or value < 1
                for value in (
                    self.interval_seconds,
                    self.timeout_seconds,
                    self.retries,
                    self.start_period_seconds,
                )
            )
        ):
            raise ValueError("Compose 健康探针规格非法")

    def compose_projection(
        self,
        *,
        interval_seconds: int | None = None,
    ) -> dict[str, object]:
        """投影 Compose 健康检查；候选只可缩短稳定探针间隔。

        参数:
            interval_seconds（int | None）表示候选策略提供的快速探针间隔；为空时使用稳定间隔。

        返回:
            dict[str, object]: ``docker compose config`` 应产生的完整健康检查对象。
        """

        resolved_interval = self.interval_seconds if interval_seconds is None else interval_seconds
        if type(resolved_interval) is not int or not 1 <= resolved_interval <= self.interval_seconds:
            raise ValueError("候选健康探针间隔不得慢于稳定探针")
        return {
            "test": list(self.command),
            "interval": f"{resolved_interval}s",
            "timeout": f"{self.timeout_seconds}s",
            "retries": self.retries,
            "start_period": f"{self.start_period_seconds}s",
        }


@dataclass(frozen=True)
class DeploymentLogSpec:
    """长期服务统一使用的 Docker 有界日志规格。"""

    driver: str
    max_size_mebibytes: int
    max_files: int
    compress: bool

    def __post_init__(self) -> None:
        """拒绝不可轮转、无界或无法由 Compose 稳定表达的日志配置。"""

        if (
            self.driver != "local"
            or type(self.max_size_mebibytes) is not int
            or not 1 <= self.max_size_mebibytes <= 1024
            or type(self.max_files) is not int
            or not 1 <= self.max_files <= 100
            or type(self.compress) is not bool
        ):
            raise ValueError("Compose 日志规格非法")

    def compose_projection(self) -> dict[str, object]:
        """投影 Docker Compose 接受的精确日志驱动与轮转选项。

        返回:
            dict[str, object]: 中央合同规定的日志驱动及字符串化轮转参数。
        """

        return {
            "driver": self.driver,
            "options": {
                "max-size": f"{self.max_size_mebibytes}m",
                "max-file": str(self.max_files),
                "compress": "true" if self.compress else "false",
            },
        }


DEPLOYMENT_LOG_SPEC: Final[DeploymentLogSpec] = DeploymentLogSpec(
    driver="local",
    max_size_mebibytes=20,
    max_files=5,
    compress=True,
)

BACKEND_DEPLOYMENT_LOG_SPEC: Final[DeploymentLogSpec] = DeploymentLogSpec(
    driver="local",
    max_size_mebibytes=100,
    max_files=5,
    compress=True,
)


@dataclass(frozen=True)
class DeploymentComposeRuntimeSpec:
    """一个长期 Compose 服务的完整运行与资源加固规格。"""

    command: tuple[str, ...] | None
    entrypoint: tuple[str, ...] | None
    static_environment: tuple[str, ...]
    healthcheck: DeploymentHealthcheckSpec | None
    extra_hosts: tuple[str, ...]
    tmpfs: tuple[DeploymentTmpfsMountSpec, ...]
    pids_limit: int
    cpu_limit_millicores: int
    memory_limit_bytes: int
    stop_grace_period_seconds: int
    restart_policy: str
    logging: DeploymentLogSpec
    service_specific_fields: frozenset[str]

    def __post_init__(self) -> None:
        """校验进程、资源、挂载、生命周期和服务字段闭集。"""

        if (
            any(
                command is not None and not isinstance(command, tuple)
                for command in (
                    self.command,
                    self.entrypoint,
                )
            )
            or any(
                command is not None
                and (not command or any(not isinstance(argument, str) or not argument for argument in command))
                for command in (
                    self.command,
                    self.entrypoint,
                )
            )
            or (
                self.healthcheck is not None
                and not isinstance(
                    self.healthcheck,
                    DeploymentHealthcheckSpec,
                )
            )
            or not isinstance(self.static_environment, tuple)
            or len(self.static_environment) != len(set(self.static_environment))
            or any(
                not isinstance(item, str)
                or "=" not in item
                or item.startswith("=")
                or re.fullmatch(r"[A-Z][A-Z0-9_]*", item.split("=", 1)[0]) is None
                or not item.split("=", 1)[1].startswith("/")
                for item in self.static_environment
            )
            or len({item.split("=", 1)[0] for item in self.static_environment}) != len(self.static_environment)
            or not isinstance(self.extra_hosts, tuple)
            or not isinstance(self.tmpfs, tuple)
            or not self.tmpfs
            or any(not isinstance(mount, DeploymentTmpfsMountSpec) for mount in self.tmpfs)
            or len({mount.target for mount in self.tmpfs}) != len(self.tmpfs)
            or {item.split("=", 1)[1] for item in self.static_environment}
            - {mount.target.as_posix() for mount in self.tmpfs}
            or len(self.extra_hosts) != len(set(self.extra_hosts))
            or any(not isinstance(host, str) or not host or host != host.strip() for host in self.extra_hosts)
            or type(self.pids_limit) is not int
            or self.pids_limit < 1
            or type(self.cpu_limit_millicores) is not int
            or self.cpu_limit_millicores < 1
            or type(self.memory_limit_bytes) is not int
            or self.memory_limit_bytes < 1024 * 1024
            or type(self.stop_grace_period_seconds) is not int
            or self.stop_grace_period_seconds < 1
            or self.restart_policy
            not in {
                "no",
                "unless-stopped",
            }
            or not isinstance(self.logging, DeploymentLogSpec)
            or not isinstance(self.service_specific_fields, frozenset)
            or not self.service_specific_fields
            or any(not isinstance(field, str) or not field for field in self.service_specific_fields)
        ):
            raise ValueError("Compose 服务运行规格非法")
        runtime_fields = frozenset(self.compose_runtime_projection())
        if runtime_fields & self.service_specific_fields:
            raise ValueError("Compose 通用与服务专用字段重复登记")

    def compose_runtime_projection(
        self,
        *,
        healthcheck_interval_seconds: int | None = None,
    ) -> dict[str, object]:
        """投影由本规格完整负责的 Compose 服务字段。

        参数:
            healthcheck_interval_seconds（int | None）表示候选策略登记的快速健康探针间隔。

        返回:
            dict[str, object]: 用户、入口、资源、tmpfs、日志、生命周期及可选健康探针字段。
        """

        cpu_limit: int | float
        if self.cpu_limit_millicores % 1000 == 0:
            cpu_limit = self.cpu_limit_millicores // 1000
        else:
            cpu_limit = self.cpu_limit_millicores / 1000
        projection: dict[str, object] = {
            "user": f"{RUNTIME_UID}:{RUNTIME_GID}",
            "read_only": True,
            "cap_drop": ["ALL"],
            "security_opt": ["no-new-privileges:true"],
            "command": list(self.command) if self.command is not None else None,
            "entrypoint": (list(self.entrypoint) if self.entrypoint is not None else None),
            "tmpfs": [mount.compose_value for mount in self.tmpfs],
            "init": True,
            "pids_limit": self.pids_limit,
            "cpus": cpu_limit,
            "mem_limit": str(self.memory_limit_bytes),
            "stop_grace_period": f"{self.stop_grace_period_seconds}s",
            "logging": self.logging.compose_projection(),
            "restart": self.restart_policy,
        }
        if self.extra_hosts:
            projection["extra_hosts"] = list(self.extra_hosts)
        if self.healthcheck is not None:
            projection["healthcheck"] = self.healthcheck.compose_projection(
                interval_seconds=healthcheck_interval_seconds,
            )
        elif healthcheck_interval_seconds is not None:
            raise ValueError("未登记健康探针的服务不得接收探针间隔")
        return projection

    @property
    def static_environment_mapping(self) -> dict[str, str]:
        """返回由运行规格固定、无需操作者配置的容器环境映射。

        返回:
            dict[str, str]: 环境变量名到已登记容器内绝对目录的唯一映射。
        """

        return dict(item.split("=", 1) for item in self.static_environment)

    @property
    def compose_field_names(self) -> frozenset[str]:
        """返回渲染后服务对象允许且必需的精确字段闭集。

        返回:
            frozenset[str]: 通用运行投影与本服务专用字段的并集。
        """

        return frozenset(self.compose_runtime_projection()) | self.service_specific_fields


@dataclass(frozen=True)
class DeploymentContainerFilesystemSpec:
    """部署容器中不可由应用运行目录推导的受管路径。"""

    secret_mount_root: PurePosixPath
    operations_release_root: PurePosixPath
    operations_instance_root: PurePosixPath
    operations_evidence_root: PurePosixPath
    rendered_compose_file_name: str

    def __post_init__(self) -> None:
        """校验所有受管根都是互异绝对 POSIX 路径，且证据文件名不携带目录。"""

        roots = (
            self.secret_mount_root,
            self.operations_release_root,
            self.operations_instance_root,
            self.operations_evidence_root,
        )
        if (
            len(roots) != len(set(roots))
            or any(not root.is_absolute() or ".." in root.parts for root in roots)
            or not self.rendered_compose_file_name
            or PurePosixPath(self.rendered_compose_file_name).name != self.rendered_compose_file_name
        ):
            raise ValueError("部署容器受管路径非法")

    def secret_target(self, target_name: str) -> PurePosixPath:
        """从 Secret binding 的目标名派生容器内绝对路径。

        参数:
            target_name（str）表示不含目录的 Secret 目标文件名。

        返回:
            PurePosixPath: 中央 Secret 挂载根下的规范目标路径。
        """

        if not target_name or PurePosixPath(target_name).name != target_name:
            raise ValueError("Secret 容器目标必须是不含目录的文件名")
        return self.secret_mount_root / target_name

    @property
    def rendered_compose_path(self) -> PurePosixPath:
        """返回 operations 容器内的 Compose 证据文件路径。

        返回:
            PurePosixPath: 证据根和规范文件名派生的绝对容器路径。
        """

        return self.operations_evidence_root / self.rendered_compose_file_name


@dataclass(frozen=True)
class DeploymentGatewayCommandSpec:
    """gateway 镜像的运行与验收命令共享结构。"""

    executable: str
    runtime_operation: str
    validation_operation: str
    adaptation_operation: str
    configuration_path: PurePosixPath
    configuration_adapter: str

    def __post_init__(self) -> None:
        """校验命令组成、配置绝对路径和三类操作关系。"""

        values = (
            self.executable,
            self.runtime_operation,
            self.validation_operation,
            self.adaptation_operation,
            self.configuration_adapter,
        )
        if (
            len(
                {
                    self.runtime_operation,
                    self.validation_operation,
                    self.adaptation_operation,
                }
            )
            != 3
            or not isinstance(self.configuration_path, PurePosixPath)
            or not self.configuration_path.is_absolute()
            or ".." in self.configuration_path.parts
            or any(
                not isinstance(value, str) or not value or "\x00" in value or "\r" in value or "\n" in value
                for value in values
            )
        ):
            raise ValueError("部署服务运行与验收命令规格非法")

    @property
    def runtime_command(self) -> tuple[str, ...]:
        """返回 gateway 常驻进程使用的完整参数序列。

        返回:
            tuple[str, ...]: 由登记可执行文件、运行操作、配置路径和 adapter 组成的不可变命令。
        """

        return self._configuration_command(self.runtime_operation)

    @property
    def validation_command(self) -> tuple[str, ...]:
        """返回 gateway 镜像只读验收使用的完整参数序列。

        返回:
            tuple[str, ...]: 与常驻入口共享配置和 adapter、但选择登记验收操作的不可变命令。
        """

        return self._configuration_command(self.validation_operation)

    @property
    def adaptation_command(self) -> tuple[str, ...]:
        """返回 gateway 执行树语义验收使用的 adapter 参数序列。

        返回:
            tuple[str, ...]: 与运行、语法验收共享配置及 adapter 的不可变适配命令。
        """

        return self._configuration_command(self.adaptation_operation)

    def _configuration_command(self, operation: str) -> tuple[str, ...]:
        """以单一参数模板生成指定 gateway 操作的完整命令。

        参数:
            operation（str）表示已经由构造期闭集校验的 Caddy 操作。

        返回:
            tuple[str, ...]: 共享配置路径和 adapter 的不可变命令。
        """

        return (
            self.executable,
            operation,
            "--config",
            self.configuration_path.as_posix(),
            "--adapter",
            self.configuration_adapter,
        )


def is_canonical_container_stage_alias(value: str) -> bool:
    """判断内部 stage 引用是否为非数字开头的规范 alias。

    参数:
        value（str）表示从 Dockerfile ``FROM`` 引用中取得的待验证 stage 文本。

    返回:
        bool: 文本以 ASCII 字母开头且其余字符仅含字母、数字、点、下划线或连字符时返回真。
    """

    return isinstance(value, str) and _CONTAINER_STAGE_ALIAS_PATTERN.fullmatch(value) is not None


@dataclass(frozen=True)
class DeploymentImageSpec:
    """一个发布镜像的仓库、配方和构建族根身份绑定关系。

    ``build_family_root_role`` 同时登记共享 Dockerfile 构建输入的唯一拥有者，以及必须写入标签的已验证
    构建族根镜像 ID；它不授权成员 target 继承根角色的运行文件层。共享 Dockerfile 的角色 target 必须从
    无角色源码的共同 stage 分别形成。``runtime_application_input_digest_keys`` 只登记 release 输入职责；
    其容器路径由登记模板相对路径派生，与 Dockerfile 校验共用真源，不使用宿主实例投影文件的位置。
    """

    role: str
    repository: str
    dockerfile: str
    dockerignore: str
    build_target: str
    compose_service: bool
    build_source_environment_names: tuple[str, ...] = ()
    build_stage_environment: tuple[str, ...] = ()
    external_base_images: tuple[DeploymentExternalImageBinding, ...] = ()
    source_tools: tuple[DeploymentSourceToolBinding, ...] = ()
    runtime_module_contract: str | None = None
    runtime_application_input_digest_keys: tuple[str, ...] = ()
    build_family_root_role: str | None = None
    build_family_root_image_id_build_argument: str | None = None
    build_family_root_image_id_label: str | None = None
    container_runtime: DeploymentContainerRuntimeSpec | None = None
    compose_runtime: DeploymentComposeRuntimeSpec | None = None
    validation_command: tuple[str, ...] | None = None

    @property
    def runtime_user(self) -> str:
        """返回镜像必须在 ``Config.User`` 中声明的数值 UID/GID。

        返回:
            str: 离线镜像返回容器运行合同登记值；Compose 服务返回项目固定的非 root UID/GID。

        异常:
            RuntimeError: 镜像规格既未绑定离线容器运行合同，也未绑定 Compose 运行合同时抛出。
        """

        if self.container_runtime is not None:
            return self.container_runtime.user
        if self.compose_runtime is not None:
            return f"{RUNTIME_UID}:{RUNTIME_GID}"
        raise RuntimeError("部署镜像缺少运行身份")

    @property
    def runtime_working_directory(self) -> str:
        """返回镜像必须在 ``Config.WorkingDir`` 中声明的应用根。

        返回:
            str: 离线镜像返回容器运行合同登记目录；Compose 服务返回统一容器应用根。

        异常:
            RuntimeError: 镜像规格既未绑定离线容器运行合同，也未绑定 Compose 运行合同时抛出。
        """

        if self.container_runtime is not None:
            return self.container_runtime.working_directory
        if self.compose_runtime is not None:
            return CONTAINER_APPLICATION_ROOT.as_posix()
        raise RuntimeError("部署镜像缺少工作目录")

    @property
    def runtime_validation_command(self) -> tuple[str, ...] | None:
        """返回镜像验收命令；离线镜像直接复用其真实 Entrypoint/Cmd。

        返回:
            tuple[str, ...] | None: 离线镜像返回 Entrypoint 与 Cmd 拼接后的真实命令；服务镜像返回
                显式登记的只读验收命令，未登记时返回 ``None``。
        """

        if self.container_runtime is not None:
            return (*self.container_runtime.entrypoint, *self.container_runtime.command)
        return self.validation_command


@dataclass(frozen=True)
class DeploymentBuildRecipeSpec:
    """发布镜像共同使用的配方输入投影。"""

    shared_input_paths: tuple[str, ...]

    def input_paths(
        self,
        image_specs: Sequence[DeploymentImageSpec],
        release_input_specs: Sequence[DeploymentReleaseInputSpec],
    ) -> tuple[str, ...]:
        """由镜像目录和共享输入生成完整配方路径闭集。

        参数:
            image_specs（Sequence[DeploymentImageSpec]）表示权威镜像目录。
            release_input_specs（Sequence[DeploymentReleaseInputSpec]）表示
                plan 冻结的 release 输入目录。

        返回:
            tuple[str, ...]: 去重后保持稳定顺序的仓库相对路径。
        """

        image_paths = tuple(
            dict.fromkeys(
                path
                for spec in image_specs
                for path in (
                    spec.dockerfile,
                    spec.dockerignore,
                    *((spec.runtime_module_contract,) if spec.runtime_module_contract is not None else ()),
                )
            )
        )
        values = (
            image_paths
            + self.shared_input_paths
            + tuple(spec.relative_path for spec in release_input_specs if spec.include_in_build_recipe)
        )
        if len(values) != len(set(values)) or any(not is_canonical_deployment_repository_path(path) for path in values):
            raise RuntimeError("部署构建配方路径必须是唯一规范仓库相对路径")
        return values

    def build_source_environment_names(
        self,
        image_specs: Sequence[DeploymentImageSpec],
        input_specs: Sequence[DeploymentInputSpec],
    ) -> tuple[str, ...]:
        """由镜像目录生成可选构建源键闭集。

        参数:
            image_specs（Sequence[DeploymentImageSpec]）表示权威镜像目录。
            input_specs（Sequence[DeploymentInputSpec]）表示权威部署输入目录。

        返回:
            tuple[str, ...]: 去重后保持镜像登记顺序的构建源环境键。
        """

        values = tuple(name for spec in image_specs for name in spec.build_source_environment_names)
        inputs_by_name = {spec.name: spec for spec in input_specs}
        declared = {spec.name for spec in input_specs if spec.value_kind == "build_source"}
        if (
            len(values) != len(set(values))
            or set(values) != declared
            or any(inputs_by_name[name].exposure != "profile" for name in values if name in inputs_by_name)
        ):
            raise RuntimeError("部署镜像构建源引用与输入目录未形成一一闭集")
        return values


DEPLOYMENT_CONTAINER_FILESYSTEM: Final[DeploymentContainerFilesystemSpec] = DeploymentContainerFilesystemSpec(
    secret_mount_root=CONTAINER_SECRET_ROOT_PATH,
    operations_release_root=PurePosixPath("/release"),
    operations_instance_root=PurePosixPath("/instance"),
    operations_evidence_root=PurePosixPath("/evidence"),
    rendered_compose_file_name="compose.json",
)


DEPLOYMENT_GATEWAY_COMMAND_SPEC: Final[DeploymentGatewayCommandSpec] = DeploymentGatewayCommandSpec(
    executable="caddy",
    runtime_operation="run",
    validation_operation="validate",
    adaptation_operation="adapt",
    configuration_path=PurePosixPath("/etc/caddy/Caddyfile"),
    configuration_adapter="caddyfile",
)


DEPLOYMENT_IMAGE_SPECS: Final[tuple[DeploymentImageSpec, ...]] = (
    DeploymentImageSpec(
        role="backend",
        repository="lyraflock-backend",
        dockerfile="deploy/backend.Dockerfile",
        dockerignore="deploy/backend.Dockerfile.dockerignore",
        build_target="backend-runtime",
        compose_service=True,
        runtime_module_contract="deploy/backend-runtime-modules.json",
        compose_runtime=DeploymentComposeRuntimeSpec(
            command=(
                "python",
                "-m",
                "lyraflock_server",
            ),
            entrypoint=None,
            static_environment=(),
            healthcheck=DeploymentHealthcheckSpec(
                command=(
                    "CMD",
                    "python",
                    "-m",
                    "scripts.operations.runtime.backend_maintenance_probe",
                    "--health-only",
                ),
                interval_seconds=30,
                timeout_seconds=10,
                retries=3,
                start_period_seconds=20,
            ),
            extra_hosts=("host.docker.internal=host-gateway",),
            tmpfs=(
                DeploymentTmpfsMountSpec(
                    target=PurePosixPath("/tmp"),
                    size_mebibytes=32,
                    mode=0o1770,
                ),
            ),
            pids_limit=256,
            cpu_limit_millicores=2000,
            memory_limit_bytes=2 * 1024 * 1024 * 1024,
            stop_grace_period_seconds=30,
            restart_policy="unless-stopped",
            logging=BACKEND_DEPLOYMENT_LOG_SPEC,
            service_specific_fields=frozenset(
                {
                    "image",
                    "environment",
                    "expose",
                    "secrets",
                    "volumes",
                    "networks",
                }
            ),
        ),
        validation_command=("python", "start.py", "--help"),
        build_stage_environment=(
            "PYTHONDONTWRITEBYTECODE=1",
            "PYTHONUNBUFFERED=1",
            "UV_COMPILE_BYTECODE=0",
            "UV_LINK_MODE=copy",
            f"PATH={CONTAINER_APPLICATION_ROOT.as_posix()}/.venv/bin:${{PATH}}",
        ),
        external_base_images=(
            DeploymentExternalImageBinding(
                build_argument="PYTHON_BASE_IMAGE",
                supply_chain_key="backend_python",
                toolchain_version_field="python",
            ),
            DeploymentExternalImageBinding(
                build_argument="UV_BASE_IMAGE",
                supply_chain_key="backend_uv",
                toolchain_version_field="uv",
            ),
        ),
    ),
    DeploymentImageSpec(
        role="operations",
        repository="lyraflock-operations",
        dockerfile="deploy/backend.Dockerfile",
        dockerignore="deploy/backend.Dockerfile.dockerignore",
        build_target="operations-runtime",
        compose_service=False,
        runtime_module_contract="deploy/operations-runtime-modules.json",
        runtime_application_input_digest_keys=("runtime_policy_digest",),
        build_family_root_role="backend",
        build_family_root_image_id_build_argument="APP_BACKEND_IMAGE_ID",
        build_family_root_image_id_label="com.lyraflock.image.backend-id",
        container_runtime=DeploymentContainerRuntimeSpec(
            user="0:0",
            working_directory=CONTAINER_APPLICATION_ROOT.as_posix(),
            entrypoint=("python",),
            command=("-m", "scripts.operations.runtime.config_preflight", "--help"),
            path_entries=(
                (CONTAINER_APPLICATION_ROOT / ".venv" / "bin").as_posix(),
                "/usr/local/sbin",
                "/usr/local/bin",
                "/usr/sbin",
                "/usr/bin",
                "/sbin",
                "/bin",
            ),
            static_environment=(
                "PYTHONDONTWRITEBYTECODE=1",
                "PYTHONUNBUFFERED=1",
            ),
        ),
    ),
    DeploymentImageSpec(
        role="gateway",
        repository="lyraflock-gateway",
        dockerfile="deploy/gateway.Dockerfile",
        dockerignore="deploy/gateway.Dockerfile.dockerignore",
        build_target="gateway-runtime",
        compose_service=True,
        compose_runtime=DeploymentComposeRuntimeSpec(
            command=DEPLOYMENT_GATEWAY_COMMAND_SPEC.runtime_command,
            entrypoint=("/usr/local/bin/gateway-entrypoint.sh",),
            static_environment=(
                "XDG_CONFIG_HOME=/config",
                "XDG_DATA_HOME=/data",
            ),
            healthcheck=None,
            extra_hosts=(),
            tmpfs=(
                DeploymentTmpfsMountSpec(
                    target=PurePosixPath("/tmp"),
                    size_mebibytes=16,
                    mode=0o1770,
                ),
                DeploymentTmpfsMountSpec(
                    target=PurePosixPath("/data"),
                    size_mebibytes=16,
                    mode=0o700,
                ),
                DeploymentTmpfsMountSpec(
                    target=PurePosixPath("/config"),
                    size_mebibytes=8,
                    mode=0o700,
                ),
            ),
            pids_limit=128,
            cpu_limit_millicores=500,
            memory_limit_bytes=256 * 1024 * 1024,
            stop_grace_period_seconds=15,
            restart_policy="no",
            logging=DEPLOYMENT_LOG_SPEC,
            service_specific_fields=frozenset(
                {
                    "image",
                    "environment",
                    "depends_on",
                    "ports",
                    "volumes",
                    "networks",
                }
            ),
        ),
        validation_command=DEPLOYMENT_GATEWAY_COMMAND_SPEC.validation_command,
        build_source_environment_names=("GO_MODULE_PROXY_URL",),
        build_stage_environment=(
            "CGO_ENABLED=0",
            "GOTOOLCHAIN=local",
            "GOSUMDB=sum.golang.org file:///source-input/cache/download/sumdb/sum.golang.org",
            "GOPROXY=file:///source-input/cache/download",
        ),
        external_base_images=(
            DeploymentExternalImageBinding(
                build_argument="GO_BUILDER_IMAGE",
                supply_chain_key="gateway_builder",
                toolchain_version_field="go",
            ),
            DeploymentExternalImageBinding(
                build_argument="GATEWAY_RUNTIME_IMAGE",
                supply_chain_key="gateway_runtime",
            ),
        ),
        source_tools=(
            DeploymentSourceToolBinding(
                build_argument="CADDY_VERSION",
                supply_chain_key="caddy",
                source_reference_prefix="github.com/caddyserver/caddy/v2@v",
            ),
        ),
    ),
)


DEPLOYMENT_BACKEND_DEPENDENCY_CONTEXT: Final[str] = "backend-dependencies"
DEPLOYMENT_BACKEND_DEPENDENCY_ROOT: Final[PurePosixPath] = PurePosixPath("/build-input")
DEPLOYMENT_SOURCE_DEPENDENCY_CONTEXT: Final[str] = "source-dependencies"


DEPLOYMENT_BUILD_RECIPE_SPEC: Final[DeploymentBuildRecipeSpec] = DeploymentBuildRecipeSpec(
    shared_input_paths=(
        "pyproject.toml",
        "uv.lock",
        "scripts/assets/catalog.toml",
        "scripts/assets/planning.py",
        "scripts/assets/oci_components.py",
        "scripts/assets/groups.py",
        "scripts/assets/locked_inputs.py",
        "scripts/assets/files.py",
        "scripts/assets/go_modules.py",
        "deploy/Caddyfile",
        "deploy/gateway-entrypoint.sh",
        "deploy/gateway/go.mod",
        "deploy/gateway/go.sum",
        "scripts/assets/dependency_inputs.py",
        "deploy/control_plane/build.py",
        "src/agent_contracts/deployment/supply_chain.py",
    )
)


def deployment_image_specs_by_role() -> dict[str, DeploymentImageSpec]:
    """返回经仓库、配方、外部基础镜像和构建族绑定闭合检查的镜像目录。

    返回:
        dict[str, DeploymentImageSpec]: 以镜像职责索引的完整镜像规格副本。
    """

    result: dict[str, DeploymentImageSpec] = {}
    repositories: set[str] = set()
    dockerfile_ignores: dict[str, str] = {}
    dockerignore_files: dict[str, str] = {}
    build_recipes: set[tuple[str, str]] = set()
    external_image_keys: set[str] = set()
    source_tool_keys: set[str] = set()
    runtime_module_contracts: set[str] = set()
    release_inputs = deployment_release_input_specs_by_digest_key()
    for spec in DEPLOYMENT_IMAGE_SPECS:
        external_arguments = tuple(binding.build_argument for binding in spec.external_base_images)
        external_keys = tuple(binding.supply_chain_key for binding in spec.external_base_images)
        source_tool_arguments = tuple(binding.build_argument for binding in spec.source_tools)
        source_keys = tuple(binding.supply_chain_key for binding in spec.source_tools)
        all_build_arguments = (
            *external_arguments,
            *source_tool_arguments,
            *spec.build_source_environment_names,
        )
        build_environment_names = tuple(value.partition("=")[0] for value in spec.build_stage_environment)
        if (
            spec.role in result
            or spec.repository in repositories
            or (spec.dockerfile, spec.build_target) in build_recipes
            or (spec.dockerfile in dockerfile_ignores and dockerfile_ignores[spec.dockerfile] != spec.dockerignore)
            or (spec.dockerignore in dockerignore_files and dockerignore_files[spec.dockerignore] != spec.dockerfile)
            or spec.dockerignore != f"{spec.dockerfile}.dockerignore"
            or not is_canonical_deployment_repository_path(spec.dockerfile)
            or not is_canonical_deployment_repository_path(spec.dockerignore)
            or not is_canonical_container_stage_alias(spec.build_target)
            or len(external_arguments) != len(set(external_arguments))
            or len(source_tool_arguments) != len(set(source_tool_arguments))
            or len(all_build_arguments) != len(set(all_build_arguments))
            or len(build_environment_names) != len(set(build_environment_names))
            or any(
                not isinstance(value, str) or _CONTAINER_ENVIRONMENT_ASSIGNMENT_PATTERN.fullmatch(value) is None
                for value in spec.build_stage_environment
            )
            or any(key in external_image_keys for key in external_keys)
            or any(key in source_tool_keys for key in source_keys)
            or (
                spec.runtime_module_contract is not None
                and (
                    spec.runtime_module_contract in runtime_module_contracts
                    or not is_canonical_deployment_repository_path(spec.runtime_module_contract)
                )
            )
            or len(spec.runtime_application_input_digest_keys) != len(set(spec.runtime_application_input_digest_keys))
            or any(
                digest_key not in release_inputs or not release_inputs[digest_key].include_in_build_recipe
                for digest_key in spec.runtime_application_input_digest_keys
            )
            or (spec.runtime_application_input_digest_keys and spec.runtime_module_contract is None)
            or any(
                not binding.build_argument
                or not binding.supply_chain_key
                or (binding.toolchain_version_field is not None and not binding.toolchain_version_field)
                for binding in spec.external_base_images
            )
            or any(
                not binding.build_argument
                or not binding.supply_chain_key
                or not binding.source_reference_prefix
                or binding.source_reference_prefix != binding.source_reference_prefix.strip()
                or "${" in binding.source_reference_prefix
                for binding in spec.source_tools
            )
        ):
            raise RuntimeError("部署镜像角色、仓库、Dockerfile target 或供应链构建绑定未闭合")
        result[spec.role] = spec
        repositories.add(spec.repository)
        dockerfile_ignores[spec.dockerfile] = spec.dockerignore
        dockerignore_files[spec.dockerignore] = spec.dockerfile
        build_recipes.add((spec.dockerfile, spec.build_target))
        external_image_keys.update(external_keys)
        source_tool_keys.update(source_keys)
        if spec.runtime_module_contract is not None:
            runtime_module_contracts.add(spec.runtime_module_contract)
    common_build_identity_arguments = {
        input_spec.name
        for input_spec in DEPLOYMENT_INPUT_SPECS
        if input_spec.derived_value_kind in {"build_commit", "build_time", "build_recipe_digest"}
    }
    if len(common_build_identity_arguments) != 3:
        raise RuntimeError("部署镜像公共构建身份参数未闭合")
    for spec in result.values():
        declared_build_arguments = (
            *(binding.build_argument for binding in spec.external_base_images),
            *(binding.build_argument for binding in spec.source_tools),
            *spec.build_source_environment_names,
        )
        build_family_root_fields = (
            spec.build_family_root_role,
            spec.build_family_root_image_id_build_argument,
            spec.build_family_root_image_id_label,
        )
        if any(value is not None for value in build_family_root_fields) and (
            not all(isinstance(value, str) and value for value in build_family_root_fields)
            or spec.build_family_root_role not in result
            or spec.build_family_root_role == spec.role
            or spec.build_family_root_image_id_build_argument in declared_build_arguments
            or (
                spec.build_family_root_role is not None
                and bool(spec.build_source_environment_names or spec.external_base_images or spec.source_tools)
            )
        ):
            raise RuntimeError("部署镜像构建族根与身份绑定参数未闭合")
        if spec.build_family_root_role is not None:
            build_family_root_spec = result[spec.build_family_root_role]
            build_family_root_arguments = {
                *(binding.build_argument for binding in build_family_root_spec.external_base_images),
                *(binding.build_argument for binding in build_family_root_spec.source_tools),
                *build_family_root_spec.build_source_environment_names,
                *common_build_identity_arguments,
            }
            if (
                build_family_root_spec.dockerfile != spec.dockerfile
                or build_family_root_spec.dockerignore != spec.dockerignore
                or build_family_root_spec.build_family_root_role is not None
                or spec.build_family_root_image_id_build_argument in build_family_root_arguments
                or spec.build_family_root_image_id_label in DEPLOYMENT_IMAGE_COMMON_IDENTITY_LABELS
            ):
                raise RuntimeError("构建族成员必须绑定同一 Dockerfile 的根角色且身份参数不得覆盖根输入")
        if spec.compose_service == (spec.container_runtime is not None) or spec.compose_service is not (
            spec.compose_runtime is not None
        ):
            raise RuntimeError("服务镜像与离线镜像运行身份职责未闭合")
        if spec.validation_command is not None and (
            not spec.compose_service
            or not isinstance(spec.validation_command, tuple)
            or not spec.validation_command
            or any(not isinstance(argument, str) or not argument for argument in spec.validation_command)
        ):
            raise RuntimeError("部署镜像验收命令与服务镜像职责未闭合")
        if spec.runtime_module_contract is not None and (
            spec.runtime_validation_command is None or spec.runtime_validation_command[-1] != "--help"
        ):
            raise RuntimeError("角色运行镜像必须登记可执行的只读 --help 验收入口")
    compose_service_roles = tuple(spec.role for spec in result.values() if spec.compose_service)
    if compose_service_roles != DEPLOYMENT_SERVICE_ROLES:
        raise RuntimeError("部署服务职责闭集未与 Compose 镜像规格保持同序")
    DEPLOYMENT_BUILD_RECIPE_SPEC.build_source_environment_names(
        tuple(result.values()),
        DEPLOYMENT_INPUT_SPECS,
    )
    return result


def deployment_external_image_bindings_by_key() -> (
    dict[
        str,
        DeploymentExternalImageBinding,
    ]
):
    """从镜像目录派生供应链键到 Docker 构建参数的唯一映射。

    返回:
        dict[str, DeploymentExternalImageBinding]: 以供应链锁定键索引的外部镜像绑定。
    """

    specs = deployment_image_specs_by_role()
    return {binding.supply_chain_key: binding for spec in specs.values() for binding in spec.external_base_images}


def deployment_source_tool_bindings_by_key() -> (
    dict[
        str,
        DeploymentSourceToolBinding,
    ]
):
    """从镜像目录派生源码工具键到 Docker 构建参数的唯一映射。

    返回:
        dict[str, DeploymentSourceToolBinding]: 以供应链锁定键索引的源码工具绑定。
    """

    specs = deployment_image_specs_by_role()
    return {binding.supply_chain_key: binding for spec in specs.values() for binding in spec.source_tools}


__all__ = [
    "CONTAINER_EXECUTION_OUTPUT_MAX_BYTES_V1",
    "DeploymentServiceRole",
    "OPERATOR_ENTRY_ARGUMENT",
    "OPERATOR_CONTRACT_PROBE_ARGUMENT",
    "OPERATOR_CONTRACT_PROBE_OUTPUT",
    "DEPLOYMENT_SERVICE_ROLES",
    "DEPLOYMENT_IMAGE_BUILD_COMMIT_LABEL",
    "DEPLOYMENT_IMAGE_BUILD_TIME_LABEL",
    "DEPLOYMENT_IMAGE_ROLE_LABEL",
    "DEPLOYMENT_IMAGE_RECIPE_DIGEST_LABEL",
    "DEPLOYMENT_IMAGE_COMMON_IDENTITY_LABELS",
    "DeploymentExternalImageBinding",
    "DeploymentSourceToolBinding",
    "DeploymentContainerRuntimeSpec",
    "DeploymentTmpfsMountSpec",
    "DeploymentHealthcheckSpec",
    "DeploymentLogSpec",
    "DEPLOYMENT_LOG_SPEC",
    "BACKEND_DEPLOYMENT_LOG_SPEC",
    "DeploymentComposeRuntimeSpec",
    "DeploymentContainerFilesystemSpec",
    "DeploymentGatewayCommandSpec",
    "DeploymentImageSpec",
    "DeploymentBuildRecipeSpec",
    "DEPLOYMENT_CONTAINER_FILESYSTEM",
    "DEPLOYMENT_GATEWAY_COMMAND_SPEC",
    "DEPLOYMENT_IMAGE_SPECS",
    "DEPLOYMENT_BUILD_RECIPE_SPEC",
    "DEPLOYMENT_BACKEND_DEPENDENCY_CONTEXT",
    "DEPLOYMENT_BACKEND_DEPENDENCY_ROOT",
    "DEPLOYMENT_SOURCE_DEPENDENCY_CONTEXT",
    "deployment_image_specs_by_role",
    "deployment_external_image_bindings_by_key",
    "deployment_source_tool_bindings_by_key",
    "is_canonical_container_stage_alias",
]
