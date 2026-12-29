"""验证 Docker Engine mirror 到项目 BuildKit 配置的安全投影。"""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace

import pytest

import deploy.control_plane.build as control_plane
from deploy import buildx_identity
from deploy.control_plane.contracts import PLAN_SCHEMA, CompletedCommand, DeploymentControlError
from tests.unit.deployment.support import StaticCommandRunner


@pytest.fixture(autouse=True)
def _stub_nested_mtu_candidate_edge(monkeypatch: pytest.MonkeyPatch) -> None:
    """隔离本文件的 registry 配置职责，不合成 BuildKit 容器网络。"""

    monkeypatch.setattr(
        control_plane,
        "ensure_project_builder_nested_mtu",
        lambda *_args, **_kwargs: None,
    )
    monkeypatch.setattr(
        control_plane,
        "project_builder_registration_exists",
        lambda *_args, **_kwargs: True,
    )


def _runner(stdout: str) -> StaticCommandRunner:
    """返回只响应固定 Docker mirror 查询的命令替身。

    参数:
        stdout（str）表示合成 ``docker info`` 命令的完整标准输出。

    返回:
        StaticCommandRunner: 已绑定唯一允许命令和指定输出的记录型替身。
    """

    command = buildx_identity._DOCKER_REGISTRY_MIRRORS_COMMAND
    return StaticCommandRunner({command: CompletedCommand(command, 0, stdout, "")})


def _mirror_url(
    authority: str,
    *,
    path: str = "/",
    scheme: str = "https",
) -> str:
    """构造只进入隔离测试输入的镜像源 URL。

    参数:
        authority（str）表示测试需要覆盖的 authority 文本。
        path（str）表示根路径或故障注入路径。
        scheme（str）表示 HTTPS 正常值或待拒绝的协议值。

    返回:
        str: 由分离片段组成、不会成为仓库静态端点的测试 URL。
    """

    return f"{scheme}:{'//'}{authority}{path}"


def test_registry_projection_preserves_priority_and_matches_container_toml() -> None:
    """HTTPS mirror 顺序与容器内 TOML 语义必须同时闭合。"""

    config = buildx_identity.resolve_engine_buildkit_registry_config(
        _runner(
            json.dumps(
                [
                    _mirror_url("mirror-one.example"),
                    _mirror_url("mirror-two.example:5443"),
                ]
            )
        )
    )
    content = config.rendered_bytes().decode()

    assert config.mirror_count == 2
    assert 'mirrors = ["mirror-one.example", "mirror-two.example:5443"]' in content

    container_id = "a" * 64
    command = (
        "docker",
        "container",
        "exec",
        container_id,
        "cat",
        buildx_identity._BUILDKIT_CONFIG_PATH,
    )
    semantic_equivalent = content.replace('"mirror-one.example"', "'mirror-one.example'")
    runner = StaticCommandRunner({command: CompletedCommand(command, 0, semantic_equivalent, "")})

    assert buildx_identity.project_builder_registry_config_matches(
        runner,
        container_id=container_id,
        expected=config,
    )


def test_registry_projection_normalizes_docker_null_to_empty_mirrors() -> None:
    """Docker 未配置 mirror 时可能返回的 null 必须形成明确空投影。"""

    config = buildx_identity.resolve_engine_buildkit_registry_config(_runner("null"))

    assert config.mirror_count == 0
    assert config.rendered_bytes() == b'[registry."docker.io"]\n  mirrors = []\n'


@pytest.mark.parametrize(
    "stdout",
    (
        "not-json",
        "{}",
        json.dumps([_mirror_url("mirror.example", scheme="http")]),
        json.dumps([_mirror_url("user@mirror.example")]),
        json.dumps([_mirror_url("mirror.example", path="/nested")]),
        json.dumps([_mirror_url("mirror.example:0")]),
        json.dumps([_mirror_url("mirror.example"), _mirror_url("MIRROR.example")]),
        json.dumps([_mirror_url("invalid_host.example")]),
        json.dumps([_mirror_url(f"mirror-{index}.example") for index in range(17)]),
    ),
)
def test_registry_projection_rejects_ambiguous_or_unsafe_inputs(stdout: str) -> None:
    """非闭集输入不得进入 BuildKit 配置。"""

    with pytest.raises(buildx_identity.BuildkitRegistryConfigError):
        buildx_identity.resolve_engine_buildkit_registry_config(_runner(stdout))


