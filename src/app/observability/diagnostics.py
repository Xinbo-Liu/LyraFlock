"""把公共诊断合同可靠写入应用 stdout。"""

from __future__ import annotations

import logging
from collections.abc import Mapping

from agent_contracts.observability.diagnostics import (
    DiagnosticEvent,
    DiagnosticEventName,
    ExceptionDiagnostic,
    diagnostic_event_level_v1,
    project_exception_metadata_v1,
)
from agent_contracts.observability.execution_context import current_execution_correlation
from app.observability.health import ObservabilityEmitResult, record_observability_result
from app.observability.logger import (
    DIAGNOSTIC_LOGGER_NAME,
    emit_structured_log,
    get_logger,
)

_LOGGER = get_logger(DIAGNOSTIC_LOGGER_NAME)


def emit_diagnostic(event: DiagnosticEvent) -> ObservabilityEmitResult:
    """按 HTTP 与操作终态关系尽力写入一条有界诊断事件。

    序列化、脱敏、格式化或 sink 失败只进入现有观测健康计数，不改变调用方业务控制流。

    参数:
        event（DiagnosticEvent）表示需要输出到 stdout 的统一诊断事件。

    返回:
        ObservabilityEmitResult: 成功接受、无启用级别、事件非法或输出故障的稳定健康分类。
    """

    try:
        context = event.context if isinstance(event.context, Mapping) else {"value": event.context}
        correlation = current_execution_correlation()
        if correlation is not None and event.event_name.startswith(
            ("http.client.", "upstream.http.", "model.", "tool.")
        ):
            context = {**context, **correlation.metadata()}
        exception = _project_exception(event.exception)
        extra: dict[str, object] = {
            "event_name": event.event_name,
            "trace_id": event.trace_id,
            "operation_id": event.operation_id,
            "status": event.status,
            "diagnostic_context": context,
        }
        if exception is not None:
            extra["diagnostic_exception"] = exception
        level = diagnostic_event_level_v1(event.event_name, event.status, context)
    except BaseException:
        return record_observability_result(ObservabilityEmitResult.INVALID_EVENT)
    return emit_structured_log(
        _LOGGER,
        {"error": logging.ERROR, "warning": logging.WARNING}.get(level, logging.INFO),
        "诊断事件",
        extra=extra,
    )


def emit_internal_failure(
    exception: BaseException | None,
    *,
    trace_id: str,
    operation_id: str,
    context: Mapping[str, object] | None = None,
) -> ObservabilityEmitResult | None:
    """为确实被降级或吞掉的普通异常发出一次统一内部失败事件。

    参数:
        exception（BaseException | None）表示边界捕获器保存的真实源异常；没有普通异常时不输出事件。
        trace_id（str）表示当前请求、后台工作项或运行维护轮次的关联标识。
        operation_id（str）表示发生降级或补偿消费的稳定内部操作标识。
        context（Mapping[str, object] | None）表示帮助定位失败的引用、计数和固定原因；输出仅采纳登记字段。

    返回:
        ObservabilityEmitResult | None: 存在源异常时返回 fail-open emitter 的健康结果，否则返回 ``None``。

    控制流:
        本函数只接收已经被调用方决定吞掉或降级的普通异常；输出失败沿用 ``emit_diagnostic`` 的
        fail-open 语义，不能替换原业务结果或取消语义。事件构造失败只累计健康分类；
        context 原样交给同步 emitter，不提前复制、遍历或进行真假判断。
    """

    if exception is None:
        return None
    try:
        event = DiagnosticEvent(
            event_name=DiagnosticEventName.INTERNAL_FAILURE,
            trace_id=trace_id,
            operation_id=operation_id,
            status="failed",
            context=context if context is not None else {},
            exception=exception,
        )
    except BaseException:
        return record_observability_result(ObservabilityEmitResult.INVALID_EVENT)
    return emit_diagnostic(event)


def _project_exception(exception: BaseException | ExceptionDiagnostic | None) -> dict[str, str] | None:
    """把异常对象或已冻结诊断转换为 stdout 使用的 JSON object。"""

    if exception is None:
        return None
    diagnostic = project_exception_metadata_v1(exception)
    return {
        "exception_type": diagnostic.exception_type,
        "message": diagnostic.message,
        "traceback": diagnostic.traceback,
    }
