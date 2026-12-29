"""模型 provider 的稳定注册 DTO、错误和编译契约。

本模块不登记具体实现、不执行编译，也不创建运行资源；registry、planning 与 runtime wrapper 共同依赖这些值对象。
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from dataclasses import fields as dataclass_fields
from enum import StrEnum
from types import MappingProxyType
from typing import TYPE_CHECKING, Protocol, runtime_checkable

from agent_contracts.runtime.model import validate_model_adapter_ref_text, validate_model_registry_ref_text
from agent_contracts.runtime.model_configuration import GenerationCapabilities, ModelGeneration
from agent_contracts.runtime.native_model import ModelRequest, StructuredModelRequest, ToolDefinition
from agent_contracts.runtime.network import NetworkEndpoint
from agent_contracts.runtime.readiness import (
    READINESS_LOCAL_CHECK_REF_MAX_LENGTH,
    ExternalDependencyReadinessObligation,
    NetworkReachabilitySpec,
    validate_readiness_check_ref,
)
from model_gateway.settings import ModelProviderRuntimeSettings

if TYPE_CHECKING:
    from model_gateway.providers.http_catalog import ChatHttpCatalog


@runtime_checkable
class NativeModelInputValidator(Protocol):
    """具体协议在派发登记前核最终输入，网关不复制厂商 payload 或容量算法。"""

    def validate_native_request(self, request: ModelRequest, *, temperature: float,
                                generation: ModelGeneration | None = None) -> None:
        """纯编译并核最终协议字节；不占许可、不分配调用身份、不创建网络副作用。"""


@runtime_checkable
class CompiledModelProviderProfile(Protocol):
    """具体 provider 编译后向通用运行时公开的最小只读视图。

    职责:
        让注册表、Gateway 策略与 readiness 装配共享同一个已规范化 profile，同时只暴露跨 provider 稳定的
        身份、配置引用、deadline 和采样参数。

    边界:
        协议端点、payload、SDK 参数和认证映射保留在具体 profile 与 adapter 内；注册表只读取实现身份、
        脱敏配置引用、deadline 和采样温度，不把任意实现或 transport 字段提升为通用契约。

    实现约束:
        每个注册项的纯 profile compiler 必须返回实现本协议的不可变对象；属性值必须与注册引用和通用数值
        约束一致，且不得通过属性访问触发文件、DNS、网络或客户端创建。
    """

    @property
    def provider_ref(self) -> str:
        """返回与注册项一致的版本化 provider 引用。

        返回:
            str: 当前 compiled profile 唯一绑定的稳定 provider 引用。
        """

    @property
    def model_config_ref(self) -> str:
        """返回不含 Secret 或配置原值的规范化配置引用。

        返回:
            str: 由实现专属非敏感规范化配置派生的稳定模型配置引用。
        """

    @property
    def resource_ref(self) -> str:
        """返回由实际模型服务资源派生的中立引用，用于共享容量准入。"""

    @property
    def timeout_seconds(self) -> float:
        """返回具体实现可以使用的完整调用 deadline 秒数。

        返回:
            float: 大于零且不超过统一上限的完整调用截止秒数。
        """

    @property
    def temperature(self) -> float:
        """返回当前提供方配置的采样温度。

        返回:
            float: 已校验为有限值且位于允许区间内的采样温度。
        """


@dataclass(frozen=True, slots=True)
class ModelProviderCompiledContract:
    """通用层从实现专属 profile 复制出的不可变运行合同。

    字段:
        provider_ref（str）表示与注册项一致的版本化实现引用。
        model_config_ref（str）表示不含配置原值或 Secret 的稳定引用。
        timeout_seconds（float）表示必须与自身中立运行配置等值的完整调用 deadline 秒数。
        temperature（float）表示必须与自身中立运行配置等值的采样温度。

    边界:
        运行包装器、Gateway 和审计只读取本合同；实现专属 profile 只交给对应 factory/readiness 工厂，
        防止扩展对象在准备后改变通用治理字段。
    """

    provider_ref: str
    model_config_ref: str
    resource_ref: str
    timeout_seconds: float
    temperature: float

    def __post_init__(self) -> None:
        """复核安全引用和有限数范围。

        异常:
            ValueError: 引用不安全，deadline 不在 (0, 600] 秒或 temperature 不在 [0, 2]，
                或数值为布尔值、非数字时抛出。
        """

        validate_model_adapter_ref_text(self.provider_ref, "provider_ref")
        validate_model_registry_ref_text(self.model_config_ref, "model_config_ref")
        validate_model_registry_ref_text(self.resource_ref, "resource_ref")
        if (
            isinstance(self.timeout_seconds, bool)
            or not isinstance(self.timeout_seconds, int | float)
            or not 0 < self.timeout_seconds <= 600
        ):
            raise ValueError("模型 provider compiled contract deadline 非法")
        if (
            isinstance(self.temperature, bool)
            or not isinstance(self.temperature, int | float)
            or not 0 <= self.temperature <= 2
        ):
            raise ValueError("模型 provider compiled contract temperature 非法")


type ModelProviderFactory = Callable[[CompiledModelProviderProfile], object]


@runtime_checkable
class ChatCapabilityProfile(Protocol):
    """静态服务和可配置档位的服务都按部署绑定声明能力。"""

    @property
    def capabilities(self) -> GenerationCapabilities:
        """返回当前绑定可供工作台和请求校验使用的能力。"""


def require_request_capabilities(request: ModelRequest, capabilities: GenerationCapabilities) -> None:
    """在派发前拒绝未登记的能力，不静默丢弃工具或响应结构。"""
    if request.tools and not capabilities.tools:
        raise ValueError("当前模型服务未声明工具调用能力")
    if isinstance(request, StructuredModelRequest) and not capabilities.structured_output:
        raise ValueError("当前模型服务未声明结构化输出能力")


@runtime_checkable
class GenerationProfileCompiler(ChatCapabilityProfile, Protocol):
    """在既有服务绑定内编译生成策略，不允许替换端点或创建运行资源。"""

    @property
    def context_length(self) -> int:
        """可用于输入与输出的总 Token 数。"""

    def bind_generation(self, generation: ModelGeneration) -> CompiledModelProviderProfile:
        """返回同一服务上的不可变调用配置。"""


def bind_generation_profile(profile: CompiledModelProviderProfile,
                            generation: ModelGeneration | None) -> CompiledModelProviderProfile:
    """未启用档位管理的提供方只接受原配置，不能静默忽略生成快照。"""
    if generation is None:
        return profile
    if not isinstance(profile, GenerationProfileCompiler):
        raise ValueError("当前模型服务不支持生成档位")
    bound = profile.bind_generation(generation)
    if bound.provider_ref != profile.provider_ref or bound.resource_ref != profile.resource_ref:
        raise ValueError("生成档位不得改变模型服务绑定")
    return bound


type ModelProviderProfileCompiler = Callable[[ModelProviderRuntimeSettings], object]


@dataclass(frozen=True, slots=True)
class ModelProviderReadinessContribution:
    """一个模型 provider 贡献的具名 TCP/TLS readiness 目标。

    字段:
        check_ref（str）表示 provider 局部稳定检查引用；组合根会添加日常问答用例命名空间，
            因而该值不得包含实现名、地址、模型标识或运行环境信息。
        target（NetworkReachabilitySpec）表示实现已完成规范化的 TCP/TLS 可达性目标。

    边界:
        注册表只验证局部引用与中立目标，不推断目标数量或列表位置。组合根按 ``check_ref`` 建立公开身份，
        因而实现调整贡献顺序不会把同一目标改名。局部引用限制为 32 字符，为公开 64 字符上限和用例
        命名空间保留确定空间。
    """

    check_ref: str
    target: NetworkReachabilitySpec

    def __post_init__(self) -> None:
        """拒绝不安全、过长的局部检查引用和非中立网络目标。"""

        validate_readiness_check_ref(
            self.check_ref,
            "模型 provider readiness 局部 check_ref",
            max_length=READINESS_LOCAL_CHECK_REF_MAX_LENGTH,
        )
        if not isinstance(self.target, NetworkReachabilitySpec):
            raise ValueError("模型 provider readiness target 类型非法")


type ModelProviderReadinessProbeFactory = Callable[[CompiledModelProviderProfile], object]


class ProviderCredentialMode(StrEnum):
    """一个 provider 实现对中立凭证的静态需求。

    枚举值:
        FORBIDDEN 表示协议不接受凭证，配置私密值会失败关闭。
        OPTIONAL 表示协议允许但不强制凭证。
        REQUIRED 表示协议必须获得非空凭证才能装配。

    安全不变量:
        注册表在创建任何 provider 运行资源之前执行本规则，避免 adapter 忘记认证或把不适用凭证静默丢弃。
    """

    FORBIDDEN = "forbidden"
    OPTIONAL = "optional"
    REQUIRED = "required"


class ModelProviderConfigurationReason(StrEnum):
    """模型 provider 配置失败的稳定脱敏原因。

    枚举值:
        PROVIDER_NOT_REGISTERED 表示配置选择的版本化实现未登记。
        OPTION_NOT_ACCEPTED 表示实现参数包含注册项未声明的 key。
        OPTION_REQUIRED 表示实现参数缺少注册项声明的必需 key。
        OPTION_INVALID 表示实现参数值不符合具体 provider 的规则。
        CREDENTIAL_REQUIRED 表示实现要求凭证但未获得非空敏感值。
        CREDENTIAL_FORBIDDEN 表示实现禁止凭证但获得了非空敏感值。
        PROVIDER_SELECTION_MISMATCH 表示具体 compiler 收到与自身注册身份不一致的引用。
        COMPILER_REJECTED 表示实现 compiler 仅抛出无结构普通异常；公开错误不携带其文本，内部 cause 保留。
        COMPILER_CONTRACT_INVALID 表示 compiler 输出不满足深度不可变、身份或通用数值契约。
        READINESS_REJECTED 表示 readiness 工厂抛出无结构普通异常；公开错误不携带其文本，内部 cause 保留。
        READINESS_CONTRACT_INVALID 表示 readiness 工厂返回值不满足中立不可变契约。
    """

    PROVIDER_NOT_REGISTERED = "provider_not_registered"
    OPTION_NOT_ACCEPTED = "option_not_accepted"
    OPTION_REQUIRED = "option_required"
    OPTION_INVALID = "option_invalid"
    CREDENTIAL_REQUIRED = "credential_required"
    CREDENTIAL_FORBIDDEN = "credential_forbidden"
    PROVIDER_SELECTION_MISMATCH = "provider_selection_mismatch"
    COMPILER_REJECTED = "compiler_rejected"
    COMPILER_CONTRACT_INVALID = "compiler_contract_invalid"
    READINESS_REJECTED = "readiness_rejected"
    READINESS_CONTRACT_INVALID = "readiness_contract_invalid"


_MODEL_PROVIDER_CONFIGURATION_SAFE_MESSAGES: MappingProxyType[ModelProviderConfigurationReason, str] = MappingProxyType(
    {
        ModelProviderConfigurationReason.PROVIDER_NOT_REGISTERED: "所选模型 provider 未登记。",
        ModelProviderConfigurationReason.OPTION_NOT_ACCEPTED: "所选模型 provider 不接受该实现参数。",
        ModelProviderConfigurationReason.OPTION_REQUIRED: "所选模型 provider 缺少必需实现参数。",
        ModelProviderConfigurationReason.OPTION_INVALID: "模型 provider 实现参数不符合所选实现规则。",
        ModelProviderConfigurationReason.CREDENTIAL_REQUIRED: "所选模型 provider 必须配置私密凭证文件。",
        ModelProviderConfigurationReason.CREDENTIAL_FORBIDDEN: "所选模型 provider 不接受私密凭证。",
        ModelProviderConfigurationReason.PROVIDER_SELECTION_MISMATCH: "模型 provider 配置与实现登记不一致。",
        ModelProviderConfigurationReason.COMPILER_REJECTED: "模型 provider compiler 拒绝了实现专属配置。",
        ModelProviderConfigurationReason.COMPILER_CONTRACT_INVALID: "模型 provider compiler 输出不符合注册契约。",
        ModelProviderConfigurationReason.READINESS_REJECTED: "模型 provider readiness 工厂拒绝了已编译配置。",
        ModelProviderConfigurationReason.READINESS_CONTRACT_INVALID: "模型 provider readiness 输出不符合注册契约。",
    }
)


_MODEL_PROVIDER_CONFIGURATION_FIELD_ORDER = MappingProxyType(
    {field.name: index for index, field in enumerate(dataclass_fields(ModelProviderRuntimeSettings))}
)


_MODEL_PROVIDER_CONFIGURATION_FIELD_REFS = frozenset(_MODEL_PROVIDER_CONFIGURATION_FIELD_ORDER)


class ModelProviderConfigurationError(ValueError):
    """provider 配置、实现编译或 readiness 失败的结构化脱敏异常。

    字段:
        field_ref（str）表示 :class:`ModelProviderRuntimeSettings` 中唯一负责该失败的字段。
        reason_code（ModelProviderConfigurationReason）表示预检和审计稳定消费的原因码。
        safe_message（str）表示只由注册表固定原因表生成、不含配置原值的操作员说明。

    安全不变量:
        构造方不能传入自由文本；实现回调抛出的同类异常会在注册边界重新构造，任意 endpoint、模型标识、
        option 或凭证文本都不能越过该边界。
    """

    __slots__ = ("_field_ref", "_reason_code", "_safe_message")

    def __init__(
        self,
        field_ref: str,
        reason_code: ModelProviderConfigurationReason,
    ) -> None:
        """从中立字段和固定原因生成不含配置原值的异常。

        参数:
            field_ref（str）表示发生错误的中立 provider DTO 字段。
            reason_code（ModelProviderConfigurationReason）表示固定脱敏原因。

        异常:
            ValueError: 字段不属于 DTO 或原因不是受支持枚举时抛出。
        """

        if field_ref not in _MODEL_PROVIDER_CONFIGURATION_FIELD_REFS:
            raise ValueError("模型 provider 配置异常 field_ref 未登记")
        if not isinstance(reason_code, ModelProviderConfigurationReason):
            raise ValueError("模型 provider 配置异常 reason_code 未登记")
        safe_message = _MODEL_PROVIDER_CONFIGURATION_SAFE_MESSAGES[reason_code]
        self._field_ref = field_ref
        self._reason_code = reason_code
        self._safe_message = safe_message
        super().__init__(safe_message)

    @property
    def field_ref(self) -> str:
        """返回经中立 DTO 字段闭集校验的配置字段引用。

        返回:
            str: :class:`ModelProviderRuntimeSettings` 中唯一负责当前失败的字段名。
        """

        return self._field_ref

    @property
    def reason_code(self) -> ModelProviderConfigurationReason:
        """返回注册边界允许公开的稳定脱敏原因码。

        返回:
            ModelProviderConfigurationReason: 不依赖实现异常文本的固定失败类别。
        """

        return self._reason_code

    @property
    def safe_message(self) -> str:
        """返回不含 endpoint、模型标识、option 或凭证原值的固定消息。

        返回:
            str: 仅由 ``reason_code`` 固定映射生成的中文操作员说明。
        """

        return self._safe_message


@dataclass(frozen=True, slots=True)
class ModelProviderRegistration:
    """一个模型协议实现的版本化注册项。

    字段:
        provider_ref（str）表示小写、稳定且自带版本的实现引用。
        factory（ModelProviderFactory）表示从本注册项生成的 compiled profile 构造 resource-lazy lifespan
            provider 的工厂；工厂不得取得活动外部资源，客户端/SDK 会话只能在返回端口的 ``astart`` 中启动，
            并由同一端口 ``aclose`` 完整释放。
        profile_compiler（ModelProviderProfileCompiler）表示一次性解释中立输入、完成具体协议校验与规范化
            并返回实现专属只读 profile 的纯编译器。
        readiness_probe_factory（ModelProviderReadinessProbeFactory）表示由 compiled profile 贡献零个或多个
            具名无资源网络可达性目标。
        readiness_obligation（ExternalDependencyReadinessObligation）表示实现是否承担外部网络探测义务；
            ``none`` 必须返回空元组，``network`` 必须至少贡献一个目标。
        credential_mode（ProviderCredentialMode）表示本协议对组合根中立凭证的静态需求；默认拒绝凭证。
        option_keys（frozenset[str]）表示本实现声明并由注册表先于 compiler 校验的全部非敏感实现参数 key
            闭集；默认不接受实现参数。
        required_option_keys（frozenset[str]）表示无条件必需的实现参数 key 下界，必须是 ``option_keys``
            子集；条件必需关系仍由具体 compiler 从同一不可变 options 快照校验。
        network_projection 表示从同一 compiled profile 提取公开网络事实的纯函数；缺失时诊断标明
            无法投影，不调用 factory 或 readiness 探针补猜配置。
        external_tool_definition 表示把外部工具编译为完整协议定义的纯入口；不能完整表示原参数
            合同时拒绝，缺失时不允许发布外部模型工具。该入口不证明远端模型服务已可用。
        http_catalog 声明可注册服务的聊天端点及目录结构，供部署预检和模型发现共用。
    """

    provider_ref: str
    factory: ModelProviderFactory
    profile_compiler: ModelProviderProfileCompiler
    readiness_probe_factory: ModelProviderReadinessProbeFactory
    readiness_obligation: ExternalDependencyReadinessObligation
    credential_mode: ProviderCredentialMode = ProviderCredentialMode.FORBIDDEN
    option_keys: frozenset[str] = frozenset()
    required_option_keys: frozenset[str] = frozenset()
    network_projection: Callable[[CompiledModelProviderProfile], tuple[NetworkEndpoint, ...]] | None = None
    external_tool_definition: Callable[[ToolDefinition], dict[str, object]] | None = None
    http_catalog: ChatHttpCatalog | None = None
