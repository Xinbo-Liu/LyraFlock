"""按实例登记的凭据识别宿主。SSH 公钥指纹使用 OpenSSH 的 SHA256 格式。"""

from __future__ import annotations

import base64
import binascii
import hashlib
import re
from collections.abc import Iterable
from pathlib import Path

SSH_HOST_PUBLIC_KEY = Path("/etc/ssh/ssh_host_ed25519_key.pub")
LINUX_MACHINE_ID = Path("/etc/machine-id")
_SSH_PREFIX = "ssh-ed25519:SHA256:"
_KEY_HEADER = b"\x00\x00\x00\x0bssh-ed25519\x00\x00\x00\x20"


def valid_node_identity(value: object) -> bool:
    """接受登记的 Linux 身份或带算法的完整 SSH 主机公钥指纹。"""
    return isinstance(value, str) and (
        re.fullmatch(r"[0-9a-f]{32}", value) is not None
        or value.startswith(_SSH_PREFIX)
        and re.fullmatch(r"[A-Za-z0-9+/]{42}[AEIMQUYcgkosw048]", value[len(_SSH_PREFIX):]) is not None
    )


def _ssh_host_identity() -> str:
    with SSH_HOST_PUBLIC_KEY.open("rb") as stream:
        key = stream.read(16385)
    if len(key) > 16384 or len(key.strip().splitlines()) != 1:
        raise ValueError("node_ssh_host_key_invalid")
    fields = key.split()
    if len(fields) < 2 or fields[0] != b"ssh-ed25519":
        raise ValueError("node_ssh_host_key_invalid")
    try:
        wire = base64.b64decode(fields[1], validate=True)
    except binascii.Error as error:
        raise ValueError("node_ssh_host_key_invalid") from error
    if len(wire) != len(_KEY_HEADER) + 32 or not wire.startswith(_KEY_HEADER):
        raise ValueError("node_ssh_host_key_invalid")
    return _SSH_PREFIX + base64.b64encode(hashlib.sha256(wire).digest()).decode("ascii").rstrip("=")


def local_node_identity(registered: Iterable[str]) -> str:
    """仅按声明采用的身份来源匹配本机，同一实例必须能唯一选中一个节点。"""
    identities = tuple(registered)
    if not identities or not all(valid_node_identity(value) for value in identities):
        raise ValueError("node_deployment_identity_invalid")
    kinds = {value.startswith(_SSH_PREFIX) for value in identities}
    observed = set()
    if True in kinds:
        observed.add(_ssh_host_identity())
    if False in kinds:
        observed.add(LINUX_MACHINE_ID.read_text(encoding="ascii").strip())
    matches = [value for value in identities if value in observed]
    if len(matches) != 1:
        raise ValueError("node_machine_not_registered" if not matches else "node_identity_ambiguous")
    return matches[0]
