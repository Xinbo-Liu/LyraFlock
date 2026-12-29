"""业务 SSE 的分片、预算、认证及取消关闭测试，不依赖真实网络。"""

import asyncio
from collections.abc import AsyncIterator
from ipaddress import ip_address, ip_network

import httpx2
import pytest

from agent_contracts.observability.diagnostics import DiagnosticEvent
from safe_upstream import (
    AllowedUpstreamEndpoint,
    SafeUpstreamError,
    SafeUpstreamErrorReason,
    SafeUpstreamJsonClient,
    SafeUpstreamPolicy,
    SafeUpstreamSseEvent,
    SafeUpstreamSseResponse,
    SensitiveRequestHeaders,
    UpstreamDiagnosticContext,
    UpstreamSseLimits,
)
from safe_upstream._sse import SseStreamError, read_events

_IP = ".".join(("10", "20", "0", "8"))
_CIDR = ".".join(("10", "20", "0", "0")) + "/16"
_CONTEXT = UpstreamDiagnosticContext(trace_id="trc_sse_unit", operation_id="sse-unit")


def test_utf8_crlf_and_multiline_events_are_incremental() -> None:
    """单字节分片仍按空行交付事件，注释和重连字段不污染 data。"""
    async def scenario() -> None:
        values = []
        async def source() -> AsyncIterator[bytes]:
            encoded = ("\ufeff: ping\r\nid: ignored\r\nevent: update\r\ndata: 中文\r\n"
                       "data: 第二行\r\n\r\ndata: [DONE]\n\n").encode()
            for byte in encoded:
                yield bytes([byte])
        async def receive(event: SafeUpstreamSseEvent) -> None:
            values.append(event)
        count, size = await read_events(source(), maximum=1024, receive=receive)
        assert count == 2 and size > 40
        assert values == [SafeUpstreamSseEvent("中文\n第二行", "update"), SafeUpstreamSseEvent("[DONE]")]
    asyncio.run(scenario())


def test_large_single_chunk_keeps_events_after_empty_lines() -> None:
    """大分片中的空行不产生事件，后续多行 data 和独立 CR 仍按原边界交付。"""
    async def scenario() -> None:
        body = b"\n" * 65536 + b"data: first\r\ndata: second\r\n\r\ndata: last\r\r"
        values = []
        async def source() -> AsyncIterator[bytes]:
            yield body
        async def receive(event: SafeUpstreamSseEvent) -> None:
            values.append(event)
        count, size = await read_events(source(), maximum=len(body), receive=receive)
        assert (count, size) == (2, len(body))
        assert values == [SafeUpstreamSseEvent("first\nsecond"), SafeUpstreamSseEvent("last")]
    asyncio.run(scenario())


def test_long_data_line_spans_small_chunks_and_split_crlf() -> None:
    """长正文在空行的 CR 到达时交付，后续空片和 LF 保持同一事件边界。"""
    async def scenario() -> None:
        content = "长正文" * 8192
        values: list[SafeUpstreamSseEvent] = []
        async def source() -> AsyncIterator[bytes]:
            yield b"data: "
            encoded = content.encode()
            for start in range(0, len(encoded), 7):
                yield encoded[start:start + 7]
            yield b"\r"
            yield b""
            assert not values
            yield b"\n\r"
            assert values == [SafeUpstreamSseEvent(content)]
            yield b""
            yield b"\n"
        async def receive(event: SafeUpstreamSseEvent) -> None:
            values.append(event)
        size = len(content.encode()) + len(b"data: \r\n\r\n")
        assert await read_events(source(), maximum=size, receive=receive) == (1, size)
    asyncio.run(scenario())


@pytest.mark.parametrize("body,maximum,event_maximum,error", [
    pytest.param(b"data: partial\n", 100, None, SseStreamError, id="missing-blank-line"),
    pytest.param(b"data: \xff\n\n", 100, None, SseStreamError, id="invalid-utf8"),
    pytest.param(b": ping\n\n", 100, None, SseStreamError, id="empty-data-stream"),
    pytest.param(b"data: large\n\n", 4, None, OverflowError, id="byte-limit"),
    pytest.param(b"data: a\ndata: b\n\n", 100, 8, OverflowError, id="multiline-event-limit"),
    pytest.param("data: 中文\n\n".encode(), 100, 9, OverflowError, id="event-utf8-byte-limit"),
])
def test_incomplete_invalid_or_oversized_sse_fails(
    body: bytes, maximum: int, event_maximum: int | None, error: type[Exception],
) -> None:
    async def scenario() -> None:
        async def source() -> AsyncIterator[bytes]:
            yield body
        async def receive(event: SafeUpstreamSseEvent) -> None:
            raise AssertionError("不完整事件不能交付")
        with pytest.raises(error):
            await read_events(source(), maximum=maximum, event_maximum=event_maximum, receive=receive)
    asyncio.run(scenario())


@pytest.mark.parametrize("mode", ["success", "cancel", "bad-media", "oversize", "stream-oversize",
                                 "sse-deadline", "ndjson-deadline", "partial-timeout", "zero-timeout",
                                 "invalid-encoding", "ndjson-invalid-json"])
