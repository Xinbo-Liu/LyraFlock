"""SQL 已采用但清理前崩溃，或原容器删除后清理响应未知，均只读原终态重发原清理。"""

import asyncio
import os
from collections.abc import Mapping
from datetime import timedelta
from hashlib import sha256
from types import SimpleNamespace
from typing import cast

import pytest

from agent_contracts.knowledge.primitives import KnowledgeContractError, canonical_json_bytes_v1
from knowledge_base.adapters.execution import one_shot_runtime as runtime_adapter
from knowledge_base.adapters.execution.one_shot_runtime import (
    PosixOneShotTaskRuntimeV1,
    _ClientBrokerTicketV1,
    _ClientObservationV1,
)
from knowledge_base.adapters.governance.application_interruption import (
    require_application_interruption_v1,
    verify_one_shot_terminal_task_v1,
)
from knowledge_base.application.control.outbox_scheduler import InternalControlScheduler
from knowledge_base.domain.execution.local_launcher import (
    OneShotBrokerActionV1,
    OneShotContainerLifecycleV1,
    OneShotDeadlineStateV1,
    OneShotProducerResultStateV1,
    OneShotRuntimeObservationV1,
    OneShotTaskInputV1,
    one_shot_dispatch_ref_v1,
)
from knowledge_base.domain.governance.control import (
    InternalControlCommandV1,
    InternalDueTaskSetV1,
    InternalScheduledInvocationV1,
)
from knowledge_base.domain.governance.deletion_claim import DeletionClaimInspectionV1
from knowledge_base.domain.governance.outbox import OutboxTaskStateV1, OutboxTaskTypeV1, OutboxTaskV1
from knowledge_base.ports.outbox import OneShotTaskPreflightV1, TaskDiagnosticPreflightV1
from tests.unit.host_runtime.knowledge_base.governance import _application_deletion_result_test_support as app
from tests.unit.host_runtime.knowledge_base.governance._application_maintenance_window_test_support import _input
from tests.unit.knowledge_base.execution import _producer_result_verification_test_support as producer
from tests.unit.knowledge_base.governance import _outbox_control_test_support as scheduler


def _interruption(original: OneShotTaskInputV1, *, early: bool = False) -> dict[str, object]:
    """终止记录明确区分原截止和实际非零退出；不使用物理删除成功字段。"""
    return {
        "terminated_incomplete": True,
        "reconcile_only": True,
        "termination_kind": "producer_failed" if early else "deadline_exhausted",
        "producer_exit_code": 78 if early else None,
        "outbox_ref": original.outbox_ref,
        "obligation_ref": original.task_input_object()["obligation_ref"],
        "task_input_digest": original.input_digest,
        "host_boot_id": original.host_boot_id,
        "producer_container_id": "a" * 64,
        "backend_container_id": "b" * 64,
        "gateway_container_id": "c" * 64,
        "application_installation_digest": "sha256:" + "d" * 64,
        "backend_state": "running" if early else "exited",
        "gateway_state": "exited",
        "elapsed_boottime_ns": str((1 if early else 300) * 1_000_000_000),
        "observed_at": (original.database_claimed_at + timedelta(seconds=1 if early else 300)).strftime(
            "%Y-%m-%dT%H:%M:%S.%fZ",
        ),
    }


