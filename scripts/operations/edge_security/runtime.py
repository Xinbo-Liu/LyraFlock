"""在生产宿主上执行失败关闭的 Docker 前置 ACL 与网关生命周期。

本模块读取已安装的边缘策略、原子发布指针和当前 release 的唯一部署环境，按策略声明的宿主链、
精确监听对和共同来源 `/32` 集合安装 ACL；同时从版本化拓扑取得容器子网，在宿主转发路径安装 PMTU
MSS 修正，并通过 Compose 标签解析唯一 gateway 容器。systemd 只在 ACL 与 MSS 修正规则安装并复核
成功后以前台 attach 方式启动网关；停止 ACL 前必须确认网关已停止。

文件可作为仓库模块参与静态测试，也可由正式安装器绑定已通过发布身份校验的宿主解释器后，发布为
策略声明的宿主入口；它只依赖标准库，不导入应用或部署包。
"""

from __future__ import annotations

import argparse
import ipaddress
import json
import math
import os
import re
import stat
import subprocess
import sys
import time
from collections import deque
from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass, replace
from enum import StrEnum
from pathlib import Path, PurePosixPath
from types import MappingProxyType
from typing import Final, Literal, Never

EDGE_RUNTIME_POLICY_SCHEMA: Final[str] = "lyraflockEdgeRuntimePolicy/v9"
_ENV_NAME_PATTERN: Final[re.Pattern[str]] = re.compile(r"[A-Z][A-Z0-9_]{0,127}")
_PROJECT_NAME_PATTERN: Final[re.Pattern[str]] = re.compile(r"[a-z0-9][a-z0-9_-]{0,62}")
_CHAIN_PATTERN: Final[re.Pattern[str]] = re.compile(r"[A-Z][A-Z0-9_-]{0,27}")
_SYSTEMD_UNIT_PATTERN: Final[re.Pattern[str]] = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,127}\.service")
# 文件路径由 unit 渲染器保留为单个参数；宿主控制 PATH 仍使用独立的 ASCII 目录闭集。
_SYSTEMD_FILE_PATH_PATTERN: Final[re.Pattern[str]] = re.compile(r"/(?:[\w. -]+/)*[\w. -]+")
_HOST_CONTROL_PATH_PATTERN: Final[re.Pattern[str]] = re.compile(r"/(?:[A-Za-z0-9._-]+/)*[A-Za-z0-9._-]+")
_CONTAINER_USER_PATTERN: Final[re.Pattern[str]] = re.compile(r"([1-9][0-9]{0,9}):([1-9][0-9]{0,9})")
DEPLOYMENT_ENV_MAX_BYTES: Final[int] = 256 * 1024
_MAX_JSON_BYTES: Final[int] = 64 * 1024
_MAX_COMPOSE_BYTES: Final[int] = 1024 * 1024
_MAX_EXECUTABLE_SYMLINKS: Final[int] = 40
_POSIX_HOST: Final[bool] = os.name == "posix"
_GATEWAY_READY_ATTEMPTS: Final[int] = 30
_GATEWAY_READY_INTERVAL_SECONDS: Final[float] = 1.0
# 最短部署阶段的外层硬期限为 20 秒；15 秒 Docker stop 仍需完整宽限，因此有限命令使用 18 秒总期限。
_FINITE_HOST_COMMAND_TIMEOUT_SECONDS: Final[float] = 18.0
_MANGLE_FORWARD_CHAIN: Final[str] = "FORWARD"
_HOST_COORDINATION_LOCK: Final[Path] = Path("/run/lock/lyraflock-deployment-host.lock")
_INSTANCE_CHAIN_PATTERN: Final[re.Pattern[str]] = re.compile(r"LYRAFLOCK_I_[0-9A-F]{16}")
_SUPPORTED_TLS_VERSION_ORDER: Final[Mapping[str, int]] = {
    "tls1.2": 12,
    "tls1.3": 13,
}
_SUPPORTED_APPLICATION_PROTOCOLS: Final[frozenset[str]] = frozenset({"h1", "h2"})
HOST_CONTROL_EXECUTABLES: Final[frozenset[str]] = frozenset(
    {
        "busctl",
        "docker",
        "git",
        "ip",
        "iptables",
        "iptables-restore",
        "iptables-save",
        "nsenter",
        "systemctl",
        "systemd-analyze",
    }
)


class EdgeSecurityError(RuntimeError):
    """表示边缘策略或宿主边界失败，并保留仅供人工定位的相关路径。"""

    def __init__(
        self,
        message: str,
        *,
        diagnostic_paths: Sequence[str] = (),
    ) -> None:
        """保存稳定错误正文与不参与机器诊断序列化的真实定位路径。

        参数:
            message（str）表示不含动态路径或配置值的稳定失败原因。
            diagnostic_paths（Sequence[str]）表示与失败直接相关且可安全展示的路径；不包含文件正文或未经解析的链接文本。
        """

        super().__init__(message)
        self.diagnostic_paths = tuple(dict.fromkeys(diagnostic_paths))


@contextmanager
def host_mutation_lock() -> Iterator[None]:
    """短期串行化共享宿主资源；事务先持实例锁，本锁内不构建或等待健康。

    独立 systemd ACL 进程只获取宿主锁。Windows 只用于无宿主副作用的本地验证。
    锁文件保持原位，避免 unlink 后出现两把锁；忙碌超过五秒时明确失败。
    """

    if os.name != "posix":
        yield
        return
    import fcntl

    descriptor = os.open(_HOST_COORDINATION_LOCK, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600)
    try:
        metadata = os.fstat(descriptor)
        if (
            not stat.S_ISREG(metadata.st_mode)
            or metadata.st_uid != 0
            or stat.S_IMODE(metadata.st_mode) != 0o600
            or metadata.st_nlink != 1
        ):
            raise EdgeSecurityError("宿主协调锁身份不受信")
        deadline = time.monotonic() + 5.0
        while True:
            try:
                fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if time.monotonic() >= deadline:
                    raise EdgeSecurityError("宿主资源正在由另一部署事务修改，请稍后重试") from None
                time.sleep(0.05)
        yield
    finally:
        os.close(descriptor)


def _diagnostic_path_error(
    message: str,
    path: Path | PurePosixPath,
) -> EdgeSecurityError:
    """构造只携带一个安全定位路径的稳定边缘错误。"""

    return EdgeSecurityError(message, diagnostic_paths=(path.as_posix(),))


class ProductionEdgeExposureField(StrEnum):
    """标识正式边缘暴露合同中发生输入错误的语义字段。"""

    DESTINATION_IPV4 = "destination_ipv4"
    DESTINATION_PORT = "destination_port"
    SOURCE_CIDR = "source_cidr"
    BINDINGS = "bindings"


class ProductionEdgeExposureError(EdgeSecurityError):
    """携带正式边缘输入职责、脱敏原因和修复动作的校验错误。"""

    def __init__(
        self,
        *,
        field: ProductionEdgeExposureField,
        reason: str,
        remediation: str,
    ) -> None:
        """保存不含原始配置值的字段职责、失败原因和修复动作。

        参数:
            field（ProductionEdgeExposureField）表示未通过正式边缘合同的语义输入字段。
            reason（str）表示可直接用于脱敏诊断的稳定失败原因。
            remediation（str）表示不依赖原始值的操作者修复动作。
        """

        super().__init__(reason)
        self.field = field
        self.reason = reason
        self.remediation = remediation


@dataclass(frozen=True, slots=True)
class ProductionEdgeExposure:
    """宿主监听地址端口对，以及适用于全部监听的工作台访问来源集合。"""

    bindings: tuple[tuple[ipaddress.IPv4Address, int], ...]
    source_networks: tuple[ipaddress.IPv4Network, ...]

    @property
    def canonical_bindings(self) -> str:
        """保持声明顺序，生成下游共用的规范监听列表。"""
        return json.dumps([{"bind_ipv4": str(ip), "port": port} for ip, port in self.bindings], separators=(",", ":"))

    @staticmethod
    def _host(value: str, field: ProductionEdgeExposureField) -> ipaddress.IPv4Address:
        """独立宿主脚本验证明确的规范单播 IPv4，不依赖应用或部署包。"""
        try:
            address = ipaddress.IPv4Address(value)
            if (str(address) != value or address.is_loopback or address.is_unspecified or address.is_multicast
                    or address.is_reserved or address.is_link_local):
                raise ValueError
        except ValueError as exc:
            raise ProductionEdgeExposureError(field=field, reason="必须登记明确的规范单播 IPv4",
                remediation="修正监听地址或允许访问的单主机来源") from exc
        return address

    @classmethod
    def parse(
        cls, *, source_cidr: str, public_bindings: str, candidate: bool = False,
    ) -> ProductionEdgeExposure:
        """分别校验精确监听对和单主机来源；本机调用也必须显式登记来源。"""
        def invalid() -> ProductionEdgeExposureError:
            return ProductionEdgeExposureError(field=ProductionEdgeExposureField.BINDINGS,
                reason="公共监听必须是非空唯一的 IPv4/端口对数组", remediation="设置规范公共监听列表")
        try:
            raw = json.loads(public_bindings, object_pairs_hook=_unique_object)
        except (ValueError, TypeError) as exc:
            raise invalid() from exc
        if not isinstance(raw, list) or not raw:
            raise invalid()
        bindings = []
        for item in raw:
            if (not isinstance(item, dict) or set(item) != {"bind_ipv4", "port"}
                    or not isinstance(item["bind_ipv4"], str) or type(item["port"]) is not int):
                raise invalid()
            address = (
                ipaddress.IPv4Address("127.0.0.1") if candidate and item["bind_ipv4"] == "127.0.0.1"
                else cls._host(item["bind_ipv4"], ProductionEdgeExposureField.DESTINATION_IPV4)
            )
            port = item["port"]
            if not 1 <= port <= 65535:
                raise ProductionEdgeExposureError(field=ProductionEdgeExposureField.DESTINATION_PORT,
                    reason="公共端口必须位于 1 至 65535", remediation="修正登记端口")
            bindings.append((address, port))
        if len(set(bindings)) != len(bindings):
            raise invalid()
        sources = source_cidr.split(" ")
        networks = []
        for source in sources:
            try:
                network = ipaddress.IPv4Network(source, strict=True)
                if str(network) != source or network.prefixlen != 32:
                    raise ValueError
            except ValueError as exc:
                raise ProductionEdgeExposureError(field=ProductionEdgeExposureField.SOURCE_CIDR,
                    reason="工作台访问来源必须是规范单主机 IPv4 /32", remediation="按单空格分隔来源白名单") from exc
            cls._host(str(network.network_address), ProductionEdgeExposureField.SOURCE_CIDR)
            networks.append(network)
        if len(set(networks)) != len(networks):
            raise ProductionEdgeExposureError(field=ProductionEdgeExposureField.SOURCE_CIDR,
                reason="工作台访问来源必须唯一", remediation="移除共同来源白名单中的重复项")
        return cls(tuple(bindings), tuple(networks))

    @classmethod
    def from_environment(cls, values: Mapping[str, str], acl: AclPolicy) -> ProductionEdgeExposure:
        """只消费当前策略登记的监听列表和共同来源白名单。"""
        return cls.parse(public_bindings=values[acl.bindings_environment],
                         source_cidr=values[acl.source_cidr_environment])


def host_control_environment(control_path: Sequence[Path]) -> dict[str, str]:
    """构造边缘宿主控制命令唯一允许继承的最小环境。

    参数:
        control_path（Sequence[Path]）表示边缘策略登记的受信可执行文件目录。

    返回:
        dict[str, str]: 只含策略 ``PATH``、UTF-8 locale 与本地 Docker context 的新字典。

    安全:
        不继承代理、``DOCKER_HOST``、``DOCKER_CONFIG``、Python 路径或调用方自定义变量；显式冻结
        ``DOCKER_CONTEXT=default``，避免 Docker CLI 回退到用户配置中持久化的远端当前 context。
    """

    entries = tuple(path.as_posix() for path in control_path)
    if (
        not entries
        or len(entries) != len(set(entries))
        or any(_HOST_CONTROL_PATH_PATTERN.fullmatch(entry) is None for entry in entries)
        or any(".." in PurePosixPath(entry).parts for entry in entries)
    ):
        raise EdgeSecurityError("宿主控制 PATH 必须是非空、无重复的规范绝对目录闭集")
    return {
        "PATH": ":".join(entries),
        "LANG": "C.UTF-8",
        "LC_ALL": "C.UTF-8",
        "DOCKER_CONTEXT": "default",
    }


def validate_host_control_environment(
    environment: Mapping[str, str],
) -> dict[str, str]:
    """反向验证宿主控制环境的键值与规范 PATH 结构。

    参数:
        environment（Mapping[str, str]）表示准备冻结到控制执行器的完整环境。

    返回:
        dict[str, str]: 与 :func:`host_control_environment` 逐项相同的新字典。

    异常:
        EdgeSecurityError: 键闭集、静态值或 PATH 文本不能由唯一生成器形成时抛出。

    边界:
        本函数不读取宿主文件系统。宿主命令在启动边界由
        :func:`resolve_host_control_executable` 证明完整 PATH 的 root 信任链；控制面 Python 解释器
        使用发布身份，不消费该文件系统证明。
    """

    candidate = dict(environment)
    path_value = candidate.get("PATH")
    if (
        not all(isinstance(key, str) and isinstance(value, str) for key, value in candidate.items())
        or not isinstance(path_value, str)
        or not path_value
    ):
        raise EdgeSecurityError("宿主控制环境字段非法")
    control_path = tuple(Path(item) for item in path_value.split(":"))
    expected = host_control_environment(control_path)
    if candidate != expected:
        raise EdgeSecurityError("宿主控制环境未由唯一策略生成器产生")
    return candidate


def _root_controlled_metadata(metadata: os.stat_result) -> bool:
    """判断 no-follow 元数据是否由 root 所有且不可被 group/other 写入。"""

    return metadata.st_uid == 0 and stat.S_IMODE(metadata.st_mode) & 0o022 == 0


