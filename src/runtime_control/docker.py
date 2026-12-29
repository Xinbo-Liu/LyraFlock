"""提供本机 Docker 命令、容器规格与精确生命周期回读控制。"""

from __future__ import annotations

import errno
import hashlib
import json
import os
import re
import select
import subprocess
import time
from collections.abc import Callable, Mapping, Sequence
from contextlib import suppress
from dataclasses import dataclass
from datetime import UTC, datetime
from decimal import Decimal, InvalidOperation
from enum import StrEnum
from ipaddress import IPv4Address
from math import ceil
from pathlib import Path, PurePosixPath
from types import MappingProxyType
from typing import BinaryIO, Final

from agent_contracts.deployment.container import CONTAINER_EXECUTION_OUTPUT_MAX_BYTES_V1
from agent_contracts.deployment.oci import (
    ContainerImageIdentityError,
    LocalLinuxAmd64ImageLockV1,
    verify_local_linux_amd64_image_v1,
)
from agent_contracts.deployment.runtime_layout import HOST_CONTROL_SECURE_PATH_V1
from host_filesystem.file_identity import is_host_absolute_path_v1
from runtime_control.container_identity import is_full_docker_container_id_v1 as _is_full_docker_container_id_v1

_SAFE_NAME: Final[re.Pattern[str]] = re.compile(r"[a-z0-9][a-z0-9_.-]{0,127}")
_SAFE_LABEL_NAMESPACE: Final[re.Pattern[str]] = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,126}\.")
_ENVIRONMENT_KEY: Final[re.Pattern[str]] = re.compile(r"[A-Z_][A-Z0-9_]{0,63}")
_MEMORY_LIMIT: Final[re.Pattern[str]] = re.compile(r"([1-9][0-9]*)(KiB|MiB|GiB)")
_MAXIMUM_COMMAND_OUTPUT_BYTES: Final[int] = CONTAINER_EXECUTION_OUTPUT_MAX_BYTES_V1
_LOCAL_DOCKER_SOCKET_PATHS_V1: Final[frozenset[str]] = frozenset({"/run/docker.sock", "/var/run/docker.sock"})
_LOCAL_DOCKER_SOCKET: Final[Path] = Path("/var/run/docker.sock")
_LOCAL_DOCKER_HOST: Final[str] = f"unix://{_LOCAL_DOCKER_SOCKET.as_posix()}"
# /proc/self/fd 只允许内核暴露非负整数 FD；该路径不可能被用户配置文件占用。
_EMPTY_DOCKER_CONFIG_ROOT: Final[str] = "/proc/self/fd/-1"
_LOCAL_DOCKER_CLIENT_ENVIRONMENT: Final[Mapping[str, str]] = MappingProxyType(
    {
        "DOCKER_CONFIG": _EMPTY_DOCKER_CONFIG_ROOT,
        "DOCKER_HOST": _LOCAL_DOCKER_HOST,
        "PATH": HOST_CONTROL_SECURE_PATH_V1,
    }
)
_LOCKED_LOG_CONFIG_V1: Final[Mapping[str, object]] = MappingProxyType(
    {
        "Type": "local",
        "Config": MappingProxyType({"max-size": "20m", "max-file": "5"}),
    }
)
_DOCKER_SUBCOMMANDS_V1: Final[frozenset[str]] = frozenset(
    {"create", "image", "inspect", "logs", "network", "ps", "rm", "start", "stop", "wait"}
)

type DockerCommandRunnerV1 = Callable[
    [Sequence[str], int, bool],
    subprocess.CompletedProcess[str],
]


class DockerExecutorFailure(RuntimeError):
    """描述可由上层映射为自身失败合同的 Docker 执行失败。"""

    def __init__(self, failure_code: str) -> None:
        """保留稳定失败码且避免把 Docker 输出泄露给上层。

        参数:
            failure_code（str）表示可由调用方映射的稳定失败码。
        """

        super().__init__(failure_code)
        self.failure_code = failure_code


@dataclass(frozen=True, slots=True)
class DockerCommandV1:
    """固定 Docker 可执行文件与已登记子命令组成的封闭 argv。"""

    docker_binary: Path
    argv: tuple[str, ...]

    def __post_init__(self) -> None:
        """拒绝非绝对 Docker 路径、未登记子命令和含控制字符的参数。"""

        if (
            not isinstance(self.docker_binary, Path)
            or not is_host_absolute_path_v1(self.docker_binary)
            or type(self.argv) is not tuple
            or len(self.argv) < 2
            or self.argv[0] != os.fspath(self.docker_binary)
            or self.argv[1] not in _DOCKER_SUBCOMMANDS_V1
            or any(not isinstance(item, str) or not item or _has_control_character_v1(item) for item in self.argv)
        ):
            raise DockerExecutorFailure("command_contract_invalid")


def _docker_command_v1(docker_binary: Path, arguments: Sequence[str]) -> DockerCommandV1:
    """从配置的绝对 Docker 路径收窄为固定子命令命令值。"""

    return DockerCommandV1(docker_binary=docker_binary, argv=tuple(arguments))


@dataclass(frozen=True, slots=True)
class DockerExecutionGuardV1:
    """把一次 Docker CLI 调用绑定到绝对 boot-time 截止值和父生命周期 FD。"""

    deadline_boottime_ns: int
    lifecycle_descriptors: tuple[int, ...]

    def __post_init__(self) -> None:
        """核验绝对截止值及不可重复的父生命周期描述符。"""

        if (
            type(self.deadline_boottime_ns) is not int
            or self.deadline_boottime_ns <= 0
            or type(self.lifecycle_descriptors) is not tuple
            or not self.lifecycle_descriptors
            or any(type(descriptor) is not int or descriptor < 0 for descriptor in self.lifecycle_descriptors)
            or len(set(self.lifecycle_descriptors)) != len(self.lifecycle_descriptors)
        ):
            raise ValueError("Docker execution guard 无效")


class DockerNetworkModeV1(StrEnum):
    """闭集表示静态地址网络或冻结内容任务要求的无网络模式。"""

    STATIC_ADDRESSES = "static_addresses"
    NONE = "none"


class DockerClientEnvironmentV1(StrEnum):
    """Docker CLI 进程可用的本机 Unix socket 环境闭集。"""

    LOCAL_UNIX_SOCKET = "local_unix_socket"

    @property
    def daemon_socket_path_v1(self) -> Path:
        """返回该闭集实际连接且必须由调用方验真的 Docker socket。

        返回:
            Path: 固定的本机 Docker Unix socket 路径。
        """

        return _LOCAL_DOCKER_SOCKET

    def subprocess_environment_v1(self) -> Mapping[str, str]:
        """返回不读取用户 context、TLS、代理或远端 endpoint 的全新环境。

        返回:
            Mapping[str, str]: 仅允许本机 Unix socket 的子进程环境。
        """

        return _LOCAL_DOCKER_CLIENT_ENVIRONMENT

    @property
    def daemon_socket_paths_v1(self) -> frozenset[str]:
        """返回必须禁止作为业务 bind mount 的本机 Docker socket 等价路径闭集。"""

        return _LOCAL_DOCKER_SOCKET_PATHS_V1


class DockerEntrypointResolutionV1(StrEnum):
    """明确区分绝对入口和由镜像 PATH 解析的固定可执行名。"""

    ABSOLUTE_PATH = "absolute_path"
    IMAGE_PATH = "image_path"


