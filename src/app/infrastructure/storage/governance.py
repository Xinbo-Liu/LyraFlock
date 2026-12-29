"""按应用数据库大小和可信 PGDATA 卷采样裁决容量，并编排异步生命周期维护。

关系物理重写、WAL 退休与备份治理由独立维护身份执行；业务维护按保留期清理记录及其关联数据。
"""

from __future__ import annotations

import math
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta
from enum import StrEnum
from functools import partial
from threading import RLock
from typing import TYPE_CHECKING, Protocol

from agent_contracts.foundation.exceptions import BoundaryFailureCapture
from app.observability.diagnostics import emit_internal_failure
from app.observability.tracing import create_trace_id
from app.schemas.common import now_utc
from app.schemas.health import (
    ReadinessCheck,
    ReadinessCheckStatus,
    ReadinessData,
    ReadinessStatus,
)

if TYPE_CHECKING:
    from app.infrastructure.async_io import BlockingIoRunnerPort

_GIB = 1024**3
_STORAGE_READINESS_CHECK_REF = "storage"


class StorageCapacityLevel(StrEnum):
    """存储容量内部裁决级别。"""

    READY = "ready"
    DEGRADED = "degraded"
    BLOCKED = "blocked"


@dataclass(frozen=True, slots=True)
class StorageGovernancePolicy:
    """PostgreSQL 容量和生命周期固定边界。

    字段:
        max_logical_bytes（int）表示 PostgreSQL 当前应用数据库大小的配置上限，单位字节。
        logical_warning_ratio（float）表示数据库大小占配置上限的告警比例。
        logical_block_ratio（float）表示数据库大小占配置上限的阻写比例。
        disk_warning_bytes（int）表示宿主卷剩余空间告警绝对线，单位字节。
        disk_block_bytes（int）表示宿主卷剩余空间阻写绝对线，单位字节。
        disk_warning_ratio（float）表示宿主卷剩余比例告警线。
        disk_block_ratio（float）表示宿主卷剩余比例阻写线。
        conversation_max_messages（int）表示单会话消息硬上限。
        deleted_retention_seconds（int）表示到期维护清理软删除会话前的保留秒数。
        idempotency_retention_seconds（int）表示可清理的普通消息幂等终态保留秒数。
        maintenance_interval_seconds（int）表示后台维护周期秒数。
        maintenance_batch_size（int）表示单批最多物理清理的会话数，硬上限为 100。
        maintenance_max_batches（int）表示单轮最多批次数，硬上限为 10。
    """

    max_logical_bytes: int = 4 * _GIB
    logical_warning_ratio: float = 0.80
    logical_block_ratio: float = 0.95
    disk_warning_bytes: int = 2 * _GIB
    disk_block_bytes: int = _GIB
    disk_warning_ratio: float = 0.10
    disk_block_ratio: float = 0.05
    conversation_max_messages: int = 2_000
    deleted_retention_seconds: int = 7 * 24 * 60 * 60
    idempotency_retention_seconds: int = 7 * 24 * 60 * 60
    maintenance_interval_seconds: int = 60 * 60
    maintenance_batch_size: int = 100
    maintenance_max_batches: int = 10

    def __post_init__(self) -> None:
        """校验单位、阈值顺序和会话清理批次上界。

        异常:
            ValueError: 字节数、数量或秒数不是正整数，阈值次序无效，或批次超过固定上界时抛出。
        """

        positive_values = (
            self.max_logical_bytes, self.disk_warning_bytes, self.disk_block_bytes, self.conversation_max_messages,
            self.deleted_retention_seconds, self.idempotency_retention_seconds, self.maintenance_interval_seconds,
        )
        if any(isinstance(value, bool) or not isinstance(value, int) or value <= 0 for value in positive_values):
            raise ValueError("存储治理的容量、数量和时间配置必须是正整数")
        ratios = (
            self.logical_warning_ratio,
            self.logical_block_ratio,
            self.disk_warning_ratio,
            self.disk_block_ratio,
        )
        if any(isinstance(value, bool) or not math.isfinite(value) for value in ratios):
            raise ValueError("存储治理比例必须是有限浮点数")
        if not 0 < self.logical_warning_ratio < self.logical_block_ratio <= 1:
            raise ValueError("PostgreSQL 逻辑用量比例必须满足 0 < warning < block <= 1")
        if not 0 < self.disk_block_ratio < self.disk_warning_ratio < 1:
            raise ValueError("磁盘剩余比例必须满足 0 < block < warning < 1")
        if self.disk_block_bytes >= self.disk_warning_bytes:
            raise ValueError("磁盘阻写绝对线必须低于告警绝对线")
        for field, count, maximum in (
            ("maintenance_batch_size", self.maintenance_batch_size, 100),
            ("maintenance_max_batches", self.maintenance_max_batches, 10),
        ):
            if isinstance(count, bool) or not isinstance(count, int) or not 1 <= count <= maximum:
                raise ValueError(f"{field} 必须是 1..{maximum} 范围内的整数")


