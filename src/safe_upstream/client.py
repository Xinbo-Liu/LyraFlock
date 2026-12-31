"""失败关闭的业务上游 HTTP 客户端与独立 TCP/TLS 可达性探针。

本模块把 URL 结构校验、host/port/path allowlist、DNS 全候选裁决、IP 固定连接、原始 Host/SNI、
连接池、超时、响应流限额、媒体类型及 JSON、NDJSON、SSE 解析集中在同一基础设施边界。
模型目录使用无请求体的受控 GET，业务调用使用 POST。两者共用固定地址及响应校验，关闭重定向、环境代理和自动重试。
独立网络探针只消费规范 host、明确端口、已解析网段与 TLS 标志，不接收 HTTP URL/path，也不创建
``httpx2`` 连接池。

安全不变量:
    * 域名每次调用都重新解析，所有 DNS 候选都必须落入显式 CIDR；随后只连接选定的数值 IP。
    * HTTP Host 与 HTTPS SNI 始终使用校验前的原始域名，证书校验不会退化为 IP 校验。
    * 一个客户端实例只绑定一个原始 scheme/host/port，避免共享 IP 的不同域名误复用连接池。
    * 请求 JSON 禁止 NaN/Infinity；响应按解压后的字节流计数。JSON 响应及 NDJSON 记录须为 UTF-8 JSON object；
      SSE 只交付完整 UTF-8 事件，事件 data 的 JSON 与模型语义由协议消费者校验。
"""

from __future__ import annotations

import asyncio
import json
import math
import socket
import time
from collections.abc import AsyncIterator, Awaitable, Callable, Mapping
from dataclasses import dataclass, field, replace
from ipaddress import (
    IPv4Address,
    IPv4Network,
    IPv6Address,
    IPv6Network,
    ip_network,
)
from pathlib import Path
from typing import Any, ClassVar, Final, Protocol, runtime_checkable
from urllib.parse import SplitResult
from uuid import uuid4

import httpx2

from agent_contracts.foundation.references import is_safe_trace_reference
from agent_contracts.foundation.upstream import FROZEN_JSON_CONTENT_TYPE, SafeUpstreamErrorReason, frozen_json_digest
from agent_contracts.observability.diagnostics import (
    DiagnosticEmitter,
    DiagnosticEvent,
    DiagnosticEventName,
    UpstreamDiagnosticContext,
    project_diagnostic_metadata_v1,
    project_exception_metadata_v1,
)
from agent_contracts.observability.trace_context import get_current_parent_span_id, new_span_id, traceparent
from safe_upstream import _addressing, _body, _ndjson, _sse
from safe_upstream._body import decode_strict_json_object as decode_strict_json_object
from safe_upstream._lifecycle import DeferredResponseStream, RequestBudget, await_owned_cleanup, close_response
from safe_upstream._network import (
    connect_fixed_network_target as _connect_fixed_network_target,
)
from safe_upstream._network import resolve_network_target as _resolve_network_target
from safe_upstream._sse import SafeUpstreamSseEvent
from safe_upstream._transmission import TransmissionEvidence
from safe_upstream.credentials import SensitiveRequestHeaders
from safe_upstream.timeouts import (
    CONNECT_TIMEOUT_SECONDS as _CONNECT_TIMEOUT_SECONDS,
)
from safe_upstream.timeouts import (
    POOL_TIMEOUT_SECONDS as _POOL_TIMEOUT_SECONDS,
)
from safe_upstream.timeouts import (
    READ_TIMEOUT_SECONDS as _READ_TIMEOUT_SECONDS,
)
from safe_upstream.timeouts import (
    WRITE_TIMEOUT_SECONDS as _WRITE_TIMEOUT_SECONDS,
)
from safe_upstream.tls import build_dedicated_ca_ssl_context
from safe_upstream.url_policy import require_safe_upstream_ip, validate_uncredentialed_http_url_parts

__all__ = [
    "AllowedUpstreamEndpoint",
    "FrozenJsonPermit",
    "IpNetwork",
    "SafeNetworkReachabilityProbe",
    "SafeNetworkReachabilityTarget",
    "SafeUpstreamError",
    "SafeUpstreamErrorReason",
    "SafeUpstreamHttpStatusError",
    "SafeUpstreamJsonClient",
    "SafeUpstreamJsonClientPort",
    "SafeUpstreamBinaryClientPort",
    "SafeUpstreamJsonResponse",
    "SafeUpstreamStreamingClientPort",
    "SafeUpstreamSseClientPort",
    "SafeUpstreamSseEvent",
    "SafeUpstreamSseResponse",
    "SafeUpstreamPolicy",
    "SafeUpstreamResponseMetadata",
    "UpstreamJsonLimits",
    "UpstreamImageJsonLimits",
    "UpstreamSseLimits",
    "UpstreamBinaryLimits",
    "decode_strict_json_object",
    "parse_allowed_ip_cidrs",
    "probe_loopback_tcp",
]

type JsonObject = dict[str, Any]


@dataclass(frozen=True, slots=True)
class SafeUpstreamResponseMetadata:
    """仅保存响应中恰好一个且符合 SafeRef 的 X-Trace-Id。

    缺失、重复或非法值不传播，也不保存其他响应 Header。
    """

    trace_id: str

    def __post_init__(self) -> None:
        """拒绝不能安全传播的响应 Trace。"""

        if not is_safe_trace_reference(self.trace_id):
            raise ValueError("安全上游响应 Trace 不符合契约")


@dataclass(frozen=True, slots=True)
class SafeUpstreamJsonResponse:
    """通过安全边界验证的成功状态码与 JSON object。"""

    status_code: int
    data: JsonObject
    response_metadata: SafeUpstreamResponseMetadata | None = None

    def __post_init__(self) -> None:
        """拒绝非成功状态，并隔离调用方传入的可变映射。"""

        if type(self.status_code) is not int or not 200 <= self.status_code < 300:
            raise ValueError("安全上游成功响应状态必须位于 200..299")
        if not isinstance(self.data, dict) or any(not isinstance(key, str) for key in self.data):
            raise ValueError("安全上游成功响应数据必须是字符串键 JSON object")
        if self.response_metadata is not None and not isinstance(self.response_metadata, SafeUpstreamResponseMetadata):
            raise ValueError("安全上游成功响应元数据必须是受控回执")
        object.__setattr__(self, "data", dict(self.data))


@dataclass(frozen=True, slots=True)
class SafeUpstreamSseResponse:
    """完整消费 SSE 后的状态和事件数量，不保存全流正文。"""

    status_code: int
    event_count: int
    response_metadata: SafeUpstreamResponseMetadata | None = None

    def __post_init__(self) -> None:
        """只有成功且至少交付一个事件的响应可以构造回执。"""
        if type(self.status_code) is not int or not 200 <= self.status_code < 300:
            raise ValueError("安全上游 SSE 状态必须位于 200..299")
        if type(self.event_count) is not int or self.event_count < 1:
            raise ValueError("安全上游 SSE 必须包含完整事件")
        if self.response_metadata is not None and not isinstance(self.response_metadata, SafeUpstreamResponseMetadata):
            raise ValueError("安全上游 SSE 元数据必须是受控回执")


def probe_loopback_tcp(*, port: int, timeout_seconds: float = 3.0) -> None:
    """以无凭据 TCP 连接验证当前网络命名空间的 IPv4 loopback 监听。

    只连接 127.0.0.1；端口须为 1..65535，连接预算须为 0.1..10 秒。不接收 host、载荷或凭据。
    参数非法抛出 ValueError；拒绝连接或超时保留 OSError。
    """

    if not isinstance(port, int) or isinstance(port, bool) or not 1 <= port <= 65535:
        raise ValueError("loopback liveness 端口必须位于 1..65535")
    if (
        isinstance(timeout_seconds, bool)
        or not isinstance(timeout_seconds, int | float)
        or not math.isfinite(timeout_seconds)
        or not 0.1 <= timeout_seconds <= 10.0
    ):
        raise ValueError("loopback liveness deadline 必须位于 0.1..10 秒")
    with socket.create_connection(("127.0.0.1", port), timeout=float(timeout_seconds)):
        return


@runtime_checkable
class SafeUpstreamJsonClientPort(Protocol):
    """业务 adapter 使用的最小安全 JSON 客户端结构契约。"""

    async def astart(self) -> None:
        """创建受控连接池。"""

    async def aclose(self) -> None:
        """等待在途调用完成并关闭连接池。"""

    async def post_json_object(
        self,
        url: str,
        payload: Mapping[str, object],
        *,
        policy: SafeUpstreamPolicy,
        limits: UpstreamJsonLimits,
        diagnostic_context: UpstreamDiagnosticContext,
        sensitive_headers: SensitiveRequestHeaders | None = None,
    ) -> SafeUpstreamJsonResponse:
        """按固定 endpoint、CIDR、精确路径和请求预算发送 JSON POST。

        认证及关联头由适配器显式传入；返回通过网络、大小和严格 JSON 校验的真实成功响应。
        """


@runtime_checkable
class SafeUpstreamBinaryClientPort(SafeUpstreamJsonClientPort, Protocol):
    """二进制消费者复用客户端生命周期与 JSON 响应边界。"""

    async def post_binary_object(
        self, url: str, payload: bytes, *, policy: SafeUpstreamPolicy,
        limits: UpstreamBinaryLimits, diagnostic_context: UpstreamDiagnosticContext,
        sensitive_headers: SensitiveRequestHeaders | None = None,
    ) -> SafeUpstreamJsonResponse:
        """发送有界 application/octet-stream，只接收经过限额校验的 JSON object。"""
        ...


