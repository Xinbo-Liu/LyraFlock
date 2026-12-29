"""把文本配置规范为顺序稳定的唯一元组，并统一投影重复项。

本模块只处理调用方已经读取的内存值，不读取环境、文件或网络，也不解释 host、CIDR、模型或协议。
配置编译器、目录合同与治理脚本共同消费这里的集合规则，避免顺序和重复项语义在各边界独立漂移。
"""

from __future__ import annotations

from collections.abc import Iterable, Sequence


def duplicated_text_items(values: Iterable[str]) -> tuple[str, ...]:
    """按首次重复出现顺序返回每个重复文本一次。

    参数:
        values（Iterable[str]）表示保持业务顺序的文本迭代器。

    返回:
        tuple[str, ...]: 每个重复值仅保留首次被判定为重复时的位置；输入无重复时返回空元组。
    """

    seen: set[str] = set()
    reported: set[str] = set()
    duplicated: list[str] = []
    for value in values:
        if value in seen and value not in reported:
            duplicated.append(value)
            reported.add(value)
        seen.add(value)
    return tuple(duplicated)


def parse_unique_text_items(raw_value: object, field_name: object) -> tuple[str, ...]:
    """把逗号文本或字符串序列冻结为顺序稳定的唯一文本元组。

    参数:
        raw_value（object）表示逗号分隔文本、字符串列表/元组、空字符串或 ``None``。
        field_name（object）表示调用边界提供的未信任错误定位名称；校验后必须是稳定文本且不得包含配置原值。

    返回:
        tuple[str, ...]: 条目去除首尾空白、保持输入顺序且无重复的不可变元组；空输入返回空元组。

    异常:
        ValueError: ``field_name`` 非安全非空文本，或输入类型、条目类型、空项、重复关系非法时抛出。

    边界:
        本函数只定义通用集合形状；host、端口、CIDR、URL、队列或 SDK 标识必须由所选实现的 compiler
        继续解释，调用方不能把通过本函数等同于目标已获安全准入。
    """

    checked_field_name = _validated_field_name(field_name)
    if raw_value is None or raw_value == "":
        return ()
    items: Sequence[object]
    if isinstance(raw_value, str):
        items = raw_value.split(",")
    elif isinstance(raw_value, list | tuple):
        items = raw_value
    else:
        raise ValueError(f"{checked_field_name} 必须是逗号分隔字符串或字符串序列")
    normalized: list[str] = []
    for item in items:
        if not isinstance(item, str):
            raise ValueError(f"{checked_field_name} 只能包含字符串")
        value = item.strip()
        if not value:
            raise ValueError(f"{checked_field_name} 不得包含空条目")
        normalized.append(value)
    if len(set(normalized)) != len(normalized):
        raise ValueError(f"{checked_field_name} 不得包含重复项")
    return tuple(normalized)


def _validated_field_name(field_name: object) -> str:
    """把未信任配置字段引用收窄为稳定非空文本。

    参数:
        field_name（object）表示异常定位使用的未信任字段引用，必须是无首尾空白的非空字符串。

    返回:
        str: 可安全写入配置错误对象的字段引用。
    """

    match field_name:
        case str(checked_field_name):
            pass
        case _:
            raise ValueError("配置字段引用必须是无首尾空白的非空文本")
    if not checked_field_name or checked_field_name != checked_field_name.strip():
        raise ValueError("配置字段引用必须是无首尾空白的非空文本")
    return checked_field_name
