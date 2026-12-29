"""消息执行协调器的顺序、心跳、截止时间和治理键测试。"""

from __future__ import annotations

import asyncio
import inspect
import io
import json
import threading
from collections.abc import Callable, Coroutine
from dataclasses import dataclass, field, replace
from datetime import timedelta
from typing import Any, Never
from unittest.mock import AsyncMock

import pytest

import app.application.conversation.memory_store as memory_store_module
from agent_contracts.knowledge.context import KnowledgeCallerDeadlineV1
from app.application.auth.session import SessionAuthorizationError
from app.application.conversation.contracts import (
    MessageFinalizationMetadata,
    MessageProjectionRecovery,
    StoredConversation,
    StoredMessage,
)
from app.application.conversation.errors import ConversationServiceError, translate_task_errors
from app.application.conversation.finalization import (
    AssistantResponseFinalizer,
    AssistantResponsePlan,
    DurableMessageCommitReceipt,
)
from app.application.conversation.idempotency import MessageExecutionSuccessOutcome, message_scoped_idempotency_key_ref
from app.application.conversation.memory_store import InMemoryConversationStore
from app.application.conversation.message_actor import http_message_actor
from app.application.conversation.message_execution import (
    MessageExecutionConfig,
    MessageExecutionCoordinator,
)
from app.application.plugins.configuration_policy import PluginConfigurationUnavailable
from app.application.request_governance import (
    LocalRequestGovernanceConfig,
    LocalRequestGovernor,
    RateLimitRejection,
    RequestGovernanceLease,
    stable_conversation_governance_key,
)
from app.domain.message_knowledge import MessageKnowledgeMode
from app.infrastructure.async_io import (
    BoundedBlockingIoRunner,
    InlineBlockingIoRunner,
)
from app.infrastructure.memory_store_adapters import AsyncRequestGovernanceStoreAdapter
from app.observability.logger import configure_logging
from app.schemas.common import now_utc
from app.schemas.context import TrustedContext
from app.schemas.conversation import (
    ConversationMessageCreate,
    ConversationMessageData,
    MessageFinishReason,
    MessageRole,
)
from app.schemas.message_knowledge import ConversationMessageKnowledge
from app.schemas.response import ErrorCode
from tests.business_audit_test_support import WorkbenchConversationOwner, add_test_conversation
from tests.identity_access_test_support import TEST_AUTHORIZATION_SPACE_REF, build_test_trusted_context


def _diagnostic_context(event: dict[str, object]) -> dict[str, object]:
    """返回 v3 诊断事件的嵌套上下文。"""

    context = event.get("context")
    assert isinstance(context, dict)
    return context


def _trusted_context() -> TrustedContext:
    """构造动态 token 授权空间测试上下文。

    返回:
        TrustedContext: 主体、组织、授权空间和空有效 Scope 均显式指定的可信上下文。
    """

    return build_test_trusted_context(scope_refs=())


def _response() -> ConversationMessageData:
    """构造协调器成功返回的最小公开响应。

    返回:
        ConversationMessageData: 固定会话、消息、回答与完成原因组成的响应。
    """

    return ConversationMessageData(
        conversation_id="conv_unit",
        message_id="msg_assistant",
        answer="完成",
        finish_reason=MessageFinishReason.COMPLETED,
    )


@dataclass
class _ExecutionService:
    """记录协调顺序并支持可控阻塞、回放和心跳结果的会话端口替身。

    职责:
        以确定性状态模拟消息执行端口，验证协调器顺序、取消与续租行为。

    边界:
        不访问 Store、模型或工具，所有结果由测试字段显式控制。

    字段:
        order（list[str]）记录可见性、回放、执行、心跳、租约释放和最终响应授权顺序。
        delay_seconds（float）控制模拟消息执行的延迟秒数。
        replay（ConversationMessageData | None）提供可选完成态幂等响应。
        heartbeat_result（bool）控制幂等执行权 CAS 续期结果。
        cancelled（bool）记录执行协程是否收到取消。
        grouped_cancellation（bool）控制是否把收到的取消包装进混合异常组，用于验证控制流保留。
        cancellation_failure（bool）控制是否在取消后改抛普通实现异常，用于验证迟到失败证据。
        prepared_context（TrustedContext）保存可见性检查产出的唯一可信上下文对象。
        observed_contexts（list[TrustedContext]）记录回放、执行和心跳实际收到的上下文对象。
        observed_execution_refs（list[str]）记录执行和心跳实际收到的租约引用。
    """

    order: list[str]
    delay_seconds: float = 0.0
    replay: ConversationMessageData | None = None
    heartbeat_result: bool = True
    cancelled: bool = False
    grouped_cancellation: bool = False
    cancellation_failure: bool = False
    execution_error: Exception | None = None
    execution_outcome: MessageExecutionSuccessOutcome = "committed"
    prepared_context: TrustedContext = field(default_factory=_trusted_context, init=False)
    observed_contexts: list[TrustedContext] = field(default_factory=list, init=False)
    observed_execution_refs: list[str] = field(default_factory=list, init=False)
    observed_requests: list[ConversationMessageCreate] = field(default_factory=list, init=False)
    authorized_responses: list[ConversationMessageData] = field(default_factory=list, init=False)

    async def prepare_message_execution(
        self,
        conversation_id: str,
        *,
        trusted_context: TrustedContext,
    ) -> TrustedContext:
        """记录授权空间可见性检查并保留路由传入的同一上下文。

        参数:
            conversation_id（str）表示测试要求严格匹配的目标会话引用。
            trusted_context（TrustedContext）表示路由从当前 token 构造的不可变授权快照。

        返回:
            TrustedContext: 路由传入且绑定授权空间的同一测试上下文。
        """

        assert conversation_id == "conv_unit"
        self.prepared_context = trusted_context
        self.order.append("visibility")
        return self.prepared_context

    async def authorize_message_response(
        self,
        conversation_id: str,
        response: ConversationMessageData,
        *,
        trusted_context: TrustedContext,
    ) -> None:
        """只有同一请求上下文可在租约收口后交付匹配会话的持久响应。"""

        assert conversation_id == response.conversation_id == "conv_unit"
        assert trusted_context is self.prepared_context
        self.authorized_responses.append(response)
        self.order.append("authorize_response")

    async def try_replay_completed_message(
        self,
        conversation_id: str,
        request: ConversationMessageCreate,
        *,
        trusted_context: TrustedContext,
    ) -> ConversationMessageData | None:
        """记录已完成幂等回放检查。

        参数:
            conversation_id（str）表示测试消息所属会话引用。
            request（ConversationMessageCreate）表示待匹配完成态的消息请求。
            trusted_context（TrustedContext）表示协调器复用的可信主体上下文。

        返回:
            ConversationMessageData | None: 测试预设的完成态响应或 ``None``。
        """

        _ = (conversation_id, request)
        self.observed_contexts.append(trusted_context)
        self.observed_requests.append(request)
        self.order.append("completed_replay")
        return self.replay

    async def send_message(
        self,
        conversation_id: str,
        request: ConversationMessageCreate,
        trace_id: str,
        *,
        trusted_context: TrustedContext,
        execution_ref: str,
        report_execution_outcome: Callable[[MessageExecutionSuccessOutcome], None] | None = None,
        commit_receipt: DurableMessageCommitReceipt | None = None,
        caller_deadline: KnowledgeCallerDeadlineV1 | None = None,
    ) -> ConversationMessageData:
        """记录执行引用并按配置延迟。

        参数:
            conversation_id（str）表示目标测试会话引用。
            request（ConversationMessageCreate）表示待执行的消息请求。
            trace_id（str）表示测试链路引用。
            trusted_context（TrustedContext）表示协调器从可见性检查取得并原样复用的可信上下文对象。
            execution_ref（str）表示请求治理租约生成并绑定幂等 CAS 的非空唯一执行引用。
            report_execution_outcome（Callable[[MessageExecutionSuccessOutcome], None] | None）表示协调器
                提供的内部成功裁决回调。
            caller_deadline（KnowledgeCallerDeadlineV1 | None）表示协调器提供的原执行截止。
            commit_receipt（DurableMessageCommitReceipt | None）表示协调器提供的 durable 结果收据；
                此通用替身不模拟 finalizer，因而不写入。

        返回:
            ConversationMessageData: 延迟完成后返回固定公开响应。
        """

        _ = (conversation_id, request, trace_id, commit_receipt)
        self.observed_contexts.append(trusted_context)
        self.observed_requests.append(request)
        self.observed_execution_refs.append(execution_ref)
        if report_execution_outcome is not None:
            report_execution_outcome(self.execution_outcome)
        assert execution_ref.startswith("lease_")
        self.order.append("execute")
        try:
            await asyncio.sleep(self.delay_seconds)
        except asyncio.CancelledError as exc:
            self.cancelled = True
            self.order.append("execution_cancelled")
            if self.grouped_cancellation:
                raise BaseExceptionGroup(
                    "sensitive execution cancellation group",
                    [exc, RuntimeError("sensitive execution cleanup detail")],
                ) from None
            if self.cancellation_failure:
                raise RuntimeError("late execution cleanup failed") from None
            raise
        if self.execution_error is not None:
            raise self.execution_error
        return _response()

    async def heartbeat_message_execution(
        self,
        conversation_id: str,
        request: ConversationMessageCreate,
        *,
        trusted_context: TrustedContext,
        execution_ref: str,
    ) -> bool:
        """返回预设幂等 execution 续期结果。

        参数:
            conversation_id（str）表示测试消息所属会话引用。
            request（ConversationMessageCreate）表示定位幂等记录的原消息请求。
            trusted_context（TrustedContext）表示协调器复用的可信主体上下文。
            execution_ref（str）表示当前执行持有的唯一引用。

        返回:
            bool: 测试字段预设的幂等续期结果。
        """

        _ = (conversation_id, request)
        self.observed_contexts.append(trusted_context)
        self.observed_requests.append(request)
        self.observed_execution_refs.append(execution_ref)
        self.order.append("idempotency_heartbeat")
        return self.heartbeat_result


