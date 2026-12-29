"""将首条用户消息整理为二十字符短标题；标题与首问在同一事务中保存。"""

from __future__ import annotations

from typing import TYPE_CHECKING

from app.schemas.conversation import MessageRole

if TYPE_CHECKING:
    from app.application.conversation.contracts import StoredConversation


def first_question_title(question: str) -> str:
    """首问受理即显示整理空白后的前二十个字符，空会话使用统一名称。"""
    return " ".join(question.split())[:20].rstrip() or "新对话"


def initial_conversation_title(conversation: StoredConversation) -> tuple[str, str | None]:
    """创建带历史的会话时保留已定首问，尚无种子时按原消息顺序确定。"""
    if conversation.title_seed_message_id is None:
        for message in conversation.messages:
            if message.role is MessageRole.USER:
                return first_question_title(message.content_text or ""), message.message_id
    return conversation.title, conversation.title_seed_message_id
