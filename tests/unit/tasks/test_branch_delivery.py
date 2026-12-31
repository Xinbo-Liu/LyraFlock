"""协作交付不能默默丢失缺项说明，也不能继续采用相冲突的日历断言。"""

import asyncio

import pytest

from agent_contracts.tasks.models import TaskFinish
from agent_contracts.tasks.outputs import DocumentPlan, DocumentReference
from app.application.collaboration.delivery import calendar_issue
from app.application.tasks.answer_validation import validate_task_answer
from app.application.tasks.exports import export_output
from app.schemas.collaboration import BranchSummary

pytestmark = pytest.mark.unit
BRANCH = BranchSummary(group_ref="group_" + "0" * 32, key="end", attempt=1, omissions=["步骤 1 · 写作助手"])


@pytest.mark.parametrize("value", [
    "错误日志复盘会定于2026年12月25日（星期六）。",
    "原文写作 2026/12/25（星期六），此处有误。改期至2026/12/26（星期五）。",
    "本周六，即2026年12月25日。", "请在 2026/12/25（星期六）前办理。", "2026-12-25 周六",
    "日期为 2026年2月29日（星期日）", "**2026年12月25日**，是星期六。",
])
def test_inconsistent_calendar_assertion(value: str) -> None:
    """阻止明显冲突的日期向汇总步骤传播，校验回执定位到原行。"""
    reply = TaskFinish(answer="安排如下。\n" + value)
    answer, issues = asyncio.run(validate_task_answer(reply, observations=(), is_root=True, branch=BRANCH))
    assert answer is None and any(issue.code == "calendar_mismatch" and issue.line_number == 2 for issue in issues)


@pytest.mark.parametrize("value", [
    "农历2026年12月25日（星期六）。",
    "本周六", "本周六，即2026年12月26日。", "2026年12月25日（星期五）", "2026年12月27日（星期天）",
    "原文写作 2026/12/25（星期六），此处有误。", "2026年12月25日。周六有雨。",
])
def test_no_date_is_invented(value: str) -> None:
    """允许用户原表述、无歧义日期、跨句安排及纠错说明。"""
    assert calendar_issue(value) is None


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
