"""验证部署网络发现、Compose 网络配置、容器挂接与切换前后的网络身份。"""

from __future__ import annotations

import ipaddress
import json
from collections.abc import Mapping
from pathlib import Path

import pytest

import deploy.control_plane.contracts as control_contracts
import deploy.control_plane.planning as control_planning
import deploy.control_plane.runtime_evidence as control_runtime_evidence
from agent_contracts.deployment.instance import DEPLOYMENT_INSTANCE_LABEL
from agent_contracts.deployment.layout import DeploymentReleaseLayout
from agent_contracts.runtime_topology import CandidateNetworkPolicy, RuntimeServiceRole
from deploy.control_plane.contracts import CompletedCommand, DeploymentControlError, NetworkOccupation
from scripts.common.repository_layout import REPOSITORY_ROOT as _ROOT
from scripts.operations.edge_security.runtime import ProductionEdgeExposure
from tests.unit.deployment.support import PlanRunner as _PlanRunner
from tests.unit.deployment.support import StaticCommandRunner as _StaticRunner
from tests.unit.deployment.support import diagnostic_code as _diagnostic_code
from tests.unit.deployment.support import isolated_knowledge_query_host as isolated_knowledge_query_host
from tests.unit.deployment.support import runtime_release


def _test_network(index: int) -> ipaddress.IPv4Network:
    """构造不在源码保留私网 CIDR 字面量的合成测试网段。

    参数:
        index（int）表示从合成地址基数偏移的网段序号。

    返回:
        ipaddress.IPv4Network: 不与其他序号重叠的测试专用 /28 网段。
    """

    return ipaddress.IPv4Network((0xAC1E0000 + index * 16, 28))


