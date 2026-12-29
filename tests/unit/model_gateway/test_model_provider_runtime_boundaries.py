"""模型 provider 通用注册表的负向分支与生命周期状态机测试。

本模块只使用合成 provider、profile 与中立 DTO，验证注册、纯计划、凭证模式、扩展边界脱敏
和异步资源所有权；不得导入默认 catalog 或任一具体模型调用实现。
"""

from __future__ import annotations

import asyncio
import json
from collections.abc import Coroutine, Iterable
from dataclasses import dataclass, replace
from time import monotonic
from typing import Any, cast

import pytest

import model_gateway.lifecycle as lifecycle_module
import model_gateway.providers.planning as planning_module
import model_gateway.providers.runtime_wrapper as runtime_wrapper_module
from agent_contracts.observability.diagnostics import DiagnosticEvent, DiagnosticEventName, ExceptionDiagnostic
from agent_contracts.observability.execution_context import ExecutionCorrelation, bind_execution_correlation
from agent_contracts.runtime.credentials import SensitiveCredential
from agent_contracts.runtime.execution_budget import ExecutionBudget, bind_execution_budget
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
from agent_contracts.runtime.options import ImplementationOptions
from agent_contracts.runtime.readiness import ExternalDependencyReadinessObligation, NetworkReachabilitySpec
from model_gateway.providers.registry import (
    CompiledModelProviderProfile,
    ModelProviderCompiledContract,
    ModelProviderConfigurationError,
    ModelProviderConfigurationReason,
    ModelProviderFactory,
    ModelProviderProfileCompiler,
    ModelProviderReadinessContribution,
    ModelProviderReadinessProbeFactory,
    ModelProviderRegistration,
    ModelProviderRegistry,
    PreparedModelProviderPlan,
    ProviderCredentialMode,
    prepare_model_provider_plan,
)
from model_gateway.providers.registry import (
    build_model_provider as _build_model_provider,
)
from model_gateway.runtime import ConfiguredChatModelGateway
from model_gateway.settings import ModelProviderRuntimeSettings
from tests.unit.model_gateway.model_gateway_test_support import _material_gate

_PROVIDER_REF = "synthetic_provider_v1"
_CONFIG_REF = "model_config_synthetic"
_SECRET_MARKER = "implementation-sensitive-marker"


@dataclass(frozen=True, slots=True)
class _SyntheticProfile:
    """合成实现编译后的最小深度不可变 profile。"""

    provider_ref: str
    model_config_ref: str
    timeout_seconds: float
    temperature: float
    resource_ref: str = "model_resource_synthetic"


class _SyntheticProvider(ModelProviderPort):
    """生命周期可观测且不访问外部资源的合成 provider。"""

    def __init__(
        self,
        response: ModelProviderResponse | ModelProviderFailure | None = None,
    ) -> None:
        """保存预设响应并初始化生命周期计数。

        参数:
            response（ModelProviderResponse | ModelProviderFailure | None）表示预设中立结果；为空时使用
                固定 provider 失败作为默认预设。
        """

        self.response = response
        self.start_count = 0
        self.close_count = 0
        self.requests: list[ModelProviderRequest] = []

    async def astart(self) -> None:
        """记录启动次数。"""

        self.start_count += 1

    async def generate(
        self,
        request: ModelProviderRequest,
    ) -> ModelProviderResponse | ModelProviderFailure:
        """记录请求并返回预设响应。

        参数:
            request（ModelProviderRequest）表示调用方交给测试替身记录或校验的中立请求对象。

        返回:
            ModelProviderResponse | ModelProviderFailure: 记录请求并返回预设强类型结果。
        """

        self.requests.append(request)
        if self.response is not None:
            return self.response
        return ModelProviderFailure(
            ModelProviderFailureReason.PROVIDER_EXCEPTION,
            request_hash=request.request_hash,
            provider_input_hash=request.provider_input_hash,
        )

    async def aclose(self) -> None:
        """记录关闭次数。"""

        self.close_count += 1


def _settings(
    *,
    provider_ref: str = _PROVIDER_REF,
    timeout_seconds: float = 0.05,
    temperature: float = 0.0,
    provider_options: ImplementationOptions | None = None,
    credential: SensitiveCredential | None = None,
) -> ModelProviderRuntimeSettings:
    """构造不携带具体协议知识的 provider 中立设置。

    参数:
        provider_ref（str）表示配置、注册或计划绑定的模型提供方引用。
        timeout_seconds（float）表示识别或模型边界使用的总调用时限秒数。
        temperature（float）表示中立模型设置携带并交由专用 provider 解释的采样温度。
        provider_options（ImplementationOptions | None）表示仅由对应 provider compiler 解释的实现专用选项。
        credential（SensitiveCredential | None）表示注入 provider 计划的测试凭据；为空时表示无需认证。

    返回:
        ModelProviderRuntimeSettings: 构造不携带具体协议知识的 provider 中立设置。
    """

    return ModelProviderRuntimeSettings(
        provider_ref=provider_ref,
        timeout_seconds=timeout_seconds,
        temperature=temperature,
        provider_options=provider_options or ImplementationOptions(),
        credential=credential,
    )


def _compile_profile(settings: ModelProviderRuntimeSettings) -> _SyntheticProfile:
    """把中立设置投影为合成 provider 的不可变 profile。

    参数:
        settings（ModelProviderRuntimeSettings）表示待编译、规划或注入运行边界的完整测试配置。

    返回:
        _SyntheticProfile: 把中立设置投影为合成 provider 的不可变 profile。
    """

    return _SyntheticProfile(
        provider_ref=settings.provider_ref,
        model_config_ref=_CONFIG_REF,
        timeout_seconds=float(settings.timeout_seconds),
        temperature=float(settings.temperature),
    )


def _no_readiness(
    _profile: CompiledModelProviderProfile,
) -> tuple[ModelProviderReadinessContribution, ...]:
    """声明合成 provider 没有外部网络探测目标。

    参数:
        _profile（CompiledModelProviderProfile）表示注册表已编译但当前失败替身不读取的 adapter profile。

    返回:
        tuple[ModelProviderReadinessContribution, ...]: 声明合成 provider 没有外部网络探测目标。
    """

    return ()


def _registration(
    *,
    provider_ref: str = _PROVIDER_REF,
    factory: ModelProviderFactory | None = None,
    profile_compiler: ModelProviderProfileCompiler = _compile_profile,
    readiness_factory: ModelProviderReadinessProbeFactory = _no_readiness,
    readiness_obligation: ExternalDependencyReadinessObligation = ExternalDependencyReadinessObligation.NONE,
    credential_mode: ProviderCredentialMode = ProviderCredentialMode.FORBIDDEN,
    option_keys: frozenset[str] = frozenset(),
    required_option_keys: frozenset[str] = frozenset(),
) -> ModelProviderRegistration:
    """构造声明完整中立合同的合成注册项。

    参数:
        provider_ref（str）表示配置、注册或计划绑定的模型提供方引用。
        factory（ModelProviderFactory | None）接收已编译 profile，由运行端口在启动时调用以构造
            provider；未提供时返回本 helper 创建的合成 provider。
        profile_compiler（ModelProviderProfileCompiler）表示把中立设置编译成专用 provider profile 的工厂。
        readiness_factory（ModelProviderReadinessProbeFactory）表示按编译 profile 生成外部依赖就绪贡献的工厂。
        readiness_obligation（ExternalDependencyReadinessObligation）表示注册项声明的外部依赖探测义务。
        credential_mode（ProviderCredentialMode）表示注册项声明的凭据承载方式。
        option_keys（frozenset[str]）表示注册项允许 provider options 出现的键闭集。
        required_option_keys（frozenset[str]）表示注册项无条件必需的 provider options 键闭集。
    """

    concrete = _SyntheticProvider()
    return ModelProviderRegistration(
        provider_ref=provider_ref,
        factory=factory or (lambda _profile: concrete),
        profile_compiler=profile_compiler,
        readiness_probe_factory=readiness_factory,
        readiness_obligation=readiness_obligation,
        credential_mode=credential_mode,
        option_keys=option_keys,
        required_option_keys=required_option_keys,
    )


def _plan(
    *,
    settings: ModelProviderRuntimeSettings | None = None,
    registration: ModelProviderRegistration | None = None,
) -> PreparedModelProviderPlan:
    """使用单项合成注册表准备 provider 计划。

    参数:
        settings（ModelProviderRuntimeSettings | None）表示待编译、规划或注入运行边界的完整测试配置。
        registration（ModelProviderRegistration | None）表示替换默认单项注册表的 provider
        注册项；为空时验证缺失注册分支。

    返回:
        PreparedModelProviderPlan: 使用单项合成注册表准备 provider 计划。
    """

    selected_registration = registration or _registration()
    return prepare_model_provider_plan(
        settings or _settings(provider_ref=selected_registration.provider_ref),
        registry=ModelProviderRegistry((selected_registration,)),
    )


def build_model_provider(plan: PreparedModelProviderPlan) -> ModelProviderPort:
    """为启用场景构造并要求非空的测试运行端口。

    参数:
        plan（PreparedModelProviderPlan）表示已通过来源身份校验、等待构建运行端口的准备计划。

    返回:
        ModelProviderPort: 为启用场景构造并要求非空的测试运行端口。
    """

    provider = _build_model_provider(plan)
    if provider is None:
        pytest.fail("启用 provider 计划不得返回 None")
    return provider


def _request() -> ModelProviderRequest:
    """构造默认合成 provider 的完整原生请求。"""
    return _history_request(messages=(ModelMessage(role=MessageRole.USER, content_text="合成中立请求"),))


