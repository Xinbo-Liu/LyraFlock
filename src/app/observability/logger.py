"""提供统一结构化 logger 与凭据脱敏 formatter。

普通运行日志与诊断只接受登记过的元数据；异常只输出类型与有界位置。
所有输出在 stdout 边界清除凭据，不保存业务正文或模型输入输出。
"""

from __future__ import annotations

import json
import logging
import sys
from collections.abc import Mapping
from contextvars import ContextVar
from datetime import UTC, datetime
from types import MappingProxyType
from typing import Final, TextIO

from agent_contracts.foundation.references import is_structured_log_reference
from agent_contracts.observability.diagnostics import (
    DiagnosticEventName,
    ExceptionDiagnostic,
    project_diagnostic_metadata_v1,
    project_exception_metadata_v1,
    sanitize_diagnostic_text,
)
from agent_contracts.observability.http import (
    HTTP_EDGE_REQUEST_COMPLETED_EVENT,
    MAX_STRUCTURED_LOG_INTEGER,
    STRUCTURED_LOG_BOOLEAN_FIELDS,
    STRUCTURED_LOG_CLOSED_STRING_VALUES,
    STRUCTURED_LOG_INTEGER_FIELDS,
    STRUCTURED_LOG_REFERENCE_FIELDS,
    STRUCTURED_LOG_STRING_FIELDS,
    is_valid_backend_http_event,
    is_valid_gateway_edge_http_event,
    is_valid_operation_lifecycle_event,
)
from agent_contracts.observability.ocr import read_ocr_diagnostic_v1
from agent_contracts.observability.service_logs import third_party_log_identity_v1
from app.observability.health import (
    ObservabilityEmitResult,
    record_observability_result,
)
from app.observability.output import LogOutput

LEVEL_MAP: Final[MappingProxyType[str, int]] = MappingProxyType(
    {
        "critical": logging.CRITICAL,
        "error": logging.ERROR,
        "warning": logging.WARNING,
        "info": logging.INFO,
    }
)
DIAGNOSTIC_LOGGER_NAME: Final[str] = "app.observability.diagnostic"
DIAGNOSTIC_CONTEXT_RECORD_FIELD: Final[str] = "diagnostic_context"
DIAGNOSTIC_EXCEPTION_RECORD_FIELD: Final[str] = "diagnostic_exception"
FORMATTER_OWNED_FIELDS: Final[frozenset[str]] = frozenset({"timestamp", "level", "logger", "message"})
STRUCTURED_LOG_EXTRA_FIELDS: Final[frozenset[str]] = (
    STRUCTURED_LOG_STRING_FIELDS | STRUCTURED_LOG_INTEGER_FIELDS | STRUCTURED_LOG_BOOLEAN_FIELDS
) - FORMATTER_OWNED_FIELDS
_SINK_RESULT: ContextVar[ObservabilityEmitResult | None] = ContextVar("observability_sink_result", default=None)
_INVALID_EVENT_SEQUENCE: ContextVar[int] = ContextVar("observability_invalid_event_sequence", default=0)


