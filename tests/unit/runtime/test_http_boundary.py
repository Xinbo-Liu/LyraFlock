"""HTTP 生命周期、SSE/断连、字节完整性、统一错误响应体与 framing 边界测试。"""

import asyncio
import io
import json
import os
import subprocess
import sys
import traceback
from collections.abc import Sequence
from pathlib import Path
from typing import Any

import httpx2 as httpx
import pytest
from fastapi import FastAPI
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from agent_contracts.observability.http import HttpFailureStage
from agent_contracts.release_identity import APPLICATION_VERSION
from app.http.middleware import (
    HttpLifecycleFastAPI,
    HttpRequestLifecycleMiddleware,
    RequestExecutionFailure,
)
from app.http.request_limits import HTTP_REQUEST_BODY_MAX_BYTES, BoundedJsonRoute
from app.http.request_state import (
    set_http_failure,
)
from app.observability import diagnostics as diagnostic_observability
from app.observability import events as observation_events
from app.observability.logger import configure_logging
from scripts.contracts.sync_business_workbench_openapi import create_schema_application

_BOOTSTRAP = "/business-workbench-api/v1/bootstrap"
pytestmark = pytest.mark.integration

_BOUNDARY_HEADERS = {"X-Trace-Id": "trace_http_boundary"}
_ROOT = Path(__file__).resolve().parents[3]


def test_knowledge_child_failure_is_private_through_http_and_outer_server_logging() -> None:
    """并发请求及子任务的异常正文均不能经 HTTP 终态或外层服务器打印。"""
    stream = io.StringIO()
    configure_logging("info", stream=stream)
    marker = "private-knowledge-validation-body"

    async def run_request(*, knowledge: bool) -> str:
        """运行一个具有独立 HTTP 上下文的实际 ASGI 边界。"""
        async def downstream(scope: Scope, receive: Receive, send: Send) -> None:
            """在真实子任务中发现知识身份，再让原异常穿过 HTTP。"""
            await asyncio.create_task(asyncio.sleep(0))
            raise ValueError(marker if knowledge else "ordinary-validation-details")

        async def receive() -> Message:
            """返回实际空请求，不引入等待或外部 IO。"""
            return {"type": "http.request", "body": b"", "more_body": False}

        async def send(message: Message) -> None:
            """未处理故障由外层负责响应，本例不应收到正文。"""
            pytest.fail("unexpected response")

        try:
            await HttpRequestLifecycleMiddleware(downstream, application_version=APPLICATION_VERSION)(
                _http_scope((), method="GET", path="/outside-contract"), receive, send,
            )
        except Exception as error:
            assert type(error) is RequestExecutionFailure
            return "".join(traceback.format_exception(error))
        raise AssertionError("expected failure")

    async def run_both() -> tuple[str, str]:
        """交错执行两个请求，确认 ContextVar 共享仅发生于原请求子任务。"""
        first, second = await asyncio.gather(run_request(knowledge=True), run_request(knowledge=False))
        return first, second

    private, ordinary = asyncio.run(run_both())
    assert marker not in private and marker not in stream.getvalue()
    assert "request_execution_failed" in private
    assert "ordinary-validation-details" not in ordinary
    events = _structured_log_lines(stream)
    assert len(events) == 4
    failures = [event["exception"] for event in events if "exception" in event]
    assert len(failures) == 2
    assert any(item["message"] == "exception_details_withheld" for item in failures)
    assert all("ordinary-validation-details" not in item["message"] for item in failures)


def _http_request(
    app: ASGIApp,
    method: str,
    path: str,
    *,
    headers: dict[str, str] | None = None,
    content: bytes | None = None,
    raise_app_exceptions: bool = True,
) -> httpx.Response:
    """在同一事件循环内请求无应用启动资源的 HTTP 边界并关闭客户端。

    请求构造、完整响应读取及异常传播由 HTTPX 的 ASGI transport 负责。
    """

    async def execute() -> httpx.Response:
        """通过实际 ASGI 应用读取一次完整 HTTP 响应。"""

        transport = httpx.ASGITransport(app=app, raise_app_exceptions=raise_app_exceptions)
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
            return await client.request(method, path, headers=headers, content=content)

    return asyncio.run(execute())


