"""把 HTTP 生命周期事实写入统一诊断链。"""

from __future__ import annotations

from dataclasses import dataclass

from agent_contracts.foundation.safety import validate_safe_reference_text
from agent_contracts.observability.diagnostics import DiagnosticEvent, ExceptionDiagnostic
from agent_contracts.observability.http import (
    STRUCTURED_LOG_BOOLEAN_FIELDS,
    STRUCTURED_LOG_INTEGER_FIELDS,
    HttpDirection,
    HttpEventStatus,
    HttpFailureStage,
    HttpObservedMethod,
    HttpSurfaceClass,
    http_access_event_name,
    is_valid_backend_http_event,
)
from agent_contracts.observability.http_envelope import is_safe_http_machine_value_v1
from app.observability.diagnostics import emit_diagnostic
from app.observability.health import (
    ObservabilityEmitResult,
    record_observability_result,
)


@dataclass(frozen=True, slots=True)
class HttpAccessEvent:
    """单条 HTTP 开始或终态事件的类型化安全载荷。

    入站开始事件的操作字段表示方法/路径精确命中的目录候选；终态字段由框架路由元数据复核，只有
    明确发生在路由前的拒绝才沿用候选。出站操作始终来自方向专用操作目录。
    """

    application_version: str
    direction: HttpDirection
    trace_id: str
    span_id: str
    http_method: HttpObservedMethod
    status: HttpEventStatus
    parent_span_id: str | None = None
    surface_class: HttpSurfaceClass | None = None
    duration_ms: int | None = None
    http_status: int | None = None
    error_code: str | None = None
    failure_stage: HttpFailureStage | None = None
    failure_reason: str | None = None
    request_bytes: int | None = None
    request_body_complete: bool | None = None
    response_bytes: int | None = None
    response_body_complete: bool | None = None
    response_media: str | None = None
    exception: ExceptionDiagnostic | None = None


def emit_http_access_event(event: HttpAccessEvent) -> ObservabilityEmitResult:
    """以 fail-open 方式写入类型化 HTTP 事件，日志故障不得影响调用结果。

    参数:
        event（HttpAccessEvent）表示调用方构造的闭合生命周期事实；函数会再次校验全部字段。

    返回:
        ObservabilityEmitResult: 入队返回 QUEUED，同步流写入并刷新后返回 ACCEPTED。
        关系校验、级别过滤或输出故障返回相应固定分类，并累计进程内观测健康状态。
    """

    try:
        fields = _validated_event_fields(event)
        event_name = str(fields.pop("event_name"))
        fields.pop("trace_id")
        fields.pop("status")
        diagnostic_event = DiagnosticEvent(
            event_name=event_name,
            trace_id=event.trace_id,
            operation_id=event.span_id,
            status=event.status.value,
            context=fields,
            exception=event.exception,
        )
    except Exception:
        return record_observability_result(ObservabilityEmitResult.INVALID_EVENT)
    return emit_diagnostic(diagnostic_event)


def _validated_event_fields(event: HttpAccessEvent) -> dict[str, str | int | bool]:
    """校验并投影事件；调用方无法注入任意字段映射。

    参数:
        event（HttpAccessEvent）表示待输出的类型化 HTTP 生命周期事实。

    返回:
        dict[str, str | int | bool]: 移除未提供可选项后的安全 logging extra 字段。

    异常:
        ValueError: 引用、事件名、方法、状态码、计数或异常诊断关系不满足闭集时抛出。
    """

    event_name = http_access_event_name(event.direction, event.status)
    http_method = event.http_method
    extra: dict[str, str | int | bool | None] = {
        "application_version": event.application_version,
        "event_name": event_name,
        "direction": event.direction.value,
        "trace_id": event.trace_id,
        "span_id": event.span_id,
        "parent_span_id": event.parent_span_id,
        "http_method": http_method,
        "status": event.status.value,
        "surface_class": None if event.surface_class is None else event.surface_class.value,
        "duration_ms": event.duration_ms,
        "http_status": event.http_status,
        "error_code": event.error_code,
        "failure_stage": None if event.failure_stage is None else event.failure_stage.value,
        "failure_reason": event.failure_reason,
        "request_bytes": event.request_bytes,
        "request_body_complete": event.request_body_complete,
        "response_bytes": event.response_bytes,
        "response_body_complete": event.response_body_complete,
        "response_media": event.response_media,
    }
    projected = {key: value for key, value in extra.items() if value is not None}
    for key, value in projected.items():
        if ((key in STRUCTURED_LOG_INTEGER_FIELDS or key in STRUCTURED_LOG_BOOLEAN_FIELDS
             or key in {"application_version", "error_code", "failure_reason", "response_media"})
                and not is_safe_http_machine_value_v1(key, value)):
            raise ValueError(f"{key} 不符合 HTTP 日志字段合同")
        if key in {"span_id", "parent_span_id", "error_code"}:
            validate_safe_reference_text(value, key)
    if event.http_status is not None and not 100 <= event.http_status <= 599:
        raise ValueError("http_status 必须是有效 HTTP 状态码")
    if not is_valid_backend_http_event(projected):
        raise ValueError("HTTP 生命周期字段关系不完整或自相矛盾")
    return projected
