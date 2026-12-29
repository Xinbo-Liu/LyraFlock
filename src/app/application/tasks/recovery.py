"""应用层依赖故障的有限恢复；保留原原因，不重建执行轮、补充预算或重放未知外呼。"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from datetime import datetime

from agent_contracts.knowledge.analysis import KnowledgeAnalysisFailure, KnowledgeAnalysisFailureCode
from agent_contracts.knowledge.primitives import KnowledgeReadUnavailable
from agent_contracts.knowledge.query_result import KnowledgeResultReason
from agent_contracts.knowledge.reauthorization import KnowledgeReauthorizationStatus
from agent_contracts.observability.knowledge_read import TASK_RECOVERY_ATTEMPT
from agent_contracts.runtime.execution_budget import ExecutionBudgetExhausted, remaining_execution_seconds
from app.application.storage_errors import StorageCommitOutcomeUnknown, StorageUnavailableError
from app.application.tasks.errors import TaskAuthorizationUnavailable, TaskDependencyUnavailable
from app.application.tasks.policy import TASK_POLICY


def storage_authorization_failure(
    error: StorageUnavailableError | StorageCommitOutcomeUnknown,
) -> TaskAuthorizationUnavailable:
    """只为任务授权边界分类持久依赖失败；未知提交不能触发自动重试。"""
    return TaskAuthorizationUnavailable(
        "task_authorization_storage_unavailable", retryable=isinstance(error, StorageUnavailableError),
    )


def knowledge_resource_failure(error: KnowledgeReadUnavailable) -> TaskDependencyUnavailable:
    """资源所有者明确报告的连接或期限故障可以在新事务中重试。"""
    return TaskDependencyUnavailable(
        "task_read_resource_unavailable", retryable=True,
        reason_code="knowledge_query_timeout" if error.timed_out else "knowledge_read_unavailable",
    )


def knowledge_analysis_failure(message: str, error: KnowledgeAnalysisFailure) -> TaskDependencyUnavailable:
    """保留目录和原文能力的失败类别；完整性或输入失败不能获得重试资格。"""
    transient = error.code in {
        KnowledgeAnalysisFailureCode.UNAVAILABLE, KnowledgeAnalysisFailureCode.DEADLINE_EXHAUSTED,
    }
    return TaskDependencyUnavailable(
        message, retryable=transient,
        reason_code="knowledge_integrity_failed" if error.code is KnowledgeAnalysisFailureCode.INTEGRITY_FAILED
        else "knowledge_query_timeout" if error.code is KnowledgeAnalysisFailureCode.DEADLINE_EXHAUSTED
        else "knowledge_read_unavailable",
    )


def knowledge_reauthorization_failure(
    message: str, status: KnowledgeReauthorizationStatus, reason: KnowledgeResultReason | None,
) -> TaskDependencyUnavailable:
    """重核沿原结果区分完整性、已知容量或局部截止；未知不可用不推断为繁忙。"""
    if status is KnowledgeReauthorizationStatus.INTEGRITY_ERROR:
        return TaskDependencyUnavailable(message, reason_code="knowledge_integrity_failed")
    if status is not KnowledgeReauthorizationStatus.UNAVAILABLE:
        raise ValueError("knowledge_reauthorization_failure_status_invalid")
    if reason in {KnowledgeResultReason.RESOURCE_SATURATED, KnowledgeResultReason.DEADLINE_EXHAUSTED}:
        return TaskDependencyUnavailable(
            message, retryable=True,
            reason_code="knowledge_resource_saturated" if reason is KnowledgeResultReason.RESOURCE_SATURATED
            else "knowledge_query_timeout",
        )
    return TaskAuthorizationUnavailable(message, retryable=True)


async def recover_task_dependency[Result](
    operation: Callable[[], Awaitable[Result]], *, deadline_at: datetime,
    clock: Callable[[], datetime],
    on_retry: Callable[[TaskDependencyUnavailable, int], Awaitable[None]] | None = None,
    sleep: Callable[[float], Awaitable[None]] | None = None,
) -> Result:
    """身份读取、资料查询和核验共用有限恢复；原单调及 UTC 截止也约束退避与清理。"""
    loop = asyncio.get_running_loop()
    deadline = loop.time() + max(0.0, (deadline_at - clock()).total_seconds())

    def remaining_seconds(*, expired: bool = False) -> float:
        """同步尾检覆盖吞取消或阻塞清理；嵌套预算只能继续收窄。"""
        try:
            seconds = remaining_execution_seconds(min(deadline - loop.time(), (deadline_at - clock()).total_seconds()))
        except ExecutionBudgetExhausted:
            seconds = 0.0
        if expired or seconds <= 0:
            raise TaskDependencyUnavailable("task_deadline_exhausted", reason_code="deadline_exhausted")
        return seconds

    deadline = loop.time() + remaining_seconds()
    timeout = asyncio.timeout_at(deadline)
    try:
        async with timeout:
            for attempt in range(len(TASK_POLICY.recovery_delays_seconds) + 1):
                remaining_seconds()
                token = TASK_RECOVERY_ATTEMPT.set(attempt)
                try:
                    result = await operation()
                    remaining_seconds(expired=timeout.expired())
                    return result
                except TaskDependencyUnavailable as error:
                    remaining = remaining_seconds()
                    if not error.retryable or attempt == len(TASK_POLICY.recovery_delays_seconds):
                        raise
                    delay = TASK_POLICY.recovery_delays_seconds[attempt]
                    if remaining <= delay:
                        raise
                    if on_retry is not None:
                        try:
                            await on_retry(error, attempt + 1)
                        except (StorageUnavailableError, StorageCommitOutcomeUnknown) as storage_error:
                            raise TaskDependencyUnavailable(
                                "task_recovery_record_unavailable", reason_code=error.reason_code,
                            ) from storage_error
                    await (sleep or asyncio.sleep)(delay)
                finally:
                    TASK_RECOVERY_ATTEMPT.reset(token)
    except TimeoutError as error:
        if not timeout.expired():
            raise
        raise TaskDependencyUnavailable("task_deadline_exhausted", reason_code="deadline_exhausted") from error
    raise AssertionError("有限恢复必须返回结果或传播原失败")