def _http_scope(
    headers: Sequence[tuple[bytes, bytes]],
    *,
    method: str = "POST",
    path: str = "/business-workbench-api/v1/test",
) -> Scope:
    """构造保留重复 header 的最小 HTTP ASGI scope。

    参数:
        headers（Sequence[tuple[bytes, bytes]]）表示需要原样传入中间件的请求头序列。
        method（str）表示测试请求方法；未指定时使用 ``POST``。
        path（str）表示测试请求的具体路径；未指定时使用合同外测试路径。

    返回:
        Scope: 可由纯 ASGI 中间件处理且保留指定方法、路径和重复 Header 的请求上下文。
    """

    return {
        "type": "http",
        "asgi": {"version": "3.0"},
        "http_version": "1.1",
        "method": method,
        "scheme": "http",
        "path": path,
        "raw_path": path.encode("ascii"),
        "query_string": b"",
        "root_path": "",
        "headers": list(headers),
        "client": ("127.0.0.1", 50000),
        "server": ("testserver", 80),
        "state": {},
    }


def _run_asgi(
    app: ASGIApp,
    *,
    headers: Sequence[tuple[bytes, bytes]],
    request_messages: Sequence[Message],
    method: str = "POST",
    path: str = "/business-workbench-api/v1/test",
) -> list[Message]:
    """同步执行一次原始 ASGI 请求并收集响应事件。

    参数:
        app（ASGIApp）表示待验证的纯 ASGI 应用或中间件链。
        headers（Sequence[tuple[bytes, bytes]]）表示保留重复项的原始请求头。
        request_messages（Sequence[Message]）表示按顺序交付的请求体或断开事件。
        method（str）表示传给应用的请求方法；未指定时使用 ``POST``。
        path（str）表示传给应用的具体请求路径。

    返回:
        list[Message]: 下游应用发送的响应起始和响应体事件。
    """

    async def execute() -> list[Message]:
        """在单个事件循环内驱动 ASGI 请求。

        返回:
            list[Message]: 完整响应事件列表。
        """

        pending = list(request_messages)
        sent: list[Message] = []

        async def receive() -> Message:
            """依次返回测试请求事件。

            返回:
                Message: 尚有输入时返回首项；耗尽后返回 ``http.disconnect``。
            """

            if pending:
                return pending.pop(0)
            return {"type": "http.disconnect"}

        async def send(message: Message) -> None:
            """保存应用产生的单个响应事件。

            参数:
                message（Message）表示 ASGI 响应起始或响应体事件。
            """

            sent.append(message)

        await app(_http_scope(headers, method=method, path=path), receive, send)
        return sent

    return asyncio.run(execute())


def _structured_log_lines(stream: io.StringIO) -> list[dict[str, Any]]:
    """解析测试流中的逐行 JSON 日志。

    参数:
        stream（io.StringIO）表示由 JSON formatter 写入的内存文本流。

    返回:
        list[dict[str, Any]]: 按输出顺序解析的非空 JSON object 日志。
    """

    events: list[dict[str, Any]] = []
    for line in stream.getvalue().splitlines():
        if not line:
            continue
        event = json.loads(line)
        context = event.get("context")
        if isinstance(context, dict):
            event = {**context, **event}
        exception = event.get("exception")
        if isinstance(exception, dict):
            exception_type = exception.get("exception_type")
            if isinstance(exception_type, str):
                event["exception_type"] = exception_type.rsplit(".", 1)[-1]
            event["traceback"] = exception.get("traceback")
        events.append(event)
    return events


