"""加载单个 FastAPI 工作台服务和一个 Caddy 网关的运行拓扑。

本模块提供显式冻结加载器，从 ``agent_contracts`` 包资源 ``runtime_topology.json`` 读取两个容器服务的名称、内部 HTTP
端口、隔离子网和静态地址，并构造进程内唯一的不可变类型对象。导入模块不会访问文件系统；需要当前
拓扑的组合根、部署控制面和治理脚本必须显式加载。当前与 previous release 均只接受同一当前 Schema；
Compose、Caddyfile 与 Dockerfile 保留的跨语言字面值由检查器反向核对。
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from dataclasses import dataclass
from enum import StrEnum
from functools import cache
from importlib import resources
from ipaddress import IPv4Address, IPv4Network
from pathlib import Path
from types import MappingProxyType
from typing import Final

from agent_contracts.foundation.strict_json import StrictJsonError, loads_strict_json

_SERVICE_NAME_PATTERN: Final[re.Pattern[str]] = re.compile(r"[a-z][a-z0-9_-]{0,63}")
RUNTIME_TOPOLOGY_SCHEMA: Final[str] = "lyraflockRuntimeTopology/v5"
PROCESS_HEALTH_PATH: Final[str] = "/healthz"
_TOPOLOGY_RESOURCE: Final[str] = "runtime_topology.json"
_NETWORK_DRIVER: Final[str] = "bridge"


class RuntimeServiceRole(StrEnum):
    """运行拓扑中的稳定服务角色。

    枚举值:
        BACKEND 表示承载 FastAPI 并使用独立认证与会话 PostgreSQL 连接池的唯一后端实例。
        GATEWAY 表示向允许的来源提供工作台 HTTPS 服务的 Caddy 网关。
    """

    BACKEND = "backend"
    GATEWAY = "gateway"


_ROOT_FIELDS: Final[frozenset[str]] = frozenset({"schema", "services", "network", "candidate_network"})
_NETWORK_FIELDS: Final[frozenset[str]] = frozenset({"compose_network_name", "driver", "subnet"})
_CANDIDATE_NETWORK_FIELDS: Final[frozenset[str]] = frozenset(
    {
        "pool",
        "subnet_prefix",
        "bridge_gateway_host_offset",
        "role_host_offsets",
        "edge_bind_address",
        "healthcheck_interval_seconds",
    }
)


@dataclass(frozen=True, slots=True)
class RuntimeServiceEndpoint:
    """一个容器服务在隔离 Compose 网络中的稳定 HTTP 端点。

    属性:
        role（RuntimeServiceRole）表示不随部署标签变化的服务职责。
        compose_service_name（str）表示 Compose JSON 与依赖关系使用的服务名。
        internal_http_port（int）表示容器内部监听端口，不是宿主发布端口。
    """

    role: RuntimeServiceRole
    compose_service_name: str
    internal_http_port: int

    def __post_init__(self) -> None:
        """校验服务角色、Compose 名称与容器端口。

        异常:
            ValueError: 角色类型、服务名闭集或端口范围不合法时抛出。
        """

        if not isinstance(self.role, RuntimeServiceRole):
            raise ValueError("运行服务角色类型非法")
        if _SERVICE_NAME_PATTERN.fullmatch(self.compose_service_name) is None:
            raise ValueError("Compose 服务名非法")
        if type(self.internal_http_port) is not int or not 1 <= self.internal_http_port <= 65_535:
            raise ValueError("容器内部 HTTP 端口必须位于 1..65535")

    @property
    def docker_port_key(self) -> str:
        """返回 Docker inspect 的规范 TCP 端口键。

        返回:
            str: ``<内部端口>/tcp`` 形式的端口键。
        """

        return f"{self.internal_http_port}/tcp"


@dataclass(frozen=True, slots=True)
class CandidateNetworkAllocation:
    """一个已选候选子网的 bridge 网关与服务地址分配结果。

    属性:
        subnet（IPv4Network）表示规划器已经冻结的候选子网。
        bridge_gateway_ipv4_address（IPv4Address）表示 Docker bridge 默认网关地址；明确经宿主
            bridge 进入候选容器的调用可从该地址派生容器可见来源合同。
        role_ipv4_addresses（Mapping[RuntimeServiceRole, IPv4Address]）表示服务职责到静态地址的
            完整只读映射。
    """

    subnet: IPv4Network
    bridge_gateway_ipv4_address: IPv4Address
    role_ipv4_addresses: Mapping[RuntimeServiceRole, IPv4Address]

    def __post_init__(self) -> None:
        """校验 bridge 网关和服务地址均为子网内互斥主机地址。"""

        if not isinstance(self.subnet, IPv4Network) or not self.subnet.is_private:
            raise ValueError("候选分配必须使用规范私有 IPv4 子网")
        if set(self.role_ipv4_addresses) != set(RuntimeServiceRole):
            raise ValueError("候选分配的服务角色地址集合不完整")
        role_addresses = tuple(self.role_ipv4_addresses.values())
        addresses = (self.bridge_gateway_ipv4_address, *role_addresses)
        if not all(isinstance(address, IPv4Address) for address in addresses):
            raise ValueError("候选分配地址必须是 IPv4Address")
        if self.bridge_gateway_ipv4_address != IPv4Address(int(self.subnet.network_address) + 1):
            raise ValueError("候选 bridge 网关必须是子网首个主机地址")
        if len(addresses) != len(set(addresses)):
            raise ValueError("候选 bridge 网关与服务地址不得重复")
        if any(
            address not in self.subnet or address in {self.subnet.network_address, self.subnet.broadcast_address}
            for address in addresses
        ):
            raise ValueError("候选 bridge 网关与服务地址必须位于子网可用主机范围")
        object.__setattr__(
            self,
            "role_ipv4_addresses",
            MappingProxyType(dict(self.role_ipv4_addresses)),
        )

    @property
    def bridge_gateway_source_network(self) -> IPv4Network:
        """返回由已选 bridge 网关派生的唯一候选来源 ``/32``（IPv4Network）。"""

        return IPv4Network(f"{self.bridge_gateway_ipv4_address}/32")

    def address_for(self, role: RuntimeServiceRole) -> IPv4Address:
        """返回指定服务职责在本次候选分配中的静态地址。

        参数:
            role（RuntimeServiceRole）表示需要读取地址的稳定服务职责。

        返回:
            IPv4Address: 该职责在已选候选子网中的唯一静态地址。
        """

        return self.role_ipv4_addresses[role]


@dataclass(frozen=True, slots=True)
class CandidateNetworkPolicy:
    """隔离候选网络地址池、bridge 网关及服务角色地址分配规则。"""

    pool: IPv4Network
    subnet_prefix: int
    bridge_gateway_host_offset: int
    role_host_offsets: Mapping[RuntimeServiceRole, int]
    edge_bind_address: IPv4Address
    healthcheck_interval_seconds: int

    def __post_init__(self) -> None:
        """校验地址池、Docker bridge 网关和角色地址偏移闭集。"""

        if not isinstance(self.pool, IPv4Network) or not self.pool.is_private:
            raise ValueError("候选地址池必须是规范私有 IPv4 网络")
        if not self.pool.prefixlen < self.subnet_prefix <= 30:
            raise ValueError("候选子网前缀必须比地址池更窄且至少保留两个主机地址")
        if set(self.role_host_offsets) != set(RuntimeServiceRole):
            raise ValueError("候选服务角色地址偏移集合不完整")
        subnet_size = 1 << (32 - self.subnet_prefix)
        offsets = tuple(self.role_host_offsets.values())
        if type(self.bridge_gateway_host_offset) is not int or self.bridge_gateway_host_offset != 1:
            raise ValueError("候选 bridge 网关必须显式登记 Docker 默认主机偏移 1")
        if (
            any(type(offset) is not int or not 1 <= offset < subnet_size - 1 for offset in offsets)
            or len(offsets) != len(set(offsets))
        ):
            raise ValueError("候选服务角色地址偏移非法或重复")
        if self.bridge_gateway_host_offset in offsets:
            raise ValueError("候选服务角色地址不得占用 Docker bridge 网关")
        if not isinstance(self.edge_bind_address, IPv4Address) or not self.edge_bind_address.is_loopback:
            raise ValueError("候选边缘绑定必须是回环 IPv4 地址")
        if type(self.healthcheck_interval_seconds) is not int or not 1 <= self.healthcheck_interval_seconds <= 30:
            raise ValueError("候选健康探针间隔必须位于 1..30 秒")
        object.__setattr__(
            self,
            "role_host_offsets",
            MappingProxyType(dict(self.role_host_offsets)),
        )

    def resolve(self, subnet: IPv4Network) -> CandidateNetworkAllocation:
        """解析一个候选子网的 bridge 网关、来源 CIDR 与服务地址。

        参数:
            subnet（IPv4Network）表示已从候选地址池选择的规范子网。

        返回:
            CandidateNetworkAllocation: 由同一偏移合同派生的不可变候选地址分配。

        异常:
            ValueError: 子网前缀或地址池归属与候选策略不一致时抛出。
        """

        if subnet.prefixlen != self.subnet_prefix or not subnet.subnet_of(self.pool):
            raise ValueError("候选子网不属于登记地址池")
        network_address = int(subnet.network_address)
        return CandidateNetworkAllocation(
            subnet=subnet,
            bridge_gateway_ipv4_address=IPv4Address(network_address + self.bridge_gateway_host_offset),
            role_ipv4_addresses={
                role: IPv4Address(network_address + offset) for role, offset in self.role_host_offsets.items()
            },
        )

    def address_for(self, subnet: IPv4Network, role: RuntimeServiceRole) -> IPv4Address:
        """返回指定候选子网内一个服务角色的确定性地址。

        参数:
            subnet（IPv4Network）表示已从候选地址池选择的规范子网。
            role（RuntimeServiceRole）表示需要分配地址的稳定服务职责。

        返回:
            IPv4Address: 由子网网络地址和该角色中央偏移共同派生的地址。

        异常:
            ValueError: 子网前缀或地址池归属与候选策略不一致时抛出。
        """

        return self.resolve(subnet).address_for(role)


@dataclass(frozen=True, slots=True)
class RuntimeTopologyProjection:
    """一次正式或候选运行已解析的 backend 与 gateway 拓扑。

    属性:
        backend（RuntimeServiceEndpoint）表示唯一 FastAPI 发布单元。
        gateway（RuntimeServiceEndpoint）表示工作台唯一对外网关。
        network_subnet（IPv4Network）表示登记服务唯一加入的隔离网络。
        compose_network_name（str）表示 Compose 中承载该隔离网络的稳定键。
        backend_ipv4_address（IPv4Address）表示 backend 在隔离网络中的地址。
        gateway_ipv4_address（IPv4Address）表示 gateway 在隔离网络中的地址。

    不变量:
        登记角色位置固定且服务名唯一；端口只需在各自容器内合法，不要求跨容器不同。
        合同不允许未登记的维护监听或前端服务角色。
    """

    backend: RuntimeServiceEndpoint
    gateway: RuntimeServiceEndpoint
    compose_network_name: str
    network_driver: str
    network_subnet: IPv4Network
    backend_ipv4_address: IPv4Address
    gateway_ipv4_address: IPv4Address

    def __post_init__(self) -> None:
        """校验服务身份、服务名、已选隔离子网与静态地址闭包。

        异常:
            ValueError: 角色错位，服务名或网络名非法，服务名或地址重复，网络不私有，或地址类型与
                子网归属不合法时抛出。
        """

        if self.backend.role is not RuntimeServiceRole.BACKEND:
            raise ValueError("backend 拓扑角色错位")
        if self.gateway.role is not RuntimeServiceRole.GATEWAY:
            raise ValueError("gateway 拓扑角色错位")
        if self.backend.compose_service_name == self.gateway.compose_service_name:
            raise ValueError("backend 与 gateway Compose 服务名不得重复")
        if _SERVICE_NAME_PATTERN.fullmatch(self.compose_network_name) is None:
            raise ValueError("Compose 网络名非法")
        if _SERVICE_NAME_PATTERN.fullmatch(self.network_driver) is None:
            raise ValueError("Compose 网络 driver 非法")
        if not isinstance(self.network_subnet, IPv4Network) or not self.network_subnet.is_private:
            raise ValueError("运行网络必须是规范私有 IPv4 子网")
        addresses = (self.backend_ipv4_address, self.gateway_ipv4_address)
        if not all(isinstance(address, IPv4Address) for address in addresses):
            raise ValueError("运行服务地址必须是 IPv4Address")
        if self.backend_ipv4_address == self.gateway_ipv4_address:
            raise ValueError("backend 与 gateway IPv4 地址不得重复")
        if any(
            address not in self.network_subnet
            or address in {self.network_subnet.network_address, self.network_subnet.broadcast_address}
            for address in addresses
        ):
            raise ValueError("运行服务地址必须位于子网内且不能使用网络或广播地址")


    @property
    def network_gateway(self) -> IPv4Address:
        """返回 Docker 默认 IPAM 为该子网派生的首个主机地址（IPv4Address）。"""

        return IPv4Address(int(self.network_subnet.network_address) + 1)

    @property
    def service_bindings(
        self,
    ) -> Mapping[
        RuntimeServiceRole,
        tuple[RuntimeServiceEndpoint, IPv4Address],
    ]:
        """返回服务角色到端点和地址的唯一投影。

        返回:
            Mapping[RuntimeServiceRole, tuple[RuntimeServiceEndpoint, IPv4Address]]:
                backend 与 gateway 角色的只读绑定。
        """

        return MappingProxyType(
            {
                self.backend.role: (
                    self.backend,
                    self.backend_ipv4_address,
                ),
                self.gateway.role: (
                    self.gateway,
                    self.gateway_ipv4_address,
                ),
            }
        )


@dataclass(frozen=True, slots=True)
class RuntimeTopologyContract(RuntimeTopologyProjection):
    """正式运行拓扑及候选地址分配策略的版本化完整合同。"""

    candidate_network: CandidateNetworkPolicy

    def __post_init__(self) -> None:
        """先校验已解析正式拓扑，再校验候选策略与正式网络隔离。

        异常:
            ValueError: 正式拓扑、候选策略类型或两类网络隔离关系不合法时抛出。
        """

        RuntimeTopologyProjection.__post_init__(self)
        if not isinstance(self.candidate_network, CandidateNetworkPolicy):
            raise ValueError("候选网络策略类型非法")
        if self.network_driver != _NETWORK_DRIVER:
            raise ValueError("候选网络策略只允许使用显式 Docker bridge driver")
        if self.network_subnet.overlaps(self.candidate_network.pool):
            raise ValueError("正式网络与候选地址池不得重叠")

    def for_candidate(
        self,
        subnet: IPv4Network,
    ) -> RuntimeTopologyProjection:
        """从本合同的候选策略派生一个已选子网运行投影。

        参数:
            subnet（IPv4Network）表示规划器已确认无冲突并冻结的候选子网。

        返回:
            RuntimeTopologyProjection: 服务身份保持不变、地址由候选角色规则计算的运行投影。
        """

        allocation = self.candidate_network.resolve(subnet)
        return RuntimeTopologyProjection(
            backend=self.backend,
            gateway=self.gateway,
            compose_network_name=self.compose_network_name,
            network_driver=self.network_driver,
            network_subnet=subnet,
            backend_ipv4_address=allocation.address_for(
                RuntimeServiceRole.BACKEND,
            ),
            gateway_ipv4_address=allocation.address_for(
                RuntimeServiceRole.GATEWAY,
            ),
        )


@dataclass(frozen=True, slots=True)
class RuntimeTopologyDocument:
    """绑定当前拓扑 Schema、完整运行投影和候选策略。"""

    schema: str
    projection: RuntimeTopologyProjection
    candidate_network: CandidateNetworkPolicy


def _closed_object(
    value: object,
    expected_keys: frozenset[str],
    label: str,
) -> dict[str, object]:
    """读取字符串键集合精确闭合的拓扑对象。

    参数:
        value（object）表示尚未信任的 JSON 节点。
        expected_keys（frozenset[str]）表示必须完整出现的键集合。
        label（str）表示脱敏错误定位标签。

    返回:
        dict[str, object]: 已验证键形态与闭集的原字典。

    异常:
        ValueError: 节点不是字符串键对象或键集合发生漂移时抛出。
    """

    if not isinstance(value, dict) or not all(isinstance(key, str) for key in value) or set(value) != expected_keys:
        raise ValueError(f"{label} 键集合不完整")
    return value


def _service_endpoint(
    value: object,
    role: RuntimeServiceRole,
) -> tuple[RuntimeServiceEndpoint, IPv4Address]:
    """从一个服务节点构造端点及其隔离网络地址。

    参数:
        value（object）表示尚未信任的服务 JSON 节点。
        role（RuntimeServiceRole）表示该节点在闭集中的稳定职责。

    返回:
        tuple[RuntimeServiceEndpoint, IPv4Address]: 已验证服务端点和规范 IPv4 地址。

    异常:
        ValueError: 字段闭集、字段类型、端口或 IPv4 文本不合法时抛出。
    """

    service = _closed_object(
        value,
        frozenset({"compose_service_name", "internal_http_port", "ipv4_address"}),
        f"services.{role.value}",
    )
    name = service.get("compose_service_name")
    port = service.get("internal_http_port")
    address = service.get("ipv4_address")
    if not isinstance(name, str) or type(port) is not int or not isinstance(address, str):
        raise ValueError(f"services.{role.value} 字段类型不合法")
    return (
        RuntimeServiceEndpoint(role, name, port),
        IPv4Address(address),
    )


def _typed_role_offsets(candidate: Mapping[str, object]) -> dict[RuntimeServiceRole, int]:
    """从候选节点读取完整且类型严格的服务地址偏移。

    参数:
        candidate（Mapping[str, object]）表示已经通过字段闭集校验的候选策略节点。

    返回:
        dict[RuntimeServiceRole, int]: 服务职责到主机偏移的完整可变中间映射。

    异常:
        ValueError: 角色闭集或任一偏移不是整数时抛出。
    """

    role_offsets = _closed_object(
        candidate.get("role_host_offsets"),
        frozenset(role.value for role in RuntimeServiceRole),
        "candidate_network.role_host_offsets",
    )
    typed_role_offsets: dict[RuntimeServiceRole, int] = {}
    for role in RuntimeServiceRole:
        offset = role_offsets[role.value]
        if type(offset) is not int:
            raise ValueError("candidate_network 角色地址偏移类型不合法")
        typed_role_offsets[role] = offset
    return typed_role_offsets


def _current_candidate_network(candidate: Mapping[str, object]) -> CandidateNetworkPolicy:
    """把当前 Schema 的候选节点解析为包含显式 bridge 职责的策略。

    参数:
        candidate（Mapping[str, object]）表示已经通过 v5 字段闭集校验的候选策略节点。

    返回:
        CandidateNetworkPolicy: 可为新计划派生 bridge 网关、来源与服务地址的当前策略。

    异常:
        ValueError: 类型、网络文本或当前候选不变量不合法时抛出。
    """

    candidate_pool = candidate.get("pool")
    candidate_prefix = candidate.get("subnet_prefix")
    bridge_gateway_host_offset = candidate.get("bridge_gateway_host_offset")
    candidate_edge_bind_address = candidate.get("edge_bind_address")
    candidate_healthcheck_interval = candidate.get("healthcheck_interval_seconds")
    if (
        not isinstance(candidate_pool, str)
        or type(candidate_prefix) is not int
        or type(bridge_gateway_host_offset) is not int
        or not isinstance(candidate_edge_bind_address, str)
        or type(candidate_healthcheck_interval) is not int
    ):
        raise ValueError("candidate_network 字段类型不合法")
    return CandidateNetworkPolicy(
        pool=IPv4Network(candidate_pool),
        subnet_prefix=candidate_prefix,
        bridge_gateway_host_offset=bridge_gateway_host_offset,
        role_host_offsets=_typed_role_offsets(candidate),
        edge_bind_address=IPv4Address(candidate_edge_bind_address),
        healthcheck_interval_seconds=candidate_healthcheck_interval,
    )


def parse_runtime_topology_document(text: str) -> RuntimeTopologyDocument:
    """从调用方已冻结的 JSON 文本严格解析当前完整拓扑文档。

    参数:
        text（str）表示已经由调用方按其文件安全边界取得的拓扑 JSON 文本。

    返回:
        RuntimeTopologyDocument: 已验证当前完整字段闭集的运行投影及候选策略。

    异常:
        ValueError: JSON、Schema、字段闭集或拓扑不变量不合法时抛出。
    """

    try:
        document = loads_strict_json(text)
    except StrictJsonError as exc:
        raise ValueError(f"运行拓扑不是合法 UTF-8 JSON: {exc}") from exc
    if not isinstance(document, dict):
        raise ValueError("运行拓扑根必须是 JSON object")
    schema = document.get("schema")
    if not isinstance(schema, str):
        raise ValueError("运行拓扑 Schema 非法")
    if schema != RUNTIME_TOPOLOGY_SCHEMA:
        raise ValueError("运行拓扑 Schema 不受当前控制面支持")
    root = _closed_object(
        document,
        _ROOT_FIELDS,
        "运行拓扑",
    )
    services = _closed_object(
        root.get("services"),
        frozenset(role.value for role in RuntimeServiceRole),
        "services",
    )
    backend, backend_address = _service_endpoint(
        services.get(RuntimeServiceRole.BACKEND.value),
        RuntimeServiceRole.BACKEND,
    )
    gateway, gateway_address = _service_endpoint(
        services.get(RuntimeServiceRole.GATEWAY.value),
        RuntimeServiceRole.GATEWAY,
    )
    network = _closed_object(
        root.get("network"),
        _NETWORK_FIELDS,
        "network",
    )
    network_name = network.get("compose_network_name")
    network_driver = network.get("driver")
    subnet = network.get("subnet")
    if not isinstance(network_name, str) or not isinstance(network_driver, str) or not isinstance(subnet, str):
        raise ValueError("network 字段类型不合法")
    projection = RuntimeTopologyProjection(
        backend=backend,
        gateway=gateway,
        compose_network_name=network_name,
        network_driver=network_driver,
        network_subnet=IPv4Network(subnet),
        backend_ipv4_address=backend_address,
        gateway_ipv4_address=gateway_address,
    )
    candidate = _closed_object(
        root.get("candidate_network"),
        _CANDIDATE_NETWORK_FIELDS,
        "candidate_network",
    )
    return RuntimeTopologyDocument(
        schema=schema,
        projection=projection,
        candidate_network=_current_candidate_network(candidate),
    )


def load_runtime_topology_document(path: Path) -> RuntimeTopologyDocument:
    """只读取当前 Schema 拓扑并保留完整类型化投影。

    参数:
        path（Path）表示用于生成新 plan 的当前拓扑 JSON。

    返回:
        RuntimeTopologyDocument: 经当前 Schema 与完整字段闭集验证的运行投影和候选策略。

    异常:
        OSError: 文件不存在或不可读取时原样传播。
        ValueError: Schema、完整字段闭集或运行拓扑不变量不合法时抛出。
    """

    return parse_runtime_topology_document(path.read_text(encoding="utf-8"))


def load_runtime_topology_projection(path: Path) -> RuntimeTopologyProjection:
    """只读取当前 Schema 可用于新计划的完整拓扑投影。

    参数:
        path（Path）表示当前版本拓扑 JSON。

    返回:
        RuntimeTopologyProjection: 完整验证后只包含服务与正式网络职责的不可变投影。

    异常:
        OSError: 文件不存在或不可读取时原样传播。
        ValueError: Schema、完整字段闭集或运行拓扑不变量不合法时抛出。
    """

    return load_runtime_topology_document(path).projection


def load_runtime_topology(path: Path) -> RuntimeTopologyContract:
    """严格读取当前机器拓扑真源并构造不可变部署合同。

    参数:
        path（Path）表示携带当前 ``RUNTIME_TOPOLOGY_SCHEMA`` 的 UTF-8 JSON 路径。

    返回:
        RuntimeTopologyContract: 已通过运行投影与候选策略不变量校验的完整拓扑。

    异常:
        OSError: 文件不存在或不可读取时原样传播。
        ValueError: 文档不是当前 Schema 或任一拓扑不变量不合法时抛出。
    """

    return _runtime_topology_contract(load_runtime_topology_document(path))


def _runtime_topology_contract(parsed: RuntimeTopologyDocument) -> RuntimeTopologyContract:
    """把完整文档收窄为运行消费者使用的不可变拓扑合同。

    参数:
        parsed（RuntimeTopologyDocument）表示已通过 Schema 与字段闭集校验的完整拓扑。

    返回:
        RuntimeTopologyContract: 服务、网络和候选地址策略组成的运行合同。
    """

    projection = parsed.projection
    return RuntimeTopologyContract(
        backend=projection.backend,
        gateway=projection.gateway,
        compose_network_name=projection.compose_network_name,
        network_driver=projection.network_driver,
        network_subnet=projection.network_subnet,
        backend_ipv4_address=projection.backend_ipv4_address,
        gateway_ipv4_address=projection.gateway_ipv4_address,
        candidate_network=parsed.candidate_network,
    )


@cache
def load_frozen_runtime_topology() -> RuntimeTopologyContract:
    """显式加载并缓存当前制品内的不可变运行拓扑。

    返回:
        RuntimeTopologyContract: 当前 ``runtime_topology.json`` 经严格校验形成的进程级唯一快照。

    异常:
        OSError: 冻结文件不存在或不可读取时原样传播。
        ValueError: 当前 Schema、字段闭集或拓扑不变量不合法时抛出。

    边界:
        模块导入不会调用本函数。调用方应在自身组合或命令边界显式加载；同一进程内后续调用返回同一
        不可变对象，避免不同消费者形成文件时序漂移。
    """

    resource = resources.files("agent_contracts").joinpath(_TOPOLOGY_RESOURCE)
    return _runtime_topology_contract(
        parse_runtime_topology_document(resource.read_text(encoding="utf-8"))
    )


def runtime_topology_for_candidate(subnet: IPv4Network) -> RuntimeTopologyProjection:
    """从候选策略和一个已选择子网派生完整运行拓扑。

    参数:
        subnet（IPv4Network）表示规划器已确认无冲突并冻结的候选子网。

    返回:
        RuntimeTopologyProjection: 保留服务职责、以已选候选子网和角色偏移解析的运行投影。

    异常:
        ValueError: 子网不属于中央候选地址池或角色地址不满足拓扑不变量时抛出。
    """

    return load_frozen_runtime_topology().for_candidate(subnet)


__all__ = [
    "PROCESS_HEALTH_PATH",
    "RUNTIME_TOPOLOGY_SCHEMA",
    "CandidateNetworkAllocation",
    "CandidateNetworkPolicy",
    "RuntimeServiceEndpoint",
    "RuntimeServiceRole",
    "RuntimeTopologyContract",
    "RuntimeTopologyDocument",
    "RuntimeTopologyProjection",
    "load_runtime_topology",
    "load_frozen_runtime_topology",
    "load_runtime_topology_document",
    "load_runtime_topology_projection",
    "runtime_topology_for_candidate",
]