@pytest.mark.parametrize("proof_complete", (False, True))
def test_absent_application_producer_needs_original_interruption_proof_before_retry(
    monkeypatch: pytest.MonkeyPatch, proof_complete: bool,
) -> None:
    """原 CID 不存在且已超期仍不能直接成功；完整终止证明才产生可重试失败。"""

    task, original = app._task(), _input()
    profile_digest = producer._sha("d")
    observation = OneShotRuntimeObservationV1(
        dispatch_ref=one_shot_dispatch_ref_v1(task.outbox_ref, task.attempt_count, profile_digest),
        task_code=task.task_type.value, outbox_ref=task.outbox_ref, attempt_count=task.attempt_count,
        container_id="a" * 64, producer_artifact_digest=producer._PRODUCER_DIGEST,
        producer_profile_digest=profile_digest,
        candidate_lock_digest=original.candidate_lock_digest,
        version_manifest_digest=original.version_manifest_digest, input_digest=original.input_digest,
        container_lifecycle_state=OneShotContainerLifecycleV1.ABSENT,
        database_claimed_at=original.database_claimed_at, host_boot_id=original.host_boot_id,
        preclaim_boottime_ns=original.preclaim_boottime_ns, started_boottime_ns=None,
        profile_deadline_boottime_ns=original.profile_deadline_boottime_ns,
        deadline_state=OneShotDeadlineStateV1.REACHED,
        started_at=None, completed_at=None, exit_code=None,
        producer_result_state=OneShotProducerResultStateV1.ABSENT,
        observed_at=original.database_claimed_at + timedelta(seconds=301),
    )
    record = canonical_json_bytes_v1(_interruption(original))
    descriptor = os.open(os.devnull, os.O_RDONLY) if proof_complete else None
    acknowledgements: list[bool] = []
    requests: list[tuple[OneShotBrokerActionV1, dict[str, object]]] = []

    def request(action: OneShotBrokerActionV1, arguments: dict[str, object]) -> object:
        requests.append((action, arguments))
        return object()

    runtime = object.__new__(PosixOneShotTaskRuntimeV1)
    monkeypatch.setattr(runtime, "_transport", SimpleNamespace(
        exchange=lambda _request: SimpleNamespace(
            result=(
                {"termination_verified": True, "record_digest": "sha256:" + sha256(record).hexdigest()}
                if proof_complete else {"termination_verified": False}
            ),
            response_descriptor_fd=descriptor,
        ),
        acknowledge_response_descriptor=lambda: acknowledgements.append(True),
    ), raising=False)
    monkeypatch.setattr(runtime, "_result_consumer", SimpleNamespace(
        consume=lambda *_args, **_kwargs: pytest.fail("未证明清退，不得消费成功结果"),
    ), raising=False)
    monkeypatch.setattr(runtime, "_new_request_v1", request)
    monkeypatch.setattr(runtime, "_advance_sequence_v1", lambda _request: None)
    monkeypatch.setattr(runtime_adapter, "_read_sealed_observation_v1", lambda _fd: record)
    # 故障注入替身：清退分支只读取派发票据，其他票据字段在此路径中不得被消费。
    state = cast(_ClientBrokerTicketV1, SimpleNamespace(
        broker_result=SimpleNamespace(dispatch_ticket="A" * 43),
    ))

    completion = asyncio.run(runtime._consume_observation_v1(  # noqa: SLF001
        task, task_input=original, observed=_ClientObservationV1(observation, None), state=state,
    ))

    assert requests == [(OneShotBrokerActionV1.OBSERVE_APPLICATION_INTERRUPTION, {
        "dispatch_ticket": "A" * 43,
        "outbox_ref": original.outbox_ref,
        "attempt_count": original.attempt_count,
    })]
    assert completion.terminal_state is (OutboxTaskStateV1.FAILED if proof_complete
                                         else OutboxTaskStateV1.RESULT_UNKNOWN)
    assert completion.verified_result_object() == (_interruption(original) if proof_complete else {})
    assert acknowledgements == ([True] if proof_complete else [])
    if descriptor is not None:
        with pytest.raises(OSError):
            os.fstat(descriptor)


def _terminal(original: OneShotTaskInputV1, *, attempt: int = 1, failed: bool = False) -> OutboxTaskV1:
    """使用与实际 PostgreSQL 完成函数相同的追加结果及原 claimed_at 形状。"""
    access = original.task_code == OutboxTaskTypeV1.ACCESS_CHANGE_PUBLISH.value
    payload_bytes = canonical_json_bytes_v1(original.task_input_object()) if access else None
    payload_digest = sha256(payload_bytes).digest() if payload_bytes is not None else None
    result = (scheduler._access_server_result(payload_digest) if payload_digest is not None
              else _interruption(original) if failed else app._result().to_object())
    return OutboxTaskV1(
        outbox_ref=original.outbox_ref,
        space_ref=str(original.task_input_object().get("space_ref", scheduler._SPACE_REF)),
        operation_ref=original.operation_ref,
        task_type=OutboxTaskTypeV1(original.task_code),
        state=OutboxTaskStateV1.FAILED if failed else OutboxTaskStateV1.SUCCEEDED,
        attempt_count=attempt,
        payload={
            **original.task_input_object(),
            "server_verified_result": result,
            "reconciliation": {"claimed_at": original.database_claimed_at.isoformat(), "reconcile_only": True},
        },
        payload_canonical_bytes=payload_bytes,
        payload_digest=payload_digest,
        next_attempt_at=original.database_claimed_at + timedelta(seconds=360) if failed else None,
        external_result_digest=sha256(canonical_json_bytes_v1(result)).digest(),
        created_at=original.database_claimed_at,
        completed_at=original.database_claimed_at + timedelta(seconds=301),
    )


