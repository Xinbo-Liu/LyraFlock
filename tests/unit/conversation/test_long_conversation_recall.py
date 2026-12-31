"""核对长会话中的原话回读、授权范围、模型输入和最终答复。"""

from dataclasses import replace
from datetime import timedelta
from unittest.mock import AsyncMock

import pytest

from agent_contracts.runtime.native_model import ModelRequest
from agent_contracts.tasks.models import TaskFinish
from app.application.answers.quantities import checked_quote_display
from app.application.answers.quantity_units import display_units_for
from app.application.conversation.commands import UuidReferenceFactory
from app.application.conversation.contracts import AgreementSource, AsyncConversationQueryPort
from app.application.conversation.flow_state import MessageFlowContext
from app.application.conversation.memory_store import InMemoryConversationStore
from app.application.conversation.service import ConversationService
from app.application.conversation.task_context import ConversationTaskContextBuilder
from app.application.tasks.authorization import TaskExecutionAuthorization, task_owner
from app.application.tasks.history import TaskHistoryEntry
from app.application.tasks.models import TaskRun
from app.application.tasks.policy import TASK_POLICY
from app.application.tasks.runner import TaskRunner
from app.application.tasks.service import TaskService
from app.application.tasks.tools import TaskToolBindings
from app.schemas.common import now_utc
from app.schemas.conversation import ConversationMessageCreate, ConversationMessageDisplay, DisplayCard
from app.schemas.tasks import TaskCreate
from tests.unit.conversation.conversation_api_test_support import (
    _add_test_conversation,
    _async_test_store,
    _ConversationTaskAuthorization,
    _stored_assistant_message,
    _stored_conversation,
    _stored_user_message,
    _trusted_context,
)
from tests.unit.tasks.support import MemoryStore, ScriptModel, ScriptResult, setup_run, task_answer_turns


@pytest.mark.anyio
@pytest.mark.parametrize(("turn_count", "statement"), [
    (6, "请记下本次演练的项目核对码是 {}。"),
    (7, "请记下本次演练的项目核对码是 {}。"),
    (14, "请记下本次演练的项目核对码是 {}。"),
    (6, "请记下本次演练的项目核对码是 {}。记住了吗？"),
    (14, "请记下本次演练的项目核对码是 {}。记住了吗？"),
    (14, "本次演练的项目核对码 {}。"),
    (14, "本次演练的项目核对码是 {}，记住了吗？"),
    (14, "请记下本次演练的项目核对码是 {}\n记住了吗？"),
])
async def test_conversation_agreement_is_available_to_new_task(turn_count: int, statement: str) -> None:
    """模型桩只在真正看到原值时作答；相同归属的另一个会话不能取回该值。"""
    backend, task_store = InMemoryConversationStore(), MemoryStore()
    now = now_utc()
    code = "LM-57329" if turn_count == 14 else "YT-68431"
    original = _stored_conversation("conversation_with_agreement")
    empty = _stored_conversation("conversation_without_agreement")
    for index in range(turn_count):
        text = statement.format(code) if index == 0 else f"补充第 {index} 项会议安排。"
        user_message = _stored_user_message(f"user_{index}", text)
        assistant_message = _stored_assistant_message(f"assistant_{index}", "已收到。")
        time = now - timedelta(seconds=2 * (turn_count - index))
        original.messages.extend((replace(user_message, created_at=time),
                                  replace(assistant_message, created_at=time + timedelta(seconds=1))))
    assert not original.session_facts
    await _add_test_conversation(backend, original)
    await _add_test_conversation(backend, empty)

    def answer_from_request(request: ModelRequest) -> ScriptResult:
        """从当前真实请求中选择回答；问题本身和无关轮不含代号。"""
        seen = any(code in message.content_text for message in request.messages)
        return task_answer_turns(TaskFinish(answer=code if seen else "未提供"))

    model = ScriptModel(answer_from_request, answer_from_request)
    authority = _ConversationTaskAuthorization(task_store, now_utc)
    tasks = TaskService(
        task_store, TaskRunner(task_store, model, TaskToolBindings(()), TaskExecutionAuthorization(authority)),
        authority, round_admission=authority,
    )
    service = ConversationService(_async_test_store(backend), UuidReferenceFactory(), task_service=tasks,
                                  task_authorization=authority)
    trusted = _trusted_context()
    try:
        cases = [(original, code)]
        if turn_count == 14:
            cases.insert(0, (empty, "未提供"))
        for conversation, expected in cases:
            question = TaskCreate(conversation_id=conversation.conversation_id,
                                  goal="本次演练的项目核对码是什么？", request_key=conversation.conversation_id)
            summary = await service.tasks.create(trusted, question)
            result = await tasks.wait(task_owner(trusted), summary.task_ref)
            assert result.result is not None
            assert any(code in message.content_text for message in model.requests[-1].messages) == (expected == code)
            assert result.result.text == expected
    finally:
        await tasks.aclose()


