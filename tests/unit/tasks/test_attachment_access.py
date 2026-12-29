"""首读权限在真实任务入口和补答事务之间传递，模型不能替用户批准。"""

import json
from datetime import timedelta

import pytest
from pydantic import JsonValue

from agent_contracts.tasks.models import TaskAskUser, TaskObservation, TaskQuestionOption
from app.application.tasks.attachment_access import ATTACHMENT_DECISION, reading_question
from app.application.tasks.attachment_tool import attachment_tool_spec
from app.application.tasks.calculator import CalculatorTool
from app.application.tasks.errors import TaskConflict
from app.application.tasks.inputs import input_materials
from app.application.tasks.models import TaskState
from app.application.tasks.ports import TaskToolContext
from app.application.tasks.service import TaskService
from app.application.tasks.tools import TaskToolBindings
from tests.unit.tasks.support import OWNER, ScriptModel, native_tool_turn, setup_run, task_ask_user_turn

_FILES = ("01940000-0000-7000-8000-000000000017", "01940000-0000-7000-8000-000000000018")


def _metadata(key: str) -> dict[str, JsonValue]:
    return {"trace_id": "trace_test", "conversation_id": "conversation", key: list(_FILES),
            "attachment_catalog": [{"attachment_ref": ref, "filename": f"资料{i}.txt",
                                    "available": True, "media_type": "text/plain"}
                                   for i, ref in enumerate(_FILES)],
            "attachment_digests": {ref: str(i) * 64 for i, ref in enumerate(_FILES)}}


class _Reader:
    definition = attachment_tool_spec()

    def __init__(self) -> None:
        self.calls: list[str] = []

    async def execute(self, arguments: dict[str, JsonValue], context: TaskToolContext) -> TaskObservation:
        ref = arguments["attachment_ref"]
        assert isinstance(ref, str)
        assert context.attachments.approved == (ref,) and not context.attachments.candidates
        assert context.origin.identity is None and context.execution_identity is None
        assert not context.plugin_tools and context.knowledge_scope is None
        self.calls.append(ref)
        return TaskObservation(tool_ref="attachment.read", status="success", text="读取已授权的资料。")


@pytest.mark.anyio
@pytest.mark.parametrize("goal", ["上次上传的两份文件，合计多少？先征得我同意再查看附件。",
                                  "上次上传的两份文件，共计多少？先征得我同意再查看附件。"])
async def test_first_action_comes_from_the_model(goal: str) -> None:
    """等义输入都不能凭文件数量或算式词形在初始消息中注入工具请求。"""
    ask = TaskAskUser(question="可以使用哪些资料？")
    model = ScriptModel(task_ask_user_turn(ask))
    runner, store, _, _, run = await setup_run(model)
    reader = _Reader()
    runner.tools = TaskToolBindings((reader, CalculatorTool()))
    result = await runner.run(store._save_run(run.model_copy(update={
        "goal": goal, "metadata": _metadata("recent_attachment_refs")})))
    assert result.question == ask.question and not reader.calls
    assert not any(m.tool_ref == "attachment.read" for m in model.requests[0].messages)


@pytest.mark.anyio
@pytest.mark.parametrize("source", ["recent_attachment_refs", "offered_attachment_refs"])
@pytest.mark.parametrize("mode", ["one", "deny", "text"])
async def test_only_confirmed_files_reach_reader(source: str, mode: str) -> None:
    """主动读件先暂停，只有宿主选项可以缩小并授予本次范围。重放不触发第二次读取。"""
    read = native_tool_turn(("attachment.read", {"attachment_ref": _FILES[0]}))
    ask = task_ask_user_turn(TaskAskUser(question="请说明下一步。"))
    model = ScriptModel(read, *([read] if mode == "one" else []), ask)
    runner, store, auth, clock, run = await setup_run(model)
    reader = _Reader()
    runner.tools = TaskToolBindings((reader,))
    waiting = await runner.run(store._save_run(run.model_copy(update={"metadata": _metadata(source)})))
    assert waiting.state is TaskState.WAITING_INPUT and waiting.question_step_ref and not reader.calls
    decision, = [json.loads(step.result_json) for step in store.journal[run.task_ref]
                 if step.kind == "tool" and step.result_json]
    assert decision["status"] == "rejected"
    assert decision["data"] == {"reason_code": "attachment_confirmation_required"}
    options = waiting.question_options
    assert all(item.option_id.startswith(ATTACHMENT_DECISION) for item in options)
    selected = {"one": options[1].option_id, "deny": options[-1].option_id, "text": None}[mode]
    service = TaskService(store, runner, auth, clock=clock)
    try:
        for _ in range(2):
            receipt = await service.answer_input(OWNER, waiting.task_ref, expected_revision=waiting.revision,
                answer="同意" if mode == "text" else "", request_key="same_reply", round_number=1,
                question_step_ref=waiting.question_step_ref, selected_option_id=selected)
            assert receipt.accepted_round_number == 2
            result = await service.wait(OWNER, waiting.task_ref, timeout_seconds=2)
        assert reader.calls == ([_FILES[0]] if mode == "one" else [])
        assert result.metadata.get("attachment_refs", []) == reader.calls
        assert _FILES[1] not in str(result.metadata["attachment_catalog"])
        assert not any(_FILES[1] in msg.content_text for msg in model.requests[-1].messages)
    finally:
        await service.aclose()


