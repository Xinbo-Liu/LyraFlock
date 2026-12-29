"""把边界读取的未知值解析为调用方声明的字符串枚举，不做隐式字符串转换。"""

from __future__ import annotations

from enum import StrEnum


def parse_str_enum[EnumT: StrEnum](enum_type: type[EnumT], value: object) -> EnumT:
    """核验原值为字符串后，按所选枚举的当前成员闭集解析。

    参数:
        enum_type（type[EnumT]）表示消费者拥有的字符串枚举定义。
        value（object）表示 JSON 或字段元数据提供的未信任输入。

    返回:
        EnumT: 属于所选枚举的唯一成员。

    异常:
        ValueError: 输入不是字符串，或不属于所选枚举的成员闭集。
    """

    if not isinstance(value, str):
        raise ValueError("枚举输入必须是字符串")
    return enum_type(value)
