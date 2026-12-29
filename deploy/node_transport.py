"""将已登记 Compose 的公开容器交给实例 systemd，并按所属网桥管理路径 MSS。"""

from __future__ import annotations

import hashlib
import io
import ipaddress
import json
import os
import re
import sys
import zipfile
from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from agent_contracts.deployment import docker_engine
from agent_contracts.deployment.docker_engine import DockerEngine
from agent_contracts.deployment.runtime_layout import (
    COMPOSE_TRANSPORT_STATE_ROOT_PATH,
    HOST_CONTROL_SECURE_PATH_V1,
    ISOLATED_KNOWLEDGE_RUN_LABEL,
    SYSTEMD_UNIT_ROOT_PATH,
)
from deploy.bounded_subprocess import RegisteredPythonExecutable
from deploy.control_plane.contracts import CommandRunner
from host_filesystem.durability import fsync_directory
from host_filesystem.managed_file import replace_file
from host_filesystem.trusted_posix_path import read_trusted_root_regular_v1
from scripts.operations.edge_security import compose_runtime, engine_control, runtime

_PROJECT_LABEL = "com.docker.compose.project"
_SERVICE_LABEL = "com.docker.compose.service"
_HEADER = "# lyraflock-compose-transport "
_ID = re.compile(r"[0-9a-f]{64}\Z")
_IMAGE = re.compile(r"sha256:[0-9a-f]{64}\Z")


def inspect_docker_object(runner: CommandRunner, kind: str, identifier: str) -> dict[str, Any]:
    """读取唯一 Docker 对象；容器的身份与状态结构须完整，可用性由调用方判断。"""
    objects = json.loads(runner.run(("docker", kind, "inspect", identifier)).stdout)
    if not isinstance(objects, list) or len(objects) != 1 or not isinstance(objects[0], dict):
        raise ValueError("node_transport_docker_identity_invalid")
    actual = objects[0]
    if kind == "container":
        state, image = actual.get("State"), actual.get("Image")
        if actual.get("Id") != identifier or not isinstance(image, str) or not _IMAGE.fullmatch(image):
            raise ValueError("node_transport_docker_identity_invalid")
        if (not isinstance(state, dict)
                or any(type(state.get(key)) is not bool for key in ("Running", "Paused", "Restarting"))
                or "Health" in state and (not isinstance(state["Health"], dict)
                    or not isinstance(state["Health"].get("Status"), str))):
            raise ValueError("node_transport_container_state_invalid")
    return actual


def inspect_compose_service(
    runner: CommandRunner, project: str, service: str, *, labels: Mapping[str, str],
) -> dict[str, Any] | None:
    """按项目和服务定位完整 CID，再从同一对象核对实例归属。"""
    ids = runner.run(("docker", "ps", "--all", "--quiet", "--no-trunc",
        "--filter", "label=" + _PROJECT_LABEL + "=" + project,
        "--filter", "label=" + _SERVICE_LABEL + "=" + service)).stdout.split()
    if not ids:
        return None
    if len(ids) != 1 or not _ID.fullmatch(ids[0]):
        raise ValueError("node_transport_container_ambiguous")
    actual = inspect_docker_object(runner, "container", ids[0])
    expected = {_PROJECT_LABEL: project, _SERVICE_LABEL: service, **labels}
    config = actual.get("Config")
    observed = config.get("Labels") if isinstance(config, dict) else None
    if not isinstance(observed, dict) or any(observed.get(key) != value for key, value in expected.items()):
        raise ValueError("node_transport_container_owner_conflict")
    return actual


def container_ready(actual: Mapping[str, Any]) -> bool:
    """只有运行、未暂停或重启且健康的已核容器可以服务请求。"""
    state = actual["State"]
    return bool(state["Running"] and not state["Paused"] and not state["Restarting"]
                and state.get("Health", {}).get("Status", "none") in {"none", "healthy"})


def _json(value: object) -> bytes:
    return (json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":")) + "\n").encode()


def _key(value: object) -> str:
    return hashlib.sha256(_json(value)).hexdigest()[:24]


def _directory(path: Path) -> None:
    runtime.validate_root_controlled_directory(path.parent)
    path.mkdir(mode=0o700, exist_ok=True)
    runtime.validate_root_controlled_directory(path)
    fsync_directory(path.parent)


