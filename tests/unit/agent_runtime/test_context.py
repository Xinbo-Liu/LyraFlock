"""大工具批次投影、原文回读、数值不变和私有续接隔离。"""

import json
from dataclasses import asdict, replace

import pytest
from pydantic import TypeAdapter

from agent_contracts.runtime.model import ModelInputCapacity
from agent_contracts.runtime.native_model import HostToolObservation, MessageRole, ModelMessage, ToolCall
from agent_runtime.context import ModelRequestContext, project_model_request, read_context_page
from agent_runtime.state import RuntimeJob
from agent_runtime.tool_specs import _CONTEXT

_READBACK = (_CONTEXT.model_definition(),)


def test_tool_turn_body_is_not_presented_as_a_delivered_answer_in_later_requests() -> None:
    """当前工具轮的未交付文字留在原日志；后续请求只续接工具身份和供应商私有状态。"""
    goal = ModelMessage(role=MessageRole.USER, content_text="说明这份资料。")
    job = RuntimeJob("root", goal.content_text, (goal,))
    call = ToolCall(call_ref="read", tool_ref="reader")
    candidate = ModelMessage(role=MessageRole.ASSISTANT, content_text="尚未交付的完整概述。",
                             tool_calls=(call,), continuation_state='{"thinking":"private-state"}')
    receipt = ModelMessage(role=MessageRole.TOOL, tool_call_ref=call.call_ref, tool_ref=call.tool_ref,
                           content_text="原文事实。")
    job = replace(job, messages=(goal, candidate, receipt))
    request = project_model_request(job, _READBACK, 32000).request
    assert request.messages == (goal, replace(candidate, content_text=""), receipt)
    assert request.messages[1].continuation_state == candidate.continuation_state
    assert job.messages[1] == candidate
    reread = json.loads(read_context_page(job, 1, 0, 2000))
    assert reread["delivered"] is False
    assert json.loads(reread["text"])["content_text"] == candidate.content_text
    assert "private-state" not in reread["text"]


@pytest.mark.parametrize("with_system_prefix", [False, True])
def test_fresh_request_context_preserves_static_prefix_and_tool_exchange(with_system_prefix: bool) -> None:
    """时钟变化只改变动态段；系统约束、用户消息和完整工具交换不被重排或持久化改写。"""
    system = ModelMessage(role=MessageRole.SYSTEM, content_text="固定系统约束" * 100)
    user = ModelMessage(role=MessageRole.USER, content_text="读取资料")
    call = ToolCall(call_ref="read", tool_ref="reader")
    exchange = (ModelMessage(role=MessageRole.ASSISTANT, tool_calls=(call,)),
                ModelMessage(role=MessageRole.TOOL, tool_call_ref="read", tool_ref="reader", content_text="原资料"))
    messages = ((system,) if with_system_prefix else ()) + (user, *exchange)
    job = RuntimeJob("root", user.content_text, messages)
    contexts = tuple(ModelMessage(role=MessageRole.SYSTEM, content_text=f"可信时间：{instant}")
                     for instant in ("2026-11-16T23:59:59+08:00", "2026-11-17T00:00:01+08:00"))
    first, second = (project_model_request(job, _READBACK, 32000, context=ModelRequestContext((context,))).request
                     for context in contexts)
    assert first.tools == second.tools == ()
    dynamic_index = 1 if with_system_prefix else 0
    assert first.messages[:dynamic_index] == second.messages[:dynamic_index]
    if with_system_prefix:
        assert first.messages[0] == system
    assert first.messages[dynamic_index] == contexts[0]
    assert second.messages[dynamic_index] == contexts[1]
    assert first.messages[dynamic_index + 1:] == second.messages[dynamic_index + 1:] == (user, *exchange)
    assert job.messages == messages


def test_superseded_fold_does_not_displace_visible_evidence() -> None:
    goal = ModelMessage(role=MessageRole.USER, content_text="核对读到的原文。")
    job = RuntimeJob("root", goal.content_text, (goal,))
    draft = ModelMessage(role=MessageRole.ASSISTANT, content_text="已撤回的草稿" * 1000)
    call = ToolCall(call_ref="read", tool_ref="reader")
    result = ModelMessage(role=MessageRole.TOOL, tool_ref=call.tool_ref, tool_call_ref=call.call_ref,
                          content_text="e" * 1900)
    job = replace(job, messages=(goal, draft, ModelMessage(role=MessageRole.ASSISTANT, tool_calls=(call,)), result))
    context = ModelRequestContext(superseded_exchanges=frozenset({1}))
    visible = project_model_request(job, _READBACK, 3100, context=context)
    restored = project_model_request(replace(job, folded_message_indices=(1,)), _READBACK, 3100, context=context)
    assert visible.request == restored.request and result in restored.request.messages
    assert restored.folded_message_indices == (1,) and not restored.request.tools
    assert json.loads(read_context_page(job, 1, 0, 20))["text"] == draft.content_text[:20]