@runtime_checkable
class SafeUpstreamStreamingClientPort(SafeUpstreamJsonClientPort, Protocol):
    """流式消费者共享原安全客户端生命周期，仅增加逐记录交付能力。"""

    async def post_ndjson_objects(
        self, url: str, payload: Mapping[str, object], *, policy: SafeUpstreamPolicy,
        limits: UpstreamJsonLimits, diagnostic_context: UpstreamDiagnosticContext,
        receive: Callable[[dict[str, object]], Awaitable[None]],
        sensitive_headers: SensitiveRequestHeaders | None = None,
    ) -> SafeUpstreamJsonResponse:
        """有界读取 NDJSON，依次等待接收端；返回末记录而非重复拼接整条响应。"""


@runtime_checkable
class SafeUpstreamSseClientPort(SafeUpstreamJsonClientPort, Protocol):
    """业务 SSE 使用与 JSON 相同的出站和生命周期边界。"""

    async def post_sse_events(
        self, url: str, payload: Mapping[str, object], *, policy: SafeUpstreamPolicy,
        limits: UpstreamSseLimits, diagnostic_context: UpstreamDiagnosticContext,
        receive: Callable[[SafeUpstreamSseEvent], Awaitable[None]],
        sensitive_headers: SensitiveRequestHeaders | None = None,
    ) -> SafeUpstreamSseResponse:
        """交付完整 SSE 数据事件，JSON 与结束标记由具体消费者校验。"""


type IpAddress = IPv4Address | IPv6Address
type IpNetwork = IPv4Network | IPv6Network
type Resolver = Callable[[str, int], Awaitable[object]]
type NetworkConnector = Callable[[str, int, str | None], Awaitable[None]]

_DEFAULT_REQUEST_BYTES: Final[int] = 256 * 1024
_MAX_REQUEST_BYTES: Final[int] = 4 * 1024 * 1024
_MAX_SUCCESS_RESPONSE_BYTES: Final[int] = 2 * 1024 * 1024
_MAX_STREAM_RESPONSE_BYTES: Final[int] = 256 * 1024 * 1024
_MAX_ERROR_RESPONSE_BYTES: Final[int] = 64 * 1024
_MAX_JSON_DEADLINE_SECONDS: Final[float] = 600.0
_DEFAULT_JSON_DEADLINE_SECONDS: Final[float] = 30.0
_MAX_PROBE_DEADLINE_SECONDS: Final[float] = 30.0
_MAX_CONNECTIONS: Final[int] = 8
_MAX_KEEPALIVE_CONNECTIONS: Final[int] = 4
_KEEPALIVE_EXPIRY_SECONDS: Final[float] = 15.0


class SafeUpstreamError(RuntimeError):
    """安全出站边界的脱敏异常。

    属性:
        reason（SafeUpstreamErrorReason）表示稳定原因码，异常消息固定且不携带目标或响应细节。
        http_status（int | None）表示已经收到响应时的真实状态；连接前失败时为空。
    """

    def __init__(
        self,
        reason: SafeUpstreamErrorReason,
        *,
        http_status: int | None = None,
        connect_failure_before_send: bool = False,
        transmission_stage: str = "unknown",
    ) -> None:
        """记录稳定原因和已观察到的 HTTP 状态，不伪造默认响应状态。"""

        if http_status is not None and (type(http_status) is not int or not 100 <= http_status <= 599):
            raise ValueError("上游 HTTP 状态必须位于 100..599")
        self.reason = reason
        self.http_status = http_status
        self.connect_failure_before_send = connect_failure_before_send and http_status is None
        self.transmission_stage = transmission_stage
        super().__init__(f"上游调用失败: {reason.value}")


class SafeUpstreamHttpStatusError(SafeUpstreamError):
    """非 2xx 上游状态异常。

    仅保留状态码和已验证 JSON object；业务 adapter 默认不应把错误正文直接返回公共 HTTP 响应。
    错误正文仍执行 64 KiB、UTF-8、媒体类型和 JSON object 门禁。
    """

    http_status: int

    def __init__(
        self,
        http_status: int,
        response_data: JsonObject,
        *,
        response_metadata: SafeUpstreamResponseMetadata | None = None,
    ) -> None:
        """保存非 2xx 状态、已校验错误正文的浅拷贝及可选 Trace 回执。

        缺失、重复或非法的响应 Trace 不进入元数据。
        """

        if type(http_status) is not int or not 100 <= http_status <= 599 or 200 <= http_status < 300:
            raise ValueError("非成功上游异常必须使用有效非 2xx 状态")
        if response_metadata is not None and not isinstance(response_metadata, SafeUpstreamResponseMetadata):
            raise ValueError("安全上游错误响应元数据必须是受控回执")
        self.response_data = dict(response_data)
        self.response_metadata = response_metadata
        super().__init__(
            SafeUpstreamErrorReason.UPSTREAM_HTTP_ERROR,
            http_status=http_status,
        )


@dataclass(slots=True)
class FrozenJsonPermit:
    """单次登记的不可重放 JSON 许可与传输计量，不保留密钥、请求或响应原文。"""

    digest: str
    on_auth_failure: Callable[[], None] = field(repr=False)
    credential_available: Callable[[], bool] = field(repr=False)
    consumed: bool = field(default=False, init=False)
    dispatched: bool = field(default=False, init=False)
    response_bytes: int = field(default=0, init=False)
    complete: bool = field(default=False, init=False)
    status_code: int | None = field(default=None, init=False)

    def consume(self, url: str, payload: bytes, limits: UpstreamJsonLimits) -> None:
        """首个异步等待前核对已登记的实际字节。失败同样耗用本次许可。"""
        if self.consumed:
            raise SafeUpstreamError(SafeUpstreamErrorReason.INVALID_POLICY)
        self.consumed = True
        if not url.startswith("https://") or type(payload) is not bytes or not payload:
            raise SafeUpstreamError(SafeUpstreamErrorReason.REQUEST_JSON_INVALID)
        if len(payload) > min(limits.request_bytes, _MAX_REQUEST_BYTES):
            raise SafeUpstreamError(SafeUpstreamErrorReason.REQUEST_TOO_LARGE)
        if frozen_json_digest(url, payload) != self.digest:
            raise SafeUpstreamError(SafeUpstreamErrorReason.INVALID_POLICY)
        try:
            decode_strict_json_object(payload.decode("utf-8"))
        except ValueError:
            raise SafeUpstreamError(SafeUpstreamErrorReason.REQUEST_JSON_INVALID) from None


@dataclass(frozen=True)
class AllowedUpstreamEndpoint:
    """允许访问的上游 host/port。

    字段:
        host（str）表示规范化域名或标准 IP 字面量，不得包含 scheme、用户信息或路径。
        port（int | None）表示固定端口；为空时按 URL scheme 使用 80 或 443。
    """

    host: str
    port: int | None = None

    def __post_init__(self) -> None:
        """拒绝非规范 host、越界端口和禁止类别的 IP，非法输入抛出 ValueError。"""

        if not isinstance(self.host, str):
            raise ValueError("上游 endpoint host 必须是字符串")
        normalized = _addressing._normalize_host(self.host)
        if normalized != self.host:
            raise ValueError("上游 endpoint host 必须使用规范化小写文本")
        if self.port is not None and (
            not isinstance(self.port, int) or isinstance(self.port, bool) or not 1 <= self.port <= 65535
        ):
            raise ValueError("上游 endpoint 端口必须位于 1..65535")
        parsed_ip = _addressing._parse_ip_literal(normalized)
        if parsed_ip is not None:
            require_safe_upstream_ip(parsed_ip)


@dataclass(frozen=True)
class UpstreamJsonLimits:
    """单类上游 JSON 请求与响应限额。

    字段:
        request_bytes（int）表示 UTF-8 JSON 请求体最大字节数，默认 256 KiB，显式配置不能超过 4 MiB。
        success_response_bytes（int）表示成功响应解压后的最大字节数。
        error_response_bytes（int）表示错误响应解压后的最大字节数，不能超过 64 KiB。
        total_deadline_seconds（float）表示从入口排队、编码到 DNS、收发、解析及交付的总 deadline，
            默认 30 秒，上限 600 秒。
    """

    request_bytes: int = _DEFAULT_REQUEST_BYTES
    success_response_bytes: int = 1024 * 1024
    error_response_bytes: int = _MAX_ERROR_RESPONSE_BYTES
    total_deadline_seconds: float = _DEFAULT_JSON_DEADLINE_SECONDS
    _request_limit_bytes: ClassVar[int] = _MAX_REQUEST_BYTES

    def __post_init__(self) -> None:
        """限额须为正数且不突破系统上限；非法值和非有限 deadline 抛出 ValueError。"""

        if (
            not isinstance(self.request_bytes, int)
            or isinstance(self.request_bytes, bool)
            or not 0 < self.request_bytes <= self._request_limit_bytes
        ):
            raise ValueError(f"上游请求限额须为不超过 {self._request_limit_bytes} 的正整数字节数")
        if (
            not isinstance(self.success_response_bytes, int)
            or isinstance(self.success_response_bytes, bool)
            or not 0 < self.success_response_bytes <= _MAX_SUCCESS_RESPONSE_BYTES
        ):
            raise ValueError("上游 JSON 成功响应限额须为不超过 2 MiB 的正整数字节数")
        if (
            not isinstance(self.error_response_bytes, int)
            or isinstance(self.error_response_bytes, bool)
            or not 0 < self.error_response_bytes <= _MAX_ERROR_RESPONSE_BYTES
        ):
            raise ValueError("上游 JSON 错误响应限额须为不超过 64 KiB 的正整数字节数")
        if (
            isinstance(self.total_deadline_seconds, bool)
            or not math.isfinite(self.total_deadline_seconds)
            or not (0 < self.total_deadline_seconds <= _MAX_JSON_DEADLINE_SECONDS)
        ):
            raise ValueError("上游 JSON 总 deadline 必须是 0..600 秒内有限正数")