def _response(
    *,
    adapter_ref: str = _PROVIDER_REF,
    request: ModelProviderRequest | None = None,
) -> ModelProviderResponse:
    """构造符合中立响应合同的合成 provider 结果。

    参数:
        adapter_ref（str）表示测试 profile 或响应绑定的适配器引用。

    返回:
        ModelProviderResponse: 构造符合中立响应合同的合成 provider 结果。
    """

    bound_request = request or _request()
    return ModelProviderResponse(
        output_text="合成中立响应",
        request_hash=bound_request.request_hash,
        provider_input_hash=bound_request.provider_input_hash,
        finish_reason=ModelFinishReason.STOP,
        adapter_ref=adapter_ref,
        native_turn=ModelTurn(message=ModelMessage(role=MessageRole.ASSISTANT, content_text="合成中立响应")),
    )


def _history_request(
    *, messages: tuple[ModelMessage, ...], model_config_ref: str = _CONFIG_REF,
) -> ModelProviderRequest:
    """同一上层请求可携带不同历史或配置，最终输入摘要必须反映这些差异。"""
    request_hash = "mreqh_" + "2" * 24
    invocation = ModelProviderInvocationContext("trc_runtime", "minv_" + "4" * 32)
    native_request = ModelRequest(trace_id=invocation.trace_id, messages=messages)
    return ModelProviderRequest(invocation=invocation, request_hash=request_hash,
        model_config_ref=model_config_ref, temperature=0.0, native_request=native_request)


def _assert_sanitized(error: BaseException, *, reason: str) -> None:
    """断言公开文本保持稳定，原始实现异常通过 cause 留在内部证据链。

    参数:
        error（BaseException）表示等待断言其文本已脱敏的安全上游异常。
        reason（str）表示安全客户端调用时抛出的脱敏失败原因码。
    """

    assert reason in repr(error)
    assert _SECRET_MARKER not in repr(error)
    assert _SECRET_MARKER not in str(error)
    leaves = error.exceptions if isinstance(error, BaseExceptionGroup) else (error,)
    matching_failures = [leaf for leaf in leaves if reason in str(leaf)]
    assert matching_failures
    assert any(
        failure.__cause__ is not None and _SECRET_MARKER in str(failure.__cause__)
        for failure in matching_failures
    )


class _Unchanged:
    """区分重建 helper 的省略字段与显式 ``None``。"""


_UNCHANGED = _Unchanged()


def _resolved_rebuild_value[T](current: T, candidate: T | _Unchanged) -> T:
    """解析测试计划重建字段并保留精确类型。

    参数:
        current（T）表示计划重建前字段当前持有的精确类型值。
        candidate（T | _Unchanged）表示调用方要求替换的新值，或表示继续复用当前值的哨兵。

    返回:
        T: 解析测试计划重建字段并保留精确类型。
    """

    if isinstance(candidate, _Unchanged):
        return current
    return candidate


def _rebuild_plan(
    base: PreparedModelProviderPlan,
    *,
    settings: ModelProviderRuntimeSettings | _Unchanged = _UNCHANGED,
    source_registry: ModelProviderRegistry | _Unchanged = _UNCHANGED,
    registration: ModelProviderRegistration | None | _Unchanged = _UNCHANGED,
    compiled_profile: CompiledModelProviderProfile | None | _Unchanged = _UNCHANGED,
    compiled_contract: ModelProviderCompiledContract | None | _Unchanged = _UNCHANGED,
    readiness_contributions: tuple[ModelProviderReadinessContribution, ...] | _Unchanged = _UNCHANGED,
) -> PreparedModelProviderPlan:
    """以匹配的来源凭据重建计划，用于逐层验证防篡改语义。

    参数:
        base（PreparedModelProviderPlan）表示真实准备入口生成的基准计划。
        settings（ModelProviderRuntimeSettings | _Unchanged）表示可选替换设置。
        source_registry（ModelProviderRegistry | _Unchanged）表示可选替换来源注册表。
        registration（ModelProviderRegistration | None | _Unchanged）表示可选替换注册项；省略时复用基准。
        compiled_profile（CompiledModelProviderProfile | None | _Unchanged）表示可选替换编译 profile。
        compiled_contract（ModelProviderCompiledContract | None | _Unchanged）表示可选替换通用合同。
        readiness_contributions（tuple[ModelProviderReadinessContribution, ...] | _Unchanged）表示可选探测贡献。

    返回:
        PreparedModelProviderPlan: 通过唯一对象身份层、等待被下一级业务不变量接受或拒绝的计划。

    边界:
        本 helper 只服务安全负向测试；省略标记与合法字段值分开，确保能显式测试 ``None``。
    """

    selected_settings = _resolved_rebuild_value(base.settings, settings)
    selected_registry = _resolved_rebuild_value(base.source_registry, source_registry)
    selected_registration = _resolved_rebuild_value(base.registration, registration)
    selected_profile = _resolved_rebuild_value(base.compiled_profile, compiled_profile)
    selected_contract = _resolved_rebuild_value(base.compiled_contract, compiled_contract)
    selected_readiness = _resolved_rebuild_value(base.readiness_contributions, readiness_contributions)
    provenance = planning_module._PreparedModelProviderProvenance(
        selected_settings,
        selected_registration,
        selected_profile,
        selected_contract,
        selected_readiness,
    )
    return PreparedModelProviderPlan(
        settings=selected_settings,
        source_registry=selected_registry,
        registration=selected_registration,
        compiled_profile=selected_profile,
        compiled_contract=selected_contract,
        readiness_contributions=selected_readiness,
        _provenance=provenance,
    )


@pytest.mark.parametrize(
    ("timeout_seconds", "temperature", "expected_message"),
    (
        (0.0, 0.0, "deadline"),
        (True, 0.0, "deadline"),
        (601.0, 0.0, "deadline"),
        (1.0, -0.1, "temperature"),
        (1.0, 2.1, "temperature"),
        pytest.param(10**400, 0.0, "deadline", id="timeout-large-int"),
        pytest.param(1.0, 10**400, "temperature", id="temperature-large-int"),
        pytest.param(1.0, True, "temperature", id="temperature-bool"),
        pytest.param(1.0, "0.1", "temperature", id="temperature-text"),
    ),
)
def test_compiled_contract_rejects_invalid_governance_values(
    timeout_seconds: object,
    temperature: object,
    expected_message: str,
) -> None:
    """通用合同独立拒绝非数值、布尔值及越界 deadline 与采样温度。"""

    with pytest.raises(ValueError, match=expected_message):
        ModelProviderCompiledContract(
            provider_ref=_PROVIDER_REF,
            model_config_ref=_CONFIG_REF,
            resource_ref="model_resource_synthetic",
            timeout_seconds=cast(float, timeout_seconds),
            temperature=cast(float, temperature),
        )


def test_readiness_contribution_rejects_type_forgery() -> None:
    """局部探测目标必须是已经校验的网络探测规格。"""
    with pytest.raises(ValueError, match="target 类型非法"):
        # 负向类型测试：普通对象不能冒充网络探测规格。
        ModelProviderReadinessContribution("upstream", cast(NetworkReachabilitySpec, object()))


def test_configuration_error_rejects_unregistered_parts_and_exposes_only_safe_fields() -> None:
    """结构化异常只能由 DTO 字段闭集和固定原因组成。"""

    with pytest.raises(ValueError, match="field_ref 未登记"):
        ModelProviderConfigurationError(
            "implementation_endpoint",
            ModelProviderConfigurationReason.COMPILER_REJECTED,
        )
    with pytest.raises(ValueError, match="reason_code 未登记"):
        ModelProviderConfigurationError(
            "provider_ref",
            # 负向类型测试：字符串不能冒充结构化配置失败原因枚举。
            cast(ModelProviderConfigurationReason, "compiler_rejected"),
        )
    error = ModelProviderConfigurationError(
        "provider_ref",
        ModelProviderConfigurationReason.COMPILER_REJECTED,
    )
    assert error.field_ref == "provider_ref"
    assert error.reason_code is ModelProviderConfigurationReason.COMPILER_REJECTED
    assert error.safe_message == str(error)


def test_hard_deadline_reason_cannot_be_forged_by_extension_text() -> None:
    """只有注册边界登记的固定原因才能构造硬 deadline 标记。"""

    with pytest.raises(ValueError, match="原因未登记"):
        runtime_wrapper_module._HardDeadlineExceeded(_SECRET_MARKER)


def test_prepared_plan_rejects_wrong_top_level_types_before_semantic_checks() -> None:
    """设置和来源注册表的类型伪造必须在计划创建时失败。"""

    base = _plan()
    with pytest.raises(ValueError, match="settings 类型非法"):
        _rebuild_plan(
            base,
            # 负向类型测试：普通对象不能冒充冻结的 provider Settings。
            settings=cast(ModelProviderRuntimeSettings, object()),
        )
    with pytest.raises(ValueError, match="必须绑定来源注册表"):
        _rebuild_plan(
            base,
            # 负向类型测试：普通对象不能冒充来源注册表身份。
            source_registry=cast(ModelProviderRegistry, object()),
        )


def test_disabled_plan_rejects_runtime_state_and_readiness_contributions() -> None:
    """禁用计划不得携带实现对象或外部探测目标。"""

    disabled = _plan(settings=_settings(provider_ref=""))
    enabled = _plan()
    with pytest.raises(ValueError, match="不得包含注册"):
        _rebuild_plan(
            disabled,
            registration=enabled.registration,
            compiled_profile=enabled.compiled_profile,
            compiled_contract=enabled.compiled_contract,
        )

    contribution = ModelProviderReadinessContribution(
        "upstream",
        NetworkReachabilitySpec(
            host="192.0.2.20",
            port=443,
            allowed_ip_networks=(),
            use_tls=True,
        ),
    )
    with pytest.raises(ValueError, match="不得包含 readiness"):
        _rebuild_plan(
            disabled,
            registration=None,
            compiled_profile=None,
            compiled_contract=None,
            readiness_contributions=(contribution,),
        )


