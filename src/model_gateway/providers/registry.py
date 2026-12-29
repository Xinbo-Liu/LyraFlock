"""模型 provider 注册、纯准备与运行包装的稳定公共入口。

本模块只重导出分层实现；具体 provider 由 catalog 聚合，公共入口不登记实现或维护第二份注册合同。
"""

from model_gateway.providers.contracts import (
    CompiledModelProviderProfile,
    ModelProviderCompiledContract,
    ModelProviderConfigurationError,
    ModelProviderConfigurationReason,
    ModelProviderFactory,
    ModelProviderProfileCompiler,
    ModelProviderReadinessContribution,
    ModelProviderReadinessProbeFactory,
    ModelProviderRegistration,
    ProviderCredentialMode,
)
from model_gateway.providers.planning import PreparedModelProviderPlan, prepare_model_provider_plan
from model_gateway.providers.registry_core import ModelProviderRegistry
from model_gateway.providers.runtime_wrapper import build_model_provider

__all__ = (
    "CompiledModelProviderProfile",
    "ModelProviderCompiledContract",
    "ModelProviderConfigurationError",
    "ModelProviderConfigurationReason",
    "ModelProviderFactory",
    "ModelProviderProfileCompiler",
    "ModelProviderReadinessContribution",
    "ModelProviderReadinessProbeFactory",
    "ModelProviderRegistration",
    "ModelProviderRegistry",
    "PreparedModelProviderPlan",
    "ProviderCredentialMode",
    "build_model_provider",
    "prepare_model_provider_plan",
)
