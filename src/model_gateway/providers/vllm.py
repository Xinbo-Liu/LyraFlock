"""通过受控 vLLM tokenize 与 Chat SSE 执行原生工具轮次，不持有本地模型运行库。"""

from collections.abc import Mapping
from dataclasses import asdict, dataclass, field, replace
from hashlib import sha256
from inspect import iscoroutinefunction
from time import monotonic
from typing import Final
from urllib.parse import urlsplit

from agent_contracts.foundation.strict_json import canonical_json_bytes, dumps_canonical_json
from agent_contracts.observability.diagnostics import DiagnosticEmitter, UpstreamDiagnosticContext
from agent_contracts.runtime.credentials import SensitiveCredential
from agent_contracts.runtime.execution_budget import ExecutionBudgetExhausted, remaining_execution_seconds
from agent_contracts.runtime.model import (
    ModelFinishReason,
    ModelInputCapacity,
    ModelProviderFailure,
    ModelProviderFailureReason,
    ModelProviderPort,
    ModelProviderRequest,
    ModelProviderResponse,
    ModelResponseIssue,
)
from agent_contracts.runtime.model_configuration import (
    MAX_CHAT_CONTEXT_LENGTH,
    VLLM_CHAT_HTTP_PROVIDER_REF,
    GenerationCapabilities,
    ModelGeneration,
    ReasoningMode,
    initial_model_generations,
    model_resource_ref,
)
from agent_contracts.runtime.model_output import emit_model_stream_event
from agent_contracts.runtime.native_model import (
    MessageRole,
    ModelRequest,
    StructuredModelRequest,
    ToolDefinition,
    read_json_object,
)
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
from model_gateway.providers.http_catalog import ChatHttpCatalog, declared_capability, service_request_policy
from model_gateway.providers.vllm_protocol import TemplateProfile
from model_gateway.providers.vllm_stream import VllmStreamError, VllmTurnStream
from model_gateway.settings import ModelProviderRuntimeSettings
from safe_upstream import (
    AllowedUpstreamHost,
    IpNetwork,
    SafeUpstreamError,
    SafeUpstreamJsonClient,
    SafeUpstreamPolicy,
    SafeUpstreamSseClientPort,
    SensitiveRequestHeaders,
    UpstreamJsonLimits,
    UpstreamSseLimits,
    format_upstream_authority,
)

_HTTP = ChatHttpCatalog("/v1/chat/completions", "/v1/models", "data", "id")
_TOKENIZE_PATH = "/tokenize"
_REQUIRED_OPTIONS = frozenset({"endpoint_url", "model_id", "allowed_hosts", "context_length"})
_OPTION_KEYS = _REQUIRED_OPTIONS | {"allowed_ip_cidrs", "max_request_bytes", "resource_identity",
                                    "template_profile", "tools", "structured_output"}


def tool_definition(tool: ToolDefinition) -> dict[str, object]:
    """发布、计数和生成共用字段类型投影，XML 参数解码仍受原完整合同约束。"""
    from agent_contracts.runtime.schema_fields import SchemaFields

    return {
        "type": "function",
        "function": {
            "name": tool.tool_ref,
            "description": tool.description,
            "parameters": SchemaFields(read_json_object(tool.parameters_json)).protocol_schema(),
        },
    }


