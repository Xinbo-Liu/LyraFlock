"""应用错误响应、会话持久 JSON、诊断日志和资源生命周期测试。"""

from __future__ import annotations

import asyncio
import json
import logging
import sys
from datetime import UTC, datetime
from typing import Any, cast

import pytest
from fastapi import Request
from starlette.types import Scope

import app.runtime_lifecycle as lifecycle_module
from app.application.conversation.durable_json import JSON_KIND_MESSAGE_DISPLAY, dump_versioned_json
from app.application.conversation.knowledge_log_inventory import validate_application_retained_logs_v1
from app.http.request_state import bind_request_trace_id
from app.infrastructure.app_schema import ConversationSchemaError
from app.infrastructure.conversation_store.json_codec import (
    dump_datetime,
    dump_optional_datetime,
    load_datetime,
    load_json_array,
    load_json_object,
    load_optional_datetime,
)
from app.infrastructure.postgres import utc_microseconds
from app.observability.logger import DIAGNOSTIC_LOGGER_NAME, JsonRedactingFormatter
from app.runtime_lifecycle import HardLifecycleDeadlineExceeded, LifecycleTaskSupervisor


def _request(path: str = "/business-workbench-api/v1/unit", *, method: str = "GET") -> Request:
    """构造只含公共 HTTP 元数据的测试请求。

    参数:
        path（str）表示不含查询串的公开请求路径。
        method（str）表示必须与目标操作一致的 HTTP 方法。

    返回:
        Request: 带格式有效测试 Trace 的 Starlette 请求。
    """

    scope: Scope = {
        "type": "http",
        "asgi": {"version": "3.0", "spec_version": "2.3"},
        "http_version": "1.1",
        "method": method,
        "scheme": "http",
        "path": path,
        "raw_path": path.encode("ascii"),
        "query_string": b"",
        "root_path": "",
        "headers": [],
        "client": ("unit-client", 10000),
        "server": ("unit-server", 80),
        "state": {},
    }
    bind_request_trace_id(scope, "trc_runtime_gate")
    return Request(scope)


def test_request_trace_binding_is_idempotent_but_cannot_be_rewritten() -> None:
    """请求生命周期选定 Trace 后只允许同值重入，不能被下游改写为另一条调用链。"""

    request = _request()
    bind_request_trace_id(request.scope, "trc_runtime_gate")

    with pytest.raises(ValueError, match="不得改写"):
        bind_request_trace_id(request.scope, "trc_other")


def test_request_trace_binding_rejects_credential_shaped_safe_ref() -> None:
    """请求状态边界不得把字符上合法的凭据形态值保存为 Trace。"""

    request = _request()
    request.scope["state"] = {}
    with pytest.raises(ValueError, match="trace_id"):
        bind_request_trace_id(request.scope, "aiat_" + "A" * 43)


@pytest.mark.parametrize(
    "payload",
    [
        "not-json",
        "[]",
        '{"version":1,"kind":"sse_event_data","payload":{},"extra":1}',
        '{"version":2,"kind":"sse_event_data","payload":{}}',
        '{"version":1,"kind":"other","payload":{}}',
        '{"value":NaN}',
    ],
)
def test_conversation_json_object_rejects_corruption(payload: str) -> None:
    """持久化对象的 JSON 语法、字段类型或 version/kind/payload 格式损坏必须抛结构异常。"""

    with pytest.raises(ConversationSchemaError):
        load_json_object(payload, expected_kind=JSON_KIND_MESSAGE_DISPLAY)