def test_token_capacity_compacts_to_the_reported_input_budget() -> None:
    """不同分词缺口按需缩小。原文保留，正文阶段复用缩小结果。"""
    goal = ModelMessage(role=MessageRole.USER, content_text="比较两个结果")
    job = RuntimeJob("root", goal.content_text, (goal,))
    for index in range(2):
        call = ToolCall(call_ref=f"read_{index}", tool_ref="reader")
        job = replace(job, messages=(*job.messages,
            ModelMessage(role=MessageRole.ASSISTANT, tool_calls=(call,)),
            ModelMessage(role=MessageRole.TOOL, tool_call_ref=call.call_ref, tool_ref=call.tool_ref,
                         content_text=f"原文{index}" * 1000)))
    original = job.messages
    before = project_model_request(job, _READBACK, 262144)
    assert before.folded_message_indices == ()
    adapter = TypeAdapter(RuntimeJob)
    modest = project_model_request(job, _READBACK, 262144, capacity=ModelInputCapacity(1200, 1000, 2000))
    assert modest.folded_message_indices == (2,) and not modest.omitted_message_indices
    after = project_model_request(job, _READBACK, 262144, capacity=ModelInputCapacity(16000, 1500, 2000))
    assert after.folded_message_indices == (4,) and after.omitted_message_indices == (1, 2)
    assert after.request.tools == _READBACK and goal in after.request.messages
    assert job.messages == original
    job = replace(job, folded_message_indices=after.folded_message_indices,
                  omitted_message_indices=after.omitted_message_indices)
    job = adapter.validate_json(adapter.dump_json(job))
    before = project_model_request(job, _READBACK, 262144)
    assert before == after
    assert json.loads(read_context_page(job, 2, 0, 1000))["text"] == original[2].content_text[:1000]
    final = project_model_request(replace(job, response_context_json="{}"), (), 262144)
    assert final.request.tools == ()
    assert final.folded_message_indices == before.folded_message_indices
    assert final.omitted_message_indices == before.omitted_message_indices
    receipts = [json.loads(message.content_text) for message in final.request.messages
                if message.content_text.startswith("{")]
    assert {index for receipt in receipts for index in
            (receipt["stored_messages"] if "stored_messages" in receipt else [receipt["stored_message"]])} == {1, 2, 4}
    assert all("read_with" not in receipt for receipt in receipts)


def test_followup_keeps_its_subject_and_sends_a_reread_page_once() -> None:
    previous = (ModelMessage(role=MessageRole.USER, content_text="安排北京周末两日游。"),
                ModelMessage(role=MessageRole.ASSISTANT, content_text="周六故宫与景山，周日颐和园。" * 100))
    goal = ModelMessage(role=MessageRole.USER, content_text="还不太够细致")
    job = RuntimeJob("root", goal.content_text, (*previous, goal))
    draft = ModelMessage(role=MessageRole.ASSISTANT, content_text="整稿需修正。" * 100,
                         continuation_state=json.dumps({"private": "x" * 16000}))
    job = replace(job, messages=(*job.messages, draft, *HostToolObservation(
        "answer_feedback", "需补充依据").exchange(job.messages)))
    candidate = project_model_request(job, _READBACK, 48000, capacity=ModelInputCapacity(33000, 32768, 65536))
    assert all(m in candidate.request.messages for m in (*previous, goal))
    assert candidate.folded_message_indices == (3,) and all(
        m.continuation_state is None for m in candidate.request.messages)
    tight = project_model_request(job, _READBACK, 48000, capacity=ModelInputCapacity(30000, 10000, 11000))
    restored = replace(job, folded_message_indices=tight.folded_message_indices,
                       omitted_message_indices=tight.omitted_message_indices)
    assert project_model_request(restored, _READBACK, 48000) == tight
    page = read_context_page(job, 3, 0, 150)
    job = replace(job, folded_message_indices=candidate.folded_message_indices)
    for tool in ("agent.read_context", "task.observe"):
        for _ in range(2):
            job = replace(job, messages=(*job.messages, *HostToolObservation(tool, page).exchange(job.messages)))
    context = ModelRequestContext(page_readers=frozenset({"task.observe"}))
    messages = project_model_request(job, _READBACK, 48000, context=context).request.messages
    for tool, latest in (("agent.read_context", len(job.messages) - 5), ("task.observe", len(job.messages) - 1)):
        pages = [m.content_text for m in messages if m.tool_ref == tool]
        assert pages[-1] == page and json.loads(pages[0]) == {"same_page_as_message": latest}
    assert job.messages[3] == draft and "private" not in page



