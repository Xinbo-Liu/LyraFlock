"""把现有中继的访问限制与实例登记的真实推理端点合成为可热加载的 Caddy JSON。"""

import hashlib
import ipaddress
import re
from copy import deepcopy
from pathlib import Path, PurePosixPath

from agent_contracts.deployment.instance_spec import (
    ConfigurationInputError,
    ConfigurationObject,
    decode_configuration_object,
    fields,
    identifier,
    image_digest,
    path_ref,
)
from agent_contracts.foundation.strict_json import loads_strict_json
from deploy.control_plane.contracts import CommandRunner

RELAY_CONFIG_PATH = PurePosixPath("/etc/lyraflock/relay.json")
RELAY_ADMIN_ADDRESS = "127.0.0.1:2019"


def running_relay_matches(runner: CommandRunner, project: str, service: str, expected: ConfigurationObject) -> bool:
    """从已登记中继自己的回环管理口读取 Caddy 当前生效的配置。"""
    from agent_contracts.deployment.runtime_layout import HOST_DOCKER_EXECUTABLE_PATH
    docker = HOST_DOCKER_EXECUTABLE_PATH.name
    selected = runner.run((docker, "ps", "-q", "--no-trunc", "--filter", "label=com.docker.compose.project=" + project,
                           "--filter", "label=com.docker.compose.service=" + service)).stdout.strip()
    if not re.fullmatch("[0-9a-f]{64}", selected):
        return False
    result = runner.run(
        (docker, "exec", selected, "wget", "-qO-", "-T", "5", "http://" + RELAY_ADMIN_ADDRESS + "/config/")
    )
    return loads_strict_json(result.stdout) == expected


def validate_relay(relay: ConfigurationObject, services: ConfigurationObject) -> None:
    fields(relay, "service template_file template_sha256 routes", "models.json.relay")
    identifier(relay["service"], "models.json.relay.service")
    path_ref(relay["template_file"], "models.json.relay.template_file")
    image_digest(relay["template_sha256"], "models.json.relay.template_sha256")
    routes = relay["routes"]
    if not isinstance(routes, dict) or not routes or set(routes) - services.keys():
        raise ConfigurationInputError("models.json.relay.routes:未知服务")
    paths = set()
    for name, route in routes.items():
        fields(route, "paths dial prefix" if "prefix" in route else "paths dial", "models.json.relay.routes." + name)
        prefix = route.get("prefix", "")
        if not isinstance(prefix, str) or not re.fullmatch(r"(?:/[A-Za-z0-9_-]+)*", prefix):
            raise ConfigurationInputError("models.json.relay:服务路径前缀无效")
        dial = route["dial"]
        if not isinstance(dial, str):
            raise ConfigurationInputError("models.json.relay:端点无效")
        if not re.fullmatch(r"unix//run/model-transport/[a-zA-Z0-9_.-]+\.sock", dial):
            address, _, port = dial.rpartition(":")
            try:
                ip = ipaddress.ip_address(address.strip("[]"))
                if (
                    not ip.is_private
                    or ip.is_unspecified
                    or ip.is_multicast
                    or not port.isdecimal()
                    or not 1 <= int(port) <= 65535
                ):
                    raise ValueError
            except ValueError:
                raise ConfigurationInputError("models.json.relay:需要受控套接字或私网 IP 和端口") from None
        if not isinstance(route["paths"], list) or not route["paths"]:
            raise ConfigurationInputError("models.json.relay:缺少协议路径")
        for path in route["paths"]:
            if (
                not isinstance(path, str)
                or not re.fullmatch(r"/[A-Za-z0-9_./-]+", path)
                or ".." in path
                or prefix + path in paths
            ):
                raise ConfigurationInputError("models.json.relay:路径无效或归属重复")
            paths.add(prefix + path)


def render_relay(relay: ConfigurationObject) -> ConfigurationObject:
    """验证模板来源及路由覆盖范围，按实例配置写入每条反向代理的真实目标。"""
    path = Path(relay["template_file"])
    if not path.is_file() or path.resolve() != path or path.stat().st_size > 512 * 1024:
        raise ConfigurationInputError("models.json.relay.template_file:模板不可读")
    raw = path.read_bytes()
    if "sha256:" + hashlib.sha256(raw).hexdigest() != relay["template_sha256"]:
        raise ConfigurationInputError("models.json.relay.template_sha256:模板摘要变化")
    doc = decode_configuration_object(raw.decode())
    # 管理端点仅在中继自己的网络命名空间内监听。不可变配置与热重载共用同一内容。
    doc["admin"] = {"listen": RELAY_ADMIN_ADDRESS, "config": {"persist": False}}
    routes = relay["routes"]
    declared = {(name, path) for name, spec in routes.items() for path in spec["paths"]}
    consumed: set[tuple[str, str]] = set()
    for server in doc["apps"]["http"]["servers"].values():
        rendered = []
        for route in server["routes"]:
            proxies = [h for h in route["handle"] if h["handler"] == "reverse_proxy"]
            if not proxies:
                if any(h["handler"] != "static_response" for h in route["handle"]):
                    raise ConfigurationInputError("中继模板含无法验证的处理器")
                rendered.append(route)
                continue
            if (len(proxies) != 1 or len(route.get("match", [])) != 1
                    or any(h["handler"] not in ("request_body", "reverse_proxy") for h in route["handle"])):
                raise ConfigurationInputError("中继模板不能确定单一反代和访问范围")
            matcher = route["match"][0]
            paths = matcher.get("path", [])
            if not paths or set(paths) - {p for _, p in declared}:
                raise ConfigurationInputError("模型目录缺少中继路径归属")
            owners = dict.fromkeys(name for path in paths for name, spec in routes.items() if path in spec["paths"])
            for name in owners:
                spec = routes[name]
                subset = [p for p in matcher["path"] if p in spec["paths"]]
                copy = deepcopy(route)
                copy["match"][0]["path"] = [spec.get("prefix", "") + p for p in subset]
                consumed.update((name, p) for p in subset)
                proxy = next(h for h in copy["handle"] if h["handler"] == "reverse_proxy")
                proxy["upstreams"] = [{"dial": spec["dial"]}]
                rendered.append(copy)
        server["routes"] = rendered
    if consumed != declared:
        raise ConfigurationInputError("模型目录声明了中继未开放的路径")
    return doc
