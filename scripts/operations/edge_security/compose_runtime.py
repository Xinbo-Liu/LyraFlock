"""核对冻结的 Compose 入口身份，并在宿主 MSS 保护下启动或停止公开容器。"""

from __future__ import annotations

import ipaddress
import json
import re
import stat
import sys
import time
from collections.abc import Sequence
from pathlib import Path
from typing import Any, Literal

from agent_contracts.deployment.docker_engine import DockerEngine
from scripts.operations.edge_security import engine_control, runtime

SCHEMA = "lyraflockComposeTransport/v2"
_ID = re.compile(r"[0-9a-f]{64}\Z")
_NAME = re.compile(r"[a-zA-Z0-9][a-zA-Z0-9_.-]{0,127}\Z")
_PROJECT = re.compile(r"[a-z0-9][a-z0-9_-]{0,62}\Z")
_UNIT = re.compile(r"[a-zA-Z0-9][a-zA-Z0-9_.-]{0,119}\.service\Z")
_COMPOSE_PROJECT = "com.docker.compose.project"
_COMPOSE_SERVICE = "com.docker.compose.service"


def _invalid() -> runtime.EdgeSecurityError:
    return runtime.EdgeSecurityError("Compose 入口保护登记或运行身份不符合合同")


def _object(value: object, fields: set[str] | None = None) -> dict[str, Any]:
    if not isinstance(value, dict) or not all(isinstance(key, str) for key in value):
        raise _invalid()
    if fields is not None and set(value) != fields:
        raise _invalid()
    return value


def _labels(value: object) -> dict[str, str]:
    labels = _object(value)
    if not labels or any(not isinstance(item, str) or not item or any(ord(ch) < 32 for ch in item)
                         for pair in labels.items() for item in pair):
        raise _invalid()
    return labels


def _matches(pattern: re.Pattern[str], value: object) -> bool:
    return isinstance(value, str) and pattern.fullmatch(value) is not None


def _port(value: object) -> bool:
    return isinstance(value, str) and value.isascii() and value.isdecimal() and 1 <= int(value) <= 65535


def validate_binding(document: object) -> dict[str, Any]:
    """只读核验冻结的网桥、公开服务与控制 PATH，不查询宿主或补填默认值。"""
    binding = _object(document, {"schema", "docker_engine", "control_path", "networks", "services"})
    if binding["schema"] != SCHEMA:
        raise _invalid()
    DockerEngine.parse(binding["docker_engine"])
    paths = binding["control_path"]
    if (not isinstance(paths, list)
            or any(not isinstance(item, str) or Path(item).as_posix() != item for item in paths)):
        raise _invalid()
    runtime.host_control_environment(tuple(Path(item) for item in paths))
    networks, services = _object(binding["networks"]), _object(binding["services"])
    if not networks or not services:
        raise _invalid()
    for name, value in networks.items():
        network = _object(value, {"id", "subnet", "labels"})
        if not _matches(_NAME, name) or not _matches(_ID, network["id"]):
            raise _invalid()
        if not isinstance(network["subnet"], str):
            raise _invalid()
        try:
            subnet = ipaddress.IPv4Network(network["subnet"], strict=True)
        except ValueError as error:
            raise _invalid() from error
        if str(subnet) != network["subnet"]:
            raise _invalid()
        _labels(network["labels"])
    containers, owners, referenced = set(), set(), set()
    for unit, value in services.items():
        service = _object(value, {"project", "service", "container_id", "image_id", "labels", "networks", "ports"})
        if (not _matches(_UNIT, unit) or not _matches(_PROJECT, service["project"])
                or not _matches(_NAME, service["service"]) or not _matches(_ID, service["container_id"])
                or not isinstance(service["image_id"], str) or not service["image_id"].startswith("sha256:")
                or not _matches(_ID, service["image_id"][7:])):
            raise _invalid()
        owner = (service["project"], service["service"])
        if service["container_id"] in containers or owner in owners:
            raise _invalid()
        containers.add(service["container_id"])
        owners.add(owner)
        labels = _labels(service["labels"])
        if (labels.get(_COMPOSE_PROJECT), labels.get(_COMPOSE_SERVICE)) != owner:
            raise _invalid()
        attached = service["networks"]
        if (not isinstance(attached, list) or not attached or any(not _matches(_NAME, name) for name in attached)
                or len(attached) != len(set(attached)) or not set(attached).intersection(networks)):
            raise _invalid()
        referenced.update(attached)
        ports = _object(service["ports"])
        if not ports:
            raise _invalid()
        for target, values in ports.items():
            if not target.endswith("/tcp") or not _port(target[:-4]) or not isinstance(values, list) or not values:
                raise _invalid()
            for entry in values:
                port = _object(entry, {"HostIp", "HostPort"})
                if not isinstance(port["HostIp"], str) or not _port(port["HostPort"]):
                    raise _invalid()
                try:
                    if port["HostIp"] and str(ipaddress.IPv4Address(port["HostIp"])) != port["HostIp"]:
                        raise _invalid()
                except ValueError as error:
                    raise _invalid() from error
    if set(networks) - referenced:
        raise _invalid()
    return binding


