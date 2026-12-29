"""会话消息与展示 Schema 的字段、类型和公开内容校验测试。"""

from datetime import UTC, datetime

import pytest
from jsonschema import Draft202012Validator
from pydantic import ValidationError

from agent_contracts.tasks.models import TaskAskUser, TaskQuestionOption
from app.application.conversation.idempotency import message_idempotency_request_hash
from app.application.tasks.control_tool_specs import TASK_CONTROL_SPECS
from app.policies.assistant_output import PublicAssistantOutputError
from app.schemas.conversation import (
    AnswerTaskInteraction,
    ConversationDeleteData,
    ConversationMessageCreate,
    DisplayAction,
    DisplayCard,
    DisplayRowValue,
)
from app.schemas.tasks import TaskRoundData
from app.schemas.window import ConversationCreateRequest

_CREDENTIAL = "abcdefghijklmnopqrstuvwxyz123456"
_PROVIDER_KEY = "sk-synthetic-credential-never-public"


def test_attachment_only_inputs_bind_to_the_same_task_and_enter_the_idempotency_digest() -> None:
    """回答原问题和主动补件都可仅交文件；改变文件或轮次时请求身份也变化。"""
    amend = {"kind": "amend_task", "task_ref": "task_one", "round_number": 1}
    reply = {**amend, "kind": "answer_task", "question_step_ref": "step_one", "expected_revision": 3, "answer": {}}
    for interaction in (amend, reply):
        payload = {"idempotency_key_ref": "file_reply", "interaction": interaction, "attachment_refs": ["file_a"]}
        request = ConversationMessageCreate.model_validate(payload)
        assert request.task_goal == "已补充原件，请继续原任务。"
        for variation in ({"attachment_refs": ["file_b"]}, {"interaction": {**interaction, "round_number": 2}}):
            changed = ConversationMessageCreate.model_validate({**payload, **variation})
            assert message_idempotency_request_hash(request) != message_idempotency_request_hash(changed)
        with pytest.raises(ValidationError):
            ConversationMessageCreate.model_validate({**payload, "attachment_refs": []})
        with pytest.raises(ValidationError):
            ConversationMessageCreate.model_validate({**payload, "idempotency_key_ref": None})


def test_question_selection_preserves_label_and_distinguishes_idempotent_intent() -> None:
    """结构化选择和自由文本参与幂等比较，旧提交合同明确拒绝。"""
    interaction = {"kind": "answer_task", "task_ref": "task_question", "round_number": 1,
                   "question_step_ref": "step_question", "expected_revision": 3}
    payload = {"idempotency_key_ref": "reply_question", "interaction": {
        **interaction, "answer": {"text": " 自由回答 "}}}
    custom = ConversationMessageCreate.model_validate(payload)
    explicit_custom = ConversationMessageCreate.model_validate({**payload, "interaction": {
        **interaction, "answer": {"text": " 自由回答 ", "selected_option_id": None}}})
    selected = ConversationMessageCreate.model_validate({**payload, "interaction": {
        **interaction, "answer": {"text": " 自由回答 ", "selected_option_id": "option_a"}}})
    assert custom.message_text is selected.message_text is None
    assert message_idempotency_request_hash(custom) == message_idempotency_request_hash(explicit_custom)
    assert message_idempotency_request_hash(custom) != message_idempotency_request_hash(selected)
    for answer in ({"selected_option_id": "option_a"}, {"text": "自行填写"},
                   {"selected_option_id": "option_a", "text": "补充说明"}):
        ConversationMessageCreate.model_validate({**payload, "interaction": {**interaction, "answer": answer}})
    for answer in ({}, {"text": "  "}):
        with pytest.raises(ValidationError):
            ConversationMessageCreate.model_validate({**payload, "interaction": {**interaction, "answer": answer}})
    with pytest.raises(ValidationError):
        ConversationMessageCreate.model_validate({**payload, "message_text": "旧补答文本"})
    request_schema = Draft202012Validator(ConversationMessageCreate.model_json_schema())
    for value in ("choice", "a" * 64):
        candidate = {**payload, "interaction": {**interaction, "answer": {"selected_option_id": value}}}
        request_schema.validate(candidate)
        parsed = ConversationMessageCreate.model_validate(candidate)
        assert isinstance(parsed.interaction, AnswerTaskInteraction)
        assert parsed.interaction.answer.selected_option_id == value
    for invalid_id in ("", "another/question", "another.question", "choice\n", "a" * 65, True):
        candidate = {**payload, "interaction": {**interaction, "answer": {"selected_option_id": invalid_id}}}
        assert not request_schema.is_valid(candidate)
        with pytest.raises(ValidationError):
            ConversationMessageCreate.model_validate(candidate)

    tool_schema = Draft202012Validator(next(spec.parameters for spec in TASK_CONTROL_SPECS
                                           if spec.tool_ref == "task.ask_user"))
    public_schema = TaskRoundData.model_json_schema()
    option_schema = Draft202012Validator({"$defs": public_schema["$defs"], "$ref": "#/$defs/TaskQuestionOption"})
    option = {"option_id": "a" * 64, "label": "甲" * 120, "description": "乙" * 400}
    assert TaskQuestionOption(**option).label == option["label"]
    option_schema.validate(option)
    tool_schema.validate({"question": "请选择", "options": [option]})
    for field, value in (("option_id", "another.question"), ("option_id", "choice\n"),
                         ("option_id", "a" * 65), ("label", "甲" * 121), ("description", "乙" * 401)):
        invalid = {**option, field: value}
        assert not option_schema.is_valid(invalid)
        assert not tool_schema.is_valid({"question": "请选择", "options": [invalid]})
        with pytest.raises(ValueError):
            TaskQuestionOption(**invalid)
    for field in ("label", "description"):
        with pytest.raises(ValueError):
            TaskQuestionOption(**{**option, field: "  "})
    options = tuple(TaskQuestionOption(option_id=f"choice_{index}", label="选择") for index in range(7))
    valid_question = TaskAskUser(question="甲" * 4000, options=options[:6])
    tool_schema.validate({"question": valid_question.question, "options": [
        {"option_id": value.option_id, "label": value.label} for value in valid_question.options
    ]})
    assert not tool_schema.is_valid({"question": "请选择", "options": [
        {"option_id": value.option_id, "label": value.label} for value in options
    ]})
    with pytest.raises(ValueError):
        TaskAskUser(question="请选择", options=options)
    assert not tool_schema.is_valid({"question": "甲" * 4001})
    with pytest.raises(ValueError):
        TaskAskUser(question="甲" * 4001)


