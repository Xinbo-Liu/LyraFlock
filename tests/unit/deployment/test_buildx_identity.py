"""验证 Buildx 登记到唯一 BuildKit 容器的身份闭合边界。"""

from __future__ import annotations

import json
from collections.abc import Mapping
from pathlib import Path
from types import SimpleNamespace

import pytest

import deploy.control_plane.build as control_plane
from agent_contracts.deployment.layout import DeploymentLayout
from deploy import buildkit_transport, buildx_identity, operator_control
from deploy.control_plane.contracts import PLAN_SCHEMA, CompletedCommand, DeploymentControlError
from tests.unit.deployment.support import StaticCommandRunner as _RecordingRunner

_EMPTY_REGISTRY_CONFIG = buildx_identity.BuildkitRegistryConfig(())


@pytest.fixture(autouse=True)
def _stub_nested_mtu_control_plane_edges(monkeypatch: pytest.MonkeyPatch) -> None:
    """隔离身份专项中的 MTU 传输校验；真实状态机由 transport 专项覆盖。"""

    monkeypatch.setattr(
        control_plane,
        "ensure_project_builder_nested_mtu",
        lambda *_args, **_kwargs: None,
    )
    monkeypatch.setattr(
        control_plane,
        "verify_project_builder_nested_mtu",
        lambda *_args, **_kwargs: None,
    )
    monkeypatch.setattr(
        operator_control,
        "verify_project_builder_nested_mtu",
        lambda *_args, **_kwargs: None,
    )


def _buildx_document(
    *,
    builder_name: str = "lyraflock-builder",
    node_name: str = "registered-node",
    buildkit_image: str,
) -> dict[str, object]:
    """构造 Buildx 0.35 ``ls --format json`` 的最小可信登记。

    参数:
        builder_name（str）表示合成的专用 builder 名称。
        node_name（str）表示与 driver 容器名绑定的合成节点名。
        buildkit_image（str）表示测试冻结的 BuildKit digest 引用。

    返回:
        dict[str, object]: 包含唯一运行节点、driver option 和 worker 证据的可变文档。
    """

    return {
        "Name": builder_name,
        "Driver": "docker-container",
        "Dynamic": False,
        "Nodes": [
            {
                "Name": node_name,
                "Endpoint": "unix:///var/run/docker.sock",
                "DriverOpts": {"image": buildkit_image},
                "Status": "running",
                "IDs": ["workeridentity0123456789"],
                "Labels": {
                    "org.mobyproject.buildkit.worker.executor": "oci",
                    "org.mobyproject.buildkit.worker.hostname": "a" * 12,
                    "org.mobyproject.buildkit.worker.snapshotter": "overlayfs",
                },
            }
        ],
    }


def _identity_commands(
    *,
    node_name: str,
    buildkit_image: str,
    container_id: str,
) -> tuple[tuple[str, ...], tuple[str, ...], tuple[str, ...]]:
    """返回节点对应的精确列表、容器 inspect 与镜像 inspect 命令。

    参数:
        node_name（str）表示已登记 Buildx 节点名。
        buildkit_image（str）表示测试冻结的 BuildKit digest 引用。
        container_id（str）表示列表结果中的完整容器 ID。

    返回:
        tuple[tuple[str, ...], tuple[str, ...], tuple[str, ...]]: 容器列表、容器 inspect 和镜像 inspect 命令。
    """

    container_name = f"buildx_buildkit_{node_name}"
    escaped_name = container_name.replace(".", r"\.")
    list_command = (
        "docker",
        "container",
        "ls",
        "--all",
        "--no-trunc",
        "--filter",
        f"name=^/{escaped_name}$",
        "--format",
        "{{json .}}",
    )
    return (
        list_command,
        ("docker", "container", "inspect", container_id),
        ("docker", "image", "inspect", buildkit_image),
    )


