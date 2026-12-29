"""从安装级网络计划生成资料导入、索引、查询及维护的内部端点。"""

from __future__ import annotations

import re
from collections.abc import Mapping
from dataclasses import dataclass
from enum import IntEnum, StrEnum
from hashlib import sha256
from typing import Final

from agent_contracts.deployment.knowledge_instance import KnowledgeInstanceResourcesV1
from agent_contracts.deployment.knowledge_network import KnowledgeNetworkPlanV3
from agent_contracts.knowledge.primitives import canonical_json_bytes_v1

__all__ = [
    "ImportProcessingSlotV1",
    "KnowledgeServiceEndpointProfileV1",
    "KnowledgeServiceEndpointsV1",
    "endpoint_profile_identity_json_object_v1",
    "endpoint_profile_identity_sha256_v1",
    "resolve_knowledge_service_endpoints_from_qdrant_binding_v1",
    "resolve_knowledge_service_endpoints_from_qdrant_control_network_v1",
    "resolve_knowledge_service_endpoints_from_postgres_deletion_network_v1",
    "resolve_knowledge_service_endpoints_v1",
]

_POSTGRES_PORT_V1: Final[int] = 5432
_QDRANT_PORT_V1: Final[int] = 6333
_TEI_PORT_V1: Final[int] = 80


class ImportProcessingSlotV1(IntEnum):
    """宿主已经独占的导入名额，两个容器的地址在一次调用内成对绑定。"""

    FIRST = 0
    SECOND = 1


class KnowledgeServiceEndpointProfileV1(StrEnum):
    """静态模板转换入口；INSTALLATION 表示由实例记录完整绑定的网络计划。"""

    PRODUCTION = "production"
    REMOTE_INTEGRATION = "remote_integration"
    INSTALLATION = "installation"


@dataclass(frozen=True, slots=True)
class _KnowledgeServiceEndpointAddressPlanV1:
    """保存一个部署 profile 的完整地址真源；业务 property 只做语义投影。"""

    parent_data_address: str
    parent_embedding_address: str
    postgres_hostaddr: str
    evaluation_data_address: str
    evaluation_embedding_address: str
    application_data_address: str
    application_embedding_address: str
    candidate_data_address: str
    candidate_embedding_address: str
    backup_data_address: str
    qdrant_host: str
    qdrant_control_address: str
    postgres_deletion_address: str
    control_container_address: str
    tei_host: str
    application_subnet: str
    application_gateway: str
    evaluation_application_address: str
    host_management_address: str | None = None


