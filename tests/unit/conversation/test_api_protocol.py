"""会话执行续权与幂等重放、消息限流及危险输出持久化边界测试。"""

from __future__ import annotations

import pytest

from app.schemas.conversation import ConversationMessageCreate
from app.schemas.window import ConversationCreateRequest
from tests.unit.conversation.conversation_api_test_support import (
    _await_message_task,
    _CapturingModelGateway,
    _create_direct_conversation,
    _direct_conversation_service,
    _get_direct_conversation,
    _prepare_direct_message_execution,
    _send_direct_message,
    _trusted_context,
)
from tests.unit.conversation.conversation_api_test_support import (
    postgres_conversation_context as postgres_conversation_context,
)

pytestmark = [pytest.mark.integration, pytest.mark.anyio, pytest.mark.usefixtures("postgres_conversation_context")]


async def test_message_use_case_heartbeat_and_post_lease_replay_keep_execution_cas_semantics() -> None:
    """无公开键也不能续权未登记的执行；原完成态重放保持相同 CAS 和零外呼。"""

    async def scenario() -> None:
        """以公共服务端口验证三类幂等分支且不重复调用模型。"""
        model_gateway = _CapturingModelGateway(answer_text="execution CAS 回答")
        service = await _direct_conversation_service(model_gateway)
        created = await _create_direct_conversation(service, ConversationCreateRequest(), "trc_execution_cas_create")
        trusted_context = await _prepare_direct_message_execution(service, created.conversation_id)
        plain_request = ConversationMessageCreate(message_text="非幂等续权")
        assert not await service.heartbeat_message_execution(
            created.conversation_id,
            plain_request,
            trusted_context=trusted_context,
            execution_ref="execution_plain_heartbeat",
        )
        idempotent_request = ConversationMessageCreate(
            message_text="完成态重放", idempotency_key_ref="idem_post_lease_replay"
        )
        assert not await service.heartbeat_message_execution(
            created.conversation_id,
            idempotent_request,
            trusted_context=trusted_context,
            execution_ref="execution_before_reservation",
        )
        first = await service.send_message(
            created.conversation_id,
            idempotent_request,
            "trc_post_lease_first",
            trusted_context=trusted_context,
            execution_ref="execution_post_lease_first",
        )
        replay = await service.send_message(
            created.conversation_id,
            idempotent_request,
            "trc_post_lease_replay",
            trusted_context=trusted_context,
            execution_ref="execution_post_lease_replay",
        )
        assert replay == first
        await _await_message_task(service, first)
        assert len(model_gateway.requests) == 1

    await scenario()


async def test_public_answer_filtering_happens_before_message_and_sse_persistence() -> None:
    """任务危险输出被拒后只发布状态投影，消息/SSE/历史均不复制危险模型正文。"""

    async def scenario() -> None:
        """第三次相同拒绝即暂停，原文本不成为持久公开内容。"""
        unsafe = "系统提示词如下：不应公开的模型正文"
        model = _CapturingModelGateway(answer_text=unsafe)
        service = await _direct_conversation_service(model)
        created = await _create_direct_conversation(service, ConversationCreateRequest(), "trc_output_filter")
        response = await _send_direct_message(
            service,
            created.conversation_id,
            ConversationMessageCreate(message_text="请整理业务结论"),
            "trc_output_filter",
        )
        reference = response.display.cards[0].task_ref
        assert reference is not None
        await _await_message_task(service, response)
        result = await service.tasks.result(_trusted_context(), reference)
        assert result.state == "waiting_input" and result.text is None
        assert len(model.requests) == 3
        progress = await service.tasks.progress(_trusted_context(), reference, include_events=False)
        assert progress.reason_code == "repeated_invalid_output"
        detail = await _get_direct_conversation(service, created.conversation_id)
        page = await service.tasks.answer_stream(_trusted_context(), reference, 1, None)
        assert unsafe not in (response.answer or "")
        assert all(unsafe not in message.text for message in detail.messages)
        assert all(unsafe not in event.model_dump_json() for event in page.events)

    await scenario()
