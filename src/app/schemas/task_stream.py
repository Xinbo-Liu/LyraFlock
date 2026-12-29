"""任务轮次正文流的唯一公开事件合同；正文草稿与安全进度保持独立。"""

from typing import Literal

from pydantic import Field, model_validator

from app.schemas.common import StrictSchema, WireDateTime, WireSafeRef
from app.schemas.response import ErrorObject

type AnswerEventKind = Literal["answer.started", "answer.delta", "answer.reset", "round.finished"]


class TaskAnswerStreamEvent(StrictSchema):
    """已提交的可重放事件；任务、轮次与单调序号共同限定续读位置。

    ``answer.started``、``answer.delta`` 和 ``answer.reset`` 携带生成尝试 ``draft_ref``；
    只有增量包含 ``delta_text``。``round.finished`` 携带轮次状态，不包含草稿正文。
    事件不保存请求 Trace；每次订阅的诊断关联由响应头及连接错误提供。
    """

    event_id: WireSafeRef
    task_ref: WireSafeRef
    round_number: int = Field(ge=1)
    sequence: int = Field(ge=1)
    event_type: AnswerEventKind
    draft_ref: WireSafeRef | None = None
    delta_text: str | None = Field(default=None, max_length=4096)
    state: Literal["queued", "running", "waiting_input", "completed", "cancelled", "revoked", "failed"] | None = None
    created_at: WireDateTime

    @model_validator(mode="after")
    def validate_payload(self) -> "TaskAnswerStreamEvent":
        """校验生成尝试、增量正文与轮次状态分别对应允许的事件类型。"""
        if (self.event_type == "answer.delta") != (self.delta_text is not None):
            raise ValueError("正文仅允许出现在增量事件")
        if self.event_type.startswith("answer.") != (self.draft_ref is not None):
            raise ValueError("只有草稿事件携带生成尝试身份")
        if (self.event_type == "round.finished") != (self.state is not None):
            raise ValueError("轮次结束事件必须携带真实状态")
        return self


class TaskAnswerStreamError(StrictSchema):
    """连接错误不持久化、不推进游标；客户端清除草稿后按错误语义重新读取。"""

    event_type: Literal["stream.error"]
    task_ref: WireSafeRef
    round_number: int = Field(ge=1)
    trace_id: WireSafeRef
    error: ErrorObject
