"""Qdrant 控制、已登记删除与访问变化发布任务的固定内部编排。"""

from __future__ import annotations

from agent_contracts.knowledge.primitives import KnowledgeContractError
from knowledge_base.domain.governance.control import (
    InternalControlTaskResultV1,
    InternalScheduledInvocationV1,
    require_caller_uid_v1,
)
from knowledge_base.ports.control import InternalControlSchedulerPort


class KnowledgeInternalControlService:
    """只消费冻结内部路由，不接受调用方选择任务范围。"""

    def __init__(
        self,
        scheduler: InternalControlSchedulerPort,
    ) -> None:
        """绑定只执行冻结内部命令的维护调度端口。

        参数:
            scheduler（InternalControlSchedulerPort）表示只消费各精确内部路由所登记待办的调度器。
        """

        self._scheduler = scheduler

    async def run(
        self,
        invocation: InternalScheduledInvocationV1,
        *,
        caller_uid: int,
    ) -> InternalControlTaskResultV1:
        """将同一固定调用交给调度端口，并复核返回命令身份。

        参数:
            invocation（InternalScheduledInvocationV1）表示已限定命令和任务集合的不可变调用。
            caller_uid（int）表示已由 Linux 启动器取得的调用者 UID。

        返回:
            InternalControlTaskResultV1: 调度器返回且命令身份已复核的安全结果摘要。
        """

        if not isinstance(invocation, InternalScheduledInvocationV1):
            raise KnowledgeContractError("内部调度调用无效")
        trusted_uid = require_caller_uid_v1(caller_uid)
        result = await self._scheduler.run_fixed_due_command(
            invocation,
            caller_uid=trusted_uid,
        )
        if result.command is not invocation.command:
            raise RuntimeError("内部控制端口返回了其他命令结果")
        return result
