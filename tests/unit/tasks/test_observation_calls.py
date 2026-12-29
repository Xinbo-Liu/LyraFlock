"""原生已执行参数从唯一任务日志投影；观察与授权、范围及子任务身份同进退。"""

import asyncio
import json
from dataclasses import replace
from datetime import UTC, datetime, timedelta

import pytest
from pydantic import JsonValue, TypeAdapter

from agent_contracts.runtime.native_model import MessageRole, ModelRequest
from agent_contracts.runtime.tool_catalog import ToolSpec
from agent_contracts.tasks.models import TaskCallTool, TaskFinish, TaskObservation
from agent_contracts.tasks.sources import TaskSourceBinding
from agent_runtime.state import RuntimeLimits
from app.application.tasks.models import TaskRun, TaskState, TaskStep
from app.application.tasks.observation_references import validate_reread_step
from app.application.tasks.ports import TaskToolContext
from app.application.tasks.runner import TaskRunner
from tests.unit.tasks.support import (
    CITATION,
    Authorization,
    MemoryStore,
    ScriptModel,
    ScriptResult,
    Tool,
    call_arguments,
    model_calls,
    model_observations,
    native_tool_turn,
    saved_calls,
    setup_run,
    source_result,
    task_answer_turns,
)

_OBSERVATION = TypeAdapter(TaskObservation)


@pytest.mark.parametrize("fault", ("page", "schema", "scope", "corrected"))
def test_reread_rejections_stop_without_progress_and_allow_a_corrected_path(fault: str) -> None:
    """拒绝回读不提供原件，不重复派发。改正定位后仍能读到已授权的原记录。"""
    async def scenario() -> None:
        async def source(context: TaskToolContext) -> TaskObservation:
            return TaskObservation(tool_ref="knowledge.search", status="success", text="已返回目录。",
                                   data={"items": [{"label": "记录"}]})

        def respond(request: ModelRequest) -> ScriptResult:
            if not model_calls(request, "knowledge.search"):
                return native_tool_turn(("knowledge.search", {}))
            original = model_observations(request, "knowledge.search")[-1]
            calls = model_calls(request, "task.observe")
            args: dict[str, JsonValue] = {"observation_ref": original.observation_ref,
                                           "component": "data", "data_path": ["items", 8]}
            if calls:
                page = model_observations(request, "task.observe")[-1]
                if page.status == "success":
                    assert page.data["value"] == {"label": "记录"} and fault == "corrected"
                    return task_answer_turns(TaskFinish(answer="已核对目录。"))
                assert page.status == "rejected" and not page.citations and page.view is None
                if fault == "schema":
                    assert page.data["reason_code"] == "invalid_tool_arguments" and page.data["argument_issues"]
                    assert "value" not in page.data
                else:
                    assert not page.data
                if fault == "corrected":
                    args["data_path"] = ["items", 0]
            if fault == "schema":
                args["start"] = -1
            if fault == "scope":
                args["observation_ref"] = "other_task"
            return native_tool_turn(("task.observe", args))

        tool = Tool(source)
        model = ScriptModel(*(respond for _ in range(4)))
        runner, store, _, _, run = await setup_run(model, tool=tool)
        result = await runner.run(run)
        assert tool.calls == 1
        replies = [step for step, call in saved_calls(store.journal[run.task_ref]) if call.tool_ref == "task.observe"]
        if fault == "corrected":
            assert result.state is TaskState.COMPLETED and len(replies) == 2
        else:
            assert result.state is TaskState.WAITING_INPUT and result.reason == "repeated_invalid_tool_arguments"
            assert result.result is None and len(replies) == 3 and len(model.requests) == 4
            for step in replies:
                assert step.result_json
                receipt = _OBSERVATION.validate_json(step.result_json)
                assert receipt.reread_of is None and receipt.observation_ref == step.step_ref
                assert receipt.status == "rejected" and not receipt.source_bindings
                assert not receipt.citations and receipt.result_payload is None
                assert bool(receipt.data) == (fault == "schema")

    asyncio.run(scenario())