@dataclass(frozen=True, slots=True)
class StorageCapacitySnapshot:
    """仅供内部治理和指标使用的容量快照。

    字段:
        logical_used_bytes（int）表示 ``pg_database_size`` 返回的当前应用数据库大小，单位字节。
        logical_used_ratio（float）表示数据库大小占配置上限的比例。
        disk_total_bytes（int）表示 PostgreSQL 所在宿主卷总空间，单位字节。
        disk_free_bytes（int）表示 PostgreSQL 所在宿主卷剩余空间，单位字节。
        disk_free_ratio（float）表示宿主卷剩余空间比例。
        level（StorageCapacityLevel）表示内部容量裁决级别。
        reason_code（str）表示可安全进入 readiness 的稳定原因码。

    安全不变量:
        字节数和比例禁止直接进入公开 readiness 响应；公开探测只能使用 ``reason_code``。
    """

    logical_used_bytes: int
    logical_used_ratio: float
    disk_total_bytes: int
    disk_free_bytes: int
    disk_free_ratio: float
    level: StorageCapacityLevel
    reason_code: str


@dataclass(frozen=True, slots=True)
class StorageMaintenanceReport:
    """一轮 PostgreSQL 生命周期维护的脱敏计数结果。

    字段:
        purged_conversations（int）表示本轮物理清理的软删除会话数。
        purged_idempotency_records（int）表示本轮独立清理的到期普通消息幂等终态数。
        failed_stale_idempotency_records（int）表示本轮从处理中转为 ``failed`` 或 ``unknown`` 的过期幂等记录数。
        purged_business_audit_records（int）表示本轮清理的到期或随会话物理清除的业务审计数。
        purged_governance_records（int）表示本轮清理的限流事件和租约数。
        batches（int）表示本轮处理的非空会话候选批次数。
        purged_tasks（int）表示随会话删除或按保留期和原轮截止清理的任务数；轮次、步骤和补答回执随任务级联清理。
    """

    purged_conversations: int
    purged_idempotency_records: int
    failed_stale_idempotency_records: int
    purged_business_audit_records: int
    purged_governance_records: int
    batches: int
    purged_tasks: int = 0


@dataclass(frozen=True, slots=True)
class SystemArtifactPurgeReport:
    """显式系统产物清理器的清理计数与残留状态。

    字段:
        purged_count（int）表示本轮清理的系统管理产物数量。
        overdue_remaining（bool）表示是否仍有到期系统产物，或无法安全确认清理完成。

    安全不变量:
        ``overdue_remaining`` 为真时 readiness 必须失败。用户自行导出的文件不得由实现纳入本报告
        或清理范围。
    """

    purged_count: int
    overdue_remaining: bool = False


@dataclass(frozen=True, slots=True)
class SystemArtifactPurgePlan:
    """系统受管产物的只读到期预览。

    字段:
        selected_count（int）表示按当前保留期确定的自有到期候选数量。
        blocked（bool）表示路径、链接、认证或归属证据不足，apply 必须在任何删除前失败关闭。

    安全不变量:
        预览不得创建目录、修改 mtime、删除文件或输出候选文件名和路径。
    """

    selected_count: int
    blocked: bool = False