@dataclass(frozen=True, slots=True)
class VllmModelProviderProfile:
    """冻结服务身份、上下文和协议预算；凭据不参与 repr 或公开配置摘要。"""

    provider_ref: str
    endpoint_url: str
    model_id: str
    allowed_hosts: tuple[AllowedUpstreamHost, ...]
    allowed_ip_cidrs: tuple[IpNetwork, ...]
    context_length: int
    max_request_bytes: int
    generation: ModelGeneration
    credential: SensitiveCredential | None = field(default=None, repr=False)
    resource_identity: str | None = None
    template_profile: TemplateProfile = TemplateProfile.STANDARD
    tools: bool = False
    structured_output: bool = False

    @property
    def capabilities(self) -> GenerationCapabilities:
        """同一份声明驱动部署快照、界面和请求编译。"""
        return replace(self.template_profile.capabilities, tools=self.tools, structured_output=self.structured_output)

    @property
    def timeout_seconds(self) -> float:
        """调用期限归生成快照所有。"""
        return self.generation.timeout_seconds

    @property
    def temperature(self) -> float:
        """通用网关与协议读取同一温度。"""
        return self.generation.temperature

    @property
    def model_config_ref(self) -> str:
        """配置身份同时覆盖服务绑定与完整生成参数，不保存凭据正文。"""
        canonical = dumps_canonical_json({
            "provider_ref": self.provider_ref, "endpoint_url": self.endpoint_url, "model_id": self.model_id,
            "context_length": self.context_length, "max_request_bytes": self.max_request_bytes,
            "resource_identity": self.resource_identity, "template_profile": self.template_profile,
            "tools": self.tools, "structured_output": self.structured_output,
            "allowed_hosts": [(item.host, item.port) for item in self.allowed_hosts],
            "allowed_ip_cidrs": [item.with_prefixlen for item in self.allowed_ip_cidrs],
            "generation": asdict(self.generation),
        })
        return "model_config_" + sha256(canonical.encode()).hexdigest()[:24]

    def bind_generation(self, generation: ModelGeneration) -> "VllmModelProviderProfile":
        """生成参数只替换调用值对象，服务、网络范围与共享资源保持原绑定。"""
        if not isinstance(generation, ModelGeneration) or generation.max_output_tokens >= self.context_length:
            raise ValueError("输出预算必须为模型输入保留空间")
        self.capabilities.validate(generation)
        return replace(self, generation=generation)

    @property
    def resource_ref(self) -> str:
        """同一服务共享调度资源，不按模型名创建可越过容量控制的资源。"""
        return model_resource_ref(self.endpoint_url, self.resource_identity)

    @property
    def tokenize_url(self) -> str:
        """分词只允许同一已冻结 origin 的固定路径。"""
        return vllm_tokenize_url(self.endpoint_url)


def vllm_tokenize_url(endpoint: str) -> str:
    """分词和生成共用同一个服务前缀。"""
    return endpoint.removesuffix(_HTTP.chat_path) + _TOKENIZE_PATH


def vllm_upstream_policy(profile: VllmModelProviderProfile) -> SafeUpstreamPolicy:
    """运行调用只可访问部署绑定的生成和分词端点。"""
    return service_request_policy(
        profile.allowed_hosts, profile.allowed_ip_cidrs, profile.endpoint_url, profile.tokenize_url,
    )


def tokenized_prompt(data: Mapping[str, object]) -> tuple[int, int]:
    """登记、诊断和正式派发都核实同一分词回执，窗口是否容得下输出由调用方判断。"""
    count, tokens, window = (data.get(key) for key in ("count", "tokens", "max_model_len"))
    if not (type(count) is int and count > 0 and isinstance(tokens, list) and len(tokens) == count
            and all(type(token) is int and token >= 0 for token in tokens)
            and type(window) is int and 0 < window <= MAX_CHAT_CONTEXT_LENGTH):
        raise ValueError("vllm_tokenizer_window_invalid")
    return count, window


async def measure_vllm_context(options: dict[str, str], model_id: str, credential: SensitiveCredential | None,
                               diagnostics: UpstreamDiagnosticContext) -> int:
    """使用指定模型的实际分词响应取得服务窗口，供模型注册使用。"""
    endpoint, hosts, networks = _HTTP.connection(options)
    headers = SensitiveRequestHeaders({"Authorization": "Bearer " + credential.reveal()}) if credential else None
    tokenize_url = vllm_tokenize_url(endpoint)
    async with SafeUpstreamJsonClient() as client:
        reply = await client.post_json_object(
            tokenize_url,
            {"model": model_id, "messages": [{"role": "user", "content": "OK"}]},
            policy=service_request_policy(hosts, networks, tokenize_url),
            limits=UpstreamJsonLimits(total_deadline_seconds=12),
            diagnostic_context=diagnostics,
            sensitive_headers=headers,
        )
    count, window = tokenized_prompt(reply.data)
    if count >= window:
        raise ValueError("vllm_tokenizer_window_invalid")
    return window