def validate_root_controlled_directory(path: Path) -> Path:
    """逐级证明一个 POSIX 绝对目录没有链接跳转且只可由 root 替换。

    参数:
        path（Path）表示待进入宿主信任闭集的目录；其文本必须采用规范 POSIX 绝对路径。

    返回:
        Path: 与输入文本相同、已经完成逐级 no-follow 元数据校验的目录。

    异常:
        EdgeSecurityError: 路径非规范、任一级缺失、不是目录、属于链接、非 root 所有或允许
            group/other 写入时抛出。
    """

    path_text = path.as_posix()
    posix_path = PurePosixPath(path_text)
    if (
        not posix_path.is_absolute()
        or posix_path.as_posix() != path_text
        or ".." in posix_path.parts
    ):
        raise EdgeSecurityError("宿主控制目录必须是规范 POSIX 绝对路径")
    current = PurePosixPath("/")
    try:
        root_metadata = os.lstat(current.as_posix())
    except OSError as exc:
        raise _diagnostic_path_error("宿主控制目录链不可读取", current) from exc
    if (
        stat.S_ISLNK(root_metadata.st_mode)
        or not stat.S_ISDIR(root_metadata.st_mode)
        or not _root_controlled_metadata(root_metadata)
        or stat.S_IMODE(root_metadata.st_mode) & 0o100 == 0
    ):
        raise _diagnostic_path_error("宿主控制目录链必须从 root 独占的真实文件系统根开始", current)
    for part in posix_path.parts[1:]:
        current /= part
        try:
            metadata = os.lstat(current.as_posix())
        except OSError as exc:
            raise _diagnostic_path_error("宿主控制目录链不可读取", current) from exc
        if stat.S_ISLNK(metadata.st_mode) or not stat.S_ISDIR(metadata.st_mode):
            raise _diagnostic_path_error("宿主控制目录链必须是无链接真实目录", current)
        if (
            not _root_controlled_metadata(metadata)
            or stat.S_IMODE(metadata.st_mode) & 0o100 == 0
        ):
            raise _diagnostic_path_error("宿主控制目录链必须由 root 独占且不可被普通用户写入", current)
    return path


def _posix_symlink_target_components(
    target: str,
    *,
    source: PurePosixPath,
) -> tuple[bool, tuple[str, ...]]:
    """把链接文本拆为保留点段和终止目录要求的 POSIX 组件。"""

    if not target or "\x00" in target or target.startswith("//"):
        raise _diagnostic_path_error("宿主控制可执行文件链接目标非法", source)
    absolute = target.startswith("/")
    components = target.split("/")
    if absolute:
        components = components[1:]
    return absolute, tuple(components)


def _validate_host_executable_candidate(
    candidate: PurePosixPath,
    *,
    control_directories: frozenset[PurePosixPath],
) -> None:
    """逐组件解析 root 管理链接链并证明最终规范可执行文件。"""

    pending = deque(candidate.parts[1:])
    current = PurePosixPath("/")
    visited: set[PurePosixPath] = set()
    while pending:
        part = pending.popleft()
        if part in {"", "."}:
            continue
        if part == "..":
            current = current.parent
            continue
        current /= part
        try:
            metadata = os.lstat(current.as_posix())
        except OSError as exc:
            raise _diagnostic_path_error("宿主控制可执行文件链接目标不可读取", current) from exc
        if stat.S_ISLNK(metadata.st_mode):
            if current in visited:
                raise _diagnostic_path_error("宿主控制可执行文件链接链形成循环", current)
            if len(visited) >= _MAX_EXECUTABLE_SYMLINKS:
                raise _diagnostic_path_error("宿主控制可执行文件链接链超过安全上限", current)
            if metadata.st_uid != 0:
                raise _diagnostic_path_error("宿主控制可执行文件链接必须由 root 所有", current)
            visited.add(current)
            try:
                target = os.readlink(current.as_posix())
            except OSError as exc:
                raise _diagnostic_path_error("宿主控制可执行文件链接不可读取", current) from exc
            absolute, components = _posix_symlink_target_components(target, source=current)
            pending.extendleft(reversed(components))
            current = PurePosixPath("/") if absolute else current.parent
            continue
        if pending:
            if (
                not stat.S_ISDIR(metadata.st_mode)
                or not _root_controlled_metadata(metadata)
                or stat.S_IMODE(metadata.st_mode) & 0o100 == 0
            ):
                raise _diagnostic_path_error(
                    "宿主控制可执行文件目标目录链必须由 root 独占且不可被普通用户写入",
                    current,
                )
            continue
        if current.parent not in control_directories:
            raise _diagnostic_path_error("宿主控制可执行文件最终目标不在登记 PATH 目录", current)
        if (
            not stat.S_ISREG(metadata.st_mode)
            or not _root_controlled_metadata(metadata)
            or stat.S_IMODE(metadata.st_mode) & 0o111 == 0
        ):
            raise _diagnostic_path_error("宿主控制可执行文件必须是 root 独占的可执行普通文件", current)
        return
    raise _diagnostic_path_error("宿主控制可执行文件必须解析为可执行普通文件", current)


def resolve_host_control_executable(
    environment: Mapping[str, str],
    executable: str,
) -> Path:
    """从已登记 PATH 解析并证明一个宿主控制可执行文件的真实 root 信任链。

    参数:
        environment（Mapping[str, str]）表示不继承调用方变量的完整宿主控制环境。
        executable（str）表示闭合调用方选择的不含路径分隔符的命令名。

    返回:
        Path: 最终物理文件已通过完整信任链验证的 PATH 首命中绝对入口；以该入口启动可保留
            alternatives 多调用程序的 applet 名称。

    异常:
        EdgeSecurityError: 当前平台不是 POSIX、环境或命令名非法、命令缺失，或任一目录、链接、
            最终文件不能证明由 root 独占时抛出。失败发生在任何外部命令启动之前。
    """

    candidate_environment = validate_host_control_environment(environment)
    if (
        not _POSIX_HOST
        or executable not in HOST_CONTROL_EXECUTABLES
        or re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._+-]{0,127}", executable) is None
    ):
        raise EdgeSecurityError("宿主控制可执行文件未登记或不能在 POSIX 宿主解析")
    declared = tuple(PurePosixPath(item) for item in candidate_environment["PATH"].split(":"))
    physical = []
    for directory in declared:
        # 合并 /usr 的发行版将这两个入口直接链接到 PATH 内已登记的系统目录。
        target = PurePosixPath("/usr") / directory.name
        if directory.as_posix() in ("/sbin", "/bin") and target in declared:
            validate_root_controlled_directory(Path("/"))
            link = os.lstat(directory.as_posix())
            if stat.S_ISLNK(link.st_mode):
                pointed = directory.parent / os.readlink(directory.as_posix())
                if link.st_uid != 0 or link.st_gid != 0 or pointed != target:
                    raise _diagnostic_path_error("宿主系统目录别名的所有者或目标不符", directory)
                directory = target
        validate_root_controlled_directory(Path(directory.as_posix()))
        if directory not in physical:
            physical.append(directory)
    control_directories = tuple(physical)
    directory_set = frozenset(control_directories)
    for directory in control_directories:
        candidate = directory / executable
        try:
            os.lstat(candidate.as_posix())
        except FileNotFoundError:
            continue
        except OSError as exc:
            raise _diagnostic_path_error("宿主控制可执行文件候选不可读取", candidate) from exc
        _validate_host_executable_candidate(
            candidate,
            control_directories=directory_set,
        )
        return Path(candidate.as_posix())
    raise EdgeSecurityError(
        "宿主控制可执行文件不在登记 PATH 闭集",
        diagnostic_paths=tuple((directory / executable).as_posix() for directory in control_directories),
    )


def _same_file_identity(left: os.stat_result, right: os.stat_result) -> bool:
    """比较路径快照和打开描述符是否仍指向同一个未变化的普通文件。

    参数:
        left（os.stat_result）表示较早取得的文件元数据。
        right（os.stat_result）表示后续路径或描述符元数据。

    返回:
        bool: 设备、inode、类型、链接数、大小、权限、时间和所有者均未变化时返回真。
    """

    stable = (
        left.st_dev == right.st_dev
        and left.st_ino == right.st_ino
        and stat.S_ISREG(right.st_mode)
        and right.st_nlink == 1
        and left.st_size == right.st_size
        and left.st_mode == right.st_mode
        and left.st_mtime_ns == right.st_mtime_ns
    )
    if not stable or os.name == "nt":
        return stable
    return left.st_ctime_ns == right.st_ctime_ns and left.st_uid == right.st_uid and left.st_gid == right.st_gid


def read_stable_bounded_file(
    path: Path,
    *,
    maximum_bytes: int,
    label: str,
    allow_empty: bool = True,
) -> bytes:
    """从单链接普通文件描述符稳定、有界地读取受信配置或安装真源。

    参数:
        path（Path）表示待读取的文件路径。
        maximum_bytes（int）表示允许读取的最大字节数。
        label（str）表示不回显路径或内容的错误定位名称。
        allow_empty（bool）表示是否把空文件交给上层语义解析器处理。

    返回:
        bytes: 描述符读取且身份在读取前后保持一致的内容。

    异常:
        EdgeSecurityError: 上限无效，路径不可读，不是单链接普通文件，读取期间身份变化，内容为空
        或超过上限时抛出。

    安全:
        打开时使用平台支持的 ``O_NOFOLLOW`` 与 ``O_NONBLOCK``，及时拒绝类型换绑，并比较路径与
        描述符的读取前后元数据；边缘运行配置、发布指针、PKI 输入和安装真源均复用本入口。
    """

    if type(maximum_bytes) is not int or maximum_bytes <= 0:
        raise EdgeSecurityError(f"{label}大小上限必须为正整数")
    if path.is_symlink():
        raise _diagnostic_path_error(f"{label}必须是单链接普通文件", path)
    try:
        before = path.stat(follow_symlinks=False)
    except OSError as exc:
        raise _diagnostic_path_error(f"{label}不可读取", path) from exc
    if not stat.S_ISREG(before.st_mode) or before.st_nlink != 1:
        raise _diagnostic_path_error(f"{label}必须是单链接普通文件", path)

    flags = os.O_RDONLY | getattr(os, "O_BINARY", 0) | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    descriptor = -1
    try:
        descriptor = os.open(path, flags)
        opened = os.fstat(descriptor)
        if not _same_file_identity(before, opened):
            raise _diagnostic_path_error(f"{label}在读取期间发生变化", path)
        with os.fdopen(descriptor, "rb", closefd=True) as stream:
            descriptor = -1
            content = stream.read(maximum_bytes + 1)
            opened_after = os.fstat(stream.fileno())
    except EdgeSecurityError:
        raise
    except OSError as exc:
        raise _diagnostic_path_error(f"{label}不可读取", path) from exc
    finally:
        if descriptor >= 0:
            os.close(descriptor)

    try:
        after = path.stat(follow_symlinks=False)
    except OSError as exc:
        raise _diagnostic_path_error(f"{label}在读取期间发生变化", path) from exc
    if not _same_file_identity(opened, opened_after) or not _same_file_identity(opened_after, after):
        raise _diagnostic_path_error(f"{label}在读取期间发生变化", path)
    if len(content) > maximum_bytes:
        raise _diagnostic_path_error(f"{label}超过大小上限", path)
    if not allow_empty and not content:
        raise _diagnostic_path_error(f"{label}不得为空", path)
    return content


@dataclass(frozen=True, slots=True)
class TlsPolicy:
    """保存 Caddy 证书挂载、TLS 版本和应用协议合同。"""

    certificate_host_environment: str
    private_key_host_environment: str
    certificate_container_path: str
    private_key_container_path: str
    certificate_host_mode: int
    private_key_host_mode: int
    certificate_max_bytes: int
    private_key_max_bytes: int
    certificate_requires_gateway_user_owner: bool
    private_key_requires_gateway_user_owner: bool
    minimum_version: str
    maximum_version: str
    application_protocols: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class AclPolicy:
    """保存 ACL 输入环境键及 iptables 链身份。"""

    source_cidr_environment: str
    system_chain: str
    managed_chain: str
    bindings_environment: str

    @property
    def exposure_environment_names(self) -> tuple[str, ...]:
        """返回当前策略要求的来源与监听输入键。"""
        return self.source_cidr_environment, self.bindings_environment


@dataclass(frozen=True, slots=True)
class ComposePolicy:
    """保存当前 release、Compose 与拓扑文件的稳定定位合同。"""

    project_environment: str
    environment_file: Path
    compose_file: Path
    production_override_file: Path
    topology_file: Path
    topology_schema: str
    backend_role: str
    gateway_role: str
    release_identity_file: Path
    release_identity_schema: str
    knowledge_query_file: Path

    def files(self, release_root: Path, *, override_file: Path | None) -> tuple[Path, ...]:
        """按自身冻结合同投影唯一文件顺序；候选和正式调用者只选择最后的覆盖文件。"""

        return (
            release_root / self.compose_file,
            release_root / self.knowledge_query_file,
            *((override_file,) if override_file is not None else ()),
        )