def test_complete_parallel_tool_exchange_accepts_result_order_independent_of_call_order() -> None:
    """完整并行交换以调用身份配对，合法的不同返回顺序不能被折叠分组误判为残缺。"""
    goal = ModelMessage(role=MessageRole.USER, content_text="核对两份资料。")
    calls = (ToolCall(call_ref="first", tool_ref="reader"), ToolCall(call_ref="second", tool_ref="reader"))
    job = RuntimeJob("root", goal.content_text, (goal,))
    job = replace(job, messages=(goal, ModelMessage(role=MessageRole.ASSISTANT, tool_calls=calls),
        *(ModelMessage(role=MessageRole.TOOL, tool_call_ref=call.call_ref, tool_ref=call.tool_ref,
                       content_text=call.call_ref) for call in reversed(calls))))
    request = project_model_request(job, (), 32000).request
    assert request.messages == job.messages


@pytest.mark.parametrize("corruption", ["wrong_tool", "reused_call"])
def test_compaction_cannot_hide_invalid_tool_exchanges(corruption: str) -> None:
    """旧大交换即使会被整批省略，也不能掩盖错误工具关联或跨批次重复调用身份。"""
    goal = ModelMessage(role=MessageRole.USER, content_text="核对资料。")
    old = ToolCall(call_ref="old", tool_ref="reader", arguments_json=json.dumps({"text": "原参数" * 10000}))
    recent = ToolCall(call_ref="old" if corruption == "reused_call" else "recent", tool_ref="reader")
    job = RuntimeJob("root", goal.content_text, (goal,))
    job = replace(job, messages=(goal, ModelMessage(role=MessageRole.ASSISTANT, tool_calls=(old,)),
        ModelMessage(role=MessageRole.TOOL, tool_call_ref=old.call_ref,
                     tool_ref="different" if corruption == "wrong_tool" else old.tool_ref, content_text="旧结果"),
        ModelMessage(role=MessageRole.ASSISTANT, tool_calls=(recent,)),
        ModelMessage(role=MessageRole.TOOL, tool_call_ref=recent.call_ref, tool_ref=recent.tool_ref,
                     content_text="新结果")))
    reason = "工具返回与原调用身份或名称不匹配" if corruption == "wrong_tool" else "模型请求重复采用同一工具调用"
    with pytest.raises(ValueError, match=reason):
        project_model_request(job, _READBACK, 32000)


def test_compaction_survives_snapshot_and_keeps_prefix_when_messages_are_appended() -> None:
    """一次折叠留出后续空间；恢复后追加小交换不重新改写已提交的模型前缀。"""
    goal = ModelMessage(role=MessageRole.USER, content_text="核对各份资料。")
    job = RuntimeJob("root", goal.content_text, (goal,))
    for index in range(3):
        call = ToolCall(call_ref=f"read_{index}", tool_ref="reader")
        job = replace(job, messages=(*job.messages,
            ModelMessage(role=MessageRole.ASSISTANT, tool_calls=(call,)),
            ModelMessage(role=MessageRole.TOOL, tool_call_ref=call.call_ref, tool_ref=call.tool_ref,
                         content_text=f"资料{index}:" + "文" * 6000)))
    projection = project_model_request(job, _READBACK, 40000)
    assert projection.folded_message_indices
    assert projection.request.messages[-1] == job.messages[-1]
    job = replace(job, folded_message_indices=projection.folded_message_indices,
                  omitted_message_indices=projection.omitted_message_indices)
    adapter = TypeAdapter(RuntimeJob)
    job = adapter.validate_json(adapter.dump_json(job))
    previous = projection.request.messages
    for index in range(3, 7):
        call = ToolCall(call_ref=f"read_{index}", tool_ref="reader")
        job = replace(job, messages=(*job.messages,
            ModelMessage(role=MessageRole.ASSISTANT, tool_calls=(call,)),
            ModelMessage(role=MessageRole.TOOL, tool_call_ref=call.call_ref, tool_ref=call.tool_ref,
                         content_text="新增资料" * 50)))
        appended = project_model_request(job, _READBACK, 40000)
        assert appended.request.messages[:len(previous)] == previous
        assert appended.folded_message_indices == projection.folded_message_indices
        assert appended.omitted_message_indices == projection.omitted_message_indices
        previous = appended.request.messages


