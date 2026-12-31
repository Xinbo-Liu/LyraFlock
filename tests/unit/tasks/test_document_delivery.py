"""核验文档生成、标题与源码、原件选取和文件引用位置。"""

import asyncio
import json
from dataclasses import asdict, replace
from unittest.mock import Mock, patch

import pytest
from pydantic import JsonValue

from agent_contracts.runtime.native_model import ModelRequest, ModelTurn, StructuredModelRequest
from agent_contracts.runtime.tool_catalog import ToolSpec
from agent_contracts.tasks.models import (
    PUBLIC_ANSWER_TEXT_MAX_CHARS,
    AnswerCheck,
    SourceCitation,
    TaskAnswer,
    TaskDirectQuote,
    TaskFinish,
    TaskObservation,
)
from agent_contracts.tasks.outputs import (
    DocumentOutput,
    DocumentPlan,
    DocumentReference,
    MessageOutput,
    OutputAddress,
    markdown_output,
)
from agent_runtime.state import RuntimeLimits
from app.application.agents.defaults import INITIAL_AGENTS
from app.application.agents.policy import AgentPolicy
from app.application.answers.attachment_claims import unread_attachment_names, unread_attachment_reference
from app.application.answers.evidence import AnswerEvidence
from app.application.answers.policy import AnswerPolicy
from app.application.tasks.answer_validation import validate_task_answer
from app.application.tasks.attachment_tool import AttachmentTool
from app.application.tasks.errors import TaskConflict
from app.application.tasks.exports import export_output
from app.application.tasks.models import TaskState
from app.application.tasks.ports import TaskToolContext
from app.application.tasks.service import TaskService
from app.application.tasks.tools import TaskToolBindings
from app.application.tasks.user import task_result
from app.policies.markdown_output import document_outline_mismatch, markdown_projection
from app.schemas.agents import AgentChoice
from business_workbench.citations import present_task_result
from knowledge_base.application.agent_tools.tools import knowledge_tool_spec
from tests.unit.tasks.support import (
    CITATION,
    OWNER,
    ScriptModel,
    Tool,
    native_assistant_turn,
    native_tool_turn,
    setup_run,
    source_binding,
    tool_object,
)


@pytest.mark.anyio
@pytest.mark.parametrize("branch", [False, True])
@pytest.mark.parametrize("delivery", ["chat", "file", "limited_tool", "limited_model"])
async def test_agent_document_intent_and_budget(branch: bool, delivery: str) -> None:
    """文件能力首轮可见。用户只需正文时即使选了报告智能体也不自动生成文件。"""
    target = "task.prepare_document"
    expand = "task.list_tools"
    policy = AgentPolicy.bind(AgentChoice(agent_id="report", version=1), INITIAL_AGENTS["report"])
    content = "请在银杏厅参加活动，编号 RY9723。"
    goal = "改写成一句通知，保留编号。活动 RY9723 在银杏厅。"
    if delivery == "chat":
        model = ScriptModel(native_assistant_turn(content))
    else:
        goal += "保存为独立文件。"
        content = "# 活动通知\n\n" + content
        declaration = native_tool_turn((target, {"document": {"title": "活动通知", "counts": [], "headings": []},
                                                "citation_ids": [], "direct_quotes": [], "calculations": []}))
        model = ScriptModel(declaration, native_assistant_turn(content))
    limits = RuntimeLimits(model_calls=2 if delivery == "limited_model" else 3,
                           tool_calls=1 if delivery == "limited_tool" else 2)
    runner, store, _, _, run = await setup_run(model, limits=limits)
    metadata = {**run.metadata, "agent": policy.model_dump(mode="json")}
    if branch:
        metadata["collaboration"] = {
            "branch": {"group_ref": "group_" + "a" * 32, "key": "write", "attempt": 1},
            "adopted": [], "lineage": [],
        }
    admitted = run.model_copy(update={"metadata": metadata, "goal": goal})
    store.runs[run.task_ref] = admitted
    done = await runner.run(admitted)
    assert done.result and done.state == TaskState.COMPLETED
    output, = done.result.outputs
    assert isinstance(output, MessageOutput if delivery == "chat" else DocumentOutput) and output.markdown == content
    first = model.requests[0]
    assert "原文中的编号" in first.messages[0].content_text
    tools = {tool.tool_ref for tool in first.tools}
    assert "task.ask_user" in tools
    assert target in tools and expand not in tools
    assert any("单独调用 task.ask_user" in m.content_text and "等待补答" in m.content_text
               for m in first.messages if m.role.value != "user")
    assert not any("task.prepare_document" in message.content_text for message in first.messages
                   if message.role.value == "user")
    assert done.round.tool_calls == (0 if delivery == "chat" else 1)


@pytest.mark.anyio
@pytest.mark.parametrize(("placement", "field"), [
    ("body_complete", "document"), ("evidence", "document"), ("other", "document"), ("message", "$"),
])
async def test_document_field_placement_rejects_then_guides_a_valid_retry(placement: str, field: str) -> None:
    """允许按公开的层级纠正文档声明，拒绝未知字段并避免在反馈中回显字段名及其值。"""
    plan: dict[str, JsonValue] = {"title": "活动通知", "counts": [], "headings": []}
    arrays: dict[str, JsonValue] = {"citation_ids": [], "direct_quotes": [], "calculations": []}
    bad: dict[str, JsonValue] = {**arrays, "document": plan}
    if placement == "body_complete":
        plan["body_complete"] = True
    elif placement == "evidence":
        plan.update(arrays)
        bad = {"document": plan}
    elif placement == "message":
        bad["message"] = "不可回显的值"
    else:
        plan["不可回显的字段名"] = "不可回显的值"
    valid: dict[str, JsonValue] = {**arrays, "document": {"title": "活动通知", "counts": [], "headings": []}}
    target = "task.prepare_document"
    body = "# 活动通知\n\n活动在银杏厅举行。"
    model = ScriptModel(native_tool_turn((target, bad)), native_tool_turn((target, valid)), native_assistant_turn(body))
    runner, _, _, _, admitted = await setup_run(model)
    run = await runner.run(admitted)
    assert run.result and (run.round.tool_calls, run.round.model_calls) == (2, 3)
    doc, = run.result.outputs
    assert isinstance(doc, DocumentOutput) and doc.markdown == body
    feedback = tool_object(model.requests[1], target)
    assert feedback["category"] == "parameters" and "不可回显" not in str(feedback)
    issues = feedback["issues"]
    assert isinstance(issues, list)
    item, = [v for v in issues if v["field"] == field]
    assert item["code"] == "parameter_invalid"
    names = (*arrays, "body_complete", "顶层", "title", "headings", "message")
    assert all(name in item.get("message", "") for name in names)
    if placement == "evidence":
        assert {v["field"] for v in issues} == {"document"}


