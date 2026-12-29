"""验证 outbox 严格身份、固定调度分流与 PostgreSQL 受控函数返回的指定字段。"""

from __future__ import annotations

import asyncio
import io
import json
import sys
from datetime import UTC, datetime
from hashlib import sha256

import pytest

import knowledge_base.adapters.postgres.outbox as postgres_outbox
from agent_contracts.deployment.runtime_layout import KNOWLEDGE_MAINTENANCE_UID_V1
from agent_contracts.knowledge.primitives import canonical_json_bytes_v1
from agent_contracts.observability import failure_location
from agent_contracts.observability.failure_location import is_failure_location_record_v1
from agent_contracts.observability.phases import (
    is_runtime_phase_record_v1,
    observe_runtime_phase_v1,
    write_runtime_phase_v1,
)
from knowledge_base.adapters.postgres.contract import PostgresCredentialProfileV1
from knowledge_base.application.control.internal_tasks import KnowledgeInternalControlService
from knowledge_base.application.control.kbctl_runtime import parse_kbctl_invocation_v1
from knowledge_base.application.control.outbox_scheduler import (
    InternalControlScheduler,
)
from knowledge_base.domain.governance.cas_reclaim import CasProducerIdentityV1
from knowledge_base.domain.governance.control import (
    InternalControlCommandV1,
    InternalDueTaskSetV1,
    InternalScheduledInvocationV1,
)
from knowledge_base.domain.governance.outbox import (
    DueScanTypeV1,
    KnowledgeOutboxContractError,
    OneShotWorkerFailureV1,
    OneShotWorkerPhaseV1,
    OutboxClaimActionV1,
    OutboxTaskCompletionV1,
    OutboxTaskStateV1,
    OutboxTaskTypeV1,
    OutboxTaskV1,
)
from knowledge_base.ports.outbox import OneShotTaskPreflightV1, TaskDiagnosticPreflightV1
from tests.unit.knowledge_base.governance._outbox_control_test_support import (
    _CLAIMED_AT_TEXT,
    _COMPLETED_AT,
    _CREATED_AT,
    _HOST_BOOT_ID,
    _OPERATION_REF,
    _OUTBOX_REF,
    _PRECLAIM_BOOTTIME_NS,
    _SPACE_REF,
    _access_server_result,
    _Connection,
    _install_postgres_open,
    _Repository,
    _Runtime,
    _succeeded_completion,
    _task,
)

_SECOND_OUTBOX_REF = "018f0a12-3457-7abc-8123-456789abcdef"


def test_outbox_task_binds_uuidv7_and_payload_digest_to_canonical_payload() -> None:
    """任务引用必须为 UUIDv7，访问发布 payload 摘要必须绑定规范字节。"""

    task = _task()
    first_document = task.payload_object()
    first_document["source"] = "mutated"

    assert task.payload_object() == {
        "access_revision": 7,
        "change_type": "material_access_changed",
        "reconciliation": {"claimed_at": _CLAIMED_AT_TEXT},
    }
    assert task.database_claimed_at == datetime(2026, 8, 29, 8, 0, 30, tzinfo=UTC)
    with pytest.raises(KnowledgeOutboxContractError, match="payload_digest"):
        _task(payload_digest=b"x" * 32)
    with pytest.raises(KnowledgeOutboxContractError, match="UUIDv7"):
        _task(outbox_ref="550e8400-e29b-41d4-a716-446655440000")


def test_access_change_success_accepts_only_exact_server_verified_result() -> None:
    """成功行排除精确服务器结果后仍必须匹配原业务规范字节。"""

    succeeded = _task(state=OutboxTaskStateV1.SUCCEEDED, completed_at=_COMPLETED_AT)
    assert succeeded.payload_digest is not None
    assert succeeded.payload_object()["server_verified_result"] == _access_server_result(succeeded.payload_digest)

    with pytest.raises(KnowledgeOutboxContractError, match="任务结束状态"):
        _task(
            state=OutboxTaskStateV1.SUCCEEDED,
            completed_at=_COMPLETED_AT,
            include_server_result=False,
        )
    with pytest.raises(KnowledgeOutboxContractError, match="任务结束状态"):
        _task(include_server_result=True)

    business_bytes = canonical_json_bytes_v1({"access_revision": 7, "change_type": "material_access_changed"})
    mismatched_result = _access_server_result(sha256(business_bytes).digest())
    mismatched_result["record_digest"] = "sha256:" + "ef" * 32
    with pytest.raises(KnowledgeOutboxContractError, match="规范业务字节"):
        _task(
            state=OutboxTaskStateV1.SUCCEEDED,
            completed_at=_COMPLETED_AT,
            server_result_override=mismatched_result,
        )