def test_large_tool_results_keep_paired_calls_and_exact_original_data() -> None:
    """真实 UTF-8/转义大小受到约束，原始文字、数值及引用仍完整保存在原消息。"""
    first = ModelMessage(role=MessageRole.USER, content_text="对照两份资料并计算差额。")
    job = RuntimeJob("root", first.content_text, (first,))
    calls = tuple(ToolCall(call_ref=f"call_{index}", tool_ref="knowledge.read") for index in range(2))
    source = "章节原文\"\\\n" * 12000 + "预算6200万元，原预算5000万元，差额1200万元、增幅24%。引用A.p2、B.p3。"
    original = (first, ModelMessage(role=MessageRole.ASSISTANT, tool_calls=calls),
        *(ModelMessage(role=MessageRole.TOOL, content_text=source, tool_ref=call.tool_ref,
                       tool_call_ref=call.call_ref) for call in calls))
    job = replace(job, messages=original)
    request = project_model_request(job, _READBACK, 32000).request
    assert request.tools == _READBACK
    assert len(json.dumps(asdict(request), ensure_ascii=False, separators=(",", ":")).encode()) < 32000
    assert job.messages == original and job.initial_message_count == 1
    assistant = next(message for message in request.messages if message.tool_calls)
    assert assistant.tool_calls == calls
    replies = [message for message in request.messages if message.role is MessageRole.TOOL]
    assert {message.tool_call_ref for message in replies} == {call.call_ref for call in calls}
    index = json.loads(replies[0].content_text)["stored_message"]
    start, pieces = 0, []
    while True:
        page = json.loads(read_context_page(job, index, start, 2000))
        pieces.append(page["text"])
        if page["next_start"] is None:
            break
        start = page["next_start"]
    assert "".join(pieces) == source


def test_oversize_old_batch_is_removed_as_a_whole_and_private_state_is_never_readable() -> None:
    """旧批次整体移出投影，回读按原消息分页，返回的调用信息不含模型私有续接。"""
    goal = ModelMessage(role=MessageRole.USER, content_text="完成当前目标。")
    job = RuntimeJob("root", goal.content_text, (goal,))
    old_call = ToolCall(call_ref="old", tool_ref="reader", arguments_json=json.dumps({"text": "原参数" * 30000}))
    recent_call = ToolCall(call_ref="recent", tool_ref="reader")
    job = replace(job, messages=(goal,
        ModelMessage(role=MessageRole.ASSISTANT, tool_calls=(old_call,),
                     continuation_state='{"private":"adapter-only"}'),
        ModelMessage(role=MessageRole.TOOL, tool_call_ref="old", tool_ref="reader", content_text="旧完整结果"),
        ModelMessage(role=MessageRole.ASSISTANT, tool_calls=(recent_call,)),
        ModelMessage(role=MessageRole.TOOL, tool_call_ref="recent", tool_ref="reader", content_text="当前结果")))
    request = project_model_request(job, _READBACK, 32000).request
    assert len(json.dumps(asdict(request), ensure_ascii=False, separators=(",", ":")).encode()) < 32000
    assert not any(call.call_ref == "old" for message in request.messages for call in message.tool_calls)
    assert not any(message.tool_call_ref == "old" for message in request.messages)
    assert any(message.tool_call_ref == "recent" for message in request.messages)
    old = json.loads(read_context_page(job, 1, 0, 1000))
    assert "private" not in old["text"] and "adapter-only" not in old["text"]
    assert "tool_calls" in old["text"] and job.messages[1].continuation_state is not None