@dataclass(frozen=True, slots=True)
class SystemdPolicy:
    """保存 ACL/gateway unit、安装入口和当前 release 指针路径。"""

    acl_unit: str
    gateway_unit: str
    unit_directory: Path
    runtime_source: Path
    runtime_executable: Path
    operator_source: Path
    operator_executable: Path
    policy_path: Path
    release_pointer_path: Path
    control_path: tuple[Path, ...]

    @property
    def managed_file_targets(self) -> tuple[Path, ...]:
        """返回当前安装器管理且不含动态 unit 名称的宿主文件目标闭集。

        返回:
            tuple[Path, ...]: 运行入口、策略、release 指针和人工运维入口的唯一目标。
        """

        return (
            self.runtime_executable,
            self.policy_path,
            self.release_pointer_path,
            self.operator_executable,
        )

    @property
    def start_order(self) -> tuple[str, ...]:
        """按依赖关系返回边缘 unit 的启动顺序。

        返回:
            tuple[str, ...]: ACL 就绪后再启动 gateway 的 unit 名称序列。
        """

        return self.acl_unit, self.gateway_unit

    @property
    def stop_order(self) -> tuple[str, ...]:
        """按依赖关系返回边缘 unit 的停止顺序。

        返回:
            tuple[str, ...]: 启动顺序的逆序投影。
        """

        return tuple(reversed(self.start_order))

    @property
    def unit_names(self) -> tuple[str, ...]:
        """返回生命周期策略登记的完整 unit 闭集。

        返回:
            tuple[str, ...]: 与启动顺序共享同一角色定义的 unit 名称。
        """

        return self.start_order


@dataclass(frozen=True, slots=True)
class PkiPolicy:
    """保存离线根 CA 与服务器证书的算法、身份和有效期。"""

    root_common_name: str
    server_common_name: str
    root_rsa_bits: int
    server_rsa_bits: int
    root_validity_days: int
    server_validity_days: int
    signature_hash: str


@dataclass(frozen=True, slots=True)
class EdgeRuntimePolicy:
    """保存边缘 TLS、ACL、Compose、systemd 与 PKI 的完整机器合同。"""

    tls: TlsPolicy
    acl: AclPolicy
    compose: ComposePolicy
    systemd: SystemdPolicy
    pki: PkiPolicy


@dataclass(frozen=True, slots=True)
class EdgeRuntimePolicyDocument:
    """绑定同一次稳定读取产生的类型化策略和原始 JSON object。"""

    policy: EdgeRuntimePolicy
    source: dict[str, object]


@dataclass(frozen=True, slots=True)
class EdgeRuntimeConfig:
    """保存当前 release 从单一部署 env 解析出的边缘运行值。"""

    release_root: Path
    env_file: Path
    compose_files: tuple[Path, ...]
    project_name: str
    backend_service: str
    gateway_service: str
    gateway_container_port: int
    container_network: ipaddress.IPv4Network
    exposure: ProductionEdgeExposure
    certificate_host_file: Path
    private_key_host_file: Path
    instance_id: str | None = None

    @property
    def compose_file(self) -> Path:
        """返回决定 Compose 工作目录的基础文件（Path）。"""

        return self.compose_files[0]


@dataclass(frozen=True, slots=True)
class TlsFileRequirement:
    """中央部署绑定投影出的单个 TLS 宿主文件要求。"""

    role: str
    host_environment_name: str
    container_path: str
    host_mode: int
    requires_gateway_user_owner: bool
    max_bytes: int


_POLICY_ROOT_FIELDS: Final[frozenset[str]] = frozenset(
    {"schema", "tls", "acl", "compose", "systemd", "pki"}
)
_TLS_RUNTIME_FIELDS: Final[frozenset[str]] = frozenset(
    {
        "certificate_host_environment",
        "private_key_host_environment",
        "certificate_container_path",
        "private_key_container_path",
        "minimum_version",
        "maximum_version",
        "application_protocols",
    }
)
_TLS_DEPLOYMENT_FIELDS: Final[frozenset[str]] = frozenset(
    {
        "certificate_host_mode",
        "private_key_host_mode",
        "certificate_max_bytes",
        "private_key_max_bytes",
        "certificate_requires_gateway_user_owner",
        "private_key_requires_gateway_user_owner",
    }
)
_ACL_FIELDS: Final[frozenset[str]] = frozenset(
    {
        "source_cidr_environment",
        "bindings_environment",
        "system_chain",
        "managed_chain",
    }
)
_COMPOSE_RUNTIME_FIELDS: Final[frozenset[str]] = frozenset(
    {
        "project_environment",
        "environment_file",
        "compose_file",
        "topology_file",
    }
)
_COMPOSE_PRODUCTION_FIELDS: Final[frozenset[str]] = frozenset(
    {"production_override_file"}
)
_COMPOSE_RELEASE_FIELDS: Final[frozenset[str]] = frozenset(
    {
        "topology_schema",
        "backend_role",
        "gateway_role",
        "release_identity_file",
        "release_identity_schema",
    }
)
_SYSTEMD_RUNTIME_FIELDS: Final[frozenset[str]] = frozenset(
    {
        "acl_unit",
        "gateway_unit",
        "unit_directory",
        "runtime_source",
        "runtime_executable",
        "policy_path",
        "release_pointer_path",
    }
)
_SYSTEMD_CONTROL_FIELDS: Final[frozenset[str]] = frozenset({"control_path"})
_SYSTEMD_OPERATOR_FIELDS: Final[frozenset[str]] = frozenset({"operator_source", "operator_executable"})
_PKI_FIELDS: Final[frozenset[str]] = frozenset(
    {
        "root_common_name",
        "server_common_name",
        "root_rsa_bits",
        "server_rsa_bits",
        "root_validity_days",
        "server_validity_days",
        "signature_hash",
    }
)


_CURRENT_POLICY_SECTION_FIELDS: Final[Mapping[str, frozenset[str]]] = MappingProxyType(
    {
        "tls": _TLS_RUNTIME_FIELDS | _TLS_DEPLOYMENT_FIELDS,
        "acl": _ACL_FIELDS,
        "compose": _COMPOSE_RUNTIME_FIELDS | _COMPOSE_PRODUCTION_FIELDS | _COMPOSE_RELEASE_FIELDS
        | {"knowledge_query_file"},
        "systemd": _SYSTEMD_RUNTIME_FIELDS | _SYSTEMD_CONTROL_FIELDS | _SYSTEMD_OPERATOR_FIELDS,
        "pki": _PKI_FIELDS,
    }
)


def _unique_object(pairs: list[tuple[str, object]]) -> dict[str, object]:
    """构造无重复键 JSON object。

    参数:
        pairs（list[tuple[str, object]]）表示 JSON 解码器交付的对象键值对。

    返回:
        dict[str, object]: 保持输入顺序且无重复键的字典。

    异常:
        ValueError: 任一层级出现重复键时抛出。
    """

    result: dict[str, object] = {}
    for key, value in pairs:
        if key in result:
            raise ValueError(f"JSON 包含重复键: {key}")
        result[key] = value
    return result


def _read_json(path: Path, *, label: str) -> dict[str, object]:
    """有界读取一个无重复键 UTF-8 JSON object。

    参数:
        path（Path）表示待读取的普通文件。
        label（str）表示不含路径值的错误定位标签。

    返回:
        dict[str, object]: JSON 根对象。

    异常:
        EdgeSecurityError: 文件缺失、过大、编码、语法或根形态不合法时抛出。
    """

    raw = read_stable_bounded_file(
        path,
        maximum_bytes=_MAX_JSON_BYTES,
        label=label,
    )
    try:
        document: object = json.loads(
            raw.decode("utf-8"),
            object_pairs_hook=_unique_object,
            parse_constant=lambda value: (_ for _ in ()).throw(ValueError(f"非标准 JSON 常量: {value}")),
        )
    except ValueError as exc:
        raise _diagnostic_path_error(f"{label}不是合法 UTF-8 JSON", path) from exc
    if not isinstance(document, dict) or not all(isinstance(key, str) for key in document):
        raise _diagnostic_path_error(f"{label}根节点必须是字符串键 object", path)
    return document


def _closed_object(
    value: object,
    *,
    keys: frozenset[str],
    label: str,
) -> dict[str, object]:
    """读取键集合精确闭合的 JSON object。

    参数:
        value（object）表示尚未信任的 JSON 节点。
        keys（frozenset[str]）表示必须完整出现的键集合。
        label（str）表示错误定位标签。

    返回:
        dict[str, object]: 已证明键集合闭合的原对象。

    异常:
        EdgeSecurityError: 节点形态或键集合漂移时抛出。
    """

    if not isinstance(value, dict) or not all(isinstance(key, str) for key in value) or set(value) != keys:
        raise EdgeSecurityError(f"{label}键集合不完整")
    return value


def _required_string(value: object, *, label: str) -> str:
    """读取不含控制字符的非空字符串。

    参数:
        value（object）表示尚未信任的字段值。
        label（str）表示错误定位标签。

    返回:
        str: 原样返回的非空字符串。

    异常:
        EdgeSecurityError: 值不是字符串、为空或包含控制字符时抛出。
    """

    if (
        not isinstance(value, str)
        or not value
        or value != value.strip()
        or any(ord(character) < 32 or ord(character) == 127 for character in value)
    ):
        raise EdgeSecurityError(f"{label}必须是无控制字符的非空字符串")
    return value


def _required_positive_int(value: object, *, label: str) -> int:
    """读取不接受 bool 的正整数。

    参数:
        value（object）表示尚未信任的字段值。
        label（str）表示错误定位标签。

    返回:
        int: 一到 2147483647 的整数。

    异常:
        EdgeSecurityError: 值不是受支持范围内的整数时抛出。
    """

    if type(value) is not int or not 1 <= value <= 2_147_483_647:
        raise EdgeSecurityError(f"{label}必须是正整数")
    return value


def _required_bool(value: object, *, label: str) -> bool:
    """读取 JSON 中必需的布尔值。

    参数:
        value（object）表示尚未信任的 JSON 值。
        label（str）表示诊断使用的字段名称。

    返回:
        bool: 原始布尔值。

    异常:
        EdgeSecurityError: 值不是布尔值时抛出。
    """

    if type(value) is not bool:
        raise EdgeSecurityError(f"{label}必须是布尔值")
    return value


def _required_sequence(value: object, *, label: str) -> tuple[object, ...]:
    """读取 JSON 中必需的非空数组。

    参数:
        value（object）表示尚未信任的 JSON 值。
        label（str）表示诊断使用的字段名称。

    返回:
        tuple[object, ...]: 保持原始顺序的非空成员。

    异常:
        EdgeSecurityError: 值不是非空 JSON 数组时抛出。
    """

    if not isinstance(value, list) or not value:
        raise EdgeSecurityError(f"{label}必须是非空数组")
    return tuple(value)


def _repository_relative_path(value: object, *, label: str) -> Path:
    """读取不含点段的仓库相对 POSIX 路径。

    参数:
        value（object）表示尚未信任的路径文本。
        label（str）表示错误定位标签。

    返回:
        Path: 可安全拼接到 release 根的相对路径。

    异常:
        EdgeSecurityError: 路径绝对、为空、含点段或反斜杠时抛出。
    """

    text = _required_string(value, label=label)
    posix_path = PurePosixPath(text)
    if (
        posix_path.is_absolute()
        or not posix_path.parts
        or posix_path.as_posix() != text
        or any(part in {"", ".", ".."} for part in posix_path.parts)
        or "\\" in text
    ):
        raise EdgeSecurityError(f"{label}必须是无点段的仓库相对路径")
    return Path(*posix_path.parts)


def _absolute_path(value: object, *, label: str) -> PurePosixPath:
    """读取规范绝对路径；Windows 本机路径也必须使用正斜杠文本。

    参数:
        value（object）表示尚未信任的路径文本。
        label（str）表示错误定位标签。

    返回:
        PurePosixPath: 没有点段、保留本机盘符的规范路径文本。

    异常:
        EdgeSecurityError: 路径非绝对、含点段或不是规范正斜杠形式时抛出。
    """

    text = _required_string(value, label=label)
    path = PurePosixPath(text)
    native_absolute = os.name == "nt" and Path(text).is_absolute()
    if (
        (not path.is_absolute() and not native_absolute)
        or path.as_posix() != text
        or any(part in {".", ".."} for part in path.parts)
    ):
        raise EdgeSecurityError(f"{label}必须是规范绝对路径")
    return path