class _DurableCommitRunnerExecutionService(_ExecutionService):
    """用真实阻塞 runner 模拟同步事务已提交但异步等待者被取消的执行端口。"""

    def __init__(self, order: list[str], runner: BoundedBlockingIoRunner) -> None:
        """保存 runner 和控制同步事务返回时点的线程事件。

        参数:
            order（list[str]）表示跨协调器、线程事务和租约释放共享的顺序记录。
            runner（BoundedBlockingIoRunner）表示保持真实取消收口语义的阻塞 I/O runner。
        """

        super().__init__(order=order)
        self._runner = runner
        self.commit_finished = threading.Event()
        self.allow_thread_return = threading.Event()

    async def send_message(
        self,
        conversation_id: str,
        request: ConversationMessageCreate,
        trace_id: str,
        *,
        trusted_context: TrustedContext,
        execution_ref: str,
        report_execution_outcome: Callable[[MessageExecutionSuccessOutcome], None] | None = None,
        commit_receipt: DurableMessageCommitReceipt | None = None,
        caller_deadline: KnowledgeCallerDeadlineV1 | None = None,
    ) -> ConversationMessageData:
        """在线程内形成可复读完成态，并允许测试在事务返回前取消异步等待者。

        参数:
            conversation_id（str）表示目标测试会话引用。
            request（ConversationMessageCreate）表示携带幂等引用的同一消息请求。
            trace_id（str）表示测试链路引用。
            trusted_context（TrustedContext）表示完成态复读必须复用的可信上下文。
            execution_ref（str）表示当前请求治理与幂等执行共同绑定的租约引用。
            report_execution_outcome（Callable[[MessageExecutionSuccessOutcome], None] | None）表示
                协调器提供的闭集成功裁决回调。
            caller_deadline（KnowledgeCallerDeadlineV1 | None）表示协调器提供的原执行截止。
            commit_receipt（DurableMessageCommitReceipt | None）表示协调器提供的 durable 结果收据；
                本替身专门验证完成态复读，因而不写入该收据。

        返回:
            ConversationMessageData: 线程工作单元未被取消时返回已提交响应。

        异常:
            asyncio.CancelledError: 等待者取消后，runner 先等待线程退出，再由本方法继续传播取消。
        """

        _ = (conversation_id, request, trace_id, commit_receipt)
        self.observed_contexts.append(trusted_context)
        self.observed_requests.append(request)
        self.observed_execution_refs.append(execution_ref)
        assert execution_ref.startswith("lease_")
        if report_execution_outcome is not None:
            report_execution_outcome("committed")
        self.order.append("execute")

        def commit_and_wait() -> ConversationMessageData:
            """先形成可复读完成态，再等待测试允许同步工作单元返回。

            返回:
                ConversationMessageData: 测试放行线程后返回已经形成的公开响应。
            """

            self.replay = _response()
            self.order.append("durable_commit")
            self.commit_finished.set()
            if not self.allow_thread_return.wait(timeout=5):
                raise RuntimeError("测试同步事务未获准返回")
            self.order.append("thread_return")
            return self.replay

        try:
            return await self._runner.run(commit_and_wait)
        except asyncio.CancelledError:
            self.cancelled = True
            self.order.append("execution_cancelled")
            raise


class _BlockingFinalizationStore:
    """用真实 runner 保存 final transaction 的取消与返回顺序。"""

    async def prepare_message_projection_finalization(
        self,
        recovery: MessageProjectionRecovery,
        prepared_json: str,
    ) -> Never:
        """无键普通提交不得取得原任务投影的窄恢复权限。"""
        raise AssertionError("普通无键提交不得准备任务投影恢复计划")

    async def prepare_message_finalization(
        self,
        *,
        authorization_space_ref: str,
        conversation_id: str,
        operation: str,
        idempotency_key_ref: str,
        request_hash: str,
        execution_ref: str,
        prepared_json: str,
    ) -> Never:
        """无公开幂等键的普通提交不得预存最终计划。"""
        raise AssertionError("普通无键提交不得预存最终计划")

    async def get_pending_message_finalization(
        self,
        *,
        authorization_space_ref: str,
        conversation_id: str,
    ) -> Never:
        """普通提交用例不得查询最终计划恢复身份。"""
        raise AssertionError("普通提交用例不得查询最终计划恢复身份")

    async def read_pending_message_finalization(
        self,
        metadata: MessageFinalizationMetadata,
    ) -> Never:
        """普通提交用例不得读取恢复计划正文。"""
        raise AssertionError("普通提交用例不得读取恢复计划正文")

    async def abandon_pending_message_finalization(self, metadata: MessageFinalizationMetadata) -> Never:
        """普通提交用例不得结清其他最终计划。"""
        raise AssertionError("普通提交用例不得结清其他最终计划")

    def __init__(self, order: list[str], runner: BoundedBlockingIoRunner) -> None:
        """保存顺序、runner 和控制同步事务返回时点的线程事件。

        参数:
            order（list[str]）表示 finalizer、线程事务和租约释放共享的顺序记录。
            runner（BoundedBlockingIoRunner）表示保持生产取消收口语义的阻塞 I/O runner。
        """

        self.order = order
        self._runner = runner
        self.commit_finished = threading.Event()
        self.allow_thread_return = threading.Event()

    async def append_assistant_message_and_complete_idempotency(
        self,
        **_kwargs: object,
    ) -> None:
        """在线程中模拟单次原子提交，并在测试允许后返回 Store 工作单元。

        参数:
            _kwargs（object）表示 finalizer 交付的完整事务参数；替身不读取正文或幂等字段。

        返回:
            None: 同步提交完成且线程获准返回后结束。
        """

        def commit_and_wait() -> None:
            """先标记 durable 提交，再等待测试允许工作线程返回。

            返回:
                None: 测试放行线程后结束同步工作单元。
            """

            self.order.append("durable_commit")
            self.commit_finished.set()
            if not self.allow_thread_return.wait(timeout=5):
                raise RuntimeError("测试 final transaction 未获准返回")
            self.order.append("thread_return")

        await self._runner.run(commit_and_wait)


class _KeylessFinalizerExecutionService(_ExecutionService):
    """通过真实 finalizer 和阻塞 Store 执行无公开幂等键消息。"""

    def __init__(
        self,
        order: list[str],
        store: _BlockingFinalizationStore,
    ) -> None:
        """创建使用确定性安全引用的 finalizer。

        参数:
            order（list[str]）表示完整协调顺序记录。
            store（_BlockingFinalizationStore）表示可控 final transaction 端口。
        """

        super().__init__(order=order)
        self._reference_count = 0
        self._finalizer = AssistantResponseFinalizer(store, self._new_ref)

    def _new_ref(self, prefix: str) -> str:
        """生成满足生产引用合同的确定性测试引用。

        参数:
            prefix（str）表示 finalizer 请求的消息或事件引用前缀。

        返回:
            str: 带登记前缀和 32 位十六进制主体的唯一测试引用。
        """

        self._reference_count += 1
        return f"{prefix}_{self._reference_count:032x}"

    async def send_message(
        self,
        conversation_id: str,
        request: ConversationMessageCreate,
        trace_id: str,
        *,
        trusted_context: TrustedContext,
        execution_ref: str,
        report_execution_outcome: Callable[[MessageExecutionSuccessOutcome], None] | None = None,
        commit_receipt: DurableMessageCommitReceipt | None = None,
        caller_deadline: KnowledgeCallerDeadlineV1 | None = None,
    ) -> ConversationMessageData:
        """提交 keyless 助手响应，并让 finalizer 负责取消后的 durable 收据交付。

        参数:
            conversation_id（str）表示目标测试会话引用。
            request（ConversationMessageCreate）表示不得携带公开幂等键的消息请求。
            trace_id（str）表示本次消息生命周期的安全关联引用。
            trusted_context（TrustedContext）表示协调器复用的请求级可信上下文。
            execution_ref（str）表示当前请求租约生成的执行引用。
            report_execution_outcome（Callable[[MessageExecutionSuccessOutcome], None] | None）表示闭集成功
                裁决回调。
            caller_deadline（KnowledgeCallerDeadlineV1 | None）表示协调器提供的原执行截止。
            commit_receipt（DurableMessageCommitReceipt | None）表示协调器创建、finalizer 成功后写入的
                请求内 durable 收据。

        返回:
            ConversationMessageData: Store 工作单元正常返回后的公开助手响应。
        """

        assert request.idempotency_key_ref is None
        assert commit_receipt is not None
        self.observed_contexts.append(trusted_context)
        self.observed_requests.append(request)
        self.observed_execution_refs.append(execution_ref)
        if report_execution_outcome is not None:
            report_execution_outcome("committed")
        self.order.append("execute")
        try:
            return await self._finalizer.commit(
                authorization_space_ref=trusted_context.authorization_space_ref,
                conversation_id=conversation_id,
                trace_id=trace_id,
                plan=AssistantResponsePlan(answer_text="完成"),
                execution_ref=execution_ref,
                commit_receipt=commit_receipt,
            )
        except asyncio.CancelledError:
            self.cancelled = True
            self.order.append("execution_cancelled")
            raise


