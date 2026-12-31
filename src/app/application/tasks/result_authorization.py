"""模型回读和公开结果读取共用的宿主操作授权；不读取当前插件启停状态。"""

from __future__ import annotations

from typing import TYPE_CHECKING, Protocol

from agent_contracts.tasks.sources import PluginResultSourceBinding
from app.application.agents.policy import agent_policy
from app.application.auth.task_identity_models import TaskWorkbenchExecutionGrant
from app.application.plugins.authorization import permits_tool_operation
from app.application.plugins.snapshots import decode_round_catalog
from app.application.tasks.errors import TaskAuthorizationDenied
from app.application.tasks.models import TaskRun
from app.application.tasks.tool_results import ToolResultLocation

if TYPE_CHECKING:
    from agent_contracts.plugins.models import PluginToolContribution
    from app.application.tasks.authorization import TaskKnowledgeAuthorization


def original_result_contribution(
    location: ToolResultLocation, *, binding: PluginResultSourceBinding | None = None,
) -> PluginToolContribution:
    """从原轮目录定位结果工具，提供来源绑定时同时核对原步骤与插件身份。"""
    document = location.round.tool_catalog_json
    if document is None and binding is None:
        raise TaskAuthorizationDenied("tool_result_original_catalog_missing")
    original = decode_round_catalog(document or "")
    contribution = next((item for item in original.plugins if item.spec.tool_ref == location.tool_ref), None)
    if binding is not None and (
        contribution is None or binding.task_ref != location.task_ref or binding.step_ref != location.step_ref
        or binding.tool_ref != location.tool_ref or binding.operation_id != location.operation_id
        or binding.plugin_id != contribution.plugin_id or binding.contract_ref != contribution.result_contract_ref
        or binding.binding_identity != contribution.binding_identity
    ):
        raise TaskAuthorizationDenied("plugin_result_source_identity_mismatch")
    if contribution is None:
        raise TaskAuthorizationDenied("tool_result_operation_missing")
    return contribution


def authorize_result_operation(
    run: TaskRun, location: ToolResultLocation, *, current_tool_refs: tuple[str, ...],
    current_scope_refs: tuple[str, ...], binding: PluginResultSourceBinding | None = None,
) -> str:
    """按原轮操作、受理上限和当前权限裁决结果读取。"""
    contribution = original_result_contribution(location, binding=binding)
    spec = contribution.spec
    # 历史读取只复核原轮上限与当前读权，不要求新任务再次授权对外发送。
    if (contribution.plugin_id == "lyra_web" and run.task_ref == location.task_ref
            and not run.metadata.get("web_selection_v1")):
        raise TaskAuthorizationDenied("web_selection_missing")
    policy = agent_policy(run.metadata)
    if policy is not None and not policy.allows_tool(
        spec.tool_ref, contribution.plugin_id if contribution.selection_required else None,
    ):
        raise TaskAuthorizationDenied("agent_tool_result_denied")
    if not any(item.operation_id == location.operation_id for item in spec.operations):
        raise TaskAuthorizationDenied("tool_result_operation_missing")
    metadata = dict(run.metadata)
    grant = location.round.execution_identity
    if isinstance(grant, TaskWorkbenchExecutionGrant):
        metadata["identity_ref"] = grant.identity_reference.model_dump(mode="json")
    arguments = {spec.selector: location.operation_id} if spec.selector is not None else {}
    if not permits_tool_operation(spec, arguments, metadata,
                                   current_tool_refs=current_tool_refs, current_scope_refs=current_scope_refs,
                                   required_authorization_refs=contribution.required_authorization_refs):
        raise TaskAuthorizationDenied("tool_result_operation_denied")
    return contribution.result_contract_ref


class ResultReadAuthorizationPort(Protocol):
    """执行期回读的窄授权端口，只返回可采用合同引用，不派发插件。"""

    async def authorize(self, run: TaskRun, location: ToolResultLocation) -> str:
        """复核当前执行身份以及原结果操作上限。"""
        ...


class ExecutionResultReadAuthorization:
    """通过已有执行身份生命周期核权，不使用前台缓存或重授予旧轮权限。"""

    def __init__(self, authorization: TaskKnowledgeAuthorization) -> None:
        """组合根注入当前身份解析器；没有动态降级授权。"""
        self._authorization = authorization

    async def authorize(self, run: TaskRun, location: ToolResultLocation) -> str:
        """当前轮执行身份控制本次读取，原轮身份只作为权限上限。"""
        current = await self._authorization.execution_context(run.owner, run.metadata, run.round.execution_identity)
        return authorize_result_operation(run, location, current_tool_refs=tuple(current.visible_tool_refs),
                                           current_scope_refs=tuple(current.effective_scope.scope_refs))
