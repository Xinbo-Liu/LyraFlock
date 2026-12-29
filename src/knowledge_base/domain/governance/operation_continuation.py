"""知识操作接续的有限动作与结果类型，不执行宿主或业务状态裁决。"""

from dataclasses import dataclass
from typing import Literal

from agent_contracts.knowledge.primitives import require_uuidv7_v1
from knowledge_base.domain.governance.control import AdministrativeProcessingKindV1, background_control_units_v1
from knowledge_base.domain.governance.outbox import OutboxTaskTypeV1


@dataclass(frozen=True, slots=True)
class OperationBackgroundActionV1:
    """唤醒或观察一类已提交维护任务，不携带任意服务名。"""

    task_type: OutboxTaskTypeV1

    def __post_init__(self) -> None:
        """只接受已经实现的维护类型，未登记任务不能形成宿主执行动作。"""
        if (type(self.task_type) is not OutboxTaskTypeV1
                or self.task_type not in {item.task_type for item in background_control_units_v1()}):
            raise ValueError("operation_background_action_invalid")


@dataclass(frozen=True, slots=True)
class OperationProcessingActionV1:
    """观察或接续原操作处理器；准备评测与导入、构建保持各自职责。"""

    kind: AdministrativeProcessingKindV1 | Literal["evaluation_preparation"]
    operation_ref: str

    def __post_init__(self) -> None:
        """处理能力属于固定闭集，操作引用仍须符合原领域身份格式。"""
        kind: object = self.kind
        if not (type(kind) is AdministrativeProcessingKindV1
                or type(kind) is str and kind == "evaluation_preparation"):
            raise ValueError("operation_processing_action_invalid")
        require_uuidv7_v1(self.operation_ref, field_name="operation_ref")


type OperationContinuationActionV1 = OperationBackgroundActionV1 | OperationProcessingActionV1


@dataclass(frozen=True, slots=True)
class OperationContinuationPlanV1:
    """观察与执行共用接续规则；执行计划再由当前依赖事实收窄。

    wake_after_accept 表示本次受理可自动唤醒；可重试失败只能经管理员显式接续。
    """

    actions: tuple[OperationContinuationActionV1, ...]
    failure_code: str | None
    wake_after_accept: bool = False

    def __post_init__(self) -> None:
        """空动作必须有拒绝原因，避免调用方把未执行当作成功接续。"""
        if (type(self.actions) is not tuple
                or any(type(action) not in {OperationBackgroundActionV1, OperationProcessingActionV1}
                       for action in self.actions)
                or not self.actions and self.failure_code is None
                or type(self.wake_after_accept) is not bool
                or self.wake_after_accept and (not self.actions or self.failure_code is not None)):
            raise ValueError("operation_continuation_plan_invalid")

    @property
    def can_resume(self) -> bool:
        """只有存在实际处理动作且业务状态允许时才可接续。"""
        return bool(self.actions) and self.failure_code is None
