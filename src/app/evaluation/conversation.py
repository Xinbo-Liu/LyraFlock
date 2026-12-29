"""受理评测操作的会话适配；消息和任务生命周期全部复用正式应用用例。"""

import json
from collections.abc import Callable
from dataclasses import dataclass, replace
from datetime import datetime
from typing import Protocol

from pydantic import JsonValue

from agent_contracts.knowledge.context import KnowledgeCallerDeadlineV1
from agent_contracts.knowledge.primitives import KnowledgeContractError
from app.application.conversation.contracts import AsyncConversationOperationAdmissionPort, AsyncConversationStorePort
from app.application.conversation.errors import ConversationServiceError
from app.application.conversation.finalization import AssistantResponseFinalizer, DurableMessageCommitReceipt
from app.application.conversation.idempotency import MessageExecutionSuccessOutcome
from app.application.conversation.limits import ConversationServiceLimits
from app.application.conversation.message_actor import MessageActor
from app.application.conversation.message_use_case import ConversationMessageUseCase
from app.application.conversation.task_interaction import TaskConversationInteraction, TaskMessageAdmission
from app.application.conversation.task_projection import TaskMessageProjectionAccess
from app.application.request_governance import MessageRequestGovernorPort
from app.application.tasks.models import TaskRun
from app.application.tasks.ports import TaskStorePort
from app.application.tasks.service import TaskService
from app.evaluation.identity import EvaluationTaskAuthority
from app.schemas.conversation import ConversationMessageCreate, ConversationMessageData, ConversationMessageDisplay
from app.schemas.response import ErrorCode


class EvaluationConversationStorePort(AsyncConversationStorePort, AsyncConversationOperationAdmissionPort, Protocol):
    """完整会话存储加内部作业审计入口；生产 HTTP 不暴露作业创建。"""


@dataclass(frozen=True, slots=True)
class EvaluationConversationResources:
    """组合根管理的一组同库资源；没有评测专属任务表或执行器。"""

    conversations: EvaluationConversationStorePort
    tasks: TaskStorePort
    governor: MessageRequestGovernorPort


@dataclass(frozen=True, slots=True)
class EvaluationMessageContext:
    """原 operation 权威投影的消息身份；不是 TrustedContext 或用户凭据。"""

    actor: MessageActor


def evaluation_message_actor(context: EvaluationMessageContext) -> MessageActor:
    """只接受本执行路径的显式 operation 上下文。"""
    return context.actor


def narrow_evaluation_context(context: EvaluationMessageContext,
                              ceiling: tuple[str, ...] | None) -> EvaluationMessageContext:
    """保留原 owner 与回执分区，仅取会话 Scope 交集。"""
    if ceiling is None:
        return context
    return replace(context, actor=replace(context.actor,
        scope_refs=tuple(sorted(set(context.actor.scope_refs).intersection(ceiling)))))


class EvaluationConversationFlow:
    """固定候选的请求准备；新建、补答及完成交给共用交互用例。"""

    def __init__(self, store: AsyncConversationStorePort, tasks: TaskService,
                 finalizer: AssistantResponseFinalizer, authority: EvaluationTaskAuthority, space_ref: str) -> None:
        """保留受理资源，所有真实来源和授权仍由注入候选适配器提供。"""
        self.store, self.interaction, self.authority, self.space_ref = (
            store, TaskConversationInteraction(tasks, finalizer), authority, space_ref)

    async def execute(self, conversation_id: str, request: ConversationMessageCreate, trace_id: str, *,
                      trusted_context: EvaluationMessageContext, user_message_id: str,
                      idempotency_key_ref: str | None, idempotency_request_hash: str | None, execution_ref: str,
                      commit_receipt: DurableMessageCommitReceipt | None = None,
                      caller_deadline: KnowledgeCallerDeadlineV1 | None = None,
                      accepted_at: datetime | None = None) -> ConversationMessageData:
        """当前消息身份不能替换 operation；资料选择在作业受理时固定。"""
        if caller_deadline is None or (
                caller_deadline.expires_at > self.authority.deadline.expires_at
                or caller_deadline.deadline_boottime_ns > self.authority.deadline.deadline_boottime_ns):
            raise ConversationServiceError(ErrorCode.SERVICE_NOT_READY)
        await self.authority.current()
        stored = await self.store.get_conversation_context(
            authorization_space_ref=trusted_context.actor.authorization_space_ref,
            conversation_id=conversation_id, history_limit=0)
        if stored is None or accepted_at is None:
            raise ConversationServiceError(ErrorCode.CONVERSATION_NOT_FOUND)
        metadata: dict[str, JsonValue] = {
            "trace_id": trace_id, "conversation_id": conversation_id, "user_message_id": user_message_id,
            "goal": request.message_text, "knowledge_scope": json.loads(self.authority.scope.canonical_bytes()),
            "space_ref": self.space_ref, "evaluation_run_ref": self.authority.run_ref,
            "evaluation_target_digest": self.authority.target_digest,
            "evaluation_scenario_ref": self.authority.scenario_ref,
        }
        return await self.interaction.execute(TaskMessageAdmission(
            owner=self.authority.owner, conversation=stored.conversation, request=request, trace_id=trace_id,
            user_message_id=user_message_id, accepted_at=accepted_at, execution_ref=execution_ref,
            idempotency_key_ref=idempotency_key_ref, request_hash=idempotency_request_hash, metadata=metadata,
            scope=self.authority.scope, space_ref=self.space_ref, source_refs=self.authority.source_refs),
            commit_receipt=commit_receipt)


