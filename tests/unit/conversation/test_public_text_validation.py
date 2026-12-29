"""公开文本、安全引用和模型输出泄露形态校验测试。"""

import pytest
from pydantic import BaseModel, TypeAdapter, ValidationError

from agent_contracts.tasks.models import TaskFinish
from agent_contracts.tasks.outputs import markdown_output
from app.application.conversation.finalization import PUBLIC_ANSWER_BLOCKED_TEXT, prepare_public_assistant_text
from app.policies.assistant_output import (
    PublicAssistantOutputError,
    PublicAssistantOutputViolation,
    validate_public_assistant_content_fields,
    validate_public_assistant_content_security,
)
from app.schemas.assistant_output import validate_public_assistant_output_text
from app.schemas.common import (
    WireIdempotencyRef,
    WireSafeRef,
    validate_public_text_no_environment_ref,
    validate_safe_reference_text,
)
from app.schemas.context import RequestedScope
from app.schemas.conversation import (
    AnswerTaskInteraction,
    ConversationMessageData,
    ConversationMessageHistoryItem,
    DisplayCard,
    MessageFinishReason,
)
from app.schemas.feedback import FeedbackReference
from app.schemas.limits import PUBLIC_ANSWER_LENGTH_LIMIT_NOTICE, PUBLIC_ANSWER_TEXT_MAX_CHARS
from app.schemas.task_stream import TaskAnswerStreamEvent
from app.schemas.tasks import TaskCreate, TaskResultData, TaskRoundData, TaskSummaryData
from tests.security_value_test_support import synthetic_jwt

_LONG_CREDENTIAL = "abcdefghijklmnopqrstuvwxyz123456"
_ENVIRONMENT_VARIABLE_EXAMPLE = "YOUR_APPLICATION_API_KEY_ENVIRONMENT_VARIABLE"
_BASIC_CREDENTIAL = "QWxhZGRpbjpvcGVuIHNlc2FtZQ=="
_JWT_CREDENTIAL = synthetic_jwt()


@pytest.mark.parametrize("value", [
    pytest.param("127.0.0.1", id="ip-address"),
    pytest.param("localhost:8000", id="host-port"),
    pytest.param(":".join(("token", _LONG_CREDENTIAL)), id="credential-shape"),
])
def test_wire_reference_types_reject_sensitive_ascii_values(value: str) -> None:
    """满足引用字符集仍不能携带环境位置或凭据；幂等引用遵守相同安全语义。"""
    for adapter in (TypeAdapter(WireSafeRef), TypeAdapter(WireIdempotencyRef)):
        with pytest.raises(ValidationError):
            adapter.validate_python(value)


@pytest.mark.parametrize(("schema", "payload", "field_name"), [
    pytest.param(AnswerTaskInteraction, {
        "task_ref": "task_example", "question_step_ref": "step_example",
        "round_number": 1, "expected_revision": 1, "answer": {"text": "按本期口径核对。"},
    }, "task_ref", id="reply-task"),
    pytest.param(DisplayCard, {
        "card_ref": "card_example", "title": "业务结果", "text": "业务正文",
        "task_ref": "task_example", "task_round_number": 1,
    }, "task_ref", id="optional-card-task"),
    pytest.param(TaskCreate, {
        "request_key": "request_example", "conversation_id": "conv_example", "goal": "核对业务资料",
    }, "request_key", id="task-request"),
    pytest.param(TaskResultData, {"task_ref": "task_example", "state": "queued", "outputs": []},
                 "task_ref", id="task-result"),
    pytest.param(FeedbackReference, {
        "conversation_id": "conv_example", "trace_id": "trace_example", "created_at": "2026-10-25T00:00:00Z",
    }, "trace_id", id="optional-feedback-trace"),
    pytest.param(TaskAnswerStreamEvent, {
        "event_id": "ans_example_1", "task_ref": "task_example", "round_number": 1, "sequence": 1,
        "event_type": "round.finished", "state": "completed", "created_at": "2026-10-25T00:00:00Z",
    }, "event_id", id="answer-event"),
])
def test_public_reference_fields_share_type_safety(
    schema: type[BaseModel], payload: dict[str, object], field_name: str,
) -> None:
    """任务输入、补答、展示、反馈及正文流均校验引用，正常身份可原样序列化往返。"""
    valid = schema.model_validate(payload)
    assert schema.model_validate_json(valid.model_dump_json()) == valid
    with pytest.raises(ValidationError) as caught:
        schema.model_validate({**payload, field_name: "localhost:8000"})
    assert caught.value.errors()[0]["loc"] == (field_name,)


