"""诊断日志记录的完整结构与 HTTP 机器字段核验。"""

from __future__ import annotations

import re
from collections.abc import Mapping
from datetime import datetime

from agent_contracts.errors import ErrorCode
from agent_contracts.foundation.references import is_structured_log_reference, is_wire_safe_reference
from agent_contracts.foundation.strict_json import loads_strict_json
from agent_contracts.foundation.versions import APPLICATION_VERSION_PATTERN
from agent_contracts.observability.failure_location import is_failure_location_record_v1
from agent_contracts.observability.http import (
    HTTP_BACKEND_EVENT_RELATIONS,
    STRUCTURED_LOG_BOOLEAN_FIELDS,
    STRUCTURED_LOG_CLOSED_STRING_VALUES,
    STRUCTURED_LOG_INTEGER_FIELDS,
    STRUCTURED_LOG_REFERENCE_FIELDS,
    STRUCTURED_LOG_STRING_FIELDS,
    is_valid_backend_http_event,
    is_valid_operation_lifecycle_event,
)

MAX_HTTP_LOG_INTEGER = 2**53 - 1
_PUBLIC_ERROR_CODES = frozenset(code.value for code in ErrorCode)
_BASE_FIELDS = {"timestamp", "level", "logger", "message"}
_DIAGNOSTIC_FIELDS = {"event_name", "trace_id", "operation_id", "status", "context"}
_CONTEXT_FIELDS = (STRUCTURED_LOG_STRING_FIELDS | STRUCTURED_LOG_INTEGER_FIELDS | STRUCTURED_LOG_BOOLEAN_FIELDS) - {
    "timestamp", "level", "logger", "message", "event_name", "trace_id", "operation_id", "status",
}


def require_structured_log_base_v1(value: Mapping[str, object]) -> None:
    """核完整结构化日志的时间与级别，不用 journal 时间补造缺失字段。"""
    if (not set(value) >= _BASE_FIELDS or not isinstance(value.get("timestamp"), str)
            or not isinstance(value.get("level"), str)
            or value["level"] not in {"debug", "info", "warning", "error", "critical"}):
        raise ValueError("application_log_metadata_invalid")
    try:
        stamp = datetime.fromisoformat(str(value["timestamp"]))
    except ValueError:
        raise ValueError("application_log_time_invalid") from None
    if stamp.utcoffset() is None:
        raise ValueError("application_log_time_invalid")


def require_private_log_exception_v1(value: object) -> None:
    """异常仅保留固定隐去标记与安全位置，正文和自由 traceback 仍是残留。"""
    if (not isinstance(value, Mapping) or set(value) != {"exception_type", "message", "traceback"}
            or not isinstance(value["message"], str)
            or value["message"] != "exception_details_withheld"
            or not isinstance(value["exception_type"], str)
            or re.fullmatch(r"[A-Za-z_][A-Za-z_0-9]*(?:\.[A-Za-z_][A-Za-z_0-9]*)+", value["exception_type"]) is None):
        raise ValueError("application_log_exception_content_present")
    trace = value["traceback"]
    if trace != "":
        if not isinstance(trace, str) or len(trace) > 8192:
            raise ValueError("application_log_exception_content_present")
        try:
            location = loads_strict_json(trace)
        except ValueError:
            raise ValueError("application_log_exception_content_present") from None
        if not is_failure_location_record_v1(location):
            raise ValueError("application_log_exception_content_present")


def require_diagnostic_log_envelope_v1(value: Mapping[str, object]) -> Mapping[str, object]:
    """核诊断外层及安全异常；context 的职责与终态关系由其事件 Owner 继续核验。"""
    require_structured_log_base_v1(value)
    if (set(value) not in (_BASE_FIELDS | _DIAGNOSTIC_FIELDS, _BASE_FIELDS | _DIAGNOSTIC_FIELDS | {"exception"})
            or value.get("logger") != "app.observability.diagnostic" or value.get("message") != "诊断事件"):
        raise ValueError("application_log_record_unregistered")
    if "exception" in value:
        require_private_log_exception_v1(value["exception"])
    context = value["context"]
    if not isinstance(context, Mapping):
        raise ValueError("application_log_context_invalid")
    if not all(isinstance(value.get(key), str) and is_wire_safe_reference(value[key])
               for key in ("event_name", "trace_id", "operation_id", "status")):
        raise ValueError("application_log_identity_invalid")
    return context


def is_safe_http_machine_value_v1(key: str, value: object) -> bool:
    """按登记字段核类型、闭集与既有精度，不允许自由文本或嵌套值。"""
    if key in {"prompt_digest"}:
        return isinstance(value, str) and re.fullmatch(r"[0-9a-f]{64}", value) is not None
    if key in STRUCTURED_LOG_CLOSED_STRING_VALUES:
        return isinstance(value, str) and value in STRUCTURED_LOG_CLOSED_STRING_VALUES[key]
    if key in STRUCTURED_LOG_REFERENCE_FIELDS:
        return is_structured_log_reference(key, value)
    if key in STRUCTURED_LOG_INTEGER_FIELDS:
        return type(value) is int and 0 <= value <= MAX_HTTP_LOG_INTEGER
    if key in STRUCTURED_LOG_BOOLEAN_FIELDS:
        return type(value) is bool
    if key == "application_version":
        return isinstance(value, str) and APPLICATION_VERSION_PATTERN.fullmatch(value) is not None
    if key == "error_code":
        return isinstance(value, str) and (
            re.fullmatch(r"[A-Z][A-Z_0-9]{0,95}", value) is not None or value in _PUBLIC_ERROR_CODES
        )
    return False


def diagnostic_http_fields_v1(value: Mapping[str, object]) -> dict[str, object] | None:
    """先核完整安全诊断日志记录，再核 HTTP 或操作事实；不以字段投影替代完整日志读取。"""
    try:
        context = require_diagnostic_log_envelope_v1(value)
    except ValueError:
        return None
    return diagnostic_http_context_fields_v1(value, context)


def diagnostic_http_context_fields_v1(
    value: Mapping[str, object], context: Mapping[str, object],
) -> dict[str, object] | None:
    """核验已通过诊断外层校验的 HTTP 或操作上下文，返回对应机器字段。"""
    # 引用随完整事件核验，数值和闭集字段在合并前核验。
    if any(
        key not in _CONTEXT_FIELDS
        or (key not in STRUCTURED_LOG_REFERENCE_FIELDS and not is_safe_http_machine_value_v1(key, member))
        for key, member in context.items()
    ):
        return None
    merged = {**context, **{key: value[key] for key in ("event_name", "trace_id", "status")}}
    if value["operation_id"] != context.get("span_id"):
        return None
    validate = (
        is_valid_backend_http_event if value["event_name"] in HTTP_BACKEND_EVENT_RELATIONS
        else is_valid_operation_lifecycle_event
    )
    return merged if validate(merged) else None
