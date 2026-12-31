"""用户原句、重写及实际可读文档的同一组可复核约束。"""

import json
from dataclasses import replace

import pytest
from pydantic import JsonValue

from agent_contracts.runtime.model_configuration import TaskModelBinding
from agent_contracts.runtime.native_model import ModelRequest, ModelTurn, StructuredModelRequest
from agent_contracts.tasks.models import TaskFinish
from agent_contracts.tasks.outputs import DocumentCount, DocumentOutput, DocumentPlan
from agent_runtime.state import RuntimeLimits
from app.application.answers.document_requirements import DocumentSections, confirm_count_scope, document_count_issue
from app.application.tasks.answer_validation import validate_task_answer
from app.application.tasks.exports import export_output
from app.application.tasks.models import TaskRun, TaskState
from app.application.tasks.service import TaskService
from app.policies.markdown_output import document_paragraphs
from tests.unit.tasks.support import OWNER, ScriptModel, native_assistant_turn, native_tool_turn, setup_run, tool_object

_GOAL = "写成晨间简报，分两节。每一节分为 2 个自然段。"
_RAW = "# 晨间简报\n\n## 近况\n\n已核对。\n仍在开放。\n\n下周复核。\n\n## 安排\n\n按序登记。"
_FINAL = _RAW + "\n\n等待通知。"
_RULE = DocumentCount(kind="paragraphs_per_section", value=2, source="分为 2 个自然段")
_PLAN = DocumentPlan(title="晨间简报", headings=("近况", "安排"),
                     counts=(DocumentCount(kind="sections", value=2, source="分两节"), _RULE))


@pytest.mark.parametrize("clause", ["每节两段", "每一节分为 2 个自然段", "two paragraphs (２)", "一节写二段"])
def test_count_comes_from_the_selected_user_span_only(clause: str) -> None:
    rule = replace(_RULE, source=clause)
    plan = replace(_PLAN, counts=(rule,))
    assert document_count_issue(plan, (clause,), _FINAL) is None
    issue = document_count_issue(plan, (clause,), _RAW)
    assert issue and issue.code == "document_count_mismatch" and "第 2 节" in issue.message
    assert document_count_issue(plan, ("在别的地方写 2。",), _FINAL)


@pytest.mark.parametrize(("text", "source"), [
    ("应有十二节", "二节"), ("12 段", "2 段"), ("2.5 处", "2"), ("二十节", "二"),
])
def test_cannot_cut_a_smaller_count_from_another_literal(text: str, source: str) -> None:
    issue = document_count_issue(replace(_PLAN, counts=(replace(_RULE, source=source),)), (text,))
    assert issue and issue.code == "document_count_unbound"


@pytest.mark.parametrize("source", ["每节约两页", "每段 2 分钟", "2", "两节", "two sentences (２)", "2 words"])
def test_same_value_in_another_dimension_cannot_set_a_hard_paragraph_count(source: str) -> None:
    """不按数字猜单位。尚未受理的无据声明退回智能体，不把它当作用户要求。"""
    plan = replace(_PLAN, counts=(replace(_RULE, source=source),))
    issue = document_count_issue(plan, (source,))
    assert issue and issue.code == "document_count_unbound"


@pytest.mark.anyio
async def test_final_structure_ignores_markdown_noise_and_honors_one_section_override() -> None:
    noisy = (_RAW + "\n\n### 附图\n\n- 一项\n\n> 转述\n\n~~~\n代码\n~~~\n\n![图示](a.png)\n\n"
             "`代码`\n\n[^1]: 说明")
    assert document_paragraphs(noisy) == (3, (("近况", 2), ("安排", 1)))
    for invalid in (noisy.split("[^")[0], "# 晨间简报\n\n## 近况\n\n## 安排", _RAW.split("## 安排")[0]):
        value, issues = await validate_task_answer(TaskFinish(answer=invalid, document=_PLAN),
            observations=(), is_root=True, user_statements=(_GOAL,))
        assert not value and issues[0].code == "document_count_mismatch"
    change = "安排只写一段"
    amended = DocumentCount(kind="paragraphs", value=1, source=change, heading="安排")
    plan = replace(_PLAN, counts=(*_PLAN.counts, amended))
    value, issues = await validate_task_answer(TaskFinish(answer=_RAW, document=plan),
        observations=(), is_root=True, user_statements=(_GOAL, change))
    assert value and not issues
    assert isinstance(value.outputs[0], DocumentOutput) and value.outputs[0].markdown == _RAW
    assert document_count_issue(plan, (_GOAL,), _RAW)
    assert document_count_issue(plan, (_GOAL, change), _FINAL)


