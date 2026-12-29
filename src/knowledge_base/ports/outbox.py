"""外部任务数据库领取、独立观察与副作用执行端口。"""

from __future__ import annotations

import uuid
from contextlib import AbstractAsyncContextManager
from dataclasses import dataclass
from typing import Protocol

from knowledge_base.domain.execution.local_launcher import OneShotTaskInputV1
from knowledge_base.domain.execution.task_diagnostic import TaskDiagnosticRequestV1
from knowledge_base.domain.governance.cas_reclaim import CasProducerIdentityV1, CasReclaimTerminalInspectionV1
from knowledge_base.domain.governance.deletion import BuildRetirementObservationV1
from knowledge_base.domain.governance.outbox import (
    ONE_SHOT_CLEANUP_WINDOW_SECONDS_V1,
    DueScanTypeV1,
    OutboxClaimActionV1,
    OutboxTaskCompletionV1,
    OutboxTaskTypeV1,
    OutboxTaskV1,
    task_profile_runtime_seconds_v1,
)

_MAX_UINT64 = (1 << 64) - 1


@dataclass(frozen=True, slots=True)
class OneShotTaskPreflightV1:
    """绑定一次 broker 票据、冻结运行时及 host_boot_id、preclaim_boottime_ns、profile_deadline_boottime_ns。"""

    task_type: OutboxTaskTypeV1
    reconcile_only: bool
    sequence: int
    profile_runtime_seconds: int
    host_boot_id: str | None
    preclaim_boottime_ns: int | None
    profile_deadline_boottime_ns: int | None

    def __post_init__(self) -> None:
        """普通票据必须生成 host_boot_id、preclaim_boottime_ns、
        profile_deadline_boottime_ns；对账票据只允许三项全空或完整恢复原值。
        """

        if not isinstance(self.task_type, OutboxTaskTypeV1):
            raise TypeError("task preflight task_type invalid")
        if type(self.reconcile_only) is not bool:
            raise TypeError("task preflight reconcile_only invalid")
        if type(self.sequence) is not int or not 1 <= self.sequence <= _MAX_UINT64:
            raise ValueError("task preflight sequence invalid")
        if type(
            self.profile_runtime_seconds
        ) is not int or self.profile_runtime_seconds != task_profile_runtime_seconds_v1(self.task_type):
            raise ValueError("task preflight runtime profile invalid")
        anchors = (
            self.host_boot_id,
            self.preclaim_boottime_ns,
            self.profile_deadline_boottime_ns,
        )
        if all(value is None for value in anchors):
            if not self.reconcile_only:
                raise ValueError("launch preflight runtime anchors missing")
            return
        if any(value is None for value in anchors):
            raise ValueError("task preflight runtime anchors incomplete")
        if not isinstance(self.host_boot_id, str):
            raise TypeError("task preflight host boot identity invalid")
        try:
            parsed_boot_id = uuid.UUID(self.host_boot_id)
        except ValueError:
            raise ValueError("task preflight host boot identity invalid") from None
        if str(parsed_boot_id) != self.host_boot_id:
            raise ValueError("task preflight host boot identity invalid")
        if (
            type(self.preclaim_boottime_ns) is not int
            or type(self.profile_deadline_boottime_ns) is not int
            or not 0 <= self.preclaim_boottime_ns <= _MAX_UINT64
            or not 0 <= self.profile_deadline_boottime_ns <= _MAX_UINT64
        ):
            raise ValueError("task preflight monotonic anchors invalid")
        deadline_delta = (self.profile_runtime_seconds + ONE_SHOT_CLEANUP_WINDOW_SECONDS_V1) * 1_000_000_000
        if self.preclaim_boottime_ns > _MAX_UINT64 - deadline_delta:
            raise ValueError("task preflight monotonic deadline overflow")
        if self.profile_deadline_boottime_ns != self.preclaim_boottime_ns + deadline_delta:
            raise ValueError("task preflight monotonic deadline invalid")

    @property
    def runtime_anchors_bound(self) -> bool:
        """说明票据已绑定普通执行的 host_boot_id、preclaim_boottime_ns、
        profile_deadline_boottime_ns，或已恢复原任务的三项原值。

        返回:
            bool: 三项运行锚点均已绑定时返回真，全为空的对账票据返回假。
        """

        return self.host_boot_id is not None


