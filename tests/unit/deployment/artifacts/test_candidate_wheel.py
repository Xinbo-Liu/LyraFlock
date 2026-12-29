"""选定 wheel 的输入完整性与隔离安装进程行为。"""

from __future__ import annotations

import hashlib
import io
import json
import os
import stat
import subprocess
import sys
import venv
import zipfile
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import replace
from pathlib import Path
from types import MappingProxyType, ModuleType, SimpleNamespace
from typing import Any

import pytest

from scripts.common import candidate_wheel, install_candidate
from scripts.common.candidate_wheel import CandidateWheel, CandidateWheelError, read_candidate_wheel
from scripts.common.install_arguments import parse_install_arguments
from scripts.common.repository_layout import REPOSITORY_ROOT
from scripts.common.stable_file_input import StableFileInputError
from tests.unit.deployment.artifacts._candidate_wheel_test_support import (
    candidate_context,
    canonical,
    digest,
    project_wheel_bytes,
    wheel_bytes,
)


@pytest.fixture
def candidate_install_host(monkeypatch: pytest.MonkeyPatch) -> SimpleNamespace:
    """流程用例提供有效宿主身份；锁定工具链由独立的真实输入校验覆盖。"""
    host = SimpleNamespace(platform="linux", executable=sys.executable)
    monkeypatch.setattr(install_candidate, "sys", host)
    monkeypatch.setattr(os, "geteuid", lambda: 0, raising=False)
    return host


def _isolate_instance_observation(monkeypatch: pytest.MonkeyPatch, runtime_root: Path) -> dict[str, Any]:
    """流程测试隔离真实宿主观察；记录验证和错误归属另由实例边界测试覆盖。"""
    record = {**_candidate_resources(runtime_root.parent), "runtime_root": str(runtime_root)}
    monkeypatch.setattr(install_candidate, "_instance_resources", lambda *_a, **_k: record)
    monkeypatch.setattr(install_candidate, "_application_resources", lambda _document: record["application"])
    monkeypatch.setattr(install_candidate, "_require_instance_owner", lambda *_a, **_k: None)
    return record


@pytest.mark.parametrize(
    "role,arguments,error_reason",
    (
        ("knowledge", ["--help"], None),
        ("workbench", ["--config", "/private/install.json", "--help"], None),
        ("knowledge", ["--config", "/private/install.json", "--task-assets", "/private/assets.json", "--unknown"],
         "参数不符合要求"),
        ("workbench", ["--config", "/private/install.json", "--unknown"], "参数不符合要求"),
        ("knowledge", ["--config", "/private/install.json", "--task-assets", "/private/assets.json",
                       "--frontend-artifact", "/private/web"], "参数不符合要求"),
        ("knowledge", ["--config", "/private/install.json"], "缺少必填参数：--task-assets"),
        ("knowledge", ["--config", "/private/install.json", "--preflight-static"], "缺少必填参数：--task-assets"),
        ("workbench", ["--config", "/private/install.json", "--admin-username", "private-admin"],
         "--admin-username 仅用于 --preflight-static"),
        ("workbench", ["--config", "/private/install.json", "--task-assets", "/private/task.json",
                       "--candidate-build-context", "/private/build"],
         "--candidate-build-context 仅用于 --preflight-static"),
        ("workbench", ["--config", "/private/install.json", "--knowledge-config", "/private/knowledge.json"],
         "--knowledge-config 必须与 --task-assets 一起使用"),
    ),
)
def test_installer_help_and_argument_errors_precede_input_and_host_access(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
    role: str, arguments: list[str], error_reason: str | None,
) -> None:
    """帮助无需配置或 Linux root；未知、跨角色和不完整参数在任何安装步骤前退出。"""
    monkeypatch.setattr(install_candidate, "sys", SimpleNamespace(platform="unavailable", stderr=sys.stderr))

    def unavailable(*_args: object, **_kwargs: object) -> None:
        pytest.fail("帮助或非法参数触发了安装输入或宿主访问")

    monkeypatch.setattr(os, "geteuid", unavailable, raising=False)
    monkeypatch.setattr(install_candidate, "_select_installation", unavailable)
    monkeypatch.setattr(install_candidate, "_installation_lock", unavailable)
    monkeypatch.setattr(install_candidate, "_run_installation_command", unavailable)
    with pytest.raises(SystemExit) as error:
        install_candidate.main(role, tmp_path, arguments)
    assert error.value.code == (0 if error_reason is None else 2)
    output = capsys.readouterr()
    if error_reason is None:
        assert "用法:" in output.out and "显示帮助并退出" in output.out and not output.err
        assert ("--frontend-artifact" in output.out) is (role == "workbench")
    else:
        assert not output.out and error_reason in output.err
    assert "/private/" not in output.err and "private-admin" not in output.err