def test_outbox_application_actions_are_the_exact_frozen_closed_set() -> None:
    """领取函数不接受通用动作，也不能遗漏无状态对账检查。"""

    assert tuple(action.value for action in OutboxClaimActionV1) == (
        "claim_next",
        "inspect_next",
        "claim_inspected",
        "inspect_reconcile_due",
        "reconcile_next",
        "scan_due",
    )
    assert DueScanTypeV1.BACKUP_VERIFY.value == OutboxTaskTypeV1.RESTIC_RESTORE.value


def test_twelve_task_runtimes_and_cleanup_deadlines_match_frozen_profiles() -> None:
    """每类任务使用自身最长运行时间，不能退化为单一 900 秒门槛。"""

    expected = {
        OutboxTaskTypeV1.ACCESS_CHANGE_PUBLISH: 900,
        OutboxTaskTypeV1.BACKUP: 14_400,
        OutboxTaskTypeV1.BACKUP_RETENTION: 7_200,
        OutboxTaskTypeV1.DELETION: 7_200,
        OutboxTaskTypeV1.POSTGRES_BACKUP: 7_200,
        OutboxTaskTypeV1.POSTGRES_RESTORE_VERIFY: 3_600,
        OutboxTaskTypeV1.QDRANT_CONTROL: 900,
        OutboxTaskTypeV1.QDRANT_RESTORE_VERIFY: 3_600,
        OutboxTaskTypeV1.QDRANT_SNAPSHOT: 7_200,
        OutboxTaskTypeV1.RECOVERY_VERIFY: 3_600,
        OutboxTaskTypeV1.RELEASE_EVALUATION: 21_600,
        OutboxTaskTypeV1.RESTIC_RESTORE: 14_400,
    }
    assert set(expected) == set(OutboxTaskTypeV1)
    for task_type, runtime_seconds in expected.items():
        deadline = _PRECLAIM_BOOTTIME_NS + (runtime_seconds + 300) * 1_000_000_000
        preflight = OneShotTaskPreflightV1(
            task_type=task_type,
            reconcile_only=False,
            sequence=1,
            profile_runtime_seconds=runtime_seconds,
            host_boot_id=_HOST_BOOT_ID,
            preclaim_boottime_ns=_PRECLAIM_BOOTTIME_NS,
            profile_deadline_boottime_ns=deadline,
        )
        assert preflight.runtime_anchors_bound

        unbound_reconcile = OneShotTaskPreflightV1(
            task_type=task_type,
            reconcile_only=True,
            sequence=2,
            profile_runtime_seconds=runtime_seconds,
            host_boot_id=None,
            preclaim_boottime_ns=None,
            profile_deadline_boottime_ns=None,
        )
        assert not unbound_reconcile.runtime_anchors_bound

        with pytest.raises(ValueError, match="deadline"):
            OneShotTaskPreflightV1(
                task_type=task_type,
                reconcile_only=False,
                sequence=3,
                profile_runtime_seconds=runtime_seconds,
                host_boot_id=_HOST_BOOT_ID,
                preclaim_boottime_ns=_PRECLAIM_BOOTTIME_NS,
                profile_deadline_boottime_ns=deadline + 1,
            )


def test_access_due_scans_only_after_profile_and_reconciles_before_publication() -> None:
    """CLI 经过真实应用与调度器，以 root 先对账旧结果，再扫描到期权利并发布。"""
    repository = _Repository()
    runtime = _Runtime()
    task_type = OutboxTaskTypeV1.ACCESS_CHANGE_PUBLISH
    prior = _task(reconcile_only=True)
    current = _task(outbox_ref=_SECOND_OUTBOX_REF)
    repository.inspect_results[task_type] = [prior, None]
    repository.reconcile_claims[task_type] = [prior]
    repository.claims[(OutboxClaimActionV1.CLAIM_NEXT, task_type)] = [current, None]
    invocation = parse_kbctl_invocation_v1(("internal", "access-change-publish-due"))
    assert isinstance(invocation, InternalScheduledInvocationV1)
    result = asyncio.run(
        KnowledgeInternalControlService(InternalControlScheduler(repository, runtime)).run(
            invocation,
            caller_uid=0,
        )
    )
    assert runtime.reconcile_calls == [prior]
    assert runtime.execute_calls == [current]
    assert [task for task, _ in repository.completions] == [prior, current]
    assert repository.scan_calls == [(DueScanTypeV1.SOURCE_RIGHTS_EXPIRY, 0), (DueScanTypeV1.DELETION, 0)]
    assert all(kind is task_type for kind, _ in runtime.profile_calls)
    assert result.processed_count == 2


