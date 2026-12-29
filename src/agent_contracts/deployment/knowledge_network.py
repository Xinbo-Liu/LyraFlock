"""定义安装级知识网络计划；物理网段是实例输入，角色地址按固定偏移生成。"""

from __future__ import annotations

import ipaddress
from collections.abc import Mapping
from dataclasses import dataclass


@dataclass(frozen=True, slots=True)
class KnowledgeNetworkPlanV3:
    """持有三张隔离网络及可选宿主回环端口，不接受公网或互相重叠的网段。"""

    data_subnet: str
    embedding_subnet: str
    application_subnet: str
    postgres_admin_port: int | None = None

    def __post_init__(self) -> None:
        """固定 /24 容量与角色偏移，回环管理端口必须由安装显式选择。"""
        networks: list[ipaddress.IPv4Network] = []
        private = tuple(ipaddress.IPv4Network(value) for value in ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16"))
        for value in (self.data_subnet, self.embedding_subnet, self.application_subnet):
            if not isinstance(value, str):
                raise ValueError("knowledge_network_plan_invalid")
            network = ipaddress.IPv4Network(value, strict=True)
            if str(network) != value or network.prefixlen != 24 or not any(network.subnet_of(root) for root in private):
                raise ValueError("knowledge_network_plan_invalid")
            if any(network.overlaps(previous) for previous in networks):
                raise ValueError("knowledge_network_plan_overlap")
            networks.append(network)
        if self.postgres_admin_port is not None and (
            type(self.postgres_admin_port) is not int or not 1024 <= self.postgres_admin_port <= 65535
        ):
            raise ValueError("knowledge_network_plan_admin_port_invalid")

    @classmethod
    def from_object(cls, value: object) -> KnowledgeNetworkPlanV3:
        """只读取字段完整且无额外字段的计划；管理端口须显式为有效端口或 None。"""
        if not isinstance(value, Mapping) or set(value) != set(cls.__dataclass_fields__):
            raise ValueError("knowledge_network_plan_invalid")
        return cls(**value)

    @classmethod
    def from_preset(cls, name: str) -> KnowledgeNetworkPlanV3:
        """将命名预设展开为显式安装计划，记录保存实际网段与可选管理端口。"""
        presets = {
            "production": ("172.30.1.0/24", "172.30.2.0/24", "172.30.3.0/24", None),
            "remote_integration": ("172.28.241.0/24", "172.28.242.0/24", "172.28.245.0/24", 15432),
        }
        try:
            return cls(*presets[name])
        except (KeyError, TypeError):
            raise ValueError("knowledge_network_preset_invalid") from None

    def to_json_object(self) -> dict[str, object]:
        """生成安装、密封任务及查询绑定共同核对的唯一表示。"""
        return {key: getattr(self, key) for key in self.__dataclass_fields__}

    def address(self, role: str, offset: int) -> str:
        """按已登记网络角色取固定地址；调用方不能跨网段或使用广播地址。"""
        if role not in {"data", "embedding", "application"} or type(offset) is not int or not 1 <= offset <= 254:
            raise ValueError("knowledge_network_role_address_invalid")
        return str(ipaddress.IPv4Network(getattr(self, role + "_subnet")).network_address + offset)
