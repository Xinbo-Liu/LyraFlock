"""共享应用删除任务与回读结果构造器。"""

from collections.abc import Mapping
from dataclasses import asdict
from datetime import UTC, datetime, timedelta

from agent_contracts.knowledge.maintenance import ApplicationPostgresDeletionResultV1
from app.application.conversation.knowledge_maintenance import ApplicationKnowledgeDeletionBindingV1
from knowledge_base.domain.governance.outbox import OutboxTaskStateV1, OutboxTaskTypeV1, OutboxTaskV1
from tests.unit.knowledge_base.execution import _producer_result_verification_test_support as fixtures

_NOW = datetime(2026, 8, 30, 1, 0, tzinfo=UTC)

def _binding() -> ApplicationKnowledgeDeletionBindingV1:
    """应用只持有实际 material 对象；operation UUID 继续单列原治理操作身份。"""
    return ApplicationKnowledgeDeletionBindingV1(
        fixtures._SPACE_REF, fixtures._ATTEMPT_REF, fixtures._OPERATION_REF, "operation",
        fixtures._OPERATION_REF, "grounded_answer", fixtures._OPERATION_REF, "committed_access_change",
        fixtures._WRITER_CREDENTIAL_REF, fixtures._sha("9"), 4, _NOW, "material", fixtures._SPACE_REF,
    )

def _task() -> OutboxTaskV1:
    """保留 SQL0005 的十五字段 context 与当前已领取原任务形状。"""
    binding = _binding()
    context = asdict(binding)
    context["effective_at"] = _NOW.isoformat(timespec="microseconds").replace("+00:00", "Z")
    return OutboxTaskV1(
        outbox_ref=fixtures._OUTBOX_REF, operation_ref=fixtures._OPERATION_REF, space_ref=fixtures._SPACE_REF,
        task_type=OutboxTaskTypeV1.DELETION, state=OutboxTaskStateV1.RUNNING, attempt_count=1,
        payload={
            "space_ref": binding.space_ref, "obligation_ref": binding.obligation_ref,
            "target_kind": binding.target_kind, "target_ref": binding.target_ref,
            "due_at": "2026-08-30T02:00:00.000000Z", "server_governance_context": context,
            "reconciliation": {"claimed_at": "2026-08-30T01:00:00.000000Z"},
        },
        payload_canonical_bytes=None, payload_digest=None, next_attempt_at=None, external_result_digest=None,
        created_at=_NOW, completed_at=None,
    )

def _result(*, offset: int = 1, changes: Mapping[str, object] | None = None) -> ApplicationPostgresDeletionResultV1:
    """用不同结束时刻构造满足原实际回读值合同的测试观察，不把它当运行证据。"""
    return ApplicationPostgresDeletionResultV1.from_observation({
        "deletion_obligation_ref": _binding().obligation_ref,
        "application_database_identity_digest": fixtures._sha("6"), "cleanup_revision": 4,
        "logical_record_inventory_digest": fixtures._sha("1"),
        "relation_rewrite_inventory_digest": fixtures._sha("2"),
        "physical_inventory_digest": fixtures._sha("3"),
        "wal_retired_through": "000000010000000000000001",
        "external_record_inventory_digest": fixtures._sha("7"),
        "new_backup_safe_after": _NOW + timedelta(seconds=offset),
        "completed_at": _NOW + timedelta(seconds=offset), **(changes or {}),
    })
