"""在知识安装产生副作用前核对 Docker 网络和宿主 IPv4 路由占用。"""

from __future__ import annotations

import ipaddress
from collections.abc import Mapping, Sequence

from agent_contracts.deployment.knowledge_instance import KnowledgeInstanceResourcesV1
from deploy.network_inventory import docker_bridge_device, is_docker_bridge_route


def require_available_network_plan(
    resources: KnowledgeInstanceResourcesV1, *, run_ref: str, owner_label: str,
    networks: Sequence[Mapping[str, object]], routes: Sequence[Mapping[str, object]],
) -> None:
    """只允许同一运行已持有的精确网段；别名、重叠及无法解释的清单均拒绝。

    只豁免同一桥接设备的内核直连、本地与广播路由；默认路由不视作网段占用。
    其他宿主路由即使没有 Docker 网络也阻止安装，避免覆盖物理 LAN 或另一服务。
    """
    plan = resources.network_plan
    proposed = {
        resources.data_network: ipaddress.IPv4Network(plan.data_subnet),
        resources.embedding_network: ipaddress.IPv4Network(plan.embedding_subnet),
        resources.application_network: ipaddress.IPv4Network(plan.application_subnet),
    }
    owned: list[tuple[ipaddress.IPv4Network, str]] = []
    for record in networks:
        name, labels, ipam = record.get("Name"), record.get("Labels") or {}, record.get("IPAM")
        if not isinstance(name, str) or not isinstance(labels, Mapping) or not isinstance(ipam, Mapping):
            raise ValueError("installation_network_inventory_invalid")
        configurations = ipam.get("Config")
        # Docker 的 host/none 等无地址池网络显式返回 null，不代表读取失败；本实例网络仍须有精确池。
        if configurations is None and "Config" in ipam and name not in proposed:
            configurations = []
        if not isinstance(configurations, list):
            raise ValueError("installation_network_inventory_invalid")
        same_instance = name in proposed and labels.get(owner_label) == run_ref
        if name in proposed and not same_instance:
            raise ValueError("installation_network_owner_conflict:" + name)
        if same_instance and len(configurations) != 1:
            raise ValueError("installation_network_plan_changed:" + name)
        for entry in configurations:
            if not isinstance(entry, Mapping) or not isinstance(entry.get("Subnet"), str):
                raise ValueError("installation_network_inventory_invalid")
            subnet = ipaddress.ip_network(entry["Subnet"], strict=True)
            if same_instance:
                if not isinstance(subnet, ipaddress.IPv4Network) or subnet != proposed[name]:
                    raise ValueError("installation_network_plan_changed:" + name)
                device = docker_bridge_device(record)
                if device is not None:
                    owned.append((subnet, device))
            elif isinstance(subnet, ipaddress.IPv4Network) and any(
                subnet.overlaps(value) for value in proposed.values()
            ):
                raise ValueError("installation_network_subnet_occupied:" + name)
    for route in routes:
        destination = route.get("dst")
        if destination == "default":
            continue
        if not isinstance(destination, str):
            raise ValueError("installation_route_inventory_invalid")
        subnet = ipaddress.ip_network(destination, strict=False)
        if not isinstance(subnet, ipaddress.IPv4Network):
            raise ValueError("installation_route_inventory_invalid")
        if any(
            is_docker_bridge_route(route, subnet, subnet=value, device=device)
            for value, device in owned
        ):
            continue
        if any(subnet.overlaps(value) for value in proposed.values()):
            raise ValueError("installation_network_host_route_occupied")
