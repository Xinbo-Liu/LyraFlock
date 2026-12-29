"""验证异步存储与维护任务的线程边界、等待和取消。"""

from __future__ import annotations

import asyncio
import threading
from datetime import UTC, datetime

import pytest

from app.application.business_audit import BusinessAuditRecord
from app.application.conversation.contracts import (
    StoredConversation,
)
from app.application.conversation.memory_store import InMemoryConversationStore
from app.application.conversation.session_facts import ConversationSessionFact
from app.application.request_governance import (
    InMemoryRequestGovernanceStore,
    LocalRequestGovernanceConfig,
    LocalRequestGovernor,
    RateLimitRejection,
    RequestGovernanceLease,
    default_local_request_governance_config,
)
from app.infrastructure.async_io import (
    BoundedBlockingIoRunner,
)
from app.infrastructure.memory_store_adapters import AsyncConversationStoreAdapter, AsyncRequestGovernanceStoreAdapter
from app.infrastructure.runtime_maintenance import PeriodicMaintenanceRuntime, _await_cancelled_task
from app.infrastructure.storage.governance import (
    BlockingArtifactPurgerAdapter,
    StorageCapacityLevel,
    StorageCapacitySnapshot,
    StorageMaintenanceReport,
    StorageMaintenanceService,
    SystemArtifactPurgeReport,
)
from tests.business_audit_test_support import WorkbenchConversationOwner, build_test_creation_audit

_REQUEST_LIMITS = default_local_request_governance_config()


class _ThreadRecordingConversationStore(InMemoryConversationStore):
    """记录一次完整会话 Store 方法所在工作线程。"""

    def __init__(self) -> None:
        """初始化内存后端和线程记录。"""

        super().__init__()
        self.thread_ids: list[int] = []
        self.thread_names: list[str] = []

    def add_conversation(
        self,
        conversation: StoredConversation,
        creation_audit: BusinessAuditRecord,
    ) -> None:
        """在调用前后记录线程，证明完整方法没有跨线程拆分。

        参数:
            conversation（StoredConversation）表示待写入的测试会话。
            creation_audit（BusinessAuditRecord）表示与会话同一工作单元写入的创建审计。
        """

        self.thread_ids.append(threading.get_ident())
        self.thread_names.append(threading.current_thread().name)
        super().add_conversation(conversation, creation_audit)
        self.thread_ids.append(threading.get_ident())


class _ThreadRecordingGovernanceStore(InMemoryRequestGovernanceStore):
    """记录一次完整请求治理事务所在工作线程。"""

    def __init__(self) -> None:
        """初始化内存治理后端和线程记录。"""

        super().__init__()
        self.thread_ids: list[int] = []
        self.thread_names: list[str] = []

    def acquire_message_send(
        self,
        *,
        config: LocalRequestGovernanceConfig,
        account_key: str,
        conversation_id: str,
        now_seconds: float,
        lease_id: str,
    ) -> RequestGovernanceLease | RateLimitRejection:
        """在完整 acquire 事务前后记录同一工作线程。

        参数:
            config（LocalRequestGovernanceConfig）表示当前请求治理阈值。
            account_key（str）表示测试账号治理键。
            conversation_id（str）表示测试会话治理键。
            now_seconds（float）表示测试冻结的 Unix 时间。
            lease_id（str）表示当前唯一租约引用。

        返回:
            RequestGovernanceLease | RateLimitRejection: 返回内存后端的原子治理裁决。
        """

        self.thread_ids.append(threading.get_ident())
        self.thread_names.append(threading.current_thread().name)
        result = super().acquire_message_send(
            config=config,
            account_key=account_key,
            conversation_id=conversation_id,
            now_seconds=now_seconds,
            lease_id=lease_id,
        )
        self.thread_ids.append(threading.get_ident())
        return result


