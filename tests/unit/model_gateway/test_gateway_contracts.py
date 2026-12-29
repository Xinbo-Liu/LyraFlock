"""模型 Gateway 与 provider 注册表的能力、材料、调用形状、错误脱敏和公开输出合同测试。"""

from __future__ import annotations

import asyncio
from dataclasses import replace
from typing import Any

import pytest

from agent_contracts.foundation.upstream import SafeUpstreamErrorReason
from agent_contracts.runtime.credentials import SensitiveCredential
from agent_contracts.runtime.model import (
    ModelFinishReason,
    ModelProviderFailure,
    ModelProviderFailureReason,
    ModelProviderPort,
    ModelProviderResponse,
)
from agent_contracts.runtime.native_model import (
    MessageRole,
    ModelMessage,
    ModelRequest,
    ModelTurn,
    ToolCall,
    ToolDefinition,
)
from agent_contracts.runtime.readiness import ExternalDependencyReadinessObligation
from agent_runtime.errors import ModelUnavailable
from model_gateway.providers.registry import (
    CompiledModelProviderProfile,
    ModelProviderConfigurationError,
    ModelProviderConfigurationReason,
    ModelProviderReadinessContribution,
    ModelProviderRegistry,
    PreparedModelProviderPlan,
    ProviderCredentialMode,
)
from model_gateway.runtime import (
    ConfiguredChatModelGateway,
)
from safe_upstream import SensitiveRequestHeaders
from tests.unit.model_gateway.model_gateway_test_support import (
    _TEST_BEARER_SCHEME,
    _TEST_PROVIDER_CREDENTIAL,
    _TEST_PROVIDER_REF,
    _build_test_provider,
    _FakeProvider,
    _material_gate,
    _provider_plan,
    _provider_readiness_contribution,
    _provider_registration,
    _provider_request,
    _provider_response,
    _settings,
    _StableRefs,
    _TestCompiledProfile,
)


def test_provider_registry_rejects_duplicate_and_unknown_provider_refs() -> None:
    """注册表必须拒绝重复覆盖与未知 provider，禁止猜测或静默回退。"""

    def factory(_profile: CompiledModelProviderProfile) -> ModelProviderPort:
        """返回不访问网络的 provider 替身。"""

        return _FakeProvider(None)

    registration = _provider_registration("custom_http_v1", factory)
    with pytest.raises(ValueError, match="重复"):
        ModelProviderRegistry((registration, registration))

    registry = ModelProviderRegistry((registration,))
    assert registry.require_registration("custom_http_v1") is registration
    with pytest.raises(ValueError, match="未登记") as unknown_error:
        registry.require_registration("unknown_http_v1")
    assert "unknown_http_v1" not in str(unknown_error.value)
    with pytest.raises(ValueError, match="_v<正整数>"):
        ModelProviderRegistry((_provider_registration("custom_http", factory),))
    with pytest.raises(ValueError, match="注册项类型非法"):
        ModelProviderRegistry((object(),))
    invalid_factory_registration = replace(registration)
    object.__setattr__(invalid_factory_registration, "factory", object())
    with pytest.raises(ValueError, match="工厂不可调用"):
        ModelProviderRegistry((invalid_factory_registration,))
    missing_compiler_registration = replace(registration)
    object.__setattr__(missing_compiler_registration, "profile_compiler", None)
    with pytest.raises(ValueError, match="缺少纯 profile compiler"):
        ModelProviderRegistry((missing_compiler_registration,))


def test_provider_readiness_unstructured_failure_is_sanitized_at_registry_boundary() -> None:
    """readiness 工厂失败公开固定原因，源异常保留为内部 cause。"""

    sensitive_marker = "readiness-secret-target-unit"

    def reject_readiness(
        _profile: CompiledModelProviderProfile,
    ) -> tuple[ModelProviderReadinessContribution, ...]:
        """模拟携带目标细节的 readiness 工厂失败。"""

        raise RuntimeError(sensitive_marker)

    provider_ref = "rejecting_readiness_v1"
    registration = replace(
        _provider_registration(provider_ref, lambda _profile: _FakeProvider(None)),
        readiness_probe_factory=reject_readiness,
    )

    with pytest.raises(ModelProviderConfigurationError) as captured:
        _provider_plan(
            _settings(provider_ref=provider_ref),
            registry=ModelProviderRegistry((registration,)),
        )
    assert captured.value.field_ref == "provider_ref"
    assert captured.value.reason_code is ModelProviderConfigurationReason.READINESS_REJECTED
    assert sensitive_marker not in str(captured.value)
    assert isinstance(captured.value.__cause__, RuntimeError)
    assert str(captured.value.__cause__) == sensitive_marker