@dataclass(frozen=True, slots=True)
class StorageMaintenanceHealth:
    """维护服务供 readiness 使用的最小内部健康状态。

    字段:
        completed_at（datetime | None）表示最近成功维护轮次采用的统一 UTC 时点；尚未成功时为空。
        failed（bool）表示最近一次维护是否异常失败。
        overdue_artifacts（bool）表示系统产物是否仍有到期残留，或无法安全确认清理完成。
    """

    completed_at: datetime | None
    failed: bool
    overdue_artifacts: bool


class StorageGovernancePort(Protocol):
    """容量探测与 PostgreSQL 生命周期维护端口。

    职责:
        向调度器和 readiness 暴露异步容量探测与单轮生命周期维护。

    边界:
        端口不创建后台任务、不返回公开 HTTP 响应体，也不接收任意文件目录。

    实现约束:
        容量快照读取应用数据库大小及可信宿主卷采样；业务维护必须幂等，按策略限制会话候选批量，
        不得执行 ``VACUUM``。
    """

    async def inspect_storage_capacity(self) -> StorageCapacitySnapshot:
        """读取一次容量快照，不修改 PostgreSQL。

        返回:
            StorageCapacitySnapshot: 内部容量指标与裁决结果。
        """

    async def run_storage_maintenance(self, *, current_time: datetime | None = None) -> StorageMaintenanceReport:
        """执行一轮幂等的 PostgreSQL 生命周期维护。

        参数:
            current_time（datetime | None）表示统一 UTC 时间；为空时由实现读取当前时间。

        返回:
            StorageMaintenanceReport: 本轮清理计数。
        """


class SystemArtifactPurger(Protocol):
    """清理一种显式注册的系统管理产物。

    职责:
        按实现声明清理系统暂存与验证产物；正式备份组由离线备份控制面维护。

    边界:
        不接收任意路径，不得清理用户自行复制或导出的文件。

    实现约束:
        必须报告到期残留或无法安全确认清理完成的状态，禁止吞掉失败并宣称清理完成。
    """

    async def purge_expired(self, *, current_time: datetime) -> SystemArtifactPurgeReport:
        """只清理该实现声明拥有的过期系统产物并返回剩余状态。

        参数:
            current_time（datetime）表示本轮统一 UTC 时间。

        返回:
            SystemArtifactPurgeReport: 清理数量，以及到期残留或无法安全确认清理完成的状态。
        """


class BlockingArtifactPurgerPort(Protocol):
    """只描述本机文件清理器的同步边界，禁止以此执行数据库事务。"""

    def purge_expired(self, *, current_time: datetime) -> SystemArtifactPurgeReport:
        """清理已登记的本机文件并返回残留状态。"""
        ...


class BlockingArtifactPurgerAdapter:
    """把本机文件清理委派到有界线程；数据库清理器直接使用异步端口。"""

    def __init__(self, purger: BlockingArtifactPurgerPort, runner: BlockingIoRunnerPort) -> None:
        self._purger, self._runner = purger, runner

    async def purge_expired(self, *, current_time: datetime) -> SystemArtifactPurgeReport:
        """等待取消安全的完整文件清理工作单元。"""
        return await self._runner.run(partial(self._purger.purge_expired, current_time=current_time))


