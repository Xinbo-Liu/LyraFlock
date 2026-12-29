"""知识控制统一裁决接续阶段与原领取身份，宿主和工作台不复制规则。"""

from datetime import UTC, datetime, timedelta

import pytest

from knowledge_base.application.control.continuation import operation_continuation_plan_v1
from knowledge_base.domain.governance.control import (
    AdministrativeProcessingKindV1,
    OperationCommandTypeV1,
    OperationNextActionV1,
    OperationProgressPhaseV1,
    OperationProgressV1,
    OperationStateV1,
    OperationStatusDetailV1,
    OperationStatusV1,
)
from knowledge_base.domain.governance.operation_continuation import (
    OperationBackgroundActionV1,
    OperationProcessingActionV1,
)
from knowledge_base.domain.governance.outbox import OutboxTaskTypeV1

_REF = "0195b623-2a7e-7001-8000-000000000001"
_NOW = datetime(2026, 10, 9, tzinfo=UTC)


def _status(command: OperationCommandTypeV1, state: OperationStateV1,
            phase: OperationProgressPhaseV1, *, tasks: tuple[OutboxTaskTypeV1, ...] = (),
            reason: str | None = None, evaluation_run: str | None = None,
            next_action: OperationNextActionV1 = OperationNextActionV1.WAIT) -> OperationStatusV1:
    """只构造权威 DTO；计划不得据此推断宿主进程已经执行或完成。"""
    next_attempt = _NOW + timedelta(minutes=1) if phase is OperationProgressPhaseV1.WAITING_MAINTENANCE else None
    progress = OperationProgressV1(phase, True, next_action, next_attempt, reason, evaluation_run, tasks)
    completed = state in {OperationStateV1.SUCCEEDED, OperationStateV1.FAILED_RETRYABLE,
                          OperationStateV1.FAILED_TERMINAL}
    return OperationStatusV1(_REF, _REF, command, state, bytes(32) if completed else None,
        "task_failed" if state in {OperationStateV1.FAILED_RETRYABLE, OperationStateV1.FAILED_TERMINAL} else None,
        _NOW, _NOW if completed else None, OperationStatusDetailV1({"progress": progress.to_json_object()}), _NOW)


def test_evaluation_phase_observes_evaluation_without_restarting_build() -> None:
    """构建已进入评测时观察评测能力；等待评阅与预定退避不能重复唤醒。"""
    for phase in OperationProgressPhaseV1:
        plan = operation_continuation_plan_v1(_status(OperationCommandTypeV1.KNOWLEDGE_VERSION_BUILD,
            OperationStateV1.RUNNING, phase, evaluation_run=_REF))
        if phase in {OperationProgressPhaseV1.WAITING_REVIEW,
                     OperationProgressPhaseV1.WAITING_MAINTENANCE, OperationProgressPhaseV1.COMPLETED}:
            assert plan.actions == () and not plan.can_resume
        else:
            assert plan.actions == (OperationBackgroundActionV1(OutboxTaskTypeV1.RELEASE_EVALUATION),)


def test_unknown_cleanup_observes_its_actual_tasks_without_rebuilding() -> None:
    """结果未知的清理读取数据库任务类型，不因原命令是构建而重启处理器。"""
    plan = operation_continuation_plan_v1(_status(OperationCommandTypeV1.KNOWLEDGE_VERSION_BUILD,
        OperationStateV1.RESULT_UNKNOWN, OperationProgressPhaseV1.RESULT_UNKNOWN,
        tasks=(OutboxTaskTypeV1.DELETION, OutboxTaskTypeV1.QDRANT_CONTROL),
        next_action=OperationNextActionV1.RECONCILE))
    assert plan.can_resume and plan.actions == (
        OperationBackgroundActionV1(OutboxTaskTypeV1.QDRANT_CONTROL),
        OperationBackgroundActionV1(OutboxTaskTypeV1.DELETION),
    )


@pytest.mark.parametrize("claimed", [False, True])
def test_build_setup_and_original_processor_have_one_plan(claimed: bool) -> None:
    """观察计划保留未领取处理器与前置索引任务；实际启动按依赖收窄，已领取处理器不重复创建。"""
    plan = operation_continuation_plan_v1(_status(OperationCommandTypeV1.KNOWLEDGE_VERSION_BUILD,
        OperationStateV1.RUNNING, OperationProgressPhaseV1.RUNNING,
        tasks=(OutboxTaskTypeV1.QDRANT_CONTROL,), reason="build_worker_claimed" if claimed else None))
    maintenance = OperationBackgroundActionV1(OutboxTaskTypeV1.QDRANT_CONTROL)
    assert plan.actions == ((maintenance,) if claimed else (
        maintenance, OperationProcessingActionV1(AdministrativeProcessingKindV1.BUILD, _REF),
    ))
    assert plan.can_resume


