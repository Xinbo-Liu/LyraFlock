"""观测 emitter、自身健康累计、饱和边界与 readiness 安全投影测试。"""

from __future__ import annotations

import asyncio
import io
import json
import logging
from collections.abc import Callable, Iterator, Mapping
from contextvars import copy_context
from dataclasses import replace

import pytest

from agent_contracts.errors import ErrorCode
from agent_contracts.observability.diagnostics import DiagnosticEvent
from agent_contracts.observability.http import (
    HttpDirection,
    HttpEventStatus,
    HttpFailureStage,
    HttpSurfaceClass,
    OperationKind,
    OperationStatus,
)
from agent_contracts.observability.runtime_logs import project_runtime_log_message_v1
from agent_contracts.release_identity import APPLICATION_VERSION
from app.observability import access as access_observability
from app.observability import diagnostics as diagnostic_observability
from app.observability import events as operation_observability
from app.observability import health as health_observability
from app.observability import logger as logging_observability
from app.observability.access import HttpAccessEvent
from app.observability.events import OperationLifecycleEvent
from app.observability.health import ObservabilityEmitResult, ObservabilityHealth
from app.observability.readiness import ObservabilityReadinessComponent
from app.observability.tracing import (
    bind_current_operation_span_id,
    get_current_operation_span_id,
    reset_current_operation_span_id,
)
from app.schemas.health import ReadinessCheckStatus, ReadinessStatus
from tests.security_value_test_support import synthetic_jwt


@pytest.fixture
def isolated_observability_health(
    monkeypatch: pytest.MonkeyPatch,
) -> Callable[[], ObservabilityHealth]:
    """以隔离实例替换进程级累计器，不清空或修改原累计器中的观测历史。

    参数:
        monkeypatch（pytest.MonkeyPatch）表示仅在当前用例替换健康模块的内部累计器。

    返回:
        Callable[[], ObservabilityHealth]: 每次调用读取当前隔离累计器的不可变快照。
    """

    accumulator = health_observability._ObservabilityHealthAccumulator()
    monkeypatch.setattr(health_observability, "_PROCESS_OBSERVABILITY_HEALTH", accumulator)
    return health_observability.snapshot_observability_health


def _valid_http_event() -> HttpAccessEvent:
    """构造满足出站 authority 开始态关系的最小 HTTP 事件。

    返回:
        HttpAccessEvent: 不含动态载荷、地址或异常文本的合法固定测试事件。
    """

    return HttpAccessEvent(
        application_version=APPLICATION_VERSION,
        direction=HttpDirection.SERVER,
        trace_id="trace_observability_health",
        span_id="spn_observability_health",
        surface_class=HttpSurfaceClass.WORKBENCH,
        http_method="POST",
        status=HttpEventStatus.STARTED,
    )


def test_http_emitter_returns_typed_results_and_accumulates_only_failures(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    isolated_observability_health: Callable[[], ObservabilityHealth],
) -> None:
    """合法、关系非法和级别过滤必须返回不同闭集结果并只累计未写入事实。"""

    stream = io.StringIO()
    handler = logging_observability._FailOpenStreamHandler(stream)
    handler.setFormatter(logging_observability.JsonRedactingFormatter())
    logger = diagnostic_observability._LOGGER
    monkeypatch.setattr(logger, "handlers", [handler])
    monkeypatch.setattr(logger, "propagate", False)
    caplog.set_level(logging.INFO, logger=logger.name)

    accepted = access_observability.emit_http_access_event(_valid_http_event())
    invalid = access_observability.emit_http_access_event(
        replace(_valid_http_event(), surface_class=None)
    )
    monkeypatch.setattr(logger, "isEnabledFor", lambda _level: False)
    disabled = access_observability.emit_http_access_event(_valid_http_event())
    monkeypatch.setattr(logger, "isEnabledFor", lambda _level: True)
    monkeypatch.setattr(logger, "hasHandlers", lambda: False)
    missing_sink = access_observability.emit_http_access_event(_valid_http_event())

    health = isolated_observability_health()
    assert accepted is ObservabilityEmitResult.ACCEPTED
    assert invalid is ObservabilityEmitResult.INVALID_EVENT
    assert disabled is ObservabilityEmitResult.DISABLED_LEVEL
    assert missing_sink is ObservabilityEmitResult.SINK_FAILURE
    assert len(stream.getvalue().splitlines()) == 1
    assert health.total_failures == 3
    assert health.count(ObservabilityEmitResult.INVALID_EVENT) == 1
    assert health.count(ObservabilityEmitResult.DISABLED_LEVEL) == 1
    assert health.count(ObservabilityEmitResult.SINK_FAILURE) == 1


