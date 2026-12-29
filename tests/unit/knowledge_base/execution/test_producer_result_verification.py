"""验证当前 Qdrant 控制任务只能由独立权威回读确认成功。"""

from __future__ import annotations

import asyncio
import json
import os
from collections.abc import Mapping
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from hashlib import sha256
from pathlib import Path
from types import SimpleNamespace
from typing import cast

import pytest

from agent_contracts.knowledge.primitives import canonical_json_bytes_v1
from knowledge_base.adapters.execution.one_shot_runtime import (
    PosixOneShotTaskRuntimeV1,
    _ClientBrokerTicketV1,
    _ClientObservationV1,
)
from knowledge_base.adapters.execution.task_result_consumer import StableFdOneShotTaskResultConsumerV1
from knowledge_base.application.control.producer_result_verification import (
    ProducerResultVerificationError,
    verify_producer_result_record_v1,
)
from knowledge_base.domain.execution.local_launcher import (
    LocalLauncherFailure,
    OneShotContainerLifecycleV1,
    OneShotDeadlineStateV1,
    OneShotDispatchModeV1,
    OneShotPreflightResultV1,
    OneShotProducerResultStateV1,
    OneShotRuntimeObservationV1,
    one_shot_dispatch_ref_v1,
)
from knowledge_base.domain.execution.task_observation import AuthoritativeTaskObservationV1
from knowledge_base.domain.execution.task_result import require_producer_result_profile_v1
from knowledge_base.domain.governance.outbox import (
    OutboxTaskCompletionV1,
    OutboxTaskStateV1,
    OutboxTaskTypeV1,
    OutboxTaskV1,
    task_profile_runtime_seconds_v1,
)
from knowledge_base.evaluation.ending import EvaluationExecutionReceiptV1, EvaluationRunResourceObservationV1
from knowledge_base.ports.local_launcher import OneShotBrokerClientTransportPort
from knowledge_base.ports.outbox import OneShotTaskPreflightV1
from knowledge_base.workers import one_shot_files
from tests.unit.knowledge_base.execution._producer_result_verification_test_support import (
    _ATTEMPT_REF,
    _BASELINE,
    _OPERATION_REF,
    _OUTBOX_REF,
    _PRODUCER_DIGEST,
    _SPACE_REF,
    _WRITER_CREDENTIAL_REF,
    _producer_result_record,
    _sha,
    _task_input,
)


def _task(*, writer_revoke: bool = False, reconcile_only: bool = False) -> OutboxTaskV1:
    business_payload: dict[str, object] = (
        {
            "action_code": "writer_credential_revoke",
            "attempt_ref": _ATTEMPT_REF,
            "collection_ref": "kb_writer_revoke_test_collection",
            "terminal_reason_code": "success_seal",
            "target_ref": _WRITER_CREDENTIAL_REF,
            "writer_credential_ref": _WRITER_CREDENTIAL_REF,
        }
        if writer_revoke
        else {"action_code": "collection_delete", "target_ref": "kb_target"}
    )
    payload = {
        **business_payload,
        "reconciliation": {
            "claimed_at": "2026-08-30T01:00:00.000000Z",
            **({"reconcile_only": True} if reconcile_only else {}),
        },
    }
    return OutboxTaskV1(
        outbox_ref=_OUTBOX_REF,
        space_ref=_SPACE_REF,
        operation_ref=_OPERATION_REF,
        task_type=OutboxTaskTypeV1.QDRANT_CONTROL,
        payload=payload,
        payload_canonical_bytes=None,
        payload_digest=None,
        state=OutboxTaskStateV1.RUNNING,
        attempt_count=1,
        next_attempt_at=None,
        external_result_digest=None,
        created_at=datetime(2026, 8, 30, 1, 0, tzinfo=UTC),
        completed_at=None,
    )




