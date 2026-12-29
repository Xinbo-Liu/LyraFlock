"""模型 provider 的纯 profile 编译、readiness 贡献与 Prepared plan 构造。

准备阶段只处理不可变配置和注册描述符，不调用运行工厂、不创建客户端或访问网络。
"""

from __future__ import annotations

from contextlib import suppress
from dataclasses import dataclass

from agent_contracts.foundation.exceptions import BoundaryFailureCapture
from agent_contracts.runtime.frozen import require_deeply_immutable_dataclass
from agent_contracts.runtime.model import validate_model_registry_ref_text
from agent_contracts.runtime.readiness import (
    ExternalDependencyReadinessObligation,
)
from model_gateway.providers.contracts import (
    CompiledModelProviderProfile,
    ModelProviderCompiledContract,
    ModelProviderConfigurationError,
    ModelProviderConfigurationReason,
    ModelProviderReadinessContribution,
    ModelProviderRegistration,
    ProviderCredentialMode,
)
from model_gateway.providers.registry_core import ModelProviderRegistry
from model_gateway.settings import ModelProviderRuntimeSettings

__all__ = (
    "PreparedModelProviderPlan",
    "_PreparedModelProviderProvenance",
    "_compile_model_provider_profile",
    "_compile_model_readiness_contributions",
    "_validate_model_readiness_contributions",
    "_validated_model_provider_profile",
    "prepare_model_provider_plan",
)


class _ModelProviderProfileContractViolation(ValueError):
    """标记 compiled profile 违约对应的中立配置字段。"""

    def __init__(self, field_ref: str) -> None:
        """保存可公开的合同字段定位并初始化异常。

        参数:
            field_ref（str）表示 compiler 返回值中未满足通用合同的字段引用。
        """

        self.field_ref = field_ref
        super().__init__(field_ref)


def _normalized_model_provider_configuration_failure(
    error: BaseException,
    *,
    field_ref: str,
    reason_code: ModelProviderConfigurationReason,
    preserve_structured_error: bool,
) -> ModelProviderConfigurationError:
    """把扩展失败归一为不含实现文本的 provider 配置异常。

    参数:
        error（BaseException）表示扩展 compiler 或注册回调抛出的未信任异常。
        field_ref（str）表示无法安全保留原错误时采用的稳定配置字段定位。
        reason_code（ModelProviderConfigurationReason）表示无法保留原错误时采用的固定失败分类。
        preserve_structured_error（bool）表示是否允许复制结构严格匹配的配置异常字段。

    返回:
        ModelProviderConfigurationError: 仅含受控字段定位与原因码的边界异常。
    """

    if preserve_structured_error and type(error) is ModelProviderConfigurationError:
        try:
            return ModelProviderConfigurationError(error.field_ref, error.reason_code)
        except (TypeError, ValueError):
            pass
    return ModelProviderConfigurationError(field_ref, reason_code)


def _model_provider_configuration_failure_capture(
    *,
    field_ref: str,
    reason_code: ModelProviderConfigurationReason,
    preserve_structured_error: bool = False,
) -> BoundaryFailureCapture[ModelProviderConfigurationError]:
    """创建保留控制流且只产出固定 provider 配置错误的扩展边界。

    参数:
        field_ref（str）表示扩展失败所归属的稳定配置字段定位。
        reason_code（ModelProviderConfigurationReason）表示扩展失败对外呈现的固定分类。
        preserve_structured_error（bool）表示是否允许复制结构严格匹配的配置异常字段。

    返回:
        BoundaryFailureCapture[ModelProviderConfigurationError]: 可包围扩展调用并保存源异常的上下文管理器。
    """

    return BoundaryFailureCapture(
        lambda error: _normalized_model_provider_configuration_failure(
            error,
            field_ref=field_ref,
            reason_code=reason_code,
            preserve_structured_error=preserve_structured_error,
        )
    )


def _normalized_model_provider_profile_contract_failure(
    error: BaseException,
) -> ModelProviderConfigurationError:
    """保留已验证的合同字段定位，并丢弃其余 compiler 失败细节。

    参数:
        error（BaseException）表示 profile compiler 合同校验阶段捕获的未信任异常。

    返回:
        ModelProviderConfigurationError: 固定为 compiler 合同非法原因、且字段定位受控的配置异常。
    """

    field_ref = error.field_ref if type(error) is _ModelProviderProfileContractViolation else "provider_ref"
    return ModelProviderConfigurationError(
        field_ref,
        ModelProviderConfigurationReason.COMPILER_CONTRACT_INVALID,
    )