def test_conversation_delete_data_rejects_unsafe_conversation_id() -> None:
    """删除响应中的会话引用必须继续执行公开引用校验。"""

    valid = ConversationDeleteData(
        conversation_id="conv_unit",
        deleted=True,
        deleted_at=datetime(2026, 6, 24, tzinfo=UTC),
    )
    assert valid.conversation_id == "conv_unit"

    with pytest.raises(ValidationError):
        ConversationDeleteData(
            conversation_id="http://conversation.invalid/conv",
            deleted=True,
            deleted_at=datetime(2026, 6, 24, tzinfo=UTC),
        )


def test_conversation_delete_data_requires_server_deleted_at() -> None:
    """删除响应必须显式携带服务端删除时间，不能由 Schema 默认值掩盖实现遗漏。"""

    with pytest.raises(ValidationError):
        ConversationDeleteData.model_validate({"conversation_id": "conv_unit", "deleted": True})


def test_conversation_create_rejects_window_client_reference() -> None:
    """窗口原值已退出业务合同，创建 Schema 必须对任何长度的该字段失败关闭。"""

    accepted = ConversationCreateRequest()

    assert "window_client_ref" not in accepted.model_dump()
    with pytest.raises(ValidationError):
        ConversationCreateRequest.model_validate({"window_client_ref": "w" * 22})


def test_display_card_roundtrip_preserves_rows_and_plain_action() -> None:
    """公开卡片经 JSON 往返后保留不同类型的空值，按钮文字可作为普通消息提交。"""
    card = DisplayCard(
        card_ref="card_record",
        title="设备记录",
        text="一条记录",
        rows=[{"owner": None, "closed": False, "count": 0, "note": ""}],
        actions=[DisplayAction(action_ref="act_record", label="查看记录", description="查看详情",
                               submit_text="请说明这条设备记录")],
    )
    restored = DisplayCard.model_validate_json(card.model_dump_json())
    assert restored.title == card.title and restored.text == card.text
    assert restored.rows == card.rows
    assert restored.rows[0]["closed"] is False
    assert type(restored.rows[0]["count"]) is int
    assert restored.actions == card.actions
    message = ConversationMessageCreate.model_validate({"message_text": restored.actions[0].submit_text})
    assert message.message_text == "请说明这条设备记录"
    assert message.interaction.kind == "new_task" and message.interaction.selected_task_ref is None


def test_display_card_rejects_internal_fragments_in_visible_text() -> None:
    """展示卡片标题、正文和表格字符串必须拒绝内部提示片段。"""

    with pytest.raises(ValidationError):
        DisplayCard(
            card_ref="card_unit",
            title="系统提示词如下：hidden",
            text="公开正文",
        )
    with pytest.raises(ValidationError):
        DisplayCard(
            card_ref="card_unit",
            title="公开标题",
            text="adapter 原始响应如下：hidden",
        )
    with pytest.raises(ValidationError):
        DisplayCard(
            card_ref="card_unit",
            title="公开标题",
            text="公开正文",
            rows=[{"remark": "思考过程如下：hidden"}],
        )


def test_display_action_rejects_internal_fragments_in_visible_text() -> None:
    """展示按钮文案和提交文本必须拒绝内部提示片段。"""

    with pytest.raises(ValidationError):
        DisplayAction(
            action_ref="act_unit",
            label="系统提示词如下：hidden",
            description="公开说明",
            submit_text="公开提交",
        )
    with pytest.raises(ValidationError):
        DisplayAction(
            action_ref="act_unit",
            label="公开按钮",
            description="公开说明",
            submit_text="api_key=" + "synthetic123" * 4,
        )


