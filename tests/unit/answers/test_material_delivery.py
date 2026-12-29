"""以受信补答和完整读取回执交付阶段成果，不根据话术强制索件。"""

from dataclasses import replace

import pytest
from pydantic import JsonValue

from agent_contracts.runtime.native_model import ModelTurn
from agent_contracts.tasks.models import (
    SourceCitation,
    TaskAskUser,
    TaskObservation,
)
from app.application.tasks.errors import TaskAuthorizationDenied
from app.application.tasks.models import TaskState
from app.application.tasks.ports import TaskToolContext
from app.application.tasks.service import TaskService
from tests.unit.tasks.support import (
    CITATION,
    OWNER,
    ScriptModel,
    Tool,
    native_assistant_turn,
    native_tool_turn,
    setup_run,
    source_result,
    task_ask_user_turn,
)


@pytest.mark.anyio
@pytest.mark.parametrize("revoke", (False, True))
async def test_verified_intermediate_answer_waits_for_input_and_reauthorizes(revoke: bool) -> None:
    previous = replace(CITATION, quote="泵组温度为35摄氏度。")
    delivered = replace(CITATION, citation_id="handover", source_ref="handover", quote="交接单已签字。")

    async def search(_: TaskToolContext) -> TaskObservation:
        current = previous if tool.calls == 1 else delivered
        return TaskObservation(tool_ref="knowledge.search", status="success", text="已检索", citations=(current,))

    def report(*sources: SourceCitation) -> ModelTurn:
        items: dict[str, JsonValue] = {
            "checks": [{"name": "泵组温度", "quotes": [0]},
                       {"name": "交接单", "quotes": [1] if len(sources) > 1 else []}],
            "citation_ids": [c.citation_id for c in sources], "calculations": [],
            "direct_quotes": [{"citation_id": c.citation_id, "text": c.quote} for c in sources],
        }
        if len(sources) == 1:
            items["follow_up"] = "能提供交接单吗？"
        return native_tool_turn(("task.prepare_answer", items))

    tool = Tool(search)
    model = ScriptModel(native_tool_turn(("knowledge.search", {})), report(previous),
                        native_tool_turn(("knowledge.search", {})), report(previous, delivered))
    runner, store, auth, clock, _ = await setup_run(model, tool=tool)
    service = TaskService(store, runner, auth, clock=clock)
    try:
        run = await service.submit(OWNER, request_key="handover", goal="请核查泵组温度及交接单。",
                                   metadata={"trace_id": "trace_test"})
        await service.wait(OWNER, run.task_ref, timeout_seconds=10)
        first = await service.get(OWNER, run.task_ref)
        assert first.state is TaskState.WAITING_INPUT and first.question_step_ref and first.result
        assert first.question == "能提供交接单吗？"
        assert [q.text for q in first.result.direct_quotes] == [previous.quote]
        assert tool.calls == 1 and len(model.requests) == 2
        auth.allowed = not revoke
        if revoke:
            with pytest.raises(TaskAuthorizationDenied):
                await service.get(OWNER, run.task_ref)
            assert tool.calls == 1 and len(model.requests) == 2
            return
        await service.answer_input(OWNER, run.task_ref, expected_revision=first.revision, request_key="received",
            round_number=first.round.number, question_step_ref=first.question_step_ref, answer="交接单已补交。")
        await service.wait(OWNER, run.task_ref, timeout_seconds=10)
        final = await service.get(OWNER, run.task_ref)
        assert final.state is TaskState.COMPLETED and final.result and tool.calls == 2
        assert [q.text for q in final.result.direct_quotes] == [previous.quote, delivered.quote]
        assert not final.result.limitations
    finally:
        await service.aclose()


@pytest.mark.anyio
@pytest.mark.parametrize("chosen", ("ask", "gap"))
async def test_agent_decides_when_to_ask_without_an_implicit_read(chosen: str) -> None:
    goal = "请核验泵组运转状态。"
    if chosen == "ask":
        reply = task_ask_user_turn(TaskAskUser(question="选择哪条记录？"))
    else:
        reply = native_assistant_turn("尚未核实泵组运转状态。")
    model = ScriptModel(reply)
    tool = Tool(source_result)
    runner, store, _, _, run = await setup_run(model, tool=tool)
    result = await runner.run(store._save_run(run.model_copy(update={"goal": goal})))
    assert not tool.calls and len(model.requests) == 1
    if chosen == "ask":
        assert result.state is TaskState.WAITING_INPUT and result.question == "选择哪条记录？"
    else:
        assert result.result and not result.result.citations
        assert result.result.text == "尚未核实泵组运转状态。"
        assert not result.result.direct_quotes