@dataclass(frozen=True, slots=True)
class _PreparedModelProviderProvenance:
    """唯一准备入口为 provider plan 绑定的对象身份凭据。

    字段:
        settings（ModelProviderRuntimeSettings）表示准备入口接收、且计划必须继续复用的原始不可变输入实例。
        registration（ModelProviderRegistration | None）表示准备时从来源注册表取得的原始注册项实例。
        compiled_profile（CompiledModelProviderProfile | None）表示 compiler 唯一一次返回的原始 profile。
        compiled_contract（ModelProviderCompiledContract | None）表示从 profile 复制的通用不可变合同。
        readiness_contributions（tuple[ModelProviderReadinessContribution, ...]）表示 readiness factory 唯一
            一次返回、通过具名合同校验并按局部 ``check_ref`` 规范排序的元组。

    边界:
        本类型不提供公共构造入口；prepared plan 只比较对象身份，不重新执行 compiler 或 readiness factory。
    """

    settings: ModelProviderRuntimeSettings
    registration: ModelProviderRegistration | None
    compiled_profile: CompiledModelProviderProfile | None
    compiled_contract: ModelProviderCompiledContract | None
    readiness_contributions: tuple[ModelProviderReadinessContribution, ...]


@dataclass(frozen=True, slots=True)
class PreparedModelProviderPlan:
    """一次纯编译得到、可由运行时与 readiness 共同消费的 provider 计划。

    字段:
        settings（ModelProviderRuntimeSettings）表示该调用方投影且已完成通用形状校验的中立输入快照。
        source_registry（ModelProviderRegistry）表示生成本计划的只读注册表；运行绑定会复核完整注册项身份。
        registration（ModelProviderRegistration | None）表示禁用时为空的唯一注册项。
        compiled_profile（CompiledModelProviderProfile | None）表示所选实现一次性校验、规范化后的专属
            profile；运行工厂和 readiness 贡献必须复用同一对象。
        compiled_contract（ModelProviderCompiledContract | None）表示从专属 profile 一次性复制、且与
            自身中立运行配置等值校验的通用 deadline、温度和配置引用合同。
        readiness_contributions（tuple[ModelProviderReadinessContribution, ...]）表示注册项从同一 compiled
            profile 贡献的零个或多个具名无资源外部网络目标；数量必须与注册项的 readiness 义务一致。
        _provenance（_PreparedModelProviderProvenance）表示唯一准备入口保存的注册、profile 与 readiness
            原始对象身份；阻断 ``dataclasses.replace`` 替换派生字段。

    边界:
        计划只绑定配置、注册和纯数据，不拥有客户端、SDK 会话或网络连接；组合根可将同一计划分别交给
        Gateway 运行装配和 readiness 装配，避免两条路径重复解释原始配置。
    """

    settings: ModelProviderRuntimeSettings
    source_registry: ModelProviderRegistry
    registration: ModelProviderRegistration | None
    compiled_profile: CompiledModelProviderProfile | None
    compiled_contract: ModelProviderCompiledContract | None
    readiness_contributions: tuple[ModelProviderReadinessContribution, ...]
    _provenance: _PreparedModelProviderProvenance

    def __post_init__(self) -> None:
        """拒绝禁用/启用状态、注册项和 compiled profile 的任意错配。"""

        if not isinstance(self.settings, ModelProviderRuntimeSettings):
            raise ValueError("provider plan settings 类型非法")
        if not isinstance(self.source_registry, ModelProviderRegistry):
            raise ValueError("provider plan 必须绑定来源注册表")
        if not isinstance(self._provenance, _PreparedModelProviderProvenance) or (
            self._provenance.settings is not self.settings
            or self._provenance.registration is not self.registration
            or self._provenance.compiled_profile is not self.compiled_profile
            or self._provenance.compiled_contract is not self.compiled_contract
            or self._provenance.readiness_contributions is not self.readiness_contributions
        ):
            raise ValueError("provider plan 派生字段缺少唯一准备入口的对象身份凭据")
        if not self.settings.provider_enabled:
            if any(
                value is not None
                for value in (
                    self.registration,
                    self.compiled_profile,
                    self.compiled_contract,
                )
            ):
                raise ValueError("禁用 provider plan 不得包含注册或 readiness 状态")
            if self.readiness_contributions:
                raise ValueError("禁用 provider plan 不得包含 readiness 状态")
            return
        if self.registration is None or self.compiled_profile is None or self.compiled_contract is None:
            raise ValueError("启用 provider plan 必须包含注册项、compiled profile 和通用合同")
        try:
            registered_source = self.source_registry.require_registration(self.settings.provider_ref)
        except ValueError as exc:
            raise ValueError("provider plan 注册项与 settings 或来源注册表不一致") from exc
        if registered_source is not self.registration:
            raise ValueError("provider plan 注册项不是来源注册表中的完整对象")
        if self.registration.provider_ref != self.settings.provider_ref:
            raise ValueError("provider plan 注册项与 settings 引用不一致")
        if self.compiled_contract.provider_ref != self.registration.provider_ref:
            raise ValueError("provider plan compiled contract 与注册项引用不一致")
        if self.compiled_contract.timeout_seconds != float(self.settings.timeout_seconds):
            raise ValueError("provider plan deadline 与 Settings 不一致")
        if self.compiled_contract.temperature != float(self.settings.temperature):
            raise ValueError("provider plan temperature 与 Settings 不一致")
        _validate_model_readiness_contributions(
            self.readiness_contributions,
            obligation=self.registration.readiness_obligation,
        )

    @property
    def provider_enabled(self) -> bool:
        """返回本计划是否包含已登记并编译的真实 provider。

        返回:
            bool: 同时绑定注册项与 compiled profile 的启用计划返回 ``True``；禁用计划返回 ``False``。
        """

        return self.registration is not None


