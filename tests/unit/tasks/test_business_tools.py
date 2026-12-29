"""自然日期工具按任务时钟和用户时区生成可核验的时间引用。"""

import asyncio
from datetime import timedelta

from app.application.tasks.authorization import TaskKnowledgeAuthorization, task_owner
from app.application.tasks.calendar_tool import CalendarTaskTool
from app.application.tasks.ports import TaskToolContext
from tests.identity_access_test_support import build_test_trusted_context
from tests.unit.tasks.support import (
    Clock,
)


def business_context(goal: str, authorization: TaskKnowledgeAuthorization) -> TaskToolContext:
    """绑定现有真实权限夹具，元数据只含原用户目标与公开 trace。"""
    identity = build_test_trusted_context(scope_refs=("ai.conversations.create",))
    authorization.bind(identity)
    return TaskToolContext(task_ref="task_business", step_ref="step_business", owner=task_owner(identity),
        source_scope=(), deadline_at=Clock()() + timedelta(seconds=600))


def test_calendar_reads_clock_and_rejects_unknown_operations() -> None:
    """保留当天稳定引用，跨日更新，非法操作和时区不进入成功结果。"""
    async def scenario() -> None:
        context = business_context("今天星期几", TaskKnowledgeAuthorization(None))
        clock = Clock()
        tool = CalendarTaskTool(display_timezone="Asia/Shanghai", clock=clock)
        assert (await tool.execute({"action": "is_holiday"}, context)).status == "rejected"
        assert (await tool.execute({"action": "today", "unsupported": "x"}, context)).status == "rejected"
        assert (await tool.execute({"action": "today", "timezone": "Unknown/Zone"}, context)).status == "rejected"
        utc = await tool.execute({"action": "today", "timezone": "UTC"}, context)
        assert utc.status == "success" and utc.data["timezone"] == "UTC"
        today = await tool.execute({"action": "today"}, context)
        assert today.data["date"] == "2026-10-08" and today.data["timezone"] == "Asia/Shanghai"
        clock.now += timedelta(seconds=1)
        assert (await tool.execute({"action": "today"}, context)) == today
        clock.now += timedelta(days=1)
        tomorrow = await tool.execute({"action": "today"}, context)
        assert tomorrow.data["date"] == "2026-10-09"
        assert tomorrow.citations[0].source_version_ref != today.citations[0].source_version_ref
    asyncio.run(scenario())
