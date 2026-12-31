"""定义会话数据、消息交互请求与前端展示结构，校验公开输出边界。

公开会话数据包含会话与消息引用、可见历史正文、任务轮次关联和业务展示模型。
授权历史保留用户原输入；任务派生答案由任务结果入口按当前权限读取。
公开输出不暴露模型原始响应、资料内部观察、工具内部结果、内部策略或执行凭据。
"""

from decimal import Decimal
from enum import StrEnum
from typing import Annotated, Literal

from pydantic import AfterValidator, ConfigDict, Field, StringConstraints, field_validator, model_validator

from agent_contracts.tasks.models import (
    TASK_QUESTION_OPTION_ID_MAX_LENGTH,
    TASK_QUESTION_OPTION_ID_PATTERN,
    TaskQuestionOption,
    validate_question_option_id,
)
from app.policies.assistant_output import (
    validate_public_assistant_content_join,
    validate_public_assistant_content_security,
    validate_public_assistant_markdown_security,
)
from app.policies.task_output import validate_task_question_content
from app.schemas.agents import AgentChoice
from app.schemas.assistant_output import validate_public_assistant_output_text
from app.schemas.attachments import ATTACHMENT_OVERVIEW, AttachmentRefs, MessageAttachment
from app.schemas.citations import SourceCitation
from app.schemas.common import (
    JsonValuePath,
    StrictSchema,
    WireDateTime,
    WireIdempotencyRef,
    WireSafeRef,
    now_utc,
    validate_safe_reference_text,
)
from app.schemas.identity import Digest
from app.schemas.limits import (
    CONVERSATION_DETAIL_DEFAULT_MESSAGE_LIMIT,
    CONVERSATION_DETAIL_MAX_MESSAGE_LIMIT,
    CONVERSATION_LIST_DEFAULT_LIMIT,
    CONVERSATION_LIST_MAX_LIMIT,
    PUBLIC_ANSWER_TEXT_MAX_CHARS,
    USER_MESSAGE_TEXT_MAX_CHARS,
)
from app.schemas.message_knowledge import ConversationMessageKnowledge, WorkbenchUploadSelection
from app.schemas.message_mcp import ConversationMessageMcp
from app.schemas.model_configuration import ModelProfileSelection
from app.schemas.web import WebChoice

type DisplayRowValue = Annotated[str, Field(max_length=4000)] | int | float | bool | None
type DisplayRow = Annotated[
    dict[Annotated[str, Field(min_length=1, max_length=64, pattern=r"^[^\r\n]+$")], DisplayRowValue],
    Field(min_length=1, max_length=40),
]


def _display_columns(rows: list[dict[str, DisplayRowValue]]) -> tuple[str, ...]:
    """按浏览器 Object.keys 的顺序合并列；数组下标键先升序，其余按首次出现排序。"""
    columns: dict[str, None] = {}
    for row in rows:
        indices = {key: int(key) for key in row if key.isascii() and key.isdecimal()
                   and key == str(int(key)) and int(key) < 2**32 - 1}
        for key in (*sorted(indices, key=indices.__getitem__), *(key for key in row if key not in indices)):
            columns.setdefault(key, None)
    return tuple(columns)


def _display_row_text(value: DisplayRowValue) -> str:
    """按浏览器读取 JSON 后的标量形态检测；数值原值与类型保持不变。"""
    if value is None:
        return ""
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, str):
        return value
    # 浏览器先将整数和浮点读为 binary64。复用最短往返数字，仅调整 ECMAScript 的记数格式。
    text = str(float(str(value)))
    number = Decimal(text)
    if number.is_zero():
        return "0"
    if not number.is_finite():
        return str(number)
    # String(number) 在 [1e-6, 1e21) 内使用普通十进制，区间外保留带符号的指数。
    if -6 <= number.adjusted() < 21:
        text = format(number, "f")
        return text.rstrip("0").rstrip(".") if "." in text else text
    mantissa, _, exponent = text.partition("e")
    return f"{mantissa.removesuffix('.0')}e{int(exponent):+d}"


class _ConversationSchema(StrictSchema):
    """正式 DTO 在公开边界重新校验内部实例，避免可变嵌套值绕过内容及类型限制。"""

    model_config = ConfigDict(revalidate_instances="always")


