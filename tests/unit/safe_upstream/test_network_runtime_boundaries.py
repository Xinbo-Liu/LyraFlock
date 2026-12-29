"""URL 出站安全关键边界的负向回归测试。

本模块只验证可被不可信配置、扩展实现、DNS/网络结果或公开 HTTP 响应触发的
安全行为；断言稳定原因码、脱敏错误或不产生请求的效果，不绕过生产入口只追求行号。
"""

from __future__ import annotations

import asyncio
import json
import ssl
from collections.abc import Mapping
from ipaddress import ip_network
from types import SimpleNamespace
from typing import Any
from urllib.parse import urlsplit

import httpx2
import pytest

from agent_contracts.observability.diagnostics import DiagnosticEvent
from app.infrastructure.upstream_readiness import (
    OptionalUpstreamProbeTarget,
    OptionalUpstreamReadinessService,
)
from safe_upstream import (
    AllowedUpstreamEndpoint,
    AllowedUpstreamHost,
    IpNetwork,
    SafeNetworkReachabilityProbe,
    SafeNetworkReachabilityTarget,
    SafeUpstreamError,
    SafeUpstreamErrorReason,
    SafeUpstreamJsonClient,
    SafeUpstreamJsonResponse,
    SafeUpstreamPolicy,
    SensitiveRequestHeaders,
    UpstreamDiagnosticContext,
    UpstreamJsonLimits,
    decode_strict_json_object,
    parse_allowed_ip_cidrs,
)
from safe_upstream import _addressing as safe_addressing_module
from safe_upstream import _network as safe_network_module
from safe_upstream import client as safe_client_module
from safe_upstream import url_policy as url_policy_module
from safe_upstream._body import is_json_content_type
from safe_upstream.url_policy import (
    normalize_allowed_upstream_url,
    parse_allowed_upstream_hosts,
    parse_ambiguous_ipv4_literal,
    url_uses_domain,
    validate_allowed_upstream_url,
)
from tests.negative_boundary_test_support import construct_untrusted as _construct_untrusted
from tests.security_value_test_support import synthetic_http_url

_RECOGNITION_HOST = "recognition.invalid"
_RECOGNITION_BASE_URL = "http://recognition.invalid/base"
_TEST_NETWORK = "192.0.2.0/24"
_MAPPED_SHARED_IPV6 = "::ffff:6464:64c8"


def _parsed_networks() -> tuple[IpNetwork, ...]:
    """返回安全客户端测试共用的已解析网段。

    返回:
        tuple[IpNetwork, ...]: 返回安全客户端测试共用的已解析网段。
    """

    return parse_allowed_ip_cidrs((_TEST_NETWORK,), "allowed_ip_cidrs")


class _PlainProbe:
    """只实现探测和关闭、不需要启动的 readiness 替身。"""

    def __init__(self) -> None:
        """初始化无需启动的探测替身及其探测、关闭计数。"""

        self.probe_calls = 0
        self.close_calls = 0

    async def probe(
        self,
        target: SafeNetworkReachabilityTarget,
        *,
        deadline_seconds: float = 3.0,
    ) -> None:
        """记录一次受控目标探测。

        参数:
            target（SafeNetworkReachabilityTarget）表示探针收到且必须保持传输中立的网络可达性目标。
            deadline_seconds（float）表示本次探测允许消耗的总时限秒数。
        """

        assert target.host == _RECOGNITION_HOST
        assert deadline_seconds == 2.0
        self.probe_calls += 1

    async def aclose(self) -> None:
        """记录关闭次数。"""

        self.close_calls += 1


class _StartableProbe(_PlainProbe):
    """同时实现启动端口的 readiness 替身。"""

    def __init__(self) -> None:
        """在普通探测计数之外初始化可启动探针的启动计数。"""

        super().__init__()
        self.start_calls = 0

    async def astart(self) -> None:
        """记录唯一启动。"""

        self.start_calls += 1


class _FailingCloseProbe(_PlainProbe):
    """在关闭时注入代码异常的 readiness 替身。"""

    async def aclose(self) -> None:
        """抛出固定异常，验证资源失败聚合语义。"""

        raise RuntimeError("injected-close-failure")