@dataclass(frozen=True)
class UpstreamSseLimits(UpstreamJsonLimits):
    """SSE 单事件沿用成功响应限额，整条流另设累计解压字节预算。"""

    stream_response_bytes: int = _MAX_SUCCESS_RESPONSE_BYTES

    def __post_init__(self) -> None:
        """保留 JSON、单事件及错误正文小限额，不以流预算扩大缓冲或解析容量。"""
        super().__post_init__()
        if (type(self.stream_response_bytes) is not int
                or not 0 < self.stream_response_bytes <= _MAX_STREAM_RESPONSE_BYTES):
            raise ValueError("上游 SSE 累计响应限额须为不超过 256 MiB 的正整数字节数")


@dataclass(frozen=True)
class UpstreamImageJsonLimits(UpstreamJsonLimits):
    """单张图片的 JSON 编码最多 16 MiB，容纳 10 MiB 原图的 base64 与固定协议字段。"""

    request_bytes: int = 16 * 1024 * 1024
    _request_limit_bytes: ClassVar[int] = 16 * 1024 * 1024


@dataclass(frozen=True)
class UpstreamBinaryLimits(UpstreamJsonLimits):
    """二进制请求最多 10 MiB；响应及总截止沿用 JSON 限额。"""

    request_bytes: int = 10 * 1024 * 1024
    _request_limit_bytes: ClassVar[int] = 10 * 1024 * 1024


@dataclass(frozen=True)
class SafeUpstreamPolicy:
    """一次出站调用允许使用的稳定目标集合。

    字段:
        endpoints（tuple[AllowedUpstreamEndpoint, ...]）表示允许的 host/port。
        allowed_ip_networks（tuple[IpNetwork, ...]）表示域名 DNS 候选必须全部命中的 IP CIDR。
        allowed_paths（tuple[str, ...]）表示允许的精确 URL path；不执行前缀或模糊匹配。
    """

    endpoints: tuple[AllowedUpstreamEndpoint, ...]
    allowed_ip_networks: tuple[IpNetwork, ...]
    allowed_paths: tuple[str, ...]

    def __post_init__(self) -> None:
        """校验 policy 非空、无重复并使用受控绝对路径。

        异常:
            ValueError: endpoint 或路径为空、重复，CIDR 为 ``/0``，或路径可能产生规范化歧义时抛出。
        """

        if (
            not isinstance(self.endpoints, tuple)
            or not self.endpoints
            or any(not isinstance(item, AllowedUpstreamEndpoint) for item in self.endpoints)
        ):
            raise ValueError("安全上游 policy 至少需要一个 endpoint")
        if len(set(self.endpoints)) != len(self.endpoints):
            raise ValueError("安全上游 policy 不得包含重复 endpoint")
        if not isinstance(self.allowed_paths, tuple) or not self.allowed_paths:
            raise ValueError("安全上游 policy 至少需要一个精确路径")
        if len(set(self.allowed_paths)) != len(self.allowed_paths):
            raise ValueError("安全上游 policy 不得包含重复路径")
        for path in self.allowed_paths:
            _addressing._require_controlled_path(path)
        if not isinstance(self.allowed_ip_networks, tuple):
            raise ValueError("安全上游 CIDR 必须使用不可变元组")
        if len(set(self.allowed_ip_networks)) != len(self.allowed_ip_networks):
            raise ValueError("安全上游 CIDR 不得重复")
        for network in self.allowed_ip_networks:
            if not isinstance(network, IPv4Network | IPv6Network):
                raise ValueError("安全上游 CIDR 必须是已解析 IP network")
            if network.prefixlen == 0:
                raise ValueError("安全上游 CIDR 不得使用 /0")


@dataclass(frozen=True)
class SafeNetworkReachabilityTarget:
    """安全 TCP/TLS 探针接收的单一已解析目标。

    字段:
        host（str）表示规范化 DNS 名称或标准 IP 字面量，不含 scheme、path 或凭证。
        port（int）表示明确 TCP 端口，不允许由探针猜测协议默认值。
        allowed_ip_networks（tuple[IpNetwork, ...]）表示域名全部 DNS 候选必须命中的已解析网段；
            IP 字面量目标可使用空元组。
        use_tls（bool）表示建立 TCP 连接后是否必须使用原始 host 完成 TLS 握手和证书校验。
    """

    host: str
    port: int
    allowed_ip_networks: tuple[IpNetwork, ...]
    use_tls: bool

    def __post_init__(self) -> None:
        """在网络调用前冻结规范 host、明确端口和已解析 DNS 准入网段。

        异常:
            ValueError: host 未规范化、端口越界、域名缺少网段、网段非法或 ``use_tls`` 不是布尔值时抛出。
        """

        if not isinstance(self.host, str):
            raise ValueError("readiness host 必须是字符串")
        normalized_host = _addressing._normalize_host(self.host)
        if normalized_host != self.host:
            raise ValueError("readiness host 必须使用规范化文本")
        if not isinstance(self.port, int) or isinstance(self.port, bool) or not 1 <= self.port <= 65535:
            raise ValueError("readiness 端口必须位于 1..65535")
        if not isinstance(self.allowed_ip_networks, tuple):
            raise ValueError("readiness IP 网段必须使用不可变元组")
        if len(set(self.allowed_ip_networks)) != len(self.allowed_ip_networks):
            raise ValueError("readiness IP 网段不得重复")
        for network in self.allowed_ip_networks:
            if not isinstance(network, IPv4Network | IPv6Network):
                raise ValueError("readiness IP 网段必须是已解析 network")
            if network.prefixlen == 0:
                raise ValueError("readiness IP 网段不得使用 /0")
        literal = _addressing._parse_ip_literal(normalized_host)
        if literal is None and not self.allowed_ip_networks:
            raise ValueError("readiness 域名目标必须配置允许 IP 网段")
        if literal is not None:
            require_safe_upstream_ip(literal)
        if not isinstance(self.use_tls, bool):
            raise ValueError("readiness use_tls 必须是布尔值")


class SafeNetworkReachabilityProbe:
    """不创建 HTTP 客户端或连接池的安全 TCP/TLS 可达性探针。

    职责:
        每次调用重新解析 DNS 全部候选、执行特殊地址与网段裁决、固定一个已批准 IP，再完成 TCP
        连接及可选 TLS 握手。

    边界:
        本探针不接收 URL 或 HTTP path，不发送应用协议载荷，不读取环境代理、Cookie 或凭据。
    """

    def __init__(
        self,
        *,
        resolver: Resolver | None = None,
        connector: NetworkConnector | None = None,
    ) -> None:
        """注入 DNS 全候选解析器和固定 IP 连接器，不创建 socket、连接池或后台任务。

        默认使用事件循环解析与直连；连接器接收数值 IP、端口及可选 TLS 主机名。
        """

        self._resolver = _resolve_network_target if resolver is None else resolver
        self._connector = _connect_fixed_network_target if connector is None else connector
        self._closed = False

    async def probe(
        self,
        target: object,
        *,
        deadline_seconds: float = _CONNECT_TIMEOUT_SECONDS,
    ) -> None:
        """探测一个固定 TCP/TLS 目标，不发送业务协议载荷。

        参数:
            target（object）表示组合根传入的未信任探测目标；方法先要求其为
                ``SafeNetworkReachabilityTarget``，再读取规范 host、端口、网段与 TLS 要求。
            deadline_seconds（float）表示从本次调用开始的 DNS、连接与 TLS 握手总预算秒数，范围为 ``(0, 30]``。

        返回:
            None: DNS 全候选通过且固定 IP 的 TCP/TLS 连接成功后返回。

        异常:
            SafeUpstreamError: 探针已关闭、时限非法、DNS 候选不可信、连接失败或超过总时限时抛出。

        安全不变量:
            域名全部候选必须同时命中准入网段；TLS 始终使用配置中的规范 host 做主机校验，不以固定 IP
            替换服务端名称。
        """

        if self._closed:
            raise SafeUpstreamError(SafeUpstreamErrorReason.CLIENT_CLOSED)
        if not isinstance(target, SafeNetworkReachabilityTarget):
            raise SafeUpstreamError(SafeUpstreamErrorReason.INVALID_POLICY)
        if not math.isfinite(deadline_seconds) or not 0 < deadline_seconds <= _MAX_PROBE_DEADLINE_SECONDS:
            raise SafeUpstreamError(SafeUpstreamErrorReason.INVALID_POLICY)
        loop = asyncio.get_running_loop()
        deadline = loop.time() + deadline_seconds
        try:
            async with asyncio.timeout_at(deadline):
                selected_ip = await self._resolve_target(target)
                if loop.time() >= deadline:
                    raise TimeoutError
                await self._connector(
                    selected_ip.compressed,
                    target.port,
                    target.host if target.use_tls else None,
                )
                if loop.time() >= deadline:
                    raise TimeoutError
        except TimeoutError as exc:
            raise SafeUpstreamError(SafeUpstreamErrorReason.DEADLINE_EXCEEDED) from exc
        except (OSError, ValueError) as exc:
            raise SafeUpstreamError(SafeUpstreamErrorReason.NETWORK_ERROR) from exc

    async def aclose(self) -> None:
        """幂等关闭探针边界；探针本身不持有连接池或长期 socket。"""

        self._closed = True

    async def _resolve_target(self, target: SafeNetworkReachabilityTarget) -> IpAddress:
        """解析并裁决目标，返回不会再次触发 DNS 的固定数值 IP。

        参数:
            target（SafeNetworkReachabilityTarget）表示当前单一连接目标及其已解析网段闭集。

        返回:
            IpAddress: IP 字面量本身，或通过全部 DNS 候选裁决后确定性选出的一个数值地址。

        异常:
            SafeUpstreamError: DNS 失败、候选类型非法、特殊地址或网段不满足安全边界时抛出。
        """

        literal = _addressing._parse_ip_literal(target.host)
        if literal is not None:
            _require_safe_ip_or_raise(literal)
            return literal
        try:
            candidates = _validated_resolver_candidates(await self._resolver(target.host, target.port))
        except (OSError, ValueError) as exc:
            raise SafeUpstreamError(SafeUpstreamErrorReason.DNS_RESOLUTION_FAILED) from exc
        for candidate in candidates:
            _require_safe_ip_or_raise(candidate)
            if not _addressing._ip_in_allowed_networks(candidate, target.allowed_ip_networks):
                raise SafeUpstreamError(SafeUpstreamErrorReason.DNS_ADDRESS_DENIED)
        return min(candidates, key=lambda item: (item.version, int(item)))