def _parse_edge_runtime_policy(source: dict[str, object]) -> EdgeRuntimePolicy:
    """校验边缘策略 Schema、逐节字段和值，构造不可变策略。

    参数:
        source（dict[str, object]）表示无重复键且顶层为 object 的策略文档。

    返回:
        EdgeRuntimePolicy: 通过闭集、路径、算法和 unit 身份校验的不可变策略。

    异常:
        EdgeSecurityError: Schema、字段闭集或任一值不合法时抛出。
    """

    root = source
    if set(root) != _POLICY_ROOT_FIELDS:
        raise EdgeSecurityError("边缘策略根键集合不完整")
    if root.get("schema") != EDGE_RUNTIME_POLICY_SCHEMA:
        raise EdgeSecurityError("边缘策略 Schema 不受支持")
    tls_raw = _closed_object(
        root.get("tls"),
        keys=_CURRENT_POLICY_SECTION_FIELDS["tls"],
        label="tls.",
    )
    protocols = tls_raw.get("application_protocols")
    if (
        not isinstance(protocols, list)
        or not protocols
        or any(
            not isinstance(protocol, str) or protocol not in _SUPPORTED_APPLICATION_PROTOCOLS for protocol in protocols
        )
        or len(protocols) != len(set(protocols))
    ):
        raise EdgeSecurityError("TLS 应用协议必须是受支持且不重复的非空列表")
    tls = TlsPolicy(
        certificate_host_environment=_required_string(
            tls_raw.get("certificate_host_environment"),
            label="TLS 证书环境键",
        ),
        private_key_host_environment=_required_string(
            tls_raw.get("private_key_host_environment"),
            label="TLS 私钥环境键",
        ),
        certificate_container_path=str(
            _absolute_path(
                tls_raw.get("certificate_container_path"),
                label="TLS 证书容器路径",
            )
        ),
        private_key_container_path=str(
            _absolute_path(
                tls_raw.get("private_key_container_path"),
                label="TLS 私钥容器路径",
            )
        ),
        certificate_host_mode=_required_positive_int(
            tls_raw.get("certificate_host_mode"),
            label="TLS 证书权限",
        ),
        private_key_host_mode=_required_positive_int(
            tls_raw.get("private_key_host_mode"),
            label="TLS 私钥权限",
        ),
        certificate_max_bytes=_required_positive_int(
            tls_raw.get("certificate_max_bytes"),
            label="TLS 证书大小上限",
        ),
        private_key_max_bytes=_required_positive_int(
            tls_raw.get("private_key_max_bytes"),
            label="TLS 私钥大小上限",
        ),
        certificate_requires_gateway_user_owner=_required_bool(
            tls_raw.get("certificate_requires_gateway_user_owner"),
            label="TLS 证书 gateway owner 要求",
        ),
        private_key_requires_gateway_user_owner=_required_bool(
            tls_raw.get("private_key_requires_gateway_user_owner"),
            label="TLS 私钥 gateway owner 要求",
        ),
        minimum_version=_required_string(
            tls_raw.get("minimum_version"),
            label="TLS 最低版本",
        ),
        maximum_version=_required_string(
            tls_raw.get("maximum_version"),
            label="TLS 最高版本",
        ),
        application_protocols=tuple(protocols),
    )
    minimum_order = _SUPPORTED_TLS_VERSION_ORDER.get(tls.minimum_version)
    maximum_order = _SUPPORTED_TLS_VERSION_ORDER.get(tls.maximum_version)
    if (
        minimum_order is None
        or maximum_order is None
        or minimum_order > maximum_order
        or tls.certificate_container_path == tls.private_key_container_path
        or tls.certificate_host_mode > 0o777
        or tls.private_key_host_mode > 0o777
    ):
        raise EdgeSecurityError("TLS 版本或证书挂载路径不符合当前策略")

    acl_raw = _closed_object(
        root.get("acl"),
        keys=_CURRENT_POLICY_SECTION_FIELDS["acl"],
        label="acl.",
    )
    acl = AclPolicy(
        source_cidr_environment=_required_string(
            acl_raw.get("source_cidr_environment"),
            label="ACL 来源环境键",
        ),
        system_chain=_required_string(
            acl_raw.get("system_chain"),
            label="ACL 系统链",
        ),
        managed_chain=_required_string(
            acl_raw.get("managed_chain"),
            label="ACL 受管链",
        ),
        bindings_environment=_required_string(acl_raw.get("bindings_environment"), label="ACL 监听集合环境键"),
    )
    environment_names = (
        tls.certificate_host_environment,
        tls.private_key_host_environment,
        *acl.exposure_environment_names,
    )
    if any(_ENV_NAME_PATTERN.fullmatch(name) is None for name in environment_names):
        raise EdgeSecurityError("边缘策略环境键名称非法")
    if (
        acl.system_chain != "DOCKER-USER"
        or _CHAIN_PATTERN.fullmatch(acl.managed_chain) is None
        or acl.managed_chain == acl.system_chain
    ):
        raise EdgeSecurityError("ACL 链身份不符合 Docker 前置边界")

    compose_raw = _closed_object(
        root.get("compose"),
        keys=_CURRENT_POLICY_SECTION_FIELDS["compose"],
        label="compose.",
    )
    compose = ComposePolicy(
        project_environment=_required_string(
            compose_raw.get("project_environment"),
            label="Compose 项目环境键",
        ),
        environment_file=_repository_relative_path(
            compose_raw.get("environment_file"),
            label="Compose env 路径",
        ),
        compose_file=_repository_relative_path(
            compose_raw.get("compose_file"),
            label="Compose 文件路径",
        ),
        production_override_file=_repository_relative_path(
            compose_raw["production_override_file"],
            label="正式 Compose 覆盖文件路径",
        ),
        knowledge_query_file=(
            _repository_relative_path(compose_raw["knowledge_query_file"], label="知识查询 Compose 文件路径")
        ),
        topology_file=_repository_relative_path(
            compose_raw.get("topology_file"),
            label="拓扑文件路径",
        ),
        topology_schema=_required_string(
            compose_raw.get("topology_schema"),
            label="拓扑 Schema",
        ),
        backend_role=_required_string(
            compose_raw.get("backend_role"),
            label="backend 拓扑角色",
        ),
        gateway_role=_required_string(
            compose_raw.get("gateway_role"),
            label="gateway 拓扑角色",
        ),
        release_identity_file=_repository_relative_path(
            compose_raw.get("release_identity_file"),
            label="发布身份路径",
        ),
        release_identity_schema=_required_string(
            compose_raw.get("release_identity_schema"),
            label="发布身份 Schema",
        ),
    )
    all_environment_names = (*environment_names, compose.project_environment)
    if (
        _ENV_NAME_PATTERN.fullmatch(compose.project_environment) is None
        or len(set(all_environment_names)) != len(all_environment_names)
        or not compose.topology_schema
        or compose.backend_role == compose.gateway_role
        or (
            compose.production_override_file
            in {
                compose.environment_file,
                compose.compose_file,
                compose.topology_file,
                compose.release_identity_file,
            }
        )
    ):
        raise EdgeSecurityError("边缘策略环境键或 Compose 路径合同非法")

    systemd_raw = _closed_object(
        root.get("systemd"),
        keys=_CURRENT_POLICY_SECTION_FIELDS["systemd"],
        label="systemd.",
    )
    operator_source_value = systemd_raw.get("operator_source")
    operator_executable_value = systemd_raw.get("operator_executable")
    if operator_source_value is None or operator_executable_value is None:
        raise EdgeSecurityError("当前边缘策略必须登记宿主运维入口真源和目标")
    operator_source = _repository_relative_path(
        operator_source_value,
        label="宿主运维入口真源",
    )
    operator_executable = Path(
        str(
            _absolute_path(
                operator_executable_value,
                label="宿主运维入口",
            )
        )
    )
    systemd = SystemdPolicy(
        acl_unit=_required_string(systemd_raw.get("acl_unit"), label="ACL unit"),
        gateway_unit=_required_string(
            systemd_raw.get("gateway_unit"),
            label="gateway unit",
        ),
        unit_directory=Path(
            str(
                _absolute_path(
                    systemd_raw.get("unit_directory"),
                    label="systemd unit 目录",
                )
            )
        ),
        runtime_source=_repository_relative_path(
            systemd_raw.get("runtime_source"),
            label="边缘运行入口真源",
        ),
        runtime_executable=Path(
            str(
                _absolute_path(
                    systemd_raw.get("runtime_executable"),
                    label="systemd 运行入口",
                )
            )
        ),
        operator_source=operator_source,
        operator_executable=operator_executable,
        policy_path=Path(
            str(
                _absolute_path(
                    systemd_raw.get("policy_path"),
                    label="systemd 策略路径",
                )
            )
        ),
        release_pointer_path=Path(
            str(
                _absolute_path(
                    systemd_raw.get("release_pointer_path"),
                    label="systemd release 指针",
                )
            )
        ),
        control_path=tuple(
            Path(
                str(
                    _absolute_path(
                        item,
                        label="宿主控制 PATH 目录",
                    )
                )
            )
            for item in _required_sequence(
                systemd_raw.get("control_path"),
                label="systemd control_path",
            )
        ),
    )
    install_targets = systemd.managed_file_targets
    if (
        _SYSTEMD_UNIT_PATTERN.fullmatch(systemd.acl_unit) is None
        or _SYSTEMD_UNIT_PATTERN.fullmatch(systemd.gateway_unit) is None
        or systemd.acl_unit == systemd.gateway_unit
        or any(
            _SYSTEMD_FILE_PATH_PATTERN.fullmatch(
                path.as_posix()[2:] if os.name == "nt" and path.drive else path.as_posix()
            ) is None
            for path in (
                systemd.unit_directory,
                *install_targets,
            )
        )
        or any(
            _HOST_CONTROL_PATH_PATTERN.fullmatch(
                path.as_posix()[2:] if os.name == "nt" and path.drive else path.as_posix()
            ) is None
            for path in systemd.control_path
        )
        or len(set(install_targets)) != len(install_targets)
        or not systemd.control_path
        or len(systemd.control_path) != len(set(systemd.control_path))
        or systemd.operator_executable.parent not in systemd.control_path
    ):
        raise EdgeSecurityError("systemd unit 或安装路径合同非法")

    pki_raw = _closed_object(
        root.get("pki"),
        keys=_CURRENT_POLICY_SECTION_FIELDS["pki"],
        label="pki.",
    )
    pki = PkiPolicy(
        root_common_name=_required_string(
            pki_raw.get("root_common_name"),
            label="根 CA 身份",
        ),
        server_common_name=_required_string(
            pki_raw.get("server_common_name"),
            label="服务器证书身份",
        ),
        root_rsa_bits=_required_positive_int(
            pki_raw.get("root_rsa_bits"),
            label="根 CA RSA 位数",
        ),
        server_rsa_bits=_required_positive_int(
            pki_raw.get("server_rsa_bits"),
            label="服务器 RSA 位数",
        ),
        root_validity_days=_required_positive_int(
            pki_raw.get("root_validity_days"),
            label="根 CA 有效期",
        ),
        server_validity_days=_required_positive_int(
            pki_raw.get("server_validity_days"),
            label="服务器证书有效期",
        ),
        signature_hash=_required_string(
            pki_raw.get("signature_hash"),
            label="签名哈希",
        ),
    )
    if (
        pki.root_rsa_bits < 4096
        or pki.server_rsa_bits < 3072
        or pki.signature_hash not in {"sha256", "sha384", "sha512"}
        or pki.server_validity_days > 397
        or pki.root_validity_days <= pki.server_validity_days
    ):
        raise EdgeSecurityError("PKI 算法、密钥强度或有效期关系不符合当前策略")
    return EdgeRuntimePolicy(
        tls=tls,
        acl=acl,
        compose=compose,
        systemd=systemd,
        pki=pki,
    )


def load_edge_runtime_policy_document(path: Path) -> EdgeRuntimePolicyDocument:
    """通过一次稳定文件读取加载类型化边缘策略及其源文档。

    参数:
        path（Path）表示已登记 Schema 的边缘策略 JSON 路径。

    返回:
        EdgeRuntimePolicyDocument: 绑定同一文件身份的类型化策略和原始 JSON object。

    异常:
        EdgeSecurityError: 文件、Schema、字段闭集或任一值不合法时抛出。
    """

    source = _read_json(path, label="边缘策略")
    return EdgeRuntimePolicyDocument(
        policy=_parse_edge_runtime_policy(source),
        source=source,
    )


def parse_edge_runtime_policy_document(
    source: dict[str, object],
) -> EdgeRuntimePolicyDocument:
    """从已稳定读取的 object 构造符合 EDGE_RUNTIME_POLICY_SCHEMA 的策略文档。

    调用方负责证明 object 来自其声明的稳定文件身份；本入口不读取或修改文件。
    它用于让部署控制面复用本模块唯一的字段和值校验，而不复制边缘策略解析逻辑。

    参数:
        source（dict[str, object]）表示无重复键且已由稳定读取边界取得的策略文档。

    返回:
        EdgeRuntimePolicyDocument: 绑定源文档副本的类型化策略。

    异常:
        EdgeSecurityError: Schema、字段闭集或任一值不合法时抛出。
    """

    document = dict(source)
    return EdgeRuntimePolicyDocument(
        policy=_parse_edge_runtime_policy(document),
        source=document,
    )


def load_edge_runtime_policy(path: Path) -> EdgeRuntimePolicy:
    """严格加载独立边缘运行策略。

    参数:
        path（Path）表示已登记 Schema 的边缘策略 JSON 路径。

    返回:
        EdgeRuntimePolicy: 通过闭集、路径、算法和 unit 身份校验的不可变策略。

    异常:
        EdgeSecurityError: 文件、Schema、字段闭集或任一值不合法时抛出。
    """

    return load_edge_runtime_policy_document(path).policy


class DeploymentEnvironmentSyntaxError(EdgeSecurityError):
    """环境赋值语法错误，只携带可公开的行号、已识别键和修复说明。"""

    def __init__(self, code: str, reason: str, remediation: str, *, key: str | None = None) -> None:
        super().__init__(reason)
        self.code = code
        self.key = key
        self.remediation = remediation


def parse_deployment_environment(path: Path) -> dict[str, str]:
    """按无执行语义子集读取当前 release 的唯一部署 env。

    参数:
        path（Path）表示策略登记且不超过 256 KiB 的 UTF-8 完整部署环境文件。

    返回:
        dict[str, str]: 无重复的环境键和值；只移除匹配的最外层引号。

    异常:
        EdgeSecurityError: 文件、编码、行语法、键名、重复键或控制字符不合法时抛出。

    安全:
        不执行 ``source``、变量展开、命令替换或转义处理，错误不回显值。
    """

    raw = read_stable_bounded_file(
        path,
        maximum_bytes=DEPLOYMENT_ENV_MAX_BYTES,
        label="部署 env",
    )
    try:
        text = raw.decode("utf-8")
    except UnicodeError as exc:
        raise EdgeSecurityError("部署 env 必须使用 UTF-8") from exc
    return parse_deployment_environment_text(text)


def parse_deployment_environment_text(text: str) -> dict[str, str]:
    """按行读取唯一大写键和字面值，去除等号两侧空白及成对外层引号。"""

    values: dict[str, str] = {}
    for line_number, raw_line in enumerate(text.split("\n"), start=1):
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        name, separator, raw_value = line.partition("=")
        name = name.strip()
        value = raw_value.strip()
        if not separator:
            raise DeploymentEnvironmentSyntaxError("ENV_LINE_INVALID", f"部署 env 第 {line_number} 行缺少赋值分隔符",
                                                   "使用 KEY=value 且不要使用 export、命令或续行")
        if _ENV_NAME_PATTERN.fullmatch(name) is None:
            raise DeploymentEnvironmentSyntaxError("ENV_KEY_INVALID", f"部署 env 第 {line_number} 行键名非法",
                                                   "使用规范大写键名")
        if name in values:
            raise DeploymentEnvironmentSyntaxError("ENV_KEY_INVALID", f"部署 env 键重复: {name}",
                                                   "每个键只保留一次赋值", key=name)
        if value.startswith(("'", '"')):
            if len(value) < 2 or value[-1] != value[0]:
                raise DeploymentEnvironmentSyntaxError("ENV_VALUE_INVALID", f"部署 env 第 {line_number} 行引号不闭合",
                                                       "补齐赋值两端的引号", key=name)
            value = value[1:-1]
        if any(ord(character) < 32 or ord(character) == 127 for character in value):
            raise DeploymentEnvironmentSyntaxError("ENV_VALUE_INVALID", f"部署 env 第 {line_number} 行包含控制字符",
                                                   "移除控制字符，不要改用 shell 转义", key=name)
        values[name] = value
    return values


