"""单机运行拓扑、候选 bridge 地址分配及当前 Schema 加载边界测试。"""

from __future__ import annotations

import json
import subprocess
import sys
from dataclasses import replace
from ipaddress import IPv4Address, IPv4Network
from pathlib import Path

import pytest

from agent_contracts.runtime_topology import (
    CandidateNetworkAllocation,
    RuntimeServiceEndpoint,
    RuntimeServiceRole,
    RuntimeTopologyContract,
    RuntimeTopologyProjection,
    load_frozen_runtime_topology,
    load_runtime_topology,
    runtime_topology_for_candidate,
)

_FROZEN_RUNTIME_TOPOLOGY = load_frozen_runtime_topology()


def test_runtime_topology_import_is_isolated_and_does_not_read_resources(tmp_path: Path) -> None:
    """拓扑合同在独立契约包与标准库中可导入，且导入时不读取冻结资源。"""

    source_root = Path(__file__).resolve().parents[3] / "src"
    bootstrap = """
import importlib.machinery
import importlib.resources
import importlib.util
import sys
def reject_resource_read(*args, **kwargs):
    raise AssertionError("拓扑导入不得读取包资源")
importlib.resources.files = reject_resource_read
# 只定位契约包，仓库其他顶级包仍不在子进程的搜索路径上。
spec = importlib.machinery.PathFinder.find_spec("agent_contracts", [sys.argv[1]])
package = importlib.util.module_from_spec(spec)
sys.modules[spec.name] = package
spec.loader.exec_module(package)
from agent_contracts.runtime_topology import load_frozen_runtime_topology
"""
    completed = subprocess.run(
        (sys.executable, "-I", "-S", "-B", "-c", bootstrap, str(source_root)),
        cwd=tmp_path,
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=False,
        timeout=10,
    )
    assert completed.returncode == 0, completed.stderr


def test_runtime_topology_machine_source_matches_loaded_contract() -> None:
    """机器拓扑真源必须能独立重载为仓库导出的不可变对象。"""

    topology_path = Path(__file__).resolve().parents[3] / "src" / "agent_contracts" / "runtime_topology.json"
    assert load_runtime_topology(topology_path) == _FROZEN_RUNTIME_TOPOLOGY


def test_runtime_topology_contract_derives_docker_port_keys_and_role_closure() -> None:
    """服务角色、Compose 名称和 Docker inspect 端口键必须由冻结端点派生。"""

    assert _FROZEN_RUNTIME_TOPOLOGY.backend.role is RuntimeServiceRole.BACKEND
    assert _FROZEN_RUNTIME_TOPOLOGY.gateway.role is RuntimeServiceRole.GATEWAY
    assert (
        _FROZEN_RUNTIME_TOPOLOGY.backend.compose_service_name != _FROZEN_RUNTIME_TOPOLOGY.gateway.compose_service_name
    )
    assert (
        _FROZEN_RUNTIME_TOPOLOGY.gateway.docker_port_key == f"{_FROZEN_RUNTIME_TOPOLOGY.gateway.internal_http_port}/tcp"
    )


