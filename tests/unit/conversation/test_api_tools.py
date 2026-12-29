"""同一会话入口把业务目标交给任务循环，工具观察与补答均由原生模型轮次承接。"""

import json

import pytest

from agent_contracts.runtime.native_model import MessageRole, ModelRequest, ModelTurn
from app.application.tasks.models import TaskState
from app.schemas.conversation import AnswerTaskInteraction, ConversationMessageCreate, TaskQuestionAnswerInput
from app.schemas.window import ConversationCreateRequest
from tests.unit.conversation.conversation_api_test_support import (
    _await_message_task,
    _CapturingModelGateway,
    _create_direct_conversation,
    _direct_conversation_service,
    _send_direct_message,
    _trusted_context,
    native_answer_turn,
    native_tool_turn,
)
from tests.unit.conversation.conversation_api_test_support import (
    postgres_conversation_context as postgres_conversation_context,
)


async def test_clarification_and_explicit_answer_create_linked_execution_round() -> None:
    """澄清暂停原轮，模型读取补答文本后完成关联的新轮。"""

    async def scenario() -> None:
        """原目标、补答、旧调用计量及完成结果在同一任务可核对。"""

        def decision(request: ModelRequest) -> ModelTurn:
            if not request.tools:
                return native_answer_turn("已按补答主体整理。")
            if any(message.role is MessageRole.TOOL and '主体为示例债。' in message.content_text
                   for message in request.messages):
                return native_tool_turn("task.prepare_answer", {"citation_ids": [], "limitations": [],
                                                               "direct_quotes": [], "calculations": []})
            return native_tool_turn("task.ask_user", {"question": "请补充业务主体。"})

        model = _CapturingModelGateway(steps_by_input={"整理一级交易": decision})
        service = await _direct_conversation_service(model)
        created = await _create_direct_conversation(service, ConversationCreateRequest(), "trc_clarify")
        response = await _send_direct_message(
            service, created.conversation_id, ConversationMessageCreate(message_text="整理一级交易"), "trc_clarify"
        )
        reference = response.display.cards[0].task_ref
        assert reference is not None
        await _await_message_task(service, response)
        original = await service.tasks.detail(_trusted_context(), reference)
        assert original.state == "waiting_input" and original.question == "请补充业务主体。"
        assert original.question_step_ref is not None
        answer = "主体为示例债。"
        accepted = await _send_direct_message(
            service,
            created.conversation_id,
            ConversationMessageCreate(
                idempotency_key_ref="idem_clarification_reply",
                interaction=AnswerTaskInteraction(
                    answer=TaskQuestionAnswerInput(text=answer),
                    task_ref=reference,
                    round_number=original.round_number,
                    question_step_ref=original.question_step_ref,
                    expected_revision=original.revision,
                ),
            ),
            "trc_clarify_answer",
        )
        final = await _await_message_task(service, accepted)
        assert accepted.display.cards[0].task_ref == reference
        assert accepted.display.cards[0].task_round_number == 2
        assert final.state is TaskState.COMPLETED and final.round.number == 2
        assert final.result and final.result.text == "已按补答主体整理。"
        reply = next(
            message.content_text
            for message in reversed(model.requests[-1].messages)
            if message.role is MessageRole.TOOL and '主体为示例债。' in message.content_text
        )
        assert json.loads(reply)["answer"] == "主体为示例债。"
        dialogue = [
            (message.role, message.content_text)
            for message in model.requests[-1].messages
            if message.role in {MessageRole.USER, MessageRole.ASSISTANT} and message.content_text
        ]
        assert dialogue == [
            (MessageRole.USER, "整理一级交易"),
        ]
        events = await service.tasks.events(_trusted_context(), reference)
        assert {item.round_number for item in events.items} == {1, 2}
        assert {
            item.round_number for item in events.items if item.kind == "tool" and item.tool_ref == "task.ask_user"
        } == {1}
        assert any(item.kind == "tool" and item.tool_ref == "task.prepare_answer" for item in events.items)

    await scenario()


pytestmark = [pytest.mark.usefixtures("postgres_conversation_context"), pytest.mark.anyio, pytest.mark.integration]