def _result(*, writer_revoke: bool = False) -> dict[str, object]:
    if not writer_revoke:
        return {
            "action_code": "collection_delete",
            "observed_postcondition_digest": _sha("d"),
            "requested_postcondition_matches": True,
            "target_ref": "kb_target",
        }
    return {
        "action_code": "writer_credential_revoke",
        "attempt_ref": _ATTEMPT_REF,
        "collection_ref": "kb_writer_revoke_test_collection",
        "collection_schema_digest": _sha("1"),
        "observed_postcondition_digest": _sha("2"),
        "point_evidence_inventory_digest": _sha("3"),
        "qdrant_record_count": "1",
        "qdrant_record_inventory_digest": _sha("4"),
        "requested_postcondition_matches": True,
        "target_ref": _WRITER_CREDENTIAL_REF,
        "writer_credential_negative_probe_verified": True,
        "writer_credential_ref": _WRITER_CREDENTIAL_REF,
    }




@dataclass
class _ObservationPort:
    observation: AuthoritativeTaskObservationV1
    calls: int = 0

    def read_authoritative_observation(
        self,
        *,
        task: OutboxTaskV1,
        task_result_profile_id: str,
        result_field_names: tuple[str, ...],
    ) -> AuthoritativeTaskObservationV1:
        assert task is not None
        assert task_result_profile_id == self.observation.task_result_profile_id
        assert set(result_field_names) == set(self.observation.result_object())
        self.calls += 1
        return self.observation


def _observation(task: OutboxTaskV1, result: Mapping[str, object]) -> AuthoritativeTaskObservationV1:
    return AuthoritativeTaskObservationV1(
        outbox_ref=task.outbox_ref,
        operation_ref=task.operation_ref,
        task_code=task.task_type.value,
        task_result_profile_id="qdrant-control",
        result_fields=result,
        verified_persistence_bytes=None,
    )


def _verify(
    task: OutboxTaskV1,
    *,
    producer_result: Mapping[str, object],
    authoritative_result: Mapping[str, object] | None = None,
) -> tuple[OutboxTaskCompletionV1, _ObservationPort]:
    port = _ObservationPort(_observation(task, authoritative_result or producer_result))
    completion = verify_producer_result_record_v1(
        producer_exit_code=0,
        producer_result_bytes=_producer_result_record(task, producer_result),
        task=task,
        task_input=_task_input(task),
        version_baseline=_BASELINE,
        producer_artifact_digest=_PRODUCER_DIGEST,
        observation_port=port,
    )
    return completion, port


@pytest.mark.parametrize("case", ["residue", "target", "obligation", "outbox", "extra", "live", "regular", "local"])
def test_postgres_residue_recovery_requires_same_exited_task(case: str) -> None:
    """精确 PostgreSQL 残留允许原任务重试；伪造身份、未退出和其他删除类型不能借此重放。"""
    payload: dict[str, object] = {
        "obligation_ref": _ATTEMPT_REF, "target_kind": "cache" if case == "local" else "postgres_relation",
        "target_ref": "postgres_relation|build_attempt|" + _ATTEMPT_REF,
        "reconciliation": {"claimed_at": "2026-08-30T01:00:00.000000Z",
                           **({} if case == "regular" else {"reconcile_only": True})},
    }
    task = OutboxTaskV1(
        outbox_ref=_OUTBOX_REF, space_ref=_SPACE_REF, operation_ref=_OPERATION_REF,
        task_type=OutboxTaskTypeV1.DELETION, payload=payload, payload_canonical_bytes=None, payload_digest=None,
        state=OutboxTaskStateV1.RUNNING, attempt_count=1, next_attempt_at=None, external_result_digest=None,
        created_at=datetime(2026, 8, 30, 1, 0, tzinfo=UTC), completed_at=None,
    )
    result: dict[str, object] = {
        "obligation_ref": _WRITER_CREDENTIAL_REF if case == "obligation" else _ATTEMPT_REF,
        "target_kind": payload["target_kind"],
        "target_ref": "other" if case == "target" else payload["target_ref"],
        "target_absent": False, "absence_probe_digest": _sha("d"),
    }
    if case == "extra":
        result["extra"] = True
    observation = AuthoritativeTaskObservationV1(
        outbox_ref=_WRITER_CREDENTIAL_REF if case == "outbox" else _OUTBOX_REF,
        operation_ref=_OPERATION_REF, task_code=task.task_type.value, task_result_profile_id="deletion",
        result_fields=result,
    )

    class ObservationPort:
        """保留非法字段注入，让生产核验器而非测试替身决定拒绝。"""

        def read_authoritative_observation(self, **_kwargs: object) -> AuthoritativeTaskObservationV1:
            return observation

    port = ObservationPort()
    # 普通执行必须拒绝不一致结果；正式对账可以没有原结果，但必须已确认原容器退出。
    def verify() -> OutboxTaskCompletionV1:
        return verify_producer_result_record_v1(
            producer_result_bytes=(_producer_result_record(task, {**result, "target_absent": True})
                                   if case == "regular" else None),
            producer_exit_code=None if case == "live" else 0 if case == "regular" else 78,
            task=task, task_input=_task_input(task), version_baseline=_BASELINE,
            producer_artifact_digest=_PRODUCER_DIGEST, observation_port=port,
        )
    if case in {"target", "obligation", "outbox", "extra", "regular", "local"}:
        with pytest.raises(ProducerResultVerificationError):
            verify()
    else:
        completion = verify()
        assert completion.terminal_state is (
            OutboxTaskStateV1.RESULT_UNKNOWN if case == "live" else OutboxTaskStateV1.FAILED)
        if case == "residue":
            assert completion.verified_result_object() == result
            assert completion.external_result_digest == sha256(canonical_json_bytes_v1(result)).digest()


