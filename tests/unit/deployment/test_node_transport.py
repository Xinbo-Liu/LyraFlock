"""公开 Compose 入口的安装顺序、冻结材料和撤销沿真实节点调用链验证。"""

from __future__ import annotations

import copy
import hashlib
import json
import os
import shlex
import stat
import subprocess
import sys
from collections.abc import Callable, Iterator, Sequence
from contextlib import contextmanager, nullcontext
from pathlib import Path
from typing import Any

import pytest

from agent_contracts.deployment.docker_engine import DockerEngine
from agent_contracts.deployment.instance_spec import NODE_PLAN_SCHEMA, digest
from agent_contracts.deployment.runtime_layout import ISOLATED_KNOWLEDGE_RUN_LABEL
from deploy import node_services, node_transport
from deploy.control_plane.configuration_plan import publish_files
from deploy.control_plane.contracts import CompletedCommand
from scripts.operations.edge_security import compose_runtime, engine_control, install, runtime

pytestmark = [
    pytest.mark.platform_linux,
    pytest.mark.skipif(sys.platform != "linux", reason="节点入口使用 Linux 目录锁、Unix 权限和 systemd 单元文件"),
]

_RUN = "018f37ad-15e3-7725-9b9c-f652f3cdd2eb"
_IMAGE = "sha256:" + "a" * 64
_LABELS = {"com.lyraflock.instance": "example", ISOLATED_KNOWLEDGE_RUN_LABEL: _RUN}

_ENGINE = DockerEngine("unix:///run/example-blue/docker.sock", "example-blue.service", "test-blue")


def host_command(args: Sequence[str]) -> tuple[str, ...]:
    """模拟器接到的每一条 Docker 命令都必须明确指定已登记的端点。"""
    if args and args[0] == "docker":
        assert tuple(args[1:3]) == ("--host", _ENGINE.endpoint)
        return ("docker", *args[3:])
    return tuple(args)


