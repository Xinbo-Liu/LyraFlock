"""冻结 JSON 在传输边界消费一次，目标、媒体类型和原始字节共同决定请求身份。"""

import asyncio
from ipaddress import ip_address, ip_network

import httpx2
import pytest

from agent_contracts.foundation.upstream import frozen_json_digest
from safe_upstream import (
    AllowedUpstreamEndpoint,
    FrozenJsonPermit,
    SafeUpstreamError,
    SafeUpstreamErrorReason,
    SafeUpstreamJsonClient,
    SafeUpstreamPolicy,
    SensitiveRequestHeaders,
    UpstreamDiagnosticContext,
    UpstreamJsonLimits,
)

_IP = ".".join(("93", "184", "216", "34"))
_URL = "https://search.example.com/search"
_BODY = '{"query":"已批准"}'.encode()
_POLICY = SafeUpstreamPolicy(
    (AllowedUpstreamEndpoint("search.example.com", 443),), (ip_network(f"{_IP}/32"),), ("/search",),
)
_AUTH = SensitiveRequestHeaders({"Authorization": "Bearer synthetic-token"})


@pytest.mark.parametrize(("url", "body", "headers"), [
    (_URL + "/other", _BODY, _AUTH),
    (_URL, _BODY + b" ", _AUTH),
    (_URL, _BODY, SensitiveRequestHeaders({"Authorization": "synthetic", "X-Trace": "other"})),
])
def test_mismatch_consumes_permit_without_dns(url: str, body: bytes, headers: SensitiveRequestHeaders) -> None:
    async def forbidden(_host: str, _port: int) -> object:
        raise AssertionError("未通过登记校验不得解析域名")

    async def exercise() -> None:
        permit = FrozenJsonPermit(frozen_json_digest(_URL, _BODY), lambda: None, lambda: True)
        client = SafeUpstreamJsonClient(resolver=forbidden)
        try:
            for target, data, sensitive in ((url, body, headers), (_URL, _BODY, _AUTH)):
                with pytest.raises(SafeUpstreamError) as failure:
                    await client.post_frozen_json_object(
                        target, data, permit=permit, policy=_POLICY, limits=UpstreamJsonLimits(),
                        diagnostic_context=UpstreamDiagnosticContext("fixture", "search"), sensitive_headers=sensitive,
                    )
                assert failure.value.reason == SafeUpstreamErrorReason.INVALID_POLICY
            assert permit.consumed and not permit.dispatched and not permit.complete
        finally:
            await client.aclose()

    asyncio.run(exercise())


def test_first_async_wait_cannot_replay_same_permit() -> None:
    async def exercise() -> None:
        started, proceed = asyncio.Event(), asyncio.Event()
        permit = FrozenJsonPermit(frozen_json_digest(_URL, _BODY), lambda: None, lambda: True)
        sent: list[bytes] = []

        async def resolve(_host: str, _port: int) -> object:
            started.set()
            await proceed.wait()
            return (ip_address(_IP),)

        async def send(request: httpx2.Request) -> httpx2.Response:
            sent.append(request.content)
            return httpx2.Response(200, content=b"{}", headers={"Content-Type": "application/json"})

        client = SafeUpstreamJsonClient(resolver=resolve, transport=httpx2.MockTransport(send))

        async def transmit() -> None:
            await client.post_frozen_json_object(
                _URL, _BODY, permit=permit, policy=_POLICY, limits=UpstreamJsonLimits(),
                diagnostic_context=UpstreamDiagnosticContext("fixture", "search"), sensitive_headers=_AUTH,
            )

        try:
            async with asyncio.TaskGroup() as group:
                group.create_task(transmit())
                await started.wait()
                assert permit.consumed and not permit.dispatched
                with pytest.raises(SafeUpstreamError) as failure:
                    await transmit()
                assert failure.value.reason == SafeUpstreamErrorReason.INVALID_POLICY
                proceed.set()
            assert sent == [_BODY] and permit.complete and permit.response_bytes == 2
        finally:
            await client.aclose()

    asyncio.run(exercise())
