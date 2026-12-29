"""工作台有界正文 SSE 传输，由调用方注入身份及错误映射。"""

import asyncio
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import suppress
from time import monotonic

from fastapi.responses import StreamingResponse
from starlette.types import Message, Send

from agent_contracts.observability.diagnostics import DiagnosticEvent, DiagnosticEventName
from app.application.tasks.answer_stream import AnswerStreamHead, AnswerStreamPage
from app.application.tasks.errors import TaskStreamCursorExpired
from app.observability.diagnostics import emit_diagnostic
from app.observability.events import try_monotonic_start_ns
from app.schemas.task_stream import TaskAnswerStreamError

_WINDOW_SECONDS = 45.0
_HEARTBEAT_SECONDS = 10.0
_SEND_SECONDS = 5.0


class TaskAnswerStreamingResponse(StreamingResponse):
    """限制连接和单次发送时长；慢读者不会阻塞模型或累积正文队列。"""

    def __init__(self, content: AsyncIterator[str], *, trace_id: str, task_ref: str, round_number: int) -> None:
        super().__init__(content, media_type="text/event-stream", headers={
            "Cache-Control": "no-store", "X-Accel-Buffering": "no", "X-Trace-Id": trace_id,
        })
        self.trace_id, self.task_ref, self.round_number = trace_id, task_ref, round_number
        self.frame_kind: str | None = None

    async def stream_response(self, send: Send) -> None:
        """计数仅含成功发送的 SSE 帧和字节；等待量包含首部、结束帧及失败发送。

        ASGI send 完成不证明浏览器收到或绘制；缺失的单调区间不补零。
        """
        def now() -> int | None:
            try:
                return try_monotonic_start_ns()
            except BaseException:
                return None

        started = now()
        response_started = False
        send_timed_out = stream_error = False
        frame_count = delta_count = heartbeat_count = byte_count = 0
        first_delta: int | None = None
        send_ns: int | None = 0
        end_reason: str | None = None

        async def bounded_send(message: Message) -> None:
            nonlocal response_started, send_timed_out, stream_error, send_ns, first_delta
            nonlocal frame_count, delta_count, heartbeat_count, byte_count
            sending = now()
            timeout = asyncio.timeout(_SEND_SECONDS)
            try:
                async with timeout:
                    await send(message)
            finally:
                sent = now()
                send_timed_out |= timeout.expired()
                if sending is None or sent is None or sent < sending:
                    send_ns = None
                elif send_ns is not None:
                    send_ns += sent - sending
            if message["type"] == "http.response.start":
                response_started = True
            elif body := message.get("body", b""):
                frame_count += 1
                byte_count += len(body)
                if self.frame_kind == "answer.delta":
                    delta_count += 1
                    if delta_count == 1:
                        first_delta = sent
                heartbeat_count += self.frame_kind == "heartbeat"
                stream_error |= self.frame_kind == "stream.error"

        try:
            try:
                window = asyncio.timeout(_WINDOW_SECONDS)
                try:
                    async with window:
                        await super().stream_response(bounded_send)
                except TimeoutError:
                    end_reason = ("window_expired" if window.expired() else
                                  "send_timeout" if send_timed_out else "transport_error")
                    if not response_started:
                        raise
                    with suppress(OSError):
                        await bounded_send({"type": "http.response.body", "body": b"", "more_body": False})
                else:
                    end_reason = "stream_error" if stream_error else "terminal"
            finally:
                if isinstance(self.body_iterator, AsyncIterator):
                    close = getattr(self.body_iterator, "aclose", None)
                    if close is not None:
                        await close()
        except asyncio.CancelledError:
            end_reason = "cancelled"
            raise
        except TimeoutError:
            if end_reason not in {"window_expired", "send_timeout"}:
                end_reason = "transport_error"
            raise
        except OSError:
            end_reason = "transport_error"
            raise
        except BaseException:
            end_reason = "stream_error"
            raise
        finally:
            with suppress(BaseException):
                context: dict[str, object] = {
                    "component": "task.answer.transport", "phase": "transport_summary",
                    "agent_task_ref": self.task_ref, "round_number": self.round_number,
                    "end_reason": end_reason, "sse_frame_count": frame_count,
                    "sse_delta_frame_count": delta_count, "sse_heartbeat_count": heartbeat_count,
                    "sse_byte_count": byte_count,
                }
                finished = now()
                for name, end in (("duration_ms", finished), ("first_delta_send_ms", first_delta)):
                    if started is not None and end is not None and end >= started:
                        context[name] = (end - started) // 1_000_000
                if send_ns is not None:
                    context["send_wait_ms"] = send_ns // 1_000_000
                emit_diagnostic(DiagnosticEvent(
                    event_name=DiagnosticEventName.TASK_ANSWER_STREAM, trace_id=self.trace_id,
                    operation_id="task.answer.stream",
                    status=("completed" if response_started and end_reason in {"terminal", "window_expired"}
                            else "cancelled" if end_reason == "cancelled" else "failed"),
                    context=context,
                ))


async def answer_stream_response(
    cursor: str | None,
    read: Callable[[str | None], Awaitable[AnswerStreamPage]],
    probe: Callable[[str | None], Awaitable[AnswerStreamHead]],
    *, trace_id: str, task_ref: str, round_number: int,
    error_event: Callable[[Exception], TaskAnswerStreamError],
) -> StreamingResponse:
    """正文逐帧重核权，空流只探测流头并在心跳时重核；后续异常由入口映射。"""
    await read(cursor)

    async def frames() -> AsyncIterator[str]:
        nonlocal cursor
        heartbeat = monotonic()

        async def current_page() -> AnswerStreamPage:
            """活动连接遇到草稿回收时重新核权；外部初始游标仍由首读严格校验。"""
            nonlocal cursor
            try:
                return await read(cursor)
            except TaskStreamCursorExpired:
                cursor = None
                return await read(None)

        try:
            # 响应头发送也可能等待；首个正文事件不能复用发送前的授权结果。
            page = await current_page()
            while True:
                if page.events:
                    # 每次只发送首帧；恢复迭代后重新核权读取下一帧。
                    event = page.events[0]
                    cursor = event.event_id
                    response.frame_kind = event.event_type
                    yield f"id: {cursor}\nevent: {event.event_type}\ndata: {event.model_dump_json()}\n\n"
                if page.terminal and len(page.events) <= 1:
                    return
                if not page.events:
                    await asyncio.sleep(0.1)
                    try:
                        head = await probe(cursor)
                    except TaskStreamCursorExpired:
                        cursor = None
                        page = await read(None)
                        continue
                    if not head.has_events and not head.terminal and monotonic() - heartbeat < _HEARTBEAT_SECONDS:
                        continue
                page = await current_page()
                if not page.events and monotonic() - heartbeat >= _HEARTBEAT_SECONDS:
                    response.frame_kind = "heartbeat"
                    yield ": heartbeat\n\n"
                    heartbeat = monotonic()
        except Exception as exc:
            error = error_event(exc)
            response.frame_kind = "stream.error"
            yield f"event: stream.error\ndata: {error.model_dump_json()}\n\n"

    response = TaskAnswerStreamingResponse(frames(), trace_id=trace_id, task_ref=task_ref, round_number=round_number)
    return response