@dataclass(frozen=True, slots=True, init=False)
class KnowledgeServiceEndpointsV1:
    """以显式网络计划为唯一地址来源；静态模板仅在构造时转为计划。"""

    network_plan: KnowledgeNetworkPlanV3
    data_network: str
    embedding_network: str

    def __init__(
        self, profile: KnowledgeServiceEndpointProfileV1 | KnowledgeNetworkPlanV3,
        data_network: str = "knowledge_data", embedding_network: str = "knowledge_embedding",
    ) -> None:
        """冻结已经校验的安装计划及物理网络名称，不从地址反推部署身份。"""
        plan = (KnowledgeNetworkPlanV3.from_preset(profile.value)
                if isinstance(profile, KnowledgeServiceEndpointProfileV1) else profile)
        if not isinstance(plan, KnowledgeNetworkPlanV3):
            raise TypeError("knowledge service network plan invalid")
        object.__setattr__(self, "network_plan", plan)
        object.__setattr__(self, "data_network", data_network)
        object.__setattr__(self, "embedding_network", embedding_network)
        self.__post_init__()

    @property
    def profile(self) -> KnowledgeServiceEndpointProfileV1:
        """返回供静态制品命名使用的派生标签；运行地址始终来自完整计划。"""
        for profile in (
            KnowledgeServiceEndpointProfileV1.PRODUCTION, KnowledgeServiceEndpointProfileV1.REMOTE_INTEGRATION,
        ):
            if self.network_plan == KnowledgeNetworkPlanV3.from_preset(profile.value):
                return profile
        return KnowledgeServiceEndpointProfileV1.INSTALLATION

    @classmethod
    def from_instance(cls, resources: KnowledgeInstanceResourcesV1) -> KnowledgeServiceEndpointsV1:
        """安装及查询消费同一显式资源声明，容器名称不决定服务地址。"""
        return cls(resources.network_plan, resources.data_network, resources.embedding_network)

    @classmethod
    def from_json_object(cls, value: object) -> KnowledgeServiceEndpointsV1:
        """读取父进程密封的完整端点事实，校验物理网络和闭集地址全部一致。"""
        if not isinstance(value, Mapping):
            raise ValueError("knowledge service endpoints invalid")
        networks = value.get("parent_network_addresses")
        if (not isinstance(networks, list) or len(networks) != 2
                or any(not isinstance(item, dict) or not isinstance(item.get("network"), str) for item in networks)):
            raise ValueError("knowledge service endpoints invalid")
        endpoints = cls(KnowledgeNetworkPlanV3.from_object(value.get("network_plan")),
                        networks[0]["network"], networks[1]["network"])
        if value != endpoints.to_json_object():
            raise ValueError("knowledge service endpoint binding invalid")
        return endpoints

    def __post_init__(self) -> None:
        """校验并固化 ``KnowledgeServiceEndpointsV1`` 值对象的字段格式与跨字段不变量。"""
        if self.data_network == self.embedding_network or any(
            re.fullmatch(r"[a-z][a-z0-9_-]{0,62}", name) is None
            for name in (self.data_network, self.embedding_network)
        ):
            raise ValueError("knowledge service network identity invalid")

    @property
    def _address_plan(self) -> _KnowledgeServiceEndpointAddressPlanV1:
        """以固定角色偏移投影安装计划，保留所有现有最小网络权限边界。"""
        plan = self.network_plan
        return _KnowledgeServiceEndpointAddressPlanV1(
            parent_data_address=plan.address("data", 40), parent_embedding_address=plan.address("embedding", 40),
            postgres_hostaddr=plan.address("data", 50), evaluation_data_address=plan.address("data", 70),
            evaluation_embedding_address=plan.address("embedding", 50),
            application_data_address=plan.address("data", 20),
            application_embedding_address=plan.address("embedding", 20),
            candidate_data_address=plan.address("data", 21),
            candidate_embedding_address=plan.address("embedding", 21), backup_data_address=plan.address("data", 60),
            qdrant_host=plan.address("data", 30), qdrant_control_address=plan.address("data", 81),
            postgres_deletion_address=plan.address("data", 82), control_container_address=plan.address("data", 80),
            tei_host=plan.address("embedding", 30), application_subnet=plan.application_subnet,
            application_gateway=plan.address("application", 1),
            evaluation_application_address=plan.address("application", 70),
            host_management_address=plan.address("data", 1) if plan.postgres_admin_port is not None else None,
        )

    @property
    def application_network_plan(self) -> tuple[str, str, str]:
        """返回应用出网子网、网关和评测地址，与数据、嵌入地址由同一方案选择。"""
        plan = self._address_plan
        return plan.application_subnet, plan.application_gateway, plan.evaluation_application_address

    def import_network_addresses(self, slot: ImportProcessingSlotV1) -> tuple[tuple[str, str], tuple[str, str]]:
        """按受管名额给出控制容器与资料处理父容器各自的数据网地址。"""
        if not isinstance(slot, ImportProcessingSlotV1):
            raise ValueError("knowledge import slot invalid")
        return (
            (self.data_network, self.network_plan.address("data", 83 + slot.value)),
            (self.data_network, self.network_plan.address("data", 41 + slot.value)),
        )

    @property
    def parent_network_addresses(self) -> tuple[tuple[str, str], tuple[str, str]]:
        """返回资料处理/索引构建服务 profile 的数据网与嵌入网地址全集。

        该全集用于端点身份和启动前能力验证；单次父工作容器仍须按密封操作种类
        选择最小子集，资料处理不得据此加入嵌入网。

        返回:
            tuple[tuple[str, str], tuple[str, str]]: 返回两个 ``(网络名, IPv4)`` 固定绑定。
        """
        plan = self._address_plan
        return (
            (self.data_network, plan.parent_data_address),
            (self.embedding_network, plan.parent_embedding_address),
        )

    @property
    def postgres_hostaddr(self) -> str:
        """选择当前部署 profile 唯一允许直连的 PostgreSQL IPv4 地址。

        返回:
            str: 返回数据网内冻结的 PostgreSQL IPv4 地址。
        """
        return self._address_plan.postgres_hostaddr

    @property
    def evaluation_network_addresses_v1(self) -> tuple[tuple[str, str], tuple[str, str]]:
        """返回固定离线评测读者的数据网和嵌入网绑定，不扩大原构建父容器网络。

        返回:
            tuple[tuple[str, str], tuple[str, str]]: 当前部署 profile 唯一允许的评测地址；应用网络另由候选登记。
        """
        plan = self._address_plan
        return (
            (self.data_network, plan.evaluation_data_address),
            (self.embedding_network, plan.evaluation_embedding_address),
        )

    @property
    def application_network_addresses_v1(self) -> tuple[tuple[str, str], tuple[str, str]]:
        """返回正式查询后端的数据网和嵌入网地址，由 Compose 持有附件声明。"""
        plan = self._address_plan
        return ((self.data_network, plan.application_data_address),
                (self.embedding_network, plan.application_embedding_address))

    @property
    def candidate_query_network_addresses_v1(self) -> tuple[tuple[str, str], tuple[str, str]]:
        """为独立发布候选保留查询地址，不复用正式后端或离线评测的地址。"""
        plan = self._address_plan
        return ((self.data_network, plan.candidate_data_address),
                (self.embedding_network, plan.candidate_embedding_address))

    @property
    def postgres_port(self) -> int:
        """返回锁定 PostgreSQL 协议端口。

        返回:
            int: 返回已验证处于有效范围内的 TCP 端口号。
        """

        return _POSTGRES_PORT_V1

    @property
    def postgres_hba_source_bindings(self) -> tuple[tuple[str, str, str], ...]:
        """返回当前部署 profile 唯一获准的数据库、角色与精确来源。

        返回:
            tuple[tuple[str, str, str], ...]: 返回按数据库、角色和 ``/32`` 来源排列的完整 HBA 许可项。
        """

        plan = self._address_plan
        bindings: tuple[tuple[str, str, str], ...] = (
            ("knowledge_base", "kb_control_service", f"{plan.application_data_address}/32"),
            ("knowledge_base", "kb_control_service", f"{plan.control_container_address}/32"),
            ("knowledge_base", "kb_control_service", f"{plan.postgres_deletion_address}/32"),
            ("knowledge_base", "kb_import_build_service", f"{plan.parent_data_address}/32"),
            ("knowledge_base", "kb_migrator", f"{plan.control_container_address}/32"),
            ("knowledge_base", "kb_query_reader", f"{plan.application_data_address}/32"),
            ("knowledge_base", "kb_query_reader", f"{plan.candidate_data_address}/32"),
            ("knowledge_base", "kb_query_reader", f"{plan.evaluation_data_address}/32"),
            ("replication", "kb_backup_reader", f"{plan.backup_data_address}/32"),
        )
        if plan.host_management_address is not None:
            bindings += tuple(("knowledge_base", role, f"{plan.host_management_address}/32")
                              for role in ("kb_control_service", "kb_query_reader", "kb_migrator"))
        for slot in ImportProcessingSlotV1:
            control, parent = self.import_network_addresses(slot)
            bindings += (("knowledge_base", "kb_control_service", f"{control[1]}/32"),
                         ("knowledge_base", "kb_import_build_service", f"{parent[1]}/32"))
        return bindings

    @property
    def postgres_admin_listener(self) -> tuple[str, int]:
        """工作台宿主保留 SSH 转发的回环入口；没有宿主管理地址的部署不提供此通道。"""
        if self._address_plan.host_management_address is None:
            raise ValueError("workbench_database_host_endpoint_unavailable")
        assert self.network_plan.postgres_admin_port is not None
        return ("127.0.0.1", self.network_plan.postgres_admin_port)

    @property
    def qdrant_origin(self) -> str:
        """组合当前 profile 的 Qdrant HTTP 源站地址。

        返回:
            str: 返回仅含冻结主机与端口的 HTTP origin，不包含业务路径。
        """
        return f"http://{self.qdrant_host}:{self.qdrant_port}"

    @property
    def qdrant_port(self) -> int:
        """返回锁定 Qdrant HTTP 协议端口。

        返回:
            int: 返回已验证处于有效范围内的 TCP 端口号。
        """

        return _QDRANT_PORT_V1

    @property
    def qdrant_host(self) -> str:
        """选择当前 profile 的 Qdrant 数据网 IPv4 地址。

        返回:
            str: 返回数据网内冻结的 Qdrant IPv4 地址。
        """
        return self._address_plan.qdrant_host

    @property
    def qdrant_control_network_address(self) -> tuple[str, str]:
        """选择一次性 Qdrant 控制作业在数据网内使用的固定绑定。

        返回:
            tuple[str, str]: 返回 ``(网络名, IPv4)`` 形式的控制容器地址。
        """
        return (self.data_network, self._address_plan.qdrant_control_address)

    @property
    def postgres_deletion_network_address(self) -> tuple[str, str]:
        """返回控制角色的维护地址。Qdrant 的调度容器与独占运行的 PostgreSQL 删除任务分时使用。

        返回:
            tuple[str, str]: 唯一 ``(knowledge_data, IPv4)`` 绑定。
        """
        return (self.data_network, self._address_plan.postgres_deletion_address)

    @property
    def control_container_network_address(self) -> tuple[str, str]:
        """返回本机管理入口容器在当前部署 profile 下的固定地址。

        返回:
            tuple[str, str]: 返回 ``(knowledge_data, 固定 IPv4)`` 形式的管理入口绑定。
        """

        return (self.data_network, self._address_plan.control_container_address)

    @property
    def qdrant_authority(self) -> str:
        """提供 Qdrant HTTP Host 校验使用的冻结 authority。

        返回:
            str: 返回不带协议和路径的 Qdrant 服务 authority。
        """
        return f"kb-qdrant:{self.qdrant_port}"

    @property
    def tei_url(self) -> str:
        """组合当前 profile 唯一允许调用的 TEI 嵌入端点。

        返回:
            str: 返回嵌入网内冻结的 ``/embed`` HTTP URL。
        """
        return f"http://{self._address_plan.tei_host}:{_TEI_PORT_V1}/embed"

    @property
    def tei_authority(self) -> str:
        """提供 TEI HTTP Host 校验使用的冻结 authority。

        返回:
            str: 返回不带协议、端口和路径的 TEI 服务 authority。
        """
        return "kb-tei"

    def to_json_object(self) -> dict[str, object]:
        """从闭集 profile 投影父容器所需的运行字段，使其拒绝路径内换绑。

        返回:
            dict[str, object]: 返回只含冻结字段且可直接规范 JSON 编码的对象。
        """

        return {
            "network_plan": self.network_plan.to_json_object(),
            "control_container_network_address": {
                "network": self.control_container_network_address[0],
                "address": self.control_container_network_address[1],
            },
            "parent_network_addresses": [
                {"network": network, "address": address} for network, address in self.parent_network_addresses
            ],
            "postgres": {"hostaddr": self.postgres_hostaddr, "port": self.postgres_port},
            "qdrant": {
                "origin": self.qdrant_origin,
                "authority": self.qdrant_authority,
                "port": self.qdrant_port,
            },
            "tei": {"url": self.tei_url, "authority": self.tei_authority},
        }