@pytest.mark.anyio
@pytest.mark.parametrize("misplaced", [True, False])
async def test_document_field_placement_limits_retry_and_preserves_nested_privacy(misplaced: bool) -> None:
    """连续三次相同的无效声明须暂停，独立证据条目的错误只反馈到它自己的公开位置。"""
    plan: dict[str, JsonValue] = {"title": "活动通知", "counts": [], "headings": []}
    args: dict[str, JsonValue] = {"document": plan, "citation_ids": [], "direct_quotes": [], "calculations": []}
    if misplaced:
        plan["body_complete"] = False
    else:
        args["direct_quotes"] = [{"text": "原文", "citation_id": "C1", "非公开名称": "非公开信息"}]
    name = "task.prepare_document"
    model = ScriptModel(*(native_tool_turn((name, args)) for _ in range(3)))
    runner, store, _, _, admitted = await setup_run(model)
    run = await runner.run(admitted)
    assert run.state is TaskState.WAITING_INPUT and run.reason == "repeated_invalid_output" and run.result is None
    assert run.round.model_calls == len(model.requests) == 3
    feedback = tool_object(model.requests[2], name)
    assert "非公开" not in str(feedback) and feedback["category"] == "parameters"
    if not misplaced:
        spec, = (tool for tool in model.requests[2].tools if tool.tool_ref == name)
        assert "direct_quotes" not in json.loads(spec.parameters_json)["properties"]
        assert feedback["issues"] == [{"code": "parameter_invalid"}]
        receipts = [json.loads(step.result_json)["data"]["output_rejection"] for step in store.journal[run.task_ref]
                    if step.kind == "tool" and step.result_json]
        assert [r["consecutive_count"] for r in receipts] == [1, 2, 3]
        assert all(r["issues"] == [{"code": "parameter_invalid", "field": "direct_quotes.0"}] for r in receipts)


def test_document_body_keeps_fences_and_trailing_whitespace() -> None:
    asyncio.run(_generate_document())


async def _generate_document() -> None:
    body = "# 市场报告\n\n## 四象限\n\n### 3.5 批量试算\n\n```text\n    图 | 表  \n```\n"
    # 原生工具轮可能只有文档声明。完整性以实际收到的正文为准。
    model = ScriptModel(native_tool_turn(("task.prepare_document", {"citation_ids": [], "direct_quotes": [],
        "calculations": [], "body_complete": True,
        "document": {"title": "市场报告", "counts": [], "headings": ["# 市场报告", "## 四象限", "3.5 批量试算"]}})),
        native_assistant_turn(body))
    runner, _, _, _, admitted = await setup_run(model)
    run = await runner.run(admitted)
    assert run.result is not None
    document, = run.result.outputs
    assert isinstance(document, DocumentOutput) and document.markdown == body
    assert not run.result.limitations
    assert run.round.model_calls == 2 and run.round.tool_calls == 1


def test_document_outline_compares_visible_text_and_explicit_heading_levels() -> None:
    body = ("# C# 入门\n\n## **编译环境** ##\n\n### #标签\n\n> ## 引文标题\n\n"
            "```md\n## 代码标题\n```")
    for headings in (("C# 入门", "编译环境", "#标签"), ("# C# 入门", "## 编译环境", "### #标签")):
        assert document_outline_mismatch(body, "C# 入门", headings) is None
    setext = "C# 入门\n=======\n\n## \\# 说明"
    assert document_outline_mismatch(setext, "C# 入门", ("# C# 入门", r"## \# 说明")) is None
    for expected, index in ((("### 编译环境",), 0), (("### #标签", "## 编译环境"), 1),
                            (("## 引文标题",), 0), (("## 代码标题",), 0)):
        assert document_outline_mismatch(body, "C# 入门", expected) == ("headings", index)


@pytest.mark.anyio
@pytest.mark.parametrize("headings", [[], ["## 输入"]])
async def test_free_outline_delivers_proposed_values_and_enums_in_the_first_draft(headings: list[str]) -> None:
    body = ("# 试算需求\n\n## 响应目标\n\n- 建议交互请求在 2 s 内返回。\n\n## 输入\n\n"
            "| 字段 | 候选值 |\n|---|---|\n| 期限 | O/N、7D、14D |\n| 比例 | 如 0.95 表示 95% |")
    turn = native_tool_turn(("task.prepare_document",
        {"document": {"title": "试算需求", "counts": [], "headings": list(headings)},
        "citation_ids": [], "direct_quotes": [], "calculations": [], "body_complete": True}))
    model = ScriptModel(replace(turn, message=replace(turn.message, content_text=body)))
    runner, store, _, _, admitted = await setup_run(model)
    run = await runner.run(store._save_run(admitted.model_copy(update={"goal": "请起草试算需求文档。"})))
    assert run.result and (run.round.model_calls, run.round.tool_calls) == (1, 1)
    document, = run.result.outputs
    assert isinstance(document, DocumentOutput) and document.markdown == body
    assert not run.result.limitations and export_output(document, run.result, "md").content.decode() == body


@pytest.mark.anyio
@pytest.mark.parametrize(("body", "field", "index"), [
    ("# 试算说明\n\n## 范围\n\n## 验收标准", "document.title", None),
    ("# 试算需求\n\n## 范围\n\n## 验收标准（摘要）", "document.headings", 1),
    ("# 试算需求\n\n## 验收标准\n\n## 范围", "document.headings", 1),
    ("# 试算需求\n\n## 范围\n\n### 验收标准", "document.headings", 1),
    ("# 试算需求\n\n**范围**：本次试算\n\n## 验收标准", "document.headings", 0),
])
async def test_outline_feedback_identifies_the_declared_constraint(body: str, field: str, index: int | None) -> None:
    plan = DocumentPlan(title="试算需求", headings=("范围", "## 验收标准"))
    answer, issues = await validate_task_answer(TaskFinish(answer=body, document=plan), observations=(), is_root=True)
    assert answer is None
    issue, = issues
    assert (issue.code, issue.field, issue.index) == ("document_headings_missing", field, index)
    if index is not None:
        assert "## " in issue.message and "加粗" in issue.message and "验收标准" not in issue.message


@pytest.mark.anyio
@pytest.mark.parametrize("rewrite", [True, False])
async def test_retry_uses_the_effective_document_and_not_the_stage(rewrite: bool) -> None:
    """准备后的正文与反馈轮的同稿不算进展。实际改动过的正文仍可继续修正。"""
    title = "参观须知"
    draft = "# 参观须知\n\n请携带入场券。"
    improved = "# 参观须知\n\n请携带入场券和耳机。"
    final = "# 参观须知\n\n## 入场\n\n请携带入场券和耳机。"
    model = ScriptModel(
        native_tool_turn(("task.prepare_document", {"document": {
            "title": title, "headings": ["## 入场"], "counts": [],
        }})),
        native_assistant_turn(draft),
        native_assistant_turn(improved if rewrite else draft),
        native_assistant_turn(final),
    )
    runner, store, _, _, admitted = await setup_run(model)
    task = store._save_run(admitted.model_copy(update={"goal": "写参观须知文件，包含入场一节。"}))
    done = await runner.run(task)
    if rewrite:
        assert done.result and done.state is TaskState.COMPLETED
        result, = done.result.outputs
        assert isinstance(result, DocumentOutput) and result.markdown == final
        assert len(model.requests) == 4
    else:
        assert done.state is TaskState.WAITING_INPUT and done.reason == "repeated_invalid_output"
        assert done.result is None and len(model.requests) == 3


