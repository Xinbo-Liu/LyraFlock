"""验证删除同行锁领取、宿主拒绝与已检查候选不能换成另一项副作用。"""

import asyncio
from dataclasses import replace
from datetime import timedelta

import pytest

from agent_contracts.knowledge.primitives import canonical_json_bytes_v1
from knowledge_base.adapters.postgres.outbox import PostgresOutboxAdapterError, PostgresOutboxTaskRepository
from knowledge_base.application.control.outbox_scheduler import InternalControlScheduler
from knowledge_base.domain.execution.local_launcher import (
    OneShotBrokerActionV1,
    OneShotBrokerRequestV1,
    OneShotTaskInputV1,
)
from knowledge_base.domain.governance.control import InternalDueTaskSetV1
from knowledge_base.domain.governance.deletion_claim import DeletionClaimInspectionV1
from knowledge_base.domain.governance.outbox import (
    OutboxClaimActionV1,
    OutboxTaskStateV1,
    OutboxTaskTypeV1,
    OutboxTaskV1,
)
from knowledge_base.ports.outbox import OneShotTaskPreflightV1
from tests.unit.knowledge_base.governance import _governed_deletion_test_support as content
from tests.unit.knowledge_base.governance import _outbox_control_test_support as support


def _candidate() -> OutboxTaskV1:
    """使用 SQL inspect_next 的真实八字段上下文；首次候选的 attempt_count 为零。"""
    binding = content._binding()
    task_input = content._task(binding)
    payload = task_input.task_input_object()
    del payload["server_governance_context"]
    payload["server_claim_context"] = {
        "schema_version": 1,
        "space_ref": binding.space_ref,
        "obligation_ref": binding.obligation_ref,
        "operation_ref": binding.governance_operation_ref,
        "trigger_object_kind": binding.trigger_object_kind,
        "trigger_object_ref": binding.trigger_object_ref,
        "target_kind": binding.target_kind,
        "target_ref": binding.target_ref,
    }
    return OutboxTaskV1(
        outbox_ref=task_input.outbox_ref,
        space_ref=binding.space_ref,
        operation_ref=task_input.operation_ref,
        task_type=OutboxTaskTypeV1.DELETION,
        payload=payload,
        payload_canonical_bytes=None,
        payload_digest=None,
        state=OutboxTaskStateV1.PENDING,
        attempt_count=0,
        next_attempt_at=None,
        external_result_digest=None,
        created_at=task_input.database_claimed_at - timedelta(seconds=1),
        completed_at=None,
    )


def _claimed() -> OutboxTaskV1:
    """第二次领取增加尝试并产生新的服务器治理能力，而不把 inspect 字段写回业务载荷。"""
    task_input = content._task(content._binding())
    payload = task_input.task_input_object()
    payload["reconciliation"] = {"claimed_at": task_input.database_claimed_at.strftime("%Y-%m-%dT%H:%M:%S.%fZ")}
    return OutboxTaskV1(
        outbox_ref=task_input.outbox_ref,
        space_ref=content._binding().space_ref,
        operation_ref=task_input.operation_ref,
        task_type=OutboxTaskTypeV1.DELETION,
        payload=payload,
        payload_canonical_bytes=None,
        payload_digest=None,
        state=OutboxTaskStateV1.RUNNING,
        attempt_count=1,
        next_attempt_at=None,
        external_result_digest=None,
        created_at=_candidate().created_at,
        completed_at=None,
    )


def _row(task: OutboxTaskV1) -> tuple[object, ...]:
    """输出受控函数的原十三列，不通过附加基础表查询补齐身份。"""
    return (
        task.outbox_ref,
        task.space_ref,
        task.operation_ref,
        task.task_type.value,
        task.payload_object(),
        task.payload_canonical_bytes,
        task.payload_digest,
        task.state.value,
        task.attempt_count,
        task.next_attempt_at,
        task.external_result_digest,
        task.created_at,
        task.completed_at,
    )


def test_first_claim_has_zero_original_attempt_and_no_producer_anchors() -> None:
    """首次观察不是 producer receipt；真正的下一次领取仍可以严格匹配。"""
    inspection = DeletionClaimInspectionV1.from_task(_candidate())
    assert inspection.attempt_count == 0 and inspection.requires_space_parent_absence
    assert DeletionClaimInspectionV1.from_bytes(inspection.canonical_bytes) == inspection
    inspection.require_claimed_task(_claimed())
    inspection.require_task_input(content._task(content._binding()))
    request = OneShotBrokerRequestV1(
        inspection.operation_ref,
        1,
        OneShotBrokerActionV1.VERIFY_DELETION_CLAIM,
        {
            "attempt_count": 0,
            "dispatch_ticket": "A" * 43,
            "outbox_ref": inspection.outbox_ref,
            "operation_ref": inspection.operation_ref,
            "input_digest": inspection.input_digest,
        },
    )
    assert request.arguments["attempt_count"] == 0
    assert (
        b"host_boot_id" not in inspection.canonical_bytes and b"database_claimed_at" not in inspection.canonical_bytes
    )