class Host:
    """仅替代 Docker、systemd 和 iptables I/O，安装与运行层的决策保持真实。"""

    def __init__(self, root: Path) -> None:
        self.root = root
        self.units = root / "units"
        self.units.mkdir()
        self.calls: list[tuple[str, ...]] = []
        self.events: list[str] = []
        self.rules: list[str] = []
        self.networks: dict[str, dict[str, Any]] = {}
        self.containers: dict[tuple[str, str], dict[str, Any]] = {}
        self.sequence = 0
        self.stop_effective = True
        self.active: set[str] = set()
        self.enabled: set[str] = set()
        self.resolved_spec: dict[str, Any] | None = None
        self.budget: Callable[[], int] | None = None

    @contextmanager
    def limit_command_timeout(self, budget: Callable[[], int]) -> Iterator[None]:
        previous, self.budget = self.budget, budget
        try:
            yield
        finally:
            self.budget = previous

    @property
    def container(self) -> dict[str, Any] | None:
        return self.containers.get(("example", "gateway"))

    @container.setter
    def container(self, value: dict[str, Any] | None) -> None:
        if value is None:
            self.containers.pop(("example", "gateway"), None)
        else:
            self.containers["example", "gateway"] = value

    @property
    def control_environment(self) -> dict[str, str]:
        return runtime.host_control_environment((Path("/usr/bin"),))

    def network(self, name: str = "application", *, subnet: str = "172.29.44.0/24") -> None:
        self.networks[name] = {
            "Id": digest(name).removeprefix("sha256:"), "Name": name, "Driver": "bridge", "Internal": False,
            "EnableIPv6": False, "Labels": {ISOLATED_KNOWLEDGE_RUN_LABEL: _RUN},
            "IPAM": {"Config": [{"Subnet": subnet}]}, "Containers": {},
        }

    @staticmethod
    def write(path: Path, raw: bytes, mode: int) -> None:
        if not path.exists() or path.read_bytes() != raw:
            path.write_bytes(raw)
        path.chmod(mode)

    def _compose(self, command: tuple[str, ...]) -> None:
        paths = [Path(command[i + 1]) for i, part in enumerate(command) if part == "--file"]
        spec = json.loads(paths[0].read_bytes())
        for path in paths[1:]:
            for service, override in json.loads(path.read_bytes())["services"].items():
                spec["services"][service].update(override)
        action = next(part for part in command if part in {"create", "up", "rm", "stop"})
        selected = [part for part in command[command.index(action) + 1:] if part in spec["services"]]
        if "--no-start" in command:
            action = "create"
        self.events.append("compose-" + action)
        for service in selected or spec["services"]:
            key = spec["name"], service
            actual = self.containers.get(key)
            if action == "stop":
                if actual is not None and self.stop_effective:
                    actual["State"]["Running"] = False
                continue
            if action == "rm":
                self.containers.pop(key, None)
                continue
            definition = spec["services"][service]
            attached = {spec["networks"][alias]["name"]: {"NetworkID": self.networks[
                spec["networks"][alias]["name"]]["Id"]} for alias in definition["networks"]}
            ports = {str(port["target"]) + "/tcp": [{"HostIp": port["host_ip"], "HostPort": str(port["published"])}]
                     for port in definition.get("ports", [])}
            config = {"Labels": {"com.docker.compose.project": spec["name"], "com.docker.compose.service": service,
                                 **definition.get("labels", {})}}
            host = {"RestartPolicy": {"Name": definition.get("restart", "no")}, "PortBindings": ports}
            image = definition["image"] if definition["image"].startswith("sha256:") else _IMAGE
            if (actual is None or "--force-recreate" in command or actual["Image"] != image
                    or actual["Config"] != config or actual["HostConfig"] != host
                    or actual["NetworkSettings"]["Networks"] != attached):
                self.sequence += 1
                actual = {"Id": f"{self.sequence:064x}", "Image": image, "Config": config, "HostConfig": host,
                          "NetworkSettings": {"Networks": attached},
                          "State": {"Running": False, "Paused": False, "Restarting": False}}
                self.containers[key] = actual
            if action == "up":
                actual["State"]["Running"] = True

    def _systemd(self, command: tuple[str, ...]) -> None:
        action = command[1]
        if action == "enable":
            self.enabled.update(command[2:])
            return
        if action == "disable":
            self.enabled.difference_update(command[2:])
            return
        if action == "daemon-reload":
            return
        unit = command[-1]
        if action == "is-active":
            assert unit in self.active
            return
        if action == "start" and unit in self.active:
            return
        text = (self.units / unit).read_text()
        metadata = json.loads(text.splitlines()[0].removeprefix("# lyraflock-compose-transport "))
        binding = json.loads(Path(metadata["binding"]).read_bytes())
        if unit in binding["services"]:
            if action == "stop":
                compose_runtime.stop_service(binding, unit)
                self.active.discard(unit)
            else:
                compose_runtime.run_service(binding, unit)
                compose_runtime.wait_service(binding, unit)
                self.active.add(unit)
        elif action in {"start", "restart"}:
            compose_runtime.configure(binding, "apply")
            compose_runtime.configure(binding, "check")
            self.active.add(unit)
        elif action == "stop":
            self.active.discard(unit)
        else:
            raise AssertionError(command)

    def run(self, args: Sequence[str], **kwargs: Any) -> CompletedCommand:
        if self.budget is not None:
            self.budget()
        command = host_command(args)
        self.calls.append(command)
        output = ""
        if len(command) > 2 and command[1] == "-IBS":
            binding = json.loads(Path(command[command.index("--binding") + 1]).read_bytes())
            if "--unit" in command:
                action = command[command.index("--unit") - 1]
                handler = {"stop": compose_runtime.stop_service, "wait": compose_runtime.wait_service}[action]
                handler(binding, command[-1])
            else:
                match command[-1]:
                    case "apply" | "check" | "remove" as rule_action:
                        compose_runtime.configure(binding, rule_action)
                    case _:
                        raise AssertionError(command)
        elif command[:2] == ("docker", "compose") and "config" in command:
            assert self.resolved_spec is not None
            self.events.append("compose-config")
            output = json.dumps(self.resolved_spec)
        elif command[:2] == ("docker", "compose"):
            self._compose(command)
        elif command[:2] == ("docker", "ps"):
            filters = [command[i + 1] for i, part in enumerate(command) if part == "--filter"]
            output = "\n".join(actual["Id"] for actual in self.containers.values() if all(
                value == "id=" + actual["Id"] if value.startswith("id=") else
                actual["Config"]["Labels"].get(value[6:].split("=", 1)[0]) == value.split("=", 2)[2]
                for value in filters))
        elif command[:3] == ("docker", "image", "inspect"):
            output = command[-1] if command[-1].startswith("sha256:") else _IMAGE
        elif command[:3] == ("docker", "network", "inspect"):
            output = json.dumps([next(value for name, value in self.networks.items()
                                      if command[-1] in {name, value["Id"]})])
        elif command[:3] == ("docker", "container", "inspect"):
            actual = next(value for value in self.containers.values() if value["Id"] == command[-1])
            if "--format" in command:
                output = (f'"{actual["Id"]}" "{actual["Image"]}" '
                          f'{str(actual["State"]["Running"]).lower()} none example {_RUN}')
            else:
                output = json.dumps([actual])
        elif command[:2] == ("docker", "update"):
            actual = next(value for value in self.containers.values() if value["Id"] == command[-1])
            actual["HostConfig"]["RestartPolicy"]["Name"] = "no"
        elif command[:2] == ("docker", "stop"):
            actual = next(value for value in self.containers.values() if value["Id"] == command[-1])
            self.events.append("container-stop")
            if self.stop_effective:
                actual["State"].update(Running=False, Paused=False, Restarting=False)
        elif command[:2] in {("docker", "attach"), ("docker", "start")}:
            actual = next(value for value in self.containers.values() if value["Id"] == command[-1])
            actual["State"]["Running"] = True
            self.events.append("systemd-attach")
        elif command[0] == "systemctl":
            if command[1] == "is-enabled":
                enabled = command[-1] in self.enabled
                return CompletedCommand(command, 0 if enabled else 1, "enabled\n" if enabled else "disabled\n", "")
            self._systemd(command)
        elif command == ("iptables-save", "-t", "mangle"):
            output = "\n".join(self.rules)
        elif command[0] == "iptables-restore":
            for line in kwargs["input_text"].splitlines():
                fields = shlex.split(line)
                if fields[:2] == ["-I", "FORWARD"]:
                    self.rules.insert(int(fields[2]) - 1, " ".join(("-A", "FORWARD", *fields[3:])))
                    self.events.append("mss-apply")
                elif fields[:2] == ["-D", "FORWARD"]:
                    self.rules.remove(" ".join(("-A", *fields[1:])))
                    self.events.append("mss-remove")
        else:
            raise AssertionError(command)
        return CompletedCommand(command, 0, output, "")


