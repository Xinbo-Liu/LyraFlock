"""跨进程 JSON wire 使用的正 uint64 十进制文本原语。"""

from __future__ import annotations

from typing import Final

__all__ = [
    "UINT64_MAXIMUM",
    "encode_positive_uint64_decimal_v1",
    "parse_positive_uint64_decimal_v1",
]

UINT64_MAXIMUM: Final[int] = (1 << 64) - 1


def parse_positive_uint64_decimal_v1(value: object) -> int:
    """解析无符号、无前导零的 ASCII 正 uint64 十进制文本。

    参数:
        value（object）表示来自跨进程 JSON 边界的未知值。

    返回:
        int: 位于 1 到 uint64 最大值之间的内部整数。
    """

    if (
        not isinstance(value, str)
        or not value
        or value[0] not in "123456789"
        or any(character not in "0123456789" for character in value[1:])
    ):
        raise ValueError("positive uint64 decimal string invalid")
    parsed = int(value)
    if parsed > UINT64_MAXIMUM:
        raise ValueError("positive uint64 decimal string overflow")
    return parsed


def encode_positive_uint64_decimal_v1(value: object) -> str:
    """把内部正 uint64 编码为唯一的 ASCII 十进制 wire 文本。

    参数:
        value（object）表示需要写入跨进程 JSON 的内部未知值。

    返回:
        str: 无符号、无前导零的唯一 ASCII 十进制文本。
    """

    if type(value) is not int or not 1 <= value <= UINT64_MAXIMUM:
        raise ValueError("positive uint64 invalid")
    return str(value)
