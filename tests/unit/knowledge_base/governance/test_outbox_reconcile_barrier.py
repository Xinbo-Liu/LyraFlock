"""固定调度在未知对账结果后停止本轮派发，并在后续确定终态后恢复待办。"""

from __future__ import annotations

import asyncio
from unittest.mock import AsyncMock

import pytest

from knowledge_base.application.control.outbox_scheduler import InternalControlScheduler
from knowledge_base.domain.governance.control import (
    InternalControlCommandV1,
    InternalDueTaskSetV1,
    InternalScheduledInvocationV1,
)
from knowledge_base.domain.governance.outbox import (
    OutboxClaimActionV1,
    OutboxTaskCompletionV1,
    OutboxTaskStateV1,
)
from tests.unit.knowledge_base.governance._outbox_control_test_support import (
    _Repository,
    _Runtime,
    _task,
)

_NEXT_OUTBOX_REF = "018f0a12-3457-7abc-8123-456789abcdef"


@pytest.mark.parametrize("task_set", tuple(InternalDueTaskSetV1))
@pytest.mark.parametrize("reconcile_raises", (False, True), ids=("unknown", "observation-error"))
def test_unknown_reconcile_blocks_normal_profile_and_preserves_pending_task(
    task_set: InternalDueTaskSetV1,
    reconcile_raises: bool,
) -> None:
    """宿主没有残留也必须止于本轮 unknown，不能靠空普通队列掩盖越过阻断点。"""
    kind = task_set.task_type
    repository = _Repository()
    candidate = _task(task_type=kind, state=OutboxTaskStateV1.RESULT_UNKNOWN)
    claimed = _task(task_type=kind, reconcile_only=True)
    pending = _task(task_type=kind, outbox_ref=_NEXT_OUTBOX_REF)
    repository.inspect_results[kind] = [candidate]
    repository.reconcile_claims[kind] = [claimed]
    repository.claims[(OutboxClaimActionV1.CLAIM_NEXT, kind)] = [pending]
    runtime = _Runtime(
        reconcile_error=RuntimeError("observation unavailable") if reconcile_raises else None,
        reconcile_result=OutboxTaskCompletionV1.still_unknown(),
    )

    result = asyncio.run(InternalControlScheduler(repository, runtime).run_fixed_due_command(
        InternalScheduledInvocationV1(InternalControlCommandV1.RUN_DUE, task_set=task_set),
        caller_uid=10034 if task_set is InternalDueTaskSetV1.QDRANT_CONTROL else 0,
    ))

    assert result.processed_count == 1
    assert runtime.reconcile_calls == [claimed]
    assert runtime.execute_calls == []
    assert runtime.profile_calls == [(kind, True), (kind, True)]
    assert repository.claim_calls == [
        (OutboxClaimActionV1.INSPECT_RECONCILE_DUE, kind),
        (OutboxClaimActionV1.RECONCILE_NEXT, kind),
    ]
    assert repository.claims[(OutboxClaimActionV1.CLAIM_NEXT, kind)] == [pending]
    assert repository.scan_calls == []
    assert len(repository.completions) == 1
    assert repository.completions[0][0] is claimed
    assert repository.completions[0][1].terminal_state is OutboxTaskStateV1.RESULT_UNKNOWN
    assert runtime.finalize_calls[-1][1:] == (claimed, True, False)


@pytest.mark.parametrize("task_set", tuple(InternalDueTaskSetV1))
def test_next_round_resolves_prior_result_before_consuming_preserved_pending_task(
    task_set: InternalDueTaskSetV1,
) -> None:
    """unknown 不是永久停机；下一轮只读采用原尝试后再领取先前未消费的待办。"""
    kind = task_set.task_type
    repository = _Repository()
    candidate = _task(task_type=kind, state=OutboxTaskStateV1.RESULT_UNKNOWN)
    claimed = _task(task_type=kind, reconcile_only=True)
    pending = _task(task_type=kind, outbox_ref=_NEXT_OUTBOX_REF)
    repository.inspect_results[kind] = [candidate, candidate, None]
    repository.reconcile_claims[kind] = [claimed, claimed]
    repository.claims[(OutboxClaimActionV1.CLAIM_NEXT, kind)] = [pending]
    invocation = InternalScheduledInvocationV1(InternalControlCommandV1.RUN_DUE, task_set=task_set)
    caller_uid = 10034 if task_set is InternalDueTaskSetV1.QDRANT_CONTROL else 0
    first_runtime = _Runtime(reconcile_result=OutboxTaskCompletionV1.still_unknown())

    first = asyncio.run(InternalControlScheduler(repository, first_runtime).run_fixed_due_command(
        invocation, caller_uid=caller_uid,
    ))
    assert first.processed_count == 1
    assert repository.claims[(OutboxClaimActionV1.CLAIM_NEXT, kind)] == [pending]

    next_runtime = _Runtime()
    second = asyncio.run(InternalControlScheduler(repository, next_runtime).run_fixed_due_command(
        invocation, caller_uid=caller_uid,
    ))

    assert second.processed_count == 2
    assert next_runtime.reconcile_calls == [claimed]
    assert next_runtime.execute_calls == [pending]
    assert [task for task, _completion in repository.completions] == [claimed, claimed, pending]
    assert [completion.terminal_state for _task_value, completion in repository.completions] == [
        OutboxTaskStateV1.RESULT_UNKNOWN,
        OutboxTaskStateV1.SUCCEEDED,
        OutboxTaskStateV1.SUCCEEDED,
    ]
    assert repository.claims[(OutboxClaimActionV1.CLAIM_NEXT, kind)] == []
    assert next_runtime.finalize_calls[1][1:] == (claimed, True, True)