def _runner_for_valid_identity(
    *,
    builder_name: str = "lyraflock-builder",
    node_name: str = "registered-node",
    container_mutation: Mapping[str, object] | None = None,
) -> tuple[_RecordingRunner, str, str, str]:
    """构造一组节点名不依赖 builder 名称的完整身份命令证据。

    参数:
        builder_name（str）表示目标专用 builder 名称。
        node_name（str）表示可独立于 builder 命名的目标节点名。
        container_mutation（Mapping[str, object] | None）表示覆盖容器 inspect 顶层字段的故障注入。

    返回:
        tuple[_RecordingRunner, str, str, str]: 已登记命令运行器、builder 名称、BuildKit digest 引用和容器完整 ID。
    """

    buildkit_image = "moby/buildkit:v0.24.0@sha256:" + "1" * 64
    container_id = "a" * 64
    image_id = "sha256:" + "b" * 64
    container_name = f"buildx_buildkit_{node_name}"
    container: dict[str, object] = {
        "Id": container_id,
        "Name": f"/{container_name}",
        "Image": image_id,
        "Config": {
            "Image": buildkit_image,
            "Hostname": container_id[:12],
            "Labels": {"org.opencontainers.image.title": "buildkit"},
            "Cmd": list(buildx_identity._PROJECT_BUILDKITD_CONTAINER_COMMAND),
        },
        "HostConfig": {
            "Privileged": True,
            "PublishAllPorts": False,
            "PortBindings": {},
            "NetworkMode": "default",
        },
        "State": {"Running": True},
        "NetworkSettings": {"Ports": {}, "Networks": {"bridge": {}}},
        "Mounts": [
            {
                "Type": "volume",
                "Name": f"{container_name}_state",
                "Destination": "/var/lib/buildkit",
                "Driver": "local",
                "RW": True,
            }
        ],
    }
    if container_mutation is not None:
        container.update(container_mutation)
    list_command, inspect_command, image_command = _identity_commands(
        node_name=node_name,
        buildkit_image=buildkit_image,
        container_id=container_id,
    )
    unrelated = _buildx_document(
        builder_name="unrelated-builder",
        node_name="unrelated-node",
        buildkit_image=buildkit_image,
    )
    target = _buildx_document(
        builder_name=builder_name,
        node_name=node_name,
        buildkit_image=buildkit_image,
    )
    buildx_output = "\n".join((json.dumps(unrelated), json.dumps(target)))
    results = {
        buildx_identity._BUILDX_LIST_COMMAND: CompletedCommand(
            buildx_identity._BUILDX_LIST_COMMAND,
            0,
            buildx_output,
            "",
        ),
        list_command: CompletedCommand(
            list_command,
            0,
            json.dumps({"ID": container_id, "Names": container_name}),
            "",
        ),
        inspect_command: CompletedCommand(
            inspect_command,
            0,
            json.dumps([container]),
            "",
        ),
        image_command: CompletedCommand(
            image_command,
            0,
            json.dumps([{"Id": image_id}]),
            "",
        ),
    }
    return _RecordingRunner(results), builder_name, buildkit_image, container_id


@pytest.mark.parametrize(
    ("stdout", "stderr", "returncode", "matches"),
    [
        pytest.param("github.com/docker/buildx v0.35.0", "", 0, True, id="stdout"),
        pytest.param("", "github.com/docker/buildx v0.35.0", 0, True, id="stderr"),
        pytest.param("github.com/docker/buildx v0.35", ".0", 0, False, id="stream-boundary"),
        pytest.param("github.com/docker/buildx v0.35.0-desktop.1", "", 0, False, id="version-suffix"),
        pytest.param("github.com/docker/buildx v0.35.0", "", 1, False, id="command-failure"),
    ],
)
def test_buildx_version_requires_an_exact_successful_version_token(
    stdout: str,
    stderr: str,
    returncode: int,
    matches: bool,
) -> None:
    """版本合同只接受成功命令输出中的独立三段版本标记。"""

    command = buildx_identity._BUILDX_VERSION_COMMAND
    runner = _RecordingRunner({command: CompletedCommand(command, returncode, stdout, stderr)})

    assert (
        buildx_identity.buildx_version_matches(
            runner,
            expected_version="0.35.0",
        )
        is matches
    )
    assert runner.commands == [command]


def test_buildx_version_rejects_an_invalid_contract_without_running_docker() -> None:
    """供应链锁版本不是规范三段值时不得执行宿主命令。"""

    runner = _RecordingRunner({})

    assert not buildx_identity.buildx_version_matches(
        runner,
        expected_version="0.35",
    )
    assert runner.commands == []


@pytest.mark.parametrize(
    ("documents", "exists"),
    [
        pytest.param(
            [_buildx_document(builder_name="unrelated", buildkit_image="image")],
            False,
            id="absent",
        ),
        pytest.param(
            [
                _buildx_document(builder_name="unrelated", buildkit_image="image"),
                _buildx_document(builder_name="lyraflock-builder", buildkit_image="image"),
            ],
            True,
            id="present",
        ),
    ],
)
def test_project_builder_registration_uses_successful_structured_listing(
    documents: list[dict[str, object]],
    exists: bool,
) -> None:
    """合法零匹配与唯一匹配均来自一次成功清单，不消费 ``inspect`` 失败语义。"""

    command = buildx_identity._BUILDX_LIST_COMMAND
    runner = _RecordingRunner(
        {
            command: CompletedCommand(
                command,
                0,
                "\n".join(json.dumps(document) for document in documents),
                "",
            )
        }
    )

    assert (
        buildx_identity.project_builder_registration_exists(
            runner,
            builder_name="lyraflock-builder",
        )
        is exists
    )
    assert runner.commands == [command]


