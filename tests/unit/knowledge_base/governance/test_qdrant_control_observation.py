"""验证 Qdrant 独立观察使用同一 broker 序列且不会遗留 SCM_RIGHTS 所有权。"""

from __future__ import annotations

import json
import os
from datetime import UTC, datetime
from hashlib import sha256

import pytest

import knowledge_base.adapters.execution.one_shot_observation as adapter_module
from agent_contracts.knowledge.primitives import canonical_json_bytes_v1
from knowledge_base.adapters.execution.one_shot_observation import (
    BrokeredTaskObservationV1,
)
from knowledge_base.domain.execution.local_launcher import OneShotTaskInputV1
from knowledge_base.domain.execution.one_shot_observation import (
    OneShotTaskObservationContextV1,
)
from knowledge_base.domain.execution.task_observation import TaskObservationContractError
from knowledge_base.domain.governance.outbox import (
    OutboxTaskStateV1,
    OutboxTaskTypeV1,
    OutboxTaskV1,
)
from knowledge_base.ports.task_observation import (
    AuthoritativeObservationExchangeV1,
)

_OUTBOX_REF = "018f0a12-3457-7abc-8123-456789abcdef"
_OPERATION_REF = "018f0a12-3458-7abc-8123-456789abcdef"
_SPACE_REF = "018f0a12-3459-7abc-8123-456789abcdef"
_HOST_BOOT_ID = "75d73d2f-7d57-4cb1-9afa-9c3be4bfbe1d"
_DIGEST_A = "sha256:" + "a" * 64
_DIGEST_B = "sha256:" + "b" * 64
_DIGEST_C = "sha256:" + "c" * 64
_CLAIMED_AT = datetime(2026, 8, 30, 1, 0, tzinfo=UTC)
_RESULT_FIELDS = (
    "action_code",
    "observed_postcondition_digest",
    "requested_postcondition_matches",
    "target_ref",
)


class _Broker:
    """返回一个真实可关闭 FD，并记录收到 FD 后的唯一 ACK。"""

    def __init__(self, descriptor: int | None, *, response_mismatch: bool = False) -> None:
        self.descriptor = descriptor
        self.response_mismatch = response_mismatch
        self.acknowledgements = 0
        self.arguments: dict[str, object] | None = None

    def exchange_authoritative_observation(
        self,
        arguments: object,
    ) -> AuthoritativeObservationExchangeV1:
        assert isinstance(arguments, dict)
        self.arguments = dict(arguments)
        result = {**arguments, "record_digest": _DIGEST_C}
        if self.response_mismatch:
            result["operation_ref"] = _OUTBOX_REF
        return AuthoritativeObservationExchangeV1(
            result=result,
            observation_fd=self.descriptor,
        )

    def acknowledge_authoritative_observation(self) -> None:
        self.acknowledgements += 1


def _task_and_input() -> tuple[OutboxTaskV1, OneShotTaskInputV1]:
    payload = {
        "action_code": "collection_delete",
        "collection_ref": "kb_" + "1" * 32 + "_" + "2" * 32,
        "target_ref": "kb_" + "1" * 32 + "_" + "2" * 32,
    }
    task = OutboxTaskV1(
        outbox_ref=_OUTBOX_REF,
        space_ref=_SPACE_REF,
        operation_ref=_OPERATION_REF,
        task_type=OutboxTaskTypeV1.QDRANT_CONTROL,
        payload={
            **payload,
            "reconciliation": {"claimed_at": "2026-08-30T01:00:00.000000Z"},
        },
        payload_canonical_bytes=None,
        payload_digest=None,
        state=OutboxTaskStateV1.RUNNING,
        attempt_count=1,
        next_attempt_at=None,
        external_result_digest=None,
        created_at=_CLAIMED_AT,
        completed_at=None,
    )
    task_input = OneShotTaskInputV1(
        outbox_ref=_OUTBOX_REF,
        operation_ref=_OPERATION_REF,
        attempt_count=1,
        task_code=OutboxTaskTypeV1.QDRANT_CONTROL.value,
        candidate_lock_digest=_DIGEST_A,
        version_manifest_digest=_DIGEST_B,
        database_claimed_at=_CLAIMED_AT,
        host_boot_id=_HOST_BOOT_ID,
        preclaim_boottime_ns=1,
        profile_deadline_boottime_ns=2,
        task_input=payload,
    )
    return task, task_input


