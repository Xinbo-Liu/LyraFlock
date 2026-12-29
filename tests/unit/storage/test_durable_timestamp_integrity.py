"""UTC 整数微秒的精确往返与损坏值的脱敏定位。"""

from datetime import UTC, datetime, timedelta, timezone
from typing import cast

import pytest

from app.infrastructure.app_schema import ConversationSchemaError
from app.infrastructure.conversation_store.json_codec import dump_datetime, load_datetime


@pytest.mark.parametrize(
    "raw", ["private-corrupt-time", "2026-07-10T09:00:00", b"private-blob", True, 1.5, 2**63, -(2**63)]
)
def test_timestamp_mapper_locates_column_without_echoing_value(raw: object) -> None:
    """驱动边界严格拒绝非整数和超出 datetime 的整数，不强转或回显敏感值。"""
    with pytest.raises(ConversationSchemaError) as captured:
        # 负向类型测试：把非整数持久时间传入严格微秒读取器，确认不会强转或回显原值。
        load_datetime(cast(int, raw), field_name="conversations.created_at")
    assert "conversations.created_at" in str(captured.value)
    assert str(raw) not in str(captured.value)


@pytest.mark.parametrize(
    "value,expected",
    [
        (datetime(1, 1, 1, 14, tzinfo=timezone(timedelta(hours=14))), datetime.min.replace(tzinfo=UTC)),
        (
            datetime(9999, 12, 31, 9, 59, 59, 999999, tzinfo=timezone(timedelta(hours=-14))),
            datetime.max.replace(tzinfo=UTC),
        ),
    ],
)
def test_utc_microseconds_preserve_representable_boundary_values(value: datetime, expected: datetime) -> None:
    """极值年份与非 UTC 输入均逐微秒往返，无浮点 timestamp 舍入。"""
    assert load_datetime(dump_datetime(value), field_name="conversations.created_at") == expected