def _response_status(messages: Sequence[Message]) -> int:
    """读取原始 ASGI 响应状态码。

    参数:
        messages（Sequence[Message]）表示完整 ASGI 响应事件。

    返回:
        int: 唯一 ``http.response.start`` 事件中的 HTTP 状态码。
    """

    starts = [message for message in messages if message["type"] == "http.response.start"]
    assert len(starts) == 1
    status = starts[0].get("status")
    assert isinstance(status, int)
    return status


@pytest.mark.parametrize("failure_point", ("span", "clock"))
def test_lifecycle_observation_setup_failure_does_not_change_http_result(
    monkeypatch: pytest.MonkeyPatch,
    failure_point: str,
) -> None:
    """随机源或单调时钟失效只能降级观测，不能把正常请求改写为 500。"""

    def fail_observation_source() -> int:
        raise OSError("synthetic observation setup failure")

    if failure_point == "span":
        monkeypatch.setattr(observation_events, "new_span_id", fail_observation_source)
    else:
        monkeypatch.setattr(observation_events, "_monotonic_ns", fail_observation_source)

    from app.observability.tracing import (
        bind_current_http_span_id,
        get_current_http_span_id,
        reset_current_http_span_id,
    )

    app = HttpLifecycleFastAPI(lifecycle_application_version=APPLICATION_VERSION)

    @app.get(_BOOTSTRAP, operation_id="testWorkbenchHealth")
    async def health() -> dict[str, str | None]:
        return {"span": get_current_http_span_id()}

    outer = bind_current_http_span_id("spn_outer_request")
    try:
        response = _http_request(app, "GET", _BOOTSTRAP,
                                 headers={"X-Trace-Id": f"trace_observation_{failure_point}"})
        assert response.status_code == 200
        span = response.json()["span"]
        assert (span is None) == (failure_point == "span")
        assert span != "spn_outer_request"
        assert get_current_http_span_id() == "spn_outer_request"
    finally:
        reset_current_http_span_id(outer)


def test_sse_terminal_event_waits_for_final_response_block() -> None:
    """SSE 只有最后一个响应块发送完成后才能记录成功终态。"""

    stream = io.StringIO()
    configure_logging("info", stream=stream)
    first_chunk = b"event: message\ndata: {}\n\n"
    final_chunk = b"event: done\ndata: {}\n\n"

    async def downstream(scope: Scope, receive: Receive, send: Send) -> None:
        _ = receive

        await send(
            {
                "type": "http.response.start",
                "status": 200,
                "headers": [
                    (b"content-type", b"text/event-stream"),
                    (b"cache-control", b"no-cache"),
                    (b"x-accel-buffering", b"no"),
                ],
            }
        )
        await send(
            {
                "type": "http.response.body",
                "body": first_chunk,
                "more_body": True,
            }
        )
        assert len(_structured_log_lines(stream)) == 1
        await send({"type": "http.response.body", "body": final_chunk})

    app = HttpRequestLifecycleMiddleware(
        downstream,
        application_version=APPLICATION_VERSION,

    )
    _run_asgi(
        app,
        headers=[(b"x-trace-id", b"trace_sse_complete")],
        request_messages=[{"type": "http.request", "body": b"", "more_body": False}],
        method="GET",
        path="/business-workbench-api/v1/tasks/task_test/rounds/1/stream",
    )

    events = _structured_log_lines(stream)
    assert len(events) == 2
    completed = events[1]
    assert completed["surface_class"] == "workbench"
    assert completed["status"] == "success"
    assert completed["response_media"] == "event_stream"
    assert completed["response_bytes"] == len(first_chunk) + len(final_chunk)
    assert completed["response_body_complete"] is True