@pytest.mark.parametrize("change", ["attempt", "operation", "target", "due_at", "new_business_field"])
def test_observed_candidate_cannot_authorize_a_changed_launch(change: str) -> None:
    """在进入引擎 create 前拒绝另一尝试、操作或任意改写的业务字段。"""
    inspection = DeletionClaimInspectionV1.from_task(_candidate())
    original = content._task(content._binding())
    payload = original.task_input_object()
    if change == "target":
        payload["target_ref"] = "sha256:" + "ff" * 32
    elif change == "due_at":
        payload["due_at"] = "2026-09-09T00:00:00.000000Z"
    elif change == "new_business_field":
        payload["free_path"] = "/somewhere"
    changed = OneShotTaskInputV1(
        outbox_ref=original.outbox_ref,
        operation_ref=content._SPACE if change == "operation" else original.operation_ref,
        task_code=original.task_code,
        attempt_count=2 if change == "attempt" else 1,
        database_claimed_at=original.database_claimed_at,
        candidate_lock_digest=original.candidate_lock_digest,
        version_manifest_digest=original.version_manifest_digest,
        host_boot_id=original.host_boot_id,
        preclaim_boottime_ns=original.preclaim_boottime_ns,
        profile_deadline_boottime_ns=original.profile_deadline_boottime_ns,
        task_input=payload,
    )
    with pytest.raises(ValueError, match="deletion_claim_changed"):
        inspection.require_task_input(changed)


