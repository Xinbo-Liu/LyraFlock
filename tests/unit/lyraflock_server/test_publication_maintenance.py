"""发布维护的暂时失败、唤醒限频与权限丢失保持可恢复且不伪造业务终态。"""

import asyncio
import json
import logging
import subprocess
from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from agent_contracts.knowledge.primitives import new_uuidv7_v1
from agent_contracts.observability.runtime_logs import project_runtime_log_message_v1
from app.application.conversation.knowledge_log_inventory import validate_application_retained_logs_v1
from app.observability.logger import JsonRedactingFormatter
from business_workbench.accounts import AccountError, AccountStore
from business_workbench.management_contracts import KnowledgeManagementError, KnowledgeManagementPort
from business_workbench.operation_contracts import OperationExecution
from business_workbench.uploads import RuleUploadBatch, UploadStore
from knowledge_base.adapters.postgres.processing import PostgresProcessingReaderV1
from knowledge_base.application.publication import PublicationAdvanceResultV1, PublicationAdvancerV1
from knowledge_base.domain.governance.control import (
    OperationCommandTypeV1,
    OperationFollowUpV1,
    OperationNextActionV1,
    OperationProgressPhaseV1,
    OperationProgressV1,
    OperationStateV1,
    OperationStatusV1,
)
from knowledge_base.domain.governance.management_access_context import ManagementAccessContextV1
from knowledge_base.domain.governance.outbox import OutboxTaskTypeV1
from knowledge_base.domain.governance.processing import ProcessingStagesV1, ProcessingStageV1
from knowledge_base.domain.governance.publication import PublicationViewV1
from knowledge_base.ports.control import ImportQueuePort, KnowledgeControlApplicationPort
from knowledge_base.ports.publication import PublicationRepositoryPortV1
from lyraflock_server import publication_maintenance as maintenance
from lyraflock_server.import_queue import ImportQueue
from scripts.knowledge_base.import_timings import (
    import_durations,
    journal_phases,
    publication_durations,
    stages,
    summary,
)


@pytest.mark.parametrize("started_at", [None, "2026-11-18T00:00:10Z"])
def test_stage_duration_requires_recorded_execution_start(started_at: str | None) -> None:
    """终态记录缺实际开始时不生成耗时或首次领取时间，排队时刻不替代执行起点。"""
    operation_ref = new_uuidv7_v1()
    item = ProcessingStageV1(
        stage_ref=new_uuidv7_v1(), operation_ref=operation_ref, kind="import", stage="parse",
        state="canceled" if started_at is None else "succeeded",
        attempt_ref=None if started_at is None else new_uuidv7_v1(),
        attempt_count=0 if started_at is None else 1, target_kind=None,
        queued_at="2026-11-18T00:00:00Z", started_at=started_at, completed_at="2026-11-18T00:00:15Z",
        heartbeat_at=None, next_attempt_at=None, failure_code=None,
    )
    reader = Mock(spec=PostgresProcessingReaderV1)
    reader.stages.return_value = ProcessingStagesV1((item,), (), None, "2026-11-18T00:00:20Z")
    result = asyncio.run(stages(reader, operation_ref, Mock(spec=ManagementAccessContextV1), "import"))
    expected = {} if started_at is None else {"parse": 5.0}
    assert result == (expected, started_at, None)


@pytest.mark.parametrize("observed", [True, False])
def test_import_duration_requires_actual_preview_receipt(observed: bool, tmp_path: Path) -> None:
    """导入成功只结束导入计时，有实际可读回执才计入预览分位数。"""
    start = datetime(2026, 11, 18, tzinfo=UTC)
    micros = int(start.timestamp() * 1_000_000)
    status = Mock(spec=OperationStatusV1, operation_ref="original", accepted_at=start + timedelta(seconds=5),
                  completed_at=start + timedelta(seconds=12))
    status.status_detail.to_json_object.return_value = {}
    preview = SimpleNamespace(kind="import", stage="preview_readability", state="succeeded" if observed else "running",
                              started_at=status.completed_at,
                              completed_at=start + timedelta(seconds=42) if observed else None)
    reader = Mock(spec=PostgresProcessingReaderV1)
    reader.stages.return_value = SimpleNamespace(items=[preview], next_after_ref=None)
    uploads = Mock()
    transaction = AsyncMock()
    transaction.fetch_one.return_value = {"created_at": micros}
    uploads.transaction.return_value = AsyncMock()
    uploads.transaction.return_value.__aenter__.return_value = transaction
    durations = asyncio.run(import_durations(status, Mock(), "owner", micros, Mock(), reader, uploads, {}, tmp_path))
    assert durations["导入/上传到导入完成"] == 12
    if observed:
        assert durations["导入/上传到可预览"] == 42
        assert durations["导入/导入完成到首次可读观测"] == 30
    else:
        assert "导入/上传到可预览" not in durations
        assert "导入/导入完成到首次可读观测" not in durations


