"""协作交付不能默默丢失缺项说明，也不能继续采用相冲突的日历断言。"""

import asyncio
import json
from dataclasses import asdict

import pytest
from pydantic import JsonValue

from agent_contracts.tasks.models import SourceCitation, TaskDirectQuote, TaskFinish, TaskObservation
from agent_contracts.tasks.outputs import DocumentPlan, DocumentReference, OutputAddress
from app.application.collaboration.delivery import calendar_issue
from app.application.tasks.answer_validation import validate_task_answer
from app.application.tasks.errors import TaskConflict
from app.application.tasks.exports import export_output
from app.application.tasks.models import TaskState
from app.application.tasks.service import TaskService
from app.application.tasks.user import task_result, task_summary
from app.schemas.collaboration import BranchSummary
from tests.unit.tasks.support import OWNER, ScriptModel, native_assistant_turn, native_tool_turn, setup_run

pytestmark = pytest.mark.unit
BRANCH = BranchSummary(group_ref="group_" + "0" * 32, key="end", attempt=1, omissions=["步骤 1 · 写作助手"])


@pytest.mark.parametrize("value", [
    "原文已核对，会议定于2026/12/25（星期六），附件有误。",
    "错误日志复盘会定于2026年12月25日（星期六）。",
    "原文写作 2026/12/25（星期六），此处有误。改期至2026/12/26（星期五）。",
    "农历2026年12月25日（星期六），另定2026年12月26日（星期五）。",
    "会议安排在 2026年12月**25**日（星期六）。",
    "本周六，即2026年12月25日。", "请在 2026/12/25（星期六）前办理。", "2026-12-25 周六",
    "日期为 2026年2月29日（星期日）", "**2026年12月25日**，是星期六。",
    "2026/12/25 星期五，2026/12/26 星期日。",
    "周五 2026-12-25、周日 2026-12-26。",
    "星期五 2026/12/25 是星期六。",
])
def test_inconsistent_calendar_assertion(value: str) -> None:
    """阻止明显冲突的日期向汇总步骤传播，校验回执定位到原行。"""
    reply = TaskFinish(answer="安排如下。\n" + value)
    answer, issues = asyncio.run(validate_task_answer(reply, observations=(), is_root=True, branch=BRANCH))
    assert answer is None and any(issue.code == "calendar_mismatch" and issue.line_number == 2 for issue in issues)


@pytest.mark.parametrize("value", [
    "农历2026年12月25日（星期六）。", "农历：2026年12月25日（星期六）。",
    "阴历：\t2026年12月25日（星期六）。",
    "本周六", "本周六，即2026年12月26日。", "2026年12月25日（星期五）", "2026年12月27日（星期天）",
    "2026年12月25日。周六有雨。",
    "2026/12/25 星期五，2026/12/26 星期六。",
    "周五 2026-12-25、周六 2026-12-26。",
])
def test_no_date_is_invented(value: str) -> None:
    """保留相对日期和非公历限定，不跨句推断星期。"""
    assert calendar_issue(value) is None


@pytest.mark.parametrize("prefix", ["", "- ", "**通知** "])
def test_calendar_correction_requires_an_actual_quote(prefix: str) -> None:
    """纠错的原始写法由引用回执确认。正文格式和紧邻的错误安排不影响其边界。"""
    original = "2026/12/25（星期六）"
    text = prefix + f"原文写作 {original}，此处有误。"
    assert calendar_issue(text) is not None
    source = SourceCitation(citation_id="C1", source_ref="notice", source_version_ref="v1",
                            locator="通知", quote=original)
    reading = TaskObservation(tool_ref="knowledge.search", status="success", text=original, citations=(source,))
    for tail, valid in (("应为星期五。", True), ("另定于2026/12/26（星期五）。", False)):
        task = TaskFinish(answer=text + "[^C1]" + tail, citation_ids=("C1",),
                          direct_quotes=(TaskDirectQuote(citation_id="C1", text=original),))
        result, issues = asyncio.run(validate_task_answer(task, observations=(reading,), is_root=True, branch=BRANCH))
        assert bool(result) == valid, issues
        assert any(issue.code == "calendar_mismatch" for issue in issues) != valid


@pytest.mark.parametrize("body", [
    "会议时间 2026/12/25（星期六）[^C1]。",
    "会议时间 **2026/12/25**[^C1]（星期六）。",
    "会议时间 星期六，即2026/12/25[^C1]。",
])
def test_quoted_date_does_not_substantiate_the_authors_weekday(body: str) -> None:
    """引文只给出日期时，正文补充的星期仍由作者负责。"""
    original = "2026/12/25"
    source = SourceCitation(citation_id="C1", source_ref="notice", source_version_ref="v1",
                            locator="通知", quote=original)
    reading = TaskObservation(tool_ref="knowledge.search", status="success", text=original, citations=(source,))
    task = TaskFinish(answer="安排如下。\n" + body, citation_ids=("C1",),
                      direct_quotes=(TaskDirectQuote(citation_id="C1", text=original),))
    result, issues = asyncio.run(validate_task_answer(task, observations=(reading,), is_root=True, branch=BRANCH))
    assert result is None and any(issue.code == "calendar_mismatch" and issue.line_number == 2 for issue in issues)


