"""为协议 SDK 提供受控 HTTP 连接池；协议编码与消息派发仍由对应 SDK 负责。"""

from __future__ import annotations

from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import suppress
from dataclasses import dataclass, field
from ipaddress import IPv4Address, IPv6Address

import httpx2

from safe_upstream import IpNetwork, _addressing, parse_allowed_ip_cidrs
from safe_upstream._network import resolve_network_target
from safe_upstream.credentials import SensitiveRequestHeaders
from safe_upstream.timeouts import sdk_transport_timeouts
from safe_upstream.url_policy import (
    ValidatedHttpUrl,
    _validated_allowed_upstream_url,
    parse_allowed_upstream_hosts,
    require_safe_upstream_ip,
)

type Address = IPv4Address | IPv6Address
type Resolver = Callable[[str, int], Awaitable[tuple[Address, ...]]]

__all__ = ["Address", "LimitedStream", "SdkHttpPolicy", "create_sdk_http_client"]


@dataclass(frozen=True, slots=True)
class SdkHttpPolicy:
    """固定一个 SDK 端点及其网络、传输预算，不接受调用参数动态指定地址。"""

    endpoint: str
    allowed_hosts: tuple[str, ...]
    allowed_ip_cidrs: tuple[str, ...]
    timeout_seconds: float = 30.0
    max_body_bytes: int = 4 * 1024 * 1024
    _networks: tuple[IpNetwork, ...] = field(init=False, repr=False, compare=False)

    def __post_init__(self) -> None:
        """在打开连接池前完成纯地址与预算校验。"""
        hosts = parse_allowed_upstream_hosts(self.allowed_hosts, "allowed_hosts")
        target = _validated_allowed_upstream_url(self.endpoint, hosts, "endpoint")
        _addressing._require_controlled_path(target.parsed.path)
        networks = parse_allowed_ip_cidrs(self.allowed_ip_cidrs, "allowed_ip_cidrs")
        object.__setattr__(self, "_networks", networks)
        if not networks:
            raise ValueError("SDK 出站必须声明允许的 IP 网段")
        literal = _addressing._parse_ip_literal(target.hostname)
        if literal is not None and not _addressing._ip_in_allowed_networks(literal, networks):
            raise ValueError("SDK 端点未命中允许的 IP 网段")
        if not 0 < self.timeout_seconds <= 120 or not 0 < self.max_body_bytes <= 4 * 1024 * 1024:
            raise ValueError("SDK 出站超时或正文上限非法")

    @property
    def request_url(self) -> str:
        """返回已批准的精确请求地址；普通调用方不允许查询参数。"""
        return self.endpoint

    def validated_target(self) -> ValidatedHttpUrl:
        """复用同一纯 URL 校验入口，供连接固定和 TLS 身份处理。"""
        hosts = parse_allowed_upstream_hosts(self.allowed_hosts, "allowed_hosts")
        return _validated_allowed_upstream_url(self.endpoint, hosts, "endpoint")

    def require_address(self, address: Address) -> None:
        """每次请求核对实际 DNS 候选，不将连接池复用视为永久准入。"""
        require_safe_upstream_ip(address)
        if not _addressing._ip_in_allowed_networks(address, self._networks):
            raise httpx2.ConnectError("SDK 上游 DNS 地址未获准入")

    def response_stream(self, request: httpx2.Request, response: httpx2.Response) -> httpx2.AsyncByteStream:
        """普通响应遵守单正文上限，专用协议可细分有限订阅流。"""
        if not isinstance(response.stream, httpx2.AsyncByteStream):
            raise httpx2.ReadError("SDK 响应流类型非法")
        return LimitedStream(response.stream, self.max_body_bytes)


class LimitedStream(httpx2.AsyncByteStream):
    """逐块限制传入响应流的字节数；压缩编码由受控传输在包装前拒绝。"""

    def __init__(self, stream: httpx2.AsyncByteStream, limit: int) -> None:
        """保留真实响应流，关闭操作仍交回原传输。"""
        self._stream, self._limit = stream, limit
        self._rejected = False

    async def __aiter__(self) -> AsyncIterator[bytes]:
        """读到超限字节即中止，避免 SDK 的 JSON 解码先分配无界内存。"""
        count = 0
        async for chunk in self._stream:
            count += len(chunk)
            if count > self._limit:
                self._rejected = True
                raise httpx2.ReadError("SDK 响应正文超过允许上限")
            yield chunk

    async def aclose(self) -> None:
        """释放原响应流；普通关闭故障不替换已发生的正文拒绝。"""
        try:
            await self._stream.aclose()
        except Exception:
            if not self._rejected:
                raise


