"""时间策略、每次调用的真实时点及无输出审核的应用行为。"""

import asyncio
import json
from datetime import UTC, datetime, timedelta

import pytest
from pydantic import ValidationError

from app.application.plugins.time_calibration import time_context
from app.application.tasks.models import TaskState
from app.schemas.time_calibration import TimeCalibrationConfiguration, TimeCalibrationSnapshot
from tests.unit.tasks.support import Clock, ScriptModel, native_assistant_turn, setup_run


@pytest.mark.parametrize(("at", "zone", "monday", "saturday", "sunday"), [
    ("2026-12-22T12:30:00+00:00", "Asia/Shanghai", "2026-12-21", "2026-12-26", "2026-12-27"),
    ("2026-12-28T01:00:00+00:00", "America/New_York", "2026-12-21", "2026-12-26", "2026-12-27"),
    ("2026-12-28T01:00:00+00:00", "Asia/Shanghai", "2026-12-28", "2027-01-02", "2027-01-03"),
    ("2024-02-29T08:00:00+00:00", "UTC", "2024-02-26", "2024-03-02", "2024-03-03"),
])
def test_week_facts_use_one_local_reading(at: str, zone: str, monday: str, saturday: str, sunday: str) -> None:
    """周历由本次读钟直接得到，覆盖跨年、闰日与当地尚未换周的情况。"""
    snapshot = TimeCalibrationSnapshot(configuration=TimeCalibrationConfiguration(timezone=zone))
    observed = iter([datetime.fromisoformat(at)])
    current = time_context(lambda: next(observed), snapshot, include_week=True).host_observation
    assert current
    reading = json.loads(current.content_text)["current_time"]
    assert "处理本次请求" in reading["scope"] and "不可据此补写" in reading["scope"]
    week = reading["this_week"]
    assert len(week) == 7 and week["周一"] == monday and week["周六"] == saturday and week["周日"] == sunday
    ordinary = time_context(lambda: datetime.fromisoformat(at), snapshot).host_observation
    assert ordinary and "this_week" not in json.loads(ordinary.content_text)["current_time"]
    assert json.loads(ordinary.content_text)["current_time"]["scope"] == reading["scope"]
    disabled = TimeCalibrationSnapshot(configuration=TimeCalibrationConfiguration(enabled=False))
    assert time_context(lambda: next(observed), disabled, include_week=True).host_observation is None


def test_each_call_reads_current_time_with_frozen_policy() -> None:
    """同一策略跨日仍提供新时间，模板与机器字段采用同一个时钟观测。"""
    clock = Clock()
    clock.now = datetime(2026, 11, 10, 15, 59, 59, tzinfo=UTC)
    snapshot = TimeCalibrationSnapshot(
        revision=7,
        configuration=TimeCalibrationConfiguration(template="{timestamp} / {date} / {timezone} / 星期{weekday}"),
    )
    before = time_context(clock, snapshot)
    clock.now += timedelta(seconds=2)
    after = time_context(clock, snapshot)
    assert before.messages == after.messages
    assert snapshot.configuration.template not in before.messages[0].content_text
    assert before.host_observation is not None and after.host_observation is not None
    assert json.loads(before.host_observation.content_text)["current_time"]["at"] == "2026-11-10T23:59:59+08:00"
    facts = json.loads(after.host_observation.content_text)
    assert facts["current_time"]["at"] == "2026-11-11T00:00:01+08:00"
    assert facts["current_time"]["weekday"] == 3 and facts["current_time"]["weekday_label"] == "星期三"
    assert json.loads(before.host_observation.content_text)["current_time"]["weekday_label"] == "星期二"
    assert facts["configuration_revision"] == 7
    assert facts["time_guidance"] == "2026-11-11T00:00:01+08:00 / 2026-11-11 / Asia/Shanghai / 星期三"
    long_template = "甲" * 4085 + "{date}"
    long = time_context(clock, TimeCalibrationSnapshot(
        configuration=TimeCalibrationConfiguration(template=long_template)))
    assert long.messages == after.messages and long.host_observation is not None
    assert json.loads(long.host_observation.content_text)["time_guidance"] == "甲" * 4085 + "2026-11-11"


def test_disabled_clock_is_not_read_and_timezone_does_not_follow_host() -> None:
    """禁用配置不读时钟；显式时区决定当地日期。"""

    def forbidden() -> datetime:
        raise AssertionError("禁用时不应读取时钟")

    disabled = time_context(forbidden, TimeCalibrationSnapshot(
        configuration=TimeCalibrationConfiguration(enabled=False)))
    assert disabled.messages == () and disabled.host_observation is None
    message = time_context(
        lambda: datetime(2026, 11, 11, 0, 0, tzinfo=UTC),
        TimeCalibrationSnapshot(configuration=TimeCalibrationConfiguration(timezone="America/New_York")),
    ).host_observation
    assert message is not None
    assert json.loads(message.content_text)["current_time"]["at"] == "2026-11-10T19:00:00-05:00"


@pytest.mark.parametrize(
    "template",
    [
        pytest.param("{timestamp.year}", id="attribute"),
        pytest.param("{date[0]}", id="index"),
        pytest.param("{timestamp!r}", id="conversion"),
        pytest.param("{date:>10000}", id="format"),
        pytest.param("{}", id="position"),
        pytest.param("{unknown}", id="unknown"),
        pytest.param("{", id="unclosed"),
        pytest.param(" ", id="blank"),
    ],
)
def test_template_accepts_only_bounded_plain_variables(template: str) -> None:
    with pytest.raises(ValidationError):
        TimeCalibrationConfiguration(template=template)


def test_invalid_timezone_and_unavailable_clock_are_explicit() -> None:
    with pytest.raises(ValidationError):
        TimeCalibrationConfiguration(timezone="invalid/timezone")
    message = time_context(lambda: datetime(2026, 11, 11), TimeCalibrationSnapshot()).host_observation
    assert message is not None
    assert json.loads(message.content_text.splitlines()[0])["current_time"] is None
    assert "不可用" in message.content_text


def test_date_text_does_not_trigger_output_review_or_regeneration() -> None:
    """应用保留模型原文；时间策略只影响完整模型请求，不添加日期语义拒绝。"""

    async def scenario() -> None:
        body = "故事里今天是 2040-01-01。"
        model = ScriptModel(native_assistant_turn(body))
        runner, store, _, _, run = await setup_run(model)
        run = run.model_copy(update={"goal": "写一句包含日期的故事"})
        store.runs[run.task_ref] = run
        result = await runner.run(run)
        assert result.state is TaskState.COMPLETED and result.result is not None
        assert result.result.text == body and result.round.model_calls == 1
        observation = model.requests[0].host_observation
        assert observation is not None and observation.tool_ref == "time_calibration"
        facts = json.loads(observation.content_text)
        assert facts.keys() == {"current_time", "configuration_revision"}
        assert facts["current_time"]["zone"] == "Asia/Shanghai"
        stored = [json.loads(step.input_json) for step in store.journal[run.task_ref] if step.kind == "model"]
        assert stored[0]["host_observation"]["content_text"] == observation.content_text
        assert run.round.tool_calls == result.round.tool_calls == 0

    asyncio.run(scenario())
