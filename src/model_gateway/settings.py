"""把 Settings 投影校验并转换为 provider 中立运行配置，同时约束实现引用、凭证状态与实现参数。

本模块从显式参数构造模型注册表使用的不可变配置。部署登记负责从应用设置投影参数，并按调用场景
读取独立凭据。各提供方适配器校验自身的协议路径和请求体。
"""

from __future__ import annotations

from dataclasses import dataclass, field

from agent_contracts.runtime.credentials import SensitiveCredential
from agent_contracts.runtime.model import validate_model_adapter_ref_text
from agent_contracts.runtime.options import ImplementationOptions


@dataclass(frozen=True, slots=True)
class ModelProviderRuntimeSettings:
    """一个模型用途的提供方中立运行配置。

    字段:
        provider_ref（str）表示注册表选择的版本化实现引用；空值不装配真实模型。
        timeout_seconds（float）表示完整模型调用 deadline 秒数，上限 600 秒；实际调用还受原执行剩余预算约束。
        temperature（float）表示该模型配置的采样温度。
        provider_options（ImplementationOptions）表示具体实现拥有的全部非敏感参数；通用层只冻结键值，
            provider 注册表在 compiler 前按注册项 ``option_keys`` 与 ``required_option_keys`` 校验闭集。
        credential（SensitiveCredential | None）表示组合根从私密文件读取的 provider 中立凭证；是否
            必需及如何用于具体认证机制由注册表和具体 adapter 决定，字段不会进入 ``repr``。
    """

    provider_ref: str
    timeout_seconds: float
    temperature: float
    provider_options: ImplementationOptions = field(default_factory=ImplementationOptions, repr=False)
    credential: SensitiveCredential | None = field(default=None, repr=False)

    def __post_init__(self) -> None:
        """统一校验直接构造和组合根输入；字段或禁用状态冲突时抛出 ValueError。"""

        validate_model_provider_upstream(self)

    @property
    def provider_enabled(self) -> bool:
        """实现引用非空时请求装配模型提供方。"""

        return bool(self.provider_ref)


def build_model_provider_settings(
    *,
    provider_ref: str,
    timeout_seconds: float,
    temperature: float,
    provider_options: object = "",
    credential: SensitiveCredential | None = None,
) -> ModelProviderRuntimeSettings:
    """规范化实现引用并冻结组合根输入，由配置对象统一校验。

    ``provider_options`` 接受分号 ``key=value`` 文本、字符串 mapping 或 ``ImplementationOptions``。
    其他字段沿用配置对象的含义；凭证由组合根读取，本函数不访问环境或文件。
    通用字段非法或禁用时仍有专属配置会抛出 ValueError；URL、模型标识、网络及 SDK 参数由
    所选 provider 的 profile compiler 解释，不在这里重复编译。
    """

    return ModelProviderRuntimeSettings(
        provider_ref=provider_ref.strip(),
        timeout_seconds=timeout_seconds,
        temperature=temperature,
        provider_options=ImplementationOptions.parse(provider_options),
        credential=credential,
    )


def validate_model_provider_upstream(settings: ModelProviderRuntimeSettings) -> None:
    """校验中立字段的类型、有限数值、参数与凭证形态，以及禁用状态下的配置残留。

    失败抛出 ValueError。实现专属字段仍由注册表选中的 profile compiler 校验。
    """

    if not isinstance(settings.provider_ref, str) or settings.provider_ref != settings.provider_ref.strip():
        raise ValueError("provider_ref 不得包含首尾空白")
    if settings.provider_ref:
        validate_model_adapter_ref_text(settings.provider_ref, "provider_ref")
    if (
        isinstance(settings.timeout_seconds, bool)
        or not isinstance(settings.timeout_seconds, int | float)
        or not 0.0 < settings.timeout_seconds <= 600.0
    ):
        raise ValueError("模型 timeout_seconds 必须是大于 0 且不超过 600 的有限秒数")
    if (
        isinstance(settings.temperature, bool)
        or not isinstance(settings.temperature, int | float)
        or not 0.0 <= settings.temperature <= 2.0
    ):
        raise ValueError("模型 temperature 必须是 0 到 2 的有限数值")
    if settings.credential is not None and not isinstance(settings.credential, SensitiveCredential):
        raise ValueError("模型 credential 必须是 SensitiveCredential")
    if not isinstance(settings.provider_options, ImplementationOptions):
        raise ValueError("模型 provider_options 必须是 ImplementationOptions")
    configured_target = bool(settings.provider_options or settings.credential is not None)
    if not settings.provider_enabled:
        if configured_target:
            raise ValueError("模型 provider_ref 为空时不得残留 provider_options 或凭证")
        return