def test_required_initial_messages_survive_history_and_tool_result_folding() -> None:
    """显式保留多次问答，不依赖文案；旧历史和工具证据仍能按原索引折叠。"""
    history = ModelMessage(role=MessageRole.USER, content_text="更早业务背景" * 4000)
    required = (
        ModelMessage(role=MessageRole.USER, content_text="核对项目成本与实施条件。" * 100),
        ModelMessage(role=MessageRole.ASSISTANT, content_text="范围是什么？" * 100),
        ModelMessage(role=MessageRole.USER, content_text="甲业务单元。" * 100),
        ModelMessage(role=MessageRole.ASSISTANT, content_text="采用哪个期间？" * 100),
        ModelMessage(role=MessageRole.USER, content_text="采用本年度。" * 100),
    )
    job = RuntimeJob("root", required[0].content_text, (history, *required),
                     required_message_indices=(1, 2, 3, 4, 5))
    calls = tuple(ToolCall(call_ref=f"host_observation_{index}", tool_ref="knowledge.read") for index in range(2))
    originals = (*job.messages, ModelMessage(role=MessageRole.ASSISTANT, tool_calls=calls),
        *(ModelMessage(role=MessageRole.TOOL, content_text="完整证据\"\\\n" * 10000,
                       tool_call_ref=call.call_ref, tool_ref=call.tool_ref) for call in calls))
    job = replace(job, messages=originals)

    observation = HostToolObservation("time_calibration", "23:59:59")
    request = project_model_request(job, _READBACK, 32000,
                                    context=ModelRequestContext(host_observation=observation)).request
    provider = tuple(request.provider_messages())
    assert provider[:-2] == request.messages
    # 读钟可与最后一条用户消息放在一起。历史、成批调用及相应回执必须维持成组。
    with_clock = tuple(replace(request, host_observation=replace(observation, after_user=True)).provider_messages())
    anchor = max(i for i, m in enumerate(request.messages) if m.role is MessageRole.USER) + 1
    assert with_clock == (*request.messages[:anchor], *provider[-2:], *request.messages[anchor:])
    assert with_clock[-1] == request.messages[-1] and with_clock[-1].role is MessageRole.TOOL
    observed = provider[-2].tool_calls[0]
    assert observed.call_ref not in {call.call_ref for call in calls}
    assert provider[-1] == ModelMessage(role=MessageRole.TOOL, tool_ref=observation.tool_ref,
                                       tool_call_ref=observed.call_ref, content_text=observation.content_text)
    assert all(message in request.messages for message in required)
    assert history not in request.messages and job.messages == originals
    history_receipt = next(message for message in request.messages if message.role is MessageRole.USER)
    assert json.loads(history_receipt.content_text)["stored_message"] == 0
    assert json.loads(read_context_page(job, 0, 0, 1000))["text"] == history.content_text[:1000]
    assistant = next(message for message in request.messages if message.tool_calls)
    assert assistant.tool_calls == calls
    replies = [message for message in request.messages if message.role is MessageRole.TOOL]
    assert {message.tool_call_ref for message in replies} == {call.call_ref for call in calls}
    assert len(json.dumps(asdict(request), ensure_ascii=False, separators=(",", ":")).encode()) < 32000


def test_capacity_recovery_keeps_the_current_correction_and_can_fold_an_older_one() -> None:
    goal = ModelMessage(role=MessageRole.USER, content_text="解释我粘贴的核验回执。")
    job = RuntimeJob("root", goal.content_text, (goal,))
    old = HostToolObservation("answer_feedback", "较早的字段问题。" * 600)
    current = HostToolObservation("answer_feedback", "本次需修正的字段。" * 600)
    history = (goal, *old.exchange((goal,)))
    job = replace(job, messages=(*history, *current.exchange(history)))
    projection = project_model_request(job, _READBACK, 24000, capacity=ModelInputCapacity(16000, 10000, 20000))
    assert projection.folded_message_indices == (2,)
    assert projection.request.messages[-1].content_text == current.content_text
    assert goal in projection.request.messages


@pytest.mark.parametrize("indices", [
    pytest.param((-1,), id="negative"),
    pytest.param((2,), id="outside_initial_messages"),
    pytest.param((0, 0), id="duplicate"),
    pytest.param((1, 0), id="out_of_order"),
    pytest.param((True,), id="boolean"),
    pytest.param((1.0,), id="float"),
])
def test_required_indices_reject_invalid_initial_message_references(indices: tuple[int, ...]) -> None:
    """保护索引须为唯一有序的真实整数，且不能指向执行过程中追加的消息。"""
    messages = (ModelMessage(role=MessageRole.USER, content_text="原目标。"),
                ModelMessage(role=MessageRole.USER, content_text="本轮补答。"),
                ModelMessage(role=MessageRole.ASSISTANT, content_text="后续模型轮次。"))
    with pytest.raises(ValueError, match="runtime_required_messages_invalid"):
        RuntimeJob("root", "原目标。", messages, initial_message_count=2, required_message_indices=indices)