def _prepare(*, keep: bool = True, total: int = 0) -> ModelTurn:
    entries: list[JsonValue] = [{"kind": "sections", "value": 2, "source": "分两节"}]
    if keep:
        entries.append({"kind": "paragraphs_per_section", "value": 2, "source": _RULE.source})
    if total:
        entries.append({"kind": "paragraphs", "value": total, "source": f"全文 {total} 段"})
    return native_tool_turn(("task.prepare_document", {"document": {
        "title": "晨间简报", "headings": ["近况", "安排"], "counts": entries,
    }}))


def test_layout_accepts_only_explicit_sections_and_single_paragraphs() -> None:
    """不猜缺失的标题、顺序和归属。标题按字面转义，已声明的层级不能扁平化。"""
    for headings in (("一",), ("甲", "甲"), ("## 甲", "### 乙")):
        assert DocumentSections.from_plan(replace(_PLAN, headings=headings)) is None
    layout = DocumentSections.from_plan(replace(_PLAN, headings=(_PLAN.title, "## 近况", "安排")))
    assert layout and layout == DocumentSections.from_plan(_PLAN)
    for raw in ('["一","二"]', '{"s1":["一"]}', '{"s1":[],"s1":["一"],"s2":[]}',
                '{"s1":["## 多出的标题"],"s2":["乙"]}', '{"s1":["甲"],"s2":["乙"],"s3":["丙"]}',
                '{"s1":["甲\\n\\n乙"],"s2":[]}', '{"s1":[1],"s2":["乙"]}'):
        with pytest.raises(ValueError):
            layout.render(raw)
    literal = replace(_PLAN, title="*早报*", headings=("A[B]", "C#"))
    layout = DocumentSections.from_plan(literal)
    assert layout
    body = layout.render('{"s2":["三","四"],"s1":["一","二"]}')
    assert body.startswith(r"# \*早报\*") and document_paragraphs(body) == (4, (("A[B]", 2), ("C#", 2)))


@pytest.mark.anyio
@pytest.mark.parametrize("mode", ["structured", "repair", "markdown", "absent"])
async def test_agent_assigns_paragraphs_and_download_uses_only_validated_markdown(mode: str) -> None:
    """按能力选择一种交稿格式，复核实际下载文件，局部补写只作用于已排版的原稿。"""
    body = "# 晨间简报\n\n## 近况\n\n核对完成。\n\n继续开放。\n\n## 安排\n\n按序登记。\n\n等待通知。"
    data = {"s2": ["按序登记。", "等待通知。"], "s1": ["核对完成。", "继续开放。"]}
    if mode == "repair":
        data["s2"].pop()
    binding = TaskModelBinding("text", "provider", "settings", "resource", 60, 0, tools=True,
                               structured_output=mode != "markdown")

    def write(request: ModelRequest) -> ModelTurn:
        if mode == "markdown":
            assert not isinstance(request, StructuredModelRequest)
            return native_assistant_turn(body)
        assert isinstance(request, StructuredModelRequest) and not request.tools
        schema = json.loads(request.response_schema_json)
        assert schema["required"] == ["s1", "s2"] and not schema["additionalProperties"]
        assert schema["properties"]["s2"]["minItems"] == schema["properties"]["s2"]["maxItems"] == 2
        return native_assistant_turn(json.dumps({"s2": data["s2"]} if mode == "absent" else data, ensure_ascii=False))

    def correct(request: ModelRequest) -> ModelTurn:
        receipt = tool_object(request, "answer_feedback")
        assert receipt["document_revision"] and "document_count_mismatch" in str(receipt)
        return native_assistant_turn(json.dumps({"draft_ref": receipt["draft_ref"], "edits": [
            {"line": 11, "before": "按序登记。", "after": "按序登记。\n\n等待通知。"}]}, ensure_ascii=False))

    model = ScriptModel(_prepare(), write, correct)
    limits = RuntimeLimits(model_calls=2 if mode == "absent" else 3)
    runner, store, _, _, admitted = await setup_run(model, limits=limits)
    run = store._save_run(admitted.model_copy(update={"goal": _GOAL, "model_binding": binding}))
    result = await runner.run(run)
    if mode == "absent":
        assert result.state is not TaskState.COMPLETED and not result.result
        return
    assert result.state is TaskState.COMPLETED and result.result
    output, = result.result.outputs
    assert isinstance(output, DocumentOutput) and output.markdown == body
    assert export_output(output, result.result, "md").content == body.encode()
    assert len(model.requests) == (3 if mode == "repair" else 2)