def endpoint_profile_identity_json_object_v1(
    endpoints: KnowledgeServiceEndpointsV1,
) -> dict[str, object]:
    """生成包含各独立运行路由及 HBA 来源的完整端点身份对象。

    参数:
        endpoints（KnowledgeServiceEndpointsV1）表示同一隔离网络内经解析的服务端点集合。

    返回:
        dict[str, object]: 返回包含运行端点、HBA 来源、评测地址和一次性维护地址的完整身份对象。
    """

    if not isinstance(endpoints, KnowledgeServiceEndpointsV1):
        raise TypeError("knowledge service endpoints invalid")
    return {
        "network_plan": endpoints.network_plan.to_json_object(),
        "runtime_binding": endpoints.to_json_object(),
        "postgres_hba_source_bindings": [
            {"database": database, "role": role, "source": source}
            for database, role, source in endpoints.postgres_hba_source_bindings
        ],
        "evaluation_network_addresses": [
            {"network": network, "address": address}
            for network, address in endpoints.evaluation_network_addresses_v1
        ],
        "candidate_query_network_addresses": [
            {"network": network, "address": address}
            for network, address in endpoints.candidate_query_network_addresses_v1
        ],
        "postgres_deletion_network_address": {
            "network": endpoints.postgres_deletion_network_address[0],
            "address": endpoints.postgres_deletion_network_address[1],
        },
        "qdrant_control_network_address": {
            "network": endpoints.qdrant_control_network_address[0],
            "address": endpoints.qdrant_control_network_address[1],
        },
    }