def _positive_integer(options: dict[str, str], key: str, *, maximum: int, default: str | None = None) -> int:
    """实现参数只接受十进制整数；不接受符号、空白或隐式浮点转换。"""
    value = options.get(key, default)
    if value is None or not value.isascii() or not value.isdecimal() or not 1 <= int(value) <= maximum:
        raise ValueError("vllm_integer_option_invalid")
    return int(value)


def compile_vllm_model_provider_profile(settings: ModelProviderRuntimeSettings) -> VllmModelProviderProfile:
    """纯编译版本化配置，规范化 URL 与容量后派生不含秘密的配置身份。"""
    if settings.provider_ref != VLLM_CHAT_HTTP_PROVIDER_REF:
        raise ModelProviderConfigurationError(
            "provider_ref", ModelProviderConfigurationReason.PROVIDER_SELECTION_MISMATCH)
    if set(settings.provider_options) - _OPTION_KEYS:
        raise ModelProviderConfigurationError("provider_options", ModelProviderConfigurationReason.OPTION_NOT_ACCEPTED)
    if _REQUIRED_OPTIONS - set(settings.provider_options):
        raise ModelProviderConfigurationError("provider_options", ModelProviderConfigurationReason.OPTION_REQUIRED)
    options = dict(settings.provider_options)
    try:
        endpoint, normalized_hosts, networks = _HTTP.connection(options)
        model_id = options["model_id"]
        if not model_id.strip() or model_id != model_id.strip():
            raise ValueError("vllm_model_identity_invalid")
        context_length = _positive_integer(options, "context_length", maximum=MAX_CHAT_CONTEXT_LENGTH)
        maximum_bytes = _positive_integer(options, "max_request_bytes", maximum=4 * 1024 * 1024, default="262144")
        template = TemplateProfile(options.get("template_profile", "standard"))
        capabilities = template.capabilities
        initial = next(g for g in initial_model_generations(context_length, capabilities)
                       if g.mode is capabilities.default_mode)
        generation = replace(initial, timeout_seconds=float(settings.timeout_seconds),
                             temperature=float(settings.temperature))
        if settings.credential is not None:
            # 提前核 Bearer 值可编码为 HTTP Header，避免调用开始后才发现凭据形状不兼容。
            credential = settings.credential.reveal()
            if not credential.isascii() or any(character.isspace() for character in credential):
                raise ValueError("vllm_credential_invalid")
            SensitiveRequestHeaders({"Authorization": "Bearer " + credential})
        profile = VllmModelProviderProfile(settings.provider_ref, endpoint, model_id, normalized_hosts, networks,
            context_length, maximum_bytes, generation, settings.credential, options.get("resource_identity"),
            template, declared_capability(options, "tools"), declared_capability(options, "structured_output"))
        _ = profile.resource_ref
        vllm_upstream_policy(profile)
        return profile
    except (TypeError, ValueError) as error:
        raise ModelProviderConfigurationError(
            "provider_options", ModelProviderConfigurationReason.OPTION_INVALID) from error


def _messages(request: ModelRequest) -> list[dict[str, object]]:
    """将本轮系统上下文按原顺序合为首条，保留其余角色、工具身份和私有续接。

    中立 Agent 可分别提供执行约束、知识范围、历史回执等 system 段，适配器以单条首置 system 交给上游模板。
    此处仅编译上游协议，不修改持久消息或回读索引，也不将系统约束降为用户/助手内容。
    """
    result: list[dict[str, object]] = []
    system_parts: list[str] = []
    for message in request.provider_messages():
        if message.role is MessageRole.SYSTEM:
            system_parts.append(message.content_text)
            continue
        item: dict[str, object] = {"role": message.role.value, "content": message.content_text}
        if message.tool_calls:
            item["tool_calls"] = [{"id": call.call_ref, "type": "function", "function": {
                "name": call.tool_ref, "arguments": dumps_canonical_json(read_json_object(call.arguments_json))}}
                for call in message.tool_calls]
        if message.role is MessageRole.TOOL:
            item["tool_call_id"] = message.tool_call_ref
            item["name"] = message.tool_ref
        if message.continuation_state is not None:
            continuation = read_json_object(message.continuation_state)
            keys = set(continuation) - {"adapter_ref"}
            if (continuation.get("adapter_ref") != VLLM_CHAT_HTTP_PROVIDER_REF
                    or keys not in ({"reasoning"}, {"reasoning_content"})):
                raise ValueError("vllm_continuation_invalid")
            key = next(iter(keys))
            if not isinstance(continuation[key], str):
                raise ValueError("vllm_continuation_invalid")
            item[key] = continuation[key]
        result.append(item)
    if system_parts:
        result.insert(0, {"role": "system", "content": "\n\n".join(system_parts)})
    return result