@pytest.mark.anyio
async def test_wrong_dimension_is_returned_to_the_author_before_any_user_confirmation() -> None:
    """无据的数量声明没有被受理，也不要求用户批准模型误读的范围。"""
    bad = native_tool_turn(("task.prepare_document", {"document": {
        "title": _PLAN.title, "headings": list(_PLAN.headings), "counts": [
            {"kind": "paragraphs_per_section", "value": 2, "source": _RULE.source},
            {"kind": "paragraphs", "value": 12, "source": "每次讨论约 12 分钟"},
        ],
    }}))

    def revise(request: ModelRequest) -> ModelTurn:
        receipt = tool_object(request, "task.prepare_document")
        assert "document_count_unbound" in str(receipt)
        return _prepare()

    model = ScriptModel(bad, revise, native_assistant_turn(_FINAL))
    runner, store, _, _, admitted = await setup_run(model)
    result = await runner.run(store._save_run(admitted.model_copy(update={"goal": _GOAL + "每次讨论约 12 分钟。"})))
    assert result.state is TaskState.COMPLETED and result.result and not result.question
    assert result.round.number == 1 and len(model.requests) == 3


@pytest.mark.anyio
async def test_missing_dimension_is_returned_before_first_draft() -> None:
    """即使结构数字相同，也不能用主节数量覆盖正文的段数。"""
    def review(request: ModelRequest) -> ModelTurn:
        receipt = tool_object(request, "task.prepare_document")
        assert "document_count_unaddressed" in str(receipt)
        return _prepare()

    model = ScriptModel(_prepare(keep=False), review, native_assistant_turn(_FINAL))
    runner, store, _, _, run = await setup_run(model)
    final = await runner.run(store._save_run(run.model_copy(update={"goal": _GOAL})))
    assert final.state is TaskState.COMPLETED and final.result and not final.question
    assert len(model.requests) == 3 and final.round.number == 1
    file, = final.result.outputs
    assert isinstance(file, DocumentOutput) and file.markdown == _FINAL


@pytest.mark.anyio
async def test_unresolved_dimension_is_not_invented_or_silently_waived() -> None:
    """原文出现的节段数也可能指背景材料。仅用户能确认未决范围。"""
    model = ScriptModel(*(_prepare(keep=False) for _ in range(3)), native_assistant_turn(_RAW))
    previous = {"task_ref": "previous", "round_number": 1, "output_ref": "prior"}
    runner, store, auth, clock, admitted = await setup_run(model)
    run = store._save_run(admitted.model_copy(update={
        "goal": "写成晨间简报，分两节。来稿有 9 段。", "request_key": "chat:request",
        "metadata": {**admitted.metadata, "conversation_id": "chat", "user_message_id": "request",
                     "history": [{"role": "assistant", "text": "已归档。", "documents": [
                         {"kind": "document_reference", "source": previous, "output_ref": "prior", "title": "旧稿"}]}]},
    }))
    store.message_order[run.task_ref] = 0
    answer = await runner.run(run)
    assert answer.state is TaskState.WAITING_INPUT and not answer.result
    assert answer.question and "段数" in answer.question and "9 段" not in answer.question
    assert len(answer.question_options) == 2 and len(model.requests) == 2
    assert "reuse_document" in str(model.requests[0].tools)
    assert "reuse_document" not in str(model.requests[1].tools)
    service = TaskService(store, runner, auth, clock=clock)
    try:
        await service.answer_input(OWNER, run.task_ref, expected_revision=answer.revision, answer="",
            request_key="confirm_scope", round_number=answer.round.number,
            question_step_ref=answer.question_step_ref, selected_option_id=answer.question_options[1].option_id)
        done = await service.wait(OWNER, run.task_ref, timeout_seconds=2)
        assert done.state is TaskState.COMPLETED and done.result
        output, = done.result.outputs
        assert isinstance(output, DocumentOutput) and output.markdown == _RAW
    finally:
        await service.aclose()