def test_http_failure_producer_uses_terminal_level(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    isolated_observability_health: Callable[[], ObservabilityHealth],
) -> None:
    """真实 HTTP emitter 的失败终态写 ERROR，开始态保留 INFO；日志健康不改变业务控制流。"""
    stream = io.StringIO()
    handler = logging_observability._FailOpenStreamHandler(stream)
    handler.setFormatter(logging_observability.JsonRedactingFormatter())
    logger = diagnostic_observability._LOGGER
    monkeypatch.setattr(logger, "handlers", [handler])
    monkeypatch.setattr(logger, "propagate", False)
    caplog.set_level(logging.INFO, logger=logger.name)
    failure = replace(_valid_http_event(), status=HttpEventStatus.FAILED,
                      failure_stage=HttpFailureStage.APPLICATION, request_bytes=2, request_body_complete=True,
                      response_bytes=0, response_body_complete=True, http_status=500, duration_ms=1)
    assert access_observability.emit_http_access_event(_valid_http_event()) is ObservabilityEmitResult.ACCEPTED
    assert access_observability.emit_http_access_event(failure) is ObservabilityEmitResult.ACCEPTED
    assert access_observability.emit_http_access_event(replace(failure, duration_ms=2**53)) is (
        ObservabilityEmitResult.INVALID_EVENT
    )
    lines = stream.getvalue().splitlines()
    assert [json.loads(line)["level"] for line in lines] == ["info", "error"]
    assert all(project_runtime_log_message_v1(line)["parse_status"] == "registered" for line in lines)
    assert isolated_observability_health().total_failures == 1


def test_operation_emitter_matches_history_contract_after_field_projection(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    isolated_observability_health: Callable[[], ObservabilityHealth],
) -> None:
    """非法错误码及矛盾终态不写入日志；可选字段丢弃后，合法事件仍能由历史消费者读取。"""
    stream = io.StringIO()
    handler = logging_observability._FailOpenStreamHandler(stream)
    handler.setFormatter(logging_observability.JsonRedactingFormatter())
    logger = diagnostic_observability._LOGGER
    monkeypatch.setattr(logger, "handlers", [handler])
    monkeypatch.setattr(logger, "propagate", False)
    caplog.set_level(logging.INFO, logger=logger.name)
    event = OperationLifecycleEvent(
        trace_id="trc_operation_history", span_id="spn_operation_history",
        operation_kind=OperationKind.MESSAGE_EXECUTION, status=OperationStatus.STARTED,
        fields={"attempt_count": 1, "unregistered": "synthetic-discarded-body", "dropped_field_count": 2},
    )
    assert operation_observability.emit_operation_lifecycle_event(event) is ObservabilityEmitResult.ACCEPTED
    assert operation_observability.emit_operation_lifecycle_event(
        replace(event, status=OperationStatus.SUCCESS),
    ) is ObservabilityEmitResult.ACCEPTED
    rejected = replace(event, status=OperationStatus.REJECTED, failure_stage=HttpFailureStage.APPLICATION,
                       error_code=ErrorCode.PERMISSION_DENIED.value)
    assert operation_observability.emit_operation_lifecycle_event(rejected) is ObservabilityEmitResult.ACCEPTED
    for invalid in (
        replace(event, status=OperationStatus.FAILED),
        replace(event, status=OperationStatus.SUCCESS, failure_stage=HttpFailureStage.APPLICATION,
                failure_reason="cancelled"),
        replace(rejected, error_code="free_form_error"),
        replace(rejected, duration_ms=2**53),
    ):
        assert operation_observability.emit_operation_lifecycle_event(invalid) is ObservabilityEmitResult.INVALID_EVENT
    lines = stream.getvalue().splitlines()
    assert len(lines) == 3
    assert all(project_runtime_log_message_v1(line)["parse_status"] == "registered" for line in lines)
    assert [json.loads(line)["context"]["dropped_field_count"] for line in lines] == [4, 3, 3]
    assert json.loads(lines[-1])["context"]["error_code"] == ErrorCode.PERMISSION_DENIED.value
    assert "synthetic-discarded-body" not in stream.getvalue()
    health = isolated_observability_health()
    assert health.total_failures == health.count(ObservabilityEmitResult.INVALID_EVENT) == 4


