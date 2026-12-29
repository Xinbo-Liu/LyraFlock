"""应用边界绑定执行定位，模型与 HTTP 边界沿用；不影响执行核心、授权或调用结果。"""

from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass

from agent_contracts.foundation.references import validate_safe_reference_text


@dataclass(frozen=True, slots=True)
class ExecutionCorrelation:
    """原请求、业务任务、当前轮次及步骤的安全引用；invocation 由实际调用边界提供。"""

    trace_id: str
    agent_task_ref: str
    round_number: int
    step_ref: str

    def __post_init__(self) -> None:
        """仅接收已生成的安全引用和正轮次，不接收模型正文。"""
        for name in ("trace_id", "agent_task_ref", "step_ref"):
            validate_safe_reference_text(getattr(self, name), name)
        if type(self.round_number) is not int or self.round_number < 1:
            raise ValueError("执行关联轮次无效")

    def metadata(self) -> dict[str, str | int]:
        """Trace 沿现有顶层字段输出，其余定位使用独立字段避免混淆知识 worker 身份。"""
        return {"agent_task_ref": self.agent_task_ref, "round_number": self.round_number, "step_ref": self.step_ref}


_CURRENT: ContextVar[ExecutionCorrelation | None] = ContextVar("execution_correlation", default=None)


@contextmanager
def bind_execution_correlation(value: ExecutionCorrelation | None) -> Iterator[None]:
    """只对当前调用上下文有效；并发分支互不覆盖，退出后恢复外层关联。"""
    token = _CURRENT.set(value)
    try:
        yield
    finally:
        _CURRENT.reset(token)


def current_execution_correlation() -> ExecutionCorrelation | None:
    """读取当前执行关联；未绑定时返回 None，由模型或 HTTP 调用边界使用自身身份。"""
    return _CURRENT.get()