@pytest.mark.anyio
async def test_omitted_scope_cannot_be_bypassed_by_replaying_the_draft_as_chat() -> None:
    model = ScriptModel(_prepare(keep=False), native_assistant_turn(_RAW), native_assistant_turn(_RAW))
    runner, store, _, _, run = await setup_run(model, limits=RuntimeLimits(model_calls=3))
    done = await runner.run(store._save_run(run.model_copy(update={"goal": _GOAL})))
    assert done.state is not TaskState.COMPLETED and not done.result
    assert "document_count_scope" in str(model.requests[-1].messages)


def test_background_count_cannot_remove_a_separate_clause() -> None:
    """只排除原文中的完整背景分句，其他分句里的同值要求仍要核对。"""
    from app.application.answers.document_requirements import unaddressed_counts

    plan = replace(_PLAN, counts=())
    statements = ("来稿有 9 段，全文写 9 段。",)
    for background in ("来稿有 9 段", "9 段", "原稿分成九段"):
        assert unaddressed_counts(plan, statements, (background,)) == "段数"


@pytest.mark.anyio
@pytest.mark.parametrize("background", ["来稿有 9 段", "比较三段线路"])
async def test_background_count_is_not_an_output_requirement(background: str) -> None:
    """智能体标明原话中的背景，服务端不再把材料的数量当成输出限制。"""
    declaration = native_tool_turn(("task.prepare_document", {
        "document": {"title": "晨间简报", "headings": ["近况", "安排"], "counts": []},
        "background_counts": [background],
    }))
    model = ScriptModel(declaration, native_assistant_turn(_RAW))
    runner, store, _, _, admitted = await setup_run(model, limits=RuntimeLimits(model_calls=2))
    goal = f"{background}。写成晨间简报，分两节。"
    final = await runner.run(store._save_run(admitted.model_copy(update={"goal": goal})))
    assert final.state is TaskState.COMPLETED and final.result and not final.question
    assert isinstance(final.result.outputs[0], DocumentOutput) and final.result.outputs[0].markdown == _RAW
    assert len(model.requests) == 2


@pytest.mark.anyio
async def test_non_structural_numbers_do_not_require_a_decision() -> None:
    model = ScriptModel(_prepare(keep=False), native_assistant_turn(_RAW))
    runner, store, _, _, admitted = await setup_run(model)
    goal = "晨间简报分两节。约 90 字，列出 3 月的工作。"
    final = await runner.run(store._save_run(admitted.model_copy(update={"goal": goal})))
    assert final.state is TaskState.COMPLETED and not final.question and len(model.requests) == 2


@pytest.mark.anyio
async def test_agent_cannot_remove_an_accepted_count_to_make_draft_pass() -> None:
    model = ScriptModel(_prepare(), native_assistant_turn(_RAW), _prepare(keep=False), native_assistant_turn(_RAW))
    runner, store, _, _, admitted = await setup_run(model, limits=RuntimeLimits(model_calls=4))
    run = store._save_run(admitted.model_copy(update={"goal": _GOAL}))
    result = await runner.run(run)
    assert result.state is not TaskState.COMPLETED and not result.result
    assert any("document_requirement_lost" in str(request.messages) for request in model.requests)


@pytest.mark.anyio
@pytest.mark.parametrize("accept", [True, False])
async def test_changing_a_count_after_interruption_needs_the_real_users_decision(accept: bool) -> None:
    model = ScriptModel(_prepare(), native_assistant_turn(_RAW), _prepare(keep=False),
                        _prepare(keep=not accept), native_assistant_turn(_RAW if accept else _FINAL))
    runner, store, auth, clock, admitted = await setup_run(model, limits=RuntimeLimits(model_calls=2))
    run = store._save_run(admitted.model_copy(update={
        "goal": _GOAL, "request_key": "chat:request",
        "metadata": {**admitted.metadata, "conversation_id": "chat", "user_message_id": "request"},
    }))
    store.message_order[run.task_ref] = 0
    paused = await runner.run(run)
    assert paused.state is TaskState.WAITING_INPUT
    service = TaskService(store, runner, auth, clock=clock)

    async def respond(waiting: TaskRun, text: str = "", option: str | None = None) -> TaskRun:
        revision = waiting.revision if waiting.question_step_ref else None
        await service.answer_input(OWNER, run.task_ref, expected_revision=revision, answer=text,
            request_key=f"layout_answer_{waiting.round.number}", round_number=waiting.round.number,
            question_step_ref=waiting.question_step_ref, selected_option_id=option)
        return await service.wait(OWNER, run.task_ref, timeout_seconds=2)

    try:
        prompt = await respond(paused, "现在不用限定每一节的段数。")
        assert prompt.state is TaskState.WAITING_INPUT and prompt.question
        assert len(prompt.question_options) == 2 and "每节 2 段" in prompt.question
        result = await respond(prompt, option=prompt.question_options[int(accept)].option_id)
        assert result.state is TaskState.COMPLETED and result.result
        output, = result.result.outputs
        assert isinstance(output, DocumentOutput) and output.markdown == (_RAW if accept else _FINAL)
    finally:
        await service.aclose()


