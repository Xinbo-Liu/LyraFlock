"""公开容器只在归属与 MSS 均闭合时启动；撤销不能把未知消费者当成已停止。"""

from __future__ import annotations

import copy
import ipaddress
import json
import subprocess
import time
from collections.abc import Sequence
from pathlib import Path
from typing import Any
from unittest.mock import Mock

import pytest

from scripts.operations.edge_security import compose_runtime as transport
from scripts.operations.edge_security import runtime

UNIT = "lyraflock-example-gateway.service"
CID = "c" * 64
NETWORK = "a" * 64


@pytest.fixture
def binding() -> dict[str, Any]:
    """单个公开入口的冻结登记；运行事实由独立 Docker 替身提供。"""
    return {
        "schema": transport.SCHEMA,
        "docker_engine": {"endpoint": "unix:///run/green.sock", "systemd_unit": "green.service", "engine_id": "test"},
        "control_path": ["/usr/sbin", "/usr/bin"],
        "networks": {"application": {"id": NETWORK, "subnet": "172.29.44.0/24", "labels": {"owner": "run"}}},
        "services": {UNIT: {"project": "example", "service": "gateway", "container_id": CID,
                            "image_id": "sha256:" + "b" * 64,
                            "labels": {"com.docker.compose.project": "example",
                                       "com.docker.compose.service": "gateway", "owner": "run"},
                            "networks": ["application"],
                            "ports": {"8080/tcp": [{"HostIp": "192.0.2.10", "HostPort": "8443"}]}}},
    }



def test_frozen_binding_requires_one_schema_and_an_explicit_engine(binding: dict[str, Any]) -> None:
    with pytest.raises(runtime.EdgeSecurityError):
        transport.validate_binding({**binding, "schema": "lyraflockComposeTransport/v1"})
    del binding["docker_engine"]
    with pytest.raises(runtime.EdgeSecurityError):
        transport.validate_binding(binding)


def host_command(arguments: Sequence[str]) -> tuple[str, ...]:
    command = tuple(arguments)
    if command[0] == "docker":
        assert command[1:3] == ("--host", "unix:///run/green.sock")
        return ("docker", *command[3:])
    return command


class Host:
    """保存可改变的宿主事实，所有命令经真实运行层决策后才到达替身。"""

    def __init__(self) -> None:
        self.network: dict[str, Any] = {
            "Id": NETWORK, "Name": "application", "Driver": "bridge", "Internal": False, "EnableIPv6": False,
            "Labels": {"owner": "run", "unrelated": "retained"},
            "IPAM": {"Config": [{"Subnet": "172.29.44.0/24", "Gateway": "172.29.44.1"}]},
            "Containers": {},
        }
        self.container: dict[str, Any] = {
            "Id": CID, "Image": "sha256:" + "b" * 64,
            "Config": {"Labels": {"com.docker.compose.project": "example", "com.docker.compose.service": "gateway",
                                  "owner": "run", "com.docker.compose.version": "2"}},
            "HostConfig": {"RestartPolicy": {"Name": "no", "MaximumRetryCount": 0},
                           "PortBindings": {"8080/tcp": [{"HostIp": "192.0.2.10", "HostPort": "8443"}]}},
            "State": {"Running": False, "Paused": False, "Restarting": False},
            "NetworkSettings": {"Networks": {"application": {"NetworkID": NETWORK}}},
        }
        self.service_ids = [CID]
        self.exact_ids = [CID]
        self.calls: list[tuple[str, ...]] = []
        self.stop_effective = True
        self.timeouts: list[float | None] = []

    def run(
        self, arguments: Sequence[str], *, control_path: Sequence[Path], timeout_seconds: float | None = None,
    ) -> subprocess.CompletedProcess[str]:
        assert tuple(control_path) == (Path("/usr/sbin"), Path("/usr/bin"))
        command = host_command(arguments)
        self.calls.append(command)
        self.timeouts.append(timeout_seconds)
        if command[:2] == ("docker", "ps"):
            identifiers = self.exact_ids if command[-1] == "id=" + CID else self.service_ids
            return subprocess.CompletedProcess(command, 0, "\n".join(identifiers), "")
        if command == ("docker", "network", "inspect", NETWORK):
            return subprocess.CompletedProcess(command, 0, json.dumps([self.network]), "")
        if command == ("docker", "container", "inspect", CID):
            return subprocess.CompletedProcess(command, 0, json.dumps([self.container]), "")
        if command == ("docker", "stop", "--timeout", "15", CID):
            if self.stop_effective:
                self.container["State"].update(Running=False, Paused=False, Restarting=False)
            return subprocess.CompletedProcess(command, 0, CID, "")
        if command in (("docker", "start", "--attach", CID), ("docker", "attach", CID)):
            return subprocess.CompletedProcess(command, 0, None, None)
        raise AssertionError(command)


