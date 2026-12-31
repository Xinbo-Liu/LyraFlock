"""以真实任务装配验证不可用收敛、持久恢复和来源边界，不依赖模型或数据库服务。"""

import asyncio
import json
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock, Mock

import pytest
from pydantic import JsonValue

from agent_contracts.runtime.native_model import MessageRole, ModelRequest, ModelTurn
from agent_contracts.runtime.tool_catalog import ToolSpec
from agent_contracts.tasks.models import TaskAskUser, TaskCallTool, TaskFinish, TaskObservation
from agent_runtime.errors import RuntimeExecutionInterrupted
from app.application.storage_errors import StorageCommitOutcomeUnknown
from app.application.tasks.errors import TaskConflict
from app.application.tasks.inputs import can_amend
from app.application.tasks.models import TaskRun, TaskState, TaskStep
from app.application.tasks.policy import TASK_POLICY
from app.application.tasks.ports import TaskToolAccess, TaskToolContext
from app.application.tasks.runner import TaskRunner
from app.application.tasks.runtime_journal import ApplicationRuntimeJournal
from app.application.tasks.runtime_snapshot import read_runtime_snapshot
from app.application.tasks.service import TaskService
from app.application.tasks.tools import TaskToolBindings
from app.infrastructure.task_store.rows import step_payload
from knowledge_base.application.agent_tools.tools import knowledge_tool_spec
from tests.unit.tasks.support import (
    CITATION,
    OWNER,
    ScriptModel,
    ScriptResult,
    Tool,
    native_assistant_turn,
    native_tool_turn,
    setup_run,
    source_result,
    task_answer_turns,
    task_ask_user_turn,
)


def _unavailable(*, identity: str | None = None, missing: bool = False) -> TaskObservation:
    """失败只有来源所有者明确提供身份时才证明依赖等价，文案不充当身份。"""
    return TaskObservation(tool_ref="knowledge.search", status="unavailable", text="当前检索不可用。",
        data={"reason": "active_version_missing" if missing else "snapshot_unavailable"},
        limitations=("本次检索未取得原文。",), unavailable_identity=identity)


class _KnowledgeTool(Tool):
    """在现有测试能力上声明真实知识授权策略，复用相同执行回调。"""

    @property
    def definition(self) -> ToolSpec:
        definition = super().definition
        return replace(definition, category="knowledge",
            operations=tuple(replace(operation, authorization="knowledge") for operation in definition.operations))


@pytest.mark.anyio
async def test_builtin_read_resumes_with_original_description_and_checks_execution_contract() -> None:
    """原轮、补答和实际派发都允许说明勘误，执行合同或授权变化仍然拒绝。"""
    spec = knowledge_tool_spec("read")
    original = Mock(definition=replace(spec, description="较早版本的知识库原文读取说明。"))
    current = Mock(definition=spec, execute=AsyncMock(return_value=TaskObservation(
        tool_ref=spec.tool_ref, status="success", text="原件中的预算为 120 万元。")))
    metadata: dict[str, JsonValue] = {"knowledge_scope": {}, "space_ref": "space"}
    frozen = TaskToolBindings([original]).capture(metadata)
    bindings = TaskToolBindings([current])
    assert bindings.capture(metadata, original_catalog=frozen) == frozen
    restored = bindings.for_round(frozen)
    assert restored.catalog.get(spec.tool_ref) == original.definition
    context = TaskToolContext("task", "step", OWNER, (), datetime.now(UTC) + timedelta(minutes=1))
    call = TaskCallTool(tool_ref=spec.tool_ref)
    assert (await restored.execute(call, context, metadata=metadata, current=TaskToolAccess())).status == "success"
    current.definition = replace(spec, contract_version=spec.contract_version + 1)
    assert (await restored.execute(call, context, metadata=metadata, current=TaskToolAccess())).status == "unavailable"
    with pytest.raises(RuntimeError, match="round_tool_catalog_invalid"):
        bindings.for_round(frozen)
    continued = bindings.for_round(bindings.capture(metadata, original_catalog=frozen))
    assert spec.tool_ref not in {item.tool_ref for item in continued.definitions}


