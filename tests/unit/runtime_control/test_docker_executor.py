"""验证通用 Docker 执行器对无网络与静态地址的精确 create/inspect 合同。"""

from __future__ import annotations

import copy
import json
import os
import subprocess
from collections.abc import Sequence
from dataclasses import replace
from decimal import localcontext
from pathlib import Path
from types import SimpleNamespace

import pytest

from agent_contracts.deployment.runtime_layout import HOST_CONTROL_SECURE_PATH_V1
from runtime_control import docker as docker_module
from runtime_control.docker import (
    DockerBindMountV1,
    DockerClientEnvironmentV1,
    DockerContainerLifecycleV1,
    DockerContainerSpecV1,
    DockerEntrypointResolutionV1,
    DockerExecutionGuardV1,
    DockerExecutorFailure,
    DockerNetworkPlanV1,
    DockerTmpfsModeV1,
    DockerTmpfsMountV1,
    DockerTmpfsOptionV1,
    DockerTmpfsTargetV1,
    PosixBoundedDockerExecutorV1,
    docker_cpu_nano_v1,
)

_DOCKER = Path("/usr/bin/docker")
_CONTAINER_ID = "c" * 64


@pytest.mark.parametrize("returncode,stdout,stderr,expected", [
    (0, "", "verified", None),
    (0, "valid", "", None),
    (0, "x" * 9, "", "container_output_invalid"),
    (0, "", "文" * 3, "container_output_invalid"),
    (1, "", "daemon failed", "container_output_unavailable"),
])
def test_container_output_separates_vendor_stderr_and_bounds_both_streams(
    returncode: int, stdout: str, stderr: str, expected: str | None,
) -> None:
    """验签成功可以带 stderr；双流分别按字节受限，Docker 读取失败仍拒绝。"""
    calls: list[tuple[str, ...]] = []

    def run(arguments: Sequence[str], _timeout: int, _check: bool) -> subprocess.CompletedProcess[str]:
        calls.append(tuple(arguments))
        return subprocess.CompletedProcess(arguments, returncode, stdout, stderr)

    executor = PosixBoundedDockerExecutorV1(docker_binary=_DOCKER, command_runner=run)
    if expected is None:
        assert executor.read_output(_CONTAINER_ID, maximum_stream_bytes=8) == (stdout, stderr)
        if stderr:
            with pytest.raises(DockerExecutorFailure, match="container_output_unavailable"):
                executor.read_stdout(_CONTAINER_ID)
    else:
        with pytest.raises(DockerExecutorFailure, match=expected):
            executor.read_output(_CONTAINER_ID, maximum_stream_bytes=8)
    assert all(command == (str(_DOCKER), "logs", _CONTAINER_ID) for command in calls)