def _argument(path: Path) -> str:
    text = str(path)
    if not path.is_absolute() or any(ch in text for ch in '\n\r\x00%$"\\'):
        raise ValueError("node_transport_path_invalid")
    return '"' + text + '"'


def _runtime_archive() -> bytes:
    """冻结入口代码与引擎声明解析器，开机时仅依赖标准库。"""
    stream = io.BytesIO()
    members = {
        "__main__.py": b"from scripts.operations.edge_security.compose_runtime import main\nraise SystemExit(main())\n",
        "agent_contracts/__init__.py": b"",
        "agent_contracts/deployment/__init__.py": b"",
        "agent_contracts/deployment/docker_engine.py": Path(docker_engine.__file__).read_bytes(),
        "scripts/__init__.py": b"",
        "scripts/operations/__init__.py": b"",
        "scripts/operations/edge_security/__init__.py": b"",
        "scripts/operations/edge_security/_docker_socket_peer.py":
            Path(engine_control.__file__).with_name("_docker_socket_peer.py").read_bytes(),
        "scripts/operations/edge_security/engine_control.py": Path(engine_control.__file__).read_bytes(),
        "scripts/operations/edge_security/runtime.py": Path(runtime.__file__).read_bytes(),
        "scripts/operations/edge_security/compose_runtime.py": Path(compose_runtime.__file__).read_bytes(),
    }
    with zipfile.ZipFile(stream, "w", compression=zipfile.ZIP_DEFLATED) as archive:
        for name, raw in sorted(members.items()):
            archive.writestr(zipfile.ZipInfo(name), raw)
    return stream.getvalue()


def _unit_bytes(binding: Path, python: Path, group: str, services: Sequence[str], daemon: str) -> dict[str, bytes]:
    """从不可变运行材料渲染启动关系；停止普通单元不撤销网络保护。"""
    header = _HEADER + json.dumps({"binding": str(binding), "python": str(python)}, sort_keys=True) + "\n"
    command = f"{_argument(python)} -IBS {_argument(binding.with_name('runtime.pyz'))} --binding {_argument(binding)}"
    common = (f"Requires={daemon}\nBindsTo={daemon}\n"
              f"After={daemon} network-online.target\nPartOf={daemon}\n")
    output = {group: (header + "[Unit]\nDescription=Compose path MTU protection\n" + common
        + "\n[Service]\nType=oneshot\nRemainAfterExit=yes\n"
        + f"ExecStart={command} apply\nExecStartPost={command} check\nTimeoutStartSec=60\n"
        + f"\n[Install]\nWantedBy={daemon}\n").encode()}
    for unit in services:
        output[unit] = (header + "[Unit]\nDescription=Protected Compose public entry\n" + common
            + f"Requires={group}\nBindsTo={group}\nAfter={group}\n"
            + "StartLimitIntervalSec=60\nStartLimitBurst=5\n\n[Service]\nType=exec\n"
            + f"ExecStart={command} run --unit {unit}\nExecStartPost={command} wait --unit {unit}\n"
            + f"ExecStop={command} stop --unit {unit}\n"
            + "Restart=always\nRestartSec=2\nTimeoutStartSec=60\nTimeoutStopSec=30\n"
            + f"\n[Install]\nWantedBy={daemon}\n").encode()
    return output


@dataclass(frozen=True)
class TransportProject:
    """保存已经核对来源摘要和实例归属的 Compose 输入。"""

    file: Path
    spec: dict[str, Any]
    images: Mapping[str, str]
    labels: Mapping[str, str]

    @property
    def name(self) -> str:
        return str(self.spec["name"])

    @property
    def public(self) -> tuple[str, ...]:
        return tuple(name for name, service in self.spec["services"].items() if service.get("ports"))

    def networks(self, service: str) -> dict[str, dict[str, Any]]:
        """解析服务实际引用的网络；未使用的顶层声明不拥有入口保护。"""
        result = {}
        for alias in self.spec["services"][service].get("networks", ["default"]):
            declared = self.spec.get("networks", {}).get(alias, {})
            name = declared.get("name")
            if not isinstance(name, str) or not name or name in result:
                raise ValueError("node_transport_network_name_required")
            result[name] = declared
        return result


