"""宿主维护前真实 Docker 读边界的绑定拒绝，不使用真实业务服务或停止动作。"""

import json
import subprocess
from collections.abc import Sequence
from dataclasses import replace
from pathlib import Path

import pytest

from agent_contracts.deployment.container_application import (
    ContainerApplicationRuntimeBindingV4,
    application_container_configuration_digest_v1,
)
from knowledge_base.adapters.execution.deployment_paths import DeploymentPathsV1
from knowledge_base.adapters.governance.application_lifecycle import (
    ApplicationContainersV1,
    inspect_bound_application_v1,
)
from runtime_control.docker import PosixBoundedDockerExecutorV1
from tests.unit.host_runtime.knowledge_base.execution._deployment_paths_test_support import isolated_paths
from tests.unit.host_runtime.knowledge_base.governance._application_lifecycle_test_support import _binding, _rows

__all__ = ["isolated_paths"]


@pytest.mark.parametrize("defect", (
    "none", "changed_mount", "mount_order", "registered_temporary_layout", "registered_multiple_bindings",
))
def test_application_inspection_binds_original_configuration_and_mounts(
    isolated_paths: DeploymentPathsV1, defect: str,
) -> None:
    """已登记启动、临时目录、日志及多个入口可用；挂载顺序无关，配置漂移在停止意图前拒绝。"""
    binding = _binding(isolated_paths)
    installation = binding.installation
    assert isinstance(installation, ContainerApplicationRuntimeBindingV4)
    rows = json.loads(json.dumps(_rows(binding, isolated_paths)))
    if defect == "registered_temporary_layout":
        rows[0]["Mounts"].append({"Type": "tmpfs", "Destination": "/var/cache/application", "RW": True})
        rows[0]["HostConfig"]["LogConfig"]["Config"] = {"max-size": "32m", "max-file": "3", "compress": "false"}
        binding = replace(binding, installation=replace(installation,
            backend_configuration_digest=application_container_configuration_digest_v1(rows[0])))
    elif defect == "registered_multiple_bindings":
        rows[1]["HostConfig"]["PortBindings"]["8080/tcp"] = [
            {"HostIp": "198.51.100.8", "HostPort": "24402"},
            {"HostIp": "198.51.100.9", "HostPort": "24403"},
        ]
        binding = replace(binding, installation=replace(installation,
            gateway_configuration_digest=application_container_configuration_digest_v1(rows[1])))
    calls: list[tuple[str, ...]] = []

    def command(arguments: Sequence[str], timeout: int, check: bool) -> subprocess.CompletedProcess[str]:
        """只模拟 Docker 读取，不调用停止或启动命令。"""
        assert timeout == 30 and check is False
        calls.append(tuple(arguments))
        if arguments[1] == "ps":
            output = rows[0 if arguments[-3].endswith("=backend") else 1]["Id"] + "\n"
        else:
            assert arguments[1] == "inspect"
            if defect == "mount_order":
                for row in rows:
                    if row["Id"] == arguments[2]:
                        row["Mounts"].reverse()
            output = json.dumps([next(row for row in rows if row["Id"] == arguments[2])])
        return subprocess.CompletedProcess(arguments, 0, output, "")

    docker = PosixBoundedDockerExecutorV1(docker_binary=Path("/usr/bin/docker"), command_runner=command)
    original = inspect_bound_application_v1(binding, deployment_paths=isolated_paths, docker=docker)
    assert original.backend.status == "running"
    if defect == "mount_order":
        assert inspect_bound_application_v1(binding, deployment_paths=isolated_paths, docker=docker) == original
    if defect in {"changed_mount", "registered_temporary_layout", "registered_multiple_bindings"}:
        if defect == "registered_multiple_bindings":
            rows[1]["HostConfig"]["PortBindings"]["8080/tcp"][1]["HostPort"] = "24404"
        else:
            rows[0]["Mounts"].append({"Type": "bind",
                                      "Source": (Path(installation.application_root) / "extra.json").as_posix(),
                                      "Destination": "/app/extra.json", "RW": False})
        with pytest.raises(ValueError, match="application_lifecycle_identity_changed"):
            inspect_bound_application_v1(binding, deployment_paths=isolated_paths, docker=docker)
        assert all(call[1] in {"ps", "inspect"} for call in calls)