def test_published_duration_includes_confirmation_wait_and_keeps_nested_build_separate() -> None:
    """发布总时长覆盖策略等待，构建内部阶段只在其自身层级汇总。"""
    def at(seconds: int) -> str:
        return f"2026-11-18T00:00:{seconds:02d}Z"

    run = Mock(spec=PublicationViewV1, phase="published", accepted_at=at(0), completed_at=at(45),
               steps=[SimpleNamespace(kind=kind, accepted_at=at(start), completed_at=at(end), operation_ref="child")
                      for kind, start, end in [("usage", 1, 3), ("build", 5, 25), ("activate", 40, 43)]])
    reader = Mock(spec=PostgresProcessingReaderV1)
    reader.stages.return_value = SimpleNamespace(items=[SimpleNamespace(
        kind="build", stage="computation", started_at=at(6), completed_at=at(14))], next_after_ref=None)
    authority = Mock(spec=ManagementAccessContextV1)
    host_phases = {"child": {"control_queue": 4.5}}
    assert asyncio.run(publication_durations(run, reader, authority, host_phases)) == {
        "发布/确认到活动版本核验": 45, "发布/usage": 2, "发布/build": 20, "发布/activate": 3,
        "发布/build/computation": 8, "发布/build/宿主/control_queue": 4.5, "发布/步骤间等待及最终核验": 20,
    }
    run.phase = "awaiting_confirmation"
    assert asyncio.run(publication_durations(run, reader, authority, host_phases)) == {}
    assert summary([1, 2, 3, 8]) == {"n": 4, "p50_s": 2.5, "p95_s": 8, "total_s": 14}


def test_host_queue_counts_completed_invocations_without_exposing_log_payload(monkeypatch: pytest.MonkeyPatch) -> None:
    ref = "018f0a12-3456-7abc-8123-456789abcdef"
    record = {"diagnostic": "runtime_phase", "phase": "control_queue", "operation_ref": ref, "state": "completed"}
    lines = [dict(record, duration_ms=250), dict(record, duration_ms=750), dict(record, state="started"),
             dict(record, duration_ms=9000, unexpected="untrusted"), dict(record, duration_ms=9000, state="unknown")]
    run = Mock(return_value=subprocess.CompletedProcess([], 0, "\n".join(json.dumps(line) for line in lines), ""))
    monkeypatch.setattr(subprocess, "run", run)
    units = ("kb-task-import@*.service", "kb-task-build@*.service")
    observed, status = journal_phases("test-instance", units, datetime(2026, 11, 19, tzinfo=UTC), ("control_queue",))
    assert (observed, status) == ({ref: {"control_queue": 1}}, "可读")
    assert all(f"--unit={unit}" in run.call_args.args[0] for unit in units)


@pytest.mark.parametrize("priority", [False, True])
def test_maintenance_backs_off_transient_failure_and_recovers_without_recreation(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, priority: bool,
) -> None:
    """失联记录可归档的安全诊断；退避结束后恢复，同一轮不额外重试。"""
    caplog.set_level(logging.ERROR, logger="app.observability.diagnostic")
    clock = [100.0]
    monkeypatch.setattr(maintenance, "time", SimpleNamespace(monotonic=lambda: clock[0]))
    advancer = Mock(spec=PublicationAdvancerV1)
    with pytest.raises(OSError) as failure:
        raise OSError("simulated unavailable")
    advancer.run_due = AsyncMock(side_effect=[
        PublicationAdvanceResultV1(priority, claim_error=failure.value),
        PublicationAdvanceResultV1(True, (OSError("one space unavailable"),)),
        PublicationAdvanceResultV1(False),
    ])
    imports = Mock(spec=ImportQueue)
    calls = Mock()
    calls.attach_mock(advancer.run_due, "publish")
    imports.reconcile.return_value = False
    calls.attach_mock(imports.reconcile, "reconcile")
    calls.attach_mock(imports.wake_next, "next_import")
    worker = maintenance._FileMaintenance(advancer, imports)

    async def exercise() -> None:
        """推进受控时钟，观察真正的调用次数和恢复。"""
        await worker.run_once()
        await worker.run_once()
        assert advancer.run_due.await_count == 1
        clock[0] += 2
        await worker.run_once()
        await worker.run_once()
        assert advancer.run_due.await_count == 3
        during_backoff = ["reconcile"] if priority else ["reconcile", "next_import"]
        assert [call[0] for call in calls.mock_calls] == [
            "publish", *during_backoff, *during_backoff, "publish", "reconcile", "publish", "reconcile", "next_import",
        ]

    asyncio.run(exercise())
    record, space_failure = caplog.records
    assert "one space unavailable" not in JsonRedactingFormatter().format(space_failure)
    line = JsonRedactingFormatter().format(record)
    assert "simulated unavailable" not in line
    assert json.loads(line)["operation_id"] == "file-publication-maintenance.periodic"
    projection = project_runtime_log_message_v1(line)
    assert projection["event"] == "internal.failure" and projection["locations"]
    inventory = validate_application_retained_logs_v1(service_code="backend", stdout=line + "\n", stderr="")
    assert inventory.record_count == 1