def _try_diagnostic_span() -> str | None:
    """随机源暂不可用时继续上游调用，保留已有的任务和调用引用。"""
    try:
        return new_span_id()
    except Exception:
        return None


def _try_diagnostic_time_ns() -> int | None:
    """诊断时钟失败时舍弃耗时，不影响网络预算、业务结果或取消传播。"""

    try:
        value = time.perf_counter_ns()
    except BaseException:
        return None
    return value if type(value) is int and value >= 0 else None


@dataclass(slots=True)
class _UpstreamExchangeObservation:
    """在单次调用内累计请求、解析目标、响应和终态证据。"""

    diagnostic_context: UpstreamDiagnosticContext
    original_url: str
    method: str = "POST"
    permit: FrozenJsonPermit | None = None
    span_id: str | None = field(default_factory=_try_diagnostic_span)
    parent_span_id: str | None = field(default_factory=get_current_parent_span_id)
    request_body: bytes = b""
    dns_candidates: tuple[str, ...] = ()
    selected_ip: str | None = None
    pinned_url: str | None = None
    host_header: str | None = None
    sni_hostname: str | None = None
    response_status: int | None = None
    response_body_bytes: int = 0
    response_complete: bool = False
    response_media_type: str | None = None
    failure_stage: str | None = None
    request_emitted: bool = False
    transmission: TransmissionEvidence = field(default_factory=TransmissionEvidence)
    started_at_ns: int | None = field(default_factory=_try_diagnostic_time_ns)

    async def observe_chunks(self, chunks: AsyncIterator[bytes]) -> AsyncIterator[bytes]:
        """收到分片即累计长度；解析、消费或取消失败仍保留已读事实，不复制或记录正文。"""
        async for chunk in chunks:
            self.response_body_bytes += len(chunk)
            yield chunk


