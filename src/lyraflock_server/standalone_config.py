"""单机容器安装方与工作台共同核验的安装回执和 HTTPS 站点身份。"""

import os
import re
import stat
from datetime import UTC, datetime
from ipaddress import IPv4Address
from pathlib import Path

from cryptography import x509
from cryptography.hazmat.primitives import hashes
from pydantic import ConfigDict, Field

from agent_contracts.foundation.strict_json import loads_strict_json
from app.composition.workbench.oci_configuration import OciWorkbenchConfiguration
from app.schemas.common import StrictSchema


class InstallationReceipt(StrictSchema):
    """安装完成后公开给工作台的最小投影。物理集群身份由安装方与数据库核对。"""

    model_config = ConfigDict(strict=True, frozen=True, extra="forbid")
    instance_id: str = Field(pattern=r"^[a-z][a-z0-9-]{0,62}$")
    database_id: str = Field(pattern=r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,127}$")
    storage_generation: str = Field(pattern=r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,127}$")
    commit: str = Field(pattern=r"^[0-9a-f]{40}$")
    system_identifier: str = Field(pattern=r"^[1-9][0-9]{0,19}$")
    certificate_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    port: int = Field(ge=1024, le=65535)


def installation_port(value: str | None = None) -> int:
    """首装、运行与换端口均只接受规范的非特权十进制端口。"""
    if value is None:
        value = os.environ["LYFK_PORT"]
    if not re.fullmatch(r"[1-9][0-9]{3,4}", value) or not 1024 <= int(value) <= 65535:
        raise ValueError("standalone_port_invalid")
    return int(value)


def build_commit() -> str:
    """发行身份必须是完整的 Git 提交，不能使用可变标签或短摘要。"""
    value = os.environ["LYRAFLOCK_AI_BUILD_COMMIT"]
    if not re.fullmatch(r"[0-9a-f]{40}", value):
        raise ValueError("standalone_commit_invalid")
    return value


def validate_installation(
    config: OciWorkbenchConfiguration, *, receipt: bytes, certificate: bytes, commit: str, port: int,
    allow_expired: bool = False,
) -> InstallationReceipt:
    """核对站点及安装绑定。仅状态查询、停机维护和快照校验可接受已过期的站点证书。"""
    installed = InstallationReceipt.model_validate(loads_strict_json(receipt.decode("utf-8")))
    if (installed.instance_id != config.storage_instance_id or installed.database_id != config.database_id
            or installed.storage_generation != config.storage_generation or installed.commit != commit
            or int(installed.system_identifier) >= 2**64 or installed.port != port
            or config.public_origin != f"https://127.0.0.1:{port}" or config.knowledge_network is not None):
        raise ValueError("standalone_installation_binding_invalid")
    leaf, = x509.load_pem_x509_certificates(certificate)
    addresses = leaf.extensions.get_extension_for_class(x509.SubjectAlternativeName).value
    if (leaf.fingerprint(hashes.SHA256()).hex() != installed.certificate_sha256
            or x509.IPAddress(IPv4Address("127.0.0.1")) not in addresses):
        raise ValueError("standalone_installation_certificate_invalid")
    now = datetime.now(UTC)
    if now < leaf.not_valid_before_utc or (not allow_expired and now >= leaf.not_valid_after_utc):
        raise ValueError("standalone_installation_certificate_invalid")
    return installed


def require_mounts(paths: list[Path], *, readonly: list[Path]) -> dict[Path, bytes]:
    """拒绝漏挂、嵌套和重复使用的卷；恢复的原实例只接受只读挂载。"""
    mounts = Path("/proc/self/mountinfo").read_bytes().splitlines()
    selected: dict[Path, bytes] = {}
    identities: set[tuple[int, int]] = set()
    roots: list[tuple[bytes, bytes]] = []
    for path in [*paths, *readonly]:
        raw = os.fsencode(path)
        matches = [line for line in mounts if (target := line.split()[4]) == raw or target.startswith(raw + b"/")]
        if len(matches) != 1:
            raise ValueError("standalone_mount_invalid")
        row = matches[0].split()
        info = path.lstat()
        if (row[4] != raw or not stat.S_ISDIR(info.st_mode)
                or (b"ro" if path in readonly else b"rw") not in row[5].split(b",")
                or (info.st_dev, info.st_ino) in identities):
            raise ValueError("standalone_mount_invalid")
        device, root = row[2], row[3].rstrip(b"/") + b"/"
        if any(device == dev and (root.startswith(parent) or parent.startswith(root)) for dev, parent in roots):
            raise ValueError("standalone_mount_overlap")
        roots.append((device, root))
        identities.add((info.st_dev, info.st_ino))
        selected[path] = matches[0]
    return selected