@pytest.mark.anyio
async def test_outline_and_independent_evidence_issue_return_on_the_same_draft() -> None:
    body = "# 试算需求\n\n## 验收标准（摘要）\n\n原文载明延迟为 7 秒。"
    plan = DocumentPlan(title="试算需求", headings=("验收标准",))
    answer, issues = await validate_task_answer(TaskFinish(answer=body, document=plan), observations=(), is_root=True)
    assert answer is None
    assert [(i.code, i.field, i.index) for i in issues] == [
        ("document_headings_missing", "document.headings", 0), ("quantity_citation_missing", "answer", 0),
    ]
    assert "正文第 5 行第 9 字符" in issues[1].message


@pytest.mark.anyio
@pytest.mark.parametrize(("heading", "source_heading", "value", "error"), [
    ("原文载明", "", "76%", None),
    ("累计", "累计", "76%", None),
    ("本期", "累计", "76%", "quantity_heading_mismatch"),
    ("原文载明", "", "67%", "quantity_value_mismatch"),
])
async def test_document_title_is_distinct_from_the_reported_scope(
    heading: str, source_heading: str, value: str, error: str | None,
) -> None:
    quote = ("## " + source_heading + "\n\n" if source_heading else "") + "传动效率为76%。"
    source = replace(CITATION, quote=quote)
    obs = TaskObservation(tool_ref="archive.read", status="success", text="已读", citations=(source,))
    body = f"# **试算草稿**\n\n## {heading}\n\n传动效率为{value}。[^{source.citation_id}]"
    answer, issues = await validate_task_answer(TaskFinish(answer=body,
        document=DocumentPlan(title="试算草稿", headings=()), citation_ids=(source.citation_id,)),
        observations=(obs,), is_root=True)
    assert [i.code for i in issues] == ([error] if error else []) and bool(answer) == (error is None)


@pytest.mark.anyio
@pytest.mark.parametrize(("goal", "body"), [
    ("写一句科幻对白。", "再给我 2 s，舱门就开了。"),
    ("举例说明期限写法。", "可以写成 7D 或 14D。"),
    ("帮我想个响应时间目标。", "我们先按 2 s 讨论，等业务确认。"),
])
async def test_conversation_delivers_in_one_call_without_evidence_ceremony(goal: str, body: str) -> None:
    runner, store, _, _, admitted = await setup_run(ScriptModel(native_assistant_turn(body)))
    run = await runner.run(store._save_run(admitted.model_copy(update={"goal": goal})))
    assert run.result and (run.round.model_calls, run.round.tool_calls) == (1, 0)
    assert run.result.text == body and not run.result.limitations and not run.result.citations


@pytest.mark.anyio
@pytest.mark.parametrize("goal", ["帮我续写一个虚构场景。", "请逐项核查延迟。"])
@pytest.mark.parametrize("as_document", [False, True])
async def test_reading_assertion_always_needs_a_receipt(goal: str, as_document: bool) -> None:
    """写作与核对适用同一举证要求。主动声称实测的数值须指明来源。"""
    body = ("# 记录\n\n" if as_document else "") + "当前系统实测延迟为 2 s。"
    plan = DocumentPlan(title="记录", headings=()) if as_document else None
    review = AnswerPolicy.from_statements((goal,)).review(AnswerEvidence.read(()))
    answer, issues = await validate_task_answer(TaskFinish(answer=body, document=plan), observations=(),
                                                is_root=True, review=review)
    assert answer is None and [issue.code for issue in issues] == ["quantity_citation_missing"]


@pytest.mark.anyio
async def test_incidental_read_does_not_define_the_scope_of_an_open_draft() -> None:
    body = "# 设计草案\n\n## 拟定目标\n\n延迟为 2 s。"
    obs = TaskObservation(tool_ref="archive.read", status="success", text="已读取旧稿",
                          citations=(replace(CITATION, quote="延迟为 5 s。"),))
    answer, issues = await validate_task_answer(TaskFinish(answer=body,
        document=DocumentPlan(title="设计草案", headings=())), observations=(obs,),
        user_statements=("帮我起草延迟目标。",), is_root=True)
    assert answer and not issues and not answer.limitations and not answer.citations


@pytest.mark.anyio
async def test_citing_a_measurement_does_not_bind_a_separate_target_for_the_same_metric() -> None:
    source = replace(CITATION, quote="延迟为 5 s。")
    observation = TaskObservation(tool_ref="archive.read", status="success", text="已读", citations=(source,))
    body = f"延迟为 5 s。[^{source.citation_id}]\n\n再给一个下版目标。\n\n延迟为 2 s。"
    goal = "根据记录说明现状，再帮我想个目标。"
    for answer_text, expected in [(body, None), (body.replace("5 s", "4 s"), "quantity_value_mismatch"),
                                  (body.replace("延迟为 2 s", "原文载明延迟为 2 s"), "quantity_citation_missing")]:
        result, issues = await validate_task_answer(TaskFinish(answer=answer_text, citation_ids=(source.citation_id,)),
            observations=(observation,), is_root=True, user_statements=(goal,))
        assert [issue.code for issue in issues] == ([expected] if expected else [])
        if not expected:
            assert result and not result.limitations and "2 s" in result.text


@pytest.mark.anyio
@pytest.mark.parametrize("as_document", [False, True])
async def test_mixed_reply_never_uses_one_measurement_to_support_another(as_document: bool) -> None:
    """调整用户目标不会撤销作者对其他实测读数的举证责任。"""
    given = replace(CITATION, quote="传动效率为76%。")
    obs = TaskObservation(tool_ref="archive.read", status="success", text="已读", citations=(given,))
    prefix = "# 设计草案\n\n" if as_document else ""
    body = prefix + f"建议等待 2 s。\n\n传动效率为76%。[^{given.citation_id}]"
    decision = TaskFinish(answer=body, document=DocumentPlan(title="设计草案", headings=()) if as_document else None,
                          citation_ids=(given.citation_id,))
    original = "请核查延迟。"
    for statements in [(original,), (original, "不再核查延迟。请核查成本。")]:
        review = AnswerPolicy.from_statements(statements).review(AnswerEvidence.read((obs,)))
        answer, issues = await validate_task_answer(decision, observations=(obs,), is_root=True, review=review)
        assert answer and not issues and answer.citations == (given,)
        for claim, expected in ((body.replace("76%", "67%"), "quantity_value_mismatch"),
                                (body + "\n\n实测延迟为 3 s。", "quantity_citation_missing")):
            _, issues = await validate_task_answer(replace(decision, answer=claim), observations=(obs,), is_root=True,
                                                   review=review)
            assert [issue.code for issue in issues] == [expected]