def test_conversation_json_array_and_datetime_fail_closed_behavior() -> None:
    """外层 JSON 为数组、非有限浮点和 durable 时间损坏都应有确定的失败关闭行为。"""

    dumped = dump_versioned_json(JSON_KIND_MESSAGE_DISPLAY, [1, "two"])
    moment = datetime(2026, 7, 10, 8, 30, tzinfo=UTC)

    assert load_json_array(dumped, expected_kind=JSON_KIND_MESSAGE_DISPLAY) == [1, "two"]
    with pytest.raises(ConversationSchemaError):
        load_json_array("{}")
    with pytest.raises(ValueError):
        dump_versioned_json(JSON_KIND_MESSAGE_DISPLAY, {"value": float("nan")})
    assert dump_datetime(moment) == utc_microseconds(moment)
    with pytest.raises(ValueError, match="带时区"):
        # 负向类型测试：普通对象不能冒充可序列化的 datetime。
        dump_datetime(cast(Any, object()))
    with pytest.raises(ValueError, match="带时区"):
        dump_datetime(datetime(2026, 7, 10, 8, 30))
    assert dump_optional_datetime(moment) == utc_microseconds(moment)
    assert dump_optional_datetime(None) is None
    field_name = "test_records.occurred_at"
    assert load_datetime(utc_microseconds(moment), field_name=field_name) == moment
    with pytest.raises(ConversationSchemaError, match=f"{field_name} 必须为 UTC 整数微秒"):
        # 负向类型测试：非时间文本必须被 BIGINT 微秒读取边界拒绝。
        load_datetime(cast(int, "invalid-time"), field_name=field_name)
    with pytest.raises(ConversationSchemaError, match=f"{field_name} 必须为 UTC 整数微秒"):
        # 负向类型测试：旧无时区时间文本不能冒充当前整数微秒。
        load_datetime(cast(int, "2026-07-10T08:30:00"), field_name=field_name)
    with pytest.raises(ConversationSchemaError, match=f"{field_name} 时间越界"):
        load_datetime(2**63 - 1, field_name=field_name)
    assert load_optional_datetime(utc_microseconds(moment), field_name=field_name) == moment
    assert load_optional_datetime(None, field_name=field_name) is None


def test_json_log_formatter_drops_unknown_extra_and_exposes_only_safe_exception_evidence() -> None:
    """结构化日志丢弃未知 extra，异常只保留安全类型与位置证据。"""

    credential = "aiat_" + "A" * 43
    try:
        raise RuntimeError(f"access_token={credential}")
    except RuntimeError:
        record = logging.LogRecord(
            name="runtime.gate",
            level=logging.ERROR,
            pathname=__file__,
            lineno=1,
            msg="处理失败",
            args=(),
            exc_info=sys.exc_info(),
        )
    record.__dict__["secret"] = "unit-secret"
    record.__dict__["normal"] = "安全摘要"

    payload = json.loads(JsonRedactingFormatter().format(record))

    assert "secret" not in payload
    assert "normal" not in payload
    exception = payload["exception"]
    assert exception["exception_type"] == "builtins.RuntimeError"
    assert exception["message"] == "exception_details_withheld"
    assert "test_json_log_formatter_drops_unknown_extra" in exception["traceback"]
    serialized = json.dumps(payload, ensure_ascii=False)
    assert credential not in serialized
    assert "exception_details_withheld" in serialized
    assert "access_token=" not in serialized


@pytest.mark.anyio
async def test_lifecycle_supervisor_preserves_late_start_source_exception_once() -> None:
    """迟到启动的普通失败必须通过固定外层 cause 返回，不能压成布尔状态。"""

    class LateStartFailureResource:
        def __init__(self) -> None:
            self.release = asyncio.Event()

        async def astart(self) -> None:
            try:
                await self.release.wait()
            except asyncio.CancelledError:
                await self.release.wait()
            raise ValueError("late start source detail")

        async def aclose(self) -> None:
            return

    supervisor = LifecycleTaskSupervisor()
    resource = LateStartFailureResource()
    with pytest.raises(HardLifecycleDeadlineExceeded, match="TEST_START_TIMEOUT"):
        await supervisor.start(resource, timeout_seconds=0.01, timeout_reason="TEST_START_TIMEOUT")
    resource.release.set()

    failures = await supervisor.observe_deferred_cleanup(
        timeout_seconds=0.1,
        timeout_reason="TEST_DEFERRED_TIMEOUT",
        failure_reason="TEST_DEFERRED_FAILED",
    )

    assert len(failures) == 1
    assert str(failures[0]) == "TEST_DEFERRED_FAILED"
    assert isinstance(failures[0].__cause__, ValueError)
    assert str(failures[0].__cause__) == "late start source detail"
    assert (
        await supervisor.observe_deferred_cleanup(
            timeout_seconds=0.1,
            timeout_reason="TEST_DEFERRED_TIMEOUT",
            failure_reason="TEST_DEFERRED_FAILED",
        )
        == []
    )


