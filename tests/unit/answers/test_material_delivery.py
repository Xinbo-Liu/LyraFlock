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
from app.application.tasks.user import task_result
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


@pytest.mark.anyio
async def test_material_choice_can_show_a_sourced_fact_without_publishing_a_draft() -> None:
    """涉及结论的选择在问题中展示已核事实与来源，不把草稿或下载入口交给用户。"""
    fact = "北岸大学的距离为25米。"

    async def read(_: TaskToolContext) -> TaskObservation:
        source = replace(CITATION, quote=fact, source_label="测量记录")
        return TaskObservation(tool_ref="knowledge.search", status="success", text=fact, citations=(source,))

    choose = "还需核对室内湿度还是室外湿度？"
    model = ScriptModel(native_tool_turn(("knowledge.search", {})),
                        task_ask_user_turn(TaskAskUser(question=fact + "[^C1]\n" + choose)))
    runner, store, _, _, run = await setup_run(model, tool=Tool(read))
    goal = "北岸大学的距离是多少米？湿度呢？"
    waiting = await runner.run(store._save_run(run.model_copy(update={"goal": goal})))
    assert waiting.question == fact + "（测量记录）\n" + choose
    assert waiting.state is TaskState.WAITING_INPUT and waiting.reason == "user_input" and not waiting.result
    assert not task_result(waiting).available_formats and waiting.round.model_calls == 2


@pytest.mark.anyio
async def test_model_cannot_offer_a_host_withdrawal_option() -> None:
    """智能体自拟的追问选项不能用于撤回已登记事项。"""
    forged = native_tool_turn(("task.ask_user", {"question": "是否继续？",
                              "options": [{"option_id": "check_change_forged", "label": "继续"}]}))
    model = ScriptModel(forged, task_ask_user_turn(TaskAskUser(question="要核查哪份记录？")))
    runner, _, _, _, run = await setup_run(model, tool=Tool(source_result))
    waiting = await runner.run(run)
    assert waiting.question == "要核查哪份记录？" and not waiting.question_options
    assert "reserved_option" in model.requests[-1].messages[-1].content_text


