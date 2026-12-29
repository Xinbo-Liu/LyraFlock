"""模型 Gateway、provider 注册/计划、材料门禁与协议测试共享的请求、实现替身和断言。"""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass
from typing import Any

import pytest

from agent_contracts.runtime.credentials import SensitiveCredential
from agent_contracts.runtime.model import (
    ModelFinishReason,
    ModelProviderFailure,
    ModelProviderFailureReason,
    ModelProviderInvocationContext,
    ModelProviderPort,
    ModelProviderRequest,
    ModelProviderResponse,
)
from agent_contracts.runtime.native_model import MessageRole, ModelMessage, ModelRequest, ModelTurn
from agent_contracts.runtime.readiness import ExternalDependencyReadinessObligation, NetworkReachabilitySpec
from app.application.material_integration import MaterialIntegrationGate
from app.schemas.material_readiness import (
    MaterialDomain,
    MaterialReadinessItem,
    MaterialReadinessRegistry,
)
from model_gateway.providers.registry import (
    ModelProviderFactory,
    ModelProviderReadinessContribution,
    ModelProviderRegistration,
    ModelProviderRegistry,
    PreparedModelProviderPlan,
    ProviderCredentialMode,
    build_model_provider,
    prepare_model_provider_plan,
)
from model_gateway.settings import ModelProviderRuntimeSettings, build_model_provider_settings
from safe_upstream import (
    SafeUpstreamError,
    SafeUpstreamJsonResponse,
    SafeUpstreamPolicy,
    SensitiveRequestHeaders,
    UpstreamDiagnosticContext,
    UpstreamJsonLimits,
)

_MODEL_HOST = "model.invalid"
_MODEL_ENDPOINT_URL = "http://model.invalid/invoke"
_MODEL_CIDR = ".".join(("192", "0", "2", "0")) + "/24"
_TEST_PROVIDER_REF = "test_model_provider_v1"
_TEST_BEARER_SCHEME = "Bearer"
_TEST_PROVIDER_CREDENTIAL = "credential-unit-value"
_MODEL_INPUT_HASH = "inh_unit"


def _provider_invocation(
    *,
    trace_id: str = "trc_unit",
    suffix: str = "f" * 32,
) -> ModelProviderInvocationContext:
    """构造真实 provider 请求共用的安全测试关联上下文。

    参数:
        trace_id（str）表示调用链测试需要贯穿的安全 Trace。
        suffix（str）表示 ``minv_`` 后的固定三十二位十六进制测试片段。

    返回:
        ModelProviderInvocationContext: 同时满足请求、出站头与日志关联合同的不可变上下文。
    """

    return ModelProviderInvocationContext(trace_id, "minv_" + suffix)


@dataclass(frozen=True, slots=True)
class _TestCompiledProfile:
    """非 HTTP 测试 provider 的最小 compiled profile。"""

    provider_ref: str
    timeout_seconds: float
    temperature: float
    model_config_ref: str
    resource_ref: str = "model_resource_test"
    credential: SensitiveCredential | None = None
    region: str | None = None
    configured_inputs: tuple[object, ...] = ()


def _compile_test_provider_profile(settings: ModelProviderRuntimeSettings) -> _TestCompiledProfile:
    """把中立 settings 编译为不依赖 HTTP 的测试 profile。

    参数:
        settings（ModelProviderRuntimeSettings）表示待编译、规划或注入运行边界的完整测试配置。

    返回:
        _TestCompiledProfile: 把中立 settings 编译为不依赖 HTTP 的测试 profile。
    """

    return _TestCompiledProfile(
        provider_ref=settings.provider_ref,
        timeout_seconds=float(settings.timeout_seconds),
        temperature=float(settings.temperature),
        model_config_ref="model_config_test_provider",
        credential=settings.credential,
        region=settings.provider_options.get("region"),
        configured_inputs=tuple(settings.provider_options.items()),
    )


def _no_provider_readiness(_profile: object) -> tuple[ModelProviderReadinessContribution, ...]:
    """声明测试 provider 没有外部网络探测目标。

    参数:
        _profile（object）表示注册表已编译但当前失败替身不读取的 adapter profile。

    返回:
        tuple[ModelProviderReadinessContribution, ...]: 声明测试 provider 没有外部网络探测目标。
    """

    return ()


def _provider_readiness_contribution(
    check_ref: str,
    *,
    host: str,
    port: int,
) -> ModelProviderReadinessContribution:
    """构造不含实现协议字段的具名测试 readiness 贡献。

    参数:
        check_ref（str）表示 provider 局部稳定检查引用。
        host（str）表示不触发真实网络访问的规范测试目标。
        port（int）表示测试目标的明确 TCP 端口。

    返回:
        ModelProviderReadinessContribution: 使用空 DNS 网段集合且不要求 TLS 的不可变具名目标。
    """

    return ModelProviderReadinessContribution(
        check_ref=check_ref,
        target=NetworkReachabilitySpec(
            host=host,
            port=port,
            allowed_ip_networks=(),
            use_tls=False,
        ),
    )