def test_application_exception_after_complete_response_keeps_root_failure_stage() -> None:
    """响应已经完整发送也不能把随后发生的应用异常误报为传输链路失败。"""

    stream = io.StringIO()
    configure_logging("info", stream=stream)

    async def downstream(scope: Scope, receive: Receive, send: Send) -> None:
        """发送完整响应后模拟下游收尾逻辑抛出未处理异常。"""

        _ = receive

        await send({"type": "http.response.start", "status": 200, "headers": []})
        await send({"type": "http.response.body", "body": b"{}"})
        raise RuntimeError("Authorization Bearer synthetic-test-credential-cleanup-invalid C:/private/cleanup.py")

    app = HttpRequestLifecycleMiddleware(
        downstream,
        application_version=APPLICATION_VERSION,

    )

    with pytest.raises(RequestExecutionFailure, match="request_execution_failed"):
        _run_asgi(
            app,
            headers=[(b"x-trace-id", b"trace_post_response_failure")],
            request_messages=[{"type": "http.request", "body": b"", "more_body": False}],
            method="GET",
            path=_BOOTSTRAP,
        )

    events = _structured_log_lines(stream)
    assert len(events) == 2
    completed = events[1]
    assert completed["status"] == "failed"
    assert completed["http_status"] == 200
    assert completed["failure_stage"] == "unhandled_exception"
    assert completed["response_body_complete"] is True
    assert completed["exception_type"] == "RuntimeError"
    assert "C:/private/cleanup.py" not in stream.getvalue()


def test_response_send_failure_does_not_count_unsent_final_block() -> None:
    """最终响应块发送失败时只能统计已确认块，并把完整性与终态标为失败。"""

    stream = io.StringIO()
    configure_logging("info", stream=stream)
    first_chunk = b"event: message\ndata: {}\n\n"
    sensitive_failure = "Authorization Bearer synthetic-test-credential-socket-invalid C:/private/socket.py"

    async def downstream(scope: Scope, receive: Receive, send: Send) -> None:
        """发送一个成功块后触发测试发送边界失败。

        参数:
            scope（Scope）表示测试请求上下文，函数写入已确认的事件路由元数据。
            receive（Receive）表示本场景不消费的请求流。
            send（Send）表示会在最终响应块上失败的测试发送回调。
        """

        _ = receive

        await send(
            {
                "type": "http.response.start",
                "status": 200,
                "headers": [(b"content-type", b"text/event-stream")],
            }
        )
        await send(
            {
                "type": "http.response.body",
                "body": first_chunk,
                "more_body": True,
            }
        )
        await send({"type": "http.response.body", "body": b"unsent-final"})

    app = HttpRequestLifecycleMiddleware(
        downstream,
        application_version=APPLICATION_VERSION,

    )

    async def execute() -> None:
        """驱动一次在最终发送处失败的纯 ASGI 调用。

        返回:
            None: 发送回调会在最终块抛出异常，因此本函数不会正常返回。
        """

        delivered_request = False

        async def receive() -> Message:
            """首次交付完整空请求体，后续表示客户端断开。

            返回:
                Message: 首次为完整 ``http.request``，之后为 ``http.disconnect``。
            """

            nonlocal delivered_request
            if not delivered_request:
                delivered_request = True
                return {"type": "http.request", "body": b"", "more_body": False}
            return {"type": "http.disconnect"}

        async def send(message: Message) -> None:
            """确认响应头和首块，但拒绝最终响应块。

            参数:
                message（Message）表示生命周期层准备交付的响应事件。

            异常:
                OSError: 最终 ``http.response.body`` 到达时模拟传输失败。
            """

            if message["type"] == "http.response.body" and not message.get("more_body", False):
                raise OSError(sensitive_failure)

        await app(
            _http_scope(
                [(b"x-trace-id", b"trace_response_send_failure")],
                method="GET",
                path="/business-workbench-api/v1/tasks/task_test/rounds/1/stream",
            ),
            receive,
            send,
        )

    with pytest.raises(RequestExecutionFailure, match="request_execution_failed"):
        asyncio.run(execute())

    events = _structured_log_lines(stream)
    assert len(events) == 2
    completed = events[1]
    assert completed["status"] == "failed"
    assert completed["http_status"] == 200
    assert completed["failure_stage"] == "response_stream"
    assert completed["response_bytes"] == len(first_chunk)
    assert completed["response_body_complete"] is False
    assert completed["exception_type"] == "OSError"
    assert sensitive_failure not in stream.getvalue()


