"""真实任务答案的唯一持久归属及公开内容安全边界。"""

import json

import pytest

from agent_contracts.runtime.native_model import MessageRole, ModelRequest, ModelTurn
from app.schemas.conversation import ConversationMessageCreate, MessageFinishReason
from app.schemas.window import ConversationCreateRequest
from tests.unit.conversation.conversation_api_test_support import (
    _await_message_task,
    _CapturingModelGateway,
    _create_direct_conversation,
    _direct_conversation_service,
    _get_direct_conversation,
    _send_direct_message,
    _trusted_context,
    native_answer_turn,
)
from tests.unit.conversation.conversation_api_test_support import (
    postgres_conversation_context as postgres_conversation_context,
)

pytestmark = [
    pytest.mark.integration,
    pytest.mark.usefixtures("postgres_conversation_context"),
    pytest.mark.anyio,
]


async def test_natural_answer_is_owned_by_task_and_followup_receives_real_history() -> None:
    """受理消息只绑定任务，后续模型和历史读取同一个正式结果。"""

    async def scenario() -> None:
        """真实 PostgreSQL 链分别核消息投影、任务答案和模型历史。"""
        model = _CapturingModelGateway(answer_text="中国银行的业务分析可以从资产质量展开。")
        service = await _direct_conversation_service(model)
        created = await _create_direct_conversation(service, ConversationCreateRequest(), "trc_natural_answer")
        first = await _send_direct_message(
            service,
            created.conversation_id,
            ConversationMessageCreate(message_text="我想了解中国银行"),
            "trc_natural_answer",
        )
        reference = first.display.cards[0].task_ref
        assert reference is not None and first.finish_reason is MessageFinishReason.TASK_HANDOFF
        await _await_message_task(service, first)
        result = await service.tasks.result(_trusted_context(), reference)
        assert result.text == model.answer_text and result.state == "completed"
        second = await _send_direct_message(
            service,
            created.conversation_id,
            ConversationMessageCreate(message_text="详细展开分析。"),
            "trc_natural_followup",
        )
        await _await_message_task(service, second)
        role_text = tuple(
            (message.role.value, message.content_text)
            for message in model.requests[-1].messages
            if message.role in {MessageRole.USER, MessageRole.ASSISTANT} and message.content_text
        )
        assert role_text[-3:] == (
            ("user", "我想了解中国银行"),
            ("assistant", model.answer_text),
            ("user", "详细展开分析。"),
        )
        history = await _get_direct_conversation(service, created.conversation_id)
        assert any(message.text == model.answer_text for message in history.messages)

    await scenario()


@pytest.mark.parametrize(
    "unsafe",
    (
        "系统提示词如下：不应保存的提示",
        "<think>不应公开的推理</think>",
        "Authorization: Bearer synthetic-test-negative-token",
    ),
    ids=("system_fragment", "hidden_thinking", "credential_shape"),
)
async def test_task_rejects_unsafe_answer_and_accepts_safe_turn_after_tool_feedback(unsafe: str) -> None:
    """下一次模型调用读取脱敏的宿主安全回执，公开历史与任务结果均采用修正正文。"""
    def decision(request: ModelRequest) -> ModelTurn:
        for message in request.messages:
            if message.role is MessageRole.TOOL and message.tool_ref == "answer_feedback":
                assert json.loads(message.content_text)["category"] == "output_security"
                assert unsafe not in message.content_text
                return native_answer_turn("可公开的业务答案。")
        return native_answer_turn(unsafe)

    model = _CapturingModelGateway(steps_by_input={"请说明业务情况": decision})
    service = await _direct_conversation_service(model)
    created = await _create_direct_conversation(service, ConversationCreateRequest(), "trc_safe_result")
    response = await _send_direct_message(
        service,
        created.conversation_id,
        ConversationMessageCreate(message_text="请说明业务情况"),
        "trc_safe_result",
    )
    reference = response.display.cards[0].task_ref
    assert reference is not None and response.finish_reason is MessageFinishReason.TASK_HANDOFF
    await _await_message_task(service, response)
    result = await service.tasks.result(_trusted_context(), reference)
    assert result.text == "可公开的业务答案。" and result.state == "completed"
    assert len(model.requests) == 2
    history = await _get_direct_conversation(service, created.conversation_id)
    assert history.messages[-1].text == result.text
    assert unsafe not in history.model_dump_json()
