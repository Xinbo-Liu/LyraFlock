"""边缘宿主安装闭集、策略渲染和原子文件发布测试。"""

from __future__ import annotations

import json
import os
import stat
import subprocess
import sys
from collections.abc import Callable
from contextlib import nullcontext
from dataclasses import replace
from pathlib import Path, PurePosixPath
from unittest.mock import Mock

import pytest

from agent_contracts.deployment.python_runtime import (
    RELEASE_IDENTITY_PATH,
    PythonRuntimeContractError,
)
from deploy.control_plane.contracts import DeploymentControlError, Diagnostic
from scripts.operations.edge_security import install
from scripts.operations.edge_security.install import (
    InstallArtifact,
    _atomic_install,
    _ensure_install_parent,
    _install_artifact_transaction,
    _read_regular_file,
    _require_systemd_unit_directory,
    _require_units_inactive,
    _run_system_command,
    _snapshot_install_target,
    _validated_source_root,
    build_install_artifacts,
    render_systemd_units,
    verify_installation,
)
from scripts.operations.edge_security.runtime import (
    EdgeRuntimePolicy,
    EdgeSecurityError,
    load_edge_runtime_policy,
)

ROOT = Path(__file__).resolve().parents[3]
POLICY_PATH = ROOT / "deploy/runtime-policy.json"
TEST_PYTHON_EXECUTABLE = PurePosixPath("/synthetic/runtime/python")


@pytest.fixture(autouse=True)
def isolated_host_coordination(monkeypatch: pytest.MonkeyPatch) -> None:
    """文件事务只操作 pytest 目录，不占用真实宿主协调文件。"""

    monkeypatch.setattr(install, "host_mutation_lock", nullcontext)


@pytest.fixture
def isolated_install_parent_trust(monkeypatch: pytest.MonkeyPatch) -> None:
    """把 pytest 独占目录限定为已通过证明的安装祖先，同时保留 POSIX 创建路径。"""

    monkeypatch.setattr(install, "_POSIX_HOST", True)
    monkeypatch.setattr(
        install,
        "validate_root_controlled_directory",
        lambda path: path,
    )


def _isolated_policy(
    tmp_path: Path,
    *,
    policy_path: Path = POLICY_PATH,
) -> EdgeRuntimePolicy:
    """把安装目标投影到 pytest 临时目录并保留正式策略的运行语义。

    参数:
        tmp_path（Path）表示 pytest 独占目录。
        policy_path（Path）表示需要加载并投影安装路径的策略文件。

    返回:
        EdgeRuntimePolicy: 只替换 systemd 安装路径的不可变策略。
    """

    policy = load_edge_runtime_policy(policy_path)
    systemd = replace(
        policy.systemd,
        acl_unit="custom-edge-acl.service",
        gateway_unit="custom-edge-gateway.service",
        unit_directory=tmp_path / "systemd",
        runtime_source=Path("scripts/operations/edge_security/runtime.py"),
        runtime_executable=tmp_path / "libexec/edge-runtime",
        operator_source=Path("deploy/deploy.py"),
        operator_executable=tmp_path / "bin/lyfk",
        policy_path=tmp_path / "etc/edge-policy.json",
        release_pointer_path=tmp_path / "etc/current-release",
    )
    return replace(policy, systemd=systemd)


def _write_operator_source(
    release: Path,
    policy: EdgeRuntimePolicy,
) -> Path:
    """在合成 release 中建立策略登记的唯一人工命令模块。

    参数:
        release（Path）表示测试材料 release 根。
        policy（EdgeRuntimePolicy）表示人工入口相对路径真源。

    返回:
        Path: 已建立且可由精确发布 Python 编译的合成人工命令模块。
    """

    operator_source = policy.systemd.operator_source
    source = release / operator_source
    source.parent.mkdir(parents=True, exist_ok=True)
    source.write_text('"""synthetic operator module"""\n', encoding="utf-8")
    return source


def test_systemd_renderer_uses_only_policy_names_and_paths(tmp_path: Path) -> None:
    """自定义安装值必须完整进入 unit，且不得残留默认 unit 或路径。

    参数:
        tmp_path（Path）表示 pytest 独占安装布局。
    """

    policy = _isolated_policy(tmp_path)
    original_acl_unit = policy.systemd.acl_unit
    original_gateway_unit = policy.systemd.gateway_unit
    original_runtime_executable = policy.systemd.runtime_executable.as_posix()
    policy = replace(
        policy,
        systemd=replace(
            policy.systemd,
            acl_unit="synthetic-acl.service",
            gateway_unit="synthetic-gateway.service",
            unit_directory=Path("/custom/systemd"),
            runtime_executable=Path("/custom/bin/edge-runtime"),
            policy_path=Path("/custom/etc/edge-policy.json"),
            release_pointer_path=Path("/custom/etc/current-release"),
        ),
    )
    units = render_systemd_units(policy)
    assert set(units) == {
        policy.systemd.unit_directory / unit
        for unit in policy.systemd.unit_names
    }
    combined = b"\n".join(artifact.content for artifact in units.values()).decode("utf-8")
    assert policy.systemd.acl_unit in combined
    assert policy.systemd.gateway_unit in combined
    assert policy.systemd.runtime_executable.as_posix() in combined
    assert policy.systemd.policy_path.as_posix() in combined
    assert original_acl_unit not in combined
    assert original_gateway_unit not in combined
    assert original_runtime_executable not in combined
    assert " --policy " in combined