@pytest.mark.anyio
async def test_identifier_candidates_exclude_questions_hypotheses_and_quotations() -> None:
    conversation = _stored_conversation("conversation_identifiers")
    conversation.messages.extend(_stored_user_message(str(i), text) for i, text in enumerate((
        "本次演练的项目核对码是 LM-100 吗？",
        "假如需要复核，本次演练的项目核对码 LM-200，怎么办？",
        "“本次演练的项目核对码 LM-300”是什么意思？",
        "示例：本次演练的项目核对码 LM-400。",
    )))
    backend = InMemoryConversationStore()
    await _add_test_conversation(backend, conversation)
    assert not await _async_test_store(backend).recall_user_agreements(
        authorization_space_ref=conversation.authorization_space_ref, conversation_id=conversation.conversation_id,
        query="本次演练的项目核对码是什么？")


@pytest.mark.anyio
@pytest.mark.parametrize("excluded", [
    "本次演练的项目核对码是 LM-100 吗？",
    "假如本次演练的项目核对码 LM-200，请暂停登记。",
    "“本次演练的项目核对码 LM-300”是什么意思？",
    "示例：本次演练的项目核对码 LM-400。",
])
async def test_excluded_parts_cannot_make_an_unrelated_identifier_match(excluded: str) -> None:
    """同消息中另有真实编号时，被排除的词项也不能触发召回。命中后仍可回读整条原文。"""
    conversation = _stored_conversation("conversation_mixed_identifiers")
    text = "设备巡检记录 EB-774。" + excluded
    conversation.messages.append(_stored_user_message("mixed", text))
    backend = InMemoryConversationStore()
    await _add_test_conversation(backend, conversation)
    store = _async_test_store(backend)
    scope = dict(authorization_space_ref=conversation.authorization_space_ref,
                 conversation_id=conversation.conversation_id)
    assert not await store.recall_user_agreements(**scope, query="本次演练的项目核对码是什么？")
    sources = await store.recall_user_agreements(**scope, query="设备巡检记录呢？")
    assert [source.text for source in sources] == [text]


@pytest.mark.anyio
async def test_timeline_delivers_first_and_latest_scoped_messages_to_the_model() -> None:
    conversation = _stored_conversation("revision_timeline")
    updates = [f"北区现场的温度单位改为刻度{i:02}。" for i in range(13)]
    noise = [f"北区现场的温度单位备注设为备忘{i:02}。" for i in range(13)]
    noise.extend(f"南区现场的温度单位定为南区刻度{i:02}。" for i in range(13))
    texts = [*updates, *noise, *("本次会议已结束。" for _ in range(TASK_POLICY.history_messages))]
    conversation.messages.extend(_stored_user_message(f"history_{i}", text) for i, text in enumerate(texts))
    backend, task_store = InMemoryConversationStore(), MemoryStore()
    await _add_test_conversation(backend, conversation)
    model = ScriptModel(task_answer_turns(TaskFinish(answer="已查阅。")))
    authority = _ConversationTaskAuthorization(task_store, now_utc)
    tasks = TaskService(task_store, TaskRunner(task_store, model, TaskToolBindings(()),
                        TaskExecutionAuthorization(authority)), authority, round_admission=authority)
    service = ConversationService(_async_test_store(backend), UuidReferenceFactory(), task_service=tasks,
                                  task_authorization=authority)
    try:
        trusted = _trusted_context()
        task = await service.tasks.create(trusted, TaskCreate(conversation_id=conversation.conversation_id,
            goal="北区现场的温度单位登记之初是多少，后来改为什么？请按时间顺序列出新旧值。", request_key="timeline"))
        result = await tasks.wait(task_owner(trusted), task.task_ref)
        assert result.result
        inputs = "\n".join(message.content_text for message in model.requests[-1].messages)
        assert updates[0] in inputs and updates[-1] in inputs
        assert all(text not in inputs for text in noise)
    finally:
        await tasks.aclose()


