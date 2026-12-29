"""运行时和宿主共享同一套中立合同，包含消息类型和调用上下文。"""

from agent_contracts.runtime.execution_budget import (
    ExecutionBudget,
    ExecutionBudgetExhausted,
    bind_execution_budget,
    remaining_execution_seconds,
)

__all__ = [
    "ExecutionBudget",
    "ExecutionBudgetExhausted",
    "bind_execution_budget",
    "remaining_execution_seconds",
]