@pytest.mark.parametrize("change", ("removed", "reclassified", "missing_original"))
def test_original_knowledge_origin_is_independent_of_the_next_round_catalog(change: str) -> None:
    """旧步骤无独立归属字段；补答按原轮合同恢复，原合同缺失时不借用当前目录。"""
    async def scenario() -> None:
        async def observed(context: TaskToolContext) -> TaskObservation:
            return _unavailable()

        model = ScriptModel(native_tool_turn(("knowledge.search", {"query": "概念"})),
            task_ask_user_turn(TaskAskUser(question="需要简短说明还是详细说明？")),
            task_answer_turns(TaskFinish(answer="以下给出通用概念说明。")))
        runner, store, authorization, clock, run = await setup_run(model, tool=_KnowledgeTool(observed))
        metadata = {**run.metadata, "knowledge_scope": {}, "space_ref": "space"}
        run = run.model_copy(update={"metadata": metadata,
            "round": run.round.model_copy(update={"tool_catalog_json":
                None if change == "missing_original" else runner.tools.capture(metadata)})})
        store.runs[run.task_ref] = run
        paused = await runner.run(run)
        original = next(step for step in store.journal[run.task_ref] if step.kind == "tool")
        assert original.knowledge_operation is None
        restored = next(step for step in await store.steps(OWNER, run.task_ref) if step.step_ref == original.step_ref)
        assert restored.knowledge_operation is (None if change == "missing_original" else True)
        payload = step_payload(restored)
        assert "knowledge_operation" not in json.loads(payload)
        decoded = TaskStep.model_validate_json(payload)
        assert decoded.knowledge_operation is None
        store.journal[run.task_ref] = [decoded if step.step_ref == decoded.step_ref else step
                                       for step in store.journal[run.task_ref]]
        if change == "removed":
            runner.tools = TaskToolBindings(())
        elif change == "reclassified":
            runner.tools = TaskToolBindings((Tool(observed),))
        service = TaskService(store, runner, authorization, clock=clock)
        try:
            assert paused.question_step_ref is not None
            await service.answer_input(OWNER, run.task_ref, expected_revision=paused.revision,
                answer="简短说明", request_key="continue_explanation", round_number=1,
                question_step_ref=paused.question_step_ref)
            result = await service.wait(OWNER, run.task_ref, timeout_seconds=1)
            assert result.state is TaskState.COMPLETED and result.result is not None
            assert result.result.limitations == (() if change == "missing_original"
                                                else ("本次回答未采用知识库资料。",))
        finally:
            await service.aclose()
    asyncio.run(scenario())


@pytest.mark.parametrize("case", ("external_citation", "knowledge_failure", "external_failure"))
def test_only_selected_knowledge_operation_contributes_knowledge_citations(case: str) -> None:
    """混合工具按实际操作归属披露与失败原因；外部引用和业务同名字段不能冒充知识事实。"""
    class MixedTool(Tool):
        @property
        def definition(self) -> ToolSpec:
            definition = super().definition
            operation = definition.operations[0]
            return replace(definition, tool_ref="combined.search", selector="action", parameters_json=json.dumps({
                "type": "object", "properties": {"action": {"type": "string", "enum": ["knowledge", "external"]}},
                "required": ["action"], "additionalProperties": False,
            }), operations=(replace(operation, operation_id="knowledge", authorization="knowledge"),
                            replace(operation, operation_id="external", authorization="task")))

    async def scenario() -> None:
        calls = 0

        async def observed(context: TaskToolContext) -> TaskObservation:
            nonlocal calls
            calls += 1
            if case != "external_citation":
                return replace(_unavailable(identity="a" * 64, missing=True), tool_ref="combined.search")
            if calls == 1:
                return replace(_unavailable(), tool_ref="combined.search", data={"knowledge_operation": False})
            return TaskObservation(tool_ref="combined.search", status="success", text="公开来源。",
                data={"knowledge_operation": True},
                citations=(replace(CITATION, citation_id="EXT", source_ref="external",
                                   source_version_ref="external_v1"),))

        model = (ScriptModel(native_tool_turn(("combined.search", {"action": "knowledge"})),
            native_tool_turn(("combined.search", {"action": "external"})),
            task_answer_turns(TaskFinish(answer="依据公开来源说明。[^EXT]", citation_ids=("EXT",))))
            if case == "external_citation" else ScriptModel(*(
                native_tool_turn(("combined.search", {"action": case.removesuffix("_failure")})) for _ in range(4))))
        runner, store, _, _, run = await setup_run(model, tool=MixedTool(observed))
        metadata = {**run.metadata, "knowledge_scope": {}, "space_ref": "space",
                    "knowledge_mode": "required" if case == "knowledge_failure" else "auto"}
        run = run.model_copy(update={"metadata": metadata,
            "round": run.round.model_copy(update={"tool_catalog_json": runner.tools.capture(metadata)})})
        store.runs[run.task_ref] = run
        result = await runner.run(run)
        if case == "external_citation":
            assert result.state is TaskState.COMPLETED and result.result is not None
            assert result.result.limitations == ("本次回答未采用知识库资料。",)
            assert [citation.citation_id for citation in result.result.citations] == ["EXT"]
        else:
            assert result.state is TaskState.WAITING_INPUT and result.result is None
            assert result.reason == ("knowledge_version_unavailable" if case == "knowledge_failure"
                                     else "repeated_tool_unavailable")
            assert calls == 3
        tool_steps = [step for step in await store.steps(OWNER, run.task_ref)
                     if step.kind == "tool" and json.loads(step.input_json)["tool_ref"] == "combined.search"]
        assert [step.knowledge_operation for step in tool_steps] == (
            [True, False] if case == "external_citation" else [case == "knowledge_failure"] * 3)
        for request in model.requests:
            for message in request.messages:
                if message.role is MessageRole.TOOL and message.tool_ref == "combined.search":
                    assert "knowledge_operation" not in json.loads(message.content_text)
    asyncio.run(scenario())