@pytest.mark.anyio
@pytest.mark.parametrize("allowed", [True, False])
async def test_agreement_and_visible_card_share_current_round_authorization(allowed: bool) -> None:
    """同一次构建中的短窗卡片和旧约定依赖同一轮，复用成功或拒绝结果。"""
    trusted, now = _trusted_context(), now_utc()
    conversation = _stored_conversation("conversation_overlapping_round")
    conversation.messages.extend(_stored_user_message(f"turn_{i}", "会议安排。")
                                 for i in range(TASK_POLICY.history_messages - 2))
    text = "海梧项目报告期间定为2025年。"
    conversation.messages.append(_stored_user_message("old", text))
    card = DisplayCard(card_ref="card_previous", title="任务", text="已完成。", task_ref="task_previous",
                       task_round_number=1)
    conversation.messages.append(replace(_stored_assistant_message("previous", "已完成。"),
                                         display=ConversationMessageDisplay(cards=[card])))
    context = MessageFlowContext(authorization_space_ref=conversation.authorization_space_ref,
        conversation_id=conversation.conversation_id, request=ConversationMessageCreate(message_text="观测期间呢？"),
        trace_id="trace", trusted_context=trusted, conversation=conversation, user_message_id="current",
        accepted_at=now, idempotency_key_ref=None, idempotency_request_hash=None, execution_ref="execution")
    queries, tasks = AsyncMock(spec=AsyncConversationQueryPort), AsyncMock(spec=TaskService)
    queries.recall_user_agreements.return_value = (AgreementSource(0, "old", text, "task_previous"),)
    tasks.history_candidates.return_value = ()
    tasks.history_entry.return_value = TaskHistoryEntry("已完成。", (), now) if allowed else None
    metadata = await ConversationTaskContextBuilder(tasks, queries=queries).build(context)
    history = metadata["history"]
    assert isinstance(history, list)
    assert ({"role": "user", "source_message_id": "old", "agreement_sequence": 0, "text": text} in history) is allowed
    assert sum(isinstance(entry, dict) and entry.get("text") == text for entry in history) == int(allowed)
    tasks.history_entry.assert_awaited_once_with(task_owner(trusted), "task_previous", round_number=1,
                                                scope=context.knowledge_scope, space_ref=None, source_refs=(),
                                                attachment_refs=frozenset())


@pytest.mark.anyio
async def test_unavailable_submissions_leave_only_authorized_turns_and_independent_user_words() -> None:
    conversation = _stored_conversation("conversation_requests")
    # 回执到达顺序与用户提交顺序不同；首轮、补答和独立陈述各自保留其原始身份。
    conversation.messages.extend(_stored_user_message(mid, text) for mid, text in (
        ("first", "编写一份报告。"), ("kept", "编写一份报告。"), ("followup", "按旧单补充报告。"),
        ("fact", "我习惯用摄氏度记录温度。")))
    conversation.task_inputs = {"first": ("closed", 1), "kept": ("open", 1), "followup": ("closed", 2)}
    for mid, task, number in (("reply_ok", "open", 1), ("reply_closed", "closed", 1)):
        card = DisplayCard(card_ref=mid, title="任务", text="查看结果", task_ref=task, task_round_number=number)
        conversation.messages.append(replace(_stored_assistant_message(mid, "任务已受理。"),
                                             display=ConversationMessageDisplay(cards=[card])))
    trusted, now = _trusted_context(), now_utc()
    context = MessageFlowContext(authorization_space_ref=conversation.authorization_space_ref,
        conversation_id=conversation.conversation_id,
        request=ConversationMessageCreate(message_text="现在是什么季节？"),
        trace_id="trace", trusted_context=trusted, conversation=conversation, user_message_id="new",
        accepted_at=now, idempotency_key_ref=None, idempotency_request_hash=None, execution_ref="exec")
    tasks = AsyncMock(spec=TaskService)
    tasks.history_candidates.return_value = ()
    tasks.history_entry.side_effect = lambda owner, task_ref, **_: (
        TaskHistoryEntry("上一份报告已完成。", (), now) if task_ref == "open" else None)
    history = (await ConversationTaskContextBuilder(tasks).build(context))["history"]
    assert isinstance(history, list)
    assert [(item["source_message_id"], item["text"]) for item in history
            if isinstance(item, dict) and item.get("role") == "user"] == [
        ("kept", "编写一份报告。"), ("fact", "我习惯用摄氏度记录温度。")]
    assert [(call.args[1], call.kwargs["round_number"]) for call in tasks.history_entry.await_args_list] == [
        ("open", 1), ("closed", 1)]