def load_binding(path: Path) -> dict[str, Any]:
    """读取 root 独占父链中的单链接登记文件，拒绝可写、换绑和重复 JSON 字段。"""
    runtime.validate_root_controlled_directory(path.parent)
    before = path.stat(follow_symlinks=False)
    if not stat.S_ISREG(before.st_mode) or before.st_uid != 0 or before.st_mode & 0o022:
        raise _invalid()
    document = runtime._read_json(path, label="Compose 入口保护登记")
    if not runtime._same_file_identity(before, path.stat(follow_symlinks=False)):
        raise _invalid()
    return validate_binding(document)


def _control_path(binding: dict[str, Any]) -> tuple[Path, ...]:
    return tuple(Path(item) for item in binding["control_path"])


def _query(binding: dict[str, Any], arguments: Sequence[str], *, deadline: float | None = None) -> str:
    if arguments[0] == "docker":
        arguments = engine_control.docker_command(DockerEngine.parse(binding["docker_engine"]), arguments[1:])
    if deadline is None:
        return runtime._run(arguments, control_path=_control_path(binding)).stdout
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise runtime.EdgeSecurityError("公开容器未在启动窗口内就绪")
    return runtime._run(arguments, control_path=_control_path(binding), timeout_seconds=remaining).stdout


def _inspect(
    binding: dict[str, Any], kind: str, identifier: str, *, deadline: float | None = None,
) -> dict[str, Any]:
    raw = _query(binding, ("docker", kind, "inspect", identifier), deadline=deadline)
    try:
        rows = json.loads(raw, object_pairs_hook=runtime._unique_object)
    except ValueError as error:
        raise _invalid() from error
    if not isinstance(rows, list) or len(rows) != 1:
        raise _invalid()
    return _object(rows[0])


def _same_labels(expected: dict[str, str], observed: object) -> bool:
    return isinstance(observed, dict) and all(observed.get(key) == value for key, value in expected.items())


def verify_networks(binding: dict[str, Any]) -> dict[str, dict[str, Any]]:
    """逐一确认实际网桥仍具有登记的完整 ID、归属及唯一 IPv4 子网。"""
    observed = {}
    for name, expected in binding["networks"].items():
        actual = _inspect(binding, "network", expected["id"])
        ipam = _object(actual.get("IPAM"))
        config = ipam.get("Config")
        if (actual.get("Id") != expected["id"] or actual.get("Name") != name or actual.get("Driver") != "bridge"
                or actual.get("Internal") is not False or actual.get("EnableIPv6") is not False
                or not _same_labels(expected["labels"], actual.get("Labels"))
                or not isinstance(config, list) or len(config) != 1
                or _object(config[0]).get("Subnet") != expected["subnet"]):
            raise _invalid()
        observed[name] = actual
    return observed


