"""会话提交到任务轮次的共用持久受理用例；调用方只提供已验证的身份及资料选择。"""

import json
from dataclasses import dataclass
from datetime import datetime

from pydantic import JsonValue

from agent_contracts.knowledge.context import KnowledgeScopeV1
from app.application.conversation.contracts import StoredConversation
from app.application.conversation.finalization import (
    AssistantResponseFinalizer,
    AssistantResponsePlan,
    DurableMessageCommitReceipt,
)
from app.application.conversation.idempotency import message_idempotency_request_hash
from app.application.tasks.errors import TaskConflict
from app.application.tasks.models import TaskMessageCommit, TaskOwner, TaskRun
from app.application.tasks.service import TaskService
from app.schemas.conversation import (
    AnswerTaskInteraction,
    ConversationMessageCreate,
    ConversationMessageData,
    ConversationMessageDisplay,
    DisplayCard,
    MessageFinishReason,
    NewTaskInteraction,
)


@dataclass(frozen=True, slots=True)
class TaskMessageAdmission:
    """已核原会话和身份的本次输入；派生正文不进入请求回执。"""

    owner: TaskOwner
    conversation: StoredConversation
    request: ConversationMessageCreate
    trace_id: str
    user_message_id: str
    accepted_at: datetime
    execution_ref: str
    idempotency_key_ref: str | None
    request_hash: str | None
    metadata: dict[str, JsonValue]
    scope: KnowledgeScopeV1 | None = None
    space_ref: str | None = None
    source_refs: tuple[str, ...] = ()


class TaskConversationInteraction:
    """正式聊天和评测共享事务受理、补答身份和固定轮次回执。"""

    def __init__(self, tasks: TaskService, finalizer: AssistantResponseFinalizer) -> None:
        """不持有另一份任务状态；执行与恢复完全归 TaskService。"""
        self.tasks, self.finalizer = tasks, finalizer

    async def execute(self, admission: TaskMessageAdmission, *,
                      commit_receipt: DurableMessageCommitReceipt | None = None) -> ConversationMessageData:
        """首次受理或原请求重放均从同一任务轮次生成固定消息关联。"""
        conversation, request, owner = admission.conversation, admission.request, admission.owner
        if conversation.authorization_space_ref != owner.namespace:
            raise TaskConflict("task_origin_owner_mismatch")
        message = TaskMessageCommit(
            conversation_id=conversation.conversation_id, message_id=admission.user_message_id,
            text=request.task_goal, created_at=admission.accepted_at, execution_ref=admission.execution_ref,
            trace_id=admission.trace_id,
            idempotency_key_ref=admission.idempotency_key_ref, request_hash=admission.request_hash)
        digest = admission.request_hash or message_idempotency_request_hash(request)
        if not isinstance(request.interaction, NewTaskInteraction):
            target = request.interaction
            current = await self.tasks.get(owner, target.task_ref)
            if current.conversation_id != conversation.conversation_id:
                raise TaskConflict("task_origin_conversation_mismatch")
            self._require_original_selection(admission, current)
            reply = target.answer if isinstance(target, AnswerTaskInteraction) else None
            answer = (reply.text if reply is not None and (reply.text.strip() or reply.selected_option_id)
                      else request.task_goal)
            receipt = await self.tasks.answer_input(
                owner, current.task_ref, round_number=target.round_number, answer=answer,
                expected_revision=target.expected_revision if isinstance(target, AnswerTaskInteraction) else None,
                question_step_ref=target.question_step_ref if isinstance(target, AnswerTaskInteraction) else None,
                request_key=admission.idempotency_key_ref or admission.user_message_id,
                request_digest=digest, message=message, attachment_refs=tuple(request.attachment_refs),
                selected_option_id=reply.selected_option_id if reply is not None else None)
            task_ref, round_number = receipt.task_ref, receipt.accepted_round_number
            message_id = receipt.user_message_id or admission.user_message_id
        else:
            new_target = request.interaction
            if new_target.origin_task_ref is not None:
                origin = await self.tasks.get(owner, new_target.origin_task_ref)
                if origin.conversation_id != conversation.conversation_id:
                    raise TaskConflict("task_origin_conversation_mismatch")
                admission.metadata["origin_task_ref"] = origin.task_ref
            run = await self.tasks.submit(
                owner, request_key=f"{conversation.conversation_id}:{admission.user_message_id}",
                goal=request.task_goal, metadata=admission.metadata, source_scope=admission.source_refs,
                request_digest=digest, message=message, model_profile=request.model_profile,
                expected_control_version=new_target.expected_control_version,
                selected_task_ref=new_target.selected_task_ref)
            task_ref, round_number, message_id = run.task_ref, 1, admission.user_message_id
        return await self.finalizer.commit(
            authorization_space_ref=owner.namespace, conversation_id=conversation.conversation_id,
            trace_id=admission.trace_id, plan=self.admitted(task_ref, round_number),
            expected_next_sequence=conversation.next_sequence, user_message_id=message_id,
            idempotency_key_ref=admission.idempotency_key_ref, idempotency_request_hash=admission.request_hash,
            execution_ref=admission.execution_ref, commit_receipt=commit_receipt)

    @staticmethod
    def admitted(task_ref: str, round_number: int) -> AssistantResponsePlan:
        """受理响应固定绑定原轮次，不随后台速度变化或复制最终结果。"""
        return AssistantResponsePlan(
            "任务已受理，可以订阅本轮生成草稿并查看最终结果。",
            display=ConversationMessageDisplay(cards=[DisplayCard(
                card_ref=f"{task_ref}_round_{round_number}", title="任务",
                text="查看本轮任务状态、结果和原资料引用。",
                task_ref=task_ref, task_round_number=round_number)]),
            tool_calls=(task_ref,), finish_reason=MessageFinishReason.TASK_HANDOFF)

    @staticmethod
    def _require_original_selection(admission: TaskMessageAdmission, run: TaskRun) -> None:
        """补答只恢复原范围，不能借新的选件扩权。"""
        if (admission.request.mcp is not None
                and tuple(admission.request.mcp.plugin_ids) != run.plugin_ids):
            raise TaskConflict("task_mcp_selection_changed")
        selection = admission.request.knowledge
        if selection is None:
            return
        original = run.knowledge
        scope = None if admission.scope is None else json.loads(admission.scope.canonical_bytes())
        # 续答只回传原空间时沿用原模式，不能将 Schema 的缺省 auto 当作用户改选。
        if (("mode" in selection.model_fields_set and selection.mode != original.mode)
                or run.source_scope != admission.source_refs
                or original.space_ref != admission.space_ref
                or original.scope_document != scope):
            raise TaskConflict("task_source_selection_changed")