@pytest.mark.parametrize("kind", (
    "application", "kb-qdrant-control-once", "kb-deletion-once", "kb-access-change-publish-once",
))
@pytest.mark.parametrize("point", ("before_first_cleanup", "cleanup_response_unknown", "attempt_changed"))
def test_terminal_adoption_gap_recovers_only_original_attempt_without_reclaim(point: str, kind: str) -> None:
    """原终态已提交后，首次清理前或资源删除后响应未知均保留恢复上下文；尝试变化拒绝清理。"""
    original = (_input() if kind == "application"
                else producer._task_input(scheduler._task(task_type=OutboxTaskTypeV1(kind))))
    terminal = _terminal(original, attempt=2 if point == "attempt_changed" else 1)
    trace: list[str] = []

    class Repository(scheduler._Repository):
        async def read_terminal(self, supplied: OneShotTaskInputV1) -> OutboxTaskV1 | None:
            assert supplied.canonical_bytes == original.canonical_bytes
            trace.append("postgres_terminal_read")
            verify_one_shot_terminal_task_v1(terminal, supplied)
            return terminal

    class Runtime(scheduler._Runtime):
        owner_present = True
        producer_present = point != "cleanup_response_unknown"
        cleanup_unknown = point == "cleanup_response_unknown"

        async def inspect_task_residual(self, *, preflight: OneShotTaskPreflightV1) -> OneShotTaskInputV1 | None:
            assert preflight.reconcile_only and preflight.task_type.value == original.task_code
            trace.append("original_owner_read")
            return original if self.owner_present else None

        async def finalize_preflight(
            self,
            preflight: OneShotTaskPreflightV1 | TaskDiagnosticPreflightV1,
            *,
            task: OutboxTaskV1 | None,
            result_persisted: bool,
            result_adopted: bool,
        ) -> None:
            if result_adopted:
                assert task is terminal and result_persisted
                verify_one_shot_terminal_task_v1(task, original)
                trace.append("cleanup_original_attempt")
                self.producer_present = False
                if self.cleanup_unknown:
                    self.cleanup_unknown = False
                    raise OSError("cleanup response unknown")
                self.owner_present = False

    repository, runtime = Repository(), Runtime()

    def due() -> object:
        return asyncio.run(
            InternalControlScheduler(repository, runtime).run_fixed_due_command(
                InternalScheduledInvocationV1(
                    InternalControlCommandV1.ACCESS_CHANGE_PUBLISH_DUE
                    if kind == "kb-access-change-publish-once" else InternalControlCommandV1.RUN_DUE,
                    task_set=None if kind == "kb-access-change-publish-once" else (
                        InternalDueTaskSetV1.QDRANT_CONTROL
                        if kind == "kb-qdrant-control-once" else InternalDueTaskSetV1.DELETION
                    ),
                ),
                caller_uid=10034 if kind == "kb-qdrant-control-once" else 0,
            )
        )

    if point == "attempt_changed":
        with pytest.raises(KnowledgeContractError, match="terminal_task_identity"):
            due()
        assert runtime.owner_present and "cleanup_original_attempt" not in trace
    else:
        if point == "cleanup_response_unknown":
            with pytest.raises(OSError, match="cleanup response unknown"):
                due()
            assert runtime.owner_present and not runtime.producer_present
        due()
        assert not runtime.owner_present and not runtime.producer_present
        assert trace.index("postgres_terminal_read") < trace.index("cleanup_original_attempt")
    assert repository.completions == [] and runtime.execute_calls == [] and runtime.reconcile_calls == []
    assert all(action.value != "claim_inspected" for action, _ in repository.claim_calls)


@pytest.mark.parametrize("early", (False, True))
def test_interruption_accepts_timeout_or_actual_nonzero_failure_but_not_unproven_reason(early: bool) -> None:
    """早失败必须原非零退出，超时必须原截止；二者都不能冒用 effect_absent。"""
    original = _input()
    result = _interruption(original, early=early)
    require_application_interruption_v1(result, original)
    verify_one_shot_terminal_task_v1(_terminal(original, failed=True), original)
    if early:
        result["producer_exit_code"] = 0
    else:
        result["observed_at"] = original.database_claimed_at.isoformat(timespec="microseconds").replace("+00:00", "Z")
        result["elapsed_boottime_ns"] = "299999999999"
    with pytest.raises(KnowledgeContractError):
        require_application_interruption_v1(result, original)


def test_interruption_accepts_native_and_docker_identities_without_mixing() -> None:
    """原生与容器的实际终止证明都有效，混合字段不能冒充任一运行形态。"""

    original = _input()
    docker = _interruption(original)
    native = {key: value for key, value in docker.items()
              if key not in {"backend_container_id", "gateway_container_id"}}
    native.update({
        "backend_service_unit": "lyraflock-kb.service",
        "gateway_service_unit": "lyraflock-kb-gateway.service",
        "backend_invocation_id": "1" * 32,
        "gateway_invocation_id": "2" * 32,
    })
    for result in (docker, native):
        require_application_interruption_v1(result, original)

    mixed = {**native, "backend_container_id": "b" * 64}
    with pytest.raises(KnowledgeContractError, match="application_termination_identity_invalid"):
        require_application_interruption_v1(mixed, original)


