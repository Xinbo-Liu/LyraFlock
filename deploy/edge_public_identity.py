"""稳定读取部署控制面使用、但不注入业务容器的 TLS 公共身份。"""

from __future__ import annotations

import hashlib
import os
import stat
from dataclasses import dataclass
from pathlib import Path

from agent_contracts.deployment.configuration import DEPLOYMENT_EDGE_PUBLIC_IDENTITY_BINDING
from agent_contracts.edge_public_identity import (
    EdgePublicIdentityContractError,
    parse_edge_public_identity_bytes,
    render_edge_public_identity,
)
from deploy.host_file_security import (
    read_stable_bytes,
    validate_root_exclusive_directory_chain,
)


class EdgePublicIdentityError(ValueError):
    """表示公共身份文件缺失、可替换或内容不符合中央合同。"""


@dataclass(frozen=True, slots=True)
class EdgePublicIdentityMaterial:
    """控制面内存中的公共 IPv4、规范内容摘要和宿主文件位置。"""

    public_ipv4s: tuple[str, ...]
    digest: str
    path: Path


def edge_public_identity_path(tls_root: Path) -> Path:
    """从 Profile 登记的 TLS 根派生唯一公共身份文件路径。

    参数:
        tls_root（Path）表示 Profile 登记的规范绝对 TLS 根。

    返回:
        Path: 中央文件绑定派生的公共身份路径。
    """

    if not tls_root.is_absolute():
        raise EdgePublicIdentityError("TLS 公共身份根必须是绝对路径")
    return tls_root / DEPLOYMENT_EDGE_PUBLIC_IDENTITY_BINDING.canonical_file_name


def _require_host_contract(path: Path) -> None:
    """验证公共身份文件完整父链、所有者、权限和规范路径。

    参数:
        path（Path）表示中央绑定派生、尚未信任的宿主文件路径。
    """

    binding = DEPLOYMENT_EDGE_PUBLIC_IDENTITY_BINDING
    try:
        validate_root_exclusive_directory_chain(path.parent, set())
        metadata = path.lstat()
        canonical = path.resolve(strict=True) == path
    except OSError as exc:
        raise EdgePublicIdentityError("TLS 公共身份文件或父链不可验证") from exc
    invalid = (
        not canonical
        or stat.S_ISLNK(metadata.st_mode)
        or not stat.S_ISREG(metadata.st_mode)
        or metadata.st_nlink != 1
        or metadata.st_size == 0
        or metadata.st_size > binding.max_bytes
    )
    if os.name == "posix":
        invalid = invalid or (
            metadata.st_uid != binding.owner_uid
            or metadata.st_gid != binding.owner_gid
            or stat.S_IMODE(metadata.st_mode) != binding.mode
        )
    if invalid:
        raise EdgePublicIdentityError("TLS 公共身份文件身份或权限不符合中央合同")


def load_edge_public_identity(
    tls_root: Path,
    *,
    require_host_contract: bool,
) -> EdgePublicIdentityMaterial:
    """有界稳定读取公共身份，按调用阶段选择是否强制生产宿主元数据。

    参数:
        tls_root（Path）表示 Profile 登记的规范绝对 TLS 根。
        require_host_contract（bool）表示是否同时强制生产所有者、权限和父链合同。

    返回:
        EdgePublicIdentityMaterial: 内存公共 IPv4、规范摘要和已验证文件路径。
    """

    binding = DEPLOYMENT_EDGE_PUBLIC_IDENTITY_BINDING
    path = edge_public_identity_path(tls_root)
    if require_host_contract:
        _require_host_contract(path)
    try:
        raw = read_stable_bytes(path, maximum_bytes=binding.max_bytes)
        document = parse_edge_public_identity_bytes(raw)
        canonical = render_edge_public_identity(document)
    except (OSError, EdgePublicIdentityContractError) as exc:
        raise EdgePublicIdentityError("TLS 公共身份文档不可验证") from exc
    return EdgePublicIdentityMaterial(
        public_ipv4s=document.public_ipv4s,
        digest=hashlib.sha256(canonical).hexdigest(),
        path=path,
    )


__all__ = [
    "EdgePublicIdentityError",
    "EdgePublicIdentityMaterial",
    "edge_public_identity_path",
    "load_edge_public_identity",
]
