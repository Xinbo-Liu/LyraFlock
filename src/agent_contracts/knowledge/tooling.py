"""定义知识工具的调用上下文和只读接口，隔离会话与任务的存储细节。"""

from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import datetime
from typing import Protocol

from agent_contracts.foundation.strict_json import JsonValue
from agent_contracts.knowledge.context import CurrentUserAccessSnapshotV1, KnowledgeCallerDeadlineV1
from agent_contracts.knowledge.ports import KnowledgeAnalysisPort, KnowledgeQueryPort
from agent_contracts.runtime.tool_catalog import ToolSpec
from agent_contracts.tasks.models import TaskObservation


class KnowledgeToolAccessDenied(PermissionError):
    """资料已撤回，或当前用户无权访问。"""


class KnowledgeToolAccessUnavailable(RuntimeError):
    """暂时无法核实当前权限或结果所依据的原始资料。"""


@dataclass(frozen=True, slots=True)
class KnowledgeToolContext:
    """由宿主提供本次调用的资料范围、截止时间、历史观察和查询关联。

    工具通过 current_access 取得当前访问快照。模型只能在 source_scope 允许的范围内选材。
    metadata 中的空间和知识范围用于限定读取目标。检索还需要会话和用户消息的关联标识，
    两个标识都不能代替授权。
    """

    step_ref: str
    source_scope: tuple[str, ...]
    deadline_at: datetime
    metadata: dict[str, JsonValue]
    current_access: Callable[[], Awaitable[CurrentUserAccessSnapshotV1]]
    observations: tuple[TaskObservation, ...] = ()


@dataclass(frozen=True, slots=True)
class KnowledgeToolRuntime:
    """提供检索服务、可选的目录与原文读取服务，以及计时和生成请求标识所需的函数。"""

    query: KnowledgeQueryPort
    analysis: KnowledgeAnalysisPort | None
    clock: Callable[[], tuple[datetime, int]]
    new_uuidv7: Callable[[], str]

    def deadline(self, expires_at: datetime) -> KnowledgeCallerDeadlineV1:
        """根据原 UTC 截止时间计算本机的单调时钟截止值。时间已用尽时抛出 TimeoutError。"""
        now, boot = self.clock()
        remaining = (expires_at - now).total_seconds()
        if remaining <= 0:
            raise TimeoutError("task_deadline_exhausted")
        return KnowledgeCallerDeadlineV1(expires_at, boot + int(remaining * 1_000_000_000))

    def require_deadline(self, deadline: KnowledgeCallerDeadlineV1) -> tuple[datetime, int]:
        """核对 UTC 和单调时钟的截止时间，通过后返回本次读取的两个时钟值。"""
        now, boot = self.clock()
        deadline.verify_at(now, boot)
        return now, boot


class KnowledgeAgentToolPort(Protocol):
    """供任务调用的只读知识工具接口。"""

    @property
    def definition(self) -> ToolSpec:
        """返回供模型选择工具时使用的参数和操作说明。"""

    async def execute(self, arguments: dict[str, JsonValue], context: KnowledgeToolContext) -> TaskObservation:
        """按宿主提供的上下文执行模型请求，返回检索、目录或原文读取结果。"""
