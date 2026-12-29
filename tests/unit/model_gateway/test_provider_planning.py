"""模型 provider 注册、配置投影、profile 编译与材料准入计划的闭集和不可变性测试。"""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from dataclasses import (
    dataclass,
    replace,
)
from pathlib import Path
from typing import Any

import pytest

import model_gateway.providers.ollama as ollama_provider_module
from agent_contracts.runtime.credentials import SensitiveCredential
from agent_contracts.runtime.materials import MaterialIntegrationCheck
from agent_contracts.runtime.model import (
    ModelProviderFailure,
    ModelProviderPort,
    ModelProviderRequest,
    ModelProviderResponse,
)
from agent_contracts.runtime.model_configuration import OLLAMA_NATIVE_HTTP_PROVIDER_REF
from agent_contracts.runtime.native_model import MessageRole, ModelMessage, ModelRequest
from agent_contracts.runtime.options import ImplementationOptions
from agent_contracts.runtime.readiness import ExternalDependencyReadinessObligation
from app.infrastructure.model_registration import model_gateway_provider_settings_from_runtime
from app.schemas.material_readiness import MaterialDomain
from app.settings.config import load_runtime_settings
from model_gateway.providers.catalog import DEFAULT_MODEL_PROVIDER_REGISTRY
from model_gateway.providers.ollama import (
    OLLAMA_MODEL_PROVIDER_REGISTRATION,
    compile_ollama_model_provider_profile,
)
from model_gateway.providers.registry import (
    CompiledModelProviderProfile,
    ModelProviderConfigurationError,
    ModelProviderConfigurationReason,
    ModelProviderRegistration,
    ModelProviderRegistry,
    prepare_model_provider_plan,
)
from model_gateway.runtime import (
    ConfiguredChatModelGateway,
)
from model_gateway.settings import (
    ModelProviderRuntimeSettings,
    build_model_provider_settings,
)
from tests.settings_test_support import build_test_runtime_environment
from tests.unit.model_gateway.model_gateway_test_support import (
    _MODEL_CIDR,
    _MODEL_ENDPOINT_URL,
    _MODEL_HOST,
    _REQUEST_HASH,
    _TEST_PROVIDER_CREDENTIAL,
    _TEST_PROVIDER_REF,
    _build_test_provider,
    _compile_test_provider_profile,
    _FakeProvider,
    _material_gate,
    _no_provider_readiness,
    _provider_invocation,
    _provider_plan,
    _provider_registration,
    _provider_response,
    _settings,
    _StableRefs,
    _TestCompiledProfile,
)


def test_private_ollama_provider_registration_is_in_default_catalog() -> None:
    """私有 provider 模块拥有自身引用，并由基础设施 catalog 精确登记。"""

    registration = DEFAULT_MODEL_PROVIDER_REGISTRY.require_registration(OLLAMA_NATIVE_HTTP_PROVIDER_REF)

    assert registration is OLLAMA_MODEL_PROVIDER_REGISTRATION
    assert registration.provider_ref == OLLAMA_NATIVE_HTTP_PROVIDER_REF


_OLLAMA_ENDPOINT_URL = "http://model.invalid/api/chat"


def _ollama_settings() -> ModelProviderRuntimeSettings:
    """构造 Ollama 完整实现参数；中立共享 fixture 保持空 options。"""
    return build_model_provider_settings(
        provider_ref=OLLAMA_NATIVE_HTTP_PROVIDER_REF,
        timeout_seconds=1.0,
        temperature=0.1,
        provider_options={
            "endpoint_url": _OLLAMA_ENDPOINT_URL,
            "model_id": "model_unit",
            "allowed_hosts": _MODEL_HOST,
            "allowed_ip_cidrs": _MODEL_CIDR,
        },
    )


