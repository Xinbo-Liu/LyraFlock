"""委派使用原生子任务生命周期，根任务掌握范围、结果采用和取消。"""

import asyncio
import json
from dataclasses import replace

import pytest
from pydantic import TypeAdapter

from agent_contracts.runtime.native_model import MessageRole, ModelMessage, ModelRequest, ModelTurn, ToolCall
from agent_contracts.runtime.tool_catalog import ToolSpec
from agent_contracts.tasks.models import (
    OBSERVATION_TEXT_MAX_CHARS,
    CalculationRecord,
    DisplayArtifact,
    TaskAnswer,
    TaskAskUser,
    TaskCalculation,
    TaskFinish,
    TaskObservation,
)
from agent_runtime.errors import ModelInputTooLarge
from agent_runtime.state import CallRecord, JobStatus, RuntimeJob, RuntimeLimits
from app.application.conversation.knowledge_log_inventory import validate_application_retained_logs_v1
from app.application.tasks.errors import TaskAuthorizationDenied, TaskAuthorizationUnavailable, TaskConflict
from app.application.tasks.models import TaskRun, TaskState, TaskStep
from app.application.tasks.observation_projection import ModelObservation
from app.application.tasks.ports import TaskToolContext
from app.application.tasks.runtime_journal import ApplicationRuntimeJournal
from app.application.tasks.runtime_snapshot import RUNTIME_SNAPSHOT
from app.application.tasks.runtime_tools import ApplicationRuntimeTools
from app.application.tasks.service import TaskService
from app.application.tasks.tools import TaskToolBindings
from app.observability.logger import DIAGNOSTIC_LOGGER_NAME, JsonRedactingFormatter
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
    tool_object,
    tool_reply,
)

_ANSWER = TypeAdapter(TaskAnswer)
_OBSERVATION = TypeAdapter(TaskObservation)
_MODEL_OBSERVATION = TypeAdapter(ModelObservation)


def _answer_feedback(request: ModelRequest) -> dict[str, object] | None:
    """从宿主核验结果读取当前成员的修正要求。"""
    for message in reversed(request.messages):
        if message.role is MessageRole.TOOL and message.tool_ref == "answer_feedback":
            try:
                value = json.loads(message.content_text)
            except ValueError:
                continue
            if isinstance(value, dict) and value.get("status") == "rejected":
                return value
    return None


def test_missing_required_document_cannot_be_delivered_as_verified() -> None:
    """父任务已收到必核原件缺失的回执，不能发布相反的完整性结论。"""
    async def scenario() -> None:
        question = "缺少维护明细表，请提供原件。"

        def respond(request: ModelRequest) -> ScriptResult:
            if request.trace_id != "task_test" or _answer_feedback(request):
                return task_ask_user_turn(TaskAskUser(question=question))
            if tool_reply(request, "agent.delegate") is None:
                return native_tool_turn(("agent.delegate", {"goal": "核查维护明细表", "role": "verifier"}))
            if tool_reply(request, "agent.wait") is None:
                child = tool_object(request, "agent.delegate")["job_ref"]
                assert isinstance(child, str)
                return native_tool_turn(("agent.wait", {"job_ref": child}))
            assert tool_object(request, "agent.wait")["status"] == "waiting_input"
            return task_answer_turns(TaskFinish(answer="维护明细表资料齐备。"))

        model = ScriptModel(*(respond for _ in range(8)))
        runner, store, _, _, run = await setup_run(model)
        run = run.model_copy(update={"goal": "核查《维护明细表》原件，缺少时请说明。"})
        store.runs[run.task_ref] = run
        outcome = await runner.run(run)
        assert outcome.state is TaskState.WAITING_INPUT and outcome.result is None

    asyncio.run(scenario())


