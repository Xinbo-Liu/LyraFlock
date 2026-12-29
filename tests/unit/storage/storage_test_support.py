"""会话存储测试共用的稳定业务对象构造器。"""

from __future__ import annotations

from datetime import UTC, datetime

from app.application.conversation.contracts import StoredMessage
from app.schemas.conversation import MessageFinishReason, MessageRole


def stored_message(message_id: str, role: MessageRole, text: str) -> StoredMessage:
    """构造固定时间、完成态且不含展示卡片的合成持久化消息。

    参数:
        message_id（str）表示测试场景中的稳定消息引用。
        role（MessageRole）表示消息所属的会话角色。
        text（str）表示持久化正文，并参与预期业务对象断言。

    返回:
        StoredMessage: 使用固定 UTC 时间和由消息引用派生内容摘要的完成态消息。
    """

    return StoredMessage(
        message_id=message_id,
        role=role,
        created_at=datetime(2026, 7, 1, tzinfo=UTC),
        finish_reason=MessageFinishReason.COMPLETED,
        content_hash=f"hash_{message_id}",
        content_text=text,
    )