def test_network_inventory_parses_only_ipv4_and_preserves_project_owner() -> None:
    """续跑保留 Docker 归属，豁免自身内核路由并拒绝同网段外部路由。"""

    docker_network = _test_network(0)
    route_network = _test_network(16)
    docker_ls = ("docker", "network", "ls", "--format", "{{.ID}}")
    docker_inspect = ("docker", "network", "inspect", "network-one")
    route_query = control_planning._HOST_IPV4_ROUTE_QUERY
    assert "-4" in route_query
    assert route_query[-2:] == ("table", "all")
    runner = _StaticRunner(
        {
            docker_ls: CompletedCommand(docker_ls, 0, "network-one\n", ""),
            docker_inspect: CompletedCommand(
                docker_inspect,
                0,
                json.dumps(
                    [
                        {
                            "Id": "a" * 64,
                            "Driver": "bridge",
                            "Options": {},
                            "Labels": {"com.docker.compose.project": "candidate-project"},
                            "IPAM": {
                                "Config": [
                                    {"Subnet": str(docker_network)},
                                    {"Subnet": "2001:db8::/64"},
                                ]
                            },
                        },
                        {"Labels": None, "IPAM": {"Config": None}},
                    ]
                ),
                "",
            ),
            route_query: CompletedCommand(
                route_query,
                0,
                json.dumps(
                    [
                        {"dst": "default"},
                        {"dst": str(docker_network), "dev": "br-aaaaaaaaaaaa", "protocol": "kernel", "scope": "link"},
                        {"type": "local", "dst": str(docker_network.network_address + 1), "dev": "br-aaaaaaaaaaaa",
                         "protocol": "kernel", "scope": "host", "table": "local"},
                        {"type": "broadcast", "dst": str(docker_network.broadcast_address), "dev": "br-aaaaaaaaaaaa",
                         "protocol": "kernel", "scope": "link", "table": "local"},
                        {"dst": str(route_network)},
                    ]
                ),
                "",
            ),
        }
    )

    occupied = control_planning._occupied_networks(runner)
    assert occupied == (
        NetworkOccupation(
            docker_network,
            "docker",
            "candidate-project",
        ),
        NetworkOccupation(
            route_network,
            "host_route",
        ),
    )
    policy = CandidateNetworkPolicy(
        pool=docker_network.supernet(), subnet_prefix=docker_network.prefixlen, bridge_gateway_host_offset=1,
        role_host_offsets={RuntimeServiceRole.BACKEND: 2, RuntimeServiceRole.GATEWAY: 3},
        edge_bind_address=ipaddress.IPv4Address(0x7F000001), healthcheck_interval_seconds=1,
    )
    assert control_planning._select_candidate_subnet(
        policy, occupied, registered_slot=0, registered_project="candidate-project",
    ) == (0, docker_network)

    foreign_results = dict(runner.results)
    foreign_routes = json.loads(runner.results[route_query].stdout)
    foreign_routes.append({"dst": str(docker_network), "dev": "ens192", "protocol": "static", "gateway": "192.0.2.1"})
    foreign_results[route_query] = CompletedCommand(route_query, 0, json.dumps(foreign_routes), "")
    with pytest.raises(DeploymentControlError, match="宿主路由冲突"):
        control_planning._select_candidate_subnet(
            policy, control_planning._occupied_networks(_StaticRunner(foreign_results)),
            registered_slot=0, registered_project="candidate-project",
        )

    for command, stdout, expected in (
        (docker_inspect, "{}", "DOCKER_NETWORK_QUERY_INVALID"),
        (docker_inspect, "{", "DOCKER_NETWORK_QUERY_INVALID"),
        (
            docker_inspect,
            json.dumps(["invalid"]),
            "DOCKER_NETWORK_QUERY_INVALID",
        ),
        (
            docker_inspect,
            json.dumps([{"IPAM": {"Config": "invalid"}}]),
            "DOCKER_NETWORK_QUERY_INVALID",
        ),
        (
            docker_inspect,
            json.dumps([{"IPAM": {"Config": [{"Subnet": "invalid"}]}}]),
            "DOCKER_NETWORK_QUERY_INVALID",
        ),
        (route_query, "{}", "HOST_ROUTE_QUERY_INVALID"),
        (route_query, "{", "HOST_ROUTE_QUERY_INVALID"),
        (route_query, json.dumps(["invalid"]), "HOST_ROUTE_QUERY_INVALID"),
        (
            route_query,
            json.dumps([{"dst": "invalid"}]),
            "HOST_ROUTE_QUERY_INVALID",
        ),
    ):
        invalid_results = dict(runner.results)
        invalid_results[command] = CompletedCommand(command, 0, stdout, "")
        with pytest.raises(DeploymentControlError) as captured:
            control_planning._occupied_networks(_StaticRunner(invalid_results))
        assert _diagnostic_code(captured) == expected


def test_production_override_and_compose_commands_follow_policy_projection() -> None:
    """正式覆盖仅指定宿主端口。Compose 文件序列由布局和策略共同派生。"""

    topology = control_planning.load_topology(_ROOT)
    policy = control_planning.load_release_runtime_policy(_ROOT).policy.compose
    layout = DeploymentReleaseLayout(_ROOT)

    rendered = control_runtime_evidence.production_bindings_override(
        topology=topology,
        exposure=ProductionEdgeExposure.parse(
            public_bindings='[{"bind_ipv4":"192.0.2.10","port":19443}]',
            source_cidr="198.51.100.20/32",
        ),
    ).decode()
    arguments = control_runtime_evidence.compose_release_args(
        _ROOT,
        "config",
        "--format",
        "json",
    )

    assert _ROOT / policy.production_override_file == layout.production_compose_override
    assert arguments == (
        "docker",
        "compose",
        "--env-file",
        str(layout.resolved_environment),
        "-f",
        str(_ROOT / policy.compose_file),
        "-f",
        str(layout.knowledge_compose),
        "-f",
        str(layout.production_compose_override),
        "config",
        "--format",
        "json",
    )
    assert "networks:" not in rendered
    assert "host_ip: \"192.0.2.10\"" in rendered
    assert 'published: "19443"' in rendered