@pytest.fixture
def host(monkeypatch: pytest.MonkeyPatch) -> Host:
    value = Host()
    monkeypatch.setattr(runtime, "_run", value.run)
    return value


@pytest.mark.parametrize("field,value", [
    ("control_path", ["/usr/bin", "/usr/bin"]),
    ("control_path", ["/usr/../bin"]),
    ("schema", "lyraflockComposeTransport/v0"),
    ("services", {}),
])
def test_binding_rejects_untrusted_execution_or_missing_consumers(
    binding: dict[str, Any], field: str, value: object,
) -> None:
    binding[field] = value
    with pytest.raises(runtime.EdgeSecurityError):
        transport.validate_binding(binding)


def test_binding_rejects_broadened_or_unrelated_mutation_scope(binding: dict[str, Any]) -> None:
    original = copy.deepcopy(binding)
    assert transport.validate_binding(binding) == original
    binding["services"][UNIT]["labels"]["com.docker.compose.project"] = "other"
    with pytest.raises(runtime.EdgeSecurityError):
        transport.validate_binding(binding)
    binding = copy.deepcopy(original)
    binding["networks"]["unused"] = {"id": "d" * 64, "subnet": "172.29.45.0/24", "labels": {"owner": "run"}}
    with pytest.raises(runtime.EdgeSecurityError):
        transport.validate_binding(binding)
    binding = copy.deepcopy(original)
    binding["services"][UNIT]["ports"]["8080/tcp"][0]["HostPort"] = ""
    with pytest.raises(runtime.EdgeSecurityError):
        transport.validate_binding(binding)


@pytest.mark.parametrize("field,value", [
    ("Id", "f" * 64), ("Labels", {"owner": "other"}), ("Internal", True),
    ("Driver", "macvlan"), ("EnableIPv6", True),
    ("IPAM", {"Config": [{"Subnet": "172.29.45.0/24"}]}),
])
def test_network_drift_prevents_rule_mutation(
    binding: dict[str, Any], host: Host, monkeypatch: pytest.MonkeyPatch, field: str, value: object,
) -> None:
    host.network[field] = value
    configure = Mock()
    monkeypatch.setattr(runtime, "configure_mss_clamp", configure)
    with pytest.raises(runtime.EdgeSecurityError):
        transport.configure(binding, "apply")
    configure.assert_not_called()


def test_rule_actions_use_the_verified_subnet_and_remove_only_after_stop(
    binding: dict[str, Any], host: Host, monkeypatch: pytest.MonkeyPatch,
) -> None:
    configure = Mock()
    monkeypatch.setattr(runtime, "configure_mss_clamp", configure)
    for action in ("apply", "check", "remove"):
        transport.configure(binding, action)
        configure.assert_called_with(ipaddress.IPv4Network("172.29.44.0/24"),
                                     control_path=(Path("/usr/sbin"), Path("/usr/bin")), action=action)
    configure.reset_mock()
    host.container["State"]["Running"] = True
    with pytest.raises(runtime.EdgeSecurityError, match="尚未停止"):
        transport.configure(binding, "remove")
    configure.assert_not_called()


@pytest.mark.parametrize("replacement", ["replacement", "label_drift", "duplicate"])
def test_remove_cannot_mistake_changed_or_duplicate_consumers_for_absence(
    binding: dict[str, Any], host: Host, monkeypatch: pytest.MonkeyPatch, replacement: str,
) -> None:
    host.service_ids = {"replacement": ["e" * 64], "label_drift": [], "duplicate": [CID, "e" * 64]}[replacement]
    configure = Mock()
    monkeypatch.setattr(runtime, "configure_mss_clamp", configure)
    with pytest.raises(runtime.EdgeSecurityError):
        transport.configure(binding, "remove")
    configure.assert_not_called()