class _GovernanceStore:
    """记录限流、租约、续期和释放顺序的治理存储替身。"""

    def __init__(self, order: list[str], *, renew_result: bool = True) -> None:
        """保存共享顺序和续期结果。

        参数:
            order（list[str]）表示多个消息执行步骤共同追加名称的可观测顺序列表。
            renew_result（bool）表示续期替身应返回的成功或失权结论。
        """

        self.order = order
        self.renew_result = renew_result
        self.conversation_key = ""

    def acquire_message_send(
        self,
        *,
        config: LocalRequestGovernanceConfig,
        account_key: str,
        conversation_id: str,
        now_seconds: float,
        lease_id: str,
    ) -> RequestGovernanceLease | RateLimitRejection:
        """记录治理键并返回租约。

        参数:
            config（LocalRequestGovernanceConfig）表示协调器交付的治理阈值。
            account_key（str）表示测试账号限流键。
            conversation_id（str）表示经过 owner 摘要化的会话治理键。
            now_seconds（float）表示测试调用发生时的 Unix 秒级时间。
            lease_id（str）表示治理器生成的唯一租约引用。

        返回:
            RequestGovernanceLease | RateLimitRejection: 始终返回携带原引用的成功租约。
        """

        _ = (config, account_key, now_seconds)
        self.order.append("rate_and_lease")
        self.conversation_key = conversation_id
        return RequestGovernanceLease(lease_id=lease_id)

    def release_message_send(self, lease_id: str) -> None:
        """记录幂等释放。

        参数:
            lease_id（str）表示协调器最终释放的唯一租约引用。

        返回:
            None: 只向共享顺序列表追加释放事件。
        """

        assert lease_id.startswith("lease_")
        self.order.append("release")

    def renew_message_send(self, *, lease_id: str, now_seconds: float, lease_seconds: int) -> bool:
        """返回预设请求租约续期结果。

        参数:
            lease_id（str）表示当前请求持有的唯一租约引用。
            now_seconds（float）表示续期调用发生时的 Unix 秒级时间。
            lease_seconds（int）表示协调器要求延长的租约秒数。

        返回:
            bool: 测试字段预设的请求租约续期结果。
        """

        _ = (lease_id, now_seconds, lease_seconds)
        self.order.append("request_heartbeat")
        return self.renew_result


class _FailingReleaseGovernanceStore(_GovernanceStore):
    """模拟租约已经交给执行方、但最终释放发生普通存储故障的治理后端。"""

    def release_message_send(self, lease_id: str) -> None:
        """记录释放尝试并抛出带敏感文本的普通异常。

        参数:
            lease_id（str）表示协调器刚完成 durable 提交后准备释放的治理租约引用。
        """

        assert lease_id.startswith("lease_")
        self.order.append("release_failed")
        raise OSError("sensitive governance storage location")


class _CancellingReleaseGovernanceStore(_GovernanceStore):
    """模拟消息已提交后，租约释放阶段收到任务取消。"""

    def release_message_send(self, lease_id: str) -> None:
        """记录释放尝试并抛出控制流取消。

        参数:
            lease_id（str）表示协调器刚完成 durable 提交后准备释放的治理租约引用。
        """

        assert lease_id.startswith("lease_")
        self.order.append("release_cancelled")
        raise asyncio.CancelledError()


class _RejectingGovernanceStore(_GovernanceStore):
    """固定返回限流拒绝且不创建租约的治理后端替身。"""

    def acquire_message_send(
        self,
        *,
        config: LocalRequestGovernanceConfig,
        account_key: str,
        conversation_id: str,
        now_seconds: float,
        lease_id: str,
    ) -> RequestGovernanceLease | RateLimitRejection:
        """记录治理顺序并返回脱敏限流拒绝。

        参数:
            config（LocalRequestGovernanceConfig）表示协调器传入的治理阈值。
            account_key（str）表示测试账号治理键。
            conversation_id（str）表示 owner 摘要化后的会话治理键。
            now_seconds（float）表示治理器生成的 Unix 时间。
            lease_id（str）表示本次尝试生成但不会占用的租约引用。

        返回:
            RequestGovernanceLease | RateLimitRejection: 固定返回账号限流拒绝。
        """

        _ = (config, account_key, conversation_id, now_seconds, lease_id)
        self.order.append("rate_and_lease")
        return RateLimitRejection(7, "account_message_rate_limited")


def _coordinator(
    service: _ExecutionService,
    store: _GovernanceStore,
    *,
    heartbeat_seconds: float = 0.01,
    deadline_seconds: float = 1.0,
) -> MessageExecutionCoordinator[TrustedContext]:
    """用有界测试时间构造协调器。

    参数:
        service（_ExecutionService）表示可控消息执行端口替身。
        store（_GovernanceStore）表示可控请求租约存储替身。
        heartbeat_seconds（float）表示测试心跳间隔秒数。
        deadline_seconds（float）表示测试消息总截止秒数。

    返回:
        MessageExecutionCoordinator: 使用真实治理器和测试替身的消息协调器。
    """

    governor = LocalRequestGovernor(
        LocalRequestGovernanceConfig(
            message_account_rate_limit_per_minute=60,
            message_conversation_rate_limit_per_minute=20,
            message_rate_window_seconds=60,
            message_global_concurrency_limit=4,
            message_conversation_concurrency_limit=1,
        ),
        store=AsyncRequestGovernanceStoreAdapter(store, InlineBlockingIoRunner()),
    )
    return MessageExecutionCoordinator(
        service,
        governor,
        MessageExecutionConfig(
            heartbeat_seconds=heartbeat_seconds,
            deadline_seconds=deadline_seconds,
        ),
        actor_for=http_message_actor,
    )


def test_message_execution_uses_fixed_order_and_hashed_conversation_key() -> None:
    """owner 可见性、完成回放、治理租约和执行必须按固定顺序发生。"""

    stream = io.StringIO()
    configure_logging("info", stream=stream)
    order: list[str] = []
    service = _ExecutionService(order=order)
    store = _GovernanceStore(order)
    result = asyncio.run(
        _coordinator(service, store).execute(
            conversation_id="conv_unit",
            request=ConversationMessageCreate(message_text="测试"),
            trace_id="trc_unit",
            trusted_context=service.prepared_context,
        )
    )

    assert result.message_id == "msg_assistant"
    assert order[:4] == ["visibility", "completed_replay", "rate_and_lease", "execute"]
    assert order[-2:] == ["release", "authorize_response"]
    assert service.authorized_responses == [result]
    assert store.conversation_key.startswith("conversation_sha256:")
    assert "principal_unit" not in store.conversation_key
    assert "conv_unit" not in store.conversation_key
    lifecycle = [
        event
        for line in stream.getvalue().splitlines()
        if line.strip()
        for event in [json.loads(line)]
        if _diagnostic_context(event).get("operation_kind") == "message.execution"
    ]
    assert [event["status"] for event in lifecycle] == ["started", "success"]
    assert lifecycle[0]["operation_id"] == lifecycle[1]["operation_id"]
    assert _diagnostic_context(lifecycle[1])["outcome_reason"] == "committed"
    assert str(_diagnostic_context(lifecycle[1])["execution_ref"]).startswith("lease_")