@pytest.mark.parametrize(
    ("stdout", "stderr", "returncode"),
    [
        pytest.param("", "", 0, id="empty"),
        pytest.param(
            json.dumps(_buildx_document(builder_name="lyraflock-builder", buildkit_image="image")),
            "",
            1,
            id="command-failure",
        ),
        pytest.param(
            json.dumps(_buildx_document(builder_name="lyraflock-builder", buildkit_image="image")),
            "warning",
            0,
            id="nonempty-stderr",
        ),
        pytest.param(
            "\n".join(
                json.dumps(_buildx_document(builder_name="lyraflock-builder", buildkit_image="image")) for _ in range(2)
            ),
            "",
            0,
            id="duplicate",
        ),
        pytest.param(json.dumps({"Name": "unsafe name"}), "", 0, id="unsafe-name"),
    ],
)
def test_project_builder_registration_rejects_lookup_ambiguity(
    stdout: str,
    stderr: str,
    returncode: int,
) -> None:
    """查询失败、空清单、重复目标与非法名称都不得被降级成“需要创建”。"""

    command = buildx_identity._BUILDX_LIST_COMMAND
    runner = _RecordingRunner({command: CompletedCommand(command, returncode, stdout, stderr)})

    with pytest.raises(buildx_identity.BuildxIdentityError):
        buildx_identity.project_builder_registration_exists(
            runner,
            builder_name="lyraflock-builder",
        )


def test_project_builder_registration_rejects_unbounded_listing() -> None:
    """结构化登记清单超过证据上限时不得继续解析或降级为缺失。"""

    command = buildx_identity._BUILDX_LIST_COMMAND
    stdout = json.dumps(_buildx_document(builder_name="lyraflock-builder", buildkit_image="image"))
    runner = _RecordingRunner(
        {
            command: CompletedCommand(
                command,
                0,
                stdout.ljust(buildx_identity._MAX_BUILDX_LIST_BYTES + 1),
                "",
            )
        }
    )

    with pytest.raises(buildx_identity.BuildxIdentityError):
        buildx_identity.project_builder_registration_exists(
            runner,
            builder_name="lyraflock-builder",
        )


def test_resolver_uses_structured_node_identity_and_full_object_ids() -> None:
    """容器解析必须跟随 Buildx 登记节点，而不能假定 ``builder-name + 0``。"""

    runner, builder_name, buildkit_image, container_id = _runner_for_valid_identity()

    identity = buildx_identity.resolve_project_builder_identity(
        runner,
        builder_name=builder_name,
        buildkit_image=buildkit_image,
    )

    assert identity.builder_name == builder_name
    assert identity.node_name == "registered-node"
    assert identity.container_id == container_id
    assert identity.image_id == "sha256:" + "b" * 64
    assert identity.worker_id_count == 1
    assert identity.worker_label_count == 3
    assert identity.container_label_count == 1
    assert identity.worker_network == buildx_identity.PROJECT_BUILDKITD_WORKER_NETWORK
    assert all("lyraflock-builder0" not in argument for command in runner.commands for argument in command)
    assert runner.commands == [
        buildx_identity._BUILDX_LIST_COMMAND,
        _identity_commands(
            node_name="registered-node",
            buildkit_image=buildkit_image,
            container_id=container_id,
        )[0],
        ("docker", "container", "inspect", container_id),
        ("docker", "image", "inspect", buildkit_image),
    ]


@pytest.mark.parametrize(
    "builder_mutation",
    [
        {"Driver": "docker"},
        {"Dynamic": True},
        {"Nodes": []},
        {
            "Nodes": [
                {
                    "Name": "registered-node",
                    "Endpoint": "unix:///var/run/docker.sock",
                    "DriverOpts": {},
                    "Status": "running",
                    "IDs": ["workeridentity0123456789"],
                    "Labels": {
                        "org.mobyproject.buildkit.worker.executor": "oci",
                        "org.mobyproject.buildkit.worker.hostname": "a" * 12,
                        "org.mobyproject.buildkit.worker.snapshotter": "overlayfs",
                    },
                }
            ]
        },
    ],
)
def test_resolver_rejects_builder_or_node_registration_drift(
    builder_mutation: Mapping[str, object],
) -> None:
    """driver、节点数量和冻结 image option 任一漂移都在容器查询前失败关闭。"""

    buildkit_image = "moby/buildkit:v0.24.0@sha256:" + "1" * 64
    document = _buildx_document(buildkit_image=buildkit_image)
    document.update(builder_mutation)
    runner = _RecordingRunner(
        {
            buildx_identity._BUILDX_LIST_COMMAND: CompletedCommand(
                buildx_identity._BUILDX_LIST_COMMAND,
                0,
                json.dumps(document),
                "",
            )
        }
    )

    with pytest.raises(buildx_identity.BuildxIdentityError):
        buildx_identity.resolve_project_builder_identity(
            runner,
            builder_name="lyraflock-builder",
            buildkit_image=buildkit_image,
        )

    assert runner.commands == [buildx_identity._BUILDX_LIST_COMMAND]