class JsonRedactingFormatter(logging.Formatter):
    """输出 JSON 行日志，并在 stdout 前执行字段闭集、类型和敏感文本门禁。"""

    def format(self, record: logging.LogRecord) -> str:
        """输出单行内部 JSON，包含时间、级别、logger、脱敏 message 和登记字段。

        对外 v3 顶层文档由部署控制面完成安全投影后构造。
        """

        if (identity := third_party_log_identity_v1(record.name, source_path=record.pathname)) is not None:
            return _format_third_party_record(record, *identity)
        projected_logger_name = sanitize_diagnostic_text(record.name)
        exception = record.exc_info[1] if record.exc_info is not None else None
        # ASGI lifespan 的失败由 Uvicorn 作为普通字符串记录，不能依赖 exc_info 判定是否含堆栈。
        # 同步 logger 调用仍处于原异常处理上下文时保留其安全位置；没有原对象时只输出固定分类。
        server_error = record.name == "uvicorn.error" and record.levelno >= logging.ERROR
        if server_error and exception is None:
            exception = sys.exception()
        raw_message = (
            "runtime_exception" if record.exc_info is not None or exception is not None
            else "runtime_error_details_withheld" if server_error else record.getMessage()
        )
        projected_message = sanitize_diagnostic_text(raw_message)
        invalid_observation_input = projected_logger_name != record.name or projected_message != raw_message
        payload: dict[str, object] = {
            "timestamp": datetime.fromtimestamp(record.created, UTC).isoformat(),
            "level": _structured_log_level(record.levelno),
            "logger": projected_logger_name,
            "message": projected_message,
        }
        diagnostic_context = record.__dict__.get(DIAGNOSTIC_CONTEXT_RECORD_FIELD)
        diagnostic_exception = record.__dict__.get(DIAGNOSTIC_EXCEPTION_RECORD_FIELD)
        is_diagnostic_event = diagnostic_context is not None
        if is_diagnostic_event:
            for field_name in ("event_name", "trace_id", "operation_id", "status"):
                field_value = record.__dict__.get(field_name)
                if isinstance(field_value, str) and field_value:
                    payload[field_name] = sanitize_diagnostic_text(field_value)
                else:
                    invalid_observation_input = True
            is_ocr_event = payload.get("event_name") == DiagnosticEventName.OCR_PHASE
            payload["context"] = (
                diagnostic_context if is_ocr_event else project_diagnostic_metadata_v1(diagnostic_context)
            )
            if diagnostic_exception is not None:
                if isinstance(diagnostic_exception, Mapping):
                    exception_type = diagnostic_exception.get("exception_type")
                    location = diagnostic_exception.get("traceback")
                    diagnostic_exception = ExceptionDiagnostic(
                        exception_type if isinstance(exception_type, str) else "builtins.Exception",
                        "", location if isinstance(location, str) else "",
                    )
                if isinstance(diagnostic_exception, BaseException | ExceptionDiagnostic):
                    evidence = project_exception_metadata_v1(diagnostic_exception)
                    payload["exception"] = {
                        "exception_type": evidence.exception_type,
                        "message": evidence.message,
                        "traceback": evidence.traceback,
                    }
                else:
                    invalid_observation_input = True
            if is_ocr_event:
                payload["context"] = read_ocr_diagnostic_v1(payload).metadata()
        if not is_diagnostic_event:
            for key in STRUCTURED_LOG_EXTRA_FIELDS:
                if key not in record.__dict__:
                    continue
                value = record.__dict__[key]
                projected = _structured_log_extra(key, value)
                if projected is not None:
                    payload[key] = projected
                else:
                    invalid_observation_input = True
        if not is_diagnostic_event and isinstance(exception, BaseException):
            evidence = project_exception_metadata_v1(exception)
            payload["exception"] = {
                "exception_type": evidence.exception_type,
                "message": evidence.message,
                "traceback": evidence.traceback,
            }
        if "event_name" in record.__dict__ and not is_diagnostic_event and not _is_complete_machine_event(payload):
            invalid_observation_input = True
        if invalid_observation_input:
            current_sequence = _INVALID_EVENT_SEQUENCE.get()
            _INVALID_EVENT_SEQUENCE.set((current_sequence + 1) % (MAX_STRUCTURED_LOG_INTEGER + 1))
            record_observability_result(ObservabilityEmitResult.INVALID_EVENT)
            if "event_name" in record.__dict__ and not is_diagnostic_event:
                payload = {
                    "timestamp": payload["timestamp"],
                    "level": "error",
                    "logger": "app.observability",
                    "message": "观测事件投影被拒绝",
                }
        # 关联字段先于元数据，便于运维按引用定位；固定构造顺序不依赖 sort_keys。
        return json.dumps(payload, ensure_ascii=False, separators=(",", ":"))


def _format_third_party_record(record: logging.LogRecord, logger_name: str, event: str) -> str:
    """保留来源、固定事件、级别和安全异常位置，不格式化原消息、参数或附加字段。"""
    payload: dict[str, object] = {
        "timestamp": datetime.fromtimestamp(record.created, UTC).isoformat(),
        "level": _structured_log_level(record.levelno),
        "logger": logger_name,
        "message": event,
    }
    exception = record.exc_info[1] if record.exc_info is not None else None
    if exception is None and isinstance(record.args, tuple):
        # Psycopg 回滚和连接池告警把异常作为格式化参数传入，不设置 exc_info。
        exception = next((item for item in record.args if isinstance(item, BaseException)), None)
    if isinstance(exception, BaseException):
        evidence = project_exception_metadata_v1(exception)
        payload["exception"] = {
            "exception_type": evidence.exception_type,
            "message": evidence.message,
            "traceback": evidence.traceback,
        }
    return json.dumps(payload, ensure_ascii=False, separators=(",", ":"))