class VllmChatHttpModelProvider(ModelProviderPort):
    """一个受管客户端先执行精确分词，再执行同预算的生成，禁止静默估算或重试。"""

    def __init__(self, profile: object, client: object) -> None:
        """只接纳本实现的冻结配置与安全 SSE 客户端，不在构造时创建网络资源。"""
        if (not isinstance(profile, VllmModelProviderProfile) or not isinstance(client, SafeUpstreamSseClientPort)
                or not all(iscoroutinefunction(method) for method in (
                    client.astart, client.aclose, client.post_json_object, client.post_sse_events))):
            raise ValueError("vllm_provider_binding_invalid")
        self._profile, self._client = profile, client
        self._policy = vllm_upstream_policy(profile)
        self._limits = UpstreamJsonLimits(request_bytes=profile.max_request_bytes,
            success_response_bytes=2 * 1024 * 1024, total_deadline_seconds=profile.timeout_seconds)

    def bind_diagnostic_emitter(self, emitter: DiagnosticEmitter) -> None:
        """绑定统一安全上游诊断，不输出正文、工具参数或凭据。"""
        binder = getattr(self._client, "bind_diagnostic_emitter", None)
        if not callable(binder):
            raise RuntimeError("vllm_diagnostic_binding_unavailable")
        binder(emitter)

    async def astart(self) -> None:
        """启动唯一受管 HTTP 连接池。"""
        await self._client.astart()

    async def aclose(self) -> None:
        """由原生命周期关闭在途流和连接池。"""
        await self._client.aclose()

    def _payload(self, request: ModelRequest, *, generation: ModelGeneration) -> dict[str, object]:
        """生成和 tokenize 复用相同消息、工具与模板选项；输出保留额度显式冻结。"""
        payload: dict[str, object] = {"model": self._profile.model_id, "messages": _messages(request),
            "stream": True, "stream_options": {"include_usage": True}, "n": 1,
            "temperature": generation.temperature,
            "max_tokens": generation.max_output_tokens, "add_generation_prompt": True,
            "continue_final_message": False, "add_special_tokens": False}
        capabilities = self._profile.capabilities
        capabilities.validate(generation)
        require_request_capabilities(request, capabilities)
        options = self._profile.template_profile.options(thinking=generation.mode is not ReasoningMode.OFF,
            preserve_thinking=generation.preserve_thinking, reasoning_effort=generation.mode.value)
        if options:
            payload["chat_template_kwargs"] = options
        # 采样参数只属于生成请求；tokenize 仍只接收影响输入模板的字段。
        payload.update({key: value for key, value in asdict(generation).items()
                        if key not in {"mode", "max_output_tokens", "timeout_seconds", "preserve_thinking"}})
        if isinstance(request, StructuredModelRequest):
            payload["response_format"] = {"type": "json_schema", "json_schema": {"name": "response",
                "strict": True, "schema": read_json_object(request.response_schema_json)}}
        if request.tools:
            payload["tools"] = [tool_definition(tool) for tool in request.tools]
            payload["tool_choice"] = "auto"
        if len(canonical_json_bytes(payload)) > min(request.max_input_bytes, self._profile.max_request_bytes):
            raise ModelInputTooLarge("model_wire_context_capacity_exhausted")
        return payload

    def validate_native_request(self, request: ModelRequest, *, temperature: float,
                                generation: ModelGeneration | None = None) -> None:
        """纯校验协议字节；真实 token 数必须在已登记调用内向同服务查询。"""
        selected = self._profile.generation if generation is None else generation
        if temperature != selected.temperature:
            raise ValueError("生成温度与快照不一致")
        self._profile.bind_generation(selected)
        self._payload(request, generation=selected)

    async def generate(self, request: ModelProviderRequest) -> ModelProviderResponse | ModelProviderFailure:
        """分词与生成共享绝对截止；tokenize 不兼容或输入越界时绝不发送 chat。"""
        profile = self._profile if request.generation is None else self._profile.bind_generation(request.generation)
        generation = profile.generation
        payload = self._payload(request.native_request, generation=generation)
        try:
            deadline = monotonic() + remaining_execution_seconds(generation.timeout_seconds)
        except ExecutionBudgetExhausted:
            return self._failure(request, ModelProviderFailureReason.INPUT_PRECHECK_FAILED)
        diagnostic = UpstreamDiagnosticContext(trace_id=request.invocation.trace_id,
                                               operation_id=request.invocation.invocation_ref)
        headers = {"X-Trace-Id": request.invocation.trace_id}
        if self._profile.credential is not None:
            headers["Authorization"] = "Bearer " + self._profile.credential.reveal()
        sensitive = SensitiveRequestHeaders(headers)
        tokenize: dict[str, object] = {key: payload[key] for key in ("model", "messages", "add_generation_prompt",
            "continue_final_message", "add_special_tokens", "chat_template_kwargs") if key in payload}
        if "tools" in payload:
            tokenize["tools"] = payload["tools"]
        generation_started = False
        response_usage = None
        try:
            counted = await self._client.post_json_object(self._profile.tokenize_url, tokenize,
                policy=self._policy, limits=self._remaining_limits(deadline), diagnostic_context=diagnostic,
                sensitive_headers=sensitive)
            try:
                count, maximum = tokenized_prompt(counted.data)
            except ValueError:
                return self._failure(request, ModelProviderFailureReason.INPUT_PRECHECK_FAILED)
            if maximum != self._profile.context_length:
                return self._failure(request, ModelProviderFailureReason.INPUT_PRECHECK_FAILED)
            if count + generation.max_output_tokens > profile.context_length:
                return ModelProviderFailure(ModelProviderFailureReason.INPUT_CAPACITY_EXCEEDED,
                    request_hash=request.request_hash, provider_input_hash=request.provider_input_hash,
                    input_capacity=ModelInputCapacity(count, generation.max_output_tokens, profile.context_length))
            stream = VllmTurnStream(self._profile.model_id, expected_input_tokens=count,
                                   allowed_tools=frozenset(tool.tool_ref for tool in request.native_request.tools))
            # SSE 的 JSON 元数据也占传输量；单事件限制为 2 MiB，完整流按输出预算预留 1 KiB/Token。
            limits = UpstreamSseLimits(**asdict(self._remaining_limits(deadline)),
                                      stream_response_bytes=max(2 * 1024 * 1024, generation.max_output_tokens * 1024))
            generation_started = True
            emit_model_stream_event("request_started")
            await self._client.post_sse_events(self._profile.endpoint_url, payload, policy=self._policy,
                limits=limits, diagnostic_context=diagnostic,
                sensitive_headers=sensitive, receive=stream.receive)
            # 完整流的用量属于本次派发，即使终态没有可交付的正文。
            if stream.done and stream.usage is not None:
                if stream.usage.output_tokens is not None and stream.usage.output_tokens > generation.max_output_tokens:
                    raise VllmStreamError(ModelResponseIssue.OUTPUT_LIMIT)
                response_usage = stream.usage
            turn = stream.turn()
            try:
                return ModelProviderResponse(output_text=turn.message.content_text,
                    request_hash=request.request_hash, provider_input_hash=request.provider_input_hash,
                    finish_reason=ModelFinishReason(turn.finish_reason),
                    adapter_ref=VLLM_CHAT_HTTP_PROVIDER_REF, native_turn=turn)
            except (TypeError, ValueError) as error:
                raise VllmStreamError(ModelResponseIssue.TURN) from error
        except VllmStreamError as error:
            return ModelProviderFailure(ModelProviderFailureReason.RESPONSE_CONTRACT_INVALID,
                request_hash=request.request_hash, provider_input_hash=request.provider_input_hash,
                response_issue=error.issue, response_usage=response_usage)
        except ExecutionBudgetExhausted:
            if generation_started:
                raise
            return self._failure(request, ModelProviderFailureReason.INPUT_PRECHECK_FAILED)
        except SafeUpstreamError as error:
            if not generation_started:
                return self._failure(request, ModelProviderFailureReason.INPUT_PRECHECK_FAILED)
            return ModelProviderFailure(ModelProviderFailureReason.UPSTREAM_FAILED, request_hash=request.request_hash,
                provider_input_hash=request.provider_input_hash, upstream_reason=error.reason,
                upstream_http_status=error.http_status)

    def _remaining_limits(self, deadline: float) -> UpstreamJsonLimits:
        """第二次 HTTP 只能消费第一次之后的原剩余预算。"""
        remaining = remaining_execution_seconds(deadline - monotonic())
        if remaining <= 0:
            raise ExecutionBudgetExhausted("原执行预算已耗尽")
        return replace(self._limits, total_deadline_seconds=remaining)

    @staticmethod
    def _failure(request: ModelProviderRequest, reason: ModelProviderFailureReason) -> ModelProviderFailure:
        """失败保留两级请求身份，不回显协议数据。"""
        return ModelProviderFailure(reason, request_hash=request.request_hash,
                                    provider_input_hash=request.provider_input_hash)


