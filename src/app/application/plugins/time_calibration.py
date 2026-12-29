"""将服务器时间和固定轮次策略注入模型请求，不检查或改写模型输出。"""

import json
from collections.abc import Callable
from datetime import date, datetime

from agent_contracts.runtime.native_model import HostToolObservation, MessageRole, ModelMessage
from agent_runtime.context import ModelRequestContext
from app.domain.clock import read_clock
from app.schemas.time_calibration import TIME_CALIBRATION_PLUGIN_ID, TimeCalibrationSnapshot


def time_context(
    clock: Callable[[], datetime], snapshot: TimeCalibrationSnapshot, *, include_week: bool = False,
) -> ModelRequestContext:
    """将固定策略与本次真实读钟结果分别投影；禁用时两者都不进入模型请求。"""
    configuration = snapshot.configuration
    if not configuration.enabled:
        return ModelRequestContext()
    template = configuration.custom_template
    if template is None:
        instruction = ("涉及当前时间时以该读数为准，读取失败时说明限制。"
                       "用户询问今天是星期几时按 weekday_label 原文回答。"
                       "用户要求查日期或指定其他时区时调用可用的日期查询工具。"
                       "历史、假设和引文保留原日期。改写或转述时保留材料原有的时间表述。"
                       "没有提供时间就省略时间，不补写今天的日期或星期。")
    else:
        instruction = ("回答当前时间问题时，以 current_time 为准，遵循 time_guidance 中指定的时间用法和答复格式。"
                       "读取失败时说明限制。用户要求重新查日期或指定其他时区时调用可用的日期查询工具。")
    if include_week:
        instruction += ("this_week 是当前时区本周一至周日的公历对照。转述安排保留原时间措辞，"
                        "只有用户要求换算时才给出对应日期。")
    policy = ModelMessage(role=MessageRole.SYSTEM, content_text=(
        f"{TIME_CALIBRATION_PLUGIN_ID} 为每轮附带的时钟读数，仅用于需要日期或时间的回答。"
        "用户未问及时间时不额外报告日期和星期。" + instruction))
    try:
        reading = read_clock(clock, configuration.timezone)
    except (ValueError, OverflowError, OSError):
        content = json.dumps({"current_time": None, "configuration_revision": snapshot.revision})
        return ModelRequestContext((policy,), host_observation=HostToolObservation(
            TIME_CALIBRATION_PLUGIN_ID, content + "\n服务器时间不可用；涉及当前日期时说明此限制，不猜测日期。",
            after_user=True))
    observed = reading.observed_at
    timestamp = observed.isoformat(timespec="seconds")
    current: dict[str, object] = {
        "at": timestamp, "zone": reading.timezone, "weekday": observed.isoweekday(),
        "weekday_label": reading.weekday_label,
        "scope": "仅表示服务器处理本次请求的时间。可用于查时或理解相对时间，不可据此补写原文缺少的日期、星期或时刻。",
    }
    if include_week:
        # 使用同一时区的自然日。按日历序号递增，避免在跨年或夏令时边界推算秒数。
        monday = reading.day.toordinal() - reading.day.weekday()
        current["this_week"] = {
            "周" + label: date.fromordinal(monday + i).isoformat()
            for i, label in enumerate("一二三四五六日") if monday + i <= date.max.toordinal()
        }
    facts: dict[str, object] = {
        "current_time": current,
        "configuration_revision": snapshot.revision,
    }
    if template is not None:
        facts["time_guidance"] = template.format(
            timestamp=timestamp, timezone=configuration.timezone,
            date=observed.date().isoformat(), weekday=reading.weekday_label.removeprefix("星期"),
        )
    content = json.dumps(facts, ensure_ascii=False)
    return ModelRequestContext((policy,), host_observation=HostToolObservation(
        TIME_CALIBRATION_PLUGIN_ID, content, after_user=True))