def test_sensitive_headers_reject_every_ambiguous_or_unbounded_shape() -> None:
    """敏感头必须在进入 transport 前阻断数量、名称、值、重复、越权与总字节越界。"""

    with pytest.raises(ValueError, match="数量"):
        SensitiveRequestHeaders({f"X-Unit-{index}": "v" for index in range(9)})
    with pytest.raises(ValueError, match="名称非法"):
        SensitiveRequestHeaders({1: "value"})
    with pytest.raises(ValueError, match="非空文本"):
        SensitiveRequestHeaders({"X-Unit-Key": ""})
    with pytest.raises(ValueError, match="名称重复"):
        SensitiveRequestHeaders({"X-Unit-Key": "first", "x-unit-key": "second"})
    with pytest.raises(ValueError, match="固定边界"):
        SensitiveRequestHeaders({"Host": "forbidden"})
    with pytest.raises(ValueError, match="控制字符"):
        SensitiveRequestHeaders({"Authorization": "value" + "\nInjected"})
    with pytest.raises(ValueError, match="总大小"):
        SensitiveRequestHeaders({"X-Unit-Key": "x" * (8 * 1024)})
    combined = {"Authorization": "x" * 5000, "X-Unit-Key": "y" * 5000}
    with pytest.raises(ValueError, match="总大小"):
        SensitiveRequestHeaders(combined)
    assert dict(SensitiveRequestHeaders(combined, max_total_bytes=32768).items()) == combined
    with pytest.raises(ValueError, match="单个"):
        SensitiveRequestHeaders({"X-Unit-Key": "x" * 8193}, max_total_bytes=32768)


def test_network_reachability_target_rejects_mutable_or_ambiguous_policy_values() -> None:
    """readiness 目标必须使用规范 host、明确端口、不可变且非 /0 的网段闭集。"""

    network = ip_network(_TEST_NETWORK)
    with pytest.raises(ValueError, match="host 必须是字符串"):
        _construct_untrusted(SafeNetworkReachabilityTarget, 1, 443, (network,), True)
    with pytest.raises(ValueError, match="规范化"):
        SafeNetworkReachabilityTarget("Example.INVALID", 443, (network,), True)
    with pytest.raises(ValueError, match="1..65535"):
        _construct_untrusted(SafeNetworkReachabilityTarget, _RECOGNITION_HOST, True, (network,), True)
    with pytest.raises(ValueError, match="不可变元组"):
        _construct_untrusted(
            SafeNetworkReachabilityTarget,
            _RECOGNITION_HOST,
            443,
            [network],
            True,
        )
    with pytest.raises(ValueError, match="不得重复"):
        SafeNetworkReachabilityTarget(_RECOGNITION_HOST, 443, (network, network), True)
    with pytest.raises(ValueError, match="已解析 network"):
        _construct_untrusted(
            SafeNetworkReachabilityTarget,
            _RECOGNITION_HOST,
            443,
            ("192.0.2.0/24",),
            True,
        )
    with pytest.raises(ValueError, match="/0"):
        SafeNetworkReachabilityTarget(_RECOGNITION_HOST, 443, (ip_network("0.0.0.0/0"),), True)
    with pytest.raises(ValueError, match="域名目标"):
        SafeNetworkReachabilityTarget(_RECOGNITION_HOST, 443, (), True)

    literal_target = SafeNetworkReachabilityTarget("192.0.2.8", 80, (), False)
    assert literal_target.host == "192.0.2.8"
    with pytest.raises(ValueError, match="use_tls"):
        _construct_untrusted(SafeNetworkReachabilityTarget, "192.0.2.8", 80, (), 1)


@pytest.mark.anyio
async def test_closed_or_wrongly_typed_network_boundaries_fail_before_network_use() -> None:
    """已关闭客户端和错误目标类型必须以稳定原因失败，不创建连接。"""

    client = SafeUpstreamJsonClient()
    await client.aclose()
    with pytest.raises(SafeUpstreamError) as closed_error:
        await client.astart()
    assert closed_error.value.reason is SafeUpstreamErrorReason.CLIENT_CLOSED

    probe = SafeNetworkReachabilityProbe()
    with pytest.raises(SafeUpstreamError) as target_error:
        await probe.probe(object())
    assert target_error.value.reason is SafeUpstreamErrorReason.INVALID_POLICY


