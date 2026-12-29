"""会话缺失对象和有界 Store 调用的运行边界测试。"""

from __future__ import annotations

import pytest

from agent_contracts.runtime.native_model import MessageRole
from app.application.tasks.policy import TASK_POLICY
from app.schemas.conversation import ConversationMessageCreate
from app.schemas.window import ConversationCreateRequest
from tests.unit.conversation.conversation_api_test_support import (
    _await_message_task,
    _CapturingModelGateway,
    _create_direct_conversation,
    _direct_conversation_service,
    _get_direct_conversation,
    _list_direct_conversations,
    _NoUnpagedReadConversationStore,
    _send_direct_message,
)
from tests.unit.conversation.conversation_api_test_support import (
    postgres_conversation_context as postgres_conversation_context,
)

pytestmark = [pytest.mark.integration, pytest.mark.anyio, pytest.mark.usefixtures("postgres_conversation_context")]


async def test_conversation_service_uses_bounded_store_methods_without_unpaged_reads() -> None:
    """列表、详情和发送只用有界读取，模型短窗按任务策略保留最近的用户及助手正文。"""
    store = _NoUnpagedReadConversationStore()
    model_gateway = _CapturingModelGateway(answer_text="模型替身回答")
    service = await _direct_conversation_service(model_gateway, store=store)
    created = await _create_direct_conversation(service, ConversationCreateRequest(), "trc_unit")
    for index in range(8):
        accepted = await _send_direct_message(
            service,
            created.conversation_id,
            ConversationMessageCreate(message_text=f"模型上下文测试 {index}"),
            "trc_unit",
        )
        await _await_message_task(service, accepted)
    last_request_messages = model_gateway.requests[-1].messages
    assert last_request_messages[-1].role is MessageRole.USER
    assert last_request_messages[-1].content_text == "模型上下文测试 7"
    history_messages = tuple(
        message for message in last_request_messages[:-1]
        if message.role in {MessageRole.USER, MessageRole.ASSISTANT}
    )
    assert len(history_messages) == TASK_POLICY.history_messages
    assert all(message.content_text for message in history_messages)
    assert history_messages[0].role is MessageRole.USER
    assert history_messages[0].content_text == "模型上下文测试 1"
    assert history_messages[-1].role is MessageRole.ASSISTANT
    assert history_messages[-1].content_text == "模型替身回答"
    history = await _list_direct_conversations(service, limit=1)
    detail = await _get_direct_conversation(service, created.conversation_id, message_limit=2)
    assert len(history.conversations) == 1
    assert len(detail.messages) == 2
    assert len(model_gateway.requests) == 8