@pytest.mark.anyio
@pytest.mark.parametrize("mode", ["atomic", "stale", "before", "undeclared", "duplicate"])
async def test_document_edits_are_bound_to_one_draft_and_fully_revalidated(mode: str) -> None:
    lines = ["# 草稿", "", "## 验收摘要", "", "原文载明延迟为 7 秒。", "", "保留列表示例 14D。  ", ""]
    fixed = list(lines)
    fixed[2], fixed[4] = "## 验收", "延迟待确认。"
    body = "\r\n".join(lines)
    expected = "\n".join(fixed)
    prepared = native_tool_turn(("task.prepare_document",
        {"document": {"title": "草稿", "counts": [], "headings": ["## 验收"]},
        "citation_ids": [], "direct_quotes": [], "calculations": [], "body_complete": True}))

    def edit(request: ModelRequest) -> ModelTurn:
        feedback = tool_object(request, "answer_feedback")
        assert feedback["document_revision"] is True and "replace_line" not in feedback
        assert "document_headings_missing" in str(feedback["issues"]) and "quantity_citation_missing" in str(
            feedback["issues"])
        rows = [{"line": 3, "before": lines[2], "after": fixed[2]}, {
            "line": 5, "before": "另一原句" if mode == "before" else lines[4],
            "after": fixed[4] + ("[^unknown]" if mode == "undeclared" else "")}]
        if mode == "duplicate":
            rows.append(rows[0])
        return native_assistant_turn(json.dumps({"draft_ref": "stale" if mode == "stale" else feedback["draft_ref"],
                                                "edits": rows}, ensure_ascii=False))

    def full(request: ModelRequest) -> ModelTurn:
        feedback = tool_object(request, "answer_feedback")
        error = "citation_unknown" if mode == "undeclared" else "document_revision_invalid"
        assert error in str(feedback["issues"])
        return native_assistant_turn(expected)

    model = ScriptModel(replace(prepared, message=replace(prepared.message, content_text=body)), edit)
    if mode != "atomic":
        model.turns.append(full)
    runner, _, _, _, admitted = await setup_run(model)
    run = await runner.run(admitted)
    assert run.result and run.round.model_calls == (2 if mode == "atomic" else 3) and run.round.tool_calls == 1
    document, = run.result.outputs
    assert isinstance(document, DocumentOutput) and document.markdown == expected


@pytest.mark.anyio
@pytest.mark.parametrize("split", [False, True])
async def test_successive_line_repairs_preserve_the_original_and_partial_preparation(split: bool) -> None:
    prefix = "# 草稿\r\n\r\n"
    lines = ["原文载明面值为100元。", "原文载明费率为5%。", "", "保留说明。  ", ""]
    revised = ["面值待业务确认。", "费率待业务确认。"]
    refs: list[str] = []

    def amend(request: ModelRequest) -> ModelTurn:
        feedback = tool_object(request, "answer_feedback")
        ref, line = feedback["draft_ref"], feedback["replace_line"]
        assert isinstance(ref, str) and ref not in refs and line == len(refs) + 3
        refs.append(ref)
        return native_assistant_turn(json.dumps({"draft_ref": ref, "replacement": revised[len(refs) - 1]},
                                               ensure_ascii=False))

    turn = native_tool_turn(("task.prepare_document", {"document": {"title": "草稿", "counts": [], "headings": []},
        "citation_ids": [], "direct_quotes": [], "calculations": [], "body_complete": not split}))
    tail = "\r\n".join(lines)
    model = ScriptModel(replace(turn, message=replace(turn.message, content_text=prefix if split else prefix + tail)),
                        *((native_assistant_turn(tail),) if split else ()), amend, amend)
    runner, _, _, _, admitted = await setup_run(model)
    run = await runner.run(admitted)
    assert run.result and (run.round.model_calls, run.round.tool_calls) == (3 + split, 1)
    output, = run.result.outputs
    assert isinstance(output, DocumentOutput) and output.markdown == "\n".join(["# 草稿", "", *revised, *lines[2:]])


def test_document_without_declared_sections_checks_its_title_or_preserves_code() -> None:
    plan = DocumentPlan(title="年度报告", headings=())
    full_body = "```\n".ljust(PUBLIC_ANSWER_TEXT_MAX_CHARS - 4, "x") + "\n```"
    for body, rejection in (("# 另一份报告\n\n正文", "document_headings_missing"),
                            ("没有主标题的报告。", "document_headings_missing"), (full_body, "answer_too_long"),
                            ("# 年度报告\n\n正文", None), ("```md\n# 代码里的标题\n```\n", None)):
        answer, issues = asyncio.run(validate_task_answer(TaskFinish(answer=body, document=plan),
                                                         observations=(), is_root=True))
        if rejection is None:
            assert answer and not issues and isinstance(document := answer.outputs[0], DocumentOutput)
            assert document.markdown == body
        else:
            assert answer is None and [issue.code for issue in issues] == [rejection]

    sources = tuple(replace(CITATION, citation_id=ref) for ref in "abcdefghij")
    citations = tuple(source.citation_id for source in sources)
    observed = TaskObservation(tool_ref="archive.read", status="success", text="已读取", citations=sources)
    # 第十个单字符来源编号为 10，公开正文比源稿多一个字符。
    for newline in ("\n", "\r\n"):
        start = newline.join(("# 年度报告", "", "```", ""))
        end = newline.join(("", "```", "", (newline * 2).join(f"已读资料。[^{ref}]" for ref in citations)))
        source = start.ljust(PUBLIC_ANSWER_TEXT_MAX_CHARS - len(end), "x") + end
        result, issues = asyncio.run(validate_task_answer(
            TaskFinish(answer=source, document=plan, citation_ids=citations), observations=(observed,), is_root=True))
        if newline == "\n":
            assert result is None and [(item.code, item.field) for item in issues] == [("answer_too_long", "answer")]
        else:
            assert result and not issues and result.text.endswith("已读资料。[^10]") and "\r" not in result.text