def test_dynamic_optional_parameters_preserve_the_registered_schema() -> None:
    """首次调用可隐藏尚无候选的可选字段；取得目录后恢复完整合同，不能隐藏必填字段。"""
    message = ModelMessage(role=MessageRole.USER, content_text="查询设备")
    job = RuntimeJob("root", message.content_text, (message,))
    schema = {"type": "object", "properties": {"ref": {"type": "string"}, "query": {"type": "string"}},
              "required": ["query"], "additionalProperties": False}
    definition = replace(_READBACK[0], tool_ref="catalog.search", parameters_json=json.dumps(schema))

    def visible(context: ModelRequestContext) -> dict[str, object]:
        request = project_model_request(job, (definition,), 32000, context=context).request
        return dict(json.loads(request.tools[0].parameters_json))

    initial = ModelRequestContext(deferred_parameters=frozenset({("catalog.search", "ref")}))
    assert visible(initial) == {**schema, "properties": {"query": {"type": "string"}}}
    assert visible(ModelRequestContext()) == schema
    with pytest.raises(ValueError, match="必填字段"):
        visible(ModelRequestContext(deferred_parameters=frozenset({("catalog.search", "query")})))


def test_deferred_fields_in_a_referenced_input_model() -> None:
    """深层参数只影响当轮请求中的目标定义，原合同保留，必填字段不能隐藏。"""
    message = ModelMessage(role=MessageRole.USER, content_text="计算")
    job = RuntimeJob("root", message.content_text, (message,))
    spec = {"type": "object", "properties": {"id": {"type": "string"}, "value": {"type": "string"}},
            "required": ["value"], "additionalProperties": False}
    schema = {"$defs": {"Item": spec}, "type": "object", "properties": {
        "items": {"type": "array", "items": {"$ref": "#/$defs/Item"}}}}
    tool = replace(_READBACK[0], tool_ref="local.compute", parameters_json=json.dumps(schema))
    context = ModelRequestContext(deferred_parameters=frozenset({("local.compute", "Item/id")}))
    request = project_model_request(job, (tool,), 32000, context=context).request
    assert set(json.loads(request.tools[0].parameters_json)["$defs"]["Item"]["properties"]) == {"value"}
    assert json.loads(tool.parameters_json) == schema
    invalid = ModelRequestContext(deferred_parameters=frozenset({("local.compute", "Item/value")}))
    with pytest.raises(ValueError, match="必填字段"):
        project_model_request(job, (tool,), 32000, context=invalid)


def test_structured_instruction_is_not_sent_when_paging_needs_actual_tools() -> None:
    """容量不足切回补读时，保留问题和当前范围，不把定稿协议当成执行指令。"""
    goal = ModelMessage(role=MessageRole.USER, content_text="比较这两份记录。")
    context_only = ModelMessage(role=MessageRole.SYSTEM, content_text="仅能使用已授权的记录。")
    delivery = ModelMessage(role=MessageRole.SYSTEM, content_text="本次只返回结构化结果。")
    call = ToolCall(call_ref="first", tool_ref="reader")
    job = RuntimeJob("root", goal.content_text, (goal,))
    job = replace(job, messages=(goal, ModelMessage(role=MessageRole.ASSISTANT, tool_calls=(call,)),
        ModelMessage(role=MessageRole.TOOL, tool_call_ref=call.call_ref, tool_ref=call.tool_ref,
                     content_text="记录" * 4000)))
    context = ModelRequestContext(messages=(context_only, delivery), tool_fallback=(context_only,),
                                  response_schema_json='{"type":"object"}')
    full = project_model_request(job, _READBACK, 262144, context=context).request
    assert not full.tools and delivery in full.messages
    paged = project_model_request(job, _READBACK, 262144, context=context,
                                  capacity=ModelInputCapacity(16000, 1500, 2000)).request
    assert paged.tools == _READBACK and context_only in paged.messages and goal in paged.messages
    assert delivery not in paged.messages
