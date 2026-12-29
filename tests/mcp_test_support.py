"""为 MCP 行为测试组合完整的部署准入与实例策略，所有材料均为合成值。"""

from collections.abc import Mapping
from ipaddress import ip_address

from agent_contracts.foundation.strict_json import dumps_canonical_json
from agent_contracts.plugins.models import PluginConfiguration, PluginDeploymentBinding
from app.infrastructure.plugins.mcp.configuration import MCP_IMPLEMENTATION_REF, compose_mcp_configuration
from app.schemas.mcp_configuration import McpLimits, McpPluginConfiguration


def mcp_deployment_binding(
    tools: Mapping[str, str], *, plugin_id: str = "internal", host: str = "10.20.0.8", port: int = 80,
    limits: McpLimits | None = None,
) -> PluginDeploymentBinding:
    """构造部署批准的目标、凭据位置和工具权限。"""
    address = ip_address(host)
    return PluginDeploymentBinding(plugin_id, MCP_IMPLEMENTATION_REF, dumps_canonical_json({
        "profile_version": 2, "binding_identity": "fixture-account",
        "admission": {
            "targets": [{"target_id": "service", "scheme": "http", "host": str(address), "port": port,
                         "path": "/mcp"}],
            "limits": {} if limits is None else limits.model_dump(exclude_unset=True),
            "network": {"mode": "explicit_cidrs", "allowed_ip_cidrs": [f"{address}/{address.max_prefixlen}"],
                        "allow_private_http": True},
            "auth_profiles": {"reader": {"authentication_subject": "fixture-reader",
                "allowed_target_ids": ["service"], "credential_slots": {"access": "service_token"},
                "allowed_headers": ["Authorization"]}},
            "permissions": {reference: {
                "remote_tools": [remote for remote, permission in tools.items() if permission == reference],
                "required_scopes": ["ai.conversations.write"],
            } for reference in sorted(set(tools.values()))},
        },
    }), '{"service_token":"fixture-reader"}')


def mcp_configuration(
    *, plugin_id: str = "internal", host: str = "10.20.0.8", port: int = 80,
    tools: Mapping[str, str] | None = None, limits: McpLimits | None = None,
) -> PluginConfiguration:
    """通过正式组合入口生成运行配置，目标、权限、凭据槽和时限都由准入限定。"""
    selected = {"read_value": "internal.read"} if tools is None else dict(tools)
    binding = mcp_deployment_binding(selected, plugin_id=plugin_id, host=host, port=port, limits=limits)
    address = ip_address(host)
    authority = f"[{address}]" if address.version == 6 else str(address)
    endpoint = f"http://{authority}:{port}/mcp"
    if limits is None:
        limits = McpLimits(startup_timeout_seconds=2.0, call_timeout_seconds=2.0)
    policy = McpPluginConfiguration.model_validate({"admission_profile_ref": plugin_id, "enabled": True,
        "connection": {"endpoint": endpoint, "auth_profile": "reader",
            "headers": [{"name": "Authorization", "value_template": "Bearer ${credential:access}"}]},
        "protocol": {"mode": "pinned", "preferred_versions": ["2026-07-28"]},
        "limits": limits.model_dump(exclude_unset=True),
        "tools": [{"remote_name": remote, "authorization_ref": reference} for remote, reference in selected.items()],
    })
    return compose_mcp_configuration(binding, policy)