def _record(task: OutboxTaskV1, task_input: OneShotTaskInputV1) -> bytes:
    context = OneShotTaskObservationContextV1(
        task=task,
        task_input=task_input,
        producer_profile_digest=_DIGEST_C,
        task_result_profile_id="qdrant-control",
        result_field_names=_RESULT_FIELDS,
    )
    body: dict[str, object] = {
        "schema_version": 1,
        "outbox_ref": task.outbox_ref,
        "operation_ref": task.operation_ref,
        "attempt_count": task.attempt_count,
        "task_code": task.task_type.value,
        "task_input_digest": task_input.input_digest,
        "producer_profile_digest": _DIGEST_C,
        "task_result_profile_id": "qdrant-control",
        "result_fields": {
            "action_code": "collection_delete",
            "observed_postcondition_digest": _DIGEST_A,
            "requested_postcondition_matches": True,
            "target_ref": task.payload_object()["target_ref"],
        },
        "observed_at": "2026-08-30T01:00:01.000000Z",
    }
    body["record_digest"] = "sha256:" + sha256(canonical_json_bytes_v1(body)).hexdigest()
    raw = canonical_json_bytes_v1(body)
    context.parse_record(raw)
    return raw


@pytest.mark.parametrize(
    "failure_phase", ["response", "seal", "record", "digest", "response_attempt", "record_attempt"],
)
def test_received_observation_fd_is_closed_and_acknowledged_on_every_rejection(
    monkeypatch: pytest.MonkeyPatch,
    failure_phase: str,
) -> None:
    """response/seal/record/digest 任一拒绝仍须 close→ACK 恰一次。"""

    descriptor, writer = os.pipe()
    task, task_input = _task_and_input()
    record = _record(task, task_input)
    if failure_phase == "record_attempt":
        body = json.loads(record)
        body["attempt_count"] = True
        del body["record_digest"]
        body["record_digest"] = "sha256:" + sha256(canonical_json_bytes_v1(body)).hexdigest()
        record = canonical_json_bytes_v1(body)
    broker = _Broker(descriptor, response_mismatch=failure_phase == "response")
    if failure_phase == "seal":
        monkeypatch.setattr(
            adapter_module,
            "_read_sealed_observation_v1",
            lambda _descriptor: (_ for _ in ()).throw(OSError("bad seal")),
        )
    elif failure_phase == "record":
        monkeypatch.setattr(
            adapter_module,
            "_read_sealed_observation_v1",
            lambda _descriptor: b"{}",
        )
    else:
        monkeypatch.setattr(
            adapter_module,
            "_read_sealed_observation_v1",
            lambda _descriptor: record,
        )
    if failure_phase != "digest":
        record_digest = adapter_module._record_digest_v1(record)
        original_exchange = broker.exchange_authoritative_observation

        def exchange(arguments: object) -> AuthoritativeObservationExchangeV1:
            value = original_exchange(arguments)
            result = {**value.result, "record_digest": record_digest}
            if failure_phase == "response_attempt":
                result["attempt_count"] = True
            return AuthoritativeObservationExchangeV1(
                result=result,
                observation_fd=value.observation_fd,
            )

        # 故障注入替身：替换私有 broker 方法以模拟权威观察回执。
        broker.exchange_authoritative_observation = exchange  # type: ignore[method-assign]
    bound = BrokeredTaskObservationV1().bind_context(
        task=task,
        task_input=task_input,
        producer_profile_digest=_DIGEST_C,
        observation_broker=broker,
    )
    try:
        with pytest.raises(TaskObservationContractError):
            bound.read_authoritative_observation(
                task=task,
                task_result_profile_id="qdrant-control",
                result_field_names=_RESULT_FIELDS,
            )
        assert broker.acknowledgements == 1
        with pytest.raises(OSError):
            os.fstat(descriptor)
    finally:
        os.close(writer)


def test_missing_observation_fd_is_rejected_without_ack() -> None:
    """没有取得 SCM_RIGHTS 所有权时不得伪造 ACK。"""

    task, task_input = _task_and_input()
    broker = _Broker(None)
    bound = BrokeredTaskObservationV1().bind_context(
        task=task,
        task_input=task_input,
        producer_profile_digest=_DIGEST_C,
        observation_broker=broker,
    )
    with pytest.raises(TaskObservationContractError):
        bound.read_authoritative_observation(
            task=task,
            task_result_profile_id="qdrant-control",
            result_field_names=_RESULT_FIELDS,
        )
    assert broker.acknowledgements == 0
