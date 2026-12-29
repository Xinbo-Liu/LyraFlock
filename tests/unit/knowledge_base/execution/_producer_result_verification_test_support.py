"""共享生产者结果核验的原尝试身份与结果构造器。"""

from __future__ import annotations

from collections.abc import Mapping
from hashlib import sha256

from agent_contracts.knowledge.primitives import canonical_json_bytes_v1
from knowledge_base.domain.execution.local_launcher import OneShotTaskInputV1
from knowledge_base.domain.execution.task_result import require_producer_result_profile_v1
from knowledge_base.domain.governance.outbox import (
    ONE_SHOT_CLEANUP_WINDOW_SECONDS_V1,
    OutboxTaskV1,
    task_profile_runtime_seconds_v1,
)
from tests.unit.knowledge_base._version_test_support import make_knowledge_contract_baseline

_OUTBOX_REF = "01890f47-9b6d-7cc2-98c4-dc0c0c07398f"

_OPERATION_REF = "01890f47-9b6d-7cc2-98c4-dc0c0c073990"

_SPACE_REF = "01890f47-9b6d-7cc2-98c4-dc0c0c073991"

_ATTEMPT_REF = "01890f47-9b6d-7cc2-98c4-dc0c0c073996"

_WRITER_CREDENTIAL_REF = "01890f47-9b6d-7cc2-98c4-dc0c0c073999"

_PRODUCER_DIGEST = "sha256:" + "a" * 64

_BASELINE = make_knowledge_contract_baseline(
    "sha256:" + "b" * 64,
    "sha256:" + "c" * 64,
)

def _sha(character: str) -> str:
    return "sha256:" + character * 64

def _task_input(task: OutboxTaskV1) -> OneShotTaskInputV1:
    assert task.database_claimed_at is not None
    payload = task.payload_object()
    return OneShotTaskInputV1(
        outbox_ref=task.outbox_ref,
        operation_ref=task.operation_ref,
        attempt_count=task.attempt_count,
        task_code=task.task_type.value,
        candidate_lock_digest=_BASELINE.candidate_lock_digest,
        version_manifest_digest=_BASELINE.version_manifest_digest,
        database_claimed_at=task.database_claimed_at,
        host_boot_id="75d73d2f-7d57-4cb1-9afa-9c3be4bfbe1d",
        preclaim_boottime_ns=1_000_000_000,
        profile_deadline_boottime_ns=(1 + task_profile_runtime_seconds_v1(task.task_type)
                                     + ONE_SHOT_CLEANUP_WINDOW_SECONDS_V1) * 1_000_000_000,
        task_input={key: value for key, value in payload.items() if key != "reconciliation"},
    )

def _producer_result_record(task: OutboxTaskV1, result: Mapping[str, object]) -> bytes:
    document: dict[str, object] = {
        "schema_version": 1,
        "outbox_ref": task.outbox_ref,
        "operation_ref": task.operation_ref,
        "task_code": task.task_type.value,
        "task_result_profile_id": require_producer_result_profile_v1(
            task.task_type, task_input=task.payload_object()
        ).profile_id,
        "candidate_lock_digest": _BASELINE.candidate_lock_digest,
        "version_manifest_digest": _BASELINE.version_manifest_digest,
        "input_digest": _task_input(task).input_digest,
        "producer_artifact_digest": _PRODUCER_DIGEST,
        "started_at": "2026-08-30T01:01:00.000000Z",
        "completed_at": "2026-08-30T01:02:00.000000Z",
        "outcome": "succeeded",
        "result": dict(result),
        "record_digest": "",
    }
    document["record_digest"] = (
        "sha256:"
        + sha256(
            canonical_json_bytes_v1({key: value for key, value in document.items() if key != "record_digest"})
        ).hexdigest()
    )
    return canonical_json_bytes_v1(document)