@pytest.fixture
def host(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Host:
    """宿主文件信任由文件系统专项覆盖；此处仅隔离无关 root 目录前提。"""
    def verify(engine: DockerEngine, _query: object) -> None:
        assert engine == _ENGINE

    monkeypatch.setattr(engine_control, "verify_engine", verify)
    value = Host(tmp_path)
    value.network()

    def read(path: Path, *, mode: int, maximum_bytes: int) -> bytes:
        assert stat.S_IMODE(path.stat().st_mode) == mode
        raw = path.read_bytes()
        assert len(raw) <= maximum_bytes
        return raw

    monkeypatch.setattr(node_transport, "SYSTEMD_UNIT_ROOT_PATH", value.units)
    monkeypatch.setattr(node_transport, "COMPOSE_TRANSPORT_STATE_ROOT_PATH", value.root / "transport-state")
    monkeypatch.setattr(node_transport, "replace_file", value.write)
    monkeypatch.setattr(node_transport, "read_trusted_root_regular_v1", read)
    monkeypatch.setattr(node_services, "read_trusted_root_regular_v1", read)
    monkeypatch.setattr(node_services, "local_node_identity", lambda _known: "b" * 32)
    monkeypatch.setattr(runtime, "validate_root_controlled_directory", lambda path: path)
    monkeypatch.setattr(runtime, "host_mutation_lock", nullcontext)
    monkeypatch.setattr(runtime, "_effective_user_id", lambda: 0)
    monkeypatch.setattr(runtime, "_run", value.run)
    monkeypatch.setattr(install, "require_host_python_executable", lambda _root: Path(sys.executable))
    return value


def _manifest(
    host: Host, *, public: bool = True, network: str = "application", port: int = 8443,
    unused_network: str | None = None, image: str = _IMAGE,
) -> Path:
    project = host.root / "compose.json"
    service: dict[str, Any] = {"image": image, "labels": _LABELS, "restart": "unless-stopped",
                               "networks": ["application"]}
    if public:
        service["ports"] = [{"target": 8080, "published": str(port), "host_ip": "192.0.2.10"}]
    spec: dict[str, Any] = {"name": "example", "services": {"gateway": service},
                           "networks": {"application": {"name": network, "external": True}}}
    if unused_network is not None:
        spec["networks"]["unused"] = {"name": unused_network, "external": True}
    project.write_text(json.dumps(spec))
    project.chmod(0o600)
    node = {"node": "application", "machine_id": "b" * 32, "scope": "application", "instance": "example",
            "run_ref": _RUN, "docker_engine": _ENGINE.document(), "runtime_files": {},
            "providers": {}, "capabilities": {},
            "projects": [{"file": str(project), "sha256": "sha256:" + hashlib.sha256(project.read_bytes()).hexdigest(),
                          "services": {"gateway": ["workbench"]}}]}
    manifest = host.root / "node.json"
    manifest.write_text(json.dumps({"schema": NODE_PLAN_SCHEMA, "configuration_digest": "sha256:" + "c" * 64,
                                    "node_digest": digest(node), "node": node}))
    manifest.chmod(0o600)
    return manifest


def test_apply_preserves_frozen_compose_and_protects_before_public_start(host: Host) -> None:
    """创建、保护、Compose 就绪和 systemd 接管依次完成，重复部署复用同代材料及规则。"""
    manifest = _manifest(host)
    source = (host.root / "compose.json").read_bytes()
    assert node_services.manage_node_services(manifest, "apply", runner=host)["exit_code"] == 0
    assert host.events == ["compose-create", "mss-apply", "compose-up", "systemd-attach"]
    for path in host.units.glob("*.service"):
        unit = path.read_text()
        assert f"PartOf={_ENGINE.systemd_unit}" in unit and f"WantedBy={_ENGINE.systemd_unit}" in unit
        assert "docker.service" not in unit
    assert (host.root / "compose.json").read_bytes() == source
    assert host.container is not None and host.container["HostConfig"]["RestartPolicy"]["Name"] == "no"
    materials = {path: path.read_bytes() for path in host.root.rglob("*") if path.is_file()}
    host.events.clear()
    assert node_services.manage_node_services(manifest, "apply", runner=host)["exit_code"] == 0
    assert {path: path.read_bytes() for path in materials} == materials
    assert len(host.rules) == 1 and "mss-apply" not in host.events
    assert node_services.manage_node_services(manifest, "status", runner=host)["exit_code"] == 0
    host.events.clear()
    assert node_services.manage_node_services(manifest, "remove", runner=host)["exit_code"] == 0
    assert host.events == ["container-stop", "compose-rm", "mss-remove"]
    assert not host.rules and not list(host.units.iterdir())


def test_same_generation_can_republish_after_the_gateway_is_installed(host: Host) -> None:
    manifest = _manifest(host)
    documents = {manifest.name: json.loads(manifest.read_bytes())}
    generation = host.root / "frozen-generation"
    publish_files(generation, documents)
    assert node_services.manage_node_services(generation / manifest.name, "apply", runner=host)["exit_code"] == 0
    publish_files(generation, documents)
    record = json.loads(next(host.units.glob("*.json")).read_bytes())
    binding = Path(record["binding"])
    assert binding.is_relative_to(host.root / "transport-state") and binding.is_file()
    assert binding.with_name("runtime.pyz").is_file()
    assert {path.name for path in generation.iterdir()} == documents.keys()


@pytest.mark.parametrize(("peer", "listener", "engine_id", "failure"), [
    (73, True, "expected-id", None), (1, True, "expected-id", None),
    (1, False, "expected-id", "socket_service_mismatch"), (76, True, "expected-id", "socket_service_mismatch"),
    (1, True, "other-id", "identity_changed"),
])
def test_engine_verification_requires_the_owner_and_the_registered_daemon(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, peer: int, listener: bool, engine_id: str, failure: str | None,
) -> None:
    path = tmp_path / "engine.sock"
    path.touch()
    foreign = tmp_path / "other.sock"
    foreign.touch()
    engine = DockerEngine("unix://" + str(path), "fleet@blue.service", "expected-id")
    monkeypatch.setattr(engine_control, "docker_socket_peer_pid", lambda path: peer)
    monkeypatch.setenv("DOCKER_HOST", "unix://" + str(foreign))
    docker_queries = []

    def query(args: Sequence[str]) -> str:
        if args[0] == "docker":
            docker_queries.append(tuple(args))
            assert tuple(args) == ("docker", "--host", engine.endpoint, "info", "--format", "{{.ID}}")
            return engine_id
        if args[-1] == engine.systemd_unit:
            return "Id=fleet@blue.service\nActiveState=active\nMainPID=73\nTriggeredBy=blue.socket\n"
        assert args[-1] == "blue.socket"
        return f"ActiveState=active\nTriggers=fleet@blue.service\nListen={path if listener else foreign} (Stream)\n"

    if failure:
        with pytest.raises(ValueError, match=failure):
            engine_control.verify_engine(engine, query)
        if failure == "socket_service_mismatch":
            assert not docker_queries
    else:
        engine_control.verify_engine(engine, query)
        assert len(docker_queries) == 1


def test_remote_identity_probe_executes_only_local_read_queries(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[tuple[str, ...]] = []

    def observe(argv: Sequence[str], *, timeout: int, text: bool) -> str:
        assert timeout == 10 and text
        calls.append(tuple(argv))
        return "observation"

    monkeypatch.setattr(subprocess, "check_output", observe)
    reads = [
        ("systemctl", "show", "--property=MainPID", "--", _ENGINE.systemd_unit),
        ("docker", *_ENGINE.cli_host_arguments, "info", "--format", "{{.ID}}"),
    ]
    for command in reads:
        assert engine_control._read_identity(command) == "observation"
    for command in [("systemctl", "start", _ENGINE.systemd_unit), ("docker", *_ENGINE.cli_host_arguments, "ps")]:
        with pytest.raises(ValueError, match="identity_query_invalid"):
            engine_control._read_identity(command)
    assert calls == reads


def test_absent_or_changed_engine_cannot_mutate_public_containers(host: Host, monkeypatch: pytest.MonkeyPatch) -> None:
    manifest = _manifest(host)
    source = json.loads(manifest.read_bytes())
    del source["node"]["docker_engine"]
    source["node_digest"] = digest(source["node"])
    host.write(manifest, json.dumps(source).encode(), 0o600)
    with pytest.raises(ValueError, match="docker_engine_registration_required"):
        node_services.manage_node_services(manifest, "apply", runner=host)
    assert not host.calls and not host.events

    manifest = _manifest(host)

    def wrong_identity(*args: object) -> None:
        raise ValueError("docker_engine_identity_changed")

    monkeypatch.setattr(engine_control, "verify_engine", wrong_identity)
    with pytest.raises(ValueError, match="docker_engine_identity_changed"):
        node_services.manage_node_services(manifest, "remove", runner=host)
    assert not host.calls and not host.events


@pytest.mark.parametrize("short", ["192.0.2.24:8443:443/tcp", "192.0.2.24:8443:443"])
def test_installed_short_port_and_normalized_compose_have_one_binding(short: str) -> None:
    fixed = {"host_ip": "192.0.2.24", "published": "8443", "target": 443, "protocol": "tcp"}
    assert node_transport._ports({"ports": [short]}) == node_transport._ports({"ports": [fixed]})
    for invalid in ("443", "192.0.2.24:8443:443/udp", "8443-8444:443", "[::]:8443:443"):
        with pytest.raises(ValueError, match="ipv4_mapping_required"):
            node_transport._ports({"ports": [invalid]})


def test_unpublished_project_uses_no_transport_host_commands(host: Host) -> None:
    """没有端口发布的项目沿用原 Compose 生命周期，不创建网络、iptables 或 systemd 操作。"""
    manifest = _manifest(host, public=False)
    for action in ("apply", "status", "remove"):
        assert node_services.manage_node_services(manifest, action, runner=host)["exit_code"] == 0
    assert host.events == ["compose-up", "compose-rm"]
    assert not list(host.units.iterdir())
    assert all(command[0] == "docker" and command[1] not in {"network", "update", "stop"} for command in host.calls)


def test_remove_retains_registration_when_public_container_cannot_stop(host: Host) -> None:
    """宿主停止命令返回成功不等于容器停止；仍运行时不可移除容器、规则和登记。"""
    manifest = _manifest(host)
    node_services.manage_node_services(manifest, "apply", runner=host)
    host.events.clear()
    host.stop_effective = False
    units = {path: path.read_bytes() for path in host.units.iterdir()}
    with pytest.raises(runtime.EdgeSecurityError, match="停止后仍在运行"):
        node_services.manage_node_services(manifest, "remove", runner=host)
    assert host.events == ["container-stop"]
    assert len(host.rules) == 1 and {path: path.read_bytes() for path in units} == units


def test_node_remove_does_not_require_its_named_image_reference(
    host: Host, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """命名摘要引用撤销后，卸载仍按实际容器与冻结归属回收入口。"""
    manifest = _manifest(host, image="registry.example/application@" + _IMAGE)
    assert node_services.manage_node_services(manifest, "apply", runner=host)["exit_code"] == 0
    run = host.run

    def unavailable_image(arguments: Sequence[str], **kwargs: Any) -> CompletedCommand:
        if host_command(arguments)[:3] == ("docker", "image", "inspect"):
            raise OSError("named image reference unavailable")
        return run(arguments, **kwargs)

    monkeypatch.setattr(host, "run", unavailable_image)
    for action in ("status", "apply"):
        with pytest.raises(OSError, match="named image reference unavailable"):
            node_services.manage_node_services(manifest, action, runner=host)
    host.events.clear()
    assert node_services.manage_node_services(manifest, "remove", runner=host)["exit_code"] == 0
    assert host.events == ["container-stop", "compose-rm", "mss-remove"]
    assert host.container is None and not host.rules and not list(host.units.iterdir())


@pytest.mark.parametrize("ownership", ["external", "delegated"])
def test_node_remove_does_not_observe_shared_providers(
    host: Host, monkeypatch: pytest.MonkeyPatch, ownership: str,
) -> None:
    """共享容器在名称查询后消失，不影响回收本实例已登记的入口与保护。"""
    manifest = _manifest(host)
    package = json.loads(manifest.read_bytes())
    package["node"]["providers"]["ocr-inference"] = {
        "kind": ownership, "container": "shared-model", "image": _IMAGE,
    }
    package["node_digest"] = digest(package["node"])
    manifest.write_text(json.dumps(package))
    cid = "d" * 64
    original, available = host.run, True

    def shared_provider(arguments: Sequence[str], **kwargs: Any) -> CompletedCommand:
        command = host_command(arguments)
        if command[:2] == ("docker", "ps") and command[-1] == "name=^/shared\\-model$":
            return CompletedCommand(command, 0, cid, "")
        if command == ("docker", "container", "inspect", cid):
            if not available:
                raise OSError("shared container no longer exists")
            actual = {"Id": cid, "Image": _IMAGE,
                      "State": {"Running": True, "Paused": False, "Restarting": False}}
            return CompletedCommand(command, 0, json.dumps([actual]), "")
        return original(arguments, **kwargs)

    monkeypatch.setattr(host, "run", shared_provider)
    assert node_services.manage_node_services(manifest, "apply", runner=host)["exit_code"] == 0
    available = False
    host.events.clear()
    for action in ("status", "apply"):
        with pytest.raises(OSError, match="shared container no longer exists"):
            node_services.manage_node_services(manifest, action, runner=host)
    assert not host.events
    result = node_services.manage_node_services(manifest, "remove", runner=host)
    roles = result["roles"]
    assert result["exit_code"] == 0 and isinstance(roles, dict) and set(roles) == {"workbench"}
    assert host.events == ["container-stop", "compose-rm", "mss-remove"]
    assert host.container is None and not host.rules and not list(host.units.iterdir())


@pytest.mark.parametrize("state", ["Paused", "Restarting", "unhealthy"])
def test_unavailable_public_entry_is_not_aligned_and_can_be_removed(host: Host, state: str) -> None:
    """公开容器不可用时状态失败；卸载仍按原归属停止入口并回收材料。"""
    manifest = _manifest(host)
    node_services.manage_node_services(manifest, "apply", runner=host)
    actual = host.container
    assert actual is not None
    if state == "unhealthy":
        actual["State"]["Health"] = {"Status": "unhealthy"}
    else:
        actual["State"][state] = True
    host.events.clear()
    assert node_services.manage_node_services(manifest, "status", runner=host)["exit_code"] == 1
    assert not host.events
    assert node_services.manage_node_services(manifest, "remove", runner=host)["exit_code"] == 0
    assert host.events == ["container-stop", "compose-rm", "mss-remove"]
    assert host.container is None and not host.rules and not list(host.units.iterdir())


def test_network_replacement_retires_old_identity_before_container_recreation(host: Host) -> None:
    """网桥变化在旧容器身份仍可证明时退役，不能在重建后按旧 ID 查询新服务。"""
    manifest = _manifest(host)
    node_services.manage_node_services(manifest, "apply", runner=host)
    old_materials = {path: path.read_bytes() for path in host.root.rglob("binding.json")}
    host.network("replacement", subnet="172.29.45.0/24")
    _manifest(host, network="replacement")
    host.events.clear()
    assert node_services.manage_node_services(manifest, "apply", runner=host)["exit_code"] == 0
    assert host.events.index("container-stop") < host.events.index("mss-remove") < host.events.index("compose-create")
    assert len(host.rules) == 1 and "172.29.45.0/24" in host.rules[0]
    assert {path: path.read_bytes() for path in old_materials} == old_materials


def test_removing_last_public_mapping_retires_previous_transport(host: Host) -> None:
    """当前声明撤销最后一个公开端口后，不能遗留会重新启动旧容器的 systemd 单元。"""
    manifest = _manifest(host)
    node_services.manage_node_services(manifest, "apply", runner=host)
    _manifest(host, public=False)
    host.events.clear()
    assert node_services.manage_node_services(manifest, "apply", runner=host)["exit_code"] == 0
    assert not host.rules and not list(host.units.iterdir())
    assert host.events.index("container-stop") < host.events.index("compose-up")


def test_foreign_network_prevents_mss_and_public_start(host: Host) -> None:
    """同名网桥的真实归属不符时不接管保护，也不启动公开入口。"""
    manifest = _manifest(host)
    host.networks["application"]["Labels"] = {ISOLATED_KNOWLEDGE_RUN_LABEL: "another-run"}
    with pytest.raises(ValueError, match="network_owner_conflict"):
        node_services.manage_node_services(manifest, "apply", runner=host)
    assert host.events == ["compose-create"] and not host.rules
    assert host.container is not None and not host.container["State"]["Running"]


def test_shared_bridge_consumer_keeps_rules_during_remove(host: Host) -> None:
    """未登记的运行消费者仍在共用网桥时，撤销停止于规则回收之前。"""
    manifest = _manifest(host)
    node_services.manage_node_services(manifest, "apply", runner=host)
    foreign = copy.deepcopy(host.container)
    assert foreign is not None
    foreign["Id"] = "f" * 64
    host.networks["application"]["Containers"] = {foreign["Id"]: {}}
    original_run = host.run

    def run(arguments: Sequence[str], **kwargs: Any) -> CompletedCommand:
        if host_command(arguments) == ("docker", "container", "inspect", foreign["Id"]):
            return CompletedCommand(tuple(arguments), 0, json.dumps([foreign]), "")
        return original_run(arguments, **kwargs)

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(host, "run", run)
        patch.setattr(runtime, "_run", run)
        with pytest.raises(runtime.EdgeSecurityError, match="运行容器"):
            node_services.manage_node_services(manifest, "remove", runner=host)
    assert len(host.rules) == 1 and list(host.units.iterdir())


@pytest.mark.parametrize("failure", ["binding", "material"])
def test_recreated_container_can_resume_after_prepublication_failure(
    host: Host, monkeypatch: pytest.MonkeyPatch, failure: str,
) -> None:
    """重建后读取网桥或写入新材料失败，旧 CID 登记不能阻断同一部署接续。"""
    manifest = _manifest(host)
    node_services.manage_node_services(manifest, "apply", runner=host)
    assert host.container is not None
    old_id = host.container["Id"]
    old_materials = {path: path.read_bytes() for path in host.root.rglob("binding.json")}
    _manifest(host, port=9443)
    original_run, original_write = host.run, host.write

    def run(arguments: Sequence[str], **kwargs: Any) -> CompletedCommand:
        if host_command(arguments)[:3] == ("docker", "network", "inspect") and host.sequence == 2:
            raise OSError("network inspection unavailable")
        return original_run(arguments, **kwargs)

    def write(path: Path, raw: bytes, mode: int) -> None:
        if path.name == "binding.json":
            raise OSError("binding publication unavailable")
        original_write(path, raw, mode)

    with monkeypatch.context() as patch:
        if failure == "binding":
            patch.setattr(host, "run", run)
        else:
            patch.setattr(node_transport, "replace_file", write)
        with pytest.raises(OSError, match="unavailable"):
            node_services.manage_node_services(manifest, "apply", runner=host)
    assert host.container["Id"] != old_id and not host.container["State"]["Running"]
    assert not list(host.units.glob("*.service"))
    [record] = host.units.glob("*.json")
    assert json.loads(record.read_bytes())["detached"] is True
    assert node_services.manage_node_services(manifest, "apply", runner=host)["exit_code"] == 0
    assert node_services.manage_node_services(manifest, "status", runner=host)["exit_code"] == 0
    assert {path: path.read_bytes() for path in old_materials} == old_materials
    assert len(host.rules) == 1


def test_partial_unit_retirement_can_resume_without_losing_old_materials(
    host: Host, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """入口文件已删除而组登记仍在时中断，续作仍核验并停止旧容器后才重建。"""
    manifest = _manifest(host)
    node_services.manage_node_services(manifest, "apply", runner=host)
    assert host.container is not None
    old_id = host.container["Id"]
    old_materials = {path: path.read_bytes() for path in host.root.rglob("binding.json")}
    _manifest(host, port=9443)
    unlink = Path.unlink

    def fail_group(path: Path, *, missing_ok: bool = False) -> None:
        if path.parent == host.units and path.name.startswith("lyraflock-transport-"):
            raise OSError("unit retirement interrupted")
        unlink(path, missing_ok=missing_ok)

    with monkeypatch.context() as patch:
        patch.setattr(Path, "unlink", fail_group)
        with pytest.raises(OSError, match="retirement interrupted"):
            node_services.manage_node_services(manifest, "apply", runner=host)
    assert host.container["Id"] == old_id and not host.container["State"]["Running"]
    assert len(list(host.units.glob("*.service"))) == 1
    [record] = host.units.glob("*.json")
    assert json.loads(record.read_bytes())["detached"] is True
    assert node_services.manage_node_services(manifest, "apply", runner=host)["exit_code"] == 0
    assert host.container["Id"] != old_id
    assert {path: path.read_bytes() for path in old_materials} == old_materials


def test_remove_after_prepublication_failure_reclaims_retained_protection(
    host: Host, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """重建后安装失败仍可直接卸载，不能因旧 unit 已退役而遗失规则归属。"""
    manifest = _manifest(host)
    node_services.manage_node_services(manifest, "apply", runner=host)
    _manifest(host, port=9443)
    write = host.write

    def fail_binding(path: Path, raw: bytes, mode: int) -> None:
        if path.name == "binding.json":
            raise OSError("binding publication unavailable")
        write(path, raw, mode)

    with monkeypatch.context() as patch:
        patch.setattr(node_transport, "replace_file", fail_binding)
        with pytest.raises(OSError, match="publication unavailable"):
            node_services.manage_node_services(manifest, "apply", runner=host)
    assert node_services.manage_node_services(manifest, "remove", runner=host)["exit_code"] == 0
    assert host.container is None and not host.rules and not list(host.units.iterdir())


@pytest.mark.parametrize("failure", ["before-record", "after-mss"])
def test_first_install_failure_can_be_removed_without_orphan_rules(
    host: Host, monkeypatch: pytest.MonkeyPatch, failure: str,
) -> None:
    """首装在归属登记前不写 MSS；登记后启动失败仍能由 remove 完整回收。"""
    manifest = _manifest(host)
    write, run = host.write, host.run

    def fail_record(path: Path, raw: bytes, mode: int) -> None:
        if path.parent == host.units and path.suffix == ".json":
            raise OSError("registration publication unavailable")
        write(path, raw, mode)

    def fail_start(arguments: Sequence[str], **kwargs: Any) -> CompletedCommand:
        if host_command(arguments)[:2] == ("docker", "compose") and "up" in arguments:
            raise OSError("container start unavailable")
        return run(arguments, **kwargs)

    with monkeypatch.context() as patch:
        if failure == "before-record":
            patch.setattr(node_transport, "replace_file", fail_record)
        else:
            patch.setattr(host, "run", fail_start)
        with pytest.raises(OSError, match="unavailable"):
            node_services.manage_node_services(manifest, "apply", runner=host)
    assert bool(host.rules) is (failure == "after-mss")
    assert bool(list(host.units.glob("*.json"))) is (failure == "after-mss")
    actual = host.container
    assert actual is not None and not actual["State"]["Running"]
    assert node_services.manage_node_services(manifest, "remove", runner=host)["exit_code"] == 0
    assert host.container is None and not host.rules and not list(host.units.iterdir())


@pytest.mark.parametrize("failure", [
    "none", "after-create", "unit-publication", "budget-exhausted", "private-consumer",
])
def test_model_binding_refresh_preserves_unselected_services_and_recovers(
    host: Host, monkeypatch: pytest.MonkeyPatch, failure: str,
) -> None:
    """变更工作台模型配置仅重建工作台服务。中断后按同一软件及节点登记继续。"""
    from deploy.control_plane.configuration_consumers import ConsumerUpdate, consumer_projects

    manifest = _manifest(host)
    project = host.root / "compose.json"
    spec = json.loads(project.read_bytes())
    spec["services"]["peer"] = copy.deepcopy(spec["services"]["gateway"])
    spec["services"]["peer"]["ports"][0]["published"] = "9443"
    if failure == "private-consumer":
        del spec["services"]["gateway"]["ports"]
    spec["services"]["db"] = {"image": _IMAGE, "labels": _LABELS, "networks": ["application"]}
    spec["services"]["gateway"]["depends_on"] = ["db"]
    spec["services"]["gateway"]["environment"] = {"LYRAFLOCK_AI_MODEL_GATEWAY_PROVIDER_REF": "provider-one"}
    package = json.loads(manifest.read_bytes())
    package["node"]["projects"][0]["services"].update(peer=["secondary-entry"], db=["postgres"])

    def publish(path: Path, source: dict[str, Any], template: dict[str, Any]) -> dict[str, Any]:
        target = copy.deepcopy(source)
        path.parent.mkdir(exist_ok=True)
        compose = path.with_name("compose.json")
        compose.write_text(json.dumps(template))
        compose.chmod(0o600)
        target["node"]["projects"][0].update(file=str(compose),
            sha256="sha256:" + hashlib.sha256(compose.read_bytes()).hexdigest())
        target["node_digest"] = digest(target["node"])
        path.write_text(json.dumps(target))
        path.chmod(0o600)
        return target

    package = publish(manifest, package, spec)
    assert node_services.manage_node_services(manifest, "apply", runner=host)["exit_code"] == 0
    baseline = copy.deepcopy(host.containers)
    registration = json.loads(next(host.units.glob("*.json")).read_bytes())
    binding = json.loads(Path(registration["binding"]).read_bytes())
    peer_unit = next(unit for unit, service in binding["services"].items() if service["service"] == "peer")
    candidate = host.root / "candidate/node.json"
    revised = copy.deepcopy(spec)
    revised["services"]["gateway"]["environment"]["LYRAFLOCK_AI_MODEL_GATEWAY_PROVIDER_REF"] = "provider-two"
    proposed = publish(candidate, {**package, "configuration_digest": "sha256:" + "f" * 64}, revised)
    selected = consumer_projects(package["node"], proposed["node"], {"compose.json": revised}, restart_web=False)
    assert selected == {"example": ["gateway"]}
    assert revised["services"]["gateway"]["image"] == spec["services"]["gateway"]["image"]
    update = ConsumerUpdate(selected, [], {}, host.root / "plugins.json", {}, {})
    run, write = host.run, host.write
    interrupted = False
    remaining = 20

    def fail_create(arguments: Sequence[str], **kwargs: Any) -> CompletedCommand:
        nonlocal interrupted, remaining
        result = run(arguments, **kwargs)
        if "--no-start" in arguments and not interrupted:
            interrupted = True
            if failure == "budget-exhausted":
                remaining = 0
            else:
                raise OSError("consumer replacement interrupted")
        return result

    def fail_unit(path: Path, raw: bytes, mode: int) -> None:
        nonlocal interrupted
        if path.parent == host.units and path.name.startswith("lyraflock-entry-") and not interrupted:
            interrupted = True
            raise OSError("consumer replacement interrupted")
        write(path, raw, mode)

    host.calls.clear()
    def apply(forward: bool, path: Path, target: dict[str, Any]) -> None:
        update.apply(host.root, forward=forward, budget=lambda: remaining, node=path,
                     expected=target["configuration_digest"], runner=host)
    for forward, path, target in ((True, candidate, proposed), (False, manifest, package)):
        if forward and failure not in {"none", "private-consumer"}:
            with monkeypatch.context() as patch:
                if failure in {"after-create", "budget-exhausted"}:
                    patch.setattr(host, "run", fail_create)
                else:
                    patch.setattr(node_transport, "replace_file", fail_unit)
                with pytest.raises((OSError, ValueError), match="consumer replacement interrupted|操作窗口"):
                    apply(forward, path, target)
            remaining = 20
        apply(forward, path, target)
        assert node_services.manage_node_services(path, "status", runner=host)["exit_code"] == 0
        assert host.container is not None and host.container["Id"] != baseline["example", "gateway"]["Id"]
        assert host.container["Image"] == (revised if forward else spec)["services"]["gateway"]["image"]
        expected_restart = "unless-stopped" if failure == "private-consumer" else "no"
        assert host.container["HostConfig"]["RestartPolicy"]["Name"] == expected_restart
        for service in ("peer", "db"):
            assert host.containers["example", service] == baseline["example", service]
    for command in host.calls:
        if command[:2] == ("docker", "compose"):
            assert command[-1] == "gateway" and "--no-deps" in command
            assert ("--force-recreate" in command) is ("--no-start" in command or failure == "private-consumer")
        if command[:2] == ("systemctl", "stop"):
            assert command[-1].startswith("lyraflock-entry-") and command[-1] != peer_unit
        assert command != ("systemctl", "start", peer_unit)
        if command[:2] == ("docker", "stop"):
            assert command[-1] not in {baseline["example", service]["Id"] for service in ("peer", "db")}
        assert command[:2] != ("systemctl", "restart")


def test_unused_network_declaration_does_not_lose_retired_mss_ownership(host: Host) -> None:
    """新入口没有连接旧网桥时，未使用的 Compose 网络声明不能掩盖旧规则退役。"""
    manifest = _manifest(host)
    node_services.manage_node_services(manifest, "apply", runner=host)
    host.network("replacement", subnet="172.29.45.0/24")
    _manifest(host, network="replacement", unused_network="application")
    assert node_services.manage_node_services(manifest, "apply", runner=host)["exit_code"] == 0
    assert len(host.rules) == 1 and "172.29.45.0/24" in host.rules[0]


def test_same_name_network_replacement_preserves_previous_ownership(
    host: Host, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """同名网桥换绑不能覆盖旧规则唯一登记；拒绝发布并保留可核查的原身份。"""
    manifest = _manifest(host)
    node_services.manage_node_services(manifest, "apply", runner=host)
    record = next(host.units.glob("*.json"))
    previous = json.loads(record.read_bytes())["binding"]
    original = host.run

    def replace_network(arguments: Sequence[str], **kwargs: Any) -> CompletedCommand:
        if host_command(arguments)[:2] == ("docker", "compose") and "create" in arguments:
            host.networks["application"]["Id"] = "f" * 64
            host.networks["application"]["IPAM"]["Config"] = [{"Subnet": "172.29.45.0/24"}]
        return original(arguments, **kwargs)

    monkeypatch.setattr(host, "run", replace_network)
    with pytest.raises(ValueError, match="network_identity_changed"):
        node_services.manage_node_services(manifest, "apply", runner=host)
    assert json.loads(record.read_bytes())["binding"] == previous
    assert len(host.rules) == 1 and "172.29.44.0/24" in host.rules[0]
    assert host.container is not None and not host.container["State"]["Running"]


@pytest.mark.parametrize("missing_unit", ["entry", "protection"])
def test_missing_startup_material_is_not_reported_aligned(host: Host, missing_unit: str) -> None:
    """已经运行的容器不能掩盖重启后缺失的入口或保护单元。"""
    manifest = _manifest(host)
    node_services.manage_node_services(manifest, "apply", runner=host)
    pattern = "lyraflock-entry-*.service" if missing_unit == "entry" else "lyraflock-transport-*.service"
    next(host.units.glob(pattern)).unlink()
    assert node_services.manage_node_services(manifest, "status", runner=host)["exit_code"] == 1


def test_untrusted_interpreter_is_rejected_before_entry_changes(host: Host, monkeypatch: pytest.MonkeyPatch) -> None:
    """宿主启动程序沿正式安装器的解释器合同核验，不能固定可被普通用户替换的 Python。"""
    manifest = _manifest(host)

    def untrusted(_root: Path) -> Path:
        raise runtime.EdgeSecurityError("解释器不受 root 控制")

    monkeypatch.setattr(install, "require_host_python_executable", untrusted)
    with pytest.raises(runtime.EdgeSecurityError, match="root"):
        node_services.manage_node_services(manifest, "apply", runner=host)
    assert not host.events and not list(host.units.iterdir())


@pytest.mark.parametrize("disabled_unit", ["entry", "protection"])
def test_disabled_startup_unit_is_not_reported_aligned(host: Host, disabled_unit: str) -> None:
    """当前存活不能代替 Docker 重启后的启动关系，禁用的单元须报告未对齐。"""
    manifest = _manifest(host)
    node_services.manage_node_services(manifest, "apply", runner=host)
    pattern = "lyraflock-entry-*.service" if disabled_unit == "entry" else "lyraflock-transport-*.service"
    host.run(("systemctl", "disable", next(host.units.glob(pattern)).name))
    assert node_services.manage_node_services(manifest, "status", runner=host)["exit_code"] == 1


def test_temporary_enablement_does_not_prove_boot_persistence(host: Host, monkeypatch: pytest.MonkeyPatch) -> None:
    """仅在当前开机有效的 enable 回执不能证明宿主下次启动会恢复入口保护。"""
    manifest = _manifest(host)
    node_services.manage_node_services(manifest, "apply", runner=host)
    original = host.run

    def runtime_enabled(arguments: Sequence[str], **kwargs: Any) -> CompletedCommand:
        if host_command(arguments)[:2] == ("systemctl", "is-enabled"):
            return CompletedCommand(tuple(arguments), 0, "enabled-runtime\n", "")
        return original(arguments, **kwargs)

    monkeypatch.setattr(host, "run", runtime_enabled)
    assert node_services.manage_node_services(manifest, "status", runner=host)["exit_code"] == 1


@pytest.mark.parametrize("retirement", ["remove", "private"])
def test_registration_retirement_confirms_directory_deletion_on_fresh_retries(
    host: Host, monkeypatch: pytest.MonkeyPatch, retirement: str,
) -> None:
    """退役须确认最后删除的目录持久性；新对象重试已缺席的登记也不能跳过确认。"""
    manifest = _manifest(host)
    assert node_services.manage_node_services(manifest, "apply", runner=host)["exit_code"] == 0
    record = next(host.units.glob("*.json"))
    unrelated = host.units / "another-transport.json"
    unrelated.write_bytes(b"another registration")
    if retirement == "private":
        _manifest(host, public=False)
    identity = host.units.stat()
    original_sync = os.fsync
    confirmations = 0

    def sync(descriptor: int) -> None:
        nonlocal confirmations
        observed = os.fstat(descriptor)
        if (observed.st_dev, observed.st_ino) == (identity.st_dev, identity.st_ino):
            confirmations += 1
            if confirmations <= 2:
                raise OSError("registration directory synchronization interrupted")
        original_sync(descriptor)

    monkeypatch.setattr(os, "fsync", sync)
    for _ in range(2):
        with pytest.raises(OSError, match="registration directory synchronization interrupted"):
            node_services.manage_node_services(manifest, "remove" if retirement == "remove" else "apply", runner=host)
        assert not record.exists() and not host.rules
        assert set(host.units.iterdir()) == {unrelated}
        assert unrelated.read_bytes() == b"another registration"
    assert confirmations == 2
    assert node_services.manage_node_services(
        manifest, "remove" if retirement == "remove" else "apply", runner=host,
    )["exit_code"] == 0
    assert confirmations == 3 and unrelated.read_bytes() == b"another registration"