def endpoint_profile_identity_sha256_v1(endpoints: KnowledgeServiceEndpointsV1) -> str:
    """计算完整端点身份对象的规范 JSON SHA-256。

    参数:
        endpoints（KnowledgeServiceEndpointsV1）表示同一隔离网络内经解析的服务端点集合。

    返回:
        str: 返回由规范字段计算、用于身份比对的 SHA-256 摘要。
    """

    identity = endpoint_profile_identity_json_object_v1(endpoints)
    return f"sha256:{sha256(canonical_json_bytes_v1(identity)).hexdigest()}"


def resolve_knowledge_service_endpoints_v1(
    network_addresses: tuple[str, ...], *, expected: KnowledgeServiceEndpointsV1 | None = None,
) -> KnowledgeServiceEndpointsV1:
    """从完整网络能力核对安装计划；未绑定安装的静态模板只允许两套已登记预设。

    参数:
        network_addresses（tuple[str, ...]）表示公共地址和按任务追加地址合并后的完整服务网络集合。

    返回:
        KnowledgeServiceEndpointsV1: 返回与父容器两个精确网络绑定完全匹配的部署端点 profile。
    """

    if type(network_addresses) is not tuple or any(not isinstance(item, str) for item in network_addresses):
        raise ValueError("knowledge service network address tuple invalid")
    if len(network_addresses) != 2 or any(value.count(":") != 1 for value in network_addresses):
        raise ValueError("knowledge service network address tuple invalid")
    if expected is not None:
        if network_addresses != tuple(f"{network}:{address}" for network, address in expected.parent_network_addresses):
            raise ValueError("knowledge service network address binding changed")
        return expected
    data_network, embedding_network = (value.split(":", 1)[0] for value in network_addresses)
    for profile in (
            KnowledgeServiceEndpointProfileV1.PRODUCTION, KnowledgeServiceEndpointProfileV1.REMOTE_INTEGRATION,
        ):
        endpoints = KnowledgeServiceEndpointsV1(profile, data_network, embedding_network)
        expected_addresses = tuple(f"{network}:{address}" for network, address in endpoints.parent_network_addresses)
        if network_addresses == expected_addresses:
            return endpoints
    raise ValueError("knowledge service network address tuple unavailable")


