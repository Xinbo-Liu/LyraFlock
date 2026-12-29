"""聊天与独立任务共用的会话上下文准备；历史结论必须按新范围重新授权。"""

from datetime import datetime

from pydantic import JsonValue, TypeAdapter

from agent_contracts.tasks.outputs import DocumentReference
from agent_contracts.tasks.sources import TaskSourceBinding, unique_task_source_bindings
from app.application.agents.policy import AgentPolicy
from app.application.answers.settings import requested_agreements
from app.application.collaboration.inputs import collect_inputs
from app.application.conversation.attachments import AttachmentStore
from app.application.conversation.contracts import AsyncConversationQueryPort
from app.application.conversation.errors import ConversationServiceError
from app.application.conversation.flow_state import MessageFlowContext
from app.application.tasks.authorization import task_identity_reference, task_owner
from app.application.tasks.errors import (
    TaskAuthorizationDenied,
    TaskConflict,
    TaskDependencyUnavailable,
    TaskNotFound,
)
from app.application.tasks.history import TaskHistoryEntry
from app.application.tasks.materials import AttachmentSelection, KnowledgeSelection
from app.application.tasks.policy import TASK_POLICY
from app.application.tasks.service import TaskService
from app.domain.message_knowledge import MessageKnowledgeMode
from app.policies.assistant_output import validate_public_assistant_content_security
from app.schemas.collaboration_message import CollaborationMessage
from app.schemas.conversation import MessageRole, WorkbenchMessageCreate

_DOCUMENTS = TypeAdapter(tuple[DocumentReference, ...])
_SOURCE_BINDINGS = TypeAdapter(tuple[TaskSourceBinding, ...])


