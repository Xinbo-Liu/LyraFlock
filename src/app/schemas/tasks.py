"""统一任务的受理、轮次状态、补件问题和已核验结果。"""

from datetime import datetime
from typing import Annotated, Literal

from pydantic import AfterValidator, Field, JsonValue, model_validator

from agent_contracts.runtime.model_configuration import ModelGeneration
from agent_contracts.tasks.models import (
    TASK_QUESTION_MAX_LENGTH,
    TASK_QUESTION_MAX_OPTIONS,
    ReadingCoverage,
    TaskCalculation,
    TaskDirectQuote,
    TaskQuestionOption,
    TaskQuestionResponse,
)
from agent_contracts.tasks.outputs import (
    MAX_TASK_OUTPUTS,
    OutputFormat,
    TaskOutput,
    output_text,
    validate_output_evidence,
    validate_outputs,
)
from app.policies.task_output import validate_published_content
from app.policies.task_output import validate_task_question_content as _validate_task_question_content
from app.schemas.agents import AgentIdentity
from app.schemas.attachments import ATTACHMENT_MAX_COUNT, ATTACHMENT_OVERVIEW, AttachmentRefs, MessageAttachment
from app.schemas.citations import SourceCitation
from app.schemas.collaboration import BranchSummary
from app.schemas.common import JsonValuePath, StrictSchema, WireDateTime, WireIdempotencyRef, WireSafeRef
from app.schemas.conversation import DisplayCard, TaskStateValue
from app.schemas.message_knowledge import ConversationMessageKnowledge
from app.schemas.message_mcp import ConversationMessageMcp
from app.schemas.model_configuration import ModelProfileSelection
from app.schemas.web import WebLocalOnly


def _unique_question_options(value: list[TaskQuestionOption]) -> list[TaskQuestionOption]:
    """一个问题内的选项身份唯一，正文另按完整展示组校验。"""
    if len({option.option_id for option in value}) != len(value):
        raise ValueError("补答选项身份重复")
    return value


class ToolResultRead(StrictSchema):
    """定位原会话已采用的结果页；参数不能扩大原轮或当前权限。"""

    data_path: JsonValuePath = Field(default_factory=list)
    start: int = Field(default=0, ge=0)
    limit: int = Field(default=128, ge=1, le=16000)


class ToolResultPage(StrictSchema):
    """原结果的有界只读页；end_exclusive 为实际页末，不能假称已读完。"""

    result_ref: WireSafeRef
    contract_ref: WireSafeRef
    tool_ref: WireSafeRef
    data_path: JsonValuePath
    start: int
    end_exclusive: int
    total: int
    has_more: bool
    value_json: str = Field(min_length=1, description="所选 JSON 值的文本表示，保留整数数值和对象键顺序。")
    citations: list[SourceCitation] = Field(default_factory=list)
    numeric_facts: list[JsonValue] = Field(default_factory=list)


class TaskCreate(StrictSchema):
    """独立任务沿用会话的资料选择范围，不接收身份、组织或授权结论。"""

    request_key: WireSafeRef
    goal: str | None = Field(default=None, min_length=1, max_length=16000)
    attachment_refs: AttachmentRefs = Field(default_factory=list)
    conversation_id: WireSafeRef
    knowledge: ConversationMessageKnowledge | None = None
    mcp: ConversationMessageMcp | None = None
    model_profile: ModelProfileSelection | None = None

    @model_validator(mode="after")
    def require_input(self) -> "TaskCreate":
        """要求非空白目标或至少一个附件，保证独立任务有可处理输入。"""
        if not (self.goal or "").strip() and not self.attachment_refs:
            raise ValueError("独立任务必须提供目标或附件")
        return self

    @property
    def task_goal(self) -> str:
        """保留非空白目标，否则使用统一附件概述请求。"""
        return self.goal if self.goal and self.goal.strip() else ATTACHMENT_OVERVIEW


class TaskControl(StrictSchema):
    """控制操作携带观察到的版本，避免旧页面覆盖新的任务状态。"""

    expected_revision: int = Field(ge=1)