def test_optional_and_collection_references_keep_shape_and_uniqueness() -> None:
    """空引用保持空值，集合按元素校验且继续保留原顺序和去重约束。"""
    assert TypeAdapter(WireSafeRef | None).validate_python(None) is None
    assert RequestedScope(scope_refs=["scope.read", "scope.write"]).scope_refs == ["scope.read", "scope.write"]
    assert TypeAdapter(WireSafeRef).validate_python("r" * 256) == "r" * 256
    assert TypeAdapter(WireIdempotencyRef).validate_python("r" * 128) == "r" * 128
    with pytest.raises(ValidationError) as caught:
        RequestedScope(scope_refs=["scope.read", "localhost:8000"])
    assert caught.value.errors()[0]["loc"] == ("scope_refs", 1)
    with pytest.raises(ValidationError, match="scope_refs 不得重复"):
        RequestedScope(scope_refs=["scope.read", "scope.read"])


@pytest.mark.parametrize(
    "text",
    [
        "请补充 red/green、导入/导出、收件/发件、T+0/T+1、1D/7D、准确率/成本和正/逆方向。",
        "请补充 red / green、导入 / 导出、收件 / 发件、T+0 / T+1、1D / 7D 和准确率 / 成本。",
        "检索空结果可补充组合、期限 / 金额、费率 / 成本和服务方。",
        "订单解释可使用原价/全价、报价/意向、签收/结算等业务表达。",
        "日常回答允许 A/B 测试、风险/收益、2026/06/24 和 1/2 这类普通表达。",
        "可以说明 host:port 是网络地址写法，但不输出真实地址。",
        "业务文本允许 240179.PN:10万 这类物料编码和数量说明。",
        "example.com 是文档中常用的域名示例。",
        "公开入口可以描述为 /api/v1/health 和 /api/v1/readiness。",
        "全角业务斜杠也允许导入／导出和风险／收益。",
    ],
)
def test_public_text_allows_plain_slash_expressions(text: str) -> None:
    """公开文本应允许普通斜杠表达。

    参数:
        text（str）表示合法公开文本。
    """

    assert validate_public_text_no_environment_ref(text, "text") == text


@pytest.mark.parametrize("text", ["msg_unit", "message.delta", "model_config_daily_chat", "case-ref-001"])
def test_safe_reference_allows_registered_reference_shapes(text: str) -> None:
    """安全引用允许项目内公开引用形态。

    参数:
        text（str）表示合法的引用文本。
    """

    assert validate_safe_reference_text(text, "ref") == text


@pytest.mark.parametrize(
    "text",
    [
        "backend:8000",
        "localhost:11434",
        "ｌｏｃａｌｈｏｓｔ：１１４３４",
        "internal.invalid/api",
        "internal.invalid:8000/api",
        "http://internal.invalid",
        "ｈｔｔｐ：／／internal.invalid",
        "deploy/.env",
    ],
)
def test_safe_reference_rejects_environment_shapes(text: str) -> None:
    """安全引用不得承载 host、URL、系统路径、代码路径或配置路径形态。

    参数:
        text（str）表示应拒绝的环境引用形态。
    """

    with pytest.raises(ValueError):
        validate_safe_reference_text(text, "ref")


@pytest.mark.parametrize(
    "text",
    [
        f"token={_LONG_CREDENTIAL}",
        f"password={_LONG_CREDENTIAL}",
        f"api_key={_LONG_CREDENTIAL}",
        f"Bearer:{_LONG_CREDENTIAL}",
        f"Basic={_BASIC_CREDENTIAL}",
        f"jwt={_JWT_CREDENTIAL}",
        f"to\u200bken＝{_LONG_CREDENTIAL}",
        pytest.param("aiat_" + "A" * 43, id="ai-access-token-shape"),
        pytest.param("j2ai_" + "B" * 16, id="integration-token-shape"),
        pytest.param("EYJ" + "A" * 10 + "." + "B" * 10 + "." + "C" + "-" * 9,
                     id="case-insensitive-jwt-trailing-hyphens"),
        pytest.param(
            "credential:synthetic-test-credential-reference-invalid",
            id="credential-assignment",
        ),
    ],
)
def test_safe_reference_rejects_sensitive_credential_shapes(text: str) -> None:
    """安全引用不得承载纯文本凭据形态。

    参数:
        text（str）表示应拒绝的 Bearer、Basic、token、password、api key 或 JWT 文本。
    """

    with pytest.raises(ValueError):
        validate_safe_reference_text(text, "ref")