@pytest.mark.skipif(os.name != "posix", reason="组合核验使用真实只读 FD")
@pytest.mark.parametrize(
    ("report_kind", "reconcile", "goal_met", "expected"),
    [
        ("success", False, True, "succeeded"),
        ("failure", False, True, "result_unknown"),
        ("missing", False, True, "rejected"),
        ("failure", True, True, "succeeded"),
        ("failure", True, False, "result_unknown"),
        ("missing", True, True, "succeeded"),
        ("missing", True, False, "rejected"),
        ("malformed", False, True, "rejected"),
        ("malformed", True, True, "succeeded"),
        ("malformed", True, False, "rejected"),
        ("input_mismatch", True, True, "rejected"),
    ],
)
def test_worker_report_runtime_consumer_and_independent_recovery(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
    report_kind: str, reconcile: bool, goal_met: bool, expected: str,
) -> None:
    """用真实共享结果记录和 FD 串联 runtime、consumer、verifier；未知陈述绝不授权重试。"""
    writer_revoke = report_kind == "malformed"
    task = _task(writer_revoke=writer_revoke, reconcile_only=reconcile)
    task_input = _task_input(task)
    result = _result(writer_revoke=writer_revoke)
    result["requested_postcondition_matches"] = goal_met
    port = _ObservationPort(_observation(task, result))
    captured: list[bytes] = []
    monkeypatch.setattr(one_shot_files, "write_fixed_worker_record_v1",
                        lambda raw, **_kwargs: captured.append(raw))
    if report_kind != "missing":
        try:
            with one_shot_files.worker_result_writer_v1(
                task=task_input, artifact_digest=_PRODUCER_DIGEST,
                result_profile_id="qdrant-control", observation_identity=None,
            ) as report:
                if report_kind == "failure":
                    raise RuntimeError("sensitive exception text")
                producer_result = _result(writer_revoke=writer_revoke)
                if report_kind == "malformed":
                    producer_result["qdrant_record_count"] = 1
                report.succeed(producer_result)
        except RuntimeError:
            assert report_kind == "failure"
        assert len(captured) == 1 and b"sensitive" not in captured[0]
    descriptor = None
    if captured:
        path = tmp_path / "result.json"
        path.write_bytes(captured[0])
        descriptor = os.open(path, os.O_RDONLY)
    observation = OneShotRuntimeObservationV1(
        dispatch_ref=one_shot_dispatch_ref_v1(task.outbox_ref, task.attempt_count, _sha("d")),
        task_code=task.task_type.value, outbox_ref=task.outbox_ref, attempt_count=task.attempt_count,
        container_id="1" * 64, producer_artifact_digest=_PRODUCER_DIGEST, producer_profile_digest=_sha("d"),
        candidate_lock_digest=task_input.candidate_lock_digest,
        version_manifest_digest=task_input.version_manifest_digest,
        input_digest=_sha("0") if report_kind == "input_mismatch" else task_input.input_digest,
        container_lifecycle_state=OneShotContainerLifecycleV1.EXITED,
        database_claimed_at=task_input.database_claimed_at, host_boot_id=task_input.host_boot_id,
        preclaim_boottime_ns=task_input.preclaim_boottime_ns, started_boottime_ns=1_500_000_000,
        profile_deadline_boottime_ns=task_input.profile_deadline_boottime_ns,
        deadline_state=OneShotDeadlineStateV1.REACHED if reconcile else OneShotDeadlineStateV1.BEFORE_DEADLINE,
        started_at=task.created_at, completed_at=task.created_at, observed_at=task.created_at,
        exit_code=0 if report_kind in {"success", "malformed"} else 78,
        producer_result_state=(
            OneShotProducerResultStateV1.PRESENT if captured else OneShotProducerResultStateV1.ABSENT
        ),
    )
    runtime = object.__new__(PosixOneShotTaskRuntimeV1)
    runtime._baseline = (replace(_BASELINE, candidate_lock_digest=_sha("8"), version_manifest_digest=_sha("9"))
                         if reconcile else _BASELINE)
    runtime._result_consumer = StableFdOneShotTaskResultConsumerV1(  # noqa: SLF001
        version_baseline=runtime._baseline, observation_ports={task.task_type: port},
    )
    acknowledgements: list[bool] = []
    # 故障注入替身：仅记录真实结果 FD 的消费确认；本例不发 broker 请求，其他 transport 方法不可用。
    runtime._transport = cast(OneShotBrokerClientTransportPort, SimpleNamespace(  # noqa: SLF001
        acknowledge_response_descriptor=lambda: acknowledgements.append(True),
    ))
    if reconcile:
        preflight = OneShotTaskPreflightV1(
            task_type=task.task_type, reconcile_only=True, sequence=1,
            profile_runtime_seconds=task_profile_runtime_seconds_v1(task.task_type),
            host_boot_id=task_input.host_boot_id, preclaim_boottime_ns=task_input.preclaim_boottime_ns,
            profile_deadline_boottime_ns=task_input.profile_deadline_boottime_ns,
        )
        async def observed_original(_task: OutboxTaskV1, **_kwargs: object) -> _ClientObservationV1:
            return _ClientObservationV1(observation, descriptor)
        # 宿主边界提供原执行身份；实际 runtime 必须保留旧摘要而不是改用本次安装合同。
        monkeypatch.setattr(runtime, "_require_client_ticket_v1", lambda _preflight: None)
        monkeypatch.setattr(runtime, "_observe_v1", observed_original)
        operation = runtime.reconcile(task, preflight=preflight)
    else:
        operation = runtime._consume_observation_v1(  # noqa: SLF001
            task, task_input=task_input, observed=_ClientObservationV1(observation, descriptor),
            # 负向类型测试：Qdrant 分支必须完全不读取 broker ticket，注入 None 可证明任何意外访问。
            state=cast(_ClientBrokerTicketV1, None),
        )
    if expected == "rejected":
        with pytest.raises(LocalLauncherFailure):
            asyncio.run(operation)
    else:
        completion = asyncio.run(operation)
        assert completion.terminal_state.value == expected
        assert (completion.worker_failure is not None) is (report_kind == "failure")
        if expected == "result_unknown":
            assert completion.external_result_digest is None and completion.verified_result_object() == {}
    assert acknowledgements == ([True] if captured else [])
    assert port.calls == (0 if (not reconcile and report_kind != "success") or report_kind == "input_mismatch" else 1)
    if descriptor is not None:
        with pytest.raises(OSError):
            os.fstat(descriptor)


