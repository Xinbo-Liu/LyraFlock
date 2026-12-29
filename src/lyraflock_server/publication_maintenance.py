"""在同一维护周期推进空间发布和工作台上传，适配原账户权限复核与宿主唤醒。"""

import asyncio
import time
from contextlib import suppress
from datetime import datetime

from agent_contracts.knowledge.primitives import new_uuidv7_v1
from app.infrastructure.runtime_maintenance import PeriodicMaintenanceRuntime
from app.observability.diagnostics import emit_internal_failure
from app.observability.tracing import create_trace_id
from business_workbench.accounts import AccountError, AccountStore
from business_workbench.management_contracts import KnowledgeManagementError, KnowledgeManagementPort
from business_workbench.operation_access import WorkbenchOperationAccess
from knowledge_base.application.control.continuation import operation_continuation_plan_v1
from knowledge_base.application.publication import PublicationAdvancerV1
from knowledge_base.domain.governance.control import (
    OperationCommandTypeV1,
    OperationProgressPhaseV1,
    OperationStateV1,
    OperationStatusV1,
)
from knowledge_base.domain.governance.management_access_context import ManagementAccessContextV1
from knowledge_base.domain.governance.operation_continuation import OperationContinuationActionV1
from knowledge_base.domain.governance.outbox import OutboxTaskTypeV1
from knowledge_base.ports.control import ImportQueuePort, KnowledgeControlApplicationPort
from knowledge_base.ports.errors import KnowledgeReadError
from knowledge_base.ports.management import KnowledgeManagementPortsV1
from lyraflock_server.import_queue import ImportQueue


class FileWorkNotifications:
    """在已提交的导入、构建和封存发生进展时唤醒同一个维护周期。"""

    def __init__(self, queue: ImportQueuePort, wake: asyncio.Event) -> None:
        """复用工作台上传和发布共同持有的唤醒事件。"""
        self._queue, self._wake = queue, wake
        self._task: asyncio.Task[None] | None = None

    async def astart(self) -> None:
        """启动一个连接，不延迟在线服务开放，周期领取始终可用。"""
        if self._task is not None:
            raise RuntimeError("文件变化订阅已经启动")
        self._task = asyncio.create_task(self._listen(), name="file-work-notifications")

    async def _listen(self) -> None:
        """丢失连接后重订阅；空载荷只合并为一次唤醒。"""
        while True:
            try:
                async for _ in self._queue.file_work_notifications():
                    self._wake.set()
            except (KnowledgeReadError, OSError) as error:
                emit_internal_failure(error, trace_id=create_trace_id(), operation_id="file-work-notifications",
                                      context={"failure_stage": "periodic_maintenance"})
            await asyncio.sleep(2)

    async def aclose(self) -> None:
        """停止等待并收口订阅连接。"""
        if self._task is not None:
            self._task.cancel()
            with suppress(asyncio.CancelledError):
                await self._task
            self._task = None


class _PublicationAuthority:
    """原账户关联取自受理记录，不用当前浏览器会话替换发起人。"""

    def __init__(self, accounts: AccountStore) -> None:
        self._accounts = accounts

    async def resolve(self, *, operation_ref: str, request_digest: str) -> ManagementAccessContextV1 | None:
        """账户停用或原职责丢失返回无权；暂时数据库失败仍向维护调度传播。"""
        try:
            actor = await self._accounts.read_operation_actor(
                operation_ref=operation_ref, request_digest=bytes.fromhex(request_digest[7:])
            )
            return await WorkbenchOperationAccess(
                self._accounts, operation_ref=operation_ref, actor=actor
            ).current_management_access_context()
        except AccountError as error:
            if error.reason in {"operation_actor_unavailable", "operation_origin_unavailable"}:
                return None
            raise


