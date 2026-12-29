"""核对受信部署提供的 SFTP 身份，异机容量与恢复能力须在目标环境验收。"""

from __future__ import annotations

import base64
import ipaddress
import re
import struct
from collections.abc import Mapping
from dataclasses import dataclass
from hashlib import sha256
from types import MappingProxyType

from agent_contracts.deployment.knowledge_network import KnowledgeNetworkPlanV3
from agent_contracts.knowledge.primitives import KnowledgeContractError
from knowledge_base.domain.execution.service_endpoints import KnowledgeServiceEndpointProfileV1

SFTP_CONNECT_TIMEOUT_SECONDS_V1 = 10
SFTP_SERVER_ALIVE_INTERVAL_SECONDS_V1 = 15
SFTP_SERVER_ALIVE_COUNT_MAX_V1 = 2

_FIXED = MappingProxyType(
    {
        "access_change_account_code": "kb_access_change_repository_writer",
        "backup_maintenance_account_code": "kb_backup_maintenance_full_repository_mutate",
        "restore_reader_account_code": "kb_restore_read_only",
        "access_change_repository_path": "/repositories/access-change",
        "backup_maintenance_repository_path": "/repositories/backup",
    }
)
_ACCESS_CHANGE_NETWORK_ADDRESSES_V1 = MappingProxyType(
    {
        KnowledgeServiceEndpointProfileV1.PRODUCTION: ("knowledge_backup", "172.30.3.5"),
        KnowledgeServiceEndpointProfileV1.REMOTE_INTEGRATION: ("knowledge_backup", "172.28.244.5"),
    }
)
if set(_ACCESS_CHANGE_NETWORK_ADDRESSES_V1) != {
    KnowledgeServiceEndpointProfileV1.PRODUCTION, KnowledgeServiceEndpointProfileV1.REMOTE_INTEGRATION,
}:
    raise RuntimeError("访问变化发布网络地址未覆盖全部部署 profile")


def access_change_network_address_v1(
    profile: KnowledgeServiceEndpointProfileV1,
) -> tuple[str, str]:
    """按部署 profile 返回访问变化发布容器唯一网络绑定。"""

    if not isinstance(profile, KnowledgeServiceEndpointProfileV1):
        raise KnowledgeContractError("sftp_environment_profile_invalid")
    return _ACCESS_CHANGE_NETWORK_ADDRESSES_V1[profile]


_FIELDS = frozenset(
    {
        "schema_version",
        "network_plan",
        "backup_network",
        "backup_subnet",
        "remote_host",
        "remote_ip",
        "port",
        "host_key_sha256_fingerprint",
        *_FIXED,
    }
)


