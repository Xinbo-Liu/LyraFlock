"""统一安全上游 JSON 客户端负向与传输契约测试。"""

from __future__ import annotations

import asyncio
import gzip
import json
import socket
import ssl
from collections.abc import AsyncIterator, Mapping
from ipaddress import ip_address, ip_network
from pathlib import Path
from typing import Any, cast

import httpx2
import pytest

from agent_contracts.observability.diagnostics import (
    DiagnosticEvent,
    ExceptionDiagnostic,
    exception_diagnostic_from_exception,
    sanitize_diagnostic_value,
)
from safe_upstream import (
    AllowedUpstreamEndpoint,
    SafeNetworkReachabilityProbe,
    SafeNetworkReachabilityTarget,
    SafeUpstreamError,
    SafeUpstreamErrorReason,
    SafeUpstreamHttpStatusError,
    SafeUpstreamJsonClient,
    SafeUpstreamJsonResponse,
    SafeUpstreamPolicy,
    SafeUpstreamTlsConfigurationError,
    SensitiveRequestHeaders,
    UpstreamDiagnosticContext,
    UpstreamJsonLimits,
    build_dedicated_ca_ssl_context,
    parse_allowed_ip_cidrs,
    validate_dedicated_ca_pem,
)
from safe_upstream import _network as safe_network_module
from safe_upstream.url_policy import parse_ambiguous_ipv4_literal, validate_uncredentialed_http_url
from tests.security_value_test_support import synthetic_http_url
from tests.tls_test_support import (
    build_test_root_ca_pem,
    build_test_self_signed_certificate_pem,
)
from tests.unit.safe_upstream.stream_support import ControlledResponseStream, ControlledResponseTransport

_UPSTREAM_HOST = "upstream.invalid"
_ALLOWED_IP = ".".join(("10", "20", "0", "8"))
_ALLOWED_NETWORK = ".".join(("10", "20", "0", "0")) + "/16"
_OUTSIDE_IP = ".".join(("192", "0", "2", "8"))
_METADATA_IP = ".".join(("169", "254", "169", "254"))
_SECONDARY_METADATA_IP = ".".join(("100", "100", "100", "200"))
_METADATA_IPV6 = "fd00:ec2::254"
_MAPPED_METADATA_IPV6 = "::ffff:a9fe:a9fe"
_MAPPED_SHARED_IPV6 = "::ffff:6464:64c8"
_ZERO_NETWORK = ".".join(("0", "0", "0", "0")) + "/0"
_PRIVATE_NETWORK = ".".join(("10", "0", "0", "0")) + "/8"
_UPSTREAM_BASE_URL = "http://upstream.invalid"
_UPSTREAM_RUN_URL = "http://upstream.invalid/api/run"
_HTTPS_UPSTREAM_RUN_URL = "https://upstream.invalid/api/run"
_OTHER_RUN_URL = "http://other.invalid/api/run"
_ALLOWED_IP_RUN_URL = synthetic_http_url(_ALLOWED_IP, "/api/run")
_HTTPS_ALLOWED_IP_RUN_URL = synthetic_http_url(_ALLOWED_IP, "/api/run", scheme="https")
_TEST_AUTH_SCHEME = "Bearer"
_TEST_AUTH_VALUE = "credential-unit"
_DIAGNOSTIC_CONTEXT = UpstreamDiagnosticContext(
    trace_id="trc_safe_upstream",
    operation_id="safe-upstream-unit",
)


async def _post_json_object(
    client: SafeUpstreamJsonClient,
    url: str,
    payload: Mapping[str, Any],
    *,
    policy: SafeUpstreamPolicy,
    limits: UpstreamJsonLimits,
    sensitive_headers: SensitiveRequestHeaders | None = None,
) -> SafeUpstreamJsonResponse:
    """使用固定 Trace 与操作标识调用受控传输客户端。"""

    return await client.post_json_object(
        url,
        payload,
        policy=policy,
        limits=limits,
        diagnostic_context=_DIAGNOSTIC_CONTEXT,
        sensitive_headers=sensitive_headers,
    )


def test_safe_upstream_json_response_closes_status_and_object_types() -> None:
    """成功响应载体必须保留真实整数状态、复制 object，并拒绝畸形构造。"""

    source: dict[str, Any] = {"ok": True}
    response = SafeUpstreamJsonResponse(status_code=201, data=source)
    source["ok"] = False

    assert response.status_code == 201
    assert response.data == {"ok": True}
    with pytest.raises(ValueError):
        # 负向类型测试：越过整数注解证明运行时拒绝可比较但不属于 JSON 整数的浮点状态。
        SafeUpstreamJsonResponse(status_code=cast("Any", 200.0), data={})
    with pytest.raises(ValueError):
        # 负向类型测试：越过 JSON object 注解证明运行时拒绝数组根节点。
        SafeUpstreamJsonResponse(status_code=200, data=cast("Any", []))


@pytest.mark.parametrize(
    ("headers", "expected_trace_id"),
    (
        (
            [("Content-Type", "application/json")],
            None,
        ),
        (
            [
                ("Content-Type", "application/json"),
                ("X-Trace-Id", "trace_response_one"),
                ("X-Trace-Id", "trace_response_two"),
            ],
            None,
        ),
        (
            [("Content-Type", "application/json"), ("X-Trace-Id", "unsafe trace")],
            None,
        ),
        (
            [("Content-Type", "application/json"), ("X-Trace-Id", "trace_response_valid")],
            "trace_response_valid",
        ),
    ),
)
def test_safe_client_only_receipts_a_single_safe_response_trace(
    headers: list[tuple[str, str]],
    expected_trace_id: str | None,
) -> None:
    """真实响应仅在单个合法 Trace Header 时生成白名单回执，不暴露原始头集合。"""

    async def handler(_request: httpx2.Request) -> httpx2.Response:
        """返回带有参数化 Trace Header 的正常 JSON 响应。"""

        return httpx2.Response(200, headers=headers, json={"ok": True})

    async def scenario() -> None:
        """通过真实 ``httpx2.Headers`` 重复项执行一次受控请求。"""

        async with SafeUpstreamJsonClient(
            resolver=_resolver,
            transport=httpx2.MockTransport(handler),
        ) as client:
            response = await _post_json_object(
                client,
                _UPSTREAM_RUN_URL,
                {},
                policy=_policy(),
                limits=UpstreamJsonLimits(),
            )
        receipt = response.response_metadata
        assert (None if receipt is None else receipt.trace_id) == expected_trace_id

    asyncio.run(scenario())


def test_safe_client_attaches_trace_receipt_to_non_success_status_error() -> None:
    """错误 JSON 响应也必须携带同一受控 Trace 回执，供调用方在解析错误响应体前验证。"""

    async def handler(_request: httpx2.Request) -> httpx2.Response:
        """返回真实 503 和单个合法响应 Trace。"""

        return httpx2.Response(
            503,
            headers=[("Content-Type", "application/json"), ("X-Trace-Id", "trace_response_error")],
            json={"reason": "temporary"},
        )

    async def scenario() -> None:
        """捕获状态异常并验证它没有丢失安全边界回执。"""

        async with SafeUpstreamJsonClient(
            resolver=_resolver,
            transport=httpx2.MockTransport(handler),
        ) as client:
            with pytest.raises(SafeUpstreamHttpStatusError) as captured:
                await _post_json_object(
                    client,
                    _UPSTREAM_RUN_URL,
                    {},
                    policy=_policy(),
                    limits=UpstreamJsonLimits(),
                )
        assert captured.value.response_metadata is not None
        assert captured.value.response_metadata.trace_id == "trace_response_error"

    asyncio.run(scenario())


@pytest.mark.parametrize("failure,status_code", [
    (None, 200), ("timeout", 200), ("network", 200),
    ("cancel", 200), ("oversize", 200), ("timeout", 503),
])
def test_safe_client_emits_exchange_metadata_without_body_or_headers(
    failure: str | None, status_code: int,
) -> None:
    """诊断保留 DNS、固定目标、实际字节计数和关联；传输正文及 Header 不进入诊断。"""

    emitted: list[DiagnosticEvent] = []

    def capture_diagnostic(event: DiagnosticEvent) -> object:
        """保存统一诊断事件并返回无业务含义的健康收据。"""

        emitted.append(event)
        return True

    response_body = '{"answer":"完整上游输出"}'.encode()

    class Stream(httpx2.AsyncByteStream):
        async def __aiter__(self) -> AsyncIterator[bytes]:
            yield response_body[:5]
            if failure == "timeout":
                raise httpx2.ReadTimeout("synthetic read timeout")
            if failure == "network":
                raise httpx2.ReadError("synthetic read failure")
            if failure == "cancel":
                raise asyncio.CancelledError
            yield response_body[5:]

    async def handler(request: httpx2.Request) -> httpx2.Response:
        """验证传输正文，按分片交付 JSON 或在已读取后中断。"""
        assert request.content == '{"material":"完整业务材料"}'.encode()
        return httpx2.Response(status_code, headers=[
            ("Content-Type", "application/json"), ("X-Upstream-Ref", "first"), ("X-Upstream-Ref", "second"),
        ], stream=Stream())

    async def scenario() -> None:
        """执行一次带认证 Header 的真实安全客户端调用。"""

        async with SafeUpstreamJsonClient(
            resolver=_resolver,
            transport=httpx2.MockTransport(handler),
            diagnostic_emitter=capture_diagnostic,
        ) as client:
            call = _post_json_object(client, _UPSTREAM_RUN_URL, {"material": "完整业务材料"},
                policy=_policy(),
                limits=UpstreamJsonLimits(success_response_bytes=5 if failure == "oversize" else 1024),
                sensitive_headers=SensitiveRequestHeaders({"Authorization": "Bearer synthetic-token"}))
            if failure == "cancel":
                with pytest.raises(asyncio.CancelledError):
                    await call
            elif failure is not None:
                with pytest.raises(SafeUpstreamError) as caught:
                    await call
                assert caught.value.reason is (
                    SafeUpstreamErrorReason.DEADLINE_EXCEEDED if failure == "timeout" else
                    SafeUpstreamErrorReason.NETWORK_ERROR if failure == "network" else
                    SafeUpstreamErrorReason.RESPONSE_TOO_LARGE
                )
            else:
                await call

    asyncio.run(scenario())

    assert [event.event_name for event in emitted] == [
        "upstream.http.request",
        "upstream.http.response",
    ]
    assert {event.trace_id for event in emitted} == {"trc_safe_upstream"}
    assert {event.operation_id for event in emitted} == {"safe-upstream-unit"}
    request_context = sanitize_diagnostic_value(emitted[0].context)
    assert isinstance(request_context, dict)
    assert "url" not in request_context
    assert request_context["dns_candidates"] == [_ALLOWED_IP]
    assert request_context["selected_ip"] == _ALLOWED_IP
    assert "headers" not in request_context and "body" not in request_context
    assert request_context["body_bytes"] == len('{"material":"完整业务材料"}'.encode())
    response_context = sanitize_diagnostic_value(emitted[1].context)
    assert isinstance(response_context, dict)
    assert "body" not in response_context
    assert response_context["complete"] is (failure is None)
    assert response_context["body_bytes"] == (len(response_body) if failure in {None, "oversize"} else 5)
    assert "headers" not in response_context
    assert "完整" not in str(request_context) + str(response_context)