@dataclass(frozen=True, slots=True)
class TaskDiagnosticPreflightV1:
    """原 owner 缺失时的只读诊断票据，原始运行锚点保持全空。"""

    preflight: OneShotTaskPreflightV1
    request: TaskDiagnosticRequestV1

    def __post_init__(self) -> None:
        """只允许与原任务同类型的未绑定对账票据，拒绝把诊断用作普通启动许可。"""
        if (
            not isinstance(self.preflight, OneShotTaskPreflightV1)
            or not self.preflight.reconcile_only
            or self.preflight.runtime_anchors_bound
            or not isinstance(self.request, TaskDiagnosticRequestV1)
            or self.preflight.task_type is not self.request.task_type
        ):
            raise ValueError("task_diagnostic_preflight_invalid")


class OutboxClaimTransactionPort(Protocol):
    """在同一事务内锁定、宿主证明并领取一个普通或对账候选。"""

    async def inspect_due(self) -> OutboxTaskV1 | None:
        """无状态变化地锁定一项符合当前普通或对账动作条件的精确候选。

        返回:
            OutboxTaskV1 | None: 返回到期任务当前可执行性与外部结果状态。
        """

        ...

    async def claim_inspected(self, candidate: OutboxTaskV1) -> OutboxTaskV1:
        """只领取本事务刚检查的同一 outbox；对账保留原尝试，普通领取由数据库增加尝试和设置领取时间。

        参数:
            candidate（OutboxTaskV1）表示本事务已检查并完成领取前校验的同一任务候选。

        返回:
            OutboxTaskV1: 返回对已检查任务原子认领后的最新权威记录。
        """

        ...

    async def complete_inspected(self, task: OutboxTaskV1, completion: OutboxTaskCompletionV1) -> OutboxTaskV1:
        """在原同行锁内完成本次已领取且经宿主独立回读的本地义务。"""
        ...


