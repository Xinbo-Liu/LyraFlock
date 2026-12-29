"""校验工作台历史、回答和展示卡片的输出边界。"""

from collections.abc import Callable
from decimal import Decimal
from fractions import Fraction

import pytest
from jsonschema import Draft202012Validator, FormatChecker
from jsonschema import ValidationError as SchemaValidationError
from pydantic import BaseModel, JsonValue, ValidationError

from app.application.conversation.finalization import snapshot_hash
from app.schemas.conversation import (
    ConversationDetailData,
    ConversationMessageData,
    ConversationMessageDisplay,
    ConversationMessageHistoryItem,
    DisplayAction,
    DisplayCard,
    MessageFinishReason,
    MessageRole,
)
from app.schemas.model_configuration import ModelProfile, initial_model_configuration
from tests.json_test_support import json_list, json_object

_QUESTION = "请核对本轮预算。"
_ANSWER = "本轮预算为5000万元。"
_FOLLOWUP = "需要采用批准预算还是调整预算？"

@pytest.fixture(scope="module")
def validate_output_schema() -> Callable[[str, object], None]:
    """逐项核对受支持输出类型的 JSON Schema 约束。"""
    models: dict[str, type[BaseModel]] = {cls.__name__: cls for cls in (
        ConversationMessageData, ConversationDetailData, DisplayAction, ModelProfile,
    )}

    def check(definition: str, data: object) -> None:
        Draft202012Validator(models[definition].model_json_schema(), format_checker=FormatChecker()).validate(data)
    return check


def test_formal_dto_exports_task_binding_and_original_card_content(
    validate_output_schema: Callable[[str, object], None],
) -> None:
    """正式消息与历史直接公开任务轮次及完整卡片。"""
    display = ConversationMessageDisplay(
        cards=[
            DisplayCard(
                card_ref="card_budget",
                source_tool="fixture.budget",
                result_contract_ref="plugin.source_result.v1",
                result_status="degraded",
                source_count=0,
                title="预算核对",
                text="批准预算与本轮核算结果。",
                rows=[{"金额": 5000, "单位": "万元", "比例": 0.5, "已核对": True, "备注": "", "缺项": None}],
                actions=[
                    DisplayAction(
                        action_ref="action_followup",
                        label="继续核对",
                        description="进一步核对预算明细。",
                        submit_text="请继续核对预算明细。",
                    )
                ],
                task_ref="task_budget",
                task_round_number=2,
            )
        ],
    )
    original = ConversationMessageData(
        conversation_id="conversation_budget",
        message_id="message_budget",
        answer=_ANSWER,
        finish_reason=MessageFinishReason.COMPLETED,
        display=display,
    )
    history = ConversationMessageHistoryItem(
        message_id=original.message_id,
        role=MessageRole.ASSISTANT,
        text=_ANSWER,
        finish_reason=original.finish_reason,
        citation_count=1,
        task_count=1,
        display=display,
    )
    detail = ConversationDetailData(
        conversation_id=original.conversation_id,
        context_snapshot_ref="snapshot_budget",
        context_snapshot_hash=snapshot_hash({"fixture": "budget"}),
        audit_ref="audit_budget",
        messages=[history],
    )
    before_message, before_detail = original.model_dump(mode="json"), detail.model_dump(mode="json")
    public_message = ConversationMessageData.model_validate(original).model_dump(mode="json")
    public_detail = ConversationDetailData.model_validate(detail).model_dump(mode="json")
    validate_output_schema("ConversationMessageData", public_message)
    validate_output_schema("ConversationDetailData", public_detail)
    expected_card: dict[str, JsonValue] = {
        "card_ref": "card_budget",
        "source_tool": "fixture.budget",
        "result_contract_ref": "plugin.source_result.v1",
        "result_status": "degraded",
        "source_count": 0,
        "result_path": [],
        "title": "预算核对",
        "text": "批准预算与本轮核算结果。",
        "rows": [{"金额": 5000, "单位": "万元", "比例": 0.5, "已核对": True, "备注": "", "缺项": None}],
        "actions": [
            {
                "action_ref": "action_followup",
                "label": "继续核对",
                "description": "进一步核对预算明细。",
                "submit_text": "请继续核对预算明细。",
            }
        ],
    }
    expected_card.update(task_ref="task_budget", task_round_number=2)
    assert public_message["display"] == {
        "attachments": [],
        "cards": [expected_card],
    }
    projected_history = json_object(json_list(public_detail["messages"], "messages")[0], "history")
    assert projected_history["display"] == public_message["display"]
    assert public_message["answer"] == projected_history["text"] == _ANSWER
    assert original.model_dump(mode="json") == before_message and detail.model_dump(mode="json") == before_detail
    assert original.display.cards[0].task_ref == "task_budget"
    assert original.display.cards[0].task_round_number == 2
    assert original.display.cards[0].result_ref is None