def test_long_generation_budget_is_frozen_in_compiled_model_identity() -> None:
    """显式长预算必须通过统一计划且改变配置身份，不由请求临时放大。"""
    short = _provider_plan(_ollama_settings(), registry=DEFAULT_MODEL_PROVIDER_REGISTRY)
    long = _provider_plan(replace(_ollama_settings(), timeout_seconds=180.0),
                          registry=DEFAULT_MODEL_PROVIDER_REGISTRY)
    assert short.compiled_contract is not None and long.compiled_contract is not None
    assert long.compiled_contract.timeout_seconds == 180.0
    assert short.compiled_contract.model_config_ref != long.compiled_contract.model_config_ref


def test_generation_budget_has_a_finite_upper_bound() -> None:
    """统一设置与编译接受 600 秒边界，拒绝无界或超界配置。"""
    plan = _provider_plan(replace(_ollama_settings(), timeout_seconds=600.0),
                          registry=DEFAULT_MODEL_PROVIDER_REGISTRY)
    assert plan.compiled_contract is not None and plan.compiled_contract.timeout_seconds == 600.0
    for timeout in (600.001, float("inf"), float("nan")):
        with pytest.raises(ValueError):
            replace(_ollama_settings(), timeout_seconds=timeout)


def test_ollama_registration_is_single_source_for_catalog_and_compiler(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """目录与 compiler 必须消费实现模块同一描述符，字段合同漂移时两条入口同时失败。

    参数:
        monkeypatch（pytest.MonkeyPatch）表示把实现模块描述符替换为增加必填 CIDR 的不可变副本。
    """

    assert (
        DEFAULT_MODEL_PROVIDER_REGISTRY.require_registration(OLLAMA_NATIVE_HTTP_PROVIDER_REF)
        is OLLAMA_MODEL_PROVIDER_REGISTRATION
    )
    drifted_registration = replace(
        OLLAMA_MODEL_PROVIDER_REGISTRATION,
        required_option_keys=(
            OLLAMA_MODEL_PROVIDER_REGISTRATION.required_option_keys | frozenset({"allowed_ip_cidrs"})
        ),
    )
    settings_without_cidr = replace(
        _ollama_settings(),
        provider_options=ImplementationOptions.parse(
            {
                "endpoint_url": "http://192.0.2.10/api/chat",
                "model_id": "model_unit",
                "allowed_hosts": "192.0.2.10",
            }
        ),
    )
    registry = ModelProviderRegistry((drifted_registration,))
    monkeypatch.setattr(
        ollama_provider_module,
        "OLLAMA_MODEL_PROVIDER_REGISTRATION",
        drifted_registration,
    )

    with pytest.raises(ModelProviderConfigurationError) as registry_error:
        prepare_model_provider_plan(
            settings_without_cidr,
            registry=registry,
        )
    with pytest.raises(ModelProviderConfigurationError) as compiler_error:
        compile_ollama_model_provider_profile(settings_without_cidr)

    for captured in (registry_error, compiler_error):
        assert captured.value.field_ref == "provider_options"
        assert captured.value.reason_code is ModelProviderConfigurationReason.OPTION_REQUIRED


def test_model_gateway_settings_are_derived_from_unique_environment_loader() -> None:
    """模型 Gateway 视图必须只从应用唯一环境入口投影。"""

    settings = model_gateway_provider_settings_from_runtime(
        load_runtime_settings(
            build_test_runtime_environment(LYRAFLOCK_AI_MODEL_GATEWAY_TIMEOUT_SECONDS="3"),
            application_root=Path(__file__).resolve().parents[3],
        )
    )

    assert settings.provider_enabled is False
    assert settings.provider_ref == ""
    assert settings.timeout_seconds == 3
    assert settings.provider_options == ImplementationOptions()


def test_model_profile_reference_changes_with_non_secret_runtime_configuration() -> None:
    """审计配置引用必须随 provider profile 变化，且不得包含 endpoint 或模型标识原文。"""

    first = _ollama_settings()
    second = replace(
        first,
        provider_options=ImplementationOptions.parse({**dict((first).provider_options), "model_id": "model_unit_next"}),
    )
    first_ref = compile_ollama_model_provider_profile(first).model_config_ref
    second_ref = compile_ollama_model_provider_profile(second).model_config_ref

    assert first_ref != second_ref
    assert first_ref.startswith("model_config_")
    assert first.provider_options["model_id"] not in first_ref
    assert _MODEL_HOST not in first_ref


@pytest.mark.parametrize(
    "replace_settings",
    (
        lambda settings: replace(
            settings,
            provider_options=ImplementationOptions.parse(
                {**dict((settings).provider_options), "endpoint_url": "https://model.invalid/api/chat"}
            ),
        ),
        lambda settings: replace(
            settings,
            provider_options=ImplementationOptions.parse(
                {**dict((settings).provider_options), "model_id": "model_unit_variant"}
            ),
        ),
        lambda settings: replace(
            settings,
            provider_options=ImplementationOptions.parse(
                {**dict((settings).provider_options), "allowed_hosts": ",".join((_MODEL_HOST, "secondary.invalid"))}
            ),
        ),
        lambda settings: replace(
            settings,
            provider_options=ImplementationOptions.parse(
                {**dict((settings).provider_options), "allowed_ip_cidrs": ",".join((_MODEL_CIDR, "198.51.100.0/24"))}
            ),
        ),
    ),
)
def test_ollama_each_accepted_input_changes_compiled_profile(
    replace_settings: Callable[[ModelProviderRuntimeSettings], ModelProviderRuntimeSettings],
) -> None:
    """内建 provider 每个声明 option 必须进入规范 profile，不能只声明后静默忽略。"""

    baseline = compile_ollama_model_provider_profile(_ollama_settings())
    varied = compile_ollama_model_provider_profile(replace_settings(_ollama_settings()))

    assert varied != baseline
    assert varied.model_config_ref != baseline.model_config_ref


def test_model_profile_reference_normalizes_allowlist_order() -> None:
    """语义相同但顺序不同的 host/CIDR 集合必须产生同一脱敏配置引用。"""

    first = build_model_provider_settings(
        provider_ref=OLLAMA_NATIVE_HTTP_PROVIDER_REF,
        timeout_seconds=1.0,
        temperature=0.1,
        provider_options={
            "endpoint_url": "http://a.invalid/api/chat",
            "model_id": "model_unit",
            "allowed_hosts": "a.invalid,b.invalid",
            "allowed_ip_cidrs": "192.0.2.0/24,198.51.100.0/24",
        },
    )
    second = build_model_provider_settings(
        provider_ref=OLLAMA_NATIVE_HTTP_PROVIDER_REF,
        timeout_seconds=1.0,
        temperature=0.1,
        provider_options={
            "endpoint_url": "http://a.invalid/api/chat",
            "model_id": "model_unit",
            "allowed_hosts": "b.invalid,a.invalid",
            "allowed_ip_cidrs": "198.51.100.0/24,192.0.2.0/24",
        },
    )

    assert (
        compile_ollama_model_provider_profile(first).model_config_ref
        == compile_ollama_model_provider_profile(second).model_config_ref
    )


def test_ollama_registration_rejects_undeclared_provider_options_before_compiler() -> None:
    """当前 Ollama 注册项未声明的实现参数，注册表必须在 compiler 前失败关闭。"""

    settings = build_model_provider_settings(
        provider_ref=OLLAMA_NATIVE_HTTP_PROVIDER_REF,
        timeout_seconds=1.0,
        temperature=0.1,
        provider_options={
            **dict(ImplementationOptions.parse("socket_mode=custom")),
            "endpoint_url": _OLLAMA_ENDPOINT_URL,
            "model_id": "model_unit",
            "allowed_hosts": _MODEL_HOST,
            "allowed_ip_cidrs": _MODEL_CIDR,
        },
    )

    with pytest.raises(ModelProviderConfigurationError) as captured:
        _provider_plan(settings, registry=DEFAULT_MODEL_PROVIDER_REGISTRY)
    assert captured.value.field_ref == "provider_options"
    assert captured.value.reason_code is ModelProviderConfigurationReason.OPTION_NOT_ACCEPTED
    assert "socket_mode" not in str(captured.value)
    assert "custom" not in str(captured.value)


@pytest.mark.parametrize(
    ("field_name", "value"),
    (("timeout_seconds", True), ("temperature", False), ("provider_options", []), ("provider_options", {}),
     pytest.param("timeout_seconds", 10**400, id="timeout-large-int"),
     pytest.param("temperature", 10**400, id="temperature-large-int")),
)
def test_model_profile_rejects_invalid_numbers_and_mutable_security_collections(
    field_name: str,
    value: object,
) -> None:
    """模型 profile 拒绝布尔数、超限整数和未经冻结的实现参数集合。

    参数:
        field_name（str）表示待篡改字段。
        value（object）表示不合法的字段值。
    """

    values: dict[str, Any] = {
        "provider_ref": "",
        "timeout_seconds": 1.0,
        "temperature": 0.1,
        "provider_options": ImplementationOptions(),
        field_name: value,
    }
    with pytest.raises(ValueError):
        ModelProviderRuntimeSettings(**values)


@pytest.mark.parametrize("option_key", ("endpoint_url", "model_id", "allowed_hosts", "allowed_ip_cidrs"))
def test_ollama_compiler_fails_closed_when_required_target_field_is_missing(option_key: str) -> None:
    """无条件或域名条件必需参数缺失时，Ollama compiler 必须结构化失败。

    参数:
        option_key（str）表示从完整不可变参数集合中删除的目标参数。
    """
    settings = _ollama_settings()
    options = dict(settings.provider_options)
    del options[option_key]
    with pytest.raises(ModelProviderConfigurationError) as captured:
        compile_ollama_model_provider_profile(replace(settings, provider_options=ImplementationOptions.parse(options)))
    assert captured.value.field_ref == "provider_options"
    assert captured.value.reason_code is ModelProviderConfigurationReason.OPTION_REQUIRED


def test_disabled_model_provider_profile_rejects_stale_target_and_duplicate_allowlist() -> None:
    """通用禁用 profile 不得残留目标，启用 profile 的安全集合不得包含重复项。"""

    with pytest.raises(ValueError, match="不得残留"):
        build_model_provider_settings(
            provider_ref="",
            timeout_seconds=1.0,
            temperature=0.1,
            provider_options={"endpoint_url": _MODEL_ENDPOINT_URL},
        )
    with pytest.raises(ModelProviderConfigurationError) as duplicate:
        compile_ollama_model_provider_profile(
            build_model_provider_settings(
                provider_ref=OLLAMA_NATIVE_HTTP_PROVIDER_REF,
                timeout_seconds=1.0,
                temperature=0.1,
                provider_options={
                    "endpoint_url": _MODEL_ENDPOINT_URL,
                    "model_id": "model_unit",
                    "allowed_hosts": f"{_MODEL_HOST},{_MODEL_HOST}",
                    "allowed_ip_cidrs": _MODEL_CIDR,
                },
            )
        )
    assert duplicate.value.field_ref == "provider_options"
    assert duplicate.value.reason_code is ModelProviderConfigurationReason.OPTION_INVALID


def test_prepared_provider_plan_rejects_disabled_and_registration_state_mismatch() -> None:
    """Prepared plan 不能被直接复制成 settings、注册项和 compiled profile 相互矛盾的状态。"""

    disabled = _provider_plan(_settings(enabled=False))
    enabled = _provider_plan(_settings())

    with pytest.raises(ValueError, match="对象身份凭据"):
        replace(
            disabled,
            registration=enabled.registration,
            compiled_profile=enabled.compiled_profile,
        )
    with pytest.raises(ValueError, match="对象身份凭据"):
        replace(enabled, settings=_settings(provider_ref="other_provider_v1"))


@pytest.mark.parametrize(
    ("field_name", "replace_settings"),
    (
        (
            "endpoint_url",
            lambda settings: replace(
                settings,
                provider_options=ImplementationOptions.parse(
                    {**dict((settings).provider_options), "endpoint_url": "https://replacement.invalid/api/chat"}
                ),
            ),
        ),
        (
            "model_id",
            lambda settings: replace(
                settings,
                provider_options=ImplementationOptions.parse(
                    {**dict((settings).provider_options), "model_id": "model_replacement"}
                ),
            ),
        ),
        (
            "provider_options",
            lambda settings: replace(
                settings,
                provider_options=ImplementationOptions.parse("region=unit"),
            ),
        ),
        (
            "credential",
            lambda settings: replace(
                settings,
                credential=SensitiveCredential(_TEST_PROVIDER_CREDENTIAL),
            ),
        ),
    ),
)
def test_prepared_provider_plan_binds_original_settings_object(
    field_name: str,
    replace_settings: Callable[[ModelProviderRuntimeSettings], ModelProviderRuntimeSettings],
) -> None:
    """等值注册身份不足以授权替换 endpoint、模型、扩展参数或凭证配置快照。

    参数:
        field_name（str）表示被替换的中立配置字段。
        replace_settings（Callable[[ModelProviderRuntimeSettings], ModelProviderRuntimeSettings]）表示构造
            仍满足 DTO 形状但不是准备入口原对象的替换配置。
    """

    plan = _provider_plan(_settings())
    forged_settings = replace_settings(plan.settings)
    assert (
        forged_settings.provider_options.get(field_name) != plan.settings.provider_options.get(field_name)
        if field_name in {"endpoint_url", "model_id"}
        else getattr(forged_settings, field_name) != getattr(plan.settings, field_name)
    )

    with pytest.raises(ValueError, match="对象身份凭据"):
        replace(plan, settings=forged_settings)


@pytest.mark.parametrize(
    ("field_name", "drift_value"),
    [
        ("timeout_seconds", 30.0),
        ("temperature", 2.0),
    ],
)
def test_provider_compiler_cannot_rewrite_common_governance_fields(
    field_name: str,
    drift_value: float,
) -> None:
    """实现 compiler 不能在合法范围内放大 deadline 或改写采样确定性。"""

    base_registration = _provider_registration("drifting_provider_v1", lambda _profile: _FakeProvider(None))

    def compile_drifting_profile(settings: ModelProviderRuntimeSettings) -> _TestCompiledProfile:
        """返回数值合法但与统一 Settings 不一致的缺陷 profile。"""

        profile = _compile_test_provider_profile(settings)
        if field_name == "timeout_seconds":
            return replace(profile, timeout_seconds=drift_value)
        return replace(profile, temperature=drift_value)

    registry = ModelProviderRegistry((replace(base_registration, profile_compiler=compile_drifting_profile),))

    with pytest.raises(ModelProviderConfigurationError) as captured:
        _provider_plan(
            replace(
                _settings(provider_ref="drifting_provider_v1"),
                timeout_seconds=0.25,
                temperature=0.0,
            ),
            registry=registry,
        )
    assert captured.value.field_ref == field_name
    assert captured.value.reason_code is ModelProviderConfigurationReason.COMPILER_CONTRACT_INVALID


def test_provider_compiler_must_return_deeply_immutable_profile() -> None:
    """Protocol 形状相同但可变或内嵌可变集合的 profile 必须在准备阶段失败关闭。"""

    @dataclass(slots=True)
    class _MutableProfile:
        """故意遗漏 frozen 的扩展 profile。"""

        provider_ref: str
        timeout_seconds: float
        temperature: float
        model_config_ref: str
        resource_ref: str = "model_resource_mutable"

    @dataclass(frozen=True, slots=True)
    class _ShallowFrozenProfile:
        """外壳冻结但仍持有 list 的扩展 profile。"""

        provider_ref: str
        timeout_seconds: float
        temperature: float
        model_config_ref: str
        mutable_values: list[str]
        resource_ref: str = "model_resource_shallow"

    base_registration = _provider_registration("mutable_profile_v1", lambda _profile: _FakeProvider(None))
    base_settings = _settings(provider_ref="mutable_profile_v1")
    profiles: tuple[CompiledModelProviderProfile, ...] = (
        _MutableProfile("mutable_profile_v1", 1.0, 0.1, "model_config_mutable"),
        _ShallowFrozenProfile(
            "mutable_profile_v1",
            1.0,
            0.1,
            "model_config_shallow",
            ["mutable"],
        ),
    )

    for profile in profiles:

        def compile_profile(
            _settings: ModelProviderRuntimeSettings,
            value: CompiledModelProviderProfile = profile,
        ) -> CompiledModelProviderProfile:
            """返回当前循环选中的缺陷 profile。"""

            return value

        registry = ModelProviderRegistry((replace(base_registration, profile_compiler=compile_profile),))
        with pytest.raises(ModelProviderConfigurationError) as captured:
            _provider_plan(base_settings, registry=registry)
        assert captured.value.field_ref == "provider_ref"
        assert captured.value.reason_code is ModelProviderConfigurationReason.COMPILER_CONTRACT_INVALID


def test_provider_compiler_unstructured_failure_is_sanitized_at_registry_boundary() -> None:
    """扩展 compiler 失败使用固定配置错误，公开文本不含实现信息，源异常作为 cause 保留。"""

    sensitive_marker = "compiler-secret-endpoint-unit"

    def reject_profile(_settings: ModelProviderRuntimeSettings) -> CompiledModelProviderProfile:
        """模拟携带敏感实现上下文的第三方 compiler 失败。"""

        raise RuntimeError(sensitive_marker)

    provider_ref = "rejecting_compiler_v1"
    registration = replace(
        _provider_registration(provider_ref, lambda _profile: _FakeProvider(None)),
        profile_compiler=reject_profile,
    )

    with pytest.raises(ModelProviderConfigurationError) as captured:
        _provider_plan(
            _settings(provider_ref=provider_ref),
            registry=ModelProviderRegistry((registration,)),
        )
    assert captured.value.field_ref == "provider_ref"
    assert captured.value.reason_code is ModelProviderConfigurationReason.COMPILER_REJECTED
    assert sensitive_marker not in str(captured.value)
    assert isinstance(captured.value.__cause__, RuntimeError)
    assert str(captured.value.__cause__) == sensitive_marker


def test_prepared_provider_plan_rejects_registration_object_substitution() -> None:
    """复用合法引用或能力也不得替换来源注册表中的完整 registration 对象。"""

    registry = ModelProviderRegistry((_provider_registration("custom_http_v1", lambda _profile: _FakeProvider(None)),))
    plan = _provider_plan(_settings(provider_ref="custom_http_v1"), registry=registry)
    assert plan.registration is not None
    forged_registration = replace(
        plan.registration,
        factory=lambda _profile: _FakeProvider(None),
    )

    with pytest.raises(ValueError, match="对象身份凭据"):
        replace(plan, registration=forged_registration)


def test_native_provider_preserves_history_and_sdk_profile() -> None:
    """原生提供方保留完整消息历史并接收专属 SDK 配置。"""

    settings = build_model_provider_settings(
        provider_ref="native_chat_sdk_v1",
        timeout_seconds=1.0,
        temperature=0.1,
        provider_options={**dict(ImplementationOptions.parse("region=cn-test-1"))},
    )
    response = replace(
        _provider_response("原生 chat provider 已完成。"),
        adapter_ref="native_chat_sdk_v1",
    )
    concrete = _FakeProvider(response)

    def factory(profile: CompiledModelProviderProfile) -> ModelProviderPort:
        """验证 provider 专属 region 已由 compiler 写入专属 profile。"""

        if not isinstance(profile, _TestCompiledProfile) or profile.region != "cn-test-1":
            raise AssertionError("provider 专属 region 未进入 compiled profile")
        return concrete

    registry = ModelProviderRegistry(
        (
            ModelProviderRegistration(
                provider_ref="native_chat_sdk_v1",
                factory=factory,
                profile_compiler=_compile_test_provider_profile,
                readiness_probe_factory=_no_provider_readiness,
                readiness_obligation=ExternalDependencyReadinessObligation.NONE,
                option_keys=frozenset({"region"}),
            ),
        )
    )
    provider = _build_test_provider(settings, registry=registry)
    messages = (
        ModelMessage(role=MessageRole.SYSTEM, content_text="测试角色边界"),
        ModelMessage(role=MessageRole.USER, content_text="历史问题"),
        ModelMessage(role=MessageRole.ASSISTANT, content_text="历史回答"),
        ModelMessage(role=MessageRole.USER, content_text="当前问题"),
    )
    invocation = _provider_invocation()
    native_request = ModelRequest(trace_id=invocation.trace_id, messages=messages)
    request = ModelProviderRequest(
        invocation=invocation, request_hash=_REQUEST_HASH,
        model_config_ref="model_config_test_provider",
        temperature=0.1, native_request=native_request,
    )

    async def execute_provider() -> ModelProviderResponse | ModelProviderFailure:
        """在同一生命周期内执行完整原生请求并释放 provider。"""
        await provider.astart()
        try:
            return await provider.generate(request)
        finally:
            await provider.aclose()

    result = asyncio.run(execute_provider())
    assert isinstance(result, ModelProviderResponse)
    assert result.output_text == "原生 chat provider 已完成。"
    assert concrete.start_count == concrete.close_count == 1
    provider_request = concrete.requests[0]
    assert provider_request.native_request is native_request
    assert tuple(message.role for message in provider_request.native_request.messages) == (
        MessageRole.SYSTEM,
        MessageRole.USER,
        MessageRole.ASSISTANT,
        MessageRole.USER,
    )
    assert tuple(message.content_text for message in provider_request.native_request.messages[1:]) == (
        "历史问题",
        "历史回答",
        "当前问题",
    )


def test_provider_registry_rejects_undeclared_options_before_profile_compiler() -> None:
    """未知 provider 参数必须在 compiler 和资源 factory 前失败关闭。"""

    compiler_calls = 0

    def compile_profile(profile_settings: ModelProviderRuntimeSettings) -> _TestCompiledProfile:
        """记录不应发生的 profile 编译。"""

        nonlocal compiler_calls
        compiler_calls += 1
        return _compile_test_provider_profile(profile_settings)

    registry = ModelProviderRegistry(
        (
            ModelProviderRegistration(
                provider_ref="native_chat_sdk_v1",
                factory=lambda _profile: _FakeProvider(None),
                profile_compiler=compile_profile,
                readiness_probe_factory=_no_provider_readiness,
                readiness_obligation=ExternalDependencyReadinessObligation.NONE,
                option_keys=frozenset({"region"}),
            ),
        )
    )
    settings = build_model_provider_settings(
        provider_ref="native_chat_sdk_v1",
        timeout_seconds=1.0,
        temperature=0.1,
        provider_options={**dict(ImplementationOptions.parse("unknown_project=project_unit"))},
    )

    with pytest.raises(ModelProviderConfigurationError) as captured:
        _provider_plan(settings, registry=registry)
    assert captured.value.field_ref == "provider_options"
    assert captured.value.reason_code is ModelProviderConfigurationReason.OPTION_NOT_ACCEPTED
    assert "unknown_project" not in str(captured.value)
    assert compiler_calls == 0


def test_non_http_provider_rejects_unaccepted_http_fields_before_profile_compiler() -> None:
    """SDK provider 未声明 endpoint 等 HTTP 字段时必须在 compiler 前拒绝对应配置。"""

    compiler_calls = 0

    def compile_profile(profile_settings: ModelProviderRuntimeSettings) -> _TestCompiledProfile:
        """记录不应发生的 profile 编译。"""

        nonlocal compiler_calls
        compiler_calls += 1
        return _compile_test_provider_profile(profile_settings)

    registry = ModelProviderRegistry(
        (
            ModelProviderRegistration(
                provider_ref="native_chat_sdk_v1",
                factory=lambda _profile: _FakeProvider(None),
                profile_compiler=compile_profile,
                readiness_probe_factory=_no_provider_readiness,
                readiness_obligation=ExternalDependencyReadinessObligation.NONE,
            ),
        )
    )
    settings = build_model_provider_settings(
        provider_ref="native_chat_sdk_v1",
        timeout_seconds=1.0,
        temperature=0.1,
        provider_options={"endpoint_url": "unexpected-http-target"},
    )

    with pytest.raises(ModelProviderConfigurationError) as captured:
        _provider_plan(settings, registry=registry)
    assert captured.value.field_ref == "provider_options"
    assert captured.value.reason_code is ModelProviderConfigurationReason.OPTION_NOT_ACCEPTED
    assert "unexpected-http-target" not in str(captured.value)
    assert compiler_calls == 0


def test_ollama_registration_rejects_unrelated_provider_credential() -> None:
    """Ollama 仅是一种无认证实现，错误凭证不得被通用层静默丢弃。"""

    configured = replace(_ollama_settings(), credential=SensitiveCredential("not-for-ollama"))

    with pytest.raises(ValueError, match="不接受私密凭证"):
        _build_test_provider(configured, registry=DEFAULT_MODEL_PROVIDER_REGISTRY)


def test_configured_gateway_cannot_bypass_material_blocked_factory() -> None:
    """公开 Configured Gateway 构造器也必须服从材料装配裁决。"""

    with pytest.raises(ValueError, match="不得绕过材料阻断"):
        ConfiguredChatModelGateway(
            _provider_plan(_settings()),
            _StableRefs().new_ref,
            _material_gate(allowed=False),
        )


def test_configured_gateway_rechecks_material_before_starting_provider_factory() -> None:
    """启动时材料状态若与构造期不一致，必须在 provider factory 之前失败关闭。"""

    class _MutableMaterialGate:
        """只用于注入构造与启动间材料变化的测试端口。"""

        def __init__(self) -> None:
            self.allowed = True

        def check(self, *required_domains: MaterialDomain) -> MaterialIntegrationCheck:
            """按当前测试状态返回真实材料门禁的脱敏结果。"""

            return _material_gate(allowed=self.allowed).check(*required_domains)

    provider = _FakeProvider(_provider_response("不应调用"))
    registry = ModelProviderRegistry((_provider_registration(_TEST_PROVIDER_REF, lambda _profile: provider),))
    gate = _MutableMaterialGate()
    gateway = ConfiguredChatModelGateway(
        _provider_plan(_settings(provider_ref=_TEST_PROVIDER_REF), registry=registry),
        _StableRefs().new_ref,
        gate,
    )
    gate.allowed = False

    with pytest.raises(RuntimeError, match="启动前材料门禁未准入"):
        asyncio.run(gateway.astart())
    asyncio.run(gateway.aclose())

    assert provider.start_count == 0
    assert provider.requests == []


@pytest.mark.parametrize("path", ["/v1/chat", "/api/generate"])
def test_ollama_provider_rejects_wrong_registration_and_obsolete_path(path: str) -> None:
    """Ollama 只接受当前 provider 引用及 /api/chat 端点。"""

    wrong_path = build_model_provider_settings(
        provider_ref=OLLAMA_NATIVE_HTTP_PROVIDER_REF,
        timeout_seconds=1.0,
        temperature=0.1,
        provider_options={
            "endpoint_url": "http://model.invalid" + path,
            "model_id": "model_unit",
            "allowed_hosts": _MODEL_HOST,
            "allowed_ip_cidrs": _MODEL_CIDR,
        },
    )
    with pytest.raises(ModelProviderConfigurationError) as wrong_path_error:
        compile_ollama_model_provider_profile(wrong_path)
    assert wrong_path_error.value.field_ref == "provider_options"
    assert wrong_path_error.value.reason_code is ModelProviderConfigurationReason.OPTION_INVALID
    assert "/api/chat" not in str(wrong_path_error.value)
    wrong_registration = build_model_provider_settings(
        provider_ref="ollama_native_http_v1",
        timeout_seconds=1.0,
        temperature=0.1,
        provider_options={
            "endpoint_url": _MODEL_ENDPOINT_URL,
            "model_id": "model_unit",
            "allowed_hosts": _MODEL_HOST,
            "allowed_ip_cidrs": _MODEL_CIDR,
        },
    )
    with pytest.raises(ModelProviderConfigurationError) as wrong_registration_error:
        compile_ollama_model_provider_profile(wrong_registration)
    assert wrong_registration_error.value.field_ref == "provider_ref"
    assert wrong_registration_error.value.reason_code is ModelProviderConfigurationReason.PROVIDER_SELECTION_MISMATCH