def test_whole_count_and_local_exceptions_are_checked_before_writing() -> None:
    total = DocumentCount(kind="paragraphs", value=3, source="全文 3 段")
    goal = (_GOAL + total.source,)
    plan = replace(_PLAN, counts=(*_PLAN.counts, total))
    error = document_count_issue(plan, goal)
    assert error and error.code == "document_count_conflict"
    special = DocumentCount(kind="paragraphs", value=1, source="只写一段", heading="安排")
    overridden = replace(plan, counts=(*plan.counts, special))
    assert document_count_issue(overridden, (*goal, special.source), _RAW) is None
    assert not confirm_count_scope(overridden)
    assert not confirm_count_scope(_PLAN)
    smaller = replace(total, value=1, source="全文 1 段")
    # 可以有仅含表格的章节。没有逐节声明时也不能把较小总量直接当成每节篇幅。
    assert confirm_count_scope(replace(_PLAN, counts=(_PLAN.counts[0], smaller)))
    assert not confirm_count_scope(replace(_PLAN, counts=(_PLAN.counts[0], total)))
    assert confirm_count_scope(replace(_PLAN, counts=(_RULE, total)))


@pytest.mark.anyio
@pytest.mark.parametrize("revision", ["confirm", "decline", "drop_confirmed", "reuse_confirmed"])
async def test_unclear_paragraph_scope_is_decided_by_the_user_before_a_draft(revision: str) -> None:
    body = _FINAL.replace("## 近况", "本期导语。\n\n## 近况")
    old: dict[str, JsonValue] = {"task_ref": "task_previous", "round_number": 1, "output_ref": "old"}
    reuse = native_tool_turn(("task.prepare_document", {"reuse_document": old}))
    model = ScriptModel(_prepare(total=5),
                        reuse if revision == "reuse_confirmed" else _prepare(total=5 if revision == "confirm" else 0),
                        native_assistant_turn(body if revision == "confirm" else _FINAL))
    runner, store, auth, clock, admitted = await setup_run(model, limits=RuntimeLimits(model_calls=2))
    run = store._save_run(admitted.model_copy(update={
        "goal": _GOAL + "全文 5 段。", "request_key": "chat:request",
        "metadata": {**admitted.metadata, "conversation_id": "chat", "user_message_id": "request",
                     "history": [{"role": "assistant", "text": "已生成上一期。", "documents": [
                         {"kind": "document_reference", "source": old, "output_ref": "old", "title": "往期简报"}]}]},
    }))
    store.message_order[run.task_ref] = 0
    paused = await runner.run(run)
    assert paused.state is TaskState.WAITING_INPUT and paused.question and not paused.result
    assert "全文 5 段" in paused.question and len(model.requests) == 1
    service = TaskService(store, runner, auth, clock=clock)
    try:
        await service.answer_input(OWNER, run.task_ref, expected_revision=paused.revision, answer="",
            request_key="paragraph_scope", round_number=paused.round.number,
            question_step_ref=paused.question_step_ref,
            selected_option_id=paused.question_options[int(revision != "decline")].option_id)
        result = await service.wait(OWNER, run.task_ref, timeout_seconds=2)
        if revision in {"drop_confirmed", "reuse_confirmed"}:
            assert result.state is not TaskState.COMPLETED and not result.result
            assert "reuse_document" not in str(model.requests[1].tools)
            error = "document_count_scope" if revision == "drop_confirmed" else "document_selection_invalid"
            assert error in str(model.requests[-1].messages)
        else:
            assert result.state is TaskState.COMPLETED and result.result
            output, = result.result.outputs
            assert isinstance(output, DocumentOutput) and output.markdown == (body if revision == "confirm" else _FINAL)
    finally:
        await service.aclose()