class StorageMaintenanceService:
    """编排单轮异步存储维护并发布健康快照。

    职责:
        依次等待 PostgreSQL 生命周期维护与系统受管产物清理，并保存健康快照。

    边界:
        不创建后台任务、不选择维护周期或处理停止信号，也不读取环境、执行 ``VACUUM`` 或清理用户
        已导出到系统边界之外的文件。启动首轮、周期调度和 shutdown 归 ``PeriodicMaintenanceRuntime``。
    """

    def __init__(
        self,
        storage: StorageGovernancePort,
        *,
        artifact_purgers: Sequence[SystemArtifactPurger] = (),
    ) -> None:
        """保存异步维护端口和仅限系统产物的清理器。

        参数:
            storage（StorageGovernancePort）表示异步 PostgreSQL 生命周期与容量治理后端。
            artifact_purgers（Sequence[SystemArtifactPurger]）表示同轮执行的系统受管产物清理器。
        """

        self._storage = storage
        self._artifact_purgers = tuple(artifact_purgers)
        self._state_lock = RLock()
        self._health = StorageMaintenanceHealth(completed_at=None, failed=False, overdue_artifacts=False)

    @property
    def health(self) -> StorageMaintenanceHealth:
        """返回线程安全的最近一轮维护健康快照。

        返回:
            StorageMaintenanceHealth: 最近成功轮次时点、失败标记和产物清理阻断标记。
        """

        with self._state_lock:
            return self._health

    async def run_once(self, *, current_time: datetime | None = None) -> StorageMaintenanceReport:
        """等待一轮异步 PostgreSQL 与系统产物维护完成。

        参数:
            current_time（datetime | None）表示测试可注入的 UTC 时间；为空时使用服务端当前时间。

        返回:
            StorageMaintenanceReport: PostgreSQL 生命周期清理计数。

        副作用:
            物理清理满保留期的软删除会话和到期系统产物；不会执行 ``VACUUM`` 或删除用户导出。

        异常:
            Exception: 任一底层维护失败时记录失败状态并传播，由启动所有者或维护 Runtime 决定失败启动、
                停止周期任务或告警。

        取消语义:
            PostgreSQL 事务由异步仓储收口；同步文件清理由各自的有界适配器等待真实操作完成。
        """

        current_time = current_time or now_utc()
        try:
            report = await self._storage.run_storage_maintenance(current_time=current_time)
            artifact_reports = [
                await purger.purge_expired(current_time=current_time) for purger in self._artifact_purgers
            ]
        except BaseException:
            with self._state_lock:
                self._health = StorageMaintenanceHealth(
                    completed_at=self._health.completed_at,
                    failed=True,
                    overdue_artifacts=self._health.overdue_artifacts,
                )
            raise
        with self._state_lock:
            self._health = StorageMaintenanceHealth(
                completed_at=current_time,
                failed=False,
                overdue_artifacts=any(item.overdue_remaining for item in artifact_reports),
            )
        return report


class StorageReadinessService:
    """把容量与维护健康压缩为只含稳定原因码的 readiness 服务。"""

    def __init__(
        self,
        storage: StorageGovernancePort,
        policy: StorageGovernancePolicy,
        *,
        maintenance: StorageMaintenanceService | None = None,
    ) -> None:
        """保存异步只读容量端口和可选维护调度状态。

        参数:
            storage（StorageGovernancePort）表示异步容量探测后端。
            policy（StorageGovernancePolicy）表示容量和维护周期阈值。
            maintenance（StorageMaintenanceService | None）表示可选维护健康状态来源。
        """

        self._storage = storage
        self._policy = policy
        self._maintenance = maintenance

    @property
    def check_refs(self) -> tuple[str, ...]:
        """返回本组件构造期即可声明的唯一公开检查身份。

        返回:
            tuple[str, ...]: 固定为 ``("storage",)``，供运行聚合器在执行 I/O 前验证全局闭集。
        """

        return (_STORAGE_READINESS_CHECK_REF,)

    async def check_readiness(self) -> ReadinessData:
        """执行容量探测并返回不包含大小、比例或路径的单项检查。

        返回:
            ReadinessData: 硬容量线、容量检查失败、已登记维护未执行、失败或逾期，以及产物清理未确认完成
            时为 ``not_ready``；维护正常时，容量软线为 ``degraded``，其余为 ``ready``。
        """

        capacity: StorageCapacitySnapshot | None = None
        capacity_failure = BoundaryFailureCapture(lambda _error: True)
        with capacity_failure:
            capacity = await self._storage.inspect_storage_capacity()
        capacity_failure.raise_control_flow()
        if capacity_failure.failure is not None or capacity is None:
            emit_internal_failure(
                capacity_failure.source_exception,
                trace_id=create_trace_id(),
                operation_id="storage.readiness.capacity",
                context={"failure_stage": "capacity_inspection"},
            )
            check = _storage_check(ReadinessCheckStatus.NOT_READY, "STORAGE_CHECK_FAILED")
            return ReadinessData(status=ReadinessStatus.NOT_READY, checks=(check,))
        status = _capacity_readiness_status(capacity.level)
        reason_code = capacity.reason_code
        if self._maintenance is not None:
            health = self._maintenance.health
            if health.failed:
                status, reason_code = ReadinessCheckStatus.NOT_READY, "STORAGE_MAINTENANCE_FAILED"
            elif health.completed_at is None:
                status, reason_code = ReadinessCheckStatus.NOT_READY, "STORAGE_MAINTENANCE_NOT_RUN"
            elif health.overdue_artifacts:
                status, reason_code = ReadinessCheckStatus.NOT_READY, "STORAGE_RETENTION_OVERDUE"
            elif now_utc() > health.completed_at + timedelta(seconds=2 * self._policy.maintenance_interval_seconds):
                status, reason_code = ReadinessCheckStatus.NOT_READY, "STORAGE_MAINTENANCE_OVERDUE"
        check = _storage_check(status, reason_code)
        readiness_status = {
            ReadinessCheckStatus.READY: ReadinessStatus.READY,
            ReadinessCheckStatus.DEGRADED: ReadinessStatus.DEGRADED,
            ReadinessCheckStatus.NOT_READY: ReadinessStatus.NOT_READY,
        }[status]
        return ReadinessData(status=readiness_status, checks=(check,))


