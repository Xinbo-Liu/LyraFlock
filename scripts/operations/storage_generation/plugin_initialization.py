"""空库安装时从已部署能力初始化关闭状态的实例策略；运行时不补默认配置。"""

from collections.abc import Mapping
from datetime import UTC, datetime

from agent_contracts.plugins.models import PluginDeploymentBinding
from agent_contracts.plugins.web import WEB_IMPLEMENTATION_REF, WEB_PLUGIN_ID
from app.infrastructure.plugins.mcp.configuration import initial_mcp_policy, is_mcp_binding
from app.infrastructure.postgres import PostgresTransaction, utc_microseconds
from app.schemas.plugin_configuration import PluginActivationConfiguration, PluginConfiguration
from internal_plugins.lyra_web.provider import WebProvider
from internal_plugins.ocr.models import (
    NativeOcrParameters,
    OcrModelPolicy,
    OcrPluginConfiguration,
    VisionOcrParameters,
)
from internal_plugins.ocr.provider import deployment_configuration


def initial_plugin_policies(deployments: tuple[PluginDeploymentBinding, ...]) -> dict[str, str]:
    """从唯一部署声明生成待安装策略，准备意图与数据库写入共用这些已校验内容。"""
    policies: dict[str, str] = {}
    disabled = PluginActivationConfiguration(enabled=False)
    for binding in deployments:
        if binding.plugin_id in policies:
            raise ValueError("postgres_initial_plugin_duplicate")
        policy: PluginConfiguration
        if binding.plugin_id == WEB_PLUGIN_ID or binding.implementation_ref == WEB_IMPLEMENTATION_REF:
            WebProvider.validate(binding.runtime_configuration(enabled=False))
        if binding.plugin_id == "ocr":
            models = deployment_configuration(binding.runtime_configuration(enabled=False)).models
            default = next((model for model in models if not model.uses_vision_transport), models[0])
            policy = OcrPluginConfiguration(
                enabled=False,
                default_model=default.model_ref,
                models=tuple(
                    OcrModelPolicy(
                        model_ref=model.model_ref,
                        modes=("off", "on") if model.features.thinking else ("off",),
                        parameters=(NativeOcrParameters() if model.adapter == "unlimited" else VisionOcrParameters(
                            adapter=model.adapter, max_output_tokens=min(8192, model.context_length // 2),
                        )),
                    )
                    for model in models
                ),
            )
        elif is_mcp_binding(binding):
            policy = initial_mcp_policy(binding)
        else:
            policy = disabled
        policies[binding.plugin_id] = policy.model_dump_json()
    # 首装后可以补充搜索部署。预置关闭策略，运行时不懒写，也不因新增部署自动启用。
    policies.setdefault(WEB_PLUGIN_ID, disabled.model_dump_json())
    return policies


async def initialize_plugin_policies(connection: PostgresTransaction, policies: Mapping[str, str]) -> None:
    """首装策略与 DDL 同事务写入；已有记录冲突时失败，不覆盖管理员配置。"""
    now = utc_microseconds(datetime.now(UTC))
    for plugin_id, configuration in policies.items():
        await connection.execute(
            "INSERT INTO app_core.plugin_configuration_revisions VALUES(%s,1,%s,%s,'installation')",
            (plugin_id, configuration, now),
        )