class TaskContinue(TaskControl):
    """显式重试绑定原轮次及稳定请求键，响应丢失后可重放原决定。"""

    round_number: int = Field(ge=1)
    idempotency_key_ref: WireIdempotencyRef
    web_local_only: WebLocalOnly | None = None
    confirm_checked: bool = Field(
        default=False, strict=True, description="上一轮工具结果未知时，须先核对外部执行记录并明确确认。"
    )

    @model_validator(mode="after")
    def distinct_continuations(self) -> "TaskContinue":
        """外呼未知核对与放弃待审属于两种不同的继续操作。"""
        if self.web_local_only is not None and self.confirm_checked:
            raise ValueError("不能同时确认外部结果和转本地执行")
        return self


class TaskContinuationData(StrictSchema):
    """一次重试的固定受理回执；当前执行状态从任务读取。"""

    task_ref: WireSafeRef
    previous_round_number: int
    accepted_round_number: int
    accepted_revision: int


class TaskModelConfigurationData(StrictSchema):
    """任务实际参数的公开投影，不返回服务端点、凭据或私有推理。"""

    revision: int | None
    generation: ModelGeneration | None
    timeout_seconds: float
    temperature: float


class TaskControlDecisionData(StrictSchema):
    """当前控制决定与原公开原因，不包含问题、草稿或内部异常。"""

    kind: Literal["user_cancelled", "task_superseded", "continue_task", "answer_task", "amend_task"]
    at: WireDateTime
    round_number: int
    previous_reason_code: str | None = None
    successor_task_ref: WireSafeRef | None = None


class TaskSummaryData(StrictSchema):
    """任务元数据及可选补答问题；调用计量来自当前执行轮，问题读取仍须核来源权限。"""

    task_ref: WireSafeRef
    conversation_id: WireSafeRef
    goal: str
    state: TaskStateValue
    revision: int
    created_at: WireDateTime
    updated_at: WireDateTime
    round_number: int
    model_calls: int
    tool_calls: int
    question: str | None = Field(default=None, min_length=1, max_length=TASK_QUESTION_MAX_LENGTH)
    question_options: Annotated[list[TaskQuestionOption], AfterValidator(_unique_question_options)] = Field(
        default_factory=list, max_length=TASK_QUESTION_MAX_OPTIONS,
    )
    question_step_ref: WireSafeRef | None = None
    reason_code: str | None = None
    trace_id: WireSafeRef | None = None
    model_profile: TaskModelConfigurationData | None = None
    mcp: ConversationMessageMcp | None = None
    control_decision: TaskControlDecisionData | None = None

    @model_validator(mode="after")
    def validate_public_question(self) -> "TaskSummaryData":
        """问题与所有选项一起读取，字段拆分不能绕过正文安全边界。"""
        _validate_task_question_content(question=self.question, options=self.question_options)
        return self


class TaskListData(StrictSchema):
    """有界账户任务列表，正文须通过结果读取用例重新授权。"""

    items: list[TaskSummaryData]


class TaskRerunMaterialsData(StrictSchema):
    """再次执行的草稿材料，附件按原件引用复用，知识来源仍是本次发送时的选择。"""

    task_ref: WireSafeRef
    conversation_id: WireSafeRef
    attachments: tuple[MessageAttachment, ...] = Field(max_length=ATTACHMENT_MAX_COUNT)
    knowledge: ConversationMessageKnowledge


class WorkbenchTaskSummaryData(TaskSummaryData):
    """工作台的历史显示身份，正式对外接口仍使用原普通任务结构。"""

    agent: AgentIdentity | None = None
    branch: BranchSummary | None = None
    parallel: bool = False
    web_enabled: bool = False


class TaskPageData(StrictSchema):
    """工作台任务目录页，包含当前页条目和后续页游标。"""

    items: list[WorkbenchTaskSummaryData]
    has_more: bool = False
    next_before_task_ref: WireSafeRef | None = None


class TaskProgressEventData(StrictSchema):
    """本人可见的当前轮窄事件；不含工具名称、错误文字或任何模型与来源正文。"""

    sequence: int = Field(ge=1)
    round_number: int = Field(ge=1)
    kind: Literal["model", "tool", "delegation", "validation"]
    state: Literal["dispatched", "completed", "unknown"]
    created_at: WireDateTime
    completed_at: WireDateTime | None = None


