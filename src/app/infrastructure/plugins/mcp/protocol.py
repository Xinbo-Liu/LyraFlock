"""结合传输证据与 SDK 元数据响应，裁定失败原因并协商批准的协议版本。"""

from __future__ import annotations

from collections.abc import Callable, Iterator, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from typing import TYPE_CHECKING

from pydantic import ValidationError

from app.infrastructure.plugins.mcp.profile import McpPluginError
from app.schemas.mcp_configuration import McpProtocolPolicy

if TYPE_CHECKING:
    from mcp.client.session import ClientSession
    from mcp.shared.exceptions import MCPError

    from app.infrastructure.plugins.mcp.transport import McpTransportObserver

MODERN_VERSION = "2026-07-28"


@dataclass(slots=True)
class MetadataEvidence:
    """一次元数据请求的线上事实，不保存 URL、头或上游消息。"""

    method: str
    status: int | None = None
    rpc_code: int | None = None
    bare_legacy_400: bool = False
    legacy_session: bool = False

    def session_failure(self, version: object) -> McpPluginError | None:
        """旧会话头与现代版本不能同时采用，JSON 与 SSE 共用同一诊断。"""
        if self.legacy_session and version == MODERN_VERSION:
            return McpPluginError("mcp_protocol_session_mismatch", "MCP 初始化的旧会话标识与协议版本冲突")
        return None


class _MetadataFailure(McpPluginError):
    """稳定失败码及本次仍可尝试的批准版本，两者来自同一次诊断。"""

    def __init__(self, code: str, message: str, alternatives: Sequence[str] = ()) -> None:
        super().__init__(code, message)
        self.alternatives = alternatives


_AUTHORIZATION_DENIED = ("mcp_authorization_denied", "MCP 服务拒绝了本次请求的授权")
_NO_PROTOCOL = ("mcp_protocol_unsupported", "MCP 服务协商的版本不在本实例批准的集合内")
_NO_TOOLS = ("mcp_tools_unsupported", "MCP 服务未声明工具能力")
_HTTP_FAILURES = {
    401: ("mcp_authentication_failed", "MCP 服务未接受本次请求的认证"),
    403: _AUTHORIZATION_DENIED,
    429: ("mcp_rate_limited", "MCP 服务限制了本次请求的频率"),
}


def _metadata_failure(error: MCPError, evidence: MetadataEvidence, requested: str,
                      alternatives: Sequence[str]) -> _MetadataFailure | None:
    """优先采信 HTTP 状态，只有与当前请求相符的 RPC 证据才可解释错误或换路。"""
    import mcp_types as types

    status = evidence.status
    if status is None:
        return None
    if status in _HTTP_FAILURES:
        return _MetadataFailure(*_HTTP_FAILURES[status])
    if status >= 500:
        return _MetadataFailure("mcp_upstream_unavailable", "MCP 上游服务暂不可用")
    legacy_probe = evidence.bare_legacy_400 and evidence.method == "server/discover"
    unknown = _MetadataFailure("mcp_start_failed", "MCP 元数据请求失败，当前证据不足以确定原因",
                               alternatives if legacy_probe else ())
    if status != 200 and not (status in {400, 404} and evidence.rpc_code == error.code):
        return unknown
    if error.code == types.METHOD_NOT_FOUND:
        if len(error.message) > 512:
            return unknown
        message = " ".join(error.message.lower().split()).removesuffix(".")
        prefix, separator, reason = message.partition(":")
        denial = message
        if separator and prefix.strip() in {"request failed", "error", "authentication failed", "authorization failed"}:
            denial = reason.strip()
        if denial in {"unauthorized", "401 unauthorized", "http 401 unauthorized", "unauthorized access"} or (
                prefix.strip() == "unauthorized" and reason.strip() in {
                    "access denied", "authentication required", "invalid credentials", "invalid token"}):
            return _MetadataFailure(*_AUTHORIZATION_DENIED)
        method = evidence.method
        if isinstance(error.data, str) and error.data != method:
            return unknown
        if (message in {"method not found", "method unavailable", "unknown method",
                "method not supported", f"method not found: {method}", f"unknown method: {method}"}
                or error.data == method and message in {"", "not found", "unavailable"}):
            return _MetadataFailure("mcp_method_not_found", "MCP 服务缺少本次请求的方法", alternatives)
    if error.code == types.UNSUPPORTED_PROTOCOL_VERSION:
        try:
            version = types.UnsupportedProtocolVersionErrorData.model_validate(error.data, strict=True)
        except ValidationError:
            return unknown
        if version.requested == requested and requested not in version.supported:
            return _MetadataFailure("mcp_protocol_unsupported", "MCP 服务明确拒绝了请求的协议版本",
                                    [item for item in alternatives if item in version.supported])
    return unknown


