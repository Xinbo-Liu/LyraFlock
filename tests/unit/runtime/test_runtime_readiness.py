"""运行时 readiness 聚合与维护生命周期负向测试。"""

from __future__ import annotations

import asyncio
import inspect
from collections.abc import Coroutine
from datetime import datetime
from typing import Any, Never
from unittest.mock import AsyncMock

import pytest

from app.application.readiness import RuntimeReadinessPolicy, RuntimeReadinessService
from app.infrastructure.runtime_maintenance import PeriodicMaintenanceRuntime
from app.infrastructure.storage.governance import (
    StorageCapacityLevel,
    StorageCapacitySnapshot,
    StorageMaintenanceReport,
    StorageMaintenanceService,
)
from app.schemas.health import ReadinessCheck, ReadinessCheckStatus, ReadinessData, ReadinessStatus
from app.schemas.material_readiness import (
    MaterialDomain,
    MaterialReadinessItem,
    MaterialReadinessRegistry,
)


def _material_registry(*, allowed: bool) -> MaterialReadinessRegistry:
    """构造同时覆盖模型与识别域的材料快照。

    参数:
        allowed（bool）控制两个材料域是否同时允许真实集成。

    返回:
        MaterialReadinessRegistry: 模型与识别域状态一致的确定性材料登记快照。
    """

    return MaterialReadinessRegistry(
        items=tuple(
            MaterialReadinessItem(
                domain=domain,
                real_integration_allowed=allowed,
                block_reason_code=None if allowed else f"{domain.value.upper()}_READINESS_BLOCKED",
            )
            for domain in (MaterialDomain.MODEL_SERVICE,)
        ),
    )


@pytest.mark.anyio
async def test_runtime_readiness_reports_process_and_internal_transport_without_addresses() -> None:
    """进程和明文内部传输分别报告状态，响应不泄露网络地址。"""

    service = RuntimeReadinessService(
        RuntimeReadinessPolicy(),
        _material_registry(allowed=False),
    )

    data = await service.check_readiness()

    assert data.status is ReadinessStatus.DEGRADED
    assert {item.reason_code for item in data.checks} == {
        "PROCESS_RESPONSIVE",
        "PLAINTEXT_HTTP",
    }
    assert {item.check_ref for item in data.checks} == {"process", "transport"}
    assert "127.0.0.1" not in data.model_dump_json()
    assert all(set(item.model_dump()) == {"check_ref", "status", "required", "reason_code"} for item in data.checks)


@pytest.mark.anyio
async def test_requested_real_integrations_with_blocked_material_are_not_ready() -> None:
    """启用模型所需材料未准入时必须 503 语义；识别准入由独立插件持有。"""

    service = RuntimeReadinessService(
        RuntimeReadinessPolicy(
            required_material_domains=(MaterialDomain.MODEL_SERVICE,),
        ),
        _material_registry(allowed=False),
    )

    data = await service.check_readiness()

    assert data.status is ReadinessStatus.NOT_READY
    material_checks = {item.check_ref: item for item in data.checks if item.check_ref.startswith("material_")}
    assert set(material_checks) == {"material_model_service"}
    assert all(item.required and item.status is ReadinessCheckStatus.NOT_READY for item in material_checks.values())
    assert all(item.reason_code == "MATERIAL_DOMAIN_NOT_READY" for item in material_checks.values())


class _NotReadyComponent:
    """为聚合测试提供一个不泄露底层信息的必需失败检查。"""

    @property
    def check_refs(self) -> tuple[str, ...]:
        """声明与运行结果一致的固定 storage 身份。

        返回:
            tuple[str, ...]: 声明与运行结果一致的固定 storage 身份。
        """

        return ("storage",)

    @staticmethod
    async def check_readiness() -> ReadinessData:
        """返回固定存储失败检查。

        返回:
            ReadinessData: 含一个必需 not_ready 存储检查的脱敏结果。
        """

        check = ReadinessCheck(
            check_ref="storage",
            status=ReadinessCheckStatus.NOT_READY,
            required=True,
            reason_code="STORAGE_CHECK_FAILED",
        )
        return ReadinessData(status=ReadinessStatus.NOT_READY, checks=(check,))