def test_candidate_topology_is_a_resolved_projection_not_a_second_pool_contract() -> None:
    """已选候选子网只形成运行投影，不得被误解释为新的候选地址池。"""

    policy = _FROZEN_RUNTIME_TOPOLOGY.candidate_network
    selected = next(policy.pool.subnets(new_prefix=policy.subnet_prefix))

    candidate = runtime_topology_for_candidate(selected)
    allocation = policy.resolve(selected)

    assert isinstance(candidate, RuntimeTopologyProjection)
    assert not isinstance(candidate, RuntimeTopologyContract)
    assert candidate.network_driver == _FROZEN_RUNTIME_TOPOLOGY.network_driver
    assert candidate.network_subnet == selected
    assert allocation.bridge_gateway_ipv4_address == IPv4Address(int(selected.network_address) + 1)
    assert allocation.bridge_gateway_source_network == IPv4Network(f"{allocation.bridge_gateway_ipv4_address}/32")
    assert candidate.network_gateway == allocation.bridge_gateway_ipv4_address
    assert candidate.backend_ipv4_address == policy.address_for(
        selected,
        RuntimeServiceRole.BACKEND,
    )
    assert candidate.gateway_ipv4_address == policy.address_for(
        selected,
        RuntimeServiceRole.GATEWAY,
    )
    assert candidate.backend_ipv4_address == IPv4Address(int(selected.network_address) + 2)
    assert candidate.gateway_ipv4_address == IPv4Address(int(selected.network_address) + 3)
    assert policy.edge_bind_address.is_loopback
    assert policy.healthcheck_interval_seconds > 0
    assert set(candidate.service_bindings) == set(RuntimeServiceRole)
    assert _FROZEN_RUNTIME_TOPOLOGY.candidate_network is policy


def test_candidate_allocation_rejects_non_default_bridge_gateway() -> None:
    """中立分配对象自身也不得接受偏离 Docker bridge 默认值的网关。"""

    selected = next(
        _FROZEN_RUNTIME_TOPOLOGY.candidate_network.pool.subnets(
            new_prefix=_FROZEN_RUNTIME_TOPOLOGY.candidate_network.subnet_prefix
        )
    )
    with pytest.raises(ValueError, match="首个主机地址"):
        CandidateNetworkAllocation(
            subnet=selected,
            bridge_gateway_ipv4_address=IPv4Address(int(selected.network_address) + 4),
            role_ipv4_addresses={
                RuntimeServiceRole.BACKEND: IPv4Address(int(selected.network_address) + 2),
                RuntimeServiceRole.GATEWAY: IPv4Address(int(selected.network_address) + 3),
            },
        )


def test_candidate_policy_rejects_service_collision_with_bridge_gateway() -> None:
    """任一候选服务占用 bridge 网关时必须在策略构造边界失败。"""

    with pytest.raises(ValueError, match="不得占用 Docker bridge 网关"):
        replace(
            _FROZEN_RUNTIME_TOPOLOGY.candidate_network,
            role_host_offsets={
                RuntimeServiceRole.BACKEND: 2,
                RuntimeServiceRole.GATEWAY: 1,
            },
        )


@pytest.mark.parametrize(
    ("service_name", "port"),
    (
        ("Backend", 1),
        ("backend/path", 1),
        ("backend", 0),
        ("backend", True),
    ),
)
def test_runtime_service_endpoint_rejects_invalid_names_and_ports(
    service_name: str,
    port: int,
) -> None:
    """服务名或内部端口不规范时，拓扑构造必须失败关闭。

    参数:
        service_name（str）表示本轮待验证的 Compose 服务名。
        port（int）表示本轮待验证的容器内部 HTTP 端口。
    """

    with pytest.raises(ValueError):
        RuntimeServiceEndpoint(RuntimeServiceRole.BACKEND, service_name, port)


def test_runtime_topology_contract_rejects_role_and_service_name_drift() -> None:
    """角色错位或服务名重复时，完整拓扑不得构造成功。"""

    with pytest.raises(ValueError, match="角色错位"):
        replace(
            _FROZEN_RUNTIME_TOPOLOGY,
            backend=_FROZEN_RUNTIME_TOPOLOGY.gateway,
            gateway=_FROZEN_RUNTIME_TOPOLOGY.backend,
        )
    with pytest.raises(ValueError, match="不得重复"):
        replace(
            _FROZEN_RUNTIME_TOPOLOGY,
            backend=_FROZEN_RUNTIME_TOPOLOGY.backend,
            gateway=RuntimeServiceEndpoint(
                RuntimeServiceRole.GATEWAY,
                _FROZEN_RUNTIME_TOPOLOGY.backend.compose_service_name,
                _FROZEN_RUNTIME_TOPOLOGY.gateway.internal_http_port,
            ),
        )