def _is_complete_machine_event(payload: dict[str, object]) -> bool:
    """按 HTTP 边缘、后端 HTTP 或操作生命周期合同验证最终事件。

    参数:
        payload（dict[str, object]）表示已完成字段类型、安全文本与闭集投影的最终 JSON 主体。

    返回:
        bool: 后端 HTTP、非 HTTP lifecycle 或 gateway edge 关系完整时返回 ``True``；普通日志或关系
        不完整的事件返回 ``False``。
    """

    if payload.get("event_name") == HTTP_EDGE_REQUEST_COMPLETED_EVENT:
        return is_valid_gateway_edge_http_event(payload)
    event_name = payload.get("event_name")
    if not isinstance(event_name, str):
        return False
    if event_name.startswith("http."):
        return is_valid_backend_http_event(payload)
    return is_valid_operation_lifecycle_event(payload)


class _FailOpenStreamHandler(logging.StreamHandler[TextIO]):
    """日志 sink 故障时累计固定健康分类，并阻断 traceback 旁路写入 stderr。"""

    def __init__(self, stream: TextIO, *, buffered: bool = False) -> None:
        super().__init__(stream)
        self.output = LogOutput(stream) if buffered else None

    def flush(self) -> None:
        """异步输出由写线程刷新，同步流沿用标准 handler 的刷新合同。"""
        if self.output is None:
            super().flush()

    def close(self) -> None:
        """关闭受管输出的入队端并等待有限排空时间。"""
        if self.output is not None:
            self.output.close()
        super().close()

    def handleError(self, record: logging.LogRecord) -> None:
        """阻断 ``logging.raiseExceptions`` 控制的明文诊断旁路。

        参数:
            record（logging.LogRecord）表示写出或格式化失败的原始记录；不得再次读取或输出其内容。
        """

        del record
        _SINK_RESULT.set(record_observability_result(ObservabilityEmitResult.SINK_FAILURE))

    def emit(self, record: logging.LogRecord) -> None:
        """格式化一条记录，同步端登记刷新结果，排队端登记本次交接结果。

        参数:
            record（logging.LogRecord）表示已经通过 logger level 与 handler filter 的待写记录。

        转换失败归入 invalid_event，写入或 flush 失败归入 sink_failure；转换失败不触碰输出流。
        同一转换已经累计过非法投影时不重复累计。handler level/filter 拒绝的记录不会进入本方法。
        """

        invalid_sequence = _INVALID_EVENT_SEQUENCE.get()
        try:
            message = self.format(record)
        except BaseException:
            if _INVALID_EVENT_SEQUENCE.get() == invalid_sequence:
                _INVALID_EVENT_SEQUENCE.set((invalid_sequence + 1) % (MAX_STRUCTURED_LOG_INTEGER + 1))
                record_observability_result(ObservabilityEmitResult.INVALID_EVENT)
            return
        try:
            line = message + self.terminator
            if self.output is not None:
                _SINK_RESULT.set(self.output.submit(line, priority=record.levelno >= logging.WARNING))
                return
            if self.stream.write(line) != len(line):
                raise OSError("log_write_incomplete")
            self.flush()
        except BaseException:
            self.handleError(record)
            return
        _SINK_RESULT.set(ObservabilityEmitResult.ACCEPTED)


def emit_structured_log(
    logger: logging.Logger,
    level: int,
    message: str,
    *,
    extra: dict[str, object],
) -> ObservabilityEmitResult:
    """投影结构化日志，按此次 handler 的入队、写入、过滤或故障回执返回。

    参数:
        logger（logging.Logger）表示已由组合启动配置的目标 logger。
        level（int）表示事件闭集语义派生的标准 logging 级别。
        message（str）表示调用方持有的固定消息，不得包含业务或异常原文。
        extra（dict[str, object]）表示已经过类型和关系校验的结构化字段；诊断事件可包含嵌套上下文。

    返回:
        ObservabilityEmitResult: 异步交接返回 QUEUED，指定同步流写入并刷新后返回 ACCEPTED。
    """

    try:
        if not logger.isEnabledFor(level):
            return record_observability_result(ObservabilityEmitResult.DISABLED_LEVEL)
        if not logger.hasHandlers():
            return record_observability_result(ObservabilityEmitResult.SINK_FAILURE)
        invalid_event_sequence = _INVALID_EVENT_SEQUENCE.get()
        token = _SINK_RESULT.set(None)
        try:
            logger.log(level, message, extra=extra)
            result = _SINK_RESULT.get()
        finally:
            _SINK_RESULT.reset(token)
        if _INVALID_EVENT_SEQUENCE.get() != invalid_event_sequence:
            # formatter 已累计本次非法投影并仅写固定内部健康记录；不能冒充原生命周期事件。
            return ObservabilityEmitResult.INVALID_EVENT
        if result is None:
            return record_observability_result(ObservabilityEmitResult.SINK_FAILURE)
        return result
    except Exception:
        return record_observability_result(ObservabilityEmitResult.SINK_FAILURE)


