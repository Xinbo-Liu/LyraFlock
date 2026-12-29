"""MCP 运行配置校验与受控错误；校验不读取凭据或创建连接。"""

from agent_contracts.plugins.models import PluginConfiguration, PluginFailure
from app.infrastructure.plugins.mcp.configuration import McpEffectiveProfile, parse_mcp_effective_profile


class McpPluginError(PluginFailure):
    """只暴露稳定错误码与受控中文原因，不携带服务端原文或凭证。"""


def parse_mcp_profile(configuration: PluginConfiguration) -> McpEffectiveProfile:
    """校验完整运行配置及网络策略，供管理器在资源排空前调用。"""
    try:
        profile = parse_mcp_effective_profile(configuration)
        if profile.endpoint is not None:
            profile.network_policy()
        return profile
    except ValueError as exc:
        raise McpPluginError("mcp_configuration_invalid", "MCP 配置未通过纯校验，请核对字段、准入和引用") from exc