class SafeUpstreamJsonClient:
    """绑定单一原始 origin 的异步安全 HTTP 客户端。

    JSON 和二进制 POST 共用 URL、DNS、固定 IP、Host/SNI、总截止和响应限额；JSON、NDJSON、
    SSE 各自校验响应格式。请求不重试，不跟随重定向，不读取环境代理、.netrc 或 Cookie。
    业务 prompt、材料准入和响应字段解释由调用方负责，可达性探测使用独立探针。

    组合根管理 lifespan 与最终关闭。连接池最多 8 个连接、4 个 keepalive，空闲 15 秒回收；
    请求直接构造 httpx2.Request，客户端 Cookie jar 不参与出站。
    """

    def __init__(
        self,
        *,
        resolver: Resolver | None = None,
        transport: httpx2.AsyncBaseTransport | None = None,
        tls_ca_certificate_file: str | Path | None = None,
        diagnostic_emitter: DiagnosticEmitter | None = None,
    ) -> None:
        """保存 DNS、传输、专用 CA 和诊断依赖，连接池延迟至启动或首次请求时创建。

        默认解析使用事件循环 getaddrinfo，默认传输禁用代理与重试。专用 CA 只影响此连接池，
        必须使用已冻结的绝对路径；省略时采用标准证书校验。未绑定 emitter 时不写诊断日志。
        构造不建立网络连接，调用方须最终执行 aclose。
        """

        self._transport = transport
        self._diagnostic_emitter = diagnostic_emitter
        if tls_ca_certificate_file is not None and not Path(tls_ca_certificate_file).is_absolute():
            raise ValueError("专用上游 CA 路径必须是绝对路径")
        self._tls_ca_certificate_file = tls_ca_certificate_file
        self._client: httpx2.AsyncClient | None = None
        self._resolver = _resolve_network_target if resolver is None else resolver
        self._bound_origin: tuple[str, str, int] | None = None
        self._lifecycle = asyncio.Condition()
        self._active_requests = 0
        self._closing = False
        self._closed = False
        self._close_task: asyncio.Task[None] | None = None

    async def __aenter__(self) -> SafeUpstreamJsonClient:
        """启动连接池并返回当前客户端，不立即建立上游连接。"""

        await self.astart()
        return self

    def bind_diagnostic_emitter(self, emitter: DiagnosticEmitter) -> None:
        """在连接池启动前绑定统一诊断输出端；同一输出端可重复绑定，不能替换。"""

        if not isinstance(emitter, DiagnosticEmitter):
            raise TypeError("diagnostic emitter 不满足公共调用合同")
        if self._client is not None or self._active_requests or self._closing or self._closed:
            raise RuntimeError("诊断 emitter 只能在安全上游客户端启动前绑定")
        if self._diagnostic_emitter is not None and self._diagnostic_emitter is not emitter:
            raise RuntimeError("安全上游客户端诊断 emitter 已绑定且不得改写")
        self._diagnostic_emitter = emitter

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc_value: BaseException | None,
        traceback: object | None,
    ) -> None:
        """退出上下文时关闭连接池；已有主异常时仅诊断非取消的关闭失败。"""

        _ = (exc_type, traceback)
        try:
            await self.aclose()
        except BaseException as close_failure:
            if exc_value is None:
                raise
            if not isinstance(close_failure, asyncio.CancelledError):
                self._emit_client_close_failure(close_failure)

    async def aclose(self) -> None:
        """等待在途调用完成后幂等关闭连接池，关闭后任何调用均失败关闭。

        并发与取消:
            首个调用创建唯一内部关闭任务并立即阻止新请求；全部调用以 ``shield`` 等待同一终态。调用方
            首次或重复取消不会越过真实连接池关闭终态，最先到达的取消只在清理完成后原样传播。
        """

        async with self._lifecycle:
            close_task = self._close_task
            if close_task is None:
                self._closing = True
                close_task = asyncio.create_task(
                    self._close_owned(),
                    name="safe-upstream-client-close",
                )
                self._close_task = close_task
        close_failure, cancellation = await await_owned_cleanup(close_task)
        if cancellation is not None:
            if close_failure is not None:
                self._emit_client_close_failure(close_failure)
            raise cancellation
        if isinstance(close_failure, Exception):
            raise SafeUpstreamError(SafeUpstreamErrorReason.NETWORK_ERROR) from close_failure
        if close_failure is not None:
            raise close_failure

    def _emit_client_close_failure(self, exception: BaseException) -> None:
        """池级清理使用独立诊断 Trace，不挪用并发请求身份；构造和输出都不能覆盖主失败。"""
        try:
            self._emit_diagnostic(DiagnosticEvent(
                event_name=DiagnosticEventName.INTERNAL_FAILURE,
                trace_id=f"trc_{uuid4().hex}",
                operation_id="safe_upstream.client.close",
                status="failed",
                context={"component": "safe_upstream", "failure_stage": "client_close"},
                exception=exception,
            ))
        except BaseException:
            return

    async def _close_owned(self) -> None:
        """由唯一关闭任务等待在途调用，再关闭并清空连接池。

        finally 始终清空连接池、发布 closed 并唤醒等待者，避免取消或异常留下永久 closing 状态。
        失败由 aclose 按取消优先级处理。
        """

        client: httpx2.AsyncClient | None = None
        try:
            async with self._lifecycle:
                await self._lifecycle.wait_for(lambda: self._active_requests == 0)
                client = self._client
                self._client = None
            if client is not None:
                await client.aclose()
        finally:
            async with self._lifecycle:
                self._client = None
                self._closed = True
                self._closing = False
                self._lifecycle.notify_all()

    async def astart(self) -> None:
        """在 lifespan 启动阶段创建连接池；不解析 DNS 或建立上游连接。"""

        async with self._lifecycle:
            self._require_client()

    def _require_client(self) -> httpx2.AsyncClient:
        """首次调用创建禁用环境信任、重定向和 Cookie 的共享连接池。

        已开始关闭或已经关闭时，以 CLIENT_CLOSED 原因拒绝新请求。
        """

        if self._closed or self._closing:
            raise SafeUpstreamError(SafeUpstreamErrorReason.CLIENT_CLOSED)
        if self._client is not None:
            return self._client
        limits = httpx2.Limits(
            max_connections=_MAX_CONNECTIONS,
            max_keepalive_connections=_MAX_KEEPALIVE_CONNECTIONS,
            keepalive_expiry=_KEEPALIVE_EXPIRY_SECONDS,
        )
        active_transport = self._transport
        if active_transport is None:
            verify = (
                True
                if self._tls_ca_certificate_file is None
                else build_dedicated_ca_ssl_context(self._tls_ca_certificate_file)
            )
            active_transport = httpx2.AsyncHTTPTransport(
                verify=verify,
                trust_env=False,
                proxy=None,
                limits=limits,
                retries=0,
            )
        client = httpx2.AsyncClient(
            auth=None,
            cookies=None,
            follow_redirects=False,
            limits=limits,
            proxy=None,
            timeout=httpx2.Timeout(
                connect=_CONNECT_TIMEOUT_SECONDS,
                pool=_POOL_TIMEOUT_SECONDS,
                write=_WRITE_TIMEOUT_SECONDS,
                read=_READ_TIMEOUT_SECONDS,
            ),
            transport=active_transport,
            trust_env=False,
        )
        self._client = client
        return client

    async def get_json_object(
        self, url: str, *, policy: SafeUpstreamPolicy, limits: UpstreamJsonLimits,
        diagnostic_context: UpstreamDiagnosticContext, sensitive_headers: SensitiveRequestHeaders | None = None,
    ) -> SafeUpstreamJsonResponse:
        """在同一固定端点、DNS 与响应预算内读取服务目录，GET 不附带请求体。"""
        result = await self._request(url, None, method="GET", policy=policy, limits=limits,
                                     diagnostic_context=diagnostic_context, sensitive_headers=sensitive_headers)
        if not isinstance(result, SafeUpstreamJsonResponse):
            raise TypeError("上游目录返回了非 JSON 响应")
        return result

    async def post_json_object(
        self,
        url: str,
        payload: Mapping[str, Any],
        *,
        policy: SafeUpstreamPolicy,
        limits: UpstreamJsonLimits,
        diagnostic_context: UpstreamDiagnosticContext,
        sensitive_headers: SensitiveRequestHeaders | None = None,
    ) -> SafeUpstreamJsonResponse:
        """发送 JSON POST，返回通过媒体类型、UTF-8 和 object 根节点校验的 2xx 响应。

        每次调用重新校验 URL 与 DNS，认证和关联头由适配器显式映射；请求禁止非有限数值，
        响应按解压后的字节计数。3xx 在读取正文或 Location 前拒绝，POST 不重试。

        URL、网络、截止、限额或编码失败抛出 SafeUpstreamError；非 2xx 错误正文通过
        64 KiB 和 JSON object 校验后，抛出 SafeUpstreamHttpStatusError。
        """

        response = await self._request(
            url, payload, policy=policy, limits=limits,
            diagnostic_context=diagnostic_context, sensitive_headers=sensitive_headers,
        )
        if not isinstance(response, SafeUpstreamJsonResponse):
            raise TypeError("安全上游 JSON POST 返回了不匹配的响应类型")
        return response

    async def post_frozen_json_object(
        self, url: str, payload: bytes, *, permit: FrozenJsonPermit, policy: SafeUpstreamPolicy,
        limits: UpstreamJsonLimits, diagnostic_context: UpstreamDiagnosticContext,
        sensitive_headers: SensitiveRequestHeaders,
    ) -> SafeUpstreamJsonResponse:
        """以已批准的原始 JSON 字节访问公开 HTTPS 地址，不透传跟踪头，不接受压缩响应。"""
        permit.consume(url, payload, limits)
        if tuple(name.lower() for name, _ in sensitive_headers.items()) != ("authorization",):
            raise SafeUpstreamError(SafeUpstreamErrorReason.INVALID_POLICY)
        response = await self._request(
            url, payload, policy=policy, limits=limits, diagnostic_context=diagnostic_context,
            sensitive_headers=sensitive_headers, permit=permit,
        )
        if not isinstance(response, SafeUpstreamJsonResponse):
            raise TypeError("已登记 JSON 请求返回了不匹配的响应类型")
        return response

    async def post_binary_object(
        self, url: str, payload: bytes, *, policy: SafeUpstreamPolicy,
        limits: UpstreamBinaryLimits, diagnostic_context: UpstreamDiagnosticContext,
        sensitive_headers: SensitiveRequestHeaders | None = None,
    ) -> SafeUpstreamJsonResponse:
        """传输不可变字节并共用请求总截止；请求体不经 JSON 编码，也不进入诊断正文。"""
        if not isinstance(limits, UpstreamBinaryLimits):
            raise TypeError("二进制上游调用必须提供对应限额")
        response = await self._request(
            url, payload, policy=policy, limits=limits, diagnostic_context=diagnostic_context,
            sensitive_headers=sensitive_headers, binary_request=True,
        )
        if not isinstance(response, SafeUpstreamJsonResponse):
            raise TypeError("安全上游二进制 POST 返回了不匹配的响应类型")
        return response

    async def post_ndjson_objects(
        self, url: str, payload: Mapping[str, object], *, policy: SafeUpstreamPolicy,
        limits: UpstreamJsonLimits, diagnostic_context: UpstreamDiagnosticContext,
        receive: Callable[[dict[str, object]], Awaitable[None]],
        sensitive_headers: SensitiveRequestHeaders | None = None,
    ) -> SafeUpstreamJsonResponse:
        """流式 POST 复用固定地址、连接池、绝对截止与取消清理，不重试已派发请求。"""
        response = await self._request(
            url, payload, policy=policy, limits=limits, diagnostic_context=diagnostic_context,
            sensitive_headers=sensitive_headers, receive=receive,
        )
        if not isinstance(response, SafeUpstreamJsonResponse):
            raise TypeError("安全上游 NDJSON 返回了不匹配的响应类型")
        return response

    async def post_sse_events(
        self, url: str, payload: Mapping[str, object], *, policy: SafeUpstreamPolicy,
        limits: UpstreamSseLimits, diagnostic_context: UpstreamDiagnosticContext,
        receive: Callable[[SafeUpstreamSseEvent], Awaitable[None]],
        sensitive_headers: SensitiveRequestHeaders | None = None,
    ) -> SafeUpstreamSseResponse:
        """业务 SSE 复用同一安全出口；事件正文和结束语义由消费者解释。"""
        response = await self._request(
            url, payload, policy=policy, limits=limits, diagnostic_context=diagnostic_context,
            sensitive_headers=sensitive_headers, receive_sse=receive,
        )
        if not isinstance(response, SafeUpstreamSseResponse):
            raise TypeError("安全上游 SSE 返回了不匹配的响应类型")
        return response

    async def _request(
        self,
        url: str,
        payload: Mapping[str, Any] | bytes | None,
        *,
        method: str = "POST",
        policy: SafeUpstreamPolicy,
        limits: UpstreamJsonLimits,
        diagnostic_context: UpstreamDiagnosticContext,
        sensitive_headers: SensitiveRequestHeaders | None,
        receive: Callable[[dict[str, object]], Awaitable[None]] | None = None,
        receive_sse: Callable[[SafeUpstreamSseEvent], Awaitable[None]] | None = None,
        binary_request: bool = False,
        permit: FrozenJsonPermit | None = None,
    ) -> SafeUpstreamJsonResponse | SafeUpstreamSseResponse:
        """各响应格式共用入口绝对截止、清理及唯一终态，日志与结果使用同一失败分类。

        数据阶段预留清理预算；总截止取消并回收清理任务，不重试或重新签发预算。
        """
        if not isinstance(diagnostic_context, UpstreamDiagnosticContext):
            raise TypeError("安全上游调用必须提供 UpstreamDiagnosticContext")
        observation = _UpstreamExchangeObservation(
            diagnostic_context=diagnostic_context,
            original_url=url,
            method=method,
            permit=permit,
        )
        client: httpx2.AsyncClient | None = None
        terminal_exception: BaseException | None = None
        loop = asyncio.get_running_loop()
        budget = RequestBudget.start(limits.total_deadline_seconds)
        primary_failed = False
        try:
            try:
                async with asyncio.timeout_at(budget.data_deadline):
                    client = await self._acquire_request_client()
                    if permit is not None and type(payload) is bytes:
                        observation.request_body = payload
                    elif binary_request:
                        if type(payload) is not bytes or not payload:
                            raise ValueError("上游二进制请求必须为非空不可变字节")
                        if len(payload) > min(limits.request_bytes, UpstreamBinaryLimits._request_limit_bytes):
                            raise SafeUpstreamError(SafeUpstreamErrorReason.REQUEST_TOO_LARGE)
                        observation.request_body = payload
                    elif method == "POST":
                        if not isinstance(payload, Mapping):
                            raise SafeUpstreamError(SafeUpstreamErrorReason.REQUEST_JSON_INVALID)
                        request_limit = (UpstreamImageJsonLimits._request_limit_bytes
                                         if isinstance(limits, UpstreamImageJsonLimits) else _MAX_REQUEST_BYTES)
                        observation.request_body = _encode_request_json(
                            payload, min(limits.request_bytes, request_limit))
                    # 同步编码不能靠事件循环下一次调度才认定超时，更不能在编码后重置预算。
                    if loop.time() >= budget.data_deadline:
                        raise TimeoutError
                    target = await self._resolve_target(url, policy, observation)
                    if loop.time() >= budget.data_deadline:
                        raise TimeoutError
                response = await self._send(
                    client,
                    target,
                    observation.request_body,
                    limits,
                    sensitive_headers,
                    observation,
                    budget,
                    receive,
                    receive_sse,
                    binary_request=binary_request,
                )
            except BaseException:
                primary_failed = True
                raise
            finally:
                # 先完成真实清理，再判定调用终态；清理故障不能覆盖已有业务异常或首次取消。
                if client is not None:
                    try:
                        await self._release_request_client()
                    except BaseException as exc:
                        if primary_failed and not isinstance(exc, asyncio.CancelledError):
                            self._emit_internal_failure(
                                observation, failure_stage="request_release", exception=exc,
                            )
                        if not primary_failed:
                            observation.failure_stage = "request_release"
                            raise
            if loop.time() >= budget.total_deadline:
                raise TimeoutError
            return response
        except (TimeoutError, httpx2.TimeoutException) as exc:
            terminal_exception = SafeUpstreamError(
                SafeUpstreamErrorReason.DEADLINE_EXCEEDED, http_status=observation.response_status,
                connect_failure_before_send=observation.transmission.retryable_connect_failure,
                transmission_stage=observation.transmission.stage,
            )
            observation.failure_stage = "deadline"
            raise terminal_exception from exc
        except (httpx2.HTTPError, OSError) as exc:
            terminal_exception = SafeUpstreamError(
                SafeUpstreamErrorReason.NETWORK_ERROR, http_status=observation.response_status,
                connect_failure_before_send=observation.transmission.retryable_connect_failure,
                transmission_stage=observation.transmission.stage,
            )
            if observation.failure_stage is None:
                observation.failure_stage = "network"
            raise terminal_exception from exc
        except BaseException as exc:
            terminal_exception = exc
            if isinstance(exc, asyncio.CancelledError):
                observation.failure_stage = "cancelled"
            elif observation.failure_stage is None:
                observation.failure_stage = (
                    _upstream_failure_stage(exc.reason) if isinstance(exc, SafeUpstreamError) else "unexpected"
                )
            if isinstance(exc, SafeUpstreamError) and exc.transmission_stage == "unknown":
                exc.transmission_stage = (
                    observation.transmission.stage if observation.transmission.stage != "unknown"
                    else observation.failure_stage or "unknown"
                )
            raise
        finally:
            status = (
                "success" if terminal_exception is None
                else "cancelled" if isinstance(terminal_exception, asyncio.CancelledError)
                else "failed"
            )
            if permit is not None:
                permit.complete = observation.response_complete
                permit.response_bytes = observation.response_body_bytes
            self._emit_request(observation)
            self._emit_response(observation, status=status, exception=terminal_exception)

    def _emit_request(self, observation: _UpstreamExchangeObservation) -> None:
        """至多一次输出方法、固定目标的网络位置和请求长度。"""

        if observation.request_emitted:
            return
        observation.request_emitted = True
        self._emit_diagnostic(
            DiagnosticEvent(
                event_name=DiagnosticEventName.UPSTREAM_HTTP_REQUEST,
                trace_id=observation.diagnostic_context.trace_id,
                operation_id=observation.diagnostic_context.operation_id,
                status="started",
                context={
                    "method": observation.method,
                    "invocation_ref": observation.diagnostic_context.invocation_ref,
                    "span_id": observation.span_id, "parent_span_id": observation.parent_span_id,
                    "dns_candidates": observation.dns_candidates,
                    "selected_ip": observation.selected_ip,
                    "host": observation.host_header,
                    "sni": observation.sni_hostname,
                    "body_bytes": len(observation.request_body),
                },
            )
        )

    def _emit_response(
        self,
        observation: _UpstreamExchangeObservation,
        *,
        status: str,
        exception: BaseException | None = None,
    ) -> None:
        """输出一次 HTTP 终态，只包含长度、完整性、耗时和固定失败阶段。"""

        context: dict[str, object] = {
            "method": observation.method,
            "invocation_ref": observation.diagnostic_context.invocation_ref,
            "span_id": observation.span_id, "parent_span_id": observation.parent_span_id,
            "dns_candidates": observation.dns_candidates,
            "selected_ip": observation.selected_ip,
            "host": observation.host_header,
            "sni": observation.sni_hostname,
            "status_code": observation.response_status,
            "body_bytes": observation.response_body_bytes,
            "complete": observation.response_complete,
            "media_type": observation.response_media_type,
            "failure_stage": observation.failure_stage,
        }
        finished_at_ns = _try_diagnostic_time_ns()
        if (
            observation.started_at_ns is not None
            and finished_at_ns is not None
            and finished_at_ns >= observation.started_at_ns
        ):
            context["duration_ms"] = (finished_at_ns - observation.started_at_ns) // 1_000_000
        if isinstance(exception, SafeUpstreamError):
            context["failure_reason"] = exception.reason.value
        self._emit_diagnostic(
            DiagnosticEvent(
                event_name=DiagnosticEventName.UPSTREAM_HTTP_RESPONSE,
                trace_id=observation.diagnostic_context.trace_id,
                operation_id=observation.diagnostic_context.operation_id,
                status=status,
                context=context,
                exception=exception,
            )
        )

    def _emit_internal_failure(
        self,
        observation: _UpstreamExchangeObservation,
        *,
        failure_stage: str,
        exception: BaseException,
    ) -> None:
        """在清理异常可能替换或伴随业务终态前输出一次内部失败。"""

        self._emit_diagnostic(
            DiagnosticEvent(
                event_name=DiagnosticEventName.INTERNAL_FAILURE,
                trace_id=observation.diagnostic_context.trace_id,
                operation_id=observation.diagnostic_context.operation_id,
                status="failed",
                context={"component": "safe_upstream", "failure_stage": failure_stage},
                exception=exception,
            )
        )

    def _emit_diagnostic(self, event: DiagnosticEvent) -> None:
        """隔离诊断 emitter 故障，不改变上游业务控制流。"""

        emitter = self._diagnostic_emitter
        if emitter is None:
            return
        try:
            emitter(replace(
                event, context=project_diagnostic_metadata_v1(event.context),
                exception=None if event.exception is None else project_exception_metadata_v1(event.exception),
            ))
        except BaseException:
            return

    async def _acquire_request_client(self) -> httpx2.AsyncClient:
        """取得请求执行权；释放前连接池不会关闭，关闭已开始时以 CLIENT_CLOSED 拒绝。"""

        async with self._lifecycle:
            client = self._require_client()
            self._active_requests += 1
            return client

    async def _release_request_client(self) -> None:
        """递减在途计数，最后一个请求唤醒等待中的关闭任务。

        等待生命周期锁期间的重复取消只记录首个控制流，完成计数递减和通知后才传播。
        """

        cancellation: asyncio.CancelledError | None = None
        while True:
            try:
                async with self._lifecycle:
                    if self._active_requests <= 0:
                        raise RuntimeError("安全上游客户端请求执行权计数失配")
                    self._active_requests -= 1
                    if self._active_requests == 0:
                        self._lifecycle.notify_all()
                break
            except asyncio.CancelledError as exc:
                if cancellation is None:
                    cancellation = exc
        if cancellation is not None:
            raise cancellation

    async def _resolve_target(
        self,
        url: str,
        policy: SafeUpstreamPolicy,
        observation: _UpstreamExchangeObservation,
    ) -> _ResolvedTarget:
        """重新校验 URL 和全部 DNS 候选，形成携带原始 Host/SNI 的数值 IP 目标。

        将候选和最终目标写入本次交换证据；后续发送不再解析 DNS。
        """

        parsed = _validate_url(url, policy)
        hostname = parsed.hostname
        if hostname is None:
            raise SafeUpstreamError(SafeUpstreamErrorReason.INVALID_URL)
        host = _addressing._normalize_host(hostname)
        port = _addressing._effective_port(parsed)
        origin = (parsed.scheme, host, port)
        if self._bound_origin is None:
            self._bound_origin = origin
        elif self._bound_origin != origin:
            raise SafeUpstreamError(SafeUpstreamErrorReason.CLIENT_ORIGIN_MISMATCH)

        literal = _addressing._parse_ip_literal(host)
        if literal is not None:
            _require_safe_ip_or_raise(literal)
            if observation.permit is not None and not literal.is_global:
                raise SafeUpstreamError(SafeUpstreamErrorReason.DNS_ADDRESS_DENIED)
            selected_ip = literal
            observation.dns_candidates = (str(literal),)
        else:
            if not policy.allowed_ip_networks:
                raise SafeUpstreamError(SafeUpstreamErrorReason.DNS_ADDRESS_DENIED)
            try:
                candidates = _validated_resolver_candidates(await self._resolver(host, port))
            except (OSError, ValueError) as exc:
                raise SafeUpstreamError(SafeUpstreamErrorReason.DNS_RESOLUTION_FAILED) from exc
            for candidate in candidates:
                _require_safe_ip_or_raise(candidate)
                if observation.permit is not None and not candidate.is_global:
                    raise SafeUpstreamError(SafeUpstreamErrorReason.DNS_ADDRESS_DENIED)
                if not _addressing._ip_in_allowed_networks(candidate, policy.allowed_ip_networks):
                    raise SafeUpstreamError(SafeUpstreamErrorReason.DNS_ADDRESS_DENIED)
            selected_ip = min(candidates, key=lambda item: (item.version, int(item)))
            observation.dns_candidates = tuple(str(candidate) for candidate in candidates)

        pinned_url = _addressing._pinned_url(parsed, selected_ip, port)
        target = _ResolvedTarget(
            pinned_url=pinned_url,
            host_header=_addressing._host_header(host, port, parsed.scheme),
            sni_hostname=host if literal is None and parsed.scheme == "https" else None,
            selected_ip=selected_ip,
            original_host=host,
            port=port,
            use_tls=parsed.scheme == "https",
        )
        observation.selected_ip = str(selected_ip)
        observation.pinned_url = pinned_url
        observation.host_header = target.host_header
        observation.sni_hostname = target.sni_hostname
        return target

    async def _send(
        self,
        client: httpx2.AsyncClient,
        target: _ResolvedTarget,
        request_body: bytes,
        limits: UpstreamJsonLimits,
        sensitive_headers: SensitiveRequestHeaders | None,
        observation: _UpstreamExchangeObservation,
        budget: RequestBudget,
        receive: Callable[[dict[str, object]], Awaitable[None]] | None = None,
        receive_sse: Callable[[SafeUpstreamSseEvent], Awaitable[None]] | None = None,
        *,
        binary_request: bool = False,
    ) -> SafeUpstreamJsonResponse | SafeUpstreamSseResponse:
        """通过固定 IP 发送已校验请求，按对应格式交付真实响应或流统计。

        共享连接池在本次清理前保持可用；Host/SNI 保留原目标身份，认证头由适配器验证。
        响应限额按解压后字节计数；数据和清理使用入口固定的截止，不重新延长预算。
        """

        remaining_data_seconds = budget.data_deadline - asyncio.get_running_loop().time()
        if remaining_data_seconds <= 0:
            raise TimeoutError
        # 上游可能在首个响应字节前持续计算；读取沿用数据截止的剩余额度，不被池级默认值截断。
        # 连接、排队与写入仍保持短时限；数据阶段使用原数据截止，清理使用预留的总截止。
        extensions: dict[str, object] = {"timeout": httpx2.Timeout(
            connect=_CONNECT_TIMEOUT_SECONDS, pool=_POOL_TIMEOUT_SECONDS, write=_WRITE_TIMEOUT_SECONDS,
            read=remaining_data_seconds,
        ).as_dict(), "trace": observation.transmission.trace}
        if target.sni_hostname is not None:
            extensions["sni_hostname"] = target.sni_hostname
        request_headers = {
            "Accept": ("text/event-stream" if receive_sse is not None
                       else "application/x-ndjson" if receive is not None else "application/json"),
            "Accept-Encoding": "identity",
            "Host": target.host_header,
        }
        if observation.method == "POST":
            request_headers["Content-Type"] = (
                "application/octet-stream" if binary_request else FROZEN_JSON_CONTENT_TYPE
            )
        if sensitive_headers is not None:
            request_headers.update(sensitive_headers.items())
        permit = observation.permit
        if permit is None and observation.span_id and is_safe_trace_reference(observation.diagnostic_context.trace_id):
            request_headers["traceparent"] = traceparent(observation.diagnostic_context.trace_id, observation.span_id)
        request = httpx2.Request(
            observation.method,
            target.pinned_url,
            content=request_body if observation.method == "POST" else None,
            headers=request_headers,
            extensions=extensions,
        )
        self._emit_request(observation)
        response: httpx2.Response | None = None
        response_stream: DeferredResponseStream | None = None
        data_timeout = asyncio.timeout_at(budget.data_deadline)
        primary_failed = False
        try:
            async with data_timeout:
                if permit is not None:
                    # 同一凭据的另一批可能在本批等待连接或 DNS 时收到认证拒绝。
                    if not permit.credential_available():
                        raise SafeUpstreamError(SafeUpstreamErrorReason.INVALID_POLICY)
                    permit.dispatched = True
                response = await client.send(request, auth=None, follow_redirects=False, stream=True)
                observation.response_status = response.status_code
                if permit is not None:
                    permit.status_code = response.status_code
                    if response.status_code in {401, 403}:
                        permit.on_auth_failure()
                if not isinstance(response.stream, httpx2.AsyncByteStream):
                    raise SafeUpstreamError(SafeUpstreamErrorReason.NETWORK_ERROR, http_status=response.status_code)
                response_stream = DeferredResponseStream(response.stream)
                response.stream = response_stream
                status_code = response.status_code
                if (permit is not None
                        and response.headers.get("Content-Encoding", "identity").strip().lower() != "identity"):
                    raise SafeUpstreamError(SafeUpstreamErrorReason.RESPONSE_ENCODING_INVALID, http_status=status_code)
                observation.response_media_type = response.headers.get("Content-Type")
                content_type = observation.response_media_type or ""
                if 300 <= status_code < 400:
                    raise SafeUpstreamError(
                        SafeUpstreamErrorReason.REDIRECT_DENIED,
                        http_status=status_code,
                    )
                result: SafeUpstreamJsonResponse | SafeUpstreamSseResponse
                if receive_sse is not None and 200 <= status_code < 300:
                    if not isinstance(limits, UpstreamSseLimits):
                        raise TypeError("SSE 请求必须提供独立的流和事件限额")
                    if not _body.is_stream_content_type(content_type, "text/event-stream"):
                        raise SafeUpstreamError(SafeUpstreamErrorReason.RESPONSE_CONTENT_TYPE_INVALID,
                                                http_status=status_code)
                    try:
                        count, _ = await _sse.read_events(
                            observation.observe_chunks(response.aiter_bytes()), maximum=limits.stream_response_bytes,
                            event_maximum=limits.success_response_bytes, receive=receive_sse)
                    except OverflowError as exc:
                        raise SafeUpstreamError(SafeUpstreamErrorReason.RESPONSE_TOO_LARGE,
                                                http_status=status_code) from exc
                    except _sse.SseStreamError as exc:
                        raise SafeUpstreamError(SafeUpstreamErrorReason.RESPONSE_JSON_INVALID,
                                                http_status=status_code) from exc
                    observation.response_complete = True
                    result = SafeUpstreamSseResponse(status_code=status_code, event_count=count,
                        response_metadata=_response_metadata_from_headers(response.headers))
                elif receive is not None and 200 <= status_code < 300:
                    if not _body.is_stream_content_type(content_type, "application/x-ndjson", "application/ndjson"):
                        raise SafeUpstreamError(SafeUpstreamErrorReason.RESPONSE_CONTENT_TYPE_INVALID,
                                                http_status=status_code)
                    try:
                        last, _ = await _ndjson.read_objects(
                            observation.observe_chunks(response.aiter_bytes()), maximum=limits.success_response_bytes,
                            decode=lambda body: _parse_response_object(body, http_status=status_code), receive=receive,
                        )
                    except OverflowError as exc:
                        raise SafeUpstreamError(SafeUpstreamErrorReason.RESPONSE_TOO_LARGE,
                                                http_status=status_code) from exc
                    except _ndjson.EmptyStreamError as exc:
                        raise SafeUpstreamError(SafeUpstreamErrorReason.RESPONSE_JSON_INVALID,
                                                http_status=status_code) from exc
                    observation.response_complete = True
                    result = SafeUpstreamJsonResponse(status_code=status_code, data=last,
                        response_metadata=_response_metadata_from_headers(response.headers))
                else:
                    response_limit = (
                        limits.success_response_bytes if 200 <= status_code < 300 else limits.error_response_bytes
                    )
                    try:
                        # 不交给解码器。已由内存传输加载的未压缩响应只读其原始缓存。
                        chunks = (response.aiter_raw() if permit is not None and not response.is_stream_consumed
                                  else response.aiter_bytes())
                        response_body = await _body._read_limited_body(
                            observation.observe_chunks(chunks), response_limit)
                    except _body._ResponseBodyTooLargeError as exc:
                        raise SafeUpstreamError(
                            SafeUpstreamErrorReason.RESPONSE_TOO_LARGE,
                            http_status=status_code,
                        ) from exc
                    observation.response_complete = True
                    if not _body.is_json_content_type(content_type):
                        raise SafeUpstreamError(
                            SafeUpstreamErrorReason.RESPONSE_CONTENT_TYPE_INVALID, http_status=status_code,
                        )
                    parsed = _parse_response_object(response_body, http_status=status_code)
                    response_metadata = _response_metadata_from_headers(response.headers)
                    if not 200 <= status_code < 300:
                        raise SafeUpstreamHttpStatusError(
                            status_code,
                            parsed,
                            response_metadata=response_metadata,
                        )
                    result = SafeUpstreamJsonResponse(
                        status_code=status_code,
                        data=parsed,
                        response_metadata=response_metadata,
                    )
                if asyncio.get_running_loop().time() >= budget.data_deadline:
                    raise TimeoutError
                return result
        except BaseException as exc:
            primary_failed = True
            if isinstance(exc, TimeoutError) and data_timeout.expired():
                observation.transmission.confirm_data_deadline()
            raise
        finally:
            try:
                if response is not None:
                    close_task = asyncio.create_task(
                        close_response(response, response_stream, deadline=budget.total_deadline),
                        name="safe-upstream-response-close",
                    )
                    close_failure, cancellation = await await_owned_cleanup(close_task)
                    if close_failure is not None and (primary_failed or cancellation is not None):
                        self._emit_internal_failure(
                            observation, failure_stage="response_close", exception=close_failure,
                        )
                    if not primary_failed:
                        if cancellation is not None:
                            raise cancellation
                        if close_failure is not None:
                            observation.failure_stage = "response_close"
                            if isinstance(close_failure, TimeoutError | asyncio.CancelledError):
                                raise close_failure
                            if isinstance(close_failure, Exception):
                                raise SafeUpstreamError(
                                    SafeUpstreamErrorReason.NETWORK_ERROR, http_status=observation.response_status,
                                ) from close_failure
                            raise close_failure
            finally:
                # Request 不消费 Cookie jar；清空响应 Cookie，不改变原失败优先级。
                client.cookies.clear()


