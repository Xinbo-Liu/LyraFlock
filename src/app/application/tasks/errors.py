"""任务应用失败类型；调用者根据类型处理争用、失权和资源限制。"""

from agent_runtime.errors import RuntimeExecutionInterrupted


class TaskConflict(ValueError, RuntimeExecutionInterrupted):
    """请求身份或期望版本与已有任务不一致。"""


class TaskToolsRequired(TaskConflict):
    """所选资料或服务需要当前文本模型未声明的工具能力。"""


class TaskContinuationNotAdmitted(TaskConflict):
    """任务锁内已确认原键没有回执，且原轮或修订已不能受理重试。"""


class TaskNotFound(LookupError):
    """任务不存在或不属于当前 owner；两种情况不向调用方区分。"""


class TaskLeaseLost(TaskConflict):
    """执行 claim 已失效，迟到结果不得继续发布。"""


class TaskAuthorizationDenied(PermissionError, RuntimeExecutionInterrupted):
    """当前资料授权不再允许读取或采用该任务的结果。"""


class TaskDependencyUnavailable(RuntimeError, RuntimeExecutionInterrupted):
    """本轮依赖调用无法完成；失败原因与是否可安全重试分别保存。"""

    default_reason = "runtime_blocked"

    def __init__(
        self, message: str, *, retryable: bool = False, reason_code: str | None = None,
    ) -> None:
        """只有失败所有者明确声明的暂时故障可重试；异常正文不成为公开原因。"""
        super().__init__(message)
        self.retryable = retryable
        self.reason_code = reason_code if reason_code is not None else self.default_reason


class TaskAuthorizationUnavailable(TaskDependencyUnavailable):
    """当前授权无法可靠确认；停止采用并保留原资料与任务结果以待重新核验。"""

    default_reason = "reauthorization_unavailable"


class TaskBudgetExhausted(RuntimeError):
    """原执行轮预算耗尽，自动恢复不得补充额度或延长截止。"""


class TaskStreamCursorInvalid(ValueError):
    """正文流游标不属于目标轮次或从未发布。"""


class TaskStreamCursorExpired(ValueError):
    """原草稿已经回收，调用者须清除草稿并重新读取当前流。"""