@dataclass(frozen=True, slots=True)
class KnowledgeSftpBindingV1:
    """绑定所属实例计划、独立备份网和主机公钥，账户及仓库沿用恢复合同。"""

    network_plan: KnowledgeNetworkPlanV3
    backup_network: str
    backup_subnet: str
    remote_host: str
    remote_ip: str
    host_key_sha256_fingerprint: str

    def __post_init__(self) -> None:
        """拒绝可解释为命令、地址漂移或缺失公钥身份的部署输入。"""
        if not isinstance(self.network_plan, KnowledgeNetworkPlanV3):
            raise KnowledgeContractError("sftp_network_plan_invalid")
        if (not isinstance(self.backup_network, str)
                or re.fullmatch(r"[a-z][a-z0-9_-]{0,62}", self.backup_network) is None):
            raise KnowledgeContractError("sftp_network_name_invalid")
        try:
            subnet = ipaddress.IPv4Network(self.backup_subnet, strict=True)
        except (ValueError, TypeError):
            raise KnowledgeContractError("sftp_network_subnet_invalid") from None
        if (str(subnet) != self.backup_subnet or subnet.prefixlen != 24
                or not any(subnet.subnet_of(ipaddress.IPv4Network(root)) for root in
                           ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16"))
                or any(subnet.overlaps(ipaddress.IPv4Network(value)) for value in
                       (self.network_plan.data_subnet, self.network_plan.embedding_subnet,
                        self.network_plan.application_subnet))):
            raise KnowledgeContractError("sftp_network_subnet_overlap")
        if (
            not isinstance(self.remote_host, str)
            or re.fullmatch(r"[a-z0-9](?:[a-z0-9.-]{0,251}[a-z0-9])?", self.remote_host) is None
            or ".." in self.remote_host
        ):
            raise KnowledgeContractError("sftp_remote_host_invalid")
        try:
            address = ipaddress.IPv4Address(self.remote_ip)
        except (ValueError, TypeError):
            raise KnowledgeContractError("sftp_remote_address_invalid") from None
        if str(address) != self.remote_ip or address.is_unspecified or address.is_multicast or address.is_loopback:
            raise KnowledgeContractError("sftp_remote_address_invalid")
        if (
            not isinstance(self.host_key_sha256_fingerprint, str)
            or re.fullmatch(r"SHA256:[A-Za-z0-9+/]{43}", self.host_key_sha256_fingerprint) is None
        ):
            raise KnowledgeContractError("sftp_host_key_digest_invalid")

    @classmethod
    def from_object(cls, value: object) -> KnowledgeSftpBindingV1:
        """读取部署文件的固定字段，并拒绝改变既有账户与仓库。

        参数:
            value（object）表示尚未验证的固定部署 JSON 对象。

        返回:
            KnowledgeSftpBindingV1: 与既有恢复合同逐项相同的账户和端点身份。
        """
        if not isinstance(value, Mapping) or set(value) != _FIELDS:
            raise KnowledgeContractError("sftp_binding_fields_invalid")
        if type(value["schema_version"]) is not int or value["schema_version"] != 2:
            raise KnowledgeContractError("sftp_binding_version_invalid")
        if type(value["port"]) is not int or value["port"] != 22 or any(value[k] != v for k, v in _FIXED.items()):
            raise KnowledgeContractError("sftp_binding_fixed_identity_invalid")
        return cls(
            KnowledgeNetworkPlanV3.from_object(value["network_plan"]), value["backup_network"], value["backup_subnet"],
            value["remote_host"], value["remote_ip"], value["host_key_sha256_fingerprint"],
        )

    def to_json_object(self) -> dict[str, object]:
        """输出可随同一密封 producer 上下文传递的无秘密部署身份。

        返回:
            dict[str, object]: 固定字段构成的全新部署记录。
        """
        return {
            "schema_version": 2,
            "network_plan": self.network_plan.to_json_object(),
            "backup_network": self.backup_network,
            "backup_subnet": self.backup_subnet,
            "remote_host": self.remote_host,
            "remote_ip": self.remote_ip,
            "port": 22,
            "host_key_sha256_fingerprint": self.host_key_sha256_fingerprint,
            **_FIXED,
        }

    @property
    def access_change_network_address(self) -> tuple[str, str]:
        """返回当前环境访问发布容器唯一使用的备份网地址。

        返回:
            tuple[str, str]: 固定网络名和当前环境的唯一 IPv4 地址。
        """
        return self.backup_network, str(ipaddress.IPv4Network(self.backup_subnet).network_address + 5)

    @property
    def access_change_repository(self) -> str:
        """只从已验证数值地址与固定账户组合 Restic SFTP 仓库地址。

        返回:
            str: Restic SFTP 地址，账户与仓库均非调用方可选值。
        """
        return f"sftp:{_FIXED['access_change_account_code']}@{self.remote_ip}:{_FIXED['access_change_repository_path']}"

    def require_known_hosts(self, payload: bytes) -> None:
        """核对独立 known_hosts 只有本次主机/IP与唯一合法 Ed25519 公钥。

        参数:
            payload（bytes）表示单独固定公钥文件的完整原始字节。
        """
        try:
            rows = [line.split() for line in payload.decode("ascii").splitlines() if line.strip()]
            if len(rows) != 1 or len(rows[0]) != 3 or rows[0][1] != "ssh-ed25519":
                raise ValueError("known_hosts fields")
            hosts, _, encoded = rows[0]
            if set(hosts.split(",")) != {self.remote_host, self.remote_ip}:
                raise ValueError("known_hosts identity")
            key = base64.b64decode(encoded, validate=True)
            prefix = struct.pack(">I", 11) + b"ssh-ed25519" + struct.pack(">I", 32)
            if len(key) != len(prefix) + 32 or not key.startswith(prefix):
                raise ValueError("known_hosts key")
            fingerprint = "SHA256:" + base64.b64encode(sha256(key).digest()).decode("ascii").rstrip("=")
            if fingerprint != self.host_key_sha256_fingerprint:
                raise ValueError("known_hosts digest")
        except (ValueError, TypeError):
            raise KnowledgeContractError("sftp_known_hosts_identity_mismatch") from None


__all__ = ["KnowledgeSftpBindingV1", "access_change_network_address_v1"]