def test_both_emitters_classify_logger_call_failure_without_exposing_message(
    monkeypatch: pytest.MonkeyPatch,
    isolated_observability_health: Callable[[], ObservabilityHealth],
) -> None:
    """两个统一 emitter 都必须把 logger 调用异常归为 sink_failure 且不保留异常消息。"""

    sensitive_message = synthetic_jwt()

    def fail_log(*_args: object, **_kwargs: object) -> None:
        """模拟 logger 调用边界故障，不接触事件内容。"""

        raise OSError(sensitive_message)

    logger = diagnostic_observability._LOGGER
    monkeypatch.setattr(logger, "isEnabledFor", lambda _level: True)
    monkeypatch.setattr(logger, "hasHandlers", lambda: True)
    monkeypatch.setattr(logger, "log", fail_log)

    http_result = access_observability.emit_http_access_event(_valid_http_event())
    operation_result = operation_observability.emit_operation_lifecycle_event(
        OperationLifecycleEvent(
            trace_id="trc_observability_health",
            span_id="spn_operation_health",
            operation_kind=OperationKind.MESSAGE_EXECUTION,
            status=OperationStatus.STARTED,
        )
    )

    health = isolated_observability_health()
    assert http_result is ObservabilityEmitResult.SINK_FAILURE
    assert operation_result is ObservabilityEmitResult.SINK_FAILURE
    assert health.count(ObservabilityEmitResult.SINK_FAILURE) == 2
    assert sensitive_message not in repr(health)


def test_stream_handler_records_sink_failure_without_recursive_formatter_or_stderr(
    isolated_observability_health: Callable[[], ObservabilityHealth],
) -> None:
    """标准 handler 的末端故障入口只更新计数，不再次格式化或输出原 LogRecord。"""

    stream = io.StringIO()
    handler = logging_observability._FailOpenStreamHandler(stream)
    record = logging.LogRecord(
        name="app.unit",
        level=logging.ERROR,
        pathname="C:/private/observability.py",
        lineno=1,
        msg=synthetic_jwt(),
        args=(),
        exc_info=None,
    )

    handler.handleError(record)

    health = isolated_observability_health()
    assert stream.getvalue() == ""
    assert health.count(ObservabilityEmitResult.SINK_FAILURE) == 1
    assert record.msg not in repr(health)
    assert "private/observability.py" not in repr(health)


def test_typed_emit_detects_sink_failure_swallowed_inside_standard_handler(
    monkeypatch: pytest.MonkeyPatch,
    isolated_observability_health: Callable[[], ObservabilityHealth],
) -> None:
    """handler 内部吞掉输出异常后，唯一 emit 入口仍须返回 sink_failure 而不是 accepted。"""

    logger = logging.Logger("app.observability.health.test", level=logging.INFO)
    logger.propagate = False
    handler = logging_observability._FailOpenStreamHandler(io.StringIO())
    logger.handlers = [handler]
    monkeypatch.setattr(handler, "emit", handler.handleError)

    result = logging_observability.emit_structured_log(
        logger,
        logging.INFO,
        "固定消息",
        extra={"trace_id": "trc_swallowed_sink_failure"},
    )

    health = isolated_observability_health()
    assert result is ObservabilityEmitResult.SINK_FAILURE
    assert health.count(ObservabilityEmitResult.SINK_FAILURE) == 1


