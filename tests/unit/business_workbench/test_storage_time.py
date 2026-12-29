"""工作台对外float秒与PG整数UTC微秒之间采用明确的十进制半偶数舍入。"""

import math

import pytest

from business_workbench.storage_time import microseconds_timestamp, timestamp_microseconds


@pytest.mark.parametrize(
    "value,expected",
    [
        (0.0000005, 0),
        (0.0000015, 2),
        (-0.0000015, -2),
        (1_000_000.123456, 1_000_000_123456),
    ],
)
def test_timestamp_encoding_uses_explicit_half_even(value: float, expected: int) -> None:
    assert timestamp_microseconds(value) == expected
    assert timestamp_microseconds(microseconds_timestamp(expected)) == expected


@pytest.mark.parametrize("value", [True, math.nan, math.inf, -math.inf])
def test_timestamp_encoding_rejects_invalid_clock(value: float) -> None:
    with pytest.raises(ValueError):
        timestamp_microseconds(value)