class MessageFinishReason(StrEnum):
    """公开会话使用的消息结束原因枚举。"""

    COMPLETED = "completed"
    LENGTH_LIMIT = "length_limit"
    TASK_HANDOFF = "task_handoff"
    CANCELLED = "cancelled"
    ERROR = "error"
    TIMEOUT = "timeout"
    CONTENT_FILTERED = "content_filtered"


class MessageRole(StrEnum):
    """会话消息发言方枚举。"""

    USER = "user"
    ASSISTANT = "assistant"


class NewTaskInteraction(_ConversationSchema):
    """明确把本条消息作为新目标，不由模型猜测它是否补答历史任务。"""

    kind: Literal["new_task"] = "new_task"
    expected_control_version: str | None = Field(default=None, min_length=1, max_length=64)
    selected_task_ref: WireSafeRef | None = None
    origin_task_ref: WireSafeRef | None = None


class TaskQuestionAnswerInput(_ConversationSchema):
    """卡片选择与自由文本分别提交，选项标签由原问题决定。"""

    selected_option_id: Annotated[
        str,
        StringConstraints(min_length=1, max_length=TASK_QUESTION_OPTION_ID_MAX_LENGTH,
                          pattern=TASK_QUESTION_OPTION_ID_PATTERN),
        AfterValidator(validate_question_option_id),
    ] | None = None
    text: str = Field(default="", max_length=16000)


class AmendTaskInteraction(_ConversationSchema):
    """主动补充原任务，绑定所见轮次，普通执行进度不改变目标。"""

    kind: Literal["amend_task"] = "amend_task"
    task_ref: WireSafeRef
    round_number: int = Field(ge=1)


class AnswerTaskInteraction(_ConversationSchema):
    """补答绑定用户实际看到的原任务、轮次与问题。"""

    kind: Literal["answer_task"] = "answer_task"
    task_ref: WireSafeRef
    round_number: int = Field(ge=1)
    question_step_ref: WireSafeRef
    expected_revision: int = Field(ge=1)
    answer: TaskQuestionAnswerInput


class ConversationMessageCreate(_ConversationSchema):
    """发送会话消息的请求体。

    字段:
        message_text（str | None）用于新目标或主动补充。补答由 interaction.answer 提交选项身份与自由文本，
            服务端按原选项生成会话回答记录。请求幂等身份使用规范摘要。
        idempotency_key_ref（str | None）表示脱敏幂等引用，不得超过 128 字符，且不得包含 URL、路径或连接串。
        knowledge（ConversationMessageKnowledge | None）表示本次资料选择；新目标携带或沿用短窗附件时，
            仅显式选库才联用知识资料；无附件且未声明资料选择时采用会话默认范围。补答继承原任务范围。
    """

    message_text: str | None = Field(
        default=None,
        min_length=1,
        max_length=USER_MESSAGE_TEXT_MAX_CHARS,
        description="新目标或主动补充的文字。回应追问通过 interaction.answer 提交",
    )
    model_profile: ModelProfileSelection | None = Field(default=None, description="新任务的模型档位与配置修订")
    idempotency_key_ref: WireIdempotencyRef | None = Field(
        default=None,
        description="幂等引用",
    )
    interaction: Annotated[
        NewTaskInteraction | AnswerTaskInteraction | AmendTaskInteraction, Field(discriminator="kind")
    ] = Field(default_factory=NewTaskInteraction, description="开始新目标、补充当前任务或回答原问题")
    knowledge: ConversationMessageKnowledge | None = Field(
        default=None,
        description="本次资料选择；附件仅在显式选库时联用知识资料，无附件且未声明资料选择时采用会话默认范围",
    )
    attachment_refs: AttachmentRefs = Field(default_factory=list, description="本次选择的会话私有附件")
    mcp: ConversationMessageMcp | None = Field(
        default=None, description="本次 MCP 服务选择；新任务未声明或为空时不发起 MCP 查询，补答继承原选择"
    )

    @property
    def task_goal(self) -> str:
        """只发送附件时以简短概览受理；幂等身份仍按原始请求计算。"""
        if self.message_text and self.message_text.strip():
            return self.message_text
        if self.attachment_refs and not isinstance(self.interaction, NewTaskInteraction):
            return "已补充原件，请继续原任务。"
        return ATTACHMENT_OVERVIEW if self.attachment_refs else ""

    @model_validator(mode="after")
    def require_reply_idempotency(self) -> "ConversationMessageCreate":
        """补答重试必须沿用明确幂等键，避免断线后生成第二次受理。"""
        if isinstance(self.interaction, AnswerTaskInteraction):
            answer = self.interaction.answer
            if not (answer.selected_option_id or answer.text.strip() or self.attachment_refs):
                raise ValueError("请选择一个选项、填写回答或提交补充原件")
        if not isinstance(self.interaction, AnswerTaskInteraction) and not self.task_goal:
            raise ValueError("请填写消息或选择本会话的附件")
        if isinstance(self.interaction, AnswerTaskInteraction) and self.message_text is not None:
            raise ValueError("补答只接受 interaction.answer")
        if not isinstance(self.interaction, NewTaskInteraction) and self.idempotency_key_ref is None:
            raise ValueError("向原任务提交输入必须携带稳定幂等引用")
        if not isinstance(self.interaction, NewTaskInteraction) and self.model_profile is not None:
            raise ValueError("补充和回答均沿用原任务模型配置")
        return self