class _CollidingComponent:
    """故意复用进程检查引用的组件替身。"""

    def __init__(self) -> None:
        """初始化零调用计数，证明碰撞在探测前失败。"""

        self.calls = 0

    @property
    def check_refs(self) -> tuple[str, ...]:
        """声明与进程固定检查冲突的身份。

        返回:
            tuple[str, ...]: 声明与进程固定检查冲突的身份。
        """

        return ("process",)

    async def check_readiness(self) -> ReadinessData:
        """返回组件内部合法、但与运行聚合器固定检查冲突的数据。

        返回:
            ReadinessData: 返回组件内部合法、但与运行聚合器固定检查冲突的数据。
        """

        self.calls += 1
        check = ReadinessCheck(
            check_ref="process",
            status=ReadinessCheckStatus.READY,
            required=False,
            reason_code="COMPONENT_READY",
        )
        return ReadinessData(status=ReadinessStatus.READY, checks=(check,))


@pytest.mark.anyio
async def test_required_component_failure_dominates_optional_degradation() -> None:
    """存储等必需组件失败必须压过内部 HTTP transport 的可接受降级。"""

    service = RuntimeReadinessService(
        RuntimeReadinessPolicy(),
        _material_registry(allowed=True),
        components=(_NotReadyComponent(),),
    )

    data = await service.check_readiness()

    assert data.status is ReadinessStatus.NOT_READY
    assert data.checks[-1].reason_code == "STORAGE_CHECK_FAILED"


def test_runtime_readiness_rejects_check_ref_collision_before_probe() -> None:
    """组件不得复用固定检查身份，冲突必须在构造期且零探测失败。"""

    component = _CollidingComponent()

    with pytest.raises(ValueError, match="全局唯一"):
        RuntimeReadinessService(
            RuntimeReadinessPolicy(),
            _material_registry(allowed=True),
            components=(component,),
        )

    assert component.calls == 0


class _DeclaredReadinessComponent:
    """声明任意检查身份、但不应在启动合同失败时执行的组件替身。"""

    def __init__(self, check_refs: tuple[str, ...]) -> None:
        """保存不可变身份闭集并初始化调用计数。

        参数:
            check_refs（tuple[str, ...]）表示待注入运行聚合器的检查身份。
        """

        self._check_refs = check_refs
        self.calls = 0

    @property
    def check_refs(self) -> tuple[str, ...]:
        """返回测试声明的检查身份闭集。

        返回:
            tuple[str, ...]: 返回测试声明的检查身份闭集。
        """

        return self._check_refs

    async def check_readiness(self) -> ReadinessData:
        """记录意外执行并返回第一个声明身份的最小检查。

        返回:
            ReadinessData: 记录意外执行并返回第一个声明身份的最小检查。
        """

        self.calls += 1
        check = ReadinessCheck(
            check_ref=self._check_refs[0],
            status=ReadinessCheckStatus.READY,
            required=False,
            reason_code="COMPONENT_READY",
        )
        return ReadinessData(status=ReadinessStatus.READY, checks=(check,))


@pytest.mark.parametrize("colliding_ref", ("material_model_service", "storage"))
def test_runtime_readiness_rejects_material_and_component_collisions_before_probe(
    colliding_ref: str,
) -> None:
    """材料与组件之间以及组件彼此之间的身份冲突都必须在构造期失败。

    参数:
        colliding_ref（str）表示与材料或 storage 组件重复的检查身份。
    """

    colliding = _DeclaredReadinessComponent((colliding_ref,))
    components = (
        (_NotReadyComponent(), colliding)
        if colliding_ref == "storage"
        else (colliding,)
    )
    with pytest.raises(ValueError, match="全局唯一"):
        RuntimeReadinessService(
            RuntimeReadinessPolicy(
                required_material_domains=(MaterialDomain.MODEL_SERVICE,),
            ),
            _material_registry(allowed=True),
            components=components,
        )
    assert colliding.calls == 0


def test_runtime_readiness_enforces_public_check_count_before_probe() -> None:
    """固定检查加组件声明超过 32 项时必须在任何探测前失败。"""

    component = _DeclaredReadinessComponent(tuple(f"optional_{index}" for index in range(31)))
    with pytest.raises(ValueError, match="数量"):
        RuntimeReadinessService(
            RuntimeReadinessPolicy(),
            _material_registry(allowed=True),
            components=(component,),
        )
    assert component.calls == 0


