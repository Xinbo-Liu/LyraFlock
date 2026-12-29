"""在工作台请求最外层记录可审计的追踪、响应与断连状态。"""

from typing import Any

from fastapi import FastAPI
from starlette.requests import ClientDisconnect
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from agent_contracts.observability.diagnostics import ExceptionDiagnostic
from agent_contracts.observability.http import (
    HttpDirection,
    HttpEventStatus,
    HttpFailureStage,
    HttpObservedMethod,
    HttpResponseMedia,
    HttpSurfaceClass,
    expected_http_response_media,
    is_server_rejection_stage,
    normalize_observed_http_method,
)
from agent_contracts.observability.trace_context import inbound_parent, traceparent
from app.http.request_state import (
    bind_request_trace_id,
    http_failure,
    set_http_failure,
)
from app.observability.access import (
    HttpAccessEvent,
    emit_http_access_event,
)
from app.observability.events import (
    try_monotonic_duration_ms,
    try_monotonic_start_ns,
    try_new_span_id,
)
from app.observability.health import (
    ObservabilityEmitResult,
    record_observability_result,
)
from app.observability.tracing import (
    bind_current_http_span_id,
    create_trace_id,
    reset_current_http_span_id,
)


class RequestExecutionFailure(RuntimeError):
    """交给外层 ASGI 服务器的固定故障；原类型及位置已由 HTTP 终态记录。"""