def test_safe_client_emits_exchange_pair_for_request_gate_and_closed_lifecycle_failures() -> None:
    """连接池取得与请求编码阶段也必须产生同 Trace 的请求、终态事件，不能形成诊断空洞。"""

    emitted: list[DiagnosticEvent] = []

    async def scenario() -> None:
        """依次触发编码门禁和关闭生命周期失败，两者都不得进入传输。"""

        client = SafeUpstreamJsonClient(
            resolver=_resolver,
            transport=httpx2.MockTransport(lambda _request: pytest.fail("门禁失败不得进入传输")),
            diagnostic_emitter=lambda event: emitted.append(event),
        )
        await client.astart()
        with pytest.raises(SafeUpstreamError) as invalid:
            await _post_json_object(
                client,
                _UPSTREAM_RUN_URL,
                {"value": float("nan")},
                policy=_policy(),
                limits=UpstreamJsonLimits(),
            )
        assert invalid.value.reason is SafeUpstreamErrorReason.REQUEST_JSON_INVALID
        await client.aclose()
        with pytest.raises(SafeUpstreamError) as closed:
            await _post_json_object(
                client,
                _UPSTREAM_RUN_URL,
                {},
                policy=_policy(),
                limits=UpstreamJsonLimits(),
            )
        assert closed.value.reason is SafeUpstreamErrorReason.CLIENT_CLOSED

    asyncio.run(scenario())

    assert [event.event_name for event in emitted] == [
        "upstream.http.request",
        "upstream.http.response",
        "upstream.http.request",
        "upstream.http.response",
    ]
    assert [event.status for event in emitted] == ["started", "failed", "started", "failed"]
    contexts = [emitted[index].context for index in range(4)]
    typed_contexts: list[Mapping[str, object]] = []
    for context in contexts:
        assert isinstance(context, Mapping)
        typed_contexts.append(context)
    assert [typed_contexts[index]["failure_stage"] for index in (1, 3)] == ["request", "lifecycle"]
    assert [typed_contexts[index]["failure_reason"] for index in (1, 3)] == [
        SafeUpstreamErrorReason.REQUEST_JSON_INVALID.value,
        SafeUpstreamErrorReason.CLIENT_CLOSED.value,
    ]
    assert typed_contexts[0]["body_bytes"] == typed_contexts[2]["body_bytes"] == 0


class _TrackingStream(httpx2.AsyncByteStream):
    """记录响应体是否被读取的异步字节流。"""

    def __init__(self, chunks: tuple[bytes, ...]) -> None:
        """初始化测试流。

        参数:
            chunks（tuple[bytes, ...]）表示按顺序返回的原始传输块。
        """

        self._chunks = chunks
        self.iterated = False
        self.closed = False

    async def __aiter__(self) -> AsyncIterator[bytes]:
        """标记读取并逐块返回数据。

        产出:
            bytes: 标记读取并逐块返回数据。
        """

        self.iterated = True
        for chunk in self._chunks:
            yield chunk

    async def aclose(self) -> None:
        """记录响应流被显式关闭。"""

        self.closed = True


class _DelayedCloseTransport(httpx2.AsyncBaseTransport):
    """把底层 transport 关闭暂停在可控同步点。"""

    def __init__(self, close_started: asyncio.Event, resume_close: asyncio.Event) -> None:
        """保存关闭同步事件。

        参数:
            close_started（asyncio.Event）表示 ``aclose`` 已到达底层传输。
            resume_close（asyncio.Event）表示测试允许底层关闭完成。
        """

        self._close_started = close_started
        self._resume_close = resume_close
        self.close_count: int = 0
        self._closed = asyncio.Event()

    def is_closed(self) -> bool:
        """返回 transport 是否已经越过真实关闭终态。"""

        return self._closed.is_set()

    async def handle_async_request(self, _request: httpx2.Request) -> httpx2.Response:
        """返回合法 JSON object，供需要先创建连接池的测试使用。

        参数:
            _request（httpx2.Request）表示为保持传输接口形状而接收、但当前替身不读取的请求。

        返回:
            httpx2.Response: 返回合法 JSON object，供需要先创建连接池的测试使用。
        """

        return httpx2.Response(200, headers={"Content-Type": "application/json"}, json={"ok": True})

    async def aclose(self) -> None:
        """通知关闭已开始，并等待测试显式放行。"""

        self.close_count += 1
        self._close_started.set()
        await self._resume_close.wait()
        self._closed.set()


def _policy(
    *,
    host: str = "upstream.invalid",
    port: int | None = None,
    cidrs: object = _ALLOWED_NETWORK,
    paths: tuple[str, ...] = ("/api/run",),
) -> SafeUpstreamPolicy:
    """构造安全上游测试 policy。

    参数:
        host（str）表示允许的测试域名。
        port（int | None）表示可选固定端口。
        cidrs（object）表示传给 CIDR 解析器的测试配置值。
        paths（tuple[str, ...]）表示允许的精确路径集合。

    返回:
        SafeUpstreamPolicy: 完成 endpoint、CIDR 与路径校验的测试 policy。
    """

    return SafeUpstreamPolicy(
        endpoints=(AllowedUpstreamEndpoint(host=host, port=port),),
        allowed_ip_networks=parse_allowed_ip_cidrs(cidrs, "allowed_ip_cidrs"),
        allowed_paths=paths,
    )


async def _resolver(_host: str, _port: int) -> tuple[Any, ...]:
    """返回单一允许地址的测试 DNS 解析结果。

    参数:
        _host（str）表示被解析域名，本替身不使用具体值。
        _port（int）表示被解析端口，本替身不使用具体值。

    返回:
        tuple[Any, ...]: 仅含一个允许 IP 对象的地址序列。
    """

    return (ip_address(_ALLOWED_IP),)


def test_safe_client_pins_dns_preserves_host_sni_and_never_sends_cookies(monkeypatch: Any) -> None:
    """域名必须固定到已验证 IP，同时保留 Host/SNI 且响应 Cookie 不得进入后续请求。

    参数:
        monkeypatch（Any）表示 pytest 环境变量替换 fixture，用于证明代理变量不会改变显式传输路径。
    """

    monkeypatch.setenv("HTTPS_PROXY", "http://127.0.0.1:9")
    requests: list[httpx2.Request] = []

    async def handler(request: httpx2.Request) -> httpx2.Response:
        """捕获两次请求并返回带 Set-Cookie 的 JSON。

        参数:
            request（httpx2.Request）表示安全客户端构造的固定 IP 请求。

        返回:
            httpx2.Response: 带测试 Cookie 与 JSON object 的成功响应。
        """

        requests.append(request)
        assert request.method == "POST"
        assert json.loads(request.content) == {"input": "unit"}
        assert request.headers["content-type"] == "application/json; charset=utf-8"
        assert "cookie" not in request.headers and "authorization" not in request.headers
        return httpx2.Response(
            200,
            headers={
                "Content-Type": "application/json",
                "Set-Cookie": "synthetic-test-credential-cookie-invalid",
            },
            json={"ok": True},
        )

    async def scenario() -> None:
        """在同一 lifespan 客户端内连续执行两次请求。"""

        async with SafeUpstreamJsonClient(
            resolver=_resolver,
            transport=httpx2.MockTransport(handler),
        ) as client:
            for _index in range(2):
                response = await _post_json_object(
                    client,
                    _HTTPS_UPSTREAM_RUN_URL,
                    {"input": "unit"},
                    policy=_policy(),
                    limits=UpstreamJsonLimits(),
                )
                assert response.status_code == 200
                assert response.data == {"ok": True}

    asyncio.run(scenario())

    assert len(requests) == 2
    assert all(str(request.url) == _HTTPS_ALLOWED_IP_RUN_URL for request in requests)
    assert all(request.headers["host"] == "upstream.invalid" for request in requests)
    assert all(request.extensions["sni_hostname"] == "upstream.invalid" for request in requests)


def test_safe_client_accepts_only_validated_provider_auth_headers() -> None:
    """provider 认证头可显式发送，但不能覆盖 Host、媒体类型或代理传播边界。"""

    captured: list[httpx2.Request] = []

    async def handler(request: httpx2.Request) -> httpx2.Response:
        """记录安全客户端最终发出的固定边界请求。"""

        captured.append(request)
        return httpx2.Response(200, headers={"Content-Type": "application/json"}, json={"ok": True})

    async def scenario() -> None:
        """携带经过 adapter 映射的测试 Bearer 头执行一次请求。"""

        async with SafeUpstreamJsonClient(
            resolver=_resolver,
            transport=httpx2.MockTransport(handler),
        ) as client:
            await _post_json_object(
                client,
                _UPSTREAM_RUN_URL,
                {"input": "unit"},
                policy=_policy(),
                limits=UpstreamJsonLimits(),
                sensitive_headers=SensitiveRequestHeaders({"Authorization": f"{_TEST_AUTH_SCHEME} {_TEST_AUTH_VALUE}"}),
            )

    asyncio.run(scenario())

    assert captured[0].headers["authorization"] == f"{_TEST_AUTH_SCHEME} {_TEST_AUTH_VALUE}"
    assert captured[0].headers["host"] == _UPSTREAM_HOST
    assert captured[0].headers["content-type"] == "application/json; charset=utf-8"
    for forbidden_name in (
        "Host",
        "Content-Type",
        "Content-Length",
        "Cookie",
        "X-Forwarded-Host",
        "X-Real-IP",
    ):
        with pytest.raises(ValueError, match="不得覆盖"):
            SensitiveRequestHeaders({forbidden_name: "attacker-controlled"})


def test_safe_client_rejects_any_dns_candidate_outside_allow_cidr_before_transport() -> None:
    """DNS 多地址只要一个候选越过 CIDR，整个调用必须失败且不得访问传输层。"""

    transport_calls = 0

    async def mixed_resolver(_host: str, _port: int) -> tuple[Any, ...]:
        """返回一个允许地址和一个越界地址。

        参数:
            _host（str）表示待解析域名，本替身不使用具体值。
            _port（int）表示待解析端口，本替身不使用具体值。

        返回:
            tuple[Any, ...]: 同时包含允许与越界地址的测试序列。
        """

        return ip_address(_ALLOWED_IP), ip_address(_OUTSIDE_IP)

    async def forbidden_handler(_request: httpx2.Request) -> httpx2.Response:
        """记录任何不应发生的传输调用。

        参数:
            _request（httpx2.Request）表示不应到达本层的请求。

        返回:
            httpx2.Response: 仅为满足传输接口返回的不可达测试响应。
        """

        nonlocal transport_calls
        transport_calls += 1
        return httpx2.Response(200, json={"unexpected": True})

    async def scenario() -> None:
        """执行预期被 DNS 门禁拒绝的调用。"""

        async with SafeUpstreamJsonClient(
            resolver=mixed_resolver,
            transport=httpx2.MockTransport(forbidden_handler),
        ) as client:
            with pytest.raises(SafeUpstreamError) as captured:
                await _post_json_object(
                    client,
                    _UPSTREAM_RUN_URL,
                    {},
                    policy=_policy(),
                    limits=UpstreamJsonLimits(),
                )
            assert captured.value.reason is SafeUpstreamErrorReason.DNS_ADDRESS_DENIED

    asyncio.run(scenario())
    assert transport_calls == 0