class WorkbenchMessageCreate(ConversationMessageCreate):
    """工作台可把新问题绑定到本次上传，复用普通会话消息的受理和幂等回执。"""

    web: WebChoice | None = None
    upload_question: WorkbenchUploadSelection | None = None
    parallel: bool = False
    agent: AgentChoice | None = None
    agent_revision: int | None = Field(default=None, ge=0, le=2147483647)

    @model_validator(mode="after")
    def require_upload_request(self) -> "WorkbenchMessageCreate":
        """上传提问有唯一目标集合，只能作为有重传身份的新问题提交。"""
        if self.web is not None and (
            type(self) is not WorkbenchMessageCreate or self.parallel or self.upload_question is not None
            or self.mcp is not None or not isinstance(self.interaction, NewTaskInteraction)
            or not self.interaction.expected_control_version or self.idempotency_key_ref is None
            or (self.agent is not None and self.agent.preview)
        ):
            raise ValueError("网页检索仅适用于有幂等引用的工作台前台新任务，不可与其他外部服务混用")
        if self.parallel and (not isinstance(self.interaction, NewTaskInteraction)
                              or self.interaction.selected_task_ref is not None or self.idempotency_key_ref is None):
            raise ValueError("独立并行仅适用于带幂等身份且不替换旧任务的新目标")
        if (self.agent is not None or self.agent_revision is not None) and (
            not isinstance(self.interaction, NewTaskInteraction) or self.idempotency_key_ref is None
        ):
            raise ValueError("只有带幂等引用的新任务可指定智能体，补答沿用原任务身份")
        if self.upload_question is not None and (
            not isinstance(self.interaction, NewTaskInteraction) or self.idempotency_key_ref is None
            or self.knowledge is not None or self.attachment_refs
        ):
            raise ValueError("上传提问必须作为有幂等引用的新问题提交，并仅使用原上传选件")
        return self


class ConversationCreateData(_ConversationSchema):
    """会话创建响应 `data`。

    字段:
        conversation_id（str）表示会话引用。
        context_snapshot_ref（str）表示服务端生成的上下文快照引用。
        context_snapshot_hash（str）表示上下文快照完整性摘要。
        audit_ref（str）表示会话创建审计引用，不重复外层 `trace_id`。
    """

    conversation_id: WireSafeRef = Field(description="会话引用")
    context_snapshot_ref: WireSafeRef = Field(description="上下文快照引用")
    context_snapshot_hash: Digest = Field(description="上下文快照摘要")
    audit_ref: WireSafeRef = Field(description="审计引用")

    @field_validator("context_snapshot_hash")
    @classmethod
    def _validate_context_snapshot_hash(cls, value: str) -> str:
        """摘要保留独立编码合同，并执行公开引用的安全检查。"""
        return validate_safe_reference_text(value, "context_snapshot_hash")


class MessageRefSummary(_ConversationSchema):
    """会话详情中的消息引用摘要。

    字段:
        message_id（str）表示消息引用。
        role（MessageRole）表示消息发言方。
        created_at（datetime）表示服务端记录的创建时间。
        finish_reason（MessageFinishReason）表示消息结束原因。
        citation_count（int）表示消息关联引用数量。
        task_count（int）表示消息关联任务数量。
    """

    message_id: WireSafeRef = Field(description="消息引用")
    role: MessageRole = Field(description="消息发言方")
    created_at: WireDateTime = Field(default_factory=now_utc, description="创建时间")
    finish_reason: MessageFinishReason = Field(description="消息结束原因")
    citation_count: int = Field(ge=0, description="引用数量")
    task_count: int = Field(ge=0, description="任务数量")