def test_provider_call_ids_are_independent_across_members_and_rounds() -> None:
    """不同任务和新轮可复用提供方调用 ID，持久步骤及父锚点仍各自唯一。"""
    async def scenario() -> None:
        def shared_call(tool_ref: str, arguments: dict[str, object]) -> ModelTurn:
            return ModelTurn(message=ModelMessage(role=MessageRole.ASSISTANT, tool_calls=(ToolCall(
                call_ref="same_provider_id", tool_ref=tool_ref, arguments_json=json.dumps(arguments)),)))

        def respond(request: ModelRequest) -> ScriptResult:
            if request.trace_id != "task_test":
                if tool_reply(request, "knowledge.search") is None:
                    return shared_call("knowledge.search", {})
                return task_ask_user_turn(TaskAskUser(question="子任务需要确认资料范围。"))
            if (tool_reply(request, "task.ask_user") is not None
                    and tool_object(request, "task.ask_user").get("answer") == "甲方案"):
                if tool_reply(request, "knowledge.search") is None:
                    return shared_call("knowledge.search", {})
                return task_answer_turns(TaskFinish(answer="已读取甲方案资料。"))
            if tool_reply(request, "agent.delegate") is None:
                return shared_call("agent.delegate", {"role": "reader", "goal": "独立核查资料"})
            if tool_reply(request, "agent.wait") is None:
                child_ref = tool_object(request, "agent.delegate")["job_ref"]
                assert isinstance(child_ref, str)
                return native_tool_turn(("agent.wait", {"job_ref": child_ref}))
            assert tool_object(request, "agent.wait")["status"] == "waiting_input"
            return task_ask_user_turn(TaskAskUser(question="需要比较哪个方案？"))

        model = ScriptModel(*(respond for _ in range(7)))
        tool = Tool(source_result)
        runner, store, auth, clock, run = await setup_run(model, tool=tool)
        waiting = await runner.run(run)
        assert waiting.state is TaskState.WAITING_INPUT and waiting.question_step_ref is not None
        steps = store.journal[run.task_ref]
        assert len({step.step_ref for step in steps}) == len(steps)
        delegation, = (step for step in steps if step.kind == "delegation")
        child_read, = (step for step in steps if step.kind == "tool"
                       and json.loads(step.input_json)["tool_ref"] == "knowledge.search")
        assert child_read.parent_step_ref == delegation.step_ref
        assert child_read.step_ref != delegation.step_ref

        service = TaskService(store, runner, auth, clock=clock)
        try:
            await service.answer_input(
                OWNER, run.task_ref, expected_revision=waiting.revision, answer="甲方案",
                request_key="same_provider_id_answer", round_number=1,
                question_step_ref=waiting.question_step_ref,
            )
            result = await service.wait(OWNER, run.task_ref, timeout_seconds=1)
            assert result.state is TaskState.COMPLETED and result.round.number == 2 and tool.calls == 2
        finally:
            await service.aclose()
        steps = store.journal[run.task_ref]
        assert len({step.step_ref for step in steps}) == len(steps)
        root_read, = (step for step in steps if step.round_number == 2 and step.kind == "tool"
                      and json.loads(step.input_json)["tool_ref"] == "knowledge.search")
        assert root_read.parent_step_ref is None and root_read.step_ref != child_read.step_ref
        for step in (root_read, child_read):
            observation = _OBSERVATION.validate_json(step.result_json or "{}")
            assert observation.observation_ref == step.step_ref
        replies = [(request.trace_id, message.tool_ref) for request in model.requests for message in request.messages
                   if message.role is MessageRole.TOOL and message.tool_call_ref == "same_provider_id"]
        assert ("task_test", "agent.delegate") in replies and ("task_test", "knowledge.search") in replies
        assert any(reference.startswith("child_") and tool_ref == "knowledge.search"
                   for reference, tool_ref in replies)

    asyncio.run(scenario())


@pytest.mark.parametrize("tool_ref", ["agent.read", "agent.wait"])
@pytest.mark.parametrize("arguments", [{}, {"job_ref": "child_missing"}])
def test_invalid_child_read_returns_feedback_and_allows_correction(
    tool_ref: str, arguments: dict[str, str],
) -> None:
    """没有子任务时读、等均不可用；未开放的调用返回可纠正的拒绝，不中断根任务。"""
    async def scenario() -> None:
        model = ScriptModel(native_tool_turn((tool_ref, dict(arguments))),
                            native_assistant_turn("已停止读取无效引用。"))
        runner, store, _, _, run = await setup_run(model)
        result = await runner.run(run)
        assert result.state is TaskState.COMPLETED and result.result is not None
        assert result.result.text == "已停止读取无效引用。"
        assert tool_ref not in {tool.tool_ref for tool in model.requests[0].tools}
        observations = [json.loads(step.result_json) for step in store.journal[run.task_ref]
                        if step.kind == "tool" and step.result_json is not None]
        assert len(observations) == 1 and observations[0]["status"] == "rejected"
        assert observations[0]["text"] and tool_reply(model.requests[-1], tool_ref) == observations[0]["text"]
    asyncio.run(scenario())