class _PinnedSdkTransport(httpx2.AsyncBaseTransport):
    """复用安全出站地址原语，阻止重定向、DNS 重绑定、Cookie 与环境代理绕过。"""

    def __init__(self, policy: SdkHttpPolicy, inner: httpx2.AsyncBaseTransport, resolver: Resolver) -> None:
        """保存单资源连接池和已验证策略；不在构造阶段联网。"""
        self._policy, self._inner, self._resolver = policy, inner, resolver
        self._target = policy.validated_target()

    async def handle_async_request(self, request: httpx2.Request) -> httpx2.Response:
        """每次交换重新裁决全部 DNS 候选，并以固定 IP 保留原 Host/SNI 发送。"""
        if request.url != httpx2.URL(self._policy.request_url) or request.method not in {"POST", "GET", "DELETE"}:
            raise httpx2.RequestError("SDK 请求偏离已配置端点")
        body = await request.aread()
        if len(body) > self._policy.max_body_bytes:
            raise httpx2.RequestError("SDK 请求正文超过允许上限")
        parsed = self._target.parsed
        host = _addressing._normalize_host(self._target.hostname)
        port = _addressing._effective_port(parsed)
        literal = _addressing._parse_ip_literal(host)
        candidates = (literal,) if literal is not None else await self._resolver(host, port)
        if not candidates:
            raise httpx2.ConnectError("SDK 上游 DNS 未返回地址")
        for candidate in candidates:
            self._policy.require_address(candidate)
        selected = min(candidates, key=lambda item: (item.version, int(item)))
        headers = httpx2.Headers(request.headers)
        headers.pop("cookie", None)
        headers["Host"] = _addressing._host_header(host, port, parsed.scheme)
        headers["Accept-Encoding"] = "identity"
        extensions = dict(request.extensions)
        if parsed.scheme == "https":
            extensions["sni_hostname"] = host
        pinned_url = httpx2.URL(_addressing._pinned_url(parsed, selected, port))
        if parsed.query:
            pinned_url = pinned_url.copy_with(query=parsed.query.encode("ascii"))
        pinned = httpx2.Request(request.method, pinned_url,
                                headers=headers, content=body, extensions=extensions)
        response = await self._inner.handle_async_request(pinned)
        try:
            # SDK 自带同源重定向策略仍比本项目宽；在它看到 Location 前明确拒绝任何跳转。
            if 300 <= response.status_code < 400:
                raise httpx2.RequestError("SDK 出站不允许重定向")
            if response.headers.get("content-encoding", "identity").lower() != "identity":
                raise httpx2.ReadError("SDK 响应不允许压缩编码")
            response.headers.pop("set-cookie", None)
            response.stream = self._policy.response_stream(request, response)
            return response
        except BaseException:
            # 普通关闭故障不能替换拒绝原因；取消等控制流仍向上传播。
            with suppress(Exception):
                await response.aclose()
            raise

    async def aclose(self) -> None:
        """关闭底层连接池；资源所有者负责等待在途调用结束。"""
        await self._inner.aclose()


def create_sdk_http_client(
    policy: SdkHttpPolicy,
    *,
    sensitive_headers: SensitiveRequestHeaders | None = None,
    transport: httpx2.AsyncBaseTransport | None = None,
    resolver: Resolver = resolve_network_target,
    allow_idle_stream: bool = False,
) -> httpx2.AsyncClient:
    """构造受控 SDK 客户端；允许长连接时调用方必须为普通请求和握手设置独立截止。"""
    limits = httpx2.Limits(max_connections=8, max_keepalive_connections=4)
    inner = transport or httpx2.AsyncHTTPTransport(verify=True, trust_env=False, proxy=None, limits=limits, retries=0)
    return httpx2.AsyncClient(
        transport=_PinnedSdkTransport(policy, inner, resolver),
        headers={} if sensitive_headers is None else dict(sensitive_headers.items()),
        auth=None, cookies=None, trust_env=False, follow_redirects=False, proxy=None,
        timeout=httpx2.Timeout(**dict(sdk_transport_timeouts(
            policy.timeout_seconds, allow_idle_stream=allow_idle_stream))),
        limits=limits,
    )