def prepare_model_provider_plan(
    settings: ModelProviderRuntimeSettings,
    *,
    registry: ModelProviderRegistry,
) -> PreparedModelProviderPlan:
    """一次性解析 provider 注册、具体 profile 与 readiness 贡献。

    参数:
        settings（ModelProviderRuntimeSettings）表示已通过通用目标校验的 profile。
        registry（ModelProviderRegistry）表示当前组合根允许的实现注册表。

    返回:
        PreparedModelProviderPlan: 不创建客户端、可跨运行装配与 readiness 复用的不可变计划。

    异常:
        ValueError: provider 未登记、凭证模式冲突、具体 profile 编译失败或 readiness 贡献
            不符合中立契约时抛出。

    副作用:
        不创建客户端、不解析 DNS、不访问网络；具体实现的 compiler 与 readiness 工厂必须遵守同一纯函数
        边界。
    """

    if not settings.provider_enabled:
        readiness_contributions: tuple[ModelProviderReadinessContribution, ...] = ()
        return PreparedModelProviderPlan(
            settings=settings,
            source_registry=registry,
            registration=None,
            compiled_profile=None,
            compiled_contract=None,
            readiness_contributions=readiness_contributions,
            _provenance=_PreparedModelProviderProvenance(
                settings,
                None,
                None,
                None,
                readiness_contributions,
            ),
        )
    registration: ModelProviderRegistration | None = None
    with suppress(ValueError):
        registration = registry.require_registration(settings.provider_ref)
    if registration is None:
        raise ModelProviderConfigurationError(
            "provider_ref",
            ModelProviderConfigurationReason.PROVIDER_NOT_REGISTERED,
        )
    option_error: ModelProviderConfigurationError | None = None
    try:
        settings.provider_options.require_known_keys(
            registration.option_keys,
            implementation_ref=registration.provider_ref,
        )
    except ValueError:
        option_error = ModelProviderConfigurationError(
            "provider_options",
            ModelProviderConfigurationReason.OPTION_NOT_ACCEPTED,
        )
    if option_error is not None:
        raise option_error
    missing_option_keys = registration.required_option_keys - frozenset(settings.provider_options)
    if missing_option_keys:
        raise ModelProviderConfigurationError(
            "provider_options",
            ModelProviderConfigurationReason.OPTION_REQUIRED,
        )
    credential_configured = settings.credential is not None
    if registration.credential_mode is ProviderCredentialMode.REQUIRED and not credential_configured:
        raise ModelProviderConfigurationError(
            "credential",
            ModelProviderConfigurationReason.CREDENTIAL_REQUIRED,
        )
    if registration.credential_mode is ProviderCredentialMode.FORBIDDEN and credential_configured:
        raise ModelProviderConfigurationError(
            "credential",
            ModelProviderConfigurationReason.CREDENTIAL_FORBIDDEN,
        )
    compiled_profile, compiled_contract = _compile_model_provider_profile(
        registration,
        settings,
    )
    if compiled_contract.timeout_seconds != float(settings.timeout_seconds):
        raise ModelProviderConfigurationError(
            "timeout_seconds",
            ModelProviderConfigurationReason.COMPILER_CONTRACT_INVALID,
        )
    if compiled_contract.temperature != float(settings.temperature):
        raise ModelProviderConfigurationError(
            "temperature",
            ModelProviderConfigurationReason.COMPILER_CONTRACT_INVALID,
        )
    readiness_contributions = _compile_model_readiness_contributions(registration, compiled_profile)
    return PreparedModelProviderPlan(
        settings=settings,
        source_registry=registry,
        registration=registration,
        compiled_profile=compiled_profile,
        compiled_contract=compiled_contract,
        readiness_contributions=readiness_contributions,
        _provenance=_PreparedModelProviderProvenance(
            settings,
            registration,
            compiled_profile,
            compiled_contract,
            readiness_contributions,
        ),
    )


