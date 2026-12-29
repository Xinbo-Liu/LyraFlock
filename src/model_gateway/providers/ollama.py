"""把中立模型配置编译为 Ollama 请求、受控上游策略与 readiness 贡献，并经 safe_upstream 执行
Native HTTP 调用后映射为提供方响应。

本模块是模型提供方注册表中的一种基础设施实现，只在这里解释 ``provider_options`` 中的 endpoint、
model_id 与网络准入项，并理解 ``/api/chat``、Ollama payload 和响应字段。Gateway、Recognition、
注册表与应用配置均不得复制这些协议细节或把 Ollama 当成模型调用的通用形态。
"""

from __future__ import annotations

import inspect
import json
from dataclasses import dataclass, replace
from hashlib import sha256
from typing import Final
from urllib.parse import urlsplit

from agent_contracts.observability.diagnostics import DiagnosticEmitter, UpstreamDiagnosticContext
from agent_contracts.runtime.execution_budget import remaining_execution_seconds
from agent_contracts.runtime.model import (
    ModelFinishReason,
    ModelProviderFailure,
    ModelProviderFailureReason,
    ModelProviderPort,
    ModelProviderRequest,
    ModelProviderResponse,
    ModelResponseIssue,
)
from agent_contracts.runtime.model_configuration import (
    OLLAMA_NATIVE_HTTP_PROVIDER_REF,
    GenerationCapabilities,
    model_resource_ref,
)
from agent_contracts.runtime.model_output import emit_model_stream_event
from agent_contracts.runtime.native_model import ModelRequest, StructuredModelRequest, read_json_object
from agent_contracts.runtime.network import NetworkEndpoint
from agent_contracts.runtime.readiness import ExternalDependencyReadinessObligation, NetworkReachabilitySpec
from agent_runtime.errors import ModelInputTooLarge
from model_gateway.providers.contracts import (
    ModelProviderConfigurationError,
    ModelProviderConfigurationReason,
    ModelProviderReadinessContribution,
    ModelProviderRegistration,
    ProviderCredentialMode,
    require_request_capabilities,
)
from model_gateway.providers.http_catalog import (
    ChatHttpCatalog,
    MissingServiceNetworks,
    declared_capability,
    service_request_policy,
)
from model_gateway.providers.ollama_stream import OllamaStreamError, OllamaTurnStream
from model_gateway.providers.ollama_tools import (
    OllamaEmptyResponse,
    external_tool_definition,
    native_messages,
    native_tools,
    native_turn,
    native_usage,
)
from model_gateway.settings import ModelProviderRuntimeSettings
from safe_upstream import (
    AllowedUpstreamHost,
    IpNetwork,
    SafeUpstreamError,
    SafeUpstreamJsonClient,
    SafeUpstreamPolicy,
    SafeUpstreamStreamingClientPort,
    SensitiveRequestHeaders,
    UpstreamJsonLimits,
    format_upstream_authority,
)

_HTTP = ChatHttpCatalog("/api/chat", "/api/tags", "models", "name")
_OLLAMA_OPTION_ENDPOINT_URL: Final[str] = "endpoint_url"
_OLLAMA_OPTION_MODEL_ID: Final[str] = "model_id"
_OLLAMA_OPTION_ALLOWED_HOSTS: Final[str] = "allowed_hosts"
_OLLAMA_OPTION_ALLOWED_IP_CIDRS: Final[str] = "allowed_ip_cidrs"
_OLLAMA_OPTION_TASK_THINKING: Final[str] = "task_thinking"
_OLLAMA_OPTION_KEYS: Final[frozenset[str]] = frozenset(
    {
        _OLLAMA_OPTION_ENDPOINT_URL,
        _OLLAMA_OPTION_MODEL_ID,
        _OLLAMA_OPTION_ALLOWED_HOSTS,
        _OLLAMA_OPTION_ALLOWED_IP_CIDRS,
        _OLLAMA_OPTION_TASK_THINKING,
        "tools",
        "structured_output",
        "resource_identity",
    }
)
_OLLAMA_REQUIRED_OPTION_KEYS: Final[frozenset[str]] = frozenset(
    {_OLLAMA_OPTION_ENDPOINT_URL, _OLLAMA_OPTION_MODEL_ID, _OLLAMA_OPTION_ALLOWED_HOSTS}
)