@dataclass(frozen=True, slots=True)
class DockerNetworkPlanV1:
    """一个容器在 create/inspect 全周期使用的精确网络计划。"""

    mode: DockerNetworkModeV1
    network_addresses: tuple[tuple[str, str], ...] = ()

    def __post_init__(self) -> None:
        """把无网络或唯一静态地址集合校验为不可歧义的网络计划。"""

        if not isinstance(self.mode, DockerNetworkModeV1) or type(self.network_addresses) is not tuple:
            raise ValueError("Docker network plan 无效")
        if self.mode is DockerNetworkModeV1.NONE:
            if self.network_addresses:
                raise ValueError("network none 不得包含网络地址")
            return
        if not self.network_addresses:
            raise ValueError("静态网络计划不得为空")
        names: set[str] = set()
        addresses: set[str] = set()
        for item in self.network_addresses:
            if type(item) is not tuple or len(item) != 2:
                raise ValueError("Docker network address 无效")
            network_name, address = item
            if not isinstance(network_name, str) or not isinstance(address, str):
                raise ValueError("Docker network address 无效")
            try:
                canonical_address = str(IPv4Address(address))
            except ValueError:
                raise ValueError("Docker network address 无效") from None
            if (
                _SAFE_NAME.fullmatch(network_name) is None
                or canonical_address != address
                or network_name in names
                or address in addresses
            ):
                raise ValueError("Docker network address 无效")
            names.add(network_name)
            addresses.add(address)

    @classmethod
    def static_addresses_v1(
        cls,
        network_addresses: Sequence[tuple[str, str]],
    ) -> DockerNetworkPlanV1:
        """形成至少一项的静态网络地址计划。

        参数:
            network_addresses（Sequence[tuple[str, str]]）表示网络名与规范 IPv4 地址序列。

        返回:
            DockerNetworkPlanV1: 经过去重和格式校验的静态网络计划。
        """

        return cls(
            mode=DockerNetworkModeV1.STATIC_ADDRESSES,
            network_addresses=tuple(network_addresses),
        )

    @classmethod
    def none_v1(cls) -> DockerNetworkPlanV1:
        """形成 Docker 原生 `--network none` 计划。

        返回:
            DockerNetworkPlanV1: 不连接任何宿主网络的计划。
        """

        return cls(mode=DockerNetworkModeV1.NONE)

    def create_arguments_v1(self) -> tuple[str, ...]:
        """返回只能用于 `docker create` 的网络参数。

        返回:
            tuple[str, ...]: 固定网络模式及首个网络地址参数。
        """

        if self.mode is DockerNetworkModeV1.NONE:
            return ("--network", "none")
        network_name, address = self.network_addresses[0]
        return ("--network", network_name, "--ip", address)

    def matches_inspect_networks_v1(
        self,
        networks: object,
        *,
        lifecycle: DockerContainerLifecycleV1,
    ) -> bool:
        """按 Docker 生命周期核对静态请求地址或运行态实际地址。

        参数:
            networks（object）表示 Docker inspect 返回的网络对象。
            lifecycle（DockerContainerLifecycleV1）表示核验时的容器生命周期。

        返回:
            bool: 网络对象与计划逐项一致时为真。
        """

        if not isinstance(lifecycle, DockerContainerLifecycleV1) or not isinstance(networks, Mapping):
            return False
        expected = {"none": ""} if self.mode is DockerNetworkModeV1.NONE else dict(self.network_addresses)
        if set(networks) != set(expected):
            return False
        for network_name, expected_address in expected.items():
            details = networks.get(network_name)
            if not isinstance(details, Mapping):
                return False
            assigned_address = details.get("IPAddress")
            ipam = details.get("IPAMConfig")
            requested_ipv6_address = ipam.get("IPv6Address") if isinstance(ipam, Mapping) else None
            link_local_addresses = ipam.get("LinkLocalIPs") if isinstance(ipam, Mapping) else None
            driver_options = details.get("DriverOpts")
            gateway_priority = details.get("GwPriority")
            if (
                requested_ipv6_address not in {None, ""}
                or details.get("GlobalIPv6Address") not in {None, ""}
                or link_local_addresses not in (None, [])
                or driver_options is not None
                and (not isinstance(driver_options, Mapping) or bool(driver_options))
                or gateway_priority is not None
                and (type(gateway_priority) is not int or gateway_priority != 0)
            ):
                return False
            if self.mode is DockerNetworkModeV1.NONE:
                if ipam is not None or assigned_address != "":
                    return False
                continue
            if not isinstance(ipam, Mapping) or ipam.get("IPv4Address") != expected_address:
                return False
            if lifecycle in {DockerContainerLifecycleV1.CREATED, DockerContainerLifecycleV1.EXITED}:
                if assigned_address != "":
                    return False
            elif lifecycle is DockerContainerLifecycleV1.RUNNING and assigned_address != expected_address:
                return False
        return True


@dataclass(frozen=True, slots=True)
class DockerBindMountV1:
    """Docker bind mount 的已解析宿主源、容器目标与写权限。"""

    source: Path
    target: str
    writable: bool

    def __post_init__(self) -> None:
        """核验 bind 源、目标、只读性与传播约束。"""

        source_text = os.fspath(self.source) if isinstance(self.source, Path) else ""
        target_path = PurePosixPath(self.target) if isinstance(self.target, str) else None
        if (
            not isinstance(self.source, Path)
            or not is_host_absolute_path_v1(self.source)
            or ".." in self.source.parts
            or target_path is None
            or not target_path.is_absolute()
            or self.target == "/"
            or str(target_path) != self.target
            or type(self.writable) is not bool
            or "," in source_text + self.target
            or source_text.replace("\\", "/") in DockerClientEnvironmentV1.LOCAL_UNIX_SOCKET.daemon_socket_paths_v1
            or self.target in DockerClientEnvironmentV1.LOCAL_UNIX_SOCKET.daemon_socket_paths_v1
        ):
            raise ValueError("Docker bind mount 无效")

    @property
    def create_option_v1(self) -> str:
        """返回不允许传播 Docker socket 的固定 bind 参数。

        返回:
            str: 可直接交给 `docker create --mount` 的规范选项。
        """

        option = f"type=bind,src={os.fspath(self.source)},dst={self.target}," "bind-propagation=rprivate"
        return option if self.writable else option + ",readonly"


class DockerTmpfsTargetV1(StrEnum):
    """受控容器允许使用的 tmpfs 目标闭集。"""

    TEMPORARY = "/tmp"
    WORKSPACE = "/work"


class DockerTmpfsModeV1(StrEnum):
    """受控容器允许使用的 tmpfs 根目录模式闭集。"""

    OWNER_ONLY = "0700"


class DockerTmpfsOptionV1(StrEnum):
    """Docker tmpfs 必需的安全挂载选项，声明顺序即规范顺序。"""

    NODEV = "nodev"
    NOEXEC = "noexec"
    NOSUID = "nosuid"


_TMPFS_TARGET_ORDER_V1: Final[Mapping[DockerTmpfsTargetV1, int]] = MappingProxyType(
    {target: index for index, target in enumerate(DockerTmpfsTargetV1)}
)


@dataclass(frozen=True, slots=True)
class DockerTmpfsMountV1:
    """一个目标、容量、属主、模式和有序选项均已类型化的 tmpfs。"""

    target: DockerTmpfsTargetV1
    size_mib: int
    uid: int
    gid: int
    mode: DockerTmpfsModeV1
    options: tuple[DockerTmpfsOptionV1, ...]

    def __post_init__(self) -> None:
        """核验 tmpfs 目标、容量、权限与执行选项闭集。"""

        options = self.options if type(self.options) is tuple else ()
        if (
            type(self.target) is not DockerTmpfsTargetV1
            or type(self.size_mib) is not int
            or not 0 < self.size_mib <= 1_048_576
            or type(self.uid) is not int
            or not 0 <= self.uid <= (1 << 31) - 1
            or type(self.gid) is not int
            or not 0 <= self.gid <= (1 << 31) - 1
            or type(self.mode) is not DockerTmpfsModeV1
            or type(self.options) is not tuple
            or any(type(option) is not DockerTmpfsOptionV1 for option in options)
            or options != tuple(DockerTmpfsOptionV1)
        ):
            raise ValueError("Docker tmpfs mount 无效")

    @property
    def create_option_v1(self) -> str:
        """返回与 inspect `HostConfig.Tmpfs` 逐字比对的固定选项。

        返回:
            str: 可直接交给 `docker create --tmpfs` 的规范选项。
        """

        option_text = ",".join(option.value for option in self.options)
        return f"rw,{option_text},size={self.size_mib}m,mode={self.mode.value}," f"uid={self.uid},gid={self.gid}"


