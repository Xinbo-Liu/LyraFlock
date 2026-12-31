"""协作图的工作台合同。输入只能引用已有智能体与任务轮次，不能提供结果正文或执行身份。"""

from datetime import datetime
from typing import Annotated, Literal, Self

from pydantic import Field, StringConstraints, model_validator

from app.schemas.agents import AgentChoice, AgentIdentity, AgentName
from app.schemas.attachments import AttachmentRefs
from app.schemas.common import StrictSchema, WireSafeRef
from app.schemas.message_knowledge import ConversationMessageKnowledge
from app.schemas.message_mcp import ConversationMessageMcp
from app.schemas.model_configuration import ModelProfileSelection

type StepKey = Annotated[str, Field(pattern=r"^[a-z][a-z0-9_]{0,31}$")]
type GroupKey = Annotated[str, Field(pattern=r"^group_[a-f0-9]{32}$")]
type StepText = Annotated[str, StringConstraints(min_length=1, max_length=2400, strip_whitespace=True)]
type GroupState = Literal["running", "waiting", "stopping", "completed", "partial", "cancelled"]
type BranchState = Literal[
    "pending", "ready", "running", "waiting", "completed", "failed", "cancelled", "blocked", "skipped",
]
type Interruption = Literal["dependency_unavailable", "grant_expired", "membership_revoked"]
type Decision = Literal["recheck", "stop", "stop_step", "retry", "skip", "resume", "revise"]


class ResultVersion(StrictSchema):
    """仅当前使用者的同一会话内、明确轮次和修订的已完成结果可作既有输入。"""

    task_ref: WireSafeRef
    round_number: int = Field(ge=1)
    revision: int = Field(ge=1)


class CollaborationStep(StrictSchema):
    """图内以前置步骤键绑定，图外任务以受理前已核对的版本绑定。"""

    key: StepKey
    goal: StepText
    agent: AgentChoice
    needs: list[StepKey] = Field(default_factory=list, max_length=7)
    sources: list[ResultVersion] = Field(default_factory=list, max_length=8)
    required: bool = True
    attachment_refs: AttachmentRefs = Field(default_factory=list)
    knowledge: ConversationMessageKnowledge | None = None
    mcp: ConversationMessageMcp | None = None
    model_profile: ModelProfileSelection | None = None

    @model_validator(mode="after")
    def valid_inputs(self) -> Self:
        """重复、草稿、自身引用和空字节在持久化前一并拒绝。"""
        if (self.agent.preview or self.key in self.needs or len(set(self.needs)) != len(self.needs)
                or len({item.task_ref for item in self.sources}) != len(self.sources) or "\x00" in self.goal):
            raise ValueError("步骤不能使用草稿、重复输入或引用自身")
        return self


class CollaborationPlan(StrictSchema):
    """有限无环图。自动协作至多六项，所有路径最多四层，不能再生成嵌套协作组。"""

    goal: StepText
    mode: Literal["manual", "auto"] = "manual"
    steps: list[CollaborationStep] = Field(min_length=1, max_length=8)

    @model_validator(mode="after")
    def validate_graph(self) -> Self:
        """逐层剥离依赖，拒绝悬空引用、环路、超长路径和无必需成果的图。"""
        keys = {step.key for step in self.steps}
        if len(keys) != len(self.steps) or "\x00" in self.goal:
            raise ValueError("目标或步骤标识无效")
        if self.mode == "auto" and len(keys) > 6:
            raise ValueError("自动协作最多六步")
        if any(not set(step.needs) <= keys for step in self.steps):
            raise ValueError("前置步骤不存在")
        consumed = {key for step in self.steps for key in step.needs}
        if not any(step.required and step.key not in consumed for step in self.steps):
            raise ValueError("至少一项最终成果必须完成")
        done: set[str] = set()
        for _ in range(4):
            done |= {item.key for item in self.steps if set(item.needs) <= done}
        if done != keys:
            raise ValueError("依赖存在循环或超过四层")
        return self