@dataclass(frozen=True, slots=True)
class OllamaModelProviderProfile:
    """Ollama adapter 已完成协议与网络规范化的运行 profile。

    字段:
        provider_ref（str）表示固定 Ollama 实现引用。
        endpoint_url（str）表示 scheme、host 和默认端口已规范化的 chat URL。
        model_id（str）表示仅传给 Ollama 的模型标识。
        timeout_seconds（float）表示完整调用 deadline 秒数。
        temperature（float）表示采样温度。
        allowed_hosts（tuple[AllowedUpstreamHost, ...]）表示规范化且去重的精确 endpoint allowlist。
        allowed_ip_cidrs（tuple[IpNetwork, ...]）表示规范化 CIDR 闭集。
        model_config_ref（str）表示按规范化非 Secret profile 生成的稳定引用。
        task_thinking（bool）表示原生轮次是否启用独立推理字段，默认关闭。
        tools（bool）与 structured_output（bool）表示该绑定分别通过了工具和结构化输出验证。

    边界:
        该类型只由 Ollama profile compiler 生成并供 Ollama factory、readiness 贡献与审计引用共同消费；
        通用注册表仅通过 ``CompiledModelProviderProfile`` 最小视图读取公共字段。
    """

    provider_ref: str
    endpoint_url: str
    model_id: str
    timeout_seconds: float
    temperature: float
    allowed_hosts: tuple[AllowedUpstreamHost, ...]
    allowed_ip_cidrs: tuple[IpNetwork, ...]
    model_config_ref: str
    task_thinking: bool = False
    resource_identity: str | None = None
    tools: bool = False
    structured_output: bool = False

    @property
    def capabilities(self) -> GenerationCapabilities:
        """原生参数由部署管理，工具和响应结构分别按实际模型登记。"""
        return GenerationCapabilities(tools=self.tools, structured_output=self.structured_output)

    @property
    def resource_ref(self) -> str:
        """同一原生服务共享模型调度资源；端口与实际宿主身份均来自冻结 profile。"""
        return model_resource_ref(self.endpoint_url, self.resource_identity, namespace=self.provider_ref)


