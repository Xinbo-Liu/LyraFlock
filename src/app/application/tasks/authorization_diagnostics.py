"""记录任务授权阶段的安全计量和失败定位；日志故障不改变授权结果、取消或任务状态。"""

from __future__ import annotations

from pydantic import JsonValue

from agent_contracts.observability.diagnostics import DiagnosticEvent, DiagnosticEventName
from agent_contracts.observability.knowledge_read import TASK_RECOVERY_ATTEMPT, KnowledgeReadMetrics
from agent_contracts.observability.task_authorization import (
    TASK_AUTHORIZATION_FAILURE_CODE_V1,
    TASK_AUTHORIZATION_PHASES_V1,
)
from agent_contracts.tasks.models import TASK_READ_FAILURE_REASONS_V1
from app.application.tasks.errors import TaskDependencyUnavailable
from app.observability.diagnostics import emit_diagnostic, emit_internal_failure
from app.observability.events import try_monotonic_duration_ms


def record_authorization_measurement(
    *, metadata: dict[str, JsonValue], task_ref: str, round_number: int, phase: str,
    started_at_ns: int | None, metrics: KnowledgeReadMetrics, completed: bool,
    reason_code: str | None = None,
) -> None:
    """向任务授权诊断写入计量版本、阶段及重试次数；日志失败不改变授权结果。"""
    try:
        trace = metadata.get("trace_id")
        duration = try_monotonic_duration_ms(started_at_ns)
        if not isinstance(trace, str) or duration is None:
            return
        emit_diagnostic(DiagnosticEvent(
            event_name=DiagnosticEventName.TASK_AUTHORIZATION, trace_id=trace, operation_id="task.authorization",
            status="completed" if completed else "failed", context={
                "component": "task.authorization", "phase": phase, "object_ref": task_ref,
                "execution_ref": f"{task_ref}.round.{round_number}", "duration_ms": duration,
                "attempt_count": TASK_RECOVERY_ATTEMPT.get(), "measurement_version": 2, **metrics.snapshot(),
                **({"reason_code": reason_code}
                   if not completed and reason_code in TASK_READ_FAILURE_REASONS_V1 else {}),
            },
        ))
    except BaseException:
        return


def _record_authorization_unavailable(
    error: BaseException,
    *,
    metadata: dict[str, JsonValue],
    task_ref: str | None,
    round_number: int | None,
    phase: str,
    started_at_ns: int | None,
) -> None:
    """在降级边界保留原 cause 的代码位置；诊断构造和输出故障不替换业务失败。"""
    try:
        if phase not in TASK_AUTHORIZATION_PHASES_V1:
            return
        trace_id = metadata.get("trace_id")
        if not isinstance(trace_id, str):
            return
        context: dict[str, object] = {
            "component": "task.authorization",
            "phase": phase,
            "failure_code": TASK_AUTHORIZATION_FAILURE_CODE_V1,
        }
        if isinstance(error, TaskDependencyUnavailable) and error.reason_code in TASK_READ_FAILURE_REASONS_V1:
            context["reason_code"] = error.reason_code
        if task_ref is not None and round_number is not None:
            context["object_ref"] = task_ref
            context["execution_ref"] = f"{task_ref}.round.{round_number}"
        duration_ms = try_monotonic_duration_ms(started_at_ns)
        if duration_ms is not None:
            context["duration_ms"] = duration_ms
        emit_internal_failure(error, trace_id=trace_id, operation_id="task.authorization", context=context)
    except BaseException:
        # 原授权失败继续传播；不得因诊断失败改写为另一个异常或允许结论。
        return