def test_client_disconnect_records_warning_terminal_without_fake_response() -> None:
    """请求侧断开必须记录 disconnected，且不能伪造响应状态或完整请求体。"""

    stream = io.StringIO()
    configure_logging("info", stream=stream)

    async def downstream(scope: Scope, receive: Receive, send: Send) -> None:
        _ = send

        assert (await receive())["type"] == "http.disconnect"

    app = HttpRequestLifecycleMiddleware(
        downstream,
        application_version=APPLICATION_VERSION,

    )
    messages = _run_asgi(
        app,
        headers=[(b"x-trace-id", b"trace_client_disconnect")],
        request_messages=[{"type": "http.disconnect"}],
        method="GET",
        path=_BOOTSTRAP,
    )

    assert messages == []
    events = _structured_log_lines(stream)
    assert len(events) == 2
    completed = events[1]
    assert completed["status"] == "disconnected"
    assert completed["level"] == "warning"
    assert completed["failure_stage"] == "response_stream"
    assert completed["failure_reason"] == "client_disconnected"
    assert completed["request_bytes"] == 0
    assert completed["request_body_complete"] is False
    assert completed["response_bytes"] == 0
    assert completed["response_body_complete"] is False
    assert "http_status" not in completed


def test_application_exception_after_disconnect_is_not_hidden_as_client_disconnect() -> None:
    """先观察到断连后发生的非断连异常仍是应用失败，并保留安全的类型与代码位置。"""

    stream = io.StringIO()
    configure_logging("info", stream=stream)
    sensitive_failure = "Bearer synthetic-test-credential-disconnect-invalid"

    async def downstream(scope: Scope, receive: Receive, send: Send) -> None:
        """模拟业务在收到断连后又触发独立内部故障。"""

        del send

        assert (await receive())["type"] == "http.disconnect"
        raise RuntimeError(sensitive_failure)

    app = HttpRequestLifecycleMiddleware(
        downstream,
        application_version=APPLICATION_VERSION,

    )
    with pytest.raises(RequestExecutionFailure, match="request_execution_failed"):
        _run_asgi(
            app,
            headers=[(b"x-trace-id", b"trace_exception_after_disconnect")],
            request_messages=[{"type": "http.disconnect"}],
            method="GET",
            path=_BOOTSTRAP,
        )

    completed = _structured_log_lines(stream)[1]
    assert completed["status"] == "failed"
    assert completed["failure_stage"] == "unhandled_exception"
    assert completed["exception_type"] == "RuntimeError"
    assert sensitive_failure not in stream.getvalue()


def test_disconnect_observed_after_complete_response_does_not_override_success() -> None:
    """最终响应完成后的连接关闭不是提前断连，不能把既成成功终态改写为 warning。"""

    stream = io.StringIO()
    configure_logging("info", stream=stream)

    async def downstream(scope: Scope, receive: Receive, send: Send) -> None:
        """先完整发送登记操作响应，再观察连接关闭事件。"""

        await send(
            {
                "type": "http.response.start",
                "status": 200,
                "headers": [(b"content-type", b"application/json")],
            }
        )
        await send({"type": "http.response.body", "body": b"{}"})
        assert (await receive())["type"] == "http.disconnect"

    app = HttpRequestLifecycleMiddleware(
        downstream,
        application_version=APPLICATION_VERSION,

    )
    _run_asgi(
        app,
        headers=[(b"x-trace-id", b"trace_disconnect_after_complete")],
        request_messages=[{"type": "http.disconnect"}],
        method="GET",
        path=_BOOTSTRAP,
    )

    events = _structured_log_lines(stream)
    assert len(events) == 2
    completed = events[1]
    assert completed["status"] == "success"
    assert completed["level"] == "info"
    assert completed["response_body_complete"] is True
    assert "failure_stage" not in completed