def _classify_capacity(
    *,
    logical_ratio: float,
    disk_free_bytes: int,
    disk_free_ratio: float,
    policy: StorageGovernancePolicy,
) -> tuple[StorageCapacityLevel, str]:
    """按“任一条件触线即取更严格级别”裁决容量状态。

    参数:
        logical_ratio（float）表示 PostgreSQL 当前应用数据库大小占配置上限的比例。
        disk_free_bytes（int）表示宿主卷剩余字节数。
        disk_free_ratio（float）表示宿主卷剩余比例。
        policy（StorageGovernancePolicy）表示冻结容量阈值。

    返回:
        tuple[StorageCapacityLevel, str]: 内部级别与稳定脱敏原因码。
    """

    if logical_ratio >= policy.logical_block_ratio:
        return StorageCapacityLevel.BLOCKED, "STORAGE_LOGICAL_HARD_LIMIT"
    if disk_free_bytes < policy.disk_block_bytes or disk_free_ratio < policy.disk_block_ratio:
        return StorageCapacityLevel.BLOCKED, "STORAGE_DISK_HARD_LIMIT"
    if logical_ratio >= policy.logical_warning_ratio:
        return StorageCapacityLevel.DEGRADED, "STORAGE_LOGICAL_SOFT_LIMIT"
    if disk_free_bytes < policy.disk_warning_bytes or disk_free_ratio < policy.disk_warning_ratio:
        return StorageCapacityLevel.DEGRADED, "STORAGE_DISK_SOFT_LIMIT"
    return StorageCapacityLevel.READY, "STORAGE_WITHIN_LIMITS"


def _capacity_readiness_status(level: StorageCapacityLevel) -> ReadinessCheckStatus:
    """把内部容量级别映射为公开 readiness 状态。

    参数:
        level（StorageCapacityLevel）表示内部容量裁决级别。

    返回:
        ReadinessCheckStatus: ready、degraded 或 not_ready。
    """

    return {
        StorageCapacityLevel.READY: ReadinessCheckStatus.READY,
        StorageCapacityLevel.DEGRADED: ReadinessCheckStatus.DEGRADED,
        StorageCapacityLevel.BLOCKED: ReadinessCheckStatus.NOT_READY,
    }[level]


def _storage_check(status: ReadinessCheckStatus, reason_code: str) -> ReadinessCheck:
    """构造不含路径、大小、比例或 Secret 的固定 storage 检查。

    参数:
        status（ReadinessCheckStatus）表示公开检查状态。
        reason_code（str）表示稳定脱敏原因码。

    返回:
        ReadinessCheck: ``check_ref=storage`` 的必需检查。
    """

    return ReadinessCheck(
        check_ref=_STORAGE_READINESS_CHECK_REF,
        status=status,
        required=True,
        reason_code=reason_code,
    )