def _response_metadata_from_headers(headers: httpx2.Headers) -> SafeUpstreamResponseMetadata | None:
    """仅传播恰好一个且符合 SafeRef 的 X-Trace-Id，否则返回 None。

    业务适配器不取得其他原始响应 Header；协议若要求 Trace，须自行把回执缺失作为协议失败，
    不能从缺失、重复或非法 Header 中猜测值或回显原文。
    """

    trace_values = headers.get_list("X-Trace-Id")
    if len(trace_values) != 1 or not is_safe_trace_reference(trace_values[0]):
        return None
    return SafeUpstreamResponseMetadata(trace_id=trace_values[0])


@dataclass(frozen=True)
class _ResolvedTarget:
    """完成 DNS 固定后的内部请求目标。

    字段:
        pinned_url（str）表示 host 已替换为验证后数值 IP 且不会再次触发 DNS 的请求 URL。
        host_header（str）表示保留原始目标主机和必要非默认端口的 HTTP Host 值。
        sni_hostname（str | None）表示 HTTPS 证书校验使用的原始域名；HTTP 或 IP 字面量目标为空。
        selected_ip（IpAddress）表示从全部已准入 DNS 候选中确定性选取的连接地址。
        original_host（str）表示校验、allowlist 与审计语义使用的规范化原始主机。
        port（int）表示校验后实际连接的有效端口。
        use_tls（bool）表示目标 scheme 是否要求 TLS 握手和证书校验。
    """

    pinned_url: str
    host_header: str
    sni_hostname: str | None
    selected_ip: IpAddress
    original_host: str
    port: int
    use_tls: bool