@pytest.mark.parametrize("at_limit", [False, True])
def test_continuously_readable_command_output_yields_or_rejects_at_the_existing_limit(
    at_limit: bool,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """持续输出每次只读一块，让事件循环检查生命周期；越界时立即拒绝。"""

    limit = docker_module._MAXIMUM_COMMAND_OUTPUT_BYTES  # noqa: SLF001
    output = bytearray(b"x" * limit if at_limit else b"")
    reads = 0

    def read_output(_descriptor: int, _size: int) -> bytes:
        nonlocal reads
        reads += 1
        assert reads == 1, "持续读取没有交还事件循环"
        return b"x"

    monkeypatch.setattr(os, "read", read_output)
    if at_limit:
        with pytest.raises(DockerExecutorFailure, match="output_invalid"):
            docker_module._read_command_stream_v1(123, output)  # noqa: SLF001
        assert len(output) == limit
    else:
        assert docker_module._read_command_stream_v1(123, output) is True  # noqa: SLF001
        assert output == b"x"


@pytest.mark.parametrize("capabilities,allowed", [
    (["CAP_DAC_OVERRIDE"], True), (["DAC_OVERRIDE"], True),
    ([], False), (["CAP_DAC_OVERRIDE", "CAP_SYS_ADMIN"], False),
])
def test_inspect_normalizes_daemon_capability_names_without_granting_extra_permissions(
    capabilities: list[str], allowed: bool,
) -> None:
    """真实 Docker 返回 CAP_ 前缀；缺失清理权限或扩大权限仍拒绝启动。"""
    spec = replace(_network_none_spec_v1(), uid=0, gid=0, added_capabilities=("DAC_OVERRIDE",))
    document = _inspect_document_v1(spec)
    host_config = document["HostConfig"]
    assert isinstance(host_config, dict)
    host_config["CapAdd"] = capabilities
    executor = PosixBoundedDockerExecutorV1(
        docker_binary=_DOCKER,
        command_runner=lambda arguments, *_args: subprocess.CompletedProcess(arguments, 0, json.dumps([document]), ""),
    )
    if allowed:
        executor.verify_created(_CONTAINER_ID, spec)
    else:
        with pytest.raises(DockerExecutorFailure, match="container_profile_mismatch"):
            executor.verify_created(_CONTAINER_ID, spec)


def _network_none_spec_v1() -> DockerContainerSpecV1:
    return DockerContainerSpecV1(
        image_reference="registry.invalid/worker@sha256:" + "a" * 64,
        entrypoint=("/usr/local/bin/worker", "once"),
        uid=10020,
        gid=10020,
        cpu_limit="1",
        memory_limit="64MiB",
        pids_limit=32,
        tmpfs_mounts=(
            DockerTmpfsMountV1(
                target=DockerTmpfsTargetV1.TEMPORARY,
                size_mib=64,
                uid=10020,
                gid=10020,
                mode=DockerTmpfsModeV1.OWNER_ONLY,
                options=(
                    DockerTmpfsOptionV1.NODEV,
                    DockerTmpfsOptionV1.NOEXEC,
                    DockerTmpfsOptionV1.NOSUID,
                ),
            ),
        ),
        labels={"owner": "parent-content"},
        managed_label_fields=frozenset({"owner"}),
        mounts=(),
        environment=(("WORK_MODE", "parent-content"),),
        single_environment_keys=frozenset({"WORK_MODE"}),
        forbidden_environment_keys=frozenset({"NVIDIA_VISIBLE_DEVICES"}),
        network_plan=DockerNetworkPlanV1.none_v1(),
    )


def _inspect_document_v1(spec: DockerContainerSpecV1) -> dict[str, object]:
    return {
        "Id": _CONTAINER_ID,
        "Path": spec.entrypoint[0],
        "Args": list(spec.entrypoint[1:]),
        "Config": {
            "Image": spec.image_reference,
            "User": f"{spec.uid}:{spec.gid}",
            "Entrypoint": [spec.entrypoint[0]],
            "Cmd": list(spec.entrypoint[1:]),
            "Labels": dict(spec.labels),
            "Env": [f"{key}={value}" for key, value in spec.environment],
        },
        "State": {
            "Status": "created",
            "Running": False,
            "Pid": 0,
            "ExitCode": 0,
            "OOMKilled": False,
            "Error": "",
        },
        "HostConfig": {
            "AutoRemove": False,
            "ReadonlyRootfs": True,
            "Privileged": False,
            "CapDrop": ["ALL"],
            "SecurityOpt": ["no-new-privileges"],
            "NanoCpus": 1_000_000_000,
            "Memory": 64 * (1 << 20),
            "PidsLimit": 32,
            "Init": True,
            "RestartPolicy": {"Name": "no", "MaximumRetryCount": 0},
            "LogConfig": {
                "Type": "local",
                "Config": {"max-size": "20m", "max-file": "5"},
            },
            "NetworkMode": "none",
            "Runtime": "runc",
            "Tmpfs": {mount.target.value: mount.create_option_v1 for mount in spec.tmpfs_mounts},
            "PortBindings": {},
            "Devices": [],
            "DeviceRequests": [],
        },
        "Mounts": [],
        "NetworkSettings": {"Networks": {"none": {"IPAMConfig": None, "IPAddress": ""}}},
    }


def _image_inspect_document_v1(
    spec: DockerContainerSpecV1,
    *,
    volumes: dict[str, dict[str, object]] | None = None,
) -> dict[str, object]:
    return {
        "Architecture": "amd64",
        "Config": {"Volumes": volumes},
        "Id": "sha256:" + "b" * 64,
        "Os": "linux",
        "RepoDigests": [spec.image_reference],
    }


def test_network_none_create_and_inspect_are_exact() -> None:
    """验证无网络容器的创建参数与回读网络事实完全一致。"""
    spec = _network_none_spec_v1()
    inspected = _inspect_document_v1(spec)

    def run(
        arguments: Sequence[str],
        _timeout_seconds: int,
        _check: bool,
    ) -> subprocess.CompletedProcess[str]:
        if arguments[1:3] == ("image", "inspect"):
            return subprocess.CompletedProcess(
                arguments,
                0,
                stdout=json.dumps([_image_inspect_document_v1(spec)]),
                stderr="",
            )
        if arguments[1] == "create":
            return subprocess.CompletedProcess(
                arguments,
                0,
                stdout=_CONTAINER_ID + "\n",
                stderr="",
            )
        assert tuple(arguments) == (str(_DOCKER), "inspect", _CONTAINER_ID)
        return subprocess.CompletedProcess(
            arguments,
            0,
            stdout=json.dumps([inspected]),
            stderr="",
        )

    executor = PosixBoundedDockerExecutorV1(
        docker_binary=_DOCKER,
        command_runner=run,
    )
    assert executor.client_environment_v1 is DockerClientEnvironmentV1.LOCAL_UNIX_SOCKET
    command = executor.create_command(spec)
    assert command[2:10] == (
        "--pull",
        "never",
        "--log-driver",
        "local",
        "--log-opt",
        "max-size=20m",
        "--log-opt",
        "max-file=5",
    )
    network_index = command.index("--network")
    assert command[network_index : network_index + 2] == ("--network", "none")
    assert "--ip" not in command
    assert executor.verify_networks(spec.network_plan) is True
    assert executor.create(spec) == _CONTAINER_ID
    executor.verify_created(_CONTAINER_ID, spec)

    drifted = copy.deepcopy(inspected)
    drifted["NetworkSettings"] = {"Networks": {}}
    inspected.clear()
    inspected.update(drifted)
    with pytest.raises(DockerExecutorFailure, match="container_profile_mismatch"):
        executor.verify_created(_CONTAINER_ID, spec)

    anonymous_volume = _inspect_document_v1(spec)
    anonymous_volume["Mounts"] = [
        {
            "Type": "volume",
            "Source": "/var/lib/docker/volumes/anonymous/_data",
            "Destination": "/declared-by-image",
            "RW": True,
            "Propagation": "",
        }
    ]
    inspected.clear()
    inspected.update(anonymous_volume)
    with pytest.raises(DockerExecutorFailure, match="container_profile_mismatch"):
        executor.verify_created(_CONTAINER_ID, spec)

    running = _inspect_document_v1(spec)
    # 负向类型测试：故意篡改 inspect JSON 的状态字段。
    running["State"]["Status"] = "running"  # type: ignore[index]
    inspected.clear()
    inspected.update(running)
    with pytest.raises(DockerExecutorFailure, match="container_profile_mismatch"):
        executor.verify_created(_CONTAINER_ID, spec)


@pytest.mark.parametrize(
    ("source", "target"),
    [
        (Path("/run/docker.sock"), "/safe-target"),
        (Path("/var/run/docker.sock"), "/safe-target"),
        (Path("/safe-source"), "/run/docker.sock"),
        (Path("/safe-source"), "/var/run/docker.sock"),
    ],
)
def test_bind_mount_rejects_every_registered_docker_socket_alias(
    source: Path,
    target: str,
) -> None:
    """业务 bind mount 复用 Docker client 的 socket 别名闭集，不维护第二份路径列表。"""

    with pytest.raises(ValueError, match="Docker bind mount 无效"):
        DockerBindMountV1(source=source, target=target, writable=False)


@pytest.mark.parametrize("coverage", ("missing", "bind", "tmpfs"))
def test_create_requires_every_image_volume_target_to_be_explicitly_covered(coverage: str) -> None:
    """镜像 VOLUME 只能由同目标 bind/tmpfs 覆盖，未覆盖时不得调用 create。"""

    spec = _network_none_spec_v1()
    declared_target = "/uncovered"
    if coverage == "bind":
        declared_target = "/input"
        spec = replace(
            spec,
            mounts=(DockerBindMountV1(source=Path("/run/worker/input"), target=declared_target, writable=False),),
        )
    elif coverage == "tmpfs":
        declared_target = "/tmp"
    commands: list[tuple[str, ...]] = []

    def run(
        arguments: Sequence[str],
        _timeout_seconds: int,
        _check: bool,
    ) -> subprocess.CompletedProcess[str]:
        command = tuple(arguments)
        commands.append(command)
        if command[1:3] == ("image", "inspect"):
            image = _image_inspect_document_v1(spec, volumes={declared_target: {}})
            return subprocess.CompletedProcess(command, 0, json.dumps([image]), "")
        return subprocess.CompletedProcess(command, 0, _CONTAINER_ID + "\n", "")

    executor = PosixBoundedDockerExecutorV1(docker_binary=_DOCKER, command_runner=run)
    if coverage == "missing":
        with pytest.raises(DockerExecutorFailure, match="container_profile_mismatch"):
            executor.create(spec)
        assert [command[1] for command in commands] == ["image"]
    else:
        assert executor.create(spec) == _CONTAINER_ID
        assert [command[1] for command in commands] == ["image", "create"]


@pytest.mark.parametrize(
    ("lifecycle", "requested_address", "assigned_address", "expected"),
    (
        (DockerContainerLifecycleV1.CREATED, "172.30.1.81", "", True),
        (DockerContainerLifecycleV1.CREATED, "172.30.1.81", "172.30.1.81", False),
        (DockerContainerLifecycleV1.EXITED, "172.30.1.81", "", True),
        (DockerContainerLifecycleV1.EXITED, "172.30.1.81", "172.30.1.81", False),
        (DockerContainerLifecycleV1.RUNNING, "172.30.1.81", "172.30.1.81", True),
        (DockerContainerLifecycleV1.RUNNING, "172.30.1.81", "", False),
        (DockerContainerLifecycleV1.RUNNING, "172.30.1.82", "172.30.1.81", False),
    ),
)
def test_static_network_inspect_uses_lifecycle_specific_address_evidence(
    lifecycle: DockerContainerLifecycleV1,
    requested_address: str,
    assigned_address: str,
    expected: bool,
) -> None:
    """Docker 29 只在运行态公布实际地址；创建和退出态以静态请求为真源。"""

    plan = DockerNetworkPlanV1.static_addresses_v1((("application_data", "172.30.1.81"),))
    networks = {
        "application_data": {
            "IPAMConfig": {"IPv4Address": requested_address},
            "IPAddress": assigned_address,
        }
    }

    assert plan.matches_inspect_networks_v1(networks, lifecycle=lifecycle) is expected


@pytest.mark.parametrize(
    "networks",
    (
        {"none": {"IPAMConfig": {"IPv4Address": "172.30.1.81"}, "IPAddress": ""}},
        {"none": {"IPAMConfig": {}, "IPAddress": ""}},
        {"none": {"IPAMConfig": None, "IPAddress": "172.30.1.81"}},
        {
            "none": {
                "IPAMConfig": {"LinkLocalIPs": ["169.254.1.2"]},
                "IPAddress": "",
            }
        },
        {"none": {"IPAMConfig": None, "IPAddress": "", "DriverOpts": {"foo": "bar"}}},
        {"none": {"IPAMConfig": None, "IPAddress": "", "GwPriority": 1}},
        {
            "none": {
                "IPAMConfig": {"IPv4Address": "", "IPv6Address": "2001:db8::81"},
                "IPAddress": "",
            }
        },
        {
            "none": {
                "IPAMConfig": None,
                "IPAddress": "",
                "GlobalIPv6Address": "2001:db8::81",
            }
        },
        {
            "none": {"IPAMConfig": None, "IPAddress": ""},
            "application_data": {
                "IPAMConfig": {"IPv4Address": "172.30.1.81"},
                "IPAddress": "",
            },
        },
    ),
)
def test_network_none_rejects_requested_assigned_or_additional_networks(
    networks: dict[str, object],
) -> None:
    """network none 在任一生命周期都不能隐藏请求地址、实际地址或额外连接。"""

    plan = DockerNetworkPlanV1.none_v1()

    assert not plan.matches_inspect_networks_v1(
        networks,
        lifecycle=DockerContainerLifecycleV1.CREATED,
    )


def test_static_create_verification_reads_requested_ipam_address_and_network_mode() -> None:
    """完整 create 回读接受 Docker 29 请求态，仍拒绝 NetworkMode 或静态请求漂移。"""

    spec = replace(
        _network_none_spec_v1(),
        network_plan=DockerNetworkPlanV1.static_addresses_v1((("application_data", "172.30.1.81"),)),
    )
    inspected = _inspect_document_v1(spec)
    # 负向类型测试：故意篡改 inspect JSON 的网络模式。
    inspected["HostConfig"]["NetworkMode"] = "application_data"  # type: ignore[index]
    inspected["NetworkSettings"] = {
        "Networks": {
            "application_data": {
                "IPAMConfig": {"IPv4Address": "172.30.1.81"},
                "IPAddress": "",
            }
        }
    }

    def run(
        arguments: Sequence[str],
        _timeout_seconds: int,
        _check: bool,
    ) -> subprocess.CompletedProcess[str]:
        return subprocess.CompletedProcess(arguments, 0, json.dumps([inspected]), "")

    executor = PosixBoundedDockerExecutorV1(docker_binary=_DOCKER, command_runner=run)
    executor.verify_created(_CONTAINER_ID, spec)

    # 负向类型测试：故意注入未受管的 bridge 网络模式。
    inspected["HostConfig"]["NetworkMode"] = "bridge"  # type: ignore[index]
    with pytest.raises(DockerExecutorFailure, match="container_profile_mismatch"):
        executor.verify_created(_CONTAINER_ID, spec)

    # 负向类型测试：故意恢复 inspect JSON 的数据网模式以继续注入漂移。
    inspected["HostConfig"]["NetworkMode"] = "application_data"  # type: ignore[index]
    # 负向类型测试：故意篡改嵌套 IPAM JSON 字段以验证拒绝。
    inspected["NetworkSettings"]["Networks"]["application_data"]["IPAMConfig"][  # type: ignore[index]
        "IPv4Address"
    ] = "172.30.1.82"
    with pytest.raises(DockerExecutorFailure, match="container_profile_mismatch"):
        executor.verify_created(_CONTAINER_ID, spec)


@pytest.mark.parametrize(
    ("remove_returncode", "observe_returncode", "observe_stderr", "expected"),
    [
        (1, 0, "", True),
        (1, 1, "Cannot connect to the Docker daemon\n", False),
    ],
)
def test_remove_uses_independent_exact_absence_proof(
    remove_returncode: int,
    observe_returncode: int,
    observe_stderr: str,
    expected: bool,
) -> None:
    """rm 的退出码不代替 full-ID 清单事实；daemon 故障也不误判 absent。"""

    commands: list[tuple[str, ...]] = []

    def run(
        arguments: Sequence[str],
        _timeout_seconds: int,
        _check: bool,
    ) -> subprocess.CompletedProcess[str]:
        command = tuple(arguments)
        commands.append(command)
        if command[1] == "rm":
            return subprocess.CompletedProcess(command, remove_returncode, stdout="", stderr="no such container\n")
        assert command == (
            str(_DOCKER),
            "ps",
            "--all",
            "--no-trunc",
            "--filter",
            f"id={_CONTAINER_ID}",
            "--format",
            "{{.ID}}",
        )
        return subprocess.CompletedProcess(
            command,
            observe_returncode,
            stdout="",
            stderr=observe_stderr,
        )

    executor = PosixBoundedDockerExecutorV1(docker_binary=_DOCKER, command_runner=run)

    assert executor.remove_and_require_absent(_CONTAINER_ID) is expected
    assert commands[0] == (str(_DOCKER), "rm", "--force", "--volumes", _CONTAINER_ID)
    assert commands[1][1] == "ps"


@pytest.mark.parametrize("still_present", (False, True))
def test_unstarted_recovery_removal_is_nonforcing_and_requires_absence(still_present: bool) -> None:
    """CREATED 恢复不得强杀竞态中已启动的容器，最终以 full-ID 清单裁决。"""

    commands: list[tuple[str, ...]] = []

    def run(arguments: Sequence[str], _timeout: int, _check: bool) -> subprocess.CompletedProcess[str]:
        command = tuple(arguments)
        commands.append(command)
        if command[1] == "rm":
            return subprocess.CompletedProcess(command, 1 if still_present else 0, "", "")
        return subprocess.CompletedProcess(command, 0, _CONTAINER_ID + "\n" if still_present else "", "")

    executor = PosixBoundedDockerExecutorV1(docker_binary=_DOCKER, command_runner=run)
    assert executor.remove_unstarted_and_require_absent(_CONTAINER_ID) is not still_present
    assert commands == [
        (str(_DOCKER), "rm", "--volumes", _CONTAINER_ID),
        (str(_DOCKER), "ps", "--all", "--no-trunc", "--filter", f"id={_CONTAINER_ID}",
         "--format", "{{.ID}}"),
    ]


def test_named_image_path_entrypoint_and_exclusive_label_namespace_are_exact() -> None:
    """验证具名镜像路径、入口点及独占标签命名空间均精确受控。"""
    labels = {
        "example.runtime.execution-ref": "018f0a12-3457-7abc-8123-456789abcdef",
        "example.runtime.resource-owner": "worker-v1",
    }
    spec = replace(
        _network_none_spec_v1(),
        entrypoint=("worker", "run"),
        labels=labels,
        managed_label_fields=frozenset(labels),
        container_name="managed-worker-018f0a1234577abc8123456789abcdef",
        entrypoint_resolution=DockerEntrypointResolutionV1.IMAGE_PATH,
        exclusive_label_namespaces=("example.runtime.",),
        inherited_image_label_fields=frozenset(
            {
                "example.runtime.image-digest",
                "example.runtime.image-code",
                "example.runtime.runtime-wheel-sha256",
            }
        ),
    )
    inspected = _inspect_document_v1(spec)
    assert spec.container_name is not None
    inspected["Name"] = "/" + spec.container_name
    inspected_config = inspected["Config"]
    assert isinstance(inspected_config, dict)
    inspected_labels = inspected_config["Labels"]
    assert isinstance(inspected_labels, dict)
    inspected_labels.update(
        {
            "example.runtime.image-digest": "sha256:" + "a" * 64,
            "example.runtime.image-code": "worker-image",
            "example.runtime.runtime-wheel-sha256": "sha256:" + "b" * 64,
        }
    )

    def run(
        arguments: Sequence[str],
        _timeout_seconds: int,
        _check: bool,
    ) -> subprocess.CompletedProcess[str]:
        return subprocess.CompletedProcess(arguments, 0, json.dumps([inspected]), "")

    executor = PosixBoundedDockerExecutorV1(docker_binary=_DOCKER, command_runner=run)
    command = executor.create_command(spec)
    name_index = command.index("--name")
    assert command[name_index : name_index + 2] == ("--name", spec.container_name)
    assert command[-4:] == (
        "--entrypoint",
        "worker",
        spec.image_reference,
        "run",
    )
    executor.verify_created(_CONTAINER_ID, spec)
    executor.verify_owned_container_identity(
        _CONTAINER_ID,
        image_reference=spec.image_reference,
        labels=spec.labels,
        exclusive_label_namespaces=("example.runtime.",),
        inherited_image_label_fields=spec.inherited_image_label_fields,
    )

    labels_with_drift = copy.deepcopy(inspected)
    # 负向类型测试：向 inspect JSON 注入前缀内未受管 label。
    labels_with_drift["Config"]["Labels"]["example.runtime.unowned"] = "must-be-rejected"  # type: ignore[index]
    inspected.clear()
    inspected.update(labels_with_drift)
    with pytest.raises(DockerExecutorFailure, match="container_profile_mismatch"):
        executor.verify_created(_CONTAINER_ID, spec)
    with pytest.raises(DockerExecutorFailure, match="container_owner_lookup_unavailable"):
        executor.verify_owned_container_identity(
            _CONTAINER_ID,
            image_reference=spec.image_reference,
            labels=spec.labels,
            exclusive_label_namespaces=("example.runtime.",),
            inherited_image_label_fields=spec.inherited_image_label_fields,
        )

    log_drift = _inspect_document_v1(spec)
    log_drift["Name"] = "/" + spec.container_name
    # 负向类型测试：向 inspect JSON 注入日志配置漂移。
    log_drift["HostConfig"]["LogConfig"] = {  # type: ignore[index]
        "Type": "json-file",
        "Config": {},
    }
    inspected.clear()
    inspected.update(log_drift)
    with pytest.raises(DockerExecutorFailure, match="container_profile_mismatch"):
        executor.verify_created(_CONTAINER_ID, spec)


@pytest.mark.parametrize(
    "namespace",
    (
        "example.runtime",
        "example/runtime.",
        "a" * 128 + ".",
        "",
    ),
)
def test_exclusive_label_namespace_requires_safe_bounded_dotted_prefix(namespace: str) -> None:
    """只有安全字符组成、长度受限且以点结束的前缀可用于标签隔离。"""

    with pytest.raises(ValueError, match="Docker container spec 无效"):
        replace(
            _network_none_spec_v1(),
            labels={"example.runtime.owner": "worker"},
            managed_label_fields=frozenset({"example.runtime.owner"}),
            exclusive_label_namespaces=(namespace,),
        )


def test_attached_start_uses_closed_contract_and_preserves_exit_code() -> None:
    """验证前台启动只接受闭合命令合同，并保留真实退出码。"""
    calls: list[tuple[tuple[str, ...], int, bool]] = []

    def run(
        arguments: Sequence[str],
        timeout_seconds: int,
        check: bool,
    ) -> subprocess.CompletedProcess[str]:
        calls.append((tuple(arguments), timeout_seconds, check))
        return subprocess.CompletedProcess(arguments, 17, "", "")

    executor = PosixBoundedDockerExecutorV1(
        docker_binary=_DOCKER,
        command_runner=run,
        client_environment=DockerClientEnvironmentV1.LOCAL_UNIX_SOCKET,
    )

    assert executor.start_attached(_CONTAINER_ID, timeout_seconds=900).returncode == 17
    assert calls == [((str(_DOCKER), "start", "--attach", _CONTAINER_ID), 900, False)]
    client_environment = DockerClientEnvironmentV1.LOCAL_UNIX_SOCKET
    assert client_environment.subprocess_environment_v1() == {
        "DOCKER_CONFIG": "/proc/self/fd/-1",
        "DOCKER_HOST": "unix:///var/run/docker.sock",
        "PATH": HOST_CONTROL_SECURE_PATH_V1,
    }
    assert client_environment.daemon_socket_path_v1 == Path("/var/run/docker.sock")
    assert client_environment.daemon_socket_paths_v1 == frozenset({
        "/run/docker.sock",
        "/var/run/docker.sock",
    })


@pytest.mark.parametrize("operation", [
    "wait",
    pytest.param(
        "guarded_runner",
        marks=pytest.mark.skipif(os.name != "posix", reason="父管道生命周期需要 POSIX poll"),
    ),
])
def test_wait_and_guarded_runner_preserve_the_callers_long_budget(
    operation: str, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """通用等待和可注入执行器都消费原计划预算，不能再次截断为一天；命令立即返回。"""
    budget = 691_500
    calls: list[tuple[tuple[str, ...], int]] = []

    def run(arguments: Sequence[str], timeout: int, _check: bool) -> subprocess.CompletedProcess[str]:
        calls.append((tuple(arguments), timeout))
        output = "17\n" if arguments[1] == "wait" else json.dumps([{"State": {
            "Status": "exited", "ExitCode": 17, "StartedAt": "2026-09-19T01:00:00Z",
            "FinishedAt": "2026-09-19T01:00:01Z",
        }}])
        return subprocess.CompletedProcess(arguments, 0, output, "")

    executor = PosixBoundedDockerExecutorV1(docker_binary=_DOCKER, command_runner=run)
    if operation == "wait":
        assert executor.wait_for_exit(_CONTAINER_ID, timeout_seconds=budget) == 17
        assert calls[1][0] == (str(_DOCKER), "inspect", _CONTAINER_ID)
    else:
        monkeypatch.setattr(
            docker_module, "time",
            SimpleNamespace(CLOCK_BOOTTIME=object(), clock_gettime_ns=lambda _clock: 1_000_000_000),
        )
        read_fd, write_fd = os.pipe()
        try:
            guard = DockerExecutionGuardV1((budget + 1) * 1_000_000_000, (read_fd,))
            executor.run_guarded((str(_DOCKER), "wait", _CONTAINER_ID), guard=guard, check=True)
        finally:
            os.close(write_fd)
            os.close(read_fd)
    assert calls[0] == ((str(_DOCKER), "wait", _CONTAINER_ID), budget)


@pytest.mark.parametrize("operation,reason", [
    ("start_attached", "container_attached_start_contract_invalid"),
    ("wait_for_exit", "container_wait_contract_invalid"),
])
@pytest.mark.parametrize("timeout_seconds", [
    pytest.param(0, id="zero"),
    pytest.param(-1, id="negative"),
    pytest.param(True, id="boolean"),
    pytest.param(1.5, id="fractional"),
    pytest.param(None, id="unbounded"),
])
def test_container_wait_rejects_invalid_budget_before_invoking_docker(
    timeout_seconds: int, operation: str, reason: str,
) -> None:
    """附着等待必须显式有界；非法类型及非正预算不能启动 Docker 进程。"""
    calls: list[Sequence[str]] = []

    def run(arguments: Sequence[str], _timeout: int, _check: bool) -> subprocess.CompletedProcess[str]:
        calls.append(arguments)
        return subprocess.CompletedProcess(arguments, 0, "", "")

    executor = PosixBoundedDockerExecutorV1(docker_binary=_DOCKER, command_runner=run)
    with pytest.raises(DockerExecutorFailure, match=f"^{reason}$"):
        getattr(executor, operation)(_CONTAINER_ID, timeout_seconds=timeout_seconds)
    assert calls == []


def test_multiple_tmpfs_mounts_have_one_typed_ordered_create_and_inspect_contract() -> None:
    """验证多个 tmpfs 挂载共享一份类型化、有序的创建与回读合同。"""
    base = _network_none_spec_v1()
    spec = replace(
        base,
        tmpfs_mounts=(
            *base.tmpfs_mounts,
            DockerTmpfsMountV1(
                target=DockerTmpfsTargetV1.WORKSPACE,
                size_mib=2048,
                uid=10020,
                gid=10020,
                mode=DockerTmpfsModeV1.OWNER_ONLY,
                options=(
                    DockerTmpfsOptionV1.NODEV,
                    DockerTmpfsOptionV1.NOEXEC,
                    DockerTmpfsOptionV1.NOSUID,
                ),
            ),
        ),
    )
    inspected = _inspect_document_v1(spec)

    def run(
        arguments: Sequence[str],
        _timeout_seconds: int,
        _check: bool,
    ) -> subprocess.CompletedProcess[str]:
        return subprocess.CompletedProcess(arguments, 0, json.dumps([inspected]), "")

    executor = PosixBoundedDockerExecutorV1(docker_binary=_DOCKER, command_runner=run)
    command = executor.create_command(spec)
    tmpfs_arguments = tuple(command[index + 1] for index, value in enumerate(command) if value == "--tmpfs")

    assert tmpfs_arguments == (
        "/tmp:rw,nodev,noexec,nosuid,size=64m,mode=0700,uid=10020,gid=10020",
        "/work:rw,nodev,noexec,nosuid,size=2048m,mode=0700,uid=10020,gid=10020",
    )
    executor.verify_created(_CONTAINER_ID, spec)


def test_absent_tmpfs_profile_does_not_create_an_implicit_writable_mount() -> None:
    """未声明 tmpfs 时接受 Docker 的 null 或省略回读且不创建隐式挂载。"""
    spec = replace(_network_none_spec_v1(), tmpfs_mounts=())
    inspected = _inspect_document_v1(spec)
    host = inspected["HostConfig"]
    assert isinstance(host, dict)
    host["Tmpfs"] = None

    def run(
        arguments: Sequence[str],
        _timeout_seconds: int,
        _check: bool,
    ) -> subprocess.CompletedProcess[str]:
        return subprocess.CompletedProcess(arguments, 0, json.dumps([inspected]), "")

    executor = PosixBoundedDockerExecutorV1(docker_binary=_DOCKER, command_runner=run)

    assert "--tmpfs" not in executor.create_command(spec)
    executor.verify_created(_CONTAINER_ID, spec)

    del host["Tmpfs"]
    executor.verify_created(_CONTAINER_ID, spec)


def test_tmpfs_mount_rejects_untyped_duplicate_or_noncanonical_options() -> None:
    """验证 tmpfs 挂载拒绝未类型化、重复或非规范选项。"""
    common = {
        "target": DockerTmpfsTargetV1.TEMPORARY,
        "size_mib": 64,
        "uid": 10020,
        "gid": 10020,
        "mode": DockerTmpfsModeV1.OWNER_ONLY,
    }
    invalid_options = (
        ("nodev", "noexec", "nosuid"),
        tuple(reversed(DockerTmpfsOptionV1)),
        (
            DockerTmpfsOptionV1.NODEV,
            DockerTmpfsOptionV1.NODEV,
            DockerTmpfsOptionV1.NOSUID,
        ),
        (
            DockerTmpfsOptionV1.NOSUID,
            DockerTmpfsOptionV1.NODEV,
        ),
        (
            DockerTmpfsOptionV1.NODEV,
            DockerTmpfsOptionV1.NOSUID,
        ),
    )

    for options in invalid_options:
        with pytest.raises(ValueError, match="Docker tmpfs mount"):
            # 负向类型测试：故意传入非法 tmpfs option 集合。
            DockerTmpfsMountV1(**common, options=options)  # type: ignore[arg-type]


@pytest.mark.parametrize("value", (
    "NaN", "Infinity", "0", "0.0000000001",
    "1.0000000000000000000000000001", "1e-1000036", "1e1000000",
))
def test_cpu_limit_rejects_non_finite_non_positive_and_sub_nanocpu_values(value: str) -> None:
    """CPU 上限必须能精确映射为正的 Docker NanoCpus 整数。"""

    with pytest.raises(ValueError, match="cpu limit"):
        docker_cpu_nano_v1(value)


def test_cpu_limit_conversion_is_exact_under_caller_decimal_context() -> None:
    """调用方精度和陷阱不改变 NanoCpus，合法尾零与资源边界保持精确。"""

    with localcontext() as context:
        context.prec = 6
        context.Emin, context.Emax = -2, 2
        for signal in context.traps:
            context.traps[signal] = True
        assert docker_cpu_nano_v1("1.2345678900000000000000000000") == 1_234_567_890
        assert docker_cpu_nano_v1("0.0000000010000000000000000000") == 1
        assert docker_cpu_nano_v1("64.000000000000000000000000000") == 64_000_000_000
