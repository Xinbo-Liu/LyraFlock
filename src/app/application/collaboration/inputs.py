"""按任务版本解析显式输入。来源资料通过原有历史授权，模型和用户都不能直接填充前置结果。"""

import json
from hashlib import sha256

from pydantic import JsonValue, TypeAdapter

from agent_contracts.knowledge.context import KnowledgeScopeV1
from agent_contracts.tasks.outputs import DocumentReference
from agent_contracts.tasks.sources import TaskSourceBinding, unique_task_source_bindings
from app.application.agents.directory import AgentError
from app.application.agents.policy import AgentPolicy
from app.application.conversation.flow_state import MessageFlowContext
from app.application.conversation.message_options import MessageKnowledgeOptions
from app.application.tasks.authorization import task_owner
from app.application.tasks.errors import TaskAuthorizationDenied, TaskConflict, TaskNotFound
from app.application.tasks.history import TaskHistoryEntry
from app.application.tasks.models import TaskOwner, TaskRun, TaskState
from app.application.tasks.service import TaskService
from app.policies.assistant_output import validate_public_assistant_content_security
from app.schemas.collaboration import AdoptedResult, ResultVersion
from app.schemas.collaboration_message import BranchReceipt, CollaborationMessage

_DOCUMENTS = TypeAdapter(tuple[DocumentReference, ...])


async def check_source(tasks: TaskService, owner: TaskOwner, conversation: str, version: ResultVersion) -> TaskRun:
    """只允许从当前会话采用已授权的完成版本，拒绝缺少必需输入的历史成果。"""
    try:
        run = await tasks.get(owner, version.task_ref)
    except (TaskAuthorizationDenied, TaskConflict, TaskNotFound) as exc:
        raise AgentError("collaboration_input_unavailable", 403) from exc
    if (run.conversation_id != conversation or run.state != TaskState.COMPLETED
            or run.round.number != version.round_number or run.revision != version.revision):
        raise AgentError("collaboration_input_changed")
    if (receipt := run.receipt) and receipt.required_missing:
        raise AgentError("collaboration_input_unavailable", 403)
    return run


async def source_entry(
    tasks: TaskService, owner: TaskOwner, version: ResultVersion,
    options: MessageKnowledgeOptions | None, policy: AgentPolicy, *,
    scope: KnowledgeScopeV1 | None, allow_attachments: bool,
) -> TaskHistoryEntry:
    """派发与草稿都按接收角色的实际资料、附件和工具权限读取同一轮公开内容。"""
    try:
        entry = await tasks.history_entry(
            owner, version.task_ref, round_number=version.round_number, scope=scope,
            space_ref=None if options is None else options.space_ref,
            source_refs=() if options is None else options.source_refs,
            attachment_refs=None if allow_attachments else frozenset(), receiver=policy,
        )
        if entry is None or entry.state_only:
            raise AgentError("collaboration_input_unavailable", 403)
        validate_public_assistant_content_security(entry.text, "task_history")
    except (TaskAuthorizationDenied, TaskNotFound, TaskConflict, ValueError) as exc:
        raise AgentError("collaboration_input_unavailable", 403) from exc
    return entry


async def collect_inputs(
    tasks: TaskService, context: MessageFlowContext, request: CollaborationMessage, policy: AgentPolicy | None,
) -> tuple[BranchReceipt, list[JsonValue], tuple[TaskSourceBinding, ...]]:
    """仅采用指定的已授权完整结果。总长度超限交还用户缩小范围，绝不静默截断依据。"""
    owner = task_owner(context.trusted_context)
    options = context.knowledge_options
    history: list[JsonValue] = []
    lineage: dict[str, ResultVersion] = {}
    adopted: list[AdoptedResult] = []
    bindings: list[TaskSourceBinding] = []
    size = 0
    missing = dict.fromkeys(request.branch.missing_labels or request.branch.missing)
    if policy is None or policy.collaboration == "off":
        raise AgentError("collaboration_agent_denied", 403)
    for version in request.branch.sources:
        run = await check_source(tasks, owner, context.conversation_id, version)
        lineage[version.task_ref] = version
        if (receipt := run.receipt) is not None:
            for label in receipt.summary().omissions:
                missing[label] = None
            for earlier in receipt.lineage:
                if earlier.task_ref in lineage and lineage[earlier.task_ref] != earlier:
                    raise AgentError("collaboration_input_changed")
                lineage[earlier.task_ref] = earlier
        entry = await source_entry(tasks, owner, version, options, policy,
                                   scope=context.knowledge_scope, allow_attachments=context.allow_attachments)
        bindings.extend(entry.source_bindings)
        item: dict[str, JsonValue] = {"role": "assistant", "text": entry.text}
        if entry.documents:
            item["documents"] = _DOCUMENTS.dump_python(entry.documents, mode="json")
        encoded = json.dumps(item, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode()
        size += len(encoded)
        if size > 64 * 1024 or len(lineage) > 64 or len(missing) > 64:
            raise AgentError("collaboration_input_too_large", 422)
        history.append(item)
        adopted.append(AdoptedResult(**version.model_dump(), digest=sha256(encoded).hexdigest()))
    receipt = BranchReceipt(branch=request.branch, adopted=adopted, lineage=list(lineage.values()),
                            omissions=list(missing))
    return receipt, history, unique_task_source_bindings(tuple(bindings))