@pytest.fixture
def registered_entry(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """只隔离入口登记读取，双入口的实际登记和冻结模板由实例隔离测试覆盖。"""

    instance_entry = tmp_path / "instance/bin/lyfk"
    monkeypatch.setattr(
        install, "_registered_operator_artifacts", lambda *args, **kwargs: (instance_entry, b"registered operator"),
    )
    return instance_entry


def test_install_artifact_builder_has_one_closed_target_set(
    registered_entry: Path,
    tmp_path: Path,
) -> None:
    """运行入口、策略、指针和 unit 必须由当前 release 生成唯一目标闭集。

    参数:
        tmp_path（Path）表示 pytest 独占 release 和安装布局。
    """

    release = tmp_path / "release"
    runtime_source = release / "scripts/operations/edge_security/runtime.py"
    runtime_source.parent.mkdir(parents=True)
    runtime_source.write_bytes((ROOT / "scripts/operations/edge_security/runtime.py").read_bytes())
    policy_source = release / "deploy/runtime-policy.json"
    policy_source.parent.mkdir()
    policy_source.write_bytes(POLICY_PATH.read_bytes())
    policy = _isolated_policy(tmp_path / "installed")
    _write_operator_source(release, policy)

    artifacts = build_install_artifacts(
        policy,
        policy_source=policy_source,
        release_root=release,
        python_executable=TEST_PYTHON_EXECUTABLE,
    )

    expected_targets = {
        *policy.systemd.managed_file_targets,
        *render_systemd_units(policy),
    }
    assert set(artifacts) == expected_targets | {registered_entry}
    assert artifacts[policy.systemd.runtime_executable].mode == 0o755
    assert artifacts[policy.systemd.operator_executable].mode == 0o755
    runtime_content = artifacts[policy.systemd.runtime_executable].content
    assert runtime_content.startswith(b"#!/bin/sh\n")
    assert runtime_content.split(b"\n", 2)[2] == runtime_source.read_bytes()
    assert artifacts[policy.systemd.policy_path].content == POLICY_PATH.read_bytes()
    assert artifacts[policy.systemd.operator_executable] == artifacts[registered_entry]
    assert artifacts[registered_entry].content == b"registered operator"
    assert artifacts[policy.systemd.release_pointer_path].content == (release.as_posix() + "\n").encode("utf-8")
    assert tuple(artifacts)[-1] == policy.systemd.operator_executable


@pytest.mark.platform_linux
@pytest.mark.skipif(sys.platform != "linux", reason="边缘运行入口使用 Linux /bin/sh")
@pytest.mark.parametrize(
    "hostile_environment", [False, True], ids=["empty-python-environment", "hostile-python-environment"],
)
def test_runtime_entry_isolates_imports_and_never_writes_bytecode(
    tmp_path: Path,
    hostile_environment: bool,
) -> None:
    """长中文路径下真实执行隔离入口；解释器链接仅用于启动适配，不充当正式工具原件。"""

    policy = _isolated_policy(tmp_path)
    executable = tmp_path / "edge-runtime"
    module = tmp_path / "explicit_module.py"
    module.write_text("VALUE = 17\n", encoding="utf-8")
    (tmp_path / "json.py").write_text("raise RuntimeError('adjacent import was trusted')\n", encoding="utf-8")
    untrusted = tmp_path / "untrusted"
    untrusted.mkdir()
    (untrusted / "json.py").write_text("raise RuntimeError('environment import was trusted')\n", encoding="utf-8")
    python = tmp_path / ("解释器 路径" * 12) / ("位置 " * 12) / "python '$(false)"
    python.parent.mkdir(parents=True)
    python.symlink_to(Path(sys.executable).resolve())
    assert len(str(python).encode("utf-8")) > 255
    source = (
        "from __future__ import annotations\n"
        "import json, sys\n"
        "from importlib.util import spec_from_file_location, module_from_spec\n"
        f"spec = spec_from_file_location('explicit_module', {str(module)!r})\n"
        "module = module_from_spec(spec)\n"
        "spec.loader.exec_module(module)\n"
        "print(json.dumps([sys.flags.isolated, sys.flags.dont_write_bytecode, sys.flags.no_site, "
        "module.VALUE, sys.argv[1:], __file__]))\n"
    ).encode()
    executable.write_bytes(install._render_runtime_content(
        policy, source, python_executable=PurePosixPath(python.as_posix()),
    ))
    executable.chmod(0o755)
    environment = {key: value for key, value in os.environ.items() if not key.startswith("PYTHON")}
    environment["PATH"] = ""
    redirected_cache = tmp_path / "redirected-cache"
    if hostile_environment:
        environment.update({
            "PYTHONPATH": str(untrusted),
            "PYTHONDONTWRITEBYTECODE": "0",
            "PYTHONNOUSERSITE": "0",
            "PYTHONPYCACHEPREFIX": str(redirected_cache),
        })
    completed = subprocess.run(
        [str(executable), "参数 A", "$literal"], cwd=tmp_path, env=environment,
        capture_output=True, text=True, timeout=10, check=True,
    )
    assert json.loads(completed.stdout) == [1, 1, 1, 17, ["参数 A", "$literal"], str(executable)]
    assert completed.stderr == ""
    assert not tuple(tmp_path.rglob("*.pyc"))
    assert not redirected_cache.exists()


def test_operator_contract_probe_uses_exact_isolated_release_route(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """语法有效并不足够；安装前必须由精确 Python 证明隐藏人工入口协议。"""

    release = tmp_path / "release"
    release.mkdir()
    policy = _isolated_policy(tmp_path / "installed")
    current_python = PurePosixPath(Path(sys.executable).resolve().as_posix())
    observed: dict[str, object] = {}

    def successful_probe(
        executable: object,
        arguments: object,
        **options: object,
    ) -> Mock:
        observed["executable"] = executable
        observed["arguments"] = arguments
        observed.update(options)
        return Mock(
            returncode=0,
            stdout=b"lyraflockOperatorEntry/v1\n",
            stderr=b"",
            stdout_truncated=False,
            stderr_truncated=False,
            timed_out=False,
            capture_complete=True,
        )

    monkeypatch.setattr(install, "run_bounded_process", successful_probe)
    install._validate_operator_contract(
        policy,
        release_root=release,
        python_executable=current_python,
    )

    operator_source = release / policy.systemd.operator_source
    assert observed["arguments"] == (
        "-B",
        operator_source.as_posix(),
        "--operator",
        "--contract-probe",
    )
    assert observed["cwd"] == release
    environment = observed["env"]
    assert str(observed["executable"]) == str(current_python)
    assert isinstance(environment, dict)
    assert environment == {
        "LANG": "C.UTF-8",
        "LC_ALL": "C.UTF-8",
        "PYTHONDONTWRITEBYTECODE": "1",
        "PYTHONNOUSERSITE": "1",
        "PYTHONSAFEPATH": "1",
        "PYTHONUTF8": "1",
        "PYTHONPATH": release.as_posix(),
    }

    monkeypatch.setattr(
        install,
        "run_bounded_process",
        lambda *_args, **_kwargs: Mock(
            returncode=0,
            stdout=b"",
            stderr=b"",
            stdout_truncated=False,
            stderr_truncated=False,
            timed_out=False,
            capture_complete=True,
        ),
    )
    with pytest.raises(EdgeSecurityError, match="稳定路由协议"):
        install._validate_operator_contract(
            policy,
            release_root=release,
            python_executable=current_python,
        )


def test_unregistered_installation_has_no_operator_fallback(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """缺少登记时不得根据一个普通入口脚本生成安装材料。"""

    from deploy.control_plane import instance

    monkeypatch.setattr(instance, "load_release_instance_binding", lambda _: None)
    with pytest.raises(EdgeSecurityError, match="实例登记"):
        install._registered_operator_artifacts(
            _isolated_policy(tmp_path), release=tmp_path, policy_source=POLICY_PATH,
            python_executable=TEST_PYTHON_EXECUTABLE,
        )


def test_install_artifact_builder_rejects_external_or_linked_sources(
    tmp_path: Path,
    symlink_path: Callable[[Path, Path], None],
) -> None:
    """release 外策略和链接运行入口都必须在生成安装闭集前失败。"""

    release = tmp_path / "release"
    runtime_source = release / "scripts/operations/edge_security/runtime.py"
    runtime_source.parent.mkdir(parents=True)
    real_runtime = tmp_path / "real-runtime.py"
    real_runtime.write_text('"""synthetic runtime"""', encoding="utf-8")
    symlink_path(runtime_source, real_runtime)
    policy = _isolated_policy(tmp_path / "installed")
    external_policy = tmp_path / "policy.json"
    external_policy.write_bytes(POLICY_PATH.read_bytes())

    with pytest.raises(EdgeSecurityError, match="材料 release"):
        build_install_artifacts(
            policy,
            policy_source=external_policy,
            release_root=release,
            python_executable=TEST_PYTHON_EXECUTABLE,
        )
    with pytest.raises(EdgeSecurityError, match="规范路径"):
        build_install_artifacts(
            policy,
            policy_source=release / ".." / external_policy.name,
            release_root=release,
            python_executable=TEST_PYTHON_EXECUTABLE,
        )

    internal_policy = release / "deploy/runtime-policy.json"
    internal_policy.parent.mkdir()
    internal_policy.write_bytes(POLICY_PATH.read_bytes())
    with pytest.raises(EdgeSecurityError, match="无链接"):
        build_install_artifacts(
            policy,
            policy_source=internal_policy,
            release_root=release,
            python_executable=TEST_PYTHON_EXECUTABLE,
        )


def test_install_artifact_builder_rejects_interpreter_or_target_ambiguity(
    registered_entry: Path,
    tmp_path: Path,
) -> None:
    """解释器假设、非规范路径和安装角色冲突必须在写入前失败。

    参数:
        tmp_path（Path）表示 pytest 独占 release 和安装布局。
    """

    release = tmp_path / "release"
    runtime_source = release / "scripts/operations/edge_security/runtime.py"
    runtime_source.parent.mkdir(parents=True)
    runtime_source.write_text('"""synthetic runtime"""', encoding="utf-8")
    policy_source = release / "deploy/runtime-policy.json"
    policy_source.parent.mkdir()
    policy_source.write_bytes(POLICY_PATH.read_bytes())
    policy = _isolated_policy(tmp_path / "installed")
    _write_operator_source(release, policy)

    with pytest.raises(EdgeSecurityError, match="规范绝对路径"):
        build_install_artifacts(
            policy,
            policy_source=policy_source,
            release_root=release,
            python_executable=PurePosixPath("relative/python"),
        )

    with pytest.raises(EdgeSecurityError, match="控制字符"):
        build_install_artifacts(
            policy,
            policy_source=policy_source,
            release_root=release,
            python_executable=PurePosixPath("/synthetic/runtime/python\npath"),
        )

    runtime_source.write_text("#!/synthetic/runtime/python\n", encoding="utf-8")
    with pytest.raises(EdgeSecurityError, match="不得保存解释器路径"):
        build_install_artifacts(
            policy,
            policy_source=policy_source,
            release_root=release,
            python_executable=TEST_PYTHON_EXECUTABLE,
        )

    runtime_source.write_text('"""synthetic runtime"""', encoding="utf-8")
    operator_source = release / policy.systemd.operator_source
    operator_source.write_text("if invalid syntax", encoding="utf-8")
    with pytest.raises(EdgeSecurityError, match="人工运维入口模块无法.*编译"):
        build_install_artifacts(
            policy,
            policy_source=policy_source,
            release_root=release,
            python_executable=TEST_PYTHON_EXECUTABLE,
        )
    _write_operator_source(release, policy)

    conflicting_policy = replace(
        policy,
        systemd=replace(
            policy.systemd,
            policy_path=policy.systemd.runtime_executable,
        ),
    )
    with pytest.raises(EdgeSecurityError, match="唯一绝对目标"):
        build_install_artifacts(
            conflicting_policy,
            policy_source=policy_source,
            release_root=release,
            python_executable=TEST_PYTHON_EXECUTABLE,
        )


def test_atomic_install_creates_only_absent_target(tmp_path: Path) -> None:
    """缺席目标可创建，任何既有文件均不覆盖。"""

    target = tmp_path / "runtime"
    _atomic_install(target, InstallArtifact(b"new", 0o600))
    state = target.stat()
    with pytest.raises(EdgeSecurityError):
        _atomic_install(target, InstallArtifact(b"blocked", 0o600))
    assert target.read_bytes() == b"new"
    assert os.path.samestat(state, target.stat())
    if os.name == "posix":
        assert stat.S_IMODE(target.stat().st_mode) == 0o600


def test_atomic_install_never_follows_links(
    tmp_path: Path, symlink_path: Callable[[Path, Path], None],
) -> None:
    """链接与链接目标都不得被改写。"""

    target = tmp_path / "runtime"
    target.write_bytes(b"new")
    link = tmp_path / "runtime-link"
    symlink_path(link, target)
    with pytest.raises(EdgeSecurityError, match="链接"):
        _atomic_install(link, InstallArtifact(b"blocked", 0o600))
    assert target.read_bytes() == b"new"


def test_install_refuses_non_linux_root_before_writing(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """非 Linux root 调用不得建立任何安装父目录。

    参数:
        tmp_path（Path）表示 pytest 独占目标目录。
        monkeypatch（pytest.MonkeyPatch）表示隔离平台身份判断。
    """

    policy = _isolated_policy(tmp_path)
    artifacts = {tmp_path / "not-created/runtime": InstallArtifact(b"content", 0o755)}
    monkeypatch.setattr(os, "name", "nt")

    with pytest.raises(EdgeSecurityError, match="Linux root"):
        install.install_edge_runtime(policy, artifacts)
    assert not (tmp_path / "not-created").exists()


def test_install_transaction_cleans_only_its_created_targets_after_failure(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    isolated_install_parent_trust: None,
) -> None:
    """第二个目标失败时必须清理首个文件且不保留新目标。

    参数:
        tmp_path（Path）表示 pytest 独占安装目录。
        monkeypatch（pytest.MonkeyPatch）表示注入第二个目标失败并隔离 systemd。
        isolated_install_parent_trust（None）表示本用例只隔离父目录 root 身份证明。
    """

    policy = _isolated_policy(tmp_path)
    first = tmp_path / "installed/first"
    second = tmp_path / "installed/second"
    first.parent.mkdir()
    with pytest.raises(EdgeSecurityError, match="缺少人工运维入口制品"):
        _install_artifact_transaction(policy, {})
    artifacts = {
        first: InstallArtifact(b"new-first", 0o600),
        second: InstallArtifact(b"new-second", 0o600),
        policy.systemd.operator_executable: InstallArtifact(
            b"registered operator", 0o755
        ),
    }
    original_install = install._atomic_install

    def fail_second(
        path: Path,
        artifact: InstallArtifact,
        *,
        effect: install._AtomicInstallEffect | None = None,
    ) -> None:
        """只拒绝第二个新制品，允许首个发布和回滚。"""

        if path == second and artifact.content == b"new-second":
            raise EdgeSecurityError("synthetic second target failure")
        original_install(path, artifact, effect=effect)

    monkeypatch.setattr(install, "_atomic_install", fail_second)
    monkeypatch.setattr(install, "_install_target_has_valid_owner", lambda _metadata: True)
    monkeypatch.setattr(
        install,
        "_run_system_command",
        lambda executable, arguments, **kwargs: subprocess.CompletedProcess(
            arguments,
            0,
            "",
            "",
        ),
    )
    monkeypatch.setattr(install, "verify_installation", lambda *args: None)

    with pytest.raises(EdgeSecurityError, match="synthetic"):
        _install_artifact_transaction(policy, artifacts)
    assert not first.exists()
    assert not second.exists()


@pytest.fixture
def isolated_artifact_transaction_host(
    monkeypatch: pytest.MonkeyPatch,
    isolated_install_parent_trust: None,
) -> None:
    """隔离 systemd 与 root owner 探针，保留真实文件 mutation 和恢复原语。"""

    monkeypatch.setattr(install, "_install_target_has_valid_owner", lambda _metadata: True)
    result = subprocess.CompletedProcess(("systemctl",), 0, "", "")
    monkeypatch.setattr(install, "_run_system_command", lambda *_args, **_kwargs: result)
    monkeypatch.setattr(install, "verify_installation", lambda *_args: None)
    monkeypatch.setattr(install, "_require_units_inactive", lambda _policy: None)


@pytest.mark.parametrize("fail_sync", [True, False])
def test_install_transaction_reconciles_post_publish_parent_sync_failure(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    isolated_artifact_transaction_host: None,
    fail_sync: bool,
) -> None:
    """文件发布后刷盘失败须清理本次材料，成功发布须能精确撤销。"""

    policy = _isolated_policy(tmp_path)
    target = tmp_path / "installed/runtime"
    artifacts = {
        target: InstallArtifact(b"new-runtime", 0o600),
        policy.systemd.operator_executable: InstallArtifact(
            b"registered operator", 0o755
        ),
    }
    synchronized: list[Path] = []

    def fail_first_parent_sync(path: Path) -> None:
        if synchronized:
            return
        synchronized.append(path)
        assert target.read_bytes() == b"new-runtime"
        raise OSError("synthetic post-publish parent fsync failure")

    if fail_sync:
        monkeypatch.setattr(install, "_fsync_directory", fail_first_parent_sync)
        with pytest.raises(EdgeSecurityError, match="无法原子发布"):
            _install_artifact_transaction(policy, artifacts)
        assert not target.exists()
        return

    _install_artifact_transaction(policy, artifacts)
    install._remove_exact_artifact_transaction(policy, artifacts)
    assert all(not path.exists() for path in artifacts)


def test_install_transaction_does_not_rollback_same_value_competitor(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    isolated_artifact_transaction_host: None,
) -> None:
    """异常后同值但不同身份的竞争者不得被误认成本事务候选并覆盖。"""

    policy = _isolated_policy(tmp_path)
    target = tmp_path / "installed/runtime"
    artifacts = {
        target: InstallArtifact(b"new-runtime", 0o600),
        policy.systemd.operator_executable: InstallArtifact(
            b"registered operator", 0o755
        ),
    }
    competitor_identity: tuple[int, int] | None = None

    def replace_with_competitor_then_fail(path: Path) -> None:
        nonlocal competitor_identity
        competitor = target.with_name("runtime-competitor")
        competitor.write_bytes(b"new-runtime")
        os.chmod(competitor, 0o600)
        os.replace(competitor, target)
        metadata = target.stat(follow_symlinks=False)
        competitor_identity = (metadata.st_dev, metadata.st_ino)
        raise OSError("synthetic competitor parent fsync failure")

    monkeypatch.setattr(install, "_fsync_directory", replace_with_competitor_then_fail)

    with pytest.raises(EdgeSecurityError, match="回滚不完整") as captured:
        _install_artifact_transaction(policy, artifacts)

    current = target.stat(follow_symlinks=False)
    assert (current.st_dev, current.st_ino) == competitor_identity
    assert isinstance(captured.value.__cause__, ExceptionGroup)
    assert isinstance(captured.value.__cause__.exceptions[0], EdgeSecurityError)


def test_remove_transaction_restores_unlink_effect_before_keyboard_interrupt_accounting(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    isolated_artifact_transaction_host: None,
) -> None:
    """unlink 生效后抛出的 KeyboardInterrupt 必须恢复当前项并保持原控制流对象。"""

    policy = _isolated_policy(tmp_path)
    target = tmp_path / "installed/runtime"
    target.parent.mkdir(parents=True)
    target.write_bytes(b"runtime")
    artifacts = {target: InstallArtifact(b"runtime", stat.S_IMODE(target.stat().st_mode))}
    original_unlink = Path.unlink
    interruption = KeyboardInterrupt("synthetic unlink post-effect interruption")

    def unlink_then_interrupt(path: Path, *, missing_ok: bool = False) -> None:
        original_unlink(path, missing_ok=missing_ok)
        if path == target:
            raise interruption

    monkeypatch.setattr(Path, "unlink", unlink_then_interrupt)

    with pytest.raises(KeyboardInterrupt) as captured:
        install._remove_exact_artifact_transaction(policy, artifacts)

    assert captured.value is interruption
    assert target.read_bytes() == b"runtime"


def test_install_transaction_cleans_its_files_after_systemd_timeout(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    isolated_install_parent_trust: None,
) -> None:
    """systemd 超时必须只回收本次安装的文件。

    参数:
        tmp_path（Path）表示 pytest 独占安装目录。
        monkeypatch（pytest.MonkeyPatch）表示注入首次 daemon-reload 超时，并隔离宿主 executable 与
            临时目标 owner。
        isolated_install_parent_trust（None）表示本用例隔离父目录 root 身份证明。
    """

    policy = _isolated_policy(tmp_path)
    runtime_target = tmp_path / "installed/runtime"
    runtime_target.parent.mkdir()
    artifacts = {
        runtime_target: InstallArtifact(b"new-runtime", 0o755),
        policy.systemd.operator_executable: InstallArtifact(
            b"registered operator", 0o755
        ),
    }
    calls: list[dict[str, object]] = []
    monkeypatch.setattr(install, "_install_target_has_valid_owner", lambda _metadata: True)

    def timeout_first_reload(
        arguments: tuple[str, ...],
        **kwargs: object,
    ) -> subprocess.CompletedProcess[str]:
        """首次 daemon-reload 超时，回滚后的第二次 reload 成功。

        参数:
            arguments（tuple[str, ...]）表示解析后的受信 systemctl 命令。
            kwargs（object）表示固定环境和命令总期限。

        返回:
            subprocess.CompletedProcess[str]: 第二次回滚 reload 的合成成功结果。

        异常:
            subprocess.TimeoutExpired: 首次调用模拟宿主 systemd 卡住时抛出。
        """

        calls.append(kwargs)
        if len(calls) == 1:
            assert runtime_target.read_bytes() == b"new-runtime"
            assert (
                policy.systemd.operator_executable.read_bytes() == artifacts[policy.systemd.operator_executable].content
            )
            raise subprocess.TimeoutExpired(
                arguments,
                install._SYSTEMD_COMMAND_TIMEOUT_SECONDS,
            )
        return subprocess.CompletedProcess(arguments, 0, "", "")

    trusted_root = Path(Path.cwd().anchor) / "trusted"
    monkeypatch.setattr(
        install,
        "resolve_host_control_executable",
        lambda _environment, executable: trusted_root / executable,
    )
    monkeypatch.setattr(
        "scripts.operations.edge_security.install.subprocess.run",
        timeout_first_reload,
    )

    with pytest.raises(EdgeSecurityError, match="systemd 命令执行超时"):
        _install_artifact_transaction(policy, artifacts)

    assert not runtime_target.exists()
    assert not policy.systemd.operator_executable.exists()
    assert len(calls) == 2
    assert all(call.get("timeout") == install._SYSTEMD_COMMAND_TIMEOUT_SECONDS for call in calls)


def test_source_and_release_readers_reject_ambiguous_files(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """安装真源和 release 根必须拒绝缺失、相对、空、超限与非目录输入。"""

    missing = tmp_path / "missing"
    with pytest.raises(EdgeSecurityError, match="不可读取"):
        _read_regular_file(missing, maximum_bytes=8, label="测试")

    relative = tmp_path / "relative"
    relative.write_bytes(b"value")
    monkeypatch.chdir(tmp_path)
    with pytest.raises(EdgeSecurityError, match="绝对"):
        _read_regular_file(Path("relative"), maximum_bytes=8, label="测试")

    empty = tmp_path / "empty"
    empty.write_bytes(b"")
    with pytest.raises(EdgeSecurityError, match="为空"):
        _read_regular_file(empty, maximum_bytes=8, label="测试")

    oversized = tmp_path / "oversized"
    oversized.write_bytes(b"too-large")
    with pytest.raises(EdgeSecurityError, match="大小"):
        _read_regular_file(oversized, maximum_bytes=4, label="测试")

    with pytest.raises(EdgeSecurityError, match="单链接普通文件"):
        _read_regular_file(tmp_path, maximum_bytes=8, label="测试")

    hardlink = tmp_path / "hardlink"
    try:
        hardlink.hardlink_to(relative)
    except OSError:
        pass
    else:
        with pytest.raises(EdgeSecurityError, match="单链接普通文件"):
            _read_regular_file(relative, maximum_bytes=8, label="测试")

    with pytest.raises(EdgeSecurityError, match="绝对"):
        _validated_source_root(Path("relative"), label="测试根")
    with pytest.raises(EdgeSecurityError, match="不存在"):
        _validated_source_root(missing, label="测试根")
    with pytest.raises(EdgeSecurityError, match="真实目录"):
        _validated_source_root(relative, label="测试根")
    assert _validated_source_root(tmp_path, label="测试根") == tmp_path


def test_install_parent_and_atomic_target_reject_invalid_shapes(
    tmp_path: Path,
    isolated_install_parent_trust: None,
) -> None:
    """父目录与原子目标必须拒绝相对路径、非目录组件和既有目录目标。"""

    with pytest.raises(EdgeSecurityError, match="绝对"):
        _ensure_install_parent(Path("relative/target"))

    blocking_file = tmp_path / "blocking"
    blocking_file.write_bytes(b"not-a-directory")
    with pytest.raises(EdgeSecurityError, match="非目录"):
        _ensure_install_parent(blocking_file / "target")

    nested_target = tmp_path / "new/parent/target"
    _ensure_install_parent(nested_target)
    assert nested_target.parent.is_dir()

    directory_target = tmp_path / "directory-target"
    directory_target.mkdir()
    with pytest.raises(EdgeSecurityError, match="普通文件"):
        _atomic_install(directory_target, InstallArtifact(b"blocked", 0o600))

    missing_parent_target = tmp_path / "missing-parent/target"
    with pytest.raises(EdgeSecurityError, match="无法原子发布"):
        _atomic_install(missing_parent_target, InstallArtifact(b"blocked", 0o600))

    assert _snapshot_install_target(tmp_path / "absent") is None


def test_install_parent_rejects_untrusted_existing_ancestor_before_creation(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """既有父链权限无法证明时不得先建立任何子目录。"""

    unsafe_parent = tmp_path / "unsafe"
    unsafe_parent.mkdir()
    target = unsafe_parent / "new/parent/target"
    verifier = Mock(side_effect=EdgeSecurityError("unsafe parent"))
    monkeypatch.setattr(install, "_POSIX_HOST", True)
    monkeypatch.setattr(install, "validate_root_controlled_directory", verifier)

    with pytest.raises(EdgeSecurityError, match="unsafe parent"):
        _ensure_install_parent(target)

    assert not (unsafe_parent / "new").exists()
    verifier.assert_called_once_with(unsafe_parent)


def test_systemd_command_boundary_is_closed_and_fail_closed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """systemd 命令执行只接受两个静态工具，并传播缺失与非零失败。"""

    policy = load_edge_runtime_policy(POLICY_PATH)
    control_path = policy.systemd.control_path
    runner = Mock(
        return_value=subprocess.CompletedProcess(
            ("systemctl", "daemon-reload"),
            0,
            "ok",
            "",
        )
    )
    monkeypatch.setattr(subprocess, "run", runner)
    trusted_root = Path(Path.cwd().anchor) / "trusted"
    monkeypatch.setattr(
        install,
        "resolve_host_control_executable",
        lambda _environment, executable: trusted_root / executable,
    )

    systemctl_result = _run_system_command(
        "systemctl",
        ("daemon-reload",),
        control_path=control_path,
        check=True,
    )
    analyze_result = _run_system_command(
        "systemd-analyze",
        ("verify", "/tmp/unit.service"),
        control_path=control_path,
        check=True,
    )

    assert systemctl_result.returncode == 0
    assert analyze_result.returncode == 0
    assert runner.call_count == 2
    assert [Path(call.args[0][0]).name for call in runner.call_args_list] == [
        "systemctl",
        "systemd-analyze",
    ]
    for call in runner.call_args_list:
        assert call.kwargs["env"] == {
            "PATH": ":".join(path.as_posix() for path in control_path),
            "LANG": "C.UTF-8",
            "LC_ALL": "C.UTF-8",
            "DOCKER_CONTEXT": "default",
        }
        assert call.kwargs["timeout"] == install._SYSTEMD_COMMAND_TIMEOUT_SECONDS
    with pytest.raises(EdgeSecurityError, match="静态允许"):
        _run_system_command("other", (), control_path=control_path, check=True)

    runner.return_value = subprocess.CompletedProcess(("systemctl",), 1, "", "")
    with pytest.raises(EdgeSecurityError, match="命令执行失败"):
        _run_system_command(
            "systemctl",
            ("daemon-reload",),
            control_path=control_path,
            check=True,
        )
    assert (
        _run_system_command(
            "systemctl",
            ("is-active", "unit"),
            control_path=control_path,
            check=False,
        ).returncode
        == 1
    )

    runner.side_effect = subprocess.TimeoutExpired(("systemctl", "daemon-reload"), 1)
    with pytest.raises(EdgeSecurityError, match="systemd 命令执行超时"):
        _run_system_command(
            "systemctl",
            ("daemon-reload",),
            control_path=control_path,
            check=True,
        )

    runner.side_effect = OSError("missing")
    with pytest.raises(EdgeSecurityError, match="不可执行"):
        _run_system_command(
            "systemctl",
            ("daemon-reload",),
            control_path=control_path,
            check=True,
        )


@pytest.mark.parametrize(
    ("returncode", "state", "accepted"),
    (
        (3, "inactive\n", True),
        (3, "failed\n", True),
        (4, "unknown\n", True),
        (1, "", False),
        (1, "unavailable\n", False),
        (0, "active\n", False),
        (3, "activating\n", False),
        (3, "deactivating\n", False),
        (3, "reloading\n", False),
    ),
    ids=(
        "inactive",
        "failed",
        "unknown",
        "empty-query-failure",
        "unregistered",
        "active",
        "activating",
        "deactivating",
        "reloading",
    ),
)
def test_unit_replacement_requires_explicit_non_active_systemd_state(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    returncode: int,
    state: str,
    accepted: bool,
) -> None:
    """查询失败、空值和过渡态均不得被提升为安全非活动状态。"""

    policy = _isolated_policy(tmp_path)
    runner = Mock(
        return_value=subprocess.CompletedProcess(
            ("systemctl",),
            returncode,
            state,
            "synthetic error" if not state else "",
        )
    )
    monkeypatch.setattr(install, "_run_system_command", runner)

    if accepted:
        _require_units_inactive(policy)
        assert runner.call_count == len(policy.systemd.unit_names)
    else:
        with pytest.raises(EdgeSecurityError, match="无法证明"):
            _require_units_inactive(policy)
        runner.assert_called_once()


def test_unit_state_and_install_verification_cover_success_and_drift(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """unit 活动状态、安装文件内容和 systemd 语义必须同时通过。"""

    policy = _isolated_policy(tmp_path)
    inactive_runner = Mock(
        side_effect=(
            subprocess.CompletedProcess(("systemctl",), 3, "inactive\n", ""),
            subprocess.CompletedProcess(("systemctl",), 3, "failed\n", ""),
        )
    )
    monkeypatch.setattr(install, "_run_system_command", inactive_runner)
    _require_units_inactive(policy)

    active_runner = Mock(
        return_value=subprocess.CompletedProcess(
            ("systemctl",),
            0,
            "active\n",
            "",
        )
    )
    monkeypatch.setattr(install, "_run_system_command", active_runner)
    with pytest.raises(EdgeSecurityError, match="无法证明"):
        _require_units_inactive(policy)

    target = tmp_path / "installed/runtime"
    target.parent.mkdir(parents=True)
    target.write_bytes(b"expected")
    os.chmod(target, 0o600)
    artifacts = {target: InstallArtifact(b"expected", stat.S_IMODE(target.stat().st_mode))}
    verifier = Mock(
        side_effect=(
            subprocess.CompletedProcess(
                ("systemd-analyze", "unit-paths"),
                0,
                f"{policy.systemd.unit_directory}\n",
                "",
            ),
            subprocess.CompletedProcess(
                ("systemd-analyze", "verify"),
                0,
                "",
                "",
            ),
        )
    )
    monkeypatch.setattr(install, "_run_system_command", verifier)
    monkeypatch.setattr(install, "_install_target_has_valid_owner", lambda _metadata: True)
    verify_installation(policy, artifacts)
    assert verifier.call_args.args[0] == "systemd-analyze"

    verifier.side_effect = None
    verifier.return_value = subprocess.CompletedProcess(
        ("systemd-analyze", "unit-paths"),
        0,
        f"{policy.systemd.unit_directory}\n",
        "",
    )
    monkeypatch.setattr(install, "_install_target_has_valid_owner", lambda _metadata: False)
    with pytest.raises(EdgeSecurityError, match="root:root"):
        verify_installation(policy, artifacts)
    monkeypatch.setattr(install, "_install_target_has_valid_owner", lambda _metadata: True)

    target.write_bytes(b"drifted")
    with pytest.raises(EdgeSecurityError, match="漂移"):
        verify_installation(policy, artifacts)


def test_systemd_unit_directory_must_be_loaded_by_current_manager(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """策略 unit 目录必须属于 systemd 返回的规范绝对搜索路径。"""

    policy = _isolated_policy(tmp_path)
    command = Mock(
        return_value=subprocess.CompletedProcess(
            ("systemd-analyze", "unit-paths"),
            0,
            f"{policy.systemd.unit_directory}\n",
            "",
        )
    )
    monkeypatch.setattr(install, "_run_system_command", command)
    _require_systemd_unit_directory(policy)

    command.return_value = subprocess.CompletedProcess(
        ("systemd-analyze", "unit-paths"),
        0,
        f"{tmp_path / 'other-systemd'}\n",
        "",
    )
    with pytest.raises(EdgeSecurityError, match="不在当前"):
        _require_systemd_unit_directory(policy)

    command.return_value = subprocess.CompletedProcess(
        ("systemd-analyze", "unit-paths"),
        0,
        " relative\n",
        "",
    )
    with pytest.raises(EdgeSecurityError, match="不规范"):
        _require_systemd_unit_directory(policy)


def test_install_success_dispatches_only_after_root_and_inactive_checks(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Linux root 成功路径必须依次检查 unit 并进入唯一安装事务。"""

    policy = _isolated_policy(tmp_path)
    artifacts = {tmp_path / "installed/runtime": InstallArtifact(b"value", 0o755)}
    inactive = Mock()
    unit_directory = Mock()
    transaction = Mock()
    monkeypatch.setattr(os, "name", "posix")
    monkeypatch.setattr(os, "geteuid", lambda: 0, raising=False)
    monkeypatch.setattr(install, "_require_units_inactive", inactive)
    monkeypatch.setattr(install, "_require_systemd_unit_directory", unit_directory)
    monkeypatch.setattr(install, "_install_artifact_transaction", transaction)

    install.install_edge_runtime(policy, artifacts)

    inactive.assert_called_once_with(policy)
    unit_directory.assert_called_once_with(policy)
    transaction.assert_called_once_with(policy, artifacts)


def test_host_python_error_identifies_identity_and_interpreter_without_machine_text(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """解释器版本失败应结构化保留真实输入路径，稳定正文不得回显路径。"""

    runtime_identity_root = tmp_path / "release"
    executable = "/managed/python"
    monkeypatch.setattr(sys, "executable", executable)
    monkeypatch.setattr(
        install,
        "require_current_python_runtime",
        Mock(side_effect=PythonRuntimeContractError("synthetic mismatch")),
    )

    with pytest.raises(EdgeSecurityError) as captured:
        install.require_host_python_executable(runtime_identity_root)

    identity_path = runtime_identity_root / RELEASE_IDENTITY_PATH
    assert captured.value.diagnostic_paths == (identity_path.as_posix(), executable)
    assert identity_path.as_posix() not in str(captured.value)
    assert executable not in str(captured.value)


def test_install_cli_dispatches_check_install_and_rejects_relative_policy(
    registered_entry: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """CLI 必须区分安装与核验，并在读取前拒绝相对策略路径。"""

    release = tmp_path / "release"
    runtime_source = release / "scripts/operations/edge_security/runtime.py"
    runtime_source.parent.mkdir(parents=True)
    runtime_source.write_bytes((ROOT / "scripts/operations/edge_security/runtime.py").read_bytes())
    policy_source = release / "deploy/runtime-policy.json"
    policy_source.parent.mkdir()
    policy_source.write_bytes(POLICY_PATH.read_bytes())
    verifier = Mock()
    installer = Mock()
    isolated_policy = _isolated_policy(tmp_path / "installed")
    _write_operator_source(release, isolated_policy)
    monkeypatch.setattr(
        install,
        "load_edge_runtime_policy",
        lambda path: isolated_policy,
    )
    monkeypatch.setattr(install, "verify_installation", verifier)
    monkeypatch.setattr(install, "install_edge_runtime", installer)
    monkeypatch.setattr(
        install,
        "require_host_python_executable",
        lambda root: TEST_PYTHON_EXECUTABLE,
    )
    monkeypatch.setattr(install, "_validate_operator_contract", lambda *_args, **_kwargs: None)

    common_arguments = [
        "--policy",
        str(policy_source),
        "--release-root",
        str(release),
        "--operator-executable",
        str(isolated_policy.systemd.operator_executable),
    ]
    assert install.main([*common_arguments, "validate-materials"]) == 0
    verifier.assert_not_called()
    installer.assert_not_called()
    assert install.main([*common_arguments, "check"]) == 0
    verifier.assert_called_once()
    assert install.main([*common_arguments, "install"]) == 0
    installer.assert_called_once()

    assert (
        install.main(
            [
                "--policy",
                "deploy/runtime-policy.json",
                "--release-root",
                str(release),
                "--operator-executable",
                str(isolated_policy.systemd.operator_executable),
                "check",
            ]
        )
        == 2
    )


@pytest.mark.parametrize(
    ("policy_option", "arguments", "failure", "reason"),
    (
        pytest.param("--policy", ("private-install\x1b[31m",), None, "参数不符合要求", id="command"),
        pytest.param("--policy", ("check", "--unknown", "private-install\x1b[31m"), None,
                     "参数不符合要求", id="unknown-option"),
        pytest.param("--pol", ("check",), None, "参数不符合要求", id="abbreviated-option"),
        pytest.param("--policy", ("check",), OSError(13, "private-install", "/private-install"),
                     "宿主文件操作失败", id="filesystem"),
        pytest.param("--policy", ("check",), ValueError("private-install\x1b[31m"),
                     "安装输入校验失败", id="input"),
        pytest.param("--policy", ("check",),
                     EdgeSecurityError("源码根不受信", diagnostic_paths=("/private-install",)),
                     "源码根不受信", id="edge-diagnostic"),
        pytest.param("--policy", ("check",),
                     DeploymentControlError(Diagnostic("SOURCE_INVALID", "source", "源码身份不符", "核对源码"),
                                            human_locations=("/private-install",)),
                     "源码身份不符", id="deployment-diagnostic"),
    ),
)
def test_install_cli_rejects_private_inputs_without_echoing_them(
    policy_option: str,
    arguments: tuple[str, ...],
    failure: Exception | None,
    reason: str,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """参数拒绝不访问宿主；执行失败保留领域原因和退出码，不回显原始值或定位路径。"""

    source = Mock(side_effect=failure or AssertionError("非法参数不得读取源码根"))
    monkeypatch.setattr(install, "_validated_source_root", source)
    invocation = [
        policy_option, "/private-install/policy", "--release-root", "/private-install/release",
        "--operator-executable", "/private-install/operator",
        *arguments,
    ]
    if failure is None:
        with pytest.raises(SystemExit) as rejected:
            install.main(invocation)
        assert rejected.value.code == 2
        source.assert_not_called()
    else:
        assert install.main(invocation) == 2
        source.assert_called_once()
    output = capsys.readouterr()
    assert output.out == ""
    assert reason in output.err
    assert "private-install" not in output.err
    assert "\x1b" not in output.err


@pytest.mark.parametrize("present", ["matching", "unknown", "incomplete", "changed", "foreign_unit"])
def test_existing_host_materials_are_never_replaced(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, isolated_artifact_transaction_host: None, present: str,
) -> None:
    """安装遇到已存在的对象时，只允许完整同一套材料进行无写入校验。"""

    policy = _isolated_policy(tmp_path)
    artifacts = {
        policy.systemd.runtime_executable: InstallArtifact(b"runtime", 0o755),
        policy.systemd.unit_directory / "sample.service": InstallArtifact(b"registered", 0o644),
        policy.systemd.operator_executable: InstallArtifact(b"operator", 0o755),
    }
    originals: dict[Path, tuple[os.stat_result, bytes]] = {}
    for path, artifact in artifacts.items():
        if present == "incomplete" and path == policy.systemd.operator_executable:
            continue
        path.parent.mkdir(parents=True, exist_ok=True)
        content = artifact.content
        if (present == "unknown" or (present == "changed" and path == policy.systemd.operator_executable)
                or (present == "foreign_unit" and path.suffix == ".service")):
            content = b"belongs to someone else"
        path.write_bytes(content)
        os.chmod(path, artifact.mode)
        originals[path] = path.stat(), content
    verify = Mock()
    monkeypatch.setattr(install, "verify_installation", verify)
    monkeypatch.setattr(install, "_atomic_install", lambda *_a, **_kw: pytest.fail("不得覆盖任何现有文件"))
    monkeypatch.setattr(install, "_ensure_install_parent", lambda _: pytest.fail("不得创建目录"))
    if present == "matching":
        _install_artifact_transaction(policy, artifacts)
        verify.assert_called_once_with(policy, artifacts)
    else:
        with pytest.raises(EdgeSecurityError, match="已占用"):
            _install_artifact_transaction(policy, artifacts)
        verify.assert_not_called()
    for path, (before, expected) in originals.items():
        assert path.read_bytes() == expected
        assert os.path.samestat(before, path.stat())
    assert all(not path.exists() for path in set(artifacts) - set(originals))


def test_atomic_install_does_not_overwrite_a_concurrent_creator(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """目标在占用检查与发布之间出现时，保全竞争者的内容及文件身份。"""

    destination = tmp_path / "runtime"
    publish = os.link
    competitor: list[os.stat_result] = []

    def occupy(source: Path, target: Path, *, follow_symlinks: bool) -> None:
        assert target == destination
        target.write_bytes(b"concurrent owner")
        competitor.append(target.stat())
        publish(source, target, follow_symlinks=follow_symlinks)

    monkeypatch.setattr(os, "link", occupy)
    with pytest.raises(EdgeSecurityError, match="无法原子发布"):
        _atomic_install(destination, InstallArtifact(b"installer", 0o755))
    assert destination.read_bytes() == b"concurrent owner"
    assert os.path.samestat(competitor[0], destination.stat())
    assert list(tmp_path.iterdir()) == [destination]