@pytest.mark.anyio
@pytest.mark.parametrize("redeclare", [False, True])
async def test_document_rewrite_keeps_checked_items_until_a_new_declaration(redeclare: bool) -> None:
    body = "# 核查报告\n\n访谈已完成。"
    item = r"场馆租金_A[表]/B\C"
    args: dict[str, JsonValue] = {"document": {"title": "核查报告", "counts": [], "headings": ["核查报告"]},
        "checks": [{"name": item, "quotes": []}], "body_complete": True,
        "citation_ids": [], "direct_quotes": [], "calculations": []}
    declared = native_tool_turn(("task.prepare_document", args))
    rejected = native_tool_turn(("task.prepare_document", {**args, "citation_ids": ["unknown"]}))
    final = native_assistant_turn(body)
    if redeclare:
        updated = native_tool_turn(("task.prepare_document", {**args, "checks": [], "limitations": ["资料限于访谈。"]}))
        final = replace(updated, message=replace(updated.message, content_text=body))
    model = ScriptModel(declared, native_assistant_turn("# 标题不符"), rejected, final)
    runner, store, _, _, admitted = await setup_run(model)
    run = await runner.run(store._save_run(admitted.model_copy(update={"goal": f"请生成报告，列出{item}的核查情况。"})))
    assert run.result and not model.requests[1].tools
    assert run.state is TaskState.WAITING_INPUT and run.reason == run.result.partial_reason == "evidence_incomplete"
    assert not run.result.citations
    document, = run.result.outputs
    gap = f"尚未核实{item}。"
    assert isinstance(document, DocumentOutput) and document.markdown.startswith(body)
    assert markdown_projection(document.markdown).text.count(gap) == 1
    assert run.result.limitations == (("资料限于访谈。", gap) if redeclare else (gap,))
    file = export_output(document, run.result, "md").content.decode()
    assert file.startswith(body) and markdown_projection(file).text.count(gap) == 1
    assert run.round.model_calls == 4 and run.round.tool_calls == (3 if redeclare else 2)


@pytest.mark.anyio
@pytest.mark.parametrize("revision", ["drop", "reread", "prose", "follow_up", "complete"])
async def test_document_scope_survives_revision_and_reselection(revision: str) -> None:
    """已受理的两项要求随修订保留。补读只采用新声明的事实，缺项报告可回看但不能导出或复用。"""
    distance, humidity = "北岸大学的距离为25米。", "北岸大学的湿度为60%。"

    async def read(_: TaskToolContext) -> TaskObservation:
        sources = [replace(CITATION, quote=distance, citation_id=f"C{tool.calls}")]
        if (revision, tool.calls) in (("reread", 1), ("complete", 2)):
            sources.append(replace(CITATION, quote=humidity, citation_id="humidity"))
        return TaskObservation(tool_ref="knowledge.search", status="success", text="已读", citations=tuple(sources))

    def draft(*, first: bool) -> ModelTurn:
        ref = "C2" if not first and revision in ("reread", "complete") else "C1"
        checks: list[JsonValue] = [{"name": "北岸大学的距离", "quotes": [0]}]
        quotes: list[JsonValue] = [{"citation_id": ref, "text": distance}]
        args: dict[str, JsonValue] = {"document": {"title": "核查结果", "headings": [], "counts": []},
                                      "checks": checks, "direct_quotes": quotes, "body_complete": True}
        body = ("# 误题" if first else "# 核查结果") + f"\n\n{distance}[^{ref}]"
        if (revision, first) in (("reread", True), ("complete", False)):
            checks.append({"name": "湿度", "quotes": [1]})
            quotes.append({"citation_id": "humidity", "text": humidity})
            body += f"\n\n{humidity}[^humidity]"
        elif first:
            checks.append({"name": "湿度", "quotes": []})
        elif revision == "prose":
            args.update(checks=[], limitations=["资料限本次核查。"])
        elif revision == "follow_up":
            args["follow_up"] = "是否再核对一次？"
        turn = native_tool_turn(("task.prepare_document", args))
        return replace(turn, message=replace(turn.message, content_text=body))

    tool = Tool(read)
    more = (native_tool_turn(("knowledge.search", {})),) if revision in ("reread", "complete") else ()
    model = ScriptModel(native_tool_turn(("knowledge.search", {})), draft(first=True), *more, draft(first=False))
    runner, store, auth, clock, admitted = await setup_run(model, tool=tool)
    goal = "北岸大学的距离是多少米？湿度呢？生成核查报告。"
    run = await runner.run(store._save_run(admitted.model_copy(update={"goal": goal})))
    assert run.result and run.round.model_calls == 3 + len(more) and not run.question
    document, = run.result.outputs
    assert isinstance(document, DocumentOutput) and distance in document.markdown
    assert "核查范围" in document.markdown and "湿度" in document.markdown
    assert run.result.citations[0].citation_id == ("C2" if more else "C1")
    if revision == "complete":
        assert run.state is TaskState.COMPLETED and humidity in document.markdown
        assert task_result(run).available_formats and not run.result.limitations
        return
    assert run.reason == run.result.partial_reason == "evidence_incomplete"
    # 普通正文清空了所有逐项关联，保留原句也不能替智能体判断它回答了哪些项。
    gap = "尚未核实北岸大学的距离、湿度。" if revision == "prose" else "尚未核实湿度。"
    assert run.state is TaskState.WAITING_INPUT and document.markdown.count(gap) == 1
    assert len(run.result.citations) == len(run.result.direct_quotes) == 1 and "60%" not in document.markdown
    service = TaskService(store, runner, auth, clock=clock)
    try:
        snapshot = (await service.read_round(OWNER, run.task_ref, 1)).snapshot
        for result in (run, snapshot):
            public = present_task_result(task_result(result), {})
            assert not public.available_formats
            assert public.outputs == (document,) and public.citations
            indexes = public.output_evidence[document.output_ref].limitation_indexes
            assert [public.limitations[i] for i in indexes] == (["资料限本次核查。"] if revision == "prose" else [])
        address = OutputAddress(task_ref=run.task_ref, round_number=1, output_ref=document.output_ref)
        with pytest.raises(TaskConflict, match="output_unpublished"):
            await service.read_output(OWNER, address)
        entry = await service.history_entry(OWNER, run.task_ref, scope=None, space_ref=None, source_refs=(),
                                            round_number=1)
        assert entry and entry.state_only and distance not in entry.text and not entry.documents
    finally:
        await service.aclose()