class QuestionReplyReference(_ConversationSchema):
    """补答消息指向原问题，关系来自受理回执而非消息正文。"""

    task_ref: WireSafeRef
    round_number: int = Field(ge=1)
    question_step_ref: WireSafeRef


class ConversationMessageHistoryItem(_ConversationSchema):
    """会话历史中的可恢复消息。

    字段:
        message_id（str）表示消息引用。
        role（MessageRole）表示用户或助手发言方。
        created_at（datetime）表示服务端记录的创建时间。
        finish_reason（MessageFinishReason）表示消息结束原因。
        citation_count（int）表示消息关联引用数量。
        task_count（int）表示消息关联任务数量。
        text（str）表示前端可恢复展示的用户可见文本。
        display（ConversationMessageDisplay）记录用户附送的原件或已授权回答的展示卡片。
    """

    message_id: WireSafeRef = Field(description="消息引用")
    role: MessageRole = Field(description="消息发言方")
    created_at: WireDateTime = Field(default_factory=now_utc, description="创建时间")
    finish_reason: MessageFinishReason = Field(description="消息结束原因")
    citation_count: int = Field(ge=0, description="引用数量")
    task_count: int = Field(ge=0, description="任务数量")
    text: str = Field(default="", max_length=PUBLIC_ANSWER_TEXT_MAX_CHARS, description="用户可见文本")
    display: "ConversationMessageDisplay" = Field(
        default_factory=lambda: ConversationMessageDisplay(),
        description="展示模型",
    )
    reply_to_question: QuestionReplyReference | None = None

    @model_validator(mode="after")
    def validate_assistant_text(self) -> "ConversationMessageHistoryItem":
        """校验助手历史文本仍满足公开回答边界。

        返回:
            ConversationMessageHistoryItem: 助手文本通过公开回答安全校验后的历史项；用户消息保持原样，
            便于前端恢复用户自己输入的内容。
        """

        if self.role is MessageRole.ASSISTANT and self.text:
            validate_public_assistant_markdown_security(self.text, "text")
        return self


class ConversationSummaryData(_ConversationSchema):
    """会话历史列表项。

    字段:
        conversation_id（str）表示会话引用。
        created_at（datetime）表示会话创建时间。
        updated_at（datetime）表示会话最近更新时间。
        message_count（int）表示会话消息数量。
        last_message_preview（str）表示最近一条可读用户可见消息的短摘要；没有可读文本时为空字符串。
        title（str）表示首条用户消息规范化后最多 20 字符的标题，空会话为“新对话”。
    """

    conversation_id: WireSafeRef = Field(description="会话引用")
    created_at: WireDateTime = Field(default_factory=now_utc, description="创建时间")
    updated_at: WireDateTime = Field(default_factory=now_utc, description="更新时间")
    message_count: int = Field(ge=0, description="消息数量")
    last_message_preview: str = Field(default="", max_length=80, description="可读历史摘要或空字符串")
    title: str = Field(min_length=1, max_length=20, description="首条用户消息规范化后的标题；空会话为新对话")


class ConversationListData(_ConversationSchema):
    """会话历史列表响应 `data`。

    字段:
        conversations（list[ConversationSummaryData]）表示按更新时间倒序排列的会话可读摘要。
        has_more（bool）表示当前窗口后方是否还有更早会话摘要。
        next_before_conversation_id（str | None）表示读取更早会话时使用的游标；无更多数据时为 `None`。
        limit（int）表示响应使用的会话列表窗口大小。
    """

    conversations: list[ConversationSummaryData] = Field(
        default_factory=list,
        max_length=CONVERSATION_LIST_MAX_LIMIT,
        description="会话可读摘要列表",
    )
    has_more: bool = Field(default=False, description="是否还有更早会话")
    next_before_conversation_id: WireSafeRef | None = Field(
        default=None,
        title="下一页之前的会话 ID",
        description="下一页会话游标",
    )
    limit: int = Field(
        default=CONVERSATION_LIST_DEFAULT_LIMIT,
        ge=1,
        le=CONVERSATION_LIST_MAX_LIMIT,
        description="响应会话列表窗口大小",
    )


