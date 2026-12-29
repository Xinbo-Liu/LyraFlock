"""编排消息受理的可见性、完成态复读、限流、请求租约、心跳和回执提交截止。

本模块通过会话执行端口和请求治理端口协调请求。HTTP 路由提供认证入口确认的非秘密身份引用键，
不得自行调整执行顺序；持久化幂等预占、等待、接管和复用由 ``message_use_case`` 裁决，具体
PostgreSQL 事务与 CAS、模型、工具和网络实现均位于下游边界。执行异常时，协调器在释放请求租约前先读取请求内
最终提交收据；有幂等引用的请求还会复读 durable 完成态，避免数据库已提交而等待者收到伪失败。
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import datetime, timedelta
from time import monotonic
from typing import Any, Protocol

from agent_contracts.foundation.exceptions import BoundaryFailureCapture, preserve_boundary_control_flow
from agent_contracts.knowledge.context import KnowledgeCallerDeadlineV1
from agent_contracts.observability.http import HttpFailureStage, OperationKind
from agent_contracts.runtime.execution_budget import ExecutionBudget, ExecutionBudgetExhausted, bind_execution_budget
from app.application.auth.session import SessionAuthorizationError
from app.application.conversation.errors import ConversationServiceError
from app.application.conversation.finalization import DurableMessageCommitReceipt
from app.application.conversation.idempotency import (
    MessageExecutionSuccessOutcome,
    message_scoped_idempotency_key_ref,
)
from app.application.conversation.message_actor import MessageActor
from app.application.error_registry import RetrySemantics, error_spec
from app.application.request_governance import (
    MessageRequestGovernorPort,
    RateLimitRejection,
    stable_conversation_governance_key,
)
from app.observability.diagnostics import emit_internal_failure
from app.observability.events import OperationObservation, observe_operation
from app.schemas.conversation import ConversationMessageCreate, ConversationMessageData
from app.schemas.response import ErrorCode


class MessageExecutionServicePort[ContextT](Protocol):
    """协调器依赖的会话消息执行端口。

    职责:
        提供 owner 可见性检查、完成态读取、消息执行、幂等执行权续期和响应交付授权。

    边界:
        协调器不依赖具体 Store、模型或工具；实现不得自行重复获取 HTTP 身份上下文。

    实现约束:
        所有写入必须绑定传入的可信主体与 execution ref，并以 CAS 阻止旧执行提交终态。
    """

    async def prepare_message_execution(
        self,
        conversation_id: str,
        *,
        trusted_context: ContextT,
    ) -> ContextT:
        """使用路由显式传入的上下文确认授权空间可见性。

        参数:
            conversation_id（str）表示待发送消息的会话引用。
            trusted_context（ContextT）表示认证入口为本请求投影的来源绑定授权快照。

        返回:
            ContextT: 本请求后续步骤必须复用的请求级可信授权上下文。
        """

    async def authorize_message_response(self, conversation_id: str, response: ConversationMessageData,
                                         *, trusted_context: ContextT) -> None:
        """持久化收据只证明提交事实，向本次请求交付前仍核当前来源授权。"""

    async def try_replay_completed_message(
        self,
        conversation_id: str,
        request: ConversationMessageCreate,
        *,
        trusted_context: ContextT,
    ) -> ConversationMessageData | None:
        """在治理前或失败收口后读取已完成的幂等响应。

        参数:
            conversation_id（str）表示 owner 限定的目标会话引用。
            request（ConversationMessageCreate）表示可选携带幂等引用的规范消息请求；无幂等引用时
                本能力返回 ``None``。
            trusted_context（ContextT）表示本请求唯一的可信主体与 Scope 快照。

        返回:
            ConversationMessageData | None: 命中完成态时返回响应；治理前未命中时继续固定顺序，失败
            收口后未命中时保留原执行失败。
        """

    async def send_message(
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
        """在已持有请求租约后预占幂等记录并执行消息链路。

        参数:
            conversation_id（str）表示 owner 限定的目标会话引用。
            request（ConversationMessageCreate）表示已校验且可选携带幂等引用的消息请求。
            trace_id（str）表示生命周期边界选择的请求关联引用。
            trusted_context（ContextT）表示已核对会话可见性与 Scope 上限、由后续各步骤复用的可信上下文对象。
            execution_ref（str）表示请求治理租约生成并与幂等 CAS 共同绑定的非空执行引用。
            report_execution_outcome（Callable[[MessageExecutionSuccessOutcome], None] | None）表示可选的
                内部成功裁决回调，只接收闭集结果。
            commit_receipt（DurableMessageCommitReceipt | None）表示可选的请求内 final transaction 收据，
                只接收已经公开治理且确认提交的响应。
            caller_deadline（KnowledgeCallerDeadlineV1 | None）表示原执行入口形成的双时钟截止。

        返回:
            ConversationMessageData: 原子提交的任务受理回执或原幂等回执。
        """

    async def heartbeat_message_execution(
        self,
        conversation_id: str,
        request: ConversationMessageCreate,
        *,
        trusted_context: ContextT,
        execution_ref: str,
    ) -> bool:
        """以 execution ref CAS 续期原持久执行权，公开键和内部键使用同一规则。

        参数:
            conversation_id（str）表示 owner 限定的目标会话引用。
            request（ConversationMessageCreate）表示原消息语义及可选幂等引用。
            trusted_context（ContextT）表示本请求唯一的可信主体上下文。
            execution_ref（str）表示当前执行声称持有的唯一执行引用。

        返回:
            bool: 原请求摘要和 execution ref 均匹配且续期成功时为 ``True``；无公开键也续期
            本次内部执行记录，请求租约由协调器独立续期。
        """


@dataclass(frozen=True, slots=True)
class MessageExecutionConfig:
    """消息执行协调参数。

    字段:
        heartbeat_seconds（float）表示请求租约和幂等执行权的续期间隔秒数。
        deadline_seconds（float）表示消息受理及回执提交的请求截止秒数；后台任务使用原执行轮的独立截止。
        clock（Callable[[], tuple[datetime, int]] | None）表示组合根注入的 UTC 和 CLOCK_BOOTTIME；
            未配置不能运行知识消息。
    """

    heartbeat_seconds: float = 30.0
    deadline_seconds: float = 45.0
    clock: Callable[[], tuple[datetime, int]] | None = None
    maximum_deadline: datetime | None = None

    def __post_init__(self) -> None:
        """拒绝非正时间配置。

        异常:
            ValueError: 心跳间隔或请求截止秒数不大于零时抛出。
        """

        if self.heartbeat_seconds <= 0:
            raise ValueError("heartbeat_seconds 必须大于 0")
        if self.deadline_seconds <= 0:
            raise ValueError("deadline_seconds 必须大于 0")
        if self.maximum_deadline is not None and (self.maximum_deadline.tzinfo is None or self.clock is None):
            raise ValueError("外层截止必须含时区并绑定同一受信时钟")


class _LeaseLostError(RuntimeError):
    """内部心跳检测到请求租约或幂等 execution 已丢失。"""


class MessageExecutionCoordinator[ContextT]:
    """唯一拥有消息可见性、完成态复读、限流、租约、执行和释放顺序的协调器。"""

    def __init__(
        self,
        service: MessageExecutionServicePort[ContextT],
        request_governor: MessageRequestGovernorPort,
        config: MessageExecutionConfig | None = None,
        *,
        actor_for: Callable[[ContextT], MessageActor],
    ) -> None:
        """保存显式端口和有界执行参数。

        参数:
            service（MessageExecutionServicePort[ContextT]）表示 owner 可见性、幂等状态与消息执行用例端口。
            request_governor（MessageRequestGovernorPort）表示限流和请求租约的唯一治理端口。
            config（MessageExecutionConfig | None）表示请求心跳及消息受理、回执提交的截止；为空时使用冻结默认值。
            actor_for（Callable[[ContextT], MessageActor]）表示从真实入站或操作上下文投影最小消息身份。

        副作用:
            构造过程不访问 Store、不取得租约也不创建后台任务；资源只在 ``execute`` 调用期间持有。
        """

        self._service = service
        self._request_governor = request_governor
        self._config = config or MessageExecutionConfig()
        self._actor_for = actor_for

    async def execute(
        self,
        *,
        conversation_id: str,
        request: ConversationMessageCreate,
        trace_id: str,
        trusted_context: ContextT,
        caller_deadline: KnowledgeCallerDeadlineV1 | None = None,
    ) -> ConversationMessageData:
        """按固定顺序执行一次消息请求。

        参数:
            conversation_id（str）表示目标会话引用。
            request（ConversationMessageCreate）表示已通过同一消息 Schema 校验的请求。
            trace_id（str）表示生命周期边界选择的请求关联引用。
            trusted_context（ContextT）表示真实入站认证或已受理操作的原上下文；准备步骤核对 owner，
                并应用会话 Scope 上限。
            caller_deadline（KnowledgeCallerDeadlineV1 | None）表示已受理操作的原双时钟截止，不能被新消息续期。

        返回:
            ConversationMessageData: 新受理回执或已完成幂等回执。

        异常:
            ConversationServiceError: owner 不可见、限流、幂等冲突、超时或租约丢失时抛出。
            asyncio.CancelledError: 客户端断开或应用关闭时，在执行任务收口和 durable 完成态复读后传播；
                未完成记录由会话服务按原 execution 和耐久阶段结清失败或保留未知义务。
        """

        actor = self._actor_for(trusted_context)
        duration = self._config.deadline_seconds
        if self._config.maximum_deadline is not None:
            assert self._config.clock is not None
            remaining = (self._config.maximum_deadline - self._config.clock()[0]).total_seconds()
            duration = max(0.0, min(duration, remaining))
        if caller_deadline is not None:
            if self._config.clock is None:
                raise ValueError("消息原截止需要同一受信双时钟")
            current_utc, current_boottime = self._config.clock()
            duration = max(
                0.0,
                min(
                    duration,
                    (caller_deadline.expires_at - current_utc).total_seconds(),
                    (caller_deadline.deadline_boottime_ns - current_boottime) / 1_000_000_000,
                ),
            )
        budget = ExecutionBudget(monotonic() + duration)
        observation_fields: dict[str, str | int | None] = {
            "conversation_ref": conversation_id,
        }
        if request.idempotency_key_ref is not None:
            observation_fields["idempotency_ref"] = message_scoped_idempotency_key_ref(
                actor.idempotency_scope_ref,
                request.idempotency_key_ref,
            )
        domain_error: ConversationServiceError | None = None
        post_commit_control_failure: BaseException | None = None
        with observe_operation(
            trace_id=trace_id,
            operation_kind=OperationKind.MESSAGE_EXECUTION,
            fields=observation_fields,
        ) as observation:
            try:
                trusted_context = await self._service.prepare_message_execution(
                    conversation_id,
                    trusted_context=trusted_context,
                )
                prepared_actor = self._actor_for(trusted_context)
                if (
                    prepared_actor.authorization_space_ref != actor.authorization_space_ref
                    or prepared_actor.idempotency_scope_ref != actor.idempotency_scope_ref
                    or prepared_actor.account_rate_key != actor.account_rate_key
                    or not set(prepared_actor.scope_refs) <= set(actor.scope_refs)
                ):
                    raise ValueError("消息准备不得替换原身份或扩大 Scope")
                actor = prepared_actor
                replay = await self._service.try_replay_completed_message(
                    conversation_id,
                    request,
                    trusted_context=trusted_context,
                )
                if replay is not None:
                    await self._service.authorize_message_response(
                        conversation_id,
                        replay,
                        trusted_context=trusted_context,
                    )
                    observation.succeed(
                        fields={
                            "message_ref": replay.message_id,
                            "outcome_reason": "idempotency_replayed",
                        }
                    )
                    return replay
                if budget.deadline <= monotonic():
                    raise ConversationServiceError(ErrorCode.REQUEST_TIMEOUT)
                if self._config.clock is not None:
                    started_at, started_boottime_ns = self._config.clock()
                    remaining = budget.remaining(self._config.deadline_seconds)
                    expires_at = started_at + timedelta(seconds=remaining)
                    deadline_boottime = started_boottime_ns + int(remaining * 1_000_000_000)
                    if caller_deadline is not None:
                        expires_at = min(expires_at, caller_deadline.expires_at)
                        deadline_boottime = min(deadline_boottime, caller_deadline.deadline_boottime_ns)
                    caller_deadline = KnowledgeCallerDeadlineV1(expires_at, deadline_boottime)
                governance_key = stable_conversation_governance_key(
                    actor.authorization_space_ref,
                    conversation_id,
                )
                lease_or_rejection = await self._request_governor.acquire_message_send(
                    account_key=actor.account_rate_key,
                    conversation_id=governance_key,
                )
                if isinstance(lease_or_rejection, RateLimitRejection):
                    retry_after = str(lease_or_rejection.retry_after_seconds)
                    raise ConversationServiceError(
                        ErrorCode.RATE_LIMITED,
                        details={"reason": lease_or_rejection.reason, "retry_after_seconds": retry_after},
                        headers={"Retry-After": retry_after},
                    )

                lease = lease_or_rejection
                execution_outcome: MessageExecutionSuccessOutcome = "committed"
                execution_outcome_reported = False
                commit_receipt = DurableMessageCommitReceipt()

                def report_execution_outcome(outcome: MessageExecutionSuccessOutcome) -> None:
                    """保存应用幂等状态机在本次 execution 中作出的成功裁决。

                    参数:
                        outcome（MessageExecutionSuccessOutcome）表示成功响应来自全新提交、已完成重放或
                            旧执行接管；该闭集值只覆盖终态观测分类，不接收消息正文或存储对象。
                    """

                    nonlocal execution_outcome, execution_outcome_reported
                    execution_outcome = outcome
                    execution_outcome_reported = True

                async def run_execution() -> ConversationMessageData:
                    """消息受理和回执提交共用原请求的剩余预算。"""
                    with bind_execution_budget(budget):
                        return await self._service.send_message(
                            conversation_id,
                            request,
                            trace_id,
                            trusted_context=trusted_context,
                            execution_ref=lease.lease_id,
                            report_execution_outcome=report_execution_outcome,
                            commit_receipt=commit_receipt,
                            caller_deadline=caller_deadline,
                        )

                execution_task: asyncio.Task[ConversationMessageData] | None = None
                heartbeat_task: asyncio.Task[None] | None = None
                execution_result: tuple[ConversationMessageData, MessageExecutionSuccessOutcome] | None = None
                execution_failure: BaseException | None = None
                lease_release_failed = False
                execution_cleanup_failure = BoundaryFailureCapture(lambda _error: False)
                heartbeat_cleanup_failure = BoundaryFailureCapture(lambda _error: False)
                replay_after_failure = BoundaryFailureCapture(lambda _error: False)
                release_failure = BoundaryFailureCapture(lambda _error: True)
                release_control_failure: BaseException | None = None
                durable_execution_control_failure: BaseException | None = None

                def settled_execution_result() -> tuple[ConversationMessageData, MessageExecutionSuccessOutcome] | None:
                    """读取已经结束的权威执行结果，不等待或取消仍在运行的任务。

                    返回:
                        tuple[ConversationMessageData, MessageExecutionSuccessOutcome] | None:
                        finalizer 已结束时返回其公开响应和幂等裁决；任务未创建或仍运行时返回 ``None``。

                    异常:
                        BaseException: 执行任务已经以领域失败、未知失败或控制流结束时原样传播。
                    """

                    if execution_task is None or not execution_task.done():
                        return None
                    return execution_task.result(), execution_outcome

                execution_operation = run_execution()
                heartbeat_operation = self._heartbeat_until_cancelled(
                    conversation_id=conversation_id,
                    request=request,
                    trusted_context=trusted_context,
                    execution_ref=lease.lease_id,
                    renew_request_lease=lease.renew,
                )
                try:
                    execution_task = asyncio.create_task(execution_operation)
                    heartbeat_task = asyncio.create_task(heartbeat_operation)
                    try:
                        async with asyncio.timeout_at(
                            asyncio.get_running_loop().time() + max(0.0, budget.deadline - monotonic())
                        ):
                            done, _pending = await asyncio.wait(
                                {execution_task, heartbeat_task},
                                return_when=asyncio.FIRST_COMPLETED,
                            )
                            if execution_task in done:
                                # send_message 只会在 finalizer 原子提交完成后返回；同一轮心跳结果不得推翻
                                # 已经持久化的权威主结果。
                                execution_result = settled_execution_result()
                            else:
                                await heartbeat_task
                                raise _LeaseLostError("心跳任务意外结束")
                    except ExecutionBudgetExhausted as exc:
                        raise ConversationServiceError(ErrorCode.REQUEST_TIMEOUT) from exc
                    except TimeoutError as exc:
                        # deadline 与 final commit 同轮发生时，已结束的 execution 是唯一当前身份与授权状态；只有
                        # 仍在运行的任务才进入统一收口和持久完成态复读。
                        execution_result = settled_execution_result()
                        if execution_result is None:
                            raise ConversationServiceError(ErrorCode.REQUEST_TIMEOUT) from exc
                    except _LeaseLostError as exc:
                        # 心跳失权也不能推翻同轮已经完成的 final commit；未结束任务由 finally 在持有
                        # 请求租约期间统一停止。
                        execution_result = settled_execution_result()
                        if execution_result is None:
                            raise ConversationServiceError(ErrorCode.REQUEST_LEASE_LOST) from exc
                except BaseException as error:
                    execution_failure = error
                finally:
                    if execution_task is None:
                        execution_operation.close()
                    elif execution_failure is not None:
                        # 主执行尚未形成可返回结果时，必须先停止并回收 execution；租约在此之前仍归当前
                        # owner，避免外部取消释放租约后旧任务继续进入 final commit。
                        with execution_cleanup_failure:
                            await _cancel_and_wait(execution_task)
                        # finalizer 收据覆盖含/不含公开幂等键的事务；deadline、失权或父取消只能延后
                        # 传播，不能推翻已经确认的原子提交。没有收据时再复核同轮正常任务结果。
                        if commit_receipt.response is not None:
                            durable_execution_control_failure = preserve_boundary_control_flow(execution_failure)
                            execution_result = commit_receipt.response, execution_outcome
                            execution_failure = None
                        elif not execution_task.cancelled() and execution_task.exception() is None:
                            durable_execution_control_failure = preserve_boundary_control_flow(execution_failure)
                            execution_result = execution_task.result(), execution_outcome
                            execution_failure = None
                    if heartbeat_task is None:
                        heartbeat_operation.close()
                    else:
                        with heartbeat_cleanup_failure:
                            await _cancel_and_wait(heartbeat_task)
                    if execution_failure is not None:
                        # PostgreSQL 提交期间取消或连接中断可能使提交结果未知，不能仅凭 execution task
                        # 的异常判断 final transaction 未提交。租约仍归本请求时，
                        # 以同一请求和可信上下文复读完成态，完成记录优先于 timeout、失权或普通执行失败。
                        durable_replay: ConversationMessageData | None = None
                        with replay_after_failure:
                            durable_replay = await self._service.try_replay_completed_message(
                                conversation_id,
                                request,
                                trusted_context=trusted_context,
                            )
                        if durable_replay is not None:
                            durable_execution_control_failure = preserve_boundary_control_flow(execution_failure)
                            replay_outcome: MessageExecutionSuccessOutcome = (
                                execution_outcome if execution_outcome_reported else "idempotency_replayed"
                            )
                            execution_result = durable_replay, replay_outcome
                            execution_failure = None
                    with release_failure:
                        await lease.release()
                    release_control_failure = release_failure.control_failure
                    lease_release_failed = release_failure.failure is True or release_control_failure is not None

                execution_cleanup_source = execution_cleanup_failure.source_exception
                if (
                    execution_cleanup_source is not None
                    and execution_cleanup_source is not execution_failure
                    and preserve_boundary_control_flow(execution_cleanup_source) is None
                ):
                    emit_internal_failure(
                        execution_cleanup_source,
                        trace_id=trace_id,
                        operation_id=lease.lease_id,
                        context={
                            "failure_stage": "execution_cleanup_after_durable_commit",
                            "conversation_id": conversation_id,
                        },
                    )
                for cleanup_stage, cleanup_capture in (
                    ("heartbeat_cleanup", heartbeat_cleanup_failure),
                    ("durable_replay", replay_after_failure),
                    ("request_lease_release", release_failure),
                ):
                    emit_internal_failure(
                        cleanup_capture.source_exception,
                        trace_id=trace_id,
                        operation_id=lease.lease_id,
                        context={
                            "failure_stage": cleanup_stage,
                            "conversation_id": conversation_id,
                        },
                    )

                if execution_failure is not None:
                    # 普通主失败之后新到达的取消/进程退出必须继续传播；主失败本身已经是控制流时，
                    # 清理阶段的普通失败或第二个控制流均不得替换它。
                    if preserve_boundary_control_flow(execution_failure) is None:
                        execution_cleanup_failure.raise_control_flow()
                        heartbeat_cleanup_failure.raise_control_flow()
                        replay_after_failure.raise_control_flow()
                        release_failure.raise_control_flow()
                    raise execution_failure
                if execution_result is None:
                    raise RuntimeError("消息执行任务结束但没有形成主结果")
                response, execution_outcome = execution_result
                execution_control_failure = (
                    durable_execution_control_failure
                    or execution_cleanup_failure.control_failure
                    or heartbeat_cleanup_failure.control_failure
                )
                post_commit_control_failure = execution_control_failure or release_control_failure
                if post_commit_control_failure is None:
                    try:
                        await self._service.authorize_message_response(
                            conversation_id, response, trusted_context=trusted_context)
                    except BaseException as error:
                        execution_control_failure = preserve_boundary_control_flow(error)
                        if execution_control_failure is None:
                            raise
                        post_commit_control_failure = execution_control_failure
                terminal_fields = {
                    "execution_ref": lease.lease_id,
                    "message_ref": response.message_id,
                    "outcome_reason": execution_outcome,
                }
                if execution_control_failure is not None:
                    observation.degrade(
                        failure_stage=HttpFailureStage.APPLICATION,
                        failure_reason="cancelled",
                        fields=terminal_fields,
                    )
                elif lease_release_failed:
                    # 提交事实不可回滚；释放失败只降低本次运维终态，并等待租约到期回收，不能把
                    # 已提交响应改写成 HTTP 失败；原释放异常已通过 internal.failure 留在诊断链。
                    observation.degrade(
                        failure_stage=HttpFailureStage.APPLICATION,
                        failure_reason="lease_release_failed",
                        fields=terminal_fields,
                    )
                else:
                    observation.succeed(fields=terminal_fields)
                # 主事务已经提交时，后续取消仍须向调用方传播；但生命周期先按 durable 主事实结束，
                # 不能让释放阶段的控制流把已提交消息伪装成 commit failure。
                if post_commit_control_failure is None:
                    return response
            except ConversationServiceError as exc:
                _record_message_execution_failure(observation, exc)
                # 领域异常先按已分类终态正常退出生命周期，再在 with 外传播给 HTTP 错误处理器；
                # 禁止手工二次退出，也不能放宽未知异常覆盖伪成功的全局不变量。
                domain_error = exc
            except SessionAuthorizationError as exc:
                # 初次入站已认证不等于受理与回执交付期间的 token 仍有效。刷新快照失败必须在
                # 原执行收口、租约释放和完成态复读之后映射为公开认证错误。
                domain_error = ConversationServiceError(exc.code)
                _record_message_execution_failure(observation, domain_error)
            if domain_error is None and post_commit_control_failure is None:
                raise RuntimeError("消息执行协调器正常退出但没有返回响应或领域错误")
        if domain_error is not None:
            raise domain_error
        if post_commit_control_failure is None:
            raise RuntimeError("消息执行生命周期结束但没有可传播结果")
        raise post_commit_control_failure

    async def _heartbeat_until_cancelled(
        self,
        *,
        conversation_id: str,
        request: ConversationMessageCreate,
        trusted_context: ContextT,
        execution_ref: str,
        renew_request_lease: Callable[[], Awaitable[bool]],
    ) -> None:
        """周期续期请求租约及原持久 execution；任一续期失败即终止旧执行。

        参数:
            conversation_id（str）表示 owner 限定的目标会话引用。
            request（ConversationMessageCreate）表示定位幂等执行权的原消息请求。
            trusted_context（ContextT）表示本请求唯一的可信主体上下文。
            execution_ref（str）表示当前执行唯一有权续期和提交的引用。
            renew_request_lease（Callable[[], Awaitable[bool]]）表示请求治理租约的异步 CAS 续期回调。

        返回:
            None: 正常情况下持续运行直到被取消；任一续期失败时抛出内部租约丢失异常。
        """

        while True:
            await asyncio.sleep(self._config.heartbeat_seconds)
            request_renewed = bool(await renew_request_lease())
            idempotency_renewed = await self._service.heartbeat_message_execution(
                conversation_id,
                request,
                trusted_context=trusted_context,
                execution_ref=execution_ref,
            )
            if not request_renewed or not idempotency_renewed:
                raise _LeaseLostError("请求租约或幂等 execution CAS 续期失败")


def _record_message_execution_failure(
    observation: OperationObservation,
    error: ConversationServiceError,
) -> None:
    """按登记错误语义记录消息拒绝、截止、租约丢失或应用失败终态。

    参数:
        observation（OperationObservation）表示当前消息从入口到最终事务提交共用的生命周期对象。
        error（ConversationServiceError）表示不含底层异常文本的稳定应用错误。

    安全不变量:
        只记录错误码和闭集原因，不读取公开详情、Retry-After、正文或底层异常链。
    """

    error_code = error.code.value
    if error.code in {
        ErrorCode.AUTH_SESSION_INVALID,
        ErrorCode.AUTH_SESSION_EXPIRED,
        ErrorCode.AUTH_SESSION_REVOKED,
        ErrorCode.AUTH_SESSION_BINDING_MISMATCH,
        ErrorCode.PERMISSION_EPOCH_CHANGED,
    }:
        observation.reject(
            failure_stage=HttpFailureStage.AUTHENTICATION,
            failure_reason="token_unavailable",
            error_code=error_code,
            fields={"outcome_reason": "rejected"},
        )
        return
    if error.code is ErrorCode.RATE_LIMITED:
        observation.reject(
            failure_stage=HttpFailureStage.RATE_LIMIT,
            failure_reason="rate_limited",
            error_code=error_code,
            fields={"outcome_reason": "rate_limited"},
        )
        return
    if error.code in {ErrorCode.IDEMPOTENCY_CONFLICT, ErrorCode.REQUEST_IDEMPOTENCY_CONFLICT}:
        observation.reject(
            failure_stage=HttpFailureStage.APPLICATION,
            failure_reason="idempotency_conflict",
            error_code=error_code,
            fields={"outcome_reason": "idempotency_conflict"},
        )
        return
    if error.code is ErrorCode.IDEMPOTENCY_IN_PROGRESS:
        observation.reject(
            failure_stage=HttpFailureStage.APPLICATION,
            failure_reason="idempotency_in_progress",
            error_code=error_code,
            fields={"outcome_reason": "idempotency_in_progress"},
        )
        return
    if error.code is ErrorCode.REQUEST_TIMEOUT:
        observation.fail(
            failure_stage=HttpFailureStage.APPLICATION,
            failure_reason="deadline_exceeded",
            error_code=error_code,
            fields={"outcome_reason": "request_timeout"},
        )
        return
    if error.code is ErrorCode.REQUEST_LEASE_LOST:
        observation.fail(
            failure_stage=HttpFailureStage.APPLICATION,
            failure_reason="lease_lost",
            error_code=error_code,
            fields={"outcome_reason": "lease_lost"},
        )
        return
    if 400 <= error.status_code < 500:
        observation.reject(
            failure_stage=HttpFailureStage.APPLICATION,
            failure_reason="domain_rejected",
            error_code=error_code,
            fields={"outcome_reason": "domain_rejected"},
        )
        return
    retry = error_spec(error.code).retry
    observation.fail(
        failure_stage=HttpFailureStage.APPLICATION,
        failure_reason="application_failed",
        error_code=error_code,
        fields={"outcome_reason": "failed" if retry is RetrySemantics.NEVER else "retryable_failure"},
    )


async def _cancel_and_wait(task: asyncio.Task[Any]) -> None:
    """取消任务并消费预期取消异常，避免后台执行在请求结束后继续提交。

    参数:
        task（asyncio.Task[Any]）表示必须在请求资源释放前停止并回收的后台任务。

    返回:
        None: 任务结束或取消异常已被消费后返回。
    """

    waiting_task = asyncio.current_task()
    waiting_cancellation_count = waiting_task.cancelling() if waiting_task is not None else 0
    if not task.done():
        task.cancel()
    cleanup_failure = BoundaryFailureCapture(lambda _error: False)
    with cleanup_failure:
        # 业务异常由主执行 await 路径处理；清理阶段只确保任务已终止且异常被取走。
        await task
    control_failure = cleanup_failure.control_failure
    if (
        isinstance(control_failure, asyncio.CancelledError)
        and task.cancelled()
        and (waiting_task is None or waiting_task.cancelling() <= waiting_cancellation_count)
    ):
        return
    cleanup_failure.raise_control_flow()
    if cleanup_failure.source_exception is not None:
        raise cleanup_failure.source_exception