@pytest.mark.parametrize(
    ("url", "reason"),
    [
        ("ftp://upstream.invalid/api/run", SafeUpstreamErrorReason.INVALID_URL),
        (
            synthetic_http_url("user:pass@upstream.invalid", "/api/run"),
            SafeUpstreamErrorReason.INVALID_URL,
        ),
        ("http://upstream.invalid/api/run?next=/admin", SafeUpstreamErrorReason.INVALID_URL),
        ("http://upstream.invalid/api/run#fragment", SafeUpstreamErrorReason.INVALID_URL),
        pytest.param("http://upstream.invalid/api/run?", SafeUpstreamErrorReason.INVALID_URL, id="empty-query-marker"),
        pytest.param(
            "http://upstream.invalid/api/run#", SafeUpstreamErrorReason.INVALID_URL, id="empty-fragment-marker"
        ),
        pytest.param("http://upstream.invalid:/api/run", SafeUpstreamErrorReason.INVALID_URL, id="empty-port"),
        ("http://upstream.invalid/%2e%2e/admin", SafeUpstreamErrorReason.INVALID_URL),
        ("http://upstream.invalid/api/../admin", SafeUpstreamErrorReason.INVALID_URL),
        ("http://upstream.invalid/other", SafeUpstreamErrorReason.TARGET_NOT_ALLOWED),
        (_OTHER_RUN_URL, SafeUpstreamErrorReason.TARGET_NOT_ALLOWED),
    ],
)
def test_safe_client_rejects_uncontrolled_url_shapes_before_transport(
    url: str,
    reason: SafeUpstreamErrorReason,
) -> None:
    """scheme、userinfo、query、fragment、歧义 path 与越权目标必须在传输前拒绝。

    参数:
        url（str）表示参数化的非法或越权 URL。
        reason（SafeUpstreamErrorReason）表示预期稳定失败原因。
    """

    async def forbidden_handler(_request: httpx2.Request) -> httpx2.Response:
        """任何传输调用都表示 URL 门禁失效。

        参数:
            _request（httpx2.Request）表示不应到达本层的请求。

        返回:
            httpx2.Response: 本函数固定抛出断言，不产生正常响应。
        """

        raise AssertionError("非法 URL 不得到达传输层")

    async def scenario() -> None:
        """执行单个非法 URL 场景。"""

        async with SafeUpstreamJsonClient(
            resolver=_resolver,
            transport=httpx2.MockTransport(forbidden_handler),
        ) as client:
            with pytest.raises(SafeUpstreamError) as captured:
                await _post_json_object(client, url, {}, policy=_policy(), limits=UpstreamJsonLimits())
            assert captured.value.reason is reason

    asyncio.run(scenario())


@pytest.mark.parametrize(
    "host",
    [
        "2130706433",
        "0177." + "0.0.1",
        "0x7f." + "0.0.1",
        _METADATA_IP,
        _SECONDARY_METADATA_IP,
        _METADATA_IPV6,
        _MAPPED_METADATA_IPV6,
        _MAPPED_SHARED_IPV6,
        "2001:4860:4860::8888%1",
        "ff02:" + ":1",
    ],
)
def test_safe_policy_rejects_ambiguous_and_special_ip_literals(host: str) -> None:
    """歧义 IPv4、metadata、link-local 与 multicast 字面量不得进入 policy。

    参数:
        host（str）表示参数化的歧义或特殊 IP host 文本。
    """

    with pytest.raises(ValueError):
        AllowedUpstreamEndpoint(host=host)


@pytest.mark.parametrize(
    ("host", "expected"),
    [
        ("2130706433", "127.0.0.1"),
        ("127.1", "127.0.0.1"),
        ("1.2.65535", "1.2.255.255"),
        ("0177.0.0.1", "127.0.0.1"),
        ("0x7f.0.0.1", "127.0.0.1"),
        ("127.0.0.1", None),
        ("1.2.3.256", None),
        ("example.invalid", None),
    ],
)
def test_ambiguous_ipv4_parser_is_pure_and_preserves_inet_aton_rejection_scope(
    host: str,
    expected: str | None,
) -> None:
    """纯策略解析器必须覆盖歧义 IPv4 表示且不把标准 IP 或域名误判为歧义地址。

    参数:
        host（str）表示待分类的标准、歧义或普通域名文本。
        expected（str | None）表示歧义输入对应的规范地址；非歧义输入为 ``None``。
    """

    parsed = parse_ambiguous_ipv4_literal(host)

    assert (parsed.compressed if parsed is not None else None) == expected


def test_safe_policy_rejects_zero_and_duplicate_cidrs() -> None:
    """允许 IP 网络不能使用等价全网准入的 /0，也不能重复。"""

    with pytest.raises(ValueError, match="/0"):
        parse_allowed_ip_cidrs(_ZERO_NETWORK, "allowed_ip_cidrs")
    with pytest.raises(ValueError, match="重复"):
        parse_allowed_ip_cidrs(_PRIVATE_NETWORK + "," + _PRIVATE_NETWORK, "allowed_ip_cidrs")


def test_safe_client_rejects_invalid_and_oversized_request_before_transport() -> None:
    """非对象、NaN 和超过 256 KiB 的请求必须在 DNS/传输前失败。"""

    async def forbidden_handler(_request: httpx2.Request) -> httpx2.Response:
        """任何传输调用都表示请求序列化门禁失效。

        参数:
            _request（httpx2.Request）表示不应到达本层的请求。

        返回:
            httpx2.Response: 本函数固定抛出断言，不产生正常响应。
        """

        raise AssertionError("非法请求不得到达传输层")

    async def scenario() -> None:
        """依次验证 JSON 对象形状、非有限浮点与字节上限。"""

        async with SafeUpstreamJsonClient(
            resolver=_resolver,
            transport=httpx2.MockTransport(forbidden_handler),
        ) as client:
            with pytest.raises(SafeUpstreamError) as shape_error:
                # 负向类型测试：None 不能提供请求所需的 JSON 对象身份。
                await _post_json_object(client, _UPSTREAM_RUN_URL, cast("Any", None),
                                        policy=_policy(), limits=UpstreamJsonLimits())
            assert shape_error.value.reason is SafeUpstreamErrorReason.REQUEST_JSON_INVALID
            with pytest.raises(SafeUpstreamError) as nan_error:
                await _post_json_object(
                    client,
                    _UPSTREAM_RUN_URL,
                    {"value": float("nan")},
                    policy=_policy(),
                    limits=UpstreamJsonLimits(),
                )
            assert nan_error.value.reason is SafeUpstreamErrorReason.REQUEST_JSON_INVALID
            with pytest.raises(SafeUpstreamError) as size_error:
                await _post_json_object(
                    client,
                    _UPSTREAM_RUN_URL,
                    {"value": "x" * (256 * 1024)},
                    policy=_policy(),
                    limits=UpstreamJsonLimits(),
                )
            assert size_error.value.reason is SafeUpstreamErrorReason.REQUEST_TOO_LARGE

    asyncio.run(scenario())


def test_safe_client_rejects_redirect_without_reading_location_or_body() -> None:
    """3xx 必须在读取响应体前失败，并且不得尝试跟随 Location。"""

    stream = _TrackingStream((b'{"should_not_be_read":true}',))

    async def handler(_request: httpx2.Request) -> httpx2.Response:
        """返回带 Location 和可观察响应流的 302。

        参数:
            _request（httpx2.Request）表示已通过目标门禁的测试请求。

        返回:
            httpx2.Response: 带重定向状态与跟踪流的响应。
        """

        return httpx2.Response(
            302,
            headers={"Content-Type": "application/json", "Location": "http://metadata.invalid/"},
            stream=stream,
        )

    async def scenario() -> None:
        """执行重定向拒绝场景。"""

        async with SafeUpstreamJsonClient(
            resolver=_resolver,
            transport=httpx2.MockTransport(handler),
        ) as client:
            with pytest.raises(SafeUpstreamError) as captured:
                await _post_json_object(
                    client,
                    _UPSTREAM_RUN_URL,
                    {},
                    policy=_policy(),
                    limits=UpstreamJsonLimits(),
                )
            assert captured.value.reason is SafeUpstreamErrorReason.REDIRECT_DENIED
            assert captured.value.http_status == 302

    asyncio.run(scenario())
    assert stream.iterated is False
    assert stream.closed is True


def test_safe_client_counts_decompressed_response_bytes_and_closes_on_overflow() -> None:
    """gzip 响应必须按解压后大小计数，超限后立即关闭流。"""

    compressed = gzip.compress(b'{"value":"' + b"x" * 200 + b'"}')
    stream = _TrackingStream((compressed,))

    async def handler(_request: httpx2.Request) -> httpx2.Response:
        """返回压缩后很小、解压后超过测试上限的 JSON。

        参数:
            _request（httpx2.Request）表示已通过目标门禁的测试请求。

        返回:
            httpx2.Response: 带 gzip 编码与跟踪流的成功响应。
        """

        return httpx2.Response(
            200,
            headers={"Content-Type": "application/json", "Content-Encoding": "gzip"},
            stream=stream,
        )

    async def scenario() -> None:
        """执行解压后溢出场景。"""

        async with SafeUpstreamJsonClient(
            resolver=_resolver,
            transport=httpx2.MockTransport(handler),
        ) as client:
            with pytest.raises(SafeUpstreamError) as captured:
                await _post_json_object(
                    client,
                    _UPSTREAM_RUN_URL,
                    {},
                    policy=_policy(),
                    limits=UpstreamJsonLimits(success_response_bytes=64),
                )
            assert captured.value.reason is SafeUpstreamErrorReason.RESPONSE_TOO_LARGE
            assert captured.value.http_status == 200

    asyncio.run(scenario())
    assert stream.closed is True


@pytest.mark.parametrize(
    ("headers", "content", "reason"),
    [
        ({"Content-Type": "text/plain"}, b"{}", SafeUpstreamErrorReason.RESPONSE_CONTENT_TYPE_INVALID),
        (
            {"Content-Type": "application/json; charset=gbk"},
            b"{}",
            SafeUpstreamErrorReason.RESPONSE_CONTENT_TYPE_INVALID,
        ),
        pytest.param(
            {"Content-Type": "application/jſon"}, b"{}",
            SafeUpstreamErrorReason.RESPONSE_CONTENT_TYPE_INVALID, id="unicode-media",
        ),
        pytest.param(
            {"Content-Type": "application/json; charſet=latin-1"}, b"{}",
            SafeUpstreamErrorReason.RESPONSE_CONTENT_TYPE_INVALID, id="unicode-parameter",
        ),
        pytest.param(
            {"Content-Type": "application/json; charſet=utf-8; charset=utf-8"}, b"{}",
            SafeUpstreamErrorReason.RESPONSE_CONTENT_TYPE_INVALID, id="unicode-duplicate-parameter",
        ),
        ({"Content-Type": "application/json"}, b"\xff", SafeUpstreamErrorReason.RESPONSE_ENCODING_INVALID),
        ({"Content-Type": "application/json"}, b"NaN", SafeUpstreamErrorReason.RESPONSE_JSON_INVALID),
        (
            {"Content-Type": "application/json"},
            b'{"status":"failed","status":"success"}',
            SafeUpstreamErrorReason.RESPONSE_JSON_INVALID,
        ),
        (
            {"Content-Type": "application/json"},
            b'{"data":{"status":"failed","status":"success"}}',
            SafeUpstreamErrorReason.RESPONSE_JSON_INVALID,
        ),
        ({"Content-Type": "application/json"}, b"[]", SafeUpstreamErrorReason.RESPONSE_JSON_NOT_OBJECT),
    ],
)
def test_safe_client_rejects_invalid_response_contract(
    headers: dict[str, str],
    content: bytes,
    reason: SafeUpstreamErrorReason,
) -> None:
    """媒体类型、编码、常量、重复键或根节点违反 JSON object 契约时必须失败关闭。

    参数:
        headers（dict[str, str]）表示参数化响应头。
        content（bytes）表示参数化响应体。
        reason（SafeUpstreamErrorReason）表示预期稳定失败原因。
    """

    async def handler(_request: httpx2.Request) -> httpx2.Response:
        """返回参数化的非法响应。

        参数:
            _request（httpx2.Request）表示已通过目标门禁的测试请求。

        返回:
            httpx2.Response: 由测试参数构造的非法响应。
        """

        return httpx2.Response(
            200, headers=[(name.encode("ascii"), value.encode("utf-8")) for name, value in headers.items()],
            content=content,
        )

    async def scenario() -> None:
        """执行单个响应契约负向场景。"""

        async with SafeUpstreamJsonClient(
            resolver=_resolver,
            transport=httpx2.MockTransport(handler),
        ) as client:
            with pytest.raises(SafeUpstreamError) as captured:
                await _post_json_object(
                    client,
                    _UPSTREAM_RUN_URL,
                    {},
                    policy=_policy(),
                    limits=UpstreamJsonLimits(),
                )
            assert captured.value.reason is reason
            assert captured.value.http_status == 200

    asyncio.run(scenario())