@pytest.mark.parametrize("drop_by", ("level", "filter"))
def test_typed_emit_requires_a_governed_handler_to_really_write(
    drop_by: str,
    isolated_observability_health: Callable[[], ObservabilityHealth],
) -> None:
    """handler 自身丢弃记录时不得把“调用过 logger”伪装成真实投递。

    参数:
        drop_by（str）表示用 handler level 还是 filter 拒绝本次记录。
        isolated_observability_health（Callable[[], ObservabilityHealth]）表示隔离健康快照读取器。
    """

    stream = io.StringIO()
    logger = logging.Logger("app.observability.delivery.test", level=logging.INFO)
    logger.propagate = False
    handler = logging_observability._FailOpenStreamHandler(stream)
    if drop_by == "level":
        handler.setLevel(logging.ERROR)
    else:
        handler.addFilter(lambda _record: False)
    logger.handlers = [handler]

    result = logging_observability.emit_structured_log(
        logger,
        logging.INFO,
        "固定消息",
        extra={"trace_id": "trc_filtered_sink"},
    )

    assert result is ObservabilityEmitResult.SINK_FAILURE
    assert stream.getvalue() == ""
    assert isolated_observability_health().count(ObservabilityEmitResult.SINK_FAILURE) == 1


def test_formatter_counts_invalid_registered_field_without_rejecting_safe_record(
    isolated_observability_health: Callable[[], ObservabilityHealth],
) -> None:
    """普通日志字段非法时 formatter 保留脱敏主体，并累计一次 invalid_event。"""

    record = logging.LogRecord("app.unit", logging.INFO, __file__, 1, "固定消息", (), None)
    unsafe_trace = synthetic_jwt()
    record.trace_id = unsafe_trace

    serialized = logging_observability.JsonRedactingFormatter().format(record)
    health = isolated_observability_health()

    assert "固定消息" in serialized
    assert "观测事件投影被拒绝" not in serialized
    assert unsafe_trace not in serialized
    assert health.count(ObservabilityEmitResult.INVALID_EVENT) == 1


def test_typed_emit_returns_invalid_when_formatter_drops_a_registered_field(
    isolated_observability_health: Callable[[], ObservabilityHealth],
) -> None:
    """最终 formatter 丢弃关系字段时必须返回 invalid_event，而非只报告 stream 已写。"""

    stream = io.StringIO()
    logger = logging.Logger("app.observability.projection.test", level=logging.INFO)
    logger.propagate = False
    handler = logging_observability._FailOpenStreamHandler(stream)
    handler.setFormatter(logging_observability.JsonRedactingFormatter())
    logger.handlers = [handler]

    result = logging_observability.emit_structured_log(
        logger,
        logging.INFO,
        "固定消息",
        extra={
            "event_name": "model.generation.completed",
            "exception_module": "provider.internal",
        },
    )

    assert result is ObservabilityEmitResult.INVALID_EVENT
    payload = json.loads(stream.getvalue())
    assert set(payload) == {"level", "logger", "message", "timestamp"}
    assert payload["message"] == "观测事件投影被拒绝"
    assert "exception_module" not in payload
    assert "exception_type" not in payload
    assert "event_name" not in payload
    assert "failure_reason" not in payload
    assert isolated_observability_health().count(ObservabilityEmitResult.INVALID_EVENT) == 1