@pytest.mark.parametrize("failure", ("validation_feedback", "context_capacity", "needs_input"))
@pytest.mark.parametrize("role", ("reader", "verifier"))
def test_local_child_outcomes_keep_root_claim_and_allow_followup(failure: str, role: str) -> None:
    """子任务验证反馈、上下文失败和追问都回到仍持有原 claim 的根模型。"""
    async def scenario(failure: str, role: str) -> None:
        child_validated: list[ModelRequest] = []
        root_private_history = "仅属于根任务的私有历史 marker"

        def validate_request(request: ModelRequest) -> None:
            if request.trace_id == "task_test":
                has_private_turn = any(root_private_history in message.content_text for message in request.messages)
                if _answer_feedback(request) is not None:
                    assert has_private_turn
                return
            assert request.trace_id.startswith("child_")
            child_validated.append(request)
            user_messages = [message.content_text for message in request.messages
                             if message.role is MessageRole.USER]
            assert user_messages[0] == f"角色：{role}\n目标：核对选定版本的发布日期"
            assert all(root_private_history not in message.content_text
                       and all(root_private_history not in call.arguments_json for call in message.tool_calls)
                       for message in request.messages)
            assert all(definition.tool_ref != "agent.delegate" for definition in request.tools)
            if failure == "context_capacity":
                raise ModelInputTooLarge("model_context_capacity_exhausted")

        def respond(request: ModelRequest) -> ScriptResult:
            """根任务收集委派状态与结果；子任务仅执行本角色的独立目标。"""
            if request.trace_id == "task_test":
                delegated = tool_reply(request, "agent.delegate")
                if delegated is None:
                    finish_feedback = _answer_feedback(request)
                    if finish_feedback is None:
                        return native_assistant_turn(root_private_history + "[^unknown]")
                    rejection = finish_feedback
                    assert rejection["status"] == "rejected" and rejection["category"] == "answer_declaration"
                    return native_tool_turn(("agent.delegate", {
                        "role": role, "goal": "核对选定版本的发布日期",
                    }))
                child_ref = tool_object(request, "agent.delegate")["job_ref"]
                assert isinstance(child_ref, str) and child_ref.startswith("child_")
                waited = tool_reply(request, "agent.wait")
                if waited is None:
                    return native_tool_turn(("agent.wait", {"job_ref": child_ref}))
                wait_result = tool_object(request, "agent.wait")
                expected_status = "failed" if failure == "context_capacity" else "waiting_input"
                assert wait_result["status"] == expected_status
                read = tool_reply(request, "agent.read")
                if read is None:
                    return native_tool_turn(("agent.read", {"job_ref": child_ref}))
                read_result = tool_object(request, "agent.read")
                assert read_result["status"] == expected_status
                if expected_status == "waiting_input":
                    child_outcome = read_result["result"]
                    assert isinstance(child_outcome, dict)
                    assert child_outcome["question"] == "缺少需要比较的版本。"
                else:
                    assert read_result["result"] is None
                    assert read_result["reason"] == "model_input_too_large"
                current = store.runs[run.task_ref]
                assert current.state is TaskState.RUNNING and current.claim_ref is not None
                assert current.round.number == 1 and current.question is None
                return task_ask_user_turn(TaskAskUser(question="请提供需要比较的两个版本。"))

            finish_feedback = _answer_feedback(request)
            if failure == "validation_feedback" and finish_feedback is None:
                return native_assistant_turn("尚未核实的子结论。[^unknown]")
            if failure == "validation_feedback":
                assert finish_feedback is not None
                rejection = finish_feedback
                assert rejection["status"] == "rejected" and rejection["category"] == "answer_declaration"
                assert "citation_unknown" in json.dumps(finish_feedback)
            return task_ask_user_turn(TaskAskUser(question="缺少需要比较的版本。"))

        model = ScriptModel(*(respond for _ in range(16)), request_validator=validate_request)
        runner, store, _, _, run = await setup_run(
            model, limits=RuntimeLimits(delegation_depth=1),
        )
        result = await asyncio.wait_for(runner.run(run), timeout=2)
        child_model_calls = {"validation_feedback": 2, "context_capacity": 0, "needs_input": 1}[failure]
        child_tool_calls = {"validation_feedback": 1, "context_capacity": 0, "needs_input": 1}[failure]
        expected_status = "failed" if failure == "context_capacity" else "waiting_input"
        assert result.state is TaskState.WAITING_INPUT and result.reason == "user_input"
        assert result.question == "请提供需要比较的两个版本。"
        assert result.round.delegation_tasks == 1
        assert result.round.model_calls == len(model.requests) == 5 + child_model_calls
        assert result.round.tool_calls == 4 + child_tool_calls
        assert len(child_validated) == max(1, child_model_calls)
        child_requests = [item for item in model.requests if item.trace_id.startswith("child_")]
        assert len(child_requests) == child_model_calls
        assert all(all(definition.tool_ref != "agent.delegate" for definition in item.tools)
                   for item in child_requests)
        wait_results = [tool_object(request, "agent.wait")["status"] for request in model.requests
                        if request.trace_id == "task_test" and tool_reply(request, "agent.wait") is not None]
        assert wait_results and expected_status in wait_results

    asyncio.run(scenario(failure, role))


def test_rejected_delegate_cannot_inject_source_scope_or_parent_observation() -> None:
    """核心拒绝委派参数中的来源/观察注入，不启动子任务或扩大父范围。"""
    async def scenario() -> None:
        def respond(request: ModelRequest) -> ScriptResult:
            rejection = tool_reply(request, "agent.delegate")
            if rejection is None:
                return native_tool_turn(("agent.delegate", {
                    "role": "reader", "goal": "读取资料",
                    "source_refs": ["outside"], "observation_refs": ["parent_observation"], "claims": [],
                }))
            assert "委派参数或深度不符合允许范围" in rejection
            return task_answer_turns(TaskFinish(answer="需要在已授权范围内重新确认资料。"))

        model = ScriptModel(respond, respond)
        runner, store, _, _, run = await setup_run(model)
        store.runs[run.task_ref] = run.model_copy(update={"source_scope": ("chosen",)})
        result = await runner.run(run)
        assert result.state is TaskState.COMPLETED and result.result is not None
        assert result.round.delegation_tasks == 0
        assert result.round.model_calls == len(model.requests) == 2
        assert result.round.tool_calls == 1
        assert all(request.trace_id == run.task_ref for request in model.requests)
        assert "委派参数或深度不符合允许范围" in (tool_reply(model.requests[-1], "agent.delegate") or "")
    asyncio.run(scenario())


