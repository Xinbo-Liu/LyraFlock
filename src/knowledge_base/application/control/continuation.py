"""从权威知识操作状态决定观察对象与接续资格，不执行宿主动作。"""

from knowledge_base.domain.governance.control import (
    AdministrativeCommandTypeV1,
    AdministrativeProcessingKindV1,
    OperationCommandTypeV1,
    OperationFollowUpV1,
    OperationNextActionV1,
    OperationProgressPhaseV1,
    OperationStateV1,
    OperationStatusV1,
    administrative_processing_kind_v1,
    background_control_units_v1,
)
from knowledge_base.domain.governance.operation_continuation import (
    OperationBackgroundActionV1,
    OperationContinuationActionV1,
    OperationContinuationPlanV1,
    OperationProcessingActionV1,
)
from knowledge_base.domain.governance.outbox import OutboxTaskTypeV1


def operation_continuation_plan_v1(
    status: OperationStatusV1, *, follow_up: OperationFollowUpV1 | None = None,
) -> OperationContinuationPlanV1:
    """状态决定观察与接续上限；执行再按当前依赖事实收窄，不能提前启动阻塞任务。"""
    progress = status.status_detail.progress
    actions = _operation_actions(status)
    if follow_up is not None:
        if follow_up.operation_ref != status.operation_ref:
            raise ValueError("followup_operation_identity_invalid")
        actions = tuple(action for action in actions if (
            action.task_type in follow_up.task_types if isinstance(action, OperationBackgroundActionV1)
            else action.kind is not AdministrativeProcessingKindV1.BUILD or follow_up.build_required
        ))
    resumable = status.state in {OperationStateV1.ACCEPTED, OperationStateV1.RUNNING,
                                 OperationStateV1.RESULT_UNKNOWN} or (
        status.state is OperationStateV1.FAILED_RETRYABLE and bool(progress.task_types)
    )
    if not resumable:
        failure = "knowledge_operation_already_finished"
    elif not actions or progress.next_action is OperationNextActionV1.INSPECT:
        failure = "knowledge_operation_has_no_background_action"
    else:
        failure = None
        for action in actions:
            if isinstance(action, OperationProcessingActionV1):
                if (action.kind is AdministrativeProcessingKindV1.BUILD
                        and progress.reason_code == "build_worker_claimed"):
                    failure = "knowledge_build_attempt_requires_cancel"
                    break
                if (action.kind is AdministrativeProcessingKindV1.IMPORT
                        and status.state is not OperationStateV1.ACCEPTED):
                    failure = "knowledge_import_operation_cannot_restart"
                    break
    # 重传可重试失败只允许显式接续；受理响应不能自行重新唤醒其维护动作。
    wake_after_accept = failure is None and status.state in {
        OperationStateV1.ACCEPTED, OperationStateV1.RUNNING, OperationStateV1.RESULT_UNKNOWN,
    }
    return OperationContinuationPlanV1(actions, failure, wake_after_accept=wake_after_accept)


def _operation_actions(status: OperationStatusV1) -> tuple[OperationContinuationActionV1, ...]:
    """从数据库实际任务类型选择处理能力，阶段名不能把清理派给索引维护。"""
    progress = status.status_detail.progress
    if progress.phase in {OperationProgressPhaseV1.WAITING_REVIEW,
                          OperationProgressPhaseV1.WAITING_MAINTENANCE, OperationProgressPhaseV1.COMPLETED}:
        return ()
    actions: tuple[OperationContinuationActionV1, ...] = tuple(
        OperationBackgroundActionV1(item.task_type) for item in background_control_units_v1()
        if item.task_type in progress.task_types
    )
    if actions:
        # 观察保留原构建处理器；执行时由 follow_up 按前置资源是否就绪收窄。
        if (status.command_type is OperationCommandTypeV1.KNOWLEDGE_VERSION_BUILD
                and status.state in {OperationStateV1.ACCEPTED, OperationStateV1.RUNNING}
                and progress.phase in {OperationProgressPhaseV1.QUEUED, OperationProgressPhaseV1.RUNNING}
                and progress.reason_code != "build_worker_claimed"):
            return (*actions, OperationProcessingActionV1(AdministrativeProcessingKindV1.BUILD, status.operation_ref))
        return actions
    if progress.evaluation_run_ref is not None:
        return (OperationBackgroundActionV1(OutboxTaskTypeV1.RELEASE_EVALUATION),)
    if progress.phase is OperationProgressPhaseV1.BLOCKED:
        return ()
    if status.command_type is OperationCommandTypeV1.EVALUATION_DATASET_PREPARE:
        return (OperationProcessingActionV1("evaluation_preparation", status.operation_ref),)
    try:
        command = AdministrativeCommandTypeV1(status.command_type.value)
    except ValueError:
        return ()
    kind = administrative_processing_kind_v1(command)
    return () if kind is None else (OperationProcessingActionV1(kind, status.operation_ref),)