@pytest.mark.anyio
async def test_network_probe_rejects_empty_or_wrongly_typed_dns_candidates_and_accepts_safe_literal() -> None:
    """readiness 探针必须阻断空/非 IP 候选，IP 字面量则直接固定且不触发 DNS。"""

    connections: list[tuple[str, int, str | None]] = []

    async def _connector(host: str, port: int, tls_server_name: str | None) -> None:
        """记录固定 IP 连接参数且不访问网络。"""

        connections.append((host, port, tls_server_name))

    async def _empty_resolver(_host: str, _port: int) -> tuple[object, ...]:
        """返回空 DNS 候选集。"""

        return ()

    async def _invalid_resolver(_host: str, _port: int) -> tuple[object, ...]:
        """返回错误类型的 DNS 候选。"""

        return ("192.0.2.8",)

    async def _failing_resolver(_host: str, _port: int) -> tuple[object, ...]:
        """模拟操作系统 DNS 解析失败。"""

        raise OSError("injected-dns-failure")

    domain_target = SafeNetworkReachabilityTarget(_RECOGNITION_HOST, 443, _parsed_networks(), True)
    for resolver in (_empty_resolver, _invalid_resolver, _failing_resolver):
        probe = SafeNetworkReachabilityProbe(resolver=resolver, connector=_connector)
        with pytest.raises(SafeUpstreamError) as error:
            await probe.probe(domain_target)
        assert error.value.reason is SafeUpstreamErrorReason.DNS_RESOLUTION_FAILED
    literal_probe = SafeNetworkReachabilityProbe(resolver=_empty_resolver, connector=_connector)
    await literal_probe.probe(SafeNetworkReachabilityTarget("192.0.2.8", 80, (), False))
    assert connections == [("192.0.2.8", 80, None)]


def test_safe_client_parsers_reject_invalid_url_long_host_and_non_text_json() -> None:
    """安全客户端的 URL、host、端口、JSON 与媒体类型解析器必须保留失败关闭语义。"""

    policy = SafeUpstreamPolicy(
        endpoints=(AllowedUpstreamEndpoint("upstream.invalid"),),
        allowed_ip_networks=_parsed_networks(),
        allowed_paths=("/api",),
    )
    with pytest.raises(SafeUpstreamError) as invalid_url:
        safe_client_module._validate_url("ftp://upstream.invalid:21/api", policy)
    assert invalid_url.value.reason is SafeUpstreamErrorReason.INVALID_URL
    with pytest.raises(ValueError, match="host 长度"):
        safe_addressing_module._normalize_host(".".join(["a" * 63 for _ in range(4)]))
    assert safe_addressing_module._effective_port(urlsplit("http://upstream.invalid:8080/api")) == 8080
    with pytest.raises(ValueError, match="输入必须是文本"):
        decode_strict_json_object(1)
    assert is_json_content_type("application/json; profile=unit")