def resolve_release_pointer(path: Path) -> Path:
    """读取 root 管理的当前 release 路径指针。

    参数:
        path（Path）表示只包含一行绝对 release 路径的普通文件。

    返回:
        Path: 已解析且无符号链接的真实 release 目录。

    异常:
        EdgeSecurityError: 指针不可读、内容不规范、目录缺失或任何父链为链接时抛出。
    """

    raw = read_stable_bounded_file(
        path,
        maximum_bytes=_MAX_JSON_BYTES,
        label="当前 release 指针",
    )
    try:
        text = raw.decode("utf-8")
    except UnicodeError as exc:
        raise _diagnostic_path_error("当前 release 指针必须使用 UTF-8", path) from exc
    value = text.rstrip("\n")
    if not value or "\n" in value or "\x00" in value or value != value.strip():
        raise _diagnostic_path_error("当前 release 指针必须只含一行规范路径", path)
    release_root = Path(value)
    if not release_root.is_absolute():
        raise _diagnostic_path_error("当前 release 指针必须是绝对路径", path)
    diagnostic_paths = (path.as_posix(), release_root.as_posix())
    try:
        resolved = release_root.resolve(strict=True)
    except OSError as exc:
        raise EdgeSecurityError(
            "当前 release 目录不存在",
            diagnostic_paths=diagnostic_paths,
        ) from exc
    if resolved != release_root or not release_root.is_dir():
        raise EdgeSecurityError(
            "当前 release 必须是无链接真实目录",
            diagnostic_paths=diagnostic_paths,
        )
    return release_root


def _resolve_host_file(env_file: Path, raw_value: str, *, label: str) -> Path:
    """把 TLS 宿主文件引用解析为 env 目录内或显式绝对路径。

    参数:
        env_file（Path）表示当前 release 的绝对部署 env 路径。
        raw_value（str）表示环境键中的路径文本。
        label（str）表示错误定位标签。

    返回:
        Path: 词法规范且不通过父级逃逸 env 目录的绝对路径。

    异常:
        EdgeSecurityError: 值为空、含控制字符、相对路径逃逸或路径不规范时抛出。
    """

    if (
        not raw_value
        or raw_value != raw_value.strip()
        or any(ord(character) < 32 or ord(character) == 127 for character in raw_value)
    ):
        raise EdgeSecurityError(f"{label}路径为空或含控制字符")
    path = Path(raw_value)
    if path.is_absolute():
        if any(part in {".", ".."} for part in path.parts):
            raise EdgeSecurityError(f"{label}绝对路径不规范")
        return path
    if any(part in {"", ".", ".."} for part in path.parts):
        raise EdgeSecurityError(f"{label}相对路径含点段")
    return env_file.parent / path


def load_edge_runtime_config(
    policy: EdgeRuntimePolicy,
    release_root: Path,
) -> EdgeRuntimeConfig:
    """从当前 release 的 env 与机器拓扑构造边缘运行值。

    参数:
        policy（EdgeRuntimePolicy）表示已验证的独立边缘策略。
        release_root（Path）表示无链接的当前发布根。

    返回:
        EdgeRuntimeConfig: 绑定唯一项目、宿主监听地址端口对、来源 `/32` 集合和 TLS 文件的配置。

    异常:
        EdgeSecurityError: 路径、env、拓扑、来源、目标、项目或 TLS 引用不符合生产约束时抛出。
    """

    if not release_root.is_absolute():
        raise EdgeSecurityError("release 根必须是绝对路径")
    env_file = release_root / policy.compose.environment_file
    compose_files = policy.compose.files(
        release_root,
        override_file=release_root / policy.compose.production_override_file,
    )
    topology_file = release_root / policy.compose.topology_file
    values = parse_deployment_environment(env_file)
    required_names = (
        policy.compose.project_environment,
        *policy.acl.exposure_environment_names,
        policy.tls.certificate_host_environment,
        policy.tls.private_key_host_environment,
    )
    if any(not values.get(name) for name in required_names):
        raise EdgeSecurityError("边缘运行所需部署 env 键缺失或为空")
    project_name = values[policy.compose.project_environment]
    if _PROJECT_NAME_PATTERN.fullmatch(project_name) is None:
        raise EdgeSecurityError("Compose 项目名非法")
    exposure = ProductionEdgeExposure.from_environment(values, policy.acl)

    (
        backend_service,
        gateway_service,
        gateway_port,
        container_network,
    ) = _load_runtime_topology_projection(
        topology_file,
        topology_schema=policy.compose.topology_schema,
        backend_role=policy.compose.backend_role,
        gateway_role=policy.compose.gateway_role,
    )
    if backend_service == gateway_service or gateway_port > 65_535:
        raise EdgeSecurityError("运行拓扑服务名或 gateway 端口非法")
    certificate = _resolve_host_file(
        env_file,
        values[policy.tls.certificate_host_environment],
        label="TLS 证书",
    )
    private_key = _resolve_host_file(
        env_file,
        values[policy.tls.private_key_host_environment],
        label="TLS 私钥",
    )
    if certificate == private_key:
        raise EdgeSecurityError("TLS 证书与私钥必须使用独立宿主文件")
    instance_id = values.get("DEPLOYMENT_INSTANCE_ID")
    if _INSTANCE_CHAIN_PATTERN.fullmatch(policy.acl.managed_chain) is not None:
        if (not isinstance(instance_id, str) or re.fullmatch(r"[0-9a-f]{16}", instance_id) is None
                or policy.acl.managed_chain != f"LYRAFLOCK_I_{instance_id.upper()}"):
            raise EdgeSecurityError("实例运行环境与冻结 ACL 身份不一致")
    elif instance_id is not None:
        raise EdgeSecurityError("实例运行环境不能使用宿主单例策略")
    return EdgeRuntimeConfig(
        release_root=release_root,
        env_file=env_file,
        compose_files=compose_files,
        project_name=project_name,
        backend_service=backend_service,
        gateway_service=gateway_service,
        gateway_container_port=gateway_port,
        container_network=container_network,
        exposure=exposure,
        certificate_host_file=certificate,
        private_key_host_file=private_key,
        instance_id=instance_id,
    )


def _load_runtime_topology_projection(
    topology_path: Path,
    *,
    topology_schema: str,
    backend_role: str,
    gateway_role: str,
) -> tuple[str, str, int, ipaddress.IPv4Network]:
    """从当前 release 的版本化拓扑取得策略登记角色投影。

    参数:
        topology_path（Path）表示策略指定的拓扑 JSON。
        topology_schema（str）表示策略经预检冻结的拓扑 Schema。
        backend_role（str）表示策略经预检绑定的 backend 角色。
        gateway_role（str）表示策略经预检绑定的 gateway 角色。

    返回:
        tuple[str, str, int, ipaddress.IPv4Network]:
            backend 服务名、gateway 服务名、gateway 容器端口和正式容器子网。

    异常:
        EdgeSecurityError: 拓扑不合法、角色缺失或投影字段非法时抛出。
    """

    topology = _read_json(topology_path, label="运行拓扑")
    if topology.get("schema") != topology_schema or set(topology) != {
        "schema",
        "services",
        "network",
        "candidate_network",
    }:
        raise EdgeSecurityError("运行拓扑 Schema 或根闭集漂移")
    services = _closed_object(
        topology.get("services"),
        keys=frozenset({backend_role, gateway_role}),
        label="运行拓扑 services.",
    )
    network = _closed_object(
        topology.get("network"),
        keys=frozenset({"compose_network_name", "driver", "subnet"}),
        label="运行拓扑 network.",
    )
    service_keys = frozenset(
        {
            "compose_service_name",
            "internal_http_port",
            "ipv4_address",
        }
    )
    backend = _closed_object(
        services.get(backend_role),
        keys=service_keys,
        label="backend 拓扑.",
    )
    gateway = _closed_object(
        services.get(gateway_role),
        keys=service_keys,
        label="gateway 拓扑.",
    )
    backend_service = _required_string(
        backend.get("compose_service_name"),
        label="backend 服务名",
    )
    gateway_service = _required_string(
        gateway.get("compose_service_name"),
        label="gateway 服务名",
    )
    gateway_port = _required_positive_int(
        gateway.get("internal_http_port"),
        label="gateway 容器端口",
    )
    network_driver = _required_string(
        network.get("driver"),
        label="运行拓扑网络驱动",
    )
    network_subnet_text = _required_string(
        network.get("subnet"),
        label="运行拓扑容器子网",
    )
    try:
        container_network = ipaddress.ip_network(
            network_subnet_text,
            strict=True,
        )
    except ValueError as exc:
        raise EdgeSecurityError("运行拓扑容器子网非法") from exc
    if (
        not isinstance(backend_service, str)
        or not isinstance(gateway_service, str)
        or type(gateway_port) is not int
        or backend_service == gateway_service
        or not 1 <= gateway_port <= 65_535
        or network_driver != "bridge"
        or not isinstance(container_network, ipaddress.IPv4Network)
    ):
        raise EdgeSecurityError("运行拓扑中央契约投影非法")
    return backend_service, gateway_service, gateway_port, container_network


def expected_acl_rules(
    policy: EdgeRuntimePolicy,
    config: EdgeRuntimeConfig,
) -> tuple[str, ...]:
    """生成受管 ACL 链的规范 iptables-save 规则序列。

    参数:
        policy（EdgeRuntimePolicy）表示受管链和原目标匹配字段真源。
        config（EdgeRuntimeConfig）表示明确登记的监听地址端口对及共同来源集合。

    返回:
        tuple[str, ...]: 每个监听对允许全部登记来源、拒绝其他原始来源，最后返回不属于本实例的流量。

    安全:
        使用 ``--ctdir ORIGINAL``，避免回复方向因源地址属于网关而被错误丢弃。
    """

    rules = []
    for address, port in config.exposure.bindings:
        match = f"-p tcp -m conntrack --ctorigdst {address} --ctorigdstport {port} --ctdir ORIGINAL"
        for source in config.exposure.source_networks:
            rules.append(f"-A {policy.acl.managed_chain} -s {source} {match} -j ACCEPT")
        rules.append(f"-A {policy.acl.managed_chain} {match} -j DROP")
    return (*rules, f"-A {policy.acl.managed_chain} -j RETURN")


def expected_mss_clamp_rule(network: ipaddress.IPv4Network) -> str:
    """生成指定容器子网的规范 MSS 规则；只修正 SYN 报文，不授予访问权限。"""

    return f"-A {_MANGLE_FORWARD_CHAIN} " + " ".join(mss_clamp_arguments(network))


def mss_clamp_arguments(network: ipaddress.IPv4Network) -> tuple[str, ...]:
    """从已核验归属的 IPv4 子网生成按路径 MTU 修正 MSS 的参数。"""

    if not isinstance(network, ipaddress.IPv4Network):
        raise EdgeSecurityError("MSS 修正必须使用 IPv4 子网")
    return (
        "-s",
        str(network),
        "-p",
        "tcp",
        "-m",
        "tcp",
        "--tcp-flags",
        "SYN,RST",
        "SYN",
        "-j",
        "TCPMSS",
        "--clamp-mss-to-pmtu",
    )


def _run(
    arguments: Sequence[str],
    *,
    control_path: Sequence[Path],
    input_text: str | None = None,
    check: bool = True,
    timeout_seconds: float | None = None,
) -> subprocess.CompletedProcess[str]:
    """以清空代理和固定 locale 的环境执行一个宿主控制命令。

    除长期前台 ``docker start --attach <container>`` 与 ``docker attach <container>`` 外，
    所有 Docker/iptables 命令都捕获文本输出，
    并使用短于外层部署阶段的固定总期限。attach 与 systemd 服务生命周期保持绑定，直接继承标准输出和
    标准错误供 journald 持续消费，既不套用有限命令期限，也不在包装进程内累计长期日志。

    参数:
        arguments（Sequence[str]）表示不经 shell 解释的命令及参数。
        control_path（Sequence[Path]）表示策略登记的受信可执行文件目录。
        input_text（str | None）表示可选标准输入文本。
        check（bool）表示非零退出码是否转换为失败。
        timeout_seconds（float | None）表示调用方剩余的正有限预算；有限命令同时受原单次上限约束。

    返回:
        subprocess.CompletedProcess[str]: 有限命令携带捕获的 UTF-8 文本；长期 attach 继承输出流，
        其 stdout/stderr 为 None。

    异常:
        EdgeSecurityError: 命令缺失、有限命令超时或要求成功的命令返回非零时抛出；不包含命令输出正文。
    """

    if not arguments:
        raise EdgeSecurityError("宿主控制命令为空")
    if timeout_seconds is not None and (
        type(timeout_seconds) not in (int, float) or timeout_seconds <= 0
        or isinstance(timeout_seconds, float) and not math.isfinite(timeout_seconds)
    ):
        raise EdgeSecurityError("宿主控制命令期限必须是正有限值")
    environment = host_control_environment(control_path)
    executable = arguments[0]
    if executable == "docker":
        executable_path = resolve_host_control_executable(environment, "docker")
    elif executable == "systemctl" and len(arguments) > 1 and arguments[1] == "show":
        executable_path = resolve_host_control_executable(environment, "systemctl")
    elif executable == "iptables":
        executable_path = resolve_host_control_executable(environment, "iptables")
    elif executable == "iptables-save":
        executable_path = resolve_host_control_executable(environment, "iptables-save")
    elif executable == "iptables-restore":
        executable_path = resolve_host_control_executable(environment, "iptables-restore")
    else:
        raise EdgeSecurityError("宿主控制命令不在闭合本地工具集合")
    tail = list(arguments[1:])
    # 长期 attach 的输出所有权属于 systemd/journald；有限命令才由当前进程有界等待并捕获。
    docker_args = tail[2:] if tail[:1] == ["--host"] else tail
    is_foreground_attach = executable == "docker" and (
        len(docker_args) == 3 and docker_args[:2] == ["start", "--attach"]
        or len(docker_args) == 2 and docker_args[0] == "attach"
    )
    if timeout_seconds is None:
        timeout_seconds = None if is_foreground_attach else _FINITE_HOST_COMMAND_TIMEOUT_SECONDS
    elif not is_foreground_attach:
        timeout_seconds = min(timeout_seconds, _FINITE_HOST_COMMAND_TIMEOUT_SECONDS)
    try:
        result = subprocess.run(
            [executable_path.as_posix(), *tail],
            input=input_text,
            text=True,
            encoding="utf-8",
            errors="strict",
            capture_output=not is_foreground_attach,
            env=environment,
            check=False,
            timeout=timeout_seconds,
        )
    except subprocess.TimeoutExpired as exc:
        raise EdgeSecurityError("宿主控制命令执行超时") from exc
    except (OSError, UnicodeError) as exc:
        raise EdgeSecurityError("宿主控制命令无法执行") from exc
    if check and result.returncode != 0:
        raise EdgeSecurityError("宿主控制命令失败")
    return result