def build_vllm_model_provider(profile: object) -> ModelProviderPort:
    """只构造未启动的安全客户端，资源由 astart 取得。"""
    return VllmChatHttpModelProvider(profile, SafeUpstreamJsonClient())


def build_vllm_readiness_contributions(profile: object) -> tuple[ModelProviderReadinessContribution, ...]:
    """贡献 TCP/TLS 可达性；模型、parser 与 tokenize 能力仍由部署真实验收确认。"""
    if not isinstance(profile, VllmModelProviderProfile):
        raise ValueError("vllm_readiness_profile_invalid")
    parsed = urlsplit(profile.endpoint_url)
    if parsed.hostname is None:
        raise ValueError("vllm_readiness_host_invalid")
    return (ModelProviderReadinessContribution(check_ref="upstream", target=NetworkReachabilitySpec(
        host=parsed.hostname, port=parsed.port or (443 if parsed.scheme == "https" else 80),
        allowed_ip_networks=profile.allowed_ip_cidrs, use_tls=parsed.scheme == "https")),)


def project_vllm_network(profile: object) -> tuple[NetworkEndpoint, ...]:
    """只投影部署和传输约束；单次调用预算属于已受理任务的快照。"""
    from safe_upstream.timeouts import json_transport_timeouts

    if not isinstance(profile, VllmModelProviderProfile):
        raise ValueError("vllm_network_profile_invalid")
    return (NetworkEndpoint(profile.endpoint_url,
        tuple(format_upstream_authority(item.host, item.port) for item in profile.allowed_hosts),
        tuple(map(str, profile.allowed_ip_cidrs)),
        transport_timeouts=json_transport_timeouts()),)


VLLM_MODEL_PROVIDER_REGISTRATION: Final = ModelProviderRegistration(
    provider_ref=VLLM_CHAT_HTTP_PROVIDER_REF, factory=build_vllm_model_provider,
    profile_compiler=compile_vllm_model_provider_profile, readiness_probe_factory=build_vllm_readiness_contributions,
    readiness_obligation=ExternalDependencyReadinessObligation.NETWORK,
    credential_mode=ProviderCredentialMode.OPTIONAL, option_keys=frozenset(_OPTION_KEYS),
    required_option_keys=_REQUIRED_OPTIONS, network_projection=project_vllm_network,
    external_tool_definition=tool_definition, http_catalog=_HTTP)
