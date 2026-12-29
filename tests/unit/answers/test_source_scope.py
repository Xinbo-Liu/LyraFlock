"""同会话历史回读保持授权、消息顺序和原字段。"""

import pytest
from pydantic import JsonValue

from app.application.answers.quantity_units import display_units_for


@pytest.mark.parametrize("name", ("北岸医院", "北岸公司", "北岸大学", "北岸展馆"))
def test_display_uses_only_the_named_record_and_its_current_unit(name: str) -> None:
    wanted = f"按{name}的距离单位约定核对。"
    earlier: dict[str, JsonValue] = {"role": "user", "source_message_id": "a", "agreement_sequence": 1,
               "text": f"{name}的距离单位为厘米。"}
    current: dict[str, JsonValue] = {"role": "user", "source_message_id": "b", "agreement_sequence": 3,
               "text": f"{name}的距离单位改为米。"}
    assert display_units_for((wanted,), [current, earlier]) == {"米": "米"}
    assert display_units_for((wanted, "撤销距离单位约定。"), [earlier, current]) == {}
    assert display_units_for(("按北岸的距离单位约定核对。",), [current]) == {}
    invalid: list[dict[str, JsonValue]] = [{"role": "assistant"}, {"source_message_id": ""}, {"agreement_sequence": -1}]
    for other in invalid:
        assert display_units_for((wanted,), [{**current, **other}]) == {}


def test_retraction_updates_the_latest_field_across_supplements() -> None:
    statements = ("温度单位为摄氏度。", "采样周期为一秒。", "撤销该约定。")
    assert display_units_for(statements) == {"摄氏度": "摄氏度"}
