"""使用任务时钟读取当地自然日期，返回带时区和日期来源的观察。"""

from __future__ import annotations

from collections.abc import Callable
from datetime import UTC, datetime
from functools import cache, partial
from typing import TYPE_CHECKING, Literal
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from pydantic import BaseModel, ConfigDict, Field, JsonValue, field_validator

from agent_contracts.runtime.tool_catalog import ToolOperation, ToolSpec, define_tool
from agent_contracts.tasks.models import SourceCitation, TaskObservation
from app.domain.clock import read_clock

if TYPE_CHECKING:
    from app.application.tasks.ports import TaskToolContext


class CalendarArguments(BaseModel):
    """默认使用工作台时区，可指定 IANA 时区。"""

    model_config = ConfigDict(extra="forbid", strict=True)
    action: Literal["today"]
    timezone: str | None = Field(default=None, min_length=1, max_length=128)

    @field_validator("timezone")
    @classmethod
    def validate_timezone(cls, value: str | None) -> str | None:
        """拒绝未知时区和路径，避免用本机时区替代指定时区。"""
        if value is not None:
            try:
                ZoneInfo(value)
            except (ValueError, ZoneInfoNotFoundError) as error:
                raise ValueError("自然日期查询需要有效 IANA 时区") from error
        return value


@cache
def calendar_tool_spec() -> ToolSpec:
    """模型声明和执行目录保留相同的单一操作身份。"""
    parameters = CalendarArguments.model_json_schema()
    selector = parameters["properties"]["action"]
    selector["enum"] = [selector.pop("const")]
    return define_tool(
        tool_ref="calendar.query",
        description="按工作台或指定的 IANA 时区查询今天的日期和星期。返回观察后继续完成用户目标。",
        parameters=parameters,
        owner=__name__,
        category="local",
        selector="action",
        operations=(ToolOperation("today", effect="clock_read", recovery="safe_retry", resources=()),),
    )


class CalendarTaskTool:
    """只读取系统时钟，保留任务可核验的日期引用。"""

    tool_ref = "calendar.query"

    def __init__(self, *, display_timezone: str, clock: Callable[[], datetime] | None = None) -> None:
        """在装配时核验时区，测试可注入时钟。"""
        self._timezone = ZoneInfo(display_timezone)
        self._clock = clock if clock is not None else partial(datetime.now, UTC)

    @property
    def definition(self) -> ToolSpec:
        """返回目录中登记的日期工具。"""
        return calendar_tool_spec()

    async def execute(self, arguments: dict[str, JsonValue], context: TaskToolContext) -> TaskObservation:
        """返回时区、当地日期和星期，时钟不可用时显式失败。"""
        try:
            args = CalendarArguments.model_validate(arguments)
        except ValueError:
            return TaskObservation(
                tool_ref=self.tool_ref, status="rejected", text="请使用 today 操作及有效 IANA 时区。",
            )
        try:
            reading = read_clock(self._clock, args.timezone or str(self._timezone))
        except Exception:
            return TaskObservation(tool_ref=self.tool_ref, status="unavailable",
                text="当前系统时间不可用，不能确定当前日期或星期。")
        observed, today = reading.observed_at, reading.day.isoformat()
        data: dict[str, JsonValue] = {"date": today, "weekday": observed.isoweekday(),
                                     "weekday_label": reading.weekday_label, "timezone": reading.timezone}
        return TaskObservation(tool_ref=self.tool_ref, status="success",
            text=f"{today}，{reading.weekday_label}（{reading.timezone}）。",
            data=data, citations=(SourceCitation(citation_id=context.step_ref + ":clock", source_ref="system_clock",
                source_version_ref=today, locator=reading.timezone, quote=today),))