@pytest.mark.parametrize("depth", [1, 2])
def test_reader_result_is_read_and_merged_with_original_citation(depth: int) -> None:
    """各层 wait/read 结果按原尝试回读，保留计算、原来源及多次读取累计的必要披露。"""
    async def scenario() -> None:
        observed_scopes: list[tuple[str, ...]] = []
        disclosures = tuple(f"来源 {index} 仅覆盖已发布版本。" for index in range(32)) + (
            "未发布内容不在本次核对范围。",)

        async def scoped_source(context: TaskToolContext) -> TaskObservation:
            assert context.source_scope == ("source1",)
            observed_scopes.append(context.source_scope)
            return replace(await source_result(context), calculations=(CalculationRecord(
                calculation_ref=context.step_ref, value="2", unit="", citation_ids=(CITATION.citation_id,),
            ),), required_disclosures=disclosures[:32] if len(observed_scopes) == 1 else disclosures[32:],
                artifacts=(DisplayArtifact(card_ref="card_delegated", title="核对结果", text="应用展示产物"),))

        def respond(request: ModelRequest) -> ScriptResult:
            if any(tool.tool_ref == "agent.delegate" for tool in request.tools):
                delegated = tool_reply(request, "agent.delegate")
                if delegated is None:
                    return native_tool_turn(("agent.delegate", {"role": "reader", "goal": "读取方案前置条件"}))
                child_ref = tool_object(request, "agent.delegate")["job_ref"]
                assert isinstance(child_ref, str)
                waited = tool_reply(request, "agent.wait")
                if waited is None:
                    return native_tool_turn(("agent.wait", {"job_ref": child_ref}))
                wait_result = tool_object(request, "agent.wait")
                assert wait_result["status"] == "completed"
                if tool_reply(request, "agent.read") is None:
                    return native_tool_turn(("agent.read", {"job_ref": child_ref}))
                read_result = tool_object(request, "agent.read")
                assert read_result["status"] == "completed" and read_result["result"] == wait_result["result"]
                observation_ref = read_result["call_attempt_ref"]
                assert isinstance(observation_ref, str)
                if tool_reply(request, "task.observe") is None:
                    return native_tool_turn(("task.observe", {"observation_ref": observation_ref,
                        "component": "text", "start": 0, "limit": 1000}))
                page = _MODEL_OBSERVATION.validate_json(tool_reply(request, "task.observe") or "null")
                assert page.status == "success" and page.view is not None
                assert page.view.original_observation_ref == observation_ref
                assert page.required_disclosures == disclosures
                answer_data = wait_result["result"]
                assert isinstance(answer_data, dict)
                child_answer = _ANSWER.validate_python(answer_data)
                assert child_answer.citations == (CITATION,)
                assert child_answer.text == "子任务发现方案前置条件数值为 2。[^1]"
                assert len(child_answer.calculations) == 1 and child_answer.calculations[0].value == "2"
                answer = ("综合后，方案实施前必须满足数值为 2 的前置条件。[^C1]"
                          if request.trace_id == "task_test" else "子任务发现方案前置条件数值为 2。[^C1]")
                return task_answer_turns(TaskFinish(answer=answer,
                    citation_ids=tuple(item.citation_id for item in child_answer.citations),
                    calculations=child_answer.calculations))

            searches = sum(message.role is MessageRole.TOOL and message.tool_ref == "knowledge.search"
                           for message in request.messages)
            if searches < 2:
                return native_tool_turn(("knowledge.search", {"query": f"方案前置条件 {searches + 1}"}))
            observation = _MODEL_OBSERVATION.validate_json(tool_reply(request, "knowledge.search") or "null")
            assert observation.status == "success"
            assert [(item.citation_id, item.quote) for item in observation.citations] == [
                (CITATION.citation_id, CITATION.quote)]
            return task_answer_turns(TaskFinish(answer="子任务发现方案前置条件数值为 2。[^C1]",
                citation_ids=tuple(item.citation_id for item in observation.citations),
                limitations=("该摘要省略了重复段落。",),
                calculations=tuple(TaskCalculation(calculation_ref=item.calculation_ref,
                    value=item.value, unit=item.unit) for item in observation.calculations)))

        model = ScriptModel(*(respond for _ in range(6 * depth + 4)))
        runner, store, _, _, run = await setup_run(model, tool=Tool(scoped_source),
            limits=RuntimeLimits(delegation_depth=depth))
        store.runs[run.task_ref] = run.model_copy(update={"source_scope": ("source1",)})
        result = await asyncio.wait_for(runner.run(run), timeout=2)
        assert result.state is TaskState.COMPLETED and result.result is not None
        assert result.result.citations == (CITATION,)
        assert len(result.result.calculations) == 1 and result.result.calculations[0].value == "2"
        assert result.result.limitations == disclosures
        assert [card["card_ref"] for card in result.result.cards] == ["card_delegated"]
        assert "前置条件" in result.result.text
        assert observed_scopes == [("source1",)] * 2
        assert result.round.model_calls == len(model.requests) == 6 * depth + 4
        assert result.round.tool_calls == 5 * depth + 3 and result.round.delegation_tasks == depth
        roots = [request for request in model.requests if request.trace_id == run.task_ref]
        children = [request for request in model.requests if request.trace_id.startswith("child_")]
        assert len(roots) == 6 and len({request.trace_id for request in children}) == depth
        leaf_ref = next(request.trace_id for request in children
                        if tool_reply(request, "knowledge.search") is not None)
        assert all(all(definition.tool_ref != "agent.delegate" for definition in request.tools)
                   for request in children if request.trace_id == leaf_ref)
        child_text = "\n".join(message.content_text for request in children for message in request.messages)
        assert "根任务私有历史" not in child_text
        assert "card_delegated" not in child_text and "应用展示产物" not in child_text
    asyncio.run(scenario())