@pytest.mark.parametrize("elapsed", ("0300000000000", "-1", "300000000000.0", "18446744073709551616", 300000000000))
def test_interruption_rejects_noncanonical_or_unbounded_boottime(elapsed: object) -> None:
    """终止单调观察只接受 uint64 范围的 ASCII 十进制字符串，不能经 JSON 数字舍入。"""
    original = _input()
    result = _interruption(original)
    result["elapsed_boottime_ns"] = elapsed
    with pytest.raises(KnowledgeContractError, match="boottime_invalid"):
        require_application_interruption_v1(result, original)


def _changed(
    task: OutboxTaskV1,
    *,
    payload: Mapping[str, object] | None = None,
    state: OutboxTaskStateV1 | None = None,
    attempt: int | None = None,
    digest: bytes | None = None,
) -> OutboxTaskV1:
    """通过原构造器重建数据库十三列，避免对派生 claimed_at 字段使用 dataclass replace。"""
    running = state is OutboxTaskStateV1.RUNNING
    return OutboxTaskV1(
        outbox_ref=task.outbox_ref,
        space_ref=task.space_ref,
        operation_ref=task.operation_ref,
        task_type=task.task_type,
        payload=task.payload_object() if payload is None else payload,
        payload_canonical_bytes=None,
        payload_digest=None,
        state=task.state if state is None else state,
        attempt_count=task.attempt_count if attempt is None else attempt,
        created_at=task.created_at,
        completed_at=None if running else task.completed_at,
        next_attempt_at=None if running else task.next_attempt_at,
        external_result_digest=None if running else task.external_result_digest if digest is None else digest,
    )



def test_terminal_cleanup_rechecks_host_identity_even_with_matching_result_digest() -> None:
    """结果摘要匹配不补齐缺失宿主证明，终态清理仍拒绝身份不完整的中断记录。"""
    original = _input()
    terminal = _terminal(original, failed=True)
    payload = terminal.payload_object()
    result = _interruption(original)
    del result["backend_container_id"]
    payload["server_verified_result"] = result
    changed = _changed(terminal, payload=payload, digest=sha256(canonical_json_bytes_v1(result)).digest())
    with pytest.raises(KnowledgeContractError, match="application_termination_identity_invalid"):
        verify_one_shot_terminal_task_v1(changed, original)


def test_retry_retires_only_bound_partial_failure_and_preserves_business_identity() -> None:
    """原失败结果留在旧 attempt；下一真实领取去除该结果仍须保持所有业务字段和义务相等。"""
    original = _input()
    terminal = _terminal(original, failed=True)
    with pytest.raises(KnowledgeContractError, match="result_digest_mismatch"):
        verify_one_shot_terminal_task_v1(_changed(terminal, digest=b"x" * 32), original)
    payload = terminal.payload_object()
    governance = payload["server_governance_context"]
    assert isinstance(governance, dict)
    payload["server_claim_context"] = {
        **{
            name: governance[name]
            for name in (
                "schema_version",
                "space_ref",
                "obligation_ref",
                "trigger_object_kind",
                "trigger_object_ref",
                "target_kind",
                "target_ref",
            )
        },
        "operation_ref": original.operation_ref,
    }
    candidate = _changed(terminal, payload=payload)
    claimed_payload = {
        key: value
        for key, value in payload.items()
        if key
        not in {
            "server_verified_result",
            "server_claim_context",
            "reconciliation",
        }
    }
    claimed_payload["reconciliation"] = {
        "claimed_at": (original.database_claimed_at + timedelta(seconds=361)).isoformat()
    }
    claimed = _changed(candidate, state=OutboxTaskStateV1.RUNNING, attempt=2, payload=claimed_payload)
    inspection = DeletionClaimInspectionV1.from_task(candidate)
    inspection.require_claimed_task(claimed)
    with pytest.raises(ValueError, match="deletion_claim_changed"):
        inspection.require_claimed_task(_changed(claimed, payload={**claimed_payload, "unregistered_business": "new"}))
    old_result = payload["server_verified_result"]
    assert isinstance(old_result, dict)
    unbound = _changed(
        candidate, payload={**payload, "server_verified_result": {**old_result, "obligation_ref": original.outbox_ref}}
    )
    with pytest.raises(ValueError, match="deletion_claim_changed"):
        DeletionClaimInspectionV1.from_task(unbound).require_claimed_task(claimed)
