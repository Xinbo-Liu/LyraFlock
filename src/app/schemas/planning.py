"""自动规划只接受用户授予的候选身份和输入。模型输出没有权限字段、工具或模型配置。"""

from typing import Literal, Self

from pydantic import Field, model_validator

from app.schemas.agents import AgentChoice
from app.schemas.attachments import AttachmentRefs
from app.schemas.collaboration import CollaborationPlan, CollaborationStep, CollaborationView, ResultVersion, StepText
from app.schemas.common import StrictSchema
from app.schemas.message_knowledge import ConversationMessageKnowledge
from app.schemas.model_configuration import ModelProfileSelection

PLANNING_CANDIDATE_LIMIT = 24


class PlanningRequest(StrictSchema):
    """一条操作最多触发一次无工具规划。指定参与者即白名单，保留的步骤不可被模型改写。"""

    operation_id: str = Field(pattern=r"^coop_[a-f0-9]{32}$")
    goal: StepText
    execute: bool = True
    participants: list[AgentChoice] = Field(default_factory=list, max_length=6)
    fixed: list[CollaborationStep] = Field(default_factory=list, max_length=5)
    attachment_refs: AttachmentRefs = Field(default_factory=list)
    sources: list[ResultVersion] = Field(default_factory=list, max_length=8)
    knowledge: ConversationMessageKnowledge | None = None
    model_profile: ModelProfileSelection | None = None

    @model_validator(mode="after")
    def check_constraints(self) -> Self:
        """指定部分必须自身闭合，不将任何授权材料的补齐交给模型。"""
        if ("\x00" in self.goal or any(agent.preview for agent in self.participants)
                or len({a.agent_id for a in self.participants}) != len(self.participants)
                or len({s.task_ref for s in self.sources}) != len(self.sources)):
            raise ValueError("目标、智能体或结果引用无效")
        if self.fixed:
            if self.participants and any(step.agent not in self.participants for step in self.fixed):
                raise ValueError("固定步骤必须使用指定参与者")
            CollaborationPlan(goal=self.goal, mode="auto", steps=self.fixed)
        return self


type PlanningReason = Literal[
    "model_unavailable", "plan_invalid", "planning_unknown", "no_candidates", "missing_information",
    "plan_too_large", "agent_changed", "model_changed",
]


class PlanningResult(StrictSchema):
    """校验通过才返回可执行的计划。模型失败时保留手动入口，不返回未经检查的原始文本。"""

    status: Literal["planned", "clarification", "manual"]
    plan: CollaborationPlan | None = None
    question: StepText | None = None
    reason: PlanningReason | None = None
    group: CollaborationView | None = None


class PlannedStep(StrictSchema):
    """单次无工具模型调用使用顺序号匹配候选和前置，不允许模型构造稳定引用。"""

    agent: int = Field(ge=1, le=PLANNING_CANDIDATE_LIMIT, strict=True)
    goal: StepText
    needs: list[int] = Field(default_factory=list, max_length=5)
    files: list[int] = Field(default_factory=list, max_length=24)


class PlanningQuestion(StrictSchema):
    """信息不足时只向用户提问，等待补充后再生成计划。"""

    question: StepText


class PlanningSteps(StrictSchema):
    """信息完整时可以提交一组步骤，由服务端复核依赖和权限。"""

    steps: list[PlannedStep] = Field(min_length=1, max_length=6)


class Proposal(StrictSchema):
    """规划建议必须且只能包含追问或步骤中的一种。"""

    decision: PlanningQuestion | PlanningSteps