def resolve_knowledge_service_endpoints_from_qdrant_binding_v1(
    *,
    host: object,
    port: object,
    authority: object,
    expected: KnowledgeServiceEndpointsV1 | None = None,
) -> KnowledgeServiceEndpointsV1:
    """把 worker 读回的 Qdrant 三元组收敛到同一闭集 profile。

    参数:
        host（object）表示仅用于当前受控连接的目标主机名或地址。
        port（object）表示服务在隔离网络内监听的有效 TCP 端口。
        authority（object）表示 worker 实际使用的 Qdrant HTTP Host authority。

    返回:
        KnowledgeServiceEndpointsV1: 返回与 Qdrant 主机、端口和 authority 三元组完全匹配的端点 profile。
    """

    if expected is not None:
        if (host, port, authority) != (expected.qdrant_host, expected.qdrant_port, expected.qdrant_authority):
            raise ValueError("qdrant service endpoint binding changed")
        return expected
    for profile in (
            KnowledgeServiceEndpointProfileV1.PRODUCTION, KnowledgeServiceEndpointProfileV1.REMOTE_INTEGRATION,
        ):
        endpoints = KnowledgeServiceEndpointsV1(profile)
        if host == endpoints.qdrant_host and port == endpoints.qdrant_port and authority == endpoints.qdrant_authority:
            return endpoints
    raise ValueError("qdrant service endpoint binding unavailable")