def test_access_due_without_backup_scans_expiry_without_external_runtime() -> None:
    """全新环境能履行到期义务，不需要尚未启用的 SFTP 或 Restic 配置。"""
    repository, runtime = _Repository(), _Runtime()
    repository.publication_required = False
    repository.scan_results[DueScanTypeV1.SOURCE_RIGHTS_EXPIRY] = [
        _task(task_type=OutboxTaskTypeV1.DELETION), None,
    ]
    result = asyncio.run(InternalControlScheduler(repository, runtime).run_fixed_due_command(
        InternalScheduledInvocationV1(InternalControlCommandV1.ACCESS_CHANGE_PUBLISH_DUE), caller_uid=0,
    ))
    assert repository.scan_calls == [
        (DueScanTypeV1.SOURCE_RIGHTS_EXPIRY, 0), (DueScanTypeV1.SOURCE_RIGHTS_EXPIRY, 0),
        (DueScanTypeV1.DELETION, 0),
    ]
    assert runtime.profile_calls == [] and repository.claim_calls == []
    assert result.processed_count == 0


def test_access_due_profile_failure_does_not_create_new_expiry_operations() -> None:
    """SFTP 发布能力缺失时，在到期扫描产生新操作前失败，不冒充已有发布执行能力。"""
    repository = _Repository()

    class Unavailable(_Runtime):
        async def require_profile(self, *_args: object, **_kwargs: object) -> OneShotTaskPreflightV1:
            raise RuntimeError("sftp binding unavailable")

    with pytest.raises(RuntimeError, match="sftp binding unavailable"):
        asyncio.run(
            InternalControlScheduler(repository, Unavailable()).run_fixed_due_command(
                InternalScheduledInvocationV1(InternalControlCommandV1.ACCESS_CHANGE_PUBLISH_DUE),
                caller_uid=0,
            )
        )
    assert repository.scan_calls == []


def test_access_due_still_unknown_stops_before_scans_or_another_broker_profile() -> None:
    """原只读诊断失败后保存 unknown 即结束，不重连已关闭的 broker 或派发新任务。"""
    repository = _Repository()
    runtime = _Runtime(reconcile_error=RuntimeError("task_diagnostic_observation_failed"))
    task_type = OutboxTaskTypeV1.ACCESS_CHANGE_PUBLISH
    prior = _task(reconcile_only=True)
    repository.inspect_results[task_type] = [prior]
    repository.reconcile_claims[task_type] = [prior]
    result = asyncio.run(InternalControlScheduler(repository, runtime).run_fixed_due_command(
        InternalScheduledInvocationV1(InternalControlCommandV1.ACCESS_CHANGE_PUBLISH_DUE),
        caller_uid=0,
    ))
    assert result.processed_count == 1
    assert repository.completions[0][1].terminal_state is OutboxTaskStateV1.RESULT_UNKNOWN
    assert runtime.profile_calls == [(task_type, True), (task_type, True)]
    assert repository.scan_calls == [] and runtime.execute_calls == []


def test_reconcile_claim_never_calls_external_execute() -> None:
    """reconcile-only 领取只能走只读观察端口，不能重放外部副作用。"""

    repository = _Repository()
    candidate = _task(task_type=OutboxTaskTypeV1.QDRANT_CONTROL, state=OutboxTaskStateV1.RESULT_UNKNOWN)
    task = _task(task_type=OutboxTaskTypeV1.QDRANT_CONTROL, reconcile_only=True)
    repository.inspect_results[OutboxTaskTypeV1.QDRANT_CONTROL] = [candidate, None]
    repository.reconcile_claims[OutboxTaskTypeV1.QDRANT_CONTROL] = [task]
    runtime = _Runtime()

    result = asyncio.run(
        InternalControlScheduler(repository, runtime).run_fixed_due_command(
            InternalScheduledInvocationV1(
                InternalControlCommandV1.RUN_DUE, task_set=InternalDueTaskSetV1.QDRANT_CONTROL,
            ),
            caller_uid=KNOWLEDGE_MAINTENANCE_UID_V1,
        )
    )

    assert result.processed_count == 1
    assert runtime.bind_calls == [candidate]
    assert runtime.reconcile_calls == [task]
    assert runtime.execute_calls == []
    assert len(repository.completions) == 1
    assert repository.completions[0][0] is task
    assert repository.completions[0][1].terminal_state is OutboxTaskStateV1.SUCCEEDED
    assert runtime.profile_calls.count((OutboxTaskTypeV1.QDRANT_CONTROL, True)) == 2
    assert repository.claim_calls[:2] == [
        (OutboxClaimActionV1.INSPECT_RECONCILE_DUE, OutboxTaskTypeV1.QDRANT_CONTROL),
        (OutboxClaimActionV1.RECONCILE_NEXT, OutboxTaskTypeV1.QDRANT_CONTROL),
    ]
    assert any(
        finalized_task is task and result_persisted and result_adopted
        for _preflight, finalized_task, result_persisted, result_adopted in runtime.finalize_calls
    )