@pytest.mark.parametrize(
    "endpoint",
    (
        "tcp://attacker.invalid:2375",
        "ssh://foreign-builder",
        "unix:///tmp/foreign-docker.sock",
        "default",
        "",
    ),
)
def test_resolver_rejects_node_endpoint_drift_before_local_container_queries(endpoint: str) -> None:
    """Buildx 节点必须绑定受控 Docker socket，不能拼接其他 daemon 与本地容器证据。

    参数:
        endpoint（str）表示不属于正式 root Docker socket 的节点登记值。
    """

    buildkit_image = "moby/buildkit:v0.24.0@sha256:" + "1" * 64
    document = _buildx_document(buildkit_image=buildkit_image)
    nodes = document["Nodes"]
    assert isinstance(nodes, list) and isinstance(nodes[0], dict)
    nodes[0]["Endpoint"] = endpoint
    runner = _RecordingRunner(
        {
            buildx_identity._BUILDX_LIST_COMMAND: CompletedCommand(
                buildx_identity._BUILDX_LIST_COMMAND,
                0,
                json.dumps(document),
                "",
            )
        }
    )

    with pytest.raises(buildx_identity.BuildxIdentityError):
        buildx_identity.resolve_project_builder_identity(
            runner,
            builder_name="lyraflock-builder",
            buildkit_image=buildkit_image,
        )

    assert runner.commands == [buildx_identity._BUILDX_LIST_COMMAND]


@pytest.mark.parametrize(
    "container_mutation",
    [
        {"Id": "short-id"},
        {
            "Config": {
                "Image": "moby/buildkit:mutable",
                "Hostname": "a" * 12,
                "Labels": {"org.opencontainers.image.title": "buildkit"},
                "Cmd": list(buildx_identity._PROJECT_BUILDKITD_CONTAINER_COMMAND),
            }
        },
        {
            "Config": {
                "Image": "moby/buildkit:v0.24.0@sha256:" + "1" * 64,
                "Hostname": "a" * 12,
                "Labels": {"com.docker.compose.project": "foreign"},
                "Cmd": list(buildx_identity._PROJECT_BUILDKITD_CONTAINER_COMMAND),
            }
        },
        {
            "HostConfig": {
                "Privileged": True,
                "PublishAllPorts": False,
                "PortBindings": {"1234/tcp": [{"HostPort": "1234"}]},
                "NetworkMode": "default",
            }
        },
        {"Mounts": []},
        {
            "HostConfig": {
                "Privileged": True,
                "PublishAllPorts": False,
                "PortBindings": {},
                "NetworkMode": "host",
            }
        },
        {
            "HostConfig": {
                "Privileged": True,
                "PublishAllPorts": False,
                "PortBindings": {},
                "NetworkMode": "none",
            }
        },
        {
            "HostConfig": {
                "Privileged": True,
                "PublishAllPorts": False,
                "PortBindings": {},
                "NetworkMode": "custom-net",
            }
        },
        {
            "NetworkSettings": {
                "Ports": {},
                "Networks": {"bridge": {}, "foreign-net": {}},
            }
        },
        {
            "Mounts": [
                {
                    "Type": "volume",
                    "Name": "buildx_buildkit_registered-node_state",
                    "Destination": "/var/lib/buildkit",
                    "Driver": "local",
                    "RW": True,
                },
                {
                    "Type": "bind",
                    "Source": "/",
                    "Destination": "/host-root",
                    "RW": True,
                },
            ]
        },
        {
            "Mounts": [
                {
                    "Type": "volume",
                    "Name": "buildx_buildkit_registered-node_state",
                    "Destination": "/var/lib/buildkit",
                    "Driver": "local",
                    "RW": False,
                }
            ]
        },
        {
            "Mounts": [
                {
                    "Type": "volume",
                    "Name": "buildx_buildkit_registered-node_state",
                    "Destination": "/var/lib/buildkit",
                    "Driver": "foreign",
                    "RW": True,
                }
            ]
        },
    ],
    ids=(
        "container-id", "image-reference", "foreign-label", "published-port", "missing-state-volume",
        "host-network", "no-network", "custom-network", "extra-network",
        "host-bind-mount", "readonly-state-volume", "foreign-volume-driver",
    ),
)
def test_resolver_rejects_container_identity_and_policy_drift(
    container_mutation: Mapping[str, object],
) -> None:
    """容器身份、端口、网络与唯一可写 local 状态卷任一漂移，都须在镜像查询前失败。"""

    runner, builder_name, buildkit_image, _container_id = _runner_for_valid_identity(
        container_mutation=container_mutation,
    )

    with pytest.raises(buildx_identity.BuildxIdentityError):
        buildx_identity.resolve_project_builder_identity(
            runner,
            builder_name=builder_name,
            buildkit_image=buildkit_image,
        )

    assert not any(command[:3] == ("docker", "image", "inspect") for command in runner.commands)


