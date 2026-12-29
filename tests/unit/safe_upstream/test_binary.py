"""二进制与图片 JSON 沿用同一地址、截止和响应清理边界，普通 JSON 保持原请求上限。"""

import asyncio
import json
from collections.abc import AsyncIterator
from ipaddress import ip_address, ip_network

import httpx2
import pytest

from agent_contracts.observability.diagnostics import UpstreamDiagnosticContext
from safe_upstream import (
    AllowedUpstreamEndpoint,
    SafeUpstreamError,
    SafeUpstreamErrorReason,
    SafeUpstreamJsonClient,
    SafeUpstreamPolicy,
    UpstreamBinaryLimits,
    UpstreamImageJsonLimits,
    UpstreamJsonLimits,
)


def test_binary_and_image_budgets_do_not_expand_ordinary_json() -> None:
    """二进制与图片 JSON 可使用专用预算，普通 JSON 和跨入口限额仍受原上限约束。"""
    payload = b"image" * (1024 * 1024)
    image_payload = {"image": payload.decode("ascii")}
    requests: list[httpx2.Request] = []
    async def handler(request: httpx2.Request) -> httpx2.Response:
        requests.append(request)
        if request.headers["content-type"] == "application/octet-stream":
            assert request.content == payload
        else:
            assert request.headers["content-type"] == "application/json; charset=utf-8"
            assert json.loads(request.content) == image_payload
        assert 590 < request.extensions["timeout"]["read"] <= 600
        assert request.headers["host"] == "ocr.invalid"
        return httpx2.Response(200, json={"accepted": True})
    async def resolver(_host: str, _port: int) -> object:
        return (ip_address("10.20.0.8"),)
    policy = SafeUpstreamPolicy(endpoints=(AllowedUpstreamEndpoint("ocr.invalid"),),
        allowed_ip_networks=(ip_network("10.20.0.0/16"),), allowed_paths=("/recognize",))
    diagnostics = UpstreamDiagnosticContext(trace_id="trace_binary", operation_id="binary_test")
    async def scenario() -> None:
        async with SafeUpstreamJsonClient(resolver=resolver, transport=httpx2.MockTransport(handler)) as client:
            result = await client.post_binary_object("http://ocr.invalid/recognize", payload, policy=policy,
                limits=UpstreamBinaryLimits(total_deadline_seconds=600), diagnostic_context=diagnostics)
            assert result.data == {"accepted": True}
            result = await client.post_json_object("http://ocr.invalid/recognize", image_payload, policy=policy,
                limits=UpstreamImageJsonLimits(total_deadline_seconds=600), diagnostic_context=diagnostics)
            assert result.data == {"accepted": True}
            with pytest.raises(SafeUpstreamError) as error:
                await client.post_binary_object("http://ocr.invalid/recognize", payload, policy=policy,
                    limits=UpstreamBinaryLimits(request_bytes=1024), diagnostic_context=diagnostics)
            assert error.value.reason == SafeUpstreamErrorReason.REQUEST_TOO_LARGE
            for limits in (UpstreamJsonLimits(request_bytes=4 * 1024 * 1024), UpstreamBinaryLimits(),
                           UpstreamImageJsonLimits(request_bytes=1024)):
                with pytest.raises(SafeUpstreamError) as error:
                    await client.post_json_object("http://ocr.invalid/recognize", image_payload,
                        policy=policy, limits=limits, diagnostic_context=diagnostics)
                assert error.value.reason == SafeUpstreamErrorReason.REQUEST_TOO_LARGE
        assert len(requests) == 2
    asyncio.run(scenario())
    assert UpstreamJsonLimits().total_deadline_seconds == 30
    with pytest.raises(ValueError):
        UpstreamJsonLimits(request_bytes=10 * 1024 * 1024)
    with pytest.raises(ValueError):
        UpstreamImageJsonLimits(request_bytes=16 * 1024 * 1024 + 1)


def test_cancelled_binary_response_closes_stream_before_client_shutdown() -> None:
    """取消真实响应消费后关闭流，客户端不会重发同一图片。"""
    entered, closed = asyncio.Event(), asyncio.Event()
    class Stream(httpx2.AsyncByteStream):
        async def __aiter__(self) -> AsyncIterator[bytes]:
            entered.set()
            await asyncio.Event().wait()
            yield b"{}"
        async def aclose(self) -> None:
            closed.set()
    async def handler(_request: httpx2.Request) -> httpx2.Response:
        return httpx2.Response(200, headers={"Content-Type": "application/json"}, stream=Stream())
    async def resolver(_host: str, _port: int) -> object:
        return (ip_address("10.20.0.8"),)
    async def scenario() -> None:
        policy = SafeUpstreamPolicy(endpoints=(AllowedUpstreamEndpoint("ocr.invalid"),),
            allowed_ip_networks=(ip_network("10.20.0.0/16"),), allowed_paths=("/recognize",))
        async with SafeUpstreamJsonClient(resolver=resolver, transport=httpx2.MockTransport(handler)) as client:
            call = asyncio.create_task(client.post_binary_object("http://ocr.invalid/recognize", b"image",
                policy=policy, limits=UpstreamBinaryLimits(), diagnostic_context=UpstreamDiagnosticContext(
                    trace_id="trace_binary", operation_id="binary_test")))
            await entered.wait()
            call.cancel()
            with pytest.raises(asyncio.CancelledError):
                await call
            assert closed.is_set()
    asyncio.run(scenario())
