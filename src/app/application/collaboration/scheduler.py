"""受理一张图后仅调度已经就绪的分支。模型调用和用户补答仍由现有任务服务负责。"""

from __future__ import annotations

import asyncio
from contextvars import Context
from datetime import UTC, datetime
from typing import TYPE_CHECKING
from uuid import uuid4

from app.application.agents.directory import AgentError
from app.application.auth.session import SessionAuthorizationError
from app.application.auth.task_identity_models import (
    TaskIdentityDenied,
    TaskIdentityUnavailable,
    TaskWorkbenchIdentityPort,
)
from app.application.collaboration.identity import delegation
from app.application.collaboration.models import GroupRecord, GroupRepository
from app.application.collaboration.state import UNKNOWN, evaluate, next_delay, observe
from app.application.conversation.errors import ConversationServiceError
from app.application.conversation.message_execution import MessageExecutionCoordinator
from app.application.storage_errors import StorageCommitOutcomeUnknown, StorageUnavailableError
from app.application.tasks.authorization import task_owner
from app.application.tasks.errors import TaskAuthorizationDenied, TaskConflict, TaskDependencyUnavailable, TaskNotFound
from app.application.tasks.models import TaskOwner, TaskState
from app.observability.diagnostics import emit_internal_failure
from app.observability.tracing import create_trace_id
from app.schemas.collaboration import CollaborationNode, CollaborationStep, Interruption
from app.schemas.collaboration_message import CollaborationMessage
from app.schemas.context import TrustedContext
from app.schemas.response import ErrorCode

if TYPE_CHECKING:
    from app.application.conversation.service import ConversationService
    from app.application.tasks.service import TaskService

_TEMPORARY = (TaskIdentityUnavailable, TaskDependencyUnavailable, StorageUnavailableError, StorageCommitOutcomeUnknown)


def message(record: GroupRecord, step: CollaborationStep, claim: str) -> CollaborationMessage:
    """重启、超时或并发领取后使用同一派发键，只有用户要求重算才改变尝试编号。"""
    branch = record.branch(step.key)
    return CollaborationMessage(
        parallel=True, message_text=step.goal, agent=step.agent, attachment_refs=step.attachment_refs,
        knowledge=step.knowledge, mcp=step.mcp, model_profile=step.model_profile,
        idempotency_key_ref=f"submit_{branch.group_ref}_{branch.key}_{branch.attempt}",
        branch=branch, claim_ref=claim, expected_revision=record.view.revision,
    )