@pytest.mark.anyio
async def test_selection_scope_change_and_forged_approval() -> None:
    """换版、变更责任主体、超时、附加修订或伪造同名选项都无法打开原件。"""
    rogue = TaskQuestionOption(option_id=ATTACHMENT_DECISION + "all", label="允许")
    model = ScriptModel(task_ask_user_turn(TaskAskUser(question="是否读取？", options=(rogue,))),
                        task_ask_user_turn(TaskAskUser(question="请说明目标。")))
    runner, store, _, clock, run = await setup_run(model)
    runner.tools = TaskToolBindings((_Reader(),))
    run = store._save_run(run.model_copy(update={"metadata": _metadata("recent_attachment_refs")}))
    result = await runner.run(run)
    assert not result.question_options and result.question == "请说明目标。"
    prompt = reading_question(run, _FILES[0])
    assert prompt
    opt = prompt.options[0]
    bound = run.model_copy(update={"question_options": prompt.options})
    for different in (bound.model_copy(update={"owner": OWNER.model_copy(update={"principal_id": "other"})}),
                      bound.model_copy(update={"task_ref": "other"}),
                      bound.model_copy(update={"metadata": {**bound.metadata, "attachment_digests":
                          {_FILES[0]: "a" * 64, _FILES[1]: "b" * 64}}})):
        with pytest.raises(TaskConflict):
            input_materials(different.metadata, (), run=different, selected=opt.option_id,
                            answer=opt.label, now=clock())
    for now, text in ((run.round.deadline_at + timedelta(seconds=1), opt.label), (clock(), opt.label + "取消")):
        with pytest.raises(TaskConflict):
            input_materials(run.metadata, (), run=bound, selected=opt.option_id, answer=text, now=now)
    new = input_materials(run.metadata, ("third",), run=run, selected=None, answer="补充", now=clock())
    assert new["offered_attachment_refs"] == ["third"] and "attachment_refs" not in new


@pytest.mark.anyio
async def test_confirmed_read_expires_on_next_amendment() -> None:
    """补充说明会收回正文许可，原有候选不能借机混入已确认的清单。"""
    _, _, _, clock, run = await setup_run(ScriptModel())
    metadata = _metadata("recent_attachment_refs")
    metadata["offered_attachment_refs"] = [_FILES[1]]
    run = run.model_copy(update={"metadata": metadata})
    assert reading_question(run, _FILES[0]) is None
    question = reading_question(run, _FILES[1])
    assert question is not None
    choice = question.options[0]
    approved = input_materials(metadata, (), run=run.model_copy(update={"question_options": question.options}),
                               selected=choice.option_id, answer=choice.label, now=clock())
    assert approved["attachment_refs"] == [_FILES[1]]
    assert approved["attachment_digests"] == {_FILES[1]: "1" * 64}
    resumed = run.model_copy(update={"metadata": approved, "round": run.round.model_copy(update={"number": 2})})
    pending = input_materials(approved, (), run=resumed, selected=None, answer="再核验一次", now=clock())
    assert "attachment_refs" not in pending and "recent_attachment_refs" not in pending
    assert pending["offered_attachment_refs"] == [_FILES[1]]
    assert pending["attachment_reset_round"] == 3
    assert resumed.metadata["attachment_refs"] == [_FILES[1]]