def _ports(service: Mapping[str, Any]) -> dict[str, list[dict[str, str]]]:
    result: dict[str, list[dict[str, str]]] = {}
    for port in service["ports"]:
        if isinstance(port, str):
            match = re.fullmatch(r"(?:(?P<host_ip>[0-9.]+):)?(?P<published>[0-9]+):(?P<target>[0-9]+)(?:/tcp)?", port)
            if match is None:
                raise ValueError("node_transport_fixed_ipv4_mapping_required")
            port = match.groupdict(default="0.0.0.0")
        if not isinstance(port, dict) or port.get("protocol", "tcp") != "tcp":
            raise ValueError("node_transport_tcp_mapping_required")
        target, published = str(port.get("target", "")), str(port.get("published", ""))
        host = str(port.get("host_ip", "0.0.0.0"))
        if (not target.isdecimal() or not 0 < int(target) < 65536
                or not published.isdecimal() or not 0 < int(published) < 65536
                or str(ipaddress.IPv4Address(host)) != host):
            raise ValueError("node_transport_fixed_ipv4_mapping_required")
        result.setdefault(target + "/tcp", []).append({"HostIp": host, "HostPort": published})
    return result


class NodeTransport:
    """按节点统一拥有公开入口、受保护网段及 systemd 材料，发布与回滚使用同一实现。"""

    def __init__(self, identity: object, projects: Sequence[TransportProject],
                 runner: CommandRunner, *, engine: DockerEngine | None = None) -> None:
        self.all_projects = tuple(projects)
        self.projects = tuple(project for project in projects if project.public)
        self.runner = runner
        self.engine = engine
        self.group = "lyraflock-transport-" + _key(identity) + ".service"
        self.unit_root = Path(SYSTEMD_UNIT_ROOT_PATH)
        self.record = self.unit_root / (self.group.removesuffix(".service") + ".json")
        self.detached = False
        self.binding: dict[str, Any] | None = None
        self.binding_path: Path | None = None
        self.python = Path(sys.executable).resolve(strict=True)
        self.commands: dict[str, tuple[str, ...]] = {}
        self.previous = self._registered()
        self.enabled = bool(self.projects or self.previous)

    def _registered(self) -> tuple[Path, Path, dict[str, Any], dict[str, bytes]] | None:
        if not os.path.lexists(self.record):
            return None
        raw = read_trusted_root_regular_v1(self.record, mode=0o600, maximum_bytes=16384)
        metadata = json.loads(raw)
        if (not isinstance(metadata, dict) or set(metadata) != {"binding", "python", "detached"}
                or type(metadata["detached"]) is not bool):
            raise ValueError("node_transport_unit_conflict")
        self.detached = metadata["detached"]
        binding, python = Path(metadata["binding"]), Path(metadata["python"])
        payload = read_trusted_root_regular_v1(binding, mode=0o600, maximum_bytes=128 * 1024)
        document = compose_runtime.validate_binding(json.loads(payload))
        archive = read_trusted_root_regular_v1(binding.with_name("runtime.pyz"), mode=0o444, maximum_bytes=1024 * 1024)
        if binding.parent.name != hashlib.sha256(archive + payload + str(python).encode()).hexdigest():
            raise ValueError("node_transport_material_changed")
        registered = DockerEngine.parse(document["docker_engine"])
        if registered != self.engine:
            raise ValueError("node_transport_engine_registration_changed")
        expected = _unit_bytes(binding, python, self.group, tuple(document["services"]), registered.systemd_unit)
        for name, content in expected.items():
            # 退役逐项删除单元，独立登记保留；中断后允许续作已缺席的入口。
            target = self.unit_root / name
            if (os.path.lexists(target)
                    and read_trusted_root_regular_v1(target, mode=0o644, maximum_bytes=16384) != content):
                raise ValueError("node_transport_unit_changed")
        return binding, python, document, expected

    def _unit(self, project: str, service: str) -> str:
        return "lyraflock-entry-" + _key((self.group, project, service)) + ".service"

    def _run_registered(self, command: str, unit: str | None = None) -> None:
        """通过有界执行器运行原冻结入口，内部查询共享当前发布的剩余预算。"""
        if self.previous is None:
            raise ValueError("node_transport_registration_missing")
        binding, python, _document, _units = self.previous
        arguments = (RegisteredPythonExecutable(str(python)), "-IBS", str(binding.with_name("runtime.pyz")),
                     "--binding", str(binding), command)
        self.runner.run((*arguments, "--unit", unit) if unit is not None else arguments)

    def _binding(self) -> dict[str, Any]:
        networks: dict[str, Any] = {}
        services: dict[str, Any] = {}
        for project in self.projects:
            for service in project.public:
                definition = project.spec["services"][service]
                actual = inspect_compose_service(self.runner, project.name, service, labels=project.labels)
                if actual is None or actual["Image"] != project.images[service]:
                    raise ValueError("node_transport_created_image_mismatch")
                names = []
                for name, declared in project.networks(service).items():
                    names.append(name)
                    network = inspect_docker_object(self.runner, "network", name)
                    if declared.get("external"):
                        labels = {ISOLATED_KNOWLEDGE_RUN_LABEL: project.labels.get(ISOLATED_KNOWLEDGE_RUN_LABEL)}
                        if not labels[ISOLATED_KNOWLEDGE_RUN_LABEL]:
                            raise ValueError("node_transport_external_network_owner_required")
                    else:
                        labels = {_PROJECT_LABEL: project.name}
                    if (network.get("Name") != name or network.get("Driver") != "bridge"
                            or any(network.get("Labels", {}).get(k) != v for k, v in labels.items())):
                        raise ValueError("node_transport_network_owner_conflict")
                    if network.get("Internal"):
                        continue
                    pools = network.get("IPAM", {}).get("Config")
                    if network.get("EnableIPv6") or not isinstance(pools, list) or len(pools) != 1:
                        raise ValueError("node_transport_ipv4_network_required")
                    expected = {"id": network["Id"], "subnet": pools[0]["Subnet"], "labels": labels}
                    if name in networks and networks[name] != expected:
                        raise ValueError("node_transport_network_owner_conflict")
                    networks[name] = expected
                ports = _ports(definition)
                if (actual.get("HostConfig", {}).get("PortBindings") != ports
                        or actual.get("HostConfig", {}).get("RestartPolicy", {}).get("Name") != "no"):
                    raise ValueError("node_transport_created_mapping_mismatch")
                services[self._unit(project.name, service)] = {
                    "project": project.name, "service": service, "container_id": actual["Id"],
                    "image_id": project.images[service],
                    "labels": {_PROJECT_LABEL: project.name, _SERVICE_LABEL: service, **project.labels},
                    "networks": sorted(names), "ports": ports,
                }
        if self.engine is None:
            raise ValueError("node_docker_engine_registration_required")
        return compose_runtime.validate_binding({
            "schema": compose_runtime.SCHEMA, "docker_engine": self.engine.document(),
            "control_path": HOST_CONTROL_SECURE_PATH_V1.split(":"), "networks": networks, "services": services,
        })

    def stop(self, units: Collection[str] | None = None) -> None:
        """停止已登记入口；MSS 保留，Docker 不可用时不把停止命令当作停止证明。"""
        if self.previous:
            selected = self.previous[2]["services"] if units is None else units
            for unit in selected:
                if os.path.lexists(self.unit_root / unit):
                    self.runner.run(("systemctl", "stop", unit))
            for unit in selected:
                if not self.detached:
                    if units is None:
                        compose_runtime.stop_service(self.previous[2], unit)
                    else:
                        self._run_registered("stop", unit)

    def _retire_units(self, selected: Collection[str] | None = None) -> None:
        """清退已登记单元并保留规则归属，允许容器重建失败后接续。"""
        if not self.previous:
            return
        binding, python, document, _units = self.previous
        retiring = (*document["services"], self.group) if selected is None else tuple(selected)
        # 规则归属独立于 unit 存续；此记录必须先于容器重建持久化。
        replace_file(self.record, _json({"binding": str(binding), "python": str(python), "detached": True}), 0o600)
        self.detached = True
        for name in retiring:
            if os.path.lexists(self.unit_root / name):
                self.runner.run(("systemctl", "disable", name))
        if selected is None and os.path.lexists(self.unit_root / self.group):
            self.runner.run(("systemctl", "stop", self.group))
        for name in retiring:
            (self.unit_root / name).unlink(missing_ok=True)
        self.runner.run(("systemctl", "daemon-reload"))

    def _retire_networks(self, names: set[str]) -> None:
        """在旧容器重建前撤销退出本节点声明的网络，其他网段的规则保持原位。"""
        if not self.previous or not names:
            return
        old = self.previous[2]
        affected = {value["project"] for value in old["services"].values()
                    if names.intersection(value["networks"])}
        for project in self.all_projects:
            if project.name in affected:
                self.runner.run(("docker", "compose", "--project-name", project.name,
                                 "--file", str(project.file), "stop", "--timeout", "15"))
        subset = {**old, "networks": {name: old["networks"][name] for name in names},
                  "services": {key: value for key, value in old["services"].items()
                               if names.intersection(value["networks"])}}
        compose_runtime.configure(subset, "remove", retired=self.detached)

    def prepare(self, *, recreate: Mapping[str, Sequence[str]] | None = None) -> None:
        """先关闭 Docker 自启动并创建容器，再安装与复核保护；尚不启动公开服务。"""
        if self.enabled and self.engine is None:
            raise ValueError("node_docker_engine_registration_required")
        if not self.enabled:
            self._remove_registration()
            return
        if self.projects:
            from scripts.common.repository_layout import REPOSITORY_ROOT
            from scripts.operations.edge_security.install import require_host_python_executable

            self.python = Path(require_host_python_executable(REPOSITORY_ROOT))
        expected_units = {self._unit(p.name, service) for p in self.projects for service in p.public}
        previous_units = set(self.previous[3]) if self.previous else set()
        selected = None if recreate is None else {
            self._unit(p.name, service) for p in self.projects for service in p.public
            if service in recreate.get(p.name, ())
        }
        if selected is not None and self.previous is None and selected != expected_units:
            raise ValueError("node_transport_recreation_scope_changed")
        if selected is not None and self.previous is not None:
            if expected_units != set(self.previous[2]["services"]):
                raise ValueError("node_transport_recreation_scope_changed")
            previous = self.previous[2]
            for project in self.projects:
                for service in project.public:
                    original = previous["services"][self._unit(project.name, service)]
                    if (original["ports"] != _ports(project.spec["services"][service])
                            or original["networks"] != sorted(project.networks(service))):
                        raise ValueError("node_transport_recreation_scope_changed")
            self._run_registered("check")
            self.runner.run(("systemctl", "is-active", "--quiet", self.group))
            for unit in expected_units - selected:
                self._run_registered("wait", unit)
                self.runner.run(("systemctl", "is-active", "--quiet", unit))
            if not selected:
                if self.detached or self._binding() != previous:
                    raise ValueError("node_transport_recreation_source_unavailable")
                return
        for name in expected_units | {self.group}:
            if os.path.lexists(self.unit_root / name) and name not in previous_units:
                raise ValueError("node_transport_unit_conflict")
        # 所有公开映射先解析，避免一部分项目已经改变后才发现另一项目没有确定的 IPv4 入口。
        for project in self.projects:
            for service in project.public:
                _ports(project.spec["services"][service])
                project.networks(service)
                inspect_compose_service(self.runner, project.name, service, labels=project.labels)
        self.stop(selected)
        names = {name for project in self.projects for service in project.public
                 for name in project.networks(service)}
        if self.previous:
            if selected is None:
                self._retire_networks(set(self.previous[2]["networks"]) - names)
            self._retire_units(selected)
        if not self.projects:
            self._remove_registration()
            return
        state_root = Path(COMPOSE_TRANSPORT_STATE_ROOT_PATH)
        _directory(state_root)
        root = state_root / self.group.removesuffix(".service")
        _directory(root)
        for project in self.projects:
            services = None if recreate is None else recreate.get(project.name, ())
            if services is not None and not services:
                continue
            override = {"services": {service: {"restart": "no"} for service in project.public}}
            path = root / ("restart-" + _key((project.name, override)) + ".json")
            replace_file(path, _json(override), 0o444)
            command = ("docker", "compose", "--project-name", project.name, "--file", str(project.file),
                       "--file", str(path))
            self.commands[project.name] = command
            # 既有公开容器先撤销 daemon 自启动；随后 Compose 创建当前定义。
            for service in project.public:
                if services is not None and service not in services:
                    continue
                actual = inspect_compose_service(self.runner, project.name, service, labels=project.labels)
                if actual:
                    self.runner.run(("docker", "update", "--restart=no", actual["Id"]))
                    if actual["State"]["Running"]:
                        self.runner.run(("docker", "stop", "--time", "15", actual["Id"]))
            if services is None:
                self.runner.run((*command, "create", "--no-build", "--pull", "never"))
            else:
                self.runner.run((*command, "up", "--no-start", "--no-deps", "--force-recreate",
                                 "--no-build", "--pull", "never", *services))
        binding = self._binding()
        if self.previous and any(binding["networks"].get(name) != expected
                                 for name, expected in self.previous[2]["networks"].items() if name in names):
            raise ValueError("node_transport_network_identity_changed")
        if selected is not None and self.previous:
            previous = self.previous[2]
            if (binding["networks"] != previous["networks"] or any(
                binding["services"][unit] != previous["services"][unit] for unit in expected_units - selected
            )):
                raise ValueError("node_transport_recreation_scope_changed")
        archive, payload = _runtime_archive(), _json(binding)
        generation = root / hashlib.sha256(archive + payload + str(self.python).encode()).hexdigest()
        _directory(generation)
        binding_path = generation / "binding.json"
        replace_file(binding_path, payload, 0o600)
        replace_file(generation / "runtime.pyz", archive, 0o444)
        if selected is not None and self.previous:
            # 已加载的未选入口保持运行；登记切换期间文件只允许缺席，不能混用两代 binding。
            for name in self.previous[3]:
                (self.unit_root / name).unlink(missing_ok=True)
        replace_file(self.record, _json({"binding": str(binding_path), "python": str(self.python), "detached": False}),
                     0o600)
        self.detached = False
        units = _unit_bytes(binding_path, self.python, self.group, tuple(binding["services"]),
                            DockerEngine.parse(binding["docker_engine"]).systemd_unit)
        for name, raw in units.items():
            replace_file(self.unit_root / name, raw, 0o644)
        self.runner.run(("systemctl", "daemon-reload"))
        self.runner.run(("systemctl", "enable", *units))
        self.runner.run(("systemctl", "restart" if selected is None else "start", self.group))
        self.binding, self.binding_path = binding, binding_path

    def start_project(self, name: str, *, services: Sequence[str] | None = None) -> None:
        """接管已通过 Compose 就绪检查的公开容器，systemd 负责后续重启。"""
        if self.binding:
            for unit, service in self.binding["services"].items():
                if service["project"] == name and (services is None or service["service"] in services):
                    self.runner.run(("systemctl", "start", unit))

    def check(self) -> bool:
        """核对当前声明、登记材料、公开容器和实际 MSS；缺少安装登记返回未对齐。"""
        if not self.projects:
            return self.previous is None
        if self.previous is None or self.detached:
            return False
        if any(not os.path.lexists(self.unit_root / name) for name in self.previous[3]):
            return False
        for name in self.previous[3]:
            enabled = self.runner.run(("systemctl", "is-enabled", name), check=False)
            if enabled.returncode or enabled.stdout.strip() != "enabled":
                return False
        expected = self._binding()
        if expected != self.previous[2]:
            raise ValueError("node_transport_registration_changed")
        compose_runtime.configure(expected, "check")
        self.runner.run(("systemctl", "is-active", "--quiet", self.group))
        for unit in expected["services"]:
            self.runner.run(("systemctl", "is-active", "--quiet", unit))
            actual = compose_runtime.verify_service(expected, unit)
            if actual is None or not container_ready(actual):
                return False
        return True

    def remove(self) -> None:
        """所有项目移除后回收保护及自身单元，并确认登记删除的持久性。"""
        if self.previous:
            compose_runtime.configure(self.previous[2], "remove", retired=self.detached)
            self._retire_units()
        self._remove_registration()

    def _remove_registration(self) -> None:
        """只删除已核登记；确认目录持久性后结束退役，缺席重试仍须确认。"""
        if self.previous:
            self.record.unlink()
        if self.unit_root.exists():
            fsync_directory(self.unit_root)
        self.previous = None