def test_safe_client_bounds_and_parses_non_success_json_before_status_error() -> None:
    """非 2xx 错误体必须先通过 64 KiB/JSON 门禁，再只以受控状态异常返回。"""

    async def handler(_request: httpx2.Request) -> httpx2.Response:
        """返回 application/problem+json 错误 object。

        参数:
            _request（httpx2.Request）表示已通过目标门禁的测试请求。

        返回:
            httpx2.Response: 带 503 与合法错误 JSON object 的响应。
        """

        return httpx2.Response(
            503,
            headers={"Content-Type": "application/problem+json; charset=utf-8"},
            json={"reason": "temporary"},
        )

    async def scenario() -> None:
        """执行非成功状态场景。"""

        async with SafeUpstreamJsonClient(
            resolver=_resolver,
            transport=httpx2.MockTransport(handler),
        ) as client:
            with pytest.raises(SafeUpstreamHttpStatusError) as captured:
                await _post_json_object(
                    client,
                    _UPSTREAM_RUN_URL,
                    {},
                    policy=_policy(),
                    limits=UpstreamJsonLimits(),
                )
            assert captured.value.http_status == 503
            assert captured.value.response_data == {"reason": "temporary"}

    asyncio.run(scenario())


def test_safe_client_enforces_independent_error_body_limit() -> None:
    """非 2xx 错误体必须使用独立 64 KiB 以内限额，不能借用更大的成功响应限额。"""

    async def handler(_request: httpx2.Request) -> httpx2.Response:
        """返回超过测试错误体限额、但远小于成功限额的 JSON。

        参数:
            _request（httpx2.Request）表示已通过目标门禁的测试请求。

        返回:
            httpx2.Response: 带 500 状态和超限错误 object 的响应。
        """

        return httpx2.Response(
            500,
            headers={"Content-Type": "application/json"},
            json={"error": "x" * 64},
        )

    async def scenario() -> None:
        """执行错误响应独立限额场景。"""

        async with SafeUpstreamJsonClient(
            resolver=_resolver,
            transport=httpx2.MockTransport(handler),
        ) as client:
            with pytest.raises(SafeUpstreamError) as captured:
                await _post_json_object(
                    client,
                    _UPSTREAM_RUN_URL,
                    {},
                    policy=_policy(),
                    limits=UpstreamJsonLimits(success_response_bytes=1024, error_response_bytes=16),
                )
            assert captured.value.reason is SafeUpstreamErrorReason.RESPONSE_TOO_LARGE

    asyncio.run(scenario())


def test_safe_client_total_deadline_includes_dns_and_closes_cleanly() -> None:
    """30 秒内的总 deadline 机制必须覆盖 DNS 阶段，测试用更短限额验证失败原因。"""

    async def slow_resolver(_host: str, _port: int) -> tuple[Any, ...]:
        """模拟超过总 deadline 的 DNS。

        参数:
            _host（str）表示待解析域名，本替身不使用具体值。
            _port（int）表示待解析端口，本替身不使用具体值。

        返回:
            tuple[Any, ...]: 延迟后本可返回的单地址序列。
        """

        await asyncio.sleep(0.05)
        return (ip_address(_ALLOWED_IP),)

    async def forbidden_handler(_request: httpx2.Request) -> httpx2.Response:
        """DNS 超时后不应访问传输。

        参数:
            _request（httpx2.Request）表示不应到达本层的请求。

        返回:
            httpx2.Response: 本函数固定抛出断言，不产生正常响应。
        """

        raise AssertionError("总 deadline 已超时，不得访问传输")

    async def scenario() -> None:
        """执行 DNS deadline 场景。"""

        async with SafeUpstreamJsonClient(
            resolver=slow_resolver,
            transport=httpx2.MockTransport(forbidden_handler),
        ) as client:
            with pytest.raises(SafeUpstreamError) as captured:
                await _post_json_object(
                    client,
                    _UPSTREAM_RUN_URL,
                    {},
                    policy=_policy(),
                    limits=UpstreamJsonLimits(total_deadline_seconds=0.01),
                )
            assert captured.value.reason is SafeUpstreamErrorReason.DEADLINE_EXCEEDED

    asyncio.run(scenario())


def test_safe_client_rejects_cross_origin_pool_reuse() -> None:
    """同一实例不得跨原始 origin 使用，避免共享 IP 时复用错误 Host/SNI 连接。"""

    async def handler(_request: httpx2.Request) -> httpx2.Response:
        """返回成功 JSON。

        参数:
            _request（httpx2.Request）表示已通过目标门禁的测试请求。

        返回:
            httpx2.Response: 用于首次 origin 绑定的成功响应。
        """

        return httpx2.Response(200, headers={"Content-Type": "application/json"}, json={"ok": True})

    async def scenario() -> None:
        """先绑定一个 origin，再尝试切换到同 IP 的另一个域名。"""

        async with SafeUpstreamJsonClient(
            resolver=_resolver,
            transport=httpx2.MockTransport(handler),
        ) as client:
            await _post_json_object(
                client,
                _UPSTREAM_RUN_URL,
                {},
                policy=_policy(),
                limits=UpstreamJsonLimits(),
            )
            with pytest.raises(SafeUpstreamError) as captured:
                await _post_json_object(
                    client,
                    _OTHER_RUN_URL,
                    {},
                    policy=_policy(host="other.invalid"),
                    limits=UpstreamJsonLimits(),
                )
            assert captured.value.reason is SafeUpstreamErrorReason.CLIENT_ORIGIN_MISMATCH

    asyncio.run(scenario())


@pytest.mark.parametrize(
    "endpoint",
    [
        {"host": 123},
        {"host": "UPSTREAM.invalid"},
        {"host": _UPSTREAM_HOST, "port": True},
        {"host": _UPSTREAM_HOST, "port": 0},
    ],
)
def test_endpoint_rejects_runtime_type_normalization_and_port_errors(endpoint: dict[str, Any]) -> None:
    """endpoint 即使绕过静态类型，也必须拒绝非字符串、非规范 host 和非法端口。

    参数:
        endpoint（dict[str, Any]）表示参数化的非法 endpoint 构造参数。
    """

    with pytest.raises(ValueError):
        AllowedUpstreamEndpoint(**endpoint)


@pytest.mark.parametrize(
    "overrides",
    [
        {"request_bytes": True},
        {"request_bytes": 0},
        {"success_response_bytes": 2 * 1024 * 1024 + 1},
        {"error_response_bytes": 64 * 1024 + 1},
        {"total_deadline_seconds": True},
        {"total_deadline_seconds": float("inf")},
        {"total_deadline_seconds": 0},
    ],
)
def test_limits_reject_runtime_type_and_absolute_limit_bypass(overrides: dict[str, Any]) -> None:
    """请求、响应和 deadline 绝对上限不得被 bool、零、Infinity 或更大数值绕过。

    参数:
        overrides（dict[str, Any]）表示传给限额模型的单项非法覆盖。
    """

    with pytest.raises(ValueError):
        UpstreamJsonLimits(**overrides)


def test_policy_rejects_empty_duplicate_and_runtime_typed_members() -> None:
    """policy 必须拒绝空集合、重复项、未解析 CIDR 与 /0 network 对象。"""

    endpoint = AllowedUpstreamEndpoint(_UPSTREAM_HOST)
    network = parse_allowed_ip_cidrs(_ALLOWED_NETWORK, "allowed_ip_cidrs")[0]
    invalid_cases: tuple[dict[str, Any], ...] = (
        {"endpoints": (), "allowed_ip_networks": (), "allowed_paths": ("/api/run",)},
        {"endpoints": (endpoint, endpoint), "allowed_ip_networks": (), "allowed_paths": ("/api/run",)},
        {"endpoints": (endpoint,), "allowed_ip_networks": (), "allowed_paths": ()},
        {"endpoints": (endpoint,), "allowed_ip_networks": (), "allowed_paths": ("/api/run", "/api/run")},
        {"endpoints": (endpoint,), "allowed_ip_networks": ("not-network",), "allowed_paths": ("/api/run",)},
        {
            "endpoints": (endpoint,),
            "allowed_ip_networks": (ip_network(_ZERO_NETWORK),),
            "allowed_paths": ("/api/run",),
        },
        {"endpoints": (endpoint,), "allowed_ip_networks": (network,), "allowed_paths": ("relative",)},
        {"endpoints": [endpoint], "allowed_ip_networks": (), "allowed_paths": ("/api/run",)},
        {"endpoints": (endpoint,), "allowed_ip_networks": [network], "allowed_paths": ("/api/run",)},
        {"endpoints": (endpoint,), "allowed_ip_networks": (), "allowed_paths": ["/api/run"]},
        {
            "endpoints": (endpoint,),
            "allowed_ip_networks": (network, network),
            "allowed_paths": ("/api/run",),
        },
    )
    for values in invalid_cases:
        with pytest.raises(ValueError):
            SafeUpstreamPolicy(**values)


def test_cidr_parser_covers_empty_sequence_invalid_type_and_host_bits() -> None:
    """CIDR 解析必须区分空值、字符串序列、非字符串成员、非法类型与 host bits。"""

    assert parse_allowed_ip_cidrs(None, "allowed_ip_cidrs") == ()
    assert parse_allowed_ip_cidrs([_ALLOWED_NETWORK, ""], "allowed_ip_cidrs") == parse_allowed_ip_cidrs(
        _ALLOWED_NETWORK,
        "allowed_ip_cidrs",
    )
    with pytest.raises(ValueError, match="字符串"):
        parse_allowed_ip_cidrs([123], "allowed_ip_cidrs")
    with pytest.raises(ValueError, match="逗号"):
        parse_allowed_ip_cidrs(123, "allowed_ip_cidrs")
    with pytest.raises(ValueError, match="非法"):
        parse_allowed_ip_cidrs(_ALLOWED_IP + "/16", "allowed_ip_cidrs")


def test_dedicated_ca_context_contains_only_validated_root_and_requires_tls12(
    tmp_path: Path,
) -> None:
    """专用 CA 上下文必须只装入指定根、校验主机名并拒绝 TLS 1.2 以下版本。"""

    certificate_file = (tmp_path / "authority-root.crt").resolve()
    certificate_file.write_bytes(build_test_root_ca_pem())

    certificate = validate_dedicated_ca_pem(certificate_file.read_bytes())
    context = build_dedicated_ca_ssl_context(certificate_file)

    assert certificate.subject == certificate.issuer
    assert context.check_hostname is True
    assert context.verify_mode is ssl.CERT_REQUIRED
    assert context.minimum_version is ssl.TLSVersion.TLSv1_2
    assert context.cert_store_stats()["x509_ca"] == 1


