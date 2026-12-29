"""工作台轮次目录与步骤页的安全投影；不承载模型原始输入、响应或来源正文。"""

from datetime import datetime
from enum import StrEnum
from typing import Literal

from pydantic import Field

from agent_contracts.tasks.models import ReadingCoverage
from agent_runtime.state import RuntimeLimits
from app.application.tasks.models import TaskConsumption, TaskModel, TaskState, TaskTokenUsage
from app.application.tasks.policy import TASK_POLICY
from app.schemas.attachments import ATTACHMENT_MAX_COUNT, AttachmentFilename
from app.schemas.common import StrictSchema


class TaskHistoryRound(TaskModel):
    """一轮固定预算、生命周期和真实计量；历史轮只读。"""

    round_number: int = Field(ge=1)
    state: TaskState
    started_at: datetime
    updated_at: datetime
    deadline_at: datetime
    timeout_seconds: int = Field(ge=1)
    limits: RuntimeLimits
    usage: TaskConsumption
    reason_code: str | None = None


class TaskHistoryPage(StrictSchema):
    """按轮次倒序分页，并携带同一读取快照的当前轮和累计用量。"""

    task_ref: str
    current_round: int = Field(ge=1)
    revision: int = Field(ge=1)
    total_usage: TaskConsumption | None
    items: tuple[TaskHistoryRound, ...] = Field(max_length=TASK_POLICY.history_rounds)
    next_before_round: int | None = None


class TaskRejectionIssue(TaskModel):
    """服务端固定错误类别、规则身份与字段位置；不回显非法输入或异常详情。"""

    code: str = Field(pattern=r"^[a-z_]{1,80}$")
    field: str = Field(pattern=r"^(?:\$|[a-z_.0-9]{1,128})$")
    index: int | None = Field(default=None, ge=0)
    rule_id: str | None = Field(default=None, pattern=r"^[a-z_]{1,80}$")


class TaskActivityKind(StrEnum):
    """聊天可呈现的业务动作。已知工具沿用其公开身份，其他工具只区分是否有阅读事实。"""

    ATTACHMENT = "attachment.read"
    PREPARE = "task.prepare_answer"
    QUESTION = "task.ask_user"
    SEARCH = "knowledge.search"
    CALCULATE = "calculator.compute"
    READING = "reading"
    TOOL = "tool"
    DELEGATION = "delegation"
    VALIDATION = "validation"
    REQUEST = "request"


def task_activity(kind: str, tool_ref: str | None, *, interrupted: bool, has_coverage: bool) -> TaskActivityKind | None:
    """普通模型调用和例行回答核验只在执行记录中保留，异常仍可在聊天中回看。"""
    if kind == "model":
        return TaskActivityKind.REQUEST if interrupted else None
    if kind == "validation":
        return TaskActivityKind.VALIDATION if interrupted else None
    if kind == "delegation":
        return TaskActivityKind.DELEGATION
    if tool_ref == "task.prepare_document":
        return TaskActivityKind.PREPARE
    if tool_ref and '.' in tool_ref and tool_ref in TaskActivityKind:
        return TaskActivityKind(tool_ref)
    return TaskActivityKind.READING if has_coverage else TaskActivityKind.TOOL


class TaskHistoryEvent(TaskModel):
    """一个步骤的公开过程事实，执行状态与业务结果分别表达。

    completed_at 是步骤被记录为 completed 或 unknown 时的更新时间；未知结果的记录时间不证明远端执行结束。
    """

    sequence: int = Field(ge=1)
    parent_sequence: int | None = Field(default=None, ge=1)
    activity: TaskActivityKind | None = None
    round_number: int = Field(ge=1)
    kind: Literal["model", "tool", "delegation", "validation"]
    state: Literal["dispatched", "completed", "unknown"]
    created_at: datetime
    completed_at: datetime | None = None
    tool_ref: str | None = None
    result_status: Literal["success", "unavailable", "rejected", "needs_input"] | None = None
    reason_code: str | None = None
    rejection_category: str | None = None
    rejection_count: int | None = Field(default=None, ge=1)
    issues: tuple[TaskRejectionIssue, ...] = ()
    model_calls: int = Field(default=0, ge=0)
    token_usage: TaskTokenUsage = Field(default_factory=TaskTokenUsage)
    reading_coverage: tuple[ReadingCoverage, ...] = ()
    attachment_number: int | None = Field(default=None, ge=1, le=ATTACHMENT_MAX_COUNT)
    attachment_filename: AttachmentFilename | None = None


class TaskAttachmentReading(StrictSchema):
    """同轮同版附件的去重阅读回执。正文范围和已登记图片分别核算。"""

    attachment_number: int = Field(ge=1, le=ATTACHMENT_MAX_COUNT)
    filename: AttachmentFilename | None = None
    text_state: Literal["complete", "partial", "unavailable"] | None = None
    characters: int | None = Field(default=None, ge=0)
    images_read: int = Field(ge=0)
    images_total: int = Field(ge=0)


class TaskHistoryEvents(StrictSchema):
    """同一轮的安全步骤按开始顺序排列。before 向前回看，after 从已闭合区间末尾续读。"""

    task_ref: str
    round_number: int = Field(ge=1)
    revision: int = Field(ge=1)
    items: tuple[TaskHistoryEvent, ...] = Field(max_length=TASK_POLICY.history_events)
    attachment_readings: tuple[TaskAttachmentReading, ...] = ()
    next_before_sequence: int | None = None
    next_after_sequence: int | None = None
    resume_after_sequence: int | None = None