def test_candidate_rebuilds_drifted_builder_with_engine_mirrors_and_keeps_state(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """已证实归属的旧配置 builder 必须保留缓存重建并删除临时地址材料。"""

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
        },
        candidate_root=tmp_path,
    )
    version = ("docker", "buildx", "version")
    mirrors = buildx_identity._DOCKER_REGISTRY_MIRRORS_COMMAND
    remove = ("docker", "buildx", "rm", "--force", "--keep-state", "lyraflock-builder")
    config_path = tmp_path / ".buildkitd.toml"
    runner = StaticCommandRunner(
        {
            version: CompletedCommand(version, 0, "github.com/docker/buildx v0.35.0", ""),
            mirrors: CompletedCommand(
                mirrors,
                0,
                json.dumps([_mirror_url("mirror.example")]),
                "",
            ),
        },
        fallback=CompletedCommand((), 0, "", ""),
    )
    identity = buildx_identity.BuildxBuilderIdentity(
        builder_name="lyraflock-builder",
        node_name="registered-node",
        container_id="a" * 64,
        image_id="sha256:" + "b" * 64,
        worker_id_count=1,
        worker_label_count=1,
        container_label_count=0,
        worker_network=buildx_identity.PROJECT_BUILDKITD_WORKER_NETWORK,
    )
    monkeypatch.setattr(
        control_plane,
        "resolve_project_builder_identity",
        lambda *_args, **_kwargs: identity,
    )
    matches = iter((False, True))
    monkeypatch.setattr(
        control_plane,
        "project_builder_registry_config_matches",
        lambda *_args, **_kwargs: next(matches),
    )

    # 故障注入替身：最小 context 只覆盖重建分支读取的 plan 与候选根，不构造完整发布材料。
    result = control_plane._ensure_project_builder(context, runner)  # type: ignore[arg-type]

    assert result["registry_mirror_count"] == 1
    assert not config_path.exists()
    assert remove in runner.commands
    create = next(command for command in runner.commands if command[:3] == ("docker", "buildx", "create"))
    assert create[-3:] == (
        "--buildkitd-config",
        str(config_path),
        buildx_identity.PROJECT_BUILDER_DOCKER_ENDPOINT,
    )
    assert create[create.index("--buildkitd-flags") + 1] == (
        buildx_identity.PROJECT_BUILDKITD_WORKER_NETWORK_FLAG
    )
    assert create.count("--buildkitd-flags") == 1
    assert create.count(buildx_identity.PROJECT_BUILDKITD_WORKER_NETWORK_FLAG) == 1
    assert runner.commands.index(remove) < runner.commands.index(create)


def test_candidate_rebuilds_only_daemon_command_drift_under_same_builder_name(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """其余身份已闭合但 daemon 命令漂移时，丢弃不受信状态并重建同名 builder。"""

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
        },
        candidate_root=tmp_path,
    )
    version = ("docker", "buildx", "version")
    mirrors = buildx_identity._DOCKER_REGISTRY_MIRRORS_COMMAND
    remove = ("docker", "buildx", "rm", "--force", "lyraflock-builder")
    runner = StaticCommandRunner(
        {
            version: CompletedCommand(version, 0, "github.com/docker/buildx v0.35.0", ""),
            mirrors: CompletedCommand(mirrors, 0, "[]", ""),
        },
        fallback=CompletedCommand((), 0, "", ""),
    )
    identity = buildx_identity.BuildxBuilderIdentity(
        builder_name="lyraflock-builder",
        node_name="registered-node",
        container_id="a" * 64,
        image_id="sha256:" + "b" * 64,
        worker_id_count=1,
        worker_label_count=1,
        container_label_count=0,
        worker_network=buildx_identity.PROJECT_BUILDKITD_WORKER_NETWORK,
    )
    resolutions = iter(
        (
            buildx_identity.BuildxWorkerNetworkDriftError("drift"),
            identity,
        )
    )

    def resolve_identity(*_args: object, **_kwargs: object) -> buildx_identity.BuildxBuilderIdentity:
        """首次报告专用漂移，重建后返回已闭合身份。"""

        resolved = next(resolutions)
        if isinstance(resolved, Exception):
            raise resolved
        return resolved

    monkeypatch.setattr(control_plane, "resolve_project_builder_identity", resolve_identity)
    monkeypatch.setattr(
        control_plane,
        "project_builder_registry_config_matches",
        lambda *_args, **_kwargs: True,
    )

    # 故障注入替身：最小 context 只覆盖 daemon 命令重建分支，不构造完整发布材料。
    result = control_plane._ensure_project_builder(context, runner)  # type: ignore[arg-type]

    assert result["name"] == "lyraflock-builder"
    create = next(command for command in runner.commands if command[:3] == ("docker", "buildx", "create"))
    assert remove in runner.commands
    assert not any(
        "--keep-state" in command
        for command in runner.commands
        if command[:3] == ("docker", "buildx", "rm")
    )
    assert create[create.index("--name") + 1] == "lyraflock-builder"
    assert create[create.index("--buildkitd-flags") + 1] == (
        buildx_identity.PROJECT_BUILDKITD_WORKER_NETWORK_FLAG
    )
    assert create.count("--buildkitd-flags") == 1
    assert create.count(buildx_identity.PROJECT_BUILDKITD_WORKER_NETWORK_FLAG) == 1


def test_daemon_command_drift_does_not_remove_builder_without_rebuild_root(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """daemon 命令漂移且缺少临时配置根时失败关闭，不得移除仍可诊断的 builder。"""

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
    version = ("docker", "buildx", "version")
    mirrors = buildx_identity._DOCKER_REGISTRY_MIRRORS_COMMAND
    runner = StaticCommandRunner(
        {
            version: CompletedCommand(version, 0, "github.com/docker/buildx v0.35.0", ""),
            mirrors: CompletedCommand(mirrors, 0, "[]", ""),
        },
        fallback=CompletedCommand((), 0, "", ""),
    )
    monkeypatch.setattr(
        control_plane,
        "resolve_project_builder_identity",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(
            buildx_identity.BuildxWorkerNetworkDriftError("drift")
        ),
    )

    with pytest.raises(DeploymentControlError) as captured:
        # 故障注入替身：最小 context 刻意缺少重建 root，用于验证漂移时固定失败关闭。
        control_plane._ensure_project_builder(context, runner)  # type: ignore[arg-type]

    assert captured.value.diagnostics[0].code == "BUILDX_BUILDER_CONTRACT_INVALID"
    assert not any(command[:3] == ("docker", "buildx", "rm") for command in runner.commands)