def _iptables_snapshot(policy: EdgeRuntimePolicy) -> tuple[str, ...]:
    """读取 filter 表的规范 iptables-save 行。

    参数:
        policy（EdgeRuntimePolicy）表示宿主控制 PATH 真源。

    返回:
        tuple[str, ...]: 保持内核导出顺序的非空行。

    异常:
        EdgeSecurityError: iptables-save 不可执行或返回失败时抛出。
    """

    result = _run(
        ("iptables-save", "-t", "filter"),
        control_path=policy.systemd.control_path,
    )
    return tuple(line for line in result.stdout.splitlines() if line)


def _iptables_mangle_snapshot(control_path: Sequence[Path]) -> tuple[str, ...]:
    """通过已受信的宿主控制 PATH 读取 mangle 表的规范非空行。"""

    result = _run(("iptables-save", "-t", "mangle"), control_path=control_path)
    return tuple(line for line in result.stdout.splitlines() if line)


def _effective_user_id() -> int:
    """读取 POSIX 有效用户 ID；非 POSIX 主机返回不可授权值。

    返回:
        int: Linux 上的有效用户 ID；无该接口的平台返回 ``-1``。
    """

    getter = getattr(os, "geteuid", None)
    return getter() if callable(getter) else -1


def _safe_preceding_acl_chain(
    chain: str, snapshot: Sequence[str], policy: EdgeRuntimePolicy, config: EdgeRuntimeConfig,
) -> bool:
    """仅证明已知三条式 ACL 对不同原始目标必然 RETURN，不信任未知链正文。"""

    if _INSTANCE_CHAIN_PATTERN.fullmatch(chain) is None:
        return False
    rules = tuple(line for line in snapshot if line.startswith(f"-A {chain} "))
    pattern = (
        rf"-A {re.escape(chain)} -s ([0-9./]+) -p tcp -m conntrack --ctorigdst ([0-9.]+) "
        r"--ctorigdstport ([0-9]+) --ctdir ORIGINAL -j ACCEPT"
    )
    bindings: dict[tuple[ipaddress.IPv4Address, int], list[ipaddress.IPv4Network]] = {}
    try:
        for rule in rules:
            match = re.fullmatch(pattern, rule)
            if match is None:
                continue
            source = ipaddress.IPv4Network(match[1], strict=True)
            destination = ipaddress.IPv4Address(match[2])
            port = int(match[3])
            if source.prefixlen != 32 or not 1 <= port <= 65535 or (destination, port) in config.exposure.bindings:
                return False
            bindings.setdefault((destination, port), []).append(source)
    except ValueError:
        return False
    if not bindings:
        return False
    sources = next(iter(bindings.values()))
    if len(sources) != len(set(sources)) or any(value != sources for value in bindings.values()):
        return False
    other = replace(config, exposure=ProductionEdgeExposure(tuple(bindings), tuple(sources)))
    other_policy = replace(policy, acl=replace(policy.acl, managed_chain=chain))
    return rules == expected_acl_rules(other_policy, other)


def _require_acl_references(snapshot: Sequence[str], policy: EdgeRuntimePolicy) -> int:
    """只允许唯一登记的无条件跳转；回收和发布共用完整表引用核验。"""

    jump = f"-A {policy.acl.system_chain} -j {policy.acl.managed_chain}"
    references = tuple(
        line for line in snapshot if line.endswith((f"-j {policy.acl.managed_chain}", f"-g {policy.acl.managed_chain}"))
    )
    if len(references) > 1 or (references and references != (jump,)):
        raise EdgeSecurityError("实例 ACL 存在重复或非登记引用")
    return len(references)


def _acl_insertion_index(snapshot: Sequence[str], policy: EdgeRuntimePolicy, config: EdgeRuntimeConfig) -> int:
    """在已核验且不冲突的实例规则之后定位本实例跳转。"""

    _require_acl_references(snapshot, policy)
    rules = tuple(line for line in snapshot if line.startswith(f"-A {policy.acl.system_chain} "))
    jump = f"-A {policy.acl.system_chain} -j {policy.acl.managed_chain}"
    if _INSTANCE_CHAIN_PATTERN.fullmatch(policy.acl.managed_chain) is None:
        return 0
    index = 0
    for rule in rules:
        if rule == jump:
            break
        prefix = f"-A {policy.acl.system_chain} -j "
        if not rule.startswith(prefix) or not _safe_preceding_acl_chain(rule[len(prefix):], snapshot, policy, config):
            break
        index += 1
    if jump in rules and rules.index(jump) != index:
        raise EdgeSecurityError("实例 ACL 前存在未证明安全的规则")
    return index


def mss_clamp_insertion_index(
    snapshot: Sequence[str], network: ipaddress.IPv4Network, *, first: bool = False,
) -> int:
    """定位唯一 MSS 规则；除首位合同外，只允许非重叠子网的精确规则在前。"""

    rules = tuple(line for line in snapshot if line.startswith(f"-A {_MANGLE_FORWARD_CHAIN} "))
    own = expected_mss_clamp_rule(network)
    if rules.count(own) > 1:
        raise EdgeSecurityError("容器子网 MSS 修正规则重复")
    index = 0
    if not first:
        for rule in rules:
            if rule == own:
                break
            match = re.fullmatch(
                r"-A FORWARD -s ([0-9./]+) -p tcp -m tcp --tcp-flags SYN,RST SYN -j TCPMSS --clamp-mss-to-pmtu", rule
            )
            if match is None:
                break
            try:
                subnet = ipaddress.IPv4Network(match[1], strict=True)
            except ValueError:
                break
            if subnet.overlaps(network):
                raise EdgeSecurityError("前置 MSS 子网与本实例重叠")
            index += 1
    if own in rules and rules.index(own) != index:
        raise EdgeSecurityError("实例 MSS 前存在未证明安全的规则")
    return index


def _require_mss_clamp(snapshot: Sequence[str], network: ipaddress.IPv4Network, *, first: bool = False) -> None:
    """要求指定子网具有唯一且顺序安全的 MSS 规则。"""

    mss_clamp_insertion_index(snapshot, network, first=first)
    if expected_mss_clamp_rule(network) not in snapshot:
        raise EdgeSecurityError("mangle FORWARD 缺少容器子网 MSS 修正规则")


def _mss_clamp_commands(
    snapshot: Sequence[str], network: ipaddress.IPv4Network, *, remove: bool = False, first: bool = False,
) -> tuple[str, ...]:
    """生成表内精确事务；应用要求安全顺序，回收允许修复错位但拒绝重复归属。"""

    rule = expected_mss_clamp_rule(network)
    if remove:
        count = snapshot.count(rule)
        if count > 1:
            raise EdgeSecurityError("容器子网 MSS 修正规则重复")
        return ("*mangle", rule.replace("-A ", "-D ", 1), "COMMIT") if count else ()
    index = mss_clamp_insertion_index(snapshot, network, first=first)
    if rule in snapshot:
        return ()
    return (
        "*mangle",
        f"-I {_MANGLE_FORWARD_CHAIN} {index + 1} " + " ".join(mss_clamp_arguments(network)),
        "COMMIT",
    )


def configure_mss_clamp(
    network: ipaddress.IPv4Network, *, control_path: Sequence[Path], action: Literal["apply", "check", "remove"],
) -> None:
    """在宿主锁内应用、检查或回收子网 MSS；调用方负责子网归属和消费者生命周期。

    应用与检查允许其他非重叠子网的精确规则在前。回收只删除本子网的唯一规范规则，
    不清空链或修改其他实例；消费者停止并释放子网后才可调用回收。所有写入均复读确认。
    """

    if action not in {"apply", "check", "remove"}:
        raise EdgeSecurityError("MSS 操作不受支持")
    rule = expected_mss_clamp_rule(network)
    if action != "check" and _effective_user_id() != 0:
        raise EdgeSecurityError("MSS 变更必须由 root 执行")
    with host_mutation_lock():
        snapshot = _iptables_mangle_snapshot(control_path)
        if action == "check":
            _require_mss_clamp(snapshot, network)
            return
        commands = _mss_clamp_commands(snapshot, network, remove=action == "remove")
        if commands:
            _run(
                ("iptables-restore", "--wait", "5", "--noflush"),
                control_path=control_path,
                input_text="\n".join((*commands, "")),
            )
            snapshot = _iptables_mangle_snapshot(control_path)
        if action == "remove":
            if rule in snapshot:
                raise EdgeSecurityError("容器子网 MSS 修正规则未移除")
        else:
            _require_mss_clamp(snapshot, network)


def verify_acl(policy: EdgeRuntimePolicy, config: EdgeRuntimeConfig) -> None:
    """证明入站受管 ACL 与容器出站 MSS 修正规则完全一致。

    参数:
        policy（EdgeRuntimePolicy）表示系统链、受管链与匹配语义。
        config（EdgeRuntimeConfig）表示登记的来源集合与精确监听地址端口对。

    异常:
        EdgeSecurityError:
            受管链内容、跳转引用、MSS 唯一性或安全顺序任一漂移时抛出；实例规则前只允许
            已证明不绕过其检查的规则，单例策略要求自身跳转和 MSS 规则位于首位。
    """

    snapshot = _iptables_snapshot(policy)
    system_rules = tuple(line for line in snapshot if line.startswith(f"-A {policy.acl.system_chain} "))
    jump = f"-A {policy.acl.system_chain} -j {policy.acl.managed_chain}"
    jump_index = _acl_insertion_index(snapshot, policy, config)
    if system_rules.count(jump) != 1 or system_rules.index(jump) != jump_index:
        raise EdgeSecurityError("DOCKER-USER 必须包含唯一且顺序安全的受管 ACL 跳转")
    if not any(line.startswith(f":{policy.acl.managed_chain} -") for line in snapshot):
        raise EdgeSecurityError("受管 ACL 链不存在")
    actual_rules = tuple(line for line in snapshot if line.startswith(f"-A {policy.acl.managed_chain} "))
    if actual_rules != expected_acl_rules(policy, config):
        raise EdgeSecurityError("受管 ACL 规则与当前来源集合及原目标监听对不一致")
    _require_mss_clamp(
        _iptables_mangle_snapshot(policy.systemd.control_path), config.container_network,
        first=_INSTANCE_CHAIN_PATTERN.fullmatch(policy.acl.managed_chain) is None,
    )


def apply_acl(policy: EdgeRuntimePolicy, config: EdgeRuntimeConfig) -> None:
    """在短期宿主锁内发布并核验本实例规则，不持锁等待 gateway 健康。"""

    with host_mutation_lock():
        _apply_acl_locked(policy, config)


def _apply_acl_locked(policy: EdgeRuntimePolicy, config: EdgeRuntimeConfig) -> None:
    """按表提交受管 ACL 与 MSS 修正规则，并在返回前完成完整复核。

    参数:
        policy（EdgeRuntimePolicy）表示链身份和匹配字段。
        config（EdgeRuntimeConfig）表示登记的来源集合与精确监听地址端口对。

    副作用:
        以 ``iptables-restore --noflush`` 提交受管链规则；跳转置于已核验且不冲突的实例规则之后、
        可能绕过本实例检查的规则之前。每个表独立原子提交，已有跳转前的未知规则阻止变更。

    异常:
        EdgeSecurityError:
            调用者非 root、系统链缺失、既有规则重复、替换或复核失败时抛出。
    """

    if _effective_user_id() != 0:
        raise EdgeSecurityError("ACL 变更必须由 root 执行")
    if (
        _run(
            ("iptables", "-w", "5", "-S", policy.acl.system_chain),
            control_path=policy.systemd.control_path,
            check=False,
        ).returncode
        != 0
    ):
        raise EdgeSecurityError("DOCKER-USER 链不存在")
    chain_status = _run(
        ("iptables", "-w", "5", "-S", policy.acl.managed_chain),
        control_path=policy.systemd.control_path,
        check=False,
    )
    snapshot = _iptables_snapshot(policy)
    if _INSTANCE_CHAIN_PATTERN.fullmatch(policy.acl.managed_chain) and chain_status.returncode == 0:
        existing_rules = tuple(line for line in snapshot if line.startswith(f"-A {policy.acl.managed_chain} "))
        if existing_rules != expected_acl_rules(policy, config):
            raise EdgeSecurityError("实例 ACL 链内容无法证明属于本次配置，拒绝覆盖")
    jump_index = _acl_insertion_index(snapshot, policy, config)
    jump = f"-A {policy.acl.system_chain} -j {policy.acl.managed_chain}"
    jump_count = snapshot.count(jump)
    if jump_count > 1:
        raise EdgeSecurityError("DOCKER-USER 已存在重复受管 ACL 跳转")
    mss_commands = _mss_clamp_commands(
        _iptables_mangle_snapshot(policy.systemd.control_path), config.container_network,
        first=_INSTANCE_CHAIN_PATTERN.fullmatch(policy.acl.managed_chain) is None,
    )
    commands = [
        "*filter",
        f"-N {policy.acl.managed_chain}" if chain_status.returncode != 0 else f"-F {policy.acl.managed_chain}",
        *expected_acl_rules(policy, config),
    ]
    if jump_count == 0:
        commands.append(f"-I {policy.acl.system_chain} {jump_index + 1} -j {policy.acl.managed_chain}")
    commands.append("COMMIT")
    commands.extend(mss_commands)
    commands.append("")
    _run(
        ("iptables-restore", "--wait", "5", "--noflush"),
        control_path=policy.systemd.control_path,
        input_text="\n".join(commands),
    )
    verify_acl(policy, config)