@pytest.mark.parametrize(("case", "expected"), [
    ("identical", 3), ("dependency", 3), ("alternating", 5), ("distinct", 6), ("untrusted_data", 6),
])
def test_unavailable_calls_stop_before_global_budget(case: str, expected: int) -> None:
    """相同请求或可信依赖收敛；交替失败不刷新，未知的新参数按独立成本上界停止。"""
    async def scenario() -> None:
        async def observed(context: TaskToolContext) -> TaskObservation:
            observation = _unavailable(identity="a" * 64 if case == "dependency" else None)
            if case == "untrusted_data":
                observation = replace(observation, data={**observation.data, "unavailable_identity": "a" * 64})
            return observation

        queries = ["相同" if case == "identical" else str(index % 2 if case == "alternating" else index)
                   for index in range(7)]
        model = ScriptModel(*(native_tool_turn(("knowledge.search", {"query": query})) for query in queries))
        tool = Tool(observed)
        runner, store, _, _, run = await setup_run(model, tool=tool)
        paused = await runner.run(run)
        assert paused.state is TaskState.WAITING_INPUT and paused.reason == "repeated_tool_unavailable"
        assert paused.question is None and paused.result is None and paused.claim_ref is None
        assert len(model.requests) == paused.round.model_calls == paused.round.tool_calls == tool.calls == expected
        steps = store.journal[run.task_ref]
        assert len(steps) == expected * 2 and all(step.state == "completed" for step in steps)
        assert paused.runtime_state and json.loads(paused.runtime_state)["jobs"][0]["status"] == "blocked"
    asyncio.run(scenario())


def test_unavailable_batch_stops_before_remaining_calls_are_dispatched() -> None:
    """同一完整工具批次第三次失败即原子暂停，剩余调用不产生外呼或伪造收据。"""
    async def scenario() -> None:
        async def observed(context: TaskToolContext) -> TaskObservation:
            return _unavailable()

        arguments: dict[str, JsonValue] = {"query": "同一请求"}
        model = ScriptModel(native_tool_turn(*(("knowledge.search", arguments) for _ in range(5))))
        tool = Tool(observed)
        runner, store, _, _, run = await setup_run(model, tool=tool)
        paused = await runner.run(run)
        assert paused.reason == "repeated_tool_unavailable" and paused.round.model_calls == 1
        assert paused.round.tool_calls == tool.calls == 3 and len(store.journal[run.task_ref]) == 4
        assert paused.runtime_state
        calls = read_runtime_snapshot(paused.runtime_state).job(run.task_ref).calls
        assert [call.state for call in calls] == ["completed"] * 3 + ["pending"] * 2
    asyncio.run(scenario())


@pytest.mark.parametrize("same_request", (False, True))
def test_only_same_request_success_proves_recovery(same_request: bool) -> None:
    """相同请求再次实际成功证明恢复；同一工具的其他请求成功不能清除原失败。"""
    async def scenario() -> None:
        calls = 0

        async def observed(context: TaskToolContext) -> TaskObservation:
            nonlocal calls
            calls += 1
            if calls in {1, 4}:
                return TaskObservation(tool_ref="knowledge.search", status="success", text="可见目录。",
                    data={"documents": []})
            return _unavailable()

        queries = ["原请求"] * 5
        if not same_request:
            queries[3] = "其他请求"
        model = ScriptModel(*(native_tool_turn(("knowledge.search", {"query": query})) for query in queries),
            task_answer_turns(TaskFinish(answer="已说明当前资料范围的限制。")))
        runner, _, _, _, run = await setup_run(model, tool=Tool(observed))
        result = await runner.run(run)
        assert result.state is (TaskState.COMPLETED if same_request else TaskState.WAITING_INPUT)
        assert result.reason == (None if same_request else "repeated_tool_unavailable")
        assert result.round.model_calls == (7 if same_request else 5)
    asyncio.run(scenario())