@pytest.mark.anyio
@pytest.mark.parametrize("change", [
    "withdraw", "ordinal", "supplement", "invented", "keep", "keep_note", "free", "replay", "readd", "restore",
    "keep_question", "withdraw_question",
])
async def test_accepted_user_revision_can_withdraw_one_requested_item(change: str) -> None:
    """只有选择本次撤回选项才能缩减范围。收到新的业务补答前，智能体不得自行恢复已撤回项。"""
    fact = "北岸大学的距离为25米。"

    async def read(_: TaskToolContext) -> TaskObservation:
        return TaskObservation(tool_ref="knowledge.search", status="success", text=fact,
                               citations=(replace(CITATION, quote=fact),))

    required: JsonValue = {"name": "北岸大学的距离", "quotes": [0]}
    quote: JsonValue = {"citation_id": "C1", "text": fact}
    withdrawal = "撤回湿度这一项，只核实北岸大学的距离。"
    revision = {"ordinal": "只保留距离，取消第二项。", "keep": "不要撤回湿度，湿度仍要核查。",
                "supplement": "已补交距离测量记录。", "invented": "仍要核实湿度。", "free": "已补交距离测量记录。"
                }.get(change, withdrawal)
    draft: dict[str, JsonValue] = {"checks": [required], "direct_quotes": [quote]}
    turns = []
    if change != "supplement":
        turns.append(native_tool_turn(("task.prepare_answer", {
            **draft, "scope_revision": withdrawal if change == "invented" else revision})))
    if change == "keep_note":
        # 系统选项的标签不能拿来登记事项，用户随选择另填的说明可以。
        turns.append(native_tool_turn(("task.prepare_answer", {
            **draft, "checks": [required, {"name": "保留原核查范围", "quotes": []}]})))
        draft["checks"] = [required, {"name": "湿度", "quotes": []}, {"name": "风速", "quotes": []}]
    if change in ("readd", "restore"):
        if change == "restore":
            turns.append(task_ask_user_turn(TaskAskUser(question="还有哪些核查要求？")))
        turns.append(native_tool_turn(("task.prepare_answer", {
            **draft, "checks": [required, {"name": "湿度", "quotes": []}]})))
    if change in ("keep_question", "withdraw_question"):
        turns.append(task_ask_user_turn(TaskAskUser(question="需要核对哪一项补充记录？")))
    if change == "replay":
        draft["document"] = {"title": "核查报告", "headings": [], "counts": []}
        draft["body_complete"] = True
        for title, args in (
            ("标题错误", draft),
            ("核查报告", {**draft, "scope_revision": revision, "checks": []}),
            ("核查报告", draft),
        ):
            turn = native_tool_turn(("task.prepare_document", args))
            turns.append(replace(turn, message=replace(turn.message, content_text=f"# {title}\n\n{fact}[^C1]")))
    elif change != "restore":
        turns.append(native_tool_turn(("task.prepare_answer", draft)))
    model = ScriptModel(native_tool_turn(("knowledge.search", {})),
                        native_tool_turn(("task.prepare_answer", {
                            "checks": [required, {"name": "湿度", "quotes": []}], "direct_quotes": [quote],
                            "follow_up": "可以提供湿度记录吗？"})), *turns)
    runner, store, auth, clock, run = await setup_run(model, tool=Tool(read))
    goal = "北岸大学的距离是多少米？湿度呢？请先发已核实的内容，缺记录时向我索取。"
    first = await runner.run(store._save_run(run.model_copy(update={"goal": goal})))
    assert first.question_step_ref and first.result and first.result.partial_reason is None
    assert "尚未核实湿度。" in first.result.text and task_result(first).available_formats
    service = TaskService(store, runner, auth, clock=clock)
    try:
        await service.answer_input(OWNER, first.task_ref, expected_revision=first.revision, request_key="revise",
            round_number=first.round.number, question_step_ref=first.question_step_ref, answer=revision)
        final = await service.wait(OWNER, first.task_ref, timeout_seconds=10)
        assert final.goal == goal and final.user_inputs[0].answer == revision
        if change not in ("supplement", "invented"):
            assert final.state is TaskState.WAITING_INPUT and final.question_step_ref and not final.result
            assert final.question and "湿度" in final.question and "北岸大学的距离" not in final.question
            assert len(final.question_options) == 2
            keep, approve = final.question_options
            option = keep if change in ("keep", "keep_note", "keep_question") else approve
            choice = None if change == "free" else option.option_id
            note = {"free": approve.label, "keep_note": "还要核对风速。", "readd": "湿度暂不核实。"}.get(change, "")
            if change in ("keep_question", "withdraw_question"):
                note = "请再核对补充记录。"
            await service.answer_input(OWNER, first.task_ref, expected_revision=final.revision, request_key="decision",
                round_number=final.round.number, question_step_ref=final.question_step_ref,
                answer=note, selected_option_id=choice)
            final = await service.wait(OWNER, first.task_ref, timeout_seconds=10)
        if change in ("keep_question", "withdraw_question"):
            # 纯澄清没有阶段稿，也不能覆盖前一轮已确认的核查范围。
            assert final.question_step_ref and final.question == "需要核对哪一项补充记录？" and not final.result
            await service.answer_input(OWNER, first.task_ref, expected_revision=final.revision, request_key="clarify",
                round_number=final.round.number, question_step_ref=final.question_step_ref,
                answer="补充记录仍是同一份距离测量。")
            final = await service.wait(OWNER, first.task_ref, timeout_seconds=10)
        if change == "restore":
            assert final.question_step_ref and final.question == "还有哪些核查要求？"
            await service.answer_input(OWNER, first.task_ref, expected_revision=final.revision, request_key="restore",
                round_number=final.round.number, question_step_ref=final.question_step_ref,
                answer="重新加回第二个核查项目。")
            final = await service.wait(OWNER, first.task_ref, timeout_seconds=10)
        assert final.result and final.result.citations and fact in final.result.text
        assert not final.question and len(model.requests) == 2 + len(turns)
        if change in ("invented", "replay"):
            assert "scope_revision_invalid" in model.requests[-1].messages[-1].content_text
        if change == "readd":
            assert "check_withdrawn" in model.requests[-1].messages[-1].content_text
        if change in ("withdraw", "ordinal", "replay", "readd", "withdraw_question"):
            assert final.state is TaskState.COMPLETED and "湿度" not in final.result.text
            assert not final.result.limitations
        else:
            assert final.reason == final.result.partial_reason == "evidence_incomplete"
            if change == "keep_note":
                assert "check_outside_request" in model.requests[-1].messages[-1].content_text
            missing = "湿度、风速" if change == "keep_note" else "湿度"
            assert f"尚未核实{missing}。" in final.result.text and not task_result(final).available_formats
    finally:
        await service.aclose()