@dataclass(frozen=True, slots=True)
class DockerContainerSpecV1:
    """一次性受控容器在 create 与 inspect 间必须完全一致的基础设施规格。"""

    image_reference: str
    entrypoint: tuple[str, ...]
    uid: int
    gid: int
    cpu_limit: str
    memory_limit: str
    pids_limit: int
    tmpfs_mounts: tuple[DockerTmpfsMountV1, ...]
    labels: Mapping[str, str]
    managed_label_fields: frozenset[str]
    mounts: tuple[DockerBindMountV1, ...]
    environment: tuple[tuple[str, str], ...]
    single_environment_keys: frozenset[str]
    forbidden_environment_keys: frozenset[str]
    network_plan: DockerNetworkPlanV1
    container_name: str | None = None
    entrypoint_resolution: DockerEntrypointResolutionV1 = DockerEntrypointResolutionV1.ABSOLUTE_PATH
    exclusive_label_namespaces: tuple[str, ...] = ()
    inherited_image_label_fields: frozenset[str] = frozenset()
    added_capabilities: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        """校验容器创建规格的身份、资源、挂载、环境与命令闭集。"""

        labels = dict(self.labels) if isinstance(self.labels, Mapping) else {}
        environment = self.environment if type(self.environment) is tuple else ()
        environment_shape_valid = all(type(item) is tuple and len(item) == 2 for item in environment)
        environment_keys = (
            [item[0] for item in environment if isinstance(item[0], str)] if environment_shape_valid else []
        )
        if (
            not isinstance(self.image_reference, str)
            or not self.image_reference
            or _has_control_character_v1(self.image_reference)
            or type(self.entrypoint) is not tuple
            or not self.entrypoint
            or not isinstance(self.entrypoint_resolution, DockerEntrypointResolutionV1)
            or (
                self.entrypoint_resolution is DockerEntrypointResolutionV1.ABSOLUTE_PATH
                and not self.entrypoint[0].startswith("/")
            )
            or (
                self.entrypoint_resolution is DockerEntrypointResolutionV1.IMAGE_PATH
                and _SAFE_NAME.fullmatch(self.entrypoint[0]) is None
            )
            or any(not isinstance(item, str) or not item or _has_control_character_v1(item) for item in self.entrypoint)
            or type(self.uid) is not int
            or not 0 <= self.uid <= (1 << 31) - 1
            or type(self.gid) is not int
            or not 0 <= self.gid <= (1 << 31) - 1
            or type(self.pids_limit) is not int
            or not 0 < self.pids_limit <= 1_048_576
            or type(self.tmpfs_mounts) is not tuple
            or any(type(mount) is not DockerTmpfsMountV1 for mount in self.tmpfs_mounts)
            or len({mount.target for mount in self.tmpfs_mounts}) != len(self.tmpfs_mounts)
            or tuple(sorted(self.tmpfs_mounts, key=lambda mount: _TMPFS_TARGET_ORDER_V1[mount.target]))
            != self.tmpfs_mounts
            or type(self.managed_label_fields) is not frozenset
            or set(labels) != self.managed_label_fields
            or any(
                not isinstance(key, str)
                or not key
                or not isinstance(value, str)
                or not value
                or _has_control_character_v1(key + value)
                for key, value in labels.items()
            )
            or type(self.mounts) is not tuple
            or any(not isinstance(mount, DockerBindMountV1) for mount in self.mounts)
            or len({mount.target for mount in self.mounts}) != len(self.mounts)
            or {mount.target for mount in self.mounts}.intersection(tmpfs.target.value for tmpfs in self.tmpfs_mounts)
            or type(self.environment) is not tuple
            or not environment_shape_valid
            or any(
                not isinstance(key, str)
                or not isinstance(value, str)
                or _ENVIRONMENT_KEY.fullmatch(key) is None
                or not value
                or _has_control_character_v1(value)
                for key, value in environment
            )
            or len(set(environment_keys)) != len(environment_keys)
            or type(self.single_environment_keys) is not frozenset
            or not self.single_environment_keys.issubset(environment_keys)
            or type(self.forbidden_environment_keys) is not frozenset
            or set(environment_keys).intersection(self.forbidden_environment_keys)
            or not isinstance(self.network_plan, DockerNetworkPlanV1)
            or (
                self.container_name is not None
                and (not isinstance(self.container_name, str) or _SAFE_NAME.fullmatch(self.container_name) is None)
            )
            or type(self.exclusive_label_namespaces) is not tuple
            or any(
                not isinstance(namespace, str)
                or _SAFE_LABEL_NAMESPACE.fullmatch(namespace) is None
                for namespace in self.exclusive_label_namespaces
            )
            or len(set(self.exclusive_label_namespaces)) != len(self.exclusive_label_namespaces)
            or tuple(sorted(self.exclusive_label_namespaces)) != self.exclusive_label_namespaces
            or any(
                not any(key.startswith(namespace) for key in labels)
                for namespace in self.exclusive_label_namespaces
            )
            or type(self.inherited_image_label_fields) is not frozenset
            or self.added_capabilities not in ((), ("DAC_OVERRIDE",))
            or (self.added_capabilities and (self.uid != 0 or self.gid != 0))
            or bool(set(labels).intersection(self.inherited_image_label_fields))
            or any(
                not isinstance(key, str)
                or not key
                or _has_control_character_v1(key)
                or not any(key.startswith(namespace) for namespace in self.exclusive_label_namespaces)
                for key in self.inherited_image_label_fields
            )
        ):
            raise ValueError("Docker container spec 无效")
        docker_cpu_nano_v1(self.cpu_limit)
        docker_memory_bytes_v1(self.memory_limit)
        object.__setattr__(self, "labels", MappingProxyType(labels))


class DockerContainerLifecycleV1(StrEnum):
    """不解释业务成功的 Docker 容器生命周期。"""

    CREATED = "created"
    RUNNING = "running"
    EXITED = "exited"


@dataclass(frozen=True, slots=True)
class DockerContainerObservationV1:
    """一次有界 inspect 所得到的容器生命周期事实。"""

    lifecycle: DockerContainerLifecycleV1
    started_at: datetime | None
    completed_at: datetime | None
    exit_code: int | None


