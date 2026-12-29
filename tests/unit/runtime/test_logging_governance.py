"""统一诊断日志、凭据脱敏、异常证据与 fail-open 行为测试。"""

from __future__ import annotations

import asyncio
import io
import json
import logging
import sys
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager, redirect_stderr
from types import TracebackType

import pytest

from agent_contracts.observability.diagnostics import DiagnosticEvent, exception_diagnostic_from_exception
from agent_contracts.observability.http import HttpFailureStage, OperationKind
from agent_contracts.observability.runtime_logs import (
    project_runtime_log_message_v1,
    project_source_runtime_log_message_v1,
)
from agent_contracts.observability.service_logs import POSTGRES_DRIVER_LOGGERS_V1
from app.application.conversation.knowledge_log_inventory import validate_application_retained_logs_v1
from app.observability.diagnostics import emit_diagnostic, emit_internal_failure
from app.observability.events import observe_operation
from app.observability.logger import JsonRedactingFormatter, configure_logging, normalize_log_level
from app.observability.tracing import get_current_parent_span_id

_CREDENTIAL = "synthetic-test-credential-logging-invalid"


type _ExcInfo = tuple[type[BaseException], BaseException, TracebackType | None] | tuple[None, None, None] | None


def _formatted_record(*, message: str, exc_info: _ExcInfo = None) -> dict[str, object]:
    """格式化一条测试日志并解析 JSON。"""

    record = logging.LogRecord(
        name="app.unit",
        level=logging.ERROR,
        pathname=__file__,
        lineno=20,
        msg=message,
        args=(),
        exc_info=exc_info,
    )
    payload: object = json.loads(JsonRedactingFormatter().format(record))
    assert isinstance(payload, dict)
    return {str(key): value for key, value in payload.items()}


def test_formatter_replaces_only_credential_fragments() -> None:
    """URL、路径和业务正文保留，认证值单独替换。"""

    payload = _formatted_record(
        message=(
            "请求 http://recognition.invalid:8080/v1 对象 item_240205.B2 "
            f"Authorization: Bearer {_CREDENTIAL} 文件 C:/runtime/model.json"
        )
    )

    message = str(payload["message"])
    assert "http://recognition.invalid:8080/v1" in message
    assert "item_240205.B2" in message
    assert "C:/runtime/model.json" in message
    assert "Authorization: Bearer <已脱敏>" in message
    assert _CREDENTIAL not in message


def test_formatter_keeps_failure_location_without_body_or_locals() -> None:
    """异常只保留类型和实际位置，不读取正文、源代码行或局部变量。"""

    local_only_marker = "local-variable-must-not-be-rendered"
    try:
        raise RuntimeError(f"Authorization: Bearer {_CREDENTIAL} at C:/runtime/provider.py")
    except RuntimeError:
        payload = _formatted_record(message="provider failed", exc_info=sys.exc_info())

    exception = payload["exception"]
    assert isinstance(exception, dict)
    serialized = json.dumps(exception, ensure_ascii=False)
    assert exception["exception_type"].endswith("RuntimeError")
    assert exception["message"] == "exception_details_withheld"
    assert "C:/runtime/provider.py" not in serialized
    assert "test_formatter_keeps_failure_location_without_body_or_locals" in serialized
    assert local_only_marker not in serialized
    assert _CREDENTIAL not in serialized