@pytest.mark.parametrize("ending", ["published", "deadline", "invalid", "host_failed", "other_task"])
def test_evaluation_waits_for_host_receipt_after_actual_container_exit(
    monkeypatch: pytest.MonkeyPatch, ending: str,
) -> None:
    """容器先退出而宿主仍收尾时不提前消费；原截止、坏记录及宿主失败立即交回。"""
    from tests.unit.knowledge_base.governance._outbox_control_test_support import _task as outbox_task

    task = outbox_task(task_type=OutboxTaskTypeV1.QDRANT_CONTROL if ending == "other_task"
                      else OutboxTaskTypeV1.RELEASE_EVALUATION, state=OutboxTaskStateV1.RUNNING)
    original = _task_input(task)
    observation = OneShotRuntimeObservationV1(
        dispatch_ref=one_shot_dispatch_ref_v1(task.outbox_ref, task.attempt_count, _sha("d")),
        task_code=task.task_type.value, outbox_ref=task.outbox_ref, attempt_count=task.attempt_count,
        container_id="1" * 64, producer_artifact_digest=_PRODUCER_DIGEST, producer_profile_digest=_sha("d"),
        candidate_lock_digest=original.candidate_lock_digest, version_manifest_digest=original.version_manifest_digest,
        input_digest=original.input_digest, container_lifecycle_state=OneShotContainerLifecycleV1.EXITED,
        database_claimed_at=original.database_claimed_at, host_boot_id=original.host_boot_id,
        preclaim_boottime_ns=original.preclaim_boottime_ns, started_boottime_ns=1_500_000_000,
        profile_deadline_boottime_ns=original.profile_deadline_boottime_ns,
        deadline_state=OneShotDeadlineStateV1.BEFORE_DEADLINE, started_at=task.created_at,
        completed_at=task.created_at, observed_at=task.created_at, exit_code=0,
        producer_result_state=OneShotProducerResultStateV1.ABSENT,
    )
    final = replace(observation,
        deadline_state=OneShotDeadlineStateV1.REACHED if ending == "deadline"
        else OneShotDeadlineStateV1.BEFORE_DEADLINE,
        producer_result_state=OneShotProducerResultStateV1.PRESENT if ending == "published"
        else OneShotProducerResultStateV1.INVALID if ending == "invalid" else OneShotProducerResultStateV1.ABSENT)
    observations = iter((observation, final))
    sleeps: list[float] = []

    async def observe(task: OutboxTaskV1, *, state: _ClientBrokerTicketV1) -> _ClientObservationV1:
        if ending == "host_failed" and sleeps:
            raise LocalLauncherFailure("evaluation_execution_requires_reconciliation")
        return _ClientObservationV1(next(observations), None)

    async def sleep(seconds: float) -> None:
        sleeps.append(seconds)

    runtime = object.__new__(PosixOneShotTaskRuntimeV1)
    monkeypatch.setattr(runtime, "_observe_v1", observe)
    monkeypatch.setattr(runtime, "_sleeper", sleep, raising=False)
    state = object.__new__(_ClientBrokerTicketV1)
    pending = runtime._observe_until_terminal_v1(task, state=state)
    if ending == "host_failed":
        with pytest.raises(LocalLauncherFailure, match="evaluation_execution_requires_reconciliation"):
            asyncio.run(pending)
    else:
        result = asyncio.run(pending)
        assert result.observation is (observation if ending == "other_task" else final)
    assert sleeps == ([] if ending == "other_task" else [1.0])


