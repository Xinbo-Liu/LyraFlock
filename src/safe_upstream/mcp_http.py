"""MCP 的精确目标、公共 DNS 与分层流预算。"""

from __future__ import annotations

import asyncio
import math
import re
from collections import deque
from collections.abc import AsyncIterator
from dataclasses import dataclass, field
from ipaddress import IPv6Address
from typing import Literal
from urllib.parse import urlencode

from httpx2 import AsyncByteStream, ConnectError, HTTPError, ReadError, ReadTimeout, Request, Response

from safe_upstream import _addressing, parse_allowed_ip_cidrs
from safe_upstream.sdk_http import Address, LimitedStream, SdkHttpPolicy
from safe_upstream.url_policy import ValidatedHttpUrl, require_safe_upstream_ip

_SSE_SEGMENTS = re.compile(rb"[^\r\n]+|[\r\n]+")


@dataclass(frozen=True, slots=True)
class McpHttpPolicy(SdkHttpPolicy):
    """仅消费已经过部署交集校验的目标与参数，查询值不参与错误或状态展示。"""

    network_mode: Literal["public_dns", "explicit_cidrs"] = "public_dns"
    query_parameters: tuple[tuple[str, str], ...] = field(default=(), repr=False)
    allow_private_http: bool = False
    max_sse_event_bytes: int = 1024 * 1024
    subscription_window_bytes: int = 16 * 1024 * 1024
    subscription_idle_seconds: float = 60.0

    def __post_init__(self) -> None:
        """公共模式必须为 HTTPS 域名；HTTP 例外必须绑定明确私网。"""
        target = SdkHttpPolicy.validated_target(self)
        _addressing._require_controlled_path(target.parsed.path)
        networks = parse_allowed_ip_cidrs(self.allowed_ip_cidrs, "allowed_ip_cidrs")
        object.__setattr__(self, "_networks", networks)
        literal = _addressing._parse_ip_literal(target.hostname)
        if self.network_mode == "public_dns":
            if networks or self.allow_private_http or target.parsed.scheme != "https" or literal is not None:
                raise ValueError("MCP 公网 DNS 必须使用 HTTPS 域名")
        elif self.network_mode == "explicit_cidrs":
            if not networks or (target.parsed.scheme != "https" and not self.allow_private_http):
                raise ValueError("MCP 私网出站必须声明网段与 HTTP 例外")
        else:
            raise ValueError("MCP 网络模式不受支持")
        if literal is not None:
            self.require_address(literal)
        if (not math.isfinite(self.timeout_seconds) or not 0 < self.timeout_seconds <= 120
                or type(self.max_body_bytes) is not int or not 0 < self.max_body_bytes <= 4 * 1024 * 1024
                or type(self.max_sse_event_bytes) is not int or not 0 < self.max_sse_event_bytes <= 4 * 1024 * 1024
                or type(self.subscription_window_bytes) is not int
                or not 0 < self.subscription_window_bytes <= 64 * 1024 * 1024
                or not math.isfinite(self.subscription_idle_seconds) or not 0 < self.subscription_idle_seconds <= 60):
            raise ValueError("MCP 传输预算非法")
        if type(self.query_parameters) is not tuple or len(self.query_parameters) > 32:
            raise ValueError("MCP 查询参数必须是有限的不可变映射")
        names: set[str] = set()
        for pair in self.query_parameters:
            if type(pair) is not tuple or len(pair) != 2:
                raise ValueError("MCP 查询参数非法")
            name, value = pair
            if (not isinstance(name, str) or not isinstance(value, str) or not name or name in names
                    or len(name) > 128 or len(value) > 2048
                    or any(ord(char) < 32 or ord(char) == 127 for char in name + value)):
                raise ValueError("MCP 查询参数非法")
            names.add(name)
        if len(self.request_url.encode("utf-8")) > 8192:
            raise ValueError("MCP 请求地址超过上限")

    @property
    def request_url(self) -> str:
        """只用声明式键值生成一次查询串，不能混入原 URL 的 query 或 fragment。"""
        return self.endpoint + ("?" + urlencode(sorted(self.query_parameters)) if self.query_parameters else "")

    def validated_target(self) -> ValidatedHttpUrl:
        """保留原纯校验结果，仅附加已校验的规范编码查询串。"""
        target = SdkHttpPolicy.validated_target(self)
        query = urlencode(sorted(self.query_parameters))
        return ValidatedHttpUrl(self.request_url, target.parsed._replace(query=query))

    def require_address(self, address: Address) -> None:
        """全部 DNS 候选都要符合模式，映射地址不得绕过保护地址与公共单播约束。"""
        require_safe_upstream_ip(address)
        mapped = address.ipv4_mapped if isinstance(address, IPv6Address) else None
        if address.is_loopback or (mapped is not None and mapped.is_loopback):
            raise ConnectError("MCP 上游 DNS 地址未获准入")
        if self.network_mode == "public_dns":
            if not address.is_global or address.is_reserved or mapped is not None:
                raise ConnectError("MCP 上游 DNS 地址不是公共单播地址")
        else:
            SdkHttpPolicy.require_address(self, address)
            if self.endpoint.split(":", 1)[0].lower() == "http" and (not address.is_private or address.is_reserved):
                raise ConnectError("MCP HTTP 例外只允许隔离私网地址")

    def response_stream(self, request: Request, response: Response) -> AsyncByteStream:
        """订阅 POST 或宿主以 mcp_subscription=True 标记的 GET 使用滚动窗口。

        SDK 的业务恢复也使用 GET；未标记的 GET 保留总正文上限，响应头不能授予订阅预算。
        """
        if response.headers.get("content-type", "").split(";", 1)[0].strip().lower() != "text/event-stream":
            return SdkHttpPolicy.response_stream(self, request, response)
        if not isinstance(response.stream, AsyncByteStream):
            raise ReadError("SDK 响应流类型非法")
        subscription = (
            request.method == "GET" and request.extensions.get("mcp_subscription") is True
            or request.method == "POST" and request.headers.get("mcp-method") == "subscriptions/listen"
        )
        return _McpEventStream(response.stream, self, subscription=subscription)


