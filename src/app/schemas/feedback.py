"""用户可复制的精确反馈引用；不包含正文，也不赋予正文或日志读取权限。"""

from typing import Literal

from pydantic import Field

from app.schemas.common import StrictSchema, WireDateTime, WireSafeRef


class FeedbackReference(StrictSchema):
    """缺失的旧关联保持为空；原轮与当前查看轮分别记录，不改写历史事实。"""

    format_version: Literal[1] = 1
    conversation_id: WireSafeRef
    message_id: WireSafeRef | None = None
    task_ref: WireSafeRef | None = None
    original_round_number: int | None = Field(default=None, ge=1)
    viewed_round_number: int | None = Field(default=None, ge=1)
    current_round_number: int | None = Field(default=None, ge=1)
    trace_id: WireSafeRef | None = None
    task_trace_id: WireSafeRef | None = None
    created_at: WireDateTime
    task_revision: int | None = Field(default=None, ge=1)