def test_rule_offer_and_receipt_failures_preserve_other_spaces_and_frozen_work() -> None:
    """控制面忙碌、单空间断线及本地回执失败各自恢复，已冻结的发布仍立即得到推进。"""
    batches = tuple(RuleUploadBatch(new_uuidv7_v1(), new_uuidv7_v1(), new_uuidv7_v1(), (new_uuidv7_v1(),))
                    for _ in range(3))
    uploads, publications = Mock(spec=UploadStore), Mock(spec=PublicationRepositoryPortV1)
    uploads.pending_rule_uploads.return_value = batches
    publications.offer_uploads.side_effect = [OSError("offer unavailable"), batches[1].operations, ()]
    uploads.finish_rule_offer.side_effect = [OSError("receipt unavailable"), None]
    worker = ImportQueue(uploads, Mock(spec=AccountStore), Mock(spec=KnowledgeControlApplicationPort),
                         Mock(spec=ImportQueuePort), Mock(spec=KnowledgeManagementPort),
                         publications=publications, caller_uid=1001)
    assert asyncio.run(worker.reconcile())
    assert publications.offer_uploads.await_count == 3
    assert [call.args[0] for call in uploads.finish_rule_offer.await_args_list] == list(batches[1:])


def test_file_progress_subscription_releases_its_connection_after_waking_existing_scheduler() -> None:
    """事务提交提示只触发原事件，关闭时不遗留等待中的订阅。"""
    async def exercise() -> None:
        wake, closed = asyncio.Event(), asyncio.Event()

        async def notifications() -> AsyncIterator[None]:
            try:
                yield None
                await asyncio.Event().wait()
            finally:
                closed.set()

        queue = Mock(spec=ImportQueuePort)
        queue.file_work_notifications.side_effect = notifications
        listener = maintenance.FileWorkNotifications(queue, wake)
        await listener.astart()
        await asyncio.wait_for(wake.wait(), 1)
        await listener.aclose()
        assert closed.is_set() and queue.file_work_notifications.call_count == 1

    asyncio.run(exercise())


def test_unknown_child_wakes_original_operation_and_is_coalesced(monkeypatch: pytest.MonkeyPatch) -> None:
    """未知执行结果仍须唤醒对账；重复扫描不每两秒启动宿主进程。"""
    clock = [100.0]
    monkeypatch.setattr(maintenance, "time", SimpleNamespace(monotonic=lambda: clock[0]))
    management = Mock(spec=KnowledgeManagementPort)
    management.resume = AsyncMock()
    control = Mock(spec=KnowledgeControlApplicationPort)
    wake = maintenance._PublicationWake(management, control, Mock(spec=ImportQueuePort))
    unknown = OperationProgressV1(OperationProgressPhaseV1.RESULT_UNKNOWN, False, OperationNextActionV1.RECONCILE,
                                  None, None, None, (OutboxTaskTypeV1.QDRANT_CONTROL,))
    status = Mock(spec=OperationStatusV1, operation_ref=new_uuidv7_v1(), state=OperationStateV1.RESULT_UNKNOWN,
                  command_type=OperationCommandTypeV1.KNOWLEDGE_VERSION_BUILD,
                  status_detail=SimpleNamespace(progress=unknown))
    control.read_follow_up.return_value = OperationFollowUpV1(status.operation_ref, unknown.task_types, False)

    async def exercise() -> None:
        """同一未收敛操作在限频窗口内只提交一次唤醒。"""
        await wake.wake(status)
        await wake.wake(status)
        management.resume.assert_awaited_once_with(status, follow_up=control.read_follow_up.return_value)
        clock[0] += 30
        await wake.wake(status)
        assert management.resume.await_count == 2
        status.state = OperationStateV1.SUCCEEDED
        clock[0] += 30
        await wake.wake(status)
        assert management.resume.await_count == 2

    asyncio.run(exercise())


