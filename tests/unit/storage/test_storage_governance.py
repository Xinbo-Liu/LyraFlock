"""验证存储策略、容量就绪状态和维护失败的公开原因。"""

import json
from datetime import UTC, datetime

import pytest

from app.infrastructure.storage.governance import (
    StorageCapacityLevel,
    StorageCapacitySnapshot,
    StorageGovernancePolicy,
    StorageMaintenanceReport,
    StorageMaintenanceService,
    StorageReadinessService,
    SystemArtifactPurgeReport,
    _classify_capacity,
)
from app.schemas.health import ReadinessStatus
from tests.negative_boundary_test_support import construct_untrusted

pytestmark = pytest.mark.anyio


def test_logical_capacity_blocks_from_hard_limit() -> None:
    """磁盘空间充足时，逻辑容量恰好到达硬线才阻写。"""
    policy = StorageGovernancePolicy()
    room = policy.disk_warning_bytes * 2
    for ratio, level in ((0.9499, StorageCapacityLevel.DEGRADED), (0.95, StorageCapacityLevel.BLOCKED)):
        actual, _ = _classify_capacity(logical_ratio=ratio, disk_free_bytes=room, disk_free_ratio=1, policy=policy)
        assert actual is level


@pytest.mark.parametrize(
    "overrides",
    [
        {"max_logical_bytes": True},
        {"logical_warning_ratio": float("nan")},
        {"logical_block_ratio": float("inf")},
        {"logical_warning_ratio": 0.95, "logical_block_ratio": 0.80},
        {"disk_block_ratio": 0.20, "disk_warning_ratio": 0.10},
        {"disk_block_bytes": 3 * 1024**3, "disk_warning_bytes": 2 * 1024**3},
        {"maintenance_batch_size": 1.6},
        {"maintenance_max_batches": 1.6},
        {"maintenance_batch_size": 101},
        {"maintenance_max_batches": 11},
    ],
)
def test_storage_policy_rejects_non_finite_bool_and_unbounded_work(overrides: dict[str, object]) -> None:
    """策略对象自身必须拒绝非有限比例、布尔伪整数和突破固定批次上界的配置。

    参数:
        overrides（dict[str, object]）表示本轮参数化注入的非法策略字段和值。
    """

    with pytest.raises(ValueError):
        construct_untrusted(StorageGovernancePolicy, **overrides)


class _FakeStorage:
    """readiness 与维护测试使用的原生异步存储端口。"""

    def __init__(
        self,
        snapshot: StorageCapacitySnapshot,
        *,
        inspect_error: bool = False,
        maintenance_error: bool = False,
    ) -> None:
        """保存固定容量快照和可选失败注入开关。

        参数:
            snapshot（StorageCapacitySnapshot）表示容量检查替身每次返回的固定存储快照。
            inspect_error（bool）表示是否让容量检查阶段注入异常。
            maintenance_error（bool）表示是否让存储维护阶段注入异常。
        """

        self.snapshot = snapshot
        self.inspect_error = inspect_error
        self.maintenance_error = maintenance_error
        self.maintenance_calls = 0

    async def inspect_storage_capacity(self) -> StorageCapacitySnapshot:
        """返回固定容量快照。

        返回:
            StorageCapacitySnapshot: 测试构造时注入的容量级别和脱敏原因码。
        """

        if self.inspect_error:
            raise RuntimeError("injected capacity failure")
        return self.snapshot

    async def run_storage_maintenance(self, *, current_time: datetime | None = None) -> StorageMaintenanceReport:
        """记录调用并返回零清理报告。

        参数:
            current_time（datetime | None）表示调用方冻结的维护时间；替身只记录调用次数。

        返回:
            StorageMaintenanceReport: 无清理且本轮完成的确定性维护报告。
        """

        _ = current_time
        self.maintenance_calls += 1
        if self.maintenance_error:
            raise RuntimeError("injected maintenance failure")
        return StorageMaintenanceReport(0, 0, 0, 0, 0, 0)


class _ArtifactPurger:
    """系统产物清理组合测试替身。"""

    @staticmethod
    async def purge_expired(*, current_time: datetime) -> SystemArtifactPurgeReport:
        """返回仍有到期系统产物，验证 readiness 失败关闭。

        参数:
            current_time（datetime）表示维护服务统一传入的 UTC 清理时间边界。

        返回:
            SystemArtifactPurgeReport: 声明已清理一个产物但仍有逾期残留的失败关闭报告。
        """

        _ = current_time
        return SystemArtifactPurgeReport(purged_count=1, overdue_remaining=True)


