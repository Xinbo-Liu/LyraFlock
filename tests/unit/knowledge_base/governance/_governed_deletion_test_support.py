"""共享受管删除任务与原尝试绑定构造器。"""

from dataclasses import asdict
from datetime import UTC, datetime

from knowledge_base.domain.execution.local_launcher import OneShotTaskInputV1
from knowledge_base.domain.governance.governed_deletion import (
    GovernedContentDeletionBindingV1,
)

_SPACE = "01900000-0000-7000-8000-000000000001"

_VERSION = "01900000-0000-7000-8000-000000000002"

_ATTEMPT = "01900000-0000-7000-8000-000000000003"

_OPERATION = "01900000-0000-7000-8000-000000000004"

_DIGEST = "sha256:" + "ab" * 32


def _binding() -> GovernedContentDeletionBindingV1:
    """构造仅绑定一个已受理版本删除义务的领域输入。"""
    return GovernedContentDeletionBindingV1(
        space_ref=_SPACE,
        obligation_ref="01900000-0000-7000-8000-000000000005",
        governance_operation_ref=_OPERATION,
        trigger_object_kind="knowledge_version",
        trigger_object_ref=_VERSION,
        target_kind="evidence_content",
        target_ref=f"{_VERSION}|{_ATTEMPT}|{_DIGEST}",
        effect_kind="version_delete_accepted",
        effect_ref=_OPERATION,
        effect_digest="sha256:" + "cd" * 32,
        effect_revision=2,
    )


def _task(
    binding: GovernedContentDeletionBindingV1,
    *,
    task_payload: dict[str, object] | None = None,
    operation_ref: str | None = None,
) -> OneShotTaskInputV1:
    """治理载荷保持原五字段，并增加独立领取上下文。"""
    return OneShotTaskInputV1(
        outbox_ref="01900000-0000-7000-8000-000000000006",
        operation_ref=binding.governance_operation_ref if operation_ref is None else operation_ref,
        task_code="kb-deletion-once",
        attempt_count=1,
        database_claimed_at=datetime(2026, 9, 8, tzinfo=UTC),
        candidate_lock_digest="sha256:" + "de" * 32,
        version_manifest_digest="sha256:" + "ef" * 32,
        host_boot_id="75d73d2f-7d57-4cb1-9afa-9c3be4bfbe1d",
        preclaim_boottime_ns=1,
        profile_deadline_boottime_ns=7_200_000_000_001,
        task_input=task_payload
        if task_payload is not None
        else {
            "space_ref": binding.space_ref,
            "obligation_ref": binding.obligation_ref,
            "target_kind": binding.target_kind,
            "target_ref": binding.target_ref,
            "due_at": "2026-09-08T00:00:00.000000Z",
            "server_governance_context": {
                "schema_version": 1,
                **{key: value for key, value in asdict(binding).items() if key != "cas_slot" or value is not None},
            },
        },
    )
