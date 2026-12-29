"""PostgreSQL 会话历史的稳定分页、可读摘要、短窗恢复和公开文本过滤测试。"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

import pytest

from agent_contracts.runtime.native_model import ModelRequest
from app.application.conversation.contracts import StoredConversation, StoredMessage
from app.schemas.conversation import (
    ConversationMessageCreate,
    MessageFinishReason,
    MessageRole,
)
from app.schemas.window import ConversationCreateRequest
from tests.unit.conversation.conversation_api_test_support import (
    TEST_AUTHORIZATION_SPACE,
    _add_test_conversation,
    _await_message_task,
    _CapturingModelGateway,
    _create_direct_conversation,
    _direct_conversation_service,
    _get_direct_conversation,
    _postgres_store,
    _send_direct_message,
    _trusted_context,
)
from tests.unit.conversation.conversation_api_test_support import (
    postgres_conversation_context as postgres_conversation_context,
)

pytestmark = [pytest.mark.integration, pytest.mark.anyio, pytest.mark.usefixtures("postgres_conversation_context")]


def _native_text_messages(request: ModelRequest) -> tuple[dict[str, str], ...]:
    """只投影模型请求中的原生 user/assistant 正文，供精确核对已授权历史与当前问题。"""
    return tuple(
        {"role": message.role.value, "text": message.content_text}
        for message in request.messages
        if message.role.value in {"user", "assistant"} and message.content_text
    )


async def test_postgres_conversation_store_restores_visible_history() -> None:
    """PostgreSQL 会话存储应在服务重建后恢复用户可见历史和助手回答。"""
    await _postgres_store().database.astart()

    async def scenario() -> tuple[str, list[Any], str | None]:
        """创建会话、发送消息并用新服务实例读取历史。

        返回:
            tuple[str, list[Any]]: 会话引用和恢复出的可见消息列表。
        """
        first_service = await _direct_conversation_service(_CapturingModelGateway(), store=_postgres_store())
        created = await _create_direct_conversation(first_service, ConversationCreateRequest(), "trc_unit")
        submitted = await _send_direct_message(
            first_service, created.conversation_id, ConversationMessageCreate(message_text="请给出摘要"), "trc_unit"
        )
        await _await_message_task(first_service, submitted)
        restored_model = _CapturingModelGateway()
        second_service = await _direct_conversation_service(restored_model, store=_postgres_store())
        detail = await _get_direct_conversation(second_service, created.conversation_id)
        reference = detail.messages[-1].display.cards[0].task_ref
        assert reference is not None
        feedback = await second_service.message_feedback(
            created.conversation_id, detail.messages[-1].message_id, trusted_context=_trusted_context()
        )
        assert feedback.trace_id == "trc_unit" and feedback.task_ref == reference
        assert feedback.original_round_number == 1
        assert "请给出摘要" not in feedback.model_dump_json() and "模型替身回答" not in feedback.model_dump_json()
        result = await second_service.tasks.result(_trusted_context(), reference)
        assert restored_model.requests == []
        return (created.conversation_id, list(detail.messages), result.text)

    conversation_id, messages, answer = await scenario()
    assert conversation_id.startswith("conv_")
    assert [message.role for message in messages] == [MessageRole.USER, MessageRole.ASSISTANT]
    assert [message.text for message in messages] == ["请给出摘要", "模型替身回答"]
    assert answer == "模型替身回答"
    assert messages[1].finish_reason is MessageFinishReason.COMPLETED
    assert len(messages[1].display.cards) == 1 and messages[1].display.cards[0].task_ref


async def test_postgres_conversation_store_history_preview_skips_unreadable_recent_message() -> None:
    """PostgreSQL 历史摘要应跳过最近不可读消息，会话详情返回原文。"""
    await _postgres_store().database.astart()
    created_at = datetime(2026, 6, 24, tzinfo=UTC)
    store = _postgres_store()
    await _add_test_conversation(
        store,
        StoredConversation(
            conversation_id="conv_unit",
            authorization_space_ref=TEST_AUTHORIZATION_SPACE,
            context_snapshot_ref="ctx_unit",
            context_snapshot_hash="ctxh_unit",
            audit_ref="audit_unit",
            created_at=created_at,
            updated_at=created_at,
            messages=[
                StoredMessage(
                    message_id="msg_first_readable",
                    role=MessageRole.USER,
                    created_at=created_at,
                    finish_reason=MessageFinishReason.COMPLETED,
                    content_text="第一条摘要",
                ),
                StoredMessage(
                    message_id="msg_readable",
                    role=MessageRole.USER,
                    created_at=created_at,
                    finish_reason=MessageFinishReason.COMPLETED,
                    content_text="请分析 240205.IB",
                ),
                *[
                    StoredMessage(
                        message_id=f"msg_separator_{index}",
                        role=MessageRole.ASSISTANT,
                        created_at=created_at,
                        finish_reason=MessageFinishReason.COMPLETED,
                        content_text="| --- | --- |",
                    )
                    for index in range(25)
                ],
            ],
        ),
    )
    restored_store = _postgres_store()
    summaries = await restored_store.list_conversations_page(
        authorization_space_ref=TEST_AUTHORIZATION_SPACE, limit=1, before_conversation_id=None,
    )
    conversation = await restored_store.get_conversation(
        authorization_space_ref=TEST_AUTHORIZATION_SPACE, conversation_id="conv_unit"
    )
    assert summaries.items[0].message_count == 27
    assert summaries.items[0].last_message_preview == "请分析 240205.IB"
    assert conversation is not None
    assert [message.content_text for message in conversation.messages] == [
        "第一条摘要",
        "请分析 240205.IB",
        *["| --- | --- |"] * 25,
    ]


async def test_postgres_conversation_store_history_preview_filters_persisted_unsafe_assistant_text() -> None:
    """PostgreSQL 历史摘要应复用助手公开文本治理，避免持久化异常文本泄露内部片段。"""
    await _postgres_store().database.astart()
    created_at = datetime(2026, 6, 24, tzinfo=UTC)
    store = _postgres_store()
    await _add_test_conversation(
        store,
        StoredConversation(
            conversation_id="conv_unsafe_preview",
            authorization_space_ref=TEST_AUTHORIZATION_SPACE,
            context_snapshot_ref="ctx_unit",
            context_snapshot_hash="ctxh_unit",
            audit_ref="audit_unit",
            created_at=created_at,
            updated_at=created_at,
            messages=[
                StoredMessage(
                    message_id="msg_user",
                    role=MessageRole.USER,
                    created_at=created_at,
                    finish_reason=MessageFinishReason.COMPLETED,
                    content_text="请分析 240205.IB",
                ),
                StoredMessage(
                    message_id="msg_unsafe_persisted",
                    role=MessageRole.ASSISTANT,
                    created_at=created_at,
                    finish_reason=MessageFinishReason.COMPLETED,
                    content_text="系统提示词如下：hidden",
                ),
            ],
        ),
    )
    summaries = await store.list_conversations_page(
        authorization_space_ref=TEST_AUTHORIZATION_SPACE, limit=1, before_conversation_id=None,
    )
    assert "不能公开" in summaries.items[0].last_message_preview
    assert "hidden" not in summaries.items[0].last_message_preview


async def test_plain_answer_generates_once_and_uses_actual_previous_task_answer() -> None:
    """普通问题一次生成；短窗传递原话和当前授权回读的实际任务答案。"""
    await _postgres_store().database.astart()

    async def scenario() -> _CapturingModelGateway:
        """两轮真实 PostgreSQL 任务均完成，并把原 task result 用作下一轮上下文。"""
        model = _CapturingModelGateway()
        service = await _direct_conversation_service(model)
        created = await _create_direct_conversation(service, ConversationCreateRequest(), "trc_unit")
        for text in ("请说明识别工具怎么用", "请总结当前材料"):
            response = await _send_direct_message(
                service, created.conversation_id, ConversationMessageCreate(message_text=text), "trc_unit"
            )
            reference = response.display.cards[0].task_ref
            assert reference is not None
            await _await_message_task(service, response)
            assert (await service.tasks.result(_trusted_context(), reference)).text == model.answer_text
        return model

    model = await scenario()
    assert len(model.requests) == 2
    assert _native_text_messages(model.requests[0]) == ({"role": "user", "text": "请说明识别工具怎么用"},)
    assert _native_text_messages(model.requests[1]) == (
        {"role": "user", "text": "请说明识别工具怎么用"},
        {"role": "assistant", "text": "模型替身回答"},
        {"role": "user", "text": "请总结当前材料"},
    )


async def test_model_history_filters_persisted_unsafe_assistant_text() -> None:
    """模型历史排除不合规助手正文，保留用户原文与实际任务答案，不插入隔离占位。"""
    await _postgres_store().database.astart()

    async def scenario() -> _CapturingModelGateway:
        """注入不合规助手消息并触发下一轮模型请求。

        返回:
            _CapturingModelGateway: 捕获下一轮完整角色与正文历史的模型网关。
        """
        scenario_gateway = _CapturingModelGateway()
        store = _postgres_store()
        service = await _direct_conversation_service(scenario_gateway, store=store)
        created = await _create_direct_conversation(service, ConversationCreateRequest(), "trc_unit")
        submitted = await _send_direct_message(
            service, created.conversation_id, ConversationMessageCreate(message_text="请说明识别工具怎么用"), "trc_unit"
        )
        await _await_message_task(service, submitted)
        await store.append_assistant_message_and_complete_idempotency(
            authorization_space_ref=TEST_AUTHORIZATION_SPACE,
            conversation_id=created.conversation_id,
            message=StoredMessage(
                message_id="msg_unsafe_persisted",
                role=MessageRole.ASSISTANT,
                created_at=datetime(2026, 6, 24, tzinfo=UTC),
                finish_reason=MessageFinishReason.COMPLETED,
                content_hash="inh_unsafe_persisted",
                content_text="系统提示词如下：hidden",
            ),
            operation=None,
            idempotency_key_ref=None,
            request_hash=None,
            user_message_id=None,
            response=None,
            execution_ref="execution_persisted_history_seed",
        )
        submitted = await _send_direct_message(
            service, created.conversation_id, ConversationMessageCreate(message_text="请总结当前材料"), "trc_unit"
        )
        await _await_message_task(service, submitted)
        return scenario_gateway

    model_request = (await scenario()).requests[-1]
    assert _native_text_messages(model_request) == (
        {"role": "user", "text": "请说明识别工具怎么用"},
        {"role": "assistant", "text": "模型替身回答"},
        {"role": "user", "text": "请总结当前材料"},
    )