class CollaborationScheduler:
    """每次只在一个短租约内观察和受理，不在分支模型执行期间占用调度器。"""

    def __init__(self, repository: GroupRepository, conversations: ConversationService,
                 execution: MessageExecutionCoordinator[TrustedContext], identity: TaskWorkbenchIdentityPort,
                 *, tasks: TaskService) -> None:
        """由运行时组合根注入与当前工作台一致的身份、请求治理和任务服务。"""
        self._tasks = tasks
        self.repository = repository
        self.conversations = conversations
        self.execution = execution
        self.identity = identity
        self._wake = asyncio.Event()
        self._stopping = asyncio.Event()
        self._loop: asyncio.Task[None] | None = None

    def wake(self) -> None:
        """通知只用来降低延迟，数据库是唯一恢复依据。"""
        self._wake.set()

    async def astart(self) -> None:
        """在任务服务启动后恢复到期分支，不继承任何前台请求身份。"""
        if self._loop is None:
            self._stopping.clear()
            self._loop = asyncio.create_task(self._run(), name="workspace-collaboration", context=Context())

    async def aclose(self) -> None:
        """先停调度，再由原生命周期关闭执行器。无回执的过期领取交由下一实例检查。"""
        task = self._loop
        if task is not None:
            # 提交阶段可能把取消转换成结果未知。关闭意图必须独立于异常类型。
            self._stopping.set()
            self._wake.set()
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
            if self._loop is task:
                self._loop = None

    async def _run(self) -> None:
        """组间按到期顺序轮转。一次短受理后让出下一顺位。"""
        while not self._stopping.is_set():
            self._wake.clear()
            try:
                claim = "lease_" + uuid4().hex
                record = await self.repository.claim(claim)
                if self._stopping.is_set():
                    return
                if record is not None:
                    await self._drive(record, claim)
                    continue
            except Exception as error:
                emit_internal_failure(error, trace_id=create_trace_id(), operation_id="collaboration.recovery",
                                      context={"failure_stage": "periodic_maintenance"})
            try:
                async with asyncio.timeout(0.6):
                    await self._wake.wait()
            except TimeoutError:
                pass

    async def _drive(self, record: GroupRecord, claim: str) -> None:
        """每轮先核当前成员。失败只提交诊断状态，绝不沿用先前允许结论发起分支。"""
        before = record.view.model_copy(deep=True)
        try:
            if record.grant.deadline_at <= datetime.now(UTC):
                await self._suspend(record, claim, "grant_expired")
                return
            current = await self.identity.current_task_identity(record.grant, create_trace_id())
            with delegation(record.grant):
                context = await self.conversations.prepare_message_execution(
                    record.view.conversation_id, trusted_context=current.context,
                )
                owner = task_owner(context)
                await self._observe(record, owner)
                evaluate(record)
                # 成员核验成功并不代表容量、进度和派发依赖均已恢复。
                if before != record.view:
                    record.failures = 0
                    await self.repository.save(record, claim=claim, delay=next_delay(record))
                    return
                ready = next((node for node in record.view.nodes if node.state == "ready"), None)
                if ready and record.view.state == "running":
                    await self._dispatch(record, claim, context, ready)
                    return
                record.failures = 0
                await self.repository.save(record, claim=claim, delay=next_delay(record), changed=False)
        except (TaskIdentityDenied, TaskAuthorizationDenied, SessionAuthorizationError):
            await self._suspend(record, claim, "membership_revoked")
        except ConversationServiceError as error:
            if error.code in {ErrorCode.CONVERSATION_NOT_FOUND, ErrorCode.CONVERSATION_DELETED}:
                record.view.state = "stopping"
                for node in record.view.nodes:
                    if node.state in {"running", "waiting"}:
                        node.state, node.reason = "cancelled", "conversation_deleted"
                evaluate(record)
                await self.repository.save(record, claim=claim, delay=None)
            else:
                await self._postpone(record, claim)
        except _TEMPORARY:
            await self._postpone(record, claim)
        except TaskConflict:
            await self.repository.save(record, claim=claim, delay=0.4, changed=before != record.view)
        except Exception as error:
            emit_internal_failure(error, trace_id=create_trace_id(), operation_id="collaboration.drive",
                                  context={"failure_stage": "periodic_maintenance"})
            await self._postpone(record, claim)

    async def _postpone(self, record: GroupRecord, claim: str) -> None:
        """短暂身份或依赖中断只重新核对，绝不重建任务。超过上限时明确暂停。"""
        if self._stopping.is_set():
            return
        record.failures += 1
        if record.failures <= 4:
            await self.repository.save(record, claim=claim, delay=float(2 ** (record.failures - 1)))
        else:
            await self._suspend(record, claim, "dependency_unavailable")

    async def _suspend(self, record: GroupRecord, claim: str, reason: Interruption) -> None:
        """账户、委托或持久依赖异常时停止新的分支，已有操作由任务服务继续核权和收束。"""
        record.view.interruption = reason
        evaluate(record)
        await self.repository.save(record, claim=claim, delay=None)

    async def _observe(self, record: GroupRecord, owner: TaskOwner) -> None:
        """只观察本组实际绑定的未完任务。用户点停止仅对指定任务和修订生效。"""
        for index, current in enumerate(record.view.nodes):
            # 在核对派发结果前不能先发布终态。进度查询中断时，应继续观察原任务。
            node = current.model_copy()
            if node.state not in {"running", "waiting"} or node.task_ref is None:
                continue
            try:
                await self._observe_task(record, owner, node, node.task_ref)
            except TaskNotFound:
                node.state, node.reason = "failed", "collaboration_input_unavailable"
            record.view.nodes[index] = node

    async def _observe_task(
        self, record: GroupRecord, owner: TaskOwner, node: CollaborationNode, task_ref: str,
    ) -> None:
        """正文失权时仍按本人任务进度收束。确认终态、轮次和派发结果后再释放分支。"""
        tasks = self._tasks
        stopping = node.key in record.stopping or record.view.state == "stopping"
        try:
            run = await tasks.get(owner, task_ref)
        except (TaskAuthorizationDenied, TaskNotFound) as error:
            # 读取正文还要核对来源。找不到来源记录时，原任务可能仍在等待用户。
            progress, events = await tasks.progress(owner, task_ref, include_events=True)
            node.reason = ("authorization_revoked" if isinstance(error, TaskAuthorizationDenied)
                           else "collaboration_input_unavailable")
            node.round_number, node.task_revision = progress.round_number, progress.revision
            if not progress.state.terminal:
                if not stopping:
                    node.state = "waiting" if progress.state is TaskState.WAITING_INPUT else "running"
                    return
                branch = progress.branch
                if (not branch or branch.group_ref != record.view.group_ref
                        or branch.key != node.key or branch.attempt != node.attempt):
                    raise TaskConflict("collaboration_branch_changed") from None
                cancelled = await tasks.cancel(owner, task_ref, expected_revision=progress.revision)
                node.state, node.task_revision = "cancelled", cancelled.revision
                progress, events = await tasks.progress(owner, task_ref, include_events=True)
            else:
                node.state = "cancelled" if progress.state is TaskState.CANCELLED else "failed"
        else:
            if not run.state.terminal and stopping:
                run = await tasks.cancel(owner, task_ref, expected_revision=run.revision)
            observe(node, run)
            if run.state not in {TaskState.FAILED, TaskState.CANCELLED, TaskState.REVOKED} or node.reason in UNKNOWN:
                return
            progress, events = await tasks.progress(owner, task_ref, include_events=True)
        if progress.round_number != node.round_number or progress.revision != node.task_revision:
            raise TaskConflict("collaboration_progress_changed")
        # 撤权清除正文后，原派发也可能仍无回执。不能仅凭失败或取消允许重新派发。
        if (progress.reason in UNKNOWN or progress.events_truncated
                or any(step.state in {"unknown", "dispatched"} for step in events)):
            node.reason = "operation_unknown"

    async def _dispatch(self, record: GroupRecord, claim: str, context: TrustedContext,
                        node: CollaborationNode) -> None:
        """在常规消息受理器上执行，成功的回执由任务存储同事务填入，调度器不做第二次结果写入。"""
        owner = task_owner(context)
        conversation = record.view.conversation_id
        chat_limit, account_limit = self.conversations.parallel_limits()
        tasks = self._tasks
        if (len(await tasks.list(owner, chat_limit, conversation_id=conversation, active_only=True)) >= chat_limit
                or account_limit <= 101 and len(await tasks.list(owner, account_limit, active_only=True))
                >= account_limit):
            await self._queue(record, claim, node)
            return
        if self._stopping.is_set():
            return
        try:
            await self.execution.execute(
                conversation_id=conversation, request=message(record, record.step(node.key), claim),
                trace_id=context.trace_id, trusted_context=context,
            )
            return
        except AgentError as error:
            if error.reason in {"parallel_conversation_full", "parallel_account_full"}:
                await self._queue(record, claim, node)
                return
            reason = error.reason
        except ConversationServiceError as failure:
            if failure.code in {ErrorCode.RATE_LIMITED, ErrorCode.IDEMPOTENCY_IN_PROGRESS}:
                await self._queue(record, claim, node)
                return
            if failure.code == ErrorCode.SERVICE_NOT_READY:
                await self._unavailable(record, claim, node)
                return
            reason = {ErrorCode.PERMISSION_DENIED: "authorization_revoked",
                      ErrorCode.TASK_CONFLICT: "collaboration_input_changed",
                      ErrorCode.MODEL_NOT_CONFIGURED: "model_configuration_unavailable",
                      ErrorCode.MODEL_TOOLS_REQUIRED: "model_configuration_unavailable",
                      ErrorCode.MODEL_CONFIGURATION_CONFLICT: "model_configuration_unavailable",
                      }.get(failure.code, "admission_failed")
        except _TEMPORARY:
            await self._unavailable(record, claim, node)
            return
        record.failures = 0
        node.state, node.reason = "failed", reason
        evaluate(record)
        await self.repository.save(record, claim=claim, delay=next_delay(record))

    async def _queue(self, record: GroupRecord, claim: str, node: CollaborationNode) -> None:
        """容量不足仅等待，不创建任务、不借用模型名额。"""
        record.failures = 0
        changed = node.reason != "capacity"
        node.reason = "capacity"
        await self.repository.save(record, claim=claim, delay=1, changed=changed)

    async def _unavailable(self, record: GroupRecord, claim: str, node: CollaborationNode) -> None:
        """仅对尚未收到回执的消息使用同一幂等键有限退避。受理先提交时本次比较写入自动失效。"""
        record.failures = 0
        retries = record.retries.get(node.key, 0) + 1
        record.retries[node.key] = retries
        if retries <= 3:
            node.reason = "retrying_admission"
            await self.repository.save(record, claim=claim, delay=float(2 ** (retries - 1)))
        else:
            node.state, node.reason = "failed", "dependency_unavailable"
            evaluate(record)
            await self.repository.save(record, claim=claim, delay=next_delay(record))