@pytest.mark.anyio
async def test_site_settings_keep_their_original_scope_and_sequence() -> None:
    conversation = _stored_conversation("site_settings")
    statements = (
        ("initial", "北区现场的温度单位设为摄氏度，采样周期定为十分钟。"),
        ("new_unit", "更正，北区现场的温度单位改为华氏度。"),
        ("withdraw", "撤销北区现场的采样周期约定。"),
        *((f"other_{i}", "南区现场的温度单位为开尔文，采样周期设为五分钟。") for i in range(12)),
        ("report", "测量报告记载：“北区现场的温度单位改为开尔文。”"),
        ("related", "根据旧记录，北区现场的温度单位改为开尔文。"),
        ("conditional", "如果改用北区现场的温度单位，采样周期改为一秒。"),
    )
    conversation.messages.extend(_stored_user_message(key, text) for key, text in statements)
    store = InMemoryConversationStore()
    await _add_test_conversation(store, conversation)
    result = await _async_test_store(store).recall_user_agreements(
        authorization_space_ref=conversation.authorization_space_ref, conversation_id=conversation.conversation_id,
        query="北区现场的温度单位和采样周期是什么？")
    assert [(item.sequence, item.message_id, item.text) for item in result] == [
        (i, key, text) for i, (key, text) in enumerate(statements[:3])]


@pytest.mark.anyio
async def test_scoped_agreement_sources_survive_task_recovery() -> None:
    """任务持久化保留当前项目的原设置与更正的原消息、顺序和授权来源。"""
    conversation = _stored_conversation("report_scope")
    conversation.messages.append(_stored_user_message("first", "海梧公司本次的报告期间为2024年度，金额单位为万元。"))
    correction = "更正海梧公司本次的口径：报告期间改为2025年度，金额单位改为亿元。"
    conversation.messages.append(_stored_user_message("correct", correction))
    for index in range(14):
        unrelated = f"南区{index}项目的报告期间为2026年度，金额单位为元。"
        conversation.messages.append(_stored_user_message(f"other_{index}", unrelated))
    conversation.messages.append(_stored_user_message("other_scope", "海梧项目的金额单位为元。"))
    conversation.messages.append(_stored_user_message("group", "海梧集团的报告期间为2026年度，金额单位为元。"))
    conversation.messages.append(_stored_user_message("reference", "示例：海梧公司报告期间为2030年。"))
    goal = ("按本项目已约定的报告期间和金额单位，核对海梧公司场馆租金及其同比变化、户外展演器材维护费。"
            "必须核查海梧公司的维护明细表原件。")
    backend = InMemoryConversationStore()
    await _add_test_conversation(backend, conversation)
    context = MessageFlowContext(authorization_space_ref=conversation.authorization_space_ref,
        conversation_id=conversation.conversation_id, request=ConversationMessageCreate(message_text=goal),
        trace_id="trace", trusted_context=_trusted_context(), conversation=conversation, user_message_id="current",
        accepted_at=now_utc(), idempotency_key_ref=None, idempotency_request_hash=None, execution_ref="execution")
    tasks = AsyncMock(spec=TaskService)
    tasks.history_candidates.return_value = ()
    metadata = await ConversationTaskContextBuilder(tasks, queries=_async_test_store(backend)).build(context)
    _, _, _, _, base = await setup_run(ScriptModel())
    run = base.model_copy(update={"goal": goal, "metadata": metadata})
    recovered = TaskRun.model_validate_json(run.model_dump_json())
    history = recovered.metadata["history"]
    assert isinstance(history, list)
    entries = [item for item in history if isinstance(item, dict) and "agreement_sequence" in item]
    assert [(item["source_message_id"], item["agreement_sequence"], item["text"]) for item in entries] == [
        ("first", 0, conversation.messages[0].content_text), ("correct", 1, correction)]
    original = "海梧公司场馆租金30000万元。"
    units = display_units_for((goal,), history)
    assert checked_quote_display(original, (goal,), display_units=units) == "海梧公司场馆租金3亿元。"
    assert display_units_for(("按海梧集团的金额单位约定核查。",), history) == {}
    assert display_units_for((goal, "撤销本项目的金额单位约定。"), history) == {}