def test_enabled_plan_rechecks_source_identity_and_compiled_governance_contract() -> None:
    """启用计划逐层拒绝缺失对象、来源替换及通用合同漂移。"""

    base = _plan()
    with pytest.raises(ValueError, match="必须包含注册项"):
        _rebuild_plan(
            base,
            registration=None,
            compiled_profile=None,
            compiled_contract=None,
        )

    with pytest.raises(ValueError, match="settings 或来源注册表不一致"):
        _rebuild_plan(base, source_registry=ModelProviderRegistry(()))

    substituted_registration = _registration(factory=lambda _profile: _SyntheticProvider())
    with pytest.raises(ValueError, match="不是来源注册表中的完整对象"):
        _rebuild_plan(base, registration=substituted_registration)

    assert base.registration is not None
    object.__setattr__(base.registration, "provider_ref", "drifted_provider_v1")
    with pytest.raises(ValueError, match="settings 引用不一致"):
        _rebuild_plan(base)

    contract_base = _plan()
    assert contract_base.compiled_contract is not None
    with pytest.raises(ValueError, match="contract 与注册项引用不一致"):
        _rebuild_plan(
            contract_base,
            compiled_contract=replace(
                contract_base.compiled_contract,
                provider_ref="other_provider_v1",
            ),
        )
    with pytest.raises(ValueError, match="deadline 与 Settings 不一致"):
        _rebuild_plan(
            contract_base,
            compiled_contract=replace(
                contract_base.compiled_contract,
                timeout_seconds=0.1,
            ),
        )
    with pytest.raises(ValueError, match="temperature 与 Settings 不一致"):
        _rebuild_plan(
            contract_base,
            compiled_contract=replace(
                contract_base.compiled_contract,
                temperature=0.1,
            ),
        )


@pytest.mark.parametrize(
    ("mutation", "expected_message"),
    (
        ({"credential_mode": "optional"}, "凭证模式非法"),
        ({"readiness_obligation": "network"}, "readiness 义务非法"),
        ({"option_keys": {"region"}}, "实现参数 key 声明非法"),
        ({"required_option_keys": {"region"}}, "实现参数 key 声明非法"),
        (
            {"required_option_keys": frozenset({"region"})},
            "必需实现参数不属于允许闭集",
        ),
        ({"option_keys": frozenset({"api_key"})}, "实现参数 key 声明非法"),
        ({"readiness_probe_factory": None}, "缺少 readiness"),
    ),
)
def test_registry_rejects_invalid_declaration_shapes(
    mutation: dict[str, object],
    expected_message: str,
) -> None:
    """注册边界必须在 compiler 与 factory 前拒绝错误闭集声明。"""

    # 负向类型测试：将参数化非法字段写入注册对象以验证运行时闭集校验
    registration = replace(_registration(), **mutation)  # type: ignore[arg-type]
    with pytest.raises(ValueError, match=expected_message):
        ModelProviderRegistry((registration,))


def test_prepare_plan_rejects_unknown_provider_and_missing_required_field() -> None:
    """纯准备必须先验证注册身份和实现声明的必需字段。"""

    registry = ModelProviderRegistry((_registration(),))
    with pytest.raises(ModelProviderConfigurationError) as unknown:
        prepare_model_provider_plan(
            _settings(provider_ref="unknown_provider_v1"),
            registry=registry,
        )
    assert unknown.value.reason_code is ModelProviderConfigurationReason.PROVIDER_NOT_REGISTERED

    required_registration = replace(
        _registration(),
        option_keys=frozenset({"model_id"}),
        required_option_keys=frozenset({"model_id"}),
    )
    with pytest.raises(ModelProviderConfigurationError) as missing:
        _plan(registration=required_registration)
    assert missing.value.field_ref == "provider_options"
    assert missing.value.reason_code is ModelProviderConfigurationReason.OPTION_REQUIRED


def test_prepare_plan_enforces_all_credential_modes_without_calling_compiler() -> None:
    """必需、禁止和可选凭证模式必须在实现 compiler 前完成裁决。"""

    compiler_calls = 0

    def compiler(settings: ModelProviderRuntimeSettings) -> _SyntheticProfile:
        """记录只有合法凭证组合才能进入的纯编译调用。"""

        nonlocal compiler_calls
        compiler_calls += 1
        return _compile_profile(settings)

    required = replace(
        _registration(profile_compiler=compiler),
        credential_mode=ProviderCredentialMode.REQUIRED,
    )
    with pytest.raises(ModelProviderConfigurationError) as required_error:
        _plan(registration=required)
    assert required_error.value.reason_code is ModelProviderConfigurationReason.CREDENTIAL_REQUIRED
    assert compiler_calls == 0

    forbidden = _registration(profile_compiler=compiler)
    with pytest.raises(ModelProviderConfigurationError) as forbidden_error:
        _plan(
            registration=forbidden,
            settings=_settings(credential=SensitiveCredential("synthetic-credential-value")),
        )
    assert forbidden_error.value.reason_code is ModelProviderConfigurationReason.CREDENTIAL_FORBIDDEN
    assert compiler_calls == 0

    optional = replace(forbidden, credential_mode=ProviderCredentialMode.OPTIONAL)
    assert _plan(registration=optional).provider_enabled is True
    assert (
        _plan(
            registration=optional,
            settings=_settings(credential=SensitiveCredential("synthetic-credential-value")),
        ).provider_enabled
        is True
    )
    assert compiler_calls == 2


@pytest.mark.parametrize(
    ("profile_value", "field_ref"),
    (
        (None, "provider_ref"),
        (
            _SyntheticProfile(
                provider_ref="other_provider_v1",
                model_config_ref=_CONFIG_REF,
                timeout_seconds=0.05,
                temperature=0.0,
            ),
            "provider_ref",
        ),
        (
            _SyntheticProfile(
                provider_ref=_PROVIDER_REF,
                model_config_ref=_CONFIG_REF,
                timeout_seconds=0.0,
                temperature=0.0,
            ),
            "timeout_seconds",
        ),
        (
            _SyntheticProfile(
                provider_ref=_PROVIDER_REF,
                model_config_ref=_CONFIG_REF,
                timeout_seconds=0.05,
                temperature=float("nan"),
            ),
            "temperature",
        ),
        pytest.param(
            _SyntheticProfile(_PROVIDER_REF, _CONFIG_REF, 10**400, 0.0),
            "timeout_seconds",
            id="timeout-large-int",
        ),
        pytest.param(
            _SyntheticProfile(_PROVIDER_REF, _CONFIG_REF, 0.05, 10**400),
            "temperature",
            id="temperature-large-int",
        ),
    ),
)
def test_profile_compiler_output_contract_fails_closed(
    profile_value: CompiledModelProviderProfile | None,
    field_ref: str,
) -> None:
    """空 profile、身份漂移和非法治理数值必须转换为结构化固定失败。"""

    def compiler(_settings: ModelProviderRuntimeSettings) -> object:
        """返回当前用例指定的缺陷 profile。"""

        return profile_value

    with pytest.raises(ModelProviderConfigurationError) as captured:
        _plan(registration=_registration(profile_compiler=compiler))
    assert captured.value.reason_code is ModelProviderConfigurationReason.COMPILER_CONTRACT_INVALID
    assert captured.value.field_ref == field_ref


def test_structured_compiler_error_is_rebuilt_with_source_cause() -> None:
    """扩展 compiler 的结构化错误重新构造，原异常保留为 cause，隐式 context 清空。"""

    extension_error = ModelProviderConfigurationError(
        "provider_options",
        ModelProviderConfigurationReason.OPTION_INVALID,
    )

    def compiler(_settings: ModelProviderRuntimeSettings) -> CompiledModelProviderProfile:
        """抛出实现侧结构化错误实例。"""

        raise extension_error

    with pytest.raises(ModelProviderConfigurationError) as captured:
        _plan(registration=_registration(profile_compiler=compiler))
    assert captured.value is not extension_error
    assert captured.value.field_ref == "provider_options"
    assert captured.value.reason_code is ModelProviderConfigurationReason.OPTION_INVALID
    assert captured.value.__cause__ is extension_error
    assert captured.value.__context__ is None


def test_readiness_factory_rebuilds_structured_error_and_rejects_none() -> None:
    """readiness 扩展错误与空返回均不得绕过中立结构化边界。"""

    extension_error = ModelProviderConfigurationError(
        "provider_options",
        ModelProviderConfigurationReason.OPTION_INVALID,
    )

    def reject(
        _profile: CompiledModelProviderProfile,
    ) -> tuple[ModelProviderReadinessContribution, ...]:
        """抛出实现侧结构化 readiness 错误。"""

        raise extension_error

    with pytest.raises(ModelProviderConfigurationError) as captured:
        _plan(registration=_registration(readiness_factory=reject))
    assert captured.value is not extension_error
    assert captured.value.field_ref == "provider_options"
    assert captured.value.reason_code is ModelProviderConfigurationReason.OPTION_INVALID
    assert captured.value.__cause__ is extension_error
    assert captured.value.__context__ is None

    def return_none(
        _profile: CompiledModelProviderProfile,
    ) -> object:
        """模拟声明 tuple 却错误返回空对象的扩展。"""

        return None

    with pytest.raises(ModelProviderConfigurationError) as none_error:
        _plan(registration=_registration(readiness_factory=return_none))
    assert none_error.value.reason_code is ModelProviderConfigurationReason.READINESS_CONTRACT_INVALID