def test_resolver_accepts_linux_bridge_network_mode_alias() -> None:
    """Docker 报告的 ``bridge`` 与 ``default`` 均表示当前受控 Linux 默认网络。"""

    runner, builder_name, buildkit_image, _container_id = _runner_for_valid_identity(
        container_mutation={
            "HostConfig": {
                "Privileged": True,
                "PublishAllPorts": False,
                "PortBindings": {},
                "NetworkMode": "bridge",
            }
        }
    )

    identity = buildx_identity.resolve_project_builder_identity(
        runner,
        builder_name=builder_name,
        buildkit_image=buildkit_image,
    )

    assert identity.builder_name == builder_name


@pytest.mark.parametrize(
    "worker_command",
    (
        [],
        ["--debug"],
        [buildx_identity.PROJECT_BUILDKITD_WORKER_NETWORK_FLAG],
        ["--oci-worker-net=host"],
        [
            buildx_identity.PROJECT_BUILDKITD_WORKER_NETWORK_FLAG,
            buildx_identity.PROJECT_BUILDKITD_WORKER_NETWORK_FLAG,
        ],
        [
            buildx_identity.PROJECT_BUILDKITD_WORKER_NETWORK_FLAG,
            "--oci-worker-net=host",
        ],
        [
            buildx_identity.PROJECT_BUILDKITD_WORKER_NETWORK_FLAG,
            "--allow-insecure-entitlement=network.host",
        ],
        [
            *buildx_identity._PROJECT_BUILDKITD_CONTAINER_COMMAND,
            "--allow-insecure-entitlement=security.insecure",
        ],
        [
            *buildx_identity._PROJECT_BUILDKITD_CONTAINER_COMMAND,
            "--allow-insecure-entitlement=network.host",
        ],
        [
            "--config",
            "/tmp/untrusted-buildkitd.toml",
            buildx_identity.PROJECT_BUILDKITD_WORKER_NETWORK_FLAG,
            "--allow-insecure-entitlement=network.host",
        ],
        [
            "--allow-insecure-entitlement=network.host",
            "--config",
            "/etc/buildkit/buildkitd.toml",
            buildx_identity.PROJECT_BUILDKITD_WORKER_NETWORK_FLAG,
        ],
    ),
)
def test_resolver_rejects_noncanonical_buildkit_daemon_command(
    worker_command: list[str],
) -> None:
    """只接受 Buildx 0.35 实际形成且不含额外高权限能力的精确 daemon 命令。"""

    buildkit_image = "moby/buildkit:v0.24.0@sha256:" + "1" * 64
    runner, builder_name, _image, _container_id = _runner_for_valid_identity(
        container_mutation={
            "Config": {
                "Image": buildkit_image,
                "Hostname": "a" * 12,
                "Labels": {"org.opencontainers.image.title": "buildkit"},
                "Cmd": worker_command,
            }
        }
    )

    with pytest.raises(buildx_identity.BuildxWorkerNetworkDriftError):
        buildx_identity.resolve_project_builder_identity(
            runner,
            builder_name=builder_name,
            buildkit_image=buildkit_image,
        )


def test_resolver_rejects_frozen_reference_to_container_image_id_mismatch() -> None:
    """冻结 digest 的本机镜像 ID 必须与 BuildKit 容器实际 image ID 完全相同。"""

    runner, builder_name, buildkit_image, _container_id = _runner_for_valid_identity()
    image_command = ("docker", "image", "inspect", buildkit_image)
    runner.results[image_command] = CompletedCommand(
        image_command,
        0,
        json.dumps([{"Id": "sha256:" + "c" * 64}]),
        "",
    )

    with pytest.raises(buildx_identity.BuildxIdentityError):
        buildx_identity.resolve_project_builder_identity(
            runner,
            builder_name=builder_name,
            buildkit_image=buildkit_image,
        )

    assert runner.commands[-1] == image_command


