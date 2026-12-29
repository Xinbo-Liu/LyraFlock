"""工具目录测试使用合成工单工具合同和异构专项工具，目录不由部署自检或固定枚举推导。"""

from functools import cache

from agent_contracts.foundation.strict_json import dumps_canonical_json
from agent_contracts.plugins.models import PluginOperationPresentation, PluginToolContribution
from agent_contracts.plugins.runtime_catalog import PluginRuntimeCatalogSnapshot
from agent_contracts.runtime.tool_catalog import ToolOperation, define_tool
from app.application.auth.catalog import AuthorizationCatalogState
from tests.general_plugin_support import sample_tool_spec


@cache
def runtime_catalog(*, enabled: bool = True) -> PluginRuntimeCatalogSnapshot:
    """复用不可变测试目录，摘要由授权规则计算。"""
    spec = sample_tool_spec()
    records = PluginToolContribution("records", spec, "records.result.v1",
        dumps_canonical_json({"type": "object"}), "a" * 64,
        operation_presentations=tuple(
            PluginOperationPresentation(operation.operation_id, "查询工单", "按当前授权读取工单")
                                     for operation in spec.operations))
    internal = PluginToolContribution("internal", define_tool(tool_ref="plugin.internal.lookup",
        owner="fixture", category="business", description="内部业务读取",
        parameters={"type": "object", "additionalProperties": False}, operations=(ToolOperation("execute",
            authorization="scoped", authorization_ref="plugin.internal.lookup",
            required_scopes=("ai.conversations.write",)),)), "fixture.result.v1", '{"type":"object"}', "b" * 64,
        required_authorization_refs=("records.read",))
    authorization = AuthorizationCatalogState((records.spec, internal.spec)).snapshot()
    return PluginRuntimeCatalogSnapshot("d" * 64, "storage_generation_business_probe",
        authorization.tool_catalog_version, authorization.tool_catalog_hash, authorization.supported_tool_refs,
        authorization.required_scope_refs, (internal, records) if enabled else (),
        (("internal", "e" * 64, "e" * 64 if enabled else None),
         ("records", "f" * 64, "f" * 64 if enabled else None)))