def test_early_disconnect_remains_terminal_when_downstream_finishes_sending() -> None:
    """先观察到断连后即使下游完成发送，终态也不得因完整性字段组合而被丢弃。"""

    stream = io.StringIO()
    configure_logging("info", stream=stream)

    async def downstream(scope: Scope, receive: Receive, send: Send) -> None:

        assert (await receive())["type"] == "http.disconnect"
        await send(
            {
                "type": "http.response.start",
                "status": 200,
                "headers": [(b"content-type", b"application/json")],
            }
        )
        await send({"type": "http.response.body", "body": b"{}"})

    app = HttpRequestLifecycleMiddleware(
        downstream,
        application_version=APPLICATION_VERSION,

    )
    _run_asgi(
        app,
        headers=[(b"x-trace-id", b"trace_disconnect_then_send")],
        request_messages=[{"type": "http.disconnect"}],
        method="GET",
        path=_BOOTSTRAP,
    )

    events = _structured_log_lines(stream)
    assert len(events) == 2
    completed = events[1]
    assert completed["status"] == "disconnected"
    assert completed["failure_stage"] == "response_stream"
    assert completed["response_body_complete"] is True


@pytest.mark.parametrize("invalid_status", [True, 99, 600])
def test_invalid_asgi_response_status_keeps_failed_terminal(invalid_status: object) -> None:
    """畸形响应状态不得进入日志字段，也不得导致唯一终态被校验器静默丢弃。"""

    stream = io.StringIO()
    configure_logging("info", stream=stream)

    async def downstream(scope: Scope, receive: Receive, send: Send) -> None:
        del receive

        await send(
            {
                "type": "http.response.start",
                "status": invalid_status,
                "headers": [(b"content-type", b"application/json")],
            }
        )
        await send({"type": "http.response.body", "body": b"{}"})

    app = HttpRequestLifecycleMiddleware(
        downstream,
        application_version=APPLICATION_VERSION,

    )
    _run_asgi(
        app,
        headers=[(b"x-trace-id", b"trace_invalid_response_status")],
        request_messages=[{"type": "http.request", "body": b"", "more_body": False}],
        method="GET",
        path=_BOOTSTRAP,
    )

    events = _structured_log_lines(stream)
    assert len(events) == 2
    completed = events[1]
    assert completed["status"] == "failed"
    assert completed["failure_stage"] == "protocol_contract"
    assert completed["failure_reason"] == "invalid_response_status"
    assert "http_status" not in completed


def test_failure_only_stage_cannot_be_downgraded_by_valid_4xx_envelope() -> None:
    """未处理异常阶段即使误配合法 4xx 响应体，也必须保持 ERROR 失败语义。"""

    stream = io.StringIO()
    configure_logging("info", stream=stream)

    async def downstream(scope: Scope, receive: Receive, send: Send) -> None:
        del receive

        set_http_failure(scope, HttpFailureStage.UNHANDLED_EXCEPTION)

        await send(
            {
                "type": "http.response.start",
                "status": 400,
                "headers": [(b"content-type", b"application/json")],
            }
        )
        await send({"type": "http.response.body", "body": b"{}"})

    app = HttpRequestLifecycleMiddleware(
        downstream,
        application_version=APPLICATION_VERSION,

    )
    _run_asgi(
        app,
        headers=[(b"x-trace-id", b"trace_failure_stage_4xx")],
        request_messages=[{"type": "http.request", "body": b"", "more_body": False}],
        method="GET",
        path=_BOOTSTRAP,
    )

    completed = _structured_log_lines(stream)[1]
    assert completed["status"] == "failed"
    assert completed["level"] == "error"
    assert completed["http_status"] == 400
    assert completed["failure_stage"] == "unhandled_exception"


