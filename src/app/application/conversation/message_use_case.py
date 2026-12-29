"""消息 owner 可见性、幂等预占/接管、续权与失败转换用例。

本模块位于请求治理协调器与消息业务流之间，唯一拥有持久化幂等状态机入口。它不取得限流或请求租约，
不解析可信上下文，也不执行工具/知识查询/模型；业务流成功后由 finalizer 在同一事务完成幂等终态。
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from dataclasses import replace
from datetime import datetime
from typing import Protocol

from agent_contracts.foundation.exceptions import BoundaryFailureCapture, preserve_boundary_control_flow
from agent_contracts.knowledge.context import KnowledgeCallerDeadlineV1
from agent_contracts.observability.diagnostics import DiagnosticEvent, DiagnosticEventName
from agent_contracts.runtime.execution_dispatch import ExternalCallDispatch, bind_dispatch_recorder
from app.application.conversation.contracts import (
    AsyncConversationIdempotencyLifecyclePort,
    AsyncConversationIdempotencyReservationPort,
    AsyncConversationQueryPort,
    MessageProjectionRecovery,
)
from app.application.conversation.errors import ConversationServiceError, conversation_not_found_error
from app.application.conversation.finalization import AssistantResponseFinalizer, DurableMessageCommitReceipt
from app.application.conversation.idempotency import (
    MESSAGE_SEND_IDEMPOTENCY_OPERATION,
    MessageExecutionSuccessOutcome,
    MessageSubmission,
    message_execution_storage_key,
    message_idempotency_request_hash,
    message_scoped_idempotency_key_ref,
    require_message_execution_ref,
    resolve_message_idempotency_precheck,
)
from app.application.conversation.limits import ConversationServiceLimits
from app.application.conversation.message_actor import MessageActor
from app.observability.diagnostics import emit_diagnostic, emit_internal_failure
from app.schemas.conversation import AnswerTaskInteraction, ConversationMessageCreate, ConversationMessageData
from app.schemas.response import ErrorCode


class MessageFlowPort[ContextT](Protocol):
    """以原可信上下文受理任务交互；消息幂等层不将操作授权转换为 HTTP 身份。"""

    async def execute(
        self,
        conversation_id: str,
        request: ConversationMessageCreate,
        trace_id: str,
        *,
        trusted_context: ContextT,
        user_message_id: str,
        idempotency_key_ref: str | None,
        idempotency_request_hash: str | None,
        execution_ref: str,
        commit_receipt: DurableMessageCommitReceipt | None = None,
        caller_deadline: KnowledgeCallerDeadlineV1 | None = None,
        accepted_at: datetime | None = None,
    ) -> ConversationMessageData:
        """以原调用身份和期限受理任务交互，并返回固定轮次的消息关联。"""
        ...


class ConversationMessageUseCase[ContextT]:
    """执行消息可见性检查和持久化幂等生命周期。

    职责:
        在治理前验证 owner 可见性，在治理前或执行收口后回放已完成响应，预占/接管 execution，执行
        消息流并转换失败态或续权。

    边界:
        不解析可信上下文，不执行限流或请求租约，不直接调用工具/知识查询/模型，不自行提交助手终态。

    顺序与并发不变量:
        可见性和首次完成态回放由外层协调器在治理前调用；取得请求租约后才执行 ``send`` 中的幂等预占。
        执行异常收口后、释放租约前可通过同一完成态入口裁决已提交事务。stale takeover 复用已绑定用户
        消息，所有续权、失败转换与 final commit 均以同一 execution ref 做 CAS。
    """

    def __init__(
        self,
        query_store: AsyncConversationQueryPort,
        idempotency_reservations: AsyncConversationIdempotencyReservationPort,
        idempotency_lifecycle: AsyncConversationIdempotencyLifecyclePort,
        message_flow: MessageFlowPort[ContextT],
        new_ref: Callable[[str], str],
        limits: ConversationServiceLimits,
        *,
        actor_for: Callable[[ContextT], MessageActor],
        narrow_context: Callable[[ContextT, tuple[str, ...] | None], ContextT],
        finalizer: AssistantResponseFinalizer | None = None,
        recover_task_projection: Callable[[MessageProjectionRecovery, ContextT], Awaitable[None]] | None = None,
    ) -> None:
        """保存消息幂等状态机所需的窄端口。

        参数:
            query_store（AsyncConversationQueryPort）表示治理前 owner 可见性查询端口。
            idempotency_reservations（AsyncConversationIdempotencyReservationPort）表示完成态读取与原子预占端口。
            idempotency_lifecycle（AsyncConversationIdempotencyLifecyclePort）表示 execution 续权和失败转换端口。
            message_flow（MessageFlowPort[ContextT]）表示已获 execution 权后的统一任务受理与状态消息提交。
            new_ref（Callable[[str], str]）表示新请求生成用户消息引用的不可预测引用函数。
            limits（ConversationServiceLimits）表示幂等保留期和处理中失效时间。
            actor_for（Callable[[ContextT], MessageActor]）表示最小消息身份投影，不签发执行授权。
            narrow_context（Callable[[ContextT, tuple[str, ...] | None], ContextT]）表示按会话上限收窄 Scope。
            finalizer（AssistantResponseFinalizer | None）表示消息结果的唯一提交器，包含普通、资料及任务交接。
            recover_task_projection 表示按原受理身份只读重建任务轮投影的用例，不接受重新执行。
        """

        self._query_store = query_store
        self._idempotency_reservations = idempotency_reservations
        self._idempotency_lifecycle = idempotency_lifecycle
        self._message_flow = message_flow
        self._new_ref = new_ref
        self._limits = limits
        self._finalizer = finalizer
        self._recover_task_projection = recover_task_projection
        self._actor_for, self._narrow_context = actor_for, narrow_context

    def _narrow(self, context: ContextT, ceiling: tuple[str, ...] | None) -> ContextT:
        """收窄适配只能精确取 Scope 交集，不得更换 owner、幂等分区或恢复撤销权限。"""
        actor = self._actor_for(context)
        expected = (
            actor
            if ceiling is None
            else replace(actor, scope_refs=tuple(sorted(set(actor.scope_refs).intersection(ceiling))))
        )
        narrowed = self._narrow_context(context, ceiling)
        if self._actor_for(narrowed) != expected:
            raise ValueError("消息上下文收窄改变了身份或未遵守 Scope 上限")
        return narrowed

    async def ensure_visible(self, conversation_id: str, *, trusted_context: ContextT) -> ContextT:
        """在限流和租约前统一验证当前 owner 的会话可见性。

        参数:
            conversation_id（str）表示目标会话脱敏引用。
            trusted_context（ContextT）表示请求入口唯一解析的可信主体上下文。

        返回:
            ContextT: 保持当前认证当前身份与授权状态，并应用会话显式候选 Scope 上限后的不可变上下文。

        异常:
            ConversationServiceError: 会话不存在、已删除或属于其他 owner 时统一抛出相同 404。
        """

        actor = self._actor_for(trusted_context)
        context = await self._query_store.get_conversation_context(
            authorization_space_ref=actor.authorization_space_ref,
            conversation_id=conversation_id,
            history_limit=0,
        )
        if context is None:
            raise conversation_not_found_error()
        return self._narrow(
            trusted_context,
            context.conversation.scope_ceiling_refs,
        )

    async def try_replay_completed(
        self,
        conversation_id: str,
        request: ConversationMessageCreate,
        *,
        trusted_context: ContextT,
    ) -> ConversationMessageData | None:
        """按同一请求语义只回放已完成幂等响应。

        参数:
            conversation_id（str）表示 owner 已验证可见的会话引用。
            request（ConversationMessageCreate）表示当前消息请求。
            trusted_context（ContextT）表示本请求唯一的可信主体上下文。

        返回:
            ConversationMessageData | None: 命中完成态时返回响应；缺失、失败、冲突或处理中均返回 ``None``。
            治理前调用由取得请求租约后的原子预占重新裁决，执行收口后调用则保留原失败。
        """

        actor = self._actor_for(trusted_context)
        idempotency_key_ref = request.idempotency_key_ref
        if idempotency_key_ref is None:
            return None
        storage_key_ref = message_scoped_idempotency_key_ref(
            actor.idempotency_scope_ref,
            idempotency_key_ref,
        )
        reservation = await self._idempotency_reservations.get_message_idempotency(
            authorization_space_ref=actor.authorization_space_ref,
            conversation_id=conversation_id,
            operation=MESSAGE_SEND_IDEMPOTENCY_OPERATION,
            idempotency_key_ref=storage_key_ref,
            request_hash=message_idempotency_request_hash(request),
            retention_seconds=self._limits.message_idempotency_retention_seconds,
        )
        if reservation is not None and reservation.status == "replay":
            return reservation.response
        return None

    async def read_submission(
        self,
        conversation_id: str,
        idempotency_key_ref: str,
        *,
        trusted_context: ContextT,
    ) -> MessageSubmission | None:
        """恢复当前消息主体分区内可提交的原投影，再读取原提交关联。

        核对可能补写原消息，但不创建任务或重派模型、工具；返回值不携带消息正文。
        """
        trusted_context = await self.ensure_visible(conversation_id, trusted_context=trusted_context)
        actor = self._actor_for(trusted_context)
        storage_key = message_scoped_idempotency_key_ref(actor.idempotency_scope_ref, idempotency_key_ref)
        if self._finalizer is not None:
            await self._finalizer.recover_submission(
                authorization_space_ref=actor.authorization_space_ref,
                conversation_id=conversation_id,
                storage_key_ref=storage_key,
            )
        if self._recover_task_projection is not None:
            recovery = await self._idempotency_reservations.read_message_projection_recovery(
                authorization_space_ref=actor.authorization_space_ref, conversation_id=conversation_id,
                idempotency_key_ref=storage_key)
            if recovery is not None:
                await self._recover_task_projection(recovery, trusted_context)
        return await self._idempotency_reservations.read_message_submission(
            authorization_space_ref=actor.authorization_space_ref,
            conversation_id=conversation_id,
            operation=MESSAGE_SEND_IDEMPOTENCY_OPERATION,
            idempotency_key_ref=storage_key,
        )

    async def heartbeat(
        self,
        conversation_id: str,
        request: ConversationMessageCreate,
        *,
        trusted_context: ContextT,
        execution_ref: str,
    ) -> bool:
        """以 execution ref CAS 续期消息幂等执行权。

        参数:
            conversation_id（str）表示 owner 已验证可见的会话引用。
            request（ConversationMessageCreate）表示定位原幂等记录的消息语义与幂等引用。
            trusted_context（ContextT）表示本请求唯一的可信主体上下文。
            execution_ref（str）表示请求租约与幂等记录共享的当前执行引用。

        返回:
            bool: 非幂等消息无需持久化续权并返回 ``True``；幂等记录 CAS 成功时返回 ``True``。

        异常:
            ValueError: execution 引用为空、不安全或超长时抛出。
        """

        execution_ref = require_message_execution_ref(execution_ref)
        actor = self._actor_for(trusted_context)
        idempotency_key_ref = request.idempotency_key_ref
        storage_key_ref = message_execution_storage_key(actor.idempotency_scope_ref, idempotency_key_ref, execution_ref)
        return await self._idempotency_lifecycle.heartbeat_message_idempotency(
            authorization_space_ref=actor.authorization_space_ref,
            conversation_id=conversation_id,
            operation=MESSAGE_SEND_IDEMPOTENCY_OPERATION,
            idempotency_key_ref=storage_key_ref,
            request_hash=message_idempotency_request_hash(request),
            execution_ref=execution_ref,
            in_progress_ttl_seconds=self._limits.message_idempotency_in_progress_ttl_seconds,
        )

    async def send(
        self,
        conversation_id: str,
        request: ConversationMessageCreate,
        trace_id: str,
        *,
        trusted_context: ContextT,
        execution_ref: str,
        report_execution_outcome: Callable[[MessageExecutionSuccessOutcome], None] | None = None,
        commit_receipt: DurableMessageCommitReceipt | None = None,
        caller_deadline: KnowledgeCallerDeadlineV1 | None = None,
    ) -> ConversationMessageData:
        """预占或接管幂等 execution，并执行一次消息业务流。

        参数:
            conversation_id（str）表示 owner 已在治理前验证可见的会话引用。
            request（ConversationMessageCreate）表示当前消息请求。
            trace_id（str）表示服务端请求关联标识。
            trusted_context（ContextT）表示已核对会话可见性与 Scope 上限、贯穿回放、治理与任务受理的上下文。
            execution_ref（str）表示请求租约生成且预占、续权、失败转换和 final commit 共用的执行引用。
            report_execution_outcome（Callable[[MessageExecutionSuccessOutcome], None] | None）表示可选的
                内部成功裁决回调，只接收新提交、重放或接管闭集状态，不接收正文或存储对象。
            commit_receipt（DurableMessageCommitReceipt | None）表示可选的请求内 final transaction 收据，
                仅携带已经公开治理的持久响应。
            caller_deadline（KnowledgeCallerDeadlineV1 | None）表示入口固定的原执行双时钟截止。

        返回:
            ConversationMessageData: 新执行的原子提交结果或预占时发现的已完成重放响应。

        异常:
            ConversationServiceError: 幂等冲突、处理中、会话不可见、execution 转移或业务流失败时抛出。
            ValueError: execution 引用为空、不安全或超长时抛出。

        幂等与副作用:
            新预占生成一个用户消息引用；stale takeover 复用已绑定引用。业务流异常、取消或超时时，
            按原耐久阶段将当前 execution 转为未派发失败或外呼未知，冻结计划保留；旧执行不能覆盖接管者。
        """

        execution_ref = require_message_execution_ref(execution_ref)
        actor = self._actor_for(trusted_context)
        current = await self._query_store.get_conversation_context(
            authorization_space_ref=actor.authorization_space_ref,
            conversation_id=conversation_id,
            history_limit=0,
        )
        if current is None:
            raise conversation_not_found_error()
        trusted_context = self._narrow(
            trusted_context,
            current.conversation.scope_ceiling_refs,
        )
        actor = self._actor_for(trusted_context)
        if self._finalizer is not None:
            key = (
                None
                if request.idempotency_key_ref is None
                else message_scoped_idempotency_key_ref(
                    actor.idempotency_scope_ref,
                    request.idempotency_key_ref,
                )
            )
            _resolved, recovered = await self._finalizer.recover_pending_message_finalization(
                authorization_space_ref=actor.authorization_space_ref,
                conversation_id=conversation_id,
                idempotency_key_ref=key,
                request_hash=message_idempotency_request_hash(request),
            )
            if recovered is not None:
                if report_execution_outcome is not None:
                    report_execution_outcome("idempotency_replayed")
                return recovered
        emit_diagnostic(
            DiagnosticEvent(
                event_name=DiagnosticEventName.CONVERSATION_INPUT,
                trace_id=trace_id,
                operation_id=execution_ref,
                status="accepted",
                context={
                    "conversation_id": conversation_id,
                    "input_characters": len(request.interaction.answer.text
                                            if isinstance(request.interaction, AnswerTaskInteraction)
                                            else request.message_text or ""),
                },
            )
        )
        idempotency_key_ref = request.idempotency_key_ref
        storage_key_ref = message_execution_storage_key(actor.idempotency_scope_ref, idempotency_key_ref, execution_ref)
        request_hash = message_idempotency_request_hash(request)
        try:
            reservation = await self._idempotency_reservations.reserve_message_idempotency(
                authorization_space_ref=actor.authorization_space_ref,
                conversation_id=conversation_id,
                operation=MESSAGE_SEND_IDEMPOTENCY_OPERATION,
                idempotency_key_ref=storage_key_ref,
                request_hash=request_hash,
                retention_seconds=self._limits.message_idempotency_retention_seconds,
                execution_ref=execution_ref,
                in_progress_ttl_seconds=self._limits.message_idempotency_in_progress_ttl_seconds,
            )
        except asyncio.CancelledError as cancellation:
            # 阻塞 Store 会先收口已经提交的预占事务再传播取消，此时返回值虽未发布，记录却可能已经
            # 进入 in_progress。已知 execution 的 CAS 失败转换必须独立持有到终态，避免请求永久占位。
            await self._settle_cancelled_reservation(
                conversation_id,
                trace_id=trace_id,
                authorization_space_ref=actor.authorization_space_ref,
                storage_key_ref=storage_key_ref,
                request_hash=request_hash,
                execution_ref=execution_ref,
            )
            raise cancellation from None
        if reservation.status == "prepared":
            if self._finalizer is None:
                raise ConversationServiceError(ErrorCode.SERVICE_NOT_READY)
            _resolved, recovered = await self._finalizer.recover_pending_message_finalization(
                authorization_space_ref=actor.authorization_space_ref,
                conversation_id=conversation_id,
                idempotency_key_ref=storage_key_ref,
                request_hash=request_hash,
            )
            if recovered is None:
                raise ConversationServiceError(ErrorCode.IDEMPOTENCY_IN_PROGRESS)
            return recovered
        replay = resolve_message_idempotency_precheck(reservation)
        if replay is not None:
            if report_execution_outcome is not None:
                report_execution_outcome("idempotency_replayed")
            return replay
        if report_execution_outcome is not None:
            report_execution_outcome("idempotency_takeover" if reservation.status == "takeover" else "committed")
        user_message_id = reservation.user_message_id or self._new_ref("msg")
        if reservation.accepted_at is None:
            raise RuntimeError("消息预占记录缺少原受理时点")
        primary_failure: BaseException | None = None
        cleanup_failure: BoundaryFailureCapture[None] | None = None

        async def record_dispatch(dispatch: ExternalCallDispatch) -> None:
            """派发许可来自原记录的独立耐久事务，不来自租约超时或内存观察。"""
            await self._idempotency_lifecycle.register_message_dispatch(
                authorization_space_ref=actor.authorization_space_ref,
                conversation_id=conversation_id,
                operation=MESSAGE_SEND_IDEMPOTENCY_OPERATION,
                idempotency_key_ref=storage_key_ref,
                request_hash=request_hash,
                execution_ref=execution_ref,
                dispatch=dispatch,
            )

        try:
            with bind_dispatch_recorder(record_dispatch):
                return await self._message_flow.execute(
                    conversation_id,
                    request,
                    trace_id,
                    trusted_context=trusted_context,
                    user_message_id=user_message_id,
                    accepted_at=reservation.accepted_at,
                    idempotency_key_ref=storage_key_ref,
                    idempotency_request_hash=request_hash,
                    execution_ref=execution_ref,
                    commit_receipt=commit_receipt,
                    caller_deadline=caller_deadline,
                )
        except BaseException as error:
            primary_failure = error
            cleanup_failure = BoundaryFailureCapture(lambda _error: None)
            with cleanup_failure:
                await self._idempotency_lifecycle.fail_message_idempotency(
                    authorization_space_ref=actor.authorization_space_ref,
                    conversation_id=conversation_id,
                    operation=MESSAGE_SEND_IDEMPOTENCY_OPERATION,
                    idempotency_key_ref=storage_key_ref,
                    request_hash=request_hash,
                    execution_ref=execution_ref,
                )

        if primary_failure is None or cleanup_failure is None:
            raise RuntimeError("消息幂等失败清理结束但没有主失败")
        emit_internal_failure(
            cleanup_failure.source_exception,
            trace_id=trace_id,
            operation_id=execution_ref,
            context={
                "failure_stage": "idempotency_failure_cleanup",
                "conversation_id": conversation_id,
            },
        )
        # 失败态转换属于主执行失败后的补偿动作：普通补偿故障不能覆盖任务受理或回执提交的
        # 原始失败。若主失败不是控制流，补偿期间新到达的取消或进程退出仍按运行时语义传播。
        if preserve_boundary_control_flow(primary_failure) is None:
            cleanup_failure.raise_control_flow()
        raise primary_failure

    async def _settle_cancelled_reservation(
        self,
        conversation_id: str,
        *,
        trace_id: str,
        authorization_space_ref: str,
        storage_key_ref: str,
        request_hash: str,
        execution_ref: str,
    ) -> None:
        """持有预占取消补偿，直到对应 execution 不再遗留处理中记录。

        参数:
            conversation_id（str）表示预占可能已经写入的会话引用。
            trace_id（str）表示触发取消补偿的原请求 Trace。
            authorization_space_ref（str）表示从同一原上下文取得的 owner 分区。
            storage_key_ref（str）表示已投影到原认证或操作分区的内部幂等键。
            request_hash（str）表示预占时使用的规范化请求摘要。
            execution_ref（str）表示仅允许清理本次预占结果的 execution 引用。

        返回:
            None: CAS 清理任务成功、自然无操作或失败并完成结果消费后返回；调用方继续传播首次取消。

        并发与取消:
            清理任务与父任务取消隔离；等待期间重复取消只中断当前 shield 等待，不能撤销真实清理所有权。
            记录不存在、已被接管或已进入完成态时，Store CAS 自然无操作。
        """

        cleanup_task = asyncio.create_task(
            self._idempotency_lifecycle.fail_message_idempotency(
                authorization_space_ref=authorization_space_ref,
                conversation_id=conversation_id,
                operation=MESSAGE_SEND_IDEMPOTENCY_OPERATION,
                idempotency_key_ref=storage_key_ref,
                request_hash=request_hash,
                execution_ref=execution_ref,
            ),
            name="message-idempotency-reservation-cancel-cleanup",
        )
        while not cleanup_task.done():
            try:
                await asyncio.shield(cleanup_task)
            except asyncio.CancelledError:
                # 首次取消由 send 保存；后续取消不得把唯一补偿任务遗留到请求结束之后。
                continue
            except BaseException:
                break
        cleanup_failure = BoundaryFailureCapture(lambda _error: None)
        with cleanup_failure:
            cleanup_task.result()
        emit_internal_failure(
            cleanup_failure.source_exception,
            trace_id=trace_id,
            operation_id=execution_ref,
            context={
                "failure_stage": "cancelled_reservation_cleanup",
                "conversation_id": conversation_id,
            },
        )