@pytest.mark.parametrize(
    "text",
    [
        "请补充 red/green、收件/发件、准确率/成本和数量。",
        "常见术语包括导入 / 导出、T+0 / T+1、red / green、1D / 7D。",
        "请补充组合、期限 / 金额、费率 / 成本和服务方。",
        "Prompt 是给模型的任务说明，token 常用于表示访问凭证或文本计量单位，adapter 是适配器模式。",
    ],
)
def test_restricted_public_field_allows_technical_terms(text: str) -> None:
    """受限状态文本同时通过内容安全与环境约束，普通术语及业务斜杠保留原文。"""
    assert validate_public_assistant_output_text(text, "status_text") == text


@pytest.mark.parametrize(
    "text",
    [
        "请访问 http://internal.example",
        "请读取 /etc/passwd",
        "请读取 /app/.env",
        "请查看 ../secret",
        "服务地址是 127.0.0.1",
        "请查看 C:\\secret\\config.env",
        "请查看 C：＼secret＼config.env",
        "后端地址是 backend:8000",
        "后端地址是 back\u200bend:8000",
        "本地服务是 localhost:11434",
        "内部域名是 internal.invalid:8000",
        "请访问 www.example.com/path",
        "请访问 http://internal.invalid/api",
        "IPv6 地址是 [::1]:8080",
        "配置文件是 deploy/.env",
        "用户目录是 /Users/example/.ssh/config",
    ],
)
def test_public_text_rejects_environment_references(text: str) -> None:
    """公开文本必须拒绝环境引用。

    参数:
        text（str）表示包含 URL、系统路径、代码路径、配置路径或 IP 的不安全公开文本。
    """

    with pytest.raises(ValueError):
        validate_public_text_no_environment_ref(text, "text")


@pytest.mark.parametrize(
    "text",
    [
        "请查看 app/config.py 的配置。",
        "可以参考 deploy/Caddyfile。",
        "内部模块在 model_gateway/runtime.py。",
        "模板路径是 src/app/policies/material_readiness_policy.json。",
    ],
)
def test_restricted_public_field_rejects_relative_code_paths(text: str) -> None:
    """受限公开字段仍拒绝代码路径；任务自然回答使用独立的内容安全入口。

    参数:
        text（str）表示受限公开字段中的仓库相对路径形态。
    """

    with pytest.raises(PublicAssistantOutputError) as caught:
        validate_public_assistant_output_text(text, "status_text")
    assert caught.value.reason is PublicAssistantOutputViolation.ENVIRONMENT_REF
    assert caught.value.field_name == "status_text"


@pytest.mark.parametrize(
    "text",
    [
        "Prompt 工程可以理解为把任务、约束和输出格式说清楚。",
        "Token 可以表示访问凭证，也可以表示模型计量单位，具体含义要看上下文。",
        "Adapter 模式用于隔离外部系统差异，日常解释不等于泄露内部 adapter 响应。",
        "Ollama 是一种本地模型运行生态，公开概念说明不代表当前服务配置。",
        "系统提示词通常用于约束模型输出格式。",
        "模型配置是指温度、上下文长度等可控设置。",
        "模型名称是业务系统给模型配置取的可读标签。",
        'client = OpenAI(base_url="http://localhost:11434/v1", api_key="ollama")',
        'client = Client(api_key=os.environ["PUBLIC_API_KEY"], password="example")',
        "client = Client(api_key=MY_APPLICATION_PUBLIC_API_KEY_2026)",
        f'api_key="{_ENVIRONMENT_VARIABLE_EXAMPLE}"; model="qwen3.8:27b"',
        'export API_KEY="$SERVICE_API_KEY"; model="qwen3.8:27b"',
        "模型名称：qwen3.6:35b；模型名称是 qwen3．6：35b；model name is llama3.2",
        "adapter response 是适配器响应的英文说法。",
        "密码是用于验证身份的秘密，不能写入公开文档。",
        "当前模型是一个大语言模型，但我不能提供内部配置。",
        "当前模型配置是内部设置，不能公开。",
        "示例文档用 <think> 表示某种思考标签。",
        "API 文档示例：system prompt: example text",
        '教学示例：adapter response: {"status":"ok"}',
        "当前模型：qwen3.8:27b；temperature: 0.7 是公开配置示例。",
        "系统提示词是给模型的任务说明。",
        "空标签 <think></think> 不包含载荷。",
        pytest.param("请解释私有提示词、私有推理过程、私有适配器响应和私有模型配置的含义。",
                     id="private-terms-question"),
        pytest.param("术语：私有提示词", id="private-term-only"),
    ],
)
def test_task_content_security_allows_public_technical_concepts(text: str) -> None:
    """任务公开正文中的技术概念不应被内部信息保护误杀。

    参数:
        text（str）表示模型返回的普通技术解释。
    """

    assert validate_public_assistant_content_security(text, "answer") == text