def _compile_model_provider_profile(
    registration: ModelProviderRegistration,
    settings: ModelProviderRuntimeSettings,
) -> tuple[CompiledModelProviderProfile, ModelProviderCompiledContract]:
    """执行一次实现 compiler，并复制经校验的通用不可变合同。

    参数:
        registration（ModelProviderRegistration）表示拥有本次纯 compiler 的完整注册项。
        settings（ModelProviderRuntimeSettings）表示组合根冻结并交由所选实现解释的中立输入实例。

    返回:
        tuple[CompiledModelProviderProfile, ModelProviderCompiledContract]: 实现专属深度不可变 profile 与
        通用层复制的身份、配置引用、deadline 和温度合同。

    异常:
        ModelProviderConfigurationError: compiler 拒绝配置、泄出无结构异常，或输出不满足注册契约时抛出。

    安全不变量:
        公开配置错误只复制经过类型与范围复核的稳定字段；实现异常作为 cause 留给内部诊断，
        不进入配置错误文本。
    """

    profile_result: object | None = None
    compiler_failure = _model_provider_configuration_failure_capture(
        field_ref="provider_ref",
        reason_code=ModelProviderConfigurationReason.COMPILER_REJECTED,
        preserve_structured_error=True,
    )
    with compiler_failure:
        profile_result = registration.profile_compiler(settings)
    compiler_failure.raise_control_flow()
    compiler_error = compiler_failure.failure
    if compiler_error is not None:
        raise compiler_error from compiler_failure.source_exception
    if profile_result is None:
        raise ModelProviderConfigurationError(
            "provider_ref",
            ModelProviderConfigurationReason.COMPILER_CONTRACT_INVALID,
        )

    validated_result: tuple[CompiledModelProviderProfile, ModelProviderCompiledContract] | None = None
    contract_failure = BoundaryFailureCapture(_normalized_model_provider_profile_contract_failure)
    with contract_failure:
        validated_result = _validated_model_provider_profile(registration, profile_result)
    contract_failure.raise_control_flow()
    contract_error = contract_failure.failure
    if contract_error is not None:
        raise contract_error from contract_failure.source_exception
    if validated_result is None:
        raise ModelProviderConfigurationError(
            "provider_ref",
            ModelProviderConfigurationReason.COMPILER_CONTRACT_INVALID,
        )
    return validated_result


def _validated_model_provider_profile(
    registration: ModelProviderRegistration,
    profile_result: object,
) -> tuple[CompiledModelProviderProfile, ModelProviderCompiledContract]:
    """验证未信任 compiler 结果并复制强类型通用合同。

    参数:
        registration（ModelProviderRegistration）表示发起编译的 provider 注册项及其预期引用。
        profile_result（object）表示 provider compiler 返回的未信任对象。

    返回:
        tuple[CompiledModelProviderProfile, ModelProviderCompiledContract]:
            原始冻结 profile 与从中复制的通用强类型合同。
    """

    require_deeply_immutable_dataclass(profile_result, "模型 provider")
    if not isinstance(profile_result, CompiledModelProviderProfile):
        raise _ModelProviderProfileContractViolation("provider_ref")
    provider_ref = profile_result.provider_ref
    model_config_ref = profile_result.model_config_ref
    resource_ref = profile_result.resource_ref
    if not isinstance(provider_ref, str) or provider_ref != registration.provider_ref:
        raise _ModelProviderProfileContractViolation("provider_ref")
    if not isinstance(model_config_ref, str):
        raise _ModelProviderProfileContractViolation("provider_ref")
    try:
        validate_model_registry_ref_text(model_config_ref, "model_config_ref")
        validate_model_registry_ref_text(resource_ref, "resource_ref")
    except ValueError as exc:
        raise _ModelProviderProfileContractViolation("provider_ref") from exc
    raw_timeout = profile_result.timeout_seconds
    if (
        isinstance(raw_timeout, bool)
        or not isinstance(raw_timeout, int | float)
        or not 0 < raw_timeout <= 600
    ):
        raise _ModelProviderProfileContractViolation("timeout_seconds")
    raw_temperature = profile_result.temperature
    if (
        isinstance(raw_temperature, bool)
        or not isinstance(raw_temperature, int | float)
        or not 0 <= raw_temperature <= 2
    ):
        raise _ModelProviderProfileContractViolation("temperature")
    return profile_result, ModelProviderCompiledContract(
        provider_ref=provider_ref,
        model_config_ref=model_config_ref,
        resource_ref=resource_ref,
        timeout_seconds=float(raw_timeout),
        temperature=float(raw_temperature),
    )


