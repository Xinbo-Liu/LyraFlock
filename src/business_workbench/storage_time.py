"""工作台外部秒数合同与 PostgreSQL UTC 整数微秒之间的显式转换。"""

import math
from decimal import ROUND_HALF_EVEN, Decimal


def timestamp_microseconds(value: float) -> int:
    """按十进制秒数四舍六入五取偶到微秒；拒绝非有限时间，不隐式保留亚微秒。"""
    if isinstance(value, bool) or not isinstance(value, float | int) or not math.isfinite(value):
        raise ValueError("workbench_timestamp_invalid")
    return int((Decimal(str(value)) * 1_000_000).to_integral_value(rounding=ROUND_HALF_EVEN))


def microseconds_timestamp(value: int) -> float:
    """数据库必须返回整数微秒，外部会话合同仍返回 UTC 秒数。"""
    if isinstance(value, bool) or not isinstance(value, int):
        raise ValueError("workbench_timestamp_invalid")
    return value / 1_000_000