@pytest.mark.parametrize("boundary", ("short-digest", "extra-field", "long-action", "partial-generation"))
def test_public_dto_rejects_values_outside_the_output_contract(
    validate_output_schema: Callable[[str, object], None],
    boundary: str,
) -> None:
    """先证明基准输入两侧均合法，再各自拒绝单个越界字段，防止仅改生成物掩盖 DTO 放宽。"""
    model: type[BaseModel]
    payload: dict[str, object]
    invalid_value: object
    if boundary == "short-digest":
        model, definition = ConversationDetailData, "ConversationDetailData"
        payload = {
            "conversation_id": "conversation_budget",
            "context_snapshot_ref": "snapshot_budget",
            "context_snapshot_hash": snapshot_hash({"fixture": "budget"}),
            "audit_ref": "audit_budget",
            "message_refs": [],
            "messages": [],
            "messages_has_more": False,
            "next_before_message_id": None,
            "message_limit": 20,
        }
        field, invalid_value = "context_snapshot_hash", "hash_budget"
    elif boundary == "extra-field":
        model, definition = ConversationMessageData, "ConversationMessageData"
        payload = {
            "conversation_id": "conversation_budget",
            "message_id": "message_budget",
            "answer": _ANSWER,
            "finish_reason": "completed",
            "display": {"cards": []},
        }
        field, invalid_value = "task_ref", "task_budget"
    elif boundary == "long-action":
        model, definition = DisplayAction, "DisplayAction"
        payload = {
            "action_ref": "action_followup",
            "label": "继续核对",
            "description": "进一步核对预算明细。",
            "submit_text": "查" * 200,
        }
        field, invalid_value = "submit_text", "查" * 201
    else:
        model, definition = ModelProfile, "ModelProfile"
        payload = initial_model_configuration().profiles[0].model_dump(mode="json")
        generation = json_object(payload["generation"], "generation")
        field, invalid_value = "generation", {key: value for key, value in generation.items() if key != "seed"}
    model.model_validate(payload)
    validate_output_schema(definition, payload)
    payload[field] = invalid_value
    with pytest.raises(ValidationError):
        model.model_validate(payload)
    with pytest.raises(SchemaValidationError):
        validate_output_schema(definition, payload)

@pytest.mark.parametrize("invalid_count", ("1", True, 1.0))
def test_formal_dto_revalidates_mutated_instances(invalid_count: object) -> None:
    """同一 DTO 公开时重新检查内部实例，不能靠 model_copy 绕过严格类型。"""
    history = ConversationMessageHistoryItem(
        message_id="message_budget",
        role=MessageRole.ASSISTANT,
        text=_ANSWER,
        finish_reason=MessageFinishReason.COMPLETED,
        citation_count=1,
        task_count=1,
    ).model_copy(update={"citation_count": invalid_count})
    with pytest.raises(ValidationError):
        ConversationMessageHistoryItem.model_validate(history)


@pytest.mark.parametrize("invalid_amount", (Decimal("1.25"), Fraction(1, 4)))
def test_formal_card_rejects_non_json_numeric_cells(invalid_amount: Decimal | Fraction) -> None:
    """可变表格内部的非 JSON 数值不能被公开边界静默转成浮点数。"""
    card = DisplayCard(card_ref="card_budget", title="预算核对", text="批准预算。", rows=[{"金额": 1.25}])
    with pytest.raises(ValidationError):
        DisplayCard.model_validate(card.model_copy(update={"rows": [{"金额": invalid_amount}]}))
