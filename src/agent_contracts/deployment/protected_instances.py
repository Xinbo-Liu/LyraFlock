"""定义安装前的同机实例保护清单及纯资源冲突判断，不读取宿主或执行旧版本代码。"""

from __future__ import annotations

import ipaddress
import re
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from pathlib import PurePosixPath
from typing import Final

from agent_contracts.deployment.configuration import parse_deployment_command_name, parse_deployment_network_cidr

PROTECTED_INSTANCES_SCHEMA: Final[str] = "lyraflockProtectedInstances/v1"


@dataclass(frozen=True, slots=True)
class ProtectedInstance:
    """保存一个仍须保留的实例所独占的路径、命令、监听端口和网络。"""

    instance_ref: str
    roots: tuple[PurePosixPath, ...]
    command_names: tuple[str, ...]
    ports: tuple[int, ...]
    networks: tuple[ipaddress.IPv4Network, ...]


def parse_protected_instances(document: object) -> tuple[ProtectedInstance, ...]:
    """解析闭合保护清单；空集合须由操作者显式声明，未知字段和重复身份均拒绝。"""

    if (not isinstance(document, Mapping) or set(document) != {"schema", "instances"}
            or document["schema"] != PROTECTED_INSTANCES_SCHEMA
            or not isinstance(document["instances"], list) or len(document["instances"]) > 64):
        raise ValueError("protected_instances_document_invalid")
    result = []
    references: set[str] = set()
    for value in document["instances"]:
        if not isinstance(value, Mapping) or set(value) != set(ProtectedInstance.__dataclass_fields__):
            raise ValueError("protected_instance_fields_invalid")
        reference = value["instance_ref"]
        if (not isinstance(reference, str) or re.fullmatch(r"[a-z0-9][a-z0-9._-]{0,63}", reference) is None
                or reference in references):
            raise ValueError("protected_instance_reference_invalid")
        references.add(reference)
        for name in ("roots", "command_names", "ports", "networks"):
            values = value[name]
            if (not isinstance(values, list) or len(values) > 256
                    or any(type(item) is not (int if name == "ports" else str) for item in values)
                    or len(set(values)) != len(values)):
                raise ValueError("protected_instance_resource_list_invalid")
        roots = tuple(PurePosixPath(item) for item in value["roots"])
        if any(not path.is_absolute() or str(path) != original or path == PurePosixPath("/")
               or original.startswith("//") or ".." in path.parts or "\\" in original
               or any(ord(char) < 32 for char in original)
               for path, original in zip(roots, value["roots"], strict=True)):
            raise ValueError("protected_instance_root_invalid")
        commands = tuple(parse_deployment_command_name(item) for item in value["command_names"])
        ports = tuple(value["ports"])
        if any(not 1 <= port <= 65535 for port in ports):
            raise ValueError("protected_instance_port_invalid")
        networks = tuple(ipaddress.IPv4Network(parse_deployment_network_cidr(item)) for item in value["networks"])
        result.append(ProtectedInstance(reference, roots, commands, ports, networks))
    return tuple(result)


def require_resources_unprotected(
    protected: Iterable[ProtectedInstance], *, roots: Iterable[str] = (), command_names: Iterable[str] = (),
    ports: Iterable[int] = (), networks: Iterable[str] = (),
) -> None:
    """拒绝与任何受保护实例相等或包含的可写根、命令、端口及重叠网段。

    参数:
        protected（Iterable[ProtectedInstance]）表示已解析的保护声明。
        roots（Iterable[str]）表示本次安装拥有的可写目录，不含明确共享的只读模型与离线资产。
        command_names（Iterable[str]）表示本次拟发布的宿主命令名称。
        ports（Iterable[int]）表示本次拟发布的宿主端口。
        networks（Iterable[str]）表示本次拟创建或独占使用的网络。
    """

    candidate_roots = tuple(PurePosixPath(value) for value in roots)
    candidate_commands, candidate_ports = frozenset(command_names), frozenset(ports)
    candidate_networks = tuple(ipaddress.IPv4Network(value, strict=True) for value in networks)
    for instance in protected:
        if any(left.is_relative_to(right) or right.is_relative_to(left)
               for left in candidate_roots for right in instance.roots):
            raise ValueError(f"protected_instance_root_conflict:{instance.instance_ref}")
        if candidate_commands.intersection(instance.command_names):
            raise ValueError(f"protected_instance_command_conflict:{instance.instance_ref}")
        if candidate_ports.intersection(instance.ports):
            raise ValueError(f"protected_instance_port_conflict:{instance.instance_ref}")
        if any(left.overlaps(right) for left in candidate_networks for right in instance.networks):
            raise ValueError(f"protected_instance_network_conflict:{instance.instance_ref}")


__all__ = ["PROTECTED_INSTANCES_SCHEMA", "ProtectedInstance", "parse_protected_instances",
           "require_resources_unprotected"]