class OutboxTaskRepositoryPort(Protocol):
    """通过受控持久任务仓储领取、观察和完成一次性任务，不暴露具体数据库实现。"""

    async def read_abandoned_cas_publications(
        self, *, after_ref: str | None = None
    ) -> tuple[CasProducerIdentityV1, ...]:
        """分页读取原生产者已放弃且相关目录引用无需等待清退的发布组。"""
        ...

    async def prepare_cas_reclaim(self, producer: CasProducerIdentityV1, *, absence_digest: str) -> None:
        """核原状态与缺席证据；相关引用待清退时延后，否则按共享保护准备必要回收。"""
        ...

    async def read_terminal_cas_deletions(self, *, after_ref: str | None = None) -> tuple[OutboxTaskV1, ...]:
        """从耐久槽位读尚待解除排他的原已采用删除任务，不依赖宿主票据。"""
        ...

    async def close_cas_deletion(self, inspection: CasReclaimTerminalInspectionV1) -> None:
        """宿主证明原执行者缺席后核原 token/代次/终态，解除排他但保留代次。"""
        ...

    async def requires_access_change_publication(self) -> bool:
        """由备份历史及已有发布任务判断是否需要异机运行时；配置缺失不能解除既有保护。"""
        ...

    async def read_terminal(self, original: OneShotTaskInputV1) -> OutboxTaskV1 | None:
        """只读原 outbox 和 attempt 的确定终态，不产生领取或更改 retry。

        参数:
            original（OneShotTaskInputV1）表示宿主从原任务残留核验恢复的密封输入。

        返回:
            OutboxTaskV1 | None: 与原输入完全一致且允许清理的终态；原任务仍未终结时为空。
        """
        ...

    async def scan_due(
        self,
        scan_type: DueScanTypeV1,
        *,
        caller_uid: int,
    ) -> OutboxTaskV1 | None:
        """按指定类型执行数据库到期扫描；数据库可创建任务或更新服务器上下文。

        参数:
            scan_type（DueScanTypeV1）表示本次只允许扫描的固定到期任务类别。
            caller_uid（int）表示由本机对端凭据证明的调用进程用户编号。

        返回:
            OutboxTaskV1 | None: 返回本次有界扫描发现的一项到期任务；无匹配项时为空。
        """

        ...

    async def claim_next(
        self,
        task_type: OutboxTaskTypeV1,
        *,
        action: OutboxClaimActionV1,
    ) -> OutboxTaskV1 | None:
        """仅领取普通执行任务；只读对账必须使用 reconcile_transaction 的检查与领取链路。

        参数:
            task_type（OutboxTaskTypeV1）表示限定启动器和工作者职责的封闭任务类型。
            action（OutboxClaimActionV1）表示必须为 CLAIM_NEXT 的普通领取动作。

        返回:
            OutboxTaskV1 | None: 返回按固定顺序取得的下一项任务；无任务时返回空值。
        """

        ...

    def normal_claim_transaction(
        self, task_type: OutboxTaskTypeV1,
    ) -> AbstractAsyncContextManager[OutboxClaimTransactionPort]:
        """保护删除领取前宿主检查，空间同行锁持续到实际领取事务提交。

        参数:
            task_type（OutboxTaskTypeV1）表示固定删除或 Qdrant 控制类型。

        返回:
            AbstractAsyncContextManager[OutboxClaimTransactionPort]: 普通 inspect_next/claim_inspected 共享事务。
        """
        ...

    def reconcile_transaction(
        self,
        task_type: OutboxTaskTypeV1,
    ) -> AbstractAsyncContextManager[OutboxClaimTransactionPort]:
        """打开 inspect 与 reconcile_next 共享行锁的数据库事务。

        参数:
            task_type（OutboxTaskTypeV1）表示限定启动器和工作者职责的封闭任务类型。

        返回:
            AbstractAsyncContextManager[OutboxClaimTransactionPort]: 保护候选检查、宿主身份恢复及领取的行锁事务；
                任务结果回读与独立验证在退出后执行。
        """

        ...

    async def complete(
        self,
        task: OutboxTaskV1,
        completion: OutboxTaskCompletionV1,
    ) -> OutboxTaskV1:
        """通过唯一完成函数提交独立验证结果的固定字段。

        参数:
            task（OutboxTaskV1）表示已经认领、需要在当前期限内处理的任务。
            completion（OutboxTaskCompletionV1）表示任务完成时待原子持久化的事实集合。

        返回:
            OutboxTaskV1: 返回与本次任务身份及完成建议一致的数据库行；可为成功、失败或结果未知。
        """

        ...