class PosixBoundedDockerExecutorV1:
    """只执行绝对 Docker argv，并精确回读安全 profile 与网络。"""

    def __init__(
        self,
        *,
        docker_binary: Path,
        command_runner: DockerCommandRunnerV1 | None = None,
        client_environment: DockerClientEnvironmentV1 = DockerClientEnvironmentV1.LOCAL_UNIX_SOCKET,
    ) -> None:
        """绑定绝对 Docker CLI、受控运行器和本机 Unix socket 环境。

        参数:
            docker_binary（Path）表示经过调用方配置的绝对 Docker CLI 路径。
            command_runner（DockerCommandRunnerV1 | None）表示仅供受控测试替换的同步命令运行器。
            client_environment（DockerClientEnvironmentV1）表示允许使用的 Docker 客户端环境闭集。
        """

        if not isinstance(docker_binary, Path) or not is_host_absolute_path_v1(docker_binary):
            raise ValueError("Docker binary 必须为绝对 Path")
        if command_runner is not None and not callable(command_runner):
            raise ValueError("Docker command runner 无效")
        if not isinstance(client_environment, DockerClientEnvironmentV1):
            raise ValueError("Docker client environment 无效")
        self._docker = docker_binary
        self._run_override = command_runner
        self._client_environment = client_environment
        self._image_declared_volume_targets: dict[str, frozenset[str]] = {}

    @property
    def docker_binary_v1(self) -> Path:
        """返回构造时已验证的绝对 Docker CLI 路径。

        返回:
            Path: 当前执行器唯一允许调用的 Docker CLI。
        """

        return self._docker

    @property
    def client_environment_v1(self) -> DockerClientEnvironmentV1:
        """返回 Docker CLI 使用的闭集宿主环境 profile。

        返回:
            DockerClientEnvironmentV1: 当前执行器的本机客户端环境。
        """

        return self._client_environment

    def run(
        self,
        arguments: Sequence[str],
        timeout_seconds: int,
        check: bool,
    ) -> subprocess.CompletedProcess[str]:
        """执行有界绝对 argv；错误不包含 Docker stderr。

        参数:
            arguments（Sequence[str]）表示必须以已绑定 Docker CLI 开头的参数序列。
            timeout_seconds（int）表示同步调用的正整数超时秒数。
            check（bool）表示是否把非零退出码映射为稳定失败。

        返回:
            subprocess.CompletedProcess[str]: 已限制输出大小的命令结果。
        """

        normalized = tuple(arguments)
        if (
            not normalized
            or normalized[0] != os.fspath(self._docker)
            or any(not isinstance(item, str) or not item or _has_control_character_v1(item) for item in normalized)
            or type(timeout_seconds) is not int
            or timeout_seconds <= 0
            or type(check) is not bool
        ):
            raise DockerExecutorFailure("command_contract_invalid")
        command = _docker_command_v1(self._docker, normalized)
        if self._run_override is not None:
            result = self._run_override(command.argv, timeout_seconds, check)
        else:
            if not hasattr(time, "CLOCK_BOOTTIME"):
                raise DockerExecutorFailure("runtime_unavailable")
            try:
                result = _run_bounded_command_v1(
                    command,
                    deadline_boottime_ns=time.clock_gettime_ns(time.CLOCK_BOOTTIME)
                    + timeout_seconds * 1_000_000_000,
                    lifecycle_descriptors=(),
                    client_environment=self._client_environment,
                )
            except DockerExecutorFailure as failure:
                if failure.failure_code == "command_deadline_exhausted":
                    raise DockerExecutorFailure("runtime_unavailable") from None
                raise
            # 普通调用统一换行；受管调用按原始 UTF-8 回读。
            result.stdout = result.stdout.replace("\r\n", "\n").replace("\r", "\n")
            result.stderr = result.stderr.replace("\r\n", "\n").replace("\r", "\n")
        return _require_command_result_v1(result, check=check)

    def run_guarded(
        self,
        arguments: Sequence[str],
        *,
        guard: DockerExecutionGuardV1,
        check: bool,
    ) -> subprocess.CompletedProcess[str]:
        """不轮询地同时等待 CLI 退出、父 FD HUP/ERR 和绝对 boot-time 截止值。

        参数:
            arguments（Sequence[str]）表示必须以已绑定 Docker CLI 开头的参数序列。
            guard（DockerExecutionGuardV1）表示绝对截止值与父生命周期描述符。
            check（bool）表示是否把非零退出码映射为稳定失败。

        返回:
            subprocess.CompletedProcess[str]: 已限制输出大小的命令结果。
        """

        normalized = tuple(arguments)
        if (
            not normalized
            or normalized[0] != os.fspath(self._docker)
            or any(not isinstance(item, str) or not item or _has_control_character_v1(item) for item in normalized)
            or not isinstance(guard, DockerExecutionGuardV1)
            or type(check) is not bool
        ):
            raise DockerExecutorFailure("command_contract_invalid")
        command = _docker_command_v1(self._docker, normalized)
        _require_command_live_v1(guard.deadline_boottime_ns, guard.lifecycle_descriptors)
        if self._run_override is not None:
            remaining_seconds = _guard_remaining_whole_seconds_v1(guard)
            result = self._run_override(command.argv, remaining_seconds, check)
            _require_command_live_v1(guard.deadline_boottime_ns, guard.lifecycle_descriptors)
        else:
            result = _run_bounded_command_v1(
                command,
                deadline_boottime_ns=guard.deadline_boottime_ns,
                lifecycle_descriptors=guard.lifecycle_descriptors,
                client_environment=self._client_environment,
            )
        return _require_command_result_v1(result, check=check)

    def _run_selected_v1(
        self,
        arguments: Sequence[str],
        timeout_seconds: int,
        check: bool,
        *,
        guard: DockerExecutionGuardV1 | None,
    ) -> subprocess.CompletedProcess[str]:
        if guard is None:
            return self.run(arguments, timeout_seconds, check)
        return self.run_guarded(arguments, guard=guard, check=check)

    def verify_networks(self, plan: DockerNetworkPlanV1) -> bool:
        """证明静态网络均存在；network none 不需要宿主网络对象。

        参数:
            plan（DockerNetworkPlanV1）表示待核验的封闭网络计划。

        返回:
            bool: 所需网络均可由 daemon 精确读取时为真。
        """

        if not isinstance(plan, DockerNetworkPlanV1):
            raise DockerExecutorFailure("container_spec_invalid")
        for network_name, _address in plan.network_addresses:
            result = self.run(
                (os.fspath(self._docker), "network", "inspect", network_name),
                30,
                False,
            )
            if result.returncode != 0:
                return False
        return True

    def create_command(self, spec: DockerContainerSpecV1) -> tuple[str, ...]:
        """生成无端口、无设备和无 Docker socket 的类型化 create argv。

        参数:
            spec（DockerContainerSpecV1）表示已校验的容器创建规格。

        返回:
            tuple[str, ...]: 固定 Docker CLI 开头的 create 参数。
        """

        if not isinstance(spec, DockerContainerSpecV1):
            raise DockerExecutorFailure("container_spec_invalid")
        command = [
            os.fspath(self._docker),
            "create",
            "--pull",
            "never",
            "--log-driver",
            "local",
            "--log-opt",
            "max-size=20m",
            "--log-opt",
            "max-file=5",
        ]
        if spec.container_name is not None:
            command.extend(("--name", spec.container_name))
        command.extend(
            [
                "--runtime",
                "runc",
                "--user",
                f"{spec.uid}:{spec.gid}",
                "--cpus",
                spec.cpu_limit,
                "--memory",
                spec.memory_limit,
                "--pids-limit",
                str(spec.pids_limit),
                "--read-only",
                "--cap-drop",
                "ALL",
                "--security-opt",
                "no-new-privileges",
                "--restart",
                "no",
                "--init",
                *spec.network_plan.create_arguments_v1(),
            ]
        )
        for tmpfs in spec.tmpfs_mounts:
            command.extend(("--tmpfs", f"{tmpfs.target.value}:{tmpfs.create_option_v1}"))
        for capability in spec.added_capabilities:
            command.extend(("--cap-add", capability))
        for key, value in spec.environment:
            command.extend(("--env", f"{key}={value}"))
        for key in sorted(spec.labels):
            command.extend(("--label", f"{key}={spec.labels[key]}"))
        for mount in spec.mounts:
            command.extend(("--mount", mount.create_option_v1))
        command.extend(("--entrypoint", spec.entrypoint[0], spec.image_reference))
        command.extend(spec.entrypoint[1:])
        return tuple(command)

    def create(
        self,
        spec: DockerContainerSpecV1,
        *,
        guard: DockerExecutionGuardV1 | None = None,
    ) -> str:
        """先证明镜像声明卷均被显式覆盖，再执行一次有界 create。

        参数:
            spec（DockerContainerSpecV1）表示已校验的容器创建规格。
            guard（DockerExecutionGuardV1 | None）表示可选父生命周期执行约束。

        返回:
            str: Docker 返回并经格式校验的完整容器标识。
        """

        self.require_image_volume_targets_covered(spec, guard=guard)
        container_id = self._run_selected_v1(
            self.create_command(spec),
            30,
            True,
            guard=guard,
        ).stdout.strip()
        if not _is_full_docker_container_id_v1(container_id):
            raise DockerExecutorFailure("container_create_result_invalid")
        return container_id

    def require_image_volume_targets_covered(
        self,
        spec: DockerContainerSpecV1,
        *,
        guard: DockerExecutionGuardV1 | None = None,
    ) -> None:
        """在 create 前证明镜像 VOLUME 不会隐式创建匿名卷。

        参数:
            spec（DockerContainerSpecV1）表示待创建容器的完整规格。
            guard（DockerExecutionGuardV1 | None）表示可选父生命周期执行约束。
        """

        if not isinstance(spec, DockerContainerSpecV1):
            raise DockerExecutorFailure("container_spec_invalid")
        declared_targets = self._image_declared_volume_targets.get(spec.image_reference)
        if declared_targets is None:
            inspected = self._run_selected_v1(
                (os.fspath(self._docker), "image", "inspect", spec.image_reference),
                30,
                True,
                guard=guard,
            )
            try:
                _repository, separator, manifest_digest = spec.image_reference.rpartition("@")
                if separator != "@" or inspected.stderr:
                    raise ValueError("image inspection")
                verify_local_linux_amd64_image_v1(
                    LocalLinuxAmd64ImageLockV1(
                        immutable_reference=spec.image_reference,
                        linux_amd64_manifest_digest=manifest_digest,
                    ),
                    inspected.stdout,
                )
                row = json.loads(inspected.stdout)[0]
                config = row["Config"]
                volumes = config.get("Volumes")
                if volumes is None:
                    declared_targets = frozenset()
                elif (
                    not isinstance(volumes, Mapping)
                    or len(volumes) > 256
                    or any(
                        not isinstance(target, str)
                        or target == "/"
                        or str(PurePosixPath(target)) != target
                        or not PurePosixPath(target).is_absolute()
                        or not isinstance(value, Mapping)
                        or bool(value)
                        for target, value in volumes.items()
                    )
                ):
                    raise ValueError("image volume declaration")
                else:
                    declared_targets = frozenset(volumes)
            except (
                AttributeError,
                ContainerImageIdentityError,
                IndexError,
                KeyError,
                TypeError,
                ValueError,
            ):
                raise DockerExecutorFailure("container_profile_mismatch") from None
            self._image_declared_volume_targets[spec.image_reference] = declared_targets
        explicit_targets = {mount.target for mount in spec.mounts}
        explicit_targets.update(mount.target.value for mount in spec.tmpfs_mounts)
        if not declared_targets.issubset(explicit_targets):
            raise DockerExecutorFailure("container_profile_mismatch")

    def connect_secondary_networks(
        self,
        container_id: str,
        plan: DockerNetworkPlanV1,
    ) -> None:
        """只给已知完整 ID 连接静态计划中的后续网络。

        参数:
            container_id（str）表示已经创建的完整容器标识。
            plan（DockerNetworkPlanV1）表示包含后续静态网络的计划。
        """

        _require_container_id_v1(container_id)
        if not isinstance(plan, DockerNetworkPlanV1):
            raise DockerExecutorFailure("container_spec_invalid")
        for network_name, address in plan.network_addresses[1:]:
            self.run(
                (
                    os.fspath(self._docker),
                    "network",
                    "connect",
                    "--ip",
                    address,
                    network_name,
                    container_id,
                ),
                30,
                True,
            )

    def verify_created(
        self,
        container_id: str,
        spec: DockerContainerSpecV1,
        *,
        expected_network_plan: DockerNetworkPlanV1 | None = None,
        guard: DockerExecutionGuardV1 | None = None,
    ) -> None:
        """启动前精确核对完整 ID、资源、权限、挂载、环境和网络。

        参数:
            container_id（str）表示待核验的完整容器标识。
            spec（DockerContainerSpecV1）表示创建时承诺的容器规格。
            expected_network_plan（DockerNetworkPlanV1 | None）表示可选的最终网络计划。
            guard（DockerExecutionGuardV1 | None）表示可选父生命周期执行约束。
        """

        _require_container_id_v1(container_id)
        if not isinstance(spec, DockerContainerSpecV1):
            raise DockerExecutorFailure("container_spec_invalid")
        selected_network_plan = spec.network_plan if expected_network_plan is None else expected_network_plan
        if not isinstance(selected_network_plan, DockerNetworkPlanV1):
            raise DockerExecutorFailure("container_spec_invalid")
        result = self._run_selected_v1(
            (os.fspath(self._docker), "inspect", container_id),
            30,
            True,
            guard=guard,
        )
        try:
            row = json.loads(result.stdout)[0]
            config = row["Config"]
            host = row["HostConfig"]
            state = row["State"]
            network = row["NetworkSettings"]["Networks"]
            actual_labels = {key: value for key, value in config["Labels"].items() if key in spec.managed_label_fields}
            labels_in_exclusive_namespaces = {
                key: value
                for key, value in config["Labels"].items()
                if key not in spec.inherited_image_label_fields
                and any(key.startswith(namespace) for namespace in spec.exclusive_label_namespaces)
            }
            actual_mounts = sorted(
                (
                    item["Type"],
                    item["Source"],
                    item["Destination"],
                    item["RW"],
                    item["Propagation"],
                )
                for item in row["Mounts"]
            )
            expected_mounts = sorted(
                ("bind", os.fspath(mount.source), mount.target, mount.writable, "rprivate") for mount in spec.mounts
            )
            expected_network_mode = (
                "none"
                if selected_network_plan.mode is DockerNetworkModeV1.NONE
                else selected_network_plan.network_addresses[0][0]
            )
            environment_rows = config.get("Env") or []
            actual_environment = {
                item.split("=", 1)[0]: item.split("=", 1)[1]
                for item in environment_rows
                if isinstance(item, str) and "=" in item
            }
            environment_keys = [
                item.split("=", 1)[0] for item in environment_rows if isinstance(item, str) and "=" in item
            ]
            expected_tmpfs = {mount.target.value: mount.create_option_v1 for mount in spec.tmpfs_mounts}
            # Docker 29 在没有 tmpfs 时省略字段，旧 daemon 也可能返回 null
            # 或空对象；三者只在冻结规格同样为空时等价，非空值仍逐项精确比较。
            actual_tmpfs = host.get("Tmpfs")
            if actual_tmpfs is None:
                actual_tmpfs = {}
            valid = (
                row.get("Id") == container_id
                and (spec.container_name is None or row.get("Name") == "/" + spec.container_name)
                and config.get("Image") == spec.image_reference
                and row.get("Path") == spec.entrypoint[0]
                and row.get("Args") == list(spec.entrypoint[1:])
                and config.get("User") == f"{spec.uid}:{spec.gid}"
                and config.get("Entrypoint") == [spec.entrypoint[0]]
                and config.get("Cmd") == list(spec.entrypoint[1:])
                and actual_labels == dict(spec.labels)
                and labels_in_exclusive_namespaces
                == {
                    key: value
                    for key, value in spec.labels.items()
                    if any(key.startswith(namespace) for namespace in spec.exclusive_label_namespaces)
                }
                and state.get("Status") == "created"
                and state.get("Running") is False
                and state.get("Pid") == 0
                and state.get("ExitCode") == 0
                and state.get("OOMKilled") is False
                and state.get("Error") == ""
                and host.get("AutoRemove") is False
                and host.get("ReadonlyRootfs") is True
                and host.get("Privileged") is False
                and host.get("CapDrop") == ["ALL"]
                # Docker 将能力名称规范为 CAP_*；两种拼写表示同一精确权限集合。
                and tuple(host.get("CapAdd") or ()) in (
                    spec.added_capabilities, tuple("CAP_" + item for item in spec.added_capabilities),
                )
                and host.get("SecurityOpt") == ["no-new-privileges"]
                and host.get("NanoCpus") == docker_cpu_nano_v1(spec.cpu_limit)
                and host.get("Memory") == docker_memory_bytes_v1(spec.memory_limit)
                and host.get("PidsLimit") == spec.pids_limit
                and host.get("Init") is True
                and host.get("RestartPolicy") == {"Name": "no", "MaximumRetryCount": 0}
                and host.get("LogConfig") == _LOCKED_LOG_CONFIG_V1
                and host.get("NetworkMode") == expected_network_mode
                and host.get("Runtime") == "runc"
                and actual_tmpfs == expected_tmpfs
                and not host.get("PublishAllPorts")
                and not host.get("PortBindings")
                and not host.get("Devices")
                and not host.get("DeviceRequests")
                and actual_mounts == expected_mounts
                and selected_network_plan.matches_inspect_networks_v1(
                    network,
                    lifecycle=DockerContainerLifecycleV1.CREATED,
                )
                and all(environment_keys.count(key) == 1 for key in spec.single_environment_keys)
                and not set(environment_keys).intersection(spec.forbidden_environment_keys)
                and all(actual_environment.get(key) == value for key, value in spec.environment)
            )
            if not valid:
                raise ValueError("profile mismatch")
        except (AttributeError, IndexError, KeyError, TypeError, ValueError):
            raise DockerExecutorFailure("container_profile_mismatch") from None

    def start(
        self,
        container_id: str,
        *,
        guard: DockerExecutionGuardV1 | None = None,
    ) -> None:
        """以完整 ID 分离启动一次已验证容器。

        参数:
            container_id（str）表示已通过启动前核验的完整容器标识。
            guard（DockerExecutionGuardV1 | None）表示可选父生命周期执行约束。
        """

        _require_container_id_v1(container_id)
        self._run_selected_v1(
            (os.fspath(self._docker), "start", container_id),
            30,
            True,
            guard=guard,
        )

    def start_attached(self, container_id: str, *, timeout_seconds: int) -> subprocess.CompletedProcess[str]:
        """按已验证预算附着完整 ID，有界捕获 stdout，stderr 保持当前进程通道。

        参数:
            container_id（str）表示待附着启动的完整容器标识。
            timeout_seconds（int）表示命令计划提供的运行及收尾预算，必须为正整数秒数。

        返回:
            subprocess.CompletedProcess[str]: Docker 退出码及未经换行转换的 stdout；stderr 不进入返回缓冲。
        """

        _require_container_id_v1(container_id)
        # attach 等待覆盖业务执行；预算由命令计划决定，并在执行器中校验为正整数。
        if type(timeout_seconds) is not int or timeout_seconds <= 0:
            raise DockerExecutorFailure("container_attached_start_contract_invalid")
        command = _docker_command_v1(
            self._docker,
            (os.fspath(self._docker), "start", "--attach", container_id),
        )
        if self._run_override is not None:
            try:
                result = self._run_override(command.argv, timeout_seconds, False)
            except subprocess.TimeoutExpired:
                raise DockerExecutorFailure("container_attached_start_timeout") from None
            except (OSError, subprocess.SubprocessError, UnicodeError):
                raise DockerExecutorFailure("runtime_unavailable") from None
            if type(result.returncode) is not int:
                raise DockerExecutorFailure("output_invalid")
            return _require_command_result_v1(result, check=False)
        try:
            completed = _run_bounded_command_v1(
                command, deadline_boottime_ns=time.clock_gettime_ns(time.CLOCK_BOOTTIME)
                + timeout_seconds * 1_000_000_000,
                lifecycle_descriptors=(), client_environment=self._client_environment,
                stderr_passthrough=True,
            )
        except DockerExecutorFailure as error:
            if error.failure_code == "command_deadline_exhausted":
                raise DockerExecutorFailure("container_attached_start_timeout") from None
            raise
        return completed

    def wait_for_exit(
        self,
        container_id: str,
        *,
        timeout_seconds: int,
        guard: DockerExecutionGuardV1 | None = None,
    ) -> int:
        """有界等待精确容器退出，并用独立 inspect 复核同一退出码。

        参数:
            container_id（str）表示待等待的完整容器标识。
            timeout_seconds（int）表示非受管等待路径的正整数超时秒数。
            guard（DockerExecutionGuardV1 | None）表示可选父生命周期执行约束。

        返回:
            int: 经独立 inspect 一致性复核的容器退出码。
        """

        _require_container_id_v1(container_id)
        if type(timeout_seconds) is not int or timeout_seconds <= 0:
            raise DockerExecutorFailure("container_wait_contract_invalid")
        selected_guard = (
            None
            if guard is None
            else DockerExecutionGuardV1(
                min(
                    guard.deadline_boottime_ns,
                    time.clock_gettime_ns(time.CLOCK_BOOTTIME) + timeout_seconds * 1_000_000_000,
                ),
                guard.lifecycle_descriptors,
            )
        )
        result = self._run_selected_v1(
            (os.fspath(self._docker), "wait", container_id),
            timeout_seconds,
            False,
            guard=selected_guard,
        )
        value = result.stdout.removesuffix("\n")
        if (
            result.returncode != 0
            or result.stderr
            or not value.isdecimal()
            or "\n" in value
            or not 0 <= int(value) <= 255
        ):
            raise DockerExecutorFailure("container_wait_result_invalid")
        exit_code = int(value)
        observation = self.inspect_lifecycle(container_id, guard=guard)
        if observation.lifecycle is not DockerContainerLifecycleV1.EXITED or observation.exit_code != exit_code:
            raise DockerExecutorFailure("container_wait_result_invalid")
        return exit_code

    def read_stdout(
        self,
        container_id: str,
        *,
        guard: DockerExecutionGuardV1 | None = None,
    ) -> str:
        """读取精确容器的有界 stdout；任何 stderr 或 Docker 读取失败均拒绝。

        参数:
            container_id（str）表示待读取日志的完整容器标识。
            guard（DockerExecutionGuardV1 | None）表示可选父生命周期执行约束。

        返回:
            str: 通过大小与编码校验的标准输出。
        """

        stdout, stderr = self.read_output(container_id, guard=guard)
        if stderr:
            raise DockerExecutorFailure("container_output_unavailable")
        return stdout

    def copy_container_logs(self, container_id: str, *, stdout: BinaryIO, stderr: BinaryIO,
                            maximum_bytes: int, timeout_seconds: int) -> None:
        """在同一 Docker 客户端环境、截止与回收策略下，把两路原始日志送至调用方文件。"""
        if (not _is_full_docker_container_id_v1(container_id) or type(maximum_bytes) is not int or maximum_bytes < 0
                or type(timeout_seconds) is not int or timeout_seconds <= 0):
            raise DockerExecutorFailure("command_contract_invalid")
        until = datetime.now(UTC).isoformat(timespec="microseconds")
        command = _docker_command_v1(self._docker, (os.fspath(self._docker), "logs", "--until", until, container_id))
        deadline = time.monotonic() + timeout_seconds

        def capture(*, persist: bool) -> tuple[bytes, bytes]:
            digests = (hashlib.sha256(), hashlib.sha256())
            remaining = maximum_bytes

            def write_chunk(is_error: bool, chunk: bytes) -> None:
                nonlocal remaining
                remaining -= len(chunk)
                if remaining < 0 or (persist and (stderr if is_error else stdout).write(chunk) != len(chunk)):
                    raise DockerExecutorFailure("output_invalid")
                digests[is_error].update(chunk)

            seconds_left = deadline - time.monotonic()
            if seconds_left <= 0:
                raise DockerExecutorFailure("command_timeout")
            if self._run_override is None:
                finish = time.clock_gettime_ns(time.CLOCK_BOOTTIME) + int(seconds_left * 10**9)
                result = _run_bounded_command_v1(
                    command, deadline_boottime_ns=finish, lifecycle_descriptors=(),
                    client_environment=self._client_environment, write_output=write_chunk,
                )
            else:
                result = self._run_override(command.argv, ceil(seconds_left), False)
                write_chunk(False, result.stdout.encode("utf-8"))
                write_chunk(True, result.stderr.encode("utf-8"))
            if result.returncode:
                raise DockerExecutorFailure("container_output_unavailable")
            return digests[0].digest(), digests[1].digest()

        # 活跃的 local 驱动可在读取期间轮转。固定终点后再读相同范围，第二遍仅保留两份摘要。
        if capture(persist=True) != capture(persist=False):
            raise DockerExecutorFailure("container_log_snapshot_changed")

    def read_output(
        self,
        container_id: str,
        *,
        maximum_stream_bytes: int = _MAXIMUM_COMMAND_OUTPUT_BYTES,
        guard: DockerExecutionGuardV1 | None = None,
    ) -> tuple[str, str]:
        """读取精确容器的两个有界输出流；容器 stderr 不等同于 Docker 命令失败。

        参数:
            container_id（str）表示已由调用方核验执行状态的完整容器标识。
            maximum_stream_bytes（int）表示业务合同对每个输出流规定的字节上限。
            guard（DockerExecutionGuardV1 | None）表示可选父生命周期执行约束。

        返回:
            tuple[str, str]: 仅供调用方即时处理的 stdout、stderr；不持久化供应商正文。
        """

        _require_container_id_v1(container_id)
        if type(maximum_stream_bytes) is not int or not 0 < maximum_stream_bytes <= _MAXIMUM_COMMAND_OUTPUT_BYTES:
            raise DockerExecutorFailure("command_contract_invalid")
        result = self._run_selected_v1(
            (os.fspath(self._docker), "logs", container_id),
            30,
            False,
            guard=guard,
        )
        if result.returncode != 0:
            raise DockerExecutorFailure("container_output_unavailable")
        if any(len(stream.encode("utf-8")) > maximum_stream_bytes for stream in (result.stdout, result.stderr)):
            raise DockerExecutorFailure("container_output_invalid")
        return result.stdout, result.stderr

    def find_owned_container_ids(
        self,
        *,
        image_reference: str,
        labels: Mapping[str, str],
    ) -> tuple[str, ...]:
        """按 exact image 与唯一标签枚举并回读完整 ID，供 create 结果未知时恢复。

        参数:
            image_reference（str）表示带 sha256 清单摘要的精确镜像引用。
            labels（Mapping[str, str]）表示用于限定 owner 的完整标签集合。

        返回:
            tuple[str, ...]: 排序且去重的完整容器标识。
        """

        if (
            not isinstance(image_reference, str)
            or not image_reference
            or not isinstance(labels, Mapping)
            or not labels
            or any(
                not isinstance(key, str)
                or not key
                or not isinstance(value, str)
                or not value
                or _has_control_character_v1(key + value)
                for key, value in labels.items()
            )
        ):
            raise DockerExecutorFailure("container_owner_invalid")
        command = [
            os.fspath(self._docker),
            "ps",
            "--all",
            "--no-trunc",
            "--filter",
            f"ancestor={image_reference}",
        ]
        for key in sorted(labels):
            command.extend(("--filter", f"label={key}={labels[key]}"))
        command.extend(("--format", "{{.ID}}"))
        result = self.run(tuple(command), 30, False)
        rows = tuple(row for row in result.stdout.splitlines() if row)
        if (
            result.returncode != 0
            or result.stderr
            or len(rows) > 8
            or len(rows) != len(set(rows))
            or any(not _is_full_docker_container_id_v1(row) for row in rows)
        ):
            raise DockerExecutorFailure("container_owner_lookup_unavailable")
        for container_id in rows:
            inspected = self.run((os.fspath(self._docker), "inspect", container_id), 30, False)
            try:
                document = json.loads(inspected.stdout)[0]
                config = document["Config"]
                if (
                    inspected.returncode != 0
                    or inspected.stderr
                    or document.get("Id") != container_id
                    or config.get("Image") != image_reference
                    or any(config.get("Labels", {}).get(key) != value for key, value in labels.items())
                ):
                    raise ValueError("owner mismatch")
            except (AttributeError, IndexError, KeyError, TypeError, ValueError):
                raise DockerExecutorFailure("container_owner_lookup_unavailable") from None
        return tuple(sorted(rows))

    def verify_owned_container_identity(
        self,
        container_id: str,
        *,
        image_reference: str,
        labels: Mapping[str, str],
        exclusive_label_namespaces: tuple[str, ...],
        inherited_image_label_fields: frozenset[str] = frozenset(),
    ) -> None:
        """在恢复性删除前反向核对 full ID、镜像及独占标签闭集。

        参数:
            container_id（str）表示待恢复处理的完整容器标识。
            image_reference（str）表示 owner 记录声明的精确镜像引用。
            labels（Mapping[str, str]）表示 owner 记录声明的标签。
            exclusive_label_namespaces（tuple[str, ...]）
                表示不得出现额外字段的标签命名空间。
            inherited_image_label_fields（frozenset[str]）表示已由不可变镜像身份证明、
                可从镜像配置继承且不属于当前容器 owner 的标签字段闭集。
        """

        if (
            not _is_full_docker_container_id_v1(container_id)
            or not isinstance(image_reference, str)
            or not image_reference
            or _has_control_character_v1(image_reference)
            or not isinstance(labels, Mapping)
            or not labels
            or any(
                not isinstance(key, str)
                or not key
                or not isinstance(value, str)
                or not value
                or _has_control_character_v1(key + value)
                for key, value in labels.items()
            )
            or type(exclusive_label_namespaces) is not tuple
            or not exclusive_label_namespaces
            or any(
                not isinstance(namespace, str)
                or _SAFE_LABEL_NAMESPACE.fullmatch(namespace) is None
                for namespace in exclusive_label_namespaces
            )
            or len(set(exclusive_label_namespaces)) != len(exclusive_label_namespaces)
            or any(
                not any(key.startswith(namespace) for key in labels)
                for namespace in exclusive_label_namespaces
            )
            or type(inherited_image_label_fields) is not frozenset
            or bool(set(labels).intersection(inherited_image_label_fields))
            or any(
                not isinstance(key, str)
                or not key
                or _has_control_character_v1(key)
                or not any(key.startswith(namespace) for namespace in exclusive_label_namespaces)
                for key in inherited_image_label_fields
            )
        ):
            raise DockerExecutorFailure("container_owner_invalid")
        inspected = self.run((os.fspath(self._docker), "inspect", container_id), 30, False)
        try:
            documents = json.loads(inspected.stdout)
            if not isinstance(documents, list) or len(documents) != 1:
                raise ValueError("inspect cardinality")
            document = documents[0]
            config = document["Config"]
            actual_labels = config["Labels"]
            if not isinstance(actual_labels, dict) or any(
                not isinstance(key, str) or not isinstance(value, str)
                for key, value in actual_labels.items()
            ):
                raise ValueError("labels")
            expected_exclusive = {
                key: value
                for key, value in labels.items()
                if any(key.startswith(namespace) for namespace in exclusive_label_namespaces)
            }
            actual_exclusive = {
                key: value
                for key, value in actual_labels.items()
                if key not in inherited_image_label_fields
                and any(key.startswith(namespace) for namespace in exclusive_label_namespaces)
            }
            if (
                inspected.returncode != 0
                or inspected.stderr
                or document.get("Id") != container_id
                or config.get("Image") != image_reference
                or any(actual_labels.get(key) != value for key, value in labels.items())
                or actual_exclusive != expected_exclusive
            ):
                raise ValueError("owner mismatch")
        except (AttributeError, KeyError, TypeError, ValueError):
            raise DockerExecutorFailure("container_owner_lookup_unavailable") from None

    def remove_and_require_absent(self, container_id: str) -> bool:
        """请求同时删除匿名卷，并以独立精确清单证明容器不存在。

        参数:
            container_id（str）表示待删除的完整容器标识。

        返回:
            bool: 独立精确清单证明容器不存在时为真。
        """

        if not _is_full_docker_container_id_v1(container_id):
            return False
        with suppress(DockerExecutorFailure):
            self.run(
                (os.fspath(self._docker), "rm", "--force", "--volumes", container_id),
                30,
                False,
            )
        # rm 的调用失败不改变最终裁决：仍尝试由独立精确清单读取证明
        # 容器已不存在；若 daemon 同样不可读，下面稳定返回 False。
        return self.is_container_absent(container_id)

    def remove_unstarted_and_require_absent(self, container_id: str) -> bool:
        """在调用方已核验 CREATED 后非强制删除原 full ID，并独立回读不存在。"""

        if not _is_full_docker_container_id_v1(container_id):
            return False
        with suppress(DockerExecutorFailure):
            self.run(
                (os.fspath(self._docker), "rm", "--volumes", container_id),
                30,
                False,
            )
        # 若外部在核验后启动容器，非强制 rm 会拒绝删除；不得误杀正在运行的任务。
        return self.is_container_absent(container_id)

    def is_container_absent(self, container_id: str) -> bool:
        """只用成功的 full-ID 精确清单空结果证明容器不存在。

        参数:
            container_id（str）表示待查询的完整容器标识。

        返回:
            bool: daemon 成功返回精确空清单时为真。
        """

        if not _is_full_docker_container_id_v1(container_id):
            return False
        try:
            observed = self.run(
                (
                    os.fspath(self._docker),
                    "ps",
                    "--all",
                    "--no-trunc",
                    "--filter",
                    f"id={container_id}",
                    "--format",
                    "{{.ID}}",
                ),
                30,
                False,
            )
        except DockerExecutorFailure:
            return False
        return observed.returncode == 0 and observed.stdout == "" and observed.stderr == ""

    def inspect_lifecycle(
        self,
        container_id: str,
        *,
        guard: DockerExecutionGuardV1 | None = None,
    ) -> DockerContainerObservationV1:
        """把一次有界 inspect 转成不含业务语义的生命周期事实。

        参数:
            container_id（str）表示待观察的完整容器标识。
            guard（DockerExecutionGuardV1 | None）表示可选父生命周期执行约束。

        返回:
            DockerContainerObservationV1: 经格式校验的生命周期、时刻与退出码事实。
        """

        _require_container_id_v1(container_id)
        result = self._run_selected_v1(
            (os.fspath(self._docker), "inspect", container_id),
            30,
            False,
            guard=guard,
        )
        if result.returncode != 0:
            raise DockerExecutorFailure("container_observation_unavailable")
        try:
            state = json.loads(result.stdout)[0]["State"]
            status = state["Status"]
            started = _parse_docker_time_v1(state.get("StartedAt"))
            completed = _parse_docker_time_v1(state.get("FinishedAt"))
            if status == "created":
                return DockerContainerObservationV1(
                    DockerContainerLifecycleV1.CREATED,
                    started,
                    None,
                    None,
                )
            if status in {"running", "restarting", "paused"}:
                return DockerContainerObservationV1(
                    DockerContainerLifecycleV1.RUNNING,
                    started,
                    None,
                    None,
                )
            if status in {"exited", "dead"}:
                exit_code = state.get("ExitCode")
                if type(exit_code) is not int or not 0 <= exit_code <= 255 or completed is None:
                    raise ValueError("exit state")
                return DockerContainerObservationV1(
                    DockerContainerLifecycleV1.EXITED,
                    started,
                    completed,
                    exit_code,
                )
            raise ValueError("state")
        except (AttributeError, IndexError, KeyError, TypeError, ValueError):
            raise DockerExecutorFailure("container_observation_unavailable") from None