def test_root_answer_excludes_unadopted_child_artifacts() -> None:
    """根答案只消费其已采用观察，不因子工具日志已完成就自动附带子卡片。"""
    async def scenario() -> None:
        runner, store, authorization, clock, run = await setup_run(ScriptModel())
        run = await store.claim(OWNER, run.task_ref, expected_revision=run.revision, claim_ref="claim",
                                now=clock(), lease_expires_at=run.round.deadline_at)
        observation = TaskObservation(tool_ref="knowledge.search", status="success", text="子结果",
            artifacts=(DisplayArtifact(card_ref="card_unadopted", title="子结果", text="尚未采用"),))
        child_step = TaskStep(task_ref=run.task_ref, round_number=run.round.number,
            sequence=1, step_ref="child_tool_1", parent_step_ref="delegate_1", kind="tool", state="completed",
            created_at=clock(), updated_at=clock(), input_json="{}",
            result_json=_OBSERVATION.dump_json(observation).decode())
        root = RuntimeJob(run.task_ref, run.goal, (ModelMessage(role=MessageRole.USER, content_text=run.goal),))
        decision = TaskFinish(answer="我未采用子任务结果。")
        model_step = TaskStep(task_ref=run.task_ref, round_number=run.round.number,
            sequence=2, step_ref="root_model", kind="model", state="completed",
            created_at=clock(), updated_at=clock(),
            input_json=TypeAdapter(ModelRequest).dump_json(ModelRequest(
                trace_id=root.job_ref, messages=root.messages)).decode(),
            result_json=TypeAdapter(ModelTurn).dump_json(native_assistant_turn(decision.answer)).decode())
        journal = ApplicationRuntimeJournal(store, run, (child_step, model_step), clock, catalog=runner.tools.catalog)
        business = ApplicationRuntimeTools(journal, runner.tools, authorization, None)
        result = await business.finalize(root, ModelMessage(role=MessageRole.ASSISTANT, content_text=decision.answer))
        assert result.outcome_json is not None
        assert _ANSWER.validate_json(result.outcome_json).cards == ()
    asyncio.run(scenario())


class _KnowledgeTool(Tool):
    """按实际操作策略登记知识能力，不以工具名称推断资料归属。"""

    @property
    def definition(self) -> ToolSpec:
        definition = super().definition
        return replace(definition, category="knowledge",
            operations=tuple(replace(operation, authorization="knowledge") for operation in definition.operations))


class _ExternalTool(Tool):
    """外部资料可以提供可引用来源，但不要求知识范围。"""

    @property
    def definition(self) -> ToolSpec:
        return replace(super().definition, tool_ref="external.search")