@pytest.mark.anyio
@pytest.mark.parametrize("resume", (False, True))
async def test_corrected_search_projects_rows_from_the_current_receipt(resume: bool) -> None:
    """检索入参拒绝后纠正，续轮重查同一表格时按当前观察绑定原始行。"""
    from agent_contracts.knowledge.table_reading import parsed_table_row_reading_v1
    from agent_contracts.tasks.sources import EvidenceSourceBinding
    from agent_runtime.state import RuntimeLimits
    from tests.unit.knowledge_base.agent_tools.query_support import _dependency_group, _Query

    class Rows(Tool):
        @property
        def definition(self) -> ToolSpec:
            return knowledge_tool_spec("search")

    async def find_rows(context: TaskToolContext) -> TaskObservation:
        query = _Query(change_before_write=False)
        order = (1, 0) if lookup.calls == 2 else (0, 1)
        group = _dependency_group(query, order)
        rows = []
        views: list[JsonValue] = []
        for i in order:
            source, place = query.evidence[i], ("东区", "西区")[i]
            ref = f"r{lookup.calls}_{i}"
            reading = parsed_table_row_reading_v1({
                "sheet": "清单", "row_start": 2, "row_end": 2, "headers": [],
                "cells": [["A2", "0071", None, "General", False, 1, 1],
                          ["B2", place, None, "General", False, 1, 1]],
            })
            rows.append(replace(CITATION, space_ref=group.space_ref, source_ref=source.source_ref,
                source_version_ref=source.source_version_ref, citation_id=ref,
                sheet="清单", row=2, quote=reading.text, source_label=f"{place}.xlsx",
                locator=json.dumps(source.locator.to_object()), content_digest=source.content_digest))
            views.append({"citation_id": ref, "row_cells": [list(cell) for cell in reading.cell_text_ranges]})
        return TaskObservation(tool_ref="knowledge.search", status="success", text="已取得以下原文。",
            source_bindings=(EvidenceSourceBinding.from_group(group),),
            source_refs=tuple(c.source_ref for c in rows), citations=tuple(rows), data={"evidence_views": views})

    def deliver(request: ModelRequest) -> ModelTurn:
        schema = next(json.loads(item.parameters_json) for item in request.tools
                      if item.tool_ref == "task.prepare_answer")
        ids = schema["$defs"]["TableSelection"]["properties"]["citation_id"]["enum"]
        assert set(ids) == {f"r{lookup.calls}_0", f"r{lookup.calls}_1"}
        return native_tool_turn(("task.prepare_answer", {
            "rows": [{"citation_id": ref, "columns": ["B2"], "cells": ["A2", "B2"]} for ref in ids],
        }))

    lookup = Rows(find_rows)
    query = native_tool_turn(("knowledge.search", {"query": "0071"}))
    model = ScriptModel(native_tool_turn(("knowledge.search", {"query": "0071", "per_source_limit": 50})),
                        query, *((query,) if resume else ()), deliver)
    runner, store, auth, clock, run = await setup_run(model, tool=lookup,
        limits=RuntimeLimits(model_calls=2 if resume else 4))
    run = run.model_copy(update={"goal": "编号 0071 的地点分别是什么？",
        "metadata": {**run.metadata, "knowledge_scope": {}, "space_ref": "space"}})
    store.runs[run.task_ref] = run
    result = await runner.run(run)
    assert lookup.calls == 1
    if resume:
        assert result.state is TaskState.WAITING_INPUT and result.reason == "model_calls_exhausted"
        service = TaskService(store, runner, auth, clock=clock)
        try:
            await service.continue_task(OWNER, run.task_ref, expected_revision=result.revision, round_number=1,
                                        request_key="repeat_search")
            result = await service.wait(OWNER, run.task_ref, timeout_seconds=2)
        finally:
            await service.aclose()
    assert result.state is TaskState.COMPLETED and result.result is not None
    assert lookup.calls == (2 if resume else 1)
    assert {c.citation_id for c in result.result.citations} == {f"r{lookup.calls}_0", f"r{lookup.calls}_1"}


class _EmptyCatalog:
    """按名称筛选目录没有命中，尚未检索正文。"""

    definition = knowledge_tool_spec("catalog")

    async def execute(self, arguments: dict[str, JsonValue], context: TaskToolContext) -> TaskObservation:
        """沿用目录实际返回的选择范围与匹配模式。"""
        return TaskObservation(tool_ref=self.definition.tool_ref, status="success",
            text="本次来源范围内按来源或文件名称筛选的可见目录。未检索正文。",
            data={"documents": [], "selection": {
                "name": arguments["name"], "source_refs": [], "match_mode": "best_name_tier",
            }}, limitations=("名称筛选无匹配，不表示本次来源范围内没有资料。",))


@pytest.mark.anyio
@pytest.mark.parametrize("draft", ("direct", "declaration", "combined", "repeated"))
async def test_catalog_miss_keeps_content_lookup_available(draft: str) -> None:
    """目录未命中不能作正文结论，修正后只派发一次获准检索，普通回答须有原文依据。"""
    unsupported = "当前授权范围没有相关记录。"
    empty: dict[str, JsonValue] = {"citation_ids": [], "direct_quotes": [], "calculations": []}
    if draft == "direct":
        claim = native_assistant_turn(unsupported)
    elif draft in {"declaration", "repeated"}:
        claim = native_tool_turn(("task.prepare_answer", {**empty, "limitations": [unsupported]}))
    else:
        batch = native_tool_turn(("task.prepare_answer", {**empty, "body_complete": True}))
        claim = replace(batch, message=replace(batch.message, content_text=unsupported))

    def search(request: ModelRequest) -> ModelTurn:
        assert any(spec.tool_ref == "knowledge.search" for spec in request.tools)
        assert any("knowledge.search" in m.content_text and "文件名" in m.content_text for m in request.messages)
        assert any("catalog_name_only" in m.content_text for m in request.messages)
        return native_tool_turn(("knowledge.search", {"query": "甲方案"}))

    lookup = Tool(source_result)
    attempts = (native_assistant_turn(unsupported), claim) if draft == "repeated" else (claim,)
    model = ScriptModel(native_tool_turn(("knowledge.catalog", {"name": "甲方案"})), *attempts, search,
                        task_answer_turns(TaskFinish(answer="甲方案有前置条件。[^C1]", citation_ids=("C1",))))
    runner, store, _, _, run = await setup_run(model, tool=lookup)
    runner.tools = TaskToolBindings((lookup, _EmptyCatalog()))
    run = run.model_copy(update={"metadata": {**run.metadata, "knowledge_scope": {}, "space_ref": "space"}})
    store.runs[run.task_ref] = run
    result = await runner.run(run)
    assert result.state is TaskState.COMPLETED and result.result is not None
    assert "甲方案有前置条件" in result.result.text
    assert unsupported not in result.result.text and unsupported not in result.result.limitations
    assert lookup.calls == 1 and len(result.result.citations) == 1


