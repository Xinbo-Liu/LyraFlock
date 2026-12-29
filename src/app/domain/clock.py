"""系统时钟的单次当地日期事实；不依赖模型、正文解析或外部日历。"""

from collections.abc import Callable
from dataclasses import dataclass
from datetime import date, datetime
from zoneinfo import ZoneInfo


@dataclass(frozen=True, slots=True)
class ClockReading:
    """带已验证展示时区的单次观测；自然日期有效至该时区的下一次午夜。"""

    observed_at: datetime
    timezone: str

    @property
    def day(self) -> date:
        """返回观测时点所属的当地自然日。"""
        return self.observed_at.date()

    @property
    def weekday_label(self) -> str:
        """直接给出当地星期，避免把 ISO 的周一至周日误解为从零开始。"""
        return "星期" + "一二三四五六日"[self.day.weekday()]


def read_clock(clock: Callable[[], datetime], timezone: str) -> ClockReading:
    """拒绝无时区时钟，防止宿主本地时区成为隐式时间依据。"""
    value = clock()
    if value.tzinfo is None or value.utcoffset() is None:
        raise ValueError("current_time_timezone_missing")
    return ClockReading(value.astimezone(ZoneInfo(timezone)), timezone)
