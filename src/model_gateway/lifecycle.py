"""在模型生命周期选定控制流时，交付被替代的普通失败的安全定位。"""

from __future__ import annotations

from contextlib import suppress
from uuid import uuid4

from agent_contracts.observability.diagnostics import (
    DiagnosticEmitter,
    DiagnosticEvent,
    DiagnosticEventName,
    project_exception_metadata_v1,
)
from agent_contracts.observability.execution_context import current_execution_correlation


def emit_model_lifecycle_failure(
    diagnostic_emitter: DiagnosticEmitter | None,
    *sources: BaseException | None,
) -> None:
    """由最终消费普通失败的所有者记录安全定位；诊断故障不改写控制流或资源状态。"""
    with suppress(BaseException):
        ordinary_failures: list[BaseException] = []
        ordinary: BaseException | None
        for source in sources:
            if isinstance(source, BaseExceptionGroup):
                ordinary = source.subgroup(Exception)
            elif isinstance(source, Exception):
                ordinary = source
            else:
                continue
            if ordinary is not None:
                ordinary_failures.append(ordinary)
        if ordinary_failures and diagnostic_emitter is not None:
            correlation = current_execution_correlation()
            diagnostic_emitter(DiagnosticEvent(
                event_name=DiagnosticEventName.INTERNAL_FAILURE,
                trace_id=correlation.trace_id if correlation is not None else f"trc_{uuid4().hex}",
                operation_id="model.provider.lifecycle", status="failed", context={"failure_stage": "unhandled"},
                exception=project_exception_metadata_v1(
                    ordinary_failures[0] if len(ordinary_failures) == 1
                    else BaseExceptionGroup("MODEL_PROVIDER_LIFECYCLE_FAILED", ordinary_failures)
                ),
            ))