class _PublicationWake:
    """按控制面的可执行动作限频；构建已经被领取时由原工作器继续。"""

    def __init__(
        self, management: KnowledgeManagementPort, control: KnowledgeControlApplicationPort, imports: ImportQueuePort,
    ) -> None:
        self._management = management
        self._control = control
        self._imports = imports
        self._next_wake: dict[str, tuple[tuple[OperationContinuationActionV1, ...], float]] = {}

    async def wake(self, status: OperationStatusV1) -> bool:
        """新动作立即交接；后续轮次在原发布仍使用宿主时继续给它优先权。"""
        now = time.monotonic()
        self._next_wake = {ref: entry for ref, entry in self._next_wake.items() if entry[1] > now}
        ref = status.operation_ref
        if not status.status_detail.progress.needs_refresh and status.state is not OperationStateV1.RESULT_UNKNOWN:
            self._next_wake.pop(ref, None)
            return False
        plan = operation_continuation_plan_v1(status)
        if not plan.can_resume:
            self._next_wake.pop(ref, None)
            return plan.failure_code == "knowledge_build_attempt_requires_cancel" and await self._host_busy(status)
        # 状态摘要可同时列出建立集合与构建。前置完成后，用收窄后的实际动作识别新的交接。
        follow_up = await self._control.read_follow_up(ref)
        plan = operation_continuation_plan_v1(status, follow_up=follow_up)
        if not plan.can_resume:
            self._next_wake.pop(ref, None)
            return False
        previous = self._next_wake.get(ref)
        if previous is not None and previous[0] == plan.actions:
            return await self._host_busy(status)
        try:
            await self._management.resume(status, follow_up=follow_up)
        except KnowledgeManagementError as error:
            # 接续入口按当下的 outbox 再次收窄。前置任务尚未就绪时释放发布租约，下轮再核。
            if error.reason != "knowledge_operation_has_no_background_action":
                raise
            return False
        self._next_wake[ref] = (plan.actions, now + 30)
        # 已经先唤醒发布。只有真正可领取的删除需要保留独占宿主，其他动作使用各自的控制地址。
        return OutboxTaskTypeV1.DELETION in follow_up.task_types

    async def _host_busy(self, status: OperationStatusV1) -> bool:
        """撤权后的删除独占宿主，其余构建可与有独立地址的导入并行。"""
        if (status.command_type is not OperationCommandTypeV1.KNOWLEDGE_VERSION_BUILD
                or status.state not in {OperationStateV1.ACCEPTED, OperationStateV1.RUNNING}
                or OutboxTaskTypeV1.DELETION not in status.status_detail.progress.task_types
                or status.status_detail.progress.phase not in {
                    OperationProgressPhaseV1.CLEANING, OperationProgressPhaseV1.FINALIZING,
                }
                or not await self._imports.next_workbench_imports()):
            return False
        observed = await self._management.execution(status)
        return any(item.state == "active" for item in observed)


class _FileMaintenance:
    """在同一维护轮次调度发布、收件交接和导入唤醒，保留独占清理的宿主优先权。"""

    def __init__(self, advancer: PublicationAdvancerV1, imports: ImportQueue) -> None:
        self._advancer = advancer
        self._imports = imports
        self._failures = 0
        self._next_attempt = 0.0
        self._backoff_priority = False

    async def run_once(self, *, current_time: datetime | None = None) -> None:
        """先推进到期发布并核对上传回执。发布未要求优先使用宿主时唤醒待处理的导入。"""
        publication_priority = await self._advance_publications()
        if await self._imports.reconcile():
            # 收件回执可能对应已冻结的发布。再次领取时保留本轮已确认的宿主优先权。
            publication_priority = await self._advance_publications() or publication_priority
        if not publication_priority:
            await self._imports.wake_next()

    async def _advance_publications(self) -> bool:
        """仅在共享队列领取失败时退避，期间沿用本轮已确认的宿主优先权。"""
        if time.monotonic() < self._next_attempt:
            return self._backoff_priority
        outcome = await self._advancer.run_due()
        errors = outcome.publication_errors
        if outcome.claim_error is not None:
            self._failures += 1
            self._next_attempt = time.monotonic() + min(30, 2 ** min(self._failures, 5))
            self._backoff_priority = outcome.prioritize_publication
            errors = (*errors, outcome.claim_error)
        else:
            self._failures = 0
            self._next_attempt = 0.0
        for error in errors:
            emit_internal_failure(
                error, trace_id=create_trace_id(), operation_id="file-publication-maintenance.periodic",
                context={"failure_stage": "periodic_maintenance"},
            )
        return outcome.prioritize_publication


def build_file_maintenance(
    ports: KnowledgeManagementPortsV1, accounts: AccountStore, management: KnowledgeManagementPort,
    imports: ImportQueue, *, work_available: asyncio.Event | None = None,
    publication_committed: asyncio.Event | None = None,
) -> PeriodicMaintenanceRuntime:
    """注册发布和导入共用的维护周期，启动时扫描遗漏工作。

    关闭时先通知停止并等待当前轮次；超出优雅等待期后取消，并等待事务收口。
    """
    def published() -> None:
        """只有原发布核对并提交后，才唤醒等候同空间的下一批和已持久化的问题。"""
        if publication_committed is not None:
            publication_committed.set()
        if work_available is not None:
            work_available.set()

    return PeriodicMaintenanceRuntime(
        _FileMaintenance(
            PublicationAdvancerV1(
                ports.publications,
                ports.control,
                _PublicationAuthority(accounts),
                _PublicationWake(management, ports.control, ports.import_queue),
                new_ref=new_uuidv7_v1,
                published=published,
            ),
            imports,
        ),
        interval_seconds=2,
        task_name="file-maintenance", work_available=work_available,
    )