class HttpRequestLifecycleMiddleware:
    """统一建立 Trace/Span、统计字节并尝试记录入站请求的开始与唯一终态。"""

    def __init__(
        self,
        app: ASGIApp,
        *,
        application_version: str,
        surface_class: HttpSurfaceClass = HttpSurfaceClass.WORKBENCH,
    ) -> None:
        """保存下游应用、发布版本和 HTTP 入口类别。

        参数:
            app（ASGIApp）表示接收已建立 Trace/Span 状态的下游应用。
            application_version（str）表示生命周期事件使用的当前应用版本。
            surface_class 表示记录访问事件的入口类别，默认为工作台。
        """

        self._app = app
        self._application_version = application_version
        self._surface = surface_class

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        """只包装一次 ASGI 收发回调，并在业务结果之外 fail-open 地记录生命周期。

        参数:
            scope（Scope）表示当前 ASGI 连接；HTTP 状态中会写入 Trace、Span 和失败分类。
            receive（Receive）表示读取原始请求或断连事件的回调。
            send（Send）表示发送响应事件的回调；响应头会覆盖为格式已验证的 Trace。

        副作用:
            分别尝试写入一个开始事件和至多一个终态事件；Span、时钟、校验、formatter 或输出故障
            可能使任一事件缺失，但不改变下游调用结果。
        """

        if scope["type"] != "http":
            await self._app(scope, receive, send)
            return

        trace_id = create_trace_id()
        bind_request_trace_id(scope, trace_id)
        remote_parent = inbound_parent(raw_header_values(scope, b"traceparent"), trace_id)
        span_id = try_new_span_id()
        try:
            parent_token = bind_current_http_span_id(span_id, trace_id=trace_id)
        except Exception:
            record_observability_result(ObservabilityEmitResult.CONTEXT_FAILURE)
            parent_token = None
        started_at_ns = try_monotonic_start_ns()
        request_bytes = 0
        request_body_complete = False
        response_bytes = 0
        response_body_complete = False
        response_status: int | None = None
        response_media: str | None = None
        response_started = False
        client_disconnected = False
        response_send_failed = False
        response_protocol_invalid = False
        caught_exception: BaseException | None = None

        if span_id is not None:
            try:
                emit_http_access_event(
                    _server_access_event(
                        application_version=self._application_version,
                        trace_id=trace_id,
                        span_id=span_id, parent_span_id=remote_parent,
                        scope=scope,
                        surface_class=self._surface,
                        status=HttpEventStatus.STARTED,
                    )
                )
            except Exception:
                record_observability_result(ObservabilityEmitResult.INVALID_EVENT)

        async def receive_observed() -> Message:
            """透传请求事件并只累计字节与完成标志。

            返回:
                Message: 上游 ``receive`` 交付的原始 ASGI 请求或断连事件。
            """

            nonlocal request_bytes, request_body_complete, client_disconnected
            message = await receive()
            if message["type"] == "http.disconnect":
                # StreamingResponse 会并发监听断连与发送最后一块。只有断连先于最终响应完成才是
                # ``disconnected``；正常响应完成后的连接关闭不能反向覆盖已经成立的终态。
                if not response_body_complete:
                    client_disconnected = True
            elif message["type"] == "http.request":
                body = message.get("body", b"")
                if isinstance(body, bytes):
                    request_bytes += len(body)
                if not message.get("more_body", False):
                    request_body_complete = True
            return message

        async def send_observed(message: Message) -> None:
            """覆盖为生命周期选择且格式已验证的响应 Trace，并统计最终状态、媒体和响应字节。

            参数:
                message（Message）表示下游准备发送的响应起始或响应体事件。

            副作用:
                响应起始事件覆盖 ``X-Trace-Id``，错误响应同时固定为禁止缓存。
            """

            nonlocal response_bytes, response_body_complete, response_media
            nonlocal response_protocol_invalid, response_send_failed, response_started, response_status
            if message["type"] == "http.response.start":
                headers = list(message.get("headers", ()))
                _replace_header(headers, b"x-trace-id", trace_id.encode("ascii"))
                if span_id:
                    _replace_header(headers, b"traceparent", traceparent(trace_id, span_id).encode("ascii"))
                status = message.get("status")
                status_code: int | None = status if type(status) is int else None
                valid_status = status_code is not None and 100 <= status_code <= 599
                duplicate_start = response_started
                if not valid_status:
                    response_protocol_invalid = True
                    set_http_failure(
                        scope,
                        HttpFailureStage.PROTOCOL_CONTRACT,
                        failure_reason="invalid_response_status",
                        overwrite=True,
                    )
                elif duplicate_start:
                    response_protocol_invalid = True
                    set_http_failure(
                        scope,
                        HttpFailureStage.PROTOCOL_CONTRACT,
                        failure_reason="invalid_response_sequence",
                        overwrite=True,
                    )
                if valid_status and status_code is not None and status_code >= 400:
                    _replace_header(headers, b"cache-control", b"no-store")
                media = _response_media(headers)
                message = {**message, "headers": headers}
                try:
                    await send(message)
                except BaseException:
                    response_send_failed = True
                    raise
                response_started = True
                if valid_status and status_code is not None and not duplicate_start:
                    response_status = status_code
                    response_media = media
                return
            elif message["type"] == "http.response.body":
                if not response_started or response_body_complete:
                    response_protocol_invalid = True
                    set_http_failure(
                        scope,
                        HttpFailureStage.PROTOCOL_CONTRACT,
                        failure_reason="invalid_response_sequence",
                        overwrite=True,
                    )
                body = message.get("body", b"")
                observed_bytes = len(body) if isinstance(body, bytes) else 0
                completes_body = not message.get("more_body", False)
                try:
                    await send(message)
                except BaseException:
                    response_send_failed = True
                    raise
                response_bytes += observed_bytes
                if completes_body:
                    response_body_complete = True
                return
            try:
                await send(message)
            except BaseException:
                response_send_failed = True
                raise

        try:
            await self._app(scope, receive_observed, send_observed)
        except BaseException as exc:
            caught_exception = exc
            if isinstance(exc, ClientDisconnect) and not response_body_complete:
                client_disconnected = True
                set_http_failure(
                    scope,
                    HttpFailureStage.RESPONSE_STREAM,
                    failure_reason="client_disconnected",
                    overwrite=True,
                )
            else:
                stored_failure = http_failure(scope)
                stored_stage = None if stored_failure is None else stored_failure.stage
                if response_send_failed and not response_protocol_invalid:
                    stage = HttpFailureStage.RESPONSE_STREAM
                else:
                    # 响应是否已经起始或结束只是异常发生时的传输状态，不能把下游应用异常改写成
                    # ``response_stream``。只有 ``send`` 本身失败才说明根因位于响应链路；框架错误
                    # 处理器已经登记的阶段也必须优先保留。
                    stage = stored_stage or HttpFailureStage.UNHANDLED_EXCEPTION
                set_http_failure(
                    scope,
                    stage,
                    exception=exc,
                    overwrite=stored_stage is None or stage is HttpFailureStage.RESPONSE_STREAM,
                )
            if isinstance(exc, Exception) and not isinstance(exc, ClientDisconnect):
                # HTTP 已记录原类型和位置；外层服务器也不能重新格式化异常正文及其原因链。
                raise RequestExecutionFailure("request_execution_failed") from None
            raise
        finally:
            try:
                if span_id is not None:
                    status, failure_stage, failure_reason = _server_terminal_status(
                        scope=scope,
                        response_status=response_status,
                        response_body_complete=response_body_complete,
                        client_disconnected=client_disconnected,
                        caught_exception=caught_exception,
                    )
                    stored_failure = http_failure(scope)
                    evidence = (
                        stored_failure.exception
                        if status is HttpEventStatus.FAILED and stored_failure is not None
                        else None
                    )
                    emit_http_access_event(
                        _server_access_event(
                            application_version=self._application_version,
                            trace_id=trace_id,
                            span_id=span_id, parent_span_id=remote_parent,
                            scope=scope,
                            surface_class=self._surface,
                            status=status,
                            duration_ms=try_monotonic_duration_ms(started_at_ns),
                            http_status=response_status,
                            failure_stage=failure_stage,
                            failure_reason=failure_reason,
                            request_bytes=request_bytes,
                            request_body_complete=request_body_complete,
                            response_bytes=response_bytes,
                            response_body_complete=response_body_complete,
                            response_media=response_media,
                            exception=evidence,
                        )
                    )
            except Exception:
                record_observability_result(ObservabilityEmitResult.INVALID_EVENT)
            finally:
                if parent_token is not None:
                    try:
                        reset_current_http_span_id(parent_token)
                    except Exception:
                        record_observability_result(ObservabilityEmitResult.CONTEXT_FAILURE)