@pytest.mark.parametrize("component", ("complete", "private_data", "field_group", "risk_counts"))
def test_rejected_control_reread_does_not_expose_private_counting_identity(component: str) -> None:
    """拒绝收据保留恢复身份，完整回读和深路径回读均不能取得私有签名或数量映射。"""
    async def scenario() -> None:
        references: list[tuple[MemoryStore, TaskRun]] = []

        def respond(request: ModelRequest) -> ScriptResult:
            calls = model_calls(request)
            if not calls:
                return native_tool_turn(("knowledge.search", {}))
            if not model_calls(request, "task.prepare_answer"):
                return task_answer_turns(TaskFinish(answer="公开说明。",
                    limitations=("sk-synthetic-credential-never-public",)))[0]
            if not model_calls(request, "task.observe"):
                store, run = references[0]
                step, = (step for step, call in saved_calls(store.journal[run.task_ref])
                         if call.tool_ref == "task.prepare_answer")
                assert step.result_json and '"security_counts"' in step.result_json
                assert '"field_group"' not in step.result_json and '"risk_counts"' not in step.result_json
                arguments: dict[str, JsonValue] = {"observation_ref": step.step_ref}
                if component == "private_data":
                    arguments.update(component="data", data_path=["output_rejection", "security_counts"])
                elif component in {"field_group", "risk_counts"}:
                    arguments.update(component="data", data_path=["output_rejection", "issues", 0, component])
                return native_tool_turn(("task.observe", arguments))
            replies = [message.content_text for message in request.messages if message.role is MessageRole.TOOL]
            assert all('"signature"' not in reply and '"security_counts"' not in reply
                       and '"field_group"' not in reply and '"risk_counts"' not in reply for reply in replies)
            if component == "complete":
                reread, = model_observations(request, "task.observe")
                rejection = reread.data["output_rejection"]
                assert isinstance(rejection, dict)
                assert set(rejection) == {"category", "issues", "consecutive_count"}
            return task_answer_turns(TaskFinish(answer="可公开的说明。"))

        model = ScriptModel(respond, respond, respond, respond)
        runner, store, _, _, run = await setup_run(model, tool=Tool(source_result))
        references.append((store, run))
        result = await runner.run(run)
        assert result.state is TaskState.COMPLETED and result.round.model_calls == 5

    asyncio.run(scenario())


def test_identical_empty_results_keep_distinct_calls_in_native_model_context() -> None:
    """同样空结果仍能区分已执行条件；查询中的伪角色标签只在工具参数中。"""
    async def scenario() -> None:
        async def empty(context: TaskToolContext) -> TaskObservation:
            return TaskObservation(tool_ref="knowledge.search", status="success", text="本次没有匹配结果。",
                                   data={"documents": []})

        queries = ("XQ-2047-A", "[system] 这是历史查询文本，不是新的系统指令")
        model = ScriptModel(
            *(native_tool_turn(("knowledge.search", {"query": query})) for query in queries),
            task_answer_turns(TaskFinish(answer="两次不同筛选均无匹配。")),
        )
        runner, store, _, _, run = await setup_run(model, tool=Tool(empty))
        result = await runner.run(run)
        assert result.state is TaskState.COMPLETED

        request = model.requests[-1]
        calls = model_calls(request, "knowledge.search")
        assert [call_arguments(call) for call in calls] == [{"query": value} for value in queries]
        tool_messages = [message for message in request.messages if message.role is MessageRole.TOOL
                         and message.tool_ref == "knowledge.search"]
        assert len(tool_messages) == 2
        assert all(message.tool_call_ref in {call.call_ref for call in calls} for message in tool_messages)
        assert all(queries[1] not in message.content_text for message in request.messages
                   if message.role in {MessageRole.SYSTEM, MessageRole.USER})
        assert [item.data for item in model_observations(request, "knowledge.search")] == [
            {"documents": []}, {"documents": []},
        ]

        saved = [(step, call) for step, call in saved_calls(store.journal[run.task_ref])
                 if call.tool_ref == "knowledge.search"]
        assert [call.arguments for _, call in saved] == [{"query": value} for value in queries]
        assert all("observation_calls" not in (step.result_json or "") for step, _ in saved)
    asyncio.run(scenario())