@pytest.mark.parametrize("exception_kind", ("builtin", "local", "unicode"))
def test_asgi_lifespan_string_traceback_uses_safe_exception_projection(exception_kind: str) -> None:
    """真实启动失败只保留安全类型与位置，合法 Python 异常类均能通过日志清单核验。"""
    from starlette.applications import Starlette
    from uvicorn import Config
    from uvicorn.lifespan.on import LifespanOn

    class StartupError(RuntimeError):
        """模拟初始化函数内部定义的异常。"""

    error_type = {
        "builtin": ValueError,
        "local": StartupError,
        "unicode": type("启动错误", (RuntimeError,), {"__module__": __name__}),
    }[exception_kind]

    def initialize() -> None:
        raise error_type("synthetic private startup body " + _CREDENTIAL)

    @asynccontextmanager
    async def lifespan(_app: Starlette) -> AsyncIterator[None]:
        initialize()
        yield

    stream = io.StringIO()
    configure_logging("info", stream=stream)
    server = LifespanOn(Config(Starlette(lifespan=lifespan), log_config=None, lifespan="on", ws="none"))
    asyncio.run(server.startup())
    assert server.should_exit
    events = [json.loads(line) for line in stream.getvalue().splitlines()]
    failures = [event for event in events if "exception" in event]
    assert failures
    if exception_kind == "unicode":
        assert failures[0]["exception"]["traceback"] == ""
    else:
        location = json.loads(failures[0]["exception"]["traceback"])["causes"][0]
        assert location["function"] == "initialize"
        assert location["exception_type"] == error_type.__name__
    assert "synthetic private startup body" not in stream.getvalue()
    assert _CREDENTIAL not in stream.getvalue()
    validate_application_retained_logs_v1(service_code="backend", stdout=stream.getvalue(), stderr="")
    expected_type = "builtins.ValueError" if exception_kind == "builtin" else "builtins.Exception"
    assert failures[0]["exception"]["exception_type"] == expected_type


def test_uvicorn_error_without_exception_object_withholds_free_text() -> None:
    """无异常对象时保留错误分类，不伪造位置或公开服务错误正文。"""
    record = logging.LogRecord("uvicorn.error", logging.ERROR, __file__, 1, "private body", (), None)
    line = JsonRedactingFormatter().format(record)
    value = json.loads(line)
    assert value["message"] == "runtime_error_details_withheld"
    assert "exception" not in value
    inventory = validate_application_retained_logs_v1(service_code="backend", stdout=line + "\n", stderr="")
    assert inventory.record_count == 1
    expected = {"event": "runtime_exception", "parse_status": "registered", "level": "error"}
    assert project_runtime_log_message_v1(line) == expected
    assert project_source_runtime_log_message_v1(line, source="workbench", process_name="python") == expected
    assert project_runtime_log_message_v1(json.dumps({**value, "message": "private body"})) == {}


@pytest.mark.parametrize(("logger_name", "level", "public_logger", "event"), [
    (name, level, name, "postgres_driver_event")
    for name in sorted(POSTGRES_DRIVER_LOGGERS_V1)
    for level in (logging.INFO, logging.WARNING, logging.ERROR)
] + [
    ("mcp", logging.INFO, "mcp", "network_sdk_event"),
    (f"mcp.client.{_CREDENTIAL}", logging.ERROR, "mcp", "network_sdk_event"),
    ("httpx2", logging.WARNING, "httpx2", "network_sdk_event"),
    ("httpcore2.http11", logging.DEBUG, "httpcore2", "network_sdk_event"),
])
def test_third_party_logs_never_render_message_parameters_or_extra(
    logger_name: str, level: int, public_logger: str, event: str,
) -> None:
    """真实 logging 管线在格式化前隔离第三方原文，保留级别与异常位置并通过保留日志核验。"""
    class PrivateConnection:
        """对象一旦被格式化就使测试失败，证明边界不依赖敏感文本事后替换。"""

        def __repr__(self) -> str:
            raise AssertionError("connection representation must not be evaluated")

        __str__ = __repr__

    try:
        raise RuntimeError("synthetic private SQL " + _CREDENTIAL)
    except RuntimeError as error:
        record = logging.LogRecord(logger_name, level, __file__, 1,
                                   "error ignored in rollback on %s: %s", (PrivateConnection(), error), None)
        record.__dict__.update(event_name="private event", context={"sql": PrivateConnection()})
        line = JsonRedactingFormatter().format(record)
    value = json.loads(line)
    assert value["logger"] == public_logger and value["level"] == logging.getLevelName(level).lower()
    assert value["message"] == event
    assert value["exception"]["exception_type"] == "builtins.RuntimeError"
    assert "test_third_party_logs_never_render_message_parameters_or_extra" in value["exception"]["traceback"]
    assert "synthetic private SQL" not in line and _CREDENTIAL not in line and "private event" not in line
    inventory = validate_application_retained_logs_v1(service_code="backend", stdout=line + "\n", stderr="")
    assert inventory.record_count == 1
    projected = project_source_runtime_log_message_v1(line, source="workbench", process_name="python")
    assert projected["event"] == event and projected["level"] == value["level"]
    for changed in ({**value, "message": "closing returned connection: private SQL"},
                    {**value, "sql": "private SQL"},
                    {**value, "exception": {**value["exception"], "message": "private exception"}}):
        with pytest.raises(ValueError):
            validate_application_retained_logs_v1(service_code="backend", stdout=json.dumps(changed) + "\n", stderr="")
        assert project_runtime_log_message_v1(json.dumps(changed))["parse_status"] == "malformed"


