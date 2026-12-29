"""模型 provider 注册项的不可变索引。

本模块只验证并索引注册描述符，不执行 profile compiler、readiness 或运行工厂。
"""

from __future__ import annotations

from collections.abc import Sequence
from types import MappingProxyType

from agent_contracts.runtime.model import validate_model_adapter_ref_text
from agent_contracts.runtime.options import ImplementationOptions
from agent_contracts.runtime.readiness import (
    ExternalDependencyReadinessObligation,
)
from model_gateway.providers.contracts import ModelProviderRegistration, ProviderCredentialMode


class ModelProviderRegistry:
    """只读模型提供方注册表。

    职责:
        校验并冻结提供方注册项、拒绝重复引用，提供失败关闭的实现查询。

    边界:
        不读取环境、不裁决材料、不做 fallback，也不在未知引用时尝试其他实现。
    """

    def __init__(self, registrations: Sequence[object]) -> None:
        """校验并冻结注册项。

        参数:
            registrations（Sequence[object]）表示尚未信任的组合根实现集合。

        异常:
            ValueError: provider 引用非法或重复时抛出，且不会创建任何客户端。
        """

        registrations_by_ref: dict[str, ModelProviderRegistration] = {}
        for registration in registrations:
            if not isinstance(registration, ModelProviderRegistration):
                raise ValueError("模型提供方注册项类型非法")
            provider_ref = validate_model_adapter_ref_text(
                registration.provider_ref,
                "provider_ref",
            )
            if provider_ref in registrations_by_ref:
                raise ValueError(f"模型提供方注册引用重复: {provider_ref}")
            if not isinstance(registration.credential_mode, ProviderCredentialMode):
                raise ValueError(f"模型提供方凭证模式非法: {provider_ref}")
            try:
                ImplementationOptions().require_known_keys(
                    registration.option_keys,
                    implementation_ref=provider_ref,
                )
                ImplementationOptions().require_known_keys(
                    registration.required_option_keys,
                    implementation_ref=provider_ref,
                )
            except ValueError as exc:
                raise ValueError(f"模型提供方实现参数 key 声明非法: {provider_ref}") from exc
            if not registration.required_option_keys.issubset(registration.option_keys):
                raise ValueError(f"模型提供方必需实现参数不属于允许闭集: {provider_ref}")
            if not callable(registration.factory):
                raise ValueError(f"模型提供方工厂不可调用: {provider_ref}")
            if not callable(registration.profile_compiler):
                raise ValueError(f"模型提供方缺少纯 profile compiler: {provider_ref}")
            if not callable(registration.readiness_probe_factory):
                raise ValueError(f"模型提供方缺少 readiness 探测规格工厂: {provider_ref}")
            if (registration.external_tool_definition is not None
                    and not callable(registration.external_tool_definition)):
                raise ValueError(f"模型提供方外部工具编译入口不可调用: {provider_ref}")
            if not isinstance(
                registration.readiness_obligation,
                ExternalDependencyReadinessObligation,
            ):
                raise ValueError(f"模型提供方 readiness 义务非法: {provider_ref}")
            registrations_by_ref[provider_ref] = registration
        self._registrations = MappingProxyType(registrations_by_ref)

    def require_registration(self, provider_ref: str) -> ModelProviderRegistration:
        """返回指定 provider 的完整注册项，未登记时失败关闭。

        参数:
            provider_ref（str）表示已通过中立配置校验的版本化引用。

        返回:
            ModelProviderRegistration: 同时包含工厂与凭证需求的唯一注册项。

        异常:
            ValueError: 引用为空或未登记时抛出。
        """

        registration = self._registrations.get(provider_ref)
        if registration is None:
            raise ValueError("模型提供方未登记实现")
        return registration