class OllamaNativeHttpModelProvider(ModelProviderPort):
    """通过 Ollama Native HTTP chat 协议执行模型请求。

    职责:
        将完整原生请求映射为 Ollama payload，并把正文、工具调用、用量与私有续接映射回中立轮次。

    边界:
        不构造业务 prompt、不执行材料裁决、不输出真实 URL/模型标识，也不提供一次性客户端回退。

    实现约束:
        端点使用已冻结服务前缀下的 ``/api/chat``；POST 不重试，网络、协议和响应合同失败返回只含稳定
        双层请求身份、闭集原因、可选 HTTP 状态与尝试次数的 ``ModelProviderFailure``，不得压缩为
        ``None``。
    """

    def __init__(self, profile: object, client: object) -> None:
        """冻结已校验配置和 lifespan 级安全客户端。

        参数:
            profile（object）表示注册工厂交付的未信任配置；构造器要求其为
                ``OllamaModelProviderProfile`` 后才保存。
            client（object）表示未信任的上游客户端候选；构造器验证其实现
                ``SafeUpstreamStreamingClientPort`` 的启动、NDJSON 请求和关闭异步方法后取得所有权。

        异常:
            ValueError: provider 类别或端点 path 与 Ollama 协议不一致时抛出。
        """

        if not isinstance(profile, OllamaModelProviderProfile):
            raise ValueError("Ollama provider 必须接收 OllamaModelProviderProfile")
        if not isinstance(client, SafeUpstreamStreamingClientPort) or not all(
            inspect.iscoroutinefunction(method) for method in (client.astart, client.post_ndjson_objects, client.aclose)
        ):
            raise ValueError("Ollama provider 必须接收异步安全上游客户端")
        self._profile = profile
        self._client = client
        self._policy = ollama_upstream_policy(profile)
        self._limits = UpstreamJsonLimits(total_deadline_seconds=profile.timeout_seconds)

    def bind_diagnostic_emitter(self, emitter: DiagnosticEmitter) -> None:
        """在 provider 启动前把统一诊断输出端绑定到独占安全客户端。

        参数:
            emitter（DiagnosticEmitter）表示模型 DTO 与上游 HTTP 交换共享的统一诊断输出端。
        """

        binder = getattr(self._client, "bind_diagnostic_emitter", None)
        if not callable(binder):
            raise RuntimeError("Ollama 安全上游客户端不支持诊断 emitter 绑定")

        binder(emitter)

    async def astart(self) -> None:
        """在入口开放前创建本提供方独占的受控 HTTP 连接池。

        副作用:
            委托 ``SafeUpstreamJsonClient`` 创建禁用代理、Cookie、重定向和自动重试的 lifespan 连接池；
            不解析 DNS，也不发起模型请求。
        """

        await self._client.astart()

    def validate_native_request(self, request: ModelRequest, *, temperature: float) -> None:
        """用实际协议编译核容量；与最终发送共用同一 payload，拒绝发生在派发登记前。"""
        self._native_payload(request, temperature=temperature)

    def _native_payload(self, request: ModelRequest, *, temperature: float) -> dict[str, object]:
        """模型标识、thinking 和工具包装的字节都属于实际输入容量。"""
        require_request_capabilities(request, self._profile.capabilities)
        payload: dict[str, object] = {
            "model": self._profile.model_id, "messages": native_messages(request),
            "stream": True, "think": self._profile.task_thinking,
            "options": {"temperature": temperature},
        }
        if request.tools:
            payload["tools"] = native_tools(request)
        if isinstance(request, StructuredModelRequest):
            payload["format"] = read_json_object(request.response_schema_json)
        if len(json.dumps(payload, allow_nan=False, ensure_ascii=False, separators=(",", ":")).encode()) \
                > min(request.max_input_bytes, self._limits.request_bytes):
            raise ModelInputTooLarge("model_wire_context_capacity_exhausted")
        return payload

    async def generate(self, request: ModelProviderRequest) -> ModelProviderResponse | ModelProviderFailure:
        """经受控 NDJSON 传输执行一个原生轮次，保留完整工具调用、结束原因与请求身份。"""
        payload = self._native_payload(request.native_request, temperature=request.temperature)
        try:
            limits = replace(self._limits,
                total_deadline_seconds=remaining_execution_seconds(self._limits.total_deadline_seconds))
            diagnostic = UpstreamDiagnosticContext(
                trace_id=request.invocation.trace_id, operation_id=request.invocation.invocation_ref)
            headers = SensitiveRequestHeaders({"X-Trace-Id": request.invocation.trace_id})
            stream = OllamaTurnStream(self._profile.model_id)
            emit_model_stream_event("request_started")
            await self._client.post_ndjson_objects(
                self._profile.endpoint_url, payload, policy=self._policy, limits=limits,
                diagnostic_context=diagnostic, sensitive_headers=headers, receive=stream.receive)
        except OllamaStreamError:
            return ModelProviderFailure(ModelProviderFailureReason.RESPONSE_CONTRACT_INVALID,
                request_hash=request.request_hash, provider_input_hash=request.provider_input_hash,
                response_issue=ModelResponseIssue.ENVELOPE)
        except SafeUpstreamError as error:
            return ModelProviderFailure(ModelProviderFailureReason.UPSTREAM_FAILED,
                request_hash=request.request_hash, provider_input_hash=request.provider_input_hash,
                upstream_reason=error.reason, upstream_http_status=error.http_status)
        try:
            turn = native_turn(stream.response())
            return ModelProviderResponse(output_text=turn.message.content_text,
                request_hash=request.request_hash, provider_input_hash=request.provider_input_hash,
                finish_reason=ModelFinishReason(turn.finish_reason),
                adapter_ref=OLLAMA_NATIVE_HTTP_PROVIDER_REF, native_turn=turn)
        except (ValueError, TypeError) as error:
            issue = ModelResponseIssue.INCOMPLETE if stream.terminal is None else ModelResponseIssue.TURN
            if isinstance(error, OllamaEmptyResponse):
                issue = ModelResponseIssue.EMPTY
            try:
                usage = native_usage(stream.terminal or {})
            except ValueError:
                issue, usage = ModelResponseIssue.USAGE, None
            return ModelProviderFailure(ModelProviderFailureReason.RESPONSE_CONTRACT_INVALID,
                request_hash=request.request_hash, provider_input_hash=request.provider_input_hash,
                response_issue=issue, response_usage=usage)

    async def aclose(self) -> None:
        """幂等关闭本提供方独占的安全出站客户端。"""

        await self._client.aclose()