@pytest.mark.parametrize("outcome", (
    "still-unknown", "exception", "missing-stream", "diagnostic-record", "diagnostic-write",
))
def test_reconcile_unknown_is_persisted_once_and_stops_same_task_drain(
    outcome: str, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """观察失败或仍未知均只结算一次；可选诊断失效不能阻断未知结果持久化。"""

    if outcome == "missing-stream":
        monkeypatch.setattr(sys, "stderr", None)
    elif outcome == "diagnostic-record":
        def unavailable(_error: BaseException) -> dict[str, object]:
            raise RuntimeError("diagnostic construction unavailable")

        monkeypatch.setattr(failure_location, "failure_location_record_v1", unavailable)
    elif outcome == "diagnostic-write":
        class UnavailableStream(io.StringIO):
            def write(self, text: str) -> int:
                raise RuntimeError("diagnostic stream unavailable")

        monkeypatch.setattr(sys, "stderr", UnavailableStream())

    reconcile_raises = outcome != "still-unknown"
    repository = _Repository()
    candidate = _task(task_type=OutboxTaskTypeV1.QDRANT_CONTROL, state=OutboxTaskStateV1.RESULT_UNKNOWN)
    first = _task(task_type=OutboxTaskTypeV1.QDRANT_CONTROL, reconcile_only=True)
    second = _task(
        task_type=OutboxTaskTypeV1.QDRANT_CONTROL,
        state=OutboxTaskStateV1.RESULT_UNKNOWN,
        outbox_ref=_SECOND_OUTBOX_REF,
    )
    repository.inspect_results[OutboxTaskTypeV1.QDRANT_CONTROL] = [candidate, second, None]
    repository.reconcile_claims[OutboxTaskTypeV1.QDRANT_CONTROL] = [first]
    runtime = _Runtime(
        reconcile_error=RuntimeError("observation unavailable") if reconcile_raises else None,
        reconcile_result=None if reconcile_raises else OutboxTaskCompletionV1.still_unknown(
            worker_failure=OneShotWorkerFailureV1(OneShotWorkerPhaseV1.EXECUTION, first.attempt_count),
        ),
    )

    result = asyncio.run(
        InternalControlScheduler(repository, runtime).run_fixed_due_command(
            InternalScheduledInvocationV1(
                InternalControlCommandV1.RUN_DUE, task_set=InternalDueTaskSetV1.QDRANT_CONTROL,
            ),
            caller_uid=KNOWLEDGE_MAINTENANCE_UID_V1,
        )
    )

    assert result.processed_count == 1
    assert runtime.reconcile_calls == [first]
    assert runtime.execute_calls == []
    assert len(repository.completions) == 1
    assert repository.completions[0][1].terminal_state is OutboxTaskStateV1.RESULT_UNKNOWN
    assert repository.inspect_results[OutboxTaskTypeV1.QDRANT_CONTROL] == [second, None]
    assert [dict(failure) for failure in result.worker_failures] == ([] if reconcile_raises else [{
        "outbox_ref": first.outbox_ref, "operation_ref": first.operation_ref, "task_type": first.task_type.value,
        "attempt_count": first.attempt_count, "phase": "execution", "failure_code": "worker_execution_failed",
    }])
    assert any(
        finalized_task is first and result_persisted and not result_adopted
        for _preflight, finalized_task, result_persisted, result_adopted in runtime.finalize_calls
    )
    assert any(
        finalized_task is None and not result_persisted and not result_adopted
        for _preflight, finalized_task, result_persisted, result_adopted in runtime.finalize_calls
    )


def test_execute_exception_persists_result_unknown_and_stops_same_task_drain(
    capsys: pytest.CaptureFixture[str],
) -> None:
    """未知副作用不盲重放；保留安全定位，不把异常携带的正文放入诊断。"""

    repository = _Repository()
    first = _task(task_type=OutboxTaskTypeV1.QDRANT_CONTROL)
    second = _task(task_type=OutboxTaskTypeV1.QDRANT_CONTROL, outbox_ref=_SECOND_OUTBOX_REF)
    repository.claims[(OutboxClaimActionV1.CLAIM_NEXT, OutboxTaskTypeV1.QDRANT_CONTROL)] = [
        first,
        second,
        None,
    ]
    runtime = _Runtime(execute_error=RuntimeError("effect state unknown"))

    result = asyncio.run(
        InternalControlScheduler(repository, runtime).run_fixed_due_command(
            InternalScheduledInvocationV1(
                InternalControlCommandV1.RUN_DUE, task_set=InternalDueTaskSetV1.QDRANT_CONTROL,
            ),
            caller_uid=KNOWLEDGE_MAINTENANCE_UID_V1,
        )
    )

    assert result.processed_count == 1
    assert runtime.execute_calls == [first]
    assert len(repository.completions) == 1
    assert repository.completions[0][1].terminal_state is OutboxTaskStateV1.RESULT_UNKNOWN
    assert repository.completions[0][1].verified_result_object() == {}
    assert repository.claims[(OutboxClaimActionV1.CLAIM_NEXT, OutboxTaskTypeV1.QDRANT_CONTROL)] == [second, None]
    assert runtime.finalize_calls[-1][2:] == (True, False)
    diagnostic = capsys.readouterr().err
    records = [json.loads(line) for line in diagnostic.splitlines()]
    assert sum(is_failure_location_record_v1(record) for record in records) == 1
    phases = [record for record in records if is_runtime_phase_record_v1(record)]
    assert phases and all(
        record["operation_ref"] == first.operation_ref and record["task_ref"] == first.outbox_ref for record in phases
    )
    assert phases[-1]["state"] == "failed" and "duration_ms" in phases[-1]
    assert "effect state unknown" not in diagnostic


@pytest.mark.parametrize("interrupted_state", ["started", "completed"])
def test_phase_write_cancellation_restores_outer_references(
    monkeypatch: pytest.MonkeyPatch, interrupted_state: str,
) -> None:
    """阶段输出取消仍传播原异常，后续记录恢复外层操作、尝试和任务引用。"""
    cancellation = asyncio.CancelledError()

    class InterruptedStream(io.StringIO):
        def write(self, value: str, /) -> int:
            record = json.loads(value)
            if record["phase"] == "parse" and record["state"] == interrupted_state:
                raise cancellation
            return super().write(value)

    stream = InterruptedStream()
    monkeypatch.setattr(sys, "stderr", stream)
    outer = {
        "operation_ref": _OPERATION_REF,
        "attempt_ref": _SECOND_OUTBOX_REF,
        "task_ref": _OUTBOX_REF,
    }
    with observe_runtime_phase_v1("service", **outer):
        with pytest.raises(asyncio.CancelledError) as caught, observe_runtime_phase_v1(
            "parse", operation_ref=_SPACE_REF, attempt_ref=_OUTBOX_REF, task_ref=_SECOND_OUTBOX_REF,
        ):
            pass
        assert caught.value is cancellation
        write_runtime_phase_v1("authentication", "started")

    records = [json.loads(line) for line in stream.getvalue().splitlines()]
    inherited = next(record for record in records if record["phase"] == "authentication")
    assert {key: inherited[key] for key in outer} == outer


def test_reconcile_unknown_preserves_evidence_for_next_scheduler_invocation() -> None:
    """本轮仍未知时只持久化状态；下一轮仍可观察同一外部实例并接受其验证结束状态。"""

    repository = _Repository()
    candidate = _task(task_type=OutboxTaskTypeV1.QDRANT_CONTROL, state=OutboxTaskStateV1.RESULT_UNKNOWN)
    claimed = _task(task_type=OutboxTaskTypeV1.QDRANT_CONTROL, reconcile_only=True)
    repository.inspect_results[OutboxTaskTypeV1.QDRANT_CONTROL] = [
        candidate,
        candidate,
        None,
    ]
    repository.reconcile_claims[OutboxTaskTypeV1.QDRANT_CONTROL] = [claimed, claimed]
    runtime = _Runtime(reconcile_result=OutboxTaskCompletionV1.still_unknown())
    scheduler = InternalControlScheduler(repository, runtime)

    first = asyncio.run(
        scheduler.run_fixed_due_command(
            InternalScheduledInvocationV1(
                InternalControlCommandV1.RUN_DUE, task_set=InternalDueTaskSetV1.QDRANT_CONTROL,
            ),
            caller_uid=KNOWLEDGE_MAINTENANCE_UID_V1,
        )
    )
    runtime.reconcile_result = _succeeded_completion()
    second = asyncio.run(
        scheduler.run_fixed_due_command(
            InternalScheduledInvocationV1(
                InternalControlCommandV1.RUN_DUE, task_set=InternalDueTaskSetV1.QDRANT_CONTROL,
            ),
            caller_uid=KNOWLEDGE_MAINTENANCE_UID_V1,
        )
    )

    assert (first.processed_count, second.processed_count) == (1, 1)
    assert [completion.terminal_state for _task_value, completion in repository.completions] == [
        OutboxTaskStateV1.RESULT_UNKNOWN,
        OutboxTaskStateV1.SUCCEEDED,
    ]
    adopted = [call[3] for call in runtime.finalize_calls if call[1] is claimed]
    assert adopted == [False, True]


def test_run_due_only_reconciles_and_executes_qdrant_control() -> None:
    """当前调度只触达具备真实 producer 和 observer 的 Qdrant 控制任务。"""

    repository = _Repository()
    runtime = _Runtime()

    result = asyncio.run(
        InternalControlScheduler(repository, runtime).run_fixed_due_command(
            InternalScheduledInvocationV1(
                InternalControlCommandV1.RUN_DUE, task_set=InternalDueTaskSetV1.QDRANT_CONTROL,
            ),
            caller_uid=KNOWLEDGE_MAINTENANCE_UID_V1,
        )
    )

    assert result.processed_count == 0
    assert runtime.profile_calls == [
        (OutboxTaskTypeV1.QDRANT_CONTROL, True),
    ]
    assert repository.scan_calls == []


def test_unfinished_candidate_is_not_claimed_and_does_not_block_normal_work(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """未到期且尚未结束的原任务只释放观察票据，不反复领取或阻断本轮其他工作。"""
    repository = _Repository()
    kind = OutboxTaskTypeV1.QDRANT_CONTROL
    candidate = _task(task_type=kind, state=OutboxTaskStateV1.RESULT_UNKNOWN)
    repository.inspect_results[kind] = [candidate]
    pending = _task(task_type=kind, outbox_ref=_SECOND_OUTBOX_REF)
    repository.claims[(OutboxClaimActionV1.CLAIM_NEXT, kind)] = [pending]
    runtime = _Runtime()

    async def unfinished(
        task: OutboxTaskV1,
        *,
        preflight: OneShotTaskPreflightV1,
    ) -> None:
        assert task is candidate and preflight.reconcile_only
        return None

    monkeypatch.setattr(runtime, "bind_reconcile_candidate", unfinished)
    result = asyncio.run(InternalControlScheduler(repository, runtime).run_fixed_due_command(
        InternalScheduledInvocationV1(InternalControlCommandV1.RUN_DUE, task_set=InternalDueTaskSetV1.QDRANT_CONTROL),
        caller_uid=KNOWLEDGE_MAINTENANCE_UID_V1,
    ))
    assert result.processed_count == 1
    assert not runtime.reconcile_calls and runtime.execute_calls == [pending]
    assert (OutboxClaimActionV1.RECONCILE_NEXT, kind) not in repository.claim_calls
    assert all(task.outbox_ref != candidate.outbox_ref for task, _completion in repository.completions)


def test_reconcile_binding_failure_rolls_back_before_database_claim() -> None:
    """旧实例身份或 deadline 无法恢复时，同一行锁事务回滚且不调用 reconcile_next。"""

    repository = _Repository()
    candidate = _task(task_type=OutboxTaskTypeV1.QDRANT_CONTROL, state=OutboxTaskStateV1.RESULT_UNKNOWN)
    repository.inspect_results[OutboxTaskTypeV1.QDRANT_CONTROL] = [candidate]
    runtime = _Runtime(bind_error=RuntimeError("ambiguous old instance"))

    with pytest.raises(RuntimeError, match="ambiguous"):
        asyncio.run(
            InternalControlScheduler(repository, runtime).run_fixed_due_command(
                InternalScheduledInvocationV1(
                    InternalControlCommandV1.RUN_DUE, task_set=InternalDueTaskSetV1.QDRANT_CONTROL,
                ),
                caller_uid=KNOWLEDGE_MAINTENANCE_UID_V1,
            )
        )

    assert repository.claim_calls == [
        (OutboxClaimActionV1.INSPECT_RECONCILE_DUE, OutboxTaskTypeV1.QDRANT_CONTROL)
    ]
    assert repository.transaction_events == [
        ("begin", OutboxTaskTypeV1.QDRANT_CONTROL),
        ("rollback", OutboxTaskTypeV1.QDRANT_CONTROL),
    ]


def test_reconcile_claim_cannot_replace_original_database_claimed_at() -> None:
    """reconcile_next 即使返回同一 outbox，也不能用新的 payload.reconciliation.claimed_at 重置等待窗口。"""

    repository = _Repository()
    candidate = _task(task_type=OutboxTaskTypeV1.QDRANT_CONTROL, state=OutboxTaskStateV1.RESULT_UNKNOWN)
    mismatched_claim = _task(
        task_type=OutboxTaskTypeV1.QDRANT_CONTROL,
        reconcile_only=True,
        claimed_at_text="2026-08-29T08:00:30.000001Z",
    )
    repository.inspect_results[OutboxTaskTypeV1.QDRANT_CONTROL] = [candidate]
    repository.reconcile_claims[OutboxTaskTypeV1.QDRANT_CONTROL] = [mismatched_claim]
    runtime = _Runtime()

    with pytest.raises(RuntimeError, match="reconcile_claim_identity_mismatch"):
        asyncio.run(
            InternalControlScheduler(repository, runtime).run_fixed_due_command(
                InternalScheduledInvocationV1(
                    InternalControlCommandV1.RUN_DUE, task_set=InternalDueTaskSetV1.QDRANT_CONTROL,
                ),
                caller_uid=KNOWLEDGE_MAINTENANCE_UID_V1,
            )
        )

    assert runtime.reconcile_calls == []
    assert repository.transaction_events[-1] == ("rollback", OutboxTaskTypeV1.QDRANT_CONTROL)


def _database_row(
    *,
    task_type: OutboxTaskTypeV1 = OutboxTaskTypeV1.DELETION,
) -> tuple[object, ...]:
    """构造 claim/complete 受控函数唯一合法的十三列顺序。"""

    return (
        _OUTBOX_REF,
        _SPACE_REF,
        _OPERATION_REF,
        task_type.value,
        {
            "source": "fixture",
            "reconciliation": {"claimed_at": _CLAIMED_AT_TEXT},
        },
        None,
        None,
        OutboxTaskStateV1.RUNNING.value,
        1,
        None,
        None,
        _CREATED_AT,
        None,
    )


def test_postgres_adapter_restores_exact_thirteen_columns_with_deletion_identity(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """调度仓储只挂控制 Secret，删除任务仍恢复完整十三列。"""

    connection = _Connection([_database_row()])
    open_calls = _install_postgres_open(monkeypatch, connection)

    task = asyncio.run(
        postgres_outbox.PostgresOutboxTaskRepository().claim_next(
            OutboxTaskTypeV1.DELETION,
            action=OutboxClaimActionV1.CLAIM_NEXT,
        )
    )

    assert task is not None and task.task_type is OutboxTaskTypeV1.DELETION
    assert open_calls == [PostgresCredentialProfileV1.CONTROL_SERVICE]
    query, params = connection.executions[0]
    assert "FROM kb_control.claim_outbox_task_v1(%s, %s, %s)" in query
    assert params == ("claim_next", "kb-deletion-once", None)
    assert all(
        column in query
        for column in (
            "outbox_ref",
            "space_ref",
            "operation_ref",
            "task_type",
            "payload",
            "payload_canonical_bytes",
            "payload_digest",
            "state",
            "attempt_count",
            "next_attempt_at",
            "external_result_digest",
            "created_at",
            "completed_at",
        )
    )


@pytest.mark.parametrize(
    "row",
    (
        _database_row()[:-1],
        (*_database_row()[:2], "550e8400-e29b-41d4-a716-446655440000", *_database_row()[3:]),
    ),
    ids=("column-count", "operation-identity"),
)
def test_postgres_adapter_rejects_row_shape_or_identity_mismatch(
    monkeypatch: pytest.MonkeyPatch,
    row: tuple[object, ...],
) -> None:
    """列数或 UUID 身份值不一致均须在 adapter 边界失败关闭。"""

    connection = _Connection([row])
    _install_postgres_open(monkeypatch, connection)

    with pytest.raises(postgres_outbox.PostgresOutboxAdapterError):
        asyncio.run(
            postgres_outbox.PostgresOutboxTaskRepository().claim_next(
                OutboxTaskTypeV1.DELETION,
                action=OutboxClaimActionV1.CLAIM_NEXT,
            )
        )


@pytest.mark.parametrize("mode", ("execute", "reconcile"))
def test_cancelled_external_work_releases_ticket_without_claiming_persistence(mode: str) -> None:
    """真实任务取消必须归还已领取票据，保留恢复证据且不落库、不重放外部副作用。"""

    repository = _Repository()
    task_type = OutboxTaskTypeV1.QDRANT_CONTROL
    task = _task(task_type=task_type, reconcile_only=mode == "reconcile")
    if mode == "reconcile":
        repository.inspect_results[task_type] = [
            _task(task_type=task_type, state=OutboxTaskStateV1.RESULT_UNKNOWN)
        ]
        repository.reconcile_claims[task_type] = [task]
    else:
        repository.claims[(OutboxClaimActionV1.CLAIM_NEXT, task_type)] = [task]

    class SuspendedRuntime(_Runtime):
        """只挂起选中的外部动作，由测试通过 Task.cancel 注入真实协程取消。"""

        def __init__(self) -> None:
            super().__init__()
            self.entered = asyncio.Event()
            self.release = asyncio.Event()

        async def execute(
            self, task: OutboxTaskV1, *, preflight: OneShotTaskPreflightV1
        ) -> OutboxTaskCompletionV1:
            """记录正常执行已经开始，但没有形成可持久化的完成结果。"""

            assert mode == "execute" and not preflight.reconcile_only
            self.execute_calls.append(task)
            self.entered.set()
            await self.release.wait()
            raise AssertionError("cancelled execution must not resume")

        async def reconcile(
            self, task: OutboxTaskV1, *, preflight: OneShotTaskPreflightV1 | TaskDiagnosticPreflightV1
        ) -> OutboxTaskCompletionV1:
            """记录只读对账已经开始，但不伪造副作用不存在的结论。"""

            assert isinstance(preflight, OneShotTaskPreflightV1)
            assert mode == "reconcile" and preflight.reconcile_only
            self.reconcile_calls.append(task)
            self.entered.set()
            await self.release.wait()
            raise AssertionError("cancelled reconciliation must not resume")

    async def scenario() -> SuspendedRuntime:
        """等待实际进入外部动作后取消，要求原取消向调用方传播并结束资源生命周期。"""

        runtime = SuspendedRuntime()
        scheduler = InternalControlScheduler(repository, runtime)
        pending = asyncio.create_task(
            scheduler.run_fixed_due_command(
                InternalScheduledInvocationV1(
                    InternalControlCommandV1.RUN_DUE, task_set=InternalDueTaskSetV1.QDRANT_CONTROL,
                ),
                caller_uid=KNOWLEDGE_MAINTENANCE_UID_V1,
            )
        )
        try:
            async with asyncio.timeout(2.0):
                await runtime.entered.wait()
                pending.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await pending
        finally:
            if not pending.done():
                pending.cancel()
                await asyncio.gather(pending, return_exceptions=True)
        return runtime

    runtime = asyncio.run(scenario())
    claimed_finalizations = [entry for entry in runtime.finalize_calls if entry[1] is not None]
    assert len(claimed_finalizations) == 1
    preflight, finalized_task, persisted, adopted = claimed_finalizations[0]
    assert finalized_task is task
    assert isinstance(preflight, OneShotTaskPreflightV1)
    assert preflight.reconcile_only is (mode == "reconcile")
    assert (persisted, adopted) == (False, False)
    assert repository.completions == []
    assert runtime.execute_calls == ([task] if mode == "execute" else [])
    assert runtime.reconcile_calls == ([task] if mode == "reconcile" else [])


def test_cas_recovery_keeps_pending_producers_and_visits_later_pages(monkeypatch: pytest.MonkeyPatch) -> None:
    """未停止生产者和暂缓准备都可重访，且不阻挡后页或计为已执行删除。"""
    producers = tuple(
        CasProducerIdentityV1(
            publication_ref=f"01900000-0000-7000-8000-{index:012x}",
            space_ref=_SPACE_REF,
            operation_ref=_OPERATION_REF,
            producer_kind="build",
            producer_ref=_OUTBOX_REF,
            producer_claim_ref=_OUTBOX_REF,
            collection_digest="sha256:" + "aa" * 32,
        )
        for index in range(1, 110)
    )
    repository, runtime = _Repository(), _Runtime()
    prepared: list[str] = []
    attempts: list[str] = []
    cursors: list[str | None] = []

    async def read(*, after_ref: str | None = None) -> tuple[CasProducerIdentityV1, ...]:
        cursors.append(after_ref)
        return tuple(
            p
            for p in producers
            if p.publication_ref not in prepared and (after_ref is None or p.publication_ref > after_ref)
        )[:100]

    async def absent(producer: CasProducerIdentityV1) -> str | None:
        return None if producer in producers[:100] else producer.absence_digest

    async def prepare(producer: CasProducerIdentityV1, *, absence_digest: str) -> None:
        assert absence_digest == producer.absence_digest
        attempts.append(producer.publication_ref)
        if producer == producers[-1] and attempts.count(producer.publication_ref) == 1:
            return
        prepared.append(producer.publication_ref)

    monkeypatch.setattr(repository, "read_abandoned_cas_publications", read)
    monkeypatch.setattr(repository, "prepare_cas_reclaim", prepare)
    monkeypatch.setattr(runtime, "require_cas_producer_absent", absent)
    scheduler = InternalControlScheduler(repository, runtime, monotonic=lambda: 0.0)
    result = asyncio.run(
        scheduler.run_fixed_due_command(
            InternalScheduledInvocationV1(InternalControlCommandV1.RUN_DUE, InternalDueTaskSetV1.DELETION),
            caller_uid=0,
        )
    )
    assert prepared == [p.publication_ref for p in producers[100:]]
    assert attempts == prepared + [producers[-1].publication_ref]
    assert result.processed_count == 0
    assert cursors == [None, producers[99].publication_ref, None, producers[99].publication_ref]
