"""消息公共用例接受显式操作上下文；PostgreSQL 恢复真实执行，不构造 TrustedContext 或 token。"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from dataclasses import dataclass, replace
from datetime import datetime, timedelta
from uuid import uuid4

import pytest

from agent_contracts.knowledge.context import KnowledgeCallerDeadlineV1
from app.application.conversation.contracts import (
    AsyncConversationStorePort,
    MessageProjectionRecovery,
    StoredConversation,
    StoredMessage,
)
from app.application.conversation.errors import ConversationServiceError
from app.application.conversation.finalization import (
    AssistantResponseFinalizer,
    AssistantResponsePlan,
    DurableMessageCommitReceipt,
)
from app.application.conversation.idempotency import (
    MESSAGE_SEND_IDEMPOTENCY_OPERATION,
    MessageExecutionSuccessOutcome,
    message_idempotency_request_hash,
    message_scoped_idempotency_key_ref,
)
from app.application.conversation.limits import ConversationServiceLimits
from app.application.conversation.memory_store import InMemoryConversationStore
from app.application.conversation.message_actor import MessageActor
from app.application.conversation.message_execution import MessageExecutionConfig, MessageExecutionCoordinator
from app.application.conversation.message_use_case import ConversationMessageUseCase
from app.application.request_governance import (
    InMemoryRequestGovernanceStore,
    LocalRequestGovernanceConfig,
    LocalRequestGovernor,
)
from app.infrastructure.async_io import InlineBlockingIoRunner
from app.infrastructure.conversation_store.store import PostgresConversationStore
from app.infrastructure.memory_store_adapters import AsyncRequestGovernanceStoreAdapter
from app.infrastructure.postgres import PostgresDatabase
from app.schemas.common import now_utc
from app.schemas.conversation import (
    ConversationMessageCreate,
    ConversationMessageData,
    MessageFinishReason,
    MessageRole,
)
from app.schemas.response import ErrorCode
from tests.business_audit_test_support import WorkbenchConversationOwner
from tests.unit.conversation.conversation_api_test_support import (
    _add_test_conversation,
    _async_test_store,
    _postgres_store,
)
from tests.unit.conversation.conversation_api_test_support import (
    postgres_conversation_context as postgres_conversation_context,
)

_OWNER = WorkbenchConversationOwner("principal_operation_message_test")
_CONVERSATION = "conv_operation_message_test"


@dataclass(frozen=True)
class _AcceptedOperationContext:
    """外部操作授权的测试投影；没有 HTTP credential、session、组织或登录属性。"""

    actor: MessageActor
    operation_ref: str = "operation_message_test"


def _actor(context: _AcceptedOperationContext) -> MessageActor:
    return context.actor


def _narrow(context: _AcceptedOperationContext, ceiling: tuple[str, ...] | None) -> _AcceptedOperationContext:
    refs = (
        context.actor.scope_refs
        if ceiling is None
        else tuple(sorted(set(context.actor.scope_refs).intersection(ceiling)))
    )
    return replace(context, actor=replace(context.actor, scope_refs=refs))


def _new_ref(prefix: str) -> str:
    return f"{prefix}_{uuid4().hex}"


class _Flow:
    """任务交互是本节点的外部依赖；消息绑定、prepared 计划和助手最终事务使用原 Store。"""

    def __init__(self, store: AsyncConversationStorePort, finalizer: AssistantResponseFinalizer) -> None:
        self.store, self.finalizer = (store, finalizer)
        self.calls = 0
        self.deadline: KnowledgeCallerDeadlineV1 | None = None
        self.context: _AcceptedOperationContext | None = None

    async def execute(
        self,
        conversation_id: str,
        request: ConversationMessageCreate,
        trace_id: str,
        *,
        trusted_context: _AcceptedOperationContext,
        user_message_id: str,
        idempotency_key_ref: str | None,
        idempotency_request_hash: str | None,
        execution_ref: str,
        commit_receipt: DurableMessageCommitReceipt | None = None,
        caller_deadline: KnowledgeCallerDeadlineV1 | None = None,
        accepted_at: datetime | None = None,
    ) -> ConversationMessageData:
        self.calls += 1
        self.context, self.deadline = (trusted_context, caller_deadline)
        owner = trusted_context.actor.authorization_space_ref
        original = await self.store.get_conversation_context(
            authorization_space_ref=owner, conversation_id=conversation_id, history_limit=0
        )
        assert original is not None and accepted_at is not None
        await self.store.append_user_message_and_bind_idempotency(
            authorization_space_ref=owner,
            conversation_id=conversation_id,
            message=StoredMessage(
                user_message_id,
                MessageRole.USER,
                accepted_at,
                MessageFinishReason.COMPLETED,
                content_text=request.message_text,
            ),
            operation=MESSAGE_SEND_IDEMPOTENCY_OPERATION,
            idempotency_key_ref=idempotency_key_ref,
            request_hash=idempotency_request_hash,
            execution_ref=execution_ref,
        )
        return await self.finalizer.commit(
            authorization_space_ref=owner,
            conversation_id=conversation_id,
            trace_id=trace_id,
            plan=AssistantResponsePlan("任务已完成。"),
            execution_ref=execution_ref,
            user_message_id=user_message_id,
            idempotency_key_ref=idempotency_key_ref,
            idempotency_request_hash=idempotency_request_hash,
            expected_next_sequence=original.conversation.next_sequence,
            commit_receipt=commit_receipt,
        )


class _OperationService:
    """测试入口仅转交同消息用例，不另建重试、幂等或恢复状态机。"""

    def __init__(self, messages: ConversationMessageUseCase[_AcceptedOperationContext]) -> None:
        self.messages = messages
        self.authorized_responses: list[tuple[ConversationMessageData, _AcceptedOperationContext]] = []

    async def prepare_message_execution(
        self, conversation_id: str, *, trusted_context: _AcceptedOperationContext
    ) -> _AcceptedOperationContext:
        return await self.messages.ensure_visible(conversation_id, trusted_context=trusted_context)

    async def try_replay_completed_message(
        self, conversation_id: str, request: ConversationMessageCreate, *, trusted_context: _AcceptedOperationContext
    ) -> ConversationMessageData | None:
        return await self.messages.try_replay_completed(conversation_id, request, trusted_context=trusted_context)

    async def heartbeat_message_execution(
        self,
        conversation_id: str,
        request: ConversationMessageCreate,
        *,
        trusted_context: _AcceptedOperationContext,
        execution_ref: str,
    ) -> bool:
        return await self.messages.heartbeat(
            conversation_id, request, trusted_context=trusted_context, execution_ref=execution_ref
        )

    async def authorize_message_response(
        self, conversation_id: str, response: ConversationMessageData, *, trusted_context: _AcceptedOperationContext
    ) -> None:
        """交付前按当前操作身份重新核对会话 owner 与 Scope 上限。"""
        if response.conversation_id != conversation_id:
            raise ConversationServiceError(ErrorCode.SERVICE_NOT_READY)
        current_context = await self.messages.ensure_visible(conversation_id, trusted_context=trusted_context)
        self.authorized_responses.append((response, current_context))

    async def send_message(
        self,
        conversation_id: str,
        request: ConversationMessageCreate,
        trace_id: str,
        *,
        trusted_context: _AcceptedOperationContext,
        execution_ref: str,
        report_execution_outcome: Callable[[MessageExecutionSuccessOutcome], None] | None = None,
        commit_receipt: DurableMessageCommitReceipt | None = None,
        caller_deadline: KnowledgeCallerDeadlineV1 | None = None,
    ) -> ConversationMessageData:
        return await self.messages.send(
            conversation_id,
            request,
            trace_id,
            trusted_context=trusted_context,
            execution_ref=execution_ref,
            report_execution_outcome=report_execution_outcome,
            commit_receipt=commit_receipt,
            caller_deadline=caller_deadline,
        )


class _World:
    def __init__(
        self,
        store: AsyncConversationStorePort,
        *,
        create: bool = True,
        recover_task_projection: Callable[[MessageProjectionRecovery, _AcceptedOperationContext], Awaitable[None]]
        | None = None,
    ) -> None:
        self.store = store
        self.create = create
        finalizer = AssistantResponseFinalizer(self.store, _new_ref)
        self.flow = _Flow(self.store, finalizer)
        self.messages = ConversationMessageUseCase(
            self.store,
            self.store,
            self.store,
            self.flow,
            _new_ref,
            ConversationServiceLimits(),
            actor_for=_actor,
            narrow_context=_narrow,
            finalizer=finalizer,
            recover_task_projection=recover_task_projection,
        )
        self.now = now_utc()
        governor = LocalRequestGovernor(
            LocalRequestGovernanceConfig(
                message_account_rate_limit_per_minute=60,
                message_conversation_rate_limit_per_minute=20,
                message_rate_window_seconds=60,
                message_global_concurrency_limit=4,
                message_conversation_concurrency_limit=1,
            ),
            AsyncRequestGovernanceStoreAdapter(InMemoryRequestGovernanceStore(), InlineBlockingIoRunner()),
        )
        self.service = _OperationService(self.messages)
        self.coordinator = MessageExecutionCoordinator(
            self.service, governor, MessageExecutionConfig(clock=lambda: (self.now, 1000000000)), actor_for=_actor
        )
        self.context = _AcceptedOperationContext(
            MessageActor(str(_OWNER), "evaluation_operation_one", ("scope:read", "scope:write"), "evaluation_one")
        )
        self.request = ConversationMessageCreate(message_text="按原问题继续", idempotency_key_ref="operation_turn_one")

    async def astart(self) -> None:
        """持久恢复在当前事件循环核对数据库，新会话写入所选存储。"""
        if isinstance(self.store, PostgresConversationStore):
            await self.store.database.astart()
            await self.store.astart()
        if self.create:
            await _add_test_conversation(
                self.store,
                StoredConversation(
                    _CONVERSATION,
                    _OWNER,
                    "context_operation_message",
                    "context_hash_operation_message",
                    "audit_operation_message",
                    scope_ceiling_refs=("scope:read",),
                ),
            )

    async def send(self, deadline: KnowledgeCallerDeadlineV1 | None = None) -> ConversationMessageData:
        return await self.coordinator.execute(
            conversation_id=_CONVERSATION,
            request=self.request,
            trace_id="trace_operation_message",
            trusted_context=self.context,
            caller_deadline=deadline,
        )


@pytest.mark.integration
@pytest.mark.parametrize("recover_via", ("send", "submission"))
async def test_operation_context_recovers_prepared_postgres_plan_without_http_identity(
    monkeypatch: pytest.MonkeyPatch, recover_via: str, postgres_conversation_context: PostgresDatabase,
) -> None:
    """prepared 已存而最终事务故障后，新服务实例只采用原计划并完成回放，不再次受理或执行。"""

    first = _World(_postgres_store(postgres_conversation_context))
    await first.astart()

    async def fail_commit(**_kwargs: object) -> None:
        raise OSError("injected before final commit")

    with monkeypatch.context() as fault:
        fault.setattr(first.store, "append_assistant_message_and_complete_idempotency", fail_commit)
        with pytest.raises(OSError, match="injected"):
            await first.send()
    assert first.flow.calls == 1
    assert first.flow.context is not None
    assert first.flow.context.actor.scope_refs == ("scope:read",)
    original = await first.store.get_pending_message_finalization(
        authorization_space_ref=str(_OWNER), conversation_id=_CONVERSATION
    )
    assert original is not None
    recovered = _World(_postgres_store(postgres_conversation_context), create=False)
    await recovered.astart()
    if recover_via == "submission":
        assert recovered.request.idempotency_key_ref is not None
        submission = await recovered.messages.read_submission(
            _CONVERSATION, recovered.request.idempotency_key_ref, trusted_context=recovered.context
        )
        assert submission is not None
    result = await recovered.send()
    assert result.message_id == original.expected_assistant_message_id
    assert await recovered.send() == result
    assert recovered.flow.calls == 0
    assert [authorized for authorized, _context in recovered.service.authorized_responses] == [result, result]
    assert all(
        (
            context.actor.scope_refs == ("scope:read",) and context.actor.authorization_space_ref == str(_OWNER)
            for _authorized, context in recovered.service.authorized_responses
        )
    )
    history = await recovered.store.get_conversation_context(
        authorization_space_ref=str(_OWNER), conversation_id=_CONVERSATION, history_limit=10
    )
    assert history is not None
    assert [item.role for item in history.conversation.messages] == [MessageRole.USER, MessageRole.ASSISTANT]
    other = replace(
        recovered.context, actor=replace(recovered.context.actor, idempotency_scope_ref="evaluation_operation_two")
    )
    assert (
        await recovered.messages.try_replay_completed(_CONVERSATION, recovered.request, trusted_context=other)
        is None
    )


@pytest.mark.integration
async def test_operation_submission_projection_callback_receives_narrowed_context_without_http_identity(
    monkeypatch: pytest.MonkeyPatch, postgres_conversation_context: PostgresDatabase,
) -> None:
    """未形成 prepared 的原受理可回调领域恢复；操作身份无需登录属性，也不能由回调假定完成。"""

    first = _World(_postgres_store(postgres_conversation_context))
    await first.astart()

    async def fail_before_prepare(**_kwargs: object) -> ConversationMessageData:
        raise OSError("injected before projection preparation")

    with monkeypatch.context() as fault:
        fault.setattr(first.flow.finalizer, "commit", fail_before_prepare)
        with pytest.raises(OSError, match="injected before projection preparation"):
            await first.send()
    assert first.flow.calls == 1
    assert (
        await first.store.get_pending_message_finalization(
            authorization_space_ref=str(_OWNER), conversation_id=_CONVERSATION
        )
        is None
    )
    assert first.request.idempotency_key_ref is not None
    storage_key = message_scoped_idempotency_key_ref(
        first.context.actor.idempotency_scope_ref, first.request.idempotency_key_ref
    )
    original = await first.store.read_message_projection_recovery(
        authorization_space_ref=str(_OWNER), conversation_id=_CONVERSATION, idempotency_key_ref=storage_key
    )
    assert original is not None and original.request_hash == message_idempotency_request_hash(first.request)
    observed: list[tuple[MessageProjectionRecovery, _AcceptedOperationContext]] = []

    async def observe_recovery(recovery: MessageProjectionRecovery, context: _AcceptedOperationContext) -> None:
        """记录领域回调入参；没有真实领域投影时不写 prepared、不伪装提交完成。"""
        observed.append((recovery, context))

    recovered = _World(
        _postgres_store(postgres_conversation_context), create=False, recover_task_projection=observe_recovery,
    )
    await recovered.astart()
    submission = await recovered.messages.read_submission(
        _CONVERSATION, first.request.idempotency_key_ref, trusted_context=recovered.context
    )
    assert observed == [(original, _narrow(recovered.context, ("scope:read",)))]
    assert submission is not None and submission.status == "failed"
    assert submission.user_message_id == original.user_message_id and submission.assistant_message_id is None
    assert recovered.flow.calls == 0 and recovered.service.authorized_responses == []
    history = await recovered.store.get_conversation_context(
        authorization_space_ref=str(_OWNER), conversation_id=_CONVERSATION, history_limit=10
    )
    assert history is not None
    assert [(item.message_id, item.role) for item in history.conversation.messages] == [
        (original.user_message_id, MessageRole.USER)
    ]
    other = replace(
        recovered.context, actor=replace(recovered.context.actor, idempotency_scope_ref="evaluation_operation_two")
    )
    assert (
        await recovered.messages.read_submission(
            _CONVERSATION, first.request.idempotency_key_ref, trusted_context=other
        )
        is None
    )
    assert len(observed) == 1


@pytest.mark.parametrize("fault", ("owner", "scope", "idempotency_scope"))
async def test_message_narrowing_cannot_change_owner_or_expand_scope(fault: str) -> None:
    """收窄回调不是新身份权威；不正确的适配在任何预占、模型或用户消息之前失败。"""

    world = _World(_async_test_store(InMemoryConversationStore()))
    await world.astart()

    def invalid(context: _AcceptedOperationContext, _ceiling: tuple[str, ...] | None) -> _AcceptedOperationContext:
        correct = _narrow(context, _ceiling)
        if fault == "scope":
            return context
        invalid_actor = (
            replace(correct.actor, authorization_space_ref="changed_identity")
            if fault == "owner"
            else replace(correct.actor, idempotency_scope_ref="changed_identity")
        )
        return replace(correct, actor=invalid_actor)

    world.messages._narrow_context = invalid
    with pytest.raises(ValueError, match="收窄"):
        await world.send()
    assert world.flow.calls == 0


@pytest.mark.parametrize("clock", ("utc", "boottime", "expired"))
async def test_operation_message_consumes_both_original_deadlines(clock: str) -> None:
    """外层操作的 UTC 或 BOOTTIME 任一更早截止都不能被公共消息默认预算延长。"""

    world = _World(_async_test_store(InMemoryConversationStore()))
    await world.astart()
    deadline = KnowledgeCallerDeadlineV1(
        world.now + timedelta(seconds=0 if clock == "expired" else 1 if clock == "utc" else 60),
        2000000000 if clock == "boottime" else 61000000000,
    )
    if clock == "expired":
        with pytest.raises(ConversationServiceError) as failed:
            await world.send(deadline)
        assert failed.value.code is ErrorCode.REQUEST_TIMEOUT
        assert world.flow.calls == 0
        return
    await world.send(deadline)
    passed = world.flow.deadline
    assert passed is not None
    assert passed.expires_at <= min(deadline.expires_at, world.now + timedelta(seconds=1))
    assert passed.deadline_boottime_ns <= min(deadline.deadline_boottime_ns, 2000000000)


pytestmark = pytest.mark.anyio
