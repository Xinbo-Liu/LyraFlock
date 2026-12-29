"""控制面纯合同测试的不可变自检收据样本，不宣称数据库实际自检通过。"""

from agent_contracts.deployment.probes.self_check import DeploymentSelfCheckReceipt, deployment_tool_refs_sha256
from app.composition.tool_catalog import build_authorization_catalog


def sample_self_check_receipt() -> DeploymentSelfCheckReceipt:
    """目录投影为正确结构样本；原生任务与 PG 自检由独立集成用例验证。"""
    snapshot = build_authorization_catalog().snapshot()
    return DeploymentSelfCheckReceipt(
        plugin_api_version=1,
        tool_catalog_version=snapshot.tool_catalog_version,
        tool_catalog_hash=snapshot.tool_catalog_hash,
        supported_tool_count=len(snapshot.supported_tool_refs),
        supported_sha256=deployment_tool_refs_sha256(snapshot.supported_tool_refs),
        active_tool_count=1,
        active_sha256=deployment_tool_refs_sha256(("plugin.self_check.read",)),
        checks=(
            "unauthenticated_boundary",
            "capability_catalog",
            "conversation_crud",
            "deterministic_message",
            "plugin_execution",
        ),
    )