class TaskProgressData(StrictSchema):
    """当前账户可读的安全进度；问题与回答须另行实时核验全部来源权限。"""

    task_ref: WireSafeRef
    conversation_id: WireSafeRef
    goal: str
    state: TaskStateValue
    revision: int = Field(ge=1)
    created_at: WireDateTime
    updated_at: WireDateTime
    round_number: int = Field(ge=1)
    model_calls: int = Field(ge=0)
    tool_calls: int = Field(ge=0)
    requires_input: bool
    reason_code: str | None = None
    trace_id: WireSafeRef | None = None
    events_truncated: bool
    events: list[TaskProgressEventData] = Field(max_length=200)
    latest_event: TaskProgressEventData | None = None
    mcp: ConversationMessageMcp | None = None
    control_decision: TaskControlDecisionData | None = None


class TaskLinkedProgressData(TaskProgressData):
    """工作台消息关联与原模型参数；原消息及其轮次仍是历史事实，正文必须实时授权。"""

    agent: AgentIdentity | None = None
    branch: BranchSummary | None = None
    parallel: bool = False
    web_enabled: bool = False
    latest_message_id: WireSafeRef | None = None
    model_profile: TaskModelConfigurationData | None = None


class TaskResultData(StrictSchema):
    """本轮任务状态及已核验结果。等待补件时可读取已核内容、引用和限制。"""

    task_ref: WireSafeRef
    state: TaskStateValue
    outputs: tuple[Annotated[TaskOutput, Field(discriminator="kind")], ...] = Field(max_length=MAX_TASK_OUTPUTS)
    available_formats: dict[str, tuple[OutputFormat, ...]] = Field(default_factory=dict,
        description="以本轮 output_ref 为键列出各项输出当前支持的文件格式。")
    citations: list[SourceCitation] = Field(default_factory=list)
    direct_quotes: list[TaskDirectQuote] = Field(default_factory=list)
    calculations: list[TaskCalculation] = Field(default_factory=list)
    cards: list[DisplayCard] = Field(default_factory=list)
    limitations: list[str] = Field(default_factory=list)

    @property
    def text(self) -> str | None:
        """按发布顺序汇集可见内容，用于会话上下文与跨字段核验。"""
        return output_text(self.outputs) if self.outputs else None

    @model_validator(mode="after")
    def validate_public_content(self) -> "TaskResultData":
        """按当前策略核验已授权的当前或历史结果，不改写持久原值。"""
        if self.available_formats.keys() - {output.output_ref for output in self.outputs}:
            raise ValueError("文件格式仅能关联本轮输出")
        if self.outputs:
            validate_outputs(self.outputs)
            validate_output_evidence(self.outputs, {c.citation_id for c in self.citations}, len(self.limitations))
        validate_published_content(self.outputs, limitations=self.limitations, direct_quotes=self.direct_quotes,
                                   calculations=self.calculations)
        return self


class TaskRoundData(StrictSchema):
    """消息绑定轮次的授权展示；只有当前轮仍为 waiting_input 时才允许补答其问题。"""

    task_ref: WireSafeRef
    round_number: int = Field(ge=1)
    revision: int = Field(ge=1)
    state: TaskStateValue
    is_current: bool
    question_answer: TaskQuestionResponse | None = None
    question: str | None = Field(default=None, min_length=1, max_length=TASK_QUESTION_MAX_LENGTH)
    question_options: Annotated[list[TaskQuestionOption], AfterValidator(_unique_question_options)] = Field(
        default_factory=list, max_length=TASK_QUESTION_MAX_OPTIONS,
    )
    question_step_ref: WireSafeRef | None = None
    reason_code: str | None = None
    trace_id: WireSafeRef | None = None
    result: TaskResultData
    mcp: ConversationMessageMcp | None = None
    control_decision: TaskControlDecisionData | None = None

    @model_validator(mode="after")
    def validate_public_question(self) -> "TaskRoundData":
        """历史问题保留原内容，公开读取仍按当前完整展示组核验。"""
        _validate_task_question_content(question=self.question, options=self.question_options,
                                        report_body=self.result.text, limitations=self.result.limitations)
        return self


class TaskEventData(StrictSchema):
    """进度事件不暴露模型输入、原响应或隐藏推理。"""

    sequence: int
    round_number: int
    kind: str
    state: str
    created_at: datetime
    completed_at: datetime | None = None
    tool_ref: str | None = None
    reason_code: str | None = None
    reading_coverage: list[ReadingCoverage] = Field(default_factory=list)


class TaskEventsData(StrictSchema):
    """同一任务可以包含多次资料调用和模型判断。"""

    task_ref: WireSafeRef
    items: list[TaskEventData]