def test_database_inspection_and_claim_use_same_connection_and_preserve_business(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """真实仓储按两固定 action 调用原函数，允许 DB 新生成能力但拒绝换 outbox。"""
    candidate, claimed = _candidate(), _claimed()
    connection = support._Connection([_row(candidate), _row(claimed)])
    support._install_postgres_open(monkeypatch, connection)

    async def claim() -> OutboxTaskV1:
        async with PostgresOutboxTaskRepository().normal_claim_transaction(OutboxTaskTypeV1.DELETION) as transaction:
            inspected = await transaction.inspect_due()
            assert inspected == candidate
            return await transaction.claim_inspected(inspected)

    assert asyncio.run(claim()) == claimed
    assert [parameters for _query, parameters in connection.executions] == [
        ("inspect_next", "kb-deletion-once", None),
        ("claim_inspected", "kb-deletion-once", None),
    ]
    bad_row = list(_row(claimed))
    bad_row[0] = content._SPACE
    connection.rows = [_row(candidate), tuple(bad_row)]
    with pytest.raises(PostgresOutboxAdapterError, match="deletion_claim_identity_mismatch"):
        asyncio.run(claim())


def test_host_rejection_rolls_back_before_claim_or_external_execution() -> None:
    """无法证明同空间旧父已结束时不把 pending 变 running，也不形成假的效果不存在完成。"""
    repository = support._Repository()
    task_type = OutboxTaskTypeV1.QDRANT_CONTROL
    original = support._task(task_type=task_type)
    repository.claims[(OutboxClaimActionV1.CLAIM_NEXT, task_type)] = [original]

    class Runtime(support._Runtime):
        async def verify_deletion_claim(self, task: OutboxTaskV1, *, preflight: OneShotTaskPreflightV1) -> None:
            assert task.state is OutboxTaskStateV1.PENDING
            assert repository.transaction_events == [("begin", task_type)]
            assert repository.claim_calls == [(OutboxClaimActionV1.INSPECT_NEXT, task_type)]
            raise RuntimeError("old parent still exists")

    runtime = Runtime()
    with pytest.raises(RuntimeError, match="old parent"):
        asyncio.run(
            InternalControlScheduler(repository, runtime)._drain_normal(
                task_type,
                records=[],
                related=set(),
                deadline=float("inf"),
            )
        )
    assert repository.transaction_events[-1] == ("rollback", task_type)
    assert repository.claims[(OutboxClaimActionV1.CLAIM_NEXT, task_type)] == [original]
    assert repository.completions == [] and runtime.execute_calls == []
    assert runtime.finalize_calls[-1][1:] == (None, False, False)


def test_candidate_rejects_missing_server_scope_instead_of_assuming_absence() -> None:
    """没有数据库义务上下文时，普通删除不能绕过宿主检查或退化为全局清理。"""
    inspection = DeletionClaimInspectionV1.from_task(_candidate())
    payload = inspection.payload()
    del payload["server_claim_context"]
    with pytest.raises(ValueError, match="context_missing"):
        replace(inspection, payload_bytes=canonical_json_bytes_v1(payload))


@pytest.mark.parametrize("state", ["missing", "accepted", "changed"])
def test_broker_binds_inspection_before_any_create(monkeypatch: pytest.MonkeyPatch, state: str) -> None:
    """实际 broker handler 不允许未观察或换绑候选进入引擎，且已绑定 ticket 不能再次观察。"""
    from knowledge_base.adapters.execution import linux_launcher as broker_module
    from knowledge_base.adapters.execution.linux_task_engine import PosixDockerOneShotHostTaskEngineV1
    from knowledge_base.domain.execution.local_launcher import (
        LocalLauncherFailure,
        OneShotDispatchModeV1,
        OneShotPreflightResultV1,
    )
    from knowledge_base.ports.local_launcher import OneShotHostLaunchSpecV1, OneShotProducerProfileV1

    inspection = DeletionClaimInspectionV1.from_task(_candidate())
    original = content._task(content._binding())
    inputs = original.task_input_object()
    if state == "changed":
        inputs["due_at"] = "2026-09-09T00:00:00.000000Z"
    actual = OneShotTaskInputV1(
        outbox_ref=original.outbox_ref,
        operation_ref=original.operation_ref,
        task_code=original.task_code,
        attempt_count=1,
        database_claimed_at=original.database_claimed_at,
        candidate_lock_digest=original.candidate_lock_digest,
        version_manifest_digest=original.version_manifest_digest,
        host_boot_id=original.host_boot_id,
        preclaim_boottime_ns=1,
        profile_deadline_boottime_ns=7_500_000_000_001,
        task_input=inputs,
    )
    profile = OneShotProducerProfileV1(
        OutboxTaskTypeV1.DELETION, "sha256:" + "a" * 64, "sha256:" + "b" * 64, "deletion", 7200, b"{}"
    )
    preflight = OneShotPreflightResultV1(
        dispatch_ticket="A" * 43,
        task_code=actual.task_code,
        dispatch_mode=OneShotDispatchModeV1.LAUNCH_ONCE,
        authenticated_peer_pid=123,
        next_sequence=2,
        producer_artifact_digest=profile.producer_artifact_digest,
        producer_profile_digest=profile.producer_profile_digest,
        task_result_profile_id="deletion",
        candidate_lock_digest=actual.candidate_lock_digest,
        version_manifest_digest=actual.version_manifest_digest,
        profile_runtime_seconds=7200,
        host_boot_id=actual.host_boot_id,
        preclaim_boottime_ns=1,
        profile_deadline_boottime_ns=actual.profile_deadline_boottime_ns,
    )
    events: list[str] = []

    class Engine(PosixDockerOneShotHostTaskEngineV1):
        def verify_deletion_claim(
            self, value: DeletionClaimInspectionV1, *, profile: OneShotProducerProfileV1,
        ) -> None:
            assert value == inspection and profile.task_type.value == inspection.task_code
            events.append("host-observed")

        def launch(self, spec: OneShotHostLaunchSpecV1) -> str:
            assert spec.task_input == actual and events == ["host-observed"]
            events.append("created")
            return "a" * 64

    broker = object.__new__(broker_module.PosixInvocationScopedTaskBrokerV1)
    broker._engine = object.__new__(Engine)
    broker._maintenance_task_set = InternalDueTaskSetV1.DELETION
    broker._peer_pid, broker._boottime_ns = 123, lambda: 10
    broker._launcher_invocation_ref, broker._cleanup_debt_ticket = actual.operation_ref, None
    ticket = broker_module._BrokerTicketStateV1(preflight, profile, 1_000)
    broker._tickets = {preflight.dispatch_ticket: ticket}
    monkeypatch.setattr(
        broker_module,
        "_read_broker_input_descriptor_v1",
        lambda descriptor: inspection.canonical_bytes if descriptor == 100 else actual.canonical_bytes,
    )
    arguments = {
        "dispatch_ticket": preflight.dispatch_ticket,
        "outbox_ref": actual.outbox_ref,
        "operation_ref": actual.operation_ref,
    }
    request = OneShotBrokerRequestV1(
        actual.operation_ref,
        2,
        OneShotBrokerActionV1.VERIFY_DELETION_CLAIM,
        {**arguments, "attempt_count": 0, "input_digest": inspection.input_digest},
    )
    if state != "missing":
        assert broker._handle_request_v1(request, (100,)) == ({"input_digest": inspection.input_digest}, None)
        with pytest.raises(LocalLauncherFailure, match="deletion_claim_ticket_invalid"):
            broker._handle_request_v1(request, (100,))
    launch = OneShotBrokerRequestV1(
        actual.operation_ref,
        3,
        OneShotBrokerActionV1.LAUNCH,
        {**arguments, "attempt_count": 1, "input_digest": actual.input_digest},
    )
    if state == "accepted":
        broker._handle_request_v1(launch, (101,))
        assert events == ["host-observed", "created"]
    else:
        with pytest.raises((LocalLauncherFailure, ValueError), match="deletion_claim_"):
            broker._handle_request_v1(launch, (101,))
        assert "created" not in events and not ticket.launch_consumed