def test_runtime_topology_contract_allows_same_port_in_separate_containers() -> None:
    """backend 与 gateway 位于不同容器时可以使用相同内部 HTTP 端口。"""

    topology = replace(
        _FROZEN_RUNTIME_TOPOLOGY,
        gateway=RuntimeServiceEndpoint(
            RuntimeServiceRole.GATEWAY,
            _FROZEN_RUNTIME_TOPOLOGY.gateway.compose_service_name,
            _FROZEN_RUNTIME_TOPOLOGY.backend.internal_http_port,
        ),
    )

    assert topology.backend.internal_http_port == topology.gateway.internal_http_port


def test_runtime_topology_contract_rejects_network_and_address_drift() -> None:
    """运行网络必须私有，且登记服务地址必须唯一并位于该子网。"""

    with pytest.raises(ValueError, match="Docker bridge"):
        replace(_FROZEN_RUNTIME_TOPOLOGY, network_driver="overlay")
    with pytest.raises(ValueError, match="私有 IPv4 子网"):
        replace(_FROZEN_RUNTIME_TOPOLOGY, network_subnet=IPv4Network("8.8.8.0/24"))
    with pytest.raises(ValueError, match="位于子网内"):
        replace(
            _FROZEN_RUNTIME_TOPOLOGY,
            backend_ipv4_address=IPv4Address("192.0.2.20"),
        )
    with pytest.raises(ValueError, match="不得重复"):
        replace(
            _FROZEN_RUNTIME_TOPOLOGY,
            backend_ipv4_address=_FROZEN_RUNTIME_TOPOLOGY.gateway_ipv4_address,
        )
    with pytest.raises(ValueError, match="网络名非法"):
        replace(
            _FROZEN_RUNTIME_TOPOLOGY,
            compose_network_name="network/path",
        )


@pytest.mark.parametrize(
    "mutation",
    (
        lambda document: document.update(schema="unsupported"),
        lambda document: document.update(extra=True),
        lambda document: document["services"]["gateway"].update(
            ipv4_address=document["services"]["backend"]["ipv4_address"]
        ),
        lambda document: document["network"].update(subnet="8.8.8.0/24"),
        lambda document: document["candidate_network"].update(bridge_gateway_host_offset=2),
        lambda document: document["candidate_network"]["role_host_offsets"].update(gateway=1),
        lambda document: document["candidate_network"].update(edge_source_cidr="127.0.0.1/32"),
    ),
)
def test_runtime_topology_loader_rejects_schema_key_and_network_drift(
    tmp_path: Path,
    mutation: object,
) -> None:
    """拓扑 Schema、未知键、重复地址和公网网络必须在加载时失败关闭。

    参数:
        tmp_path（Path）表示 pytest 独占拓扑文件目录。
        mutation（object）表示注入一个结构或网络缺陷的可调用对象。
    """

    source = Path(__file__).resolve().parents[3] / "src" / "agent_contracts" / "runtime_topology.json"
    document = json.loads(source.read_text(encoding="utf-8"))
    assert callable(mutation)
    mutation(document)
    target = tmp_path / "topology.json"
    target.write_text(json.dumps(document), encoding="utf-8")
    with pytest.raises(ValueError):
        load_runtime_topology(target)


@pytest.mark.parametrize("gateway_port", (0, True, 65_536))
def test_runtime_topology_contract_rejects_invalid_gateway_port(gateway_port: int) -> None:
    """网关容器端口越界或布尔化时必须失败关闭。

    参数:
        gateway_port（int）表示本轮注入的非法网关容器监听端口。
    """

    with pytest.raises(ValueError, match="容器内部 HTTP 端口"):
        RuntimeServiceEndpoint(
            RuntimeServiceRole.GATEWAY,
            "gateway",
            gateway_port,
        )