@pytest.mark.anyio
async def test_default_network_connector_preserves_fixed_ip_and_original_tls_name(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """默认连接器必须连接已固定 IP，同时使用原域名完成 TLS 主机校验。"""

    calls: list[dict[str, object]] = []

    class _Writer:
        """记录有序关闭的连接 writer 替身。"""

        def __init__(self) -> None:
            self.closed = False
            self.waited = False

        def close(self) -> None:
            """记录同步关闭请求。"""

            self.closed = True

        async def wait_closed(self) -> None:
            """记录等待关闭完成。"""

            self.waited = True

    writer = _Writer()
    tls_context = object()

    async def _open_connection(**kwargs: object) -> tuple[object, _Writer]:
        """记录事件循环直连参数而不创建 socket。"""

        calls.append(dict(kwargs))
        return object(), writer

    monkeypatch.setattr(ssl, "create_default_context", lambda: tls_context)
    monkeypatch.setattr(asyncio, "open_connection", _open_connection)

    await safe_network_module.connect_fixed_network_target("192.0.2.8", 443, "upstream.invalid")

    assert calls == [
        {
            "host": "192.0.2.8",
            "port": 443,
            "ssl": tls_context,
            "server_hostname": "upstream.invalid",
        }
    ]
    assert writer.closed is True
    assert writer.waited is True


def test_url_policy_rejects_parser_edge_cases_and_ambiguous_ip_forms(monkeypatch: pytest.MonkeyPatch) -> None:
    """URL 静态准入必须阻断空 host、0 端口、重复项、歧义 IP 与特殊地址。"""

    with pytest.raises(ValueError, match="非法 host"):
        parse_allowed_upstream_hosts(":", "allowed_hosts")
    with pytest.raises(ValueError, match="非法端口"):
        parse_allowed_upstream_hosts("upstream.invalid:0", "allowed_hosts")
    with pytest.raises(ValueError, match="重复"):
        parse_allowed_upstream_hosts("Upstream.invalid,upstream.invalid", "allowed_hosts")
    with pytest.raises(ValueError, match="非标准 IP"):
        parse_allowed_upstream_hosts("127.1", "allowed_hosts")
    with pytest.raises(ValueError, match="metadata"):
        parse_allowed_upstream_hosts("0.0.0.0", "allowed_hosts")
    with pytest.raises(ValueError, match="metadata"):
        parse_allowed_upstream_hosts(f"[{_MAPPED_SHARED_IPV6}]:80", "allowed_hosts")
    with pytest.raises(ValueError, match="metadata"):
        validate_allowed_upstream_url(
            synthetic_http_url(f"[{_MAPPED_SHARED_IPV6}]", "/api"),
            (AllowedUpstreamHost(_MAPPED_SHARED_IPV6),),
            "endpoint",
        )
    assert parse_allowed_upstream_hosts("192.0.2.8", "allowed_hosts") == (AllowedUpstreamHost("192.0.2.8"),)

    allowed = (AllowedUpstreamHost("upstream.invalid", 0),)
    with pytest.raises(ValueError, match="端口非法"):
        validate_allowed_upstream_url("http://upstream.invalid:0/api", allowed, "endpoint")
    assert url_uses_domain("not-a-url") is True
    assert parse_ambiguous_ipv4_literal("1.2.3.4.5") is None
    assert parse_ambiguous_ipv4_literal("256.1.1") is None

    safe_allowed = (AllowedUpstreamHost("upstream.invalid"),)
    monkeypatch.setattr(
        url_policy_module,
        "urlsplit",
        lambda _value: SimpleNamespace(
            scheme="http",
            netloc="upstream.invalid",
            username=None,
            password=None,
            hostname=None,
            port=None,
            path="/api",
        ),
    )
    with pytest.raises(ValueError, match="缺少 host"):
        normalize_allowed_upstream_url("http://upstream.invalid/api", safe_allowed, "endpoint")


def test_url_policy_rejects_wrong_container_unsafe_entry_and_unlisted_targets() -> None:
    """allowlist 与 URL 入口不得接受错误容器、路径项、非 HTTP 目标或未登记 origin。"""

    assert parse_allowed_upstream_hosts(None, "allowed_hosts") == ()
    with pytest.raises(ValueError, match="逗号分隔"):
        parse_allowed_upstream_hosts({"upstream.invalid"}, "allowed_hosts")
    with pytest.raises(ValueError, match="host 或 host:port"):
        parse_allowed_upstream_hosts("upstream.invalid/api", "allowed_hosts")
    with pytest.raises(ValueError, match="非法端口"):
        parse_allowed_upstream_hosts("upstream.invalid:not-a-port", "allowed_hosts")

    allowed = (AllowedUpstreamHost("upstream.invalid"),)
    with pytest.raises(ValueError, match=r"HTTP\(S\)"):
        validate_allowed_upstream_url("ftp://upstream.invalid/api", allowed, "endpoint")
    with pytest.raises(ValueError, match="用户名"):
        validate_allowed_upstream_url(
            synthetic_http_url("user@upstream.invalid", "/api"),
            allowed,
            "endpoint",
        )
    with pytest.raises(ValueError, match="缺少 host"):
        validate_allowed_upstream_url(synthetic_http_url(":80", "/api"), allowed, "endpoint")
    with pytest.raises(ValueError, match="未命中"):
        validate_allowed_upstream_url("http://other.invalid/api", allowed, "endpoint")
    with pytest.raises(ValueError, match="端口非法"):
        validate_allowed_upstream_url("http://upstream.invalid:not-a-port/api", allowed, "endpoint")
    assert (
        url_policy_module.is_allowed_upstream_url(
            "http://upstream.invalid/api",
            allowed,
            "endpoint",
        )
        is True
    )
    assert url_policy_module.is_allowed_upstream_url("not-a-url", allowed, "endpoint") is False
    assert url_uses_domain("http://192.0.2.8/api") is False


def test_url_policy_rejects_invalid_public_argument_types() -> None:
    """公共 URL 校验必须拒绝非法字段定位、非文本 URL、空 URL 与错误 IP 类型。"""

    for field_name in ("", " endpoint", "endpoint\n"):
        with pytest.raises(ValueError, match="字段定位名非法"):
            url_policy_module.validate_uncredentialed_http_url_parts(
                "http://upstream.invalid/api",
                field_name,
            )
    with pytest.raises(ValueError, match="必须是字符串"):
        url_policy_module.validate_uncredentialed_http_url_parts(object(), "endpoint")
    with pytest.raises(ValueError, match="不能为空"):
        url_policy_module.validate_uncredentialed_http_url_parts("", "endpoint")
    with pytest.raises(ValueError, match="IP 类型非法"):
        url_policy_module.require_safe_upstream_ip("192.0.2.8")


@pytest.mark.anyio
async def test_optional_readiness_starts_each_unique_startable_probe_and_rejects_restart() -> None:
    """可选上游只启动唯一且实现启动端口的探针，关闭后禁止重启。"""

    target = SafeNetworkReachabilityTarget(
        _RECOGNITION_HOST,
        443,
        _parsed_networks(),
        True,
    )
    startable = _StartableProbe()
    plain = _PlainProbe()
    service = OptionalUpstreamReadinessService(
        (
            OptionalUpstreamProbeTarget("first", target, startable),
            OptionalUpstreamProbeTarget("second", target, startable),
            OptionalUpstreamProbeTarget("third", target, plain),
        ),
        deadline_seconds=2.0,
    )

    assert service.check_refs == ("first", "second", "third")
    await service.astart()
    assert startable.start_calls == 1
    await service.aclose()
    await service.aclose()
    with pytest.raises(RuntimeError, match="已关闭"):
        await service.astart()

    failing_service = OptionalUpstreamReadinessService(
        (OptionalUpstreamProbeTarget("failing_close", target, _FailingCloseProbe()),),
    )
    with pytest.raises(BaseExceptionGroup, match="资源关闭失败"):
        await failing_service.aclose()


class _DiagnosticEvents(list[DiagnosticEvent]):
    """按原诊断协议收集真实事件，保留顺序供调用结果与释放时机断言。"""

    def __call__(self, event: DiagnosticEvent) -> None:
        """接受协议规定的 event 参数并记录事件，不改变被测业务控制流。"""
        self.append(event)


async def _exchange_call(client: SafeUpstreamJsonClient) -> SafeUpstreamJsonResponse:
    """通过真实共享客户端的公开入口完成一次无真实凭据的合成请求。"""
    return await client.post_json_object(
        "http://upstream.invalid/api/run",
        {"input": "合成通信文本"},
        policy=SafeUpstreamPolicy(
            endpoints=(AllowedUpstreamEndpoint("upstream.invalid", 80),),
            allowed_ip_networks=(ip_network(_TEST_NETWORK),),
            allowed_paths=("/api/run",),
        ),
        limits=UpstreamJsonLimits(),
        diagnostic_context=UpstreamDiagnosticContext("trc_exchange_test", "exchange-test"),
    )


async def _exchange_resolver(_host: str, _port: int) -> tuple[safe_client_module.IpAddress, ...]:
    """返回保留测试网段中的固定地址，不访问 DNS。"""
    return (ip_network(_TEST_NETWORK)[1],)


@pytest.mark.parametrize("response_status", (200, 422))
@pytest.mark.parametrize("release_outcome", ("complete", "cancelled", "failed"))
def test_exchange_terminal_waits_for_request_release(
    response_status: int, release_outcome: str,
) -> None:
    """外层已处理异常不改变请求终态；释放取消或失败传播，当前请求的业务失败仍优先。"""
    async def scenario() -> None:
        events = _DiagnosticEvents()
        releasing = asyncio.Event()
        release_error = RuntimeError("synthetic-release-failure")

        class ReleaseObservedClient(SafeUpstreamJsonClient):
            async def _release_request_client(self) -> None:
                """只标记真实释放入口；计数递减与取消仍交给生产实现。"""
                releasing.set()
                await super()._release_request_client()
                if release_outcome == "failed":
                    raise release_error

        async def handler(_request: httpx2.Request) -> httpx2.Response:
            """先持有生命周期锁，使真实释放稳定停在已收到响应之后。"""
            await client._lifecycle.acquire()
            return httpx2.Response(response_status, json={"ok": response_status == 200})

        client = ReleaseObservedClient(
            resolver=_exchange_resolver, transport=httpx2.MockTransport(handler), diagnostic_emitter=events,
        )

        async def request_from_handler() -> SafeUpstreamJsonResponse:
            """在调用方处理另一错误时发起本次独立请求。"""
            try:
                raise LookupError("handled-caller-failure")
            except LookupError:
                return await _exchange_call(client)

        async with asyncio.timeout(2):
            task = asyncio.create_task(request_from_handler())
            await releasing.wait()
            before_release = [event for event in events if event.event_name == "upstream.http.response"]
            if release_outcome == "cancelled":
                task.cancel("synthetic-release-cancellation")
            client._lifecycle.release()
            captured: BaseException | None = None
            try:
                await task
            except BaseException as error:
                captured = error
            finally:
                await client.aclose()

        expected = "success"
        if response_status == 422:
            assert isinstance(captured, safe_client_module.SafeUpstreamHttpStatusError)
            assert captured.http_status == 422
            expected = "failed"
        elif release_outcome == "cancelled":
            assert isinstance(captured, asyncio.CancelledError)
            assert captured.args == ("synthetic-release-cancellation",)
            expected = "cancelled"
        elif release_outcome == "failed":
            assert captured is release_error
            expected = "failed"
        else:
            assert captured is None
        terminal = [event for event in events if event.event_name == "upstream.http.response"]
        assert before_release == []
        assert len(terminal) == 1 and terminal[0].status == expected
        assert sum(event.event_name == "upstream.http.request" for event in events) == 1
        assert sum(event.event_name == "internal.failure" for event in events) == int(
            response_status == 422 and release_outcome == "failed"
        )
        assert client._active_requests == 0 and client._closed

    asyncio.run(scenario())


@pytest.mark.parametrize("failure_type", (
    httpx2.ConnectTimeout, httpx2.ReadTimeout, httpx2.WriteTimeout, httpx2.PoolTimeout, TimeoutError,
))
def test_exchange_timeout_result_and_diagnostic_share_reason(failure_type: type[Exception]) -> None:
    """传输与总预算超时使用同一领域原因，并把真实状态及原异常链保留给诊断。"""
    async def scenario() -> None:
        events = _DiagnosticEvents()
        failure = failure_type("synthetic-timeout")
        calls = 0

        async def handler(_request: httpx2.Request) -> httpx2.Response:
            nonlocal calls
            calls += 1
            raise failure

        async with SafeUpstreamJsonClient(
            resolver=_exchange_resolver, transport=httpx2.MockTransport(handler), diagnostic_emitter=events,
        ) as client:
            with pytest.raises(SafeUpstreamError) as caught:
                await _exchange_call(client)
            assert caught.value.reason is SafeUpstreamErrorReason.DEADLINE_EXCEEDED
            assert caught.value.__cause__ is failure
            terminal = events[-1]
            assert terminal.status == "failed" and isinstance(terminal.context, Mapping)
            assert terminal.context["failure_reason"] == caught.value.reason.value
            assert terminal.context["failure_stage"] == "deadline"
            assert calls == 1 and client._active_requests == 0

    asyncio.run(scenario())


@pytest.mark.parametrize("outcome", ("success", "network", "cancelled"))
@pytest.mark.parametrize("clock_fault", ("raised", "backwards"))
def test_exchange_diagnostic_clock_cannot_change_result(
    monkeypatch: pytest.MonkeyPatch, outcome: str, clock_fault: str,
) -> None:
    """诊断时钟与业务时限解耦；时钟失效不改变成功、源异常或取消，也不伪造零耗时。"""
    async def scenario() -> None:
        events = _DiagnosticEvents()
        clock_calls = 0
        calls = 0
        failure = httpx2.ConnectError("synthetic-network-failure")
        cancellation = asyncio.CancelledError("synthetic-cancellation")

        def observed_time() -> int:
            nonlocal clock_calls
            clock_calls += 1
            if clock_fault == "raised":
                raise RuntimeError("synthetic-observation-clock-failure")
            return 2 if clock_calls == 1 else 1

        monkeypatch.setattr(safe_client_module, "time", SimpleNamespace(perf_counter_ns=observed_time))

        async def handler(_request: httpx2.Request) -> httpx2.Response:
            nonlocal calls
            calls += 1
            if outcome == "network":
                raise failure
            if outcome == "cancelled":
                raise cancellation
            return httpx2.Response(200, json={"ok": True})

        async with SafeUpstreamJsonClient(
            resolver=_exchange_resolver, transport=httpx2.MockTransport(handler), diagnostic_emitter=events,
        ) as client:
            if outcome == "network":
                with pytest.raises(SafeUpstreamError) as caught:
                    await _exchange_call(client)
                assert caught.value.reason is SafeUpstreamErrorReason.NETWORK_ERROR
                assert caught.value.__cause__ is failure
            elif outcome == "cancelled":
                with pytest.raises(asyncio.CancelledError) as cancelled:
                    await _exchange_call(client)
                assert cancelled.value is cancellation
            else:
                assert (await _exchange_call(client)).data == {"ok": True}
            terminal = events[-1]
            assert terminal.status == ("failed" if outcome == "network" else outcome)
            assert isinstance(terminal.context, Mapping) and "duration_ms" not in terminal.context
            assert calls == 1 and client._active_requests == 0

    asyncio.run(scenario())


@pytest.mark.parametrize("phase", ("request_encoding", "request_release"))
@pytest.mark.parametrize("elapsed", (28.5, 29.5, 30.0))
def test_exchange_original_deadline_covers_encoding_and_release(
    monkeypatch: pytest.MonkeyPatch, phase: str, elapsed: float,
) -> None:
    """同步编码不得重置网络预算；释放后的成功也必须仍在入口原截止内，不用真实等待。"""
    async def scenario() -> None:
        loop = asyncio.get_running_loop()
        now = [loop.time()]
        events = _DiagnosticEvents()
        calls = 0
        original_encode = safe_client_module._encode_request_json
        original_time = loop.time
        monkeypatch.setattr(loop, "time", lambda: now[0])

        def encode(payload: Mapping[str, Any], maximum: int) -> bytes:
            """保留真实编码与载荷校验，只推进实际事件循环计时视图。"""
            encoded = original_encode(payload, maximum)
            if phase == "request_encoding":
                now[0] += elapsed
            return encoded

        class ReleaseObservedClient(SafeUpstreamJsonClient):
            async def _release_request_client(self) -> None:
                """完成生产计数释放后推进时钟，观察对外交付是否复核原截止。"""
                await super()._release_request_client()
                if phase == "request_release":
                    now[0] += elapsed

        async def handler(_request: httpx2.Request) -> httpx2.Response:
            nonlocal calls
            calls += 1
            return httpx2.Response(200, json={"ok": True})

        monkeypatch.setattr(safe_client_module, "_encode_request_json", encode)
        try:
            async with ReleaseObservedClient(
                resolver=_exchange_resolver, transport=httpx2.MockTransport(handler), diagnostic_emitter=events,
            ) as client:
                expired = elapsed >= (29 if phase == "request_encoding" else 30)
                if expired:
                    with pytest.raises(SafeUpstreamError) as caught:
                        await _exchange_call(client)
                    assert caught.value.reason is SafeUpstreamErrorReason.DEADLINE_EXCEEDED
                    assert events[-1].status == "failed"
                else:
                    assert (await _exchange_call(client)).data == {"ok": True}
                    assert events[-1].status == "success"
                assert calls == (0 if phase == "request_encoding" and expired else 1)
                assert client._active_requests == 0
        finally:
            monkeypatch.setattr(loop, "time", original_time)

    asyncio.run(scenario())


@pytest.mark.parametrize("value", ("1e309", "-1e309", "9.9E999"))
@pytest.mark.parametrize("wrapper", ('{"value":%s}', '{"outer":[{"values":[%s]}]}'))
def test_strict_json_rejects_exponent_overflow_at_each_depth(value: str, wrapper: str) -> None:
    """上游响应的任意深度均不得以指数溢出注入无限值。"""
    with pytest.raises(ValueError):
        decode_strict_json_object(wrapper % value)


@pytest.mark.parametrize("status", (200, 422))
@pytest.mark.parametrize("payload_kind", ("overflow", "depth"))
def test_http_json_semantic_rejection_keeps_status_closure_and_one_terminal(
    status: int, payload_kind: str,
) -> None:
    """真实公开 HTTP 入口拒绝数值溢出和过深结构；保留状态、资源关闭及唯一领域失败诊断。"""
    async def scenario() -> None:
        events = _DiagnosticEvents()
        calls = 0
        raw = b'{"value":1e309}' if payload_kind == "overflow" else (
            b'{"value":' + b'[' * 10000 + b'0' + b']' * 10000 + b'}'
        )
        response = httpx2.Response(status, content=raw, headers={"Content-Type": "application/json"})

        async def handler(request: httpx2.Request) -> httpx2.Response:
            nonlocal calls
            calls += 1
            assert request.method == "POST"
            return response

        async with SafeUpstreamJsonClient(
            resolver=_exchange_resolver, transport=httpx2.MockTransport(handler), diagnostic_emitter=events,
        ) as client:
            with pytest.raises(SafeUpstreamError) as caught:
                await _exchange_call(client)
            assert caught.value.reason is SafeUpstreamErrorReason.RESPONSE_JSON_INVALID
            assert caught.value.http_status == status
            assert response.is_closed and client._active_requests == 0 and calls == 1
            terminal = [event for event in events if event.event_name == "upstream.http.response"]
            assert len(terminal) == 1 and terminal[0].status == "failed"
            assert isinstance(terminal[0].context, Mapping)
            assert terminal[0].context["failure_reason"] == caught.value.reason.value
            assert terminal[0].context["failure_stage"] == "response"
            assert terminal[0].context["status_code"] == status

    asyncio.run(scenario())


@pytest.mark.parametrize("raw", (
    '{"finite":[1e308,-1e308,0.0,1e-300]}',
    '{"value":[true,false,null,"正文",{"number":12345678901234567890}]}',
))
def test_strict_json_finite_values_keep_original_parser_values(raw: str) -> None:
    """合法有限 JSON 的字段顺序、精度和值类型不因共享解析器而改变。"""
    expected = json.loads(raw)
    assert decode_strict_json_object(raw) == expected


@pytest.mark.parametrize("raw", (
    '{"x":1,"x":2}', '{"x":{"y":1,"y":2}}', '{"x":NaN}',
    '{"x":Infinity}', '{"x":-Infinity}', '[]', 'null', '{',
))
def test_strict_json_shared_parser_preserves_existing_rejections(raw: str) -> None:
    """共享实现不放宽重复键、非标准常量、根类型和语法检查。"""
    with pytest.raises(ValueError):
        decode_strict_json_object(raw)