class ConversationDeleteData(_ConversationSchema):
    """会话删除响应 `data`。

    字段:
        conversation_id（str）表示被软删除的会话引用。
        deleted（bool）表示删除请求已生效；重复删除时仍为 `True`。
        deleted_at（datetime）表示会话进入软删除状态的服务端时间。
    """

    conversation_id: WireSafeRef = Field(description="会话引用")
    deleted: Literal[True] = Field(description="是否已删除")
    deleted_at: WireDateTime = Field(description="删除时间")


TaskStateValue = Literal["queued", "running", "waiting_input", "completed", "cancelled", "revoked", "failed"]


class ConversationTaskTarget(_ConversationSchema):
    """当前获权的任务目标与可执行动作，补答仍绑定原问题身份。"""

    task_ref: WireSafeRef
    goal: str
    state: TaskStateValue
    round_number: int
    revision: int
    reason_code: str | None = None
    question: str | None = None
    question_step_ref: WireSafeRef | None = None
    question_options: list[TaskQuestionOption] = Field(default_factory=list)
    mcp: ConversationMessageMcp = Field(default_factory=ConversationMessageMcp)
    actions: list[Literal["retry", "stop", "answer", "again", "amend"]] = Field(default_factory=list)

    @model_validator(mode="after")
    def validate_question(self) -> "ConversationTaskTarget":
        """会话前台投影与原轮卡片遵循相同的公开问题边界。"""
        validate_task_question_content(question=self.question, options=self.question_options)
        return self


class ConversationTaskControl(_ConversationSchema):
    """前台控制与正文窗口独立；无法核实归属或资料时保留版本但不交付正文。"""

    version: str = "empty"
    current_task: ConversationTaskTarget | None = None
    unresolved_tasks: list[ConversationTaskTarget] = Field(default_factory=list)
    unavailable: bool = False


class ConversationDetailData(_ConversationSchema):
    """会话详情响应 `data`。

    字段:
        conversation_id（str）表示会话引用。
        context_snapshot_ref（str）表示上下文快照引用。
        context_snapshot_hash（str）表示上下文快照摘要。
        message_refs（list[MessageRefSummary]）表示按创建顺序返回的消息摘要。
        messages（list[ConversationMessageHistoryItem]）表示可恢复的用户可见消息。
        audit_ref（str）表示会话审计引用，不重复外层 `trace_id`。
        messages_has_more（bool）表示当前消息窗口前方是否还有更早消息。
        next_before_message_id（str | None）表示读取更早消息时使用的游标；无更多数据时为 `None`。
        message_limit（int）表示响应使用的消息窗口大小。
    """

    conversation_id: WireSafeRef = Field(description="会话引用")
    task_control: ConversationTaskControl = Field(default_factory=ConversationTaskControl)
    context_snapshot_ref: WireSafeRef = Field(description="上下文快照引用")
    context_snapshot_hash: Digest = Field(description="上下文快照摘要")
    message_refs: list[MessageRefSummary] = Field(
        default_factory=list,
        max_length=CONVERSATION_DETAIL_MAX_MESSAGE_LIMIT,
        description="消息摘要",
    )
    messages: list[ConversationMessageHistoryItem] = Field(
        default_factory=list,
        max_length=CONVERSATION_DETAIL_MAX_MESSAGE_LIMIT,
        description="可恢复消息",
    )
    audit_ref: WireSafeRef = Field(description="审计引用")
    messages_has_more: bool = Field(default=False, description="是否还有更早消息")
    next_before_message_id: WireSafeRef | None = Field(
        default=None,
        title="下一页之前的消息 ID",
        description="下一页消息游标",
    )
    message_limit: int = Field(
        default=CONVERSATION_DETAIL_DEFAULT_MESSAGE_LIMIT,
        ge=1,
        le=CONVERSATION_DETAIL_MAX_MESSAGE_LIMIT,
        description="响应会话详情消息窗口大小",
    )

    @field_validator("context_snapshot_hash")
    @classmethod
    def _validate_context_snapshot_hash(cls, value: str) -> str:
        """摘要保留独立编码合同，并执行公开引用的安全检查。"""
        return validate_safe_reference_text(value, "context_snapshot_hash")