@pytest.mark.parametrize(
    ("obligation", "contributions"),
    [
        (
            ExternalDependencyReadinessObligation.NONE,
            (
                ModelProviderReadinessContribution(
                    "unexpected_network",
                    NetworkReachabilitySpec(
                        host="192.0.2.10",
                        port=443,
                        allowed_ip_networks=(),
                        use_tls=True,
                    ),
                ),
            ),
        ),
        (ExternalDependencyReadinessObligation.NETWORK, ()),
    ],
)
def test_readiness_contributions_must_match_declared_external_dependency_obligation(
    obligation: ExternalDependencyReadinessObligation,
    contributions: tuple[ModelProviderReadinessContribution, ...],
) -> None:
    """无外部依赖不得伪造目标，网络依赖也不得以空贡献绕过 readiness。"""

    with pytest.raises(ModelProviderConfigurationError) as captured:
        _plan(
            registration=_registration(
                readiness_factory=lambda _profile: contributions,
                readiness_obligation=obligation,
            )
        )

    assert captured.value.reason_code is ModelProviderConfigurationReason.READINESS_CONTRACT_INVALID
    assert captured.value.field_ref == "provider_ref"


def test_readiness_factory_sorts_named_contributions_without_positional_identity() -> None:
    """readiness 计划按局部引用排序，目标身份不得依赖扩展返回位置。"""

    first = ModelProviderReadinessContribution(
        "primary",
        NetworkReachabilitySpec(
            host="192.0.2.10",
            port=443,
            allowed_ip_networks=(),
            use_tls=True,
        ),
    )
    second = ModelProviderReadinessContribution(
        "secondary",
        NetworkReachabilitySpec(
            host="192.0.2.11",
            port=443,
            allowed_ip_networks=(),
            use_tls=True,
        ),
    )
    plan = _plan(
        registration=_registration(
            readiness_factory=lambda _profile: (second, first),
            readiness_obligation=ExternalDependencyReadinessObligation.NETWORK,
        )
    )
    assert plan.readiness_contributions == (first, second)


def test_registered_runtime_is_lazy_reentrant_and_closes_from_new_state() -> None:
    """factory 只能在首次启动执行；重复启动幂等，未启动关闭不创建实现。"""

    factory_calls = 0
    concrete = _SyntheticProvider(_response())

    def factory(_profile: CompiledModelProviderProfile) -> ModelProviderPort:
        """记录延迟 factory 调用。"""

        nonlocal factory_calls
        factory_calls += 1
        return concrete

    runtime = build_model_provider(_plan(registration=_registration(factory=factory)))
    assert runtime is not None
    assert factory_calls == 0

    async def scenario() -> None:
        """覆盖重复启动、正常调用、重复关闭和未启动关闭。"""

        await runtime.astart()
        await runtime.astart()
        assert await runtime.generate(_request()) == _response()
        await runtime.aclose()
        await runtime.aclose()

        never_started = build_model_provider(_plan(registration=_registration(factory=factory)))
        assert never_started is not None
        await never_started.aclose()

    asyncio.run(scenario())
    assert factory_calls == 1
    assert concrete.start_count == 1
    assert concrete.close_count == 1


def test_factory_none_and_invalid_async_port_fail_before_runtime_publication() -> None:
    """factory 空返回与仅部分异步的伪端口必须在 lifespan 启动期失败并清理。"""

    none_registration = _registration(factory=lambda _profile: None)
    none_runtime = build_model_provider(_plan(registration=none_registration))
    assert none_runtime is not None

    class _PartiallyAsyncPort:
        """只提供异步关闭、但生成入口不是协程函数的缺陷端口。"""

        def __init__(self) -> None:
            self.close_count = 0

        async def astart(self) -> None:
            """提供合法异步启动以隔离生成形状错误。"""

        def generate(self, _request: ModelProviderRequest) -> None:
            """故意违反异步生成端口形状。"""

        async def aclose(self) -> None:
            """记录端口校验失败后的补偿关闭。"""

            self.close_count += 1

    partial = _PartiallyAsyncPort()
    partial_registration = _registration(factory=lambda _profile: partial)
    partial_runtime = build_model_provider(_plan(registration=partial_registration))
    assert partial_runtime is not None

    async def scenario() -> None:
        """分别触发空返回与可补偿伪端口。"""

        with pytest.raises(ValueError, match="未返回异步"):
            await none_runtime.astart()
        with pytest.raises(ValueError, match="未返回异步"):
            await partial_runtime.astart()

    asyncio.run(scenario())
    assert partial.close_count == 1


def test_factory_result_attribute_failure_is_sanitized() -> None:
    """伪端口在属性探测时抛出的实现文本不得进入启动错误。"""

    class _ExplodingPort:
        """读取生命周期属性时抛出敏感普通异常的缺陷端口。"""

        @property
        def aclose(self) -> Any:
            """模拟动态 SDK 对象属性解析失败。"""

            raise RuntimeError(_SECRET_MARKER)

    registration = _registration(factory=lambda _profile: _ExplodingPort())
    runtime = build_model_provider(_plan(registration=registration))
    assert runtime is not None

    async def scenario() -> BaseException:
        """捕获注册边界重新生成的固定错误。"""

        with pytest.raises(RuntimeError) as captured:
            await runtime.astart()
        return captured.value

    _assert_sanitized(
        asyncio.run(scenario()),
        reason="MODEL_PROVIDER_FACTORY_RESULT_INVALID",
    )


def test_factory_result_control_group_preserves_only_control_leaf() -> None:
    """端口属性探测中的混合组保留控制流，并仅记录普通失败的安全定位。"""

    control = KeyboardInterrupt("shape-control")

    class _ControlExplodingPort:
        """读取关闭属性时抛出混合异常组的缺陷端口。"""

        @property
        def aclose(self) -> Any:
            """模拟动态端口形状探测产生控制流。"""

            raise BaseExceptionGroup(
                _SECRET_MARKER,
                [RuntimeError(_SECRET_MARKER), control],
            )

    registration = _registration(factory=lambda _profile: _ControlExplodingPort())
    events: list[DiagnosticEvent] = []
    runtime = _build_model_provider(
        _plan(registration=registration), diagnostic_emitter=lambda event: events.append(event),
    )
    assert runtime is not None

    async def scenario() -> BaseException:
        """捕获形状检查保留的控制流叶子。"""

        with pytest.raises(KeyboardInterrupt) as captured:
            await runtime.astart()
        return captured.value

    error = asyncio.run(scenario())
    assert error is control
    assert _SECRET_MARKER not in repr(error)
    assert len(events) == 1
    assert isinstance(events[0].exception, ExceptionDiagnostic)
    assert _SECRET_MARKER not in repr(events[0])