@contextmanager
def metadata_request(observer: McpTransportObserver, method: str, version: str,
                     alternatives: Sequence[str] = ()) -> Iterator[MetadataEvidence]:
    """只在当前 SDK 调用内接受线上证据，目录分页和另一种握手各自独立取证。"""
    from mcp.shared.exceptions import MCPError

    evidence = MetadataEvidence(method)
    observer.metadata = evidence
    try:
        yield evidence
    except MCPError as error:
        observer.check_decoded((error.message, error.data))
        if observer.failure_code:
            raise McpPluginError(observer.failure_code, "MCP 响应超过安全内容边界") from None
        failure = _metadata_failure(error, evidence, version, alternatives)
        if failure is None:
            raise  # 尚无 HTTP 回应，原异常链供启动边界识别网络失败。
        raise failure from None
    finally:
        observer.metadata = None


def _discovery(raw: dict[str, object], policy: McpProtocolPolicy) -> dict[str, object]:
    """显式具名规则只做等价字段映射，不补造缺失协议语义。"""
    if "discovery_version_alias.v1" not in policy.compatibility_rules:
        return raw
    standard, alias = raw.get("supportedVersions"), raw.get("protocolVersions")
    if alias is None and "protocolVersions" not in raw:
        return raw
    if (not isinstance(alias, list) or not alias or any(not isinstance(item, str) for item in alias)
            or "supportedVersions" in raw and standard != alias):
        raise McpPluginError("mcp_compatibility_conflict", "MCP 发现响应中的版本声明冲突")
    return {**{key: value for key, value in raw.items() if key != "protocolVersions"},
            "supportedVersions": alias if standard is None else standard}


async def negotiate_mcp(session: ClientSession, policy: McpProtocolPolicy, observer: McpTransportObserver, *,
                        inspect_result: Callable[[dict[str, object]], None]) -> str:
    """按批准顺序尝试握手，仅在方法缺失、版本证据或现代发现的裸 400 允许时换路。"""
    import mcp_types as types

    versions = policy.preferred_versions
    legacy: list[str] = [version for version in versions if version != MODERN_VERSION]
    paths = list(dict.fromkeys("modern" if version == MODERN_VERSION else "legacy" for version in versions))
    for index, path in enumerate(paths):
        has_next = index + 1 < len(paths)
        try:
            if path == "modern":
                with metadata_request(observer, "server/discover", MODERN_VERSION, legacy if has_next else ()):
                    raw = await session.send_discover(MODERN_VERSION)
                inspect_result(raw)
                discovery = types.DiscoverResult.model_validate(_discovery(raw, policy))
                if discovery.capabilities.tools is None:
                    raise McpPluginError(*_NO_TOOLS)
                if MODERN_VERSION in discovery.supported_versions:
                    session.adopt(discovery)
                    return MODERN_VERSION
                legacy = [version for version in legacy if version in discovery.supported_versions]
                if not legacy or not has_next:
                    raise McpPluginError(*_NO_PROTOCOL)
            else:
                remaining = (MODERN_VERSION,) if has_next else ()
                with metadata_request(observer, "initialize", legacy[0], remaining) as evidence:
                    result = await session.send_request(types.InitializeRequest(params=types.InitializeRequestParams(
                        protocol_version=legacy[0], capabilities=types.ClientCapabilities(),
                        client_info=types.Implementation(name="lyraflock-mcp-host", version="2"),
                    )), types.InitializeResult)
                inspect_result(result.model_dump(mode="json", by_alias=True, exclude_none=True))
                if result.capabilities.tools is None:
                    raise McpPluginError(*_NO_TOOLS)
                if result.protocol_version in legacy:
                    session.adopt(result)
                    await session.send_notification(types.InitializedNotification())
                    return result.protocol_version
                if failure := evidence.session_failure(result.protocol_version):
                    # SSE 保持流式读取；已创建的旧会话只能按旧路径关闭，不能发送现代协议请求。
                    raise failure
                if result.protocol_version != MODERN_VERSION or not has_next:
                    raise McpPluginError(*_NO_PROTOCOL)
        except _MetadataFailure as error:
            if not error.alternatives:
                raise
            if path == "modern":
                legacy = list(error.alternatives)
    raise McpPluginError(*_NO_PROTOCOL)