def resolve_knowledge_service_endpoints_from_qdrant_control_network_v1(
    *,
    network: object,
    address: object,
    expected: KnowledgeServiceEndpointsV1 | None = None,
) -> KnowledgeServiceEndpointsV1:
    """从已登记的一次性管理容器 IP 选择同一服务 profile。

    参数:
        network（object）表示容器仅可加入的精确隔离网络绑定。
        address（object）表示要校验或绑定的网络地址，不接受未声明的外部地址。

    返回:
        KnowledgeServiceEndpointsV1: 返回与 Qdrant 控制容器网络名和地址完全匹配的端点 profile。
    """

    if expected is not None:
        if (network, address) != expected.qdrant_control_network_address:
            raise ValueError("qdrant control network binding changed")
        return expected
    if not isinstance(network, str):
        raise ValueError("knowledge service network identity invalid")
    for profile in (
            KnowledgeServiceEndpointProfileV1.PRODUCTION, KnowledgeServiceEndpointProfileV1.REMOTE_INTEGRATION,
        ):
        endpoints = KnowledgeServiceEndpointsV1(profile, data_network=network)
        if (network, address) == endpoints.qdrant_control_network_address:
            return endpoints
    raise ValueError("qdrant control network binding unavailable")


def resolve_knowledge_service_endpoints_from_postgres_deletion_network_v1(
    *,
    network: object,
    address: object,
    expected: KnowledgeServiceEndpointsV1 | None = None,
) -> KnowledgeServiceEndpointsV1:
    """只接受已认证数据库删除任务叶登记的唯一数据网绑定。

    参数:
        network（object）表示宿主固定 profile 提供的单一网络名。
        address（object）表示同一 profile 提供的 PostgreSQL 维护容器地址。

    返回:
        KnowledgeServiceEndpointsV1: 与正式或隔离维护地址逐字对应的端点闭集。
    """
    if expected is not None:
        if (network, address) != expected.postgres_deletion_network_address:
            raise ValueError("postgres deletion network binding changed")
        return expected
    if not isinstance(network, str):
        raise ValueError("knowledge service network identity invalid")
    for profile in (
            KnowledgeServiceEndpointProfileV1.PRODUCTION, KnowledgeServiceEndpointProfileV1.REMOTE_INTEGRATION,
        ):
        endpoints = KnowledgeServiceEndpointsV1(profile, data_network=network)
        if (network, address) == endpoints.postgres_deletion_network_address:
            return endpoints
    raise ValueError("postgres deletion network binding unavailable")