@pytest.mark.anyio
async def test_new_document_corrects_claims_of_an_unreceived_selected_file() -> None:
    ref = "01940000-0000-7000-8000-000000000001"
    filename = "材质鉴定书.docx"
    missing = "本次可用附件中未包含《材质鉴定书》原件，样本材质无法核实，不推测。"
    false_body = ("# 核查报告\n\n用户本次声明已同时选择《材质鉴定书》原件，但本轮可用附件中实际仅收到"
                  "《样本记录.docx》，《材质鉴定书》尚未在会话中送达，样本材质目前无法核实，不推测。")
    body = "# 核查报告\n\n本次未核验随附文件内容。"
    args: dict[str, JsonValue] = {"document": {"title": "核查报告", "counts": [], "headings": []}, "citation_ids": [],
                                 "direct_quotes": [], "calculations": []}
    model = ScriptModel(native_tool_turn(("task.prepare_document", {**args, "limitations": [missing]})),
                        native_tool_turn(("task.prepare_document", args)), native_assistant_turn(false_body),
                        native_assistant_turn(body))
    runner, store, _, _, admitted = await setup_run(model)
    files = Mock()
    runner.tools = TaskToolBindings((AttachmentTool(files, Mock()),))
    metadata: dict[str, JsonValue] = {**admitted.metadata, "conversation_id": "conversation", "attachment_refs": [ref],
                "attachment_catalog": [{"attachment_ref": ref, "filename": filename, "available": True}]}
    admitted = store._save_run(admitted.model_copy(update={"goal": "生成核查报告。", "metadata": metadata}))
    run = await runner.run(admitted)
    assert run.result and isinstance(document := run.result.outputs[0], DocumentOutput) and document.markdown == body
    assert any("本轮附件 1" in note and "已随附，尚未核验" in note for note in run.result.limitations)
    exported = export_output(document, run.result, "md").content.decode()
    assert exported.count("已随附，尚未核验") == 1 and ref not in exported
    for request, field in ((model.requests[1], "limitations"), (model.requests[3], "answer")):
        feedback = json.loads(request.messages[-1].content_text)
        issue = next(item for item in (feedback.get("rejection") or feedback)["issues"]
                     if item["code"] == "selected_attachment_reported_missing")
        assert issue["field"] == field and ref in issue["message"]
        assert any(tool.tool_ref == "attachment.read" for tool in request.tools)
    files.get.assert_not_called()


@pytest.mark.anyio
@pytest.mark.parametrize("wrong_id", [False, True])
async def test_document_receipts_distinguish_files_with_the_same_name(wrong_id: bool) -> None:
    """同名附件按选定顺序逐件披露。身份不明的读取失败不能覆盖已知的随附状态。"""
    refs = ("01940000-0000-7000-8000-000000000001", "01940000-0000-7000-8000-000000000002")
    metadata: dict[str, JsonValue] = {"attachment_refs": list(refs), "attachment_catalog": [
        {"attachment_ref": ref, "filename": "鉴定书.docx", "available": True} for ref in refs]}
    rejected = TaskObservation(tool_ref="attachment.read", status="rejected", text="附件编号不在本轮范围。")
    observations = (rejected,) if wrong_id else ()
    policy = AnswerPolicy.from_statements(("生成核查报告。",))
    names = unread_attachment_names(metadata, observations)
    assert not names
    review = policy.review(AnswerEvidence.read(observations), unread_attachments=names)
    task = TaskFinish(answer="# 核查报告\n\n核验范围待确认。", document=DocumentPlan(title="核查报告", headings=()))
    report, issues = await validate_task_answer(task, observations=observations, is_root=True, review=review,
        attachment_refs=refs, attachment_labels={ref: f"本轮附件 {i}" for i, ref in enumerate(refs, 1)})
    assert report and not issues
    receipts = [note for note in report.limitations if "已随附，尚未核验" in note]
    assert len(receipts) == 2 and all(f"本轮附件 {i}" in note for i, note in enumerate(receipts, 1))
    assert any("编号校验失败" in note for note in report.limitations) == wrong_id


@pytest.mark.anyio
async def test_attachment_receipt_claim_preserves_other_materials_and_read_results() -> None:
    catalog: list[JsonValue] = [{"attachment_ref": ref, "filename": name, "available": available}
                                for ref, name, available in (
        ("a", "鉴定书.docx", True), ("b", "鉴定书.pdf", True), ("c", "表单.xlsx", False),
        ("d", "原记录.txt", True), ("e", "旧文件.pdf", True), ("f", "原件", True))]
    observed = (TaskObservation(tool_ref="attachment.read", status="success", text="已读取",
                                data={"attachment_ref": "b"}),
                TaskObservation(tool_ref="attachment.read", status="unavailable", text="缺少权限",
                                data={"attachment_ref": "d"}))
    metadata: dict[str, JsonValue] = {"attachment_catalog": catalog, "attachment_refs": ["a", "b", "c", "d", "f"]}
    names = unread_attachment_names(metadata, observed)
    assert names == {"鉴定书.docx": "a", "原件": "f"}
    assert not unread_attachment_names({"attachment_catalog": catalog, "recent_attachment_refs": ["a"]}, ())
    assert unread_attachment_reference("本轮未提供《鉴定书.docx》的原件。", names) == "a"
    assert unread_attachment_reference("未选择《鉴定书》。", names) is None  # 同名异版不能猜测
    assert unread_attachment_reference("已阅读原件。", names) is None
    assert unread_attachment_reference("见《未随附文件》。", names) is None

    history = "本轮未提供《鉴定书.docx》。"
    cited = TaskObservation(tool_ref="archive.read", status="success", text="已读取",
                            citations=(replace(CITATION, quote=history),))
    original = TaskFinish(answer=f"# 核查报告\n\n{history}[^{CITATION.citation_id}]",
                          document=DocumentPlan(title="核查报告", headings=()), citation_ids=(CITATION.citation_id,),
                          direct_quotes=(TaskDirectQuote(citation_id=CITATION.citation_id, text=history),))
    policy = AnswerPolicy.from_statements(("生成核查报告。",))
    review = policy.review(AnswerEvidence.read((cited,)), unread_attachments=names)
    report, issues = await validate_task_answer(original, observations=(cited,), is_root=True, review=review)
    assert report and not issues and history in report.text

    status = "《鉴定书.docx》已随附，尚未核验。"
    for line in (status, status + "《鉴定书.docx》认定为合格。", "《鉴定书.docx》未送达。",
                 status + "\n该文件认定为合格。", status + "该文件认定为合格。"):
        draft = TaskFinish(answer="# 核查报告\n\n" + line, document=original.document)
        report, issues = await validate_task_answer(draft, observations=(cited,), is_root=True, review=review)
        assert report is None and issues[0].code == "selected_attachment_reported_missing"


def test_markdown_file_identifies_the_pages_its_document_cites() -> None:
    first = SourceCitation(citation_id="C1", source_ref="attachment", source_version_ref="version",
                           source_label="简报原件", locator='{"locator_kind":"attachment","page":2}')
    second = replace(first, citation_id="C2", locator='{"locator_kind":"attachment","page":18}')
    body = "# 核查报告\n\n两处原文。[^1][^2]"
    document = markdown_output(body, title="核查报告")
    assert isinstance(document, DocumentOutput)
    document = replace(document, citation_ids=("C1", "C2"))
    result = TaskAnswer(outputs=(document,), citations=(first, second, replace(first, citation_id="C3")))
    file = export_output(document, result, "md")
    assert file.content.decode() == body + "\n\n[^1]: 简报原件 · 第 2 页\n[^2]: 简报原件 · 第 18 页"