def test_clock_and_id_failures_accumulate_without_changing_fail_open_results(
    monkeypatch: pytest.MonkeyPatch,
    isolated_observability_health: Callable[[], ObservabilityHealth],
) -> None:
    """随机源与单调时钟异常仍返回空值，同时分别留下固定分类累计值。"""

    sensitive_message = "private clock and id implementation detail"
    monkeypatch.setattr(
        operation_observability,
        "new_span_id",
        lambda: (_ for _ in ()).throw(OSError(sensitive_message)),
    )
    monkeypatch.setattr(
        operation_observability,
        "_monotonic_ns",
        lambda: (_ for _ in ()).throw(OSError(sensitive_message)),
    )

    assert operation_observability.try_new_span_id() is None
    assert operation_observability.try_monotonic_start_ns() is None
    assert operation_observability.try_monotonic_duration_ms(1) is None

    health = isolated_observability_health()
    assert health.count(ObservabilityEmitResult.ID_FAILURE) == 1
    assert health.count(ObservabilityEmitResult.CLOCK_FAILURE) == 2
    assert health.total_failures == 3
    assert sensitive_message not in repr(health)


def test_clock_projection_rejects_invalid_values_and_rollback(
    monkeypatch: pytest.MonkeyPatch,
    isolated_observability_health: Callable[[], ObservabilityHealth],
) -> None:
    """非整数时钟值和单调回退不得被伪装成零耗时。"""

    monkeypatch.setattr(operation_observability, "_monotonic_ns", lambda: "invalid")
    assert operation_observability.try_monotonic_start_ns() is None
    monkeypatch.setattr(operation_observability, "_monotonic_ns", lambda: 9)
    assert operation_observability.try_monotonic_duration_ms(10) is None

    health = isolated_observability_health()
    assert health.count(ObservabilityEmitResult.CLOCK_FAILURE) == 2


def test_context_reset_failure_uses_same_nonrecursive_health_exit(
    monkeypatch: pytest.MonkeyPatch,
    isolated_observability_health: Callable[[], ObservabilityHealth],
) -> None:
    """ContextVar 令牌恢复失败不得再由裸 suppress 静默吞掉。"""

    token = bind_current_operation_span_id("spn_context_health")
    monkeypatch.setattr(
        operation_observability,
        "reset_current_operation_span_id",
        lambda _token: (_ for _ in ()).throw(RuntimeError("private context failure")),
    )
    try:
        observation = operation_observability.OperationObservation(
            trace_id="trc_context_health", operation_kind=OperationKind.MESSAGE_EXECUTION,
        )
        with operation_observability.operation_context(observation):
            assert get_current_operation_span_id() == observation.span_id
        observation.succeed()
        observation.finish()
    finally:
        reset_current_operation_span_id(token)

    health = isolated_observability_health()
    assert health.count(ObservabilityEmitResult.CONTEXT_FAILURE) == 1
    assert "private context failure" not in repr(health)


def test_buffered_output_reserves_capacity_and_confirms_flush() -> None:
    """阻塞写端时请求仍能交接，普通记录超过字节配额时告警可以排队并确认刷新。"""
    from concurrent.futures import Future
    from threading import Event

    from app.observability.output import LogOutput, delivery_receipt

    entered, release = Event(), Event()

    class SlowStream(io.StringIO):
        def write(self, value: str) -> int:
            entered.set()
            if not release.wait(2):
                raise OSError
            return super().write(value)

    stream = SlowStream()
    output = LogOutput(stream)
    receipt: Future[ObservabilityEmitResult] = Future()
    try:
        assert output.submit("a\n", priority=False) is ObservabilityEmitResult.QUEUED
        assert entered.wait(1)
        assert output.submit("b" * 2_000_000, priority=False) is ObservabilityEmitResult.QUEUE_FULL
        token = delivery_receipt.set(receipt)
        try:
            assert output.submit("c\n", priority=True) is ObservabilityEmitResult.QUEUED
        finally:
            delivery_receipt.reset(token)
        assert not receipt.done()
        pending = output.statistics()
        assert (pending["depth"], pending["in_flight"], pending["enqueued"], pending["flushed"]) == (1, 1, 2, 0)
        assert "last_flush_age_ms" not in pending
        release.set()
        assert receipt.result(timeout=1) is ObservabilityEmitResult.ACCEPTED
    finally:
        release.set()
        output.close()
    assert stream.getvalue() == "a\nc\n"
    assert output.statistics()["flushed"] == 2


