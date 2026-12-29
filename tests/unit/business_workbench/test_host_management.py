"""验证宿主资源归属、演示容量恢复及安全事件转发，不运行真实 Docker 或删除宿主资源。"""

import io
import json
import os
import subprocess
import sys
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast

import pytest

from agent_contracts.deployment.runtime_layout import (
    HOST_CONTROL_SECURE_PATH_V1,
    HOST_RUNUSER_EXECUTABLE_PATH,
    ISOLATED_KNOWLEDGE_RUN_LABEL,
    KNOWLEDGE_PERSISTENT_SERVICE_UNITS_V1,
    KNOWLEDGE_RUNTIME_SERVICE_UNIT_V1,
    KNOWLEDGE_SYSTEMD_TARGET_UNIT_V1,
)
from agent_contracts.knowledge.query_result import KnowledgeResultReason
from agent_contracts.observability.runtime_logs import RuntimeOverviewV1
from deploy.knowledge_base import KnowledgeInstallationError, installation_path
from deploy.workbench_host import manage_linux
from deploy.workbench_host.manage_linux import _owned_run
from knowledge_base.adapters.execution.runtime_log_forwarder import _forward
from knowledge_base.adapters.filesystem import canonical_evidence, query_verification
from knowledge_base.domain.execution.storage_capacity import StorageCapacityProfileV1, StorageCapacitySnapshotV1
from knowledge_base.domain.query.models import KnowledgeQueryFailure
from tests.unit.deployment._instance_test_support import WORKBENCH_RESOURCES
from tests.unit.lyraflock_server.installation_support import installation_for, installed_host_for

_REF = "01940000-0000-7000-8000-000000000001"