class DisplayAction(_ConversationSchema):
    """消息展示交互按钮。

    字段:
        action_ref（str）表示按钮引用，用于关联同一展示卡片中的交互按钮。
        label（str）表示按钮主文本。
        description（str）表示按钮辅助说明。
        submit_text（str）表示点击按钮后提交到消息入口的文本。
    """

    action_ref: WireSafeRef = Field(description="按钮引用")
    label: str = Field(min_length=1, max_length=80, description="按钮文本")
    description: str = Field(min_length=1, max_length=300, description="按钮说明")
    submit_text: str = Field(min_length=1, max_length=200, description="按钮提交文本")

    @model_validator(mode="after")
    def validate_content_boundary(self) -> "DisplayAction":
        """同一按钮的标签、说明和提交文本不能拆分公开凭据。"""
        validate_public_assistant_content_join((self.label, self.description, self.submit_text), "action_content")
        return self

    @field_validator("action_ref", "label", "description", "submit_text")
    @classmethod
    def _validate_public_text(cls, value: str, info: object) -> str:
        """校验消息展示按钮引用与文本。

        参数:
            value（str）表示按钮引用、按钮文本、按钮说明或按钮提交文本。
            info（object）表示 Pydantic 字段上下文，用于读取当前字段名。

        返回:
            str: 保持通过公开内容及环境引用校验的原引用或文本。
        """

        field_name = getattr(info, "field_name", "field")
        return validate_public_assistant_output_text(value, field_name)


class DisplayCard(_ConversationSchema):
    """展示会话消息中的受理提示或业务结果。关联任务的卡片保留消息产生时的任务轮次。

    插件结果卡片可附带摘要。读取明细时使用原会话的结果引用，服务端核对结果归属与当前权限。
    """

    card_ref: WireSafeRef = Field(description="卡片引用")
    result_ref: WireSafeRef | None = Field(default=None, exclude_if=lambda value: value is None,
                                          description="原会话已采用的完整工具结果引用")
    result_path: JsonValuePath = Field(default_factory=list,
                                        description="插件指定的默认完整结果读取路径")
    source_tool: WireSafeRef | None = Field(default=None, exclude_if=lambda value: value is None,
                                            description="产出该组结果的原工具")
    result_contract_ref: WireSafeRef | None = Field(default=None, exclude_if=lambda value: value is None,
                                                    description="指定明细阅读方式的原结果合同")
    result_status: Literal["success", "empty", "degraded", "failed", "unavailable"] | None = Field(
        default=None, exclude_if=lambda value: value is None, description="原查询的业务结果状态")
    source_count: int | None = Field(default=None, ge=0, exclude_if=lambda value: value is None,
                                     description="原查询报告的来源数，未知时省略")
    title: str = Field(min_length=1, max_length=120, description="卡片标题")
    text: str = Field(min_length=1, max_length=1000, description="卡片正文")
    rows: list[DisplayRow] = Field(default_factory=list, max_length=100, description="表格行")
    actions: list[DisplayAction] = Field(default_factory=list, max_length=20, description="交互按钮")
    task_ref: WireSafeRef | None = Field(
        default=None, exclude_if=lambda value: value is None, description="统一任务引用；受理不表示答案已经完成"
    )
    task_round_number: int | None = Field(
        default=None,
        ge=1,
        exclude_if=lambda value: value is None,
        description="消息绑定的任务轮次，历史不随当前轮次改写",
    )

    @model_validator(mode="after")
    def _require_task_round(self) -> "DisplayCard":
        """校验任务轮次配对、卡片展示组合与结果路径。"""
        if (self.task_ref is None) != (self.task_round_number is None):
            raise ValueError("任务展示必须同时给出任务和轮次")
        validate_public_assistant_content_join((self.title, self.text), "card_content")
        for index, part in enumerate(self.result_path):
            if isinstance(part, str) and part.strip():
                validate_public_assistant_content_security(part, f"result_path.{index}")
        return self

    @field_validator("card_ref", "result_ref", "task_ref", "title", "text")
    @classmethod
    def _validate_public_text(cls, value: str | None, info: object) -> str | None:
        """校验消息展示卡片引用与文本。

        参数:
            value（str | None）表示展示关联引用、标题或正文。
            info（object）表示 Pydantic 字段上下文，用于读取当前字段名。

        返回:
            str | None: 保持已校验的原引用、文本或空关联。
        """

        if value is None:
            return None
        field_name = getattr(info, "field_name", "field")
        return validate_public_assistant_output_text(value, field_name)

    @field_validator("rows")
    @classmethod
    def _validate_rows(cls, value: list[dict[str, DisplayRowValue]]) -> list[dict[str, DisplayRowValue]]:
        """校验消息展示卡片表格行。

        参数:
            value（list[dict[str, DisplayRowValue]]）表示前端展示表格行集合。

        返回:
            list[dict[str, DisplayRowValue]]: 完成表头、单元格及行组合校验，保持原值与类型的表格行。
        """

        columns = _display_columns(value)
        for row_index, row in enumerate(value):
            if not 1 <= len(row) <= 40:
                raise ValueError("展示行必须包含 1～40 个字段")
            for column_index, key in enumerate(columns):
                if key not in row:
                    continue
                item = row[key]
                if not 1 <= len(key) <= 64 or "\r" in key or "\n" in key:
                    raise ValueError("展示行字段名必须是 1～64 字符且不含换行")
                field_name = f"rows.{row_index}.{column_index}"
                validate_public_assistant_output_text(key, field_name + ".name")
                if isinstance(item, str):
                    if len(item) > 4000:
                        raise ValueError("展示行字符串值不得超过 4000 字符")
                    if item:
                        validate_public_assistant_output_text(item, field_name + ".value")
            texts = tuple(_display_row_text(row.get(key)) for key in columns)
            for column_index, (key, text) in enumerate(zip(columns, texts, strict=True)):
                if key in row:
                    field_name = f"rows.{row_index}.{column_index}"
                    validate_public_assistant_content_join((key, text), field_name)
                    validate_public_assistant_content_join((key, ":", text), field_name)
            validate_public_assistant_content_join(texts, f"rows.{row_index}.values")
        validate_public_assistant_content_join(columns, "rows.names")
        return value