def _provider_registration(
    provider_ref: str,
    factory: ModelProviderFactory,
    *,
    credential_mode: ProviderCredentialMode = ProviderCredentialMode.FORBIDDEN,
    option_keys: frozenset[str] = frozenset(),
    required_option_keys: frozenset[str] = frozenset(),
) -> ModelProviderRegistration:
    """构造声明完整配置和纯校验器的测试 provider 注册项。

    参数:
        provider_ref（str）表示配置、注册或计划绑定的模型提供方引用。
        factory（ModelProviderFactory）接收已编译 profile，由运行端口在启动时调用以构造 provider。
        credential_mode（ProviderCredentialMode）表示注册项声明的凭据承载方式。
        option_keys（frozenset[str]）表示注册项允许 provider options 出现的键闭集。
        required_option_keys（frozenset[str]）表示注册项无条件要求的 provider options 键闭集。
    """

    return ModelProviderRegistration(
        provider_ref,
        factory,
        profile_compiler=_compile_test_provider_profile,
        readiness_probe_factory=_no_provider_readiness,
        readiness_obligation=ExternalDependencyReadinessObligation.NONE,
        credential_mode=credential_mode,
        option_keys=option_keys,
        required_option_keys=required_option_keys,
    )


def _provider_plan(
    settings: ModelProviderRuntimeSettings,
    *,
    registry: ModelProviderRegistry | None = None,
) -> PreparedModelProviderPlan:
    """从测试 settings 构造当前用例唯一 provider 计划。

    参数:
        settings（ModelProviderRuntimeSettings）表示待编译、规划或注入运行边界的完整测试配置。
        registry（ModelProviderRegistry | None）表示可选的显式测试注册表；为空时只登记
            ``test_model_provider_v1``，不读取生产 catalog 或其顺序。

    返回:
        PreparedModelProviderPlan: 从测试 settings 构造当前用例唯一 provider 计划。
    """

    selected_registry = registry
    if selected_registry is None:
        selected_registry = ModelProviderRegistry(
            (
                _provider_registration(
                    _TEST_PROVIDER_REF,
                    lambda _profile: _FakeProvider(None),
                ),
            )
        )
    return prepare_model_provider_plan(
        settings,
        registry=selected_registry,
    )


def _build_test_provider(
    settings: ModelProviderRuntimeSettings,
    *,
    registry: ModelProviderRegistry,
) -> ModelProviderPort:
    """按测试注册表准备计划并构造延迟启动 provider。

    参数:
        settings（ModelProviderRuntimeSettings）表示待编译、规划或注入运行边界的完整测试配置。
        registry（ModelProviderRegistry）表示提供来源身份校验及单项测试注册信息的不可变注册表。

    返回:
        ModelProviderPort: 按测试注册表准备计划并构造延迟启动 provider。
    """

    return _enabled_provider(_provider_plan(settings, registry=registry))


def _enabled_provider(plan: PreparedModelProviderPlan) -> ModelProviderPort:
    """构造启用计划并要求返回真实 provider 端口。

    参数:
        plan（PreparedModelProviderPlan）表示已通过来源身份校验、等待构建运行端口的准备计划。

    返回:
        ModelProviderPort: 构造启用计划并要求返回真实 provider 端口。
    """

    provider = build_model_provider(plan)
    if provider is None:
        pytest.fail("启用 provider 计划不得返回 None")
    return provider


class _StableRefs:
    """生成测试用稳定脱敏引用。"""

    def __init__(self) -> None:
        """初始化引用计数器。"""

        self._counter = 0

    def new_ref(self, prefix: str) -> str:
        """按调用顺序生成稳定引用。

        参数:
            prefix（str）表示稳定引用在递增序号前使用的类别前缀。

        返回:
            str: 按调用顺序生成稳定引用。
        """

        self._counter += 1
        if prefix == "minv":
            return prefix + "_" + f"{self._counter:032x}"
        return f"{prefix}_unit_{self._counter}"