def _container_ids(
    policy: EdgeRuntimePolicy,
    *,
    project_name: str,
    service_name: str | None,
    running_only: bool,
) -> tuple[str, ...]:
    """按 Compose 项目和服务标签解析容器 ID。

    参数:
        policy（EdgeRuntimePolicy）表示宿主 Docker 控制 PATH 真源。
        project_name（str）表示单一部署 env 中的 Compose 项目名。
        service_name（str | None）表示拓扑声明的服务名；为空时查询项目全部容器，包含残留服务。
        running_only（bool）表示是否只查询运行容器。

    返回:
        tuple[str, ...]: 去除空行后的完整容器 ID。

    异常:
        EdgeSecurityError: Docker 查询失败时抛出。
    """

    arguments = ["docker", "ps"]
    if not running_only:
        arguments.append("-a")
    arguments.extend(
        (
            "--no-trunc",
            "-q",
            "--filter",
            f"label=com.docker.compose.project={project_name}",
        )
    )
    if service_name is not None:
        arguments.extend(("--filter", f"label=com.docker.compose.service={service_name}"))
    result = _run(arguments, control_path=policy.systemd.control_path)
    return tuple(line for line in result.stdout.splitlines() if line)


def _inspect_container(
    policy: EdgeRuntimePolicy,
    container_id: str,
) -> dict[str, object]:
    """读取单个 Docker 容器 inspect JSON。

    参数:
        policy（EdgeRuntimePolicy）表示宿主 Docker 控制 PATH 真源。
        container_id（str）表示已经由闭合标签查询得到的完整容器 ID。

    返回:
        dict[str, object]: Docker 返回的唯一 inspect object。

    异常:
        EdgeSecurityError: Docker 失败、JSON 形态异常或返回数量不是一时抛出。
    """

    result = _run(
        ("docker", "inspect", container_id),
        control_path=policy.systemd.control_path,
    )
    try:
        payload: object = json.loads(result.stdout)
    except json.JSONDecodeError as exc:
        raise EdgeSecurityError("Docker inspect 不是合法 JSON") from exc
    if not isinstance(payload, list) or len(payload) != 1 or not isinstance(payload[0], dict):
        raise EdgeSecurityError("Docker inspect 必须返回唯一容器对象")
    return payload[0]


def _mapping(value: object, *, label: str) -> dict[str, object]:
    """把字符串键 Mapping 收窄为普通字典。

    参数:
        value（object）表示尚未信任的 Docker inspect 节点。
        label（str）表示错误定位标签。

    返回:
        dict[str, object]: 浅复制的字符串键映射。

    异常:
        EdgeSecurityError: 节点不是字符串键 Mapping 时抛出。
    """

    if not isinstance(value, Mapping) or any(not isinstance(key, str) for key in value):
        raise EdgeSecurityError(f"{label}必须是字符串键 object")
    return dict(value)


def _container_numeric_user(value: object) -> tuple[int, int]:
    """解析 Docker inspect 中必须显式声明的非 root 数字用户与组。

    参数:
        value（object）表示 ``Config.User`` 的未信任值。

    返回:
        tuple[int, int]: 容器运行 UID 与 GID。

    异常:
        EdgeSecurityError: 用户不是规范 ``<正整数 UID>:<正整数 GID>`` 或超出 Linux id 范围时抛出。
    """

    if not isinstance(value, str):
        raise EdgeSecurityError("gateway 必须声明数字非 root 用户与组")
    matched = _CONTAINER_USER_PATTERN.fullmatch(value)
    if matched is None:
        raise EdgeSecurityError("gateway 必须声明数字非 root 用户与组")
    user_id, group_id = (int(part) for part in matched.groups())
    if user_id > 2_147_483_647 or group_id > 2_147_483_647:
        raise EdgeSecurityError("gateway 数字用户或组超出允许范围")
    return user_id, group_id


def _tls_requirements_from_policy(
    policy: EdgeRuntimePolicy,
) -> tuple[TlsFileRequirement, ...]:
    """从已通过部署预检的边缘策略投影 TLS 文件要求。

    参数:
        policy（EdgeRuntimePolicy）表示经中央绑定反向验证的 TLS 投影。

    返回:
        tuple[TlsFileRequirement, ...]: 证书与私钥的完整只读要求。

    异常:
        EdgeSecurityError: 两项投影没有形成环境键、挂载路径和职责闭集时抛出。
    """

    requirements = (
        TlsFileRequirement(
            role="certificate",
            host_environment_name=policy.tls.certificate_host_environment,
            container_path=policy.tls.certificate_container_path,
            host_mode=policy.tls.certificate_host_mode,
            requires_gateway_user_owner=policy.tls.certificate_requires_gateway_user_owner,
            max_bytes=policy.tls.certificate_max_bytes,
        ),
        TlsFileRequirement(
            role="private_key",
            host_environment_name=policy.tls.private_key_host_environment,
            container_path=policy.tls.private_key_container_path,
            host_mode=policy.tls.private_key_host_mode,
            requires_gateway_user_owner=policy.tls.private_key_requires_gateway_user_owner,
            max_bytes=policy.tls.private_key_max_bytes,
        ),
    )
    role_names = tuple(item.role for item in requirements)
    host_names = tuple(item.host_environment_name for item in requirements)
    container_paths = tuple(item.container_path for item in requirements)
    if (
        len(role_names) != len(set(role_names))
        or len(host_names) != len(set(host_names))
        or len(container_paths) != len(set(container_paths))
        or set(host_names)
        != {
            policy.tls.certificate_host_environment,
            policy.tls.private_key_host_environment,
        }
        or set(container_paths)
        != {
            policy.tls.certificate_container_path,
            policy.tls.private_key_container_path,
        }
    ):
        raise EdgeSecurityError("中央部署 TLS 绑定未与边缘策略形成闭集")
    return requirements


def _tls_host_files_by_environment(
    policy: EdgeRuntimePolicy,
    config: EdgeRuntimeConfig,
) -> dict[str, Path]:
    """从已解析边缘配置投影 TLS 环境键到宿主文件。

    参数:
        policy（EdgeRuntimePolicy）表示证书和私钥对应的宿主环境键。
        config（EdgeRuntimeConfig）表示已解析的证书和私钥宿主文件。

    返回:
        dict[str, Path]: 以策略环境键索引的 TLS 宿主路径。
    """

    return {
        policy.tls.certificate_host_environment: config.certificate_host_file,
        policy.tls.private_key_host_environment: config.private_key_host_file,
    }


def resolve_gateway_container(
    policy: EdgeRuntimePolicy,
    config: EdgeRuntimeConfig,
) -> tuple[str, dict[str, object]]:
    """解析并验证唯一 gateway 容器的标签、重启策略、端口和 TLS 挂载。

    参数:
        policy（EdgeRuntimePolicy）表示 Compose、TLS 容器路径合同。
        config（EdgeRuntimeConfig）表示当前项目、release、端口和宿主 TLS 文件。

    返回:
        tuple[str, dict[str, object]]: 唯一容器 ID 及其 inspect object。

    异常:
        EdgeSecurityError: 容器数量、标签、重启策略、端口绑定或 TLS 只读挂载任一漂移时抛出。
    """

    identifiers = _container_ids(
        policy,
        project_name=config.project_name,
        service_name=config.gateway_service,
        running_only=False,
    )
    if len(identifiers) != 1:
        raise EdgeSecurityError("当前项目必须且只能存在一个 gateway 容器")
    identifier = identifiers[0]
    inspect = _inspect_container(policy, identifier)
    docker_config = _mapping(inspect.get("Config"), label="Docker Config")
    container_user_id, _ = _container_numeric_user(docker_config.get("User"))
    labels = _mapping(
        docker_config.get("Labels"),
        label="Docker Labels",
    )
    expected_working_directory = str(config.compose_file.parent)
    expected_config_files = ",".join(str(path) for path in config.compose_files)
    if (
        labels.get("com.docker.compose.project") != config.project_name
        or (config.instance_id is not None and labels.get("lyraflock.deployment.instance_id") != config.instance_id)
        or labels.get("com.docker.compose.service") != config.gateway_service
        or labels.get("com.docker.compose.project.working_dir") != expected_working_directory
        or labels.get("com.docker.compose.project.config_files") != expected_config_files
    ):
        raise EdgeSecurityError("gateway Compose 标签与当前 release 不一致")
    host_config = _mapping(inspect.get("HostConfig"), label="Docker HostConfig")
    restart_policy = _mapping(
        host_config.get("RestartPolicy"),
        label="Docker RestartPolicy",
    )
    if restart_policy.get("Name") != "no":
        raise EdgeSecurityError("gateway 必须关闭 Docker 自动重启")
    port_bindings = _mapping(
        host_config.get("PortBindings"),
        label="Docker PortBindings",
    )
    expected_port_key = f"{config.gateway_container_port}/tcp"
    expected_binding = [
        {
            "HostIp": str(address),
            "HostPort": str(port),
        }
        for address, port in config.exposure.bindings
    ]
    actual_bindings = port_bindings.get(expected_port_key)
    if (set(port_bindings) != {expected_port_key} or not isinstance(actual_bindings, list)
            or len(actual_bindings) != len(expected_binding)
            or any(not isinstance(item, dict) or set(item) != {"HostIp", "HostPort"}
                   or not all(isinstance(value, str) for value in item.values()) for item in actual_bindings)
            or {(item["HostIp"], item["HostPort"]) for item in actual_bindings}
            != {(item["HostIp"], item["HostPort"]) for item in expected_binding}):
        raise EdgeSecurityError("gateway 必须只发布策略声明的精确宿主 IPv4 与端口")
    mounts = inspect.get("Mounts")
    if not isinstance(mounts, list):
        raise EdgeSecurityError("gateway Mounts 必须是数组")
    requirements = _tls_requirements_from_policy(policy)
    tls_targets = {item.container_path for item in requirements}
    actual_tls_mounts: dict[str, tuple[str, bool]] = {}
    for item in mounts:
        if not isinstance(item, Mapping):
            raise EdgeSecurityError("gateway Mounts 成员必须是 object")
        destination = item.get("Destination")
        if destination in tls_targets:
            source = item.get("Source")
            read_only = item.get("RW") is False
            if not isinstance(source, str):
                raise EdgeSecurityError("gateway TLS mount source 必须是路径")
            actual_tls_mounts[str(destination)] = (source, read_only)
    host_files = _tls_host_files_by_environment(policy, config)
    expected_tls_mounts = {
        item.container_path: (
            str(host_files[item.host_environment_name]),
            True,
        )
        for item in requirements
    }
    if actual_tls_mounts != expected_tls_mounts:
        raise EdgeSecurityError("gateway TLS 证书与私钥只读挂载漂移")
    if os.name == "posix":
        for requirement in requirements:
            if not requirement.requires_gateway_user_owner:
                continue
            try:
                status = host_files[requirement.host_environment_name].stat(follow_symlinks=False)
            except OSError as exc:
                raise EdgeSecurityError("gateway TLS 文件所有者不可检查") from exc
            if status.st_uid != container_user_id:
                raise EdgeSecurityError("gateway TLS 受保护文件所有者与容器运行 UID 不一致")
    return identifier, inspect


def _gateway_running(inspect: Mapping[str, object]) -> bool:
    """判断 Docker inspect 对象是否处于 running 状态。

    参数:
        inspect（Mapping[str, object]）表示单个容器 inspect object。

    返回:
        bool: ``State.Running`` 精确为真时返回 ``True``。

    异常:
        EdgeSecurityError: State 不是字符串键 object 时抛出。
    """

    return _mapping(inspect.get("State"), label="Docker State").get("Running") is True


def _verify_backend_healthy(
    policy: EdgeRuntimePolicy,
    config: EdgeRuntimeConfig,
) -> None:
    """确认当前项目唯一 backend 正在运行且 health 为 healthy。

    参数:
        policy（EdgeRuntimePolicy）表示宿主命令执行策略。
        config（EdgeRuntimeConfig）表示当前 Compose 项目和 backend 服务名。

    异常:
        EdgeSecurityError: backend 数量、运行状态或健康状态不合格时抛出。
    """

    identifiers = _container_ids(
        policy,
        project_name=config.project_name,
        service_name=config.backend_service,
        running_only=False,
    )
    if len(identifiers) != 1:
        raise EdgeSecurityError("当前项目必须且只能存在一个 backend 容器")
    inspected = _inspect_container(policy, identifiers[0])
    if config.instance_id is not None:
        container_config = _mapping(inspected.get("Config"), label="backend Config")
        labels = _mapping(container_config.get("Labels"), label="backend Labels")
        if labels.get("lyraflock.deployment.instance_id") != config.instance_id:
            raise EdgeSecurityError("backend 不属于当前实例")
    state = _mapping(inspected.get("State"), label="backend State")
    health = _mapping(state.get("Health"), label="backend Health")
    if state.get("Running") is not True or health.get("Status") != "healthy":
        raise EdgeSecurityError("backend 未达到 running/healthy")