def test_provider_readiness_must_return_immutable_named_contributions() -> None:
    """readiness 工厂不得以可变集合绕过具名中立不可变合同。"""

    def invalid_readiness(_profile: CompiledModelProviderProfile) -> Any:
        """返回违反 tuple 合同的可变集合。"""

        return []

    provider_ref = "invalid_readiness_contract_v1"
    registration = replace(
        _provider_registration(provider_ref, lambda _profile: _FakeProvider(None)),
        readiness_probe_factory=invalid_readiness,
    )

    with pytest.raises(ModelProviderConfigurationError) as captured:
        _provider_plan(
            _settings(provider_ref=provider_ref),
            registry=ModelProviderRegistry((registration,)),
        )
    assert captured.value.field_ref == "provider_ref"
    assert captured.value.reason_code is ModelProviderConfigurationReason.READINESS_CONTRACT_INVALID


def test_provider_readiness_rejects_duplicate_local_check_refs() -> None:
    """不同网络目标不得复用同一 provider 局部引用，使公开身份产生歧义。"""

    provider_ref = "duplicate_readiness_ref_v1"
    first = _provider_readiness_contribution("primary", host="192.0.2.10", port=4317)
    second = _provider_readiness_contribution("primary", host="192.0.2.11", port=4318)
    registration = replace(
        _provider_registration(provider_ref, lambda _profile: _FakeProvider(None)),
        readiness_probe_factory=lambda _profile: (first, second),
        readiness_obligation=ExternalDependencyReadinessObligation.NETWORK,
    )

    with pytest.raises(ModelProviderConfigurationError) as captured:
        _provider_plan(
            _settings(provider_ref=provider_ref),
            registry=ModelProviderRegistry((registration,)),
        )

    assert captured.value.field_ref == "provider_ref"
    assert captured.value.reason_code is ModelProviderConfigurationReason.READINESS_CONTRACT_INVALID


@pytest.mark.parametrize(
    "unsafe_check_ref",
    (
        "http://runtime.invalid/readiness",
        "authorization=Bearer synthetic-test-credential-readiness-invalid",
        "model upstream",
        "x" * 33,
    ),
)
def test_provider_readiness_contribution_rejects_unsafe_local_check_ref(
    unsafe_check_ref: str,
) -> None:
    """局部引用不得携带地址、凭据、空白或挤占公开命名空间长度。

    参数:
        unsafe_check_ref（str）表示故意违反安全文本或局部长度边界的检查引用。
    """

    with pytest.raises(ValueError):
        _provider_readiness_contribution(
            unsafe_check_ref,
            host="192.0.2.10",
            port=4317,
        )


def test_provider_readiness_target_reordering_preserves_named_identity_and_canonical_order() -> None:
    """工厂调整目标顺序时，Prepared plan 的引用、目标绑定和规范顺序必须保持不变。"""

    provider_ref = "reordered_readiness_v1"
    primary = _provider_readiness_contribution("primary", host="192.0.2.10", port=4317)
    secondary = _provider_readiness_contribution("secondary", host="192.0.2.11", port=4318)

    def build_plan(
        contributions: tuple[ModelProviderReadinessContribution, ...],
    ) -> PreparedModelProviderPlan:
        """从给定贡献顺序准备一个不创建 provider 资源的测试计划。

        参数:
            contributions（tuple[ModelProviderReadinessContribution, ...]）表示工厂本次返回的具名目标顺序。

        返回:
            PreparedModelProviderPlan: 已按局部引用规范排序且保留引用与目标绑定的纯计划。
        """

        registration = replace(
            _provider_registration(provider_ref, lambda _profile: _FakeProvider(None)),
            readiness_probe_factory=lambda _profile: contributions,
            readiness_obligation=ExternalDependencyReadinessObligation.NETWORK,
        )
        return _provider_plan(
            _settings(provider_ref=provider_ref),
            registry=ModelProviderRegistry((registration,)),
        )

    first_plan = build_plan((secondary, primary))
    reordered_plan = build_plan((primary, secondary))

    assert first_plan.readiness_contributions == (primary, secondary)
    assert reordered_plan.readiness_contributions == first_plan.readiness_contributions
    assert {contribution.check_ref: contribution.target for contribution in reordered_plan.readiness_contributions} == {
        "primary": primary.target,
        "secondary": secondary.target,
    }
    with pytest.raises(ValueError, match="对象身份凭据"):
        replace(
            first_plan,
            readiness_contributions=tuple(reversed(first_plan.readiness_contributions)),
        )


