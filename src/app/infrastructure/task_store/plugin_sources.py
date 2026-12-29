"""插件来源原轮绑定和跨任务回读的存储复核；不读取当前插件状态或授予工具权限。"""

from agent_contracts.tasks.models import TaskObservation
from agent_contracts.tasks.sources import PluginResultSourceBinding, TaskSourceBinding
from app.application.tasks.models import ExecutionRound, TaskRun, TaskStep
from app.application.tasks.result_authorization import original_result_contribution
from app.application.tasks.result_evidence import result_source_binding
from app.application.tasks.tool_results import ToolResultLocation
from app.infrastructure.postgres import PostgresTransaction
from app.infrastructure.task_metadata_sql import TASK_CONVERSATION_SQL
from app.infrastructure.task_store.rows import load_task_json_object, step_from_row


async def validate_plugin_sources(connection: PostgresTransaction, run: TaskRun, step: TaskStep,
                                  observation: TaskObservation | None, round: ExecutionRound,
                                  inherited_bindings: tuple[TaskSourceBinding, ...]) -> TaskStep | None:
    """原结果核对原轮实际调用；历史读取按原归属、会话和受理继承集合定位唯一旧步骤。"""
    if observation is None:
        return None
    binding = result_source_binding(observation)
    if binding is not None:
        location = ToolResultLocation(task_ref=step.task_ref, step_ref=step.step_ref, round=round,
            tool_ref=observation.tool_ref, operation_id=binding.operation_id)
        spec = original_result_contribution(location, binding=binding).spec
        call = load_task_json_object(step.input_json, field_name="plugin_result.input", canonical=False)
        arguments = call.get("arguments")
        operation = spec.selected_operation(arguments) if isinstance(arguments, dict) else None
        if operation is None or operation.operation_id != binding.operation_id:
            raise ValueError("插件结果不属于原调用操作")
    if observation.reread_of is None:
        return None
    bindings = tuple(item for item in observation.source_bindings if isinstance(item, PluginResultSourceBinding))
    if not bindings and "result_page" not in observation.data:
        return None
    if len(bindings) != 1:
        raise ValueError("插件来源页绑定非法")
    source = bindings[0]
    if source.task_ref == run.task_ref:
        return None
    if source not in inherited_bindings:
        raise ValueError("插件历史来源未在受理时继承")
    row = await connection.fetch_one(
        "SELECT s.* FROM agent_task_steps s JOIN agent_tasks t ON t.task_ref=s.task_ref "
        "WHERE s.task_ref=%s AND s.step_ref=%s AND t.owner_source=%s AND t.owner_namespace=%s "
        f"AND t.principal_id=%s AND ({TASK_CONVERSATION_SQL})=%s",
        (source.task_ref, source.step_ref, run.owner.source, run.owner.namespace, run.owner.principal_id,
         run.conversation_id))
    if row is None:
        raise ValueError("插件历史来源归属或会话不一致")
    original = step_from_row(row)
    if original.updated_at > run.created_at:
        raise ValueError("插件历史来源晚于任务受理")
    return original
