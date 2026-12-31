"""协作交付不能默默丢失缺项说明，也不能继续采用相冲突的日历断言。"""

import asyncio

import pytest

from agent_contracts.tasks.models import SourceCitation, TaskDirectQuote, TaskFinish, TaskObservation
from agent_contracts.tasks.outputs import DocumentPlan, DocumentReference
from app.application.collaboration.delivery import calendar_issue
from app.application.tasks.answer_validation import validate_task_answer
from app.application.tasks.exports import export_output
from app.schemas.collaboration import BranchSummary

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