def _compile_model_readiness_contributions(
    registration: ModelProviderRegistration,
    profile: CompiledModelProviderProfile,
) -> tuple[ModelProviderReadinessContribution, ...]:
    """调用一次 readiness 工厂并归一全部实现异常和返回合同错误。

    参数:
        registration（ModelProviderRegistration）表示拥有 readiness 工厂的完整注册项。
        profile（CompiledModelProviderProfile）表示同一 compiler 产生且已通过注册契约的专属 profile。

    返回:
        tuple[ModelProviderReadinessContribution, ...]: 类型正确、引用唯一且不含实现配置文本的具名中立
        网络目标元组。

    异常:
        ModelProviderConfigurationError: 工厂失败或返回值不满足不可变中立契约时抛出。

    安全不变量:
        结构化错误经字段与原因闭集复核后保留；其他失败使用 ``provider_ref`` 和当前阶段的固定原因。
        工厂异常作为 cause 留给内部诊断，不进入部署预检文案。
    """

    contributions_result: object | None = None
    readiness_failure = _model_provider_configuration_failure_capture(
        field_ref="provider_ref",
        reason_code=ModelProviderConfigurationReason.READINESS_REJECTED,
        preserve_structured_error=True,
    )
    with readiness_failure:
        contributions_result = registration.readiness_probe_factory(profile)
    readiness_failure.raise_control_flow()
    readiness_error = readiness_failure.failure
    if readiness_error is not None:
        raise readiness_error from readiness_failure.source_exception
    if contributions_result is None:
        raise ModelProviderConfigurationError(
            "provider_ref",
            ModelProviderConfigurationReason.READINESS_CONTRACT_INVALID,
        )

    validated_contributions: tuple[ModelProviderReadinessContribution, ...] | None = None
    contract_failure = _model_provider_configuration_failure_capture(
        field_ref="provider_ref",
        reason_code=ModelProviderConfigurationReason.READINESS_CONTRACT_INVALID,
    )
    with contract_failure:
        validated_contributions = _validate_model_readiness_contributions(
            contributions_result,
            obligation=registration.readiness_obligation,
        )
    contract_failure.raise_control_flow()
    contract_error = contract_failure.failure
    if contract_error is not None:
        raise contract_error from contract_failure.source_exception
    if validated_contributions is None:
        raise ModelProviderConfigurationError(
            "provider_ref",
            ModelProviderConfigurationReason.READINESS_CONTRACT_INVALID,
        )
    return tuple(sorted(validated_contributions, key=lambda contribution: contribution.check_ref))


def _validate_model_readiness_contributions(
    contributions: object,
    *,
    obligation: ExternalDependencyReadinessObligation,
) -> tuple[ModelProviderReadinessContribution, ...]:
    """校验模型 provider readiness 贡献为不可变、具名且局部引用唯一的集合。

    参数:
        contributions（object）表示实现从 compiled profile 纯投影的具名网络目标。
        obligation（ExternalDependencyReadinessObligation）表示注册项声明的外部依赖探测义务。

    返回:
        tuple[ModelProviderReadinessContribution, ...]: 通过形状、引用和依赖义务核验的原贡献元组。

    异常:
        ValueError: 义务类型非法，返回值不是不可变元组、含错误元素、重复 ``check_ref``，或贡献数量与
            注册义务矛盾时抛出。
    """

    if not isinstance(obligation, ExternalDependencyReadinessObligation):
        raise ValueError("模型 provider readiness 义务类型非法")
    if not isinstance(contributions, tuple) or any(
        not isinstance(item, ModelProviderReadinessContribution) for item in contributions
    ):
        raise ValueError("模型 provider readiness 贡献必须是不可变具名目标元组")
    check_refs = tuple(item.check_ref for item in contributions)
    if len(check_refs) != len(set(check_refs)):
        raise ValueError("模型 provider readiness 局部 check_ref 不得重复")
    if obligation is ExternalDependencyReadinessObligation.NONE and contributions:
        raise ValueError("无外部依赖的模型 provider 不得贡献网络 readiness 目标")
    if obligation is ExternalDependencyReadinessObligation.NETWORK and not contributions:
        raise ValueError("网络模型 provider 必须贡献至少一个 readiness 目标")
    return contributions