class _CancellationControlledGovernanceStore(InMemoryRequestGovernanceStore):
    """把 acquire 提交与补偿 release 分别停在可观测线程边界的治理后端。"""

    def __init__(self, *, fail_after_release: bool = False) -> None:
        """初始化两阶段线程门闩和释放计数。

        参数:
            fail_after_release（bool）表示真实删除租约后是否注入同步异常。
        """

        super().__init__()
        self.fail_after_release = fail_after_release
        self._loop = asyncio.get_running_loop()
        self.acquire_committed = asyncio.Event()
        self.allow_acquire_return = threading.Event()
        self.release_started = asyncio.Event()
        self.allow_release_return = threading.Event()
        self.release_calls = 0

    def acquire_message_send(
        self,
        *,
        config: LocalRequestGovernanceConfig,
        account_key: str,
        conversation_id: str,
        now_seconds: float,
        lease_id: str,
    ) -> RequestGovernanceLease | RateLimitRejection:
        """先真实写入两个租约，再等待测试允许同步事务返回。"""

        result = super().acquire_message_send(
            config=config,
            account_key=account_key,
            conversation_id=conversation_id,
            now_seconds=now_seconds,
            lease_id=lease_id,
        )
        if isinstance(result, RateLimitRejection):
            raise AssertionError("取消补偿场景必须先成功提交租约")
        self._loop.call_soon_threadsafe(self.acquire_committed.set)
        if not self.allow_acquire_return.wait(timeout=2):
            raise TimeoutError("测试未及时允许 acquire 返回")
        return result

    def release_message_send(self, lease_id: str) -> None:
        """记录幂等补偿已经开始，等待测试注入重复取消后再真实释放。"""

        self.release_calls += 1
        self._loop.call_soon_threadsafe(self.release_started.set)
        if not self.allow_release_return.wait(timeout=2):
            raise TimeoutError("测试未及时允许补偿释放返回")
        super().release_message_send(lease_id)
        if self.fail_after_release:
            raise OSError("injected post-release failure")

    def active_lease_count(self) -> int:
        """返回持锁读取的全局与会话租约记录总数。"""

        with self._lock:
            return len(self._leases)


@pytest.mark.parametrize(
    ("additional_cancellations", "fail_after_release"),
    [(0, False), (2, False), (0, True)],
    ids=["first-cancel", "repeated-cancel", "release-failure"],
)
def test_governor_compensates_committed_acquire_before_propagating_cancellation(
    additional_cancellations: int,
    fail_after_release: bool,
) -> None:
    """真实 runner 已提交 acquire 后才传播取消时，唯一 lease 必须先被补偿释放。

    参数:
        additional_cancellations（int）表示补偿 release 等待期间追加到父任务的取消次数。
        fail_after_release（bool）表示租约删除后是否注入普通清理异常，验证其不替换主取消。
    """

    async def scenario() -> tuple[bool, int, int, tuple[object, ...], bool]:
        """冻结 acquire 与 release 两个线程阶段，验证所有权在重复取消下仍闭合。

        返回:
            tuple[bool, int, int, tuple[object, ...], bool]: 依次返回重复取消后是否仍等待、实际释放
            次数、剩余租约数、最终传播的取消参数，以及 runner 是否完成关闭。
        """

        runner = BoundedBlockingIoRunner(
            max_workers=1,
            max_pending_operations=0,
            thread_name_prefix="governance-cancel-proof",
        )
        backend = _CancellationControlledGovernanceStore(fail_after_release=fail_after_release)
        store = AsyncRequestGovernanceStoreAdapter(backend, runner)
        governor = LocalRequestGovernor(_REQUEST_LIMITS, store=store)
        task = asyncio.create_task(
            governor.acquire_message_send(
                account_key="client_cancel_boundary",
                conversation_id="conversation_cancel_boundary",
            )
        )

        await asyncio.wait_for(backend.acquire_committed.wait(), timeout=1)
        assert backend.active_lease_count() == 2
        task.cancel("first-acquire-cancel")
        await asyncio.sleep(0)
        backend.allow_acquire_return.set()
        await asyncio.wait_for(backend.release_started.wait(), timeout=1)
        assert backend.active_lease_count() == 2
        for _ in range(additional_cancellations):
            task.cancel("repeated-acquire-cancel")
            await asyncio.sleep(0)
        waited_after_repeated_cancel = not task.done()

        backend.allow_release_return.set()
        with pytest.raises(asyncio.CancelledError) as captured:
            await task
        remaining_lease_count = backend.active_lease_count()
        await asyncio.wait_for(runner.aclose(), timeout=1)
        return (
            waited_after_repeated_cancel,
            backend.release_calls,
            remaining_lease_count,
            captured.value.args,
            True,
        )

    waited, release_calls, remaining_leases, cancellation_args, runner_closed = asyncio.run(scenario())
    assert waited is True
    assert release_calls == 1
    assert remaining_leases == 0
    assert cancellation_args == ("first-acquire-cancel",)
    assert runner_closed is True