class HttpLifecycleFastAPI(FastAPI):
    """把请求生命周期包在 FastAPI 内建错误边界之外的应用根。"""

    def __init__(
        self,
        *,
        lifecycle_application_version: str,
        surface_class: HttpSurfaceClass = HttpSurfaceClass.WORKBENCH,
        **kwargs: Any,
    ) -> None:
        """保存生命周期契约并按普通 FastAPI 参数构造应用。

        参数:
            lifecycle_application_version（str）表示写入生命周期事件的应用版本。
            surface_class 表示具备独立路由合同的应用入口。
            kwargs（Any）表示原样传递给 ``FastAPI`` 的其余应用构造参数。
        """

        self._lifecycle_application_version = lifecycle_application_version
        self._lifecycle_surface = surface_class
        super().__init__(**kwargs)

    def build_middleware_stack(self) -> ASGIApp:
        """在 Starlette 的 ``ServerErrorMiddleware`` 外只包装一次生命周期层。

        返回:
            ASGIApp: 能观察框架最终错误响应、且生命周期层只出现一次的完整 ASGI 应用。
        """

        return HttpRequestLifecycleMiddleware(
            super().build_middleware_stack(),
            application_version=self._lifecycle_application_version,
            surface_class=self._lifecycle_surface,
        )


