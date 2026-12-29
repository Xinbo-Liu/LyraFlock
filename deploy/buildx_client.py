"""按源码供应链绑定项目 Buildx，隔离宿主插件及各执行身份的客户端状态。"""

from __future__ import annotations

import hashlib
import json
import os
import re
import stat
from dataclasses import dataclass
from pathlib import Path

from agent_contracts.deployment.runtime_layout import DEPLOYMENT_BUILDX_TOOL_ROOT
from deploy.host_file_security import validate_root_exclusive_directory_chain
from scripts.common.stable_file_input import StableFileReader, consume_stable_regular_file
from scripts.release.supply_chain import SUPPLY_CHAIN_LOCK_PATH, load_supply_chain_lock

BUILDX_MAXIMUM_BYTES = 128 * 1024 * 1024


@dataclass(frozen=True, slots=True)
class ProjectBuildxIdentity:
    """保存原版工具摘要和版本；宿主位置由项目路径合同及执行 UID 唯一派生。"""

    version: str
    sha256: str

    def __post_init__(self) -> None:
        """工具目录仅接受稳定版本与完整摘要，不允许调用方形成路径别名。"""
        if re.fullmatch(r"[0-9]+\.[0-9]+\.[0-9]+", self.version) is None or re.fullmatch(
            r"[0-9a-f]{64}", self.sha256,
        ) is None:
            raise ValueError("buildx_client_identity_invalid")

    @property
    def root(self) -> Path:
        """返回按原始制品摘要隔离的项目工具根。"""
        return Path(DEPLOYMENT_BUILDX_TOOL_ROOT) / self.sha256

    @property
    def binary(self) -> Path:
        """返回 Docker 原生插件发现规则要求的唯一入口。"""
        return self.root / "cli-plugins/docker-buildx"

    def client_root(self, uid: int) -> Path:
        """按实际 UID 选择独立客户端，禁止特权调用消费其他身份的可写状态。"""
        if type(uid) is not int or not 0 <= uid <= 4_294_967_294:
            raise ValueError("buildx_client_uid_invalid")
        return self.root / "clients" / str(uid)

    def configuration_bytes(self) -> bytes:
        """只绑定锁定插件目录，不继承宿主认证、代理、上下文或插件配置。"""
        return (json.dumps({"cliPluginsExtraDirs": [str(self.binary.parent)]},
                           sort_keys=True, separators=(",", ":")) + "\n").encode("utf-8")


def project_buildx_identity(source_root: Path) -> ProjectBuildxIdentity:
    """读取当前源码的唯一 Buildx 版本与原始二进制摘要。

    参数:
        source_root（Path）表示已经由调用入口绑定的源码根。
    返回:
        ProjectBuildxIdentity: 当前供应链锁的项目工具身份，不查询宿主全局插件。
    """
    tools = load_supply_chain_lock(source_root / SUPPLY_CHAIN_LOCK_PATH).deployment_tools
    return ProjectBuildxIdentity(tools["buildx_version"], tools["buildx_linux_amd64_sha256"])


def _read_owned_digest(path: Path, *, uid: int, mode: int, maximum: int) -> str:
    """同一稳定句柄核验单链接、所有者、精确权限及全部原始字节。"""
    def consume(reader: StableFileReader) -> str:
        """权限与摘要来自同一文件，拒绝读取期替换或写入。"""
        metadata = reader.metadata
        if (os.name != "posix" or metadata.st_uid != uid or stat.S_IMODE(metadata.st_mode) != mode):
            raise ValueError("buildx_client_file_unprotected")
        digest = hashlib.sha256()
        while chunk := reader.read(1024 * 1024):
            digest.update(chunk)
        return digest.hexdigest()
    return consume_stable_regular_file(path, max_bytes=maximum, allow_empty=False, consumer=consume)


def verify_project_buildx_tool(identity: ProjectBuildxIdentity) -> None:
    """只读复核 root 独占插件及原始摘要，缺失或漂移时不修复、不回退。

    参数:
        identity（ProjectBuildxIdentity）表示当前源码选择的官方工具身份。
    """
    validate_root_exclusive_directory_chain(identity.binary.parent, set())
    if _read_owned_digest(identity.binary, uid=0, mode=0o755, maximum=BUILDX_MAXIMUM_BYTES) != identity.sha256:
        raise ValueError("buildx_client_binary_mismatch")


def verify_project_buildx_client(identity: ProjectBuildxIdentity, *, uid: int) -> Path:
    """只读核验本执行身份的私有客户端，配置漂移不能进入 Docker 插件发现。

    参数:
        identity（ProjectBuildxIdentity）表示当前源码选择的官方工具身份。
        uid（int）表示即将执行 Docker 的实际有效 UID。
    返回:
        Path: 已核验的客户端根；函数不创建任何缓存或状态。
    """
    verify_project_buildx_tool(identity)
    root = identity.client_root(uid)
    validate_root_exclusive_directory_chain(root.parent, set())
    metadata = root.lstat()
    if (not stat.S_ISDIR(metadata.st_mode) or root.resolve(strict=True) != root
            or metadata.st_uid != uid or stat.S_IMODE(metadata.st_mode) != 0o700):
        raise ValueError("buildx_client_directory_unprotected")
    actual = _read_owned_digest(root / "config.json", uid=uid, mode=0o600, maximum=16 * 1024)
    if actual != hashlib.sha256(identity.configuration_bytes()).hexdigest():
        raise ValueError("buildx_client_configuration_mismatch")
    return root


def project_buildx_arguments(source_root: Path, arguments: tuple[str, ...]) -> tuple[str, ...]:
    """在 Docker 原生参数中显式绑定已安装客户端；不接受调用者环境覆盖。

    参数:
        source_root（Path）表示当前运行代码的发布根。
        arguments（tuple[str, ...]）表示以 buildx 开头的原命令尾部。
    返回:
        tuple[str, ...]: 加入唯一 --config 的参数；其他 Docker 命令不调用此函数。
    """
    if not arguments or arguments[0] != "buildx" or os.name != "posix":
        raise ValueError("buildx_client_command_invalid")
    root = verify_project_buildx_client(project_buildx_identity(source_root), uid=os.geteuid())
    return ("--config", str(root), *arguments)