@pytest.mark.parametrize("defect", (
    "none", "other_instance", "duplicate_consumer", "wrong_image", "wrong_volume", "writable_lock",
    "without_runtime_lock", "privileged", "cross_run_config", "wrong_port", "interface_binding", "invalid_host_ip",
))
def test_application_inspection_uses_exact_original_instances_and_mounts(
    isolated_paths: DeploymentPathsV1, defect: str,
) -> None:
    """同名服务、镜像标签、另一个卷和原锁遗漏均在停止任何容器前拒绝。"""
    binding = _binding(isolated_paths)
    installation = binding.installation
    assert isinstance(installation, ContainerApplicationRuntimeBindingV4)
    backend, gateway = _rows(binding, isolated_paths)
    # JSON 往返使测试端口与 Docker wire 一致；每项缺陷仅改一项实际观察。
    rows = json.loads(json.dumps([backend, gateway]))
    if defect == "other_instance":
        rows[0]["Id"] = "9" * 64
    elif defect == "wrong_image":
        rows[0]["Image"] = "sha256:" + "9" * 64
    elif defect == "wrong_volume":
        rows[0]["Mounts"][1]["Source"] = str(Path(installation.application_root) / "other-instance")
    elif defect == "writable_lock":
        rows[0]["Mounts"][3]["RW"] = True
    elif defect == "without_runtime_lock":
        rows[0]["Config"]["Cmd"] = ["start.py"]
    elif defect == "privileged":
        rows[0]["HostConfig"]["Privileged"] = True
    elif defect == "cross_run_config":
        rows[0]["Mounts"].append({
            "Type": "bind", "Source": "/srv/original/config", "Destination": "/config", "RW": False,
        })
    elif defect == "wrong_port":
        rows[1]["HostConfig"]["PortBindings"]["8080/tcp"][0]["HostPort"] = "24403"
    elif defect == "interface_binding":
        rows[1]["HostConfig"]["PortBindings"]["8080/tcp"][0]["HostIp"] = "10.0.0.52"
    elif defect == "invalid_host_ip":
        rows[1]["HostConfig"]["PortBindings"]["8080/tcp"][0]["HostIp"] = "gateway.invalid"
    calls: list[tuple[str, ...]] = []

    def command(arguments: Sequence[str], timeout: int, check: bool) -> subprocess.CompletedProcess[str]:
        assert timeout == 30 and check is False
        calls.append(tuple(arguments))
        if arguments[1] == "ps":
            assert "--all" in arguments and "--no-trunc" in arguments
            full_id = (
                installation.backend_container_id if arguments[-3].endswith("=backend")
                else installation.gateway_container_id
            )
            output = full_id + "\n" + ("9" * 64 + "\n" if defect == "duplicate_consumer" else "")
        else:
            assert arguments[1] == "inspect" and len(arguments[2]) == 64
            output = json.dumps([rows[0] if arguments[2] == installation.backend_container_id else rows[1]])
        return subprocess.CompletedProcess(arguments, 0, output, "")

    docker = PosixBoundedDockerExecutorV1(docker_binary=Path("/usr/bin/docker"), command_runner=command)
    if defect == "none":
        result = inspect_bound_application_v1(binding, deployment_paths=isolated_paths, docker=docker)
        assert isinstance(result, ApplicationContainersV1)
        assert result.backend.container_id == installation.backend_container_id
        assert result.gateway.container_id == installation.gateway_container_id
        assert result.backend.status == "running"
        assert len(calls) == 4
    else:
        with pytest.raises(ValueError):
            inspect_bound_application_v1(binding, deployment_paths=isolated_paths, docker=docker)
    assert all(call[1] in {"inspect", "ps"} for call in calls)