@pytest.mark.parametrize("document", [False, True])
def test_partial_limits_are_saved_with_the_published_file(document: bool) -> None:
    """报告与普通回答均沿用服务端原有导出路径，模型未主动提及缺项也会披露。"""
    body = "活动日期为本周六。"
    if document:
        body = "# 团队通知\n\n" + body
    reply = TaskFinish(answer=body, document=DocumentPlan(title="团队通知", headings=()) if document else None)
    answer, issues = asyncio.run(validate_task_answer(reply, observations=(), is_root=True, branch=BRANCH))
    assert answer and not issues
    output = answer.outputs[-1]
    assert not isinstance(output, DocumentReference)
    text = export_output(output, answer, "md").content.decode()
    assert "部分交付" in text and "步骤 1 · 写作助手" in text and text.startswith(body)


@pytest.mark.anyio
@pytest.mark.parametrize("follow_up", [False, True])
async def test_required_gap_prevents_document_reuse_and_stage_download(follow_up: bool) -> None:
    """缺必需依据时不能改交原文档。追问只发布问题，结束时保留受限结果。"""
    original = OutputAddress(task_ref="task_previous", round_number=2, output_ref="out_report")
    document = DocumentReference(kind="document_reference", title="原通知",
                                 output_ref=original.output_ref, source=original)
    question = "请补充场地安排。"
    model = ScriptModel(
        native_tool_turn(("task.prepare_document", {})),
        native_tool_turn(("task.prepare_document", {"reuse_document": asdict(original)})),
        native_tool_turn(("task.prepare_document", {
            "document": {"title": "活动通知", "counts": [], "headings": []},
            "follow_up": question if follow_up else None,
        })),
        native_assistant_turn("# 活动通知\n\n活动日期为本周六。"),
    )
    runner, store, _, _, run = await setup_run(model)
    metadata: dict[str, JsonValue] = {
        **run.metadata, "history": [{"role": "assistant", "text": "原通知。", "documents": [asdict(document)]}],
        "collaboration": {"branch": {"group_ref": BRANCH.group_ref, "key": BRANCH.key, "attempt": 1,
                                     "missing": ["venue"], "required_missing": True},
                          "adopted": [], "lineage": [], "omissions": list(BRANCH.omissions)},
    }
    admitted = run.model_copy(update={"metadata": metadata, "goal": "请将本周六的活动通知保存为文件。"})
    done = await runner.run(store._save_run(admitted))
    tool = next(item for item in model.requests[0].tools if item.tool_ref == "task.prepare_document")
    assert "reuse_document" not in json.loads(tool.parameters_json)["properties"]
    assert not any('"documents":' in m.content_text for m in model.requests[0].messages)
    feedback = model.requests[1].messages[-1].content_text
    assert "document" in feedback and "reuse_document" not in feedback
    assert any("partial_document_required" in item.content_text for item in model.requests[2].messages)
    if follow_up:
        assert done.state == TaskState.WAITING_INPUT and done.question == question and done.result is None
    else:
        assert done.state == TaskState.FAILED and done.result and done.result.partial_reason == "evidence_incomplete"


@pytest.mark.anyio
@pytest.mark.parametrize("optional", [False, True])
async def test_completed_branch_checks_inherited_omissions_before_reuse(optional: bool) -> None:
    """已完成状态不能代替缺项核对。只有确定缺少可选项，历史正文与文件才可继续使用。"""
    model = ScriptModel(native_assistant_turn("报名信息已整理。"))
    runner, store, auth, clock, admitted = await setup_run(model)
    completed = await runner.run(admitted)
    assert completed.state == TaskState.COMPLETED and completed.result
    branch = {"group_ref": BRANCH.group_ref, "key": BRANCH.key, "attempt": 1}
    if optional:
        branch["required_missing"] = False
    receipt = {"branch": branch, "adopted": [], "lineage": [], "omissions": list(BRANCH.omissions)}
    metadata = {**completed.metadata, "conversation_id": "conv_branch", "collaboration": receipt}
    registered = store._save_run(completed.model_copy(update={"metadata": metadata}))
    summary = task_summary(registered, include_question=False)
    assert summary.state == "completed" and summary.required_missing is not optional
    service = TaskService(store, runner, auth, clock=clock)
    try:
        task = completed.task_ref
        snapshot = (await service.read_round(OWNER, task, 1)).snapshot
        assert snapshot.result and snapshot.result.text == completed.result.text
        assert bool(task_result(snapshot).available_formats) is optional
        entry = await service.history_entry(OWNER, task, scope=None, space_ref=None, source_refs=(), round_number=1)
        assert entry and entry.state_only is not optional
        address = OutputAddress(task_ref=task, round_number=1, output_ref=completed.result.outputs[0].output_ref)
        if optional:
            assert (await service.read_output(OWNER, address))[2] == completed.result.outputs[0]
        else:
            with pytest.raises(TaskConflict, match="output_unpublished"):
                await service.read_output(OWNER, address)
    finally:
        await service.aclose()