def test_conversation_and_governance_adapters_share_bounded_worker_boundary() -> None:
    """显式同步内存 backend 经同一 runner 完整执行；原生 PG 不经过该 adapter。"""

    async def scenario() -> tuple[list[int], list[int], list[str]]:
        """经同一 runner 分别执行会话写入和治理 acquire。

        返回:
            tuple[list[int], list[int], list[str]]: 两个完整方法的线程编号与工作线程名。
        """

        runner = BoundedBlockingIoRunner(
            max_workers=2,
            max_pending_operations=2,
            thread_name_prefix="boundary-proof",
        )
        conversation_backend = _ThreadRecordingConversationStore()
        governance_backend = _ThreadRecordingGovernanceStore()
        conversation_store = AsyncConversationStoreAdapter(conversation_backend, runner)
        governance_store = AsyncRequestGovernanceStoreAdapter(governance_backend, runner)
        owner = WorkbenchConversationOwner("principal_boundary")
        conversation = StoredConversation(
            conversation_id="conv_boundary",
            authorization_space_ref=owner,
            context_snapshot_ref="ctx_boundary",
            context_snapshot_hash="ctxh_boundary",
            audit_ref="audit_boundary",
        )
        await conversation_store.add_conversation(
            conversation,
            build_test_creation_audit(conversation),
        )
        reservation = await conversation_store.reserve_message_idempotency(
            authorization_space_ref=owner,
            conversation_id="conv_boundary",
            operation="message_send",
            idempotency_key_ref="idem_boundary",
            request_hash="hash_boundary",
            retention_seconds=60,
            execution_ref="execution_boundary",
        )
        assert reservation.status == "reserved"
        assert await conversation_store.heartbeat_message_idempotency(
            authorization_space_ref=owner,
            conversation_id="conv_boundary",
            operation="message_send",
            idempotency_key_ref="idem_boundary",
            request_hash="hash_boundary",
            execution_ref="execution_boundary",
            in_progress_ttl_seconds=60,
        )
        await conversation_store.upsert_session_fact(
            authorization_space_ref=owner,
            conversation_id="conv_boundary",
            fact=ConversationSessionFact(
                fact_key="fact_boundary",
                fact_kind="boundary_proof",
                fact_payload={"status": "verified"},
                source_text_hash="hash_boundary",
                updated_at=datetime.now(UTC),
            ),
        )
        acquired = await governance_store.acquire_message_send(
            config=_REQUEST_LIMITS,
            account_key="client_boundary",
            conversation_id="conversation_boundary",
            now_seconds=100.0,
            lease_id="lease_boundary",
        )
        assert isinstance(acquired, RequestGovernanceLease)
        await governance_store.release_message_send("lease_boundary")
        await runner.aclose()
        return (
            conversation_backend.thread_ids,
            governance_backend.thread_ids,
            conversation_backend.thread_names + governance_backend.thread_names,
        )

    main_thread_id = threading.get_ident()
    conversation_threads, governance_threads, thread_names = asyncio.run(scenario())
    assert len(set(conversation_threads)) == 1
    assert len(set(governance_threads)) == 1
    assert main_thread_id not in {*conversation_threads, *governance_threads}
    assert all(name.startswith("boundary-proof") for name in thread_names)


