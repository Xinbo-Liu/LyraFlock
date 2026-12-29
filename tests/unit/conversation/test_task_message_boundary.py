"""会话只关联任务，不能借退役原文位置协议发布另一份资料正文。"""

import pytest
from pydantic import ValidationError

from app.schemas.conversation import ConversationMessageDisplay
from app.schemas.task_stream import TaskAnswerStreamEvent
from tests.unit.knowledge_base.agent_tools.query_support import _NOW


def test_message_display_rejects_retired_source_span_protocol() -> None:
    """旧位置字段不能绕过唯一任务来源授权出口。"""
    with pytest.raises(ValidationError, match="extra_forbidden"):
        ConversationMessageDisplay.model_validate({"cards": [], "document_source_spans": []})


def test_task_delta_rejects_undeclared_source_payload() -> None:
    """正文事件不能夹带第二份原文协议。"""
    with pytest.raises(ValidationError, match="extra_forbidden"):
        TaskAnswerStreamEvent.model_validate(
            {
                "event_id": "answer_1",
                "task_ref": "task_test",
                "round_number": 1,
                "sequence": 1,
                "event_type": "answer.delta",
                "draft_ref": "draft_test",
                "delta_text": "任务正在生成。",
                "created_at": _NOW,
                "document_source_spans_json": '{"spans":[]}',
            }
        )