def test_readiness_check_ref_uses_shared_64_character_boundary() -> None:
    """公开 Schema 必须接受 64 字符并拒绝 65 字符，与中立贡献契约保持同一上限。"""

    accepted = ReadinessCheck(
        check_ref="r" * 64,
        status=ReadinessCheckStatus.READY,
        required=False,
        reason_code="BOUNDARY_READY",
    )
    assert len(accepted.check_ref) == 64
    with pytest.raises(ValueError):
        ReadinessCheck(
            check_ref="r" * 65,
            status=ReadinessCheckStatus.READY,
            required=False,
            reason_code="BOUNDARY_READY",
        )


def test_readiness_schema_rejects_duplicate_check_refs() -> None:
    """直接构造公开 Schema 时也必须拒绝重复引用，不能只依赖特定聚合器。"""

    duplicate = ReadinessCheck(
        check_ref="process",
        status=ReadinessCheckStatus.READY,
        required=True,
        reason_code="PROCESS_RESPONSIVE",
    )
    with pytest.raises(ValueError, match="全局唯一"):
        ReadinessData(
            status=ReadinessStatus.READY,
            checks=(duplicate, duplicate.model_copy()),
        )


class _MaintenanceStorage:
    """记录维护调用次数的异步存储治理替身。"""

    def __init__(self, *, fail: bool = False) -> None:
        """初始化记录维护次数并可注入维护失败的存储替身。

        参数:
            fail（bool）表示是否让维护或探测替身注入预设失败。
        """

        self.calls = 0
        self.fail = fail

    @staticmethod
    async def inspect_storage_capacity() -> StorageCapacitySnapshot:
        """返回固定 ready 容量快照。

        返回:
            StorageCapacitySnapshot: 不触发软、硬水位的确定性容量快照。
        """

        return StorageCapacitySnapshot(0, 0.0, 1, 1, 1.0, StorageCapacityLevel.READY, "STORAGE_WITHIN_LIMITS")

    async def run_storage_maintenance(self, *, current_time: datetime | None = None) -> StorageMaintenanceReport:
        """记录首轮维护，并按测试开关注入异常。

        参数:
            current_time（datetime | None）表示调用方冻结的维护时间；替身不依赖其具体值。

        返回:
            StorageMaintenanceReport: 无删除且检查完成的确定性维护报告。

        异常:
            RuntimeError: 测试显式打开失败注入时抛出。
        """

        _ = current_time
        self.calls += 1
        if self.fail:
            raise RuntimeError("injected-maintenance-failure")
        return StorageMaintenanceReport(0, 0, 0, 0, 0, 0)


@pytest.mark.anyio
async def test_maintenance_runtime_completes_first_run_before_start_and_closes_idempotently() -> None:
    """lifespan 资源必须在开放入口前完成一次维护，shutdown 可重复调用。"""

    storage = _MaintenanceStorage()
    service = StorageMaintenanceService(storage)
    wake = asyncio.Event()
    runtime = PeriodicMaintenanceRuntime(service, interval_seconds=3_600, work_available=wake)

    await runtime.astart()
    assert storage.calls == 1
    wake.set()
    async with asyncio.timeout(2):
        while storage.calls < 2:
            await asyncio.sleep(0)
    await runtime.aclose()
    await runtime.aclose()


@pytest.mark.anyio
async def test_maintenance_runtime_fails_application_start_when_first_run_fails() -> None:
    """首轮维护失败必须传播到 lifespan，禁止后台吞错后开放入口。"""

    service = StorageMaintenanceService(
        _MaintenanceStorage(fail=True),
    )
    runtime = PeriodicMaintenanceRuntime(service, interval_seconds=3_600)

    with pytest.raises(RuntimeError, match="injected-maintenance-failure"):
        await runtime.astart()
    await runtime.aclose()