def build_ollama_model_provider(profile: object) -> ModelProviderPort:
    """构造 Ollama Native HTTP 提供方。

    参数:
        profile（object）表示注册表传入的未信任编译结果；仅接受 Ollama 专用 profile。

    返回:
        ModelProviderPort: 持有独占 lifespan 客户端的 Ollama 实现。

    异常:
        ValueError: 注册表传入的编译结果不是 ``OllamaModelProviderProfile`` 时抛出。
    """

    if not isinstance(profile, OllamaModelProviderProfile):
        raise ValueError("Ollama provider factory 收到不兼容的 compiled profile")
    return OllamaNativeHttpModelProvider(profile, SafeUpstreamJsonClient())


def compile_ollama_model_provider_profile(
    settings: ModelProviderRuntimeSettings,
) -> OllamaModelProviderProfile:
    """一次性校验并规范化 Ollama Native HTTP profile。

    参数:
        settings（ModelProviderRuntimeSettings）表示已经过通用形状校验、尚未解释协议字段的提供方配置。

    返回:
        OllamaModelProviderProfile: URL、精确路径、host/CIDR 与配置引用均已规范化的 Ollama 专属 profile。

    异常:
        ModelProviderConfigurationError: provider 引用、端点、模型标识或网络准入配置与本协议不一致时，
            以中立字段、固定原因码和脱敏消息抛出，保留原解析异常链。

    安全不变量:
        函数只读取不可变配置，不创建客户端、不解析 DNS、不连接网络，可供部署预检、lifespan 和工厂
        共用；``/api/chat``、HTTP URL 与 allowlist 的必需性仅在本实现内建立，返回值可直接供
        factory、readiness 与审计配置引用消费。
    """

    if settings.provider_ref != OLLAMA_NATIVE_HTTP_PROVIDER_REF:
        raise ModelProviderConfigurationError(
            "provider_ref",
            ModelProviderConfigurationReason.PROVIDER_SELECTION_MISMATCH,
        )
    try:
        settings.provider_options.require_known_keys(
            OLLAMA_MODEL_PROVIDER_REGISTRATION.option_keys,
            implementation_ref=OLLAMA_NATIVE_HTTP_PROVIDER_REF,
        )
    except ValueError as exc:
        raise ModelProviderConfigurationError(
            "provider_options",
            ModelProviderConfigurationReason.OPTION_NOT_ACCEPTED,
        ) from exc
    if OLLAMA_MODEL_PROVIDER_REGISTRATION.required_option_keys - frozenset(settings.provider_options):
        raise ModelProviderConfigurationError(
            "provider_options",
            ModelProviderConfigurationReason.OPTION_REQUIRED,
        )
    options = settings.provider_options
    model_id = options[_OLLAMA_OPTION_MODEL_ID]
    try:
        task_thinking = declared_capability(options, _OLLAMA_OPTION_TASK_THINKING)
        tools = declared_capability(options, "tools")
        structured_output = declared_capability(options, "structured_output")
        endpoint_url, normalized_hosts, normalized_cidrs = _HTTP.connection(options)
    except MissingServiceNetworks as exc:
        raise ModelProviderConfigurationError(
            "provider_options", ModelProviderConfigurationReason.OPTION_REQUIRED,
        ) from exc
    except (TypeError, ValueError) as exc:
        raise ModelProviderConfigurationError(
            "provider_options", ModelProviderConfigurationReason.OPTION_INVALID,
        ) from exc
    canonical = json.dumps(
        {
            "provider_ref": settings.provider_ref,
            "endpoint_url": endpoint_url,
            "model_id": model_id,
            "timeout_seconds": float(settings.timeout_seconds),
            "temperature": float(settings.temperature),
            "allowed_hosts": tuple((item.host, item.port) for item in normalized_hosts),
            "allowed_ip_cidrs": tuple(item.with_prefixlen for item in normalized_cidrs),
            "credential_configured": settings.credential is not None,
            "task_thinking": task_thinking,
            "tools": tools,
            "structured_output": structured_output,
            **({"resource_identity": options["resource_identity"]} if "resource_identity" in options else {}),
        },
        ensure_ascii=True,
        sort_keys=True,
        separators=(",", ":"),
        allow_nan=False,
    )
    profile = OllamaModelProviderProfile(
        provider_ref=settings.provider_ref,
        endpoint_url=endpoint_url,
        model_id=model_id,
        timeout_seconds=float(settings.timeout_seconds),
        temperature=float(settings.temperature),
        allowed_hosts=normalized_hosts,
        allowed_ip_cidrs=normalized_cidrs,
        model_config_ref="model_config_" + sha256(canonical.encode("utf-8")).hexdigest()[:24],
        task_thinking=task_thinking,
        tools=tools,
        structured_output=structured_output,
        resource_identity=options.get("resource_identity"),
    )
    ollama_upstream_policy(profile)
    return profile


