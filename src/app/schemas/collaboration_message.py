"""仅供可信调度器向已有消息入口发起工作，未注册成 HTTP 请求类型。"""

from typing import Literal

from pydantic import Field

from app.schemas.agents import AgentName
from app.schemas.collaboration import AdoptedResult, BranchSummary, GroupKey, ResultVersion, StepKey, StepText
from app.schemas.common import StrictSchema
from app.schemas.conversation import WorkbenchMessageCreate

type BranchStage = Literal["manual", "intermediate", "delivery"]


class BranchAddress(StrictSchema):
    """领取令牌只在原进程参与短事务校验，不进入模型上下文。"""

    group_ref: GroupKey
    objective: StepText | None = None
    stage: BranchStage = "manual"
    key: StepKey
    attempt: int = Field(ge=1, le=4)
    sources: list[ResultVersion] = Field(default_factory=list, max_length=15)
    missing: list[StepKey] = Field(default_factory=list, max_length=8)
    missing_labels: list[AgentName] = Field(default_factory=list, max_length=8)
    required_missing: bool | None = Field(default=None, exclude_if=lambda value: value is None)


class CollaborationMessage(WorkbenchMessageCreate):
    """服务端生成的分支目标，浏览器不能设置来源、领取令牌或背景身份。"""

    branch: BranchAddress
    claim_ref: str
    expected_revision: int


class BranchReceipt(StrictSchema):
    """受理时核实的直接输入和去重后的完整来源链。所有后续读都要重新授权。"""

    branch: BranchAddress
    adopted: list[AdoptedResult]
    lineage: list[ResultVersion] = Field(max_length=64)
    omissions: list[AgentName] = Field(default_factory=list, max_length=64)

    @property
    def required_missing(self) -> bool:
        """未记录必需性时，即使只剩继承的缺项说明，也不能断言所有依据均已齐备。"""
        if self.branch.required_missing is not None:
            return self.branch.required_missing
        return bool(self.omissions or self.branch.missing or self.branch.missing_labels)

    def summary(self) -> BranchSummary:
        """仅选取在进度和任务详情均可读取的字段。"""
        return BranchSummary(group_ref=self.branch.group_ref, key=self.branch.key, attempt=self.branch.attempt,
                             omissions=self.omissions or self.branch.missing_labels)