@pytest.mark.parametrize("task_type,lifecycle,result_state,ready", [
    (OutboxTaskTypeV1.DELETION, OneShotContainerLifecycleV1.EXITED, OneShotProducerResultStateV1.ABSENT, True),
    (OutboxTaskTypeV1.DELETION, OneShotContainerLifecycleV1.RUNNING, OneShotProducerResultStateV1.ABSENT, False),
    (OutboxTaskTypeV1.DELETION, OneShotContainerLifecycleV1.CREATED, OneShotProducerResultStateV1.PRESENT, False),
    (OutboxTaskTypeV1.DELETION, OneShotContainerLifecycleV1.ABSENT, OneShotProducerResultStateV1.ABSENT, True),
    (OutboxTaskTypeV1.RELEASE_EVALUATION, OneShotContainerLifecycleV1.CREATED,
     OneShotProducerResultStateV1.ABSENT, False),
    (OutboxTaskTypeV1.RELEASE_EVALUATION, OneShotContainerLifecycleV1.CREATED,
     OneShotProducerResultStateV1.PRESENT, True),
])
@pytest.mark.parametrize("task_state", (OutboxTaskStateV1.RUNNING, OutboxTaskStateV1.RESULT_UNKNOWN))
def test_original_exit_or_expired_absence_allows_reconciliation_without_waiting_full_budget(
    monkeypatch: pytest.MonkeyPatch, task_type: OutboxTaskTypeV1, lifecycle: OneShotContainerLifecycleV1,
    result_state: OneShotProducerResultStateV1, ready: bool, task_state: OutboxTaskStateV1,
) -> None:
    """原退出或到期且已证不存在可对账；未到期 created 容器不能提前完成。"""
    from tests.unit.knowledge_base.governance._outbox_control_test_support import _task as outbox_task

    task = outbox_task(task_type=task_type, state=task_state)
    original = _task_input(task)
    observation = OneShotRuntimeObservationV1(
        dispatch_ref=one_shot_dispatch_ref_v1(task.outbox_ref, task.attempt_count, _sha("d")),
        task_code=task.task_type.value, outbox_ref=task.outbox_ref, attempt_count=task.attempt_count,
        container_id="1" * 64, producer_artifact_digest=_PRODUCER_DIGEST, producer_profile_digest=_sha("d"),
        candidate_lock_digest=original.candidate_lock_digest, version_manifest_digest=original.version_manifest_digest,
        input_digest=original.input_digest, container_lifecycle_state=lifecycle,
        database_claimed_at=original.database_claimed_at, host_boot_id=original.host_boot_id,
        preclaim_boottime_ns=original.preclaim_boottime_ns,
        started_boottime_ns=None if lifecycle is OneShotContainerLifecycleV1.CREATED else 1_500_000_000,
        profile_deadline_boottime_ns=original.profile_deadline_boottime_ns,
        deadline_state=(OneShotDeadlineStateV1.REACHED if lifecycle is OneShotContainerLifecycleV1.ABSENT
                        else OneShotDeadlineStateV1.BEFORE_DEADLINE),
        started_at=None if lifecycle is OneShotContainerLifecycleV1.CREATED else task.created_at,
        completed_at=task.created_at if lifecycle is OneShotContainerLifecycleV1.EXITED else None,
        observed_at=task.created_at,
        exit_code=0 if lifecycle is OneShotContainerLifecycleV1.EXITED else None, producer_result_state=result_state,
    )
    preflight = OneShotTaskPreflightV1(
        task_type=task.task_type, reconcile_only=True, sequence=1,
        profile_runtime_seconds=task_profile_runtime_seconds_v1(task.task_type),
        host_boot_id=None, preclaim_boottime_ns=None, profile_deadline_boottime_ns=None,
    )
    runtime = object.__new__(PosixOneShotTaskRuntimeV1)
    broker_result = OneShotPreflightResultV1(
        dispatch_ticket="a" * 43,
        task_code=task.task_type.value,
        dispatch_mode=OneShotDispatchModeV1.RECONCILE_ONLY,
        authenticated_peer_pid=1,
        next_sequence=preflight.sequence,
        producer_artifact_digest=_PRODUCER_DIGEST,
        producer_profile_digest=_sha("d"),
        task_result_profile_id=require_producer_result_profile_v1(
            task.task_type, task_input=task.payload_object()
        ).profile_id,
        candidate_lock_digest=_BASELINE.candidate_lock_digest,
        version_manifest_digest=_BASELINE.version_manifest_digest,
        profile_runtime_seconds=preflight.profile_runtime_seconds,
        host_boot_id=None,
        preclaim_boottime_ns=None,
        profile_deadline_boottime_ns=None,
    )
    state = _ClientBrokerTicketV1(preflight=preflight, broker_result=broker_result)
    runtime._tickets = {id(preflight): state}
    monkeypatch.setattr(runtime, "_require_client_ticket_v1", lambda _preflight: state)

    async def observe(_task: OutboxTaskV1, **_kwargs: object) -> _ClientObservationV1:
        return _ClientObservationV1(observation, None)

    monkeypatch.setattr(runtime, "_observe_v1", observe)
    bound = asyncio.run(runtime.bind_reconcile_candidate(task, preflight=preflight))
    assert (bound is not None) is ready
    if ready:
        assert isinstance(bound, OneShotTaskPreflightV1)
        assert bound.profile_deadline_boottime_ns == original.profile_deadline_boottime_ns
        assert state.preflight is bound and id(preflight) not in runtime._tickets
    else:
        assert state.preflight is preflight and id(preflight) in runtime._tickets