def test_driver_warning_without_exception_preserves_severity_without_fabricated_details() -> None:
    """连接回收只有告警文本时仍输出固定事件，不伪造异常或丢失 warning 级别。"""
    record = logging.LogRecord("psycopg.pool", logging.WARNING, __file__, 1, "discarding closed connection: %s",
                               ("synthetic private connection " + _CREDENTIAL,), None)
    line = JsonRedactingFormatter().format(record)
    value = json.loads(line)
    assert set(value) == {"timestamp", "level", "logger", "message"}
    assert value["level"] == "warning" and value["message"] == "postgres_driver_event"
    assert _CREDENTIAL not in line
    validate_application_retained_logs_v1(service_code="backend", stdout=line + "\n", stderr="")


def test_diagnostic_event_keeps_metadata_without_business_context() -> None:
    """机器事件保留计数；模型、业务正文和 Header 不进入输出。"""

    stream = io.StringIO()
    configure_logging("info", stream=stream)
    emit_diagnostic(
        DiagnosticEvent(
            event_name="upstream.http.response",
            trace_id="trc_logging",
            operation_id="op_logging",
            status="success",
            context={
                "url": "https://provider.invalid/v1/models/model-a",
                "headers": [["Authorization", f"Bearer {_CREDENTIAL}"], ["X-Ref", "obj_42"]],
                "body": {"user_text": "查询 MR-240205", "token_count": 17},
                "status_code": 200,
            },
        )
    )

    payload = json.loads(stream.getvalue())
    assert payload["event_name"] == "upstream.http.response"
    assert payload["context"] == {"status_code": 200}
    assert "查询" not in stream.getvalue() and _CREDENTIAL not in stream.getvalue()


def test_answer_failure_survives_warning_threshold_and_historical_projection() -> None:
    """失败结果在 warning 阈值下可见；旧记录可按原 Trace 回读结束原因和两种级别。"""
    stream = io.StringIO()
    configure_logging("warning", stream=stream)
    emit_diagnostic(DiagnosticEvent("task.answer.stream", "qa.trace:1", "task.answer.stream", "failed",
                                    {"phase": "summary", "end_reason": "timeout"}))
    current = json.loads(stream.getvalue())
    assert current["level"] == "error"
    projected = project_runtime_log_message_v1(json.dumps({**current, "level": "info"}))
    assert (projected["level"], projected["recorded_level"], projected["trace_id"], projected["end_reason"]) == (
        "error", "info", "qa.trace:1", "timeout",
    )


def test_formatter_closes_low_level_diagnostic_extra_redaction_bypass() -> None:
    """绕过统一 emitter 直接构造 LogRecord 时，最终 stdout 边界仍必须调用中央规则。"""

    record = logging.LogRecord(
        name="app.observability.diagnostic",
        level=logging.INFO,
        pathname=__file__,
        lineno=120,
        msg="诊断事件",
        args=(),
        exc_info=None,
    )
    record.__dict__.update(
        {
            "event_name": "internal.failure",
            "trace_id": "trc_low_level",
            "operation_id": "op_low_level",
            "status": "failed",
            "diagnostic_context": {
                "password": _CREDENTIAL,
                "path": "C:/runtime/provider.py",
            },
            "diagnostic_exception": {
                "exception_type": "builtins.RuntimeError",
                "message": f"Authorization: Bearer {_CREDENTIAL}",
                "traceback": "C:/runtime/provider.py:120",
            },
        }
    )

    payload = json.loads(JsonRedactingFormatter().format(record))

    assert payload["context"] == {}
    assert payload["exception"]["message"] == "exception_details_withheld"
    assert payload["exception"]["traceback"] == ""
    assert _CREDENTIAL not in json.dumps(payload, ensure_ascii=False)


