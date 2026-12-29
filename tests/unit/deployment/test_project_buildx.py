"""验证项目 Buildx 原件、独立客户端和禁止回退或自动修补的执行边界。"""

from __future__ import annotations

import hashlib
import os
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from deploy import buildx_client as client
from deploy.bounded_subprocess import BoundedProcessExecutable, BoundedProcessResult
from deploy.control_plane import local_io as control
from deploy.control_plane.contracts import DeploymentControlError
from scripts.operations.container import install_buildx as installer
from tests.unit.deployment.support import TEST_CONTROL_ENVIRONMENT, diagnostic_code

_ROOT_REQUIRED = pytest.mark.skipif(
    sys.platform != "linux" or getattr(os, "geteuid", lambda: -1)() != 0,
    reason="项目插件安装须在 Linux 实际 root 身份及独占父链执行",
)


@pytest.mark.parametrize("digest", ("../outside", "a" * 63, "A" * 64))
def test_tool_identity_refuses_directory_aliases(digest: str) -> None:
    """目录身份必须是源码锁中的完整摘要。"""
    with pytest.raises(ValueError, match="buildx_client_identity_invalid"):
        client.ProjectBuildxIdentity("1.2.3", digest)


def test_buildx_arguments_bind_current_uid_without_environment_inheritance(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """执行器只消费实际 UID 的已核验目录，宿主环境不能提供替代配置。"""
    identity = client.ProjectBuildxIdentity("1.2.3", "a" * 64)
    selected = tmp_path / "client"
    verify = Mock(return_value=selected)
    monkeypatch.setattr(client, "os", SimpleNamespace(name="posix", geteuid=lambda: 1234))
    monkeypatch.setattr(client, "project_buildx_identity", lambda _root: identity)
    monkeypatch.setattr(client, "verify_project_buildx_client", verify)
    assert client.project_buildx_arguments(tmp_path, ("buildx", "version")) == (
        "--config", str(selected), "buildx", "version",
    )
    verify.assert_called_once_with(identity, uid=1234)


def test_control_runner_scopes_only_buildx_and_keeps_host_environment(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Buildx 绑定进入同一有界 Docker 原语，其他 Docker 查询保持原参数。"""
    selected = tmp_path / "client"
    bind = Mock(side_effect=lambda _root, arguments: ("--config", str(selected), *arguments))
    run = Mock(return_value=BoundedProcessResult(0, b"ok", b"", False, False, False, True))
    monkeypatch.setattr(control, "project_buildx_arguments", bind)
    monkeypatch.setattr(control, "run_bounded_process", run)
    runner = control.SubprocessCommandRunner(control_environment=TEST_CONTROL_ENVIRONMENT)
    runner.run(("docker", "buildx", "version"))
    first = run.call_args
    assert first.args == (BoundedProcessExecutable.DOCKER, ("--config", str(selected), "buildx", "version"))
    assert first.kwargs["env"] == TEST_CONTROL_ENVIRONMENT
    runner.run(("docker", "version"))
    assert run.call_args.args == (BoundedProcessExecutable.DOCKER, ("version",))
    assert bind.call_count == 1


def test_unavailable_project_plugin_never_executes_global_fallback(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """项目工具缺失先关闭执行，不运行宿主同名插件。"""
    run = Mock()
    monkeypatch.setattr(control, "run_bounded_process", run)
    monkeypatch.setattr(control, "project_buildx_arguments", Mock(side_effect=ValueError("missing")))
    runner = control.SubprocessCommandRunner(control_environment=TEST_CONTROL_ENVIRONMENT)
    with pytest.raises(DeploymentControlError) as captured:
        runner.run(("docker", "buildx", "version"))
    assert diagnostic_code(captured) == "PROJECT_BUILDX_CLIENT_INVALID"
    run.assert_not_called()


@pytest.fixture
def buildx_original_fixture(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> tuple[client.ProjectBuildxIdentity, Path, bytes]:
    """在独占测试根构造合成工具原件，不读取或修改任何宿主插件。"""
    original = b"synthetic-buildx-official-bytes-for-security-test"
    identity = client.ProjectBuildxIdentity("1.2.3", hashlib.sha256(original).hexdigest())
    monkeypatch.setattr(client, "DEPLOYMENT_BUILDX_TOOL_ROOT", tmp_path / "tools")
    monkeypatch.setattr(installer, "project_buildx_identity", lambda _root: identity)
    asset_root = tmp_path / "assets"
    (asset_root / "buildx").mkdir(parents=True)
    (asset_root / "buildx/original").write_bytes(original)
    item = SimpleNamespace(relative_path="original", digest=identity.sha256)
    monkeypatch.setattr(installer, "plan_groups", lambda *_args, **_kwargs: (
        SimpleNamespace(relative_root="buildx", files=(item,)),
    ))
    return identity, asset_root, original


@pytest.mark.requires_root
@_ROOT_REQUIRED
def test_root_install_preserves_original_and_separates_client_owners(
    tmp_path: Path, buildx_original_fixture: tuple[client.ProjectBuildxIdentity, Path, bytes],
) -> None:
    """同一原件可服务独立客户端；特权身份不消费其他 UID 的状态。"""
    identity, assets, original = buildx_original_fixture
    first = installer.install_project_buildx(tmp_path, assets, client_uid=0, client_gid=0)
    second = installer.install_project_buildx(tmp_path, assets, client_uid=1234, client_gid=1234)
    assert first != second
    assert first.stat().st_uid == 0 and second.stat().st_uid == 1234
    assert identity.binary.read_bytes() == original == (assets / "buildx/original").read_bytes()
    assert client.verify_project_buildx_client(identity, uid=0) == first
    assert client.verify_project_buildx_client(identity, uid=1234) == second
    before = identity.binary.stat()
    assert installer.install_project_buildx(tmp_path, assets, client_uid=0, client_gid=0) == first
    after = identity.binary.stat()
    assert (before.st_ino, before.st_mtime_ns) == (after.st_ino, after.st_mtime_ns)


@pytest.mark.requires_root
@_ROOT_REQUIRED
@pytest.mark.parametrize("damage", ("binary", "configuration", "binary-mode", "client-owner", "client-mode"))
def test_existing_tool_or_client_drift_is_preserved_and_rejected(
    tmp_path: Path, buildx_original_fixture: tuple[client.ProjectBuildxIdentity, Path, bytes], damage: str,
) -> None:
    """重装与执行均拒绝既有污染，不删除、改写或恢复成预期字节。"""
    identity, assets, _original = buildx_original_fixture
    root = installer.install_project_buildx(tmp_path, assets, client_uid=0, client_gid=0)
    leaf = identity.binary if damage.startswith("binary") else root / "config.json"
    if damage == "binary":
        leaf.write_bytes(b"unexpected-write")
    elif damage == "configuration":
        leaf.write_text('{"cliPluginsExtraDirs":["/unexpected"]}\n', encoding="utf-8")
    elif damage == "binary-mode":
        leaf.chmod(0o777)
    elif damage == "client-owner":
        os.chown(root, 1234, 1234)
    elif damage == "client-mode":
        root.chmod(0o777)
    before = (leaf.read_bytes(), leaf.stat().st_mode, root.stat().st_uid, root.stat().st_mode)
    with pytest.raises((OSError, ValueError)):
        client.verify_project_buildx_client(identity, uid=0)
    with pytest.raises((OSError, ValueError)):
        installer.install_project_buildx(tmp_path, assets, client_uid=0, client_gid=0)
    assert (leaf.read_bytes(), leaf.stat().st_mode, root.stat().st_uid, root.stat().st_mode) == before


def test_bad_original_fails_before_any_installation_write(
    tmp_path: Path, buildx_original_fixture: tuple[client.ProjectBuildxIdentity, Path, bytes],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """来源摘要不符时不建立工具根；宿主身份不属于此字节校验断言。"""
    monkeypatch.setattr(installer, "sys", SimpleNamespace(platform="linux"))
    monkeypatch.setattr(installer, "platform", SimpleNamespace(machine=lambda: "x86_64"))
    monkeypatch.setattr(installer, "os", SimpleNamespace(geteuid=lambda: 0))
    identity, assets, _original = buildx_original_fixture
    (assets / "buildx/original").write_bytes(b"unexpected-original")
    with pytest.raises(ValueError, match="buildx_install_original_mismatch"):
        installer.install_project_buildx(tmp_path, assets, client_uid=0, client_gid=0)
    assert not identity.root.exists()
    assert (assets / "buildx/original").read_bytes() == b"unexpected-original"