def _structured_log_level(level_number: int) -> str:
    """按标准阈值归类，返回 critical、error、warning、info 或 debug。

    输入为 ``LogRecord.levelno``，也接受自定义日志级别。
    """

    if level_number >= logging.CRITICAL:
        return "critical"
    if level_number >= logging.ERROR:
        return "error"
    if level_number >= logging.WARNING:
        return "warning"
    if level_number >= logging.INFO:
        return "info"
    return "debug"


def _structured_log_extra(key: object, value: object) -> str | int | bool | None:
    """把普通 ``LogRecord.extra`` 收窄为已登记的安全标量。

    字段名、类型、范围和闭集均合法时保留原值；未知字段、空字符串、敏感文本、类型错误
    或闭集外值返回 ``None``，由 formatter 在落盘前省略。
    """

    if not isinstance(key, str):
        return None
    if key in STRUCTURED_LOG_STRING_FIELDS:
        if not isinstance(value, str) or not value or sanitize_diagnostic_text(value) != value:
            return None
        allowed_values = STRUCTURED_LOG_CLOSED_STRING_VALUES.get(key)
        if allowed_values is not None and value not in allowed_values:
            return None
        if key in STRUCTURED_LOG_REFERENCE_FIELDS and not is_structured_log_reference(key, value):
            return None
        return value
    if key in STRUCTURED_LOG_INTEGER_FIELDS:
        if type(value) is not int or not 0 <= value <= MAX_STRUCTURED_LOG_INTEGER:
            return None
        if key in {"http_status", "upstream_http_status"} and not 100 <= value <= 599:
            return None
        return value
    if key in STRUCTURED_LOG_BOOLEAN_FIELDS and type(value) is bool:
        return value
    return None


def normalize_log_level(level_name: str) -> int:
    """把配置中的日志级别转换为 logging 级别。

    参数:
        level_name（str）表示配置中的日志级别名称。

    返回:
        int: Python logging 使用的级别数值。

    异常:
        ValueError: 当 `level_name` 未登记时抛出。
    """

    normalized = level_name.strip().lower()
    if normalized not in LEVEL_MAP:
        raise ValueError(f"未知日志级别: {level_name}")
    return LEVEL_MAP[normalized]


def configure_logging(level_name: str, stream: TextIO | None = None, *, buffered: bool | None = None) -> None:
    """配置应用全局日志。

    参数:
        level_name（str）表示日志级别名称，来自运行配置。
        stream 表示输出流，缺省使用进程 stdout。
        buffered 控制是否交由写线程输出。进程 stdout 默认异步，显式提供的流默认同步。

    副作用:
        替换 root logger handler，安装 `JsonRedactingFormatter`，并同步 uvicorn logger 级别。
    """

    level = normalize_log_level(level_name)
    stream_target = sys.stdout if stream is None else stream
    handler = _FailOpenStreamHandler(stream_target, buffered=stream is None if buffered is None else buffered)
    handler.setFormatter(JsonRedactingFormatter())
    root_logger = logging.getLogger()
    _replace_logger_handlers(root_logger, [handler])
    root_logger.setLevel(level)
    for logger_name in ("uvicorn", "uvicorn.error", "uvicorn.access", "uvicorn.asgi"):
        logger = logging.getLogger(logger_name)
        _replace_logger_handlers(logger, [])
        logger.propagate = True
        logger.setLevel(level)
    httpx2_logger = logging.getLogger("httpx2")
    _replace_logger_handlers(httpx2_logger, [])
    httpx2_logger.propagate = True
    httpx2_logger.setLevel(logging.WARNING)


def _replace_logger_handlers(logger: logging.Logger, handlers: list[logging.Handler]) -> None:
    """替换输出端并关闭未保留的旧 handler；空列表移除本地输出端，传播遵循 logger 配置。"""

    previous_handlers = tuple(logger.handlers)
    logger.handlers = handlers
    for previous_handler in previous_handlers:
        if previous_handler not in handlers:
            previous_handler.close()


def active_output_statistics() -> dict[str, int]:
    """返回当前进程配置的 stdout 写线程读数，同步输出端没有队列读数。"""
    for handler in logging.getLogger().handlers:
        if isinstance(handler, _FailOpenStreamHandler) and handler.output is not None:
            return handler.output.statistics()
    return {}


def get_logger(name: str) -> logging.Logger:
    """按模块名取得标准库 logger，输出格式由 ``configure_logging`` 统一配置。"""

    return logging.getLogger(name)