def build_ollama_readiness_contributions(
    profile: object,
) -> tuple[ModelProviderReadinessContribution, ...]:
    """由 Ollama compiled profile 贡献具名且协议实现中立的 TCP/TLS readiness 目标。

    参数:
        profile（object）表示当前注册项传入的未信任编译结果；仅接受 Ollama 专用 profile。

    返回:
        tuple[ModelProviderReadinessContribution, ...]: 局部引用为 ``upstream``，目标与业务调用共用规范
            host、明确端口、已解析网段和 TLS 要求；注册契约允许其他 provider 返回多个具名目标。

    安全不变量:
        本函数只读取已完成完整校验的 Ollama profile 并生成不可变数据，不创建客户端或访问网络；
        是否贡献此类规格由每个 provider 注册项自行决定，通用注册表不从 endpoint 字段推测。

    异常:
        ValueError: 编译结果类型不兼容，或缺少已经完成安全 URL 校验的 host 时抛出。
    """

    if not isinstance(profile, OllamaModelProviderProfile):
        raise ValueError("Ollama readiness 收到不兼容的 compiled profile")
    parsed = urlsplit(profile.endpoint_url)
    hostname = parsed.hostname
    if hostname is None:
        raise ValueError("Ollama readiness 缺少已编译 host")
    return (
        ModelProviderReadinessContribution(
            check_ref="upstream",
            target=NetworkReachabilitySpec(
                host=hostname,
                port=parsed.port or (443 if parsed.scheme == "https" else 80),
                allowed_ip_networks=profile.allowed_ip_cidrs,
                use_tls=parsed.scheme == "https",
            ),
        ),
    )


def ollama_upstream_policy(profile: OllamaModelProviderProfile) -> SafeUpstreamPolicy:
    """从已冻结 profile 构造并校验 Ollama 精确出站策略。

    参数:
        profile（OllamaModelProviderProfile）表示当前 Ollama compiled profile。

    返回:
        SafeUpstreamPolicy: 已校验 endpoint、CIDR 与固定 chat path 的纯数据策略。

    异常:
        ValueError: allowlist 含重复或非法条目、CIDR 非法，或路径契约无效时抛出。

    安全不变量:
        本函数不创建网络客户端；provider 注册预检在任何资源分配前调用同一策略构造逻辑。
    """

    return service_request_policy(profile.allowed_hosts, profile.allowed_ip_cidrs, profile.endpoint_url)


def project_ollama_network(profile: object) -> tuple[NetworkEndpoint, ...]:
    """从运行编译器的冻结结果展示地址与限制，不调用 provider 工厂。"""
    from safe_upstream.timeouts import json_transport_timeouts

    if not isinstance(profile, OllamaModelProviderProfile):
        raise ValueError("ollama_network_profile_invalid")
    return (NetworkEndpoint(profile.endpoint_url,
        tuple(format_upstream_authority(item.host, item.port) for item in profile.allowed_hosts),
        tuple(map(str, profile.allowed_ip_cidrs)), profile.timeout_seconds,
        transport_timeouts=json_transport_timeouts()),)


# 该对象同时供 catalog、registry 和 compiler 使用；字段合同不得在调用路径重新声明。
OLLAMA_MODEL_PROVIDER_REGISTRATION: Final[ModelProviderRegistration] = ModelProviderRegistration(
    provider_ref=OLLAMA_NATIVE_HTTP_PROVIDER_REF,
    factory=build_ollama_model_provider,
    profile_compiler=compile_ollama_model_provider_profile,
    readiness_probe_factory=build_ollama_readiness_contributions,
    readiness_obligation=ExternalDependencyReadinessObligation.NETWORK,
    credential_mode=ProviderCredentialMode.FORBIDDEN,
    option_keys=_OLLAMA_OPTION_KEYS,
    required_option_keys=_OLLAMA_REQUIRED_OPTION_KEYS,
    network_projection=project_ollama_network,
    external_tool_definition=external_tool_definition,
    http_catalog=_HTTP,
)
