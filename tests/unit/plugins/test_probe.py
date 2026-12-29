"""元数据探测的独立所有权、截止和持久回执；资源门闩验证清理后才交付成功。"""

import asyncio
import json
from dataclasses import asdict, replace
from datetime import UTC, datetime
from pathlib import Path

import pytest

from agent_contracts.plugins.management import PluginProbeOperation
from agent_contracts.plugins.models import PluginConfiguration, PluginProbeSummary
from app.application.plugins.configuration import (
    PluginConfigurationService,
)
from app.application.plugins.configuration_policy import (
    PluginConfigurationConflict,
)
from app.application.plugins.manager import PluginManager, PluginUnavailable
from app.infrastructure.plugins.configuration import PluginConfigurationError, PluginOperationStore, atomic_private_json
from app.schemas.plugin_configuration import PluginActivationConfiguration, PluginProbeReceipt
from tests.plugin_test_support import MemoryPluginPolicies, Provider, Runtime, configuration

pytestmark = pytest.mark.usefixtures("prevalidated_windows_private_acl")


class ProbeResource:
    """只提供元数据和关闭能力，无法派发业务调用或发布工具。"""

    summary = PluginProbeSummary("2025-06-18", 1, ("read_records",), False)

    def __init__(self) -> None:
        self.closing, self.release = asyncio.Event(), asyncio.Event()
        self.release.set()
        self.closed = False
        self.failures = 0

    async def aclose(self) -> None:
        self.closing.set()
        await self.release.wait()
        if self.failures:
            self.failures -= 1
            raise OSError("fixture close failed")
        self.closed = True


class ProbeProvider(Provider):
    """探测资源与活动运行资源分开登记，允许观察迟到工厂返回。"""

    def __init__(self) -> None:
        super().__init__()
        self.probe_resource = ProbeResource()
        self.entered, self.release = asyncio.Event(), asyncio.Event()
        self.release.set()
        self.probe_count = 0

    async def probe(self, config: PluginConfiguration, deadline: float) -> ProbeResource:
        assert deadline > asyncio.get_running_loop().time()
        self.probe_count += 1
        self.entered.set()
        while not self.release.is_set():
            try:
                await self.release.wait()
            except asyncio.CancelledError:
                continue
        return self.probe_resource


def test_probe_waiter_cancellation_preserves_cleanup_and_exact_idempotency(tmp_path: Path) -> None:
    """后台资源不随 HTTP 等待取消；关闭完成前没有成功证明，重复 ID 不再连接。"""
    async def scenario() -> None:
        provider = ProbeProvider()
        operations = PluginOperationStore(tmp_path / "operations")
        manager = PluginManager((provider,), operation_sink=operations.save)
        current = configuration()
        await manager.start((current,))
        original = manager.snapshot()
        provider.probe_resource.release.clear()
        receipt = manager.submit_probe(current, operation_id="probe_one", policy_revision=1,
                                       requested_by="admin_1", timeout_seconds=1)
        observer = asyncio.create_task(manager.wait(receipt.operation_id))
        await provider.probe_resource.closing.wait()
        assert manager.operation(receipt.operation_id).state == "running"
        assert manager.snapshot() == original and not provider.resources[0].called.is_set()
        observer.cancel()
        with pytest.raises(asyncio.CancelledError):
            await observer
        closed_before_release = provider.probe_resource.closed
        assert not closed_before_release
        for candidate, policy_revision, requested_by in (
            (current, 1, "admin_2"),
            (current, 2, "admin_1"),
            (configuration(configuration_json='{"other":true}'), 1, "admin_1"),
        ):
            with pytest.raises(PluginUnavailable, match="plugin_operation_conflict"):
                manager.submit_probe(candidate, operation_id="probe_one", policy_revision=policy_revision,
                                     requested_by=requested_by, timeout_seconds=1)
        with pytest.raises(PluginUnavailable, match="plugin_probe_busy"):
            manager.submit_probe(current, operation_id="probe_two", policy_revision=1,
                                 requested_by="admin_1", timeout_seconds=1)
        provider.probe_resource.release.set()
        completed = await manager.wait(receipt.operation_id)
        assert isinstance(completed, PluginProbeOperation)
        assert completed.state == "completed" and provider.probe_resource.closed
        assert manager.submit_probe(current, operation_id="probe_one", policy_revision=1,
            requested_by="admin_1", timeout_seconds=1) == completed
        assert operations.load("probe_one") == completed and provider.probe_count == 1
        public = PluginProbeReceipt.model_validate(completed, from_attributes=True).model_dump(mode="json")
        assert public["summary"] == {**asdict(provider.probe_resource.summary), "tool_names": ["read_records"]}
        assert public["scope"] == "protocol_metadata" and public["completed_at"] is not None
        assert manager.snapshot() == original and not provider.resources[0].closed
        await manager.aclose()
    asyncio.run(scenario())