class ConversationMessageDisplay(_ConversationSchema):
    """消息前端展示模型。

    字段:
        cards（list[DisplayCard]）表示受理回执的任务关联卡片或已核权结果的业务卡片。
        attachments（list[MessageAttachment]）表示随用户消息发送的会话文件。
    """

    attachments: list[MessageAttachment] = Field(default_factory=list, max_length=8, description="此消息附送的会话文件")
    cards: list[DisplayCard] = Field(default_factory=list, max_length=20, description="展示卡片")


class ConversationMessageData(_ConversationSchema):
    """消息发送响应 `data`。

    字段:
        conversation_id（str）表示会话引用。
        message_id（str）表示该条助手响应消息引用。
        answer（str | None）表示受理回执文本；正式任务答案经轮次或结果接口读取。
        finish_reason（MessageFinishReason）表示该条助手响应的公开结束原因。
        display（ConversationMessageDisplay）表示前端可直接渲染的展示卡片和交互按钮。
    """

    conversation_id: WireSafeRef = Field(description="会话引用")
    message_id: WireSafeRef = Field(description="消息引用")
    answer: str | None = Field(
        default=None, max_length=PUBLIC_ANSWER_TEXT_MAX_CHARS,
        description="持久受理回执文本；正式答案按绑定任务轮次读取",
    )
    finish_reason: MessageFinishReason = Field(description="公开结束原因")
    display: ConversationMessageDisplay = Field(default_factory=ConversationMessageDisplay, description="展示模型")

    @model_validator(mode="after")
    def _validate_answer(self) -> "ConversationMessageData":
        """校验消息提交响应中的公开受理文本。

        参数:
            self 表示消息提交回执；本校验检查公开文字，不替代任务正文的来源授权。

        返回:
            ConversationMessageData: 通过公开文字校验的消息提交回执。
        """

        if self.answer is not None:
            validate_public_assistant_markdown_security(self.answer, "answer")
        return self


class ConversationCitationsData(_ConversationSchema):
    """当前可见消息所关联任务的原始引用，保持任务的来源身份与顺序。"""

    message_id: WireSafeRef
    citation_count: int = Field(ge=0)
    citations: list[SourceCitation]

    @model_validator(mode="after")
    def validate_complete_count(self) -> "ConversationCitationsData":
        """核对真实引用数量，不生成另一套引用序号。

        返回:
            ConversationCitationsData: 按任务结果原序返回的公开引用。
        """
        if self.citation_count != len(self.citations):
            raise ValueError("引用数量必须等于任务真实引用数量")
        return self


ConversationMessageHistoryItem.model_rebuild()