class ConversationTaskContextBuilder:
    """为新任务组装已核会话归属的历史、来源绑定和页面线索，交由受理用例使用。"""

    def __init__(self, tasks: TaskService, attachments: AttachmentStore | None = None, *,
                 queries: AsyncConversationQueryPort | None = None) -> None:
        """读取原会话历史，并从同一归属下的附件目录取得本轮选件名称。"""
        self._tasks = tasks
        self._attachments = attachments
        self._queries = queries

    async def build(self, context: MessageFlowContext, *, receiver: AgentPolicy | None = None) -> dict[str, JsonValue]:
        """收集新任务可用的历史与来源元数据。

        请求幂等摘要由原请求的规范字段计算，不包含这里派生的历史与来源正文。
        """
        history_entries: list[tuple[datetime, int, dict[str, JsonValue], tuple[TaskSourceBinding, ...]]] = []
        unavailable = False
        represented: set[tuple[str, int]] = set()
        user_messages = {
            message.message_id for message in context.conversation.messages if message.role is MessageRole.USER
        }
        options = context.knowledge_options
        selected_space = None if options is None else options.space_ref
        selected_sources = () if options is None else options.source_refs
        refs = context.attachment_refs
        # 目录与本次附加的文件都不授权从历史答复取回原件正文。
        selected_attachments: frozenset[str] = frozenset()
        owner = task_owner(context.trusted_context)
        checked: dict[tuple[str, int], TaskHistoryEntry | None] = {}

        async def history_entry(task_ref: str, round_number: int) -> TaskHistoryEntry | None:
            """按任务和轮次复用历史核验结果。候选目录不授予附件正文访问权。"""
            nonlocal unavailable
            if task_ref in context.isolated_tasks:
                return None
            key = task_ref, round_number
            if key not in checked:
                try:
                    entry = await self._tasks.history_entry(owner, task_ref, round_number=round_number,
                        scope=context.knowledge_scope, space_ref=selected_space, source_refs=selected_sources,
                        attachment_refs=selected_attachments, **({"receiver": receiver} if receiver else {}))
                    if entry is not None:
                        try:
                            validate_public_assistant_content_security(entry.text, "task_history")
                        except ValueError:
                            entry = None
                    checked[key] = entry
                except TaskDependencyUnavailable:
                    checked[key] = None
                    unavailable = True
                except (TaskAuthorizationDenied, TaskNotFound, TaskConflict):
                    checked[key] = None
            return checked[key]

        upload_question = (isinstance(context.request, WorkbenchMessageCreate)
                           and context.request.upload_question is not None)
        explicit = isinstance(context.request, CollaborationMessage)
        for previous_message in (() if upload_question or explicit else context.conversation.messages):
            if previous_message.message_id == context.user_message_id or not previous_message.content_text:
                continue
            text = previous_message.content_text
            bindings: tuple[TaskSourceBinding, ...] = ()
            record: dict[str, JsonValue] = {"role": previous_message.role.value, "text": text}
            if previous_message.role is MessageRole.ASSISTANT:
                card = next((item for item in previous_message.display.cards if item.task_ref), None)
                if card is not None and card.task_ref is not None:
                    assert card.task_round_number is not None
                    address = card.task_ref, card.task_round_number
                    represented.add(address)
                    previous = await history_entry(*address)
                    if previous is None:
                        continue
                    bindings = previous.source_bindings
                    record["text"] = previous.text
                    if previous.state_only:
                        record.update(role="history_status", status="task_state")
                    if previous.documents:
                        record["documents"] = _DOCUMENTS.dump_python(previous.documents, mode="json")
                else:
                    try:
                        validate_public_assistant_content_security(text, "task_history")
                    except ValueError:
                        continue
            elif previous_message.role is MessageRole.USER:
                record["source_message_id"] = previous_message.message_id
            history_entries.append(
                (
                    previous_message.created_at,
                    len(history_entries),
                    record,
                    bindings,
                )
            )
        # 消息只覆盖原轮；独立任务及未投影到消息的后续轮次仍按当前范围和权限补入。
        candidates = () if upload_question or explicit else await self._tasks.history_candidates(
            owner,
            context.conversation_id,
            excluded_rounds=tuple(sorted(represented)),
        )
        for run in candidates:
            previous = await history_entry(run.task_ref, run.round.number)
            if previous is None:
                continue
            if run.user_message_id not in user_messages:
                history_entries.append((run.created_at, len(history_entries), {"role": "user", "text": run.goal}, ()))
            history_entries.append(
                (
                    previous.updated_at,
                    len(history_entries),
                    {"role": "history_status" if previous.state_only else "assistant", "text": previous.text,
                     **({"status": "task_state"} if previous.state_only else {}),
                     **({"documents": _DOCUMENTS.dump_python(
                        previous.documents, mode="json")} if previous.documents else {})},
                    previous.source_bindings,
                )
            )
        # 同轮内容或宿主状态获权可读时保留原话；授权失败仍排除整组，独立用户陈述直接保留。
        excluded_inputs = {mid for mid, address in context.conversation.task_inputs.items()
                           if checked.get(address) is None}
        selected_entries = sorted(
            (entry for entry in history_entries if entry[2].get("source_message_id") not in excluded_inputs),
            key=lambda entry: (entry[0], entry[1]),
        )[-TASK_POLICY.history_messages :]
        history: list[JsonValue] = [entry[2] for entry in selected_entries]
        inherited = unique_task_source_bindings(tuple(binding for entry in selected_entries for binding in entry[3]))
        if (not upload_question and not explicit and self._queries is not None
                and (len(context.conversation.messages) >= TASK_POLICY.history_messages
                     or requested_agreements(context.request.task_goal))):
            candidates_for_recall = await self._queries.recall_user_agreements(
                authorization_space_ref=context.authorization_space_ref,
                conversation_id=context.conversation_id, query=context.request.task_goal,
            )
            sources = [source for source in candidates_for_recall if source.message_id != context.user_message_id]
            identities = {source.message_id for source in sources}
            # 按原消息身份去重；授权失败的整组约定也不能从短窗重新出现。
            history = [item for item in history if not (isinstance(item, dict)
                       and isinstance(ref := item.get("source_message_id"), str) and ref in identities)]
            recalled_bindings: list[TaskSourceBinding] = []
            for source in sources:
                origin = context.conversation.task_inputs.get(source.message_id)
                if origin is None and source.task_ref is not None:
                    origin = source.task_ref, 1
                if origin is not None:
                    previous = await history_entry(*origin)
                    if previous is None:
                        break  # 缺少任一版本的授权就不拼接这组旧约定。
                    recalled_bindings.extend(previous.source_bindings)
            else:
                recalled: list[JsonValue] = [
                    {"role": "user", "text": source.text, "source_message_id": source.message_id,
                     "agreement_sequence": source.sequence} for source in sources
                ]
                history = [*recalled, *history]
                inherited = unique_task_source_bindings((*recalled_bindings, *inherited))
        if unavailable:
            history.insert(0, {"role": "history_status", "status": "unavailable"})
        dispatch: dict[str, JsonValue] = {}
        if isinstance(context.request, CollaborationMessage):
            receipt, history, inherited = await collect_inputs(self._tasks, context, context.request, receiver)
            dispatch = {"collaboration": receipt.model_dump(mode="json"), "branch_claim": context.request.claim_ref,
                        "group_revision": context.request.expected_revision}
        metadata: dict[str, JsonValue] = {
            **dispatch,
            "identity_ref": task_identity_reference(context.trusted_context),
            "trace_id": context.trace_id,
            "conversation_id": context.conversation_id,
            "user_message_id": context.user_message_id,
            "goal": context.request.task_goal,
            "history": history,
            "inherited_bindings": _SOURCE_BINDINGS.dump_python(inherited, mode="json"),
            **KnowledgeSelection.requested(
                MessageKnowledgeMode.AUTO if options is None else options.mode, context.knowledge_scope, selected_space,
                selected=selected_sources, requested=tuple(context.request.knowledge.source_refs)
                if context.request.knowledge is not None else (),
            ),
        }
        if refs:
            # 目录、内容版本和本轮批准分别保存。版本摘要不发送给模型。
            versions: dict[str, str] = {}
            catalog: list[dict[str, JsonValue]] = []
            for reference in refs:
                entry: dict[str, JsonValue] = {"attachment_ref": reference, "available": False}
                if self._attachments is not None:
                    try:
                        file = await self._attachments.get(
                            task_owner(context.trusted_context), context.conversation_id, reference,
                        )
                    except ConversationServiceError:
                        pass
                    else:
                        if file.sha256 and file.state in {"ready", "attached"}:
                            versions[reference] = file.sha256
                        entry.update(filename=file.filename, media_type=file.media_type,
                                     available=file.state in {"ready", "attached"})
                catalog.append(entry)
            metadata = AttachmentSelection(
                offered=tuple(refs) if context.request.attachment_refs else (),
                recent=() if context.request.attachment_refs else tuple(refs),
                catalog=tuple(catalog), versions=tuple(versions.items()),
            ).store(metadata)
        metadata["mcp_plugin_ids"] = [] if context.request.mcp is None else list(context.request.mcp.plugin_ids)
        return metadata