def test_dedicated_ca_rejects_extra_pem_block_and_hard_link(tmp_path: Path) -> None:
    """信任锚不得夹带第二证书，也不得通过可替换的多链接文件进入连接池。"""

    pem = build_test_root_ca_pem()
    with pytest.raises(SafeUpstreamTlsConfigurationError, match="一张"):
        validate_dedicated_ca_pem(pem + pem)

    certificate_file = (tmp_path / "authority-root.crt").resolve()
    hard_link = (tmp_path / "authority-root-hardlink.crt").resolve()
    certificate_file.write_bytes(pem)
    hard_link.hardlink_to(certificate_file)
    with pytest.raises(SafeUpstreamTlsConfigurationError, match="身份"):
        build_dedicated_ca_ssl_context(certificate_file)


def test_dedicated_ca_rejects_empty_non_ca_expired_and_relative_or_missing_file(
    tmp_path: Path,
) -> None:
    """信任锚大小、CA 用途、有效期与稳定绝对文件路径均必须失败关闭。"""

    with pytest.raises(SafeUpstreamTlsConfigurationError, match="大小"):
        validate_dedicated_ca_pem(b"")
    with pytest.raises(SafeUpstreamTlsConfigurationError, match="用途"):
        validate_dedicated_ca_pem(build_test_self_signed_certificate_pem(ca=False))
    with pytest.raises(SafeUpstreamTlsConfigurationError, match="有效期"):
        validate_dedicated_ca_pem(build_test_self_signed_certificate_pem(expired=True))
    with pytest.raises(SafeUpstreamTlsConfigurationError, match="绝对"):
        build_dedicated_ca_ssl_context(Path("relative-root.crt"))
    with pytest.raises(SafeUpstreamTlsConfigurationError, match="不可安全读取"):
        build_dedicated_ca_ssl_context((tmp_path / "missing-root.crt").resolve())