@pytest.mark.anyio
async def test_claimed_build_waits_and_changed_publication_actions_wake_immediately() -> None:
    """原构建运行期间不重启；从建立集合转向构建、再转向收尾时各自立即唤醒。"""
    management = Mock(spec=KnowledgeManagementPort)
    control = Mock(spec=KnowledgeControlApplicationPort)
    imports = Mock(spec=ImportQueuePort)
    imports.next_workbench_imports.return_value = (new_uuidv7_v1(),)
    wake = maintenance._PublicationWake(management, control, imports)
    status = Mock(spec=OperationStatusV1, operation_ref=new_uuidv7_v1(), state=OperationStateV1.RUNNING,
                  command_type=OperationCommandTypeV1.KNOWLEDGE_VERSION_BUILD)

    def progress(phase: OperationProgressPhaseV1, reason: str, *tasks: OutboxTaskTypeV1) -> OperationProgressV1:
        return OperationProgressV1(phase, True, OperationNextActionV1.WAIT, None, reason, None, tasks)

    status.status_detail.progress = progress(OperationProgressPhaseV1.QUEUED, "build_setup",
                                             OutboxTaskTypeV1.QDRANT_CONTROL)
    control.read_follow_up.return_value = OperationFollowUpV1(
        status.operation_ref, (OutboxTaskTypeV1.QDRANT_CONTROL,), False)
    management.resume.side_effect = KnowledgeManagementError("knowledge_operation_has_no_background_action", 409)
    assert not await wake.wake(status)
    management.resume.side_effect = None
    assert not await wake.wake(status)  # 索引前置已经提交，导入可使用自己的地址。
    management.execution.return_value = [OperationExecution(scope="maintenance", state="active")]
    assert not await wake.wake(status)
    assert management.resume.await_count == 2
    # 状态摘要仍相同时，实际可领取动作从准备转为构建，不能沿用上次宿主唤醒的限频。
    control.read_follow_up.return_value = OperationFollowUpV1(status.operation_ref, (), True)
    await wake.wake(status)
    assert management.resume.await_count == 3
    status.status_detail.progress = progress(OperationProgressPhaseV1.RUNNING, "build_worker_claimed")
    management.execution.return_value = [OperationExecution(scope="operation", state="active")]
    assert not await wake.wake(status)
    management.execution.assert_not_awaited()
    status.status_detail.progress = progress(OperationProgressPhaseV1.CLEANING, "build_cleanup",
                                             OutboxTaskTypeV1.DELETION)
    control.read_follow_up.return_value = OperationFollowUpV1(status.operation_ref, (OutboxTaskTypeV1.DELETION,), False)
    assert await wake.wake(status)
    assert await wake.wake(status)
    for state in ("stopped", "unknown"):
        management.execution.return_value = [OperationExecution(scope="operation", state=state)]
        assert not await wake.wake(status)
    imports.next_workbench_imports.return_value = ()
    management.execution.reset_mock()
    assert not await wake.wake(status)
    management.execution.assert_not_awaited()
    assert management.resume.await_count == 4
    status.status_detail.progress = progress(OperationProgressPhaseV1.FINALIZING, "build_sealing",
                                             OutboxTaskTypeV1.QDRANT_SNAPSHOT)
    control.read_follow_up.return_value = OperationFollowUpV1(
        status.operation_ref, (OutboxTaskTypeV1.QDRANT_SNAPSHOT,), True)
    await wake.wake(status)
    await wake.wake(status)
    assert management.resume.await_count == 5


@pytest.mark.parametrize("reason", ["operation_actor_unavailable", "operation_origin_unavailable"])
def test_missing_original_authority_blocks_without_adopting_another_account(reason: str) -> None:
    """原账户或受理来源不可用时不借当前登录管理员继续。"""
    accounts = Mock(spec=AccountStore)
    accounts.read_operation_actor = AsyncMock(side_effect=AccountError(reason))
    authority = maintenance._PublicationAuthority(accounts)
    result = asyncio.run(authority.resolve(operation_ref="original-publication", request_digest="sha256:" + "a" * 64))
    assert result is None
    accounts.read_operation_actor.assert_awaited_once_with(
        operation_ref="original-publication", request_digest=bytes.fromhex("a" * 64),
    )