class OneShotTaskRuntimePort(Protocol):
    """按冻结 task profile 执行副作用或只读观察外部现状。"""

    async def require_cas_producer_absent(self, producer: CasProducerIdentityV1) -> str | None:
        """只读核原 operation 账本、工作目录、broker 和所有父容器缺席。"""
        ...

    async def verify_completed_cas_reclaim_absent(self, inspection: CasReclaimTerminalInspectionV1) -> bool:
        """仅在 PG 已采用身份下核原删除执行者全部残留缺席，无未知结果年龄等待。"""
        ...

    async def inspect_task_residual(self, *, preflight: OneShotTaskPreflightV1) -> OneShotTaskInputV1 | None:
        """在同目录锁内绑定原任务残留，不读取 PostgreSQL 或假定采纳结果。

        参数:
            preflight（OneShotTaskPreflightV1）表示当前任务类型尚未绑定原运行锚点的只读票据。

        返回:
            OneShotTaskInputV1 | None: 原任务已核验的密封输入；无匹配残留时为空。
        """
        ...

    async def require_profile(
        self,
        task_type: OutboxTaskTypeV1,
        *,
        reconcile_only: bool,
    ) -> OneShotTaskPreflightV1:
        """在下一次数据库领取前形成一次性、同动作的就绪票据。

        参数:
            task_type（OutboxTaskTypeV1）表示限定启动器和工作者职责的封闭任务类型。
            reconcile_only（bool）表示是否仅允许核对既有副作用而禁止重新执行。

        返回:
            OneShotTaskPreflightV1: 返回绑定任务画像、动作模式和单调时钟截止值的一次性票据。
        """

        ...

    async def execute(
        self,
        task: OutboxTaskV1,
        *,
        preflight: OneShotTaskPreflightV1,
    ) -> OutboxTaskCompletionV1:
        """普通领取后至多执行一次副作用，再做独立验证。

        参数:
            task（OutboxTaskV1）表示已经认领、需要在当前期限内处理的任务。
            preflight（OneShotTaskPreflightV1）表示容器创建前取得的镜像与宿主环境校验结果。

        返回:
            OutboxTaskCompletionV1: 返回按固定任务画像执行外部动作后的可验证结果。
        """

        ...

    async def verify_deletion_claim(self, task: OutboxTaskV1, *, preflight: OneShotTaskPreflightV1) -> None:
        """在候选行锁内独立核宿主消费者，并把只读候选绑定到当前启动票据。

        参数:
            task（OutboxTaskV1）表示尚未领取的服务器精确候选。
            preflight（OneShotTaskPreflightV1）表示本次普通启动就绪票据。
        """
        ...

    async def bind_reconcile_candidate(
        self,
        task: OutboxTaskV1,
        *,
        preflight: OneShotTaskPreflightV1,
    ) -> OneShotTaskPreflightV1 | TaskDiagnosticPreflightV1 | None:
        """在候选行锁内恢复旧实例；原 producer 确证缺失时绑定不含旧锚点的诊断票据。

        参数:
            task（OutboxTaskV1）表示已检查但尚未进行本轮对账领取的运行中或结果未知任务。
            preflight（OneShotTaskPreflightV1）表示尚未恢复原运行锚点的只读对账票据。

        返回:
            OneShotTaskPreflightV1 | TaskDiagnosticPreflightV1 | None: 返回旧实例或独立诊断绑定；尚未就绪则不领取。
        """

        ...

    async def reconcile(
        self,
        task: OutboxTaskV1,
        *,
        preflight: OneShotTaskPreflightV1 | TaskDiagnosticPreflightV1,
    ) -> OutboxTaskCompletionV1:
        """只读取并核对既有外部幂等身份，禁止再次执行副作用。

        参数:
            task（OutboxTaskV1）表示已经认领、需要在当前期限内处理的任务。
            preflight（OneShotTaskPreflightV1 | TaskDiagnosticPreflightV1）表示原实例或固定诊断的票据。

        返回:
            OutboxTaskCompletionV1: 返回对既有外部副作用完成权威核验后的处置结果。
        """

        ...

    async def finalize_preflight(
        self,
        preflight: OneShotTaskPreflightV1 | TaskDiagnosticPreflightV1,
        *,
        task: OutboxTaskV1 | None,
        result_persisted: bool,
        result_adopted: bool,
    ) -> BuildRetirementObservationV1 | None:
        """释放票据；只在数据库已接受并写入验证结束状态后清理任务结果证据。

        参数:
            preflight（OneShotTaskPreflightV1 | TaskDiagnosticPreflightV1）表示本轮需释放的原始票据。
            task（OutboxTaskV1 | None）表示已经认领、需要在当前期限内处理的任务。
            result_persisted（bool）表示结果是否已通过事务写入权威存储。
            result_adopted（bool）表示权威结果是否已被当前操作认领采用。

        副作用:
            释放一次性运行资源；仅当结果已落库并采用时删除随后对账所需的结果证据。
        """

        ...


__all__ = [
    "OneShotTaskPreflightV1",
    "OneShotTaskRuntimePort",
    "OutboxClaimTransactionPort",
    "OutboxTaskRepositoryPort",
]
