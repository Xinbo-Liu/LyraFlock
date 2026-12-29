"""工作台聊天回收目录及状态操作的公开返回值，不包含消息或答案正文。"""

from typing import Literal

from pydantic import Field

from app.schemas.common import StrictSchema, WireDateTime


class ConversationTrashItem(StrictSchema):
    """当前账户可恢复的单条聊天及固定到期时间。"""

    conversation_id: str
    title: str
    deleted_at: WireDateTime
    expires_at: WireDateTime


class ConversationTrashPage(StrictSchema):
    """按删除时间倒序的有界回收目录。"""

    items: list[ConversationTrashItem]
    next_before_conversation_id: str | None = None
    limit: int = Field(ge=1, le=100)


class ConversationRecycleResult(StrictSchema):
    """只确认已提交的记录状态，不表示重新执行任务。"""

    conversation_id: str
    state: Literal["restored", "purged"]