def _server_access_event(
    *,
    application_version: str,
    trace_id: str,
    span_id: str,
    scope: Scope,
    status: HttpEventStatus,
    surface_class: HttpSurfaceClass = HttpSurfaceClass.WORKBENCH, parent_span_id: str | None = None,
    duration_ms: int | None = None,
    http_status: int | None = None,
    failure_stage: HttpFailureStage | None = None,
    failure_reason: str | None = None,
    request_bytes: int | None = None,
    request_body_complete: bool | None = None,
    response_bytes: int | None = None,
    response_body_complete: bool | None = None,
    response_media: str | None = None,
    exception: ExceptionDiagnostic | None = None,
) -> HttpAccessEvent:
    """从操作目录和有界计数构造入站访问事件。

    参数:
        application_version（str）表示当前应用版本。
        trace_id（str）表示经过格式校验的跨服务关联引用。
        span_id（str）表示本地调用唯一 Span。
        operation（IntegrationOperationSpec | None）表示开始态的方法/路径目录候选，或终态经框架复核、
            以及路由前拒绝允许沿用的目录操作；未知表面时为 ``None``。
        scope（Scope）表示只用于归一化方法和未知表面类别的请求上下文。
        status（HttpEventStatus）表示开始、成功、拒绝、失败或断连结果。
        duration_ms（int | None）表示终态单调耗时；开始事件为 ``None``。
        http_status（int | None）表示实际观察到的响应状态；响应前断连时为 ``None``。
        error_code（str | None）表示已由错误注册表约束的公共错误码。
        failure_stage（HttpFailureStage | None）表示终态失败归因阶段；成功时为 ``None``。
        failure_reason（str | None）表示不含原文的稳定失败原因。
        request_bytes（int | None）表示实际从请求流观察到的字节数。
        request_body_complete（bool | None）表示是否观察到请求体最后一块。
        response_bytes（int | None）表示实际发送的响应体字节数。
        response_body_complete（bool | None）表示是否观察到响应体最后一块。
        response_media（str | None）表示归一化后的响应媒体类别。
        exception（ExceptionDiagnostic | None）表示失败路径可选的限定异常类型与有界代码位置。

    返回:
        HttpAccessEvent: 不含访问原文、路径、Header 或对象标识的类型化事件。
    """

    return HttpAccessEvent(
        application_version=application_version,
        direction=HttpDirection.SERVER,
        trace_id=trace_id,
        span_id=span_id, parent_span_id=parent_span_id,
        http_method=_normalized_http_method(scope),
        status=status,
        surface_class=surface_class,
        duration_ms=duration_ms,
        http_status=http_status,
        failure_stage=failure_stage,
        failure_reason=failure_reason,
        request_bytes=request_bytes,
        request_body_complete=request_body_complete,
        response_bytes=response_bytes,
        response_body_complete=response_body_complete,
        response_media=response_media,
        exception=exception,
    )


def _server_terminal_status(
    *,
    scope: Scope,
    response_status: int | None,
    response_body_complete: bool,
    client_disconnected: bool,
    caught_exception: BaseException | None,
) -> tuple[HttpEventStatus, HttpFailureStage | None, str | None]:
    """根据目录成功闭集、响应完成事实和异常选择终态。

    参数:
        scope（Scope）表示可能带有公共错误码和失败根因的请求状态。
        operation（IntegrationOperationSpec | None）表示框架路由复核后的目录操作。
        response_status（int | None）表示已观察到的响应状态；尚未发送时为 ``None``。
        response_media（str | None）表示响应起始事件中观察到的归一化媒体类型。
        response_header_names（frozenset[bytes]）表示响应起始事件中观察到的大小写无关 Header 名称；
            仅用于核对目录声明，不进入日志。
        response_body_complete（bool）表示响应最后一块是否已经发送完成。
        client_disconnected（bool）表示请求流是否明确观察到客户端断开。
        caught_exception（BaseException | None）表示穿过生命周期边界的未处理异常。

    返回:
        tuple[HttpEventStatus, HttpFailureStage | None, str | None]: 唯一终态、可选失败阶段和稳定原因。
    """

    stored_failure = http_failure(scope)
    stage = None if stored_failure is None else stored_failure.stage
    reason = None if stored_failure is None else stored_failure.reason
    if caught_exception is not None and not isinstance(caught_exception, ClientDisconnect):
        return HttpEventStatus.FAILED, stage or HttpFailureStage.UNHANDLED_EXCEPTION, reason
    if client_disconnected:
        return HttpEventStatus.DISCONNECTED, stage or HttpFailureStage.RESPONSE_STREAM, reason or "client_disconnected"
    if response_status is None or not response_body_complete:
        return HttpEventStatus.FAILED, stage or HttpFailureStage.RESPONSE_STREAM, reason or "response_incomplete"
    if 200 <= response_status < 400 and stored_failure is None:
        return HttpEventStatus.SUCCESS, None, None
    if 400 <= response_status < 500 and (stage is None or is_server_rejection_stage(stage)):
        return HttpEventStatus.REJECTED, stage or _stage_from_http_status(response_status), reason
    return HttpEventStatus.FAILED, stage or HttpFailureStage.APPLICATION, reason