def test_observability_health_counts_saturate_and_snapshot_is_detached(monkeypatch: pytest.MonkeyPatch) -> None:
    """长期进程计数必须在固定上限饱和，旧快照不得随新记录变化。"""

    clock = [10.0]
    monkeypatch.setattr(health_observability, "monotonic", lambda: clock[0])
    accumulator = health_observability._ObservabilityHealthAccumulator(maximum_count=2)
    accumulator.record(ObservabilityEmitResult.INVALID_EVENT)
    before = accumulator.snapshot()
    for _index in range(4):
        accumulator.record(ObservabilityEmitResult.INVALID_EVENT)
        accumulator.record(ObservabilityEmitResult.SINK_FAILURE)
    after = accumulator.snapshot()

    assert before.count(ObservabilityEmitResult.INVALID_EVENT) == 1
    assert before.count(ObservabilityEmitResult.SINK_FAILURE) == 0
    assert after.count(ObservabilityEmitResult.INVALID_EVENT) == 2
    assert after.count(ObservabilityEmitResult.SINK_FAILURE) == 2
    assert after.total_failures == 4
    assert after.degraded
    clock[0] += health_observability.FAULT_WINDOW_SECONDS
    accumulator.record(ObservabilityEmitResult.DISABLED_LEVEL)
    assert not accumulator.snapshot().degraded
    assert accumulator.snapshot().count(ObservabilityEmitResult.SINK_FAILURE) == 2


@pytest.mark.anyio
async def test_readiness_projects_only_fixed_observability_summary(
    isolated_observability_health: Callable[[], ObservabilityHealth],
) -> None:
    """readiness 只读投影健康/降级固定原因，不公开分类计数或改变必需性。"""

    component = ObservabilityReadinessComponent()
    ready = await component.check_readiness()
    health_observability.record_observability_result(ObservabilityEmitResult.INVALID_EVENT)
    health_observability.record_observability_result(ObservabilityEmitResult.CLOCK_FAILURE)
    degraded = await component.check_readiness()

    assert isolated_observability_health().total_failures == 2
    assert component.check_refs == ("observability",)
    assert ready.status is ReadinessStatus.READY
    assert ready.checks[0].status is ReadinessCheckStatus.READY
    assert ready.checks[0].reason_code == "OBSERVABILITY_HEALTHY"
    assert degraded.status is ReadinessStatus.DEGRADED
    assert degraded.checks[0].status is ReadinessCheckStatus.DEGRADED
    assert degraded.checks[0].required is False
    assert degraded.checks[0].reason_code == "OBSERVABILITY_DEGRADED"
    assert set(degraded.checks[0].model_dump()) == {
        "check_ref",
        "status",
        "required",
        "reason_code",
    }


class _UnreadableDiagnosticContext(Mapping[str, object]):
    """模拟事实投影在读取前失败；日志入口不得替换调用方正在处理的异常。"""

    def __iter__(self) -> Iterator[str]:
        """拒绝枚举尚未成功取得的诊断事实。"""
        raise RuntimeError("diagnostic_context_unavailable")

    def __len__(self) -> int:
        """拒绝把诊断事实的真假当作业务控制条件。"""
        raise RuntimeError("diagnostic_context_unavailable")

    def __getitem__(self, key: str) -> object:
        """模拟登记字段的读取失败，而非丢弃字段的枚举失败。"""
        del key
        raise RuntimeError("diagnostic_context_unavailable")


