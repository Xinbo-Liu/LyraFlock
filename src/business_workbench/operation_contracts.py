"""固定操作 helper 的观察端口合同，不包含业务接续规则或宿主客户端。"""

from typing import Literal, Protocol

from pydantic import Field

from app.schemas.common import StrictSchema
from knowledge_base.domain.execution.storage_capacity import ImportWaitReason
from knowledge_base.domain.governance.operation_continuation import OperationContinuationActionV1
from knowledge_base.domain.governance.outbox import OutboxTaskTypeV1


class FailurePosition(StrictSchema):
    """经过公共诊断解析器检查的代码位置，不含正文、绝对路径或局部变量。"""

    exception_type: str
    module: str
    function: str
    line: int
    errno: int | None = None
    sqlstate: str | None = Field(default=None, pattern=r"^[0-9A-Z]{5}$")


class OperationExecution(StrictSchema):
    """只记录固定操作或共享维护的进程事实；接续提示由知识控制用例赋值。"""

    scope: Literal["operation", "maintenance"]
    task_type: OutboxTaskTypeV1 | None = None
    state: Literal["unknown", "not_started", "active", "failed", "stopped"]
    reason: str | None = None
    can_resume: bool = False
    diagnostics: list[FailurePosition] = Field(default_factory=list, max_length=6)


class OperationRuntimePort(Protocol):
    """受控宿主动作的唤醒与观察；业务计划和接续资格由控制用例决定。"""

    async def wake(self, actions: tuple[OperationContinuationActionV1, ...]) -> ImportWaitReason | None:
        """唤醒固定单元，或返回宿主阻止本次导入的资源原因。"""
        ...

    async def inspect(self, actions: tuple[OperationContinuationActionV1, ...]) -> list[OperationExecution]:
        """按计划顺序返回有限观察；观察失败保留未知事实。"""
        ...