def _stage_from_http_status(status_code: int) -> HttpFailureStage:
    """为尚未显式分类的框架响应提供保守失败阶段。

    参数:
        status_code（int）表示框架或公共 ASGI 出口产生的 HTTP 状态码。

    返回:
        HttpFailureStage: 对应路由、限流、认证、授权或通用协议阶段。
    """

    if status_code in {404, 405}:
        return HttpFailureStage.ROUTING
    if status_code == 429:
        return HttpFailureStage.RATE_LIMIT
    if status_code == 401:
        return HttpFailureStage.AUTHENTICATION
    if status_code == 403:
        return HttpFailureStage.AUTHORIZATION_DECISION
    return HttpFailureStage.PROTOCOL_CONTRACT


def _normalized_http_method(scope: Scope) -> HttpObservedMethod:
    """只输出注册方法闭集，未知方法归一化为 ``OTHER``。

    参数:
        scope（Scope）表示包含请求方法的 ASGI 上下文。

    返回:
        HttpObservedMethod: 操作目录登记的方法之一，其他输入统一返回 ``OTHER``。
    """

    method = scope.get("method")
    return normalize_observed_http_method(method if isinstance(method, str) else "")


def _response_media(headers: list[tuple[bytes, bytes]]) -> str:
    """按单值 Content-Type 查询媒体闭集，忽略参数和大小写。"""
    values = [value for name, value in headers if name.lower() == b"content-type"]
    if not values:
        return HttpResponseMedia.EMPTY
    if len(values) == 1:
        media_type = values[0].split(b";", 1)[0].strip().lower().decode("latin-1")
        return expected_http_response_media(media_type) or HttpResponseMedia.OTHER
    return HttpResponseMedia.OTHER


def raw_header_values(scope: Scope, header_name: bytes) -> list[bytes]:
    """按出现顺序读取指定原始 header 的全部值。

    参数:
        scope（Scope）表示包含 ASGI 原始 headers 的连接上下文。
        header_name（bytes）表示需要匹配的小写 ASCII header 名。

    返回:
        list[bytes]: 所有匹配值，重复 header 不合并。
    """

    return [value for name, value in scope.get("headers", ()) if name.lower() == header_name]


def _replace_header(headers: list[tuple[bytes, bytes]], name: bytes, value: bytes) -> None:
    """原地覆盖响应头，避免下游伪造可信治理字段。

    参数:
        headers（list[tuple[bytes, bytes]]）表示 ASGI 响应头列表。
        name（bytes）表示需要覆盖的小写 ASCII header 名。
        value（bytes）表示可信响应头值。

    副作用:
        删除所有同名头后追加唯一可信值。
    """

    headers[:] = [(header_name, header_value) for header_name, header_value in headers if header_name.lower() != name]
    headers.append((name, value))