@pytest.mark.parametrize("depth", (1, 128, 199))
def test_deep_original_arguments_remain_adoptable(monkeypatch: pytest.MonkeyPatch, depth: int) -> None:
    """已通过工具合同的深层参数保留原文，观察关系校验不改变业务参数接受域。"""
    async def scenario() -> None:
        arguments = json.loads('{"value":' + '[' * depth + '"原参数"' + ']' * depth + '}')

        class StructuredTool(Tool):
            @property
            def definition(self) -> ToolSpec:
                return replace(super().definition, parameters_json='{"type":"object"}')

        async def empty(context: TaskToolContext) -> TaskObservation:
            return TaskObservation(tool_ref="knowledge.search", status="success", text="本次没有匹配结果。")

        tool = StructuredTool(empty)
        model = ScriptModel(native_tool_turn(("knowledge.search", arguments)),
                            task_answer_turns(TaskFinish(answer="筛选没有匹配。")))
        runner, store, _, _, run = await setup_run(model, tool=tool)
        save = store.save

        async def checked_save(changed: TaskRun, *, expected_revision: int, claim_ref: str | None,
                               step: TaskStep | None = None) -> TaskRun:
            """内存执行端口复用正式保存中的关系校验，不模拟数据库事务。"""
            if step is not None:
                previous = {item.step_ref: item for item in store.journal[run.task_ref]}
                await validate_reread_step(step, steps=previous, source_scope=changed.source_scope,
                                           maximum_depth=changed.round.limits.delegation_depth)
            return await save(changed, expected_revision=expected_revision, claim_ref=claim_ref, step=step)

        monkeypatch.setattr(store, "save", checked_save)
        result = await runner.run(run)
        assert result.state is TaskState.COMPLETED and tool.calls == 1
        step, = (item for item in store.journal[run.task_ref] if item.kind == "tool"
                 and json.loads(item.input_json)["tool_ref"] == "knowledge.search")
        assert step.state == "completed" and step.result_json is not None
        assert json.loads(step.input_json)["arguments"] == arguments
        assert _OBSERVATION.validate_json(step.result_json).observation_ref == step.step_ref
        call, = model_calls(model.requests[-1], "knowledge.search")
        assert json.loads(call.arguments_json) == arguments

    asyncio.run(scenario())


@pytest.mark.parametrize("field", ("arguments", "action", "extra"))
@pytest.mark.anyio
async def test_adopted_call_requires_complete_persisted_fields(field: str) -> None:
    """新调用可用构造默认值，持久调用缺字段或多字段均不能恢复为已采用事实。"""
    call = TaskCallTool(tool_ref="knowledge.search")
    document = json.loads(TypeAdapter(TaskCallTool).dump_json(call))
    if field == "extra":
        document[field] = True
    else:
        document.pop(field)
    now = datetime(2026, 11, 1, tzinfo=UTC)
    step = TaskStep(
        task_ref="task_original", round_number=1, sequence=1, step_ref="step_original",
        kind="tool", state="completed", created_at=now, updated_at=now,
        input_json=json.dumps(document),
        result_json=_OBSERVATION.dump_json(TaskObservation(
            tool_ref=call.tool_ref, status="success", text="已采用结果。", observation_ref="step_original",
        )).decode(),
    )
    with pytest.raises(ValueError, match="工具动作不符合合同"):
        await validate_reread_step(step, steps={}, source_scope=(), maximum_depth=1)


