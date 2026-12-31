"""会话交互受理与轮次展示；模型执行、补答和恢复共用唯一任务核心。"""

from dataclasses import replace
from datetime import datetime

from agent_contracts.knowledge.context import KnowledgeCallerDeadlineV1
from app.application.agents.directory import AgentDirectoryPort, AgentError
from app.application.agents.policy import bind_agent
from app.application.conversation.context_flow import ConversationMessageContextService
from app.application.conversation.contracts import MessageProjectionRecovery
from app.application.conversation.errors import ConversationServiceError
from app.application.conversation.finalization import (
    AssistantResponseFinalizer,
    DurableMessageCommitReceipt,
)
from app.application.conversation.task_context import ConversationTaskContextBuilder
from app.application.conversation.task_interaction import TaskConversationInteraction, TaskMessageAdmission
from app.application.tasks.authorization import TaskKnowledgeAuthorization, task_owner
from app.application.tasks.errors import TaskConflict
from app.application.tasks.service import TaskService
from app.domain.message_knowledge import MessageKnowledgeMode
from app.schemas.context import TrustedContext
from app.schemas.conversation import (
    ConversationMessageCreate,
    ConversationMessageData,
    NewTaskInteraction,
    WorkbenchMessageCreate,
)
from app.schemas.message_knowledge import ConversationMessageKnowledge
from app.schemas.response import ErrorCode


class ConversationTaskFlow:
    """准备会话授权后原子受理交互；消息回答绑定固定任务轮次，交付时重新核验来源权限。"""

    def __init__(
        self,
        context_service: ConversationMessageContextService,
        finalizer: AssistantResponseFinalizer,
        tasks: TaskService | None,
        authorization: TaskKnowledgeAuthorization | None,
        task_context: ConversationTaskContextBuilder | None,
        *, directory: AgentDirectoryPort | None,
    ) -> None:
        """接收应用用例，不创建数据库、模型或另一套执行器。"""
        self._task_context = task_context
        self._directory = directory
        self._context_service, self._finalizer, self._tasks, self._authorization = (
            context_service,
            finalizer,
            tasks,
            authorization,
        )

    async def recover_task_projection(
        self, recovery: MessageProjectionRecovery, trusted_context: TrustedContext,
    ) -> None:
        """原键恢复只读固定任务轮并重新授权，不受理输入、不等待或唤醒模型。"""
        if self._tasks is None or self._authorization is None:
            raise ConversationServiceError(ErrorCode.SERVICE_NOT_READY)
        owner = task_owner(trusted_context)
        if owner.namespace != recovery.authorization_space_ref:
            raise TaskConflict("task_origin_owner_mismatch")
        self._authorization.bind(trusted_context)
        binding = await self._tasks.message_round(
            owner, recovery.conversation_id, recovery.user_message_id, recovery.request_hash,
            recovery.idempotency_key_ref)
        if binding is None:
            raise ConversationServiceError(ErrorCode.TASK_NOT_FOUND)
        await self._finalizer.recover_task_projection(
            recovery, TaskConversationInteraction.admitted(*binding),
            trace_id=trusted_context.trace_id)

    async def execute(
        self,
        conversation_id: str,
        request: ConversationMessageCreate,
        trace_id: str,
        *,
        trusted_context: TrustedContext,
        user_message_id: str,
        idempotency_key_ref: str | None,
        idempotency_request_hash: str | None,
        execution_ref: str,
        commit_receipt: DurableMessageCommitReceipt | None = None,
        caller_deadline: KnowledgeCallerDeadlineV1 | None = None,
        accepted_at: datetime | None = None,
    ) -> ConversationMessageData:
        """消息和任务先同事务受理；断连重试重放原绑定，持久受理后立即返回且断连不取消后台任务。"""
        if self._tasks is None or self._authorization is None or self._task_context is None:
            raise ConversationServiceError(ErrorCode.SERVICE_NOT_READY)
        context = await self._context_service.begin(
            conversation_id,
            request,
            trace_id,
            trusted_context=trusted_context,
            user_message_id=user_message_id,
            idempotency_key_ref=idempotency_key_ref,
            idempotency_request_hash=idempotency_request_hash,
            execution_ref=execution_ref,
            caller_deadline=caller_deadline,
            accepted_at=accepted_at,
        )
        policy = None
        if isinstance(request, WorkbenchMessageCreate) and isinstance(request.interaction, NewTaskInteraction):
            policy = await bind_agent(self._directory, context.trusted_context, request)
            if policy is not None:
                if "knowledge" in policy.capabilities and self._authorization.runtime is None:
                    raise AgentError("agent_knowledge_unavailable", 503)
                resolved = policy.restrict_knowledge(request.knowledge)
                if resolved != request.knowledge:
                    request = request.model_copy(update={"knowledge": resolved})
                context = replace(context, request=request, allow_attachments=policy.allows_tool("attachment.read"))
        targets = None
        if isinstance(request, WorkbenchMessageCreate) and request.upload_question is not None:
            targets = await self._authorization.bind_uploads(
                context.trusted_context, tuple(request.upload_question.operation_refs),
            )
            selection = ConversationMessageKnowledge(
                mode=MessageKnowledgeMode.REQUIRED, space_ref=targets.space_ref, source_refs=list(targets.source_refs),
            )
            if policy is not None:
                policy.restrict_knowledge(selection)
            context = await self._context_service.resolve_knowledge_selection(context, upload_selection=selection)
        else:
            context = await self._context_service.resolve_knowledge_selection(context)
        if context.knowledge_service_unavailable:
            raise ConversationServiceError(
                ErrorCode.SERVICE_NOT_READY, details={"reason": "knowledge_source_scope_unavailable"}
            )
        self._authorization.bind(context.trusted_context)
        options = context.knowledge_options
        metadata = (await self._task_context.build(context, **({"receiver": policy} if policy else {}))
                    if isinstance(request.interaction, NewTaskInteraction) else {})
        if isinstance(request, WorkbenchMessageCreate) and request.web is not None:
            if context.trusted_context.identity_source != "workbench":
                raise AgentError("web_unavailable", 403)
            metadata["web_choice"] = request.web.model_dump(mode="json")
        if isinstance(request, WorkbenchMessageCreate) and request.parallel:
            if self._directory is None or context.trusted_context.identity_source != "workbench":
                raise AgentError("parallel_unavailable", 403)
            metadata["parallel"] = True
        if policy is not None:
            metadata["agent"] = policy.model_dump(mode="json")
        if isinstance(request, WorkbenchMessageCreate) and request.agent_revision is not None:
            metadata["agent_revision"] = request.agent_revision
        if targets is not None:
            metadata["upload_question"] = targets.model_dump(mode="json")
        return await TaskConversationInteraction(self._tasks, self._finalizer).execute(
            TaskMessageAdmission(
                owner=task_owner(context.trusted_context),
                conversation=context.conversation,
                request=request,
                trace_id=trace_id,
                user_message_id=user_message_id,
                accepted_at=context.accepted_at,
                execution_ref=execution_ref,
                idempotency_key_ref=idempotency_key_ref,
                request_hash=idempotency_request_hash,
                metadata=metadata,
                scope=context.knowledge_scope,
                space_ref=None if options is None else options.space_ref,
                source_refs=() if options is None else options.source_refs,
            ),
            commit_receipt=commit_receipt,
        )
