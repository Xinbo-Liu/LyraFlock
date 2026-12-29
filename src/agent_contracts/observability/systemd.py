"""解析固定 C locale、UTC 的 systemd 属性；缺失事实不补成正常状态。"""

from __future__ import annotations

import re
from collections.abc import Mapping
from datetime import UTC, datetime

from agent_contracts.observability.runtime_logs import RuntimeServiceObservationV1, RuntimeTimerObservationV1

SERVICE_OBSERVATION_PROPERTIES_V1 = (
    "Id", "LoadState", "ActiveState", "SubState", "Type", "RemainAfterExit", "Result", "InvocationID",
    "ExecMainCode", "ExecMainStatus", "ExecMainStartTimestamp", "ExecMainExitTimestamp", "MainPID", "ControlPID", "Job",
)
TIMER_OBSERVATION_PROPERTIES_V1 = (
    "Id", "LoadState", "UnitFileState", "ActiveState", "SubState", "LastTriggerUSec",
    "NextElapseUSecRealtime", "NextElapseUSecMonotonic",
)


def _token(value: object) -> str | None:
    """只保存 systemd 的机器状态，未知合法代码仍供页面明确解释。"""
    return value if isinstance(value, str) and re.fullmatch(r"[a-z][a-z0-9-]{0,63}", value) else None


def _integer(value: object) -> int | None:
    """PID、退出类别和退出状态的有界十进制形式。"""
    return int(value) if isinstance(value, str) and re.fullmatch(r"[0-9]{1,10}", value) else None


def _timestamp(value: object) -> datetime | None:
    """只读 UTC 实时属性；空值或无法解释的格式保持未知。"""
    if not isinstance(value, str) or re.fullmatch(
        r"(?:Mon|Tue|Wed|Thu|Fri|Sat|Sun) [0-9]{4}-[0-9]{2}-[0-9]{2} "
        r"[0-9]{2}:[0-9]{2}:[0-9]{2}(?:\.[0-9]{1,6})? UTC", value,
    ) is None:
        return None
    try:
        return datetime.fromisoformat(value[4:-4]).replace(tzinfo=UTC)
    except ValueError:
        return None


def _job_pending(value: object) -> bool | None:
    """只解释空 Job 或规范 job 身份；未知输出不能证明已经排队。"""
    if value in ("", "0"):
        return False
    if isinstance(value, str) and re.fullmatch(
        r"[1-9][0-9]{0,9}(?: /org/freedesktop/systemd1/job/[1-9][0-9]{0,9})?", value,
    ):
        return True
    return None


def service_observation_v1(unit: str, fields: Mapping[str, str] | None) -> RuntimeServiceObservationV1:
    """服务被回收后仍保留缺失状态，不把默认 success/0 构造成历史执行。"""
    if fields is None or _token(fields.get("LoadState")) is None:
        return RuntimeServiceObservationV1(unit, "unavailable")
    invocation = fields.get("InvocationID", "")
    return RuntimeServiceObservationV1(
        unit, "missing" if fields["LoadState"] == "not-found" else "available",
        load_state=fields["LoadState"], active_state=_token(fields.get("ActiveState")),
        sub_state=_token(fields.get("SubState")), service_type=_token(fields.get("Type")),
        remain_after_exit={"yes": True, "no": False}.get(fields.get("RemainAfterExit", "")),
        result=_token(fields.get("Result")), exit_code=_integer(fields.get("ExecMainCode")),
        exit_status=_integer(fields.get("ExecMainStatus")),
        invocation_id=invocation if re.fullmatch(r"[0-9a-f]{32}", invocation) and int(invocation, 16) else None,
        started_at=_timestamp(fields.get("ExecMainStartTimestamp")),
        exited_at=_timestamp(fields.get("ExecMainExitTimestamp")), main_pid=_integer(fields.get("MainPID")),
        control_pid=_integer(fields.get("ControlPID")),
        job_pending=_job_pending(fields.get("Job")),
    )


def timer_observation_v1(unit: str, fields: Mapping[str, str] | None) -> RuntimeTimerObservationV1:
    """timer 的时间和启用状态独立于服务执行结果。"""
    if fields is None or _token(fields.get("LoadState")) is None:
        return RuntimeTimerObservationV1(unit, "unavailable")
    monotonic = fields.get("NextElapseUSecMonotonic", "")
    return RuntimeTimerObservationV1(
        unit, "missing" if fields["LoadState"] == "not-found" else "available",
        load_state=fields["LoadState"], enabled_state=_token(fields.get("UnitFileState")),
        active_state=_token(fields.get("ActiveState")), sub_state=_token(fields.get("SubState")),
        last_trigger_at=_timestamp(fields.get("LastTriggerUSec")),
        next_trigger_at=_timestamp(fields.get("NextElapseUSecRealtime")),
        next_trigger_monotonic=monotonic if monotonic != "0" and re.fullmatch(
            r"[0-9]+(?:\.[0-9]+)?(?:us|ms|s|min|h|d|w|month|y)"
            r"(?: [0-9]+(?:\.[0-9]+)?(?:us|ms|s|min|h|d|w|month|y))*", monotonic,
        ) else None,
    )