@pytest.mark.parametrize("failure", ("trace", "operation", "context"))
def test_internal_failure_construction_never_replaces_original_exception(
    failure: str,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    isolated_observability_health: Callable[[], ObservabilityHealth],
) -> None:
    """标识或事实读取失败只累计一次健康故障，原异常仍由业务边界决定传播。"""
    handler = logging_observability._FailOpenStreamHandler(io.StringIO())
    handler.setFormatter(logging_observability.JsonRedactingFormatter())
    monkeypatch.setattr(diagnostic_observability._LOGGER, "handlers", [handler])
    monkeypatch.setattr(diagnostic_observability._LOGGER, "propagate", False)
    caplog.set_level(logging.INFO, logger=diagnostic_observability._LOGGER.name)
    original = RuntimeError("original_operation_failure")
    with pytest.raises(RuntimeError) as raised:
        try:
            raise original
        except RuntimeError as source:
            result = diagnostic_observability.emit_internal_failure(
                source,
                trace_id="" if failure == "trace" else "trc_internal_failure",
                operation_id=" " if failure == "operation" else "op_internal_failure",
                context=_UnreadableDiagnosticContext() if failure == "context" else None,
            )
            assert result is ObservabilityEmitResult.INVALID_EVENT
            raise
    assert raised.value is original
    health = isolated_observability_health()
    assert health.total_failures == 1
    assert health.count(ObservabilityEmitResult.INVALID_EVENT) == 1
    assert "original_operation_failure" not in repr(health)


@pytest.mark.parametrize("failure_stage", ("conversion", "write", "flush"))
def test_diagnostic_conversion_and_sink_failures_are_counted_once(
    failure_stage: str,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    isolated_observability_health: Callable[[], ObservabilityHealth],
) -> None:
    """转换失败不触碰 sink，输出失败不冒充输入错误，同次失败只累计一次。"""
    stream = io.StringIO()
    handler = logging_observability._FailOpenStreamHandler(stream)
    handler.setFormatter(logging_observability.JsonRedactingFormatter())
    logger = diagnostic_observability._LOGGER
    monkeypatch.setattr(logger, "handlers", [handler])
    monkeypatch.setattr(logger, "propagate", False)
    caplog.set_level(logging.INFO, logger=logger.name)

    def fail_sink(*_args: object) -> None:
        raise OSError("synthetic sink failure")

    if failure_stage != "conversion":
        monkeypatch.setattr(stream, failure_stage, fail_sink)
    result = diagnostic_observability.emit_diagnostic(DiagnosticEvent(
        event_name="internal.failure", trace_id="trc_projection_failure", operation_id="projection",
        status="failed", context=_UnreadableDiagnosticContext() if failure_stage == "conversion" else {},
    ))
    expected = (
        ObservabilityEmitResult.INVALID_EVENT if failure_stage == "conversion" else ObservabilityEmitResult.SINK_FAILURE
    )
    assert result is expected
    health = isolated_observability_health()
    assert health.total_failures == 1 and health.count(expected) == 1
    if failure_stage != "flush":
        assert stream.getvalue() == ""


def test_internal_failure_delegates_context_without_copy_or_truth_probe(
    monkeypatch: pytest.MonkeyPatch,
    isolated_observability_health: Callable[[], ObservabilityHealth],
) -> None:
    """入口只组装事件，事实遍历和输出健康仍由原 emitter 独占。"""
    context = _UnreadableDiagnosticContext()
    original = RuntimeError("original_operation_failure")
    events: list[DiagnosticEvent] = []

    def accept(event: DiagnosticEvent) -> ObservabilityEmitResult:
        """只观察交接对象，不把测试替身变成第二个诊断转换器。"""
        events.append(event)
        return ObservabilityEmitResult.ACCEPTED

    monkeypatch.setattr(diagnostic_observability, "emit_diagnostic", accept)
    assert diagnostic_observability.emit_internal_failure(
        original, trace_id="trc_internal_failure", operation_id="op_internal_failure", context=context,
    ) is ObservabilityEmitResult.ACCEPTED
    assert len(events) == 1
    event = events[0]
    assert event.context is context and event.exception is original
    assert (event.event_name, event.status) == ("internal.failure", "failed")
    assert (event.trace_id, event.operation_id) == ("trc_internal_failure", "op_internal_failure")
    assert isolated_observability_health().total_failures == 0


