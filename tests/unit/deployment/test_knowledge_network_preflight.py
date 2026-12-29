"""知识安装前拒绝跨实例网络与宿主路由冲突，不创建或修改宿主资源。"""

from __future__ import annotations

from collections.abc import Sequence
from pathlib import Path

import pytest

from agent_contracts.deployment.knowledge_instance import KnowledgeInstanceResourcesV1
from agent_contracts.deployment.knowledge_network import KnowledgeNetworkPlanV3
from deploy.knowledge_base.network_preflight import require_available_network_plan
from tests.unit.deployment._instance_test_support import knowledge_installation_input


def _resources() -> KnowledgeInstanceResourcesV1:
    """生成与旧正式和工作台均不同的独立 beta 计划。"""
    return KnowledgeInstanceResourcesV1.create(
        instance_id="beta", source_commit="a" * 40, operator_gid=10301,
        network_plan=KnowledgeNetworkPlanV3("172.29.11.0/24", "172.29.12.0/24", "172.29.13.0/24"),
    )


@pytest.mark.parametrize("case", [
    "foreign-name", "foreign-owner", "route", "changed-plan", "empty-owned-ipam", "null-owned-ipam", "ipv6-owned-ipam",
    "foreign-device-route", "static-owned-route", "gateway-owned-route", "specific-owned-route",
    "unidentified-bridge-route",
])
def test_preflight_rejects_collisions_before_creation(case: str) -> None:
    """网络名称、归属、网段或宿主路由冲突必须先于任何安装创建被拒绝。"""
    resources = _resources()
    networks: list[dict[str, object]] = [{"Name": resources.data_network, "Labels": {"owner": "run-beta"},
                 "Id": "a" * 64, "Driver": "bridge", "Options": {},
                 "IPAM": {"Config": [{"Subnet": "172.29.11.0/24"}]}}]
    routes = []
    if case == "foreign-name":
        networks[0]["Name"] = "old-service-network"
    elif case == "foreign-owner":
        networks[0]["Labels"] = {"owner": "run-old"}
    elif case == "route":
        routes = [{"dst": "172.29.12.0/24", "dev": "ens192"}]
    elif case == "foreign-device-route":
        routes = [{"dst": "172.29.11.0/24", "dev": "ens192", "protocol": "kernel", "scope": "link"}]
    elif case == "static-owned-route":
        routes = [{"dst": "172.29.11.10", "dev": "br-aaaaaaaaaaaa", "protocol": "static", "scope": "link"}]
    elif case == "gateway-owned-route":
        routes = [{"dst": "172.29.11.0/24", "dev": "br-aaaaaaaaaaaa", "protocol": "kernel", "scope": "link",
                   "gateway": "172.29.11.254"}]
    elif case == "specific-owned-route":
        routes = [{"dst": "172.29.11.0/25", "dev": "br-aaaaaaaaaaaa", "protocol": "kernel", "scope": "link"}]
    elif case == "unidentified-bridge-route":
        del networks[0]["Id"]
        routes = [{"dst": "172.29.11.0/24", "dev": "br-aaaaaaaaaaaa", "protocol": "kernel", "scope": "link"}]
    elif case == "empty-owned-ipam":
        networks[0]["IPAM"] = {"Config": []}
    elif case == "null-owned-ipam":
        networks[0]["IPAM"] = {"Config": None}
    elif case == "ipv6-owned-ipam":
        networks[0]["IPAM"] = {"Config": [{"Subnet": "fd00::/64"}]}
    else:
        networks[0]["IPAM"] = {"Config": [{"Subnet": "172.29.10.0/24"}]}
    with pytest.raises(ValueError, match="installation_network"):
        require_available_network_plan(resources, run_ref="run-beta", owner_label="owner",
                                       networks=networks, routes=routes)


@pytest.mark.parametrize("bridge_name", [None, "kb-data"])
def test_preflight_retains_owned_network_routes_and_ignores_disjoint_legacy_instances(bridge_name: str | None) -> None:
    """已核归属网络可以续用，但独立旧实例必须保持不变。"""
    resources = _resources()
    device = bridge_name or "br-aaaaaaaaaaaa"
    networks: list[dict[str, object]] = [
        {"Name": resources.data_network, "Labels": {"owner": "run-beta"},
         "Id": "a" * 64, "Driver": "bridge",
         "Options": {} if bridge_name is None else {"com.docker.network.bridge.name": bridge_name},
         "IPAM": {"Config": [{"Subnet": "172.29.11.0/24"}]}},
        {"Name": "legacy", "Labels": {"owner": "run-old"},
         "IPAM": {"Config": [{"Subnet": "172.30.1.0/24"}]}},
        {"Name": "ipv6", "Labels": {}, "IPAM": {"Config": [{"Subnet": "fd00::/64"}]}},
        {"Name": "host", "Labels": None, "IPAM": {"Config": None}},
        {"Name": "none", "Labels": None, "IPAM": {"Config": None}},
    ]
    require_available_network_plan(
        resources, run_ref="run-beta", owner_label="owner", networks=networks,
        routes=[
            {"dst": "default"},
            {"dst": "172.29.11.0/24", "dev": device, "protocol": "kernel", "scope": "link"},
            {"type": "local", "dst": "172.29.11.1", "dev": device, "protocol": "kernel", "scope": "host",
             "table": "local"},
            {"type": "broadcast", "dst": "172.29.11.255", "dev": device, "protocol": "kernel", "scope": "link",
             "table": "local"},
            {"dst": "172.30.1.0/24"},
        ],
    )


def test_network_preflight_uses_registered_host_commands(monkeypatch: pytest.MonkeyPatch) -> None:
    """真实安装调用边界允许精确只读路由查询，不因命令未登记在部署时才失败。"""
    import subprocess

    from agent_contracts.deployment.runtime_layout import HOST_DOCKER_EXECUTABLE_PATH, HOST_IP_EXECUTABLE_PATH
    from deploy.knowledge_base.install_linux import LinuxKnowledgeInstaller

    seen = []

    def run(arguments: Sequence[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        """拦截精确宿主只读命令，避免测试接触真实 Docker 或网络。"""
        seen.append(tuple(arguments))
        assert kwargs["check"] is False
        output = "[]" if arguments[0] == str(HOST_IP_EXECUTABLE_PATH) else ""
        return subprocess.CompletedProcess(arguments, 0, output, "")

    monkeypatch.setattr("deploy.knowledge_base.install_linux.subprocess.run", run)
    installer = object.__new__(LinuxKnowledgeInstaller)
    installer.resources = _resources()
    installer.inputs = knowledge_installation_input(Path("/test-knowledge"), resources=installer.resources)
    installer.require_network_plan_available()
    assert seen == [
        (str(HOST_DOCKER_EXECUTABLE_PATH), "network", "ls", "--quiet"),
        (str(HOST_IP_EXECUTABLE_PATH), "-4", "-j", "route", "show", "table", "all"),
    ]