@pytest.mark.parametrize(("body", "separator"), [
    ("```text\n示例", "\n```\n\n"),
    ("  ~~~~text\r\n  示例\r\n\r\n", "~~~~\n\n"),
    ("```", "\n```\n\n"),
    ("```text\n示例\n````   ", "\n\n"),
    ("````text\n```\n", "````\n\n"),
    ("```text\n示例\n    ```", "\n```\n\n"),
    ("~~~text\n示例\n~~~x", "\n~~~\n\n"),
    ("```text\n示例\n```` \t\n\n", "```\n\n"),
    ("- ```text\n  示例", "\n\n"),
    ("> ```text\n> 示例", "\n\n"),
    ("- > ```text\n  > 示例", "\n\n"),
])
def test_markdown_file_keeps_disclosures_outside_source_code(body: str, separator: str) -> None:
    source = SourceCitation(citation_id="C1", source_ref="attachment", source_version_ref="version",
                            source_label="样例原件", locator="第 2 页")
    document = markdown_output(body, title="代码示例")
    assert isinstance(document, DocumentOutput)
    document = replace(document, citation_ids=("C1",), limitation_indexes=(0,))
    result = TaskAnswer(outputs=(document,), citations=(source,), limitations=("仅限已披露材料",))
    file = export_output(document, result, "md")
    assert file.content.decode() == document.markdown + separator + (
        "[^1]: 样例原件 · 第 2 页\n\n## 限制说明\n\n- 仅限已披露材料")
    unannotated = replace(document, citation_ids=(), limitation_indexes=())
    assert export_output(unannotated, TaskAnswer(outputs=(unannotated,)), "md").content == document.markdown.encode()


@pytest.mark.anyio
@pytest.mark.parametrize(("body", "allowed"), [
    ('[查看](https://example.org "原句") [^C1]', False),
    ('原句[^C2] [查看](https://example.org "原句") [^C1]', False),
    ("[查看][原句] [^C1]\n\n[原句]: https://example.org", False),
    ("![原句](https://example.org) [^C1]", False),
    ('1) [查看](https://example.org "原句") [^C1]', False),
    ("1) [原句](https://example.org) [^C1]", True),
    ("[原句](https://example.org) [^C1]", True),
    ('> [查看](https://example.org "原句") 原句 [^C1]', True),
    ('`[查看](https://example.org "原句")` [^C1]', True),
])
async def test_document_check_requires_visible_words_in_the_cited_passage(body: str, allowed: bool) -> None:
    """链接属性、引用标签和图片替代文本不能替代用户在同一脚注下能读到的原句。"""
    original = "退款期限以通知为准。"
    sources = (replace(CITATION, quote=original), replace(CITATION, citation_id="C2", quote=original))
    observation = TaskObservation(tool_ref="knowledge.read", status="success", text=original, citations=sources)
    finish = TaskFinish(answer="# 核查\n\n" + body.replace("原句", original),
                        document=DocumentPlan(title="核查", headings=()), citation_ids=("C1", "C2"),
                        direct_quotes=(TaskDirectQuote(citation_id="C1", text=original),),
                        checks=(AnswerCheck(name="退款期限", quotes=(0,)),))
    answer, issues = await validate_task_answer(finish, observations=(observation,), is_root=True,
                                               user_statements=("请核对退款期限。",))
    if allowed:
        assert answer and not issues
    else:
        assert not answer and any(i.field == "direct_quotes" and i.code == "citation_required" for i in issues)


@pytest.mark.anyio
@pytest.mark.parametrize(("message", "allowed"), [
    ("核对完成。[^1]", False), ("另见原文。[^C1]", False), ("示例 `[^1]`。", True), (r"示例 \[^1]。", True),
    ("说明。\n\n[^C1]: 假来源", False),
])
async def test_document_message_cannot_claim_the_documents_sources(message: str, allowed: bool) -> None:
    """会话附言没有独立来源表，不沿用文档的脚注。示例和转义文本保留。"""
    plan = DocumentPlan(title="核查", headings=(), message=message)
    finish = TaskFinish(answer="# 核查\n\n正文。", document=plan)
    answer, issues = await validate_task_answer(finish, observations=(), is_root=True)
    if allowed:
        assert answer and not issues
    else:
        assert not answer and any(i.field == "document.message" and i.code == "citation_unknown" for i in issues)


@pytest.mark.anyio
@pytest.mark.parametrize("mode, use", [
    ("auto", "none"), ("required", "none"), ("required", "read"),
    ("required", "declare"), ("required", "other_authority"), ("required", "cite"),
])
async def test_stage_document_respects_required_knowledge(mode: str, use: str) -> None:
    """阶段稿只有实际使用知识引用才履行必需查证。单独追问仍可受理。"""
    class Search(Tool):
        @property
        def definition(self) -> ToolSpec:
            return knowledge_tool_spec("search")

    async def read(_: TaskToolContext) -> TaskObservation:
        return TaskObservation(tool_ref="knowledge.search", status="success", text="已查",
                               citations=(replace(CITATION, quote="设备保养已登记。"),))

    question = "请确认下次检修日期。"
    turns = [] if use == "none" else [native_tool_turn(("knowledge.search", {"query": "保养"}))]
    cite = use in ("cite", "other_authority")
    body = "# 记录\n\n设备保养已登记。" + ("[^C1]" if cite else "")
    model = ScriptModel(*turns, native_tool_turn(("task.prepare_document", {
        "document": {"title": "记录", "headings": [], "counts": []},
        "citation_ids": ["C1"] if cite or use == "declare" else [],
        "limitations": ["未取得检修安排。"] if use == "read" else [],
        "follow_up": question,
    })), native_assistant_turn(body), native_tool_turn(("task.ask_user", {"question": question})))
    # 名称相同但未按知识权限执行的调用，不得充当必需的知识查证回执。
    tool = Tool(read) if use == "other_authority" else Search(read)
    runner, store, _, _, run = await setup_run(model, tool=tool)
    scope = source_binding()
    admitted = run.model_copy(update={
        "metadata": {**run.metadata, "knowledge_mode": mode, "space_ref": scope.space_ref,
                     "knowledge_scope": json.loads(scope.scope_json)},
        "goal": "整理保养记录文件后向我询问检修日期。",
    })
    done = await runner.run(store._save_run(admitted))
    assert tool.calls == len(turns)
    assert done.state is TaskState.WAITING_INPUT and done.question == question
    if mode == "auto" or use == "cite":
        assert done.result and task_result(done).available_formats
    else:
        assert not done.result and not task_result(done).available_formats


