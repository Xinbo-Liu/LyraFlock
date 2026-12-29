"""工作台的唯一宿主管理 CLI；复用安装记录与服务，不增加实例登记或网页宿主权限。"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import re
import secrets
import shutil
import stat
import subprocess
import sys
import time
from contextvars import ContextVar
from dataclasses import asdict, fields
from datetime import datetime
from pathlib import Path
from typing import Any, NoReturn

from agent_contracts.deployment.knowledge_instance import KnowledgeInstanceResourcesV1
from agent_contracts.deployment.runtime_layout import (
    HOST_DOCKER_EXECUTABLE_PATH,
    HOST_FINDMNT_EXECUTABLE_PATH,
    HOST_MOUNTPOINT_EXECUTABLE_PATH,
    HOST_RUNUSER_EXECUTABLE_PATH,
    HOST_SYSTEMCTL_EXECUTABLE_PATH,
    HOST_UMOUNT_EXECUTABLE_PATH,
    ISOLATED_KNOWLEDGE_RUN_LABEL,
    KNOWLEDGE_MANAGED_UNIT_PREFIX_V1,
    KNOWLEDGE_PERSISTENT_SERVICE_UNITS_V1,
    KNOWLEDGE_RUNTIME_ROOT_PATH,
    KNOWLEDGE_RUNTIME_SERVICE_UNIT_V1,
    KNOWLEDGE_SYSTEMD_TARGET_UNIT_V1,
    SYSTEMD_UNIT_ROOT_PATH,
    WORKBENCH_APPLICATION_STARTUP_BUDGET_SECONDS_V1,
    WORKBENCH_EVALUATION_PREPARATION_UNIT_PREFIX_V1,
    WORKBENCH_MANAGED_FILE_HEADER,
)
from agent_contracts.foundation.strict_json import loads_strict_json
from agent_contracts.observability.runtime_logs import RuntimeDiagnosticExportV1, RuntimeLogQueryV1
from app.composition.workbench.application_resources import WorkbenchInstanceResources, workbench_host_environment
from app.composition.workbench.installation import WorkbenchInstallation, load_bound_installation
from business_workbench.account_contracts import workbench_username_valid_v1
from deploy.knowledge_base import installation_path as _path
from deploy.knowledge_base.runtime_mounts import require_persistent_task_mounts_v1
from deploy.workbench_host.application_entry import application_entry_arguments
from deploy.workbench_host.database_channel import manage_channel
from deploy.workbench_host.evaluation_readiness import (
    evaluation_calibration_ready,
    require_evaluation_runtime_ready,
)
from deploy.workbench_host.native_installation import (
    persistent_knowledge_units,
    require_application_reconciliation_complete,
)
from deploy.workbench_host.runtime_diagnostics import read_events, read_overview
from host_filesystem.file_identity import same_file_snapshot_v1
from host_filesystem.trusted_posix_path import (
    open_trusted_root_parent_v1,
    read_trusted_root_regular_v1,
    verify_trusted_root_directory_v1,
)
from knowledge_base.domain.governance.control import (
    AdministrativeProcessingKindV1,
    InternalDueTaskSetV1,
    background_control_units_v1,
)
from safe_upstream import probe_loopback_tcp
from scripts.common.cli_arguments import OperationsArgumentParser
from scripts.common.systemd_properties import systemd_property_value

_BOUND_INSTALLATION: ContextVar[WorkbenchInstallation] = ContextVar("workbench_maintenance_installation")
_PERSISTENT = tuple(unit for _code, unit in KNOWLEDGE_PERSISTENT_SERVICE_UNITS_V1)
_EVALUATION_TIMER = KNOWLEDGE_MANAGED_UNIT_PREFIX_V1 + InternalDueTaskSetV1.EVALUATION.unit_code + ".timer"
_RUN = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-7[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}")
_DIRECT_TASK_OWNER_LABEL = "com.lyraflock-kb.resource-owner"
_DIRECT_TASK_OWNER_VALUE = "kbctl-launcher-v1"
_DIAGNOSTIC_UNITS = frozenset(
    (
        *_PERSISTENT,
        KNOWLEDGE_RUNTIME_SERVICE_UNIT_V1,
        KNOWLEDGE_SYSTEMD_TARGET_UNIT_V1,
        *(
            KNOWLEDGE_MANAGED_UNIT_PREFIX_V1 + item.unit_code + suffix
            for item in background_control_units_v1()
            for suffix in (".service", ".timer")
        ),
    )
)
_DIAGNOSTIC_INSTANCE_UNIT = re.compile(
    "(?:"
    + "|".join(
        re.escape(prefix)
        for prefix in (
            *(KNOWLEDGE_MANAGED_UNIT_PREFIX_V1 + kind.template_unit_code for kind in AdministrativeProcessingKindV1),
            WORKBENCH_EVALUATION_PREPARATION_UNIT_PREFIX_V1,
        )
    )
    + rf"){_RUN.pattern}\.service"
)


class _MaintenanceCommandFailed(RuntimeError):
    """保留失败或超时原因，只暴露固定阶段、动作和确认为本项目所有的单元。"""

    def __init__(
        self, reason: str, *, stage: str, arguments: tuple[str, ...], exit_status: int | None = None,
    ) -> None:
        super().__init__(reason)
        self.location: dict[str, object] = {
            "stage": stage,
            "action": (
                arguments[1]
                if len(arguments) > 1 and arguments[1] in {
                    "start", "stop", "enable", "disable", "show", "daemon-reload", "list-units", "list-unit-files",
                    "ps", "inspect", "network", "rm", "--json", "--",
                }
                else "command"
            ),
        }
        if exit_status is not None:
            self.location["exit_status"] = exit_status
        if arguments[0] == str(HOST_SYSTEMCTL_EXECUTABLE_PATH):
            units = tuple(dict.fromkeys(value for value in arguments[2:] if _diagnostic_unit(value)))
            if units:
                self.location["managed_units"] = units[:16]


class _MaintenanceArgumentParser(OperationsArgumentParser):
    """按缺值、未知选项和取值范围提示维护人员修正命令。"""

    def error(self, message: str) -> NoReturn:
        required = "the following arguments are required: "
        if message.startswith(required):
            reason = f"缺少必填参数：{message.removeprefix(required)}"
        elif "expected one argument" in message:
            reason = "有选项缺少值，请用 --help 核对参数写法"
        elif "unrecognized arguments:" in message:
            reason = "存在未识别的参数或选项，请用 --help 查看可用选项"
        elif "invalid choice:" in message:
            reason = "参数值不在允许范围内，请用 --help 查看可选值"
        else:
            reason = "参数格式不符合要求，请用 --help 查看可用选项"
        self.exit(2, f"{self.prog}: {reason}\n")


def _record_paths(value: object) -> list[Path]:
    """提取原安装输入中的全部绝对路径，包括嵌套列表；仅用于维护引用检查。"""
    if isinstance(value, str) and value.startswith("/"):
        return [_path(value)]
    if isinstance(value, dict):
        return [path for member in value.values() for path in _record_paths(member)]
    if isinstance(value, list):
        return [path for member in value for path in _record_paths(member)]
    return []


def _run(*arguments: str, timeout: float = 30, stage: str = "maintenance") -> str:
    """不经过 shell；失败只报告受控位置和固定错误码，不回显命令输入或输出。"""
    if not arguments or arguments[0] not in {
        str(HOST_SYSTEMCTL_EXECUTABLE_PATH),
        str(HOST_DOCKER_EXECUTABLE_PATH),
        str(HOST_FINDMNT_EXECUTABLE_PATH),
        str(HOST_UMOUNT_EXECUTABLE_PATH),
        str(HOST_RUNUSER_EXECUTABLE_PATH),
        sys.executable,
    }:
        raise ValueError("maintenance_executable_invalid")
    command = (arguments[0], "-B", *arguments[1:]) if arguments[0] == sys.executable else arguments
    try:
        result = subprocess.run(
            command, capture_output=True, text=True, timeout=timeout, check=False, env=workbench_host_environment()
        )
    except subprocess.TimeoutExpired as error:
        raise _MaintenanceCommandFailed(
            "maintenance_command_timeout:" + Path(arguments[0]).name, stage=stage, arguments=arguments,
        ) from error
    if result.returncode:
        reason = "maintenance_command_failed:" + Path(arguments[0]).name
        for line in (result.stdout + "\n" + result.stderr).splitlines():
            try:
                record = json.loads(line)
            except ValueError:
                continue
            detail = record.get("reason") if isinstance(record, dict) else None
            if isinstance(detail, str) and re.fullmatch(
                r"(?:candidate|installation|task|workbench)_[a-z0-9_:.-]{1,95}",
                detail,
            ):
                reason += ":" + detail
                break
        raise _MaintenanceCommandFailed(
            reason,
            stage=stage,
            arguments=arguments,
            exit_status=result.returncode,
        )
    return result.stdout


def _installed() -> dict[str, Any]:
    """只消费本次 wrapper 明确绑定并验证的安装记录，不寻找全局实例。"""
    try:
        return _BOUND_INSTALLATION.get().model_dump(mode="json")
    except LookupError:
        raise ValueError("maintenance_installation_binding_required") from None


def _installation(installed: dict[str, Any] | None = None) -> WorkbenchInstallation:
    """在动作边界验证完整安装合同，缺失资源或 Secret 声明直接拒绝。"""
    return WorkbenchInstallation.model_validate(installed if installed is not None else _installed())


def _application_resources(installed: dict[str, Any] | None = None) -> WorkbenchInstanceResources:
    """工作台资源只从同一实例声明派生。"""
    return _installation(installed).application_instance_resources


def _service_units() -> tuple[str, ...]:
    """仅返回当前绑定实例的两个入口单元。"""
    return tuple(unit for _role, unit, _user in _application_resources().services)


def _diagnostic_unit(unit: str) -> bool:
    """错误详情只保留当前实例可识别的工作台或知识单元名称。"""
    application = _application_resources()
    if unit in _service_units() or unit in application.database_units:
        return True
    if unit.startswith(application.evaluation_unit_prefix):
        return (
            re.fullmatch(re.escape(application.evaluation_unit_prefix) + _RUN.pattern + r"\.service", unit) is not None
        )
    if _installation().knowledge_instance_resources is None:
        return False
    try:
        logical = _resources().logical_unit(unit)
    except ValueError:
        return False
    return logical in _DIAGNOSTIC_UNITS or _DIAGNOSTIC_INSTANCE_UNIT.fullmatch(logical) is not None


def _run_application_entry(module: str, *arguments: str, timeout: float, stage: str) -> str:
    """固定模块显式注入受信安装路径；参数和路径作为 argv 传递，不交给 shell。"""
    return _run(*application_entry_arguments(_installation(), module, *arguments), timeout=timeout, stage=stage)


def _optional_resources(installed: dict[str, Any] | None = None) -> KnowledgeInstanceResourcesV1 | None:
    """只有完整安装记录中的显式空绑定可跳过知识组件。"""
    value = installed if installed is not None else _installed()
    if value.get("knowledge_instance_resources", False) is None:
        _installation(value)
        return None
    return _resources(value)


def _resources(installed: dict[str, Any] | None = None) -> KnowledgeInstanceResourcesV1:
    """运维动作只消费所属工作台已登记的实例资源，不从全局名称寻找实例。"""
    return KnowledgeInstanceResourcesV1.from_object(
        (installed if installed is not None else _installed()).get("knowledge_instance_resources"),
    )


def _require_admin_for_start(installed: dict[str, Any]) -> None:
    """工作台入口启用时只读确认管理员已建；缺库、漂移或损坏都阻止启动。"""
    _run_application_entry("admin_readiness", timeout=15, stage="admin_readiness")


def _units(*patterns: str) -> list[str]:
    """只取已载入的项目服务实例，不展开其他项目或尚未实例化的模板。"""
    raw = _run(
        str(HOST_SYSTEMCTL_EXECUTABLE_PATH),
        "list-units",
        "--all",
        "--no-legend",
        "--plain",
        *patterns,
        stage="managed_unit_inventory",
    )
    return [line.split()[0] for line in raw.splitlines() if line.strip()]


def _installed_timer_units() -> list[str]:
    """筛选当前实例的知识任务及应用容量定时器；没有安装定时器时返回空清单。"""
    resources = _optional_resources()
    capacity_timer = _application_resources().capacity_timer.name
    raw = _run(
        str(HOST_SYSTEMCTL_EXECUTABLE_PATH),
        "list-unit-files",
        "--no-legend",
        "--type=timer",
        stage="managed_timer_inventory",
    )
    return [
        unit
        for line in raw.splitlines()
        if line.strip()
        if ((unit := line.split()[0]) == capacity_timer or
            (resources is not None and unit.startswith(resources.managed_unit_prefix)))
        and unit.endswith(".timer")
    ]


def _stop_workbench_and_task_writers() -> None:
    """先停任务与容量定时器，再停入口和全部写任务；保留运行时与持久依赖。"""
    resources = _optional_resources()
    application = _application_resources()
    timers = (_units(resources.managed_unit_prefix + "*.timer", application.capacity_timer.name)
              if resources is not None else _units(application.capacity_timer.name))
    if timers:
        _run(str(HOST_SYSTEMCTL_EXECUTABLE_PATH), "stop", *timers, stage="stop_timers")
    # 到期的清理任务仍需原服务身份及维护通道。先等已领取的操作交回回执，超时也不强杀。
    pending = [timer.removesuffix(".timer") + ".service" for timer in timers
               if resources is not None and timer.startswith(resources.managed_unit_prefix)]
    if pending:
        deadline = time.monotonic() + 60
        while _units("--state=active,activating,deactivating,reloading", *pending):
            if time.monotonic() >= deadline:
                raise RuntimeError("maintenance_scheduled_task_draining")
            time.sleep(0.5)
    _run(str(HOST_SYSTEMCTL_EXECUTABLE_PATH), "stop", *_service_units(), timeout=60, stage="stop_entries")
    tasks = _units(application.capacity_service.name) if resources is None else [
        unit
        for unit in _units(
            resources.managed_unit_prefix + "*.service",
            application.evaluation_unit_prefix + "*.service",
            application.capacity_service.name,
        )
        if unit != resources.unit(KNOWLEDGE_RUNTIME_SERVICE_UNIT_V1)
        and unit not in tuple(resources.unit(unit) for unit in _PERSISTENT)
    ]
    if tasks:
        _run(str(HOST_SYSTEMCTL_EXECUTABLE_PATH), "stop", *tasks, timeout=60, stage="stop_tasks")


def stop() -> None:
    """停工作台、运行时、目标和持久服务；已停目标允许旧运行目录已退役。"""
    resources = _optional_resources()
    _stop_workbench_and_task_writers()
    if resources is None:
        return
    manage_channel("stop", installation=_installation())
    target_output = _run(
        str(HOST_SYSTEMCTL_EXECUTABLE_PATH),
        "show",
        resources.target_unit,
        "--property=ActiveState",
        stage="stop_target_state",
    )
    target_state = systemd_property_value(target_output, "ActiveState")
    if target_state not in {"active", "inactive", "failed"}:
        raise RuntimeError("maintenance_target_state_unavailable")
    installed = _installed()
    run_root = Path(installed["knowledge_root"]) / "runs" / installed["knowledge_run_ref"]
    runtime_mount = Path(resources.isolated_host_path(KNOWLEDGE_RUNTIME_ROOT_PATH, run_root))
    parent_mount = subprocess.run(
        (str(HOST_MOUNTPOINT_EXECUTABLE_PATH), "--quiet", str(runtime_mount)),
        capture_output=True,
        timeout=10,
        check=False,
        env=workbench_host_environment(),
    )
    mount_status = parent_mount.returncode
    if mount_status == 1:
        try:
            _path(str(runtime_mount))
            if not stat.S_ISDIR(run_root.parent.lstat().st_mode):
                raise OSError("runtime_run_parent_invalid")
        except (OSError, ValueError, RuntimeError) as error:
            raise RuntimeError("maintenance_runtime_mount_state_unavailable") from error
        try:
            runtime_mount.lstat()
        except FileNotFoundError:
            mount_status = 32
        except (OSError, RuntimeError) as error:
            raise RuntimeError("maintenance_runtime_mount_state_unavailable") from error
    if mount_status not in (0, 32):
        raise RuntimeError("maintenance_runtime_mount_state_unavailable")
    if mount_status == 0:
        require_persistent_task_mounts_v1(run_root)
    elif target_state == "active":
        raise RuntimeError("maintenance_runtime_mount_missing")
    _run(
        str(HOST_SYSTEMCTL_EXECUTABLE_PATH),
        "stop",
        resources.unit(KNOWLEDGE_RUNTIME_SERVICE_UNIT_V1),
        timeout=60,
        stage="stop_runtime",
    )
    _run(str(HOST_SYSTEMCTL_EXECUTABLE_PATH), "stop", resources.target_unit, stage="stop_target")
    _run(
        str(HOST_SYSTEMCTL_EXECUTABLE_PATH),
        "stop",
        *tuple(resources.unit(unit) for unit in persistent_knowledge_units(_installation())),
        timeout=60,
        stage="stop_persistent_services",
    )


def _start_service_identity(unit: str, *, timeout: float) -> tuple[int, str]:
    """读取本次实际运行身份；自动重启、退出或缺失状态都不能当作初始化仍在进行。"""
    fields = ("Id", "ActiveState", "SubState", "MainPID", "InvocationID")
    raw = _run(str(HOST_SYSTEMCTL_EXECUTABLE_PATH), "show", unit, "--property=" + ",".join(fields), timeout=timeout)
    values = dict(line.split("=", 1) for line in raw.splitlines())
    if (
        set(values) != set(fields)
        or values["Id"] != unit
        or (values["ActiveState"], values["SubState"]) != ("active", "running")
        or not values["MainPID"].isdigit()
        or int(values["MainPID"]) <= 0
        or re.fullmatch(r"[0-9a-f]{32}", values["InvocationID"]) is None
        or values["InvocationID"] == "0" * 32
    ):
        raise ValueError("maintenance_start_process_not_running")
    return int(values["MainPID"]), values["InvocationID"]


def _process_listening_ports(pid: int) -> set[int]:
    """只认当前 MainPID 持有的 TCP 监听 inode，不能借同端口的其他进程证明入口已启动。"""
    root = Path("/proc") / str(pid)
    sockets = set()
    for descriptor in (root / "fd").iterdir():
        try:
            target = descriptor.readlink().as_posix()
        except FileNotFoundError:
            continue  # 探测期间正常关闭的描述符不提供就绪证据。
        match = re.fullmatch(r"socket:\[([0-9]+)\]", target)
        if match:
            sockets.add(match[1])
    ports = set()
    for protocol in ("tcp", "tcp6"):
        try:
            with (root / "net" / protocol).open(encoding="ascii") as stream:
                raw = stream.read(1_048_577)
        except FileNotFoundError:
            if protocol == "tcp6" and root.exists():
                continue
            raise
        if len(raw) > 1_048_576:
            raise ValueError("maintenance_start_listener_inventory_invalid")
        for line in raw.splitlines()[1:]:
            columns = line.split()
            if len(columns) < 10:
                raise ValueError("maintenance_start_listener_inventory_invalid")
            if columns[3] == "0A" and columns[9] in sockets:
                ports.add(int(columns[1].rsplit(":", 1)[1], 16))
    return ports


def _wait_application_started(
    installed: dict[str, Any],
    *,
    backend_only: bool = False,
    deadline: float | None = None,
    expected: dict[str, tuple[int, str]] | None = None,
) -> dict[str, tuple[int, str]]:
    """在同一启动预算内核对原进程的真实监听；后端 lifespan 完成后才允许启动入口。"""
    if deadline is None:
        deadline = time.monotonic() + WORKBENCH_APPLICATION_STARTUP_BUDGET_SECONDS_V1

    def budget() -> float:
        remaining = deadline - time.monotonic()
        if remaining < 0.1:
            raise ValueError("maintenance_start_listener_not_ready")
        return remaining

    application = _application_resources(installed)
    backend, gateway = application.service("backend")[0], application.service("gateway")[0]
    backend_port = application.listen_port
    workbench_port = application.https_listen_port
    required = {backend: {backend_port}}
    if not backend_only:
        required[gateway] = {workbench_port}
    original = {unit: _start_service_identity(unit, timeout=budget()) for unit in required}
    if expected is not None and any(original.get(unit) != identity for unit, identity in expected.items()):
        raise ValueError("maintenance_start_process_changed")
    while True:
        current = {unit: _start_service_identity(unit, timeout=budget()) for unit in required}
        if current != original:
            raise ValueError("maintenance_start_process_changed")
        listening = all(ports <= _process_listening_ports(current[unit][0]) for unit, ports in required.items())
        if listening:
            try:
                # Uvicorn 只在全部 lifespan 启动成功后监听；复用既有无凭据 loopback 存活探针。
                # 非 IPv4 loopback 配置以当前进程的实际监听 inode 为准，不改其网络边界。
                if installed.get("listen_host", "127.0.0.1") in {"127.0.0.1", "0.0.0.0"}:
                    probe_loopback_tcp(port=backend_port, timeout_seconds=min(3.0, budget()))
            except OSError:
                pass
            else:
                after = {unit: _start_service_identity(unit, timeout=budget()) for unit in required}
                if after != original:
                    raise ValueError("maintenance_start_process_changed")
                return original
        time.sleep(min(1.0, budget()))


def _require_gateway_stopped(application: WorkbenchInstanceResources, *, timeout: float = 30) -> None:
    """在剩余查询预算内确认本实例网关已安装且完全停止，不关闭正在服务的入口。"""
    unit = application.service("gateway")[0]
    fields = ("Id", "LoadState", "ActiveState", "SubState", "MainPID")
    raw = _run(
        str(HOST_SYSTEMCTL_EXECUTABLE_PATH), "show", unit, "--property=" + ",".join(fields), timeout=timeout
    )
    values = dict(line.split("=", 1) for line in raw.splitlines())
    if (
        set(values) != set(fields)
        or values["Id"] != unit
        or values["LoadState"] != "loaded"
        or (values["ActiveState"], values["SubState"]) not in {("inactive", "dead"), ("failed", "failed")}
        or values["MainPID"] != "0"
    ):
        raise ValueError("maintenance_backend_only_requires_stopped_gateway")


def manage_evaluation(
    installed: dict[str, Any], action: str, *, selection_file: Path | None = None,
) -> dict[str, object]:
    """显式准备时停止原调度；启用只受理首次轮次，实际结果通过状态入口核验。"""
    resources = _resources(installed)
    timer = resources.unit(_EVALUATION_TIMER)
    service = resources.unit(KNOWLEDGE_MANAGED_UNIT_PREFIX_V1 + InternalDueTaskSetV1.EVALUATION.unit_code + ".service")
    if action == "status":
        component = next((item for item in read_overview(_installation(installed)).components
                          if item.unit == service), None)
        return {"calibration_ready": evaluation_calibration_ready(installed), "timer": timer,
                "required": bool(installed.get("evaluation_required", False)),
                "component": None if component is None else asdict(component)}
    if timer not in _installed_timer_units():
        raise ValueError("maintenance_evaluation_timer_missing")
    if action == "prepare" and selection_file is not None:
        from deploy.workbench_host.evaluation_deployment import prepare_evaluation
        from knowledge_base.evaluation.execution_input import CalibrationSelectionV1

        selection = CalibrationSelectionV1.from_object(loads_strict_json(read_trusted_root_regular_v1(
            selection_file, mode=0o600, maximum_bytes=4096,
        ).decode("utf-8")))
        _run(str(HOST_SYSTEMCTL_EXECUTABLE_PATH), "disable", "--now", timer)
        output = _run(str(HOST_SYSTEMCTL_EXECUTABLE_PATH), "show", "--property=ActiveState", service)
        state = systemd_property_value(output, "ActiveState")
        if state not in {"inactive", "failed"}:
            raise ValueError("maintenance_evaluation_cycle_active")
        return prepare_evaluation(installed, selection)
    if action != "enable":
        raise ValueError("maintenance_evaluation_action_invalid")
    if not evaluation_calibration_ready(installed):
        raise ValueError("maintenance_evaluation_calibration_required")
    require_evaluation_runtime_ready(installed)
    # 轮次可能领到有自身期限的长任务；不能用短 HTTP/CLI 等待预算把正常执行误报成失败。
    _run(str(HOST_SYSTEMCTL_EXECUTABLE_PATH), "start", "--no-block", service)
    _run(str(HOST_SYSTEMCTL_EXECUTABLE_PATH), "enable", "--now", timer)
    return {"action": "enable", "calibration_ready": True, "schedule_enabled": True,
            "first_cycle": "requested", "scope": "scheduler"}


def start(installed: dict[str, Any], *, backend_only: bool = False) -> str:
    """复用依赖和身份检查启动应用；backend_only 临时保留后端，延后入口、定时器和开机授权。"""
    resources = _optional_resources(installed)
    application = _application_resources(installed)
    if not backend_only and installed.get("evaluation_required", False) and not evaluation_calibration_ready(installed):
        # 必选评测在打开入口之前验收；准备失败不能先暴露一个被宣称完整就绪的版本。
        raise ValueError("maintenance_evaluation_calibration_required")
    if not backend_only and installed.get("evaluation_required", False):
        require_evaluation_runtime_ready(installed)
    pending_password = Path(installed["data_root"]) / "workbench-credentials.json"
    if pending_password.exists() or pending_password.is_symlink():
        raise ValueError("maintenance_previous_password_delivery_pending")
    _require_admin_for_start(installed)
    if backend_only:
        _require_gateway_stopped(application)
    timers = _installed_timer_units()
    try:
        if backend_only:
            # 临时验收不保留应用开机授权；正在运行的后端仍可供重复验收，不重启其进程。
            _run(str(HOST_SYSTEMCTL_EXECUTABLE_PATH), "disable", *_service_units())
            if timers:
                _run(str(HOST_SYSTEMCTL_EXECUTABLE_PATH), "disable", "--now", *timers)
        elif resources is not None and resources.unit(_EVALUATION_TIMER) in timers:
            _run(str(HOST_SYSTEMCTL_EXECUTABLE_PATH), "disable", "--now", resources.unit(_EVALUATION_TIMER))
        if resources is not None:
            root = Path(installed["knowledge_root"]) / "runs" / installed["knowledge_run_ref"]
            _run(
                str(HOST_SYSTEMCTL_EXECUTABLE_PATH),
                "start",
                *tuple(resources.unit(unit) for unit in persistent_knowledge_units(_installation(installed))),
                resources.unit(KNOWLEDGE_RUNTIME_SERVICE_UNIT_V1),
                timeout=60,
            )
            require_persistent_task_mounts_v1(root)
            require_application_reconciliation_complete(WorkbenchInstallation.model_validate(installed))
        startup_deadline = time.monotonic() + WORKBENCH_APPLICATION_STARTUP_BUDGET_SECONDS_V1

        def startup_remaining() -> float:
            """服务命令与端口等待共用原截止；后续步骤不重新获得启动预算。"""
            remaining = startup_deadline - time.monotonic()
            if remaining <= 0:
                raise ValueError("maintenance_application_start_timeout")
            return remaining

        if application.capacity_timer.name in timers:
            _run(
                str(HOST_SYSTEMCTL_EXECUTABLE_PATH),
                "start",
                application.capacity_service.name,
                timeout=startup_remaining(),
            )
        _run(
            str(HOST_SYSTEMCTL_EXECUTABLE_PATH),
            "start",
            _application_resources(installed).service("backend")[0],
            timeout=startup_remaining(),
        )
        backend_identity = _wait_application_started(installed, backend_only=True, deadline=startup_deadline)
        if backend_only:
            # 初始化期间若其他操作启动了本实例入口，不能将其误报成内部验收成功。
            _require_gateway_stopped(application, timeout=startup_remaining())
            return "deferred_backend_only"
        _run(
            str(HOST_SYSTEMCTL_EXECUTABLE_PATH),
            "start",
            _application_resources(installed).service("gateway")[0],
            timeout=startup_remaining(),
        )
        if resources is not None:
            manage_channel("start", installation=_installation(installed))
        _wait_application_started(installed, deadline=startup_deadline, expected=backend_identity)
        other_timers = [unit for unit in timers if resources is None or unit != resources.unit(_EVALUATION_TIMER)]
        if other_timers:
            _run(str(HOST_SYSTEMCTL_EXECUTABLE_PATH), "enable", "--now", *other_timers)
        if resources is None:
            evaluation_state = "not_configured"
        elif resources.unit(_EVALUATION_TIMER) not in timers:
            evaluation_state = "not_installed"
        elif not evaluation_calibration_ready(installed):
            evaluation_state = "pending_calibration"
        else:
            try:
                require_evaluation_runtime_ready(installed)
            except ValueError:
                if installed.get("evaluation_required", False):
                    raise
                evaluation_state = "pending_runtime"
            else:
                _run(str(HOST_SYSTEMCTL_EXECUTABLE_PATH), "enable", "--now", resources.unit(_EVALUATION_TIMER))
                evaluation_state = "enabled"
        # 首次引导前的显式 stop 会停止知识 target；成功启动时一并恢复其服务归组和开机授权。
        if resources is not None:
            _run(str(HOST_SYSTEMCTL_EXECUTABLE_PATH), "enable", "--now", resources.target_unit)
        # 显式启动完成后才恢复常驻入口的开机授权，失败不能留下自动启动授权。
        _run(str(HOST_SYSTEMCTL_EXECUTABLE_PATH), "enable", *_service_units())
        return evaluation_state
    except BaseException:
        # 启动失败或操作者中断均须撤销已启动入口；清理完成后继续抛出原异常。
        recovery_error: Exception | None = None
        from collections.abc import Callable

        recovery: tuple[Callable[[], object], ...] = (
            lambda: _run(
                str(HOST_SYSTEMCTL_EXECUTABLE_PATH), "disable", "--now", *_service_units(), *timers, timeout=60
            ),
            lambda: (_run(str(HOST_SYSTEMCTL_EXECUTABLE_PATH), "disable", "--now", resources.target_unit, timeout=60)
                     if resources is not None else None),
            stop,
        )
        for recover in recovery:
            try:
                recover()
            except (ValueError, OSError, RuntimeError, subprocess.SubprocessError) as error:
                recovery_error = error
        if recovery_error is not None:
            raise RuntimeError("maintenance_start_stop_unconfirmed") from recovery_error
        raise


def _containers() -> list[dict[str, Any]]:
    ids = _run(
        str(HOST_DOCKER_EXECUTABLE_PATH), "ps", "--all", "--quiet", "--no-trunc", stage="container_inventory"
    ).split()
    if not ids:
        return []
    if any(re.fullmatch(r"[0-9a-f]{64}", value) is None for value in ids):
        raise ValueError("maintenance_container_inventory_invalid")
    result: list[dict[str, Any]] = json.loads(
        _run(str(HOST_DOCKER_EXECUTABLE_PATH), "inspect", *ids, stage="container_inventory")
    )
    return result


def _owned_run(container: dict[str, Any], root: Path) -> str | None:
    """标签与知识根内的实际 bind 挂载共同判定归属，不能仅凭容器名称删除。"""
    labels = container["Config"].get("Labels") or {}
    runs = set()
    for mount in container["Mounts"]:
        source = Path(mount["Source"])
        if source.is_relative_to(root / "runs"):
            parts = source.relative_to(root / "runs").parts
            if parts and _RUN.fullmatch(parts[0]):
                runs.add(parts[0])
    labelled = labels.get(ISOLATED_KNOWLEDGE_RUN_LABEL)
    task = labels.get("task_code", "")
    direct = labels.get(_DIRECT_TASK_OWNER_LABEL) == _DIRECT_TASK_OWNER_VALUE
    if len(runs) == 1 and (labelled in runs or isinstance(task, str) and task.startswith("kb-") or direct):
        return next(iter(runs))
    return None


def cleanup(
    installed: dict[str, Any],
    *,
    apply: bool,
    assets: list[Path] | None = None,
) -> dict[str, object]:
    """清理本知识根内确定归属的旧 run 及显式失效资产，保留当前 run 和服务单元。"""
    resources = _resources(installed)
    root = _path(installed["knowledge_root"])
    protected = [_path(installed[key]) for key in ("repository_root", "data_root")]
    current = installed["knowledge_run_ref"]
    containers = _containers()
    selected = [
        item
        for item in containers
        if (reference := _owned_run(item, root)) is not None and reference != current
    ]
    candidates = [
        path
        for path in (root / "runs").iterdir()
        if _RUN.fullmatch(path.name) and path.name != current
    ]
    retiring_runs = {path.name for path in candidates}
    network_ids = _run(
        str(HOST_DOCKER_EXECUTABLE_PATH), "network", "ls", "--quiet", "--no-trunc", stage="cleanup_network_inventory"
    ).split()
    networks = (
        json.loads(
            _run(
                str(HOST_DOCKER_EXECUTABLE_PATH), "network", "inspect", *network_ids, stage="cleanup_network_inventory"
            )
        )
        if network_ids
        else []
    )
    networks = [
        item
        for item in networks
        if isinstance(
            reference := (item.get("Labels") or {}).get(ISOLATED_KNOWLEDGE_RUN_LABEL),
            str,
        )
        and reference in retiring_runs
    ]
    selected_ids = {item["Id"] for item in selected}
    if any(set(item.get("Containers") or {}) - selected_ids for item in networks):
        raise ValueError("maintenance_network_has_foreign_references")
    for name in ("service-installation.json", "task-assets.json"):
        record = loads_strict_json(
            read_trusted_root_regular_v1(root / name, mode=0o600, maximum_bytes=65536).decode("utf-8"),
        )
        protected.extend(_record_paths(record))
    protected.extend(Path(mount["Source"]) for item in containers if item not in selected for mount in item["Mounts"])
    extra = []
    for path in assets or []:
        path = _path(str(path))
        if len(path.parts) < 4 or any(path.is_relative_to(p) or p.is_relative_to(path) for p in [root, *protected]):
            raise ValueError("maintenance_asset_still_referenced")
        extra.append(path)
    for path in candidates:
        if path.resolve() != path or path.is_symlink() or path.parent != root / "runs":
            raise ValueError("maintenance_cleanup_path_invalid")
        if any(
            Path(mount["Source"]).is_relative_to(path)
            for item in containers
            if item not in selected
            for mount in item["Mounts"]
        ):
            raise ValueError("maintenance_run_has_foreign_references")
    plan: dict[str, object] = {
        "containers": [item["Id"] for item in selected],
        "networks": [item["Id"] for item in networks],
        "directories": [str(path) for path in [*candidates, *extra]],
        "applied": False,
    }
    if not apply:
        return plan
    before = shutil.disk_usage(root).free
    # 先停止确实绑定旧目录或旧操作的受管单元，避免容器清理后被所属服务重新创建。
    units = set()
    for unit in Path(SYSTEMD_UNIT_ROOT_PATH).glob("lyraflock-*.service"):
        content = unit.read_text(encoding="utf-8")
        if content.startswith(WORKBENCH_MANAGED_FILE_HEADER) and any(
            str(path) in content for path in candidates
        ):
            units.add(unit.name)
    for item in selected:
        reference = (item["Config"].get("Labels") or {}).get("operation_ref", "")
        if _RUN.fullmatch(reference):
            units.update(_units(resources.managed_unit_prefix + "*@" + reference + ".service"))
    if units:
        _run(str(HOST_SYSTEMCTL_EXECUTABLE_PATH), "stop", *sorted(units), timeout=60, stage="cleanup_task_units")
    for item in selected:
        if item["State"]["Running"]:
            _run(
                str(HOST_DOCKER_EXECUTABLE_PATH),
                "stop",
                "--timeout",
                "15",
                item["Id"],
                timeout=30,
                stage="cleanup_containers",
            )
        _run(str(HOST_DOCKER_EXECUTABLE_PATH), "rm", "--volumes", item["Id"], stage="cleanup_containers")
    for item in networks:
        observed = json.loads(
            _run(str(HOST_DOCKER_EXECUTABLE_PATH), "network", "inspect", item["Id"], stage="cleanup_networks")
        )[0]
        if observed.get("Containers") or observed.get("Labels") != item.get("Labels"):
            raise ValueError("maintenance_network_referenced_or_changed")
        _run(str(HOST_DOCKER_EXECUTABLE_PATH), "network", "rm", item["Id"], stage="cleanup_networks")
    mounts = json.loads(
        _run(
            str(HOST_FINDMNT_EXECUTABLE_PATH), "--json", "--list", "--output", "TARGET", stage="cleanup_mount_inventory"
        )
    )["filesystems"]
    for path in [*candidates, *extra]:
        # 全部挂载先解除再删除；真实挂载点不得穿透到共享源目录。
        nested = sorted(
            (Path(item["target"]) for item in mounts if Path(item["target"]).is_relative_to(path)),
            key=lambda value: len(value.parts),
            reverse=True,
        )
        for mounted in nested:
            _run(str(HOST_UMOUNT_EXECUTABLE_PATH), "--", str(mounted), stage="cleanup_mounts")
        for unit in Path(SYSTEMD_UNIT_ROOT_PATH).glob("*.mount"):
            content = unit.read_text(encoding="utf-8")
            if not content.startswith(WORKBENCH_MANAGED_FILE_HEADER):
                continue
            where = next((line[6:] for line in content.splitlines() if line.startswith("Where=")), None)
            if where is not None and Path(where).is_relative_to(path):
                _run(str(HOST_SYSTEMCTL_EXECUTABLE_PATH), "disable", "--now", unit.name, stage="cleanup_mount_units")
                unit.unlink()
        if path.resolve() != path:
            raise ValueError("maintenance_cleanup_path_changed")
        shutil.rmtree(path)
    _run(str(HOST_SYSTEMCTL_EXECUTABLE_PATH), "daemon-reload", stage="cleanup_reload_units")
    plan.update(applied=True, available_bytes_reclaimed=max(0, shutil.disk_usage(root).free - before))
    return plan


def _private_password_parent_identity(path: Path) -> tuple[int, int]:
    """停服前验证交付目录的 root 祖先链和 0700 权限，记录目录身份供交付时复核。"""
    try:
        with open_trusted_root_parent_v1(path) as (parent, _leaf):
            info = os.fstat(parent.descriptor)
            if stat.S_IMODE(info.st_mode) != 0o700:
                raise ValueError("maintenance_private_password_directory_invalid")
            return info.st_dev, info.st_ino
    except OSError as error:
        raise ValueError("maintenance_private_password_directory_invalid") from error


def _deliver_workbench_credentials(
    pending: Path, target: Path, *, directory_identity: tuple[int, int], allow_existing_matching: bool = False
) -> None:
    """只复制当前专用账户的私有凭据；外部副本与目录完整落盘后才删除待交付文件。"""
    source = os.open(pending, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    try:
        info = os.fstat(source)
        if (
            not stat.S_ISREG(info.st_mode)
            or info.st_nlink != 1
            or stat.S_IMODE(info.st_mode) != 0o600
            or info.st_uid != _application_resources().backend_uid
            or not 1 <= info.st_size <= 4096
        ):
            raise ValueError("maintenance_pending_password_identity_invalid")
        content = os.read(source, 4097)
        if (
            len(content) != info.st_size
            or not same_file_snapshot_v1(os.fstat(source), info)
            or not same_file_snapshot_v1(pending.lstat(), info)
        ):
            raise ValueError("maintenance_pending_password_identity_invalid")
        with open_trusted_root_parent_v1(target) as (parent, leaf):
            parent_info = os.fstat(parent.descriptor)
            if (parent_info.st_dev, parent_info.st_ino) != directory_identity or stat.S_IMODE(
                parent_info.st_mode
            ) != 0o700:
                raise ValueError("maintenance_private_password_directory_invalid")
            try:
                descriptor = os.open(
                    leaf, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600, dir_fd=parent.descriptor
                )
            except FileExistsError:
                if not allow_existing_matching:
                    raise
                # 崩溃可能发生在外部文件同步后、内部名字删除前；只接受同一私有文件的原样重试。
                existing = os.open(leaf, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=parent.descriptor)
                try:
                    target_info = os.fstat(existing)
                    if (
                        not stat.S_ISREG(target_info.st_mode)
                        or target_info.st_nlink != 1
                        or target_info.st_uid != 0
                        or stat.S_IMODE(target_info.st_mode) != 0o600
                        or target_info.st_size != len(content)
                        or not secrets.compare_digest(os.read(existing, len(content) + 1), content)
                        or not same_file_snapshot_v1(os.fstat(existing), target_info)
                        or not same_file_snapshot_v1(
                            os.stat(leaf, dir_fd=parent.descriptor, follow_symlinks=False), target_info
                        )
                    ):
                        raise ValueError("maintenance_password_target_exists")
                    # 上次可能在写满后、文件 fsync 前中断；重试仍须先持久化这份已匹配的字节。
                    os.fsync(existing)
                    if not same_file_snapshot_v1(os.fstat(existing), target_info) or not same_file_snapshot_v1(
                        os.stat(leaf, dir_fd=parent.descriptor, follow_symlinks=False), target_info
                    ):
                        raise ValueError("maintenance_password_target_exists")
                finally:
                    os.close(existing)
            else:
                with os.fdopen(descriptor, "wb") as stream:
                    os.fchmod(stream.fileno(), 0o600)
                    stream.write(content)
                    stream.flush()
                    os.fsync(stream.fileno())
            verify_trusted_root_directory_v1(parent)
            os.fsync(parent.descriptor)
        if not same_file_snapshot_v1(pending.lstat(), info):
            raise ValueError("maintenance_pending_password_identity_invalid")
        # 外部副本及其目录已经落盘。删除内部名字是最后一步；崩溃后若名字重现，仍会阻止启动。
        pending.unlink()
    finally:
        os.close(source)


def _require_bootstrap_stopped(installed: dict[str, Any]) -> None:
    """首次建账户前后确认本实例服务、任务及归属容器均已停止。"""
    resources = _optional_resources(installed)
    units = _service_units()
    if resources is not None:
        dynamic = _units(
            resources.managed_unit_prefix + "*.timer",
            resources.managed_unit_prefix + "*.service",
            _application_resources().evaluation_unit_prefix + "*.service",
        )
        units += (
            *(resources.unit(unit) for unit in persistent_knowledge_units(_installation(installed))),
            resources.unit(KNOWLEDGE_RUNTIME_SERVICE_UNIT_V1), resources.target_unit, *dynamic,
        )
    for unit in units:
        state = _run(
            str(HOST_SYSTEMCTL_EXECUTABLE_PATH),
            "show",
            unit,
            "--property=ActiveState",
            stage="bootstrap_stop_state",
        )
        if systemd_property_value(state, "ActiveState") != "inactive":
            raise ValueError("maintenance_bootstrap_services_not_stopped")
    if resources is None:
        return
    try:
        _require_rebuild_containers_stopped(Path(installed["knowledge_root"]), installed["knowledge_run_ref"])
    except ValueError as error:
        raise ValueError("maintenance_bootstrap_containers_not_stopped") from error


def bootstrap_admin(
    installed: dict[str, Any], *, admin_username: str, department_ref: str, password_file: Path
) -> dict[str, object]:
    """以专用账户生成首次凭据，交付失败可复用同一待交付文件重试。"""
    if not workbench_username_valid_v1(admin_username):
        raise ValueError("maintenance_admin_username_invalid")
    from agent_contracts.foundation.references import is_wire_safe_reference

    if not is_wire_safe_reference(department_ref):
        raise ValueError("maintenance_admin_department_invalid")
    data_root = _path(installed["data_root"])
    pending = data_root / "workbench-credentials.json"
    pending_exists = pending.exists() or pending.is_symlink()
    if (
        not password_file.is_absolute()
        or password_file.is_symlink()
        or password_file.parent.resolve() != password_file.parent
        or (password_file.exists() and not pending_exists)
    ):
        raise ValueError("maintenance_private_password_target_invalid")
    for parent in (installed["repository_root"], installed.get("knowledge_root"), str(data_root)):
        if parent is not None and password_file.is_relative_to(_path(parent)):
            raise ValueError("maintenance_password_target_must_be_external")
    directory_identity = _private_password_parent_identity(password_file)
    _require_bootstrap_stopped(installed)
    _run_application_entry(
        "bootstrap_admin",
        "--admin-username",
        admin_username,
        "--admin-department-ref",
        department_ref,
        timeout=60,
        stage="bootstrap_workbench_account",
    )
    _require_bootstrap_stopped(installed)
    _deliver_workbench_credentials(
        pending, password_file, directory_identity=directory_identity, allow_existing_matching=True
    )
    return {
        "state": "credentials_delivered",
        "password_file": str(password_file),
        "admin_username": admin_username,
        "services_started": False,
    }


def _require_rebuild_containers_stopped(root: Path, run_ref: str) -> None:
    """合并当前 run 与直启任务标签；只对归属当前 run 的容器核对终态。"""
    ids: list[str] = []
    for selector in (
        f"label={ISOLATED_KNOWLEDGE_RUN_LABEL}={run_ref}",
        f"label={_DIRECT_TASK_OWNER_LABEL}={_DIRECT_TASK_OWNER_VALUE}",
    ):
        filtered = _run(
            str(HOST_DOCKER_EXECUTABLE_PATH),
            "ps",
            "--all",
            "--quiet",
            "--no-trunc",
            "--filter",
            selector,
            stage="rebuild_container_inventory",
        ).split()
        if any(re.fullmatch(r"[0-9a-f]{64}", value) is None for value in filtered) or len(set(filtered)) != len(
            filtered
        ):
            raise ValueError("maintenance_rebuild_container_inventory_invalid")
        ids.extend(identity for identity in filtered if identity not in ids)
    if not ids:
        return
    records = json.loads(_run(str(HOST_DOCKER_EXECUTABLE_PATH), "inspect", *ids, stage="rebuild_container_inventory"))
    if not isinstance(records, list) or len(records) != len(ids):
        raise ValueError("maintenance_rebuild_container_inventory_invalid")
    seen: set[str] = set()
    for container in records:
        if not isinstance(container, dict):
            raise ValueError("maintenance_rebuild_container_inventory_invalid")
        identity = container.get("Id")
        if identity not in ids or identity in seen:
            raise ValueError("maintenance_rebuild_container_inventory_invalid")
        seen.add(identity)
        labels = container.get("Config", {}).get("Labels") or {}
        labelled = labels.get(ISOLATED_KNOWLEDGE_RUN_LABEL) == run_ref
        direct = labels.get(_DIRECT_TASK_OWNER_LABEL) == _DIRECT_TASK_OWNER_VALUE
        if not labelled and not direct:
            raise ValueError("maintenance_rebuild_container_inventory_invalid")
        if _owned_run(container, root) != run_ref:
            current_mount = any(
                Path(mount["Source"]).is_relative_to(root / "runs" / run_ref) for mount in container["Mounts"]
            )
            if labelled or current_mount:
                raise ValueError("maintenance_rebuild_container_inventory_invalid")
            continue
        running = container.get("State", {}).get("Running")
        if type(running) is not bool or running:
            raise ValueError("maintenance_rebuild_container_running_or_unknown")


def _add_diagnostic_arguments(parser: argparse.ArgumentParser) -> None:
    """仅为日志读取动作登记筛选参数，维护动作不接受无关诊断字段。"""

    parser.add_argument("--since", type=datetime.fromisoformat)
    parser.add_argument("--until", type=datetime.fromisoformat)
    parser.add_argument("--source")
    parser.add_argument("--level")
    parser.add_argument("--state", help="按事件结果筛选，如 failed、rejected 或 cancelled。")
    parser.add_argument("--operation-ref")
    parser.add_argument("--trace-id", help="原请求追踪标识；可与 --agent-task-ref 联合查询请求与任务日志。")
    parser.add_argument("--task-ref", help="知识 worker 任务或发件箱 UUIDv7。")
    parser.add_argument("--agent-task-ref", help="业务 Agent task_... 执行引用。")
    parser.add_argument("--cursor")
    parser.add_argument("--direction", choices=("older", "newer"), default="older")
    parser.add_argument("--limit", type=int, default=500)


def _build_parser() -> argparse.ArgumentParser:
    """为宿主维护动作登记各自的参数和帮助。"""

    parser = _MaintenanceArgumentParser(description=__doc__)
    actions = parser.add_subparsers(dest="action", required=True)
    actions.add_parser("status")
    knowledge = actions.add_parser("knowledge", help="在停机窗口切换本实例的知识服务")
    change = knowledge.add_mutually_exclusive_group(required=True)
    change.add_argument("--prepare", type=Path, metavar="知识配置", help="准备同版本知识资源，暂不切换")
    knowledge.add_argument("--task-assets", type=Path, help="准备知识服务所需的离线资产")
    change.add_argument("--enable", type=Path, metavar="知识安装根", help="接入已准备的本实例知识目录")
    change.add_argument("--disable", action="store_true", help="保留数据与权限并停用知识访问")
    knowledge.add_argument("--confirm", action="store_true", help="确认执行；缺省仅预览")
    evaluation = actions.add_parser("evaluation", help="准备并核验开发评测部署")
    evaluation_actions = evaluation.add_subparsers(dest="evaluation_action", required=True)
    evaluation_actions.add_parser("status")
    preparation = evaluation_actions.add_parser("prepare")
    preparation.add_argument("--selection-file", type=Path, required=True,
                             help="root 持有的冻结开发集四字段 JSON，权限 0600")
    evaluation_actions.add_parser("enable")
    ocr_storage = actions.add_parser("ocr-storage", help="盘点 OCR 逻辑清理与独立物理退休")
    ocr_storage.add_argument("--retire", action="store_true", help="停机独占重写 OCR 关系并验证在线 WAL 退休")
    ocr_storage.add_argument("--operation-ref", help="物理退休的 UUIDv7 引用；同一次失败续接使用原引用")
    for name in ("logs", "export"):
        _add_diagnostic_arguments(actions.add_parser(name))
    start_parser = actions.add_parser("start")
    start_parser.add_argument(
        "--backend-only", action="store_true", help="临时启动后端供内部验收，保持 HTTPS 入口和定时器停用"
    )
    for name in ("stop", "restart"):
        actions.add_parser(name)
    database = actions.add_parser("database", help="管理数据库 SSH 回环通道")
    database.add_argument("database_action", choices=("install", "start", "stop", "status", "logs", "remove"))
    from deploy.cli_catalog import COMMAND_DESCRIPTIONS

    for family, action_field, summary in (
        ("model", "model_action", "管理本实例模型档位与修订"),
        ("plugins", "plugin_action", "管理本实例插件配置与生命周期"),
    ):
        group = actions.add_parser(family, help=summary)
        commands = group.add_subparsers(dest=action_field, required=True)
        for spec in COMMAND_DESCRIPTIONS:
            if spec.operator_path[:1] != (family,):
                continue
            command = commands.add_parser(spec.operator_path[1], help=spec.help.summary)
            for argument in spec.arguments:
                # 安装入口已固定实例，只投影动作参数，不开放重新选择实例的选项。
                if argument.dest not in {"profile", "deployment_root", "runtime_root"}:
                    argument.add_to_parser(command, operator=True)
    bootstrap_parser = actions.add_parser(
        "bootstrap-admin", help="首次创建管理员并将随机密码交付至私有文件"
    )
    bootstrap_parser.add_argument("--admin-username", required=True)
    bootstrap_parser.add_argument("--admin-department-ref", required=True)
    bootstrap_parser.add_argument("--password-file", type=Path, required=True)
    cleanup_parser = actions.add_parser("cleanup-stale")
    cleanup_parser.add_argument("--apply", action="store_true", help="重新盘点并清理本实例的旧 run 与显式失效资产")
    cleanup_parser.add_argument("--remove-asset", type=Path, action="append", default=[])
    return parser


def _diagnostic_query(arguments: argparse.Namespace) -> RuntimeLogQueryV1:
    """只从 logs/export 子命令形成共享诊断查询合同。"""

    return RuntimeLogQueryV1(**{field.name: getattr(arguments, field.name) for field in fields(RuntimeLogQueryV1)})


def main(*, installation_file: Path) -> int:
    """命令执行统一要求 Linux root；诊断与网页使用同一有界合同，清理默认显示具体计划。"""
    args = _build_parser().parse_args()
    binding = None
    try:
        if sys.platform != "linux" or os.geteuid() != 0:
            raise ValueError("maintenance_root_linux_required")
        installation = load_bound_installation(installation_file)
        if (installation.knowledge_instance_resources is None
                and args.action in {"evaluation", "database", "cleanup-stale"}):
            raise ValueError("maintenance_knowledge_not_configured")
        binding = _BOUND_INSTALLATION.set(installation)
        if args.action == "knowledge":
            from deploy.workbench_host.knowledge_binding import switch_knowledge
            if args.confirm:
                _require_bootstrap_stopped(_installed())
            change = switch_knowledge(installation, root=args.enable, confirm=args.confirm,
                                      prepare=args.prepare, assets=args.task_assets)
            print(json.dumps(change, ensure_ascii=False))
            return 0
        if args.action == "model":
            from deploy.model_configuration import execute_model_command
            from deploy.workbench_host.model_configuration import manage_models

            result = execute_model_command(
                args.model_action, args, lambda payload: manage_models(installation, args.model_action, payload),
            )
            print(json.dumps(result, ensure_ascii=False, indent=2))
            exit_code = result.get("exit_code")
            return exit_code if type(exit_code) is int else 2
        if args.action == "ocr-storage":
            from deploy.workbench_host.ocr_storage import inspect_ocr_storage

            print(json.dumps(asyncio.run(inspect_ocr_storage(installation, retire=args.retire,
                operation_ref=args.operation_ref)), ensure_ascii=False, indent=2))
            return 0
        if args.action == "plugins":
            from agent_contracts.plugins.management import PLUGIN_TRANSITION_COMMANDS, invalid_plugin_configuration
            from deploy.plugin_management import plugin_configuration_payload, plugin_transition_arguments
            from deploy.workbench_host.plugin_management import manage_plugins, transition_plugins

            if args.plugin_action in PLUGIN_TRANSITION_COMMANDS:
                from deploy.control_plane.local_io import SubprocessCommandRunner

                result = transition_plugins(installation, args.plugin_action,
                    runner=SubprocessCommandRunner(control_environment=workbench_host_environment()),
                    arguments=plugin_transition_arguments(args), preview=args.preview)
            else:
                operation_id = getattr(args, "operation_id", None)
                try:
                    payload = plugin_configuration_payload(getattr(args, "configuration_file", None))
                except (OSError, ValueError):
                    result = invalid_plugin_configuration(args.plugin_action, operation_id)
                else:
                    result = manage_plugins(
                        installation, args.plugin_action, plugin_id=getattr(args, "plugin_id", None),
                        operation_id=operation_id, configuration_json=payload,
                    )
            print(json.dumps(result, ensure_ascii=False, indent=2))
            exit_code = result.get("exit_code")
            return exit_code if type(exit_code) is int else 2
        if args.action == "status":
            result = asdict(read_overview(installation))
        elif args.action in {"logs", "export"}:
            query = _diagnostic_query(args)
            if args.action == "logs":
                result = asdict(read_events(installation, query))
            else:
                deadline = time.monotonic() + 5
                result = asdict(
                    RuntimeDiagnosticExportV1(
                        read_overview(installation, deadline=deadline),
                        read_events(installation, query, deadline=deadline),
                    )
                )
        else:
            installed = _installed()
            if args.action == "evaluation":
                result = manage_evaluation(installed, args.evaluation_action,
                                           selection_file=getattr(args, "selection_file", None))
            elif args.action == "cleanup-stale":
                result = cleanup(installed, apply=args.apply, assets=args.remove_asset)
            elif args.action == "database":
                if args.database_action == "install":
                    from deploy.workbench_host.install_linux import install_database_channel

                    install_database_channel(WorkbenchInstallation.model_validate(installed))
                    _run(str(HOST_SYSTEMCTL_EXECUTABLE_PATH), "daemon-reload")
                    result = {"action": "install", "units": installation.application_instance_resources.database_units}
                else:
                    result = manage_channel(args.database_action, installation=installation)
            elif args.action == "bootstrap-admin":
                result = bootstrap_admin(
                    installed,
                    admin_username=args.admin_username,
                    department_ref=args.admin_department_ref,
                    password_file=args.password_file,
                )
            else:
                if args.action in {"stop", "restart"}:
                    stop()
                evaluation_timer = None
                if args.action in {"start", "restart"}:
                    evaluation_timer = start(installed, backend_only=args.action == "start" and args.backend_only)
                result = asdict(read_overview(installation))
                if evaluation_timer is not None:
                    result["startup_scope"] = (
                        "backend_only" if evaluation_timer == "deferred_backend_only" else "complete"
                    )
                    result["evaluation_timer"] = evaluation_timer
                    result["evaluation_timer_message"] = {
                        "deferred_backend_only": (
                            "后端已临时启动供内部验收；HTTPS 入口、定时器和应用开机授权待普通 start 完成。"
                        ),
                        "enabled": "评测定时器已启用，后续到期任务可按计划运行。",
                        "pending_calibration": ("核心服务已就绪；可选自动评测待初始化，"
                                                "请通过 evaluation prepare 和 enable 完成准备。"),
                        "pending_runtime": "核心服务已就绪；可选自动评测待完成独立暂存库部署及消费者登记。",
                        "not_configured": "知识服务未启用，无需评测定时器。",
                        "not_installed": "未安装评测定时器；请检查当前知识任务资产。",
                    }[evaluation_timer]
        print(json.dumps(result, default=lambda value: value.isoformat(), ensure_ascii=False, indent=2))
        return 0
    except (ValueError, OSError, RuntimeError, subprocess.SubprocessError) as error:
        return report_maintenance_failure(error)
    finally:
        if binding is not None:
            _BOUND_INSTALLATION.reset(binding)


def report_maintenance_failure(error: Exception) -> int:
    """输出宿主管理的脱敏失败原因及原命令阶段，供固定入口共用。"""
    from agent_contracts.observability.failure_location import write_failure_location_v1

    write_failure_location_v1(error)
    reason = str(error)
    if re.fullmatch(r"[a-z][a-z0-9_:.-]{1,127}", reason) is None:
        reason = "host_maintenance_failed"
    messages = {
        "maintenance_knowledge_binding_invalid": "仅可接入本实例、同一版本且已通过准备的知识服务。",
        "maintenance_knowledge_pending": "请先处理排队、运行和待补答任务，再停止工作台并执行切换。",
        "maintenance_knowledge_action_invalid": "请核对当前知识服务状态与必需评测策略。",
        "maintenance_application_reconciliation_required": (
            "原应用维护任务尚未完成对账；请在原安装身份下恢复删除任务，再启动工作台。"
        ),
        "maintenance_owner_invalid": ("持久维护账本的身份或内容无法安全核验；请核对原记录，当前操作已停止。"),
        "maintenance_root_linux_required": "此命令须在 Linux 宿主上以 root 执行。",
        "maintenance_private_password_target_invalid": (
            "密码交付文件须使用仓库外的规范绝对路径和真实父目录；"
            "首次交付要求目标不存在，待交付重试仅接受已核验的同一私有文件。"
        ),
        "maintenance_start_stop_unconfirmed": (
            "启动失败，后续停服也未确认完成；请保持实例隔离并核对两个入口及任务的实际进程。"
        ),
        "maintenance_backend_only_requires_stopped_gateway": (
            "内部验收要求本实例 HTTPS 网关已完全停止且安装身份有效；请核对本实例 status 后重试。"
        ),
        "maintenance_start_listener_not_ready": (
            "应用或 HTTPS 入口未在原启动时限内开始监听；已执行停服，请用 logs 核对依赖初始化原因。"
        ),
        "maintenance_start_process_not_running": (
            "应用或 HTTPS 进程在初始化时退出或正在自动重启；已执行停服，请用 logs 定位启动失败原因。"
        ),
        "maintenance_start_process_changed": (
            "应用或 HTTPS 进程在启动确认期间被替换；已执行停服，请核对本次服务与进程身份。"
        ),
        "maintenance_private_password_directory_invalid": (
            "密码交付目录须由 root 独占并设为 0700；请核对目录权限及其是否被替换。"
        ),
        "maintenance_bootstrap_services_not_stopped": (
            "首次管理员引导要求本实例全部受管服务、任务和定时器处于停止状态；请先执行 stop 并核对状态。"
        ),
        "maintenance_bootstrap_containers_not_stopped": (
            "首次管理员引导要求当前知识实例的归属容器均已停止；请核对本次 run 的任务及残留容器。"
        ),
        "maintenance_pending_password_identity_invalid": (
            "内部待交付凭据的文件身份或权限不符合要求；请保持停服并核对原文件和账户，不要重新生成凭据。"
        ),
        "maintenance_password_target_must_be_external": "密码交付文件不能放在源码、知识数据或工作台数据目录内。",
        "maintenance_previous_password_delivery_pending": (
            "已有待交付的工作台密码文件，请保持停服，使用原参数重试 bootstrap-admin；账户和文件核验通过后才会交付。"
        ),
        "workbench_admin_not_initialized": "工作台尚无有效的平台管理员；请通过 bootstrap-admin 完成首次账户引导。",
        "workbench_admin_readiness_unavailable": (
            "管理员状态核对未完成；请检查账户库、安装绑定和读取权限，恢复后重试。"
        ),
        "maintenance_admin_username_invalid": "管理员账户名须为 1 至 64 个可显示字符，首尾不能有空格。",
        "maintenance_password_target_exists": (
            "交付目标已存在且与待交付凭据不一致；请选择空目标并保留原文件以供核对。"
        ),
        "maintenance_evaluation_calibration_required": (
            "评测部署尚未就绪。请先用 evaluation prepare 完成当前制品的开发集校准，再核验并启用调度。"),
        "maintenance_evaluation_candidate_invalid": "评测候选声明不完整，请核对当前安装制品。",
        "maintenance_evaluation_runtime_unavailable": (
            "评测暂存库尚未就绪。请按独立评测 PostgreSQL 部署流程完成安装、消费者登记及恢复/容量定时器核验，"
            "再启用调度。"),
        "maintenance_scheduled_task_draining": (
            "定时调度已暂停，仍有知识维护任务未结束。服务尚未停止，请等待任务完成后重试 stop。"
        ),
        "maintenance_knowledge_not_configured": "本实例没有启用知识服务。",
        "maintenance_evaluation_timer_missing": "当前实例缺少评测调度单元，请补齐知识任务安装。",
        "maintenance_evaluation_cycle_active": "原评测轮次尚未结束；调度已暂停，请等待原轮次完成后再准备校准。",
        "maintenance_evaluation_action_invalid": "评测部署动作无效，请使用 status、prepare 或 enable。",
        "maintenance_evaluation_image_identity_invalid": "已安装的镜像绑定记录缺少有效摘要，请核对绑定发布物。",
    }
    command_failure = error if isinstance(error, _MaintenanceCommandFailed) else error.__cause__
    message = messages.get(reason.rsplit(":", 1)[-1])
    if message is None:
        if isinstance(command_failure, _MaintenanceCommandFailed):
            message = (
                "受管命令等待超时，原动作结果尚未确认；请按阶段和动作核对实际状态，再决定是否接续。"
                if str(command_failure).startswith("maintenance_command_timeout:")
                else "受管命令执行失败，请按阶段和动作核对对应服务或安装状态；确认停服和资源归属后再继续。"
            )
        else:
            message = "宿主管理未完成，请根据 reason 错误码检查对应安装或运行状态。"
    if reason.endswith(":workbench_bootstrap_account_exists"):
        message = "管理员已存在，且没有待交付凭据；请使用现有账户或受管改密入口，勿重新初始化。"
    if reason.endswith(":workbench_bootstrap_account_mismatch"):
        message = "待交付凭据与当前管理员不匹配；已保留文件且未覆盖账户，请核对账户变更历史。"
    if reason.endswith(":workbench_bootstrap_pending_identity_mismatch"):
        message = "已有待交付凭据属于另一管理员名称；请使用原名称重试交付。"
    failure: dict[str, object] = {"state": "incomplete", "reason": reason, "message": message}
    if isinstance(command_failure, _MaintenanceCommandFailed):
        failure.update(command_failure.location)
    print(json.dumps(failure, ensure_ascii=False), file=sys.stderr)
    return 1


if __name__ == "__main__":
    raise SystemExit(report_maintenance_failure(ValueError("maintenance_installation_binding_required")))