def test_missing_consumer_removal_and_stop_are_idempotent_but_docker_failure_is_not_absence(
    binding: dict[str, Any], host: Host, monkeypatch: pytest.MonkeyPatch,
) -> None:
    host.service_ids = host.exact_ids = []
    configure = Mock()
    monkeypatch.setattr(runtime, "configure_mss_clamp", configure)
    transport.configure(binding, "remove")
    transport.stop_service(binding, UNIT)
    assert ("docker", "container", "inspect", CID) not in host.calls
    assert not any(command[:2] == ("docker", "stop") for command in host.calls)
    monkeypatch.setattr(runtime, "_run", Mock(side_effect=runtime.EdgeSecurityError("宿主控制命令失败")))
    configure.reset_mock()
    with pytest.raises(runtime.EdgeSecurityError, match="宿主控制命令失败"):
        transport.configure(binding, "remove")
    configure.assert_not_called()


@pytest.mark.parametrize("drift", ["restart", "ports", "image", "network"])
def test_start_rejects_runtime_drift(
    binding: dict[str, Any], host: Host, monkeypatch: pytest.MonkeyPatch, drift: str,
) -> None:
    monkeypatch.setattr(runtime, "configure_mss_clamp", Mock())
    if drift == "restart":
        host.container["HostConfig"]["RestartPolicy"]["Name"] = "unless-stopped"
    elif drift == "ports":
        host.container["HostConfig"]["PortBindings"]["8080/tcp"][0]["HostPort"] = "9443"
    elif drift == "image":
        host.container["Image"] = "sha256:" + "e" * 64
    elif drift == "network":
        host.container["NetworkSettings"]["Networks"]["application"]["NetworkID"] = "f" * 64
    with pytest.raises(runtime.EdgeSecurityError):
        transport.run_service(binding, UNIT)
    assert ("docker", "start", "--attach", CID) not in host.calls
    assert ("docker", "attach", CID) not in host.calls


def test_start_requires_mss_and_supports_an_unstarted_network_attachment(
    binding: dict[str, Any], host: Host, monkeypatch: pytest.MonkeyPatch,
) -> None:
    check = Mock(side_effect=runtime.EdgeSecurityError("MSS 缺失"))
    monkeypatch.setattr(runtime, "configure_mss_clamp", check)
    with pytest.raises(runtime.EdgeSecurityError, match="MSS 缺失"):
        transport.run_service(binding, UNIT)
    assert ("docker", "start", "--attach", CID) not in host.calls
    check.side_effect = None
    host.container["NetworkSettings"]["Networks"]["application"]["NetworkID"] = ""
    transport.run_service(binding, UNIT)
    assert host.calls[-1] == ("docker", "start", "--attach", CID)


