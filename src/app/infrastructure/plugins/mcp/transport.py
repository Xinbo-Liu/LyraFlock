"""MCP 资源代次的元数据预算与通知流观察；实际出站仍由原安全传输裁决。"""

from collections.abc import AsyncIterator, Callable

from httpx2 import AsyncByteStream, ReadError, Request, RequestError, Response, SyncByteStream

from agent_contracts.foundation.strict_json import loads_strict_json
from app.infrastructure.plugins.mcp.credentials import contains_credential
from app.infrastructure.plugins.mcp.profile import McpPluginError
from app.infrastructure.plugins.mcp.protocol import MetadataEvidence


class McpTransportObserver:
    """约束元数据预算和通知流，记录当前请求的有界事实供协议层裁决。"""

    def __init__(self, discovery_bytes: int, notify: Callable[[str], None], secrets: tuple[str, ...]) -> None:
        self._limit, self._notify = discovery_bytes, notify
        self._received = 0
        self._get_started = False
        self._secret_values = secrets
        self.secrets = tuple(secret.encode("ascii") for secret in secrets)
        self.failure_code: str | None = None
        self.metadata: MetadataEvidence | None = None

    def check_decoded(self, value: object) -> None:
        """拒绝 JSON 转义后才可见的凭据回显，包括成功结果和 RPC 错误。"""
        if contains_credential(value, self._secret_values):
            self.failure_code = "mcp_credential_echo"
            raise McpPluginError(self.failure_code, "MCP 响应包含凭据回显，内容已拒绝") from None

    def clear_secrets(self) -> None:
        """资源关闭时释放两种用于回显检测的凭据表示。"""
        self._secret_values, self.secrets = (), ()

    async def request(self, request: Request) -> None:
        """记录协议方法供预算分类；拒绝重连发生在安全传输和真实网络之前。"""
        if request.method == "GET":
            if self._get_started or "last-event-id" in request.headers:
                raise RequestError("MCP 通知流不自动重连")
            self._get_started = True
            request.extensions["mcp_subscription"] = True
        if request.method == "POST" and self.metadata is not None:
            document = loads_strict_json((await request.aread()).decode("utf-8"))
            if isinstance(document, dict) and document.get("method") == self.metadata.method:
                request.extensions["mcp_metadata"] = self.metadata
                request.extensions["mcp_request_id"] = document.get("id")

    async def response(self, response: Response) -> None:
        """在 SDK 解码前累计实际元数据字节；观察旧通知流的真实终态。"""
        request = response.request
        evidence = request.extensions.get("mcp_metadata")
        if any(secret in raw_value for secret in self.secrets for _name, raw_value in response.headers.raw):
            self.failure_code = "mcp_credential_echo"
            raise ReadError("MCP 响应包含凭据回显")
        subscription = (request.method == "GET" and response.status_code == 200
                        and response.headers.get("content-type", "").lower().startswith("text/event-stream"))
        if subscription:
            self._notify("active")
        response.stream = _ObservedStream(response.stream, self, evidence is not None, subscription)
        if isinstance(evidence, MetadataEvidence):
            await self._observe_metadata(response, evidence)

    async def _observe_metadata(self, response: Response, evidence: MetadataEvidence) -> None:
        """区分服务实际返回的错误和 SDK 的 HTTP 替代码；成功 SSE 保持流式读取。"""
        evidence.status = response.status_code
        evidence.legacy_session = evidence.method == "initialize" and bool(response.headers.get("mcp-session-id"))
        is_json = response.headers.get("content-type", "").split(";", 1)[0].strip().lower() == "application/json"
        if response.status_code < 400:
            if evidence.legacy_session and is_json:
                # SDK 提取旧会话标识前拒绝混用现代协议，正文已受原安全传输及元数据预算约束。
                payload = loads_strict_json((await response.aread()).decode("utf-8"))
                result = payload.get("result") if isinstance(payload, dict) else None
                if isinstance(result, dict) and (failure := evidence.session_failure(result.get("protocolVersion"))):
                    self.check_decoded(result)
                    raise failure
            return
        raw = await response.aread()
        if len(raw) > 64 * 1024 or response.status_code not in {400, 404}:
            return
        evidence.bare_legacy_400 = response.status_code == 400 and not raw.strip(b" \t\r\n")
        if not is_json or evidence.bare_legacy_400:
            return
        from mcp_types import JSONRPCError

        try:
            payload = loads_strict_json(raw.decode("utf-8"))
            if not isinstance(payload, dict) or "result" in payload:
                return
            rpc = JSONRPCError.model_validate(payload, strict=True)
        except (ValueError, UnicodeError):
            return
        if rpc.id is None or rpc.id == response.request.extensions["mcp_request_id"]:
            evidence.rpc_code = rpc.error.code

    def received(self, size: int) -> None:
        """累计元数据流字节，超限时中断读取并保留凭据回显错误的优先级。"""
        self._received += size
        if self._received > self._limit:
            if self.failure_code != "mcp_credential_echo":
                self.failure_code = "mcp_discovery_limit"
            raise ReadError("MCP 元数据超过累计字节预算")


class _ObservedStream(AsyncByteStream):
    """字节只计入所属资源，正常 EOF 与异常终止均结束同一通知许可。"""

    def __init__(self, stream: SyncByteStream | AsyncByteStream, observer: McpTransportObserver,
                 metadata: bool, subscription: bool) -> None:
        if not isinstance(stream, AsyncByteStream):
            raise ReadError("MCP 响应流类型非法")
        self._stream, self._observer = stream, observer
        self._metadata, self._subscription = metadata, subscription

    async def __aiter__(self) -> AsyncIterator[bytes]:
        tail = b""
        width = max((len(secret) for secret in self._observer.secrets), default=0)
        try:
            async for chunk in self._stream:
                if width:
                    data = tail + chunk
                    if any(secret in data for secret in self._observer.secrets):
                        self._observer.failure_code = "mcp_credential_echo"
                        raise ReadError("MCP 响应包含凭据回显")
                    tail = data[-width:]
                if self._metadata:
                    self._observer.received(len(chunk))
                yield chunk
        finally:
            if self._subscription:
                self._observer._notify("lost")

    async def aclose(self) -> None:
        await self._stream.aclose()