class _McpEventStream(LimitedStream):
    """在 SDK 解析前限制事件、滚动字节和空闲时间；不保留完整流或无界计数条目。"""

    def __init__(self, stream: AsyncByteStream, policy: McpHttpPolicy, *, subscription: bool) -> None:
        super().__init__(stream, policy.max_body_bytes)
        self._policy, self._subscription = policy, subscription

    async def __aiter__(self) -> AsyncIterator[bytes]:
        total = event_bytes = line_bytes = window_bytes = 0
        pending_cr = end_after_cr = False
        windows: deque[tuple[int, int]] = deque()
        iterator = self._stream.__aiter__()
        loop = asyncio.get_running_loop()
        try:
            while True:
                try:
                    async with asyncio.timeout(self._policy.subscription_idle_seconds):
                        chunk = await anext(iterator)
                except StopAsyncIteration:
                    return
                total += len(chunk)
                if not self._subscription and total > self._limit:
                    raise ReadError("MCP 业务响应正文超过允许上限")
                second = int(loop.time())
                # 保留当前秒及前 60 秒的桶，至多 61 项，边界采用保守计数。
                while windows and windows[0][0] < second - 60:
                    window_bytes -= windows.popleft()[1]
                if windows and windows[-1][0] == second:
                    _, count = windows.pop()
                    windows.append((second, count + len(chunk)))
                else:
                    windows.append((second, len(chunk)))
                window_bytes += len(chunk)
                if self._subscription and window_bytes > self._policy.subscription_window_bytes:
                    raise ReadError("MCP 订阅流超过滚动字节预算")
                # 普通字节连续计长；CR/LF 成段扫描后逐字节保留边界，不复制正文。
                for segment in _SSE_SEGMENTS.finditer(chunk):
                    start, end = segment.span()
                    if chunk[start] not in (10, 13):
                        if pending_cr:
                            if end_after_cr:
                                event_bytes = 0
                            pending_cr = end_after_cr = False
                        event_bytes += end - start
                        if event_bytes > self._policy.max_sse_event_bytes:
                            raise ReadError("MCP SSE 事件超过允许上限")
                        line_bytes += end - start
                        continue
                    for byte in memoryview(chunk)[start:end]:
                        if pending_cr and byte != 10:
                            if end_after_cr:
                                event_bytes = 0
                            pending_cr = end_after_cr = False
                        event_bytes += 1
                        if event_bytes > self._policy.max_sse_event_bytes:
                            raise ReadError("MCP SSE 事件超过允许上限")
                        if pending_cr:
                            if end_after_cr:
                                event_bytes = 0
                            pending_cr = end_after_cr = False
                            continue
                        if byte == 13:
                            pending_cr, end_after_cr = True, line_bytes == 0
                        elif line_bytes == 0:
                            event_bytes = 0
                        line_bytes = 0
                yield chunk
        except TimeoutError:
            self._rejected = True
            raise ReadTimeout("MCP SSE 流超过空闲截止") from None
        except HTTPError:
            self._rejected = True
            raise