def test_deadline_clock_failure_does_not_acquire_or_leak_request_lease() -> None:
    """真实治理器获得槽位前采样双时钟；时钟失败不能留下无人释放的请求租约。"""
    order: list[str] = []
    service = _ExecutionService(order=order)
    coordinator = _coordinator(service, _GovernanceStore(order))

    def unavailable_clock() -> Never:
        """模拟生产 BOOTTIME 不可用；不以宿主墙钟回退。"""
        order.append("clock")
        raise RuntimeError("clock unavailable")

    coordinator._config = replace(coordinator._config, clock=unavailable_clock)
    with pytest.raises(RuntimeError, match="clock unavailable"):
        asyncio.run(
            coordinator.execute(
                conversation_id="conv_unit",
                request=ConversationMessageCreate(message_text="测试"),
                trace_id="trc_unit",
                trusted_context=service.prepared_context,
            )
        )
    assert order == ["visibility", "completed_replay", "clock"]


def test_original_budget_exhaustion_maps_to_request_timeout_and_releases_lease() -> None:
    """预算在已结束子任务内耗尽也形成业务超时，不被再次 result() 读取变成通用错误。"""
    from agent_contracts.runtime.execution_budget import ExecutionBudgetExhausted

    order: list[str] = []
    service = _ExecutionService(order=order, execution_error=ExecutionBudgetExhausted("原执行预算已耗尽"))
    with pytest.raises(ConversationServiceError) as captured:
        asyncio.run(
            _coordinator(service, _GovernanceStore(order)).execute(
                conversation_id="conv_unit",
                request=ConversationMessageCreate(message_text="测试"),
                trace_id="trc_original_budget",
                trusted_context=service.prepared_context,
            )
        )
    assert captured.value.code is ErrorCode.REQUEST_TIMEOUT
    assert order[-1] == "release"


@pytest.mark.parametrize("failed_creation", (1, 2))
@pytest.mark.parametrize("cancelled", (False, True))
def test_task_creation_failure_settles_owned_work_before_release(
    monkeypatch: pytest.MonkeyPatch, failed_creation: int, cancelled: bool,
) -> None:
    """任一次调度失败都须关闭未接管协程、停止已接管任务，再释放请求租约。"""
    order: list[str] = []
    service = _ExecutionService(order=order, delay_seconds=60)
    store = _GovernanceStore(order)
    coordinator = _coordinator(service, store)
    operations: list[Coroutine[Any, Any, Any]] = []
    tasks: list[asyncio.Task[Any]] = []
    settled_at_release: list[bool] = []
    original_create = asyncio.create_task
    original_release = store.release_message_send
    failure = asyncio.CancelledError("scheduler cancelled") if cancelled else RuntimeError("scheduler failed")

    def create_task(operation: Coroutine[Any, Any, Any]) -> asyncio.Task[Any]:
        operations.append(operation)
        if len(operations) == failed_creation:
            raise failure
        task = original_create(operation)
        tasks.append(task)
        return task

    def release(lease_id: str) -> None:
        settled_at_release.append(
            all(task.done() for task in tasks)
            and all(inspect.getcoroutinestate(operation) == inspect.CORO_CLOSED for operation in operations)
        )
        original_release(lease_id)

    monkeypatch.setattr(asyncio, "create_task", create_task)
    monkeypatch.setattr(store, "release_message_send", release)

    async def scenario() -> None:
        try:
            with pytest.raises(type(failure)) as captured:
                await coordinator.execute(
                    conversation_id="conv_unit",
                    request=ConversationMessageCreate(message_text="测试"),
                    trace_id="trc_creation_failure",
                    trusted_context=service.prepared_context,
                )
            assert captured.value is failure
            assert settled_at_release == [True]
        finally:
            for operation in operations[len(tasks):]:
                operation.close()
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)

    asyncio.run(scenario())


