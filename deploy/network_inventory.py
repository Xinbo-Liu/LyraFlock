"""从 Docker inspect 与 iproute2 清单识别桥接设备及其内核本地路由。"""

from __future__ import annotations

import ipaddress
import re
from collections.abc import Mapping


def ipv4_route_inventory(output: str) -> list[dict[str, str]]:
    """投影 ip -o -4 route show table all 的路由类型、目的和桥接归属。"""
    records: list[dict[str, str]] = []
    for line in output.splitlines():
        fields = line.split()
        if not fields:
            continue
        record: dict[str, str] = {}
        if fields[0] in {"local", "broadcast", "multicast", "throw", "unreachable", "prohibit", "blackhole",
                         "anycast", "unicast", "nat"}:
            record["type"] = fields.pop(0)
        if not fields:
            raise ValueError("route_destination_missing")
        destination = fields[0]
        if destination != "default":
            ipaddress.IPv4Network(destination, strict=False)
        record["dst"] = destination
        for token, key in (("dev", "dev"), ("proto", "protocol"), ("scope", "scope"), ("via", "gateway")):
            if token in fields:
                offset = fields.index(token) + 1
                if offset >= len(fields):
                    raise ValueError("route_attribute_missing")
                record[key] = fields[offset]
        records.append(record)
    return records


def docker_bridge_device(network: Mapping[str, object]) -> str | None:
    """返回 inspect 记录对应的 Linux bridge 接口名；无法确定时返回 None。"""
    options, identifier = network.get("Options"), network.get("Id")
    if network.get("Driver") != "bridge" or not isinstance(options, Mapping):
        return None
    bridge_name = options.get("com.docker.network.bridge.name", "")
    if not isinstance(bridge_name, str):
        return None
    if bridge_name:
        return bridge_name
    default_bridge = options.get("com.docker.network.bridge.default_bridge", "false")
    if (
        not isinstance(default_bridge, str) or default_bridge.casefold() not in ("false", "f", "0")
        or not isinstance(identifier, str) or re.fullmatch(r"[0-9a-f]{64}", identifier) is None
    ):
        return None
    # Docker 自定义 bridge 未指定接口名时使用网络 ID 的前 12 位。
    return "br-" + identifier[:12]


def is_docker_bridge_route(
    route: Mapping[str, object], destination: ipaddress.IPv4Network, *, subnet: ipaddress.IPv4Network, device: str,
) -> bool:
    """只认可同桥接设备的内核直连网段、本地或广播主机路由。"""
    route_type = route.get("type", "unicast")
    return (
        route.get("dev") == device
        and route.get("protocol") == "kernel"
        and "gateway" not in route
        and route.get("scope") == ("host" if route_type == "local" else "link")
        and (
            (destination == subnet and route_type == "unicast")
            or (destination.prefixlen == 32 and destination.subnet_of(subnet) and route_type in ("local", "broadcast"))
        )
    )