def test_preserved_network_state_requires_exact_id_name_and_endpoint_closure(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """共享正式网络必须保留冻结身份，并拒绝任何额外或缺失端点。"""

    topology = control_planning.load_topology(_ROOT)
    network_id = "d" * 64
    network_name = "frozen-production-network"
    backend_id = "a" * 64
    document = {
        "Id": network_id,
        "Name": network_name,
        "Containers": {
            backend_id: {
                "IPv4Address": (f"{topology.backend_ipv4_address}/" f"{topology.network_subnet.prefixlen}"),
            }
        },
    }
    monkeypatch.setattr(
        control_runtime_evidence,
        "_validated_release_network_document",
        lambda **_kwargs: document,
    )
    evidence = {
        "network_id": network_id,
        "network_name": network_name,
    }

    control_runtime_evidence.assert_install_network_state(
        release_root=_ROOT,
        evidence=evidence,
        expected_endpoints={
            backend_id: topology.backend_ipv4_address,
        },
        runner=_PlanRunner(),
    )

    document["Containers"] = {}
    with pytest.raises(DeploymentControlError) as captured:
        control_runtime_evidence.assert_install_network_state(
            release_root=_ROOT,
            evidence=evidence,
            expected_endpoints={
                backend_id: topology.backend_ipv4_address,
            },
            runner=_PlanRunner(),
        )
    assert _diagnostic_code(captured) == "INSTALL_NETWORK_ENDPOINT_DRIFT"

    document["Name"] = "replacement-network"
    with pytest.raises(DeploymentControlError) as captured:
        control_runtime_evidence.assert_install_network_state(
            release_root=_ROOT,
            evidence=evidence,
            expected_endpoints={},
            runner=_PlanRunner(),
        )
    assert _diagnostic_code(captured) == "INSTALL_NETWORK_IDENTITY_DRIFT"


def test_container_network_evidence_follows_docker_lifecycle_semantics() -> None:
    """运行容器必须暴露 NetworkID，稳定停止容器允许只保留网络声明。"""

    topology = control_planning.load_topology(_ROOT)
    container_id = "a" * 64
    network_id = "d" * 64
    network_name = "frozen-production-network"
    inspect_command = (
        "docker",
        "container",
        "inspect",
        container_id,
    )
    attachment = {
        "IPAMConfig": {
            "IPv4Address": str(topology.gateway_ipv4_address),
        },
        "NetworkID": network_id,
        "IPAddress": "",
    }

    def runner_for(
        status: control_contracts._StableContainerStatus,
        network_identity: str,
    ) -> _StaticRunner:
        """构造只改变生命周期与 NetworkID 的精确 inspect 响应。"""

        document = {
            "Id": container_id,
            "State": {
                "Running": status.is_running,
                "Status": status.value,
            },
            "NetworkSettings": {
                "Networks": {
                    network_name: {
                        **attachment,
                        "NetworkID": network_identity,
                        "IPAddress": (str(topology.gateway_ipv4_address) if status.is_running else ""),
                    },
                },
            },
        }
        return _StaticRunner(
            {
                inspect_command: CompletedCommand(
                    inspect_command,
                    0,
                    json.dumps([document]),
                    "",
                ),
            }
        )

    for stopped_status in (
        control_contracts._StableContainerStatus.CREATED,
        control_contracts._StableContainerStatus.EXITED,
    ):
        assert control_runtime_evidence._container_network_attachment(
            container_id=container_id,
            expected_address=topology.gateway_ipv4_address,
            expected_status=stopped_status,
            runner=runner_for(stopped_status, ""),
        ) == (network_name, None)
        assert control_runtime_evidence._container_network_attachment(
            container_id=container_id,
            expected_address=topology.gateway_ipv4_address,
            expected_status=stopped_status,
            runner=runner_for(stopped_status, network_id),
        ) == (network_name, network_id)

    assert control_runtime_evidence._container_network_attachment(
        container_id=container_id,
        expected_address=topology.gateway_ipv4_address,
        expected_status=control_contracts._StableContainerStatus.RUNNING,
        runner=runner_for(
            control_contracts._StableContainerStatus.RUNNING,
            network_id,
        ),
    ) == (network_name, network_id)

    for status, invalid_network_id in (
        (control_contracts._StableContainerStatus.CREATED, "e" * 63),
        (control_contracts._StableContainerStatus.RUNNING, ""),
    ):
        with pytest.raises(DeploymentControlError) as captured:
            control_runtime_evidence._container_network_attachment(
                container_id=container_id,
                expected_address=topology.gateway_ipv4_address,
                expected_status=status,
                runner=runner_for(status, invalid_network_id),
            )
        assert _diagnostic_code(captured) == "INSTALL_CONTAINER_NETWORK_INVALID"


@pytest.mark.usefixtures("isolated_knowledge_query_host")
@pytest.mark.parametrize("backend_running,visible_network_id", [(True, "d" * 64), (False, ""), (False, "d" * 64)])
def test_network_capture_binds_stable_containers_to_physical_network(
    monkeypatch: pytest.MonkeyPatch,
    backend_running: bool,
    visible_network_id: str,
) -> None:
    """运行与停止的容器均按物理网络核验；停止态没有活动端点，可缺少 NetworkID。"""

    topology = control_planning.load_topology(_ROOT)
    backend_id = "a" * 64
    gateway_id = "b" * 64
    network_id = "d" * 64
    network_name = "frozen-production-network"
    backend_status = (control_contracts._StableContainerStatus.RUNNING if backend_running
                      else control_contracts._StableContainerStatus.EXITED)

    def container_document(
        *,
        container_id: str,
        status: control_contracts._StableContainerStatus,
        address: ipaddress.IPv4Address,
        observed_network_id: str,
    ) -> dict[str, object]:
        """构造遵循 Docker 运行或 created 投影的容器网络文档。"""

        return {
            "Id": container_id,
            "State": {
                "Running": status.is_running,
                "Status": status.value,
            },
            "NetworkSettings": {
                "Networks": {
                    network_name: {
                        "IPAMConfig": {
                            "IPv4Address": str(address),
                        },
                        "NetworkID": observed_network_id,
                        "IPAddress": str(address),
                    },
                },
            },
        }

    commands: dict[tuple[str, ...], CompletedCommand] = {
        ("docker", "container", "inspect", backend_id): CompletedCommand(
            ("docker", "container", "inspect", backend_id),
            0,
            json.dumps(
                [
                    container_document(
                        container_id=backend_id,
                        status=backend_status,
                        address=topology.backend_ipv4_address,
                        observed_network_id=visible_network_id,
                    )
                ]
            ),
            "",
        ),
        ("docker", "container", "inspect", gateway_id): CompletedCommand(
            ("docker", "container", "inspect", gateway_id),
            0,
            json.dumps(
                [
                    container_document(
                        container_id=gateway_id,
                        status=control_contracts._StableContainerStatus.CREATED,
                        address=topology.gateway_ipv4_address,
                        observed_network_id="",
                    )
                ]
            ),
            "",
        ),
    }
    asserted: list[Mapping[str, object]] = []
    inspected: list[str] = []

    def inspect_network(**kwargs: object) -> dict[str, str]:
        """记录停止态使用的名称查询，返回已验证的物理对象身份。"""
        inspected.append(str(kwargs["network_reference"]))
        return {"Id": network_id, "Name": network_name}

    monkeypatch.setattr(control_runtime_evidence, "_validated_release_network_document", inspect_network)
    monkeypatch.setattr(
        control_runtime_evidence,
        "assert_install_network_state",
        lambda **kwargs: asserted.append(kwargs),
    )

    evidence = control_runtime_evidence.capture_install_network_evidence(
        release_root=_ROOT,
        backend={
            "container_id": backend_id,
            "running": backend_running,
        },
        gateway={
            "present": True,
            "container_id": gateway_id,
            "running": False,
            "status": control_contracts._StableContainerStatus.CREATED.value,
        },
        runner=_StaticRunner(commands),
    )

    assert evidence == {
        "network_id": network_id,
        "network_name": network_name,
    }
    assert asserted[0]["expected_endpoints"] == ({backend_id: topology.backend_ipv4_address} if backend_running else {})
    assert inspected == ([network_name] if not visible_network_id else [])


@pytest.mark.parametrize("change", [
    "external", "foreign_project", "other_name", "invalid_override", "missing_owner", "foreign_owner",
])
def test_runtime_network_requires_the_current_compose_project(
    change: str,
    tmp_path: Path,
) -> None:
    """安装只接受本计划创建的运行网络及端口映射。"""
    from agent_contracts.deployment.configuration import deployment_input_specs_by_derived_value_kind

    release, ownership = runtime_release(tmp_path)
    topology = control_planning.load_release_topology(release)
    network_id = "d" * 64
    network_name = "frozen-production-network"
    layout = DeploymentReleaseLayout(release)
    environment = {"APP_PUBLIC_BINDINGS": '[{"bind_ipv4":"192.0.2.10","port":19081}]',
                   "EDGE_ALLOWED_SOURCE_CIDRS": "198.51.100.20/32"}
    key = deployment_input_specs_by_derived_value_kind()["compose_project"].name
    environment[key] = "current-install"
    layout.resolved_environment.write_text("".join(f"{key}='{value}'\n" for key, value in environment.items()),
                                            encoding="utf-8", newline="\n")
    exposure = ProductionEdgeExposure.from_environment(
        environment, control_planning.load_release_runtime_policy(release).policy.acl)
    rendered = control_runtime_evidence.production_bindings_override(topology=topology, exposure=exposure)
    layout.production_compose_override.write_bytes(rendered)
    inspect_command = (
        "docker",
        "network",
        "inspect",
        network_id,
    )
    labels = {
        **ownership,
        "com.docker.compose.project": environment[key],
        "com.docker.compose.network": topology.compose_network_name,
    }
    document = {
        "Id": network_id,
        "Name": network_name,
        "Scope": "local",
        "Driver": topology.network_driver,
        "EnableIPv4": True,
        "EnableIPv6": False,
        "Internal": False,
        "Attachable": False,
        "Ingress": False,
        "ConfigOnly": False,
        "Options": {},
        "ConfigFrom": {"Network": ""},
        "Labels": labels,
        "IPAM": {
            "Driver": "default",
            "Options": None,
            "Config": [
                {
                    "Subnet": str(topology.network_subnet),
                    "Gateway": str(topology.network_gateway),
                }
            ],
        },
        "Containers": {},
    }
    runner = _StaticRunner(
        {
            inspect_command: CompletedCommand(
                inspect_command,
                0,
                json.dumps([document]),
                "",
            ),
        }
    )

    validated = control_runtime_evidence._validated_release_network_document(
        release_root=release,
        network_reference=network_id,
        runner=runner,
    )

    assert validated["Id"] == network_id
    if change == "foreign_project":
        labels["com.docker.compose.project"] = "another-install"
    elif change == "other_name":
        labels["com.docker.compose.network"] = "another-network"
    elif change == "missing_owner":
        del labels[DEPLOYMENT_INSTANCE_LABEL]
    elif change == "foreign_owner":
        labels[DEPLOYMENT_INSTANCE_LABEL] = "another-instance"
    elif change == "external":
        layout.production_compose_override.write_bytes(
            rendered + b"networks:\n  control:\n    name: frozen-production-network\n    external: true\n"
        )
    else:
        layout.production_compose_override.write_bytes(b"networks: {}\n")
    runner = _StaticRunner({inspect_command: CompletedCommand(inspect_command, 0, json.dumps([document]), "")})
    with pytest.raises(DeploymentControlError) as captured:
        control_runtime_evidence._validated_release_network_document(
            release_root=release,
            network_reference=network_id,
            runner=runner,
        )
    assert _diagnostic_code(captured) == "INSTALL_NETWORK_CONTRACT_INVALID"