class EvaluationConversationService:
    """以评测作业身份收发会话消息，按已提交卡片读取授权任务轮次。"""

    def __init__(self, *, resources: EvaluationConversationResources, tasks: TaskService,
                 authority: EvaluationTaskAuthority, space_ref: str, new_ref: Callable[[str], str]) -> None:
        """正式消息用例持有真实 PostgreSQL 端口和同一最终提交器。"""
        self.store, self.tasks, self.authority = resources.conversations, tasks, authority
        self._projection_access = TaskMessageProjectionAccess(tasks)
        finalizer = AssistantResponseFinalizer(self.store, new_ref, authorize_projection=self._authorize_projection)
        flow = EvaluationConversationFlow(self.store, tasks, finalizer, authority, space_ref)
        self.messages = ConversationMessageUseCase(
            self.store, self.store, self.store, flow, new_ref, ConversationServiceLimits(),
            actor_for=evaluation_message_actor, narrow_context=narrow_evaluation_context, finalizer=finalizer)

    async def _authorize_projection(self, namespace: str, conversation_id: str,
                                    display: ConversationMessageDisplay) -> None:
        """诊断作业也在采用、重放原消息正文前重新核本作业和资料权限。"""
        if namespace != self.authority.owner.namespace:
            raise ConversationServiceError(ErrorCode.PERMISSION_DENIED)
        await self.authority.current()
        await self._projection_access.authorize(self.authority.owner, conversation_id, display)

    async def authorize_message_response(self, conversation_id: str, response: ConversationMessageData,
                                         *, trusted_context: EvaluationMessageContext) -> None:
        """持久提交事实不延续已撤销的作业或来源读取许可。"""
        if response.conversation_id != conversation_id:
            raise ConversationServiceError(ErrorCode.SERVICE_NOT_READY)
        await self._authorize_projection(trusted_context.actor.authorization_space_ref, conversation_id,
                                          response.display)

    async def prepare_message_execution(self, conversation_id: str, *,
                                        trusted_context: EvaluationMessageContext) -> EvaluationMessageContext:
        """读取当前操作主体，再按原会话 Scope 收窄本次消息。"""
        if trusted_context.actor.authorization_space_ref != self.authority.owner.namespace:
            raise ConversationServiceError(ErrorCode.PERMISSION_DENIED)
        current = await self.authority.current()
        current_context = narrow_evaluation_context(trusted_context, current.effective_scope_refs)
        narrowed = await self.messages.ensure_visible(conversation_id, trusted_context=current_context)
        self.authority.restrict_scope(narrowed.actor.scope_refs)
        return narrowed

    async def try_replay_completed_message(self, conversation_id: str, request: ConversationMessageCreate, *,
                                           trusted_context: EvaluationMessageContext) -> ConversationMessageData | None:
        """读取原完成事实；交付前由消息协调器核对当前作业和资料权限。"""
        await self.authority.current()
        return await self.messages.try_replay_completed(conversation_id, request, trusted_context=trusted_context)

    async def heartbeat_message_execution(self, conversation_id: str, request: ConversationMessageCreate, *,
                                          trusted_context: EvaluationMessageContext, execution_ref: str) -> bool:
        """续租原消息 execution；不能延长作业截止或签发新任务委托。"""
        await self.authority.current()
        return await self.messages.heartbeat(conversation_id, request, trusted_context=trusted_context,
                                             execution_ref=execution_ref)

    async def send_message(self, conversation_id: str, request: ConversationMessageCreate, trace_id: str, *,
                           trusted_context: EvaluationMessageContext, execution_ref: str,
                           report_execution_outcome: Callable[[MessageExecutionSuccessOutcome], None] | None = None,
                           commit_receipt: DurableMessageCommitReceipt | None = None,
                           caller_deadline: KnowledgeCallerDeadlineV1 | None = None) -> ConversationMessageData:
        """通过正式原子受理、幂等及最终提交链路推进用户轮次。"""
        response = await self.messages.send(conversation_id, request, trace_id, trusted_context=trusted_context,
            execution_ref=execution_ref, report_execution_outcome=report_execution_outcome,
            commit_receipt=commit_receipt, caller_deadline=caller_deadline)
        await self._authorize_projection(self.authority.owner.namespace, conversation_id, response.display)
        return response

    async def committed_round(self, response: ConversationMessageData) -> TaskRun:
        """从已提交卡片读取轮次正文，合入同轮预算和执行身份供评测使用。"""
        await self.authority.current()
        message = await self.store.get_message(authorization_space_ref=self.authority.owner.namespace,
            conversation_id=response.conversation_id, message_id=response.message_id)
        if message is None or message.display != response.display:
            raise ConversationServiceError(ErrorCode.SERVICE_NOT_READY)
        bindings = tuple((card.task_ref, card.task_round_number) for card in message.display.cards
                         if card.task_ref is not None and card.task_round_number is not None)
        if len(bindings) != 1:
            raise ConversationServiceError(ErrorCode.SERVICE_NOT_READY)
        task_ref, round_number = bindings[0]
        read = await self.tasks.read_round(self.authority.owner, task_ref, round_number)
        run, snapshot = read.current, read.snapshot
        if run.round.number != snapshot.round_number:
            raise KnowledgeContractError("evaluation_committed_round_mismatch")
        return run.model_copy(update={
            "state": snapshot.state, "result": snapshot.result,
            "question": snapshot.question, "question_options": snapshot.question_options,
            "question_step_ref": snapshot.question_step_ref, "reason": snapshot.reason,
        })