async def test_readiness_exposes_only_reason_code_and_maintenance_retention_failure() -> None:
    """storage readiness 不得公开大小或路径，到期系统产物未清尽时必须 not_ready。"""

    snapshot = StorageCapacitySnapshot(
        logical_used_bytes=123456,
        logical_used_ratio=0.10,
        disk_total_bytes=999999,
        disk_free_bytes=888888,
        disk_free_ratio=0.88,
        level=StorageCapacityLevel.READY,
        reason_code="STORAGE_WITHIN_LIMITS",
    )
    storage = _FakeStorage(snapshot)
    policy = StorageGovernancePolicy()
    maintenance = StorageMaintenanceService(storage, artifact_purgers=(_ArtifactPurger(),))
    await maintenance.run_once(current_time=datetime.now(UTC))
    readiness = await StorageReadinessService(storage, policy, maintenance=maintenance).check_readiness()
    payload = readiness.model_dump(mode="json")

    assert readiness.status is ReadinessStatus.NOT_READY
    assert payload["checks"] == [
        {
            "check_ref": "storage",
            "status": "not_ready",
            "required": True,
            "reason_code": "STORAGE_RETENTION_OVERDUE",
        }
    ]
    assert "123456" not in json.dumps(payload)
    assert storage.maintenance_calls == 1


@pytest.mark.parametrize(
    ("level", "reason_code", "expected_status"),
    [
        (StorageCapacityLevel.READY, "STORAGE_WITHIN_LIMITS", ReadinessStatus.READY),
        (StorageCapacityLevel.DEGRADED, "STORAGE_LOGICAL_SOFT_LIMIT", ReadinessStatus.DEGRADED),
        (StorageCapacityLevel.BLOCKED, "STORAGE_LOGICAL_HARD_LIMIT", ReadinessStatus.NOT_READY),
    ],
)
async def test_readiness_maps_each_capacity_level(
    level: StorageCapacityLevel,
    reason_code: str,
    expected_status: ReadinessStatus,
) -> None:
    """容量 ready、软线和硬线必须分别映射为 ready、degraded 和 not_ready。

    参数:
        level（StorageCapacityLevel）表示本轮参数化注入的底层容量等级。
        reason_code（str）表示与容量等级匹配的稳定脱敏原因码。
        expected_status（ReadinessStatus）表示对外 readiness 应聚合得到的状态。
    """

    storage = _FakeStorage(StorageCapacitySnapshot(1, 0.1, 100, 90, 0.9, level, reason_code))
    readiness = await StorageReadinessService(storage, StorageGovernancePolicy()).check_readiness()
    assert readiness.status is expected_status
    assert readiness.checks[0].reason_code == reason_code


async def test_readiness_fails_closed_for_probe_and_maintenance_states() -> None:
    """容量探测异常、维护未运行、维护失败和调度过期均必须给出稳定 not_ready 原因。"""

    snapshot = StorageCapacitySnapshot(
        1,
        0.1,
        100,
        90,
        0.9,
        StorageCapacityLevel.READY,
        "STORAGE_WITHIN_LIMITS",
    )
    policy = StorageGovernancePolicy()
    probe_failure = _FakeStorage(snapshot, inspect_error=True)
    readiness = await StorageReadinessService(probe_failure, policy).check_readiness()
    assert readiness.checks[0].reason_code == "STORAGE_CHECK_FAILED"

    storage = _FakeStorage(snapshot)
    never_run = StorageMaintenanceService(storage)
    readiness = await StorageReadinessService(storage, policy, maintenance=never_run).check_readiness()
    assert readiness.checks[0].reason_code == "STORAGE_MAINTENANCE_NOT_RUN"

    failing_storage = _FakeStorage(snapshot, maintenance_error=True)
    failed = StorageMaintenanceService(failing_storage)
    with pytest.raises(RuntimeError, match="injected maintenance failure"):
        await failed.run_once()
    readiness = await StorageReadinessService(failing_storage, policy, maintenance=failed).check_readiness()
    assert readiness.checks[0].reason_code == "STORAGE_MAINTENANCE_FAILED"

    overdue = StorageMaintenanceService(storage)
    await overdue.run_once(current_time=datetime(2020, 1, 1, tzinfo=UTC))
    readiness = await StorageReadinessService(storage, policy, maintenance=overdue).check_readiness()
    assert readiness.checks[0].reason_code == "STORAGE_MAINTENANCE_OVERDUE"

    healthy = StorageMaintenanceService(storage)
    await healthy.run_once(current_time=datetime.now(UTC))
    readiness = await StorageReadinessService(storage, policy, maintenance=healthy).check_readiness()
    assert readiness.status is ReadinessStatus.READY
