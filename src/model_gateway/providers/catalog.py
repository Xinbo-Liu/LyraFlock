"""模型提供方实现清单的唯一基础设施组合入口。

本模块只负责把仓库内可用的具体协议 adapter 登记为不可变注册表。通用注册表、模型 Gateway、
应用用例与运行配置均不得直接导入 Ollama 或其他具体实现；任何 provider 实现都只能通过
本清单及其独立 adapter 进入运行时，不改变通用注册与运行逻辑。
"""

from typing import Final

from model_gateway.providers.ollama import OLLAMA_MODEL_PROVIDER_REGISTRATION
from model_gateway.providers.registry_core import ModelProviderRegistry
from model_gateway.providers.vllm import VLLM_MODEL_PROVIDER_REGISTRATION

DEFAULT_MODEL_PROVIDER_REGISTRY: Final[ModelProviderRegistry] = ModelProviderRegistry(
    (OLLAMA_MODEL_PROVIDER_REGISTRATION, VLLM_MODEL_PROVIDER_REGISTRATION)
)