def test_safe_client_passes_dedicated_context_only_to_its_owned_transport(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """指定上游的专用 CA 只进入该客户端新建的 transport，不改变全局或注入 transport。"""

    certificate_file = (tmp_path / "authority-root.crt").resolve()
    certificate_file.write_bytes(build_test_root_ca_pem())
    captured: dict[str, object] = {}

    def transport_factory(**kwargs: object) -> httpx2.AsyncBaseTransport:
        """记录生产 transport 参数并返回无网络测试传输。"""

        captured.update(kwargs)
        return httpx2.MockTransport(
            lambda _request: httpx2.Response(
                200,
                headers={"Content-Type": "application/json"},
                json={"ok": True},
            )
        )

    monkeypatch.setattr(
        httpx2,
        "AsyncHTTPTransport",
        transport_factory,
    )

    async def scenario() -> None:
        client = SafeUpstreamJsonClient(
            tls_ca_certificate_file=certificate_file,
        )
        await client.astart()
        await client.aclose()

    asyncio.run(scenario())

    verify = captured["verify"]
    assert isinstance(verify, ssl.SSLContext)
    assert verify.cert_store_stats()["x509_ca"] == 1
    assert captured["trust_env"] is False
    assert captured["proxy"] is None
    assert captured["retries"] == 0
    with pytest.raises(ValueError, match="绝对"):
        SafeUpstreamJsonClient(tls_ca_certificate_file=Path("relative-root.crt"))


def test_client_close_is_idempotent_and_closed_client_fails_before_dns() -> None:
    """连接池关闭必须幂等，关闭后的客户端必须以稳定原因拒绝新请求。"""

    async def scenario() -> None:
        """关闭同一客户端两次后尝试发送请求。"""

        client = SafeUpstreamJsonClient(transport=httpx2.MockTransport(lambda _request: httpx2.Response(200)))
        await client.aclose()
        await client.aclose()
        with pytest.raises(SafeUpstreamError) as captured:
            await _post_json_object(
                client,
                _UPSTREAM_RUN_URL,
                {},
                policy=_policy(),
                limits=UpstreamJsonLimits(),
            )
        assert captured.value.reason is SafeUpstreamErrorReason.CLIENT_CLOSED

    asyncio.run(scenario())


def test_client_close_waits_for_inflight_request_and_concurrent_closers_share_result() -> None:
    """关闭必须等待已取得执行权的请求，且并发关闭不能击穿受控生命周期边界。"""

    async def scenario() -> None:
        """在 DNS 暂停点并发发起两次关闭，再放行请求并验证关闭顺序。"""

        resolving = asyncio.Event()
        resume_resolution = asyncio.Event()

        async def delayed_resolver(_host: str, _port: int) -> tuple[Any, ...]:
            """冻结在 DNS 阶段，证明关闭会等待完整请求释放执行权。

            参数:
                _host（str）表示测试域名，本替身不读取具体值。
                _port（int）表示测试端口，本替身不读取具体值。

            返回:
                tuple[Any, ...]: 放行后返回唯一允许地址。
            """

            resolving.set()
            await resume_resolution.wait()
            return (ip_address(_ALLOWED_IP),)

        async def handler(_request: httpx2.Request) -> httpx2.Response:
            """返回合法对象，证明连接池未在在途请求中途关闭。"""

            return httpx2.Response(200, headers={"Content-Type": "application/json"}, json={"ok": True})

        client = SafeUpstreamJsonClient(
            resolver=delayed_resolver,
            transport=httpx2.MockTransport(handler),
        )
        request_task = asyncio.create_task(
            _post_json_object(
                client,
                _UPSTREAM_RUN_URL,
                {},
                policy=_policy(),
                limits=UpstreamJsonLimits(),
            )
        )
        await resolving.wait()
        first_close = asyncio.create_task(client.aclose())
        second_close = asyncio.create_task(client.aclose())
        await asyncio.sleep(0)
        assert not first_close.done()
        assert not second_close.done()

        resume_resolution.set()
        response = await request_task
        assert response.status_code == 200
        assert response.data == {"ok": True}
        await asyncio.gather(first_close, second_close)
        with pytest.raises(SafeUpstreamError) as captured:
            await _post_json_object(
                client,
                _UPSTREAM_RUN_URL,
                {},
                policy=_policy(),
                limits=UpstreamJsonLimits(),
            )
        assert captured.value.reason is SafeUpstreamErrorReason.CLIENT_CLOSED

    asyncio.run(scenario())


def test_cancelled_close_waiter_does_not_escape_inflight_cleanup() -> None:
    """调用方在等待在途请求时取消，也必须等唯一内部关闭真实完成后再传播取消。"""

    async def scenario() -> None:
        """暂停 DNS、取消首个关闭等待者，再完成请求并等待同一关闭终态。"""

        resolving = asyncio.Event()
        resume_resolution = asyncio.Event()

        async def delayed_resolver(_host: str, _port: int) -> tuple[Any, ...]:
            """在返回唯一允许地址前等待测试放行。"""

            resolving.set()
            await resume_resolution.wait()
            return (ip_address(_ALLOWED_IP),)

        client = SafeUpstreamJsonClient(
            resolver=delayed_resolver,
            transport=httpx2.MockTransport(
                lambda _request: httpx2.Response(
                    200,
                    headers={"Content-Type": "application/json"},
                    json={"ok": True},
                )
            ),
        )
        request_task = asyncio.create_task(
            _post_json_object(
                client,
                _UPSTREAM_RUN_URL,
                {},
                policy=_policy(),
                limits=UpstreamJsonLimits(),
            )
        )
        await resolving.wait()
        first_close = asyncio.create_task(client.aclose())
        await asyncio.sleep(0)
        first_close.cancel("inflight-close-cancel")
        await asyncio.sleep(0)
        assert not first_close.done()

        resume_resolution.set()
        response = await request_task
        assert response.status_code == 200
        assert response.data == {"ok": True}
        with pytest.raises(asyncio.CancelledError) as cancelled:
            await first_close
        assert cancelled.value.args == ("inflight-close-cancel",)
        await asyncio.wait_for(client.aclose(), timeout=1)

    asyncio.run(scenario())


def test_request_release_survives_repeated_cancellation_and_unblocks_close() -> None:
    """请求在 release 等锁时重复取消，也必须归还执行权并允许连接池关闭。"""

    async def scenario() -> None:
        """持有生命周期锁，让请求取消恰好叠加在执行权归还阶段。"""

        resolving = asyncio.Event()
        never_resume = asyncio.Event()

        async def delayed_resolver(_host: str, _port: int) -> tuple[Any, ...]:
            """进入 DNS 后保持挂起，首次取消会把请求推进到 release。"""

            resolving.set()
            await never_resume.wait()
            return (ip_address(_ALLOWED_IP),)

        client = SafeUpstreamJsonClient(
            resolver=delayed_resolver,
            transport=httpx2.MockTransport(lambda _request: httpx2.Response(200)),
        )
        request_task = asyncio.create_task(
            _post_json_object(
                client,
                _UPSTREAM_RUN_URL,
                {},
                policy=_policy(),
                limits=UpstreamJsonLimits(),
            )
        )
        await resolving.wait()
        await client._lifecycle.acquire()
        try:
            request_task.cancel("primary-request-cancel")
            await asyncio.sleep(0)
            assert client._active_requests == 1
            request_task.cancel("repeated-release-cancel")
            await asyncio.sleep(0)
            waited_after_repeated_cancel = not request_task.done()
        finally:
            client._lifecycle.release()

        with pytest.raises(asyncio.CancelledError) as captured:
            await request_task
        assert captured.value.args == ("primary-request-cancel",)
        assert waited_after_repeated_cancel is True
        assert client._active_requests == 0
        await asyncio.wait_for(client.aclose(), timeout=1)

    asyncio.run(scenario())


def test_response_close_cancellation_waits_for_stream_before_request_and_client_close() -> None:
    """外层已处理异常不能吞掉关闭取消；流终态必须早于请求令牌和连接池关闭。"""

    async def scenario() -> None:
        """在 httpx 自动关闭真实流期间取消父任务，并观察两层生命周期顺序。"""

        close_started = asyncio.Event()
        resume_close = asyncio.Event()
        stream = ControlledResponseStream(
            close_started=close_started,
            resume_close=resume_close,
        )
        transport = ControlledResponseTransport(stream)
        client = SafeUpstreamJsonClient(resolver=_resolver, transport=transport)

        async def request_from_handler() -> SafeUpstreamJsonResponse:
            """在调用方处理另一错误时发起本次独立请求。"""
            try:
                raise LookupError("handled-caller-failure")
            except LookupError:
                return await _post_json_object(
                    client, _UPSTREAM_RUN_URL, {}, policy=_policy(), limits=UpstreamJsonLimits(),
                )

        request_task = asyncio.create_task(request_from_handler())
        await close_started.wait()

        request_task.cancel("response-close-cancel")
        client_close_task = asyncio.create_task(client.aclose())
        await asyncio.sleep(0)
        request_waited_for_stream = not request_task.done()
        request_token_still_owned = client._active_requests == 1
        client_waited_for_stream = not client_close_task.done() and not transport.closed

        resume_close.set()
        with pytest.raises(asyncio.CancelledError) as captured:
            await request_task
        await client_close_task

        assert captured.value.args == ("response-close-cancel",)
        assert request_waited_for_stream is True
        assert request_token_still_owned is True
        assert client_waited_for_stream is True
        assert stream.closed is True
        assert client._active_requests == 0
        assert transport.stream_closed_when_transport_closed is True

    asyncio.run(scenario())


def test_body_cancellation_and_repeated_close_cancellation_preserve_first_until_stream_closes() -> None:
    """正文取消后关闭中再次取消，也必须先收口真实流并传播首次取消。"""

    async def scenario() -> None:
        """分别冻结正文和关闭阶段，用取消消息证明控制流优先级没有被替换。"""

        body_started = asyncio.Event()
        never_resume_body = asyncio.Event()
        close_started = asyncio.Event()
        resume_close = asyncio.Event()
        stream = ControlledResponseStream(
            body_started=body_started,
            resume_body=never_resume_body,
            close_started=close_started,
            resume_close=resume_close,
        )
        transport = ControlledResponseTransport(stream)
        client = SafeUpstreamJsonClient(resolver=_resolver, transport=transport)
        request_task = asyncio.create_task(
            _post_json_object(
                client,
                _UPSTREAM_RUN_URL,
                {},
                policy=_policy(),
                limits=UpstreamJsonLimits(),
            )
        )
        await body_started.wait()

        request_task.cancel("body-read-cancel")
        await close_started.wait()
        request_task.cancel("response-close-repeat")
        client_close_task = asyncio.create_task(client.aclose())
        await asyncio.sleep(0)
        request_waited_for_stream = not request_task.done()
        request_token_still_owned = client._active_requests == 1
        client_waited_for_stream = not client_close_task.done() and not transport.closed

        resume_close.set()
        with pytest.raises(asyncio.CancelledError) as captured:
            await request_task
        await client_close_task

        assert captured.value.args == ("body-read-cancel",)
        assert request_waited_for_stream is True
        assert request_token_still_owned is True
        assert client_waited_for_stream is True
        assert stream.closed is True
        assert client._active_requests == 0
        assert transport.stream_closed_when_transport_closed is True

    asyncio.run(scenario())


def test_response_close_failure_uses_stable_network_error_without_raw_detail() -> None:
    """外层已处理异常不能吞掉真实关闭失败；终态和网络错误按现有合同脱敏。"""

    async def scenario() -> None:
        """让真实异步字节流在关闭终态后抛出契约外普通异常。"""

        close_started = asyncio.Event()
        resume_close = asyncio.Event()
        resume_close.set()
        raw_detail = "sensitive-response-close-detail"
        stream = ControlledResponseStream(
            close_started=close_started,
            resume_close=resume_close,
            close_failure=RuntimeError(raw_detail),
        )
        transport = ControlledResponseTransport(stream)
        emitted: list[DiagnosticEvent] = []
        client = SafeUpstreamJsonClient(
            resolver=_resolver,
            transport=transport,
            diagnostic_emitter=lambda event: emitted.append(event),
        )

        try:
            raise LookupError("handled-caller-failure")
        except LookupError:
            with pytest.raises(SafeUpstreamError) as captured:
                await _post_json_object(
                    client, _UPSTREAM_RUN_URL, {}, policy=_policy(), limits=UpstreamJsonLimits(),
                )
        assert captured.value.reason is SafeUpstreamErrorReason.NETWORK_ERROR
        assert raw_detail not in str(captured.value)
        assert stream.closed is True
        assert client._active_requests == 0
        response_event = next(event for event in emitted if event.event_name == "upstream.http.response")
        assert response_event.status == "failed"
        assert isinstance(response_event.context, Mapping)
        assert response_event.context["failure_stage"] == "response_close"

        await client.aclose()
        assert transport.stream_closed_when_transport_closed is True

    asyncio.run(scenario())


@pytest.mark.parametrize("cancel_phase", ("body", "close"))
def test_cancellation_records_one_response_close_failure_without_replacing_cancel(cancel_phase: str) -> None:
    """正文或关闭阶段首次取消与关闭失败并发时，原取消保持优先，清理异常恰好记录一次。"""

    async def scenario() -> None:
        """冻结正文后取消请求，再让真实关闭失败并检查诊断顺序与异常身份。"""

        body_started = asyncio.Event()
        never_resume_body = asyncio.Event()
        close_started = asyncio.Event()
        resume_close = asyncio.Event()
        close_failure = RuntimeError("response-close-secret-invalid")
        stream = ControlledResponseStream(
            body_started=body_started,
            resume_body=never_resume_body if cancel_phase == "body" else None,
            close_started=close_started,
            resume_close=resume_close,
            close_failure=close_failure,
        )
        emitted: list[DiagnosticEvent] = []
        client = SafeUpstreamJsonClient(
            resolver=_resolver,
            transport=ControlledResponseTransport(stream),
            diagnostic_emitter=lambda event: emitted.append(event),
        )
        request_task = asyncio.create_task(
            _post_json_object(
                client,
                _UPSTREAM_RUN_URL,
                {},
                policy=_policy(),
                limits=UpstreamJsonLimits(),
            )
        )
        await (body_started if cancel_phase == "body" else close_started).wait()
        request_task.cancel("body-cancel-primary")
        await close_started.wait()
        resume_close.set()

        with pytest.raises(asyncio.CancelledError) as captured:
            await request_task
        assert captured.value.args == ("body-cancel-primary",)
        internal_failures = [event for event in emitted if event.event_name == "internal.failure"]
        assert len(internal_failures) == 1
        assert isinstance(internal_failures[0].context, Mapping)
        assert internal_failures[0].context["failure_stage"] == "response_close"
        assert internal_failures[0].exception == exception_diagnostic_from_exception(close_failure)
        response_event = next(event for event in emitted if event.event_name == "upstream.http.response")
        assert response_event.status == "cancelled"
        assert isinstance(response_event.context, Mapping)
        assert response_event.context["failure_stage"] == "cancelled"
        await client.aclose()

    asyncio.run(scenario())


@pytest.mark.parametrize("close_fails", (False, True))
@pytest.mark.parametrize(
    ("status", "body", "reason"),
    (
        (302, b"{}", SafeUpstreamErrorReason.REDIRECT_DENIED),
        (200, b"x" * 33, SafeUpstreamErrorReason.RESPONSE_TOO_LARGE),
        (200, b"{", SafeUpstreamErrorReason.RESPONSE_JSON_INVALID),
        (422, b'{"error":"rejected"}', None),
        (200, b"{}", None),
    ),
    ids=("redirect", "oversized", "invalid-json", "http-error", "success"),
)
def test_response_cleanup_keeps_business_failure_and_http_status(
    status: int, body: bytes, reason: SafeUpstreamErrorReason | None, close_fails: bool,
) -> None:
    """真实 HTTPX 自动/显式关闭不覆盖先前失败，成功路径的关闭错误保留已知状态。"""
    async def scenario() -> None:
        failure = RuntimeError("synthetic-close-failure")
        emitted: list[DiagnosticEvent] = []
        close_count = 0

        class Stream(httpx2.AsyncByteStream):
            async def __aiter__(self) -> AsyncIterator[bytes]:
                yield body

            async def aclose(self) -> None:
                nonlocal close_count
                close_count += 1
                if close_fails:
                    raise failure

        client = SafeUpstreamJsonClient(
            resolver=_resolver,
            transport=httpx2.MockTransport(
                lambda _request: httpx2.Response(status, headers={"Content-Type": "application/json"}, stream=Stream())
            ),
            diagnostic_emitter=lambda event: emitted.append(event),
        )
        primary: SafeUpstreamError | None = None
        try:
            response = await _post_json_object(
                client, _UPSTREAM_RUN_URL, {}, policy=_policy(), limits=UpstreamJsonLimits(success_response_bytes=32),
            )
            assert response.data == {} and status == 200 and not close_fails
        except SafeUpstreamError as exc:
            primary = exc
            assert exc.http_status == status
            if reason is not None:
                assert exc.reason is reason
            elif status == 422:
                assert isinstance(exc, SafeUpstreamHttpStatusError)
                assert exc.response_data == {"error": "rejected"}
            else:
                assert close_fails and exc.reason is SafeUpstreamErrorReason.NETWORK_ERROR
        finally:
            assert client._active_requests == 0
            await client.aclose()
        assert close_count == 1
        responses = [event for event in emitted if event.event_name == "upstream.http.response"]
        assert len(responses) == 1
        assert responses[0].exception == (None if primary is None else exception_diagnostic_from_exception(primary))
        secondary = [event for event in emitted if event.event_name == "internal.failure"]
        assert len(secondary) == int(close_fails and (reason is not None or status == 422))
        if secondary:
            assert secondary[0].exception == exception_diagnostic_from_exception(failure)

    asyncio.run(scenario())


@pytest.mark.parametrize("status", (200, 302))
def test_response_cleanup_deadline_reaps_stream_then_releases_request(status: int) -> None:
    """总截止直接终止阻塞关闭；拒绝原因不丢失，终止后才释放计数并关闭共享 transport。"""
    async def scenario() -> None:
        released = asyncio.Event()
        closed = False
        close_cancelled = False
        transport_closed = False
        close_count = 0

        class Stream(httpx2.AsyncByteStream):
            async def __aiter__(self) -> AsyncIterator[bytes]:
                yield b"{}"

            async def aclose(self) -> None:
                nonlocal closed, close_cancelled, close_count
                close_count += 1
                try:
                    await released.wait()
                except asyncio.CancelledError:
                    close_cancelled = True
                    raise
                finally:
                    closed = True

        class Transport(httpx2.AsyncBaseTransport):
            async def handle_async_request(self, request: httpx2.Request) -> httpx2.Response:
                return httpx2.Response(status, headers={"Content-Type": "application/json"}, stream=Stream())

            async def aclose(self) -> None:
                nonlocal transport_closed
                assert closed and client._active_requests == 0
                transport_closed = True

        client = SafeUpstreamJsonClient(resolver=_resolver, transport=Transport())
        task = asyncio.create_task(_post_json_object(
            client, _UPSTREAM_RUN_URL, {}, policy=_policy(), limits=UpstreamJsonLimits(total_deadline_seconds=0.05),
        ))
        try:
            done, _pending = await asyncio.wait({task}, timeout=0.3)
            assert done == {task}
            with pytest.raises(SafeUpstreamError) as caught:
                task.result()
            assert caught.value.reason is (
                SafeUpstreamErrorReason.REDIRECT_DENIED if status == 302 else SafeUpstreamErrorReason.DEADLINE_EXCEEDED
            )
            assert caught.value.http_status == status
        finally:
            released.set()
            await asyncio.gather(task, return_exceptions=True)
            await client.aclose()
        assert closed and close_cancelled and transport_closed and close_count == 1
        assert client._active_requests == 0
        assert not [
            pending for pending in asyncio.all_tasks()
            if pending is not asyncio.current_task() and not pending.done()
        ]

    asyncio.run(scenario())


@pytest.mark.parametrize("primary", (RuntimeError("operation failed"), asyncio.CancelledError("operation cancelled")))
def test_client_context_preserves_primary_when_transport_close_fails(primary: BaseException) -> None:
    """池级关闭失败只追加独立诊断，不替换上下文已有异常或取消。"""
    async def scenario() -> None:
        failure = RuntimeError("synthetic transport close failure")
        emitted: list[DiagnosticEvent] = []

        class Transport(httpx2.MockTransport):
            async def aclose(self) -> None:
                raise failure

        client = SafeUpstreamJsonClient(
            resolver=_resolver, transport=Transport(lambda _request: httpx2.Response(200)),
            diagnostic_emitter=lambda event: emitted.append(event),
        )
        with pytest.raises(type(primary)) as caught:
            async with client:
                raise primary
        assert caught.value is primary and client._closed
        assert len(emitted) == 1 and emitted[0].event_name == "internal.failure"
        evidence = emitted[0].exception
        assert isinstance(evidence, ExceptionDiagnostic)
        assert evidence.exception_type.endswith("SafeUpstreamError")
        assert json.loads(evidence.traceback)["causes"][-1]["exception_type"] == "RuntimeError"
        assert str(failure) not in evidence.traceback

    asyncio.run(scenario())


def test_repeatedly_cancelled_close_waiter_cannot_escape_transport_close() -> None:
    """首次和重复取消都须等待唯一 transport 关闭终态，并只传播第一次取消。"""

    async def scenario() -> None:
        """暂停 transport 关闭、取消首个等待者，再由第二个等待者观察同一终态。"""

        close_started = asyncio.Event()
        resume_close = asyncio.Event()
        transport = _DelayedCloseTransport(close_started, resume_close)
        client = SafeUpstreamJsonClient(
            transport=transport,
        )
        await client.astart()
        first_close = asyncio.create_task(client.aclose())
        await close_started.wait()
        first_close.cancel("first-close-cancel")
        await asyncio.sleep(0)
        assert not first_close.done()
        assert transport.is_closed() is False
        first_close.cancel("second-close-cancel")
        await asyncio.sleep(0)
        assert not first_close.done()
        assert transport.is_closed() is False
        second_close = asyncio.create_task(client.aclose())
        await asyncio.sleep(0)
        assert not second_close.done()
        assert transport.close_count == 1

        resume_close.set()
        with pytest.raises(asyncio.CancelledError) as cancelled:
            await first_close
        assert cancelled.value.args == ("first-close-cancel",)
        await asyncio.wait_for(second_close, timeout=1)
        assert transport.is_closed() is True
        assert transport.close_count == 1
        await client.aclose()
        assert transport.close_count == 1

    asyncio.run(scenario())


def test_ipv4_mapped_metadata_dns_is_denied_by_client_and_readiness_probe() -> None:
    """业务请求与 readiness 必须同源拒绝 DNS 返回的 IPv4-mapped metadata 地址。"""

    async def scenario() -> None:
        """让两个网络边界消费同一映射候选，并断言连接器与传输均不可达。"""

        mapped_metadata = ip_address(_MAPPED_SHARED_IPV6)

        async def mapped_resolver(_host: str, _port: int) -> tuple[Any, ...]:
            """返回命中显式 IPv6 CIDR、但等价 IPv4 属于 metadata 的候选。"""

            return (mapped_metadata,)

        async def forbidden_handler(_request: httpx2.Request) -> httpx2.Response:
            """IP 安全裁决失败后不得到达的 HTTP 传输。"""

            raise AssertionError("mapped metadata 不得进入 HTTP 传输")

        async def forbidden_connector(_host: str, _port: int, _sni: str | None) -> None:
            """IP 安全裁决失败后不得到达的 readiness 连接器。"""

            raise AssertionError("mapped metadata 不得进入 readiness 连接器")

        mapped_networks = parse_allowed_ip_cidrs("::ffff:0:0/96", "allowed_ip_cidrs")
        async with SafeUpstreamJsonClient(
            resolver=mapped_resolver,
            transport=httpx2.MockTransport(forbidden_handler),
        ) as client:
            with pytest.raises(SafeUpstreamError) as request_error:
                await _post_json_object(
                    client,
                    _UPSTREAM_RUN_URL,
                    {},
                    policy=SafeUpstreamPolicy(
                        endpoints=(AllowedUpstreamEndpoint(_UPSTREAM_HOST),),
                        allowed_ip_networks=mapped_networks,
                        allowed_paths=("/api/run",),
                    ),
                    limits=UpstreamJsonLimits(),
                )
            assert request_error.value.reason is SafeUpstreamErrorReason.DNS_ADDRESS_DENIED

        probe = SafeNetworkReachabilityProbe(
            resolver=mapped_resolver,
            connector=forbidden_connector,
        )
        with pytest.raises(SafeUpstreamError) as probe_error:
            await probe.probe(
                SafeNetworkReachabilityTarget(
                    host=_UPSTREAM_HOST,
                    port=80,
                    allowed_ip_networks=mapped_networks,
                    use_tls=False,
                )
            )
        assert probe_error.value.reason is SafeUpstreamErrorReason.DNS_ADDRESS_DENIED

    asyncio.run(scenario())


def test_ip_literal_is_connected_directly_without_dns_or_cidr() -> None:
    """标准 IP 字面量应固定连接自身，并且不得调用 DNS 解析器。"""

    async def forbidden_resolver(_host: str, _port: int) -> tuple[Any, ...]:
        """IP 字面量路径不得调用的解析器。

        参数:
            _host（str）表示不应被解析的 IP host。
            _port（int）表示不应被解析的端口。

        返回:
            tuple[Any, ...]: 本函数固定抛出断言，不产生结果。
        """

        raise AssertionError("IP 字面量不得解析 DNS")

    async def handler(request: httpx2.Request) -> httpx2.Response:
        """确认数值目标与 Host 均保持一致。

        参数:
            request（httpx2.Request）表示直接连接 IP 的测试请求。

        返回:
            httpx2.Response: 合法 JSON object 成功响应。
        """

        assert request.url.host == _ALLOWED_IP
        assert request.headers["host"] == _ALLOWED_IP
        assert "sni_hostname" not in request.extensions
        return httpx2.Response(200, headers={"Content-Type": "application/json"}, json={"ok": True})

    async def scenario() -> None:
        """执行数值 IP 目标调用。"""

        policy = SafeUpstreamPolicy(
            endpoints=(AllowedUpstreamEndpoint(_ALLOWED_IP),),
            allowed_ip_networks=(),
            allowed_paths=("/api/run",),
        )
        async with SafeUpstreamJsonClient(
            resolver=forbidden_resolver,
            transport=httpx2.MockTransport(handler),
        ) as client:
            response = await _post_json_object(
                client,
                _ALLOWED_IP_RUN_URL,
                {},
                policy=policy,
                limits=UpstreamJsonLimits(),
            )
        assert response.status_code == 200
        assert response.data == {"ok": True}

    asyncio.run(scenario())


@pytest.mark.parametrize("mode", ["missing_cidr", "resolver_error", "empty", "wrong_type", "metadata"])
def test_dns_failures_are_deterministic_and_never_reach_transport(mode: str) -> None:
    """缺 CIDR、解析异常、空结果、错误类型和 metadata 候选必须稳定失败关闭。

    参数:
        mode（str）表示参数化的 DNS 失败形态。
    """

    async def resolver(_host: str, _port: int) -> tuple[Any, ...]:
        """按测试模式返回异常 DNS 结果。

        参数:
            _host（str）表示待解析域名，本替身不使用具体值。
            _port（int）表示待解析端口，本替身不使用具体值。

        返回:
            tuple[Any, ...]: 空、错误类型或 metadata 地址序列；异常模式直接抛错。
        """

        if mode == "resolver_error":
            raise OSError("unit dns failure")
        if mode == "empty":
            return ()
        if mode == "wrong_type":
            return ("not-an-address",)
        return (ip_address(_METADATA_IP),)

    async def forbidden_handler(_request: httpx2.Request) -> httpx2.Response:
        """DNS 门禁失败后不应到达的传输 handler。

        参数:
            _request（httpx2.Request）表示不应到达本层的请求。

        返回:
            httpx2.Response: 本函数固定抛出断言，不产生正常响应。
        """

        raise AssertionError("DNS 门禁失败不得进入传输")

    async def scenario() -> None:
        """执行单个 DNS 失败模式。"""

        cidrs: object = None if mode == "missing_cidr" else _ALLOWED_NETWORK
        if mode == "metadata":
            cidrs = _METADATA_IP + "/32"
        async with SafeUpstreamJsonClient(
            resolver=resolver,
            transport=httpx2.MockTransport(forbidden_handler),
        ) as client:
            with pytest.raises(SafeUpstreamError) as captured:
                await _post_json_object(
                    client,
                    _UPSTREAM_RUN_URL,
                    {},
                    policy=_policy(cidrs=cidrs),
                    limits=UpstreamJsonLimits(),
                )
            expected = (
                SafeUpstreamErrorReason.DNS_ADDRESS_DENIED
                if mode in {"missing_cidr", "metadata"}
                else SafeUpstreamErrorReason.DNS_RESOLUTION_FAILED
            )
            assert captured.value.reason is expected

    asyncio.run(scenario())


def test_network_exception_is_mapped_and_response_contract_rejects_malformed_parameters() -> None:
    """传输异常必须脱敏映射，JSON Content-Type 的无等号参数与重复 charset 必须拒绝。"""

    response_index = 0

    async def handler(request: httpx2.Request) -> httpx2.Response:
        """首次抛网络错误，后两次返回格式错误的媒体类型参数。

        参数:
            request（httpx2.Request）表示安全客户端构造的请求。

        返回:
            httpx2.Response: 参数非法的 JSON 响应；首次调用固定抛错。
        """

        nonlocal response_index
        response_index += 1
        if response_index == 1:
            raise httpx2.ConnectError("unit connect failure", request=request)
        content_type = (
            "application/json; broken" if response_index == 2 else "application/json; charset=utf-8; charset=utf-8"
        )
        return httpx2.Response(200, headers={"Content-Type": content_type}, content=b"{}")

    async def scenario() -> None:
        """依次执行网络错误和两种媒体类型参数错误。"""

        async with SafeUpstreamJsonClient(
            resolver=_resolver,
            transport=httpx2.MockTransport(handler),
        ) as client:
            expected_reasons = (
                SafeUpstreamErrorReason.NETWORK_ERROR,
                SafeUpstreamErrorReason.RESPONSE_CONTENT_TYPE_INVALID,
                SafeUpstreamErrorReason.RESPONSE_CONTENT_TYPE_INVALID,
            )
            for expected_reason in expected_reasons:
                with pytest.raises(SafeUpstreamError) as captured:
                    await _post_json_object(
                        client,
                        _UPSTREAM_RUN_URL,
                        {},
                        policy=_policy(),
                        limits=UpstreamJsonLimits(),
                    )
                assert captured.value.reason is expected_reason

    asyncio.run(scenario())


def test_default_resolver_deduplicates_supported_addresses_and_rejects_unknown_family(monkeypatch: Any) -> None:
    """默认解析器应去重 IPv4/IPv6，并对未知地址族失败关闭。

    参数:
        monkeypatch（Any）表示 pytest 属性替换 fixture，用于注入确定性 getaddrinfo 结果。
    """

    class _Loop:
        """提供测试 getaddrinfo 记录的事件循环替身。"""

        def __init__(self, records: list[tuple[Any, ...]]) -> None:
            """初始化记录集合。

            参数:
                records（list[tuple[Any, ...]]）表示待返回的 getaddrinfo 记录。
            """

            self.records = records

        async def getaddrinfo(self, *args: object, **kwargs: object) -> list[tuple[Any, ...]]:
            """返回预设解析记录。

            参数:
                args（object）表示默认解析器传入的位置参数。
                kwargs（object）表示默认解析器传入的地址族与 socket 类型。

            返回:
                list[tuple[Any, ...]]: 预设 getaddrinfo 记录。
            """

            _ = (args, kwargs)
            return self.records

    async def scenario() -> None:
        """验证去重成功和未知地址族拒绝。"""

        supported = _Loop(
            [
                (socket.AF_INET, 0, 0, "", (_ALLOWED_IP, 80)),
                (socket.AF_INET, 0, 0, "", (_ALLOWED_IP, 80)),
                (socket.AF_INET6, 0, 0, "", ("2001:" + "db8::8", 80, 0, 0)),
            ]
        )
        monkeypatch.setattr(asyncio, "get_running_loop", lambda: supported)
        addresses = await safe_network_module.resolve_network_target(_UPSTREAM_HOST, 80)
        assert tuple(item.compressed for item in addresses) == (_ALLOWED_IP, "2001:" + "db8::8")

        unsupported = _Loop([(9999, 0, 0, "", (_ALLOWED_IP, 80))])
        monkeypatch.setattr(asyncio, "get_running_loop", lambda: unsupported)
        with pytest.raises(ValueError, match="地址族"):
            await safe_network_module.resolve_network_target(_UPSTREAM_HOST, 80)

    asyncio.run(scenario())


@pytest.mark.parametrize(
    "host",
    [
        " upstream.invalid",
        "upstream.invalid.",
        "a" * 254,
        "-bad.invalid",
        "bad_.invalid",
        "bad\udcff.invalid",
    ],
)
def test_host_normalization_rejects_whitespace_trailing_dot_length_label_and_idna(host: str) -> None:
    """host 规范化必须拒绝空白、尾点、超长、非法标签字符和非法 IDNA。

    参数:
        host（str）表示参数化的非法 host 文本。
    """

    with pytest.raises(ValueError):
        AllowedUpstreamEndpoint(host)


@pytest.mark.parametrize(
    "url",
    [
        " http://upstream.invalid/api/run",
        "http://upstream.invalid:99999/api/run",
    ],
)
def test_url_rejects_surrounding_space_and_invalid_port(url: str) -> None:
    """URL 首尾空白和越界端口必须映射为统一 INVALID_URL。

    参数:
        url（str）表示参数化的结构非法 URL。
    """

    async def scenario() -> None:
        """执行 URL 结构失败场景。"""

        async with SafeUpstreamJsonClient(
            resolver=_resolver,
            transport=httpx2.MockTransport(lambda _request: httpx2.Response(200)),
        ) as client:
            with pytest.raises(SafeUpstreamError) as captured:
                await _post_json_object(client, url, {}, policy=_policy(), limits=UpstreamJsonLimits())
            assert captured.value.reason is SafeUpstreamErrorReason.INVALID_URL

    asyncio.run(scenario())


@pytest.mark.parametrize(
    "url",
    (
        synthetic_http_url("@upstream.invalid", "/simple"),
        "http://upstream.invalid/simple?",
        "http://upstream.invalid/simple#",
        "http://upstream.invalid/simple\\mirror",
        "http://upstream.invalid/simple\tmirror",
        "http://upstream.invalid:/simple",
        "file://upstream.invalid/simple",
    ),
)
def test_uncredentialed_http_url_rejects_empty_userinfo_and_ambiguous_delimiters(url: str) -> None:
    """共享 URL 结构真源必须拒绝空 userinfo、空查询标记、空端口、歧义字符和非 HTTP 协议。

    参数:
        url（str）表示不应进入业务出站或包仓库构建参数的歧义 URL。
    """

    with pytest.raises(ValueError) as captured:
        validate_uncredentialed_http_url(url, "UPSTREAM_URL")

    assert url not in str(captured.value)


def test_uncredentialed_http_url_accepts_path_without_applying_business_allowlist() -> None:
    """共享结构校验允许普通仓库 path，且不代替业务出站的 host allowlist。"""

    url = "https://packages.example.invalid/repository/simple/"

    assert validate_uncredentialed_http_url(url, "PACKAGE_INDEX") == url


def test_reachability_probe_reuses_dns_cidr_pinning_and_original_tls_name() -> None:
    """readiness 探测必须连接已批准 IP，并把原始域名用于 TLS 主机校验。"""

    connections: list[tuple[str, int, str | None]] = []

    async def connector(host: str, port: int, tls_server_name: str | None) -> None:
        """记录探测连接参数，不访问真实网络。"""

        connections.append((host, port, tls_server_name))

    async def scenario() -> None:
        """执行一次 HTTPS 固定 IP 可达性探测。"""

        probe = SafeNetworkReachabilityProbe(
            resolver=_resolver,
            connector=connector,
        )
        try:
            await probe.probe(
                SafeNetworkReachabilityTarget(
                    host=_UPSTREAM_HOST,
                    port=443,
                    allowed_ip_networks=(ip_network(_ALLOWED_NETWORK),),
                    use_tls=True,
                ),
            )
        finally:
            await probe.aclose()

    asyncio.run(scenario())
    assert connections == [(_ALLOWED_IP, 443, _UPSTREAM_HOST)]


def test_reachability_probe_rejects_entire_dns_set_when_one_candidate_is_outside_networks() -> None:
    """独立探针必须对 DNS 全候选执行 all-of 网段裁决，异常候选存在时不得建立连接。"""

    connections: list[str] = []

    async def mixed_resolver(_host: str, _port: int) -> tuple[Any, ...]:
        """返回一个已准入地址和一个越界地址。"""

        return ip_address(_ALLOWED_IP), ip_address(_OUTSIDE_IP)

    async def connector(host: str, _port: int, _tls_server_name: str | None) -> None:
        """记录任何越过 DNS 全候选门禁的连接。"""

        connections.append(host)

    async def scenario() -> None:
        """执行混合 DNS 候选的失败关闭探测。"""

        probe = SafeNetworkReachabilityProbe(
            resolver=mixed_resolver,
            connector=connector,
        )
        try:
            with pytest.raises(SafeUpstreamError) as captured:
                await probe.probe(
                    SafeNetworkReachabilityTarget(
                        host=_UPSTREAM_HOST,
                        port=4317,
                        allowed_ip_networks=(ip_network(_ALLOWED_NETWORK),),
                        use_tls=False,
                    )
                )
            assert captured.value.reason is SafeUpstreamErrorReason.DNS_ADDRESS_DENIED
        finally:
            await probe.aclose()

    asyncio.run(scenario())
    assert connections == []


@pytest.mark.parametrize("deadline", (0.0, float("nan"), 31.0))
def test_reachability_probe_rejects_non_finite_or_out_of_range_deadline(deadline: float) -> None:
    """readiness 总时限必须是 30 秒内的有限正数。"""

    async def scenario() -> None:
        """执行非法探测时限场景。"""

        probe = SafeNetworkReachabilityProbe(
            resolver=_resolver,
        )
        try:
            with pytest.raises(SafeUpstreamError) as captured:
                await probe.probe(
                    SafeNetworkReachabilityTarget(
                        host=_UPSTREAM_HOST,
                        port=4317,
                        allowed_ip_networks=(ip_network(_ALLOWED_NETWORK),),
                        use_tls=False,
                    ),
                    deadline_seconds=deadline,
                )
            assert captured.value.reason is SafeUpstreamErrorReason.INVALID_POLICY
        finally:
            await probe.aclose()

    asyncio.run(scenario())


@pytest.mark.parametrize(
    "connector_error, expected_reason",
    (
        (OSError("unreachable"), SafeUpstreamErrorReason.NETWORK_ERROR),
        (ValueError("tls-invalid"), SafeUpstreamErrorReason.NETWORK_ERROR),
    ),
)
def test_reachability_probe_maps_connector_failures_to_redacted_network_error(
    connector_error: Exception,
    expected_reason: SafeUpstreamErrorReason,
) -> None:
    """TCP/TLS 连接失败不得回显目标或底层异常。"""

    async def connector(_host: str, _port: int, _tls_server_name: str | None) -> None:
        """抛出参数化底层连接异常。"""

        raise connector_error

    async def scenario() -> None:
        """执行连接失败探测。"""

        probe = SafeNetworkReachabilityProbe(
            resolver=_resolver,
            connector=connector,
        )
        try:
            with pytest.raises(SafeUpstreamError) as captured:
                await probe.probe(
                    SafeNetworkReachabilityTarget(
                        host=_UPSTREAM_HOST,
                        port=4317,
                        allowed_ip_networks=(ip_network(_ALLOWED_NETWORK),),
                        use_tls=False,
                    ),
                )
            assert captured.value.reason is expected_reason
            assert _UPSTREAM_HOST not in str(captured.value)
        finally:
            await probe.aclose()

    asyncio.run(scenario())


@pytest.mark.parametrize("delay_phase", ("pending", "dns-sync", "connector-sync"))
def test_reachability_probe_applies_total_deadline_and_closed_probe_boundary(
    delay_phase: str, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """等待或同步跨过总截止均须失败；过期 DNS 不派发连接，关闭后的探针不得再次使用。"""

    clock = [0.0]
    connections: list[str] = []

    async def resolver(host: str, port: int) -> tuple[Any, ...]:
        """返回可信地址，按场景模拟 DNS 同步收尾超过总截止。"""

        if delay_phase == "dns-sync":
            clock[0] += 2.0
        return await _resolver(host, port)

    async def connector(host: str, _port: int, _tls_server_name: str | None) -> None:
        """推进时钟并保留真实 timeout 取消，不引入实际等待。"""

        connections.append(host)
        if delay_phase != "dns-sync":
            clock[0] += 2.0
        if delay_phase == "pending":
            await asyncio.Event().wait()

    async def scenario() -> None:
        """依次验证 deadline 和关闭后调用。"""

        loop = asyncio.get_running_loop()
        clock[0] = loop.time()
        monkeypatch.setattr(loop, "time", lambda: clock[0])
        probe = SafeNetworkReachabilityProbe(
            resolver=resolver,
            connector=connector,
        )
        target = SafeNetworkReachabilityTarget(
            host=_UPSTREAM_HOST,
            port=4317,
            allowed_ip_networks=(ip_network(_ALLOWED_NETWORK),),
            use_tls=False,
        )
        with pytest.raises(SafeUpstreamError) as timed_out:
            await probe.probe(
                target,
                deadline_seconds=1.0,
            )
        assert timed_out.value.reason is SafeUpstreamErrorReason.DEADLINE_EXCEEDED
        assert connections == ([] if delay_phase == "dns-sync" else [_ALLOWED_IP])
        await probe.aclose()
        with pytest.raises(SafeUpstreamError) as closed:
            await probe.probe(target)
        assert closed.value.reason is SafeUpstreamErrorReason.CLIENT_CLOSED

    asyncio.run(scenario())


def test_reachability_probe_does_not_create_httpx_pool(monkeypatch: pytest.MonkeyPatch) -> None:
    """独立 TCP 探针即使执行真实裁决路径也不得构造 HTTP 客户端或连接池。"""

    async def connector(_host: str, _port: int, _tls_server_name: str | None) -> None:
        """模拟 gRPC 风格 TCP 端点连接成功。"""

    def forbidden_http_client(*_args: object, **_kwargs: object) -> object:
        """在 readiness 错误触发 HTTP 客户端创建时立即暴露回归。"""

        raise AssertionError("readiness 不得创建 httpx2.AsyncClient")

    monkeypatch.setattr(httpx2, "AsyncClient", forbidden_http_client)

    async def scenario() -> None:
        """以非 HTTP 的 4317/TCP 目标执行探测。"""

        probe = SafeNetworkReachabilityProbe(resolver=_resolver, connector=connector)
        await probe.probe(
            SafeNetworkReachabilityTarget(
                host=_UPSTREAM_HOST,
                port=4317,
                allowed_ip_networks=(ip_network(_ALLOWED_NETWORK),),
                use_tls=False,
            )
        )
        await probe.aclose()

    asyncio.run(scenario())