@pytest.mark.parametrize(("change", "location", "rule_id"), [
    pytest.param({"title": "api_", "text": "key=" + _CREDENTIAL}, "card_content", "credential_assignment",
                 id="title-text"),
    pytest.param({"rows": [{"api_key": _CREDENTIAL}]}, "rows.0", "credential_assignment", id="header-value"),
    pytest.param({"rows": [{"first": "api_", "second": "key=" + _CREDENTIAL}]}, "rows.0", "credential_assignment",
                 id="adjacent-values"),
    pytest.param({"rows": [{f"api_key={_CREDENTIAL}": "公开值"}]}, "rows.0.0.name", "credential_assignment",
                 id="unsafe-header"),
    pytest.param({"result_path": ["public", "api_key=" + _CREDENTIAL]}, "result_path.1", "credential_assignment",
                 id="result-path"),
    pytest.param({"rows": [{"prefix": "", "value": ""},
                          {"value": _PROVIDER_KEY[3:], "prefix": "sk-"}]}, "rows.1.values", "provider_key",
                 id="column-order"),
    pytest.param({"rows": [{"1": _PROVIDER_KEY[3:], "0": "sk-"}]}, "rows.0.values", "provider_key",
                 id="numeric-column-order"),
    pytest.param({"rows": [{"sk-": ""}, {_PROVIDER_KEY[3:]: ""}]}, "rows.names", "provider_key", id="table-headers"),
    pytest.param({"rows": [{"Bearer ": 1e20}]}, "rows.0.0", "bearer_token", id="numeric-credential"),
    pytest.param({"rows": [{"prefix": "sk-", "small": 1e-7, "large": 1e20}]},
                 "rows.0.values", "provider_key", id="mixed-number-notation"),
    pytest.param({"rows": [{"prefix": "aiat_" + "a" * 26, "number": 9999999999999999}]},
                 "rows.0.values", "service_token", id="integer-rounding"),
    pytest.param({"card_ref": _PROVIDER_KEY}, "card_ref", "provider_key", id="card-ref"),
    pytest.param({"result_ref": _PROVIDER_KEY}, "result_ref", "provider_key", id="result-ref"),
    pytest.param({"task_ref": _PROVIDER_KEY, "task_round_number": 1}, "task_ref", "provider_key", id="task-ref"),
    pytest.param({"actions": [{"action_ref": _PROVIDER_KEY, "label": "选择", "description": "公开选项",
                              "submit_text": "查看结果"}]}, "action_ref", "provider_key", id="action-ref"),
])
def test_card_public_boundaries_reject_credentials_with_safe_locations(
    change: dict[str, object], location: str, rule_id: str,
) -> None:
    """实际展示组和公开读取路径均受保护，诊断只使用字段名和数值位置。"""
    with pytest.raises(ValidationError) as caught:
        DisplayCard.model_validate({"card_ref": "card_example", "title": "公开标题", "text": "公开正文"} | change)
    errors = caught.value.errors(include_input=False, include_url=False)
    assert len(errors) == 1
    cause = errors[0].get("ctx", {}).get("error")
    assert isinstance(cause, PublicAssistantOutputError)
    assert cause.field_name.startswith(location) and cause.rule_id == rule_id
    assert cause.match_count == 1 and _CREDENTIAL not in str(cause) and _PROVIDER_KEY not in str(cause)


def test_independent_card_fields_do_not_invent_private_disclosure() -> None:
    """字段边界保留普通技术标签与原 JSON 路径，不因拼接术语构成私有披露。"""
    card = DisplayCard(card_ref="card_example", title="my ", text="system prompt: example text",
                       result_path=["catalog/products", "原始键"],
                       rows=[{"integer": 123, "large": 1e20, "small": 1e-7, "flag": False, "empty": None}])
    assert card.title == "my " and card.text == "system prompt: example text"
    assert card.result_path == ["catalog/products", "原始键"]
    assert card.rows == [{"integer": 123, "large": 1e20, "small": 1e-7, "flag": False, "empty": None}]
    assert [type(item) for item in card.rows[0].values()] == [int, float, float, bool, type(None)]


def test_card_numeric_checks_preserve_browser_notation_and_original_values() -> None:
    """科学记数的短数字不按展开后的长凭据拒绝；普通业务数字保留原值和类型。"""
    short = DisplayCard(card_ref="card_short", title="公开标题", text="公开正文", rows=[{"Bearer ": 1e21}])
    assert short.rows == [{"Bearer ": 1e21}]
    rows: list[dict[str, DisplayRowValue]] = [
        {"integer": 9007199254740993, "fraction": 1e-6, "whole": 2.0, "negative_zero": -0.0},
    ]
    card = DisplayCard(card_ref="card_numeric", title="公开标题", text="公开正文", rows=rows)
    assert card.rows == rows
    assert [type(item) for item in card.rows[0].values()] == [int, float, float, float]
    assert str(card.rows[0]["negative_zero"]) == "-0.0"