def test_internal_failure_without_exception_does_not_touch_observation_inputs(
    isolated_observability_health: Callable[[], ObservabilityHealth],
) -> None:
    """没有被消费的源异常时不构造事件、不读取诊断事实，也不制造健康噪音。"""
    assert diagnostic_observability.emit_internal_failure(
        None, trace_id="", operation_id="", context=_UnreadableDiagnosticContext(),
    ) is None
    assert isolated_observability_health().total_failures == 0


@pytest.mark.parametrize("outcome", ("success", "failure", "cancelled"))
def test_span_binding_failure_keeps_business_outcome_and_parent_context(
    outcome: str,
    monkeypatch: pytest.MonkeyPatch,
    isolated_observability_health: Callable[[], ObservabilityHealth],
) -> None:
    """绑定故障只影响上下文传播，不阻止业务执行或覆盖原异常与取消。"""
    events: list[OperationLifecycleEvent] = []

    def capture(event: OperationLifecycleEvent) -> ObservabilityEmitResult:
        """观察生命周期交接，不代替事件关系或 stdout 测试。"""
        events.append(event)
        return ObservabilityEmitResult.ACCEPTED

    def fail_bind(_span: str) -> None:
        """在 ContextVar 取得令牌之前注入边界失败。"""
        raise RuntimeError("span_binding_unavailable")

    monkeypatch.setattr(operation_observability, "emit_operation_lifecycle_event", capture)
    monkeypatch.setattr(operation_observability, "bind_current_operation_span_id", fail_bind)
    parent = bind_current_operation_span_id("spn_parent")
    original = asyncio.CancelledError() if outcome == "cancelled" else RuntimeError("original_operation_failure")
    entered = False
    try:
        scope = operation_observability.observe_operation(
            trace_id="trc_binding_failure", operation_kind=OperationKind.MESSAGE_EXECUTION,
        )
        if outcome == "success":
            with scope as observation:
                entered = True
                assert get_current_operation_span_id() == "spn_parent"
                observation.succeed()
        else:
            with pytest.raises(type(original)) as raised, scope as observation:
                entered = True
                raise original
            assert raised.value is original
        assert entered
        assert get_current_operation_span_id() == "spn_parent"
        assert [event.status for event in events] == [
            OperationStatus.STARTED, OperationStatus.SUCCESS if outcome == "success" else OperationStatus.FAILED,
        ]
        assert all(event.parent_span_id == "spn_parent" and event.span_id == observation.span_id for event in events)
        assert isolated_observability_health().count(ObservabilityEmitResult.CONTEXT_FAILURE) == 1
    finally:
        reset_current_operation_span_id(parent)


def test_terminal_handle_finishes_in_copied_context_after_original_scope_exits(
    monkeypatch: pytest.MonkeyPatch,
    isolated_observability_health: Callable[[], ObservabilityHealth],
) -> None:
    """原作用域独占令牌，交接后的终态句柄不会修改任一上下文且重复完成无副作用。"""
    events: list[OperationLifecycleEvent] = []

    def capture(event: OperationLifecycleEvent) -> ObservabilityEmitResult:
        """记录开始与完成交接数量，避免用内部字段代替所有者恢复行为。"""
        events.append(event)
        return ObservabilityEmitResult.ACCEPTED

    monkeypatch.setattr(operation_observability, "emit_operation_lifecycle_event", capture)
    parent = bind_current_operation_span_id("spn_parent")
    try:
        observation = operation_observability.OperationObservation(
            trace_id="trc_context_owner", operation_kind=OperationKind.MESSAGE_EXECUTION,
        )
        with operation_observability.operation_context(observation):
            assert get_current_operation_span_id() == observation.span_id
            copied = copy_context()
        assert get_current_operation_span_id() == "spn_parent"
        observation.succeed()
        copied.run(observation.finish)
        assert get_current_operation_span_id() == "spn_parent"
        assert copied.run(get_current_operation_span_id) == observation.span_id
        observation.finish(RuntimeError("late failure"))
        assert [event.status for event in events] == [OperationStatus.STARTED, OperationStatus.SUCCESS]
        assert isolated_observability_health().total_failures == 0
    finally:
        reset_current_operation_span_id(parent)