def test_candidate_layout_uses_frozen_path_derivations_without_parent_module_cache(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """真实目录合同的路径和服务派生在隔离解释器读取，旧模块或磁盘变化不影响已核快照。"""
    from agent_contracts.deployment import runtime_layout

    wheel = candidate_context(tmp_path)
    expected_path = str(runtime_layout.SYSTEMD_UNIT_ROOT_PATH)
    expected_units = runtime_layout.WORKBENCH_SERVICE_UNITS_V1
    monkeypatch.setattr(runtime_layout, "SYSTEMD_UNIT_ROOT_PATH", Path("/unrelated-old-installation"))
    wheel.path.write_bytes(b"not the already verified wheel snapshot")
    assert install_candidate._layout_value(wheel, "SYSTEMD_UNIT_ROOT_PATH") == expected_path
    assert install_candidate._layout_value(wheel, "WORKBENCH_SERVICE_UNITS_V1") == expected_units
    with pytest.raises(CandidateWheelError, match="candidate_bootstrap_layout_invalid"):
        install_candidate._layout_value(wheel, "UNREGISTERED_LAYOUT_VALUE")


def _write_frontend_candidate(root: Path, source_commit: str) -> Path:
    """准备与 wheel 同提交的最小真实前端闭包，供候选组合夹具使用。"""
    files = {
        "index.html": b'<!doctype html><script src="/assets/app.js"></script>',
        "assets/app.js": b"console.log('candidate');",
    }
    rows = []
    for name, raw in files.items():
        path = root.joinpath(*name.split("/"))
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(raw)
        rows.append({"path": name, "size": len(raw), "sha256": digest(raw)})

    def row_path(row: dict[str, object]) -> str:
        path = row["path"]
        assert isinstance(path, str)
        return path

    rows.sort(key=row_path)
    body = {
        "schema_version": 1,
        "project": "business-workbench",
        "source_commit": source_commit,
        "source_dirty": False,
        "files": rows,
    }
    record = {**body, "artifact_digest": digest(canonical(body))}
    (root / "frontend-build-manifest.json").write_bytes(canonical(record))
    return root


@pytest.mark.skipif(os.name != "posix", reason="验证实际 POSIX 子进程权限与调用方掩码")
def test_runtime_install_child_mask_keeps_code_readable_and_inputs_private(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """uv 和依赖输入为替身；真实装配及子进程保持目录和输入权限，知识实例父目录可接续。"""
    wheel = candidate_context(tmp_path / "candidate")
    fake_uv = tmp_path / "uv"
    fake_uv.write_text(
        f"#!{sys.executable} -B\n"
        "from pathlib import Path\nimport sys\n"
        "assert sys.dont_write_bytecode\n"
        "if sys.argv[1] == 'venv':\n"
        " root = Path(sys.argv[-1]); root.mkdir(); (root/'bin').mkdir()\n"
        " (root/'bin/python').write_text('interpreter fixture')\n"
        "else:\n"
        " root = Path(sys.argv[sys.argv.index('--python')+1]).parents[1]\n"
        " part = root/('dependencies' if '--require-hashes' in sys.argv else 'core')\n"
        " part.mkdir(); (part/'__init__.py').write_text('package fixture')\n",
        encoding="utf-8",
    )
    fake_uv.chmod(0o700)
    monkeypatch.setattr(
        install_candidate,
        "_verified_dependency_inputs",
        lambda _wheel: (tmp_path / "requirements.txt", tmp_path / "wheelhouse"),
    )
    monkeypatch.setattr(install_candidate, "_require_root_input", lambda _path: None)
    from tests.unit.lyraflock_server.installation_support import installation_for

    application = installation_for(tmp_path).application_instance_resources
    workbench_root = application.runtime_root
    workbench_root.parent.mkdir(mode=0o700)
    (workbench_root.parent / "other-instance").mkdir(mode=0o755)
    workspace = tmp_path / "knowledge" / "instance" / "commit"
    monkeypatch.setattr(install_candidate, "_require_services_stopped", lambda *_args, **_kwargs: None)
    observed: list[Path] = []

    def business(_role: str, _root: Path, _argv: list[str], *, python: Path, **_kwargs: object) -> int:
        target = python.parent.parent
        observed.append(target)
        assert stat.S_IMODE(target.parent.stat().st_mode) == 0o700
        for directory in (
            workspace.parent.parent, workspace.parent, workspace, target,
            target / "bin", target / "dependencies", target / "core",
        ):
            assert stat.S_IMODE(directory.stat().st_mode) == 0o755
        for path in (target / "dependencies/__init__.py", target / "core/__init__.py"):
            assert stat.S_IMODE(path.stat().st_mode) == 0o644
        return 0

    monkeypatch.setattr(install_candidate, "_run_business_process", business)
    arguments = ["--config", str(tmp_path / "config"), "--task-assets", str(tmp_path / "assets.json")]
    selected = install_candidate._InstallationInput(
        parse_install_arguments("knowledge", arguments), {}, wheel, {"runtime_root": str(workspace)},
    )
    previous = os.umask(0o077)
    try:
        (tmp_path / "private-before").write_bytes(b"private fixture")
        install_candidate._prepare_runtime_workspace(workbench_root)
        assert stat.S_IMODE(workbench_root.parent.stat().st_mode) == 0o700
        assert stat.S_IMODE(workbench_root.stat().st_mode) == 0o755
        # 知识实例父目录由合同固定；真实装配入口接续中断留下的私有实例目录。
        install_candidate._prepare_runtime_workspace(workspace)
        workspace.parent.chmod(0o700)
        assert install_candidate._assemble(
            "knowledge", tmp_path, arguments, selected, fake_uv,
        ) == 0
        (tmp_path / "private-after").write_bytes(b"private fixture")
        assert os.umask(0o077) == 0o077
    finally:
        os.umask(previous)
    assert len(observed) == 1 and not observed[0].parent.exists()
    assert stat.S_IMODE(workbench_root.parent.stat().st_mode) == 0o700
    for name in ("private-before", "private-after"):
        assert stat.S_IMODE((tmp_path / name).stat().st_mode) == 0o600


@pytest.mark.parametrize("state", ["ready", "business-running", "other-oneshot", "runtime-starting", "invalid"])
def test_completed_runtime_preparation_keeps_real_tasks_stopped(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    state: str,
) -> None:
    """已完成目录准备允许继续安装；过渡状态、其他 oneshot 与业务任务仍拒绝。"""
    wheel = candidate_context(tmp_path)
    runtime = install_candidate._layout_value(wheel, "KNOWLEDGE_RUNTIME_SERVICE_UNIT_V1")
    assert isinstance(runtime, str)
    additional = "application-preparation.service"
    listing = (
        runtime
        + " loaded active exited Runtime directories\n"
        + "lyraflock-kb-maintenance.timer loaded inactive dead Maintenance timer\n"
    )
    if state == "business-running":
        listing += "lyraflock-kb-build@original.service loaded active running Build\n"
    elif state == "other-oneshot":
        listing += additional + " loaded active exited Application preparation\n"
    elif state == "runtime-starting":
        listing = runtime + " loaded activating start Runtime directories\n"
    elif state == "invalid":
        listing = runtime + " loaded active\n"

    def systemctl(arguments: list[str], **_kwargs: object) -> subprocess.CompletedProcess[bytes]:
        if "--property=ConsistsOf" in arguments:
            output = "ConsistsOf=" + runtime + " " + additional
        elif "list-units" in arguments:
            assert additional in arguments
            output = listing
        else:
            assert arguments[2].endswith(".service")
            output = (
                "Id=" + arguments[2] + "\nLoadState=loaded\nActiveState=inactive\nSubState=dead\n"
                "MainPID=0\nControlPID=0\nControlGroup=\n"
            )
        return subprocess.CompletedProcess(arguments, 0, stdout=output.encode("utf-8"))

    monkeypatch.setattr(install_candidate, "_run_installation_command", systemctl)
    if state == "ready":
        install_candidate._require_services_stopped(wheel, resources=_candidate_resources(tmp_path))
    else:
        with pytest.raises(CandidateWheelError, match="candidate_install_requires_stopped_tasks"):
            install_candidate._require_services_stopped(wheel, resources=_candidate_resources(tmp_path))


@pytest.mark.parametrize("residual", ("main", "control", "child", "unknown-group"))
def test_stopped_state_does_not_hide_unit_process_obligations(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    residual: str,
) -> None:
    """核实际模板 slice 下的原单元和全部子层级，状态 failed 本身不授权安装。"""
    unit = "lyraflock-kb-build@original.service"
    group = r"/system.slice/system-lyraflock\x2dkb\x2dbuild.slice/" + unit
    directory = tmp_path / group.removeprefix("/") / "executor"
    directory.mkdir(parents=True)
    (directory / "cgroup.procs").write_text("731\n" if residual == "child" else "", encoding="ascii")
    fields = {
        "Id": unit,
        "LoadState": "loaded",
        "ActiveState": "failed",
        "SubState": "failed",
        "MainPID": "731" if residual == "main" else "0",
        "ControlPID": "731" if residual == "control" else "0",
        "ControlGroup": "/../other.service" if residual == "unknown-group" else group,
    }

    def systemctl(arguments: list[str], **_kwargs: object) -> subprocess.CompletedProcess[bytes]:
        assert arguments[2] == unit
        output = "\n".join(k + "=" + v for k, v in fields.items()).encode("utf-8")
        return subprocess.CompletedProcess(arguments, 0, stdout=output)

    monkeypatch.setattr(install_candidate, "_run_installation_command", systemctl)
    monkeypatch.setattr(install_candidate, "_CGROUP_ROOT", tmp_path)
    with pytest.raises(CandidateWheelError, match="candidate_install_requires_stopped_tasks"):
        install_candidate._require_unit_processes_stopped(
            "/usr/bin/systemctl", unit, "candidate_install_requires_stopped_tasks"
        )
    fields.update(MainPID="0", ControlPID="0", ControlGroup=group)
    (directory / "cgroup.procs").write_text("", encoding="ascii")
    install_candidate._require_unit_processes_stopped(
        "/usr/bin/systemctl", unit, "candidate_install_requires_stopped_tasks"
    )


@pytest.mark.parametrize("load_state", (
    "loaded", "not-found", "error", "show-failure", "disable-failure", "interrupted",
))
def test_activation_withdrawal_uses_registered_units_and_rejects_unavailable_observation(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    load_state: str,
) -> None:
    """独立停用登记单元；普通失败仍尝试其余目标，中断不被吞掉，未知状态不视作成功。"""
    wheel = candidate_context(tmp_path)
    resources = _candidate_resources(tmp_path)
    services = install_candidate._application_services(resources)
    assert isinstance(services, tuple)
    units = [
        install_candidate._layout_value(wheel, "KNOWLEDGE_SYSTEMD_TARGET_UNIT_V1"),
        "lyraflock-test-workbench-postgres-capacity.timer",
        "lyraflock-test-workbench-postgres-capacity.service",
        *(row[1] for row in services),
    ]
    failure = OSError("synthetic activation withdrawal failure")
    calls: list[list[str]] = []

    def command(arguments: list[str], **_kwargs: object) -> subprocess.CompletedProcess[bytes]:
        calls.append(arguments)
        target = arguments[2] if arguments[1] == "show" else arguments[-1]
        if target == units[0]:
            if load_state == "show-failure" and arguments[1] == "show":
                raise failure
            if load_state == "disable-failure" and arguments[1] == "disable":
                raise failure
            if load_state == "interrupted" and arguments[1] == "disable":
                raise KeyboardInterrupt
        observed = load_state if load_state in {"loaded", "not-found", "error"} else "loaded"
        return subprocess.CompletedProcess(arguments, 0, stdout=f"LoadState={observed}\n".encode())

    monkeypatch.setattr(install_candidate, "_run_installation_command", command)
    if load_state == "error":
        with pytest.raises(CandidateWheelError, match="candidate_activation_state_unavailable"):
            install_candidate._withdraw_activation(wheel, resources=resources)
    elif load_state in {"show-failure", "disable-failure"}:
        with pytest.raises(OSError) as caught:
            install_candidate._withdraw_activation(wheel, resources=resources)
        assert caught.value is failure
    elif load_state == "interrupted":
        with pytest.raises(KeyboardInterrupt):
            install_candidate._withdraw_activation(wheel, resources=resources)
        assert [args[2] for args in calls if args[1] == "show"] == units[:1]
        assert [args[-1] for args in calls if args[1] == "disable"] == units[:1]
        return
    else:
        install_candidate._withdraw_activation(wheel, resources=resources)
    assert [args[2] for args in calls if args[1] == "show"] == units
    expected_disables = (
        [] if load_state in {"not-found", "error"} else units[1:] if load_state == "show-failure" else units
    )
    assert [args[-1] for args in calls if args[1] == "disable"] == expected_disables


@pytest.mark.parametrize(
    "outcome,cleanup_error_type",
    (
        pytest.param("success", None, id="success"),
        pytest.param("incomplete", None, id="incomplete"),
        pytest.param("interrupted", None, id="interrupted"),
        pytest.param("failed", OSError, id="failure-with-cleanup-error"),
        pytest.param("interrupted", OSError, id="interruption-with-cleanup-error"),
        pytest.param("interrupted", KeyboardInterrupt, id="repeated-interruption"),
        pytest.param("failed", SystemExit, id="cleanup-exit"),
    ),
)
@pytest.mark.usefixtures("candidate_install_host")
def test_installation_failure_withdraws_partial_activation_before_returning(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    outcome: str,
    cleanup_error_type: type[BaseException] | None,
) -> None:
    """首次安装不接管已有服务，异常或非零结果只撤销本轮激活，保留原异常。"""
    _isolate_instance_observation(monkeypatch, tmp_path / "runtime")
    (tmp_path / "config").write_text("{}", encoding="utf-8")
    wheel = candidate_context(tmp_path / "candidate")
    events: list[str] = []
    monkeypatch.setattr(install_candidate, "_require_root_input", lambda *_a: None)
    monkeypatch.setattr(install_candidate, "selected_candidate", lambda *_a, **_k: wheel)
    monkeypatch.setattr(install_candidate, "_verify_candidate_source", lambda *_a: None)
    monkeypatch.setattr(install_candidate, "_locked_uv", lambda *_a: tmp_path / "uv")
    monkeypatch.setattr(install_candidate, "_verified_dependency_inputs", lambda *_a: None)
    monkeypatch.setattr(install_candidate, "_require_services_stopped", lambda *_a, **_k: events.append("stopped"))
    assembly_error: BaseException | None = None
    if outcome == "interrupted":
        assembly_error = KeyboardInterrupt()
    elif outcome == "failed":
        assembly_error = CandidateWheelError("candidate_business_failed")
    assembly_cause = OSError("synthetic assembly root cause")
    cleanup_error = cleanup_error_type("withdrawal failed") if cleanup_error_type is not None else None

    def withdraw(*_args: object, **_kwargs: object) -> None:
        events.append("withdraw")
        if cleanup_error is not None and "assemble" in events:
            raise cleanup_error

    monkeypatch.setattr(install_candidate, "_withdraw_activation", withdraw)

    def assemble(*_args: object, **_kwargs: object) -> int:
        events.append("assemble")
        if assembly_error is not None:
            raise assembly_error from assembly_cause
        return int(outcome == "incomplete")

    monkeypatch.setattr(install_candidate, "_assemble", assemble)
    arguments = ["--config", str(tmp_path / "config"), "--task-assets", str(tmp_path / "assets.json")]
    if assembly_error is not None:
        expected_error = assembly_error
        if cleanup_error is not None and not isinstance(cleanup_error, Exception):
            expected_error = cleanup_error
        with pytest.raises(type(expected_error)) as raised:
            install_candidate._install("knowledge", tmp_path, arguments)
        assert raised.value is expected_error
        if expected_error is assembly_error:
            assert raised.value.__cause__ is assembly_cause
        if isinstance(cleanup_error, Exception):
            assert raised.value.__notes__ == ["candidate_activation_withdrawal_failed"]
    else:
        assert install_candidate._install("knowledge", tmp_path, arguments) == (
            int(outcome == "incomplete")
        )
    assert events == ["stopped", "assemble", *([] if outcome == "success" else ["withdraw"])]


@pytest.mark.parametrize("business_fails", [False, True])
@pytest.mark.parametrize("workspace_exists", [False, True])
@pytest.mark.usefixtures("candidate_install_host")
def test_knowledge_installation_workspace_supports_native_dependencies_and_is_retired(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    business_fails: bool,
    workspace_exists: bool,
) -> None:
    """临时环境位于受管宿主目录，成功与业务失败都释放环境，不依赖 /run 可执行。"""
    _isolate_instance_observation(monkeypatch, tmp_path / "host/lyraflock-kb")
    (tmp_path / "config").write_text("{}", encoding="utf-8")
    wheel = candidate_context(tmp_path / "candidate")
    host_root = tmp_path / "host/lyraflock-kb/python"
    host_root.parent.parent.mkdir()
    if workspace_exists:
        host_root.parent.mkdir()
    monkeypatch.setattr(install_candidate, "_require_root_input", lambda _path: None)
    monkeypatch.setattr(install_candidate, "selected_candidate", lambda *_a, **_k: wheel)
    monkeypatch.setattr(install_candidate, "_verify_candidate_source", lambda *_a: None)
    monkeypatch.setattr(install_candidate, "_locked_uv", lambda *_a: tmp_path / "uv")
    monkeypatch.setattr(install_candidate, "_verified_dependency_inputs", lambda *_a: None)
    monkeypatch.setattr(install_candidate, "_require_services_stopped", lambda *_a, **_k: None)
    monkeypatch.setattr(install_candidate, "_withdraw_activation", lambda *_a, **_k: None)
    monkeypatch.setattr(install_candidate, "_layout_value", lambda *_a: str(host_root))
    monkeypatch.setattr(install_candidate, "install_selected_wheel", lambda *_a, **_k: None)
    observed: list[Path] = []

    def create_environment(_uv: Path, _python: Path, target: Path) -> None:
        observed.append(target)
        assert target.parent.parent == host_root.parent
        target.mkdir()

    def business(*_a: object, **_k: object) -> int:
        assert observed[0].is_dir()
        if business_fails:
            raise CandidateWheelError("candidate_business_failed")
        return 0

    monkeypatch.setattr(install_candidate, "_create_environment", create_environment)
    monkeypatch.setattr(install_candidate, "_run_business_process", business)
    arguments = ["--config", str(tmp_path / "config"), "--task-assets", str(tmp_path / "assets.json")]
    if business_fails:
        with pytest.raises(CandidateWheelError, match="candidate_business_failed"):
            install_candidate._install("knowledge", tmp_path, arguments)
    else:
        assert install_candidate._install("knowledge", tmp_path, arguments) == 0
    assert len(observed) == 1 and not observed[0].parent.exists()
    assert host_root.parent.is_dir()


@pytest.mark.parametrize("role", ["knowledge", "workbench"])
@pytest.mark.parametrize(
    "fault,static_preflight",
    ((None, True), ("missing", True), ("changed", True), ("unlisted", True), ("missing", False)),
)
@pytest.mark.usefixtures("candidate_install_host")
def test_installation_checks_complete_offline_dependencies_before_side_effects(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    role: str,
    fault: str | None,
    static_preflight: bool,
) -> None:
    """依赖缺件在预检和实际安装中均早于激活撤销；变更或额外 wheel 同样拒绝。"""
    _isolate_instance_observation(monkeypatch, tmp_path / "host")
    wheel = candidate_context(tmp_path)
    dependency = "build-inputs/project-dependency-wheelhouse/dependency-1-py3-none-any.whl"
    inputs = {
        "build-inputs/project-locked-requirements.txt": b"deps",
        dependency: b"locked dependency bytes",
    }
    inputs["build-inputs/project-dependency-wheel-inventory.json"] = canonical(
        {
            "schema_version": 1,
            "wheel_count": 1,
            "wheels": [{"filename": Path(dependency).name, "sha256": digest(inputs[dependency])[7:]}],
        }
    )
    for name, raw in inputs.items():
        path = wheel.context_root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(raw)
    wheel = replace(
        wheel, context_inventory={**wheel.context_inventory, **{name: digest(raw) for name, raw in inputs.items()}}
    )
    dependency_path = wheel.context_root / dependency
    if fault == "missing":
        dependency_path.unlink()
    elif fault == "changed":
        dependency_path.write_bytes(b"different bytes")
    elif fault == "unlisted":
        (dependency_path.parent / "extra.whl").write_bytes(b"unlisted")
    monkeypatch.setattr(install_candidate, "_require_root_input", lambda _path: None)
    monkeypatch.setattr(install_candidate, "selected_candidate", lambda *_a, **_k: wheel)
    monkeypatch.setattr(install_candidate, "_verify_candidate_source", lambda *_a: None)
    monkeypatch.setattr(install_candidate, "_locked_uv", lambda *_a: tmp_path / "uv")
    calls: list[str] = []
    (tmp_path / "installation.json").write_text(
        json.dumps(
            {
                "knowledge_root": str(tmp_path),
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setattr(install_candidate, "_require_combined_configuration", lambda *_a: {})
    monkeypatch.setattr(install_candidate, "_layout_value", lambda *_a: str(tmp_path / "host/python"))
    monkeypatch.setattr(install_candidate, "_require_services_stopped", lambda *_a, **_k: None)
    monkeypatch.setattr(
        install_candidate, "_withdraw_activation", lambda *_a, **_k: pytest.fail("dependency check changed activation")
    )
    monkeypatch.setattr(install_candidate, "_create_environment", lambda _uv, _python, target: target.mkdir())
    monkeypatch.setattr(install_candidate, "install_selected_wheel", lambda *_a, **_k: None)

    def run_business(selected_role: str, *_args: object, **_kwargs: object) -> int:
        calls.append(selected_role)
        return 0

    monkeypatch.setattr(install_candidate, "_run_business_process", run_business)
    monkeypatch.setattr(
        install_candidate,
        "_run_installation_command",
        lambda *_a, **_k: pytest.fail("unexpected persistent installation command"),
    )
    arguments = ["--config", str(tmp_path / "installation.json")]
    if static_preflight:
        arguments.append("--preflight-static")
    arguments.extend(("--task-assets", str(tmp_path / "assets.json")))
    if role == "workbench":
        arguments.extend(("--knowledge-config", str(tmp_path / "knowledge.json")))
        arguments.extend(("--frontend-artifact", str(_write_frontend_candidate(tmp_path / "web", wheel.source_commit))))
    # 两个入口均在选择解释器、加载安装器前核验依赖。
    if fault is not None:
        error_type, reason = {
            "missing": (StableFileInputError, "稳定文件元数据不可读取"),
            "changed": (CandidateWheelError, "candidate_context_member_mismatch"),
            "unlisted": (CandidateWheelError, "candidate_dependency_inventory_mismatch"),
        }[fault]
        with pytest.raises(error_type, match=reason):
            install_candidate._install(role, tmp_path, arguments)
        assert calls == [] and not (tmp_path / "host").exists()
    else:
        assert install_candidate._install(role, tmp_path, arguments) == 0
        assert calls == (["workbench", "knowledge"] if role == "workbench" else ["knowledge"])


@pytest.mark.parametrize("missing_field", ["knowledge_root", "knowledge_run_ref"])
def test_incomplete_workbench_configuration_is_rejected_before_candidate_loading(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    missing_field: str,
) -> None:
    """标准库入口把缺失安装定位字段归为输入失败，不读取制品或启动安装进程。"""
    configuration = {"knowledge_root": str(tmp_path), "knowledge_run_ref": "original-run"}
    del configuration[missing_field]
    path = tmp_path / "workbench.json"
    path.write_text(json.dumps(configuration), encoding="utf-8")
    monkeypatch.setattr(
        install_candidate,
        "read_candidate_wheel",
        lambda *_args, **_kwargs: pytest.fail("incomplete configuration loaded candidate"),
    )
    with pytest.raises(CandidateWheelError, match="candidate_installation_invalid"):
        install_candidate.selected_candidate("workbench", path, None)


@pytest.mark.parametrize("role", ("knowledge", "workbench"))
@pytest.mark.parametrize("untrusted", ("wheel_parent", "manifest"))
def test_candidate_execution_trust_is_checked_before_loading_instance_contract(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, role: str, untrusted: str,
    candidate_install_host: SimpleNamespace,
) -> None:
    """候选内部摘要正确仍须通过宿主信任；可写制品或父链在任何候选进程前拒绝。"""
    wheel = candidate_context(tmp_path / "candidate")
    configuration = tmp_path / "installation.json"
    configuration.write_text(json.dumps({
        "source_root": str(tmp_path), "repository_root": str(tmp_path), "source_commit": wheel.source_commit,
        "knowledge_root": str(tmp_path / "knowledge"), "knowledge_run_ref": "original-run",
    }), encoding="utf-8")
    assets = tmp_path / "task-assets.json"
    assets.write_text(json.dumps({"project_build_context": str(wheel.context_root)}), encoding="utf-8")
    faulty_path = wheel.path.parent if untrusted == "wheel_parent" else wheel.manifest_path
    actual_lstat = Path.lstat
    errors = io.StringIO()
    monkeypatch.setattr(candidate_install_host, "stderr", errors, raising=False)

    def metadata(path: Path) -> os.stat_result:
        """提供受管宿主元数据，仅指定对象可被组写入，不依赖测试用户或临时目录权限。"""
        observed = actual_lstat(path)
        mode = observed.st_mode & ~0o022
        if path == faulty_path:
            mode |= 0o020
        fields = list(observed)
        fields[0], fields[4] = mode, 0
        return os.stat_result(fields)

    monkeypatch.setattr(Path, "lstat", metadata)
    monkeypatch.setattr(install_candidate, "_instance_resources",
                        lambda *_args, **_kwargs: pytest.fail("untrusted wheel reached contract loading"))
    monkeypatch.setattr(install_candidate, "_run_installation_command",
                        lambda *_args, **_kwargs: pytest.fail("untrusted wheel started a child process"))
    assert install_candidate.main(role, tmp_path, ["--config", str(configuration), "--task-assets", str(assets)]) == 1
    assert json.loads(errors.getvalue()) == {
        "status": "incomplete", "reason": "candidate_install_input_not_root_owned",
    }


def test_candidate_wheel_rejects_changed_wheel_before_loading_members(tmp_path: Path) -> None:
    """manifest 与 inventory 都选定原字节；同版本文件改写不得被版本号掩盖。"""
    candidate = candidate_context(tmp_path)
    candidate.path.write_bytes(candidate.content + b"changed")
    with pytest.raises(CandidateWheelError, match="candidate_wheel_digest_mismatch"):
        read_candidate_wheel(candidate.context_root)


def test_identical_wheel_bytes_reuse_only_immutable_members_across_fresh_contexts(tmp_path: Path) -> None:
    """同字节成员可以复用，当前路径、清单及提交身份仍从各自上下文重新核验。"""
    raw = project_wheel_bytes(structural=True)
    first = candidate_context(tmp_path / "first", wheel_content=raw)
    second = candidate_context(tmp_path / "second", source_commit="d" * 40, wheel_content=raw)
    assert first.members is second.members
    assert isinstance(first.members, MappingProxyType)
    assert first.path != second.path and first.manifest_path != second.manifest_path
    assert first.source_commit != second.source_commit and first.manifest_digest != second.manifest_digest
    second.path.write_bytes(first.content + b"changed after cached decoding")
    with pytest.raises(CandidateWheelError, match="candidate_wheel_digest_mismatch"):
        read_candidate_wheel(second.context_root)


@pytest.mark.parametrize("limit_name", ("_MAX_MEMBER_BYTES", "_MAX_EXPANDED_BYTES"))
def test_wheel_decode_reuse_respects_current_expansion_limits(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    limit_name: str,
) -> None:
    """已成功解包的同字节输入也不能绕过当前单成员或总解包限额。"""
    candidate = candidate_context(tmp_path)
    monkeypatch.setattr(candidate_wheel, limit_name, 1)
    with pytest.raises(CandidateWheelError, match="candidate_wheel_member_invalid"):
        read_candidate_wheel(candidate.context_root)


@pytest.mark.parametrize("fault", [None, "payload", "traversal", "duplicate", "file-collision", "symlink"])
def test_explicit_wheel_directories_are_empty_canonical_and_unique(
    tmp_path: Path,
    fault: str | None,
) -> None:
    """锁定构建器的空目录不属于安装文件闭集；异常目录仍在安装前拒绝。"""
    original = candidate_context(tmp_path / "original")
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", compression=zipfile.ZIP_DEFLATED) as archive:
        for name, raw in original.members.items():
            archive.writestr(name, raw)
        name = "../escape/" if fault == "traversal" else "agent_contracts/"
        entry = zipfile.ZipInfo(name)
        if fault == "symlink":
            entry.create_system = 3
            entry.external_attr = 0o120777 << 16
        archive.writestr(entry, b"unexpected data" if fault == "payload" else b"")
        if fault == "duplicate":
            with pytest.warns(UserWarning, match="Duplicate name"):
                archive.writestr(name, b"")
        elif fault == "file-collision":
            archive.writestr(name[:-1], b"file in directory position")
        else:
            archive.writestr("knowledge_base/adapters/postgres/baseline/", b"")
    if fault is None:
        selected = candidate_context(tmp_path / "selected", wheel_content=buffer.getvalue())
        assert selected.members == original.members
    else:
        with pytest.raises(CandidateWheelError):
            candidate_context(tmp_path / "selected", wheel_content=buffer.getvalue())


@pytest.mark.parametrize("directory_first", [False, True])
def test_wheel_file_cannot_be_directory_ancestor(tmp_path: Path, directory_first: bool) -> None:
    """候选读取拒绝文件祖先冲突，不依赖 ZIP 成员先后顺序。"""
    original = candidate_context(tmp_path / "original")
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", compression=zipfile.ZIP_DEFLATED) as archive:
        if directory_first:
            archive.writestr("agent_contracts/__init__.py/cache/", b"")
        for name, raw in original.members.items():
            archive.writestr(name, raw)
        if not directory_first:
            archive.writestr("agent_contracts/__init__.py/cache/", b"")
    with pytest.raises(CandidateWheelError, match="candidate_wheel_member_invalid"):
        candidate_context(tmp_path / "selected", wheel_content=buffer.getvalue())


def test_digest_bound_invalid_wheel_archive_is_rejected_as_candidate_input(tmp_path: Path) -> None:
    """manifest 与 inventory 摘要相符也不能让损坏 ZIP 越过候选输入错误边界。"""
    with pytest.raises(CandidateWheelError, match="candidate_wheel_archive_invalid"):
        candidate_context(tmp_path, wheel_content=b"not a ZIP archive")


def test_deflated_candidate_wheel_can_be_verified_without_optional_lzma(tmp_path: Path) -> None:
    """缺少可选 LZMA 扩展的标准库解释器仍能完整核验 DEFLATE wheel。"""
    candidate = candidate_context(tmp_path)
    code = """
import builtins
import sys
from pathlib import Path
sys.path.insert(0, sys.argv[1])
original_import = builtins.__import__
def import_without_lzma(name, *args, **kwargs):
    if name in {'lzma', '_lzma'}:
        raise ImportError('optional LZMA extension unavailable')
    return original_import(name, *args, **kwargs)
builtins.__import__ = import_without_lzma
from scripts.common.candidate_wheel import read_candidate_wheel
assert read_candidate_wheel(Path(sys.argv[2])).members
"""
    completed = subprocess.run(
        [sys.executable, "-IBS", "-c", code, str(REPOSITORY_ROOT), str(candidate.context_root)],
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=10,
        check=False,
    )
    assert completed.returncode == 0, completed.stderr


@pytest.mark.parametrize("invalid_member", ["encrypted", "unsupported-compression", "corrupt-deflate"])
def test_digest_bound_unreadable_zip_member_is_rejected_as_candidate_input(
    tmp_path: Path,
    invalid_member: str,
) -> None:
    """绑定摘要不会替代 ZIP 解码；加密、不支持的编码和损坏压缩流都属于候选输入失败。"""
    stream = io.BytesIO()
    with zipfile.ZipFile(stream, "w", compression=zipfile.ZIP_DEFLATED) as archive:
        archive.writestr("member.py", b"test input")
    raw = bytearray(stream.getvalue())
    central = raw.index(b"PK\x01\x02")
    if invalid_member == "encrypted":
        raw[6:8] = raw[central + 8 : central + 10] = (1).to_bytes(2, "little")
    elif invalid_member == "unsupported-compression":
        raw[8:10] = raw[central + 10 : central + 12] = (99).to_bytes(2, "little")
    else:
        offset = 30 + int.from_bytes(raw[26:28], "little") + int.from_bytes(raw[28:30], "little")
        raw[offset] = 0xFF  # DEFLATE BTYPE=3 是非法块类型，不靠 CRC 差异复现。
    with pytest.raises(CandidateWheelError, match="candidate_wheel_archive_invalid"):
        candidate_context(tmp_path, wheel_content=bytes(raw))


@pytest.mark.parametrize("changed_input", ("wheel", "configuration"))
def test_installer_rejects_changed_parent_input_before_business_loading(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    changed_input: str,
) -> None:
    """新进程先核父进程配置与候选摘要；配置变化或同提交重新构建均不能进入业务装配。"""
    original = candidate_context(tmp_path / "original")
    members = dict(original.members)
    members["agent_contracts/__init__.py"] += b"\n# another build of the same commit\n"
    changed = candidate_context(
        tmp_path / "changed", source_commit=original.source_commit, wheel_content=wheel_bytes(members)
    )
    def select(*_args: object, **_kwargs: object) -> CandidateWheel:
        assert changed_input == "wheel", "changed configuration reached candidate loading"
        return changed

    monkeypatch.setattr(install_candidate, "selected_candidate", select)
    (tmp_path / "config.json").write_text(
        "{}" if changed_input == "wheel" else '{"instance": "changed"}', encoding="utf-8",
    )
    monkeypatch.setattr(
        install_candidate,
        "verify_installed_candidate",
        lambda _wheel: pytest.fail("changed snapshot reached installed/business loading"),
    )
    (tmp_path / "assets.json").write_text("{}", encoding="utf-8")
    reason = "snapshot" if changed_input == "wheel" else "configuration"
    with pytest.raises(CandidateWheelError, match=f"candidate_installation_{reason}_changed"):
        install_candidate.run_installed(
            "knowledge",
            tmp_path,
            ["--config", str(tmp_path / "config.json"), "--task-assets", str(tmp_path / "assets.json")],
            manifest_digest=original.manifest_digest,
            wheel_digest=digest(original.content),
            configuration_digest=install_candidate._configuration_digest({}),
        )


def test_installed_knowledge_consumes_the_configuration_and_assets_already_read(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """候选选择后的文件替换不能让业务安装器重读另一份配置或任务资产。"""
    wheel = candidate_context(tmp_path / "candidate")
    config, assets = tmp_path / "config.json", tmp_path / "assets.json"
    configuration, task_assets = {"instance": "selected"}, {"project_build_context": str(wheel.context_root)}
    config.write_bytes(canonical(configuration))
    assets.write_bytes(canonical(task_assets))

    def select(*_args: object, **kwargs: Any) -> CandidateWheel:
        assert kwargs["configuration_document"] == configuration and kwargs["task_assets_document"] == task_assets
        config.write_text("{}", encoding="utf-8")
        assets.write_text("{}", encoding="utf-8")
        return wheel

    def business(_arguments: list[str], **kwargs: Any) -> int:
        assert kwargs["configuration"] == configuration and kwargs["task_assets_document"] == task_assets
        return 0

    monkeypatch.setattr(install_candidate, "selected_candidate", select)
    monkeypatch.setattr(install_candidate, "_prepare_role_source_imports", lambda *_a, **_k: None)
    module = ModuleType("deploy.knowledge_base.install_linux")
    monkeypatch.setattr(module, "main", business, raising=False)
    monkeypatch.setitem(sys.modules, module.__name__, module)
    assert install_candidate.run_installed(
        "knowledge", tmp_path, ["--config", str(config), "--task-assets", str(assets), "--preflight-static"],
        manifest_digest=wheel.manifest_digest, wheel_digest=digest(wheel.content),
        configuration_digest=install_candidate._configuration_digest(configuration),
    ) == 0


@pytest.mark.parametrize(
    "scenario",
    (
        "preflight",
        "assembly-failure",
        "verification-failure",
        "coded-verification-failure",
        "success",
        "different-installed-instance",
    ),
)
def test_installed_workbench_coordinates_knowledge_owner_without_reselecting_candidate(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    scenario: str,
) -> None:
    """预检不改调度；同一候选装配失败不能激活，延迟收尾时由调用方完成最终激活。"""
    wheel = candidate_context(tmp_path / "candidate")
    config = tmp_path / "workbench.json"
    knowledge_root = tmp_path / "knowledge"
    configuration = {
        "repository_root": str(tmp_path),
        "knowledge_root": str(knowledge_root),
        "knowledge_run_ref": "original-run",
        "knowledge_instance_resources": {"instance_id": "original-instance"},
    }
    config.write_text(json.dumps(configuration), encoding="utf-8")
    knowledge = SimpleNamespace(
        source_root=tmp_path,
        isolated_root=knowledge_root,
        run_ref="original-run",
        instance_resources=SimpleNamespace(to_json_object=lambda: {
            "instance_id": "other-instance" if scenario == "different-installed-instance" else "original-instance",
        }),
    )
    (tmp_path / "pyproject.toml").write_bytes((REPOSITORY_ROOT / "pyproject.toml").read_bytes())
    monkeypatch.setattr(sys, "path", sys.path.copy())
    events: list[str] = []
    monkeypatch.setattr(install_candidate, "selected_candidate", lambda *_args, **_kwargs: wheel)
    monkeypatch.setattr(
        install_candidate,
        "verify_installed_candidate",
        lambda selected: events.append(
            "installed-bytes" if selected is wheel else "wrong-wheel",
        ),
    )

    class InstallationFailure(RuntimeError):
        """模拟知识安装器可预期失败，不把私有路径写到公开错误。"""

    def workbench(_arguments: list[str], **kwargs: object) -> int:
        assert kwargs["configuration"] == configuration
        config.write_text("{}", encoding="utf-8")
        events.append("workbench")
        return int(scenario == "assembly-failure")

    def finalize(**kwargs: object) -> None:
        assert kwargs == dict(
            source_root=tmp_path, knowledge_root=knowledge_root, run_ref="original-run", candidate_wheel=wheel,
            inputs=knowledge,
        )
        events.append("knowledge-verify")
        if scenario in {"verification-failure", "coded-verification-failure"}:
            raise InstallationFailure(
                "synthetic-private-path"
                if scenario == "verification-failure"
                else "installation_task_binding_failed:knowledge-local-command-launcher"
            )
        events.append("activate")

    # 角色替身隔离宿主执行；此测试核验 bootstrap 的因果顺序和候选传递。
    for module_name, attributes in (
        ("deploy.workbench_host.install_linux", {"main": workbench}),
        (
            "deploy.knowledge_base.install_linux",
            {
                "KnowledgeInstallationError": InstallationFailure,
                "KnowledgeInstallation": SimpleNamespace(read_installed=lambda path: knowledge),
                "finalize_workbench_task_runtime": finalize,
            },
        ),
    ):
        module = ModuleType(module_name)
        for name, value in attributes.items():
            setattr(module, name, value)
        monkeypatch.setitem(sys.modules, module_name, module)
    arguments = ["--config", str(config)] + (["--preflight-static"] if scenario == "preflight" else [])
    result = install_candidate.run_installed(
        "workbench", tmp_path, arguments, manifest_digest=wheel.manifest_digest, wheel_digest=digest(wheel.content),
        configuration_digest=install_candidate._configuration_digest(configuration),
    )
    expected = {
        "preflight": ["workbench"],
        "assembly-failure": ["installed-bytes", "workbench"],
        "verification-failure": ["installed-bytes", "workbench", "knowledge-verify"],
        "coded-verification-failure": ["installed-bytes", "workbench", "knowledge-verify"],
        "success": ["installed-bytes", "workbench", "knowledge-verify", "activate"],
        "different-installed-instance": ["installed-bytes"],
    }
    assert events == expected[scenario]
    assert result == int(scenario.endswith("failure") or scenario == "different-installed-instance")
    diagnostic = capsys.readouterr().err
    assert "synthetic-private-path" not in diagnostic
    if scenario == "verification-failure":
        assert json.loads(diagnostic)["cause"] == "installation_step_failed"
    elif scenario == "coded-verification-failure":
        assert json.loads(diagnostic)["cause"] == "installation_task_binding_failed:knowledge-local-command-launcher"
    elif scenario == "different-installed-instance":
        assert json.loads(diagnostic)["cause"] == "candidate_combined_instance_mismatch"


@pytest.fixture
def candidate_python(tmp_path: Path) -> Path:
    """为安装或只读预检创建独立的空环境。"""
    environment = tmp_path / "environment"
    venv.create(environment, with_pip=False)
    return environment / ("Scripts/python.exe" if sys.platform == "win32" else "bin/python")


def _write_workbench_role(repository: Path) -> Path:
    """宿主安装器来自部署目录，工作台服务端与核心从选定的 wheel 导入。"""
    project = (REPOSITORY_ROOT / "pyproject.toml").read_text(encoding="utf-8")
    role = repository / "deploy/workbench_host"
    role.mkdir(parents=True)
    (repository / "pyproject.toml").write_text(project, encoding="utf-8")
    (role.parent / "__init__.py").touch()
    (role / "__init__.py").touch()
    # 子进程使用检出中的角色替身和仓库内的真实安装工具。
    (repository / "scripts").mkdir()
    (repository / "scripts/__init__.py").write_text(
        "__path__.append(" + repr(str(REPOSITORY_ROOT / "scripts")) + ")\n"
        "from scripts.common import install_candidate\n"
        "install_candidate._require_root_input = lambda path: None\n",
        encoding="utf-8",
    )
    return role


def test_installer_new_process_ignores_old_pth_and_parent_module_cache(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, candidate_python: Path,
) -> None:
    """新解释器仅从安装好的 wheel 加载服务，忽略旧路径指令与父进程缓存。"""
    candidate = candidate_context(tmp_path / "candidate", wheel_content=project_wheel_bytes())
    purelib = Path(
        subprocess.check_output(
            [str(candidate_python), "-I", "-B", "-c", "import sysconfig;print(sysconfig.get_path('purelib'))"],
            text=True,
            encoding="utf-8",
            timeout=10,
        ).strip()
    )
    with zipfile.ZipFile(candidate.path) as archive:
        archive.extractall(purelib)
    poison_root = tmp_path / "poison"
    poison_root.mkdir()
    for name in ("app", "agent_contracts", "knowledge_base"):
        (poison_root / name).mkdir()
        (poison_root / name / "__init__.py").write_text("raise RuntimeError('wrong core source')", encoding="utf-8")
    marker = tmp_path / "pth-executed"
    (purelib / "outside-package.pth").write_text(
        str(poison_root) + "\nimport pathlib;pathlib.Path(" + repr(str(marker)) + ").touch()\n",
        encoding="utf-8",
    )
    repository = tmp_path / "repository"
    role = _write_workbench_role(repository)
    (role / "install_linux.py").write_text(
        "import app,sys\nfrom pathlib import Path\n"
        "def main(arguments, **kwargs):\n"
        "    assert " + repr(str(repository / "src")) + " not in sys.path\n"
        "    assert Path(app.__file__).is_relative_to(Path(" + repr(str(purelib)) + "))\n"
        "    return 0\n",
        encoding="utf-8",
    )
    core_source = repository / "src/app"
    core_source.mkdir(parents=True)
    (core_source / "__init__.py").write_text("raise RuntimeError('checkout core loaded')", encoding="utf-8")
    knowledge_root = tmp_path / "knowledge"
    knowledge_root.mkdir()
    (knowledge_root / "task-assets.json").write_text(
        json.dumps(
            {
                "project_build_context": str(candidate.context_root),
            }
        ),
        encoding="utf-8",
    )
    config = tmp_path / "workbench.json"
    configuration = {
        "repository_root": str(repository),
        "knowledge_root": str(knowledge_root),
        "knowledge_run_ref": "original-run",
        "knowledge_instance_resources": {},
    }
    config.write_text(json.dumps(configuration), encoding="utf-8")
    # 角色安装替身只记录新进程协调；核心包仍必须读取真正安装的候选 wheel。
    knowledge_role = repository / "deploy/knowledge_base"
    knowledge_role.mkdir(parents=True)
    (repository / "deploy/__init__.py").write_text("", encoding="utf-8")
    (knowledge_role / "__init__.py").write_text("", encoding="utf-8")
    (knowledge_role / "install_linux.py").write_text(
        "from types import SimpleNamespace\n"
        "from pathlib import Path\n"
        "KnowledgeInstallation = SimpleNamespace(read_installed=lambda path: SimpleNamespace(\n"
        "    source_root=Path(" + repr(str(repository)) + "), isolated_root=path.parent, run_ref='original-run',\n"
        "    instance_resources=SimpleNamespace(to_json_object=lambda: {})))\n"
        "class KnowledgeInstallationError(RuntimeError): pass\n"
        "def finalize_workbench_task_runtime(**kwargs):\n    assert kwargs['candidate_wheel'].members\n",
        encoding="utf-8",
    )
    monkeypatch.setitem(sys.modules, "knowledge_base", ModuleType("knowledge_base"))
    result = install_candidate._run_business_process(
        "workbench",
        repository,
        ["--config", str(config), "--task-assets", str(knowledge_root / "task-assets.json")],
        wheel=candidate,
        python=candidate_python,
        configuration=configuration,
    )
    assert result == 0
    assert not marker.exists()


def test_preflight_process_uses_future_wheel_without_installing_it(tmp_path: Path, candidate_python: Path) -> None:
    """只读预检允许当前环境尚无项目 distribution，候选核心由选定 wheel 提供。"""
    candidate = candidate_context(tmp_path / "candidate", wheel_content=project_wheel_bytes())
    environment = candidate_python.parent.parent
    repository = tmp_path / "repository"
    role = _write_workbench_role(repository)
    (role / "install_linux.py").write_text(
        "import agent_contracts.release_identity\ndef main(arguments, **kwargs):\n    return 0\n",
        encoding="utf-8",
    )
    config = tmp_path / "workbench.json"
    assets = tmp_path / "assets.json"
    configuration = {"knowledge_root": str(tmp_path), "knowledge_run_ref": "original-run"}
    config.write_text(json.dumps(configuration), encoding="utf-8")
    assets.write_text(json.dumps({"project_build_context": str(candidate.context_root)}), encoding="utf-8")
    before = {path.relative_to(environment) for path in environment.rglob("*")}
    result = install_candidate._run_business_process(
        "workbench",
        repository,
        ["--config", str(config), "--task-assets", str(assets), "--preflight-static"],
        wheel=candidate,
        python=candidate_python,
        configuration=configuration,
    )
    assert result == 0
    assert {path.relative_to(environment) for path in environment.rglob("*")} == before


@pytest.mark.parametrize("fault", ("knowledge_root", "knowledge_run_ref", "repository_root", "source_commit"))
@pytest.mark.usefixtures("candidate_install_host")
def test_combined_configuration_mismatch_precedes_environment_changes(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    fault: str,
) -> None:
    """两份合法单独输入属于不同实例或候选时，在任何 uv 或 KB 装配前拒绝组合。"""
    wheel = candidate_context(tmp_path / "candidate")
    workbench = {
        "repository_root": str(tmp_path),
        "knowledge_root": str(tmp_path / "knowledge"),
        "knowledge_run_ref": "original-run",
    }
    image_source_commit = wheel.source_commit
    image_manifest = tmp_path / "image-build-input-manifest.json"
    image_manifest.write_bytes(canonical({"source_commit": image_source_commit}))
    knowledge = {
        "source_root": str(tmp_path),
        "isolated_root": workbench["knowledge_root"],
        "run_ref": "original-run",
        "source_commit": wheel.source_commit,
        "project_build_manifest": str(image_manifest),
        "runtime_candidate_identity": {
            "manifest_digest": wheel.manifest_digest,
            "wheel_digest": digest(wheel.content),
        },
    }
    if fault == "source_commit":
        knowledge[fault] = "b" * 40
    else:
        value = workbench[fault]
        assert isinstance(value, str)
        workbench[fault] = value + "-other"
    configuration, knowledge_configuration = tmp_path / "workbench.json", tmp_path / "knowledge.json"
    configuration.write_text(json.dumps(workbench), encoding="utf-8")
    knowledge_configuration.write_text(json.dumps(knowledge), encoding="utf-8")
    monkeypatch.setattr(install_candidate, "selected_candidate", lambda *_a, **_k: wheel)
    monkeypatch.setattr(install_candidate, "_require_root_input", lambda *_a: None)
    monkeypatch.setattr(install_candidate, "_locked_uv", lambda *_a: pytest.fail("mismatch reached uv"))
    with pytest.raises(CandidateWheelError, match="combined_configuration_mismatch"):
        install_candidate._install(
            "workbench", tmp_path, ["--config", str(configuration), "--knowledge-config", str(knowledge_configuration),
                                   "--task-assets", str(tmp_path / "assets.json")],
        )


@pytest.mark.parametrize("knowledge_fails", (False, True))
@pytest.mark.usefixtures("candidate_install_host")
def test_combined_installation_holds_one_candidate_and_lock_through_finalization(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    knowledge_fails: bool,
) -> None:
    """锁内配置变化不能改选实例；同轮候选和实例锁跨两侧安装，KB 失败不继续工作台发布。"""
    resources = _isolate_instance_observation(monkeypatch, tmp_path / "host/lyraflock-kb")
    wheel = candidate_context(tmp_path / "candidate")
    host_root = tmp_path / "host/lyraflock-kb/python"
    host_root.parent.parent.mkdir()
    knowledge_root = tmp_path / "knowledge-instance"
    workbench_root = tmp_path / "workbench-instance"
    image_source_commit = wheel.source_commit
    image_manifest = tmp_path / "image-build-input-manifest.json"
    image_manifest.write_bytes(canonical({"source_commit": image_source_commit}))
    frontend = _write_frontend_candidate(tmp_path / "frontend", wheel.source_commit)
    workbench_config, knowledge_config, task_assets = (
        tmp_path / "workbench.json",
        tmp_path / "knowledge.json",
        tmp_path / "assets.json",
    )
    workbench_config.write_bytes(
        canonical(
            {
                "repository_root": str(tmp_path),
                "knowledge_root": str(knowledge_root),
                "knowledge_run_ref": "01940000-0000-7000-8000-000000000001",
                "data_root": str(workbench_root),
            }
        )
    )
    knowledge_config.write_bytes(
        canonical(
            {
                "source_root": str(tmp_path),
                "isolated_root": str(knowledge_root),
                "run_ref": "01940000-0000-7000-8000-000000000001",
                "source_commit": wheel.source_commit,
                "project_build_manifest": str(image_manifest),
                "runtime_candidate_identity": {
                    "manifest_digest": wheel.manifest_digest,
                    "wheel_digest": digest(wheel.content),
                },
            }
        )
    )
    task_assets.write_bytes(canonical({"project_build_context": str(wheel.context_root)}))
    events: list[str] = []
    documents = {
        "workbench": json.loads(workbench_config.read_text(encoding="utf-8")),
        "knowledge": json.loads(knowledge_config.read_text(encoding="utf-8")),
    }
    selections: list[str] = []

    def select(role: str, *_args: object, **kwargs: Any) -> CandidateWheel:
        assert kwargs["configuration_document"] == documents[role]
        selections.append(role)
        return wheel

    @contextmanager
    def installation_lock(instance_id: str) -> Iterator[None]:
        assert instance_id == resources["instance_id"]
        events.append("instance-lock")
        workbench_config.write_text("{}", encoding="utf-8")
        knowledge_config.write_text("{}", encoding="utf-8")
        yield
        events.append("instance-unlock")

    def owner(_wheel: CandidateWheel, configuration: dict[str, Any], *, role: str, resources: dict[str, Any]) -> None:
        assert configuration == documents[role]
        assert resources["runtime_root"] == str(host_root.parent)

    def preflight(selected: install_candidate._InstallationInput, *_args: object, **_kwargs: object) -> int:
        assert selected.configuration == documents["workbench"]
        assert selected.knowledge_configuration == documents["knowledge"]
        assert selected.resources == resources
        assert _kwargs["prepare_accounts"] is True
        events.extend(("workbench-preflight", "knowledge-preflight", "accounts"))
        return 0

    monkeypatch.setattr(install_candidate, "_preflight_workbench_inputs", preflight)
    monkeypatch.setattr(install_candidate, "_require_root_input", lambda *_a: None)
    monkeypatch.setattr(install_candidate, "selected_candidate", select)
    monkeypatch.setattr(install_candidate, "_installation_lock", installation_lock)
    monkeypatch.setattr(install_candidate, "_require_instance_owner", owner)
    monkeypatch.setattr(install_candidate, "_verify_candidate_source", lambda *_a: None)
    monkeypatch.setattr(install_candidate, "_locked_uv", lambda *_a: tmp_path / "uv")
    monkeypatch.setattr(install_candidate, "_verified_dependency_inputs", lambda *_a: None)
    monkeypatch.setattr(install_candidate, "_require_services_stopped", lambda *_a, **_k: None)
    monkeypatch.setattr(install_candidate, "_withdraw_activation", lambda *_a, **_k: None)
    monkeypatch.setattr(install_candidate, "_layout_value", lambda *_a: str(host_root))
    monkeypatch.setattr(install_candidate, "_create_environment", lambda _uv, _python, target: target.mkdir())
    monkeypatch.setattr(
        install_candidate,
        "install_selected_wheel",
        lambda selected, **_k: events.append(
            "wheel" if selected is wheel else "wrong-wheel",
        ),
    )

    def business(role: str, _root: Path, args: list[str], **kwargs: object) -> int:
        assert kwargs["wheel"] is wheel and role == "knowledge" and "--defer-finalization" in args
        assert kwargs["configuration"] == documents["knowledge"]
        if "--preflight-static" in args:
            events.append("knowledge-preflight")
            return 0
        events.append("knowledge-install")
        assert "instance-lock" in events and "instance-unlock" not in events
        return 1 if knowledge_fails else 0

    def workbench(
        selected: install_candidate._InstallationInput, _root: Path, _args: list[str], _uv: Path, **_kwargs: object,
    ) -> int:
        assert selected.wheel is wheel
        assert selected.configuration == documents["workbench"] and selected.resources == resources
        if selected.options.preflight_static:
            events.append("workbench-preflight")
        else:
            assert "instance-unlock" not in events
            events.append("workbench-finalize")
        return 0

    monkeypatch.setattr(install_candidate, "_run_business_process", business)
    monkeypatch.setattr(install_candidate, "_install_workbench", workbench)
    result = install_candidate.main(
        "workbench",
        tmp_path,
        [
            "--config",
            str(workbench_config),
            "--knowledge-config",
            str(knowledge_config),
            "--task-assets",
            str(task_assets),
            "--frontend-artifact",
            str(frontend),
        ],
    )
    assert result == int(knowledge_fails)
    assert selections == ["workbench"]
    assert events == [
        "instance-lock",
        "workbench-preflight",
        "knowledge-preflight",
        "accounts",
        "wheel",
        "knowledge-install",
        *([] if knowledge_fails else ["workbench-finalize"]),
        "instance-unlock",
    ]


@pytest.mark.parametrize("failed_role", (None, "workbench", "knowledge"))
@pytest.mark.usefixtures("candidate_install_host")
def test_fresh_combined_static_preflight_checks_both_inputs_in_one_temporary_environment(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    failed_role: str | None,
) -> None:
    """组合预检不提前要求固定 Python，两侧任一失败均传播且清理环境。"""
    _isolate_instance_observation(monkeypatch, tmp_path / "host")
    wheel = candidate_context(tmp_path / "candidate")
    host = tmp_path / "host/python"
    knowledge_root = tmp_path / "knowledge-instance"
    workbench_root = tmp_path / "workbench-instance"
    image_source_commit = wheel.source_commit
    image_manifest = tmp_path / "image-build-input-manifest.json"
    image_manifest.write_bytes(canonical({"source_commit": image_source_commit}))
    frontend = _write_frontend_candidate(tmp_path / "frontend", wheel.source_commit)
    workbench_config, knowledge_config = tmp_path / "workbench.json", tmp_path / "knowledge.json"
    workbench_config.write_bytes(
        canonical(
            {
                "repository_root": str(tmp_path),
                "knowledge_root": str(knowledge_root),
                "knowledge_run_ref": "run",
                "data_root": str(workbench_root),
            }
        )
    )
    knowledge_config.write_bytes(
        canonical(
            {
                "source_root": str(tmp_path),
                "isolated_root": str(knowledge_root),
                "run_ref": "run",
                "source_commit": wheel.source_commit,
                "project_build_manifest": str(image_manifest),
                "runtime_candidate_identity": {
                    "manifest_digest": wheel.manifest_digest,
                    "wheel_digest": digest(wheel.content),
                },
            }
        )
    )
    assets = tmp_path / "assets.json"
    assets.write_bytes(canonical({"project_build_context": str(wheel.context_root)}))
    calls: list[tuple[str, Path]] = []
    installs: list[object] = []
    monkeypatch.setattr(install_candidate, "_layout_value", lambda *_a: str(host))
    monkeypatch.setattr(install_candidate, "selected_candidate", lambda *_a, **_k: wheel)
    monkeypatch.setattr(install_candidate, "_require_root_input", lambda path: path.lstat())
    monkeypatch.setattr(install_candidate, "_verify_candidate_source", lambda *_a: None)
    monkeypatch.setattr(install_candidate, "_locked_uv", lambda *_a: tmp_path / "uv")
    monkeypatch.setattr(install_candidate, "_verified_dependency_inputs", lambda *_a: None)
    monkeypatch.setattr(install_candidate, "_create_environment", lambda _uv, _python, target: target.mkdir())
    monkeypatch.setattr(install_candidate, "install_selected_wheel", lambda selected, **_k: installs.append(selected))

    def business(role: str, _root: Path, args: list[str], **kwargs: object) -> int:
        python = kwargs["python"]
        assert isinstance(python, Path) and python.parent.parent.is_dir()
        assert kwargs["wheel"] is wheel and args.count("--preflight-static") == 1
        assert ("--admin-username" in args) is (role == "workbench")
        assert kwargs.get("preflight_inputs_only", False) is (role == "workbench")
        calls.append((role, python))
        return int(failed_role == role)

    def services_must_not_change(_wheel: object) -> None:
        pytest.fail("静态组合预检不能停止或激活服务")

    monkeypatch.setattr(install_candidate, "_run_business_process", business)
    monkeypatch.setattr(install_candidate, "_require_services_stopped", services_must_not_change)
    monkeypatch.setattr(install_candidate, "_withdraw_activation", services_must_not_change)
    assert not host.exists()
    result = install_candidate._install(
        "workbench",
        tmp_path,
        [
            "--config",
            str(workbench_config),
            "--knowledge-config",
            str(knowledge_config),
            "--task-assets",
            str(assets),
            "--frontend-artifact",
            str(frontend),
            "--preflight-static",
            "--admin-username",
            "安装管理员",
        ],
    )
    assert result == int(failed_role is not None) and installs == [wheel]
    assert [role for role, _python in calls] == ["workbench", *([] if failed_role == "workbench" else ["knowledge"])]
    assert len({python for _role, python in calls}) == 1 and not calls[0][1].parent.parent.parent.exists()
    assert not host.exists() and not knowledge_root.exists() and not workbench_root.exists()


@pytest.mark.parametrize("failed_phase", (None, "workbench", "knowledge", "accounts"))
def test_combined_account_creation_follows_both_preflights_with_bound_numeric_identity(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, failed_phase: str | None,
) -> None:
    """环境构建、装包和业务进程为替身；两侧预检共用候选，全部通过后才能按声明创建账户。"""
    wheel = candidate_context(tmp_path / "candidate")
    resources = _candidate_resources(tmp_path)
    argv = ["--config", str(tmp_path / "workbench.json")]
    selection = install_candidate._InstallationInput(
        parse_install_arguments("workbench", argv), {}, wheel, resources, knowledge_configuration={},
    )
    events: list[str] = []
    installed: list[Path] = []

    def install_wheel(selected: CandidateWheel, *, uv_path: Path, python_executable: Path) -> None:
        assert selected is wheel and uv_path == tmp_path / "uv" and python_executable.parent.parent.is_dir()
        installed.append(python_executable)

    def business(role: str, _root: Path, arguments: list[str], **options: Any) -> int:
        """观察声明和阶段顺序，不执行宿主账户或知识库安装。"""
        phase = "accounts" if options.get("prepare_accounts_only") else role
        events.append(phase)
        assert options["wheel"] is wheel and options["python"] == installed[0]
        assert ("--preflight-static" in arguments) is (phase != "accounts")
        if role == "knowledge":
            application = resources["application"]
            principal = hashlib.sha256(application["instance_id"].encode()).hexdigest()[:16]
            assert options["application_account_plan"] == {
                "name": f"lyraflock_{principal}_app",
                "uid": application["backend_uid"],
                "gid": application["backend_gid"],
            }
        return 73 if phase == failed_phase else 0

    monkeypatch.setattr(install_candidate, "_require_root_input", lambda path: path.lstat())
    monkeypatch.setattr(install_candidate, "_create_environment", lambda _uv, _python, target: target.mkdir())
    monkeypatch.setattr(install_candidate, "install_selected_wheel", install_wheel)
    monkeypatch.setattr(install_candidate, "_run_business_process", business)
    result = install_candidate._preflight_workbench_inputs(
        selection, tmp_path, argv, tmp_path / "uv",
        knowledge_arguments=["--config", str(tmp_path / "knowledge.json"),
                             "--task-assets", str(tmp_path / "assets.json")],
        prepare_accounts=True,
    )
    expected = ["workbench", "knowledge", "accounts"]
    if failed_phase is not None:
        expected = expected[:expected.index(failed_phase) + 1]
    assert events == expected and result == (0 if failed_phase is None else 73)
    assert len(installed) == 1 and not installed[0].parent.parent.parent.exists()


@pytest.mark.parametrize("role,static,accounts,plan", [
    ("workbench", True, True, None),
    ("knowledge", False, True, None),
    ("knowledge", False, False, {"name": "untrusted", "uid": 17001, "gid": 17001}),
    ("workbench", True, False, {"name": "untrusted", "uid": 17001, "gid": 17001}),
])
def test_installed_candidate_rejects_identity_plan_outside_readonly_knowledge_preflight(
    tmp_path: Path, role: str, static: bool, accounts: bool, plan: dict[str, object] | None,
) -> None:
    """错误内部阶段在读取安装配置前失败，数值计划不能代替实际知识安装账户。"""
    arguments = ["--config", str(tmp_path / "missing.json")]
    if role == "knowledge":
        arguments += ["--task-assets", str(tmp_path / "missing-assets.json")]
    if static:
        arguments += ["--preflight-static"]
    with pytest.raises(CandidateWheelError, match="candidate_installation_phase_invalid"):
        install_candidate.run_installed(
            role, tmp_path, arguments, manifest_digest="unused", wheel_digest="unused", configuration_digest="unused",
            prepare_accounts_only=accounts, application_account_plan=plan,
        )


@pytest.mark.usefixtures("candidate_install_host")
def test_public_installer_always_requires_frontend_artifact(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """工作台不可关闭。预先核验前端制品，即使旧配置声称服务已禁用也不能跳过。"""
    _isolate_instance_observation(monkeypatch, tmp_path / "runtime")
    wheel = candidate_context(tmp_path / "candidate")
    config = tmp_path / "workbench.json"
    assets = tmp_path / "task-assets.json"
    knowledge_root = tmp_path / "knowledge"
    knowledge_root.mkdir()
    run_ref = "01940000-0000-7000-8000-000000000001"
    image_source_commit = wheel.source_commit
    image_manifest = tmp_path / "image-build-input-manifest.json"
    image_manifest.write_bytes(canonical({"source_commit": image_source_commit}))
    knowledge_config = tmp_path / "knowledge.json"
    knowledge_config.write_bytes(
        canonical(
            {
                "source_root": str(tmp_path),
                "isolated_root": str(knowledge_root),
                "run_ref": run_ref,
                "source_commit": wheel.source_commit,
                "project_build_manifest": str(image_manifest),
                "runtime_candidate_identity": {
                    "manifest_digest": wheel.manifest_digest,
                    "wheel_digest": digest(wheel.content),
                },
            }
        )
    )
    assets.write_bytes(canonical({"project_build_context": str(wheel.context_root)}))
    monkeypatch.setattr(install_candidate, "selected_candidate", lambda *_args, **_kwargs: wheel)
    monkeypatch.setattr(install_candidate, "_require_root_input", lambda _path: None)
    monkeypatch.setattr(install_candidate, "_verify_candidate_source", lambda *_args: None)
    monkeypatch.setattr(install_candidate, "_locked_uv", lambda *_args: tmp_path / "uv")
    monkeypatch.setattr(install_candidate, "_verified_dependency_inputs", lambda *_args: None)
    monkeypatch.setattr(install_candidate, "_require_services_stopped", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(install_candidate, "_withdraw_activation", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(install_candidate, "_assemble", lambda *_args, **_kwargs: 0)

    for enabled in (True, False):
        config.write_bytes(
            canonical(
                {
                    "repository_root": str(tmp_path),
                    "workbench_enabled": enabled,
                    "knowledge_root": str(knowledge_root),
                    "knowledge_run_ref": run_ref,
                }
            )
        )
        arguments = ["--config", str(config), "--task-assets", str(assets), "--knowledge-config", str(knowledge_config)]
        with pytest.raises(CandidateWheelError, match="candidate_frontend_artifact_required"):
            install_candidate._install("workbench", tmp_path, arguments)
    config.write_bytes(canonical({
        "repository_root": str(tmp_path), "knowledge_root": str(knowledge_root), "knowledge_run_ref": run_ref,
    }))
    frontend = _write_frontend_candidate(tmp_path / "frontend", wheel.source_commit)
    arguments.extend(("--frontend-artifact", str(frontend)))
    assert install_candidate._install("workbench", tmp_path, arguments) == 0


def test_combined_install_binds_host_wheel_and_project_image_to_the_same_source(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """常规组合安装绑定同一源码提交，宿主 wheel 与镜像仍使用各自独立摘要。"""
    wheel = candidate_context(tmp_path / "host-candidate")
    image_source_commit = wheel.source_commit
    project_manifest = tmp_path / "image" / "build-input-manifest.json"
    project_manifest.parent.mkdir()
    project_manifest.write_text(json.dumps({"source_commit": image_source_commit}), encoding="utf-8")
    knowledge_config = tmp_path / "knowledge-installation.json"
    knowledge_config.write_text(
        json.dumps(
            {
                "source_root": str(tmp_path),
                "isolated_root": str(tmp_path / "knowledge"),
                "run_ref": "01940000-0000-7000-8000-000000000001",
                "source_commit": wheel.source_commit,
                "project_build_manifest": str(project_manifest),
                "runtime_candidate_identity": {
                    "manifest_digest": wheel.manifest_digest,
                    "wheel_digest": "sha256:" + hashlib.sha256(wheel.content).hexdigest(),
                },
            }
        ),
        encoding="utf-8",
    )
    workbench_config = tmp_path / "workbench-installation.json"
    workbench_config.write_text(
        json.dumps(
            {
                "repository_root": str(tmp_path),
                "knowledge_root": str(tmp_path / "knowledge"),
                "knowledge_run_ref": "01940000-0000-7000-8000-000000000001",
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setattr(install_candidate, "_require_root_input", lambda _path: None)

    # 两种制品分别形成摘要；同 SHA 来源是组合安装的共同身份，不要求摘要相同。
    install_candidate._require_combined_configuration(
        json.loads(workbench_config.read_text(encoding="utf-8")),
        knowledge_config,
        tmp_path,
        wheel,
    )
    project_manifest.write_text(json.dumps({"source_commit": "e" * 40}), encoding="utf-8")
    with pytest.raises(CandidateWheelError, match="candidate_combined_configuration_mismatch"):
        install_candidate._require_combined_configuration(
            json.loads(workbench_config.read_text(encoding="utf-8")),
            knowledge_config,
            tmp_path,
            wheel,
        )


def test_combined_install_rejects_different_host_and_project_image_commits(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """常规组合候选不能让宿主 wheel 与实际运行镜像来自不同提交。"""
    wheel = candidate_context(tmp_path / "host-candidate")
    image_source_commit = "d" * 40
    project_manifest = tmp_path / "image" / "build-input-manifest.json"
    project_manifest.parent.mkdir()
    project_manifest.write_text(json.dumps({"source_commit": image_source_commit}), encoding="utf-8")
    knowledge_config = tmp_path / "knowledge-installation.json"
    knowledge_config.write_text(
        json.dumps(
            {
                "source_root": str(tmp_path),
                "isolated_root": str(tmp_path / "knowledge"),
                "run_ref": "01940000-0000-7000-8000-000000000001",
                "source_commit": wheel.source_commit,
                "project_build_manifest": str(project_manifest),
                "runtime_candidate_identity": {
                    "manifest_digest": wheel.manifest_digest,
                    "wheel_digest": "sha256:" + hashlib.sha256(wheel.content).hexdigest(),
                },
            }
        ),
        encoding="utf-8",
    )
    workbench_config = tmp_path / "workbench-installation.json"
    workbench_config.write_text(
        json.dumps(
            {
                "repository_root": str(tmp_path),
                "knowledge_root": str(tmp_path / "knowledge"),
                "knowledge_run_ref": "01940000-0000-7000-8000-000000000001",
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setattr(install_candidate, "_require_root_input", lambda _path: None)

    with pytest.raises(CandidateWheelError, match="candidate_combined_configuration_mismatch"):
        install_candidate._require_combined_configuration(
            json.loads(workbench_config.read_text(encoding="utf-8")),
            knowledge_config,
            tmp_path,
            wheel,
        )


def _candidate_resources(root: Path) -> dict[str, Any]:
    """提供完整候选资源，用于验证宿主命令仅引用当前实例。"""
    from tests.unit.lyraflock_server.installation_support import installation_for

    installation = installation_for(root)
    return {
        **installation.knowledge_resources.to_json_object(),
        "application": installation.application_instance_resources.model_dump(mode="json"),
    }


@pytest.mark.parametrize("active", (False, True))
def test_application_only_checks_timer_without_service_pids(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, active: bool,
) -> None:
    """计时器没有 PID 字段，启用中的采样计时器仍会阻止安装。"""
    application = _candidate_resources(tmp_path)["application"]
    resources = {"instance_id": application["instance_id"], "application": application}
    sampler = f"lyraflock-{application['instance_id']}-postgres-capacity"
    services = []

    def systemctl(arguments: list[str], **_kwargs: object) -> subprocess.CompletedProcess[bytes]:
        if arguments[1] == "list-units":
            assert arguments[-2:] == [sampler + ".timer", sampler + ".service"]
            state = "active waiting" if active else "inactive dead"
            output = f"{sampler}.timer loaded {state}\n{sampler}.service loaded inactive dead\n"
        else:
            unit = arguments[2]
            assert unit.endswith(".service")
            services.append(unit)
            output = (
                f"Id={unit}\nLoadState=loaded\nActiveState=inactive\nSubState=dead\n"
                "MainPID=0\nControlPID=0\nControlGroup=\n"
            )
        return subprocess.CompletedProcess(arguments, 0, stdout=output.encode())

    monkeypatch.setattr(install_candidate, "_run_installation_command", systemctl)
    wheel = candidate_context(tmp_path)
    if active:
        with pytest.raises(CandidateWheelError, match="candidate_install_requires_stopped_tasks"):
            install_candidate._require_services_stopped(wheel, resources=resources)
    else:
        install_candidate._require_services_stopped(wheel, resources=resources)
        assert sampler + ".service" in services
