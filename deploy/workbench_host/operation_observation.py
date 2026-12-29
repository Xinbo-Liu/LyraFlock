"""读取固定后台单元的运行观察和脱敏日志；不替代 PG 的业务裁决。"""

from __future__ import annotations

import re
import subprocess
from typing import Literal

from agent_contracts.deployment.runtime_layout import (
    HOST_JOURNALCTL_EXECUTABLE_PATH,
    HOST_SYSTEMCTL_EXECUTABLE_PATH,
)
from agent_contracts.foundation.strict_json import loads_strict_json
from agent_contracts.observability.failure_location import is_failure_location_record_v1
from app.composition.workbench.application_resources import workbench_host_environment
from business_workbench.operation_contracts import FailurePosition, OperationExecution


def inspect_fixed_unit(unit: str, *, shared_maintenance: bool, journal_namespace: str) -> OperationExecution:
    """固定 root 入口读取所选单元；坏行不阻断后续诊断，journal 原文和异常正文不进入页面。"""
    scope: Literal["operation", "maintenance"] = "maintenance" if shared_maintenance else "operation"
    show = subprocess.run(
        (
            str(HOST_SYSTEMCTL_EXECUTABLE_PATH),
            "show",
            unit,
            "--property=ActiveState,Result,InvocationID,ExecMainStartTimestampMonotonic",
        ),
        capture_output=True,
        text=True,
        timeout=2,
        check=False,
        env=workbench_host_environment(),
    )
    if show.returncode:
        return OperationExecution(scope=scope, state="unknown", reason="background_observation_unavailable")
    fields = dict(line.split("=", 1) for line in show.stdout.splitlines() if "=" in line)
    active = fields.get("ActiveState")
    if active in {"active", "activating", "deactivating", "reloading"}:
        return OperationExecution(scope=scope, state="active")
    if active != "failed":
        # 回收后的默认时间不证明尚未执行；原操作受理情况仍由数据库裁决。
        result = OperationExecution(
            scope=scope,
            state=("unknown" if fields.get("ExecMainStartTimestampMonotonic") in {None, "0"} else "stopped"),
        )
    else:
        result = OperationExecution(scope=scope, state="failed", reason="background_execution_failed")
    invocation = fields.get("InvocationID", "")
    if not invocation:
        # 已退出单元可能被 systemd 回收；操作与共享维护均只查最后一次调用。
        latest = subprocess.run(
            (
                str(HOST_JOURNALCTL_EXECUTABLE_PATH),
                "--namespace=" + journal_namespace,
                "--no-pager",
                "--output=json",
                "-n",
                "1",
                "--output-fields=_SYSTEMD_INVOCATION_ID",
                "_SYSTEMD_UNIT=" + unit,
            ),
            capture_output=True,
            text=True,
            timeout=2,
            check=False,
            env=workbench_host_environment(),
        )
        if latest.returncode == 0 and len(latest.stdout) <= 4096:
            try:
                document = loads_strict_json(latest.stdout)
            except ValueError:
                document = None
            if isinstance(document, dict) and isinstance(document.get("_SYSTEMD_INVOCATION_ID"), str):
                invocation = document["_SYSTEMD_INVOCATION_ID"]
    if re.fullmatch(r"[a-f0-9]{32}", invocation):
        if result.state == "unknown":
            result.state = "stopped"
        log = subprocess.run(
            (
                str(HOST_JOURNALCTL_EXECUTABLE_PATH),
                "--namespace=" + journal_namespace,
                "--no-pager",
                "--output=cat",
                "-n",
                "20",
                '--grep=^\\{"(failure_code|diagnostic)"',
                "_SYSTEMD_INVOCATION_ID=" + invocation,
                "_SYSTEMD_UNIT=" + unit,
            ),
            capture_output=True,
            text=True,
            timeout=2,
            check=False,
            env=workbench_host_environment(),
        )
        if log.returncode == 0 and len(log.stdout) <= 65536:
            for line in log.stdout.splitlines():
                try:
                    value = loads_strict_json(line)
                except ValueError:
                    continue
                if (
                    isinstance(value, dict)
                    and set(value) == {"failure_code"}
                    and isinstance(value["failure_code"], str)
                    and re.fullmatch(r"[a-z][a-z0-9_]{0,127}", value["failure_code"])
                ):
                    result.reason = value["failure_code"]
                elif is_failure_location_record_v1(value):
                    result.diagnostics = [FailurePosition.model_validate(item) for item in value["causes"]]
    return result