def _service(binding: dict[str, Any], unit: str) -> dict[str, Any]:
    if unit not in binding["services"]:
        raise _invalid()
    value: dict[str, Any] = binding["services"][unit]
    return value


def _container_ids(binding: dict[str, Any], *filters: str, deadline: float | None = None) -> list[str]:
    arguments = ["docker", "ps", "--all", "--quiet", "--no-trunc"]
    for value in filters:
        arguments.extend(("--filter", value))
    identifiers = _query(binding, arguments, deadline=deadline).split()
    if any(not _matches(_ID, value) for value in identifiers):
        raise _invalid()
    return identifiers


def verify_service(
    binding: dict[str, Any], unit_name: str, *, allow_absent: bool = False, deadline: float | None = None,
) -> dict[str, Any] | None:
    """核对唯一公开服务；只有标签查询和完整 ID 查询均为空时才认定容器已不存在。"""
    expected = _service(binding, unit_name)
    ids = _container_ids(binding, "label=" + _COMPOSE_PROJECT + "=" + expected["project"],
                         "label=" + _COMPOSE_SERVICE + "=" + expected["service"], deadline=deadline)
    if not ids and allow_absent:
        if _container_ids(binding, "id=" + expected["container_id"], deadline=deadline):
            raise _invalid()
        return None
    if ids != [expected["container_id"]]:
        raise _invalid()
    actual = _inspect(binding, "container", expected["container_id"], deadline=deadline)
    host, config = _object(actual.get("HostConfig")), _object(actual.get("Config"))
    state, network = _object(actual.get("State")), _object(actual.get("NetworkSettings"))
    attached = _object(network.get("Networks"))
    if (actual.get("Id") != expected["container_id"] or actual.get("Image") != expected["image_id"]
            or not _same_labels(expected["labels"], config.get("Labels"))
            or _object(host.get("RestartPolicy")).get("Name") != "no"
            or host.get("PortBindings") != expected["ports"] or set(attached) != set(expected["networks"])
            or any(type(state.get(key)) is not bool for key in ("Running", "Paused", "Restarting"))):
        raise _invalid()
    for name in set(attached).intersection(binding["networks"]):
        identifier = _object(attached[name]).get("NetworkID")
        # Docker 尚未首次启动的容器可以只有网络声明；运行中的附件必须闭合到完整网桥 ID。
        if identifier != binding["networks"][name]["id"] and (state["Running"] or identifier != ""):
            raise _invalid()
    return actual


def configure(
    binding: dict[str, Any], action: Literal["apply", "check", "remove"], *, retired: bool = False,
) -> None:
    """核验归属后操作子网；安装器证明旧入口退休后可按网桥的全部实际消费者回收规则。

    retired 只供持有退休登记的安装器删除旧绑定使用，不暴露给 CLI。默认删除仍要求原服务身份闭合；
    已退休绑定允许 Compose 更换容器 ID，但网桥归属及每个实际消费者的停止状态仍须逐个核实。
    """
    if action not in {"apply", "check", "remove"} or type(retired) is not bool or retired and action != "remove":
        raise _invalid()
    if action == "remove" and not retired:
        for unit in binding["services"]:
            actual = verify_service(binding, unit, allow_absent=True)
            if actual is not None and any(actual["State"][key] for key in ("Running", "Paused", "Restarting")):
                raise runtime.EdgeSecurityError("公开容器尚未停止，保留 MSS 保护")
    observed = verify_networks(binding)
    if action == "remove":
        registered = {service["container_id"] for service in binding["services"].values()}
        for network in observed.values():
            for identifier in _object(network.get("Containers")):
                if not _matches(_ID, identifier):
                    raise _invalid()
                if retired or identifier not in registered:
                    actual = _inspect(binding, "container", identifier)
                    if actual.get("Id") != identifier or type(_object(actual.get("State")).get("Running")) is not bool:
                        raise _invalid()
                    if actual["State"]["Running"]:
                        raise runtime.EdgeSecurityError("网桥仍有运行容器，保留 MSS 保护")
    for subnet in sorted({value["subnet"] for value in binding["networks"].values()}):
        runtime.configure_mss_clamp(ipaddress.IPv4Network(subnet), control_path=_control_path(binding), action=action)