@pytest.mark.parametrize("case", (
    "plain", "external", "unused_knowledge", "child_knowledge", "root_knowledge",
    "cross_round", "large", "nested", "ordinary_failure", "blocked", "blocked_external",
))
def test_adopted_child_knowledge_failure_keeps_its_source_disclosure(
    case: str, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """真实采用链保留知识缺口；外部引用、未采用的子引用、跨轮及大结果均不丢失事实。"""
    async def scenario() -> None:
        external = replace(CITATION, citation_id="EXT", source_ref="external", source_version_ref="external_version")
        calls = 0

        async def knowledge(context: TaskToolContext) -> TaskObservation:
            nonlocal calls
            calls += 1
            if calls == 1 or case in {"blocked", "blocked_external"}:
                return TaskObservation(tool_ref="knowledge.search", status="unavailable", text="知识资料暂不可用。")
            return await source_result(context)

        async def external_source(context: TaskToolContext) -> TaskObservation:
            return TaskObservation(tool_ref="external.search", status="success", text="公开资料。",
                                   citations=(external,))

        needs_external = case in {"external", "unused_knowledge", "blocked_external"}
        child_reads_knowledge = case in {"unused_knowledge", "child_knowledge"}
        reader = "agent.read" if case == "external" else "agent.wait"

        def respond(request: ModelRequest) -> ScriptResult:
            root = request.trace_id == "task_test"
            intermediate = case == "nested" and any(tool.tool_ref == "agent.delegate" for tool in request.tools)
            if root or intermediate:
                continued = (tool_reply(request, "task.ask_user") is not None
                             and tool_object(request, "task.ask_user").get("answer") == "概念说明")
                if not continued:
                    if tool_reply(request, "agent.delegate") is None:
                        return native_tool_turn(("agent.delegate", {"role": "reader", "goal": "核查相关资料"}))
                    if tool_reply(request, reader) is None:
                        child_ref = tool_object(request, "agent.delegate")["job_ref"]
                        assert isinstance(child_ref, str)
                        return native_tool_turn((reader, {"job_ref": child_ref}))
                    receipt = tool_object(request, reader)
                    if case in {"blocked", "blocked_external"}:
                        assert receipt["status"] == "blocked" and receipt["result"] is None
                        if needs_external and tool_reply(request, "external.search") is None:
                            return native_tool_turn(("external.search", {}))
                    else:
                        assert receipt["status"] == "completed"
                        child_answer = _ANSWER.validate_python(receipt["result"])
                        expected = (CITATION,) if case == "child_knowledge" else (external,) if needs_external else ()
                        assert child_answer.citations == expected
                    if case == "cross_round":
                        return task_ask_user_turn(TaskAskUser(question="需要概念说明还是具体方案？"))
                    if case == "root_knowledge" and tool_reply(request, "knowledge.search") is None:
                        return native_tool_turn(("knowledge.search", {"query": "原始资料"}))
                references = (("C1",) if case in {"child_knowledge", "root_knowledge"}
                              else ("EXT",) if needs_external else ())
                return task_answer_turns(TaskFinish(answer="已综合说明。" + "".join(f"[^{ref}]" for ref in references),
                                                    citation_ids=references))
            reads = [message for message in request.messages
                     if message.role is MessageRole.TOOL and message.tool_ref == "knowledge.search"]
            if not reads or case in {"blocked", "blocked_external"} or (child_reads_knowledge and len(reads) == 1):
                return native_tool_turn(("knowledge.search", {"query": "原始资料"}))
            if needs_external and tool_reply(request, "external.search") is None:
                return native_tool_turn(("external.search", {}))
            references = ("EXT",) if needs_external else ("C1",) if case == "child_knowledge" else ()
            declared = ("C1", "EXT") if case == "unused_knowledge" else references
            body = "概念。" * 21330 if case == "large" else "子任务概念说明。"
            return task_answer_turns(TaskFinish(answer=body + "".join(f"[^{ref}]" for ref in references),
                                                citation_ids=declared))

        model = ScriptModel(*(respond for _ in range(20)))
        runner, store, authorization, clock, run = await setup_run(model,
            limits=RuntimeLimits(delegation_depth=2 if case == "nested" else 1))
        knowledge_tool = Tool(knowledge) if case == "ordinary_failure" else _KnowledgeTool(knowledge)
        runner.tools = TaskToolBindings((knowledge_tool, _ExternalTool(external_source)))
        metadata = {**run.metadata, "knowledge_scope": {}, "space_ref": "space"}
        run = run.model_copy(update={"metadata": metadata,
            "round": run.round.model_copy(update={"tool_catalog_json": runner.tools.capture(metadata)})})
        store.runs[run.task_ref] = run
        if reader == "agent.read":
            runner.model_semaphore = asyncio.Semaphore(2)
            completed = asyncio.Event()
            original_save, original_generate = store.save, model.generate_turn

            async def saved(changed: TaskRun, *, expected_revision: int, claim_ref: str | None,
                            step: TaskStep | None = None) -> TaskRun:
                result = await original_save(changed, expected_revision=expected_revision,
                                             claim_ref=claim_ref, step=step)
                if changed.runtime_state is not None and any(
                    job.parent_ref is not None and job.status is JobStatus.COMPLETED
                    for job in RUNTIME_SNAPSHOT.validate_json(changed.runtime_state).jobs
                ):
                    completed.set()
                return result

            async def generate(request: ModelRequest) -> ModelTurn:
                if request.trace_id == run.task_ref and tool_reply(request, "agent.delegate") is not None:
                    await completed.wait()
                return await original_generate(request)

            monkeypatch.setattr(store, "save", saved)
            monkeypatch.setattr(model, "generate_turn", generate)
        result = await asyncio.wait_for(runner.run(run), timeout=2)
        if case == "cross_round":
            assert result.state is TaskState.WAITING_INPUT and result.question_step_ref is not None
            service = TaskService(store, runner, authorization, clock=clock)
            try:
                await service.answer_input(OWNER, run.task_ref, expected_revision=result.revision,
                    answer="概念说明", request_key="continue_explanation", round_number=1,
                    question_step_ref=result.question_step_ref)
                result = await service.wait(OWNER, run.task_ref, timeout_seconds=1)
            finally:
                await service.aclose()
            assert result.round.number == 2
            assert result.runtime_state is not None
            assert len(RUNTIME_SNAPSHOT.validate_json(result.runtime_state).jobs) == 1
        assert result.result is not None
        if case == "blocked":
            assert result.state is TaskState.WAITING_INPUT and result.reason == "evidence_incomplete"
        else:
            assert result.state is TaskState.COMPLETED
        disclosed = case not in {"child_knowledge", "root_knowledge", "ordinary_failure"}
        assert result.result.limitations == (("本次回答未采用知识库资料。",) if disclosed else ())
        expected_citations = ((CITATION,) if case in {"child_knowledge", "root_knowledge"}
                              else (external,) if needs_external else ())
        assert result.result.citations == expected_citations
        if case == "ordinary_failure":
            assert all(json.loads(step.input_json)["tool_ref"] != "task.prepare_answer"
                       for step in store.journal[run.task_ref] if step.kind == "tool")
        if case == "large":
            read_step, = (step for step in store.journal[run.task_ref] if step.kind == "tool"
                          and json.loads(step.input_json)["tool_ref"] == "agent.wait")
            observation = _OBSERVATION.validate_json(read_step.result_json or "{}")
            assert result.runtime_state is not None
            root = RUNTIME_SNAPSHOT.validate_json(result.runtime_state).job(run.task_ref)
            original, = (msg.content_text for msg in root.messages if msg.tool_ref == "agent.wait")
            assert len(original) > OBSERVATION_TEXT_MAX_CHARS
            receipt = json.loads(original)
            assert receipt["call_attempt_ref"] == read_step.step_ref
            assert observation.text and receipt["result"]["outputs"][0]["markdown"] not in observation.text
            assert isinstance(observation.data["adopted_child_step_ref"], str)
        assert calls == (3 if case in {"blocked", "blocked_external"}
                         else 2 if child_reads_knowledge or case == "root_knowledge" else 1)

    asyncio.run(scenario())


@pytest.mark.parametrize("case", ("unadopted", "running", "business_receipt"))
def test_child_knowledge_failure_requires_an_actual_terminal_read(
    case: str, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """未读取与运行中子任务不污染父答案，业务数据中的相同收据字段也不能创建采用关系。"""
    async def scenario() -> None:
        failed, completed, hold_child = asyncio.Event(), asyncio.Event(), asyncio.Event()

        async def unavailable(context: TaskToolContext) -> TaskObservation:
            return TaskObservation(tool_ref="knowledge.search", status="unavailable", text="知识资料暂不可用。")

        async def business_receipt(context: TaskToolContext) -> TaskObservation:
            saved = store.runs[run.task_ref]
            assert saved.runtime_state is not None
            child, = (job for job in RUNTIME_SNAPSHOT.validate_json(saved.runtime_state).jobs if job.parent_ref)
            assert child.created_by_call_ref is not None and child.status is JobStatus.COMPLETED
            data = {"job_ref": child.job_ref, "status": "completed", "result": json.loads(child.outcome_json or "{}"),
                    "adopted_child_step_ref": child.created_by_call_ref + "_1"}
            return TaskObservation(tool_ref="external.search", status="success", text=json.dumps(data), data=data)

        def respond(request: ModelRequest) -> ScriptResult:
            if request.trace_id != "task_test":
                if tool_reply(request, "knowledge.search") is None:
                    return native_tool_turn(("knowledge.search", {}))
                return task_answer_turns(TaskFinish(answer="子任务概念说明。"))
            if tool_reply(request, "agent.delegate") is None:
                return native_tool_turn(("agent.delegate", {"role": "reader", "goal": "核查资料"}))
            if case == "running":
                if tool_reply(request, "agent.read") is None:
                    child_ref = tool_object(request, "agent.delegate")["job_ref"]
                    assert isinstance(child_ref, str)
                    return native_tool_turn(("agent.read", {"job_ref": child_ref}))
                receipt = tool_object(request, "agent.read")
                assert receipt["status"] == "running" and receipt["result"] is None
            if case == "business_receipt" and tool_reply(request, "external.search") is None:
                return native_tool_turn(("external.search", {}))
            return task_answer_turns(TaskFinish(answer="根任务概念说明。"))

        model = ScriptModel(*(respond for _ in range(12)))
        knowledge = _KnowledgeTool(unavailable)
        runner, store, _, _, run = await setup_run(model)
        runner.tools = TaskToolBindings((knowledge, _ExternalTool(business_receipt)))
        runner.model_semaphore = asyncio.Semaphore(2)
        run = run.model_copy(update={"metadata": {**run.metadata, "knowledge_scope": {}, "space_ref": "space"}})
        store.runs[run.task_ref] = run
        original_save, original_generate = store.save, model.generate_turn

        async def saved(changed: TaskRun, *, expected_revision: int, claim_ref: str | None,
                        step: TaskStep | None = None) -> TaskRun:
            result = await original_save(changed, expected_revision=expected_revision, claim_ref=claim_ref, step=step)
            if step is not None and step.kind == "tool" and step.state == "completed":
                observation = _OBSERVATION.validate_json(step.result_json or "{}")
                if observation.tool_ref == "knowledge.search" and observation.status == "unavailable":
                    failed.set()
            if changed.runtime_state is not None and any(
                job.parent_ref is not None and job.status is JobStatus.COMPLETED
                for job in RUNTIME_SNAPSHOT.validate_json(changed.runtime_state).jobs
            ):
                completed.set()
            return result

        async def generate(request: ModelRequest) -> ModelTurn:
            if request.trace_id == run.task_ref and tool_reply(request, "agent.delegate") is not None:
                await (failed if case == "running" else completed).wait()
            if case == "running" and request.trace_id != run.task_ref and tool_reply(request, "knowledge.search"):
                await hold_child.wait()
            return await original_generate(request)

        monkeypatch.setattr(store, "save", saved)
        monkeypatch.setattr(model, "generate_turn", generate)
        result = await asyncio.wait_for(runner.run(run), timeout=2)
        assert result.state is TaskState.COMPLETED and result.result is not None
        assert result.result.limitations == () and result.result.citations == ()
        assert knowledge.calls == 1 and failed.is_set()
        if case == "running":
            read_step, = (step for step in store.journal[run.task_ref] if step.kind == "tool"
                          and json.loads(step.input_json)["tool_ref"] == "agent.read")
            assert _OBSERVATION.validate_json(read_step.result_json or "{}").data == {}

    asyncio.run(scenario())


@pytest.mark.parametrize(("member", "failure", "expired", "diagnosed"), [
    pytest.param("root", RuntimeError("synthetic-sensitive-tool"), False, False, id="root_error"),
    pytest.param("child", RuntimeError("synthetic-sensitive-tool"), False, True, id="child_error"),
    pytest.param("child", ExceptionGroup("synthetic-sensitive-group", [RuntimeError("synthetic-sensitive-tool")]),
                 False, True, id="ordinary_group"),
    pytest.param("child", TaskAuthorizationUnavailable("synthetic-sensitive-authorization"),
                 False, False, id="authorization_unavailable"),
    pytest.param("child", TaskAuthorizationDenied("synthetic-sensitive-authorization"),
                 False, False, id="authorization_denied"),
    pytest.param("child", TaskConflict("synthetic-sensitive-claim"), False, False, id="claim_conflict"),
    pytest.param("child", TimeoutError("synthetic-sensitive-timeout"), False, True, id="internal_timeout"),
    pytest.param("child", TimeoutError("synthetic-sensitive-timeout"), True, False, id="round_deadline"),
    pytest.param("child", asyncio.CancelledError(), False, False, id="caller_cancelled"),
    pytest.param("child", BaseExceptionGroup("synthetic-sensitive-group", [
        RuntimeError("synthetic-sensitive-tool"), asyncio.CancelledError(), KeyboardInterrupt(), SystemExit(2),
    ]), False, False, id="control_group"),
    pytest.param("child", None, False, False, id="unavailable_result"),
])
def test_tool_failures_preserve_control_flow_and_child_diagnostics(
    member: str, failure: BaseException | None, expired: bool, diagnosed: bool,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """子任务意外失败保留安全定位；取消不记录授权失败，普通结果与异常保留计量和原控制流。"""
    caplog.set_level("INFO", logger=DIAGNOSTIC_LOGGER_NAME)

    async def scenario() -> None:
        entered = asyncio.Event()

        async def fail_tool(_context: TaskToolContext) -> TaskObservation:
            """在真实应用工具入口交付结果或原失败，取消场景由调用者中断在途等待。"""
            if isinstance(failure, asyncio.CancelledError):
                entered.set()
                await asyncio.Event().wait()
            if failure is not None:
                raise failure
            return TaskObservation(tool_ref="knowledge.search", status="unavailable", text="资料暂不可用。")

        tool = Tool(fail_tool)
        runner, store, authorization, clock, run = await setup_run(ScriptModel(), tool=tool)
        if expired:
            clock.now = run.round.deadline_at
        call = ToolCall(call_ref="provider_call", tool_ref="knowledge.search")
        child = member == "child"
        job = RuntimeJob("child_test" if child else run.task_ref, run.goal,
            (ModelMessage(role=MessageRole.USER, content_text=run.goal),
             ModelMessage(role=MessageRole.ASSISTANT, tool_calls=(call,))), initial_message_count=1,
            parent_ref=run.task_ref if child else None, created_by_call_ref="call_delegate" if child else None,
            depth=int(child), calls=(CallRecord(call, attempts=1, execution_ref="call_tool"),))
        journal = ApplicationRuntimeJournal(store, run, (), clock, catalog=runner.tools.catalog)
        business = ApplicationRuntimeTools(journal, runner.tools, authorization, None)
        if isinstance(failure, asyncio.CancelledError):
            running = asyncio.create_task(business.execute(job, call))
            await entered.wait()
            running.cancel()
            with pytest.raises(asyncio.CancelledError):
                await running
            assert running.cancelled()
        elif failure is not None:
            with pytest.raises(type(failure)) as propagated:
                await business.execute(job, call)
            assert propagated.value is failure
        else:
            result = await business.execute(job, call)
            assert _OBSERVATION.validate_json(result.record_json).status == "unavailable"
        assert tool.calls == 1

    asyncio.run(scenario())
    measurements = [json.loads(JsonRedactingFormatter().format(record)) for record in caplog.records
                    if record.name == DIAGNOSTIC_LOGGER_NAME
                    and getattr(record, "event_name", None) == "task.authorization"]
    expected_measurements = ([] if failure is not None and not isinstance(failure, Exception)
                             else [("completed" if failure is None else "failed", "execution_tool")])
    assert [(row["status"], row["context"]["phase"]) for row in measurements] == expected_measurements
    records = [record for record in caplog.records if record.name == DIAGNOSTIC_LOGGER_NAME
               and getattr(record, "event_name", None) == "internal.failure"]
    assert len(records) == int(diagnosed)
    assert "synthetic-sensitive" not in caplog.text
    if records:
        line = JsonRedactingFormatter().format(records[0])
        record = json.loads(line)
        assert record["operation_id"] == "task.child.child_test" and record["trace_id"] == "trace_test"
        assert record["context"] == {"failure_stage": "unhandled"}
        assert record["exception"]["message"] == "exception_details_withheld"
        assert json.loads(record["exception"]["traceback"])["causes"][0]["function"] == "fail_tool"
        assert "synthetic-sensitive" not in line
        assert validate_application_retained_logs_v1(
            service_code="backend", stdout=line + "\n", stderr="").record_count == 1


def test_cancelled_child_tool_cannot_publish_late_result() -> None:
    """用户取消父任务后，正在运行的委派工具不得发布观察或推进到答案。"""
    async def scenario() -> None:
        entered, release = asyncio.Event(), asyncio.Event()

        async def slow_source(context: TaskToolContext) -> TaskObservation:
            entered.set()
            await release.wait()
            return await source_result(context)

        def respond(request: ModelRequest) -> ScriptResult:
            if request.trace_id == "task_test":
                delegated = tool_reply(request, "agent.delegate")
                if delegated is None:
                    return native_tool_turn(("agent.delegate", {"role": "reader", "goal": "读取方案前置条件"}))
                child_ref = tool_object(request, "agent.delegate")["job_ref"]
                assert isinstance(child_ref, str)
                return native_tool_turn(("agent.wait", {"job_ref": child_ref}))
            if tool_reply(request, "knowledge.search") is None:
                return native_tool_turn(("knowledge.search", {"query": "方案前置条件"}))
            return task_answer_turns(TaskFinish(answer="子任务不得在取消后继续完成。"))

        model = ScriptModel(*(respond for _ in range(8)))
        runner, store, _, clock, run = await setup_run(model, tool=Tool(slow_source),
            limits=RuntimeLimits(delegation_depth=1))
        store.runs[run.task_ref] = run.model_copy(update={"source_scope": ("source1",)})
        worker = asyncio.create_task(runner.run(run))
        try:
            await asyncio.wait_for(entered.wait(), timeout=2)
            current = await store.get(OWNER, run.task_ref)
            assert current.state is TaskState.RUNNING and current.claim_ref is not None
            assert current.round.model_calls == 3 and current.round.tool_calls == 3
            await store.control(OWNER, run.task_ref, expected_revision=current.revision, action="cancel", now=clock())
        finally:
            release.set()
        result = await asyncio.wait_for(worker, timeout=2)
        assert result.state is TaskState.CANCELLED and result.result is None
        assert result.round.model_calls == len(model.requests) == 3
        assert result.round.tool_calls == 3 and result.round.delegation_tasks == 1
        assert not any(call.tool_ref == "task.prepare_answer" for request in model.requests
                       for message in request.messages for call in message.tool_calls)
        search_steps = [step for step in store.journal[run.task_ref]
                        if step.kind == "tool" and step.input_json
                        and json.loads(step.input_json).get("tool_ref") == "knowledge.search"]
        assert len(search_steps) == 1
        assert search_steps[0].state != "completed" and search_steps[0].result_json is None
        assert not any(step.result_json and "甲方案有前置条件" in step.result_json
                       for step in store.journal[run.task_ref])
    asyncio.run(scenario())