class _MaintenanceThreadStorage:
    """记录容量与维护调用线程的治理后端替身。"""

    def __init__(self) -> None:
        """初始化维护线程记录。"""

        self.maintenance_thread_ids: list[int] = []

    @staticmethod
    async def inspect_storage_capacity() -> StorageCapacitySnapshot:
        """返回不触发水位的容量快照。

        返回:
            StorageCapacitySnapshot: 返回固定 ready 容量数据。
        """

        return StorageCapacitySnapshot(0, 0.0, 1, 1, 1.0, StorageCapacityLevel.READY, "STORAGE_WITHIN_LIMITS")

    async def run_storage_maintenance(self, *, current_time: datetime | None = None) -> StorageMaintenanceReport:
        """记录原生异步数据库维护所在事件循环线程并返回空报告。

        参数:
            current_time（datetime | None）表示本轮共用的维护时间边界。

        返回:
            StorageMaintenanceReport: 返回所有清理计数均为零的报告。
        """

        _ = current_time
        self.maintenance_thread_ids.append(threading.get_ident())
        return StorageMaintenanceReport(0, 0, 0, 0, 0, 0)


class _MaintenanceThreadPurger:
    """记录系统受管文件清理所在工作线程的替身。"""

    def __init__(self) -> None:
        """初始化文件清理线程记录。"""

        self.thread_ids: list[int] = []

    def purge_expired(self, *, current_time: datetime) -> SystemArtifactPurgeReport:
        """记录文件清理线程并返回无逾期残留报告。

        参数:
            current_time（datetime）表示与 PostgreSQL 维护共用的时间边界。

        返回:
            SystemArtifactPurgeReport: 返回没有清理记录且无逾期残留的报告。
        """

        _ = current_time
        self.thread_ids.append(threading.get_ident())
        return SystemArtifactPurgeReport(purged_count=0, overdue_remaining=False)


def test_runtime_maintenance_keeps_native_database_async_and_files_on_bounded_runner() -> None:
    """首轮数据库维护直接 await；同步文件清理由显式 adapter 进入受限 runner。"""

    async def scenario() -> tuple[list[int], list[int]]:
        """启动并关闭维护资源。

        返回:
            tuple[list[int], list[int]]: 依次返回数据库维护与文件清理的线程编号。
        """

        runner = BoundedBlockingIoRunner(
            max_workers=1,
            max_pending_operations=1,
            thread_name_prefix="maintenance-proof",
        )
        storage = _MaintenanceThreadStorage()
        purger = _MaintenanceThreadPurger()
        service = StorageMaintenanceService(
            storage,
            artifact_purgers=(BlockingArtifactPurgerAdapter(purger, runner),),
        )
        runtime = PeriodicMaintenanceRuntime(
            service,
            interval_seconds=3_600,
        )
        await runtime.astart()
        await runtime.aclose()
        await runner.aclose()
        return storage.maintenance_thread_ids, purger.thread_ids

    storage_threads, purger_threads = asyncio.run(scenario())
    assert len(storage_threads) == 1
    assert storage_threads[0] == threading.get_ident()
    assert len(purger_threads) == 1 and purger_threads[0] != storage_threads[0]


def test_runtime_maintenance_cancel_wait_does_not_swallow_waiter_cancellation() -> None:
    """关闭等待者的新取消必须传播，不能因子任务同时进入 cancelled 状态而被误吞。"""

    async def scenario() -> None:
        """让子任务吞掉首次主动取消，再取消等待者以复现两类取消重叠。"""

        first_cancel_seen = asyncio.Event()
        never_release = asyncio.Event()

        async def resistant_child() -> None:
            """吞掉资源所有者的首次取消，直到等待者的第二次取消到达。"""

            try:
                await never_release.wait()
            except asyncio.CancelledError:
                first_cancel_seen.set()
                await never_release.wait()

        child = asyncio.create_task(resistant_child())
        await asyncio.sleep(0)
        child.cancel()
        waiter = asyncio.create_task(_await_cancelled_task(child))
        await first_cancel_seen.wait()
        waiter.cancel()
        with pytest.raises(asyncio.CancelledError):
            await waiter
        assert child.cancelled()

    asyncio.run(scenario())