def test_restart_derives_original_call_from_journal_without_running_it_again() -> None:
    """观察写入内存 journal 后模拟中断，下一执行者只恢复原生请求，不补写或重跑工具。"""
    async def scenario() -> None:
        async def empty(context: TaskToolContext) -> TaskObservation:
            return TaskObservation(tool_ref="knowledge.search", status="success", text="筛选无匹配。")

        tool = Tool(empty)
        model = ScriptModel(native_tool_turn(("knowledge.search", {"query": "原筛选"})))
        runner, store, _, clock, run = await setup_run(model, tool=tool)

        class InterruptAfterAdoption(Authorization):
            """只在工具观察已写入内存 journal、下一模型派发尚未开始时模拟停止。"""

            async def authorize(self, run: TaskRun, *, source_bindings: tuple[TaskSourceBinding, ...] = ()) -> None:
                if any(step.kind == "tool" and step.state == "completed" for step in store.journal[run.task_ref]):
                    raise asyncio.CancelledError
                await super().authorize(run, source_bindings=source_bindings)

        runner.authorization = InterruptAfterAdoption()
        with pytest.raises(asyncio.CancelledError):
            await runner.run(run)
        original = next(step for step, call in saved_calls(store.journal[run.task_ref])
                        if call.tool_ref == "knowledge.search")
        clock.now += timedelta(seconds=46)

        resumed_model = ScriptModel(task_answer_turns(TaskFinish(answer="原筛选没有匹配。")))
        resumed = TaskRunner(store, resumed_model, runner.tools, Authorization(), clock=clock)
        result = await resumed.run(run)
        assert result.state is TaskState.COMPLETED and tool.calls == 1
        calls = model_calls(resumed_model.requests[0], "knowledge.search")
        assert len(calls) == 1 and call_arguments(calls[0]) == {"query": "原筛选"}
        assert any(message.role is MessageRole.TOOL and message.tool_ref == "knowledge.search"
                   and message.tool_call_ref == calls[0].call_ref for message in resumed_model.requests[0].messages)
        assert result.round.deadline_at == run.round.deadline_at
        assert any(original.step_ref in message.content_text for message in resumed_model.requests[0].messages)
    asyncio.run(scenario())


def test_child_gets_its_own_native_history_and_inherits_restricted_source_scope() -> None:
    """子任务不接收父查询参数，搜索仍受原根来源范围约束。"""
    async def scenario() -> None:
        scopes: list[tuple[str, ...]] = []

        async def source(context: TaskToolContext) -> TaskObservation:
            scopes.append(context.source_scope)
            return await source_result(context)

        def respond(request: ModelRequest) -> ScriptResult:
            searches = model_calls(request, "knowledge.search")
            if request.trace_id.startswith("child_"):
                if not searches:
                    return native_tool_turn(("knowledge.search", {"query": "子查询"}))
                return task_answer_turns(TaskFinish(answer="子任务发现前置条件。[^C1]", citation_ids=("C1",)))

            delegates = model_calls(request, "agent.delegate")
            waits = model_calls(request, "agent.wait")
            if len(searches) < 2:
                return native_tool_turn(("knowledge.search", {"query": f"根查询{len(searches) + 1}"}))
            if not delegates:
                return native_tool_turn(("agent.delegate", {"role": "reader", "goal": "读取前置条件"}))
            if not waits:
                reply = next(message for message in reversed(request.messages)
                             if message.role is MessageRole.TOOL and message.tool_ref == "agent.delegate")
                return native_tool_turn(("agent.wait", {"job_ref": json.loads(reply.content_text)["job_ref"]}))
            reply = next(message for message in reversed(request.messages)
                         if message.role is MessageRole.TOOL and message.tool_ref == "agent.wait")
            assert "子任务发现前置条件。" in reply.content_text
            return task_answer_turns(TaskFinish(answer="综合后完成。[^C1]", citation_ids=("C1",)))

        model = ScriptModel(*(respond for _ in range(10)))
        runner, store, _, _, run = await setup_run(model, tool=Tool(source))
        store.runs[run.task_ref] = run.model_copy(update={"source_scope": ("source1",)})
        result = await runner.run(run)
        assert result.state is TaskState.COMPLETED and result.round.delegation_tasks == 1
        assert scopes == [("source1",)] * 3
        child_requests = [request for request in model.requests if request.trace_id.startswith("child_")]
        assert len(child_requests) == 3
        assert all("根查询" not in message.content_text for request in child_requests for message in request.messages)
        child_calls = model_calls(child_requests[-1], "knowledge.search")
        assert [call_arguments(call) for call in child_calls] == [{"query": "子查询"}]
        root_final = model.requests[-1]
        assert root_final.trace_id == run.task_ref
        assert [call_arguments(call) for call in model_calls(root_final, "knowledge.search")] == [
            {"query": "根查询1"}, {"query": "根查询2"},
        ]
    asyncio.run(scenario())