@pytest.mark.parametrize("mutation", ["attempt", "code", "digest", "extra"])
def test_failed_report_rejects_identity_and_free_text_before_observation(mutation: str) -> None:
    """失败陈述与成功结果记录拥有同一身份和摘要边界，任意字符串不得进入诊断。"""
    task = _task(reconcile_only=True)
    document = json.loads(_producer_result_record(task, {
        "attempt_count": 1, "phase": "execution", "failure_code": "worker_execution_failed",
    }))
    document["outcome"] = "failed"
    if mutation == "attempt":
        document["result"]["attempt_count"] = 2
    elif mutation == "code":
        document["result"]["failure_code"] = "secret-containing-exception"
    elif mutation == "extra":
        document["result"]["exception"] = "sensitive"
    document["record_digest"] = "sha256:" + sha256(canonical_json_bytes_v1({
        key: value for key, value in document.items() if key != "record_digest"
    })).hexdigest()
    if mutation == "digest":
        document["record_digest"] = _sha("0")
    port = _ObservationPort(_observation(task, _result()))
    with pytest.raises(ProducerResultVerificationError):
        verify_producer_result_record_v1(
            producer_result_bytes=canonical_json_bytes_v1(document), producer_exit_code=78,
            task=task, task_input=_task_input(task), version_baseline=_BASELINE,
            producer_artifact_digest=_PRODUCER_DIGEST, observation_port=port,
        )
    assert port.calls == 0