class CollaborationCreate(CollaborationPlan):
    """重传同一操作和同一完整图时，返回已保存的组。"""

    operation_id: str = Field(pattern=r"^coop_[a-f0-9]{32}$")


class CollaborationControl(StrictSchema):
    """用户控制绑定显示修订。修改目标或资料时只重建受影响的分支。"""

    expected_revision: int = Field(ge=1)
    action: Decision
    step_key: StepKey | None = None
    replacement: CollaborationStep | None = None
    confirm_partial: bool = False
    confirm_checked: bool = False

    @model_validator(mode="after")
    def valid_action(self) -> Self:
        """缩小交付范围需单独确认。恢复不接受请求体内的伪造任务状态。"""
        if (self.action not in {"stop", "recheck"}) != (self.step_key is not None):
            raise ValueError("控制对象与动作不匹配")
        if (self.action == "revise") != (self.replacement is not None):
            raise ValueError("仅调整分支时提交新的步骤")
        if self.replacement is not None and self.replacement.key != self.step_key:
            raise ValueError("不能修改步骤标识")
        if (self.action == "resume") != self.confirm_checked:
            raise ValueError("必须先核实原操作结果")
        if (self.action == "skip") != self.confirm_partial:
            raise ValueError("需要明确确认缩小交付范围")
        return self


class AdoptedResult(ResultVersion):
    """下游采用的上游结果版本和内容摘要，只用于追溯及一致性校验。"""

    digest: str = Field(pattern="^[a-f0-9]{64}$")


class BranchSummary(StrictSchema):
    """工作台可见的协作位置及缺项；不回送前置正文和授权信息。"""

    group_ref: GroupKey
    key: StepKey
    attempt: int = Field(ge=1, le=4)
    omissions: list[AgentName] = Field(default_factory=list, max_length=64)


class CollaborationNode(StrictSchema):
    """一个分支的可见状态，不向浏览器重复投递上游结果或原授权材料。"""

    key: StepKey
    agent: AgentIdentity
    state: BranchState = "pending"
    attempt: int = Field(default=1, ge=1, le=4)
    task_ref: WireSafeRef | None = None
    round_number: int | None = None
    task_revision: int | None = None
    reason: str | None = None
    missing: list[StepKey] = Field(default_factory=list)
    adopted: list[AdoptedResult] = Field(default_factory=list)
    actions: list[Decision] = Field(default_factory=list)
    partial: bool = False
    omissions: list[AgentName] = Field(default_factory=list, max_length=64)

    def result_version(self) -> ResultVersion | None:
        """已完成节点提供待读取的精确版本，当前可见性和正文须由原任务另行核验。"""
        if self.state != "completed" or not self.task_ref or not self.round_number or not self.task_revision:
            return None
        return ResultVersion(task_ref=self.task_ref, round_number=self.round_number, revision=self.task_revision)


class CollaborationView(StrictSchema):
    """完整展示授权范围内的用户计划与版本链。正文仍经原任务读取接口实时授权。"""

    group_ref: GroupKey
    conversation_id: WireSafeRef
    plan: CollaborationPlan
    revision: int
    state: GroupState
    created_at: datetime
    updated_at: datetime
    nodes: list[CollaborationNode]
    missing: list[StepKey] = Field(default_factory=list)
    can_stop: bool = False
    interruption: Interruption | None = None


class CollaborationDraft(StrictSchema):
    """末步受阻时的只读材料，来源键指向本次组修订中已核对的节点和任务版本。"""

    key: StepKey
    sources: dict[StepKey, str] = Field(min_length=1, max_length=7)
    missing: list[StepKey] = Field(min_length=1, max_length=7)


class CollaborationDetail(CollaborationView):
    """仅单组详情可包含现场核权的草稿。目录与持久图均使用不含正文的 CollaborationView。"""

    drafts: list[CollaborationDraft] = Field(default_factory=list, exclude_if=lambda value: not value)


class CollaborationPage(StrictSchema):
    """本会话的协作组，最近创建的排在前面。"""

    items: list[CollaborationView]
    next_before: GroupKey | None = None