@pytest.fixture
def registered_host_record(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """宿主动作使用完整安装记录；各用例可替换所需的资源与状态。"""
    installation = installed_host_for(tmp_path)
    monkeypatch.setattr(manage_linux, "_installed", lambda: installation.model_dump(mode="json"))
    monkeypatch.setattr(
        manage_linux, "_application_resources", lambda _installed=None: installation.application_instance_resources
    )
    monkeypatch.setattr(manage_linux, "_installation", lambda _installed=None: installation)
    monkeypatch.setattr(manage_linux, "load_bound_installation", lambda _path: installation)
    monkeypatch.setattr(manage_linux, "persistent_knowledge_units",
                        lambda _: tuple(unit for _, unit in KNOWLEDGE_PERSISTENT_SERVICE_UNITS_V1))
    monkeypatch.setattr(manage_linux, "manage_channel", lambda *_args, **_kwargs: {})
    monkeypatch.setattr(manage_linux, "require_evaluation_runtime_ready", lambda _installed: None)
    if os.name == "nt":
        original_path = installation_path
        # Windows 仅把固定 POSIX 制品根投影到用例目录；其他路径仍经过原验证。
        monkeypatch.setattr(
            manage_linux,
            "_path",
            lambda value: tmp_path / "registered-runtime"
            if value == str(WORKBENCH_RESOURCES.runtime_root)
            else original_path(value),
        )


@pytest.fixture
def isolated_systemd_units(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """清理用例只扫描独立的单元目录，保留真实文件归属与删除断言。"""
    unit_root = tmp_path / "systemd-units"
    unit_root.mkdir()
    monkeypatch.setattr(manage_linux, "SYSTEMD_UNIT_ROOT_PATH", unit_root)


def _start_workbench_installation_fixture(tmp_path: Path) -> dict[str, Any]:
    """用完整候选安装记录驱动启停机械测试。"""
    return installation_for(tmp_path).model_dump(mode="json")


@pytest.mark.usefixtures("registered_host_record")
def test_evaluation_preparation_waits_for_existing_cycle(monkeypatch: pytest.MonkeyPatch) -> None:
    """暂停后续调度后仍有活动轮次时不能运行校准，也不能取消原任务。"""
    from deploy.workbench_host import evaluation_deployment

    installed = manage_linux._installed()
    timer = manage_linux._resources(installed).unit(manage_linux._EVALUATION_TIMER)
    monkeypatch.setattr(manage_linux, "_installed_timer_units", lambda: [timer])
    selection = {"space_ref": _REF, "knowledge_version_ref": _REF[:-1] + "2",
                 "dataset_ref": _REF[:-1] + "3", "definition_digest": "sha256:" + "a" * 64}
    monkeypatch.setattr(manage_linux, "read_trusted_root_regular_v1", lambda *_a, **_k: json.dumps(selection).encode())
    calls: list[tuple[str, ...]] = []

    def run(*arguments: str, **_kwargs: object) -> str:
        calls.append(arguments)
        return "ActiveState=active" if "show" in arguments else ""

    monkeypatch.setattr(manage_linux, "_run", run)
    monkeypatch.setattr(evaluation_deployment, "prepare_evaluation", lambda *_: pytest.fail("活动轮次期间不能校准"))
    with pytest.raises(ValueError, match="maintenance_evaluation_cycle_active"):
        manage_linux.manage_evaluation(installed, "prepare", selection_file=Path("selection.json"))
    assert calls[0] == ("/usr/bin/systemctl", "disable", "--now", timer)
    assert not any("stop" in call or "start" in call for call in calls)


@pytest.mark.usefixtures("registered_host_record")
def test_required_evaluation_blocks_public_start_before_service_mutation(monkeypatch: pytest.MonkeyPatch) -> None:
    """部署声明评测必需时，未校准必须在启动或停止任何服务前拒绝。"""
    installed = {**manage_linux._installed(), "evaluation_required": True}
    monkeypatch.setattr(manage_linux, "evaluation_calibration_ready", lambda _: False)
    calls: list[tuple[str, ...]] = []
    monkeypatch.setattr(manage_linux, "_run", lambda *args, **_kwargs: calls.append(args))
    with pytest.raises(ValueError, match="maintenance_evaluation_calibration_required"):
        manage_linux.start(installed)
    assert calls == []


@pytest.mark.usefixtures("registered_host_record")
@pytest.mark.parametrize(("ready", "first_cycle"), [(False, "accepted"), (True, "rejected"), (True, "accepted")])
def test_evaluation_enable_requires_calibration_and_first_scheduler_cycle(
    monkeypatch: pytest.MonkeyPatch, ready: bool, first_cycle: str,
) -> None:
    """只有当前校准与首次轮次受理均成功才启用调度，不用短等待误判长任务或宣称业务成功。"""
    installed = manage_linux._installed()
    timer = manage_linux._resources(installed).unit(manage_linux._EVALUATION_TIMER)
    calls: list[tuple[str, ...]] = []
    monkeypatch.setattr(manage_linux, "evaluation_calibration_ready", lambda _: ready)
    monkeypatch.setattr(manage_linux, "_installed_timer_units", lambda: [timer])

    def run(*args: str, **_kwargs: object) -> str:
        """记录真实调度顺序，仅提供所选首次执行结果。"""
        calls.append(args)
        if first_cycle == "rejected":
            raise ValueError("maintenance_evaluation_start_failed")
        return ""

    monkeypatch.setattr(manage_linux, "_run", run)
    if ready and first_cycle == "accepted":
        result = manage_linux.manage_evaluation(installed, "enable")
        assert result["scope"] == "scheduler" and result["first_cycle"] == "requested"
        assert calls[0][1:3] == ("start", "--no-block")
        assert calls[-1] == ("/usr/bin/systemctl", "enable", "--now", timer)
    else:
        with pytest.raises(ValueError, match="maintenance_evaluation_"):
            manage_linux.manage_evaluation(installed, "enable")
        assert not any("enable" in call for call in calls)


@pytest.mark.usefixtures("registered_host_record")
@pytest.mark.parametrize("action", ["enable", "start"])
def test_missing_evaluation_runtime_blocks_service_mutation(monkeypatch: pytest.MonkeyPatch, action: str) -> None:
    """校准完成不能掩盖暂存库未安装；必选启动和显式启用均在副作用前拒绝。"""
    installed = {**manage_linux._installed(), "evaluation_required": True}
    timer = manage_linux._resources(installed).unit(manage_linux._EVALUATION_TIMER)
    monkeypatch.setattr(manage_linux, "_installed_timer_units", lambda: [timer])
    monkeypatch.setattr(manage_linux, "evaluation_calibration_ready", lambda _: True)
    calls: list[tuple[str, ...]] = []
    monkeypatch.setattr(manage_linux, "_run", lambda *args, **_kwargs: calls.append(args))

    def unavailable(_installed: object) -> None:
        raise ValueError("maintenance_evaluation_runtime_unavailable")

    monkeypatch.setattr(manage_linux, "require_evaluation_runtime_ready", unavailable)
    with pytest.raises(ValueError, match="maintenance_evaluation_runtime_unavailable"):
        if action == "start":
            manage_linux.start(installed)
        else:
            manage_linux.manage_evaluation(installed, "enable")
    assert not calls


@pytest.mark.usefixtures("registered_host_record")
@pytest.mark.parametrize("blocked", [True, False])
def test_stop_drains_scheduled_work_before_entries(monkeypatch: pytest.MonkeyPatch, blocked: bool) -> None:
    """已领取的定时任务需要原服务身份，超时不可越过任务关闭入口。"""
    prefix = WORKBENCH_RESOURCES.managed_unit_prefix
    service, timer = prefix + "deletion.service", prefix + "deletion.timer"
    trace: list[str] = []

    def units(*args: str) -> list[str]:
        if args[0].startswith("--state="):
            assert args[1:] == (service,)
            trace.append("observe")
            return [service] if trace.count("observe") == 1 else []
        return [timer] if args[0].endswith(".timer") else [service]

    def command(*args: str, stage: str, **_kwargs: object) -> str:
        trace.append(stage)
        return ""

    monkeypatch.setattr(manage_linux, "_units", units)
    monkeypatch.setattr(manage_linux, "_run", command)
    clock = iter([0, 61 if blocked else 1])
    monkeypatch.setattr(manage_linux, "time", SimpleNamespace(monotonic=lambda: next(clock), sleep=lambda _: None))
    if blocked:
        with pytest.raises(RuntimeError, match="maintenance_scheduled_task_draining"):
            manage_linux._stop_workbench_and_task_writers()
        assert trace == ["stop_timers", "observe"]
    else:
        manage_linux._stop_workbench_and_task_writers()
        assert trace == ["stop_timers", "observe", "observe", "stop_entries", "stop_tasks"]


@pytest.mark.usefixtures("registered_host_record")
def test_stop_deactivates_target_after_tasks_before_persistent_services(monkeypatch: pytest.MonkeyPatch) -> None:
    """停父 tmpfs 前核验三份持久恢复挂载，再停目标与持久服务。"""
    calls: list[tuple[str, ...]] = []
    application = manage_linux._application_resources()
    sampler = application.capacity_service.name
    timer = application.capacity_timer.name
    monkeypatch.setattr(
        manage_linux, "_units", lambda *patterns: [unit for unit in (timer, sampler) if unit in patterns]
    )
    monkeypatch.setattr(
        manage_linux,
        "_installed",
        lambda: {
            "knowledge_root": "/isolated",
            "knowledge_run_ref": _REF,
            "knowledge_instance_resources": WORKBENCH_RESOURCES.to_json_object(),
        },
    )
    monkeypatch.setattr(subprocess, "run", lambda arguments, **_options: subprocess.CompletedProcess(arguments, 0))
    monkeypatch.setattr(
        manage_linux,
        "require_persistent_task_mounts_v1",
        lambda root: calls.append(("recovery-bindings", str(root))),
    )

    def run(*args: str, **_kwargs: object) -> str:
        calls.append(args)
        return "ActiveState=active\n" if args[1] == "show" else ""

    monkeypatch.setattr(manage_linux, "_run", run)

    manage_linux.stop()

    stopped = [arguments[2:] for arguments in calls if arguments[1] == "stop"]
    assert stopped.index((timer,)) < stopped.index((sampler,)) < stopped.index((KNOWLEDGE_RUNTIME_SERVICE_UNIT_V1,))
    assert calls.index(("recovery-bindings", str(Path("/isolated") / "runs" / _REF))) < calls.index(
        ("/usr/bin/systemctl", "stop", KNOWLEDGE_RUNTIME_SERVICE_UNIT_V1),
    )
    assert stopped.index((KNOWLEDGE_RUNTIME_SERVICE_UNIT_V1,)) < stopped.index((KNOWLEDGE_SYSTEMD_TARGET_UNIT_V1,))
    assert stopped.index((KNOWLEDGE_SYSTEMD_TARGET_UNIT_V1,)) < stopped.index(manage_linux._PERSISTENT)


@pytest.mark.usefixtures("registered_host_record")
def test_stop_keeps_runtime_mounted_when_recovery_binding_is_unverified(monkeypatch: pytest.MonkeyPatch) -> None:
    """旧 tmpfs 中有未知结果时，缺持久 bind 不得继续卸载父挂载。"""
    calls: list[tuple[str, ...]] = []
    monkeypatch.setattr(manage_linux, "_units", lambda *_patterns: [])
    monkeypatch.setattr(
        manage_linux,
        "_installed",
        lambda: {
            "knowledge_root": "/isolated",
            "knowledge_run_ref": _REF,
            "knowledge_instance_resources": WORKBENCH_RESOURCES.to_json_object(),
        },
    )
    monkeypatch.setattr(subprocess, "run", lambda arguments, **_options: subprocess.CompletedProcess(arguments, 0))

    def invalid_mount(_root: Path) -> None:
        raise RuntimeError("task_recovery_mount_invalid")

    monkeypatch.setattr(manage_linux, "require_persistent_task_mounts_v1", invalid_mount)

    def run(*args: str, **_kwargs: object) -> str:
        calls.append(args)
        return "ActiveState=active\n" if args[1] == "show" else ""

    monkeypatch.setattr(manage_linux, "_run", run)
    with pytest.raises(RuntimeError, match="task_recovery_mount_invalid"):
        manage_linux.stop()
    assert ("/usr/bin/systemctl", "stop", KNOWLEDGE_RUNTIME_SERVICE_UNIT_V1) not in calls
    assert ("/usr/bin/systemctl", "stop", KNOWLEDGE_SYSTEMD_TARGET_UNIT_V1) not in calls


@pytest.mark.usefixtures("registered_host_record")
def test_stop_checks_parent_mount_even_when_target_reports_inactive(monkeypatch: pytest.MonkeyPatch) -> None:
    """目标状态不代表父挂载事实；仍挂载时必须先核恢复来源。"""
    calls: list[tuple[str, ...]] = []
    monkeypatch.setattr(manage_linux, "_units", lambda *_patterns: [])
    monkeypatch.setattr(
        manage_linux,
        "_installed",
        lambda: {
            "knowledge_root": "/isolated",
            "knowledge_run_ref": _REF,
            "knowledge_instance_resources": WORKBENCH_RESOURCES.to_json_object(),
        },
    )
    monkeypatch.setattr(subprocess, "run", lambda arguments, **_options: subprocess.CompletedProcess(arguments, 0))

    def run(*arguments: str, **_options: object) -> str:
        calls.append(arguments)
        return "ActiveState=inactive\n" if arguments[1] == "show" else ""

    monkeypatch.setattr(manage_linux, "_run", run)

    def invalid_mount(_root: Path) -> None:
        raise RuntimeError("task_recovery_mount_invalid")

    monkeypatch.setattr(manage_linux, "require_persistent_task_mounts_v1", invalid_mount)
    with pytest.raises(RuntimeError, match="task_recovery_mount_invalid"):
        manage_linux.stop()
    assert ("/usr/bin/systemctl", "stop", KNOWLEDGE_RUNTIME_SERVICE_UNIT_V1) not in calls


@pytest.mark.usefixtures("registered_host_record")
def test_stop_refuses_active_target_without_runtime_mount(monkeypatch: pytest.MonkeyPatch) -> None:
    """运行目标仍活动但父 tmpfs 已缺失时，不能声称安全完成停服。"""
    calls: list[tuple[str, ...]] = []
    monkeypatch.setattr(manage_linux, "_units", lambda *_patterns: [])
    monkeypatch.setattr(
        manage_linux,
        "_installed",
        lambda: {
            "knowledge_root": "/isolated",
            "knowledge_run_ref": _REF,
            "knowledge_instance_resources": WORKBENCH_RESOURCES.to_json_object(),
        },
    )
    monkeypatch.setattr(subprocess, "run", lambda arguments, **_options: subprocess.CompletedProcess(arguments, 32))

    def run(*arguments: str, **_options: object) -> str:
        calls.append(arguments)
        return "ActiveState=active\n" if arguments[1] == "show" else ""

    monkeypatch.setattr(manage_linux, "_run", run)
    with pytest.raises(RuntimeError, match="maintenance_runtime_mount_missing"):
        manage_linux.stop()
    assert ("/usr/bin/systemctl", "stop", KNOWLEDGE_RUNTIME_SERVICE_UNIT_V1) not in calls


def _observe_failed_mountpoint(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, target_state: str
) -> list[tuple[str, ...]]:
    """模拟 mountpoint 查询失败，保留具名的 systemctl 回执和后续命令记录。"""
    calls: list[tuple[str, ...]] = []
    monkeypatch.setattr(manage_linux, "_units", lambda *_patterns: [])
    monkeypatch.setattr(
        manage_linux,
        "_installed",
        lambda: {
            "knowledge_root": str(tmp_path),
            "knowledge_run_ref": _REF,
            "knowledge_instance_resources": WORKBENCH_RESOURCES.to_json_object(),
        },
    )
    monkeypatch.setattr(subprocess, "run", lambda arguments, **_options: subprocess.CompletedProcess(arguments, 1))

    def run(*arguments: str, **_options: object) -> str:
        calls.append(arguments)
        if arguments[1] == "show":
            assert arguments[2:] == (WORKBENCH_RESOURCES.target_unit, "--property=ActiveState")
            return f"ActiveState={target_state}\n"
        return ""

    monkeypatch.setattr(manage_linux, "_run", run)
    return calls


@pytest.mark.usefixtures("registered_host_record")
@pytest.mark.parametrize("target_state", ["inactive", "failed", "active"])
@pytest.mark.parametrize("runtime_exists", [False, True])
def test_stop_distinguishes_retired_runtime_from_mountpoint_failure(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    target_state: str,
    runtime_exists: bool,
) -> None:
    """mountpoint 的错误码不能证明未挂载；仅精确缺失且目标已停才接受运行目录已退役。"""
    (tmp_path / "runs").mkdir()
    runtime_mount = tmp_path / "runs" / _REF / "runtime/lyraflock-kb"
    if runtime_exists:
        runtime_mount.mkdir(parents=True)
    calls = _observe_failed_mountpoint(tmp_path, monkeypatch, target_state)
    if runtime_exists or target_state == "active":
        reason = (
            "maintenance_runtime_mount_state_unavailable" if runtime_exists else "maintenance_runtime_mount_missing"
        )
        with pytest.raises(RuntimeError, match=reason):
            manage_linux.stop()
        assert ("/usr/bin/systemctl", "stop", KNOWLEDGE_RUNTIME_SERVICE_UNIT_V1) not in calls
    else:
        manage_linux.stop()
        assert ("/usr/bin/systemctl", "stop", KNOWLEDGE_RUNTIME_SERVICE_UNIT_V1) in calls


@pytest.mark.usefixtures("registered_host_record")
@pytest.mark.parametrize("redirect_run", [False, True])
def test_stop_rejects_dangling_runtime_links(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    redirect_run: bool,
) -> None:
    """叶或祖先悬空链接不能冒充已退役运行目录。"""
    runs = tmp_path / "runs"
    runs.mkdir()
    run_root = runs / _REF
    link = run_root if redirect_run else run_root / "runtime/lyraflock-kb"
    link.parent.mkdir(parents=True, exist_ok=True)
    retired = tmp_path / "retired"
    retired.mkdir()
    if os.name == "nt":
        import _winapi

        create_junction = getattr(_winapi, "CreateJunction", None)
        assert callable(create_junction)
        create_junction(str(retired), str(link))
    else:
        link.symlink_to(retired, target_is_directory=True)
    retired.rmdir()
    assert not link.exists()
    _observe_failed_mountpoint(tmp_path, monkeypatch, "inactive")
    with pytest.raises(RuntimeError, match="maintenance_runtime_mount_state_unavailable"):
        manage_linux.stop()


@pytest.mark.usefixtures("isolated_systemd_units")
@pytest.mark.parametrize("foreign_endpoint", [False, True])
def test_cleanup_removes_owned_empty_network_and_protects_attached_foreign_resources(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    foreign_endpoint: bool,
) -> None:
    """旧网络不能阻断新实例，也不能因项目标签删除仍被其他容器使用的网络。"""
    old = _REF[:-1] + "2"
    retired = tmp_path / "runs" / old
    retired.mkdir(parents=True)
    monkeypatch.setattr(manage_linux, "_containers", lambda: [])
    monkeypatch.setattr(manage_linux, "read_trusted_root_regular_v1", lambda *_a, **_k: b"{}")
    calls: list[tuple[str, ...]] = []

    def run(*arguments: str, **_kwargs: object) -> str:
        """固定宿主响应替身；只允许清理目标网络，文件清理仅作用于本测试临时目录。"""
        calls.append(arguments)
        if arguments[1:3] == ("network", "ls"):
            return "a" * 64
        if arguments[1:3] == ("network", "inspect"):
            return json.dumps(
                [
                    {
                        "Id": "a" * 64,
                        "Labels": {ISOLATED_KNOWLEDGE_RUN_LABEL: old},
                        "Containers": {"foreign": {}} if foreign_endpoint else {},
                    }
                ]
            )
        if arguments[0].endswith("findmnt"):
            return '{"filesystems":[]}'
        return ""

    monkeypatch.setattr(manage_linux, "_run", run)
    installed = {
        "knowledge_root": str(tmp_path),
        "knowledge_run_ref": _REF,
        "knowledge_instance_resources": WORKBENCH_RESOURCES.to_json_object(),
        "repository_root": str(tmp_path / "source"),
        "data_root": str(tmp_path / "workbench"),
    }
    if foreign_endpoint:
        with pytest.raises(ValueError, match="network_has_foreign_references"):
            manage_linux.cleanup(installed, apply=True)
        assert retired.exists()
    else:
        result = manage_linux.cleanup(installed, apply=True)
        assert result["applied"] and not retired.exists()
        assert ("/usr/bin/docker", "network", "rm", "a" * 64) in calls


def test_cleanup_keeps_networks_from_other_knowledge_roots(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """合法 run 标签只证明实例身份；清理范围必须来自当前知识根内的退休实例。"""
    old, foreign = _REF[:-1] + "2", _REF[:-1] + "3"
    (tmp_path / "runs" / old).mkdir(parents=True)
    (tmp_path / "runs" / _REF).mkdir()
    monkeypatch.setattr(manage_linux, "_containers", lambda: [])
    monkeypatch.setattr(manage_linux, "read_trusted_root_regular_v1", lambda *_a, **_k: b"{}")
    networks = [
        {"Id": "a" * 64, "Labels": {ISOLATED_KNOWLEDGE_RUN_LABEL: old}, "Containers": {}},
        {"Id": "b" * 64, "Labels": {ISOLATED_KNOWLEDGE_RUN_LABEL: _REF}, "Containers": {}},
        {"Id": "c" * 64, "Labels": {ISOLATED_KNOWLEDGE_RUN_LABEL: foreign}, "Containers": {}},
        {"Id": "d" * 64, "Labels": {ISOLATED_KNOWLEDGE_RUN_LABEL: foreign}, "Containers": {"foreign": {}}},
    ]

    def inventory(*arguments: str, **_kwargs: object) -> str:
        if arguments[1:3] == ("network", "ls"):
            return "\n".join(str(item["Id"]) for item in networks)
        if arguments[1:3] == ("network", "inspect"):
            return json.dumps(networks)
        pytest.fail("只读清理预览不得停止或删除资源")

    monkeypatch.setattr(manage_linux, "_run", inventory)
    installed = {
        "knowledge_root": str(tmp_path),
        "knowledge_run_ref": _REF,
        "knowledge_instance_resources": WORKBENCH_RESOURCES.to_json_object(),
        "repository_root": str(tmp_path / "source"),
        "data_root": str(tmp_path / "workbench"),
    }
    result = manage_linux.cleanup(installed, apply=False)
    assert result["networks"] == ["a" * 64]


@pytest.mark.usefixtures("isolated_systemd_units")
def test_cleanup_keeps_current_run_and_service_units(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    symlink_path: Callable[[Path, Path], None],
) -> None:
    """清理保留当前目录和服务；受保护根的重定向不能绕过资产排除。"""
    root = tmp_path / "knowledge"
    current = root / "runs" / _REF
    current.mkdir(parents=True)
    retired = root / "runs" / (_REF[:-1] + "2")
    retired.mkdir()
    unit_root = tmp_path / "systemd-units"
    resources = WORKBENCH_RESOURCES
    current_units = (
        unit_root / resources.target_unit,
        unit_root / resources.unit(manage_linux._PERSISTENT[0]),
        unit_root / (resources.managed_unit_prefix + "build@.service"),
        unit_root / (resources.managed_unit_prefix + "evaluation.timer"),
    )
    for path in current_units:
        path.write_text("# LyraFlock internal workbench managed\n[Unit]\n", encoding="utf-8")
    foreign = unit_root / "another.service"
    foreign.write_text("unrelated\n", encoding="utf-8")
    monkeypatch.setattr(manage_linux, "_containers", lambda: [])
    monkeypatch.setattr(manage_linux, "read_trusted_root_regular_v1", lambda *_a, **_k: b"{}")
    calls: list[tuple[str, ...]] = []

    def command(*arguments: str, **_kwargs: object) -> str:
        calls.append(arguments)
        if arguments[0].endswith("findmnt"):
            return '{"filesystems":[]}'
        return ""

    monkeypatch.setattr(manage_linux, "_run", command)
    installed = {
        "knowledge_root": str(root),
        "knowledge_run_ref": _REF,
        "knowledge_instance_resources": resources.to_json_object(),
        "repository_root": str(tmp_path / "source"),
        "data_root": str(tmp_path / "workbench"),
    }
    result = manage_linux.cleanup(installed, apply=True)
    assert result["applied"] and not retired.exists() and current.is_dir()
    assert all(path.is_file() for path in current_units)
    assert foreign.read_text(encoding="utf-8") == "unrelated\n"
    assert not any(call[1] in {"stop", "disable", "reset-failed", "rm"} for call in calls)

    protected_asset = tmp_path / "protected-asset"
    protected_asset.mkdir()
    alias = tmp_path / "protected-root"
    symlink_path(alias, protected_asset)
    completed_calls = list(calls)
    for name in ("repository_root", "data_root"):
        with monkeypatch.context() as configuration:
            configuration.setitem(installed, name, str(alias))
            with pytest.raises(KnowledgeInstallationError, match="installation_path_invalid"):
                manage_linux.cleanup(installed, apply=False, assets=[protected_asset])
        assert calls == completed_calls and protected_asset.is_dir()


def test_cleanup_ownership_requires_matching_mount_and_project_identity(tmp_path: Path) -> None:
    """仅有名称/标签或挂载跨实例均不能删除；真实旧任务必须同时满足归属。"""

    def container(labels: dict[str, str], *roots: str) -> dict[str, object]:
        return {
            "Config": {"Labels": labels},
            "Mounts": [{"Source": str(tmp_path / "runs" / ref / "data")} for ref in roots],
        }

    assert _owned_run(container({ISOLATED_KNOWLEDGE_RUN_LABEL: _REF}), tmp_path) is None
    assert _owned_run(container({}, _REF), tmp_path) is None
    assert _owned_run(container({"task_code": "kb-deletion-once"}, _REF), tmp_path) == _REF
    assert _owned_run(container({ISOLATED_KNOWLEDGE_RUN_LABEL: _REF}, _REF), tmp_path) == _REF
    assert _owned_run(container({"task_code": "kb-deletion-once"}, _REF, _REF[:-1] + "2"), tmp_path) is None


def test_development_emergency_query_recovers_on_next_actual_observation(monkeypatch: pytest.MonkeyPatch) -> None:
    """低容量不会关闭空间；下一次相同调用在容量恢复后可重新通过。"""
    monkeypatch.setattr(
        query_verification, "read_installed_capacity_profile_v1", lambda: StorageCapacityProfileV1.DEVELOPMENT_WORKBENCH
    )

    @contextmanager
    def opened(*_args: object, **_kwargs: object) -> Iterator[tuple[int, str]]:
        yield 42, "capacity-observation"

    monkeypatch.setattr(canonical_evidence, "_open_parent", opened)
    snapshots = iter(
        [
            StorageCapacitySnapshotV1(30 * 2**30 - 1, 4_000_000, StorageCapacityProfileV1.DEVELOPMENT_WORKBENCH),
            StorageCapacitySnapshotV1(30 * 2**30, 4_000_000, StorageCapacityProfileV1.DEVELOPMENT_WORKBENCH),
        ]
    )
    monkeypatch.setattr(query_verification, "observe_directory_capacity_v1", lambda *_a, **_kw: next(snapshots))
    with pytest.raises(KnowledgeQueryFailure) as failed:
        query_verification.RootRecordedQueryVerificationV1._require_development_capacity()
    assert failed.value.reason is KnowledgeResultReason.RESOURCE_SATURATED
    query_verification.RootRecordedQueryVerificationV1._require_development_capacity()


@pytest.mark.parametrize(
    ("running", "exit_code", "warn"),
    [
        (False, 0, False),
        (False, 2, True),
        (True, -9, False),
        (True, 2, True),
        (True, 0, False),
    ],
)
def test_runtime_log_forwarder_checks_natural_exit_and_termination_race(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    running: bool,
    exit_code: int,
    warn: bool,
) -> None:
    """空流的非零自然退出仍告警；主动 kill 与自然失败竞争不能抹掉实际退出码。"""
    from knowledge_base.adapters.execution import runtime_log_forwarder as forwarder

    killed: list[bool] = []

    class Process:
        """只模拟 Popen 的退出观察与原有排空流，不改变业务监督结果。"""

        stdout = io.BytesIO()

        def poll(self) -> int | None:
            return None if running else exit_code

        def kill(self) -> None:
            killed.append(True)

        def wait(self, *, timeout: int) -> int:
            return exit_code

    monkeypatch.setattr(subprocess, "Popen", lambda *_args, **_kwargs: Process())
    with forwarder.forward_task_logs_v1(Path("/usr/bin/docker"), "a" * 64, "0193d344-9a10-7000-8000-000000000001"):
        pass
    assert bool(killed) == running
    assert ("log_forward_unavailable" in capsys.readouterr().err) == warn


def test_runtime_log_forwarder_drains_tail_and_cleanup_failure_keeps_business_exception(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """退出前排空安全尾行，日志流关闭异常不替换调用方原有失败。"""
    from knowledge_base.adapters.execution import runtime_log_forwarder as forwarder

    ref = "0193d344-9a10-7000-8000-000000000001"
    phase = {"diagnostic": "runtime_phase", "phase": "service", "state": "completed", "operation_ref": ref}

    class Stream(io.BytesIO):
        """模拟尾部事件可读但资源关闭返回错误。"""

        def close(self) -> None:
            super().close()
            raise OSError("close failed")

    process = SimpleNamespace(
        stdout=Stream((json.dumps(phase) + "\n").encode()), poll=lambda: 0, wait=lambda **_kwargs: 0
    )
    monkeypatch.setattr(subprocess, "Popen", lambda *_args, **_kwargs: process)
    original = RuntimeError("business failure")
    with pytest.raises(RuntimeError) as caught, forwarder.forward_task_logs_v1(Path("/usr/bin/docker"), "a" * 64, ref):
        raise original
    assert caught.value is original
    output = capsys.readouterr().err
    assert '"state":"completed"' in output and "log_forward_unavailable" in output


def test_container_forwarding_hides_raw_text_and_cross_operation_records(capsys: pytest.CaptureFixture[str]) -> None:
    """未知原文只报告格式分类，不把正文复制到 namespace，其他操作引用不能混入。"""
    phase = {
        "diagnostic": "runtime_phase",
        "phase": "parse",
        "state": "completed",
        "duration_ms": 52,
        "operation_ref": _REF,
    }
    records = [phase, {**phase, "operation_ref": _REF[:-1] + "2"}, {"prompt": "private material password"}]
    malformed = (
        "[" * 16384 + "0" + "]" * 16384 + "\n"
        '{"schema_version":1,"state":"failed","failure_code":"private","failure_code":"worker_failed"}\n'
    )
    # 故障注入替身：只替换子进程 stdout，验证流式元数据筛选，不创建真实 Docker 进程。
    process = cast(
        subprocess.Popen[bytes],
        SimpleNamespace(stdout=io.BytesIO((malformed + "\n".join(json.dumps(item) for item in records)).encode())),
    )
    _forward(process, _REF)
    messages = [json.loads(line) for line in capsys.readouterr().err.splitlines()]
    assert messages[0] == phase and len(messages) == 2
    assert messages[1]["reason"] == "log_format_unregistered"
    assert "private" not in repr(messages)


def test_container_forwarding_preserves_fixed_worker_failure_receipt(
    capsys: pytest.CaptureFixture[str],
) -> None:
    """受控失败码必须抵达运行诊断；未知载荷仍不出容器缓冲。"""
    receipt = {"schema_version": 1, "state": "failed", "failure_code": "worker_execution_failed"}
    # 故障注入替身：仅模拟受控进程的标准输出，避免启动真实子进程。
    process = cast(
        subprocess.Popen[bytes],
        SimpleNamespace(
            stdout=io.BytesIO(
                (json.dumps(receipt) + "\n").encode(),
            )
        ),
    )
    _forward(process, _REF)
    assert [json.loads(line) for line in capsys.readouterr().err.splitlines()] == [receipt]


def test_management_cli_scopes_arguments_to_their_action() -> None:
    """宿主维护与诊断各自只接受自身参数，未登记动作直接拒绝。"""

    parser = manage_linux._build_parser()
    query = manage_linux._diagnostic_query(
        parser.parse_args(
            [
                "logs",
                "--source",
                "task",
                "--direction",
                "newer",
                "--limit",
                "17",
            ]
        )
    )
    assert query.source == "task" and query.direction == "newer" and query.limit == 17
    assert parser.parse_args(["start", "--backend-only"]).backend_only is True
    assert parser.parse_args(["start"]).backend_only is False
    for action in ("list", "validate"):
        selected = parser.parse_args(["plugins", action, "--plugin", "ocr"])
        assert selected.plugin_action == action and selected.plugin_id == "ocr"
    from deploy.cli_commands import build_parser as build_deployment_parser

    deployment_parser = build_deployment_parser()
    for arguments in (
        ("register", "research", "--operation-id", "register_one", "--expected-revision", "0",
         "--deployment-file", "plugins.json", "--preview"),
        ("resume", "register_one", "--preview"),
    ):
        selected = parser.parse_args(["plugins", *arguments])
        assert selected.plugin_action == arguments[0] and selected.preview is True
        canonical = [f"plugins-{arguments[0]}", *arguments[1:]]
        assert deployment_parser.parse_args(canonical).command_spec.name == canonical[0]
        with pytest.raises(SystemExit):
            deployment_parser.parse_args([*canonical, "--runtime-root", "another-instance"])
        for option in ("--runtime-root", "--deployment-root", "--profile"):
            with pytest.raises(SystemExit):
                parser.parse_args(["plugins", *arguments, option, "another-instance"])
    for family, action in (("plugins", "list"), ("model", "show")):
        with pytest.raises(SystemExit):
            parser.parse_args([family, action, "--runtime-root", "another-instance"])
    for action in ("stop", "restart", "status"):
        with pytest.raises(SystemExit):
            parser.parse_args([action, "--backend-only"])
    with pytest.raises(SystemExit):
        parser.parse_args(["stop", "--limit", "1"])
    with pytest.raises(SystemExit):
        parser.parse_args(["logs", "--apply"])
    with pytest.raises(SystemExit):
        parser.parse_args(["rebuild-workbench-data", "--apply"])
    with pytest.raises(SystemExit):
        parser.parse_args(
            [
                "rebuild-workbench-data",
                "--knowledge-config",
                "knowledge.json",
                "--task-assets",
                "assets.json",
                "--workbench-config",
                "workbench.json",
                "--password-file",
                "private.json",
                "--admin-username",
                "admin",
            ]
        )
    with pytest.raises(SystemExit):
        parser.parse_args(
            [
                "reset-demo",
                "--apply",
                "--knowledge-config",
                "old.json",
                "--task-assets",
                "assets.json",
                "--password-file",
                "password.json",
            ]
        )


@pytest.mark.usefixtures("registered_host_record")
@pytest.mark.parametrize("owned_timers", [False, True])
def test_installed_timer_inventory_filters_instance_and_accepts_empty_result(
    monkeypatch: pytest.MonkeyPatch,
    owned_timers: bool,
) -> None:
    """系统清单包含其他实例；当前实例已退役时返回空，不执行会以 1 退出的模式查询。"""
    timer = WORKBENCH_RESOURCES.managed_unit_prefix + "deletion.timer"

    def run(*args: str, **_kwargs: object) -> str:
        assert args == ("/usr/bin/systemctl", "list-unit-files", "--no-legend", "--type=timer")
        return "foreign.timer enabled enabled\n" + (timer + " disabled disabled\n" if owned_timers else "")

    monkeypatch.setattr(manage_linux, "_run", run)
    assert manage_linux._installed_timer_units() == ([timer] if owned_timers else [])


@pytest.mark.parametrize("status", [False, True, None, "wrong-mount", "wrong-label"])
def test_failed_rebuild_checks_only_current_run_container_identity_and_state(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    status: bool | str | None,
) -> None:
    """只读检索当前 run，不检查生产容器；运行、未知及标签挂载不符均保持隔离。"""
    identity = "a" * 64
    calls: list[tuple[str, ...]] = []
    labels = {ISOLATED_KNOWLEDGE_RUN_LABEL: _REF}
    container = {
        "Id": identity,
        "Config": {"Labels": labels},
        "Mounts": [{"Source": str(tmp_path / "runs" / _REF / "data")}],
        "State": {"Running": status if isinstance(status, bool) else None},
    }
    if status == "wrong-mount":
        container["Mounts"] = [{"Source": str(tmp_path / "runs" / "foreign" / "data")}]
    if status == "wrong-label":
        labels[ISOLATED_KNOWLEDGE_RUN_LABEL] = _REF[:-1] + "2"

    def run(*arguments: str, **_kwargs: object) -> str:
        calls.append(arguments)
        if arguments[1] == "ps":
            assert arguments[:-1] == ("/usr/bin/docker", "ps", "--all", "--quiet", "--no-trunc", "--filter")
            assert arguments[-1] in {
                f"label={ISOLATED_KNOWLEDGE_RUN_LABEL}={_REF}",
                "label=com.lyraflock-kb.resource-owner=kbctl-launcher-v1",
            }
            return identity + "\n" if arguments[-1].startswith(f"label={ISOLATED_KNOWLEDGE_RUN_LABEL}") else ""
        assert arguments == ("/usr/bin/docker", "inspect", identity)
        return json.dumps([container])

    monkeypatch.setattr(manage_linux, "_run", run)
    if status is False:
        manage_linux._require_rebuild_containers_stopped(tmp_path, _REF)
    else:
        with pytest.raises(ValueError, match="maintenance_rebuild_container_(inventory_invalid|running_or_unknown)"):
            manage_linux._require_rebuild_containers_stopped(tmp_path, _REF)
    assert len(calls) == 3


@pytest.mark.parametrize("current_running", [False, True])
def test_failed_rebuild_detects_direct_task_without_run_label_and_ignores_other_run(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    current_running: bool,
) -> None:
    """直启作业只有 owner 标签和当前 run 挂载；其它 run 的运行容器不构成本次停服结论。"""
    current_id, foreign_id = "a" * 64, "b" * 64
    other_run = _REF[:-1] + "2"
    calls: list[tuple[str, ...]] = []

    def task(identity: str, mounted_run: str, *, running: bool) -> dict[str, object]:
        return {
            "Id": identity,
            "Config": {"Labels": {"com.lyraflock-kb.resource-owner": "kbctl-launcher-v1"}},
            "Mounts": [{"Source": str(tmp_path / "runs" / mounted_run / "data")}],
            "State": {"Running": running},
        }

    def run(*arguments: str, **_kwargs: object) -> str:
        calls.append(arguments)
        if arguments[1] == "ps":
            return (
                ""
                if arguments[-1] == f"label={ISOLATED_KNOWLEDGE_RUN_LABEL}={_REF}"
                else (current_id + "\n" + foreign_id + "\n")
            )
        assert arguments == ("/usr/bin/docker", "inspect", current_id, foreign_id)
        return json.dumps([task(current_id, _REF, running=current_running), task(foreign_id, other_run, running=True)])

    monkeypatch.setattr(manage_linux, "_run", run)
    if current_running:
        with pytest.raises(ValueError, match="maintenance_rebuild_container_running_or_unknown"):
            manage_linux._require_rebuild_containers_stopped(tmp_path, _REF)
    else:
        manage_linux._require_rebuild_containers_stopped(tmp_path, _REF)
    assert calls[:2] == [
        (
            "/usr/bin/docker",
            "ps",
            "--all",
            "--quiet",
            "--no-trunc",
            "--filter",
            f"label={ISOLATED_KNOWLEDGE_RUN_LABEL}={_REF}",
        ),
        (
            "/usr/bin/docker",
            "ps",
            "--all",
            "--quiet",
            "--no-trunc",
            "--filter",
            "label=com.lyraflock-kb.resource-owner=kbctl-launcher-v1",
        ),
    ]
    assert len(calls) == 3


@pytest.mark.usefixtures("registered_host_record")
@pytest.mark.skipif(sys.platform != "linux", reason="凭据独占创建、目录同步和 POSIX 权限须在 Linux 验证")
@pytest.mark.parametrize(
    "failure", [
        None, "target_exists", "directory_sync",
        pytest.param("matching_retry", marks=pytest.mark.requires_root),
        pytest.param("matching_retry_sync_failure", marks=pytest.mark.requires_root),
    ]
)
def test_private_credentials_delivery_is_exclusive_and_keeps_source_until_synced(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    failure: str | None,
) -> None:
    """实际文件描述符覆盖独占发布与落盘失败，并验证待交付文件的所有者。"""

    pending = tmp_path / "pending.json"
    pending.write_bytes(b'{"username":"admin","password":"synthetic-password"}')
    pending.chmod(0o600)
    target_directory = tmp_path / "delivery"
    target_directory.mkdir(mode=0o700)
    target = target_directory / "credentials.json"

    @contextmanager
    def opened(path: Path) -> Iterator[tuple[SimpleNamespace, str]]:
        descriptor = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            yield SimpleNamespace(descriptor=descriptor), path.name
        finally:
            os.close(descriptor)

    monkeypatch.setattr(manage_linux, "open_trusted_root_parent_v1", opened)
    monkeypatch.setattr(manage_linux, "verify_trusted_root_directory_v1", lambda _parent: None)
    # 交付行为使用当前真实所有者；文件身份校验仍由产品代码执行。
    monkeypatch.setattr(manage_linux, "_application_resources", lambda: SimpleNamespace(backend_uid=os.geteuid()))
    identity = manage_linux._private_password_parent_identity(target)
    resources = manage_linux._application_resources()
    monkeypatch.setattr(
        manage_linux, "_application_resources", lambda: SimpleNamespace(backend_uid=resources.backend_uid + 1)
    )
    with pytest.raises(ValueError, match="maintenance_pending_password_identity_invalid"):
        manage_linux._deliver_workbench_credentials(pending, target, directory_identity=identity)
    monkeypatch.setattr(manage_linux, "_application_resources", lambda: resources)
    original = pending.read_bytes()
    if failure == "target_exists":
        target.write_bytes(b"already-delivered")
    elif failure in {"matching_retry", "matching_retry_sync_failure"}:
        if os.geteuid() != 0:
            pytest.skip("外部已交付文件必须由实际 root 持有")
        target.write_bytes(original)
        target.chmod(0o600)
        import stat

        target_identity = (target.stat().st_dev, target.stat().st_ino)
        real_fsync = os.fsync
        synced_target: list[tuple[int, int]] = []

        def fsync(descriptor: int) -> None:
            info = os.fstat(descriptor)
            identity = (info.st_dev, info.st_ino)
            if stat.S_ISREG(info.st_mode) and identity == target_identity:
                synced_target.append(identity)
                if failure == "matching_retry_sync_failure":
                    raise OSError("injected target fsync failure")
            real_fsync(descriptor)

        monkeypatch.setattr(os, "fsync", fsync)
    elif failure == "directory_sync":
        import stat

        real_fsync = os.fsync

        def fsync(descriptor: int) -> None:
            if stat.S_ISDIR(os.fstat(descriptor).st_mode):
                raise OSError("injected directory fsync failure")
            real_fsync(descriptor)

        monkeypatch.setattr(os, "fsync", fsync)
    if failure in {"target_exists", "directory_sync", "matching_retry_sync_failure"}:
        with pytest.raises(OSError):
            manage_linux._deliver_workbench_credentials(
                pending,
                target,
                directory_identity=identity,
                allow_existing_matching=failure == "matching_retry_sync_failure",
            )
        assert pending.read_bytes() == original
        assert target.read_bytes() == (b"already-delivered" if failure == "target_exists" else original)
    else:
        manage_linux._deliver_workbench_credentials(
            pending,
            target,
            directory_identity=identity,
            allow_existing_matching=failure == "matching_retry",
        )
        assert not pending.exists() and target.read_bytes() == original
        assert target.stat().st_mode & 0o777 == 0o600
    if failure in {"matching_retry", "matching_retry_sync_failure"}:
        assert synced_target == [target_identity]
    target_directory.chmod(0o755)
    with pytest.raises(ValueError, match="maintenance_private_password_directory_invalid"):
        manage_linux._private_password_parent_identity(target)


@pytest.mark.usefixtures("registered_host_record")
@pytest.mark.parametrize("calibrated", [False, True])
@pytest.mark.parametrize("runtime_ready", [False, True])
def test_start_only_enables_evaluation_timer_after_calibration(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    calibrated: bool,
    runtime_ready: bool,
) -> None:
    """未启用工作台入口时忽略其待交付凭据，知识定时器仍按校准状态启用。"""
    from app.composition.workbench.installation import WorkbenchInstallation

    calls: list[tuple[str, ...]] = []
    events: list[tuple[str, ...]] = []
    evaluation = "lyraflock-kb-evaluation.timer"
    maintenance = "lyraflock-kb-maintenance.timer"
    data_root = tmp_path / "workbench"
    data_root.mkdir()
    pending = data_root / "workbench-credentials.json"
    pending.write_bytes(b"pending-workbench-only")
    installed = _start_workbench_installation_fixture(tmp_path)
    expected_installation = WorkbenchInstallation.model_validate(installed)
    capacity = expected_installation.application_instance_resources
    reconciled: list[WorkbenchInstallation] = []

    def run(*arguments: str, **_kwargs: object) -> str:
        calls.append(arguments)
        events.append(("systemctl", *arguments))
        if arguments[1:3] == ("list-unit-files", "--no-legend"):
            return (
                f"{maintenance} enabled\n{evaluation} enabled\n{capacity.capacity_timer.name} enabled\n"
                "lyraflock-other-postgres-capacity.timer enabled\n"
            )
        return ""

    def reconcile(installation: WorkbenchInstallation) -> None:
        assert installation == expected_installation
        reconciled.append(installation)
        events.append(("reconciliation",))

    monkeypatch.setattr(manage_linux, "_run", run)
    monkeypatch.setattr(manage_linux, "require_persistent_task_mounts_v1", lambda _root: None)
    monkeypatch.setattr(manage_linux, "require_application_reconciliation_complete", reconcile)
    monkeypatch.setattr(manage_linux, "evaluation_calibration_ready", lambda _installed: calibrated)
    def check_runtime(_installed: object) -> None:
        if not runtime_ready:
            raise ValueError("maintenance_evaluation_runtime_unavailable")

    monkeypatch.setattr(manage_linux, "require_evaluation_runtime_ready", check_runtime)
    ready_checks: list[dict[str, object]] = []
    backend_identity = {"backend": (123, "a" * 32)}

    def ready(_installed: dict[str, object], **kwargs: object) -> dict[str, tuple[int, str]]:
        ready_checks.append(kwargs)
        events.append(("ready", "backend" if kwargs.get("backend_only") else "all"))
        return backend_identity

    monkeypatch.setattr(manage_linux, "_wait_application_started", ready)
    state = manage_linux.start(installed)
    expected_state = "enabled" if runtime_ready else "pending_runtime"
    assert state == (expected_state if calibrated else "pending_calibration")
    assert reconciled == [expected_installation]
    assert pending.read_bytes() == b"pending-workbench-only"
    assert ("/usr/bin/systemctl", "enable", "--now", maintenance, capacity.capacity_timer.name) in calls
    assert all("lyraflock-other-postgres-capacity.timer" not in call for call in calls)
    assert ("/usr/bin/systemctl", "disable", "--now", evaluation) in calls
    assert calls.index(("/usr/bin/systemctl", "disable", "--now", evaluation)) < next(
        index for index, call in enumerate(calls) if call[1] == "start"
    )
    assert (("/usr/bin/systemctl", "enable", "--now", evaluation) in calls) is (calibrated and runtime_ready)
    assert ("/usr/bin/systemctl", "enable", "--now", KNOWLEDGE_SYSTEMD_TARGET_UNIT_V1) in calls
    assert len(ready_checks) == 2
    assert ready_checks[0]["deadline"] == ready_checks[1]["deadline"]
    assert ready_checks[1]["expected"] == backend_identity
    assert calls[-1] == ("/usr/bin/systemctl", "enable", *manage_linux._service_units())
    reconciliation_index = events.index(("reconciliation",))
    backend_start = ("systemctl", "/usr/bin/systemctl", "start", manage_linux._service_units()[0])
    capacity_start = ("systemctl", "/usr/bin/systemctl", "start", capacity.capacity_service.name)
    gateway_start = ("systemctl", "/usr/bin/systemctl", "start", manage_linux._service_units()[1])
    assert (
        reconciliation_index
        < events.index(capacity_start)
        < events.index(backend_start)
        < events.index(("ready", "backend"))
        < events.index(gateway_start)
        < events.index(("ready", "all"))
    )
    timer_restorations = [
        index
        for index, event in enumerate(events)
        if len(event) > 4
        and event[:4] == ("systemctl", "/usr/bin/systemctl", "enable", "--now")
        and event[4] in {maintenance, evaluation, KNOWLEDGE_SYSTEMD_TARGET_UNIT_V1}
    ]
    assert timer_restorations and all(reconciliation_index < index for index in timer_restorations)


@pytest.mark.usefixtures("registered_host_record")
@pytest.mark.parametrize("backend_only", [False, True])
def test_start_with_pending_credentials_does_not_touch_services(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    backend_only: bool,
) -> None:
    """凭据尚未完成交付时，显式 start 不得启动或启用服务。"""
    (tmp_path / "workbench-credentials.json").write_bytes(b"pending")
    monkeypatch.setattr(manage_linux, "_run", lambda *_a, **_k: pytest.fail("待交付时不能启动或启用任何服务"))
    with pytest.raises(ValueError, match="maintenance_previous_password_delivery_pending"):
        manage_linux.start(
            {
                "data_root": str(tmp_path),
                "knowledge_instance_resources": WORKBENCH_RESOURCES.to_json_object(),
            },
            backend_only=backend_only,
        )


@pytest.mark.usefixtures("registered_host_record")
@pytest.mark.parametrize(
    ("backend_only", "child_reason"),
    [(False, "workbench_admin_not_initialized"), (True, "workbench_admin_not_initialized"),
     (False, "workbench_admin_readiness_unavailable"), (False, None)],
)
def test_start_requires_initialized_admin_before_touching_services(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    backend_only: bool,
    child_reason: str | None,
) -> None:
    """管理员缺席、读取失败和超时保留各自原因，确认前不操作服务。"""
    installed = {
        "data_root": str(tmp_path),
        "knowledge_instance_resources": WORKBENCH_RESOURCES.to_json_object(),
    }
    observed: list[tuple[str, ...]] = []

    def unavailable(arguments: tuple[str, ...], **_kwargs: object) -> subprocess.CompletedProcess[str]:
        observed.append(arguments)
        if any("from deploy.workbench_host.admin_readiness import main" in item for item in arguments):
            if child_reason is None:
                raise subprocess.TimeoutExpired(arguments, 15)
            return subprocess.CompletedProcess(arguments, 1, "", json.dumps({"reason": child_reason}))
        pytest.fail("管理员状态未确认前不得操作服务")

    monkeypatch.setattr(subprocess, "run", unavailable)
    with pytest.raises(manage_linux._MaintenanceCommandFailed) as failed:
        manage_linux.start(installed, backend_only=backend_only)
    assert str(failed.value) == (
        f"maintenance_command_failed:runuser:{child_reason}"
        if child_reason is not None else "maintenance_command_timeout:runuser"
    )
    assert failed.value.location["stage"] == "admin_readiness"
    assert len(observed) == 1
    assert observed[0] == (
        str(HOST_RUNUSER_EXECUTABLE_PATH),
        "-u",
        manage_linux._application_resources().service("backend")[1],
        "--",
        str(manage_linux._installation().python_environment_root / "bin/python"),
        "-IB",
        "-c",
        observed[0][-2],
        str(manage_linux._installation().installation_path),
    )

    def ready(arguments: tuple[str, ...], **_kwargs: object) -> subprocess.CompletedProcess[str]:
        observed.append(arguments)
        return subprocess.CompletedProcess(arguments, 0, "", "")

    monkeypatch.setattr(subprocess, "run", ready)
    manage_linux._require_admin_for_start(installed)
    assert observed[-1] == observed[0]


@pytest.mark.usefixtures("registered_host_record")
@pytest.mark.parametrize("promotion_failure", [False, True])
def test_backend_only_start_retains_process_then_promotes_with_owned_cleanup(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, promotion_failure: bool,
) -> None:
    """内部验收保留同一后端；正式启动复核其身份，网关失败只回收本实例。"""
    installed = _start_workbench_installation_fixture(tmp_path)
    application = manage_linux._application_resources()
    resources = manage_linux._resources(installed)
    backend, gateway = manage_linux._service_units()
    evaluation = resources.unit(manage_linux._EVALUATION_TIMER)
    maintenance = resources.managed_unit_prefix + "maintenance.timer"
    timers = [evaluation, maintenance, application.capacity_timer.name]
    identities = {backend: (101, "a" * 32), gateway: (102, "b" * 32)}
    running = {"lyraflock-old-workbench-https.service": (201, "c" * 32)}
    calls: list[tuple[str, ...]] = []
    reconciled: list[object] = []
    channels: list[str] = []
    verified_identities: list[tuple[str, tuple[int, str]]] = []

    def run(*arguments: str, **_kwargs: object) -> str:
        calls.append(arguments)
        action, units = arguments[1], arguments[2:]
        if action == "show":
            if units == (gateway, "--property=Id,LoadState,ActiveState,SubState,MainPID"):
                assert gateway not in running
                return f"Id={gateway}\nLoadState=loaded\nActiveState=inactive\nSubState=dead\nMainPID=0\n"
            assert units == (resources.target_unit, "--property=ActiveState")
            return "ActiveState=inactive\n"
        if action == "start":
            for unit in units:
                if unit == gateway and promotion_failure:
                    raise RuntimeError("fixture_gateway_port_occupied")
                if unit in identities:
                    running.setdefault(unit, identities[unit])
        elif action in {"stop", "disable"} and (action == "stop" or "--now" in units):
            for unit in units:
                running.pop(unit, None)
        return ""

    def identity(unit: str, *, timeout: float) -> tuple[int, str]:
        assert timeout > 0
        verified_identities.append((unit, running[unit]))
        return running[unit]

    monkeypatch.setattr(manage_linux, "_run", run)
    monkeypatch.setattr(manage_linux, "_installed_timer_units", lambda: timers)
    monkeypatch.setattr(manage_linux, "_units", lambda *_patterns: [])
    monkeypatch.setattr(manage_linux, "require_persistent_task_mounts_v1", lambda _root: None)
    monkeypatch.setattr(manage_linux, "require_application_reconciliation_complete", reconciled.append)
    monkeypatch.setattr(manage_linux, "evaluation_calibration_ready", lambda _installed: True)
    monkeypatch.setattr(manage_linux, "manage_channel", lambda action, **_kwargs: channels.append(action))
    monkeypatch.setattr(manage_linux, "_start_service_identity", identity)
    monkeypatch.setattr(
        manage_linux, "_process_listening_ports",
        lambda pid: {application.listen_port} if pid == 101
        else {application.https_listen_port},
    )
    monkeypatch.setattr(manage_linux, "_require_admin_for_start", lambda _installed: None)
    monkeypatch.setattr(manage_linux, "probe_loopback_tcp", lambda **_kwargs: None)
    monkeypatch.setattr(subprocess, "run", lambda args, **_kwargs: subprocess.CompletedProcess(args, 32))

    assert manage_linux.start(installed, backend_only=True) == "deferred_backend_only"
    assert running[backend] == identities[backend] and gateway not in running
    assert channels == [] and len(reconciled) == 1
    assert ("/usr/bin/systemctl", "disable", backend, gateway) in calls
    assert ("/usr/bin/systemctl", "disable", "--now", *timers) in calls
    assert not any(call[1] in {"enable", "stop"} for call in calls)
    assert ("/usr/bin/systemctl", "start", application.capacity_service.name) in calls
    assert ("/usr/bin/systemctl", "start", gateway) not in calls
    assert (
        "/usr/bin/systemctl", "start", *tuple(resources.unit(unit) for unit in manage_linux._PERSISTENT),
        resources.unit(KNOWLEDGE_RUNTIME_SERVICE_UNIT_V1),
    ) in calls

    if promotion_failure:
        with pytest.raises(RuntimeError, match="fixture_gateway_port_occupied"):
            manage_linux.start(installed)
        assert backend not in running and gateway not in running
        assert ("/usr/bin/systemctl", "disable", "--now", backend, gateway, *timers) in calls
        assert not any(call[1] == "enable" for call in calls)
        assert channels == ["stop"]
    else:
        assert manage_linux.start(installed) == "enabled"
        assert running[backend] == identities[backend] and running[gateway] == identities[gateway]
        assert calls[-1] == ("/usr/bin/systemctl", "enable", backend, gateway)
        assert ("/usr/bin/systemctl", "enable", "--now", maintenance, application.capacity_timer.name) in calls
        assert ("/usr/bin/systemctl", "enable", "--now", evaluation) in calls
        assert channels == ["start"]
    assert len(reconciled) == 2
    assert {observed for unit, observed in verified_identities if unit == backend} == {identities[backend]}
    assert running["lyraflock-old-workbench-https.service"] == (201, "c" * 32)
    assert all("lyraflock-old-workbench-https.service" not in call for call in calls)


@pytest.mark.usefixtures("registered_host_record")
@pytest.mark.parametrize(
    ("load_state", "active_state", "sub_state", "pid"),
    [("loaded", "active", "running", "301"), ("loaded", "inactive", "dead", "301"),
     ("loaded", "activating", "start", "0"), ("not-found", "inactive", "dead", "0")],
)
def test_backend_only_start_rejects_unconfirmed_gateway_before_mutation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
    load_state: str, active_state: str, sub_state: str, pid: str,
) -> None:
    """网关运行中、正在切换或安装身份不明时，内部验收不停止现有入口或改变其他资源。"""
    gateway = manage_linux._application_resources().service("gateway")[0]
    calls: list[tuple[str, ...]] = []

    def run(*arguments: str, **_kwargs: object) -> str:
        calls.append(arguments)
        assert arguments[1:3] == ("show", gateway)
        return (f"Id={gateway}\nLoadState={load_state}\nActiveState={active_state}\n"
                f"SubState={sub_state}\nMainPID={pid}\n")

    monkeypatch.setattr(manage_linux, "_run", run)
    monkeypatch.setattr(manage_linux, "_require_admin_for_start", lambda _installed: None)
    with pytest.raises(ValueError, match="maintenance_backend_only_requires_stopped_gateway"):
        manage_linux.start(_start_workbench_installation_fixture(tmp_path), backend_only=True)
    assert len(calls) == 1


@pytest.mark.usefixtures("registered_host_record")
@pytest.mark.parametrize("backend_only", [False, True])
def test_start_cli_reports_bound_startup_scope(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], backend_only: bool,
) -> None:
    """唯一受管 CLI 把阶段选项传给原启动路径，并明确返回临时或完整启动范围。"""
    installation = manage_linux._installation()
    selected: list[bool] = []

    def start(_installed: object, *, backend_only: bool = False) -> str:
        selected.append(backend_only)
        return "deferred_backend_only" if backend_only else "pending_calibration"

    overview = RuntimeOverviewV1(
        observed_at=datetime.now(UTC), knowledge_installation_source_commit=None,
        knowledge_installation_run_ref=None, components=[], capacity=None,
        log_namespace=installation.application_instance_resources.journal_namespace, log_state="empty",
    )
    monkeypatch.setattr(sys, "argv", ["manage-workbench", "start", *(["--backend-only"] if backend_only else [])])
    monkeypatch.setattr(sys, "platform", "linux")
    monkeypatch.setattr(os, "geteuid", lambda: 0, raising=False)
    monkeypatch.setattr(manage_linux, "start", start)
    monkeypatch.setattr(manage_linux, "read_overview", lambda _installation: overview)
    assert manage_linux.main(installation_file=installation.installation_path) == 0
    result = json.loads(capsys.readouterr().out)
    assert selected == [backend_only]
    assert result["startup_scope"] == ("backend_only" if backend_only else "complete")
    assert result["evaluation_timer"] == ("deferred_backend_only" if backend_only else "pending_calibration")


@pytest.mark.usefixtures("registered_host_record")
def test_bootstrap_admin_uses_managed_identity_and_private_delivery(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    symlink_path: Callable[[Path, Path], None],
) -> None:
    """凭据只交付到真实外部目录；受管解释器允许叶链接，运行根不得重定向。"""
    calls: list[tuple[str, ...]] = []
    deliveries: list[tuple[Path, Path, bool]] = []
    monkeypatch.setattr(manage_linux, "_private_password_parent_identity", lambda _path: (1, 2))
    monkeypatch.setattr(manage_linux, "_units", lambda *_patterns: [])

    def run(*arguments: str, **_kwargs: object) -> str:
        calls.append(arguments)
        return "ActiveState=inactive\n" if arguments[1] == "show" else ""

    monkeypatch.setattr(manage_linux, "_run", run)
    monkeypatch.setattr(
        manage_linux,
        "_deliver_workbench_credentials",
        lambda pending, target, *, directory_identity, allow_existing_matching: deliveries.append(
            (pending, target, allow_existing_matching)
        ),
    )
    installed = {
        "repository_root": str(tmp_path / "source"),
        "knowledge_root": str(tmp_path / "knowledge"),
        "knowledge_run_ref": _REF,
        "knowledge_instance_resources": WORKBENCH_RESOURCES.to_json_object(),
        "data_root": str(tmp_path / "workbench"),
    }
    destination = tmp_path / "private" / "admin.json"
    result = manage_linux.bootstrap_admin(
        installed,
        admin_username="fixture-admin",
        password_file=destination,
        department_ref="fixture-dept",
    )
    assert result["state"] == "credentials_delivered" and result["services_started"] is False
    account_calls = [call for call in calls if call[0] == HOST_RUNUSER_EXECUTABLE_PATH.as_posix()]
    assert len(account_calls) == 1
    assert "from deploy.workbench_host.bootstrap_admin import main" in account_calls[0][-6]
    assert account_calls[0][-5:] == (
        str(manage_linux._installation().installation_path),
        "--admin-username",
        "fixture-admin",
        "--admin-department-ref",
        "fixture-dept",
    )
    assert deliveries == [(tmp_path / "workbench/workbench-credentials.json", destination, True)]
    assert "password" not in " ".join(account_calls[0])

    python = manage_linux._installation().python_environment_root / "bin/python"
    python.parent.mkdir(parents=True)
    symlink_path(python, Path(sys.executable))
    manage_linux._run_application_entry("admin_readiness", timeout=15, stage="admin_readiness")
    assert calls[-1][4] == str(python)
    destination.parent.mkdir()
    alias = tmp_path / "protected-root"
    symlink_path(alias, destination.parent)
    completed_calls = list(calls)
    for name in ("repository_root", "knowledge_root", "data_root"):
        with monkeypatch.context() as configuration:
            configuration.setitem(installed, name, str(alias))
            with pytest.raises(KnowledgeInstallationError, match="installation_path_invalid"):
                manage_linux.bootstrap_admin(
                    installed, admin_username="fixture-admin", password_file=destination, department_ref="fixture-dept",
                )
        assert calls == completed_calls and len(deliveries) == 1

    runtime_root = manage_linux._application_resources().runtime_root
    moved = runtime_root.with_name(runtime_root.name + "-moved")
    runtime_root.rename(moved)
    symlink_path(runtime_root, moved)
    with pytest.raises(KnowledgeInstallationError, match="installation_path_invalid"):
        manage_linux._run_application_entry("admin_readiness", timeout=15, stage="admin_readiness")
    assert calls == completed_calls


@pytest.mark.usefixtures("registered_host_record")
@pytest.mark.parametrize("active_after_account", [False, True])
def test_bootstrap_admin_requires_stopped_services_before_delivery(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    active_after_account: bool,
) -> None:
    """任何受管单元运行时不能创建账户或交付密码；交付前还要复核。"""
    calls: list[tuple[str, ...]] = []
    monkeypatch.setattr(manage_linux, "_private_password_parent_identity", lambda _path: (1, 2))
    monkeypatch.setattr(manage_linux, "_units", lambda *_patterns: [])
    monkeypatch.setattr(
        manage_linux, "_deliver_workbench_credentials", lambda *_a, **_k: pytest.fail("运行中的服务不得交付密码")
    )

    def run(*arguments: str, **_kwargs: object) -> str:
        calls.append(arguments)
        if arguments[1] == "show":
            account_created = any(call[0] == str(HOST_RUNUSER_EXECUTABLE_PATH) for call in calls)
            return "ActiveState=active\n" if account_created == active_after_account else "ActiveState=inactive\n"
        return ""

    monkeypatch.setattr(manage_linux, "_run", run)
    installed = {
        "repository_root": str(tmp_path / "source"),
        "knowledge_root": str(tmp_path / "knowledge"),
        "knowledge_run_ref": _REF,
        "knowledge_instance_resources": WORKBENCH_RESOURCES.to_json_object(),
        "data_root": str(tmp_path / "workbench"),
    }
    with pytest.raises(ValueError, match="maintenance_bootstrap_services_not_stopped"):
        manage_linux.bootstrap_admin(
            installed,
            admin_username="fixture-admin",
            password_file=tmp_path / "private/admin.json",
            department_ref="fixture-dept",
        )
    account_calls = [call for call in calls if call[0] == str(HOST_RUNUSER_EXECUTABLE_PATH)]
    assert len(account_calls) == int(active_after_account)


@pytest.mark.usefixtures("registered_host_record")
@pytest.mark.parametrize("active_after_account", [False, True])
def test_bootstrap_admin_requires_current_run_containers_stopped(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    active_after_account: bool,
) -> None:
    """独立容器即使没有活动 unit，也必须在建账户前和交付前通过归属核对。"""
    calls: list[tuple[str, ...]] = []
    checked: list[tuple[Path, str]] = []
    monkeypatch.setattr(manage_linux, "_private_password_parent_identity", lambda _path: (1, 2))
    monkeypatch.setattr(manage_linux, "_units", lambda *_patterns: [])

    def run(*arguments: str, **_kwargs: object) -> str:
        calls.append(arguments)
        return "ActiveState=inactive\n" if arguments[1] == "show" else ""

    monkeypatch.setattr(manage_linux, "_run", run)
    monkeypatch.setattr(
        manage_linux, "_deliver_workbench_credentials", lambda *_a, **_k: pytest.fail("容器状态未通过时不得交付密码")
    )

    def check_containers(root: Path, run_ref: str) -> None:
        checked.append((root, run_ref))
        account_created = any(call[0] == str(HOST_RUNUSER_EXECUTABLE_PATH) for call in calls)
        if account_created == active_after_account:
            raise ValueError("maintenance_rebuild_container_running_or_unknown")

    monkeypatch.setattr(manage_linux, "_require_rebuild_containers_stopped", check_containers)
    installed = {
        "repository_root": str(tmp_path / "source"),
        "knowledge_root": str(tmp_path / "knowledge"),
        "knowledge_run_ref": _REF,
        "knowledge_instance_resources": WORKBENCH_RESOURCES.to_json_object(),
        "data_root": str(tmp_path / "workbench"),
    }
    with pytest.raises(ValueError, match="maintenance_bootstrap_containers_not_stopped"):
        manage_linux.bootstrap_admin(
            installed,
            admin_username="fixture-admin",
            password_file=tmp_path / "private/admin.json",
            department_ref="fixture-dept",
        )
    assert checked == [(tmp_path / "knowledge", _REF)] * (2 if active_after_account else 1)
    account_calls = [call for call in calls if call[0] == str(HOST_RUNUSER_EXECUTABLE_PATH)]
    assert len(account_calls) == int(active_after_account)


@pytest.mark.usefixtures("registered_host_record")
@pytest.mark.parametrize(
    ("failure_phase", "backend_only", "failure_type"),
    [("entry", False, RuntimeError), ("readiness", False, RuntimeError),
     ("maintenance_timer", False, RuntimeError), ("entry", True, RuntimeError),
     ("readiness", True, RuntimeError), ("gateway_changed", True, RuntimeError),
     ("maintenance_timer", False, KeyboardInterrupt), ("readiness", True, KeyboardInterrupt),
     ("entry", False, SystemExit)],
)
def test_start_failure_stops_started_entries_and_does_not_restore_boot_links(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    failure_phase: str,
    backend_only: bool,
    failure_type: type[BaseException],
) -> None:
    """启动失败或中断后撤销入口与开机授权，并保留原异常。"""
    from app.composition.workbench.installation import WorkbenchInstallation

    calls: list[tuple[str, ...]] = []
    events: list[tuple[str, ...]] = []
    maintenance = "lyraflock-kb-maintenance.timer"
    installed = _start_workbench_installation_fixture(tmp_path)
    expected_installation = WorkbenchInstallation.model_validate(installed)
    reconciled: list[WorkbenchInstallation] = []
    gateway_checks = 0
    failure = failure_type("injected start failure")

    def run(*arguments: str, **_kwargs: object) -> str:
        nonlocal gateway_checks
        calls.append(arguments)
        events.append(("systemctl", *arguments))
        if arguments[1] == "list-unit-files":
            return maintenance + " enabled\n"
        if arguments[1] == "show":
            if arguments[3] == "--property=Id,LoadState,ActiveState,SubState,MainPID":
                gateway_checks += 1
                if failure_phase == "gateway_changed" and gateway_checks == 2:
                    raise failure
                return (f"Id={manage_linux._service_units()[1]}\nLoadState=loaded\n"
                        "ActiveState=inactive\nSubState=dead\nMainPID=0\n")
            return "ActiveState=inactive\n"
        failed_arguments = (
            ("start", manage_linux._service_units()[0])
            if failure_phase == "entry"
            else ("enable", "--now", maintenance)
        )
        if arguments[1:] == failed_arguments:
            raise failure
        return ""

    def reconcile(installation: WorkbenchInstallation) -> None:
        assert installation == expected_installation
        reconciled.append(installation)
        events.append(("reconciliation",))

    monkeypatch.setattr(manage_linux, "_run", run)
    monkeypatch.setattr(manage_linux, "require_persistent_task_mounts_v1", lambda _root: None)
    monkeypatch.setattr(manage_linux, "require_application_reconciliation_complete", reconcile)
    monkeypatch.setattr(subprocess, "run", lambda arguments, **_options: subprocess.CompletedProcess(arguments, 32))
    monkeypatch.setattr(
        manage_linux,
        "_installed",
        lambda: {
            "knowledge_root": str(tmp_path),
            "knowledge_run_ref": _REF,
            "knowledge_instance_resources": WORKBENCH_RESOURCES.to_json_object(),
        },
    )

    def wait_started(_installed: object, **_options: object) -> dict[str, tuple[int, str]]:
        if failure_phase == "readiness":
            raise failure
        return {"backend": (123, "a" * 32)}

    monkeypatch.setattr(manage_linux, "_wait_application_started", wait_started)
    with pytest.raises(failure_type, match="injected start failure") as raised:
        manage_linux.start(installed, backend_only=backend_only)
    assert raised.value is failure
    assert reconciled == [expected_installation]
    assert ("/usr/bin/systemctl", "enable", *manage_linux._service_units()) not in calls
    assert ("/usr/bin/systemctl", "disable", "--now", *manage_linux._service_units(), maintenance) in calls
    assert ("/usr/bin/systemctl", "stop", *manage_linux._service_units()) in calls
    assert calls[-1] == ("/usr/bin/systemctl", "stop", *manage_linux._PERSISTENT)
    reconciliation_index = events.index(("reconciliation",))
    service_start = ("systemctl", "/usr/bin/systemctl", "start", manage_linux._service_units()[0])
    assert reconciliation_index < events.index(service_start)
    if failure_phase in {"entry", "readiness"}:
        assert ("/usr/bin/systemctl", "start", manage_linux._service_units()[1]) not in calls
    timer_restore_attempts = [
        index
        for index, event in enumerate(events)
        if event[:5] == ("systemctl", "/usr/bin/systemctl", "enable", "--now", maintenance)
    ]
    assert all(reconciliation_index < index for index in timer_restore_attempts)


@pytest.mark.usefixtures("registered_host_record")
def test_start_waits_for_owned_backend_and_gateway_listener(monkeypatch: pytest.MonkeyPatch) -> None:
    """服务运行后，仍要核对后端和网关的实际监听端口及原进程身份。"""
    application = manage_linux._application_resources()
    identities = {
        manage_linux._application_resources().service("backend")[0]: (101, "a" * 32),
        manage_linux._application_resources().service("gateway")[0]: (102, "b" * 32),
    }
    observations: list[int] = []
    gateway_ready = False
    probes = []

    def listeners(pid: int) -> set[int]:
        observations.append(pid)
        if pid == 101:
            return {8090}
        return {application.https_listen_port} if gateway_ready else set()

    def advance(_seconds: float) -> None:
        nonlocal gateway_ready
        gateway_ready = True

    monkeypatch.setattr(manage_linux, "_start_service_identity", lambda unit, **_kwargs: identities[unit])
    monkeypatch.setattr(manage_linux, "_process_listening_ports", listeners)
    monkeypatch.setattr(time, "sleep", advance)
    monkeypatch.setattr(manage_linux, "probe_loopback_tcp", lambda **kwargs: probes.append(kwargs))
    manage_linux._wait_application_started(
        {
            "public_origin": "https://workbench.example:45443",
            "https_listen_port": 45401,
        }
    )
    assert observations == [101, 102, 101, 102]
    assert len(probes) == 1 and probes[0]["port"] == 8090


@pytest.mark.usefixtures("registered_host_record")
@pytest.mark.parametrize("failure", ["identity_changed", "deadline"])
def test_start_does_not_accept_restarted_process_or_expired_startup(
    monkeypatch: pytest.MonkeyPatch,
    failure: str,
) -> None:
    """自动重启不能补成原启动成功；监听一直缺失时只消耗原 45 秒预算。"""
    elapsed = 0.0
    calls = 0

    def identity(_unit: str, **_kwargs: object) -> tuple[int, str]:
        nonlocal calls
        calls += 1
        return (201 if failure == "identity_changed" and calls > 2 else 101, "a" * 32)

    def advance(_seconds: float) -> None:
        nonlocal elapsed
        elapsed = 45.0

    monkeypatch.setattr(manage_linux, "_start_service_identity", identity)
    monkeypatch.setattr(manage_linux, "_process_listening_ports", lambda _pid: set())
    monkeypatch.setattr(time, "monotonic", lambda: elapsed)
    monkeypatch.setattr(time, "sleep", advance)
    expected = (
        "maintenance_start_process_changed" if failure == "identity_changed" else "maintenance_start_listener_not_ready"
    )
    with pytest.raises(ValueError, match=expected):
        manage_linux._wait_application_started(
            {
                "public_origin": "https://workbench.example",
                "https_listen_port": 45401,
            }
        )


def test_process_listener_inventory_rejects_other_process_socket(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """同一网络命名空间的监听表不能把其他进程或非监听 socket 计入本服务。"""
    process = tmp_path / "101"
    (process / "fd").mkdir(parents=True)
    (process / "net").mkdir()
    (process / "fd/7").touch()
    monkeypatch.setattr(Path, "readlink", lambda _self: Path("socket:[1001]"))
    (process / "net/tcp").write_text(
        "header\n"
        "0: 0100007F:1F9A 00000000:0000 0A 0 0 0 0 0 1001\n"
        "1: 0100007F:4845 00000000:0000 0A 0 0 0 0 0 2002\n"
        "2: 0100007F:4846 00000000:0000 01 0 0 0 0 0 1001\n",
        encoding="ascii",
    )
    monkeypatch.setattr(manage_linux, "Path", lambda value: tmp_path if value == "/proc" else Path(value))
    assert manage_linux._process_listening_ports(101) == {8090}


@pytest.mark.usefixtures("registered_host_record")
def test_start_rejects_systemd_auto_restart_before_listener_probe(monkeypatch: pytest.MonkeyPatch) -> None:
    """Type=exec 后进入自动重启表示真实启动失败，不继续等待碰巧出现的监听。"""
    unit = manage_linux._application_resources().service("backend")[0]
    monkeypatch.setattr(
        manage_linux,
        "_run",
        lambda *_args, **_kwargs: (
            f"Id={unit}\nActiveState=activating\nSubState=auto-restart\nMainPID=0\nInvocationID={'a' * 32}\n"
        ),
    )
    with pytest.raises(ValueError, match="maintenance_start_process_not_running"):
        manage_linux._start_service_identity(unit, timeout=1)


@pytest.mark.usefixtures("registered_host_record")
def test_cleanup_command_does_not_construct_diagnostic_query(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """无日志职责的维护命令不应因诊断查询构造或诊断字段校验而失败。"""

    monkeypatch.setattr(sys, "argv", ["manage-linux", "cleanup-stale"])
    monkeypatch.setattr(sys, "platform", "linux")
    monkeypatch.setattr(os, "geteuid", lambda: 0, raising=False)
    monkeypatch.setattr(manage_linux, "_installed", lambda: {"knowledge_root": "/srv/kb"})
    monkeypatch.setattr(
        manage_linux,
        "cleanup",
        lambda _installed, *, apply, assets: {"applied": apply, "assets": [str(item) for item in assets]},
    )
    monkeypatch.setattr(
        manage_linux,
        "RuntimeLogQueryV1",
        lambda **_kwargs: pytest.fail("maintenance action must not build RuntimeLogQueryV1"),
    )
    assert manage_linux.main(installation_file=manage_linux._installation().installation_path) == 0


@pytest.mark.skipif(sys.platform != "linux", reason="工作台宿主管理只在 Linux 运行")
def test_host_command_isolates_child_environment_without_mutating_parent(monkeypatch: pytest.MonkeyPatch) -> None:
    """实际子进程不接受调用者的连接选择或私有变量，原调用环境保持完整。"""
    for name, value in {
        "DOCKER_HOST": "unix:///tmp/lyraflock-synthetic-other-daemon.sock",
        "DOCKER_CONTEXT": "synthetic-other-context",
        "DOCKER_CONFIG": "/tmp/lyraflock-synthetic-docker-config",
        "DBUS_SYSTEM_BUS_ADDRESS": "unix:path=/tmp/lyraflock-synthetic-bus",
        "HTTP_PROXY": "http://127.0.0.1:9",
        "LYRAFLOCK_PARENT_ONLY": "retained-by-parent",
    }.items():
        monkeypatch.setenv(name, value)
    original_environment = dict(os.environ)
    observed = json.loads(manage_linux._run(
        sys.executable,
        "-I",
        "-c",
        "import json, os, sys; assert sys.flags.dont_write_bytecode; "
        "print(json.dumps({'keys': sorted(os.environ), 'values': "
        "{name: os.environ.get(name) for name in ('PATH', 'LANG', 'LC_ALL', 'DOCKER_CONTEXT')}}))",
    ))
    assert observed == {
        "keys": ["DOCKER_CONTEXT", "LANG", "LC_ALL", "PATH"],
        "values": {
            "PATH": HOST_CONTROL_SECURE_PATH_V1,
            "LANG": "C.UTF-8",
            "LC_ALL": "C.UTF-8",
            "DOCKER_CONTEXT": "default",
        },
    }
    parent_unchanged = dict(os.environ) == original_environment
    assert parent_unchanged


@pytest.mark.usefixtures("registered_host_record")
@pytest.mark.parametrize("timed_out", [False, True])
def test_failed_systemctl_reports_only_managed_location(monkeypatch: pytest.MonkeyPatch, timed_out: bool) -> None:
    """失败与超时均定位原停服阶段；原始输出和非项目 unit 不外泄。"""
    unit = manage_linux._application_resources().service("backend")[0]
    timeout = subprocess.TimeoutExpired(["private command"], 30, output=b"secret stdout", stderr=b"secret stderr")

    def fail_command(arguments: tuple[str, ...], **_options: object) -> subprocess.CompletedProcess[str]:
        """区分未取得退出状态的超时与已确认的非零退出。"""
        if timed_out:
            raise timeout
        return subprocess.CompletedProcess(arguments, 5, "secret stdout", "secret stderr")

    monkeypatch.setattr(subprocess, "run", fail_command)
    with pytest.raises(manage_linux._MaintenanceCommandFailed) as failed:
        manage_linux._run(
            "/usr/bin/systemctl", "stop", unit, "foreign-private.service", stage="rebuild_disable_entries"
        )
    assert str(failed.value) == f"maintenance_command_{'timeout' if timed_out else 'failed'}:systemctl"
    assert failed.value.location == {
        "stage": "rebuild_disable_entries",
        "action": "stop",
        **({} if timed_out else {"exit_status": 5}),
        "managed_units": (unit,),
    }
    assert failed.value.__cause__ is (timeout if timed_out else None)
    assert "secret" not in str(failed.value) + repr(failed.value.location)
    assert "foreign-private" not in repr(failed.value.location)


@pytest.mark.parametrize("reason", ["installation_oci_index_invalid", "candidate_install_requires_stopped_tasks"])
def test_failed_install_subprocess_keeps_safe_stage_and_child_reason(
    monkeypatch: pytest.MonkeyPatch,
    reason: str,
) -> None:
    """Python 安装子命令仍保留原受限错误码，位置不能携带配置路径或输出。"""
    private = "/private/install-config.json"
    monkeypatch.setattr(
        subprocess,
        "run",
        lambda arguments, **_options: subprocess.CompletedProcess(
            arguments, 2, "", (json.dumps({"reason": reason, "path": private}) + "\n")
        ),
    )
    with pytest.raises(manage_linux._MaintenanceCommandFailed) as failed:
        manage_linux._run(
            sys.executable,
            "-B",
            "-m",
            "deploy.knowledge_base.install_linux",
            "--config",
            private,
            stage="rebuild_knowledge_install",
        )
    assert str(failed.value).endswith(":" + reason)
    assert failed.value.location == {
        "stage": "rebuild_knowledge_install",
        "action": "command",
        "exit_status": 2,
    }
    assert private not in str(failed.value) + repr(failed.value.location)


@pytest.mark.usefixtures("registered_host_record")
def test_maintenance_cli_includes_safe_failed_command_location(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """CLI 超时保留原动作定位并说明结果未确认，不把等待截止当作未执行。"""
    monkeypatch.setattr(sys, "argv", ["manage-linux", "stop"])
    monkeypatch.setattr(sys, "platform", "linux")
    monkeypatch.setattr(os, "geteuid", lambda: 0, raising=False)
    monkeypatch.setattr(
        manage_linux,
        "_installed",
        lambda: {
            "knowledge_instance_resources": WORKBENCH_RESOURCES.to_json_object(),
        },
    )
    monkeypatch.setattr(manage_linux, "_units", lambda *_patterns: [])

    def timeout_command(arguments: tuple[str, ...], **_options: object) -> subprocess.CompletedProcess[str]:
        """模拟命令已经发出，但等待截止时未取得完成结果。"""
        raise subprocess.TimeoutExpired(arguments, 60, output=b"private output", stderr=b"private error")

    monkeypatch.setattr(subprocess, "run", timeout_command)
    assert manage_linux.main(installation_file=manage_linux._installation().installation_path) == 1
    result = json.loads(capsys.readouterr().err.splitlines()[-1])
    assert result["reason"] == "maintenance_command_timeout:systemctl"
    assert result["stage"] == "stop_entries" and result["action"] == "stop"
    assert result["managed_units"] == list(manage_linux._service_units())
    assert "exit_status" not in result
    assert "原动作结果尚未确认" in result["message"]
    assert "private" not in json.dumps(result)


@pytest.mark.parametrize(
    ("reason", "action_fragments", "command_timed_out"),
    [
        (
            "maintenance_application_reconciliation_required",
            ("原安装身份下恢复删除任务", "再启动工作台"),
            False,
        ),
        ("maintenance_owner_invalid", ("核对原记录", "当前操作已停止"), False),
        ("maintenance_start_stop_unconfirmed", ("停服也未确认完成", "保持实例隔离"), True),
        ("maintenance_command_failed:runuser:workbench_admin_not_initialized", ("bootstrap-admin",), False),
        ("maintenance_command_failed:runuser:workbench_admin_readiness_unavailable", ("核对未完成", "读取权限"), False),
    ],
)
def test_maintenance_failure_preserves_recovery_action(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    reason: str,
    action_fragments: tuple[str, ...],
    command_timed_out: bool,
) -> None:
    """维护阻断保留对应的恢复说明，内层命令超时不覆盖停服尚未确认的事实。"""
    from agent_contracts.observability import failure_location

    monkeypatch.setattr(failure_location, "write_failure_location_v1", lambda _error: None)
    failure = ValueError(reason)
    if command_timed_out:
        failure.__cause__ = manage_linux._MaintenanceCommandFailed(
            "maintenance_command_timeout:python", stage="stop_entries", arguments=(sys.executable,),
        )
    assert manage_linux.report_maintenance_failure(failure) == 1
    result = json.loads(capsys.readouterr().err)
    assert result["state"] == "incomplete" and result["reason"] == reason
    assert all(fragment in result["message"] for fragment in action_fragments)


def test_unbound_native_workbench_never_probes_knowledge(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """空绑定不授予资料操作权限，也不检查其他实例的容器、日志或服务。"""
    from deploy.workbench_host import runtime_diagnostics

    app = installation_for(tmp_path, knowledge_root=None, knowledge_run_ref=None, knowledge_instance_resources=None)
    current = app.model_dump(mode="json")
    commands: list[tuple[str, ...]] = []

    def command(*args: str, **kwargs: object) -> str:
        commands.append(args)
        return "ActiveState=inactive" if "show" in args else ""

    monkeypatch.setattr(manage_linux, "_installed", lambda: current)
    monkeypatch.setattr(manage_linux, "_run", command)
    monkeypatch.setattr(manage_linux, "_wait_application_started", lambda *a, **k: {})
    monkeypatch.setattr(manage_linux, "_require_admin_for_start", lambda _: None)
    monkeypatch.setattr(manage_linux, "manage_channel", lambda *a, **k: pytest.fail("知识库通道禁止启用"))
    monkeypatch.setattr(manage_linux, "_resources", lambda *a: pytest.fail("知识资源禁止读取"))
    monkeypatch.setattr(runtime_diagnostics, "_JOURNAL_ROOTS", (tmp_path / "empty",))
    assert runtime_diagnostics._journal_files(app, None) == ([], ["workbench"])  # noqa: SLF001
    assert app.application_instance_resources.render_sudo_rules(knowledge=False).count("NOPASSWD") == 1
    manage_linux._require_bootstrap_stopped(current)  # noqa: SLF001
    assert manage_linux.start(current) == "not_configured"
    manage_linux.stop()
    assert any("start" in cmd for cmd in commands)
    assert any("stop" in cmd for cmd in commands)
    assert not any("docker" in item or "-kb-" in item for cmd in commands for item in cmd)