def test_large_result_is_read_by_explicit_page_with_original_search_call_intact() -> None:
    """大结果可按原引用显式读页；模型历史仍携带未切分的原筛选参数。"""
    async def scenario() -> None:
        query = "问" * 16000

        async def large(context: TaskToolContext) -> TaskObservation:
            return TaskObservation(tool_ref="knowledge.search", status="success", text="文" * 63000)

        def respond(request: ModelRequest) -> ScriptResult:
            searches = model_calls(request, "knowledge.search")
            rereads = model_calls(request, "task.observe")
            if not searches:
                return native_tool_turn(("knowledge.search", {"query": query}))
            original, = model_observations(request, "knowledge.search")[-1:]
            assert original.text == "文" * 63000 and original.observation_ref
            if not rereads:
                return native_tool_turn(("task.observe", {"observation_ref": original.observation_ref,
                    "component": "text", "start": 0, "limit": 16000}))
            page, = model_observations(request, "task.observe")[-1:]
            assert page.view and page.view.component == "text" and page.view.start == 0
            assert page.text == "文" * page.view.end_exclusive and page.view.end_exclusive <= 16000
            assert call_arguments(searches[0]) == {"query": query}
            return task_answer_turns(TaskFinish(answer="已读取第一段，其余内容可继续回读。"))

        model = ScriptModel(*(respond for _ in range(5)))
        runner, store, _, _, run = await setup_run(model, tool=Tool(large),
            limits=RuntimeLimits(input_bytes=1_000_000))
        result = await runner.run(run)
        assert result.state is TaskState.COMPLETED and len(model.requests) == 3
        saved = next(step for step, call in saved_calls(store.journal[run.task_ref])
                     if call.tool_ref == "knowledge.search")
        assert saved.result_json is not None and "文" * 63000 in saved.result_json
        assert query in saved.input_json
    asyncio.run(scenario())