def test_registered_provider_requires_explicit_start_before_generate() -> None:
    """未执行 lifespan 启动时 provider 调用必须失败，且具体 factory 保持零调用。"""

    factory_calls = 0

    def factory(_profile: CompiledModelProviderProfile) -> ModelProviderPort:
        """记录不应由首个业务请求触发的具体 provider 创建。"""

        nonlocal factory_calls
        factory_calls += 1
        return _FakeProvider(None)

    registry = ModelProviderRegistry((_provider_registration("explicit_start_sdk_v1", factory),))
    provider = _build_test_provider(_settings(provider_ref="explicit_start_sdk_v1"), registry=registry)
    assert provider is not None

    async def scenario() -> None:
        """验证未启动调用失败并关闭未启动包装器。"""

        with pytest.raises(RuntimeError, match="未启动"):
            await provider.generate(_provider_request())
        await provider.aclose()

    asyncio.run(scenario())
    assert factory_calls == 0


@pytest.mark.parametrize(
    "control_type",
    (asyncio.CancelledError, KeyboardInterrupt, SystemExit),
)
def test_provider_factory_preserves_control_flow_exceptions(
    control_type: type[BaseException],
) -> None:
    """factory 的取消、键盘中断和进程退出不得被误报为普通实现失败。

    参数:
        control_type（type[BaseException]）表示本轮必须原语义传播的控制流异常类型。
    """

    control = control_type("control-flow-unit")
    provider_ref = "factory_control_flow_v1"

    def factory(_profile: CompiledModelProviderProfile) -> ModelProviderPort:
        """抛出调用方指定的控制流异常实例。"""

        raise control

    registry = ModelProviderRegistry((_provider_registration(provider_ref, factory),))
    provider = _build_test_provider(_settings(provider_ref=provider_ref), registry=registry)
    assert provider is not None

    async def scenario() -> None:
        """在事件循环内部捕获控制流，避免测试运行器改写传播路径。"""

        with pytest.raises(control_type) as captured:
            await provider.astart()
        assert captured.value is control
        await provider.aclose()

    asyncio.run(scenario())


def test_provider_factory_strips_sensitive_members_from_mixed_control_flow_group() -> None:
    """混合异常组只传播控制流叶子，普通敏感成员和第三方组消息必须被丢弃。"""

    sensitive_marker = "factory-group-secret-runtime-marker"
    control = KeyboardInterrupt("operator-interrupt-unit")
    provider_ref = "factory_control_group_v1"

    def factory(_profile: CompiledModelProviderProfile) -> ModelProviderPort:
        """抛出同时包含敏感普通失败和键盘中断的第三方异常组。"""

        raise BaseExceptionGroup(
            sensitive_marker,
            [RuntimeError(sensitive_marker), control],
        )

    registry = ModelProviderRegistry((_provider_registration(provider_ref, factory),))
    provider = _build_test_provider(_settings(provider_ref=provider_ref), registry=registry)
    assert provider is not None

    async def scenario() -> BaseException:
        """捕获提取后的控制流叶子并关闭失败实例。"""

        with pytest.raises(KeyboardInterrupt) as captured:
            await provider.astart()
        await provider.aclose()
        return captured.value

    error = asyncio.run(scenario())
    assert error is control
    assert sensitive_marker not in str(error)
    assert sensitive_marker not in repr(error)
    assert error.__cause__ is None
    assert error.__context__ is None


def test_authenticated_provider_uses_generic_credential_contract_without_registry_branching() -> None:
    """新认证 provider 应只扩展注册项和 adapter 映射，不修改通用 Settings 或安全客户端。"""

    mapped_headers: list[SensitiveRequestHeaders] = []

    def authenticated_factory(profile: CompiledModelProviderProfile) -> ModelProviderPort:
        """模拟具体 provider 把中立凭证映射为自己的 Bearer 协议头。"""

        assert isinstance(profile, _TestCompiledProfile)
        assert profile.credential is not None
        mapped_headers.append(
            SensitiveRequestHeaders({"Authorization": f"{_TEST_BEARER_SCHEME} {profile.credential.reveal()}"})
        )
        return _FakeProvider(None)

    registry = ModelProviderRegistry(
        (
            _provider_registration(
                "authenticated_http_v1",
                authenticated_factory,
                credential_mode=ProviderCredentialMode.REQUIRED,
            ),
        )
    )
    base = _settings(provider_ref="authenticated_http_v1")
    with pytest.raises(ValueError, match="必须配置私密凭证"):
        _build_test_provider(base, registry=registry)

    configured = replace(base, credential=SensitiveCredential(_TEST_PROVIDER_CREDENTIAL))
    provider = _build_test_provider(configured, registry=registry)
    assert provider is not None
    asyncio.run(provider.astart())

    assert provider is not None
    assert mapped_headers[0].items() == (("Authorization", f"{_TEST_BEARER_SCHEME} {_TEST_PROVIDER_CREDENTIAL}"),)
    assert _TEST_PROVIDER_CREDENTIAL not in repr(configured)
    assert _TEST_PROVIDER_CREDENTIAL not in repr(mapped_headers[0])