@pytest.mark.parametrize("failure", ("late_open", "close_failed", "close_pending"))
def test_probe_failed_cleanup_retains_owner_and_shutdown_reclaims(failure: str) -> None:
    """开连接迟到、关闭失败和关闭超时均阻止替代探测，显式关闭继续回收同一资源。"""
    async def scenario() -> None:
        provider = ProbeProvider()
        manager = PluginManager((provider,), cleanup_seconds=0.01)
        current = configuration()
        await manager.start((current,))
        if failure == "late_open":
            provider.release.clear()
        elif failure == "close_pending":
            provider.probe_resource.release.clear()
        else:
            provider.probe_resource.failures = 1
        operation = manager.submit_probe(current, operation_id="probe_failed", policy_revision=1,
                                        requested_by="admin_1", timeout_seconds=0.01)
        failed = await asyncio.wait_for(manager.wait(operation.operation_id), timeout=1)
        assert failed.state == "failed" and failed.error_code == "plugin_probe_cleanup_pending"
        assert manager.status()[0]["cleanup_pending"] is True
        with pytest.raises(PluginUnavailable, match="plugin_probe_cleanup_pending"):
            manager.submit_probe(current, operation_id="probe_retry", policy_revision=1,
                                 requested_by="admin_1", timeout_seconds=1)
        if failure == "close_pending":
            with pytest.raises(PluginUnavailable, match="plugin_shutdown_incomplete"):
                await manager.aclose()
            assert provider.resources[0].closed and manager.has_deferred_cleanup
        provider.release.set()
        provider.probe_resource.release.set()
        await manager.aclose()
        assert provider.probe_resource.closed and provider.resources[0].closed
        assert not manager.has_deferred_cleanup
    asyncio.run(scenario())


def test_probe_deadline_includes_management_queue_and_does_not_start_late() -> None:
    """同实例的管理锁等待消耗原截止，不在拿到锁后重新领取握手预算。"""
    async def scenario() -> None:
        class BudgetProvider(ProbeProvider):
            def startup_timeout_seconds(self, config: PluginConfiguration) -> float:
                return 0.01

            async def open_until(self, config: PluginConfiguration, deadline: float) -> Runtime:
                return await self.open(config)

        provider = BudgetProvider()
        manager = PluginManager((provider,))
        current = configuration(enabled=False)
        await manager.start((current,))
        lock = manager._entries[current.plugin_id].management_lock
        async with lock:
            operation = manager.submit_probe(current, operation_id="probe_queue", policy_revision=1,
                                            requested_by="admin_1", timeout_seconds=1)
            failed = await manager.wait(operation.operation_id)
        assert failed.state == "failed" and failed.error_code == "plugin_probe_deadline_exhausted"
        assert provider.probe_count == 0
        await manager.aclose()
    asyncio.run(scenario())


def test_probe_terminal_write_failure_preserves_clean_owner_and_failed_receipt() -> None:
    """资源已清理但成功回执落盘失败时，不留下可误判为仍运行的内存状态。"""
    async def scenario() -> None:
        provider = ProbeProvider()

        def persist(operation: object) -> None:
            if isinstance(operation, PluginProbeOperation) and operation.state == "completed":
                raise OSError("fixture receipt write failed")

        manager = PluginManager((provider,), operation_sink=persist)
        current = configuration(enabled=False)
        await manager.start((current,))
        operation = manager.submit_probe(current, operation_id="probe_receipt", policy_revision=1,
                                        requested_by="admin_1", timeout_seconds=1)
        failed = await manager.wait(operation.operation_id)
        assert failed.state == "failed" and provider.probe_resource.closed
        assert not manager.status()[0]["cleanup_pending"]
        await manager.aclose()
    asyncio.run(scenario())


def test_probe_receipt_recovery_is_strict_and_never_replays(tmp_path: Path) -> None:
    """旧进程的未完成探测只转中断；新格式缺字段、类型混淆和坏摘要全部拒绝。"""
    operations = PluginOperationStore(tmp_path / "operations")
    operation = PluginProbeOperation("probe_restart", "sample", configuration().revision, 1,
                                     "admin_1", datetime.now(UTC).isoformat())
    operations.save(operation)
    operations.recover_interrupted()
    recovered = operations.load(operation.operation_id)
    assert isinstance(recovered, PluginProbeOperation)
    assert recovered.state == "interrupted" and recovered.summary is None and recovered.completed_at is not None
    complete = replace(operation, state="completed", phase="complete", completed_at=operation.created_at,
                       summary=ProbeResource.summary)
    operations.save(complete)
    assert operations.load(operation.operation_id) == complete
    path = operations.path / "probe_restart.json"
    document = json.loads(path.read_text())
    mutations = (
        {key: value for key, value in document.items() if key != "policy_revision"},
        {**document, "policy_revision": True},
        {**document, "completed_at": None},
        {**document, "summary": {**document["summary"], "truncated": True}},
        {**document, "summary": {**document["summary"], "tool_names": ["read\nrecords"]}},
    )
    for corrupted in mutations:
        atomic_private_json(path, corrupted)
        with pytest.raises(PluginConfigurationError, match="plugin_operation_document_invalid"):
            operations.load(operation.operation_id)


def test_draft_validation_checks_revision_without_writing_or_connecting() -> None:
    """纯校验使用真实当前修订及配置编译回调，不将有效草稿写为新修订。"""
    async def scenario() -> None:
        initial = PluginActivationConfiguration(enabled=False)
        memory = MemoryPluginPolicies({"sample": initial})
        validations: list[str] = []
        service = PluginConfigurationService(memory, validate=lambda plugin, _policy: validations.append(plugin))
        changed = PluginActivationConfiguration(enabled=True)
        result = await service.validate_draft("sample", changed, expected_revision=1)
        assert result.valid and result.configuration_revision == 1 and len(result.configuration_digest) == 64
        assert validations == ["sample"] and (await service.current("sample")).configuration == initial
        with pytest.raises(PluginConfigurationConflict):
            await service.validate_draft("sample", changed, expected_revision=2)
        assert validations == ["sample"]
    asyncio.run(scenario())