@pytest.mark.parametrize("command,state,phase,tasks,failure", [
    (OperationCommandTypeV1.BUILD_ATTEMPT_CANCEL, OperationStateV1.FAILED_RETRYABLE,
     OperationProgressPhaseV1.CLEANING, (OutboxTaskTypeV1.DELETION,), None),
    (OperationCommandTypeV1.IMPORT_PACKAGE_ACCEPT, OperationStateV1.FAILED_RETRYABLE,
     OperationProgressPhaseV1.RUNNING, (), "knowledge_operation_already_finished"),
    (OperationCommandTypeV1.IMPORT_PACKAGE_ACCEPT, OperationStateV1.RUNNING,
     OperationProgressPhaseV1.RUNNING, (), "knowledge_import_operation_cannot_restart"),
    (OperationCommandTypeV1.IMPORT_PACKAGE_ACCEPT, OperationStateV1.ACCEPTED,
     OperationProgressPhaseV1.QUEUED, (), None),
    (OperationCommandTypeV1.IMPORT_PACKAGE_ACCEPT, OperationStateV1.RUNNING,
     OperationProgressPhaseV1.CLEANING, (OutboxTaskTypeV1.DELETION,), None),
    (OperationCommandTypeV1.BUILD_ATTEMPT_CANCEL, OperationStateV1.FAILED_RETRYABLE,
     OperationProgressPhaseV1.WAITING_MAINTENANCE, (OutboxTaskTypeV1.DELETION,),
     "knowledge_operation_has_no_background_action"),
    (OperationCommandTypeV1.BUILD_ATTEMPT_CANCEL, OperationStateV1.FAILED_TERMINAL,
     OperationProgressPhaseV1.CLEANING, (OutboxTaskTypeV1.DELETION,), "knowledge_operation_already_finished"),
])
def test_continuation_respects_claims_retry_backoff_and_terminal_status(
    command: OperationCommandTypeV1, state: OperationStateV1, phase: OperationProgressPhaseV1,
    tasks: tuple[OutboxTaskTypeV1, ...], failure: str | None,
) -> None:
    """原业务领取、维护待办、退避和终态共同决定接续，不由页面进程状态覆盖。"""
    plan = operation_continuation_plan_v1(_status(command, state, phase, tasks=tasks))
    assert plan.failure_code == failure and plan.can_resume is (failure is None)


def test_claimed_build_remains_observable_but_cannot_resume() -> None:
    """原尝试已领取后保留诊断对象，接续须拒绝而不是隐藏故障。"""
    plan = operation_continuation_plan_v1(_status(OperationCommandTypeV1.KNOWLEDGE_VERSION_BUILD,
        OperationStateV1.RUNNING, OperationProgressPhaseV1.RUNNING, reason="build_worker_claimed"))
    assert plan.actions == (OperationProcessingActionV1(AdministrativeProcessingKindV1.BUILD, _REF),)
    assert plan.failure_code == "knowledge_build_attempt_requires_cancel" and not plan.can_resume


def test_inspection_does_not_authorize_execution_and_preparation_has_explicit_owner() -> None:
    """需检查的操作不能执行；准备评测明确关联原操作，不借构建处理器接管。"""
    status = _status(OperationCommandTypeV1.EVALUATION_DATASET_PREPARE, OperationStateV1.ACCEPTED,
                     OperationProgressPhaseV1.QUEUED)
    plan = operation_continuation_plan_v1(status)
    assert plan.can_resume and plan.actions == (OperationProcessingActionV1("evaluation_preparation", _REF),)
    inspected = operation_continuation_plan_v1(_status(OperationCommandTypeV1.EVALUATION_DATASET_PREPARE,
        OperationStateV1.ACCEPTED, OperationProgressPhaseV1.QUEUED, next_action=OperationNextActionV1.INSPECT))
    assert not inspected.can_resume and inspected.failure_code == "knowledge_operation_has_no_background_action"


@pytest.mark.parametrize("state,wake_after_accept", [
    (OperationStateV1.ACCEPTED, True),
    (OperationStateV1.RUNNING, True),
    (OperationStateV1.RESULT_UNKNOWN, True),
    (OperationStateV1.FAILED_RETRYABLE, False),
    (OperationStateV1.FAILED_TERMINAL, False),
])
def test_accept_wake_and_explicit_continuation_have_distinct_meaning(
    state: OperationStateV1, wake_after_accept: bool,
) -> None:
    """幂等受理不能自动重开可重试失败，原维护任务仍可由管理员显式接续。"""
    plan = operation_continuation_plan_v1(_status(OperationCommandTypeV1.BUILD_ATTEMPT_CANCEL,
        state, OperationProgressPhaseV1.CLEANING, tasks=(OutboxTaskTypeV1.DELETION,)))
    assert plan.wake_after_accept is wake_after_accept
    assert plan.can_resume is (state is not OperationStateV1.FAILED_TERMINAL)