def test_attach_preserves_the_container_started_by_compose(
    binding: dict[str, Any], host: Host, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(runtime, "configure_mss_clamp", Mock())
    host.container["State"]["Running"] = True
    transport.run_service(binding, UNIT)
    assert host.calls[-1] == ("docker", "attach", CID)
    assert not any(command[:2] in (("docker", "stop"), ("docker", "start")) for command in host.calls)


def test_remove_preserves_rules_for_another_running_network_consumer(
    binding: dict[str, Any], host: Host, monkeypatch: pytest.MonkeyPatch,
) -> None:
    foreign = "f" * 64
    host.network["Containers"] = {foreign: {"Name": "other-gateway"}}
    original = host.run

    def run(arguments: Sequence[str], *, control_path: Sequence[Path]) -> subprocess.CompletedProcess[str]:
        if host_command(arguments) == ("docker", "container", "inspect", foreign):
            return subprocess.CompletedProcess(arguments, 0, json.dumps([{"Id": foreign, "State": {"Running": True}}]))
        return original(arguments, control_path=control_path)

    monkeypatch.setattr(runtime, "_run", run)
    configure = Mock()
    monkeypatch.setattr(runtime, "configure_mss_clamp", configure)
    with pytest.raises(runtime.EdgeSecurityError, match="仍有运行容器"):
        transport.configure(binding, "remove")
    configure.assert_not_called()


@pytest.mark.parametrize("consumer,running", [("replacement", False), ("registered", True), ("foreign", True)])
def test_retired_binding_requires_every_actual_network_consumer_stopped(
    binding: dict[str, Any], host: Host, monkeypatch: pytest.MonkeyPatch, consumer: str, running: bool,
) -> None:
    identifier = CID if consumer == "registered" else "e" * 64 if consumer == "replacement" else "f" * 64
    host.network["Containers"] = {identifier: {"Name": consumer}}
    original = host.run

    def run(arguments: Sequence[str], *, control_path: Sequence[Path]) -> subprocess.CompletedProcess[str]:
        if host_command(arguments) == ("docker", "container", "inspect", identifier):
            return subprocess.CompletedProcess(arguments, 0,
                                               json.dumps([{"Id": identifier, "State": {"Running": running}}]))
        assert host_command(arguments)[:2] != ("docker", "ps")
        return original(arguments, control_path=control_path)

    monkeypatch.setattr(runtime, "_run", run)
    configure = Mock()
    monkeypatch.setattr(runtime, "configure_mss_clamp", configure)
    if running:
        with pytest.raises(runtime.EdgeSecurityError, match="运行容器"):
            transport.configure(binding, "remove", retired=True)
        configure.assert_not_called()
    else:
        transport.configure(binding, "remove", retired=True)
        configure.assert_called_once_with(ipaddress.IPv4Network("172.29.44.0/24"),
                                          control_path=(Path("/usr/sbin"), Path("/usr/bin")), action="remove")


def test_retired_removal_preserves_rules_when_actual_consumer_cannot_be_inspected(
    binding: dict[str, Any], host: Host, monkeypatch: pytest.MonkeyPatch,
) -> None:
    host.network["Containers"] = {CID: {"Name": "gateway"}}
    original = host.run

    def run(arguments: Sequence[str], *, control_path: Sequence[Path]) -> subprocess.CompletedProcess[str]:
        if host_command(arguments) == ("docker", "container", "inspect", CID):
            raise runtime.EdgeSecurityError("宿主控制命令失败")
        return original(arguments, control_path=control_path)

    monkeypatch.setattr(runtime, "_run", run)
    configure = Mock()
    monkeypatch.setattr(runtime, "configure_mss_clamp", configure)
    with pytest.raises(runtime.EdgeSecurityError, match="宿主控制命令失败"):
        transport.configure(binding, "remove", retired=True)
    configure.assert_not_called()


@pytest.mark.parametrize("action", ["apply", "check"])
def test_retired_authority_cannot_change_or_accept_an_active_binding(
    binding: dict[str, Any], monkeypatch: pytest.MonkeyPatch, action: Any,
) -> None:
    run = Mock()
    monkeypatch.setattr(runtime, "_run", run)
    with pytest.raises(runtime.EdgeSecurityError):
        transport.configure(binding, action, retired=True)
    run.assert_not_called()


@pytest.mark.parametrize("health", [None, "healthy"])
def test_wait_accepts_only_running_ready_service_with_remaining_command_budget(
    binding: dict[str, Any], host: Host, health: str | None,
) -> None:
    host.container["State"]["Running"] = True
    if health is not None:
        host.container["State"]["Health"] = {"Status": health}
    transport.wait_service(binding, UNIT)
    assert all(value is not None and 0 < value <= 30 for value in host.timeouts)


def test_wait_rejects_unhealthy_immediately_and_deadline_is_shared_across_reads(
    binding: dict[str, Any], host: Host, monkeypatch: pytest.MonkeyPatch,
) -> None:
    host.container["State"].update(Running=True, Health={"Status": "unhealthy"})
    sleep = Mock()
    monkeypatch.setattr(time, "sleep", sleep)
    with pytest.raises(runtime.EdgeSecurityError, match="健康检查失败"):
        transport.wait_service(binding, UNIT)
    sleep.assert_not_called()
    host.container["State"]["Health"]["Status"] = "starting"
    clock = iter((0.0, 1.0, 29.0, 29.0, 29.5, 30.0))
    monkeypatch.setattr(time, "monotonic", lambda: next(clock))
    with pytest.raises(runtime.EdgeSecurityError, match="启动窗口"):
        transport.wait_service(binding, UNIT)
    assert host.timeouts[-2:] == [29.0, 1.0]
    sleep.assert_called_once_with(0.5)


@pytest.mark.parametrize("timeout", [0, -1, float("nan"), float("inf"), True])
def test_host_command_rejects_invalid_deadline_before_execution(
    monkeypatch: pytest.MonkeyPatch, timeout: float,
) -> None:
    run = Mock()
    monkeypatch.setattr(subprocess, "run", run)
    with pytest.raises(runtime.EdgeSecurityError, match="正有限"):
        runtime._run(("docker", "ps"), control_path=(Path("/usr/bin"),), timeout_seconds=timeout)
    run.assert_not_called()


def test_host_attach_inherits_streams_and_queries_use_the_smaller_deadline(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(runtime, "resolve_host_control_executable",
                        lambda _environment, executable: Path("/usr/bin") / executable)
    run = Mock(return_value=subprocess.CompletedProcess([], 0, "", ""))
    monkeypatch.setattr(subprocess, "run", run)
    runtime._run(("docker", "attach", CID), control_path=(Path("/usr/bin"),))
    attach_options = dict(run.call_args.kwargs)
    assert attach_options["timeout"] is None
    assert attach_options["capture_output"] is False
    runtime._run(("docker", "ps"), control_path=(Path("/usr/bin"),), timeout_seconds=0.25)
    query_options = dict(run.call_args.kwargs)
    assert query_options["timeout"] == 0.25
    assert query_options["capture_output"] is True


@pytest.mark.parametrize("effective", [True, False])
def test_stop_still_closes_ingress_when_mss_is_unavailable_and_verifies_the_result(
    binding: dict[str, Any], host: Host, monkeypatch: pytest.MonkeyPatch, effective: bool,
) -> None:
    host.container["State"]["Running"] = True
    host.stop_effective = effective
    configure = Mock(side_effect=runtime.EdgeSecurityError("MSS 缺失"))
    monkeypatch.setattr(runtime, "configure_mss_clamp", configure)
    if effective:
        transport.stop_service(binding, UNIT)
    else:
        with pytest.raises(runtime.EdgeSecurityError, match="仍在运行"):
            transport.stop_service(binding, UNIT)
    configure.assert_not_called()
    assert ("docker", "stop", "--timeout", "15", CID) in host.calls


@pytest.mark.parametrize("state", ["Paused", "Restarting"])
def test_unavailable_registered_entry_can_stop_before_its_protection_is_removed(
    binding: dict[str, Any], host: Host, monkeypatch: pytest.MonkeyPatch, state: str,
) -> None:
    """不可用状态阻止接管和就绪，但同一完整身份仍能被停止并在回读后回收规则。"""
    host.container["State"].update(Running=True)
    host.container["State"][state] = True
    configure = Mock()
    monkeypatch.setattr(runtime, "configure_mss_clamp", configure)
    with pytest.raises(runtime.EdgeSecurityError, match="暂停或重启"):
        transport.run_service(binding, UNIT)
    with pytest.raises(runtime.EdgeSecurityError, match="暂停或重启"):
        transport.wait_service(binding, UNIT)
    configure.reset_mock()
    with pytest.raises(runtime.EdgeSecurityError, match="尚未停止"):
        transport.configure(binding, "remove")
    configure.assert_not_called()
    assert not any(command[:2] in (("docker", "start"), ("docker", "attach")) for command in host.calls)
    transport.stop_service(binding, UNIT)
    assert ("docker", "stop", "--timeout", "15", CID) in host.calls
    transport.configure(binding, "remove")
    assert configure.call_args.kwargs["action"] == "remove"


def test_cli_rejects_unit_misuse_without_exposing_binding_data(
    binding: dict[str, Any], monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setattr(transport, "load_binding", lambda _path: binding)
    configure = Mock()
    monkeypatch.setattr(transport, "configure", configure)
    assert transport.main(["--binding", "/private/runtime.json", "remove", "--unit", UNIT]) == 2
    configure.assert_not_called()
    assert "/private/runtime.json" not in capsys.readouterr().err
