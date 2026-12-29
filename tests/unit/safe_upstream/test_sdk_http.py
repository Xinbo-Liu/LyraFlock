"""协议 SDK 出站传输复用固定 IP 安全边界，测试不建立真实网络连接。"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from ipaddress import ip_address

import httpx2
import pytest

from safe_upstream.credentials import SensitiveRequestHeaders
from safe_upstream.mcp_http import McpHttpPolicy
from safe_upstream.sdk_http import Address, SdkHttpPolicy, create_sdk_http_client


def _policy() -> SdkHttpPolicy:
    """使用合成域名和专用测试网段。"""
    return SdkHttpPolicy("https://mcp.internal/mcp", ("mcp.internal",), ("10.20.0.0/24",), max_body_bytes=64)


def test_sdk_transport_pins_dns_and_preserves_tls_identity() -> None:
    """DNS 只在受控边界解析，网络层获得数值 IP，原身份只用于 Host/SNI。"""
    async def resolve(host: str, port: int) -> tuple[Address, ...]:
        assert (host, port) == ("mcp.internal", 443)
        return (ip_address("10.20.0.9"), ip_address("10.20.0.8"))

    async def handle(request: httpx2.Request) -> httpx2.Response:
        assert str(request.url) == "https://10.20.0.8/mcp"
        assert request.headers["host"] == "mcp.internal"
        assert request.extensions["sni_hostname"] == "mcp.internal"
        assert "cookie" not in request.headers
        assert request.headers["authorization"] == "Bearer synthetic-sdk-token"
        return httpx2.Response(200, headers={"Set-Cookie": "untrusted=1"}, json={"ok": True})

    async def scenario() -> None:
        async with create_sdk_http_client(_policy(), resolver=resolve, transport=httpx2.MockTransport(handle),
            sensitive_headers=SensitiveRequestHeaders({"Authorization": "Bearer synthetic-sdk-token"})) as client:
            response = await client.post(_policy().endpoint, json={}, headers={"Cookie": "old=1"})
            assert response.json() == {"ok": True}
            assert not client.cookies
    asyncio.run(scenario())


@pytest.mark.parametrize("denied", ["192.0.2.8", "169.254.169.254", "127.0.0.1"])
def test_sdk_transport_rejects_any_disallowed_dns_candidate(denied: str) -> None:
    """一个安全候选不能掩盖同次解析中的越权或特殊地址。"""
    async def resolve(_host: str, _port: int) -> tuple[Address, ...]:
        return (ip_address("10.20.0.8"), ip_address(denied))

    async def handle(_request: httpx2.Request) -> httpx2.Response:
        pytest.fail("不应向未通过全部 DNS 候选校验的目标发送请求")

    async def scenario() -> None:
        async with create_sdk_http_client(
            _policy(), resolver=resolve, transport=httpx2.MockTransport(handle),
        ) as client:
            with pytest.raises((ValueError, httpx2.ConnectError)):
                await client.post(_policy().endpoint, json={})
    asyncio.run(scenario())


@pytest.mark.parametrize("failure,close_fails", [
    ("redirect", False), ("compressed", False), ("oversize", False),
    pytest.param("redirect", True, id="redirect-close-failed"),
    pytest.param("oversize", True, id="oversize-close-failed"),
])
def test_sdk_transport_closes_rejected_response(failure: str, close_fails: bool) -> None:
    """拒绝响应必须尝试关闭原流，普通关闭故障不得覆盖原拒绝原因。"""
    closed = False

    class Stream(httpx2.AsyncByteStream):
        """以多块响应证明上限在 SDK 解码之前生效。"""

        async def __aiter__(self) -> AsyncIterator[bytes]:
            yield b"x" * 32
            yield b"x" * 33

        async def aclose(self) -> None:
            nonlocal closed
            closed = True
            if close_fails:
                raise RuntimeError("synthetic-close-failure")

    async def resolve(_host: str, _port: int) -> tuple[Address, ...]:
        return (ip_address("10.20.0.8"),)

    async def handle(_request: httpx2.Request) -> httpx2.Response:
        headers = {"Location": "https://mcp.internal/other"} if failure == "redirect" else {}
        if failure == "compressed":
            headers["Content-Encoding"] = "gzip"
        return httpx2.Response(307 if failure == "redirect" else 200, headers=headers, stream=Stream())

    async def scenario() -> None:
        async with create_sdk_http_client(
            _policy(), resolver=resolve, transport=httpx2.MockTransport(handle),
        ) as client:
            with pytest.raises(httpx2.HTTPError) as captured:
                await client.post(_policy().endpoint, json={})
        assert closed
        if close_fails:
            expected = "SDK 出站不允许重定向" if failure == "redirect" else "SDK 响应正文超过允许上限"
            assert str(captured.value) == expected
    asyncio.run(scenario())


@pytest.mark.parametrize("candidate", ["8.8.8.8", "10.20.0.8", "198.18.0.1", "::ffff:8.8.8.8", "127.0.0.1"])
def test_mcp_public_dns_checks_all_candidates_and_exact_query(candidate: str) -> None:
    """获准查询只发往当次全部通过的 DNS 结果；其他 SDK 调用仍拒绝 query。"""
    policy = McpHttpPolicy("https://mcp.example/mcp", ("mcp.example",), (),
                           query_parameters=(("api_version", "v1 +/"),))
    sent: list[str] = []

    async def resolve(_host: str, _port: int) -> tuple[Address, ...]:
        return (ip_address("8.8.8.8"), ip_address(candidate))

    async def handle(request: httpx2.Request) -> httpx2.Response:
        sent.append(str(request.url))
        assert request.headers["host"] == request.extensions["sni_hostname"] == "mcp.example"
        return httpx2.Response(200, json={})

    async def scenario() -> None:
        async with create_sdk_http_client(policy, resolver=resolve, transport=httpx2.MockTransport(handle)) as client:
            if candidate == "8.8.8.8":
                assert (await client.post(policy.request_url, json={})).status_code == 200
                assert sent == ["https://8.8.8.8/mcp?api_version=v1+%2B%2F"]
            else:
                with pytest.raises((ValueError, httpx2.ConnectError)):
                    await client.post(policy.request_url, json={})
                assert sent == []
            with pytest.raises(httpx2.RequestError):
                await client.post(policy.endpoint + "?api_version=v2", json={})
    asyncio.run(scenario())
    with pytest.raises(ValueError):
        SdkHttpPolicy(policy.request_url, policy.allowed_hosts, ("8.8.8.8/32",))


@pytest.mark.parametrize("failure", [
    None, "event", "window", "idle", "business_total", "crlf_boundary", "business_resume", "subscription_resume",
])
def test_mcp_sse_uses_bounded_subscription_window(failure: str | None) -> None:
    """订阅可超过单响应预算，事件、心跳、空闲及业务正文仍各自有界并关闭原流。"""
    closed = False
    policy = McpHttpPolicy("https://mcp.example/mcp", ("mcp.example",), (), max_body_bytes=64,
        max_sse_event_bytes=6 if failure == "crlf_boundary" else 7,
        subscription_window_bytes=64 if failure == "window" else 256,
        subscription_idle_seconds=0.01)
    if failure is None:
        policy = McpHttpPolicy("https://mcp.example/mcp", ("mcp.example",), (),
            max_body_bytes=4 * 1024 * 1024, max_sse_event_bytes=65536,
            subscription_window_bytes=8 * 1024 * 1024)

    class Stream(httpx2.AsyncByteStream):
        async def __aiter__(self) -> AsyncIterator[bytes]:
            if failure == "idle":
                await asyncio.Event().wait()
            if failure == "event":
                yield b"data: " + b"x" * 11
            elif failure is None:
                # 65 个有限心跳跨过实际 4 MiB 正文上限，不依靠长期等待或提高正文预算。
                for _ in range(65):
                    yield b":" + b"x" * 65533 + b"\n\n"
            else:
                for _ in range(16):
                    yield b":hi\r"
                    yield b"\n\r"
                    yield b"\n"

        async def aclose(self) -> None:
            nonlocal closed
            closed = True

    async def resolve(_host: str, _port: int) -> tuple[Address, ...]:
        return (ip_address("8.8.8.8"),)

    async def handle(_request: httpx2.Request) -> httpx2.Response:
        return httpx2.Response(200, headers={"Content-Type": "text/event-stream"}, stream=Stream())

    async def scenario() -> None:
        async with create_sdk_http_client(policy, resolver=resolve, transport=httpx2.MockTransport(handle)) as client:
            method = "tools/call" if failure == "business_total" else "subscriptions/listen"
            resumed = failure in {"business_resume", "subscription_resume"}
            request = client.build_request("GET" if resumed else "POST", policy.request_url,
                headers={"Last-Event-ID": "original-event"} if resumed else {"Mcp-Method": method},
                extensions={"mcp_subscription": True} if failure == "subscription_resume" else None)
            if failure is None or failure == "subscription_resume":
                response = await client.send(request)
                assert len(response.content) > policy.max_body_bytes
            else:
                with pytest.raises(httpx2.ReadError if failure != "idle" else httpx2.ReadTimeout):
                    await client.send(request)
        assert closed
    asyncio.run(scenario())


@pytest.mark.parametrize(("chunks", "event_limit", "accepted"), [
    pytest.param((b"abc\n\n",), 5, True, id="lf-exact"),
    pytest.param((b"abc\n\n",), 4, False, id="lf-delimiter-overflow"),
    pytest.param((b"abc\r", b"\n", b"\r", b"\n"), 7, True, id="split-crlf-exact"),
    pytest.param((b"abc\r", b"\n", b"\r", b"\n"), 6, False, id="split-crlf-delimiter-overflow"),
    pytest.param((b"\r", b"", b"\n", b"abc\n\n"), 5, True, id="empty-chunk-after-cr"),
    pytest.param((b"abc\r", b"\r", b"def\r", b"\r"), 5, True, id="cr-events"),
    pytest.param((b"abc\r", b"def"), 7, True, id="cr-line-exact"),
    pytest.param((b"abc\r", b"def"), 6, False, id="cr-line-overflow"),
    pytest.param((b"abc\r",), 4, True, id="trailing-cr-exact"),
    pytest.param((b"abc\r",), 3, False, id="trailing-cr-overflow"),
    pytest.param((b"\r", b"abc"), 3, True, id="cr-before-ordinary-span"),
    pytest.param((b"ab", b"cde\n\n"), 4, False, id="ordinary-span-overflow"),
    pytest.param((b"\n\n", b"\xff\x00\n\n"), 4, True, id="raw-byte-count"),
])
def test_mcp_sse_event_boundaries_preserve_chunking(
    chunks: tuple[bytes, ...], event_limit: int, accepted: bool,
) -> None:
    """事件预算包含分隔字节；CR/LF 跨块及空块均保持原字节边界，成功和拒绝都关闭原流。"""
    closed = False

    class Stream(httpx2.AsyncByteStream):
        async def __aiter__(self) -> AsyncIterator[bytes]:
            for chunk in chunks:
                yield chunk

        async def aclose(self) -> None:
            nonlocal closed
            closed = True

    async def scenario() -> None:
        policy = McpHttpPolicy("https://mcp.example/mcp", ("mcp.example",), (),
            max_sse_event_bytes=event_limit)
        request = httpx2.Request("POST", policy.request_url, headers={"Mcp-Method": "subscriptions/listen"})
        response = httpx2.Response(200, headers={"Content-Type": "text/event-stream"}, stream=Stream())
        stream = policy.response_stream(request, response)
        try:
            if accepted:
                assert [chunk async for chunk in stream] == list(chunks)
            else:
                with pytest.raises(httpx2.ReadError, match="MCP SSE 事件超过允许上限"):
                    _ = [chunk async for chunk in stream]
        finally:
            await stream.aclose()
        assert closed
    asyncio.run(scenario())
