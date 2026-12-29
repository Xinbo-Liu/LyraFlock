"""解析及稳定编码应用与网关共有的严格 JSON；不承担文件权限、传输限额或业务根类型校验。"""

from __future__ import annotations

import json
import math
from typing import NoReturn

type JsonValue = None | bool | int | float | str | list[JsonValue] | dict[str, JsonValue]

_CANONICAL_ENCODER = json.JSONEncoder(ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False)


class StrictJsonError(ValueError):
    """表示 JSON 输入违反严格解析或来源读取合同；消息不包含原始输入。"""


def validate_json_path(value: object) -> object:
    """路径保留原 JSON 字符串键，只接受非负整数下标，不把布尔值当作下标。"""
    if not isinstance(value, list | tuple) or any(
        type(part) is not str and (type(part) is not int or part < 0) for part in value
    ):
        raise ValueError("json_path_invalid")
    return value


def dumps_canonical_json(value: object) -> str:
    """稳定编码通用 JSON，保留有限浮点原类型与数值，拒绝非有限数和非法 Unicode。

    使用固定键排序、紧凑分隔符和 Unicode 原文输出；不借用知识冻结合同的整数值域或转型规则。
    """
    text = _CANONICAL_ENCODER.encode(value)
    if not text.isascii():
        text.encode("utf-8")
    return text


def canonical_json_bytes(value: object) -> bytes:
    """按相同的键序与数值规则输出严格 UTF-8 字节，供传输、限长与摘要计算使用。"""
    return _CANONICAL_ENCODER.encode(value).encode("utf-8")


def loads_strict_json(text: object) -> object:
    """解析不允许重复 key、非有限数及解析器结构容量溢出的 JSON 文本。

    参数:
        text（object）表示来源边界传入的未信任值；本函数先确认它是 ``str``，再执行 JSON 解码。

    返回:
        object: 标准 JSON 对应的 Python 标量、列表或字典。

    异常:
        StrictJsonError: 输入不是字符串、JSON 语法非法、任意嵌套 object 含重复 key，或出现
            ``NaN``/``Infinity``、数值转换溢出或解析器结构容量耗尽时抛出；异常不包含原始值。
    """

    if not isinstance(text, str):
        raise StrictJsonError("严格 JSON 输入必须是文本")
    try:
        return json.loads(
            text,
            object_pairs_hook=_unique_object,
            parse_constant=_reject_non_finite_constant,
            parse_float=_parse_finite_float,
        )
    except StrictJsonError:
        raise
    except (TypeError, ValueError, RecursionError) as exc:
        raise StrictJsonError("严格 JSON 文本无法解析") from exc


def _unique_object(pairs: list[tuple[str, object]]) -> dict[str, object]:
    """把 JSON object pair 序列转换为不允许重复 key 的字典。

    参数:
        pairs（list[tuple[str, object]]）表示标准库按原顺序提供的当前 object 键值对。

    返回:
        dict[str, object]: 保持原顺序且 key 唯一的 object。

    异常:
        StrictJsonError: 当前 object 任一 key 重复时抛出，不回显 key 或对应值。
    """

    result: dict[str, object] = {}
    for key, value in pairs:
        if key in result:
            raise StrictJsonError("严格 JSON object 含重复 key")
        result[key] = value
    return result


def _parse_finite_float(value: str) -> float:
    """在数值 token 转换时拒绝指数溢出，有限值保留标准浮点精度与下溢语义。

    参数:
        value（str）表示标准 JSON 解析器识别出的浮点数 token。

    返回:
        float: 与标准转换相同的有限浮点数，不另行遍历已经解码的对象树。
    """

    result = float(value)
    if not math.isfinite(result):
        raise StrictJsonError("严格 JSON 不允许非有限数值")
    return result


def _reject_non_finite_constant(_value: str) -> NoReturn:
    """拒绝 Python JSON 解码器额外接受的非标准数值常量。

    参数:
        _value（str）表示解码器识别的 ``NaN`` 或正负 ``Infinity`` 文本；内容不会进入异常。

    返回:
        NoReturn: 本函数固定抛出异常。

    异常:
        StrictJsonError: 每次调用均抛出。
    """

    raise StrictJsonError("严格 JSON 不允许非有限数值")