def parse_allowed_ip_cidrs(raw_value: object, field_name: str) -> tuple[IpNetwork, ...]:
    """把逗号分隔文本或字符串序列解析为保留声明顺序的 IPv4/IPv6 网段。

    空值返回空元组；非法 CIDR、host bits、重复网段和 /0 均以带配置字段名的 ValueError 拒绝。
    """

    if raw_value is None:
        return ()
    if isinstance(raw_value, str):
        items = [item.strip() for item in raw_value.split(",") if item.strip()]
    elif isinstance(raw_value, list | tuple):
        if any(not isinstance(item, str) for item in raw_value):
            raise ValueError(f"{field_name} 只能包含字符串 CIDR")
        items = [item.strip() for item in raw_value if item.strip()]
    else:
        raise ValueError(f"{field_name} 必须是逗号分隔 CIDR 或字符串列表")
    networks: list[IpNetwork] = []
    for item in items:
        try:
            network = ip_network(item, strict=True)
        except ValueError as exc:
            raise ValueError(f"{field_name} 包含非法 CIDR") from exc
        if network.prefixlen == 0:
            raise ValueError(f"{field_name} 不得包含 /0")
        if network in networks:
            raise ValueError(f"{field_name} 不得包含重复 CIDR")
        networks.append(network)
    return tuple(networks)