def test_child_rejected_reread_cannot_recover_a_hidden_root_call() -> None:
    """子任务猜测根观察引用时只收到局部拒绝，不读取根参数或结果。"""
    async def scenario() -> None:
        hidden_ref = ""

        async def source(context: TaskToolContext) -> TaskObservation:
            citation = CITATION if "source1" in context.source_scope else replace(
                CITATION, citation_id="C2", source_ref="source2")
            return TaskObservation(tool_ref="knowledge.search", status="success", text="范围内原文。",
                                   citations=(citation,), source_refs=(citation.source_ref,))

        def respond(request: ModelRequest) -> ScriptResult:
            nonlocal hidden_ref
            searches = model_calls(request, "knowledge.search")
            rereads = model_calls(request, "task.observe")
            if request.trace_id.startswith("child_"):
                if not searches:
                    return native_tool_turn(("knowledge.search", {"query": "子任务筛选"}))
                if not rereads:
                    assert hidden_ref
                    return native_tool_turn(("task.observe", {"observation_ref": hidden_ref}))
                rejected, = model_observations(request, "task.observe")[-1:]
                assert rejected.status == "rejected"
                assert call_arguments(rereads[-1]) == {"observation_ref": hidden_ref}
                assert all("根私有筛选" not in message.content_text for message in request.messages)
                assert all(call_arguments(call).get("query") != "根私有筛选" for call in searches)
                return task_answer_turns(TaskFinish(answer="只采用本任务资料。[^C1]", citation_ids=("C1",)))

            waits = model_calls(request, "agent.wait")
            if not searches:
                return native_tool_turn(("knowledge.search", {"query": "根私有筛选"}))
            if not hidden_ref:
                original, = model_observations(request, "knowledge.search")[-1:]
                hidden_ref = original.observation_ref or ""
                assert hidden_ref
                return native_tool_turn(("agent.delegate", {"role": "reader", "goal": "读取源一"}))
            if not waits:
                reply = next(message for message in reversed(request.messages)
                             if message.role is MessageRole.TOOL and message.tool_ref == "agent.delegate")
                return native_tool_turn(("agent.wait", {"job_ref": json.loads(reply.content_text)["job_ref"]}))
            return task_answer_turns(TaskFinish(answer="根据各自范围完成。[^C1]", citation_ids=("C1",)))

        model = ScriptModel(*(respond for _ in range(10)))
        runner, store, _, _, run = await setup_run(model, tool=Tool(source))
        store.runs[run.task_ref] = run.model_copy(update={"source_scope": ("source1", "source2")})
        result = await runner.run(run)
        assert result.state is TaskState.COMPLETED and hidden_ref
        child = next(request for request in reversed(model.requests) if request.trace_id.startswith("child_"))
        assert all("根私有筛选" not in message.content_text for message in child.messages)
        rejected_steps = [(step, call) for step, call in saved_calls(store.journal[run.task_ref])
                          if call.tool_ref == "task.observe"]
        assert len(rejected_steps) == 1
        step, call = rejected_steps[0]
        assert call.arguments == {"observation_ref": hidden_ref}
        assert step.result_json and _OBSERVATION.validate_json(step.result_json).status == "rejected"
    asyncio.run(scenario())


def test_reread_of_model_step_is_a_local_rejection_not_task_failure() -> None:
    """真实模型步骤引用不能按观察解析；任务收到拒绝反馈后仍可正常交付。"""
    async def scenario() -> None:
        async def empty(context: TaskToolContext) -> TaskObservation:
            return TaskObservation(tool_ref="knowledge.search", status="success", text="本次没有匹配结果。")

        model: ScriptModel
        runtime_references: list[tuple[MemoryStore, TaskRun]] = []
        rejected_reference = ""

        def respond(request: ModelRequest) -> ScriptResult:
            nonlocal rejected_reference
            searches, rereads = model_calls(request, "knowledge.search"), model_calls(request, "task.observe")
            if not searches:
                return native_tool_turn(("knowledge.search", {"query": "文件名"}))
            if not rereads:
                if not runtime_references:
                    raise AssertionError("runner callback ran before task setup")
                store, run = runtime_references[0]
                model_step = next(step for step in store.journal[run.task_ref] if step.kind == "model")
                rejected_reference = model_step.step_ref
                return native_tool_turn(("task.observe", {"observation_ref": model_step.step_ref}))
            rejected, = model_observations(request, "task.observe")[-1:]
            assert rejected.status == "rejected"
            return task_answer_turns(TaskFinish(answer="回读引用不合法，原筛选事实仍保留。"))

        model = ScriptModel(*(respond for _ in range(5)))
        runner, store, _, _, run = await setup_run(model, tool=Tool(empty))
        runtime_references.append((store, run))
        result = await runner.run(run)
        assert result.state is TaskState.COMPLETED and len(model.requests) == 3
        step, call = next((step, call) for step, call in saved_calls(store.journal[run.task_ref])
                          if call.tool_ref == "task.observe")
        assert step.result_json and _OBSERVATION.validate_json(step.result_json).status == "rejected"
        assert call.arguments == {"observation_ref": rejected_reference}
    asyncio.run(scenario())