def test_registered_provider_rejects_forged_adapter_ref() -> None:
    """provider 返回的 adapter_ref 必须等于实际注册选择，禁止伪造审计归因。"""

    def factory(_profile: CompiledModelProviderProfile) -> ModelProviderPort:
        """返回故意伪报其他 adapter 引用的 provider。"""

        return _FakeProvider(_provider_response("已生成受控回答。"))

    registry = ModelProviderRegistry((_provider_registration("custom_http_v1", factory),))
    provider = _build_test_provider(_settings(provider_ref="custom_http_v1"), registry=registry)

    assert provider is not None

    async def execute_provider() -> ModelProviderResponse | ModelProviderFailure:
        """在正式启动后触发伪造引用、返回安全失败并始终关闭 provider。"""

        await provider.astart()
        try:
            return await provider.generate(_provider_request())
        finally:
            await provider.aclose()

    result = asyncio.run(execute_provider())
    assert isinstance(result, ModelProviderFailure)
    assert result.reason is ModelProviderFailureReason.RESPONSE_CONTRACT_INVALID


@pytest.mark.parametrize(
    ("reason", "attempt_count"),
    (
        (ModelProviderFailureReason.MATERIAL_BLOCKED, 0),
        (ModelProviderFailureReason.CALL_ISOLATED, 0),
        (ModelProviderFailureReason.CALL_SETUP_FAILED, 0),
        (ModelProviderFailureReason.PROVIDER_EXCEPTION, 1),
    ),
)
def test_provider_failure_attempt_count_matches_concrete_execution(
    reason: ModelProviderFailureReason,
    attempt_count: int,
) -> None:
    """失败 DTO 只能把具体 provider 协程实际开始执行计为一次尝试。"""

    provider_request = _provider_request()
    provider_input_hash = (
        None if reason is ModelProviderFailureReason.MATERIAL_BLOCKED else provider_request.provider_input_hash
    )
    assert (
        ModelProviderFailure(
            reason,
            request_hash=provider_request.request_hash,
            provider_input_hash=provider_input_hash,
            attempt_count=attempt_count,
        ).attempt_count
        == attempt_count
    )
    with pytest.raises(ValueError, match="是否实际开始执行"):
        ModelProviderFailure(
            reason,
            request_hash=provider_request.request_hash,
            provider_input_hash=provider_input_hash,
            attempt_count=1 - attempt_count,
        )
    if attempt_count == 0:
        with pytest.raises(ValueError, match="不得声明上游原因"):
            ModelProviderFailure(
                reason,
                request_hash=provider_request.request_hash,
                provider_input_hash=provider_input_hash,
                upstream_reason=SafeUpstreamErrorReason.NETWORK_ERROR,
                attempt_count=0,
            )


def test_native_gateway_awaits_provider_and_rejects_missing_turn_without_fixed_answer() -> None:
    """原生工具轮次由真实提供方返回；缺失轮次失败关闭且不合成业务答案。"""
    request = ModelRequest(
        trace_id="trace_native_gateway_test",
        messages=(ModelMessage(role=MessageRole.USER, content_text="执行当前任务"),),
        tools=(ToolDefinition(tool_ref="task.prepare_answer", description="声明回答依据。",
                              parameters_json='{"type":"object"}'),),
    )
    turn = ModelTurn(message=ModelMessage(role=MessageRole.ASSISTANT, tool_calls=(ToolCall(
        call_ref="call_finish_test", tool_ref="task.prepare_answer",
        arguments_json='{"citation_ids":[],"direct_quotes":[],"calculations":[],"limitations":[]}'),)))
    bound_request = _provider_request()
    provider = _FakeProvider(ModelProviderResponse(output_text=turn.message.content_text,
        request_hash=bound_request.request_hash, provider_input_hash=bound_request.provider_input_hash,
        finish_reason=ModelFinishReason.STOP,
        adapter_ref=_TEST_PROVIDER_REF, native_turn=turn))
    registration = _provider_registration(_TEST_PROVIDER_REF, lambda _profile: provider)
    registry = ModelProviderRegistry((registration,))
    gateway = ConfiguredChatModelGateway(
        _provider_plan(_settings(provider_ref=_TEST_PROVIDER_REF), registry=registry),
        _StableRefs().new_ref, _material_gate(allowed=True),
    )

    async def scenario() -> None:
        """同一生命周期传递完整原生轮次，缺失结果只报告模型不可用。"""
        await gateway.astart()
        try:
            assert await gateway.generate_turn(request) is turn
            object.__setattr__(provider, "response", None)
            with pytest.raises(ModelUnavailable, match="^model_response_unavailable$"):
                await gateway.generate_turn(request)
        finally:
            await gateway.aclose()

    asyncio.run(scenario())
    assert provider.start_count == provider.close_count == 1
    assert len(provider.requests) == 2
    assert all(item.native_request == request for item in provider.requests)