@pytest.mark.parametrize("task_set", tuple(InternalDueTaskSetV1))
@pytest.mark.parametrize("has_candidate", (False, True), ids=("no-candidate", "not-ready-for-reconciliation"))
def test_no_adopted_unknown_result_does_not_block_normal_work(
    task_set: InternalDueTaskSetV1,
    has_candidate: bool,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """没有残留且未进入结果采用的观察不等于对账 unknown，正常队列仍可继续。"""
    kind = task_set.task_type
    repository = _Repository()
    runtime = _Runtime()
    candidate = _task(task_type=kind, state=OutboxTaskStateV1.RESULT_UNKNOWN)
    repository.inspect_results[kind] = [candidate if has_candidate else None]
    pending = _task(task_type=kind, outbox_ref=_NEXT_OUTBOX_REF)
    repository.claims[(OutboxClaimActionV1.CLAIM_NEXT, kind)] = [pending]
    binding = AsyncMock(return_value=None)
    monkeypatch.setattr(runtime, "bind_reconcile_candidate", binding)

    result = asyncio.run(InternalControlScheduler(repository, runtime).run_fixed_due_command(
        InternalScheduledInvocationV1(InternalControlCommandV1.RUN_DUE, task_set=task_set),
        caller_uid=10034 if task_set is InternalDueTaskSetV1.QDRANT_CONTROL else 0,
    ))

    assert result.processed_count == 1
    assert runtime.reconcile_calls == []
    assert runtime.execute_calls == [pending]
    assert binding.await_count == int(has_candidate)
    assert (OutboxClaimActionV1.RECONCILE_NEXT, kind) not in repository.claim_calls
    assert [task for task, _completion in repository.completions] == [pending]


@pytest.mark.parametrize("task_set", tuple(InternalDueTaskSetV1))
def test_unresolved_host_residual_still_blocks_normal_work_without_due_candidate(
    task_set: InternalDueTaskSetV1,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """对账没有产出新记录时，不得丢失既有宿主残留的阻断语义。"""
    kind = task_set.task_type
    repository, runtime = _Repository(), _Runtime()
    residual = _task(task_type=kind)
    read_terminal = AsyncMock(return_value=None)
    monkeypatch.setattr(runtime, "inspect_task_residual", AsyncMock(return_value=residual))
    monkeypatch.setattr(repository, "read_terminal", read_terminal)
    pending = _task(task_type=kind, outbox_ref=_NEXT_OUTBOX_REF)
    repository.claims[(OutboxClaimActionV1.CLAIM_NEXT, kind)] = [pending]

    result = asyncio.run(InternalControlScheduler(repository, runtime).run_fixed_due_command(
        InternalScheduledInvocationV1(InternalControlCommandV1.RUN_DUE, task_set=task_set),
        caller_uid=10034 if task_set is InternalDueTaskSetV1.QDRANT_CONTROL else 0,
    ))

    read_terminal.assert_awaited_once_with(residual)
    assert result.related_operation_refs == (residual.operation_ref,)
    assert result.processed_count == 0
    assert runtime.execute_calls == []
    assert runtime.profile_calls == [(kind, True)]
    assert repository.claims[(OutboxClaimActionV1.CLAIM_NEXT, kind)] == [pending]


@pytest.mark.parametrize("reconcile_raises", (False, True), ids=("unknown", "observation-error"))
def test_access_publication_uses_the_same_unknown_result_barrier(reconcile_raises: bool) -> None:
    """共享收口不能改变访问发布已有的先对账、未知即停止且不扫描到期数据的行为。"""
    repository = _Repository()
    candidate = _task(state=OutboxTaskStateV1.RESULT_UNKNOWN)
    claimed = _task(reconcile_only=True)
    kind = claimed.task_type
    pending = _task(outbox_ref=_NEXT_OUTBOX_REF)
    repository.inspect_results[kind] = [candidate]
    repository.reconcile_claims[kind] = [claimed]
    repository.claims[(OutboxClaimActionV1.CLAIM_NEXT, kind)] = [pending]
    runtime = _Runtime(
        reconcile_error=RuntimeError("observation unavailable") if reconcile_raises else None,
        reconcile_result=OutboxTaskCompletionV1.still_unknown(),
    )

    result = asyncio.run(InternalControlScheduler(repository, runtime).run_fixed_due_command(
        InternalScheduledInvocationV1(InternalControlCommandV1.ACCESS_CHANGE_PUBLISH_DUE), caller_uid=0,
    ))

    assert result.processed_count == 1
    assert runtime.reconcile_calls == [claimed]
    assert runtime.execute_calls == []
    assert runtime.profile_calls == [(kind, True), (kind, True)]
    assert repository.scan_calls == []
    assert repository.claims[(OutboxClaimActionV1.CLAIM_NEXT, kind)] == [pending]


def test_access_expiry_without_backup_does_not_require_task_runtime(monkeypatch: pytest.MonkeyPatch) -> None:
    """共享对账入口不应侵入尚未启用异机备份的本地到期扫描分支。"""
    repository, runtime = _Repository(), _Runtime()
    monkeypatch.setattr(repository, "requires_access_change_publication", AsyncMock(return_value=False))

    result = asyncio.run(InternalControlScheduler(repository, runtime).run_fixed_due_command(
        InternalScheduledInvocationV1(InternalControlCommandV1.ACCESS_CHANGE_PUBLISH_DUE), caller_uid=0,
    ))

    assert result.processed_count == 0
    assert runtime.profile_calls == []
    assert repository.claim_calls == []
    assert len(repository.scan_calls) == 2