@pytest.mark.anyio
@pytest.mark.parametrize("search_available", (False, True))
@pytest.mark.parametrize("restart", (False, True))
async def test_catalog_miss_can_report_only_the_verified_name_filter(
    search_available: bool, restart: bool, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """只问文件名时可明确结束，平台按回执说明范围，既不读取正文也不再让模型扩写。"""
    model = ScriptModel(native_tool_turn(("knowledge.catalog", {"name": "清单.xlsx"})),
                        native_tool_turn(("task.prepare_answer", {
                            "citation_ids": [], "calculations": [], "direct_quotes": [],
                        })))
    runner, store, authorization, clock, run = await setup_run(model)
    lookup = Tool(source_result)
    runner.tools = TaskToolBindings((_EmptyCatalog(), lookup) if search_available else (_EmptyCatalog(),))
    run = run.model_copy(update={"metadata": {**run.metadata, "knowledge_scope": {}, "space_ref": "space"}})
    store.runs[run.task_ref] = run
    if restart:
        with monkeypatch.context() as worker:
            worker.setattr(ApplicationRuntimeJournal, "begin_answer_validation",
                           AsyncMock(side_effect=asyncio.CancelledError))
            with pytest.raises(asyncio.CancelledError):
                await runner.run(run)
        saved = await store.get(OWNER, run.task_ref)
        assert saved.runtime_state and saved.lease_expires_at and saved.state is TaskState.RUNNING
        clock.now = saved.lease_expires_at + timedelta(microseconds=1)
        resumed_model = ScriptModel()
        resumed = TaskRunner(store, resumed_model, runner.tools, authorization, clock=clock)
        result = await resumed.run(saved)
        assert not resumed_model.requests and result.round.tool_calls == 2
    else:
        result = await runner.run(run)
    assert result.state is TaskState.COMPLETED and result.result is not None
    assert "文件名" in result.result.text and "未检索正文" in result.result.text
    assert not result.result.citations and not lookup.calls and len(model.requests) == 2
    assert ("knowledge.search" in {spec.tool_ref for spec in model.requests[-1].tools}) == search_available


@pytest.mark.parametrize("trusted_identity", (False, True))
def test_new_empty_catalog_selections_cannot_reset_search_failures(trusted_identity: bool) -> None:
    """真实目录结构中的筛选名称变化不能证明检索恢复，稳定依赖与未知请求均有界停止。"""
    async def scenario() -> None:
        async def observed(context: TaskToolContext) -> TaskObservation:
            return _unavailable(identity="a" * 64 if trusted_identity else None)

        model = ScriptModel(*(turn for index in range(12) for turn in (
            native_tool_turn(("knowledge.search", {"query": str(index)})),
            native_tool_turn(("knowledge.catalog", {"name": str(index)})),
        )))
        tool = Tool(observed)
        runner, store, _, _, run = await setup_run(model, tool=tool)
        runner.tools = TaskToolBindings((tool, _EmptyCatalog()))
        run = run.model_copy(update={"metadata": {**run.metadata, "knowledge_scope": {}, "space_ref": "space"}})
        store.runs[run.task_ref] = run
        paused = await runner.run(run)
        expected = 3 if trusted_identity else 6
        assert paused.reason == "repeated_tool_unavailable" and paused.question is None
        assert tool.calls == expected and paused.round.model_calls == expected * 2 - 1
        assert paused.round.tool_calls == expected * 2 - 1 and len(store.journal[run.task_ref]) == expected * 4 - 2
    asyncio.run(scenario())


@pytest.mark.parametrize("shared_identity", (False, True))
def test_success_clears_only_currently_linked_failed_dependencies(shared_identity: bool) -> None:
    """同请求恢复只清实际关联的失败；不同依赖及已清理请求的旧映射不能替后续失败续次。"""
    async def scenario() -> None:
        calls = 0
        queries = ["a", "b", "a", "c", "b", "c", "c"] if shared_identity else ["a", "b", "a", "b", "a", "b"]
        success_calls = {3, 5} if shared_identity else {5}

        async def observed(context: TaskToolContext) -> TaskObservation:
            nonlocal calls
            calls += 1
            if calls in success_calls:
                return TaskObservation(tool_ref="knowledge.search", status="success", text="当前请求已完成。")
            return _unavailable(identity=("a" if shared_identity or queries[calls - 1] == "a" else "b") * 64)

        model = ScriptModel(*(native_tool_turn(("knowledge.search", {"query": query})) for query in queries))
        runner, _, _, _, run = await setup_run(model, tool=Tool(observed))
        paused = await runner.run(run)
        assert paused.reason == "repeated_tool_unavailable" and paused.round.model_calls == len(queries)
    asyncio.run(scenario())


@pytest.mark.parametrize("case", ("recovery", "authority_change", "general_answer", "missing_version"))
def test_knowledge_recovery_and_precise_failure_reason(case: str) -> None:
    """有效恢复保留引用，授权依赖变化不混计，普通解释沿原策略交付且披露资料未采用。"""
    async def scenario() -> None:
        calls = 0

        async def observed(context: TaskToolContext) -> TaskObservation:
            nonlocal calls
            calls += 1
            if case == "recovery" and calls == 3:
                return await source_result(context)
            return _unavailable(identity=("b" if case == "authority_change" and calls > 2 else "a") * 64,
                                missing=case in {"missing_version", "general_answer"})

        count = 4 if case == "authority_change" else 1 if case == "general_answer" else 3
        prior = "上午参观故宫，下午去景山。"
        expanded = "上午沿中轴线游览故宫，留出午休。下午从北门步行至景山，在山顶回看故宫全景。"

        def refine(request: ModelRequest) -> ModelTurn:
            assert all(t.tool_ref != "knowledge.search" for t in request.tools)
            assert any(m.role is MessageRole.ASSISTANT and m.content_text == prior for m in request.messages)
            return native_assistant_turn(expanded)

        answer = TaskFinish(answer="甲方案有前置条件。[^C1]", citation_ids=("C1",)) if case == "recovery" else (
            TaskFinish(answer="以下是无需指定资料的普通概念说明。"))
        queries: list[tuple[str, dict[str, JsonValue]]] = [
            ("knowledge.search", {"query": str(index)}) for index in range(3 if case == "general_answer" else count)]
        def expand(request: ModelRequest) -> ModelTurn:
            available = {t.tool_ref for t in request.tools}
            assert "task.list_tools" in available and "knowledge.search" not in available
            return native_tool_turn(("task.list_tools", {}))

        def search_batch(request: ModelRequest) -> ModelTurn:
            available = {t.tool_ref for t in request.tools}
            assert "knowledge.search" in available and "task.list_tools" not in available
            assert all(m.tool_ref != "task.list_tools" for m in request.messages)
            return native_tool_turn(*queries)

        model = (ScriptModel(expand, search_batch, refine) if case == "general_answer" else
                 ScriptModel(*(native_tool_turn(q) for q in queries), task_answer_turns(answer)))
        runner, store, _, _, run = await setup_run(model, tool=_KnowledgeTool(observed))
        run = run.model_copy(update={"metadata": {**run.metadata, "knowledge_scope": {}, "space_ref": "space",
            "knowledge_mode": "required" if case == "missing_version" else "auto"}})
        if case == "general_answer":
            history = [{"role": "user", "text": "安排北京一日游"}, {"role": "assistant", "text": prior}]
            run = run.model_copy(update={"goal": "还不太够细致", "metadata": {**run.metadata, "history": history}})
        store.runs[run.task_ref] = run
        result = await runner.run(run)
        if case == "missing_version":
            assert result.state is TaskState.WAITING_INPUT and result.reason == "knowledge_version_unavailable"
            assert result.round.model_calls == 3 and result.question is None and result.result is None
        else:
            assert result.state is TaskState.COMPLETED and result.result is not None
            assert bool(result.result.citations) is (case == "recovery")
            unused = any("本次回答未采用知识库资料。" in note for note in result.result.limitations)
            assert unused is (case != "recovery")
            assert result.round.model_calls == count + (2 if case in {"recovery", "general_answer"} else 1)
            if case == "general_answer":
                assert result.result.text == expanded and calls == 1
        assert all("unavailable_identity" not in message.content_text for request in model.requests
                   for message in request.messages)
    asyncio.run(scenario())


@pytest.mark.parametrize(("crash_after", "unknown"), [(2, False), (3, False), (3, True)])
def test_unavailable_counts_survive_adopted_result_interruption(
    crash_after: int, unknown: bool, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """结果已采用后进程消失或提交回执未知，恢复不重发完成调用，也不重置失败次数。"""
    async def scenario() -> None:
        async def observed(context: TaskToolContext) -> TaskObservation:
            return _unavailable()

        model = ScriptModel(*(native_tool_turn(("knowledge.search", {"query": "同一请求"})) for _ in range(4)),
                            task_answer_turns(TaskFinish(answer="当前资料不可用，已明确限制。")))
        tool = Tool(observed)
        runner, store, authorization, clock, run = await setup_run(model, tool=tool)
        save = store.save

        async def interrupted_save(changed: TaskRun, *, expected_revision: int,
                                   claim_ref: str | None, step: TaskStep | None = None) -> TaskRun:
            saved = await save(changed, expected_revision=expected_revision, claim_ref=claim_ref, step=step)
            completed = [item for item in store.journal[run.task_ref]
                         if item.kind == "tool" and item.state == "completed"]
            if step is not None and step.kind == "tool" and step.state == "completed" and len(completed) == crash_after:
                if unknown:
                    raise StorageCommitOutcomeUnknown("tool_receipt_unknown")
                raise asyncio.CancelledError
            return saved

        monkeypatch.setattr(store, "save", interrupted_save)
        if unknown:
            with pytest.raises(RuntimeExecutionInterrupted, match="journal_commit_unknown") as failure:
                await runner.run(run)
            assert isinstance(failure.value.__cause__, StorageCommitOutcomeUnknown)
        else:
            with pytest.raises(asyncio.CancelledError):
                await runner.run(run)
        monkeypatch.setattr(store, "save", save)
        clock.now += timedelta(seconds=TASK_POLICY.lease_seconds + 1)
        paused = await runner.run(run)
        assert paused.reason == "repeated_tool_unavailable"
        assert len(model.requests) == tool.calls == paused.round.model_calls == 3
        service = TaskService(store, runner, authorization, clock=clock)
        try:
            assert (await service.get(OWNER, run.task_ref)).revision == paused.revision
            assert len(model.requests) == 3
            await service.continue_task(OWNER, run.task_ref, expected_revision=paused.revision,
                round_number=paused.round.number, request_key="continue_test")
            continued = await service.get(OWNER, run.task_ref)
            assert continued.round.number == 2 and continued.round.model_calls == 0
            completed = await service.wait(OWNER, run.task_ref, timeout_seconds=1)
            assert completed.state is TaskState.COMPLETED and completed.round.model_calls == 2
            assert tool.calls == 4 and len(model.requests) == 5
        finally:
            await service.aclose()
    asyncio.run(scenario())


def test_unavailable_child_does_not_consume_parent_failure_count() -> None:
    """父任务已有失败时，子任务独立达到上界不污染父计数，也不伪造子任务完成事实。"""
    async def scenario() -> None:
        async def observed(context: TaskToolContext) -> TaskObservation:
            return _unavailable(identity="a" * 64)

        def respond(request: ModelRequest) -> ScriptResult:
            if request.trace_id != "task_test":
                return native_tool_turn(("knowledge.search", {"query": "子任务请求"}))
            replies = [message for message in request.messages if message.role is MessageRole.TOOL]
            if len(replies) < 2:
                return native_tool_turn(("knowledge.search", {"query": "父任务请求"}))
            if len(replies) == 2:
                return native_tool_turn(("agent.delegate", {"role": "reader", "goal": "核对资料可用性"}))
            if len(replies) == 3:
                return native_tool_turn(("agent.wait", {"job_ref": json.loads(replies[-1].content_text)["job_ref"]}))
            assert "repeated_tool_unavailable" in replies[-1].content_text
            return task_answer_turns(TaskFinish(answer="资料暂不可用，当前无法给出有依据的资料结论。"))

        model = ScriptModel(*(respond for _ in range(8)))
        tool = Tool(observed)
        runner, _, _, _, run = await setup_run(model, tool=tool)
        result = await runner.run(run)
        assert result.state is TaskState.WAITING_INPUT and result.runtime_state
        assert result.reason == "evidence_incomplete" and result.result is not None and not result.question
        assert json.loads(result.runtime_state)["jobs"][1]["status"] == "blocked"
        assert tool.calls == 5 and len(model.requests) == 8
    asyncio.run(scenario())


def test_unavailable_reread_does_not_count_or_expose_private_identity() -> None:
    """显式回读沿用原事实，既不追加失败机会，也不向模型透露私有依赖摘要。"""
    async def scenario() -> None:
        async def observed(context: TaskToolContext) -> TaskObservation:
            return _unavailable(identity="a" * 64)

        def respond(request: ModelRequest) -> ScriptResult:
            replies = [message for message in request.messages if message.role is MessageRole.TOOL]
            assert all("unavailable_identity" not in message.content_text for message in request.messages)
            if len(replies) in {1, 3}:
                return native_tool_turn(("task.observe", {
                    "observation_ref": json.loads(replies[-1].content_text)["observation_ref"], "component": "complete",
                }))
            return native_tool_turn(("knowledge.search", {"query": str(len(replies))}))

        tool = Tool(observed)
        model = ScriptModel(*(respond for _ in range(5)))
        runner, _, _, _, run = await setup_run(model, tool=tool)
        paused = await runner.run(run)
        assert paused.reason == "repeated_tool_unavailable" and paused.round.model_calls == 5
        assert paused.round.tool_calls == 5 and tool.calls == 3
    asyncio.run(scenario())


@pytest.mark.parametrize("interruption", ("cancel", "revoked", "deadline"))
def test_current_authority_and_deadline_win_over_failure_count(interruption: str) -> None:
    """第三次失败采用之前仍核当前权限和原截止；取消、撤权或到期不被重复原因覆盖。"""
    async def scenario() -> None:
        async def observed(context: TaskToolContext) -> TaskObservation:
            if tool.calls == 3:
                if interruption == "cancel":
                    raise asyncio.CancelledError
                if interruption == "revoked":
                    authorization.allowed = False
                else:
                    clock.now = run.round.deadline_at
            return _unavailable()

        model = ScriptModel(*(native_tool_turn(("knowledge.search", {"query": "相同"})) for _ in range(4)))
        tool = Tool(observed)
        runner, store, authorization, clock, run = await setup_run(model, tool=tool)
        if interruption == "cancel":
            with pytest.raises(asyncio.CancelledError):
                await runner.run(run)
            result = await store.get(OWNER, run.task_ref)
        else:
            result = await runner.run(run)
            assert result.reason == ("authorization_revoked" if interruption == "revoked" else "deadline_exhausted")
        assert result.reason != "repeated_tool_unavailable" and result.result is None
        assert tool.calls == len(model.requests) == 3
        completed = [step for step in store.journal[run.task_ref] if step.kind == "tool" and step.state == "completed"]
        assert len(completed) == 2
    asyncio.run(scenario())


@pytest.mark.anyio
async def test_repeated_catalog_discovery_cannot_consume_the_round() -> None:
    model = ScriptModel(native_tool_turn(("task.list_tools", {"unknown": True})),
                        *(native_tool_turn(("task.list_tools", {})) for _ in range(4)))
    runner, store, _, _, run = await setup_run(model)
    run = store._save_run(run.model_copy(update={"metadata": {**run.metadata,
        "history": [{"role": "assistant", "text": "已有可细化的方案。"}]}}))
    result = await runner.run(run)
    assert result.reason == "repeated_invalid_output" and result.round.model_calls == 4
    assert all("task.list_tools" in {t.tool_ref for t in req.tools} for req in model.requests[:2])
    assert any(m.tool_ref == "task.list_tools" and json.loads(m.content_text)["status"] == "rejected"
               for m in model.requests[1].messages)
    assert all("task.list_tools" not in {t.tool_ref for t in req.tools} for req in model.requests[2:])
    rejections = [r for step in store.journal[run.task_ref] if step.kind == "tool" and step.result_json
                  if (r := json.loads(step.result_json).get("data", {}).get("output_rejection"))]
    assert [r["issues"][0]["code"] for r in rejections] == ["catalog_already_expanded"] * 2


@pytest.mark.anyio
@pytest.mark.parametrize("first_succeeds", [False, True])
async def test_parallel_lookups_share_only_a_confirmed_version_gap(first_succeeds: bool) -> None:
    async def observed(context: TaskToolContext) -> TaskObservation:
        if first_succeeds and tool.calls == 1:
            return TaskObservation(tool_ref="knowledge.search", status="success", text="保留这一项原结果。",
                                   observation_ref=context.step_ref)
        return replace(_unavailable(identity="d" * 64, missing=True), observation_ref=context.step_ref)

    queries: tuple[tuple[str, dict[str, JsonValue]], ...] = tuple(
        ("knowledge.search", {"query": q}) for q in ("第一项", "第二项", "第三项"))
    model = ScriptModel(native_tool_turn(("task.list_tools", {})), native_tool_turn(*queries),
                        native_assistant_turn("沿用已定安排，执行前向提供方确认。"))
    tool = _KnowledgeTool(observed)
    runner, store, _, _, run = await setup_run(model, tool=tool)
    run = store._save_run(run.model_copy(update={"metadata": {**run.metadata, "knowledge_mode": "auto",
        "knowledge_scope": {}, "space_ref": "space", "history": [{"role": "assistant", "text": "已交付方案。"}]}}))
    done = await runner.run(run)
    request = model.requests[-1]
    assert done.result and tool.calls == (2 if first_succeeds else 1)
    assert any("第三方信息未经核实" in note for note in done.result.limitations)
    assert any(m.tool_ref == "knowledge.search" for m in request.messages) is first_succeeds
    assert any('"unavailable_lookups"' in m.content_text for m in request.messages) is not first_succeeds
    assert sum(s.kind == "tool" and json.loads(s.input_json)["tool_ref"] == "knowledge.search"
               for s in store.journal[run.task_ref]) == 3


@pytest.mark.anyio
async def test_unlisted_names_share_one_retry_budget_and_keep_their_call_identity() -> None:
    """换用另一个未知名称仍受同一纠错额度约束，持久观察归属实际调用。"""
    names = ("scope.missing", "assistant.text", "another.unknown")
    model = ScriptModel(*(native_tool_turn((name, {})) for name in names))
    runner, store, _, _, run = await setup_run(model)
    result = await runner.run(run)
    assert result.reason == "repeated_invalid_output" and result.round.model_calls == len(names)
    observations = [json.loads(step.result_json) for step in store.journal[run.task_ref]
                    if step.kind == "tool" and step.result_json]
    assert [(obs["tool_ref"], obs["status"]) for obs in observations] == [(name, "rejected") for name in names]


@pytest.mark.parametrize("via_adapter", [False, True])
def test_unknown_dispatch_stops_current_batch_without_a_second_call(via_adapter: bool) -> None:
    """传输中断和插件调用超时都直接阻断，尚未派发的同批请求保持原状。"""
    async def scenario() -> None:
        async def observed(context: TaskToolContext) -> TaskObservation:
            if via_adapter:
                return TaskObservation(tool_ref="knowledge.search", status="rejected", text="请求结果未知。",
                    data={"code": "mcp_outcome_unknown"}, limitations=("mcp_outcome_unknown",))
            return TaskObservation(tool_ref="knowledge.search", status="unavailable", text="调用已超时。",
                data={"reason_code": "plugin_call_outcome_unknown"})

        arguments: dict[str, JsonValue] = {"query": "并发查询"}
        model = ScriptModel(native_tool_turn(*(("knowledge.search", arguments) for _ in range(2))),
                            native_assistant_turn("已核实，请检查服务记录。"))
        tool = Tool(observed)
        runner, store, authorization, clock, run = await setup_run(model, tool=tool)
        paused = await runner.run(run)
        assert paused.reason == "tool_result_unknown" and paused.round.model_calls == 1
        assert paused.round.tool_calls == tool.calls == 1 and len(store.journal[run.task_ref]) == 2
        assert paused.runtime_state
        calls = read_runtime_snapshot(paused.runtime_state).job(run.task_ref).calls
        assert [call.state for call in calls] == ["completed", "pending"]
        assert not can_amend(paused)
        service = TaskService(store, runner, authorization, clock=clock)
        try:
            async def retry(checked: bool) -> int:
                receipt = await service.continue_task(OWNER, run.task_ref, expected_revision=paused.revision,
                    round_number=1, request_key="verified_retry", confirm_checked=checked)
                return receipt.accepted_round_number

            with pytest.raises(TaskConflict, match="task_external_check_required"):
                await retry(False)
            assert tool.calls == 1 and not store.input_receipts
            assert await retry(True) == 2
            assert await retry(True) == 2
            with pytest.raises(TaskConflict, match="task_request_conflict"):
                await retry(False)
            assert len(store.input_receipts) == 1
        finally:
            await service.aclose()
    asyncio.run(scenario())