@pytest.mark.anyio
@pytest.mark.parametrize("outcome", ("ordinary", "control", "mixed", "trace-failure", "sink-failure"))
async def test_lifecycle_supervisor_preserves_detached_close_source_exception_once(
    outcome: str, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture,
) -> None:
    """迟到关闭保留原控制流；被筛掉的普通失败只记一次安全位置，诊断故障不改变结果。"""
    caplog.set_level(logging.ERROR, logger=DIAGNOSTIC_LOGGER_NAME)
    cancellation = asyncio.CancelledError()
    close_error = OSError("late close source detail")

    def unavailable_diagnostic(*_args: object, **_kwargs: object) -> None:
        raise KeyboardInterrupt("synthetic diagnostic failure")

    if outcome in {"trace-failure", "sink-failure"}:
        monkeypatch.setattr(lifecycle_module,
                            "create_trace_id" if outcome == "trace-failure" else "emit_internal_failure",
                            unavailable_diagnostic)

    class LateCloseFailureResource:
        def __init__(self) -> None:
            self.release = asyncio.Event()
            self.close_calls = 0

        async def aclose(self) -> None:
            self.close_calls += 1
            try:
                await self.release.wait()
            except asyncio.CancelledError:
                await self.release.wait()
            if outcome == "control":
                raise BaseExceptionGroup("synthetic close group", [cancellation])
            try:
                raise close_error
            except OSError:
                if outcome == "ordinary":
                    raise
                raise BaseExceptionGroup("synthetic close group", [cancellation, close_error]) from None

    supervisor = LifecycleTaskSupervisor()
    resource = LateCloseFailureResource()
    with pytest.raises(HardLifecycleDeadlineExceeded, match="TEST_CLOSE_TIMEOUT"):
        await supervisor.close(resource, timeout_seconds=0.01, timeout_reason="TEST_CLOSE_TIMEOUT")
    resource.release.set()

    failures = await supervisor.observe_deferred_cleanup(
        timeout_seconds=0.1,
        timeout_reason="TEST_DEFERRED_TIMEOUT",
        failure_reason="TEST_DEFERRED_FAILED",
    )

    assert len(failures) == 1
    if outcome == "ordinary":
        assert str(failures[0]) == "TEST_DEFERRED_FAILED"
        assert failures[0].__cause__ is close_error
    else:
        assert failures[0] is cancellation
        assert lifecycle_module.preserve_lifecycle_control_flow(
            BaseExceptionGroup("outer lifecycle group", failures)) is cancellation
    assert (
        await supervisor.observe_deferred_cleanup(
            timeout_seconds=0.1,
            timeout_reason="TEST_DEFERRED_TIMEOUT",
            failure_reason="TEST_DEFERRED_FAILED",
        )
        == []
    )
    assert resource.close_calls == 1 and not supervisor.has_deferred_cleanup
    lines = [JsonRedactingFormatter().format(record) for record in caplog.records
             if record.name == DIAGNOSTIC_LOGGER_NAME]
    if outcome == "mixed":
        assert len(lines) == 1
        event = json.loads(lines[0])
        assert event["event_name"] == "internal.failure" and event["status"] == "failed"
        assert event["operation_id"] == "runtime.lifecycle" and event["context"] == {"failure_stage": "unhandled"}
        assert all(value not in lines[0] for value in ("late close source detail", "synthetic close group"))
        assert event["exception"]["message"] == "exception_details_withheld"
        assert any(item["exception_type"] == "OSError" and item["function"] == "aclose"
                   for item in json.loads(event["exception"]["traceback"])["causes"])
        assert validate_application_retained_logs_v1(
            service_code="backend", stdout=lines[0] + "\n", stderr="").record_count == 1
    else:
        assert lines == []