class _FakeProvider(ModelProviderPort):
    """记录中立请求并返回预设结果的模型提供方替身。"""

    def __init__(self, response: ModelProviderResponse | ModelProviderFailure | None) -> None:
        """保存预设响应并初始化调用记录。

        参数:
            response（ModelProviderResponse | ModelProviderFailure | None）表示模型替身生成时返回的预设
                中立响应；为空时使用固定 provider 失败作为默认预设。
        """

        self.response = response
        self.requests: list[ModelProviderRequest] = []
        self.start_count = 0
        self.close_count = 0

    async def astart(self) -> None:
        """记录生命周期启动次数。"""

        self.start_count += 1

    def validate_native_request(self, request: ModelRequest, *, temperature: float) -> None:
        """替身不增加协议包装；中立容量由真实 Gateway 校验，不产生调用副作用。"""

    async def generate(
        self,
        request: ModelProviderRequest,
    ) -> ModelProviderResponse | ModelProviderFailure:
        """记录请求并返回预设结果。

        参数:
            request（ModelProviderRequest）表示调用方交给测试替身记录或校验的中立请求对象。

        返回:
            ModelProviderResponse | ModelProviderFailure: 记录请求并返回预设强类型结果。
        """

        self.requests.append(request)
        if isinstance(self.response, ModelProviderResponse):
            object.__setattr__(self.response, "request_hash", request.request_hash)
            object.__setattr__(self.response, "provider_input_hash", request.provider_input_hash)
            return self.response
        if isinstance(self.response, ModelProviderFailure):
            object.__setattr__(self.response, "request_hash", request.request_hash)
            object.__setattr__(self.response, "provider_input_hash", request.provider_input_hash)
            return self.response
        return ModelProviderFailure(
            ModelProviderFailureReason.PROVIDER_EXCEPTION,
            request_hash=request.request_hash,
            provider_input_hash=request.provider_input_hash,
        )

    async def aclose(self) -> None:
        """记录生命周期关闭次数。"""

        self.close_count += 1


class _FakeSafeUpstreamClient:
    """不访问网络的 SafeUpstreamJsonClient 测试替身。"""

    def __init__(
        self,
        response: dict[str, Any],
        *,
        failure: SafeUpstreamError | None = None,
    ) -> None:
        """保存预设 JSON object 并初始化调用记录。

        参数:
            response（dict[str, Any]）表示安全 HTTP 客户端每次调用返回的预设 JSON object。
            failure（SafeUpstreamError | None）表示调用时需要抛出的预设安全失败；为空时返回响应。
        """

        self.response = response
        self.failure = failure
        self.calls: list[
            tuple[
                str,
                dict[str, object],
                SafeUpstreamPolicy,
                UpstreamJsonLimits,
                UpstreamDiagnosticContext,
                SensitiveRequestHeaders | None,
            ]
        ] = []
        self.start_count = 0
        self.close_count = 0

    async def astart(self) -> None:
        """记录安全客户端启动次数。"""

        self.start_count += 1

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
        """记录提供方交给安全客户端的端点、payload、policy 与限制。

        参数:
            url（str）表示生产适配器根据测试配置拼装、供替身核对的目标 URL。
            payload（Mapping[str, object]）表示 provider adapter 提交并由替身记录的 JSON 请求对象。
            policy（SafeUpstreamPolicy）表示生产调用方传入、供替身核对路径与地址约束的安全策略。
            limits（UpstreamJsonLimits）表示生产调用方传入、供替身核对大小和截止时间的 JSON 限额。
            diagnostic_context（UpstreamDiagnosticContext）表示业务请求传递到 HTTP 交换的 Trace 与操作标识。
            sensitive_headers（SensitiveRequestHeaders | None）表示生产 adapter 提交的受控链路头。

        返回:
            SafeUpstreamJsonResponse: 状态固定为 200、数据为预设模型 JSON object 的安全响应。
        """

        self.calls.append((url, dict(payload), policy, limits, diagnostic_context, sensitive_headers))
        if self.failure is not None:
            raise self.failure
        return SafeUpstreamJsonResponse(status_code=200, data=self.response)

    async def post_ndjson_objects(
        self, url: str, payload: Mapping[str, object], *, receive: Callable[[dict[str, object]], Awaitable[None]],
        policy: SafeUpstreamPolicy, limits: UpstreamJsonLimits,
        diagnostic_context: UpstreamDiagnosticContext, sensitive_headers: SensitiveRequestHeaders | None = None,
    ) -> SafeUpstreamJsonResponse:
        """协议映射用例只回调一个完整记录；增量和截断由 Ollama 字节流用例覆盖。"""
        response = await self.post_json_object(url, payload, policy=policy, limits=limits,
            diagnostic_context=diagnostic_context, sensitive_headers=sensitive_headers)
        await receive(response.data)
        return response

    async def aclose(self) -> None:
        """记录客户端关闭次数。"""

        self.close_count += 1