@pytest.mark.parametrize("mutation", ["identity", "digest"])
def test_unusable_qdrant_result_cannot_bypass_original_envelope(mutation: str) -> None:
    """只读对账不能借格式错误接受其他任务的结果或被改写的原结果记录。"""
    task = _task(writer_revoke=True, reconcile_only=True)
    result = {**_result(writer_revoke=True), "qdrant_record_count": 1}
    document = json.loads(_producer_result_record(task, result))
    if mutation == "identity":
        document["operation_ref"] = _OUTBOX_REF
        document["record_digest"] = "sha256:" + sha256(canonical_json_bytes_v1({
            key: value for key, value in document.items() if key != "record_digest"
        })).hexdigest()
    else:
        document["record_digest"] = _sha("0")
    port = _ObservationPort(_observation(task, _result(writer_revoke=True)))
    with pytest.raises(ProducerResultVerificationError):
        verify_producer_result_record_v1(
            producer_result_bytes=canonical_json_bytes_v1(document), producer_exit_code=0,
            task=task, task_input=_task_input(task), version_baseline=_BASELINE,
            producer_artifact_digest=_PRODUCER_DIGEST, observation_port=port,
        )
    assert port.calls == 0


def test_failed_report_sink_never_replaces_execution_error(monkeypatch: pytest.MonkeyPatch) -> None:
    """正式结果不可写时保留原异常；不借助 stderr 或第二文件声称业务终态。"""
    error = RuntimeError("original failure")
    def unavailable(_raw: bytes, *, observation: bool) -> None:
        assert observation is False
        raise OSError("result mount unavailable")
    monkeypatch.setattr(one_shot_files, "write_fixed_worker_record_v1", unavailable)
    with (
        pytest.raises(RuntimeError) as raised,
        one_shot_files.worker_result_writer_v1(
            task=_task_input(_task()), artifact_digest=_PRODUCER_DIGEST,
            result_profile_id="qdrant-control", observation_identity=None,
        ),
    ):
        raise error
    assert raised.value is error