def test_candidate_builder_validation_delegates_to_shared_identity_resolver(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """candidate 启动 builder 后必须通过共享解析器闭合身份，调用点不猜测容器名。"""

    buildkit_image = "moby/buildkit:v0.24.0@sha256:" + "1" * 64
    context = SimpleNamespace(
        plan={
            "schema": PLAN_SCHEMA,
            "build": {
                "builder": {
                    "name": "lyraflock-builder",
                    "driver": "docker-container",
                    "buildx_version": "0.35.0",
                    "buildkit_image": buildkit_image,
                    "load": True,
                    "cache": {"max_used_space": "8gb", "reserved_space": "2gb"},
                }
            },
        }
    )
    version_command = ("docker", "buildx", "version")
    listing_command = buildx_identity._BUILDX_LIST_COMMAND
    bootstrap_command = (
        "docker",
        "buildx",
        "inspect",
        "--bootstrap",
        "lyraflock-builder",
    )
    runner = _RecordingRunner(
        {
            version_command: CompletedCommand(
                version_command,
                0,
                "github.com/docker/buildx v0.35.0",
                "",
            ),
            listing_command: CompletedCommand(
                listing_command,
                0,
                json.dumps(_buildx_document(builder_name="lyraflock-builder", buildkit_image=buildkit_image)),
                "",
            ),
            bootstrap_command: CompletedCommand(bootstrap_command, 0, "", ""),
        }
    )
    resolved: list[tuple[str, str]] = []

    def resolve_identity(
        _runner: object,
        *,
        builder_name: str,
        buildkit_image: str,
    ) -> buildx_identity.BuildxBuilderIdentity:
        resolved.append((builder_name, buildkit_image))
        return buildx_identity.BuildxBuilderIdentity(
            builder_name="lyraflock-builder",
            node_name="registered-node",
            container_id="a" * 64,
            image_id="sha256:" + "b" * 64,
            worker_id_count=1,
            worker_label_count=1,
            container_label_count=0,
            worker_network=buildx_identity.PROJECT_BUILDKITD_WORKER_NETWORK,
        )

    monkeypatch.setattr(control_plane, "resolve_project_builder_identity", resolve_identity)
    registry_config = _EMPTY_REGISTRY_CONFIG
    monkeypatch.setattr(
        control_plane,
        "resolve_engine_buildkit_registry_config",
        lambda _runner: registry_config,
    )
    monkeypatch.setattr(
        control_plane,
        "project_builder_registry_config_matches",
        lambda _runner, *, container_id, expected: (container_id == "a" * 64 and expected is registry_config),
    )
    ensured_nested_mtu: list[str] = []
    verified_nested_mtu: list[str] = []
    monkeypatch.setattr(
        control_plane,
        "ensure_project_builder_nested_mtu",
        lambda _runner, *, container_id: ensured_nested_mtu.append(container_id),
    )
    monkeypatch.setattr(
        control_plane,
        "verify_project_builder_nested_mtu",
        lambda _runner, *, container_id: verified_nested_mtu.append(container_id),
    )

    # 故障注入替身：context 只提供 builder 身份分支读取的冻结字段，刻意不构造完整 plan 上下文。
    result = control_plane._ensure_project_builder(context, runner)  # type: ignore[arg-type]
    readiness_evidence = control_plane._project_builder_runtime_evidence(
        context.plan,
        runner,
    )

    assert resolved == [("lyraflock-builder", buildkit_image)] * 2
    assert ensured_nested_mtu == ["a" * 64]
    assert verified_nested_mtu == ["a" * 64]
    assert result == {
        "name": "lyraflock-builder",
        "driver": "docker-container",
        "buildkit_image_digest": "sha256:" + "1" * 64,
        "registry_mirror_count": 0,
        "public_ports": False,
    }
    assert readiness_evidence["builder_name"] == "lyraflock-builder"
    assert "a" * 64 not in repr(readiness_evidence)
    assert runner.commands == [
        version_command,
        listing_command,
        bootstrap_command,
        version_command,
    ]

    def raise_rollback_unknown(*_args: object, **_kwargs: object) -> None:
        """模拟规则动作后的完整 FORWARD 状态无法证明恢复。"""

        raise buildkit_transport.BuildkitNestedMtuRollbackError("synthetic")

    monkeypatch.setattr(
        control_plane,
        "ensure_project_builder_nested_mtu",
        raise_rollback_unknown,
    )
    with pytest.raises(DeploymentControlError) as rollback_unknown:
        # 故障注入替身：复用只提供 builder 身份分支冻结字段的窄 context，验证恢复未知诊断投影。
        control_plane._ensure_project_builder(context, runner)  # type: ignore[arg-type]
    assert rollback_unknown.value.diagnostics[0].code == (
        "BUILDKIT_NESTED_MTU_ROLLBACK_UNKNOWN"
    )

    monkeypatch.setattr(
        control_plane,
        "project_builder_registry_config_matches",
        lambda *_args, **_kwargs: False,
    )
    with pytest.raises(DeploymentControlError) as drift:
        control_plane._project_builder_runtime_evidence(context.plan, runner)
    assert drift.value.diagnostics[0].code == "BUILDKIT_REGISTRY_CONFIG_DRIFT"
    assert verified_nested_mtu == ["a" * 64]


def test_candidate_builder_absence_creates_then_resolves_exact_registration(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """成功清单的零匹配才允许创建，且创建回执、启动和身份闭合属于同一路径。"""

    name = "lyraflock-builder"
    buildkit_image = "moby/buildkit:v0.24.0@sha256:" + "1" * 64
    version_command = ("docker", "buildx", "version")
    listing_command = buildx_identity._BUILDX_LIST_COMMAND
    create_command = (
        "docker",
        "buildx",
        "create",
        "--name",
        name,
        "--driver",
        "docker-container",
        "--driver-opt",
        f"image={buildkit_image}",
        "--buildkitd-flags",
        buildx_identity.PROJECT_BUILDKITD_WORKER_NETWORK_FLAG,
        "--buildkitd-config",
        str(tmp_path / ".buildkitd.toml"),
        buildx_identity.PROJECT_BUILDER_DOCKER_ENDPOINT,
    )
    bootstrap_command = ("docker", "buildx", "inspect", "--bootstrap", name)
    runner = _RecordingRunner(
        {
            version_command: CompletedCommand(
                version_command,
                0,
                "github.com/docker/buildx v0.35.0",
                "",
            ),
            listing_command: CompletedCommand(
                listing_command,
                0,
                json.dumps(_buildx_document(builder_name="unrelated", buildkit_image="image")),
                "",
            ),
            create_command: CompletedCommand(create_command, 0, f"{name}\n", ""),
            bootstrap_command: CompletedCommand(bootstrap_command, 0, "", ""),
        }
    )
    registry_config = _EMPTY_REGISTRY_CONFIG
    monkeypatch.setattr(
        control_plane,
        "resolve_engine_buildkit_registry_config",
        lambda _runner: registry_config,
    )
    monkeypatch.setattr(
        control_plane,
        "resolve_project_builder_identity",
        lambda *_args, **_kwargs: buildx_identity.BuildxBuilderIdentity(
            builder_name=name,
            node_name=f"{name}0",
            container_id="a" * 64,
            image_id="sha256:" + "b" * 64,
            worker_id_count=1,
            worker_label_count=2,
            container_label_count=0,
            worker_network=buildx_identity.PROJECT_BUILDKITD_WORKER_NETWORK,
        ),
    )
    monkeypatch.setattr(
        control_plane,
        "project_builder_registry_config_matches",
        lambda _runner, *, container_id, expected: (container_id == "a" * 64 and expected is registry_config),
    )

    result = control_plane._ensure_project_builder_contract(
        runner=runner,
        name=name,
        buildkit_image=buildkit_image,
        expected_version="0.35.0",
        configuration_root=tmp_path,
    )

    assert result["name"] == name
    assert runner.commands == [
        version_command,
        listing_command,
        create_command,
        bootstrap_command,
    ]
    assert not (tmp_path / ".buildkitd.toml").exists()


def test_operator_builder_status_delegates_to_shared_identity_resolver(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """status 与 candidate 必须消费同一身份解析结论，避免形成第二套容器路由。"""

    layout = DeploymentLayout(tmp_path / "deployments")
    active_release = layout.release_layout("release-active").root
    context = operator_control.OperatorContext(
        source_root=tmp_path / "source",
        profile_path=tmp_path / "profile.env",
        profile={},
        deployment_layout=layout,
        instance_root=tmp_path / "instance",
        active_release=active_release,
    )
    buildkit_image = "moby/buildkit:v0.24.0@sha256:" + "1" * 64
    builder = {
        "name": "lyraflock-builder",
        "buildx_version": "0.35.0",
        "buildkit_image": buildkit_image,
        "cache": {"max_used_space": "8gb", "reserved_space": "2gb"},
    }
    monkeypatch.setattr(
        operator_control,
        "load_deployment_index",
        lambda _layout: {"deployments": {"plan-id": {"release_id": "release-active"}}},
    )
    monkeypatch.setattr(
        operator_control,
        "_load_registered_promoted_run",
        lambda *_args, **_kwargs: ({"schema": PLAN_SCHEMA}, {}),
    )
    monkeypatch.setattr(operator_control, "plan_builder", lambda _plan: builder)
    resolved: list[tuple[str, str]] = []

    def resolve_identity(
        _runner: object,
        *,
        builder_name: str,
        buildkit_image: str,
    ) -> buildx_identity.BuildxBuilderIdentity:
        resolved.append((builder_name, buildkit_image))
        return buildx_identity.BuildxBuilderIdentity(
            builder_name=builder_name,
            node_name="registered-node",
            container_id="a" * 64,
            image_id="sha256:" + "b" * 64,
            worker_id_count=1,
            worker_label_count=1,
            container_label_count=0,
            worker_network=buildx_identity.PROJECT_BUILDKITD_WORKER_NETWORK,
        )

    monkeypatch.setattr(
        operator_control,
        "resolve_project_builder_identity",
        resolve_identity,
    )
    registry_config = _EMPTY_REGISTRY_CONFIG
    monkeypatch.setattr(
        operator_control,
        "resolve_engine_buildkit_registry_config",
        lambda _runner: registry_config,
    )
    monkeypatch.setattr(
        operator_control,
        "project_builder_registry_config_matches",
        lambda _runner, *, container_id, expected: (container_id == "a" * 64 and expected is registry_config),
    )
    verified_nested_mtu: list[str] = []

    def verify_nested_mtu(_runner: object, *, container_id: str) -> None:
        """记录 status 对共享只读 MTU 校验的唯一调用。"""

        verified_nested_mtu.append(container_id)

    monkeypatch.setattr(
        operator_control,
        "verify_project_builder_nested_mtu",
        verify_nested_mtu,
    )
    default_cache_command = ("docker", "buildx", "du", "--builder", "default")
    version_command = ("docker", "buildx", "version")
    project_cache_command = (
        "docker",
        "buildx",
        "du",
        "--builder",
        "lyraflock-builder",
    )
    runner = _RecordingRunner(
        {
            default_cache_command: CompletedCommand(
                default_cache_command,
                0,
                "Total: 0B",
                "",
            ),
            version_command: CompletedCommand(
                version_command,
                0,
                "github.com/docker/buildx v0.35.0",
                "",
            ),
            project_cache_command: CompletedCommand(
                project_cache_command,
                0,
                "Total: 1GB",
                "",
            ),
        }
    )

    status = operator_control._builder_status(context, runner)

    assert resolved == [("lyraflock-builder", buildkit_image)]
    assert verified_nested_mtu == ["a" * 64]
    assert status["available"] is True
    assert status["compliant"] is True
    assert status["buildkit_identity_compliant"] is True
    assert status["registry_config_compliant"] is True
    assert status["registry_mirror_count"] == 0
    assert status["public_ports_detected"] is False
    assert runner.commands == [
        default_cache_command,
        version_command,
        project_cache_command,
    ]

    monkeypatch.setattr(
        operator_control,
        "verify_project_builder_nested_mtu",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(buildx_identity.BuildxIdentityError("drift")),
    )
    nested_drift = operator_control._builder_status(context, runner)
    assert nested_drift == {
        "unmanaged_default_cache_query_ok": True,
        "unmanaged_default_cache_warning": False,
        "available": False,
        "compliant": False,
        "code": "PROJECT_BUILDER_DRIFT",
    }
    monkeypatch.setattr(
        operator_control,
        "verify_project_builder_nested_mtu",
        verify_nested_mtu,
    )

    project_query_failed = _RecordingRunner(
        {
            default_cache_command: CompletedCommand(
                default_cache_command,
                0,
                "Total: 0B",
                "",
            ),
            version_command: CompletedCommand(
                version_command,
                0,
                "github.com/docker/buildx v0.35.0",
                "",
            ),
            project_cache_command: CompletedCommand(
                project_cache_command,
                1,
                "",
                "unavailable",
            ),
        }
    )
    failed_status = operator_control._builder_status(context, project_query_failed)
    assert failed_status["compliant"] is False
    assert failed_status["cache_query_ok"] is False
    assert failed_status["code"] == "PROJECT_BUILDER_CACHE_UNAVAILABLE"

    default_query_failed = _RecordingRunner(
        {
            default_cache_command: CompletedCommand(
                default_cache_command,
                1,
                "",
                "unavailable",
            ),
            version_command: CompletedCommand(
                version_command,
                0,
                "github.com/docker/buildx v0.35.0",
                "",
            ),
            project_cache_command: CompletedCommand(
                project_cache_command,
                0,
                "Total: 1GB",
                "",
            ),
        }
    )
    warning_status = operator_control._builder_status(context, default_query_failed)
    assert warning_status["compliant"] is True
    assert warning_status["unmanaged_default_cache_query_ok"] is False
    assert warning_status["unmanaged_default_cache_warning"] is False