def _settings(
    *,
    enabled: bool = True,
    provider_ref: str = _TEST_PROVIDER_REF,
) -> ModelProviderRuntimeSettings:
    """构造提供方中立的测试配置。

    参数:
        enabled（bool）表示测试 provider 设置是否启用模型调用。
        provider_ref（str）表示配置、注册或计划绑定的模型提供方引用。

    返回:
        ModelProviderRuntimeSettings: 构造提供方中立的测试配置。
    """

    if not enabled:
        return build_model_provider_settings(
            provider_ref="",
            timeout_seconds=1.0,
            temperature=0.1,
        )
    return build_model_provider_settings(
        provider_ref=provider_ref,
        timeout_seconds=1.0,
        temperature=0.1,
    )


def _material_registry(*, allowed: bool) -> MaterialReadinessRegistry:
    """构造模型服务材料已准入或阻断的冻结快照。

    参数:
        allowed（bool）表示模型服务材料快照应记录准入还是阻断。

    返回:
        MaterialReadinessRegistry: 构造模型服务材料已准入或阻断的冻结快照。
    """

    return MaterialReadinessRegistry(
        items=tuple(
            MaterialReadinessItem(
                domain=domain,
                real_integration_allowed=allowed,
                block_reason_code=None if allowed else f"{domain.value.upper()}_MODEL_TEST_BLOCKED",
            )
            for domain in (MaterialDomain.MODEL_SERVICE,)
        ),
    )


def _material_gate(*, allowed: bool) -> MaterialIntegrationGate:
    """构造模型服务材料门禁。

    参数:
        allowed（bool）表示模型服务材料门禁应允许还是阻断请求。

    返回:
        MaterialIntegrationGate: 构造模型服务材料门禁。
    """

    return MaterialIntegrationGate(_material_registry(allowed=allowed))


_REQUEST_HASH = "mreq_test_provider"
"""由合成调用方提供的原请求身份。"""


def _provider_request(user_text: str = "受控提示") -> ModelProviderRequest:
    """构造生命周期测试使用的完整原生请求，保留配置和调用身份。"""
    invocation = _provider_invocation(suffix="1" * 32)
    native_request = ModelRequest(trace_id=invocation.trace_id,
        messages=(ModelMessage(role=MessageRole.USER, content_text=user_text),))
    return ModelProviderRequest(
        invocation=invocation, request_hash=_REQUEST_HASH,
        model_config_ref="model_config_test_provider", temperature=0.1, native_request=native_request)


def _provider_response(
    output_text: str, *, finish_reason: ModelFinishReason = ModelFinishReason.STOP,
    request: ModelProviderRequest | None = None,
) -> ModelProviderResponse:
    """构造绑定完整请求摘要、使用固定测试 adapter 的原生轮次响应。"""
    bound_request = request or _provider_request()
    return ModelProviderResponse(
        output_text=output_text, request_hash=bound_request.request_hash,
        provider_input_hash=bound_request.provider_input_hash, finish_reason=finish_reason,
        adapter_ref=_TEST_PROVIDER_REF, native_turn=ModelTurn(
            message=ModelMessage(role=MessageRole.ASSISTANT, content_text=output_text),
            finish_reason="length_limit" if finish_reason is ModelFinishReason.LENGTH_LIMIT else "stop"))


def _exception_leaves(error: BaseException) -> tuple[BaseException, ...]:
    """展开异常组，返回直接用于脱敏断言的叶子异常。

    参数:
        error（BaseException）表示注册执行边界抛出的普通异常或异常组。

    返回:
        tuple[BaseException, ...]: 保持组内顺序的全部非组叶子异常。
    """

    if isinstance(error, BaseExceptionGroup):
        return tuple(leaf for child in error.exceptions for leaf in _exception_leaves(child))
    return (error,)


def _assert_sanitized_runtime_failure(
    error: BaseException,
    *,
    sensitive_marker: str,
    expected_reason: str,
) -> None:
    """断言运行边界公开固定原因，并通过 cause 保留原始实现证据。

    参数:
        error（BaseException）表示 factory、启动或关闭边界对外抛出的失败。
        sensitive_marker（str）表示第三方实现异常中故意注入的敏感文本。
        expected_reason（str）表示注册包装器应公开的固定 provider-neutral 原因码。
    """

    leaves = _exception_leaves(error)
    matching_failures = [leaf for leaf in leaves if str(leaf) == expected_reason]
    assert matching_failures
    assert sensitive_marker not in str(error)
    assert sensitive_marker not in repr(error)
    assert all(sensitive_marker not in str(leaf) for leaf in leaves)
    assert all(sensitive_marker not in repr(leaf) for leaf in leaves)
    assert any(
        failure.__cause__ is not None and sensitive_marker in str(failure.__cause__)
        for failure in matching_failures
    )
