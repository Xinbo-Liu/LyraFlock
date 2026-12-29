"""知识能力所需的当前访问读取端口，独立于工作台登录数据结构。"""

from typing import Protocol

from pydantic import JsonValue

from agent_contracts.knowledge.context import CurrentUserAccessSnapshotV1
from app.application.auth.task_identity_models import TaskExecutionIdentity
from app.application.tasks.models import TaskOwner


class TaskKnowledgeSnapshotPort(Protocol):
    """业务任务和固定候选评测分别从原可信身份源取得当前权限，工具只消费快照。"""

    async def snapshot(self, owner: TaskOwner, metadata: dict[str, JsonValue], *,
                       execution_identity: TaskExecutionIdentity | None = None,
                       execution: bool = False) -> CurrentUserAccessSnapshotV1:
        """在实际能力调用时取得当前访问状态，模型参数不能提供或扩张这个快照。"""
