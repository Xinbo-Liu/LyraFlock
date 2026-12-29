"""只读准备会话短窗、可信身份上限和资料选件；消息写入由任务受理事务拥有。"""

from dataclasses import replace
from datetime import datetime

from agent_contracts.knowledge.context import KnowledgeCallerDeadlineV1
from app.application.authorized_request_context import narrow_trusted_context_to_conversation_scope
from app.application.conversation.contracts import AsyncConversationQueryPort
from app.application.conversation.errors import conversation_not_found_error
from app.application.conversation.flow_state import MessageFlowContext
from app.application.conversation.knowledge_runtime import KnowledgeConversationRuntime
from app.application.conversation.knowledge_selection import resolve_knowledge_selection
from app.application.tasks.authorization import task_owner
from app.application.tasks.errors import TaskAuthorizationUnavailable
from app.application.tasks.foreground import is_parallel_root
from app.application.tasks.models import TaskAttachmentInput
from app.application.tasks.policy import TASK_POLICY
from app.application.tasks.service import TaskService
from app.schemas.collaboration_message import CollaborationMessage
from app.schemas.common import now_utc
from app.schemas.context import TrustedContext
from app.schemas.conversation import ConversationMessageCreate, NewTaskInteraction, WorkbenchMessageCreate
from app.schemas.message_knowledge import ConversationMessageKnowledge, attachment_knowledge_selection


class ConversationMessageContextService:
    """核对 owner 可见性与会话范围，在任务受理前准备不可变上下文。"""

    def __init__(
        self, query_store: AsyncConversationQueryPort, *, knowledge_runtime: KnowledgeConversationRuntime | None = None,
        tasks: TaskService | None = None,
    ) -> None:
        """注入有界会话读取和资料范围解析端口；这里不持有写入或模型能力。"""
        self._query_store = query_store
        self._knowledge_runtime = knowledge_runtime
        self._tasks = tasks

    async def begin(
        self,
        conversation_id: str,
        request: ConversationMessageCreate,
        trace_id: str,
        *,
        trusted_context: TrustedContext,
        caller_deadline: KnowledgeCallerDeadlineV1 | None = None,
        user_message_id: str,
        idempotency_key_ref: str | None,
        idempotency_request_hash: str | None,
        execution_ref: str,
        accepted_at: datetime | None = None,
    ) -> MessageFlowContext:
        """读取原会话和已收窄身份；首次消息与任务、新轮及回执由后续同一 PostgreSQL 异步事务提交。"""
        accepted_at = accepted_at if accepted_at is not None else now_utc()
        authorization_space_ref = trusted_context.authorization_space_ref
        upload_question = isinstance(request, WorkbenchMessageCreate) and request.upload_question is not None
        stored_context = await self._query_store.get_conversation_context(
            authorization_space_ref=authorization_space_ref,
            conversation_id=conversation_id,
            history_limit=TASK_POLICY.history_messages if isinstance(request.interaction, NewTaskInteraction) else 0,
            include_task_inputs=not upload_question,
        )
        if stored_context is None:
            raise conversation_not_found_error()
        conversation = stored_context.conversation
        trusted_context = narrow_trusted_context_to_conversation_scope(trusted_context, conversation.scope_ceiling_refs)
        isolated_tasks = frozenset[str]()
        if (self._tasks is not None and trusted_context.identity_source == "workbench"
                and isinstance(request.interaction, NewTaskInteraction) and not upload_question):
            # 读取安全的活动任务引用。受理快照固定后，另一个任务即便恰好结束也不能把结果混进来。
            active = await self._tasks.list(
                task_owner(trusted_context), 101, conversation_id=conversation_id, active_only=True,
            )
            parallel = isinstance(request, WorkbenchMessageCreate) and request.parallel
            isolated_tasks = frozenset(item.task_ref for item in active if parallel or is_parallel_root(item))
        standalone_inputs: tuple[TaskAttachmentInput, ...] = ()
        if (self._tasks is not None and not isinstance(request, CollaborationMessage)
                and not isolated_tasks and not request.attachment_refs
                and isinstance(request.interaction, NewTaskInteraction)
                and not upload_question):
            standalone_inputs = await self._tasks.recent_standalone_inputs(task_owner(trusted_context), conversation_id)
        return MessageFlowContext(
            authorization_space_ref=authorization_space_ref,
            conversation_id=conversation_id,
            request=request,
            trace_id=trace_id,
            trusted_context=trusted_context,
            conversation=conversation,
            user_message_id=user_message_id,
            accepted_at=accepted_at,
            idempotency_key_ref=idempotency_key_ref,
            idempotency_request_hash=idempotency_request_hash,
            execution_ref=execution_ref,
            caller_deadline=caller_deadline,
            standalone_inputs=standalone_inputs,
            isolated_tasks=isolated_tasks,
        )

    async def resolve_knowledge_selection(
        self, context: MessageFlowContext, *, upload_selection: ConversationMessageKnowledge | None = None,
    ) -> MessageFlowContext:
        """按同一短窗附件选择冻结本轮空间；附件仅在显式选库时联用知识资料。"""
        if context.knowledge_options is not None:
            return context
        if not isinstance(context.request.interaction, NewTaskInteraction) and context.request.knowledge is None:
            # 补答由原任务核权并继续原范围，不读取或替换今天的默认空间。
            return context
        try:
            options = await resolve_knowledge_selection(
                self._knowledge_runtime, upload_selection or attachment_knowledge_selection(
                    context.request.knowledge, context.attachment_refs),
                context=context.trusted_context, preferred_scope=context.conversation.knowledge_scope,
                deadline=context.caller_deadline)
        except TaskAuthorizationUnavailable:
            return replace(context, knowledge_service_unavailable=True)
        return replace(context, knowledge_options=options)