@pytest.mark.anyio
async def test_required_knowledge_cannot_be_satisfied_by_exporting_a_previous_document() -> None:
    """旧稿可以保留为历史上下文，单独导出不能替代本轮要求的知识查证。"""
    original = OutputAddress(task_ref="task_previous", round_number=2, output_ref="out_report")
    document = DocumentReference(kind="document_reference", title="市场报告",
                                 output_ref=original.output_ref, source=original)
    model = ScriptModel(native_tool_turn(("task.prepare_document", {"reuse_document": asdict(original)})),
                        native_tool_turn(("task.ask_user", {"question": "请确认所需的报告期间。"})))
    runner, store, _, _, admitted = await setup_run(model)
    scope = source_binding()
    metadata: dict[str, JsonValue] = {**admitted.metadata, "knowledge_mode": "required",
        "space_ref": scope.space_ref, "knowledge_scope": json.loads(scope.scope_json), "history": [
        {"role": "assistant", "text": "已发布市场报告。", "documents": [asdict(document)]}]}
    done = await runner.run(store._save_run(admitted.model_copy(update={"metadata": metadata})))
    spec = next(t for t in model.requests[0].tools if t.tool_ref == "task.prepare_document")
    assert "reuse_document" not in json.loads(spec.parameters_json)["properties"]
    assert not any('"documents":' in m.content_text for m in model.requests[0].messages)
    assert done.state is TaskState.WAITING_INPUT and not done.result


def test_existing_document_uses_original_round_without_another_model_body() -> None:
    asyncio.run(_reuse_document())


async def _reuse_document() -> None:
    original = OutputAddress(task_ref="task_previous", round_number=2, output_ref="out_report")
    document = DocumentReference(kind="document_reference", title="市场报告",
                                 output_ref=original.output_ref, source=original)
    def choose(request: ModelRequest) -> ModelTurn:
        candidates = next(json.loads(m.content_text.splitlines()[-1])["documents"] for m in request.messages
                          if '"documents":' in m.content_text)
        assert candidates == [{"title": document.title, "source": asdict(original)}]
        spec = next(t for t in request.tools if t.tool_ref == "task.prepare_document")
        assert "reuse_document" in json.loads(spec.parameters_json)["properties"]
        return native_tool_turn(("task.prepare_document", {"citation_ids": [], "direct_quotes": [],
                                "calculations": [], "reuse_document": candidates[0]["source"]}))

    model = ScriptModel(choose)
    runner, store, _, _, admitted = await setup_run(model)
    metadata: dict[str, JsonValue] = {**admitted.metadata, "history": [
        {"role": "assistant", "text": "已发布市场报告。", "documents": [asdict(document)]}]}
    run = await runner.run(store._save_run(admitted.model_copy(update={"metadata": metadata})))
    assert run.result is not None and run.result.outputs == (document,)
    assert run.round.model_calls == 1 and run.round.tool_calls == 1


@pytest.mark.anyio
@pytest.mark.parametrize("decision", (
    "draft", "request_tools", "forged", "history", "manual", "delivery", "adopt", "file", "partial", "upstream_file",
    "auto_text", "auto_selected", "auto_research", "inherited_gap",
))
async def test_collaboration_can_ask_or_answer_on_first_turn(decision: str) -> None:
    """协作分支首轮即可提问或交付，仍按阶段限制文件，拒绝没有读取依据的引用。"""
    content = "请到星光厅领取入场券。"
    question = "请确认领取地点。"
    ask = native_tool_turn(("task.ask_user", {"question": question}))
    if decision == "forged":
        model = ScriptModel(native_tool_turn(("task.prepare_answer", {"citation_ids": ["unknown"]})), ask)
    elif decision in ("request_tools", "file"):
        model = ScriptModel(ask)
    else:
        model = ScriptModel(native_assistant_turn(content))
    runner, store, _, _, run = await setup_run(model)
    upstream = decision in {"adopt", "file", "partial", "inherited_gap", "upstream_file"}
    stage = "delivery" if upstream else decision if decision in ("manual", "delivery") else "intermediate"
    branch: dict[str, JsonValue] = {"group_ref": "group_" + "a" * 32, "key": "draft", "attempt": 1, "stage": stage}
    if stage != "manual":
        branch["objective"] = "周六开始领取。另一步核对时间。"
    metadata: dict[str, JsonValue] = {
        **run.metadata, "knowledge_mode": "disabled",
        "collaboration": {"branch": branch, "adopted": [], "lineage": []},
    }
    if decision.startswith("auto_"):
        agent = "knowledge" if decision == "auto_research" else "writing"
        policy = AgentPolicy.bind(AgentChoice(agent_id=agent, version=1), INITIAL_AGENTS[agent])
        metadata["knowledge_mode"] = "auto"
        metadata["agent"] = policy.model_dump(mode="json")
        if decision == "auto_selected":
            metadata["explicit_source_selection"] = True
    if decision == "history":
        metadata["history"] = [{"role": "assistant", "text": "请写成一句。"}]
    if upstream:
        version: dict[str, JsonValue] = {"task_ref": "prior", "round_number": 1, "revision": 1}
        branch["sources"] = [version]
        receipt = metadata["collaboration"]
        assert isinstance(receipt, dict)
        receipt["adopted"] = [{**version, "digest": "a" * 64}]
        prior: dict[str, JsonValue] = {"role": "assistant", "text": "领取地点是星光厅。"}
        if decision in {"partial", "inherited_gap"}:
            receipt["omissions"] = ["缺失前置稿"]
            if decision == "partial":
                branch["required_missing"] = False
        if decision == "upstream_file":
            prior["documents"] = []
        metadata["history"] = [prior]
    admitted = run.model_copy(update={"metadata": metadata, "goal": "改写成提醒：到星光厅领取入场券。"})
    with patch.object(store, "write_answer_stream", wraps=store.write_answer_stream) as stream:
        result = await runner.run(store._save_run(admitted))
    # 协作输入与自动草稿都需完成核验后才能交付。
    stream.assert_not_awaited()
    first = model.requests[0]
    assert not isinstance(first, StructuredModelRequest)
    assert any(t.tool_ref == "task.ask_user" for t in first.tools)
    # 自动分工的每一步均需用户给出的原始条件，缺失依赖时不能扩大可见范围。
    objectives = [m for m in first.messages if "周六开始领取" in m.content_text]
    assert len(objectives) == int(stage != "manual" and decision not in {"partial", "inherited_gap"})
    if objectives:
        assert first.messages.index(objectives[0]) < next(
            i for i, m in enumerate(first.messages) if "到星光厅领取入场券" in m.content_text
        )
    if stage == "intermediate":
        assert not any(t.tool_ref == "task.prepare_document" for r in model.requests for t in r.tools)
    else:
        assert any(t.tool_ref == "task.prepare_document" for t in first.tools)
    if stage == "manual":
        assert any("本步明确要求文件" in m.content_text and "聊天" in m.content_text for m in first.messages)
    if decision in ("request_tools", "forged", "file"):
        assert len(model.requests) == (2 if decision == "forged" else 1)
        assert any(t.tool_ref == "task.ask_user" for t in model.requests[-1].tools)
        assert result.state == TaskState.WAITING_INPUT and result.question == question and not result.result
    else:
        if decision == "inherited_gap":
            assert result.state == TaskState.FAILED and result.result
            assert result.result.partial_reason == "evidence_incomplete"
        else:
            assert result.state == TaskState.COMPLETED and result.result
        assert result.result.text == content and not result.result.citations