def test_committed_execution_wins_when_heartbeat_finishes_in_the_same_wait_cycle(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """execution 与心跳同轮结束时，已经提交并返回的主结果必须优先于心跳终止信号。"""

    stream = io.StringIO()
    configure_logging("info", stream=stream)
    order: list[str] = []
    service = _ExecutionService(order=order)
    coordinator = _coordinator(service, _GovernanceStore(order))

    async def heartbeat_finishes_immediately(**_kwargs: object) -> None:
        """与只让出一次事件循环的 execution 在同一 wait 周期结束。"""

    monkeypatch.setattr(coordinator, "_heartbeat_until_cancelled", heartbeat_finishes_immediately)
    result = asyncio.run(
        coordinator.execute(
            conversation_id="conv_unit",
            request=ConversationMessageCreate(message_text="测试"),
            trace_id="trc_simultaneous_completion",
            trusted_context=service.prepared_context,
        )
    )

    lifecycle = [
        event
        for line in stream.getvalue().splitlines()
        if line.strip()
        for event in [json.loads(line)]
        if _diagnostic_context(event).get("operation_kind") == "message.execution"
    ]
    assert result == _response()
    assert order[-1] == "authorize_response"
    assert [event["status"] for event in lifecycle] == ["started", "success"]
    assert _diagnostic_context(lifecycle[1])["outcome_reason"] == "committed"


def test_release_failure_after_commit_degrades_lifecycle_without_replacing_response() -> None:
    """提交后的租约释放普通故障只降低运维终态，不能把已提交响应改写成失败。"""

    stream = io.StringIO()
    configure_logging("info", stream=stream)
    order: list[str] = []
    service = _ExecutionService(order=order)
    result = asyncio.run(
        _coordinator(service, _FailingReleaseGovernanceStore(order)).execute(
            conversation_id="conv_unit",
            request=ConversationMessageCreate(message_text="测试"),
            trace_id="trc_release_failure_after_commit",
            trusted_context=service.prepared_context,
        )
    )

    lifecycle = [
        event
        for line in stream.getvalue().splitlines()
        if line.strip()
        for event in [json.loads(line)]
        if _diagnostic_context(event).get("operation_kind") == "message.execution"
    ]
    assert result == _response()
    assert order[-2:] == ["release_failed", "authorize_response"]
    assert [event["status"] for event in lifecycle] == ["started", "degraded"]
    terminal_context = _diagnostic_context(lifecycle[1])
    assert terminal_context["failure_stage"] == "application"
    assert terminal_context["failure_reason"] == "lease_release_failed"
    assert terminal_context["outcome_reason"] == "committed"
    assert str(terminal_context["execution_ref"]).startswith("lease_")
    assert "sensitive governance storage location" not in stream.getvalue()


@pytest.mark.parametrize("phase", ("release", "authorization"))
def test_post_commit_cancellation_preserves_committed_lifecycle(monkeypatch: pytest.MonkeyPatch, phase: str) -> None:
    """释放或交付核权期间的取消保留 durable 终态，取消后不交付响应。"""

    stream = io.StringIO()
    configure_logging("info", stream=stream)
    order: list[str] = []
    service = _ExecutionService(order=order)
    cancellation = asyncio.CancelledError("authorization cancellation")
    delivery_authorization = AsyncMock(
        side_effect=RuntimeError("authorization unavailable") if phase == "release" else cancellation,
    )
    monkeypatch.setattr(service, "authorize_message_response", delivery_authorization)
    store = _CancellingReleaseGovernanceStore(order) if phase == "release" else _GovernanceStore(order)
    with pytest.raises(asyncio.CancelledError) as captured:
        asyncio.run(
            _coordinator(service, store).execute(
                conversation_id="conv_unit",
                request=ConversationMessageCreate(message_text="测试"),
                trace_id="trc_post_commit_cancelled",
                trusted_context=service.prepared_context,
            )
        )

    lifecycle = [
        event
        for line in stream.getvalue().splitlines()
        if line.strip()
        for event in [json.loads(line)]
        if _diagnostic_context(event).get("operation_kind") == "message.execution"
    ]
    if phase == "release":
        assert order[-1] == "release_cancelled"
        delivery_authorization.assert_not_awaited()
    else:
        assert order[-1] == "release" and captured.value is cancellation
        delivery_authorization.assert_awaited_once_with(
            "conv_unit", _response(), trusted_context=service.prepared_context,
        )
    assert [event["status"] for event in lifecycle] == ["started", "degraded"]
    assert _diagnostic_context(lifecycle[1])["failure_reason"] == (
        "lease_release_failed" if phase == "release" else "cancelled"
    )
    assert _diagnostic_context(lifecycle[1])["outcome_reason"] == "committed"


def test_release_cancellation_after_primary_rejection_propagates_runtime_control(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """普通主失败后的释放取消必须传播，不能被先到达的领域错误吞掉。

    参数:
        monkeypatch（pytest.MonkeyPatch）表示把消息执行替换为提交前领域拒绝的测试控制器。
    """

    stream = io.StringIO()
    configure_logging("info", stream=stream)
    order: list[str] = []
    service = _ExecutionService(order=order)

    async def reject_message(*_args: object, **_kwargs: object) -> ConversationMessageData:
        """模拟租约释放前已经形成的普通领域失败。"""

        raise ConversationServiceError(ErrorCode.REQUEST_FIELD_INVALID)

    monkeypatch.setattr(service, "send_message", reject_message)
    with pytest.raises(asyncio.CancelledError):
        asyncio.run(
            _coordinator(service, _CancellingReleaseGovernanceStore(order)).execute(
                conversation_id="conv_unit",
                request=ConversationMessageCreate(message_text="测试"),
                trace_id="trc_primary_rejection_release_cancelled",
                trusted_context=service.prepared_context,
            )
        )

    lifecycle = [
        event
        for line in stream.getvalue().splitlines()
        if line.strip()
        for event in [json.loads(line)]
        if _diagnostic_context(event).get("operation_kind") == "message.execution"
    ]
    assert order[-1] == "release_cancelled"
    assert [event["status"] for event in lifecycle] == ["started", "failed"]
    assert _diagnostic_context(lifecycle[1])["failure_reason"] == "cancelled"


def test_primary_cancellation_is_not_replaced_by_release_failure(monkeypatch: pytest.MonkeyPatch) -> None:
    """执行主取消优先于随后发生的普通租约释放故障。

    参数:
        monkeypatch（pytest.MonkeyPatch）表示把消息执行替换为主动取消的测试控制器。
    """

    stream = io.StringIO()
    configure_logging("info", stream=stream)
    order: list[str] = []
    service = _ExecutionService(order=order)

    async def cancel_message(*_args: object, **_kwargs: object) -> ConversationMessageData:
        """模拟 final commit 前到达的任务取消。"""

        raise asyncio.CancelledError()

    monkeypatch.setattr(service, "send_message", cancel_message)
    with pytest.raises(asyncio.CancelledError):
        asyncio.run(
            _coordinator(service, _FailingReleaseGovernanceStore(order)).execute(
                conversation_id="conv_unit",
                request=ConversationMessageCreate(message_text="测试"),
                trace_id="trc_primary_cancel_release_failure",
                trusted_context=service.prepared_context,
            )
        )

    lifecycle = [
        event
        for line in stream.getvalue().splitlines()
        if line.strip()
        for event in [json.loads(line)]
        if _diagnostic_context(event).get("operation_kind") == "message.execution"
    ]
    assert order[-1] == "release_failed"
    assert [event["status"] for event in lifecycle] == ["started", "failed"]
    assert _diagnostic_context(lifecycle[1])["failure_reason"] == "cancelled"
    assert "sensitive governance storage location" not in stream.getvalue()


def test_external_cancellation_settles_execution_before_releasing_lease() -> None:
    """取消协调器时必须先等待执行任务结束，再释放允许其他请求接管的治理租约。"""

    async def scenario() -> tuple[list[str], bool, list[dict[str, object]]]:
        """在消息执行已经启动后取消父任务，并返回资源顺序和唯一生命周期。"""

        stream = io.StringIO()
        configure_logging("info", stream=stream)
        order: list[str] = []
        service = _ExecutionService(order=order, delay_seconds=60)
        coordinator_task = asyncio.create_task(
            _coordinator(service, _GovernanceStore(order)).execute(
                conversation_id="conv_unit",
                request=ConversationMessageCreate(message_text="测试"),
                trace_id="trc_external_cancel_before_release",
                trusted_context=service.prepared_context,
            )
        )
        await _wait_for_execution_phase(coordinator_task, lambda: "execute" in order)
        coordinator_task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await coordinator_task
        lifecycle = [
            event
            for line in stream.getvalue().splitlines()
            if line.strip()
            for event in [json.loads(line)]
            if _diagnostic_context(event).get("operation_kind") == "message.execution"
        ]
        return order, service.cancelled, lifecycle

    order, execution_cancelled, lifecycle = asyncio.run(scenario())

    assert execution_cancelled is True
    assert order.index("execution_cancelled") < order.index("release")
    assert [event["status"] for event in lifecycle] == ["started", "failed"]
    assert _diagnostic_context(lifecycle[1])["failure_reason"] == "cancelled"


async def _wait_for_execution_phase(
    task: asyncio.Task[ConversationMessageData],
    reached: Callable[[], bool],
) -> None:
    """故障注入等待真实阶段，同时传播提前结束的原异常，不能等待永远不会发生的事件。"""
    while not reached():
        if task.done():
            await task
            raise AssertionError("消息执行已结束但未到达预期阶段")
        await asyncio.sleep(0)


def test_deadline_replays_transaction_committed_before_runner_propagates_cancellation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """同步事务已提交时，runner 的延后取消不得把 durable 响应改写成 504。"""

    async def scenario() -> tuple[ConversationMessageData, list[str], list[dict[str, object]]]:
        """在真实提交后注入 deadline，再返回 runner 收口后的完成态复读结果与生命周期。"""

        stream = io.StringIO()
        configure_logging("info", stream=stream)
        order: list[str] = []
        runner = BoundedBlockingIoRunner(
            max_workers=1,
            max_pending_operations=0,
            thread_name_prefix="message-durable-timeout-test",
        )
        service = _DurableCommitRunnerExecutionService(order, runner)
        deadline_reached = asyncio.Event()
        executing_tasks: set[asyncio.Task[object]] = set()
        coordinator_task = asyncio.create_task(
            _coordinator(
                service,
                _GovernanceStore(order),
                heartbeat_seconds=1.0,
            ).execute(
                conversation_id="conv_unit",
                request=ConversationMessageCreate(
                    message_text="测试", idempotency_key_ref="idem_commit_before_timeout"
                ),
                trace_id="trc_commit_before_runner_timeout",
                trusted_context=service.prepared_context,
            )
        )

        async def deadline_after_commit(
            tasks: set[asyncio.Task[object]],
            *,
            return_when: str,
        ) -> tuple[set[asyncio.Task[object]], set[asyncio.Task[object]]]:
            """故障只发生在同步提交已确认后，不依赖线程在十毫秒内获调度。"""
            _ = return_when
            executing_tasks.update(tasks)
            await _wait_for_execution_phase(coordinator_task, service.commit_finished.is_set)
            deadline_reached.set()
            raise TimeoutError

        monkeypatch.setattr(asyncio, "wait", deadline_after_commit)

        async def release_thread_after_deadline() -> None:
            """等待同步事务形成完成态，并在协调器 deadline 后允许线程返回。"""

            await _wait_for_execution_phase(coordinator_task, deadline_reached.is_set)
            await _wait_for_execution_phase(
                coordinator_task,
                lambda: any(task.cancelling() for task in executing_tasks),
            )
            service.allow_thread_return.set()

        releaser = asyncio.create_task(release_thread_after_deadline())
        try:
            result = await coordinator_task
        finally:
            service.allow_thread_return.set()
            try:
                await releaser
            finally:
                await runner.aclose()
        lifecycle = [
            event
            for line in stream.getvalue().splitlines()
            if line.strip()
            for event in [json.loads(line)]
            if _diagnostic_context(event).get("operation_kind") == "message.execution"
        ]
        return result, order, lifecycle

    result, order, lifecycle = asyncio.run(scenario())

    assert result == _response()
    assert order.count("completed_replay") == 2
    assert order.index("thread_return") < order.index("execution_cancelled")
    assert order.index("execution_cancelled") < len(order) - 1 - order[::-1].index("completed_replay")
    assert order.index("thread_return") < len(order) - 1 - order[::-1].index("completed_replay")
    assert len(order) - 1 - order[::-1].index("completed_replay") < order.index("release")
    assert order[-2:] == ["release", "authorize_response"]
    assert [event["status"] for event in lifecycle] == ["started", "success"]
    assert _diagnostic_context(lifecycle[1])["outcome_reason"] == "committed"


def test_parent_cancellation_replays_durable_commit_before_release_then_propagates(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """父取消仍传播，先复读已提交响应并释放租约；不交付响应时不受后续核权失败影响。"""

    async def scenario() -> tuple[list[str], list[dict[str, object]]]:
        """在同步事务提交后取消父协调任务，并返回资源顺序与唯一生命周期。"""

        stream = io.StringIO()
        configure_logging("info", stream=stream)
        order: list[str] = []
        runner = BoundedBlockingIoRunner(
            max_workers=1,
            max_pending_operations=0,
            thread_name_prefix="message-durable-parent-cancel-test",
        )
        service = _DurableCommitRunnerExecutionService(order, runner)
        delivery_authorization = AsyncMock(side_effect=SessionAuthorizationError(ErrorCode.AUTH_SESSION_REVOKED))
        monkeypatch.setattr(service, "authorize_message_response", delivery_authorization)
        coordinator_task = asyncio.create_task(
            _coordinator(
                service,
                _GovernanceStore(order),
                heartbeat_seconds=1.0,
                deadline_seconds=5.0,
            ).execute(
                conversation_id="conv_unit",
                request=ConversationMessageCreate(
                    message_text="测试",
                    idempotency_key_ref="idem_commit_before_parent_cancel",
                ),
                trace_id="trc_commit_before_parent_cancel",
                trusted_context=service.prepared_context,
            )
        )
        try:
            await _wait_for_execution_phase(coordinator_task, service.commit_finished.is_set)
            coordinator_task.cancel("original request cancellation")
            await asyncio.sleep(0)
            assert not coordinator_task.done()
            service.allow_thread_return.set()
            with pytest.raises(asyncio.CancelledError, match="original request cancellation"):
                await coordinator_task
            delivery_authorization.assert_not_awaited()
        finally:
            service.allow_thread_return.set()
            await runner.aclose()
        lifecycle = [
            event
            for line in stream.getvalue().splitlines()
            if line.strip()
            for event in [json.loads(line)]
            if _diagnostic_context(event).get("operation_kind") == "message.execution"
        ]
        return order, lifecycle

    order, lifecycle = asyncio.run(scenario())

    replay_after_commit_index = len(order) - 1 - order[::-1].index("completed_replay")
    assert order.index("thread_return") < replay_after_commit_index < order.index("release")
    assert [event["status"] for event in lifecycle] == ["started", "degraded"]
    assert _diagnostic_context(lifecycle[1])["failure_reason"] == "cancelled"
    assert _diagnostic_context(lifecycle[1])["outcome_reason"] == "committed"


def test_keyless_parent_cancellation_uses_finalizer_receipt_before_release(monkeypatch: pytest.MonkeyPatch) -> None:
    """keyless 提交收据优先结清 durable 事实；释放租约后传播父取消，无需再次核交付权限。"""

    async def scenario() -> tuple[list[str], list[dict[str, object]]]:
        """用真实 runner 取消已提交但尚未从同步线程返回的 keyless 消息。"""

        stream = io.StringIO()
        configure_logging("info", stream=stream)
        order: list[str] = []
        runner = BoundedBlockingIoRunner(
            max_workers=1,
            max_pending_operations=0,
            thread_name_prefix="message-keyless-finalizer-cancel-test",
        )
        finalization_store = _BlockingFinalizationStore(order, runner)
        service = _KeylessFinalizerExecutionService(order, finalization_store)
        delivery_authorization = AsyncMock(side_effect=ConversationServiceError(ErrorCode.PERMISSION_DENIED))
        monkeypatch.setattr(service, "authorize_message_response", delivery_authorization)
        coordinator_task = asyncio.create_task(
            _coordinator(
                service,
                _GovernanceStore(order),
                heartbeat_seconds=1.0,
                deadline_seconds=5.0,
            ).execute(
                conversation_id="conv_unit",
                request=ConversationMessageCreate(message_text="无公开幂等键"),
                trace_id="trc_keyless_commit_before_parent_cancel",
                trusted_context=service.prepared_context,
            )
        )
        try:
            await _wait_for_execution_phase(coordinator_task, finalization_store.commit_finished.is_set)
            coordinator_task.cancel("original keyless cancellation")
            await asyncio.sleep(0)
            assert not coordinator_task.done()
            finalization_store.allow_thread_return.set()
            with pytest.raises(asyncio.CancelledError, match="original keyless cancellation"):
                await coordinator_task
            delivery_authorization.assert_not_awaited()
        finally:
            finalization_store.allow_thread_return.set()
            await runner.aclose()
        lifecycle = [
            event
            for line in stream.getvalue().splitlines()
            if line.strip()
            for event in [json.loads(line)]
            if _diagnostic_context(event).get("operation_kind") == "message.execution"
        ]
        return order, lifecycle

    order, lifecycle = asyncio.run(scenario())

    assert order.count("completed_replay") == 1
    assert order.index("durable_commit") < order.index("thread_return")
    assert order.index("thread_return") < order.index("execution_cancelled") < order.index("release")
    assert [event["status"] for event in lifecycle] == ["started", "degraded"]
    assert _diagnostic_context(lifecycle[1])["failure_reason"] == "cancelled"
    assert _diagnostic_context(lifecycle[1])["outcome_reason"] == "committed"


def test_deadline_does_not_overwrite_execution_that_finished_in_the_same_turn(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """deadline 分支必须复读已结束 execution，不能把 durable 提交伪装成超时。

    参数:
        monkeypatch（pytest.MonkeyPatch）表示在 execution 完成后模拟同轮 deadline 的测试控制器。
    """

    original_wait = asyncio.wait

    async def timeout_after_execution(
        tasks: set[asyncio.Task[object]],
        *,
        return_when: str,
    ) -> tuple[set[asyncio.Task[object]], set[asyncio.Task[object]]]:
        """等待任务集中首个正常结果落定后模拟 deadline 抵达。"""

        await original_wait(tasks, return_when=asyncio.FIRST_COMPLETED)
        _ = return_when
        raise TimeoutError

    monkeypatch.setattr(asyncio, "wait", timeout_after_execution)
    stream = io.StringIO()
    configure_logging("info", stream=stream)
    order: list[str] = []
    service = _ExecutionService(order=order)
    result = asyncio.run(
        _coordinator(service, _GovernanceStore(order)).execute(
            conversation_id="conv_unit",
            request=ConversationMessageCreate(message_text="测试"),
            trace_id="trc_commit_at_deadline",
            trusted_context=service.prepared_context,
        )
    )

    lifecycle = [
        event
        for line in stream.getvalue().splitlines()
        if line.strip()
        for event in [json.loads(line)]
        if _diagnostic_context(event).get("operation_kind") == "message.execution"
    ]
    assert result == _response()
    assert order[-1] == "authorize_response"
    assert [event["status"] for event in lifecycle] == ["started", "success"]
    assert _diagnostic_context(lifecycle[1])["outcome_reason"] == "committed"


@pytest.mark.parametrize(("code", "terminal_status", "failure_reason", "outcome_reason"), (
    (ErrorCode.REQUEST_FIELD_INVALID, "rejected", "domain_rejected", "domain_rejected"),
    (ErrorCode.TASK_CONFLICT, "rejected", "domain_rejected", "domain_rejected"),
    (ErrorCode.SERVICE_NOT_READY, "failed", "application_failed", "retryable_failure"),
    (ErrorCode.STORAGE_CAPACITY_EXCEEDED, "failed", "application_failed", "failed"),
    (ErrorCode.INTERNAL_ERROR, "failed", "application_failed", "retryable_failure"),
    (ErrorCode.REQUEST_TIMEOUT, "failed", "deadline_exceeded", "request_timeout"),
    (ErrorCode.REQUEST_LEASE_LOST, "failed", "lease_lost", "lease_lost"),
))
def test_release_failure_does_not_replace_primary_message_rejection(
    code: ErrorCode,
    terminal_status: str,
    failure_reason: str,
    outcome_reason: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """主失败保留登记语义与唯一终态，后续租约释放普通故障不得覆盖它。"""

    stream = io.StringIO()
    configure_logging("info", stream=stream)
    order: list[str] = []
    service = _ExecutionService(order=order)
    source_error = (PluginConfigurationUnavailable("sensitive plugin policy") if code is ErrorCode.SERVICE_NOT_READY
                    else ConversationServiceError(code))

    async def reject_message(*_args: object, **_kwargs: object) -> ConversationMessageData:
        """提交前的失败经真实会话领域边界进入消息协调器。"""

        with translate_task_errors():
            raise source_error

    monkeypatch.setattr(service, "send_message", reject_message)
    with pytest.raises(ConversationServiceError) as captured:
        asyncio.run(
            _coordinator(service, _FailingReleaseGovernanceStore(order)).execute(
                conversation_id="conv_unit",
                request=ConversationMessageCreate(message_text="测试"),
                trace_id="trc_primary_rejection_with_release_failure",
                trusted_context=service.prepared_context,
            )
        )

    lifecycle = [
        event
        for line in stream.getvalue().splitlines()
        if line.strip()
        for event in [json.loads(line)]
        if _diagnostic_context(event).get("operation_kind") == "message.execution"
    ]
    assert captured.value.code is code
    if code is ErrorCode.SERVICE_NOT_READY:
        assert captured.value.status_code == 503
        assert captured.value.__cause__ is source_error
    else:
        assert captured.value is source_error
    assert order[-1] == "release_failed"
    assert [event["status"] for event in lifecycle] == ["started", terminal_status]
    terminal = _diagnostic_context(lifecycle[1])
    assert terminal["error_code"] == captured.value.code.value
    assert terminal["failure_reason"] == failure_reason
    assert terminal["outcome_reason"] == outcome_reason
    assert "sensitive plugin policy" not in str(captured.value) + stream.getvalue()
    assert "lease_release_failed" not in stream.getvalue()
    assert "sensitive governance storage location" not in stream.getvalue()


def test_message_execution_reports_stale_takeover_as_its_own_terminal_outcome() -> None:
    """接管形成唯一消息终态，幂等关联只记录主体分区摘要，不记录公开键。"""

    stream = io.StringIO()
    configure_logging("info", stream=stream)
    service = _ExecutionService(order=[], execution_outcome="idempotency_takeover")
    result = asyncio.run(
        _coordinator(service, _GovernanceStore([])).execute(
            conversation_id="conv_unit",
            request=ConversationMessageCreate(
                message_text="接管旧 execution",
                idempotency_key_ref="idem_takeover",
            ),
            trace_id="trc_takeover",
            trusted_context=_trusted_context(),
        )
    )

    terminal_events = [
        event
        for line in stream.getvalue().splitlines()
        if line.strip()
        for event in [json.loads(line)]
        if event.get("event_name") == "message.execution.completed"
    ]
    assert result == _response()
    assert len(terminal_events) == 1
    assert terminal_events[0]["status"] == "success"
    assert _diagnostic_context(terminal_events[0])["outcome_reason"] == "idempotency_takeover"
    assert _diagnostic_context(terminal_events[0])["idempotency_ref"] == message_scoped_idempotency_key_ref(
        _trusted_context().authorization_space_ref, "idem_takeover"
    )
    assert "idem_takeover" not in stream.getvalue()


def test_message_execution_reuses_one_trusted_context_and_one_lease_ref_across_all_steps() -> None:
    """回放、执行与每次心跳必须收到可见性检查产出的同一上下文对象和同一租约引用。"""

    options = ConversationMessageKnowledge(mode=MessageKnowledgeMode.DISABLED)
    request = ConversationMessageCreate(message_text="测试", idempotency_key_ref="idem_unit", knowledge=options)
    order: list[str] = []
    service = _ExecutionService(order=order, delay_seconds=0.04)
    asyncio.run(
        _coordinator(service, _GovernanceStore(order)).execute(
            conversation_id="conv_unit",
            request=request,
            trace_id="trc_context_identity",
            trusted_context=service.prepared_context,
        )
    )

    assert len(service.observed_contexts) >= 3
    assert all(context is service.prepared_context for context in service.observed_contexts)
    assert all(item is request for item in service.observed_requests)
    assert service.observed_execution_refs
    assert len(set(service.observed_execution_refs)) == 1
    assert service.observed_execution_refs[0].startswith("lease_")


def test_message_execution_config_rejects_invalid_time_and_excludes_proxy_state() -> None:
    """心跳/截止时间必须为正，token 消息协调器不得再耦合代理来源配置。"""

    with pytest.raises(ValueError, match="heartbeat_seconds"):
        MessageExecutionConfig(heartbeat_seconds=0)
    with pytest.raises(ValueError, match="deadline_seconds"):
        MessageExecutionConfig(deadline_seconds=0)
    coordinator = _coordinator(_ExecutionService(order=[]), _GovernanceStore([]))
    assert not hasattr(coordinator, "trusted_proxy_cidrs")


def test_rate_limit_rejection_stops_before_execution_and_preserves_retry_after() -> None:
    """限流拒绝必须在业务执行前返回，并携带稳定 Retry-After。"""

    order: list[str] = []
    service = _ExecutionService(order=order)
    store = _RejectingGovernanceStore(order)
    with pytest.raises(ConversationServiceError) as exc_info:
        asyncio.run(
            _coordinator(service, store).execute(
                conversation_id="conv_unit",
                request=ConversationMessageCreate(message_text="测试"),
                trace_id="trc_unit",
                trusted_context=service.prepared_context,
            )
        )
    assert exc_info.value.code is ErrorCode.RATE_LIMITED
    assert exc_info.value.headers == {"Retry-After": "7"}
    assert order == ["visibility", "completed_replay", "rate_and_lease"]


def test_completed_replay_does_not_consume_rate_or_lease() -> None:
    """已完成幂等响应重新授权后在限流前返回，且不产生治理状态。"""

    order: list[str] = []
    service = _ExecutionService(order=order, replay=_response())
    store = _GovernanceStore(order)
    result = asyncio.run(
        _coordinator(service, store).execute(
            conversation_id="conv_unit",
            request=ConversationMessageCreate(message_text="测试", idempotency_key_ref="idem_unit"),
            trace_id="trc_unit",
            trusted_context=service.prepared_context,
        )
    )

    assert result.message_id == "msg_assistant"
    assert order == ["visibility", "completed_replay", "authorize_response"]
    assert service.authorized_responses == [result]


@pytest.mark.parametrize("reason", (ErrorCode.AUTH_SESSION_REVOKED, ErrorCode.PERMISSION_EPOCH_CHANGED))
def test_completed_replay_rejects_access_revoked_after_projection(reason: ErrorCode) -> None:
    """投影完成之后撤权仍阻断旧回答交付，不重复执行消息或改写原完成事实。"""
    stream = io.StringIO()
    configure_logging("info", stream=stream)
    order: list[str] = []

    class RevokingService(_ExecutionService):
        revoked = False

        async def try_replay_completed_message(
            self,
            conversation_id: str,
            request: ConversationMessageCreate,
            *,
            trusted_context: TrustedContext,
        ) -> ConversationMessageData | None:
            response = await super().try_replay_completed_message(
                conversation_id,
                request,
                trusted_context=trusted_context,
            )
            self.revoked = True
            return response

        async def authorize_message_response(
            self,
            conversation_id: str,
            response: ConversationMessageData,
            *,
            trusted_context: TrustedContext,
        ) -> None:
            assert self.revoked and trusted_context is self.prepared_context
            assert conversation_id == response.conversation_id == "conv_unit" and response is self.replay
            self.order.append("revoked_before_delivery")
            raise ConversationServiceError(reason)

    original = _response()
    service = RevokingService(order=order, replay=original)
    with pytest.raises(ConversationServiceError) as failure:
        asyncio.run(
            _coordinator(service, _GovernanceStore(order)).execute(
                conversation_id="conv_unit",
                request=ConversationMessageCreate(message_text="测试", idempotency_key_ref="idem_unit"),
                trace_id="trc_unit",
                trusted_context=service.prepared_context,
            )
        )
    assert failure.value.code is reason and service.replay is original
    assert service.authorized_responses == []
    assert order == ["visibility", "completed_replay", "revoked_before_delivery"]
    lifecycle = [
        event
        for line in stream.getvalue().splitlines()
        if line.strip()
        for event in [json.loads(line)]
        if _diagnostic_context(event).get("operation_kind") == "message.execution"
    ]
    assert [event["status"] for event in lifecycle] == ["started", "rejected"]
    assert _diagnostic_context(lifecycle[1])["failure_stage"] == "authentication"
    assert _diagnostic_context(lifecycle[1])["error_code"] == reason.value
    assert _diagnostic_context(lifecycle[1])["outcome_reason"] == "rejected"


def test_session_expiring_during_execution_returns_auth_error_after_lease_release() -> None:
    """模型执行期间会话到期时，清理执行和租约后返回规范认证错误。"""

    stream = io.StringIO()
    configure_logging("info", stream=stream)
    order: list[str] = []
    service = _ExecutionService(order=order, execution_error=SessionAuthorizationError(ErrorCode.AUTH_SESSION_EXPIRED))

    with pytest.raises(ConversationServiceError) as exc_info:
        asyncio.run(
            _coordinator(service, _GovernanceStore(order)).execute(
                conversation_id="conv_unit",
                request=ConversationMessageCreate(message_text="测试", idempotency_key_ref="idem_expired"),
                trace_id="trc_expired",
                trusted_context=service.prepared_context,
            )
        )

    assert exc_info.value.code is ErrorCode.AUTH_SESSION_EXPIRED
    assert exc_info.value.status_code == 401
    assert order[:4] == ["visibility", "completed_replay", "rate_and_lease", "execute"]
    assert order.count("completed_replay") == 2
    assert order[-2:] == ["completed_replay", "release"]
    lifecycle = [
        event
        for line in stream.getvalue().splitlines()
        if line.strip()
        for event in [json.loads(line)]
        if _diagnostic_context(event).get("operation_kind") == "message.execution"
    ]
    assert [event["status"] for event in lifecycle] == ["started", "rejected"]
    assert _diagnostic_context(lifecycle[1])["failure_stage"] == "authentication"
    assert _diagnostic_context(lifecycle[1])["error_code"] == "AUTH_SESSION_EXPIRED"


def test_execution_deadline_cancels_old_execution_and_releases_lease() -> None:
    """总截止时间到达时必须取消业务执行、释放租约并返回 504。"""

    order: list[str] = []
    service = _ExecutionService(order=order, delay_seconds=10.0)
    store = _GovernanceStore(order)

    with pytest.raises(ConversationServiceError) as exc_info:
        asyncio.run(
            _coordinator(service, store, heartbeat_seconds=1.0, deadline_seconds=0.02).execute(
                conversation_id="conv_unit",
                request=ConversationMessageCreate(message_text="测试", idempotency_key_ref="idem_unit"),
                trace_id="trc_unit",
                trusted_context=service.prepared_context,
            )
        )

    assert exc_info.value.code is ErrorCode.REQUEST_TIMEOUT
    assert exc_info.value.status_code == 504
    assert service.cancelled is True
    assert order[-1] == "release"


def test_execution_deadline_records_late_ordinary_task_failure_once() -> None:
    """任务拒绝取消后产生的普通异常必须进入同一 Trace，不能被 504 终态吞掉。"""

    stream = io.StringIO()
    configure_logging("info", stream=stream)
    order: list[str] = []
    service = _ExecutionService(
        order=order,
        delay_seconds=10.0,
        cancellation_failure=True,
    )

    with pytest.raises(ConversationServiceError) as exc_info:
        asyncio.run(
            _coordinator(service, _GovernanceStore(order), heartbeat_seconds=1.0, deadline_seconds=0.02).execute(
                conversation_id="conv_unit",
                request=ConversationMessageCreate(message_text="测试", idempotency_key_ref="idem_unit"),
                trace_id="trc_unit",
                trusted_context=service.prepared_context,
            )
        )

    assert exc_info.value.code is ErrorCode.REQUEST_TIMEOUT
    failures = [
        json.loads(line)
        for line in stream.getvalue().splitlines()
        if json.loads(line).get("event_name") == "internal.failure"
    ]
    assert len(failures) == 1
    assert failures[0]["trace_id"] == "trc_unit"
    assert _diagnostic_context(failures[0])["failure_stage"] == "execution_cleanup_after_durable_commit"
    assert failures[0]["exception"]["message"] == "exception_details_withheld"
    assert "late execution cleanup failed" not in stream.getvalue()


def test_execution_cleanup_preserves_cancellation_from_mixed_exception_group() -> None:
    """混合异常组中的取消叶子不得被误当作本方直接取消而吞掉。"""

    order: list[str] = []
    service = _ExecutionService(
        order=order,
        delay_seconds=10.0,
        grouped_cancellation=True,
    )

    with pytest.raises(asyncio.CancelledError) as captured:
        asyncio.run(
            _coordinator(
                service,
                _GovernanceStore(order),
                heartbeat_seconds=1.0,
                deadline_seconds=0.02,
            ).execute(
                conversation_id="conv_unit",
                request=ConversationMessageCreate(
                    message_text="测试",
                    idempotency_key_ref="idem_grouped_cancel",
                ),
                trace_id="trc_grouped_cancel",
                trusted_context=service.prepared_context,
            )
        )

    assert captured.value.__cause__ is None
    assert "sensitive execution" not in repr(captured.value)
    assert "sensitive execution" not in repr(captured.value.__context__)
    assert service.cancelled is True
    assert order[-1] == "release"


def test_failed_idempotency_heartbeat_cancels_old_execution() -> None:
    """幂等 execution 续期 CAS 失败时旧执行不得继续运行或提交。"""

    order: list[str] = []
    service = _ExecutionService(order=order, delay_seconds=10.0, heartbeat_result=False)
    store = _GovernanceStore(order)

    with pytest.raises(ConversationServiceError) as exc_info:
        asyncio.run(
            _coordinator(service, store).execute(
                conversation_id="conv_unit",
                request=ConversationMessageCreate(message_text="测试", idempotency_key_ref="idem_unit"),
                trace_id="trc_unit",
                trusted_context=service.prepared_context,
            )
        )

    assert exc_info.value.code is ErrorCode.REQUEST_LEASE_LOST
    assert service.cancelled is True
    assert "request_heartbeat" in order
    assert "idempotency_heartbeat" in order
    assert order[-1] == "release"


def test_unexpected_clean_heartbeat_completion_fails_closed(monkeypatch: pytest.MonkeyPatch) -> None:
    """心跳任务若意外正常退出，也必须视为租约丢失并取消旧执行。

    参数:
        monkeypatch（pytest.MonkeyPatch）表示把无限心跳替换为意外正常返回的测试补丁。
    """

    order: list[str] = []
    service = _ExecutionService(order=order, delay_seconds=10.0)
    coordinator = _coordinator(service, _GovernanceStore(order))

    async def unexpected_heartbeat(**_kwargs: object) -> None:
        """模拟心跳协程未抛错却提前结束。

        参数:
            _kwargs（object）表示协调器传入但本替身不使用的心跳上下文关键字参数。
        """

    monkeypatch.setattr(coordinator, "_heartbeat_until_cancelled", unexpected_heartbeat)
    with pytest.raises(ConversationServiceError) as exc_info:
        asyncio.run(
            coordinator.execute(
                conversation_id="conv_unit",
                request=ConversationMessageCreate(message_text="测试", idempotency_key_ref="idem_unit"),
                trace_id="trc_unit",
                trusted_context=service.prepared_context,
            )
        )
    assert exc_info.value.code is ErrorCode.REQUEST_LEASE_LOST
    assert service.cancelled is True
    assert order[-1] == "release"


def test_stable_conversation_governance_key_changes_with_authorization_space() -> None:
    """相同会话引用在不同授权空间下必须产生不同治理键。"""

    first_space = "A" * 22
    second_space = "B" * 22
    first = stable_conversation_governance_key(first_space, "conv_unit")
    second = stable_conversation_governance_key(second_space, "conv_unit")

    assert first != second
    assert first == stable_conversation_governance_key(first_space, "conv_unit")


def test_stale_takeover_keeps_user_message_and_rejects_old_execution_commit(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """同请求接管必须复用用户消息，且旧 execution 的 final CAS 不得写入助手结果。"""

    current_time = {"value": now_utc()}
    monkeypatch.setattr(memory_store_module, "now_utc", lambda: current_time["value"])
    store = InMemoryConversationStore()
    owner = WorkbenchConversationOwner(TEST_AUTHORIZATION_SPACE_REF)
    add_test_conversation(
        store,
        StoredConversation(
            conversation_id="conv_unit",
            authorization_space_ref=owner,
            context_snapshot_ref="ctxs_unit",
            context_snapshot_hash="ctxh_unit",
            audit_ref="audit_unit",
        ),
    )
    first = store.reserve_message_idempotency(
        authorization_space_ref=owner,
        conversation_id="conv_unit",
        operation="message_send",
        idempotency_key_ref="idem_unit",
        request_hash="idemh_unit",
        retention_seconds=604_800,
        execution_ref="exec_old",
        in_progress_ttl_seconds=180,
    )
    assert first.status == "reserved"
    user_message = StoredMessage(
        message_id="msg_user",
        role=MessageRole.USER,
        created_at=current_time["value"],
        finish_reason=MessageFinishReason.COMPLETED,
        content_text="测试",
    )
    store.append_user_message_and_bind_idempotency(
        authorization_space_ref=owner,
        conversation_id="conv_unit",
        message=user_message,
        operation="message_send",
        idempotency_key_ref="idem_unit",
        request_hash="idemh_unit",
        execution_ref="exec_old",
    )
    assert store.heartbeat_message_idempotency(
        authorization_space_ref=owner,
        conversation_id="conv_unit",
        operation="message_send",
        idempotency_key_ref="idem_unit",
        request_hash="idemh_unit",
        execution_ref="exec_old",
        in_progress_ttl_seconds=180,
    )
    current_time["value"] += timedelta(seconds=181)

    takeover = store.reserve_message_idempotency(
        authorization_space_ref=owner,
        conversation_id="conv_unit",
        operation="message_send",
        idempotency_key_ref="idem_unit",
        request_hash="idemh_unit",
        retention_seconds=604_800,
        execution_ref="exec_new",
        in_progress_ttl_seconds=180,
    )
    assert takeover.status == "takeover"
    assert takeover.user_message_id == "msg_user"
    assistant_message = StoredMessage(
        message_id="msg_assistant",
        role=MessageRole.ASSISTANT,
        created_at=current_time["value"],
        finish_reason=MessageFinishReason.COMPLETED,
        content_text="完成",
    )

    with pytest.raises(ConversationServiceError) as old_commit_exc:
        store.append_assistant_message_and_complete_idempotency(
            authorization_space_ref=owner,
            conversation_id="conv_unit",
            message=assistant_message,
            operation="message_send",
            idempotency_key_ref="idem_unit",
            request_hash="idemh_unit",
            user_message_id="msg_user",
            response=_response(),
            execution_ref="exec_old",
        )
    assert old_commit_exc.value.code is ErrorCode.REQUEST_LEASE_LOST
    context_before_new_commit = store.get_conversation_context(
        authorization_space_ref=owner,
        conversation_id="conv_unit",
        history_limit=10,
    )
    assert context_before_new_commit is not None
    assert [item.message_id for item in context_before_new_commit.conversation.messages] == ["msg_user"]

    store.append_assistant_message_and_complete_idempotency(
        authorization_space_ref=owner,
        conversation_id="conv_unit",
        message=assistant_message,
        operation="message_send",
        idempotency_key_ref="idem_unit",
        request_hash="idemh_unit",
        user_message_id="msg_user",
        response=_response(),
        execution_ref="exec_new",
    )
    context_after_new_commit = store.get_conversation_context(
        authorization_space_ref=owner,
        conversation_id="conv_unit",
        history_limit=10,
    )
    assert context_after_new_commit is not None
    assert [item.message_id for item in context_after_new_commit.conversation.messages] == [
        "msg_user",
        "msg_assistant",
    ]
