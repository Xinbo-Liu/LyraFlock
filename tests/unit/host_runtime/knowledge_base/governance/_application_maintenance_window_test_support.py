"""共享应用维护窗口的一次性工作器输入。"""

from datetime import timedelta

from knowledge_base.domain.execution.local_launcher import OneShotTaskInputV1
from tests.unit.host_runtime.knowledge_base.governance import _application_deletion_result_test_support as application
from tests.unit.knowledge_base.execution import _producer_result_verification_test_support as fixtures


def _input(*, due_seconds: int = 3600) -> OneShotTaskInputV1:
    """沿实际十五字段治理载荷构造原 7200 秒父任务，不增加维护窗口密封字段。"""
    old = fixtures._task_input(application._task())
    payload = old.task_input_object()
    payload["due_at"] = (old.database_claimed_at + timedelta(seconds=due_seconds)).isoformat()
    return OneShotTaskInputV1(
        outbox_ref=old.outbox_ref, operation_ref=old.operation_ref, task_code=old.task_code,
        attempt_count=old.attempt_count, database_claimed_at=old.database_claimed_at,
        candidate_lock_digest=old.candidate_lock_digest, version_manifest_digest=old.version_manifest_digest,
        host_boot_id=old.host_boot_id, preclaim_boottime_ns=old.preclaim_boottime_ns,
        profile_deadline_boottime_ns=old.preclaim_boottime_ns + 7_200_000_000_000, task_input=payload,
    )