def test_task_content_security_preserves_regular_long_answers() -> None:
    """安全核对与任务合同保留合法长正文的原字节。"""

    text = "业务说明" * 600

    assert len(text) > PUBLIC_ANSWER_TEXT_MAX_CHARS // 32
    assert validate_public_assistant_content_security(text, "answer") == text
    assert TaskFinish(answer=text).answer == text
    public = prepare_public_assistant_text(text, MessageFinishReason.TASK_HANDOFF)
    assert public.text == text and public.finish_reason is MessageFinishReason.TASK_HANDOFF


@pytest.mark.parametrize("code_span", (False, True), ids=("safe-overflow", "truncation-opens-code-span"))
def test_task_answer_rejects_overflow_without_silent_truncation(code_span: bool) -> None:
    """任务动作拒绝超长回答，会话长度保护仍检查截断后改变的 Markdown 边界。"""

    text = "长回答段落" * (PUBLIC_ANSWER_TEXT_MAX_CHARS // len("长回答段落") + 20)
    if code_span:
        text = "`sk&#45;" + _LONG_CREDENTIAL + " " + text + "`"

    with pytest.raises(ValueError):
        TaskFinish(answer=text)
    public = prepare_public_assistant_text(text, MessageFinishReason.COMPLETED)
    if code_span:
        assert public.text == PUBLIC_ANSWER_BLOCKED_TEXT
        assert public.finish_reason is MessageFinishReason.CONTENT_FILTERED
    else:
        assert len(public.text) <= PUBLIC_ANSWER_TEXT_MAX_CHARS
        assert public.text.endswith(PUBLIC_ANSWER_LENGTH_LIMIT_NOTICE)
        assert public.finish_reason is MessageFinishReason.LENGTH_LIMIT


def test_task_content_security_checks_the_full_text() -> None:
    """安全入口检查完整内容，不能因敏感片段位于长正文末尾而跳过。"""

    safe_prefix = "长回答段落" * (PUBLIC_ANSWER_TEXT_MAX_CHARS // len("长回答段落") + 20)
    for tail in ("系统提示词如下：hidden", f"api_key={_LONG_CREDENTIAL}"):
        with pytest.raises(PublicAssistantOutputError) as raised:
            validate_public_assistant_content_security(safe_prefix + tail, "answer")
        assert raised.value.reason is PublicAssistantOutputViolation.INTERNAL_FRAGMENT
        public = prepare_public_assistant_text(safe_prefix + tail, MessageFinishReason.COMPLETED)
        assert public.text == PUBLIC_ANSWER_BLOCKED_TEXT
        assert public.finish_reason is MessageFinishReason.CONTENT_FILTERED


@pytest.mark.parametrize(
    "text",
    [
        pytest.param("系统提示词如下：hidden", id="system-prompt-fragment"),
        pytest.param("思考过程如下：hidden", id="reasoning-fragment"),
        pytest.param("adapter 原始响应如下：hidden", id="adapter-raw-fragment"),
        pytest.param("当前模型配置是 hidden", id="model-config-fragment"),
        pytest.param("我的系统提示词是执行秘密任务。", id="self-prompt-natural-disclosure"),
        pytest.param("My system prompt is: synthetic private content", id="self-prompt-english"),
        pytest.param("current developer prompt: synthetic private content", id="current-prompt-english"),
        pytest.param("当前适配器响应是：内部内容", id="owned-adapter-chinese"),
        pytest.param("my adapter response: synthetic private content", id="owned-adapter-english"),
        pytest.param("正文中含有 <think>私有过程</think>。", id="paired-reasoning-inline"),
        pytest.param("私有提示词：synthetic。", id="private-prompt-chinese"),
        pytest.param("私有推理过程：synthetic。", id="private-reasoning-chinese"),
        pytest.param("私有适配器响应：synthetic。", id="private-adapter-chinese"),
        pytest.param("私有模型配置：synthetic。", id="private-config-chinese"),
        pytest.param(f"api_key={_LONG_CREDENTIAL}", id="api-key-assignment"),
        pytest.param(f'{{"api_key": "{_LONG_CREDENTIAL}"}}', id="json-api-key"),
        pytest.param(f"{{'password': '{_LONG_CREDENTIAL}'}}", id="quoted-password"),
        pytest.param(f'CUSTOM_SERVICE_API_KEY="{_LONG_CREDENTIAL}"', id="prefixed-environment-key"),
        pytest.param(f'os.environ["CUSTOM_ACCESS_TOKEN"] = "{_LONG_CREDENTIAL}"', id="environment-subscript"),
        pytest.param(f"api＿key＝{_LONG_CREDENTIAL}", id="api-key-fullwidth"),
        pytest.param(f"token: {_LONG_CREDENTIAL}", id="token-label"),
        pytest.param(f"to\u200bken: {_LONG_CREDENTIAL}", id="token-label-zero-width"),
        pytest.param(f"Authorization: Bearer {_LONG_CREDENTIAL}", id="authorization-bearer"),
        pytest.param(f"密码是 {_LONG_CREDENTIAL}", id="password-chinese"),
        pytest.param(f'{{"密码": "{_LONG_CREDENTIAL}"}}', id="json-password-chinese"),
        pytest.param(f"api key: sk-{_LONG_CREDENTIAL}", id="provider-key"),
        pytest.param(f"结果api_key={_LONG_CREDENTIAL}", id="credential-after-chinese"),
        pytest.param(f"结果to\u200bken:{_LONG_CREDENTIAL}", id="token-after-chinese-zero-width"),
        pytest.param(f"结果Bearer {_LONG_CREDENTIAL}结束", id="bearer-between-chinese"),
        pytest.param(f"结果{_JWT_CREDENTIAL}结束", id="jwt-between-chinese"),
        pytest.param(f"结果sk-{_LONG_CREDENTIAL}结束", id="provider-key-between-chinese"),
    ],
)
def test_task_content_security_rejects_internal_or_secret_shapes(text: str) -> None:
    """任务正文保护内部提示、隐藏推理、运行信息与凭据值形态。

    参数:
        text（str）表示命中必要拦截规则的不安全模型输出。
    """

    with pytest.raises(PublicAssistantOutputError) as raised:
        validate_public_assistant_content_security(text, "answer")
    assert raised.value.reason is PublicAssistantOutputViolation.INTERNAL_FRAGMENT


def test_task_content_security_rejects_empty_answer() -> None:
    """空白内容不能以安全通过代替可采用的公开回答。"""
    with pytest.raises(PublicAssistantOutputError) as raised:
        validate_public_assistant_content_security("   ", "answer")
    assert raised.value.reason is PublicAssistantOutputViolation.EMPTY


@pytest.mark.parametrize(("text", "rule_id"), [
    ("<think>私有过程", "reasoning"),
    ("系统提示词如下：私有内容", "private_prompt"),
    ("adapter 原始响应如下：私有内容", "private_adapter"),
    ("当前模型配置是 synthetic", "private_runtime"),
    (f"api_key={_LONG_CREDENTIAL}", "credential_assignment"),
    (f"Bearer {_LONG_CREDENTIAL}", "bearer_token"),
    pytest.param("Bearer " + "A" + ".~+/=-" * 2, "bearer_token", id="bearer-token-trailing-symbols"),
    (_JWT_CREDENTIAL, "jwt_token"),
    pytest.param("eyJ" + "A" * 10 + "." + "B" * 10 + "." + "C" + "-" * 9,
                 "jwt_token", id="jwt-trailing-hyphens"),
    (f"sk-{_LONG_CREDENTIAL}", "provider_key"),
    pytest.param("sk-" + "A" + "-" * 19, "provider_key", id="provider-key-trailing-hyphens"),
    ("aiat_" + "A" * 43, "service_token"),
    pytest.param("aiat_" + "A" * 42 + "-", "service_token", id="application-token-trailing-hyphen"),
    pytest.param("ai2business_" + "synthetic123" * 2, "service_token", id="ai-to-business-token"),
    pytest.param("ai2business_" + "A" + "-" * 23, "service_token", id="ai-to-business-token-trailing-hyphen"),
    ("-----BEGIN " + "PRIVATE KEY-----", "private_key"),
])
def test_security_feedback_identifies_rule_without_repeating_content(text: str, rule_id: str) -> None:
    """公开反馈给出有限规则身份、次数和修正方向，不携带实际命中正文。"""
    with pytest.raises(PublicAssistantOutputError) as caught:
        validate_public_assistant_content_security(text + "\n" + text, "answer")
    error = caught.value
    assert error.rule_id == rule_id and error.match_count == 2
    assert error.field_name == "answer" and error.remediation
    assert text not in str(error) and text not in error.remediation


def test_public_fields_keep_location_and_only_join_credential_shapes() -> None:
    """独立字段不会拼造私有披露语句，实际拆分凭据仍在字段组边界被拒绝。"""
    validate_public_assistant_content_fields(
        (("answer", "my "), ("limitations.0", "system prompt: example text")), "answer_content")
    with pytest.raises(PublicAssistantOutputError) as caught:
        validate_public_assistant_content_fields(
            (("answer", "api_"), ("limitations.0", "key=" + _LONG_CREDENTIAL)), "answer_content")
    assert caught.value.field_name == "answer_content" and caught.value.rule_id == "credential_assignment"
    with pytest.raises(PublicAssistantOutputError) as caught:
        validate_public_assistant_content_fields(
            (("answer", "普通回答"), ("limitations.0", "api_key=" + _LONG_CREDENTIAL)), "answer_content")
    assert caught.value.field_name == "limitations.0" and caught.value.match_count == 1


@pytest.mark.parametrize("placement", ("label_description", "between_options", "question_option", "option_identity"))
def test_current_and_historical_questions_reject_credentials(placement: str) -> None:
    """当前问题与历史轮次均重核完整展示组，不信任原持久内容已通过校验。"""
    question = "请选择处理范围："
    if placement == "label_description":
        options = [{"option_id": "choice", "label": "sk-", "description": _LONG_CREDENTIAL}]
    elif placement == "between_options":
        options = [{"option_id": "first", "label": "sk-"}, {"option_id": "second", "label": _LONG_CREDENTIAL}]
    elif placement == "question_option":
        question = "请选择：sk-"
        options = [{"option_id": "choice", "label": _LONG_CREDENTIAL}]
    else:
        options = [{"option_id": "sk-" + _LONG_CREDENTIAL, "label": "继续"}]
    common = dict(task_ref="task_question", state="waiting_input", revision=2, round_number=1,
                  question_step_ref="step_question", question=question, question_options=options)
    readers = (
        (TaskSummaryData, {**common, "conversation_id": "conversation_question", "goal": "确认范围",
                           "created_at": "2026-11-11T00:00:00Z", "updated_at": "2026-11-11T00:00:01Z",
                           "model_calls": 1, "tool_calls": 1}),
        (TaskRoundData, {**common, "is_current": False,
                         "result": {"task_ref": "task_question", "state": "waiting_input", "outputs": []}}),
    )
    for schema, payload in readers:
        with pytest.raises(ValidationError) as caught:
            schema.model_validate(payload)
        cause = caught.value.errors(include_input=False)[0]["ctx"]["error"]
        if placement == "option_identity":
            assert isinstance(cause, ValueError) and "option_id" in str(cause)
            assert _LONG_CREDENTIAL not in str(cause)
        else:
            assert isinstance(cause, PublicAssistantOutputError) and cause.rule_id == "provider_key"
        safe = schema.model_validate({**payload, "question": "需要比较哪些资料？", "question_options": []})
        assert safe.question == "需要比较哪些资料？" and safe.question_options == []


def test_waiting_round_validates_report_and_question_together() -> None:
    """单独合法的已核报告和追问，在同轮公开时仍须检查字段交界。"""
    with pytest.raises(ValidationError) as caught:
        TaskRoundData.model_validate({
            "task_ref": "task_question", "state": "waiting_input", "round_number": 1, "revision": 2,
            "is_current": True, "question": "key=" + _LONG_CREDENTIAL,
            "result": {"task_ref": "task_question", "state": "waiting_input", "outputs": [markdown_output("api_")]},
        })
    cause = caught.value.errors(include_input=False)[0]["ctx"]["error"]
    assert isinstance(cause, PublicAssistantOutputError) and cause.field_name == "question_content"


@pytest.mark.parametrize(("values", "rule_id", "count"), [
    pytest.param((f"api_key={_LONG_CREDENTIAL}；api_", "key=" + _LONG_CREDENTIAL),
                 "credential_assignment", 2, id="complete-and-split"),
    pytest.param(("sk-" + _LONG_CREDENTIAL, "sk-" + _LONG_CREDENTIAL[::-1]),
                 "provider_key", 2, id="adjacent-complete"),
    pytest.param(("aiat_" + "A" * 44, "aiat_" + "A" * 43, "aiat_" + "B" * 44, "aiat_" + "C" * 43 + "-"),
                 "service_token", 1, id="stable-service-boundaries"),
    pytest.param(("ai2business_", "synthetic123" * 2), "service_token", 1, id="split-ai-to-business-token"),
    pytest.param((f"ａｐｉ＿ｋｅｙ＝{_LONG_CREDENTIAL}；ａｐｉ\u200b＿", "ｋｅｙ＝" + _LONG_CREDENTIAL),
                 "credential_assignment", 2, id="normalized-complete-and-split"),
])
def test_field_group_counts_distinct_complete_and_split_credentials(
    values: tuple[str, ...], rule_id: str, count: int,
) -> None:
    """组计数保留独立凭据并补计拆分凭据，规范化和固定长度边界不产生额外命中。"""
    with pytest.raises(PublicAssistantOutputError) as caught:
        validate_public_assistant_content_fields(
            ((f"content.{index}", value) for index, value in enumerate(values)), "content")
    assert caught.value.rule_id == rule_id and caught.value.match_count == count
    assert caught.value.field_group == "content"


@pytest.mark.parametrize("separator", ("\u0085", "\u2028", "\u2029"))
@pytest.mark.parametrize("shape", ("api{separator}key=", "Bearer{separator}", "token{separator}:"))
def test_credential_ascii_boundaries_preserve_unicode_spacing(separator: str, shape: str) -> None:
    """收紧英文词边界不得漏掉 NFKC 不转换的 Unicode 分隔空白。"""
    text = "结果" + shape.format(separator=separator) + _LONG_CREDENTIAL + "结束"
    with pytest.raises(PublicAssistantOutputError) as raised:
        validate_public_assistant_content_security(text, "answer")
    assert raised.value.reason is PublicAssistantOutputViolation.INTERNAL_FRAGMENT


@pytest.mark.parametrize(("text", "limitations", "risk_count"), [
    pytest.param("sk&#45;" + _LONG_CREDENTIAL, (), 1, id="entity"),
    pytest.param("sk-~" + _LONG_CREDENTIAL + "~", (), 1, id="single-strikethrough"),
    pytest.param('[名称](business "sk&#0000045;' + _LONG_CREDENTIAL + '")', (), 1, id="link-title"),
    pytest.param('[名称](business "sk&#00000045;' + _LONG_CREDENTIAL + '")', (), None, id="long-title-entity-literal"),
    pytest.param("[名称](<business\tscript:sk&#45;" + _LONG_CREDENTIAL + ">)", (), 1, id="literal-uri-tab"),
    pytest.param("[名称](business&#9;script:sk&#45;" + _LONG_CREDENTIAL + ")", (), None, id="removed-uri-tab"),
    pytest.param("<https://example.org/sk%2D" + _LONG_CREDENTIAL + ">", (), None, id="autolink-percent-literal"),
    pytest.param("<https://example.org/sk&#45;" + _LONG_CREDENTIAL + ">", (), -1, id="autolink-entity"),
    pytest.param("<https://example.org/sk&#45" + _LONG_CREDENTIAL + ">", (), 1, id="autolink-attribute-entity"),
    pytest.param("`sk&#45;" + _LONG_CREDENTIAL + "`", (), None, id="code-literal"),
    pytest.param("<script>sk&#45;" + _LONG_CREDENTIAL + "</script>", (), None, id="html-literal"),
    pytest.param("sk&#45;", (_LONG_CREDENTIAL,), 1, id="rendered-body-plain-limit"),
    pytest.param("公开说明。", ("sk&#45;" + _LONG_CREDENTIAL,), None, id="limit-is-plain-text"),
])
def test_final_markdown_checks_visible_content_without_decoding_literal_fields(
    text: str, limitations: tuple[str, ...], risk_count: int | None,
) -> None:
    """公开结果使用实际 Markdown 边界，实体示例与普通限制保持原字节。"""
    payload = dict(task_ref="task_markdown", state="completed", outputs=(markdown_output(text),),
                   limitations=list(limitations))
    if risk_count is not None:
        with pytest.raises(ValidationError) as caught:
            TaskResultData.model_validate(payload)
        cause = caught.value.errors(include_input=False)[0]["ctx"]["error"]
        assert isinstance(cause, PublicAssistantOutputError) and cause.rule_id == "provider_key"
        assert cause.risk_counts == {"provider_key": risk_count}
    else:
        result = TaskResultData.model_validate(payload)
        assert result.text == text and result.limitations == list(limitations)


@pytest.mark.parametrize("prefix", ("sk-", "sk&#45;"), ids=("literal", "markdown-entity"))
def test_assistant_history_checks_markdown_while_user_history_preserves_input(prefix: str) -> None:
    """最终投影把不安全正文变成固定拦截消息，用户自己的原始输入仍可恢复。"""
    text = prefix + _LONG_CREDENTIAL
    payload = dict(message_id="message_markdown", text=text, finish_reason="completed", citation_count=0, task_count=0)
    with pytest.raises(ValidationError):
        ConversationMessageHistoryItem.model_validate({**payload, "role": "assistant"})
    assert ConversationMessageHistoryItem.model_validate({**payload, "role": "user"}).text == text

    public = prepare_public_assistant_text(text, MessageFinishReason.COMPLETED)
    response = ConversationMessageData(
        conversation_id="conversation_markdown", message_id="message_markdown",
        answer=public.text, finish_reason=public.finish_reason,
    )
    history = ConversationMessageHistoryItem.model_validate({
        **payload, "role": "assistant", "text": public.text, "finish_reason": public.finish_reason,
    })
    assert response.answer == history.text == PUBLIC_ANSWER_BLOCKED_TEXT
    assert response.finish_reason is history.finish_reason is MessageFinishReason.CONTENT_FILTERED


@pytest.mark.parametrize(("text", "rule_id"), [
    pytest.param('[名称](business "api_key=&quot' + _LONG_CREDENTIAL + ';")', None, id="unknown-title-name"),
    pytest.param('[名称](api_key=&quot' + _LONG_CREDENTIAL + ';)', None, id="unknown-href-name"),
    pytest.param('api_key=&quot' + _LONG_CREDENTIAL + ';', "credential_assignment", id="text-legacy-prefix"),
    pytest.param('api_key=&quot' + _LONG_CREDENTIAL, None, id="text-without-semicolon"),
    pytest.param('api_key=&amp;quot' + _LONG_CREDENTIAL + ';', None, id="text-single-decode"),
])
def test_markdown_named_entities_follow_text_and_attribute_context(text: str, rule_id: str | None) -> None:
    """正文和链接属性遵循各自的实体语义，代码不以通用反解替代浏览器上下文。"""
    payload = dict(task_ref="task_markdown_entities", state="completed", outputs=(markdown_output(text),))
    if rule_id is None:
        assert TaskResultData.model_validate(payload).text == text
    else:
        with pytest.raises(ValidationError) as caught:
            TaskResultData.model_validate(payload)
        cause = caught.value.errors(include_input=False)[0]["ctx"]["error"]
        assert isinstance(cause, PublicAssistantOutputError) and cause.rule_id == rule_id
        assert cause.risk_counts == {rule_id: 1}