def test_swallowed_exception_helper_emits_exactly_one_internal_failure() -> None:
    """降级边界保留一次失败的操作关联及实际位置。"""

    stream = io.StringIO()
    configure_logging("info", stream=stream)
    try:
        raise RuntimeError(f"Authorization: Bearer {_CREDENTIAL} at C:/runtime/cleanup.py")
    except RuntimeError as exception:
        emit_internal_failure(
            exception,
            trace_id="trc_cleanup",
            operation_id="op_cleanup",
            context={"failure_stage": "resource_cleanup", "object_id": "obj_cleanup_42"},
        )

    events = [json.loads(line) for line in stream.getvalue().splitlines()]
    assert len(events) == 1
    assert events[0]["event_name"] == "internal.failure"
    assert events[0]["context"]["object_id"] == "obj_cleanup_42"
    assert "test_swallowed_exception_helper" in events[0]["exception"]["traceback"]
    assert "C:/runtime/cleanup.py" not in stream.getvalue()
    assert _CREDENTIAL not in stream.getvalue()


def test_operation_observation_emits_started_and_terminal_events() -> None:
    """操作上下文发出共享 trace、不同状态的统一诊断事件。"""

    stream = io.StringIO()
    configure_logging("info", stream=stream)
    with observe_operation(
        trace_id="trc_operation",
        operation_kind=OperationKind.MODEL_GENERATION,
    ) as observation:
        observation.succeed(fields={"result_ref": "rres_" + "1" * 32})

    events = [json.loads(line) for line in stream.getvalue().splitlines()]
    assert [event["status"] for event in events] == ["started", "success"]
    assert {event["trace_id"] for event in events} == {"trc_operation"}
    assert events[0]["operation_id"] == events[1]["operation_id"]
    assert events[1]["context"]["result_ref"] == "rres_" + "1" * 32


def test_sink_failure_is_fail_open_and_does_not_write_stderr() -> None:
    """stdout sink 故障不向业务传播，也不旁路输出 traceback。"""

    class _FailingStream(io.StringIO):
        def write(self, value: str) -> int:
            _ = value
            raise OSError(f"Authorization: Bearer {_CREDENTIAL}")

    stderr = io.StringIO()
    configure_logging("info", stream=_FailingStream())
    with redirect_stderr(stderr):
        emit_diagnostic(DiagnosticEvent("internal.failure", "trc_sink", "op_sink", "failed", {}))
    assert stderr.getvalue() == ""


@pytest.mark.parametrize(("level", "expected"), (
    (" INFO ", logging.INFO), ("invalid", None), ("debug", None), ("trace", None),
))
def test_log_level_normalization_rejects_unsupported_levels(level: str, expected: int | None) -> None:
    """登记级别规范化，不支持的级别不能静默回退或开启第三方自由日志。"""

    if expected is None:
        with pytest.raises(ValueError, match="未知日志级别"):
            normalize_log_level(level)
    else:
        assert normalize_log_level(level) == expected


def test_knowledge_exception_projection_covers_cleanup_operation_and_logger() -> None:
    """知识及普通故障在三条实际日志入口均无正文。"""
    stream = io.StringIO()
    configure_logging("info", stream=stream)
    marker = "private-knowledge-body-in-validation-error"
    with (
        pytest.raises(ValueError),
        observe_operation(trace_id="trc_knowledge", operation_kind=OperationKind.MESSAGE_EXECUTION),
    ):
        try:
            raise ValueError(marker)
        except ValueError as error:
            emit_internal_failure(error, trace_id="trc_knowledge", operation_id="op_cleanup")
            record = _formatted_record(message=marker, exc_info=sys.exc_info())
            assert marker not in json.dumps(record)
            raise
    events = [json.loads(line) for line in stream.getvalue().splitlines()]
    failures = [event for event in events if "exception" in event]
    assert len(failures) == 2
    assert all(event["exception"]["exception_type"] == "builtins.ValueError"
               and event["exception"]["message"] == "exception_details_withheld"
               and "test_knowledge_exception_projection" in event["exception"]["traceback"] for event in failures)
    assert marker not in stream.getvalue()
    try:
        raise ValueError(marker)
    except ValueError:
        ordinary = _formatted_record(message="ordinary failure", exc_info=sys.exc_info())
    assert marker not in json.dumps(ordinary)