def run_service(binding: dict[str, Any], unit_name: str) -> None:
    """复核 MSS 后以前台 attach 承接 Compose 已启动的入口，或启动停止的已登记容器。"""
    configure(binding, "check")
    actual = verify_service(binding, unit_name)
    if actual is None:
        raise _invalid()
    if actual["State"]["Paused"] or actual["State"]["Restarting"]:
        raise runtime.EdgeSecurityError("公开容器正在暂停或重启，不能接管运行")
    arguments = ("docker", "attach", actual["Id"]) if actual["State"]["Running"] else (
        "docker", "start", "--attach", actual["Id"]
    )
    _query(binding, arguments)


def stop_service(binding: dict[str, Any], unit_name: str) -> None:
    """只停止已核的完整容器 ID；缺席保持幂等，保护漂移不会阻止收回入口。"""
    actual = verify_service(binding, unit_name, allow_absent=True)
    if actual is not None and any(actual["State"][key] for key in ("Running", "Paused", "Restarting")):
        _query(binding, ("docker", "stop", "--timeout", "15", actual["Id"]))
        stopped = verify_service(binding, unit_name, allow_absent=True)
        if stopped is not None and any(stopped["State"][key] for key in ("Running", "Paused", "Restarting")):
            raise runtime.EdgeSecurityError("公开容器停止后仍在运行，保留 MSS 保护")


def wait_service(binding: dict[str, Any], unit_name: str) -> None:
    """在同一三十秒预算内等待已登记容器运行且健康；身份漂移或 unhealthy 立即失败。"""
    deadline = time.monotonic() + 30.0
    while True:
        actual = verify_service(binding, unit_name, deadline=deadline)
        if actual is None:
            raise _invalid()
        if time.monotonic() > deadline:
            raise runtime.EdgeSecurityError("公开容器未在启动窗口内就绪")
        state = actual["State"]
        if state["Paused"] or state["Restarting"]:
            raise runtime.EdgeSecurityError("公开容器正在暂停或重启，尚未就绪")
        health = _object(state["Health"]).get("Status") if "Health" in state else None
        if "Health" in state and (not isinstance(health, str) or health not in {"starting", "healthy"}):
            raise runtime.EdgeSecurityError("公开容器健康检查失败")
        if state["Running"] and health in {None, "healthy"}:
            return
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise runtime.EdgeSecurityError("公开容器未在启动窗口内就绪")
        time.sleep(min(1.0, remaining))


def main(argv: Sequence[str] | None = None) -> int:
    """运行冻结登记的保护与容器命令；错误只输出稳定摘要，不回显原始配置。"""
    parser = runtime._RuntimeArgumentParser(description="管理 Compose 公开入口的 MSS 与生命周期", allow_abbrev=False)
    parser.add_argument("--binding", type=Path, required=True)
    parser.add_argument("command", choices=("apply", "check", "remove", "run", "stop", "wait"))
    parser.add_argument("--unit")
    arguments = parser.parse_args(argv)
    try:
        binding = load_binding(arguments.binding)
        engine_control.verify_engine(DockerEngine.parse(binding["docker_engine"]),
            lambda args: runtime._run(args, control_path=_control_path(binding)).stdout)
        if arguments.command in {"run", "stop", "wait"}:
            if not isinstance(arguments.unit, str):
                raise _invalid()
            {"run": run_service, "stop": stop_service, "wait": wait_service}[arguments.command](binding, arguments.unit)
        elif arguments.unit is not None:
            raise _invalid()
        else:
            configure(binding, arguments.command)
    except (runtime.EdgeSecurityError, OSError, ValueError):
        print("[失败] Compose 入口身份或 MSS 保护未通过核验", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