def _require_command_result_v1(
    result: subprocess.CompletedProcess[str],
    *,
    check: bool,
) -> subprocess.CompletedProcess[str]:
    """统一核验原生与注入运行器的结果，不信任替身提供的输出边界。"""

    if (
        not isinstance(result, subprocess.CompletedProcess)
        or not isinstance(result.stdout, str)
        or not isinstance(result.stderr, str)
        or len(result.stdout.encode("utf-8")) > _MAXIMUM_COMMAND_OUTPUT_BYTES
        or len(result.stderr.encode("utf-8")) > _MAXIMUM_COMMAND_OUTPUT_BYTES
    ):
        raise DockerExecutorFailure("output_invalid")
    if check and result.returncode != 0:
        raise DockerExecutorFailure("command_failed")
    return result


def _run_bounded_command_v1(
    command: DockerCommandV1,
    *,
    deadline_boottime_ns: int,
    lifecycle_descriptors: tuple[int, ...],
    client_environment: DockerClientEnvironmentV1,
    stderr_passthrough: bool = False,
    write_output: Callable[[bool, bytes], None] | None = None,
) -> subprocess.CompletedProcess[str]:
    """监督自己创建的 Docker CLI，同时约束输出、父端口和绝对截止时间。"""

    if os.name != "posix":
        raise DockerExecutorFailure("runtime_unavailable")
    verified_command = _docker_command_v1(command.docker_binary, command.argv)
    process: subprocess.Popen[bytes] | None = None
    pid_descriptor: int | None = None
    stdout = bytearray()
    stderr = bytearray()
    try:
        process = subprocess.Popen(
            verified_command.argv,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=None if stderr_passthrough else subprocess.PIPE,
            text=False,
            close_fds=True,
            env=client_environment.subprocess_environment_v1(),
        )
        if process.stdout is None or (not stderr_passthrough and process.stderr is None):  # pragma: no cover
            raise OSError("command pipes unavailable")
        stdout_descriptor = process.stdout.fileno()
        stderr_descriptor = None if process.stderr is None else process.stderr.fileno()
        os.set_blocking(stdout_descriptor, False)
        if stderr_descriptor is not None:
            os.set_blocking(stderr_descriptor, False)
        poller = select.poll()
        if hasattr(os, "pidfd_open"):
            try:
                pid_descriptor = os.pidfd_open(process.pid)
            except OSError as error:
                if error.errno != errno.ENOSYS:
                    raise
        if pid_descriptor is not None:
            poller.register(pid_descriptor, select.POLLIN | select.POLLHUP | select.POLLERR)
        poller.register(stdout_descriptor, select.POLLIN | select.POLLHUP | select.POLLERR)
        if stderr_descriptor is not None:
            poller.register(stderr_descriptor, select.POLLIN | select.POLLHUP | select.POLLERR)
        for descriptor in lifecycle_descriptors:
            poller.register(descriptor, select.POLLHUP | select.POLLERR | select.POLLNVAL)
        command_exited = False
        open_streams = {stdout_descriptor: stdout}
        if stderr_descriptor is not None:
            open_streams[stderr_descriptor] = stderr
        while not command_exited or open_streams:
            remaining_ns = _command_remaining_ns_v1(deadline_boottime_ns)
            timeout_ms = max(1, (remaining_ns + 999_999) // 1_000_000)
            if pid_descriptor is None and not command_exited:
                # Popen.poll 只用 waitpid 检查本父进程尚未回收的孩子，随后使用缓存的退出码。
                command_exited = process.poll() is not None
                if command_exited and not open_streams:
                    break
                if not command_exited and not open_streams:
                    timeout_ms = min(timeout_ms, 50)
            events = poller.poll(timeout_ms)
            _require_command_live_v1(deadline_boottime_ns, lifecycle_descriptors)
            for descriptor, _event in events:
                if descriptor in lifecycle_descriptors:
                    raise DockerExecutorFailure("command_parent_closed")
                if descriptor == pid_descriptor:
                    command_exited = True
                    # pidfd 在退出后持续就绪；尾部管道仍开放时只等待它们自己的事件。
                    poller.unregister(pid_descriptor)
                    continue
                target = open_streams.get(descriptor)
                if target is None:
                    continue
                if not _read_command_stream_v1(descriptor, target, write_output, target is stderr):
                    poller.unregister(descriptor)
                    del open_streams[descriptor]
        returncode = process.wait(timeout=0)
        _require_command_live_v1(deadline_boottime_ns, lifecycle_descriptors)
        return subprocess.CompletedProcess(
            verified_command.argv,
            returncode,
            stdout.decode("utf-8", errors="strict"),
            stderr.decode("utf-8", errors="strict"),
        )
    except BaseException as failure:
        # KeyboardInterrupt、SystemExit 与 GeneratorExit 同样表示调用方已经
        # 放弃本次 Docker 变更；必须先回收精确 CLI，避免 create 在清理查询后迟到落地。
        if process is not None:
            try:
                _terminate_command_v1(process)
            except DockerExecutorFailure as cleanup_failure:
                raise cleanup_failure from failure
        if not isinstance(failure, DockerExecutorFailure) and isinstance(
            failure, OSError | subprocess.SubprocessError | UnicodeError
        ):
            raise DockerExecutorFailure("runtime_unavailable") from None
        raise
    finally:
        if pid_descriptor is not None:
            os.close(pid_descriptor)
        if process is not None:
            if process.stdout is not None:
                process.stdout.close()
            if process.stderr is not None:
                process.stderr.close()


def _read_command_stream_v1(
    descriptor: int,
    target: bytearray,
    write_output: Callable[[bool, bytes], None] | None = None,
    is_error: bool = False,
) -> bool:
    """每个就绪事件只读一块并检查容量；返回假表示 EOF，可以注销管道。"""

    try:
        chunk = os.read(descriptor, 65_536)
    except BlockingIOError:
        return True
    if not chunk:
        return False
    if write_output is not None:
        write_output(is_error, chunk)
        return True
    if len(target) + len(chunk) > _MAXIMUM_COMMAND_OUTPUT_BYTES:
        raise DockerExecutorFailure("output_invalid")
    target.extend(chunk)
    return True


def _terminate_command_v1(process: subprocess.Popen[bytes]) -> None:
    """终止并回收精确 CLI；不能证明 reap 时不得伪装成原始执行失败。"""

    try:
        if process.poll() is not None:
            return
    except (OSError, subprocess.SubprocessError):
        # poll 失败不能代替 reap 证明，仍继续向同一 Popen 子进程发信号并 wait。
        pass
    with suppress(OSError, subprocess.SubprocessError):
        # ESRCH 既可能表示进程已经退出，也可能表示状态不可用；后续 wait/poll
        # 才是唯一可接受的回收证明。
        process.terminate()
    try:
        process.wait(timeout=1)
    except subprocess.TimeoutExpired:
        pass
    except (OSError, subprocess.SubprocessError):
        try:
            if process.poll() is not None:
                return
        except (OSError, subprocess.SubprocessError):
            pass
    else:
        return
    with suppress(OSError, subprocess.SubprocessError):
        process.kill()
    try:
        process.wait(timeout=1)
    except (OSError, subprocess.SubprocessError):
        pass
    else:
        return
    try:
        reaped = process.poll() is not None
    except (OSError, subprocess.SubprocessError):
        reaped = False
    if not reaped:
        raise DockerExecutorFailure("command_cleanup_failed")


def _command_remaining_ns_v1(deadline_boottime_ns: int) -> int:
    now = time.clock_gettime_ns(time.CLOCK_BOOTTIME)
    remaining = deadline_boottime_ns - now
    if remaining <= 0:
        raise DockerExecutorFailure("command_deadline_exhausted")
    return remaining


def _guard_remaining_whole_seconds_v1(guard: DockerExecutionGuardV1) -> int:
    remaining = _command_remaining_ns_v1(guard.deadline_boottime_ns) // 1_000_000_000
    if remaining <= 0:
        raise DockerExecutorFailure("command_deadline_exhausted")
    return remaining


def _require_command_live_v1(deadline_boottime_ns: int, lifecycle_descriptors: tuple[int, ...]) -> None:
    _command_remaining_ns_v1(deadline_boottime_ns)
    if not lifecycle_descriptors:
        return
    poller = select.poll()
    try:
        for descriptor in lifecycle_descriptors:
            os.fstat(descriptor)
            poller.register(descriptor, select.POLLHUP | select.POLLERR | select.POLLNVAL)
    except OSError:
        raise DockerExecutorFailure("command_parent_closed") from None
    if poller.poll(0):
        raise DockerExecutorFailure("command_parent_closed")


def docker_cpu_nano_v1(value: str) -> int:
    """按十进制系数和指数精确转换 Docker `--cpus` 与 inspect `NanoCpus`。

    参数:
        value（str）表示 Docker CPU 配额的规范十进制字符串。

    返回:
        int: 与 Docker inspect 对齐的十亿分之一 CPU 数量。
    """

    if not isinstance(value, str):
        raise ValueError("cpu limit")
    try:
        parsed = Decimal(value)
    except (InvalidOperation, TypeError, ValueError):
        raise ValueError("cpu limit") from None
    if not parsed.is_finite() or parsed <= 0 or parsed > 64:
        raise ValueError("cpu limit")
    parts = parsed.as_tuple()
    nanocpus = Decimal((parts.sign, parts.digits, int(parts.exponent) + 9))
    if nanocpus != nanocpus.to_integral_value():
        raise ValueError("cpu limit")
    return int(nanocpus)


def docker_memory_bytes_v1(value: str) -> int:
    """把固定 IEC 内存上限转为 inspect 字节数。

    参数:
        value（str）表示带 KiB、MiB 或 GiB 单位的内存上限。

    返回:
        int: 经上下限校验的内存字节数。
    """

    if not isinstance(value, str):
        raise ValueError("memory limit")
    matched = _MEMORY_LIMIT.fullmatch(value)
    if matched is None:
        raise ValueError("memory limit")
    scale = {"KiB": 1 << 10, "MiB": 1 << 20, "GiB": 1 << 30}[matched.group(2)]
    result = int(matched.group(1)) * scale
    if not 6 * (1 << 20) <= result <= 256 * (1 << 30):
        raise ValueError("memory limit")
    return result


def _require_container_id_v1(value: object) -> str:
    if not _is_full_docker_container_id_v1(value):
        raise DockerExecutorFailure("container_identity_invalid")
    assert isinstance(value, str)
    return value


def _has_control_character_v1(value: str) -> bool:
    return any(ord(character) < 0x20 or ord(character) == 0x7F for character in value)


def _parse_docker_time_v1(value: object) -> datetime | None:
    if not isinstance(value, str) or value.startswith("0001-01-01"):
        return None
    normalized = value[:-1] + "+00:00" if value.endswith("Z") else value
    if "." in normalized:
        head, tail = normalized.split(".", 1)
        zone_index = max(tail.rfind("+"), tail.rfind("-"))
        if zone_index >= 0:
            fraction, zone = tail[:zone_index], tail[zone_index:]
            normalized = f"{head}.{fraction[:6].ljust(6, '0')}{zone}"
    parsed = datetime.fromisoformat(normalized)
    if parsed.tzinfo is None or parsed.utcoffset() != UTC.utcoffset(parsed):
        raise ValueError("Docker time 不是 UTC")
    return parsed.astimezone(UTC)


__all__ = [
    "DockerBindMountV1",
    "DockerClientEnvironmentV1",
    "DockerCommandV1",
    "DockerContainerLifecycleV1",
    "DockerContainerObservationV1",
    "DockerContainerSpecV1",
    "DockerExecutionGuardV1",
    "DockerEntrypointResolutionV1",
    "DockerExecutorFailure",
    "DockerNetworkModeV1",
    "DockerNetworkPlanV1",
    "DockerTmpfsModeV1",
    "DockerTmpfsMountV1",
    "DockerTmpfsOptionV1",
    "DockerTmpfsTargetV1",
    "PosixBoundedDockerExecutorV1",
    "docker_cpu_nano_v1",
    "docker_memory_bytes_v1",
]