def gateway_check(policy: EdgeRuntimePolicy, config: EdgeRuntimeConfig) -> None:
    """复核 ACL、backend 和唯一 gateway 的运行状态。

    参数:
        policy（EdgeRuntimePolicy）表示 ACL 和容器结构合同。
        config（EdgeRuntimeConfig）表示当前 release 运行值。

    异常:
        EdgeSecurityError: 任一 ACL、backend 或 gateway 条件不成立时抛出。
    """

    validate_release(policy, config.release_root)
    verify_acl(policy, config)
    _verify_backend_healthy(policy, config)
    _, inspect = resolve_gateway_container(policy, config)
    if not _gateway_running(inspect):
        raise EdgeSecurityError("gateway 容器未运行")


def gateway_wait_ready(
    policy: EdgeRuntimePolicy,
    config: EdgeRuntimeConfig,
) -> None:
    """等待 systemd 刚启动的 gateway 进入 running，再完成 ACL 与 backend 复核。

    参数:
        policy（EdgeRuntimePolicy）表示 ACL 和容器结构合同。
        config（EdgeRuntimeConfig）表示当前 release 运行值。

    副作用:
        gateway 尚未进入 running 时最多等待 30 次，每次间隔一秒。

    异常:
        EdgeSecurityError: ACL、backend、容器结构失败，或等待窗口结束仍未运行时抛出。
    """

    verify_acl(policy, config)
    _verify_backend_healthy(policy, config)
    for attempt in range(_GATEWAY_READY_ATTEMPTS):
        _, inspect = resolve_gateway_container(policy, config)
        if _gateway_running(inspect):
            return
        if attempt + 1 < _GATEWAY_READY_ATTEMPTS:
            time.sleep(_GATEWAY_READY_INTERVAL_SECONDS)
    raise EdgeSecurityError("gateway 未在 systemd 启动窗口内进入 running")


def gateway_start(policy: EdgeRuntimePolicy, config: EdgeRuntimeConfig) -> None:
    """在 ACL 和 backend 验证成功后以前台 attach 方式启动唯一 gateway。

    参数:
        policy（EdgeRuntimePolicy）表示 ACL 与 gateway 容器合同。
        config（EdgeRuntimeConfig）表示当前 release 运行值。

    副作用:
        执行 ``docker start --attach``，保持当前进程与容器生命周期绑定，并把容器输出直接交给宿主日志流。

    异常:
        EdgeSecurityError: ACL、backend、容器结构或启动命令失败时抛出。
    """

    validate_release(policy, config.release_root)
    verify_acl(policy, config)
    _verify_backend_healthy(policy, config)
    identifier, inspect = resolve_gateway_container(policy, config)
    if _gateway_running(inspect):
        raise EdgeSecurityError("gateway 已运行，拒绝建立第二个生命周期所有者")
    _run(
        ("docker", "start", "--attach", identifier),
        control_path=policy.systemd.control_path,
    )


def gateway_stop(policy: EdgeRuntimePolicy, config: EdgeRuntimeConfig) -> None:
    """停止当前项目唯一 gateway；已停止时保持幂等。

    参数:
        policy（EdgeRuntimePolicy）表示 gateway 结构合同。
        config（EdgeRuntimeConfig）表示当前 release 运行值。

    副作用:
        运行中的 gateway 接收 Docker stop，并在 15 秒后由 Docker 强制终止。

    异常:
        EdgeSecurityError: 容器解析或停止命令失败时抛出。
    """

    identifier, inspect = resolve_gateway_container(policy, config)
    if _gateway_running(inspect):
        _run(
            ("docker", "stop", "--timeout", "15", identifier),
            control_path=policy.systemd.control_path,
        )


def remove_acl(policy: EdgeRuntimePolicy, config: EdgeRuntimeConfig) -> None:
    """在短期宿主锁内回收自身链、精确跳转和 MSS 规则。"""

    with host_mutation_lock():
        _remove_acl_locked(policy, config)


def _remove_acl_locked(policy: EdgeRuntimePolicy, config: EdgeRuntimeConfig) -> None:
    """仅在项目为空或登记 gateway 已停止时移除自身 ACL/MSS 规则。

    参数:
        policy（EdgeRuntimePolicy）表示系统链及受管链身份。
        config（EdgeRuntimeConfig）表示用于解析当前 gateway 的 release 配置。

    副作用:
        完整核验链内容和所有引用后，以表内原子提交删除自身跳转、链和 MSS 规则。
        已缺失的受管对象保持幂等；未知链内容或引用在任何写入前拒绝。

    异常:
        EdgeSecurityError:
            调用者非 root、非空项目没有可验证的停止网关、归属无法证明或 iptables 操作失败时抛出。
    """

    if _effective_user_id() != 0:
        raise EdgeSecurityError("ACL 变更必须由 root 执行")
    # 新后端启动失败时可能尚未创建 gateway；只有精确项目全部容器均已删除才允许走空项目回收。
    if _container_ids(policy, project_name=config.project_name, service_name=None, running_only=False):
        _, inspect = resolve_gateway_container(policy, config)
        if _gateway_running(inspect):
            raise EdgeSecurityError("gateway 仍运行，拒绝移除 ACL")
    snapshot = _iptables_snapshot(policy)
    jump_count = _require_acl_references(snapshot, policy)
    chain_exists = any(line.startswith(f":{policy.acl.managed_chain} -") for line in snapshot)
    chain_rules = tuple(line for line in snapshot if line.startswith(f"-A {policy.acl.managed_chain} "))
    if (chain_exists and chain_rules != expected_acl_rules(policy, config)) or (
        not chain_exists and (jump_count or chain_rules)
    ):
        raise EdgeSecurityError("实例 ACL 链内容无法证明属于本次配置，拒绝回收")
    mss_commands = _mss_clamp_commands(
        _iptables_mangle_snapshot(policy.systemd.control_path), config.container_network, remove=True,
        first=_INSTANCE_CHAIN_PATTERN.fullmatch(policy.acl.managed_chain) is None,
    )
    commands: list[str] = []
    if chain_exists:
        commands.append("*filter")
        if jump_count:
            commands.append(f"-D {policy.acl.system_chain} -j {policy.acl.managed_chain}")
        # 不清空整链：核验后若有未知规则或引用并发进入，删链会使整个 filter 事务失败并保留原规则。
        commands.extend(rule.replace("-A ", "-D ", 1) for rule in expected_acl_rules(policy, config))
        commands.extend((f"-X {policy.acl.managed_chain}", "COMMIT"))
    commands.extend(mss_commands)
    if commands:
        _run(
            ("iptables-restore", "--wait", "5", "--noflush"),
            control_path=policy.systemd.control_path,
            input_text="\n".join((*commands, "")),
        )


def validate_release(policy: EdgeRuntimePolicy, release_root: Path) -> None:
    """只读验证 release、来源集合与监听对、TLS 文件和策略引用。

    参数:
        policy（EdgeRuntimePolicy）表示独立边缘机器合同。
        release_root（Path）表示待预检发布根。

    异常:
        EdgeSecurityError: 运行配置、Compose/TLS 文件、文件类型或权限不符合预部署合同。
    """

    config = load_edge_runtime_config(policy, release_root)
    for compose_file in config.compose_files:
        read_stable_bounded_file(
            compose_file,
            maximum_bytes=_MAX_COMPOSE_BYTES,
            label="Compose 文件",
            allow_empty=False,
        )
    requirements = _tls_requirements_from_policy(policy)
    host_files = _tls_host_files_by_environment(policy, config)
    for requirement in requirements:
        read_stable_bounded_file(
            host_files[requirement.host_environment_name],
            maximum_bytes=requirement.max_bytes,
            label=f"TLS {requirement.role}",
            allow_empty=False,
        )
    if os.name == "posix":
        _validate_tls_file_modes(
            actual_modes={
                environment_name: path.stat(follow_symlinks=False).st_mode & 0o777
                for environment_name, path in host_files.items()
            },
            requirements=requirements,
        )


def _validate_tls_file_modes(
    *,
    actual_modes: Mapping[str, int],
    requirements: Sequence[TlsFileRequirement],
) -> None:
    """验证所有 TLS 宿主文件权限精确匹配中央绑定。

    参数:
        actual_modes（Mapping[str, int]）表示宿主环境键到实际 POSIX 权限位。
        requirements（Sequence[TlsFileRequirement]）表示中央绑定投影。

    返回:
        None: 键闭集与每项权限均精确匹配时返回。

    异常:
        EdgeSecurityError: 键闭集或任一权限偏离中央绑定。
    """

    expected = {requirement.host_environment_name: requirement.host_mode for requirement in requirements}
    if dict(actual_modes) != expected:
        raise EdgeSecurityError("TLS 文件权限与中央部署绑定不一致")


def _resolve_runtime_config(
    policy: EdgeRuntimePolicy,
    *,
    release_root: Path | None,
) -> EdgeRuntimeConfig:
    """从显式 release 或 systemd 当前指针解析运行配置。

    参数:
        policy（EdgeRuntimePolicy）表示 release 指针及 Compose 相对路径合同。
        release_root（Path | None）表示只读预检可注入的显式发布根。

    返回:
        EdgeRuntimeConfig: 当前边缘运行值。
    """

    root = release_root if release_root is not None else resolve_release_pointer(policy.systemd.release_pointer_path)
    return load_edge_runtime_config(policy, root)


def _require_release_python_runtime(
    policy: EdgeRuntimePolicy,
    release_root: Path,
) -> None:
    """通过当前 release 身份真源校验宿主解释器精确版本。

    参数:
        policy（EdgeRuntimePolicy）表示包含发布身份单向路径投影的边缘策略。
        release_root（Path）表示已解析的当前发布根。

    返回:
        None: 当前解释器与发布身份精确一致时返回。

    异常:
        EdgeSecurityError: 发布身份不可读取、Python 版本格式非法或当前解释器不一致时抛出。
    """

    identity_path = release_root / policy.compose.release_identity_file
    try:
        identity = _read_json(identity_path, label="发布身份")
        if (
            identity.get("schema")
            != policy.compose.release_identity_schema
        ):
            raise ValueError
        toolchain_versions = _mapping(
            identity.get("toolchain_versions"),
            label="发布工具链",
        )
        required_version = _required_string(
            toolchain_versions.get("python"),
            label="发布 Python 版本",
        )
        current_version = f"{sys.version_info.major}." f"{sys.version_info.minor}." f"{sys.version_info.micro}"
        if (
            re.fullmatch(r"[1-9][0-9]*\.[0-9]+\.[0-9]+", required_version) is None
            or current_version != required_version
        ):
            raise ValueError
    except (KeyError, OSError, RuntimeError, TypeError, ValueError) as exc:
        raise EdgeSecurityError("当前解释器与发布身份声明的精确 Python 版本不一致") from exc


EdgeRuntimeCommandHandler = Callable[
    [EdgeRuntimePolicy, EdgeRuntimeConfig],
    None,
]


def _validate_release_command(
    policy: EdgeRuntimePolicy,
    config: EdgeRuntimeConfig,
) -> None:
    """通过统一命令签名验证当前 release 的边缘运行材料。

    参数:
        policy（EdgeRuntimePolicy）表示已经加载并闭合校验的宿主边缘策略。
        config（EdgeRuntimeConfig）表示由该策略解析出的当前 release 运行配置。
    """

    validate_release(policy, config.release_root)


EDGE_RUNTIME_COMMAND_HANDLERS: Final[
    Mapping[str, EdgeRuntimeCommandHandler]
] = MappingProxyType(
    {
        "validate": _validate_release_command,
        "acl-apply": apply_acl,
        "acl-check": verify_acl,
        "acl-remove": remove_acl,
        "gateway-start": gateway_start,
        "gateway-stop": gateway_stop,
        "gateway-check": gateway_check,
        "gateway-wait-ready": gateway_wait_ready,
    }
)


class _RuntimeArgumentParser(argparse.ArgumentParser):
    """独立宿主入口的参数拒绝不回显路径或原始输入。"""

    def error(self, message: str) -> Never:
        self.exit(2, "参数不符合边缘安全命令要求；请使用 --help\n")


def main(argv: Sequence[str] | None = None) -> int:
    """执行边缘策略、ACL 或 gateway 生命周期命令。

    参数:
        argv（Sequence[str] | None）表示测试可注入参数；为空时读取进程命令行。

    返回:
        int: 命令成功返回 ``0``；任何输入或运行边界失败返回 ``2``。

    输出:
        只输出稳定成功状态或不包含路径值、规则值和命令正文的失败摘要。
    """

    parser = _RuntimeArgumentParser(
        description="管理 lyraflock 边缘 TLS/ACL 与 gateway 生命周期", allow_abbrev=False
    )
    parser.add_argument(
        "--policy",
        type=Path,
        required=True,
    )
    parser.add_argument("--release-root", type=Path)
    parser.add_argument(
        "command",
        choices=tuple(EDGE_RUNTIME_COMMAND_HANDLERS),
    )
    arguments = parser.parse_args(argv)
    try:
        policy = load_edge_runtime_policy(arguments.policy)
        config = _resolve_runtime_config(
            policy,
            release_root=arguments.release_root,
        )
        _require_release_python_runtime(policy, config.release_root)
        EDGE_RUNTIME_COMMAND_HANDLERS[arguments.command](policy, config)
    except (EdgeSecurityError, OSError, ValueError) as exc:
        if isinstance(exc, EdgeSecurityError):
            reason = str(exc)
        elif isinstance(exc, OSError):
            reason = "宿主文件操作失败"
        else:
            reason = "边缘输入校验失败"
        print(f"[失败] 边缘安全运行边界: {reason}", file=sys.stderr)
        return 2
    print(f"[通过] 边缘安全命令: {arguments.command}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
