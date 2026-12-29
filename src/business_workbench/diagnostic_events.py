"""将工作台登记的失败事件写入应用诊断。"""

from agent_contracts.observability.workbench import WorkbenchFailureV1, workbench_failure_context
from app.observability.diagnostics import emit_internal_failure
from app.observability.health import ObservabilityEmitResult

__all__ = ["WorkbenchFailureV1", "emit_workbench_failure_v1"]


def emit_workbench_failure_v1(
    exception: BaseException | None, *, trace_id: str, failure: WorkbenchFailureV1,
    reason_code: str | None = None,
) -> ObservabilityEmitResult | None:
    """按固定失败合同写入脱敏诊断；活动来源只保留闭集原因码。"""
    operation, context = workbench_failure_context(failure, reason_code)
    return emit_internal_failure(exception, trace_id=trace_id, operation_id=operation, context=context)