@pytest.mark.anyio
@pytest.mark.parametrize("cancelled", (False, True), ids=("error", "cancelled"))
async def test_maintenance_runtime_closes_unowned_periodic_work_when_task_creation_fails(
    monkeypatch: pytest.MonkeyPatch, cancelled: bool,
) -> None:
    """调度失败会关闭未接管协程并保留原异常，随后仍能启动和关闭。"""
    storage = _MaintenanceStorage()
    runtime = PeriodicMaintenanceRuntime(StorageMaintenanceService(storage), interval_seconds=3_600)
    operations: list[Coroutine[Any, Any, None]] = []
    failure = asyncio.CancelledError("scheduler cancelled") if cancelled else RuntimeError("scheduler failed")

    def reject_task(operation: Coroutine[Any, Any, None], *, name: str) -> Never:
        operations.append(operation)
        raise failure

    try:
        with monkeypatch.context() as fault:
            fault.setattr(asyncio, "create_task", reject_task)
            with pytest.raises(type(failure)) as captured:
                await runtime.astart()
        assert captured.value is failure
        assert storage.calls == 1
        assert len(operations) == 1
        assert inspect.getcoroutinestate(operations[0]) == inspect.CORO_CLOSED
        await runtime.astart()
        await runtime.aclose()
        assert storage.calls == 2
    finally:
        for operation in operations:
            operation.close()


@pytest.mark.parametrize(
    "interval_seconds, shutdown_timeout_seconds",
    ((0, 30.0), (3_600, 0.0), (float("nan"), 30.0), (3_600, float("inf"))),
)
def test_maintenance_runtime_rejects_unbounded_time_configuration(
    interval_seconds: float,
    shutdown_timeout_seconds: float,
) -> None:
    """维护周期和关闭等待必须为正数，避免忙循环或无限关闭语义。

    参数:
        interval_seconds（int）表示当前参数化的维护周期秒数。
        shutdown_timeout_seconds（float）表示当前参数化的关闭等待秒数。
    """

    service = StorageMaintenanceService(
        _MaintenanceStorage(),
    )
    with pytest.raises(ValueError, match="必须大于 0"):
        PeriodicMaintenanceRuntime(
            service,
            interval_seconds=interval_seconds,
            shutdown_timeout_seconds=shutdown_timeout_seconds,
        )


@pytest.mark.anyio
async def test_maintenance_runtime_rejects_duplicate_start() -> None:
    """首轮尚未返回时的并发启动只执行一次，随后到达的关闭等待首轮交接。"""

    entered, release = asyncio.Event(), asyncio.Event()
    service = AsyncMock()

    async def first_round(*, current_time: datetime | None = None) -> None:
        entered.set()
        await release.wait()

    service.run_once.side_effect = first_round
    runtime = PeriodicMaintenanceRuntime(service, interval_seconds=3_600)
    start = asyncio.create_task(runtime.astart())
    await entered.wait()
    duplicate = asyncio.create_task(runtime.astart())
    close = asyncio.create_task(runtime.aclose())
    await asyncio.sleep(0)
    closed_during_first_round = close.done()
    release.set()
    await start
    try:
        with pytest.raises(RuntimeError, match="不得重复启动"):
            await duplicate
    finally:
        await close
    assert not closed_during_first_round
    service.run_once.assert_awaited_once()


@pytest.mark.anyio
async def test_maintenance_runtime_runs_periodically_and_stops_after_maintenance_failure() -> None:
    """周期到期应执行下一轮；后台维护失败后应停止，避免异常忙循环。"""

    storage = _MaintenanceStorage()
    service = StorageMaintenanceService(storage)
    runtime = PeriodicMaintenanceRuntime(service, interval_seconds=0.001)
    await runtime.astart()
    storage.fail = True

    async def wait_for_failed_round() -> None:
        """让事件循环推进，直到第二轮维护已执行。"""

        while storage.calls < 2:
            await asyncio.sleep(0)

    await asyncio.wait_for(wait_for_failed_round(), timeout=0.2)
    calls_after_failure = storage.calls
    await asyncio.sleep(0)
    await runtime.aclose()

    assert calls_after_failure == 2
    assert storage.calls == calls_after_failure


@pytest.mark.anyio
async def test_maintenance_shutdown_waits_for_cancelled_round() -> None:
    """工作通知触发的维护超过优雅等待预算时，关闭会等到服务完成取消清理。"""

    wake, entered, drained = asyncio.Event(), asyncio.Event(), asyncio.Event()
    service = AsyncMock()
    runtime = PeriodicMaintenanceRuntime(service, interval_seconds=3_600, shutdown_timeout_seconds=0.01,
                                         work_available=wake)
    await runtime.astart()

    async def active_round(*, current_time: datetime | None = None) -> None:
        entered.set()
        try:
            await asyncio.Future[None]()
        finally:
            drained.set()

    service.run_once.side_effect = active_round
    wake.set()
    await entered.wait()
    await runtime.aclose()
    assert drained.is_set()
