"""统一安全出站 HTTP 与 TCP/TLS readiness 边界。

本包不依赖应用、工具、模型或 API 层，提供受控目标、请求与响应限额、错误分类及异步 POST 客户端。
请求支持 JSON 与二进制，响应支持严格 JSON object、NDJSON 和 SSE。TCP/TLS 探针不创建 HTTP
连接池。具体业务 adapter 只能提供已审核目标，不能把用户输入直接变成 URL 或网络端点。
"""

from agent_contracts.observability.diagnostics import UpstreamDiagnosticContext
from safe_upstream.client import (
    AllowedUpstreamEndpoint,
    IpNetwork,
    SafeNetworkReachabilityProbe,
    SafeNetworkReachabilityTarget,
    SafeUpstreamBinaryClientPort,
    SafeUpstreamError,
    SafeUpstreamErrorReason,
    SafeUpstreamHttpStatusError,
    SafeUpstreamJsonClient,
    SafeUpstreamJsonClientPort,
    SafeUpstreamJsonResponse,
    SafeUpstreamPolicy,
    SafeUpstreamResponseMetadata,
    SafeUpstreamSseClientPort,
    SafeUpstreamSseEvent,
    SafeUpstreamSseResponse,
    SafeUpstreamStreamingClientPort,
    UpstreamBinaryLimits,
    UpstreamImageJsonLimits,
    UpstreamJsonLimits,
    UpstreamSseLimits,
    decode_strict_json_object,
    parse_allowed_ip_cidrs,
    probe_loopback_tcp,
)
from safe_upstream.credentials import SensitiveRequestHeaders
from safe_upstream.tls import (
    SafeUpstreamTlsConfigurationError,
    build_dedicated_ca_ssl_context,
    validate_dedicated_ca_pem,
)
from safe_upstream.url_policy import (
    AllowedUpstreamHost,
    ValidatedHttpUrl,
    format_upstream_authority,
    is_allowed_upstream_url,
    normalize_allowed_upstream_url,
    parse_allowed_upstream_hosts,
    url_uses_domain,
    validate_allowed_upstream_url,
    validate_uncredentialed_http_url,
    validate_uncredentialed_http_url_parts,
)

__all__ = [
    "AllowedUpstreamEndpoint",
    "AllowedUpstreamHost",
    "ValidatedHttpUrl",
    "IpNetwork",
    "SafeUpstreamError",
    "SafeUpstreamErrorReason",
    "SafeUpstreamHttpStatusError",
    "SafeUpstreamJsonClient",
    "SafeUpstreamJsonClientPort",
    "SafeUpstreamBinaryClientPort",
    "SafeUpstreamStreamingClientPort",
    "SafeUpstreamSseClientPort",
    "SafeUpstreamSseEvent",
    "SafeUpstreamSseResponse",
    "SafeUpstreamJsonResponse",
    "SafeUpstreamPolicy",
    "SafeUpstreamResponseMetadata",
    "SafeUpstreamTlsConfigurationError",
    "SafeNetworkReachabilityProbe",
    "SafeNetworkReachabilityTarget",
    "SensitiveRequestHeaders",
    "UpstreamJsonLimits",
    "UpstreamImageJsonLimits",
    "UpstreamSseLimits",
    "UpstreamBinaryLimits",
    "UpstreamDiagnosticContext",
    "build_dedicated_ca_ssl_context",
    "decode_strict_json_object",
    "format_upstream_authority",
    "parse_allowed_ip_cidrs",
    "probe_loopback_tcp",
    "parse_allowed_upstream_hosts",
    "url_uses_domain",
    "validate_allowed_upstream_url",
    "validate_uncredentialed_http_url",
    "validate_uncredentialed_http_url_parts",
    "validate_dedicated_ca_pem",
    "is_allowed_upstream_url",
    "normalize_allowed_upstream_url",
]