@pytest.mark.parametrize("exit_code", (None, 0, 1))
def test_evaluation_receipt_requires_independent_exit_and_does_not_contain_quality_decision(
    exit_code: int | None,
) -> None:
    """真实宿主由显式观察替身替代；仅证明核验器绑定独立退出事实及持久化原回执。"""
    original = _task()
    task = OutboxTaskV1(outbox_ref=original.outbox_ref, space_ref=original.space_ref,
        operation_ref=original.operation_ref, task_type=OutboxTaskTypeV1.RELEASE_EVALUATION,
        payload={"evaluation_definition_digest": _sha("a"),
                 "reconciliation": original.payload_object()["reconciliation"]},
        payload_canonical_bytes=None, payload_digest=None, state=original.state,
        attempt_count=original.attempt_count, next_attempt_at=None, external_result_digest=None,
        created_at=original.created_at, completed_at=None)
    receipt = EvaluationExecutionReceiptV1(task.outbox_ref, _sha("b"), _sha("a"), _sha("c"), _sha("d"),
        "completed" if exit_code == 0 else "failed_infrastructure", exit_code, "clean", "isolated_test",
        None if exit_code is None else datetime(2026, 8, 30, 1, 1, tzinfo=UTC), datetime(2026, 8, 30, 1, 2, tzinfo=UTC),
        None if exit_code is None else EvaluationRunResourceObservationV1(1, 10, 0, 2, 1024, 1),
        "input_load" if exit_code is None else None if exit_code == 0 else "end_to_end_axis",
        "environment_mismatch" if exit_code is None else None if exit_code == 0 else "evaluation_process_crashed")
    raw = receipt.canonical_bytes()
    assert EvaluationExecutionReceiptV1.from_canonical_bytes(raw) == receipt
    result = {"run_ref": task.outbox_ref, "evaluation_definition_digest": receipt.definition_digest,
              "evaluation_target_identity_digest": receipt.target_identity_digest,
              "execution_receipt_digest": "sha256:" + sha256(raw).hexdigest()}
    observer = _ObservationPort(AuthoritativeTaskObservationV1(outbox_ref=task.outbox_ref,
        operation_ref=task.operation_ref, task_code=task.task_type.value,
        task_result_profile_id=require_producer_result_profile_v1(
            task.task_type, task_input=task.payload_object()
        ).profile_id,
        result_fields=result, verified_persistence_bytes=raw))
    producer_result_bytes = _producer_result_record(task, result)
    task_input = _task_input(task)

    def verify(producer_exit_code: int | None) -> OutboxTaskCompletionV1:
        return verify_producer_result_record_v1(
            producer_result_bytes=producer_result_bytes,
            producer_exit_code=producer_exit_code,
            task=task,
            task_input=task_input,
            version_baseline=_BASELINE,
            producer_artifact_digest=_PRODUCER_DIGEST,
            observation_port=observer,
        )

    verified = verify(exit_code)
    assert verified.terminal_state is OutboxTaskStateV1.SUCCEEDED and verified.verified_persistence_bytes == raw
    assert "decision" not in verified.verified_result_object() and b'"decision"' not in raw
    with pytest.raises(ProducerResultVerificationError, match="evaluation_execution_exit_mismatch"):
        verify(0 if exit_code is None else 1 - exit_code)


def test_qdrant_success_comes_from_exact_authoritative_readback() -> None:
    """验证 Qdrant 成功状态来自精确的权威回读。"""
    task = _task()
    result = _result()
    completion, port = _verify(task, producer_result=result)
    assert completion.terminal_state is OutboxTaskStateV1.SUCCEEDED
    assert completion.verified_result_object() == result
    assert port.calls == 1


def test_producer_result_cannot_override_authoritative_qdrant_state() -> None:
    """验证生产者声明不能覆盖不一致的 Qdrant 身份与授权状态。"""
    task = _task()
    producer = _result()
    authoritative = {**producer, "observed_postcondition_digest": _sha("e")}
    with pytest.raises(ProducerResultVerificationError, match="producer_result_result_not_independently_confirmed"):
        _verify(task, producer_result=producer, authoritative_result=authoritative)


def test_writer_revoke_requires_full_negative_credential_probe_result() -> None:
    """验证撤销写入凭据必须取得完整的否定权限探测结果。"""
    task = _task(writer_revoke=True)
    result = _result(writer_revoke=True)
    completion, _port = _verify(task, producer_result=result)
    assert completion.verified_result_object() == result

    weakened = {**result, "writer_credential_negative_probe_verified": False}
    with pytest.raises(ProducerResultVerificationError, match="producer_result_success_predicate_failed"):
        _verify(task, producer_result=weakened)


def test_producer_result_digest_and_task_input_are_rebound_before_readback() -> None:
    """验证回读前重新绑定生产者结果摘要与原任务输入。"""
    task = _task()
    result = _result()
    payload = bytearray(_producer_result_record(task, result))
    payload[-2] = ord("0") if payload[-2] != ord("0") else ord("1")
    port = _ObservationPort(_observation(task, result))
    with pytest.raises(ProducerResultVerificationError):
        verify_producer_result_record_v1(
        producer_exit_code=0,
            producer_result_bytes=bytes(payload),
            task=task,
            task_input=_task_input(task),
            version_baseline=_BASELINE,
            producer_artifact_digest=_PRODUCER_DIGEST,
            observation_port=port,
        )
    assert port.calls == 0