def _validate_url(url: str, policy: SafeUpstreamPolicy) -> SplitResult:
    """校验 URL 结构、规范 endpoint 和精确路径，返回拆分结果。

    非法 URL、未准入目标及禁止类别的 IP 均转换为脱敏 SafeUpstreamError。
    """

    try:
        validated = validate_uncredentialed_http_url_parts(url, "upstream_url")
        parsed = validated.parsed
        port = _addressing._effective_port(parsed)
        host = _addressing._normalize_host(validated.hostname)
        _addressing._require_controlled_path(parsed.path)
    except ValueError as exc:
        raise SafeUpstreamError(SafeUpstreamErrorReason.INVALID_URL) from exc
    if parsed.path not in policy.allowed_paths:
        raise SafeUpstreamError(SafeUpstreamErrorReason.TARGET_NOT_ALLOWED)
    if not any(_endpoint_matches(endpoint, host, port, parsed.scheme) for endpoint in policy.endpoints):
        raise SafeUpstreamError(SafeUpstreamErrorReason.TARGET_NOT_ALLOWED)
    literal = _addressing._parse_ip_literal(host)
    if literal is not None:
        _require_safe_ip_or_raise(literal)
    return parsed


def _endpoint_matches(endpoint: AllowedUpstreamEndpoint, host: str, port: int, scheme: str) -> bool:
    """匹配规范主机与有效端口；未固定端口时使用对应 HTTP(S) 默认端口。"""

    expected_port = _addressing._default_port(scheme) if endpoint.port is None else endpoint.port
    return endpoint.host == host and expected_port == port


def _require_safe_ip_or_raise(address: IpAddress) -> None:
    """把 DNS 候选或 URL 字面量中的禁止 IP 转为 DNS_ADDRESS_DENIED 出站异常。"""

    try:
        require_safe_upstream_ip(address)
    except ValueError as exc:
        raise SafeUpstreamError(SafeUpstreamErrorReason.DNS_ADDRESS_DENIED) from exc


def _upstream_failure_stage(reason: SafeUpstreamErrorReason) -> str:
    """把安全上游原因映射为诊断使用的真实失败阶段。"""

    if reason in {
        SafeUpstreamErrorReason.DNS_RESOLUTION_FAILED,
        SafeUpstreamErrorReason.DNS_ADDRESS_DENIED,
    }:
        return "dns"
    if reason in {
        SafeUpstreamErrorReason.REQUEST_TOO_LARGE,
        SafeUpstreamErrorReason.REQUEST_JSON_INVALID,
    }:
        return "request"
    if reason in {
        SafeUpstreamErrorReason.RESPONSE_TOO_LARGE,
        SafeUpstreamErrorReason.RESPONSE_CONTENT_TYPE_INVALID,
        SafeUpstreamErrorReason.RESPONSE_ENCODING_INVALID,
        SafeUpstreamErrorReason.RESPONSE_JSON_INVALID,
        SafeUpstreamErrorReason.RESPONSE_JSON_NOT_OBJECT,
        SafeUpstreamErrorReason.REDIRECT_DENIED,
        SafeUpstreamErrorReason.UPSTREAM_HTTP_ERROR,
    }:
        return "response"
    if reason is SafeUpstreamErrorReason.DEADLINE_EXCEEDED:
        return "deadline"
    if reason is SafeUpstreamErrorReason.NETWORK_ERROR:
        return "network"
    if reason is SafeUpstreamErrorReason.CLIENT_CLOSED:
        return "lifecycle"
    return "target_validation"


def _encode_request_json(payload: Mapping[str, Any], max_bytes: int) -> bytes:
    """把 JSON object 紧凑编码为不转义中文的 UTF-8 字节，并核对编码后大小。

    不可序列化值、NaN/Infinity 或超限请求抛出对应 SafeUpstreamError。
    """

    try:
        body = json.dumps(
            dict(payload),
            allow_nan=False,
            ensure_ascii=False,
            separators=(",", ":"),
        ).encode("utf-8")
    except (TypeError, ValueError) as exc:
        raise SafeUpstreamError(SafeUpstreamErrorReason.REQUEST_JSON_INVALID) from exc
    if len(body) > max_bytes:
        raise SafeUpstreamError(SafeUpstreamErrorReason.REQUEST_TOO_LARGE)
    return body


def _parse_response_object(body: bytes, *, http_status: int) -> JsonObject:
    """解码 JSON 正文或一条 NDJSON 记录，编码、语法与根类型错误保留实际 HTTP 状态。"""
    try:
        text = body.decode("utf-8", errors="strict")
    except UnicodeDecodeError as exc:
        raise SafeUpstreamError(SafeUpstreamErrorReason.RESPONSE_ENCODING_INVALID, http_status=http_status) from exc
    try:
        return decode_strict_json_object(text)
    except _body._StrictJsonRootNotObjectError as exc:
        raise SafeUpstreamError(SafeUpstreamErrorReason.RESPONSE_JSON_NOT_OBJECT, http_status=http_status) from exc
    except ValueError as exc:
        raise SafeUpstreamError(SafeUpstreamErrorReason.RESPONSE_JSON_INVALID, http_status=http_status) from exc


def _validated_resolver_candidates(value: object) -> tuple[IpAddress, ...]:
    """要求解析器返回非空 IP 元组并保留候选顺序；非法结果按 DNS 失败关闭。"""

    if not isinstance(value, tuple) or not value:
        raise SafeUpstreamError(SafeUpstreamErrorReason.DNS_RESOLUTION_FAILED)
    candidates: list[IpAddress] = []
    for candidate in value:
        if not isinstance(candidate, IPv4Address | IPv6Address):
            raise SafeUpstreamError(SafeUpstreamErrorReason.DNS_RESOLUTION_FAILED)
        candidates.append(candidate)
    return tuple(candidates)
