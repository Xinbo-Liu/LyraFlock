"""核对原生工作台服务的安装身份与实时进程归属。"""


from __future__ import annotations

import pwd
import subprocess
from collections.abc import Callable
from dataclasses import asdict
from pathlib import Path

from agent_contracts.deployment.native_application import NativeApplicationProcessV1, NativeApplicationRuntimeBindingV1
from app.composition.workbench.installation import WorkbenchInstallation
from knowledge_base.adapters.governance.application_binding import (
    BoundApplicationRuntimeV1,
)


def _run(arguments: tuple[str, ...], budget: Callable[[], float]) -> str:
    """无 shell 执行固定 systemd 操作，调用和状态回读共享原剩余时间。"""
    result = subprocess.run(
        ("/usr/bin/systemctl", *arguments),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="strict",
        timeout=budget(),
        check=False,
        env={"PATH": "/usr/sbin:/usr/bin:/sbin:/bin", "LANG": "C.UTF-8"},
    )
    if result.returncode != 0 or result.stderr or len(result.stdout.encode()) > 65_536:
        raise ValueError("workbench_service_control_failed")
    return result.stdout


def inspect_services_v1(
    binding: BoundApplicationRuntimeV1, *, installation: WorkbenchInstallation, budget: Callable[[], float]
) -> dict[str, object]:
    """核原单元文件、有效账户、无额外覆盖和实际 cgroup；退出必须没有残留进程。"""
    installed = binding.installation
    if not isinstance(installed, NativeApplicationRuntimeBindingV1):
        raise ValueError("workbench_native_installation_required")
    fields = (
        "Id",
        "LoadState",
        "ActiveState",
        "SubState",
        "MainPID",
        "ControlPID",
        "ControlGroup",
        "InvocationID",
        "FragmentPath",
        "DropInPaths",
        "NeedDaemonReload",
        "User",
        "Group",
        "KillMode",
        "StandardOutput",
        "StandardError",
        "LogNamespace",
    )
    result: dict[str, object] = {}
    for service in installed.services:
        raw = _run(("show", service.unit_name, "--property=" + ",".join(fields)), budget)
        observed = dict(line.split("=", 1) for line in raw.splitlines())
        account = pwd.getpwuid(service.uid)
        if (
            set(observed) != set(fields)
            or observed["Id"] != service.unit_name
            or observed["LoadState"] != "loaded"
            or observed["FragmentPath"] != service.unit_file
            or observed["DropInPaths"]
            or observed["NeedDaemonReload"] != "no"
            or observed["User"] != account.pw_name
            or observed["Group"] != account.pw_name
            or account.pw_gid != service.gid
            or observed["KillMode"] != "control-group"
            or (observed["StandardOutput"], observed["StandardError"]) != ("journal", "journal")
            or observed["LogNamespace"] != installation.application_instance_resources.journal_namespace
        ):
            raise ValueError("workbench_service_configuration_changed")
        running = (observed["ActiveState"], observed["SubState"]) == ("active", "running")
        stopped = (observed["ActiveState"], observed["SubState"]) in {("inactive", "dead"), ("failed", "failed")}
        if not running and not stopped:
            raise ValueError("workbench_service_transition_pending")
        pid = int(observed["MainPID"])
        group = observed["ControlGroup"]
        pids: set[int] = set()
        expected_group = "/system.slice/" + service.unit_name
        if group not in {"", expected_group}:
            raise ValueError("workbench_service_cgroup_changed")
        directory = Path("/sys/fs/cgroup") / expected_group.removeprefix("/")
        if directory.exists():
            for member in directory.glob("**/cgroup.procs"):
                pids.update(int(value) for value in member.read_text(encoding="ascii").splitlines())
        if stopped and (pid != 0 or observed["ControlPID"] != "0" or pids):
            raise ValueError("workbench_service_process_remaining")
        if running and (pid not in pids or Path(f"/proc/{pid}").stat().st_uid != service.uid):
            raise ValueError("workbench_service_process_identity_invalid")
        result[service.service_code] = asdict(
            NativeApplicationProcessV1(
                service.service_code,
                service.unit_name,
                observed["InvocationID"],
                installed.service_configuration_digest(service.service_code),
                "running" if running else "exited",
                pid,
            )
        )
    return result