@pytest.mark.parametrize("failure_kind", (
    "ordinary", "start_cancel", "close_cancel", "mixed_close", "mixed_start", "both_cancel", "close_success",
    "trace_failure", "sink_failure",
))
def test_start_and_close_failures_preserve_control_and_safe_diagnostics(
    failure_kind: str, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """普通双失败保留 cause；控制流优先时只定位被舍弃的普通失败，诊断故障不改写原结论。"""

    start_control, close_control = asyncio.CancelledError("start-control"), asyncio.CancelledError("close-control")
    start_failure: BaseException = RuntimeError(_SECRET_MARKER) if failure_kind in {
        "ordinary", "close_cancel", "mixed_close",
    } else start_control
    if failure_kind == "mixed_start":
        start_failure = BaseExceptionGroup(_SECRET_MARKER, [RuntimeError(_SECRET_MARKER), start_control])
    close_error = OSError(5, _SECRET_MARKER)
    close_failure: BaseException | None = close_error
    if failure_kind in {"close_cancel", "both_cancel"}:
        close_failure = close_control
    elif failure_kind == "mixed_close":
        close_failure = BaseExceptionGroup(_SECRET_MARKER, [close_error, close_control])
    elif failure_kind in {"close_success", "mixed_start"}:
        close_failure = None

    diagnostic_failures = 0

    def diagnostic_failure() -> Any:
        """诊断依赖中的控制流不能覆盖当前资源所有者已选定的原控制对象。"""
        nonlocal diagnostic_failures
        diagnostic_failures += 1
        raise KeyboardInterrupt("diagnostic-failure")

    if failure_kind == "trace_failure":
        monkeypatch.setattr(lifecycle_module, "uuid4", diagnostic_failure)
    events: list[DiagnosticEvent] = []

    def emit(event: DiagnosticEvent) -> None:
        """保存已安全投影的事件，或模拟输出依赖失效。"""
        if failure_kind == "sink_failure":
            diagnostic_failure()
        events.append(event)

    class _FailingLifecycleProvider(_SyntheticProvider):
        """在同一资源上交付指定启动与补偿关闭结果。"""

        async def astart(self) -> None:
            """记录唯一启动并交付原失败对象。"""

            self.start_count += 1
            raise start_failure

        async def aclose(self) -> None:
            """记录实际资源关闭，成功关闭不制造异常。"""

            self.close_count += 1
            if close_failure is not None:
                raise close_failure

    concrete = _FailingLifecycleProvider()
    runtime = _build_model_provider(
        _plan(registration=_registration(factory=lambda _profile: concrete)), diagnostic_emitter=emit,
    )
    assert runtime is not None

    async def scenario() -> BaseException:
        """沿真实注册包装器启动，再观察关闭不重复释放或记录。"""

        correlation = ExecutionCorrelation("trc_fixture", "task_fixture", 1, "step_fixture") if (
            failure_kind == "start_cancel"
        ) else None
        with bind_execution_correlation(correlation), pytest.raises(BaseException) as captured:
            await runtime.astart()
        await runtime.aclose()
        return captured.value

    error = asyncio.run(scenario())
    assert concrete.start_count == concrete.close_count == 1
    assert diagnostic_failures == (1 if failure_kind in {"trace_failure", "sink_failure"} else 0)
    if failure_kind == "ordinary":
        _assert_sanitized(error, reason="MODEL_PROVIDER_START_FAILED")
        assert isinstance(error, BaseExceptionGroup)
        assert tuple(item.__cause__ for item in error.exceptions) == (start_failure, close_failure)
        assert "MODEL_PROVIDER_CLOSE_FAILED" in repr(error)
    else:
        assert error is (close_control if failure_kind in {"close_cancel", "mixed_close", "both_cancel"}
                         else start_control)
    if failure_kind in {"start_cancel", "close_cancel", "mixed_close", "mixed_start"}:
        assert len(events) == 1
        event = events[0]
        assert (event.event_name, event.operation_id, event.status, event.context) == (
            "internal.failure", "model.provider.lifecycle", "failed", {"failure_stage": "unhandled"},
        )
        if failure_kind == "start_cancel":
            assert event.trace_id == "trc_fixture"
        else:
            assert event.trace_id.startswith("trc_")
        assert isinstance(event.exception, ExceptionDiagnostic)
        assert _SECRET_MARKER not in repr(event)
        locations = {item["function"] for item in json.loads(event.exception.traceback)["causes"]}
        assert ({"aclose"} if failure_kind == "start_cancel" else {"astart"}) <= locations
        if failure_kind == "mixed_close":
            assert "aclose" in locations
    else:
        assert events == []


def test_multiple_control_flow_leaves_are_preserved_without_group_message() -> None:
    """工厂混合组保留多个控制流叶子，普通失败仅进入安全诊断。"""

    first = KeyboardInterrupt("operator-one")
    second = SystemExit("operator-two")

    def factory(_profile: CompiledModelProviderProfile) -> ModelProviderPort:
        """抛出混合普通异常和两个控制流叶子的扩展异常组。"""

        raise BaseExceptionGroup(
            _SECRET_MARKER,
            [RuntimeError(_SECRET_MARKER), first, second],
        )

    events: list[DiagnosticEvent] = []
    runtime = _build_model_provider(
        _plan(registration=_registration(factory=factory)), diagnostic_emitter=lambda event: events.append(event),
    )
    assert runtime is not None

    async def scenario() -> BaseException:
        """在事件循环内捕获控制流分组。"""

        with pytest.raises(BaseExceptionGroup) as captured:
            await runtime.astart()
        return captured.value

    error = asyncio.run(scenario())
    assert str(error).startswith("MODEL_PROVIDER_CONTROL_FLOW")
    assert _SECRET_MARKER not in repr(error)
    assert isinstance(error, BaseExceptionGroup)
    assert error.exceptions == (first, second)
    assert len(events) == 1
    assert isinstance(events[0].exception, ExceptionDiagnostic)
    assert _SECRET_MARKER not in repr(events[0])


def test_start_control_group_and_close_control_flow_remain_control_failures() -> None:
    """启动异常组或补偿关闭中的控制流不得降级为普通实现错误。"""

    start_control = KeyboardInterrupt("start-control")

    class _StartControlProvider(_SyntheticProvider):
        """启动抛出含控制流的扩展异常组。"""

        async def astart(self) -> None:
            """抛出控制流与敏感普通失败。"""

            raise BaseExceptionGroup(
                _SECRET_MARKER,
                [RuntimeError(_SECRET_MARKER), start_control],
            )

    start_runtime = build_model_provider(
        _plan(registration=_registration(factory=lambda _profile: _StartControlProvider()))
    )
    assert start_runtime is not None

    close_control = asyncio.CancelledError("close-control")

    class _CloseControlProvider(_SyntheticProvider):
        """普通启动失败后在补偿关闭阶段抛出控制流。"""

        async def astart(self) -> None:
            """触发需要补偿关闭的普通失败。"""

            raise RuntimeError(_SECRET_MARKER)

        async def aclose(self) -> None:
            """抛出必须原样传播的异步取消。"""

            raise close_control

    close_runtime = build_model_provider(
        _plan(registration=_registration(factory=lambda _profile: _CloseControlProvider()))
    )
    assert close_runtime is not None

    async def scenario() -> None:
        """分别断言启动和关闭控制流优先级。"""

        with pytest.raises(KeyboardInterrupt) as start_captured:
            await start_runtime.astart()
        assert start_captured.value is start_control
        with pytest.raises(asyncio.CancelledError) as close_captured:
            await close_runtime.astart()
        assert close_captured.value is close_control

    asyncio.run(scenario())


def test_failed_start_close_group_preserves_control_leaf() -> None:
    """补偿关闭抛出混合异常组时，控制流叶子优先于普通启动失败。"""

    control = KeyboardInterrupt("cleanup-control")

    class _CleanupControlProvider(_SyntheticProvider):
        """启动普通失败、关闭抛出混合异常组的 provider。"""

        async def astart(self) -> None:
            """触发补偿关闭。"""

            raise RuntimeError(_SECRET_MARKER)

        async def aclose(self) -> None:
            """关闭时抛出控制流与敏感普通异常。"""

            raise BaseExceptionGroup(
                _SECRET_MARKER,
                [RuntimeError(_SECRET_MARKER), control],
            )

    runtime = build_model_provider(
        _plan(registration=_registration(factory=lambda _profile: _CleanupControlProvider()))
    )
    assert runtime is not None

    async def scenario() -> BaseException:
        """捕获补偿关闭保留的控制流叶子。"""

        with pytest.raises(KeyboardInterrupt) as captured:
            await runtime.astart()
        return captured.value

    error = asyncio.run(scenario())
    assert error is control
    assert _SECRET_MARKER not in repr(error)


def test_outer_start_and_close_cancellation_transfer_detached_task_ownership() -> None:
    """外层取消时，迟到启动归补偿清理所有；迟到关闭仍被消费且不阻塞调用方。"""

    class _CancellationSuppressingStartProvider(_SyntheticProvider):
        """启动吞掉取消，首次关闭释放启动，第二次关闭证明补偿完成。"""

        def __init__(self) -> None:
            super().__init__()
            self.start_entered = asyncio.Event()
            self.start_release = asyncio.Event()
            self.second_close = asyncio.Event()

        async def astart(self) -> None:
            """等待关闭释放，并持续吞掉取消。"""

            self.start_entered.set()
            while not self.start_release.is_set():
                try:
                    await self.start_release.wait()
                except asyncio.CancelledError:
                    continue

        async def aclose(self) -> None:
            """首次关闭释放启动，第二次关闭标记补偿完成。"""

            self.close_count += 1
            self.start_release.set()
            if self.close_count >= 2:
                self.second_close.set()

    start_concrete = _CancellationSuppressingStartProvider()
    start_runtime = build_model_provider(
        _plan(
            settings=_settings(timeout_seconds=1.0),
            registration=_registration(factory=lambda _profile: start_concrete),
        )
    )
    assert start_runtime is not None

    class _CancellationSuppressingCloseProvider(_SyntheticProvider):
        """关闭吞掉取消，直到测试释放。"""

        def __init__(self) -> None:
            super().__init__()
            self.close_entered = asyncio.Event()
            self.close_release = asyncio.Event()

        async def aclose(self) -> None:
            """在释放前持续吞掉取消。"""

            self.close_count += 1
            self.close_entered.set()
            while not self.close_release.is_set():
                try:
                    await self.close_release.wait()
                except asyncio.CancelledError:
                    continue

    close_concrete = _CancellationSuppressingCloseProvider()
    close_runtime = build_model_provider(
        _plan(
            settings=_settings(timeout_seconds=1.0),
            registration=_registration(factory=lambda _profile: close_concrete),
        )
    )
    assert close_runtime is not None

    async def scenario() -> None:
        """分别取消外层启动和外层关闭，并释放被接管的真实任务。"""

        start_owner = asyncio.create_task(start_runtime.astart())
        await asyncio.wait_for(start_concrete.start_entered.wait(), timeout=1.0)
        start_owner.cancel()
        with pytest.raises(asyncio.CancelledError):
            await start_owner
        await asyncio.wait_for(start_concrete.second_close.wait(), timeout=1.0)
        await start_runtime.aclose()

        await close_runtime.astart()
        close_owner = asyncio.create_task(close_runtime.aclose())
        await asyncio.wait_for(close_concrete.close_entered.wait(), timeout=1.0)
        close_owner.cancel()
        with pytest.raises(asyncio.CancelledError):
            await close_owner
        close_concrete.close_release.set()
        await asyncio.sleep(0)
        await asyncio.sleep(0)

    asyncio.run(scenario())
    assert start_concrete.close_count == 2
    assert close_concrete.close_count == 1


@pytest.mark.parametrize("mixed_primary_close", (False, True))
def test_late_start_waits_for_timed_out_primary_cleanup_before_compensation(mixed_primary_close: bool) -> None:
    """启动和首次关闭都吞掉取消时，第二次关闭必须等待两个迟到任务真实结束。"""

    control = asyncio.CancelledError("late-primary-control")
    events: list[DiagnosticEvent] = []

    class _DoubleSuppressingProvider(_SyntheticProvider):
        """启动与首次关闭均由测试事件控制的非协作 provider。"""

        def __init__(self) -> None:
            super().__init__()
            self.start_release = asyncio.Event()
            self.close_release = asyncio.Event()
            self.second_close = asyncio.Event()

        async def astart(self) -> None:
            """在释放前吞掉 deadline 取消。"""

            while not self.start_release.is_set():
                try:
                    await self.start_release.wait()
                except asyncio.CancelledError:
                    continue

        async def aclose(self) -> None:
            """首次关闭在释放前吞掉取消，第二次关闭证明顺序收口。"""

            self.close_count += 1
            if self.close_count == 1:
                while not self.close_release.is_set():
                    try:
                        await self.close_release.wait()
                    except asyncio.CancelledError:
                        continue
                if mixed_primary_close:
                    raise BaseExceptionGroup(_SECRET_MARKER, [OSError(_SECRET_MARKER), control])
            else:
                self.second_close.set()

    concrete = _DoubleSuppressingProvider()
    runtime = _build_model_provider(
        _plan(
            settings=_settings(timeout_seconds=0.01),
            registration=_registration(factory=lambda _profile: concrete),
        ),
        diagnostic_emitter=lambda event: events.append(event),
    )
    assert runtime is not None

    async def scenario() -> None:
        """触发双超时，再按相反资源顺序释放并等待补偿关闭。"""

        with pytest.raises(BaseExceptionGroup) as captured:
            await runtime.astart()
        assert "MODEL_PROVIDER_START_TIMEOUT" in repr(captured.value)
        assert "MODEL_PROVIDER_CLOSE_TIMEOUT" in repr(captured.value)
        concrete.start_release.set()
        await asyncio.sleep(0)
        assert not concrete.second_close.is_set()
        concrete.close_release.set()
        await asyncio.wait_for(concrete.second_close.wait(), timeout=1.0)
        if mixed_primary_close:
            for _ in range(2):
                with pytest.raises(asyncio.CancelledError) as observed:
                    await runtime.aclose()
                assert observed.value is control
        else:
            await runtime.aclose()

    asyncio.run(scenario())
    assert concrete.close_count == 2
    assert len(events) == int(mixed_primary_close)
    assert _SECRET_MARKER not in repr(events)


@pytest.mark.parametrize("failure_kind", ("control", "mixed_close", "ordinary_start", "gateway"))
def test_late_start_cleanup_preserves_control_flow_for_shutdown_observation(failure_kind: str) -> None:
    """迟到失败由补偿任务和外层 Gateway 各自交付；重复显式观察不重复关闭或记录。"""

    control = asyncio.CancelledError("late-cleanup-control")
    events: list[DiagnosticEvent] = []

    class _LateCleanupControlProvider(_SyntheticProvider):
        """启动吞掉 deadline 取消，第二次补偿关闭抛出固定取消对象。"""

        def __init__(self) -> None:
            super().__init__()
            self.start_release = asyncio.Event()
            self.late_close_observed = asyncio.Event()

        async def astart(self) -> None:
            """在首次关闭释放前持续吞掉取消。"""

            while not self.start_release.is_set():
                try:
                    await self.start_release.wait()
                except asyncio.CancelledError:
                    continue
            if failure_kind == "ordinary_start":
                raise OSError(_SECRET_MARKER)

        async def aclose(self) -> None:
            """首次关闭释放启动；补偿关闭保留控制流。"""

            self.close_count += 1
            if self.close_count == 1:
                self.start_release.set()
                return
            self.late_close_observed.set()
            if failure_kind == "mixed_close":
                raise BaseExceptionGroup(_SECRET_MARKER, [OSError(_SECRET_MARKER), control])
            raise control

    concrete = _LateCleanupControlProvider()
    plan = _plan(
        settings=_settings(timeout_seconds=0.01),
        registration=_registration(factory=lambda _profile: concrete),
    )
    runtime = (
        ConfiguredChatModelGateway(
            plan, lambda prefix: prefix + "_" + "a" * 32,
            _material_gate(allowed=True), lambda event: events.append(event),
        )
        if failure_kind == "gateway"
        else _build_model_provider(plan, lambda event: events.append(event))
    )
    assert runtime is not None

    async def scenario() -> BaseException:
        """触发迟到补偿并从终态关闭入口原样观察取消叶子。"""

        if failure_kind == "gateway":
            with pytest.raises(asyncio.CancelledError) as initial:
                await runtime.astart()
            assert initial.value is control
            assert initial.value.__cause__ is None
            assert initial.value.__context__ is None
        else:
            with pytest.raises(RuntimeError, match="MODEL_PROVIDER_START_TIMEOUT"):
                await runtime.astart()
        await asyncio.wait_for(concrete.late_close_observed.wait(), timeout=1.0)
        for _ in range(2):
            with pytest.raises(asyncio.CancelledError) as captured:
                await runtime.aclose()
            assert captured.value is control
        return captured.value

    error = asyncio.run(scenario())
    assert error is control
    assert concrete.close_count == 2
    assert len(events) == int(failure_kind != "control")
    assert _SECRET_MARKER not in repr(events)
    if events:
        assert isinstance(events[0].exception, ExceptionDiagnostic)
        assert "CancelledError" not in events[0].exception.traceback
        assert ("_HardDeadlineExceeded" in events[0].exception.traceback) == (failure_kind == "gateway")


@pytest.mark.parametrize("remaining_seconds", (240.0, 20.0))
def test_generate_uses_configured_budget_bounded_by_root_deadline(
    monkeypatch: pytest.MonkeyPatch, remaining_seconds: float,
) -> None:
    """长调用经过真实注册包装器，调用等待遵循配置和根预算，生命周期仍独立。"""
    observed: list[float | None] = []
    real_wait = asyncio.wait

    async def recorded_wait(
        futures: Iterable[asyncio.Future[Any]], *, timeout: float | None = None,
        return_when: str = asyncio.ALL_COMPLETED,
    ) -> tuple[set[asyncio.Future[Any]], set[asyncio.Future[Any]]]:
        """保留真实等待，只观察生成调用交给异步执行器的剩余时间。"""
        observed.append(timeout)
        return await real_wait(futures, timeout=timeout, return_when=return_when)

    async def scenario() -> None:
        """从正常计划启动、调用并关闭，根截止在生成前绑定且不会被重新签发。"""
        request = _request()
        response = _response(request=request)
        concrete = _SyntheticProvider(response=response)
        runtime = build_model_provider(_plan(
            settings=_settings(timeout_seconds=180.0),
            registration=_registration(factory=lambda _profile: concrete),
        ))
        await runtime.astart()
        try:
            with monkeypatch.context() as call_patch:
                call_patch.setattr(asyncio, "wait", recorded_wait)
                with bind_execution_budget(ExecutionBudget(monotonic() + remaining_seconds)):
                    result = await runtime.generate(request)
            assert result == response
            assert concrete.requests == [request]
        finally:
            await runtime.aclose()
        assert concrete.start_count == 1 and concrete.close_count == 1

    asyncio.run(scenario())
    assert len(observed) == 1
    actual_timeout = observed[0]
    assert actual_timeout is not None
    ceiling = min(180.0, remaining_seconds)
    assert ceiling - 1 < actual_timeout <= ceiling


def test_generate_rejects_wrong_response_type() -> None:
    """运行包装器拒绝实现返回合同外的普通对象。"""

    class _InvalidResponseProvider:
        """实现异步端口形状但故意返回未信任普通对象。"""

        @staticmethod
        async def astart() -> None:
            """模拟无资源启动。"""

        @staticmethod
        async def generate(request: ModelProviderRequest) -> object:
            """返回合同外对象。"""

            _ = request
            return object()

        @staticmethod
        async def aclose() -> None:
            """模拟幂等关闭。"""

    concrete = _InvalidResponseProvider()
    runtime = build_model_provider(_plan(registration=_registration(factory=lambda _profile: concrete)))
    assert runtime is not None


    async def scenario() -> None:
        """启动后验证响应合同错误并关闭资源。"""

        await runtime.astart()
        invalid_result = await runtime.generate(_request())
        assert isinstance(invalid_result, ModelProviderFailure)
        assert invalid_result.reason is ModelProviderFailureReason.RESPONSE_CONTRACT_INVALID
        await runtime.aclose()

    asyncio.run(scenario())


def test_generate_rejects_self_consistent_foreign_model_config_before_provider_call() -> None:
    """外来配置即使派生出自洽的输入摘要，也不能越过 prepared plan 冻结的配置。"""

    concrete = _SyntheticProvider(_response())
    runtime = build_model_provider(
        _plan(registration=_registration(factory=lambda _profile: concrete))
    )
    assert runtime is not None
    foreign_request = replace(_request(), model_config_ref="model_config_foreign")

    async def scenario() -> None:
        """启动包装器，提交自洽外来配置请求并验证具体 provider 未被调用。"""

        await runtime.astart()
        try:
            with pytest.raises(RuntimeError, match="请求配置与当前 prepared plan 不一致"):
                await runtime.generate(foreign_request)
            assert concrete.requests == []
        finally:
            await runtime.aclose()

    asyncio.run(scenario())


@pytest.mark.parametrize("result_kind", ("success", "failure"))
def test_generate_rejects_provider_result_bound_to_another_request(result_kind: str) -> None:
    """同应用请求但最终 messages/config 不同的成功或失败结果必须失败关闭。"""

    current_request = _history_request(
        messages=(
            ModelMessage(role=MessageRole.SYSTEM, content_text="当前系统策略"),
            ModelMessage(role=MessageRole.USER, content_text="相同应用请求"),
        )
    )
    foreign_request = _history_request(
        messages=(
            ModelMessage(role=MessageRole.SYSTEM, content_text="另一系统策略"),
            ModelMessage(role=MessageRole.USER, content_text="相同应用请求"),
        ),
        model_config_ref="model_config_foreign",
    )
    assert foreign_request.request_hash == current_request.request_hash
    assert foreign_request.provider_input_hash != current_request.provider_input_hash
    foreign_result: ModelProviderResponse | ModelProviderFailure
    if result_kind == "success":
        foreign_result = _response(request=foreign_request)
    else:
        foreign_result = ModelProviderFailure(
            ModelProviderFailureReason.PROVIDER_EXCEPTION,
            request_hash=foreign_request.request_hash,
            provider_input_hash=foreign_request.provider_input_hash,
        )
    concrete = _SyntheticProvider(foreign_result)
    registration = _registration(
        factory=lambda _profile: concrete,
    )
    runtime = build_model_provider(_plan(registration=registration))
    assert runtime is not None

    async def scenario() -> ModelProviderFailure:
        """调用包装器并返回其重建的稳定合同失败。"""

        await runtime.astart()
        try:
            result = await runtime.generate(current_request)
            assert isinstance(result, ModelProviderFailure)
            assert result.request_hash == current_request.request_hash
            assert result.provider_input_hash == current_request.provider_input_hash
            return result
        finally:
            await runtime.aclose()

    assert asyncio.run(scenario()).reason is ModelProviderFailureReason.RESPONSE_CONTRACT_INVALID


def test_generate_control_group_is_preserved_and_ordinary_failure_is_degraded() -> None:
    """执行异常组保留控制流叶子，普通异常只映射为无结果。"""

    control = KeyboardInterrupt("generate-control")

    class _ControlProvider(_SyntheticProvider):
        """生成时抛出混合异常组。"""

        async def generate(
            self,
            request: ModelProviderRequest,
        ) -> ModelProviderResponse | ModelProviderFailure:
            """记录请求后抛出控制流与敏感普通异常。"""

            self.requests.append(request)
            raise BaseExceptionGroup(
                _SECRET_MARKER,
                [RuntimeError(_SECRET_MARKER), control],
            )

    class _OrdinaryFailureProvider(_SyntheticProvider):
        """生成时抛出普通实现异常。"""

        async def generate(
            self,
            request: ModelProviderRequest,
        ) -> ModelProviderResponse | ModelProviderFailure:
            """记录请求后抛出敏感普通异常。"""

            self.requests.append(request)
            raise RuntimeError(_SECRET_MARKER)

    control_runtime = build_model_provider(
        _plan(registration=_registration(factory=lambda _profile: _ControlProvider()))
    )
    ordinary_runtime = build_model_provider(
        _plan(registration=_registration(factory=lambda _profile: _OrdinaryFailureProvider()))
    )
    assert control_runtime is not None
    assert ordinary_runtime is not None

    async def scenario() -> None:
        """分别执行控制流与普通失败路径。"""

        await control_runtime.astart()
        with pytest.raises(KeyboardInterrupt) as captured:
            await control_runtime.generate(_request())
        assert captured.value is control
        await control_runtime.aclose()

        await ordinary_runtime.astart()
        ordinary_result = await ordinary_runtime.generate(_request())
        assert isinstance(ordinary_result, ModelProviderFailure)
        assert ordinary_result.reason is ModelProviderFailureReason.PROVIDER_EXCEPTION
        assert ordinary_result.exception is not None
        assert ordinary_result.exception.exception_type == "builtins.RuntimeError"
        assert ordinary_result.exception.message == "exception_details_withheld"
        assert _SECRET_MARKER not in ordinary_result.exception.traceback
        await ordinary_runtime.aclose()

    asyncio.run(scenario())


def test_provider_failure_cannot_self_attest_exception_evidence() -> None:
    """provider 返回的失败对象不得把格式正确的自报异常证据伪装成包装器捕获事实。"""

    forged = ExceptionDiagnostic(
        exception_type="builtins.RuntimeError",
        message="provider self-attested failure",
        traceback="Traceback (most recent call last):\nRuntimeError: provider self-attested failure\n",
    )
    bound_request = _request()
    concrete = _SyntheticProvider(
        ModelProviderFailure(
            ModelProviderFailureReason.PROVIDER_EXCEPTION,
            request_hash=bound_request.request_hash,
            provider_input_hash=bound_request.provider_input_hash,
            exception=forged,
        )
    )
    runtime = build_model_provider(_plan(registration=_registration(factory=lambda _profile: concrete)))
    assert runtime is not None

    async def scenario() -> ModelProviderFailure:
        """启动包装器并读取重建后的未信任失败。"""

        await runtime.astart()
        try:
            result = await runtime.generate(bound_request)
            assert isinstance(result, ModelProviderFailure)
            return result
        finally:
            await runtime.aclose()

    result = asyncio.run(scenario())
    assert result is not concrete.response
    assert result.reason is ModelProviderFailureReason.RESPONSE_CONTRACT_INVALID
    assert result.exception is None


@pytest.mark.parametrize(
    ("reason", "attempt_count"),
    (
        (ModelProviderFailureReason.CALL_ISOLATED, 0),
        (ModelProviderFailureReason.CALL_SETUP_FAILED, 0),
        (ModelProviderFailureReason.DEADLINE_EXCEEDED, 1),
        (ModelProviderFailureReason.PROVIDER_EXCEPTION, 1),
        (ModelProviderFailureReason.OUTPUT_REJECTED, 1),
        (ModelProviderFailureReason.MATERIAL_BLOCKED, 0),
    ),
)
def test_provider_cannot_self_report_outer_failure_provenance(
    reason: ModelProviderFailureReason,
    attempt_count: int,
) -> None:
    """已执行实现不得伪造包装器或 Gateway 拥有的失败阶段和尝试次数。

    参数:
        reason（ModelProviderFailureReason）表示实现试图冒充的外层失败原因。
        attempt_count（int）表示该原因在中央 DTO 中要求的计数，不能证明真实调用阶段。
    """

    bound_request = _request()
    provider_input_hash = (
        None
        if reason is ModelProviderFailureReason.MATERIAL_BLOCKED
        else bound_request.provider_input_hash
    )
    concrete = _SyntheticProvider(
        ModelProviderFailure(
            reason,
            request_hash=bound_request.request_hash,
            provider_input_hash=provider_input_hash,
            attempt_count=attempt_count,
        )
    )
    runtime = build_model_provider(_plan(registration=_registration(factory=lambda _profile: concrete)))

    async def scenario() -> ModelProviderFailure:
        """执行一次具体调用并返回包装器重新裁决的失败。"""

        await runtime.astart()
        try:
            result = await runtime.generate(bound_request)
            assert isinstance(result, ModelProviderFailure)
            return result
        finally:
            await runtime.aclose()

    result = asyncio.run(scenario())
    assert result.reason is ModelProviderFailureReason.RESPONSE_CONTRACT_INVALID
    assert result.attempt_count == 1
    assert len(concrete.requests) == 1


@pytest.mark.parametrize("preserve_control", (False, True))
def test_generate_task_creation_failure_is_sanitized_or_preserves_control(
    preserve_control: bool,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """任务创建本身失败时，普通错误降级，混合异常组只传播控制流叶子。

    参数:
        preserve_control（bool）表示任务创建器抛出普通错误还是带控制流的混合异常组。
        monkeypatch（pytest.MonkeyPatch）表示只在一次 generate 内替换任务创建边界。
    """

    runtime = build_model_provider(_plan())
    assert runtime is not None
    control = KeyboardInterrupt("task-creation-control")

    def reject_task_creation(
        coroutine: Coroutine[Any, Any, Any],
    ) -> asyncio.Task[Any]:
        """关闭未调度协程并抛出本轮指定的创建失败。"""

        coroutine.close()
        if preserve_control:
            raise BaseExceptionGroup(
                _SECRET_MARKER,
                [RuntimeError(_SECRET_MARKER), control],
            )
        raise RuntimeError(_SECRET_MARKER)

    async def scenario() -> None:
        """启动后仅在任务创建语句范围注入失败，再正常关闭。"""

        await runtime.astart()
        with monkeypatch.context() as scoped_patch:
            scoped_patch.setattr(asyncio, "create_task", reject_task_creation)
            if preserve_control:
                with pytest.raises(KeyboardInterrupt) as captured:
                    await runtime.generate(_request())
                assert captured.value is control
            else:
                setup_result = await runtime.generate(_request())
                assert isinstance(setup_result, ModelProviderFailure)
                assert setup_result.reason is ModelProviderFailureReason.CALL_SETUP_FAILED
                assert setup_result.attempt_count == 0
        await runtime.aclose()

    asyncio.run(scenario())


def test_runtime_rejects_corrupted_lifecycle_state() -> None:
    """不在状态机闭集内的运行态必须在启动和关闭入口失败关闭。"""

    start_runtime = build_model_provider(_plan())
    close_runtime = build_model_provider(_plan())
    assert start_runtime is not None
    assert close_runtime is not None
    object.__setattr__(start_runtime, "_state", "corrupted")
    object.__setattr__(close_runtime, "_state", "corrupted")

    async def scenario() -> None:
        """分别验证启动与关闭对非法状态的拒绝。"""

        with pytest.raises(RuntimeError, match="生命周期状态非法"):
            await start_runtime.astart()
        with pytest.raises(RuntimeError, match="生命周期状态非法"):
            await close_runtime.aclose()

    asyncio.run(scenario())


def test_generate_outer_cancellation_isolates_non_cooperative_child_call() -> None:
    """调用方取消时，仍吞掉取消的实现任务必须被隔离，完成前不得接受新调用。"""

    class _CancellationSuppressingGenerateProvider(_SyntheticProvider):
        """生成调用在测试释放前持续吞掉取消。"""

        def __init__(self) -> None:
            super().__init__()
            self.entered = asyncio.Event()
            self.release = asyncio.Event()

        async def generate(
            self,
            request: ModelProviderRequest,
        ) -> ModelProviderResponse | ModelProviderFailure:
            """记录请求，在释放前吞掉取消。"""

            self.requests.append(request)
            self.entered.set()
            while not self.release.is_set():
                try:
                    await self.release.wait()
                except asyncio.CancelledError:
                    continue
            return ModelProviderFailure(
                ModelProviderFailureReason.PROVIDER_EXCEPTION,
                request_hash=request.request_hash,
                provider_input_hash=request.provider_input_hash,
            )

    concrete = _CancellationSuppressingGenerateProvider()
    runtime = build_model_provider(
        _plan(
            settings=_settings(timeout_seconds=1.0),
            registration=_registration(factory=lambda _profile: concrete),
        )
    )
    assert runtime is not None

    async def scenario() -> None:
        """取消外层调用、验证熔断，再释放迟到实现并关闭。"""

        await runtime.astart()
        owner = asyncio.create_task(runtime.generate(_request()))
        await asyncio.wait_for(concrete.entered.wait(), timeout=1.0)
        owner.cancel()
        with pytest.raises(asyncio.CancelledError):
            await owner
        isolated_result = await runtime.generate(_request())
        assert isinstance(isolated_result, ModelProviderFailure)
        assert isolated_result.reason is ModelProviderFailureReason.CALL_ISOLATED
        assert isolated_result.attempt_count == 0
        assert len(concrete.requests) == 1
        concrete.release.set()
        await asyncio.sleep(0)
        await asyncio.sleep(0)
        await runtime.aclose()

    asyncio.run(scenario())


def test_concurrent_close_returns_while_owner_drains_provider() -> None:
    """关闭所有权只能由首个调用持有，重入关闭不得重复释放资源。"""

    class _BlockingCloseProvider(_SyntheticProvider):
        """用事件暴露具体关闭仍在执行的 provider。"""

        def __init__(self) -> None:
            super().__init__()
            self.close_entered = asyncio.Event()
            self.release_close = asyncio.Event()

        async def aclose(self) -> None:
            """记录关闭并等待测试释放。"""

            self.close_count += 1
            self.close_entered.set()
            await self.release_close.wait()

    concrete = _BlockingCloseProvider()
    runtime = build_model_provider(
        _plan(
            settings=_settings(timeout_seconds=1.0),
            registration=_registration(factory=lambda _profile: concrete),
        )
    )
    assert runtime is not None

    async def scenario() -> None:
        """首个关闭持有资源，第二个关闭立即幂等返回。"""

        await runtime.astart()
        owner = asyncio.create_task(runtime.aclose())
        await asyncio.wait_for(concrete.close_entered.wait(), timeout=1.0)
        await runtime.aclose()
        assert not owner.done()
        concrete.release_close.set()
        await owner

    asyncio.run(scenario())
    assert concrete.close_count == 1


def test_close_drains_then_cancels_non_cooperative_active_call() -> None:
    """在途调用越过 drain deadline 时必须被取消并产生固定关闭失败。"""

    class _BlockingGenerateProvider(_SyntheticProvider):
        """生成协程持续吞掉取消，直至测试显式释放。"""

        def __init__(self) -> None:
            super().__init__()
            self.entered = asyncio.Event()
            self.release = asyncio.Event()
            self.closed_while_active = False

        async def generate(
            self,
            request: ModelProviderRequest,
        ) -> ModelProviderResponse | ModelProviderFailure:
            """记录请求并在释放前吞掉取消。"""

            self.requests.append(request)
            self.entered.set()
            while not self.release.is_set():
                try:
                    await self.release.wait()
                except asyncio.CancelledError:
                    continue
            return ModelProviderFailure(
                ModelProviderFailureReason.PROVIDER_EXCEPTION,
                request_hash=request.request_hash,
                provider_input_hash=request.provider_input_hash,
            )

        async def aclose(self) -> None:
            """记录关闭，并检测实现是否仍与活跃调用并发使用。"""

            self.closed_while_active = not self.release.is_set()
            await super().aclose()

    concrete = _BlockingGenerateProvider()
    runtime = build_model_provider(
        _plan(
            settings=_settings(timeout_seconds=0.01),
            registration=_registration(factory=lambda _profile: concrete),
        )
    )
    assert runtime is not None

    async def scenario() -> BaseException:
        """在 generate 进入后关闭并最终释放迟到调用。"""

        await runtime.astart()
        call = asyncio.create_task(runtime.generate(_request()))
        await asyncio.wait_for(concrete.entered.wait(), timeout=1.0)
        with pytest.raises(BaseExceptionGroup) as captured:
            await runtime.aclose()
        assert concrete.close_count == 0
        assert concrete.closed_while_active is False
        concrete.release.set()
        await asyncio.wait_for(call, timeout=1.0)
        await runtime.aclose()
        return captured.value

    error = asyncio.run(scenario())
    assert "MODEL_PROVIDER_ACTIVE_CALL_DRAIN_TIMEOUT" in repr(error)
    assert concrete.close_count == 1
    assert concrete.closed_while_active is False


@pytest.mark.parametrize(
    ("control_type", "mixed"),
    ((KeyboardInterrupt, False), (SystemExit, False), (asyncio.CancelledError, True)),
)
def test_deferred_close_control_waits_for_explicit_shutdown(
    control_type: type[BaseException], mixed: bool,
) -> None:
    """非协作调用收口后的关闭控制流必须缓存，不得从 detached task 异步逸出。

    参数:
        control_type（type[BaseException]）表示 provider 延迟关闭产生的键盘中断或进程退出类型。
    """

    control = control_type("deferred-close-control")
    events: list[DiagnosticEvent] = []

    class _DeferredControlCloseProvider(_SyntheticProvider):
        """生成阶段拒绝取消，被释放后在延迟关闭中产生控制流。"""

        def __init__(self) -> None:
            super().__init__()
            self.entered = asyncio.Event()
            self.release = asyncio.Event()
            self.close_entered = asyncio.Event()

        async def generate(
            self,
            request: ModelProviderRequest,
        ) -> ModelProviderResponse | ModelProviderFailure:
            """记录调用并持续拒绝取消，直到测试显式释放。"""

            self.requests.append(request)
            self.entered.set()
            while not self.release.is_set():
                try:
                    await self.release.wait()
                except asyncio.CancelledError:
                    continue
            return ModelProviderFailure(
                ModelProviderFailureReason.PROVIDER_EXCEPTION,
                request_hash=request.request_hash,
                provider_input_hash=request.provider_input_hash,
            )

        async def aclose(self) -> None:
            """标记延迟关闭已进入，再抛出本轮受保护控制流。"""

            self.close_count += 1
            self.close_entered.set()
            if mixed:
                raise BaseExceptionGroup(_SECRET_MARKER, [OSError(_SECRET_MARKER), control])
            raise control

    concrete = _DeferredControlCloseProvider()
    runtime = _build_model_provider(
        _plan(
            settings=_settings(timeout_seconds=0.01),
            registration=_registration(factory=lambda _profile: concrete),
        ),
        diagnostic_emitter=lambda event: events.append(event),
    )
    assert runtime is not None

    async def scenario() -> BaseException:
        """触发延迟清理，确认控制流只能由第二次显式关闭观察。"""

        await runtime.astart()
        call = asyncio.create_task(runtime.generate(_request()))
        await asyncio.wait_for(concrete.entered.wait(), timeout=1.0)
        with pytest.raises(BaseExceptionGroup) as initial_close:
            await runtime.aclose()
        assert "MODEL_PROVIDER_ACTIVE_CALL_DRAIN_TIMEOUT" in repr(initial_close.value)
        assert concrete.close_count == 0

        concrete.release.set()
        await asyncio.wait_for(call, timeout=1.0)
        await asyncio.wait_for(concrete.close_entered.wait(), timeout=1.0)
        for _ in range(2):
            with pytest.raises(control_type) as captured:
                await runtime.aclose()
            assert captured.value is control
        return captured.value

    observed = asyncio.run(scenario())
    assert observed is control
    assert concrete.close_count == 1
    lifecycle_failures = [event for event in events if event.event_name is DiagnosticEventName.INTERNAL_FAILURE]
    assert len(lifecycle_failures) == int(mixed)
    assert _SECRET_MARKER not in repr(events)


@pytest.mark.parametrize("close_mode", ("normal", "late"))
def test_close_control_group_preserves_control_leaf_and_discards_sensitive_members(close_mode: str) -> None:
    """正常与迟到关闭只传播控制流叶子，普通成员仅记录一次安全定位。"""

    control = KeyboardInterrupt("close-control")
    events: list[DiagnosticEvent] = []

    class _ControlCloseProvider(_SyntheticProvider):
        """关闭时抛出混合异常组。"""

        def __init__(self) -> None:
            super().__init__()
            self.release = asyncio.Event()

        async def aclose(self) -> None:
            """抛出控制流与敏感普通失败。"""

            self.close_count += 1
            while close_mode == "late" and not self.release.is_set():
                try:
                    await self.release.wait()
                except asyncio.CancelledError:
                    continue
            raise BaseExceptionGroup(
                _SECRET_MARKER,
                [RuntimeError(_SECRET_MARKER), control],
            )

    concrete = _ControlCloseProvider()
    runtime = _build_model_provider(
        _plan(
            settings=_settings(timeout_seconds=0.01),
            registration=_registration(factory=lambda _profile: concrete),
        ),
        diagnostic_emitter=lambda event: events.append(event),
    )
    assert runtime is not None

    async def scenario() -> BaseException:
        """启动后捕获关闭控制流。"""

        await runtime.astart()
        if close_mode == "late":
            with pytest.raises(BaseExceptionGroup) as initial:
                await runtime.aclose()
            assert "MODEL_PROVIDER_CLOSE_TIMEOUT" in repr(initial.value)
            concrete.release.set()
        with pytest.raises(KeyboardInterrupt) as captured:
            await runtime.aclose()
        if close_mode == "late":
            with pytest.raises(KeyboardInterrupt) as repeated:
                await runtime.aclose()
            assert repeated.value is control
        else:
            await runtime.aclose()
        return captured.value

    error = asyncio.run(scenario())
    assert error is control
    assert _SECRET_MARKER not in repr(error)
    assert concrete.close_count == len(events) == 1
    assert isinstance(events[0].exception, ExceptionDiagnostic)
    assert _SECRET_MARKER not in repr(events)
    assert "KeyboardInterrupt" not in events[0].exception.traceback