def test_request_lifecycle_logging_failure_is_fail_open(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """日志 logger 自身失败不得改变已完成的 HTTP 响应。"""

    failure_calls = 0

    def fail_log(*_args: object, **_kwargs: object) -> None:
        nonlocal failure_calls
        failure_calls += 1
        raise OSError("synthetic logging failure")

    logger = diagnostic_observability._LOGGER
    monkeypatch.setattr(logger, "isEnabledFor", lambda _level: True)
    monkeypatch.setattr(logger, "hasHandlers", lambda: True)
    monkeypatch.setattr(logger, "log", fail_log)

    async def downstream(scope: Scope, receive: Receive, send: Send) -> None:
        _ = receive

        await send({"type": "http.response.start", "status": 200, "headers": []})
        await send({"type": "http.response.body", "body": b""})

    app = HttpRequestLifecycleMiddleware(
        downstream,
        application_version=APPLICATION_VERSION,

    )
    messages = _run_asgi(
        app,
        headers=[(b"x-trace-id", b"trace_lifecycle_fail_open")],
        request_messages=[{"type": "http.request", "body": b"", "more_body": False}],
        method="GET",
        path=_BOOTSTRAP,
    )

    assert _response_status(messages) == 200
    assert failure_calls == 2


def test_importing_main_does_not_require_runtime_secret_or_create_storage(tmp_path: Path) -> None:
    """导入 app.main 不得读取 PostgreSQL/认证 Secret 或创建运行资源，资源只能由显式工厂打开。

    参数:
        tmp_path（Path）表示 pytest 临时目录，用于观察是否出现未授权配置文件副作用。
    """

    profile_path = tmp_path / "must-not-be-created.json"
    environ = {
        name: value for name, value in os.environ.items()
        if not name.startswith("LYRAFLOCK_AI_")
    }
    environ["LYRAFLOCK_AI_CONVERSATION_POSTGRES_SECRET_FILE"] = str(profile_path)

    completed = subprocess.run(
        [sys.executable, "-c", "import app.main"],
        cwd=_ROOT,
        env=environ,
        check=False,
        capture_output=True,
        text=True,
        timeout=15,
    )

    assert completed.returncode == 0, completed.stderr
    assert profile_path.exists() is False


@pytest.fixture(scope="module")
def official_app() -> FastAPI:
    """复用实际装配的路由、鉴权、头部生成和异常映射，无需真实用户或外部服务。"""
    return create_schema_application()


@pytest.mark.parametrize("authority", ("absent", "bearer", "identity", "forwarded"))
def test_browser_identity_can_only_come_from_current_session(official_app: FastAPI, authority: str) -> None:
    """伪造用户、转发头或自带身份都不能代替本站会话。"""
    supplied = {
        "absent": {}, "bearer": {"Authorization": "Bearer " + os.urandom(18).hex()},
        "identity": {"X-Principal": "administrator", "X-User-Id": "admin", "X-Role": "platform_admin"},
        "forwarded": {"X-Forwarded-For": "127.0.0.1", "X-Real-IP": "127.0.0.1"},
    }[authority]
    response = _http_request(official_app, "GET", _BOOTSTRAP, headers={
        "Host": "workbench.example.internal", "X-Trace-Id": "untrusted", **supplied,
    })
    assert response.status_code == 401
    assert response.json() == {"reason": "login_required", "next_action": "sign_in"}
    assert response.headers["cache-control"] == "no-store"
    assert response.headers["x-trace-id"].startswith("trc_") and len(response.headers["x-trace-id"]) == 36
    assert "set-cookie" not in response.headers and "www-authenticate" not in response.headers
    assert "fabricated" not in response.text and "untrusted" not in response.text


@pytest.mark.parametrize("method,header", [
    ("GET", {"Host": "other.test"}), ("GET", {"Origin": "https://other.test"}),
    ("POST", {}), ("POST", {"Origin": "null"}), ("POST", {"Origin": "http://workbench.example.internal"}),
])
def test_origin_or_authority_mismatch_precedes_session_access(
    official_app: FastAPI, method: str, header: dict[str, str],
) -> None:
    """无效的来源或 Host 在读取会话前拒绝，不能被转发头覆盖。"""
    response = _http_request(official_app, method, _BOOTSTRAP, headers={
        "Host": "workbench.example.internal", "X-Forwarded-Host": "workbench.example.internal", **header,
    })
    assert response.status_code == 403 and response.json()["reason"] == "origin_rejected"
    assert response.headers["content-security-policy"].endswith("frame-ancestors 'none'; base-uri 'none'")
    assert response.headers["x-frame-options"] == "DENY"
    assert response.headers["x-content-type-options"] == "nosniff"


@pytest.mark.parametrize("headers, chunks, status", [
    ([(b"content-length", b"2"), (b"content-length", b"2")], [b"{}"], 400),
    ([(b"content-length", b"2"), (b"transfer-encoding", b"chunked")], [b"{}"], 400),
    ([(b"content-length", b"-1")], [b"{}"], 400),
    ([(b"content-length", b"1.1")], [b"{}"], 400),
    ([(b"content-length", b"4" * 21)], [b"{}"], 400),
    ([(b"content-length", b"3")], [b"{", b"}"], 400),
    ([(b"content-length", b"1")], [b"{", b"}"], 400),
    ([(b"transfer-encoding", b"identity")], [b"{}"], 400),
    ([(b"transfer-encoding", b"gzip, chunked")], [b"{}"], 400),
    ([(b"transfer-encoding", b"chunked")] * 2, [b"{}"], 400),
    ([(b"content-encoding", b"identity")] * 2, [b"{}"], 415),
    ([(b"content-encoding", b"gzip")], [b"{}"], 415),
    ([(b"content-type", b"application/json")], [b"{}"], 400),
    ([(b"content-length", b"99999999")], [], 413),
    ([(b"transfer-encoding", b"chunked")], [b"{", b" " * HTTP_REQUEST_BODY_MAX_BYTES, b"}"], 413),
    ([], [b" " * HTTP_REQUEST_BODY_MAX_BYTES, b"{}"], 413),
    ([], [b" " * (HTTP_REQUEST_BODY_MAX_BYTES - 2), b"{}"], 200),
    ([], [b'{"x":1,"x":2}'], 400),
    ([], [b'{"x":1e999}'], 400),
    ([], [b'{"x":NaN}'], 400),
    ([], [b'{"x":"\\xff"}'], 400),
    ([(b"transfer-encoding", b"chunked")], [b"{", b"}"], 200),
    ([(b"content-length", b"2"), (b"content-encoding", b"identity")], [b"{}"], 200),
])
def test_structured_request_framing_is_checked_before_use(
    headers: list[tuple[bytes, bytes]], chunks: list[bytes], status: int,
) -> None:
    """拒绝多义帧、伪造长度、压缩及非法 JSON，按实际接收字节限制分块正文。"""
    app = FastAPI()
    app.router.route_class = BoundedJsonRoute
    writes: list[dict[str, object]] = []

    @app.post("/unit")
    async def receive(data: dict[str, object]) -> dict[str, object]:
        writes.append(data)
        return data

    messages = _run_asgi(app, path="/unit", headers=[(b"content-type", b"application/json"), *headers],
                         request_messages=[{"type": "http.request", "body": body, "more_body": i < len(chunks) - 1}
                                           for i, body in enumerate(chunks)])
    assert _response_status(messages) == status
    assert writes == ([{}] if status == 200 else [])


@pytest.mark.parametrize("headers", [[(b"content-length", b"1")], [(b"transfer-encoding", b"chunked")]])
def test_bodyless_operations_reject_framed_payloads(headers: list[tuple[bytes, bytes]]) -> None:
    """没有请求体声明的操作不得忽略调用方附带的正文。"""
    app = FastAPI()
    app.router.route_class = BoundedJsonRoute

    @app.post("/unit")
    async def mutate() -> None:
        pytest.fail("非法正文不得执行操作")

    messages = _run_asgi(app, path="/unit", headers=headers,
                         request_messages=[{"type": "http.request", "body": b"x", "more_body": False}])
    assert _response_status(messages) == 400