@pytest.mark.parametrize("evidence_kind", ("snapshot", "exception", "missing"))
def test_failed_observation_preserves_one_exception_evidence_on_propagation(
    evidence_kind: str,
) -> None:
    """已登记失败再传播异常时保留唯一证据、终态与原异常；知识请求仍隐藏正文。

    参数:
        evidence_kind（str）表示边界已冻结快照、保存原异常或尚未登记异常证据。
    """

    stream = io.StringIO()
    configure_logging("info", stream=stream)
    original = ValueError("original-provider-failure")
    propagated = RuntimeError("propagated-application-failure")
    with (
        pytest.raises(RuntimeError) as captured,
        observe_operation(
            trace_id="trc_failed_observation",
            operation_kind=OperationKind.MODEL_GENERATION,
        ) as observation,
    ):
        observation.fail(
            failure_stage=HttpFailureStage.UNHANDLED_EXCEPTION,
            failure_reason="unexpected_exception",
            exception=(
                exception_diagnostic_from_exception(original) if evidence_kind == "snapshot"
                else original if evidence_kind == "exception" else None
            ),
        )
        raise propagated

    assert captured.value is propagated
    events = [json.loads(line) for line in stream.getvalue().splitlines()]
    assert [event["status"] for event in events] == ["started", "failed"]
    assert events[0]["operation_id"] == events[1]["operation_id"]
    assert {event["trace_id"] for event in events} == {"trc_failed_observation"}
    evidence = events[1]["exception"]
    expected = propagated if evidence_kind == "missing" else original
    assert evidence["exception_type"] == f"builtins.{type(expected).__name__}"
    assert evidence["message"] == "exception_details_withheld"
    assert str(original) not in stream.getvalue()
    assert str(propagated) not in stream.getvalue()


@pytest.mark.parametrize("registered_failure", (False, True))
def test_cancelled_observation_restores_parent_and_preserves_registered_evidence(
    registered_failure: bool,
) -> None:
    """取消原对象继续传播；既有失败证据不被覆盖，内层退出后恢复父级上下文。"""

    stream = io.StringIO()
    configure_logging("info", stream=stream)
    previous_span = get_current_parent_span_id()
    cancelled = asyncio.CancelledError("cancellation-body")
    with observe_operation(trace_id="trc_cancel", operation_kind=OperationKind.MESSAGE_EXECUTION) as parent:
        with (
            pytest.raises(asyncio.CancelledError) as captured,
            observe_operation(trace_id="trc_cancel", operation_kind=OperationKind.MODEL_GENERATION) as child,
        ):
            if registered_failure:
                child.fail(
                    failure_stage=HttpFailureStage.UNHANDLED_EXCEPTION,
                    failure_reason="unexpected_exception",
                    exception=exception_diagnostic_from_exception(ValueError("registered-failure")),
                )
            raise cancelled
        assert captured.value is cancelled
        assert get_current_parent_span_id() == parent.span_id
        parent.succeed()
    assert get_current_parent_span_id() == previous_span
    events = [json.loads(line) for line in stream.getvalue().splitlines()]
    assert [event["status"] for event in events] == ["started", "started", "failed", "success"]
    terminal = events[2]
    if registered_failure:
        assert terminal["exception"]["message"] == "exception_details_withheld"
    else:
        assert terminal["context"]["failure_reason"] == "cancelled"
        assert "exception" not in terminal
    assert "cancellation-body" not in stream.getvalue()