def test_transport_keeps_pinning_headers_budget_and_closes_stream(mode: str, monkeypatch: pytest.MonkeyPatch) -> None:
    """流式响应共用地址与预算；同步消费跨过数据截止、取消和媒体拒绝仍关闭响应。"""
    async def scenario() -> None:
        loop = asyncio.get_running_loop()
        started = loop.time()
        clock = [started]
        if mode.endswith("deadline"):
            monkeypatch.setattr(loop, "time", lambda: clock[0])
        ndjson = mode.startswith("ndjson-")
        ndjson_body = b'{invalid}\n' if mode == "ndjson-invalid-json" else b'{"done":true}\n'
        media = "application/x-ndjson" if ndjson else "text/event-stream"
        class Stream(httpx2.AsyncByteStream):
            closed = False
            async def __aiter__(self) -> AsyncIterator[bytes]:
                if mode == "zero-timeout":
                    raise httpx2.ReadTimeout("synthetic read deadline")
                if ndjson:
                    yield ndjson_body
                else:
                    yield b"data: first\n\n"
                    if mode == "partial-timeout":
                        raise httpx2.ReadTimeout("synthetic read deadline")
                    if mode == "invalid-encoding":
                        yield b"\xff"
                    yield b"data: [DONE]\n\n"
            async def aclose(self) -> None:
                self.closed = True
        stream, events = Stream(), []
        sensitive = SensitiveRequestHeaders({"Authorization": "Bearer synthetic-unit-value"})
        def handler(request: httpx2.Request) -> httpx2.Response:
            assert request.url.host == _IP and request.headers["host"] == "model.invalid"
            assert request.headers["authorization"] == dict(sensitive.items())["Authorization"]
            assert request.method == "POST"
            assert request.headers["accept"] == media
            assert len(request.content) > 256 * 1024
            content_type = "application/json" if mode == "bad-media" else f'{media}; Charset = "UTF8"'
            return httpx2.Response(200, headers={"Content-Type": content_type}, stream=stream)
        async def resolve(host: str, port: int) -> tuple[object, ...]:
            return (ip_address(_IP),)
        async def receive(event: SafeUpstreamSseEvent | dict[str, object]) -> None:
            if mode == "cancel":
                raise asyncio.CancelledError
            if mode.endswith("deadline"):
                clock[0] = started + 9.5
            events.append(event.data if isinstance(event, SafeUpstreamSseEvent) else event)
        diagnostics: list[DiagnosticEvent] = []
        def capture(event: DiagnosticEvent) -> object:
            diagnostics.append(event)
            return True
        client = SafeUpstreamJsonClient(transport=httpx2.MockTransport(handler), resolver=resolve,
                                       diagnostic_emitter=capture)
        policy = SafeUpstreamPolicy(endpoints=(AllowedUpstreamEndpoint(host="model.invalid"),),
            allowed_ip_networks=(ip_network(_CIDR),), allowed_paths=("/v1/chat/completions",))
        limits = UpstreamSseLimits(request_bytes=4 * 1024 * 1024,
                                    success_response_bytes=4 if mode == "oversize" else 1024,
                                    stream_response_bytes=8 if mode == "stream-oversize" else 1024,
                                    total_deadline_seconds=10)
        await client.astart()
        try:
            async def perform() -> None:
                post = client.post_ndjson_objects if ndjson else client.post_sse_events
                result = await post("http://model.invalid/v1/chat/completions",
                    {"data": "x" * (300 * 1024)}, policy=policy, limits=limits,
                    diagnostic_context=_CONTEXT, sensitive_headers=sensitive, receive=receive)
                assert isinstance(result, SafeUpstreamSseResponse)
                assert result.status_code == 200 and result.event_count == 2
            if mode == "cancel":
                with pytest.raises(asyncio.CancelledError):
                    await perform()
            elif mode in {
                "bad-media", "oversize", "stream-oversize", "invalid-encoding", "ndjson-invalid-json",
            } or mode.endswith(("deadline", "timeout")):
                with pytest.raises(SafeUpstreamError) as caught:
                    await perform()
                assert caught.value.reason is (SafeUpstreamErrorReason.DEADLINE_EXCEEDED
                    if mode.endswith(("deadline", "timeout")) else SafeUpstreamErrorReason.RESPONSE_CONTENT_TYPE_INVALID
                    if mode == "bad-media" else SafeUpstreamErrorReason.RESPONSE_JSON_INVALID
                    if mode in {"invalid-encoding", "ndjson-invalid-json"}
                    else SafeUpstreamErrorReason.RESPONSE_TOO_LARGE)
                assert caught.value.http_status == 200
                if mode.endswith("deadline"):
                    assert started + 9 < clock[0] < started + 10
            else:
                await perform()
                assert events == ["first", "[DONE]"]
            assert stream.closed
            response = next(event for event in diagnostics if event.event_name == "upstream.http.response")
            assert isinstance(response.context, dict)
            expected_bytes = (0 if mode in {"bad-media", "zero-timeout"}
                              else len(ndjson_body) if ndjson
                              else len(b"data: first\n\n\xff") if mode == "invalid-encoding"
                              else len(b"data: first\n\ndata: [DONE]\n\n") if mode in {"success", "sse-deadline"}
                              else len(b"data: first\n\n"))
            assert response.context["body_bytes"] == expected_bytes
            assert response.context["complete"] is (mode in {"success", "sse-deadline", "ndjson-deadline"})
            assert "first" not in str(response.context) and "synthetic-unit-value" not in str(response.context)
        finally:
            await client.aclose()
    asyncio.run(scenario())
