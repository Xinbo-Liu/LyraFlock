"""跨实现 compiled profile 使用的深度不可变值对象校验。

模型提供方编译器由注册项扩展，运行计划长期持有其编译结果。若扩展返回普通 Protocol 对象或
frozen 外壳内嵌可变容器，准备后即可产生 readiness、审计与实际调用目标不一致的 TOCTOU。
本模块只验证值对象结构，不理解协议字段或创建资源。
"""

from __future__ import annotations

from dataclasses import fields, is_dataclass
from enum import Enum
from ipaddress import IPv4Address, IPv4Network, IPv6Address, IPv6Network
from typing import TYPE_CHECKING, TypeGuard

if TYPE_CHECKING:
    from _typeshed import DataclassInstance

_SCALAR_TYPES = (str, bytes, int, float, bool, type(None))
_IPADDRESS_TYPES = (IPv4Address, IPv6Address, IPv4Network, IPv6Network)


def require_deeply_immutable_dataclass(value: object, field_name: object) -> None:
    """要求扩展编译结果是 ``frozen + slots`` 且成员可递归冻结的 dataclass。

    参数:
        value（object）表示实现编译器返回的 profile。
        field_name（object）表示脱敏错误中的未信任字段定位；校验后必须是稳定文本且不得包含配置原值。

    返回:
        None: 整个对象图仅由不可变标量、枚举、IP 值、tuple、frozenset 与冻结 dataclass 组成时返回。

    异常:
        ValueError: 根对象不是冻结 slots dataclass，或任意成员包含 list、dict、set、可变自定义对象时抛出。

    边界:
        不序列化值或调用 ``repr``。字段读取和集合遍历仍使用输入类型的 Python 协议，
        因而扩展实现必须受信；该检查约束配置值形态，不提供代码执行隔离。
    """

    checked_field_name = _validated_field_name(field_name)
    _require_immutable_value(value, checked_field_name, require_dataclass=True, seen=set())


def _validated_field_name(field_name: object) -> str:
    """返回无首尾空白的非空字段定位；非法输入抛出固定 ValueError。"""

    match field_name:
        case str(checked_field_name):
            pass
        case _:
            raise ValueError("不可变 profile 字段定位非法")
    if not checked_field_name or checked_field_name != checked_field_name.strip():
        raise ValueError("不可变 profile 字段定位非法")
    return checked_field_name


def _require_immutable_value(
    value: object,
    field_name: str,
    *,
    require_dataclass: bool,
    seen: set[int],
) -> None:
    """递归检查支持的配置值形态，并拒绝当前遍历路径中的循环。

    参数:
        value（object）表示当前递归节点。
        field_name（str）表示固定脱敏字段定位。
        require_dataclass（bool）表示当前节点是否必须是 compiled profile 根 dataclass。
        seen（set[int]）表示当前递归路径中的对象身份，用于拒绝循环引用。

    返回:
        None: 当前节点及全部子节点满足不可变闭集时返回。

    异常:
        ValueError: 节点类型可变、dataclass 未冻结/未使用 slots，或对象图形成循环时抛出。
    """

    if not require_dataclass and isinstance(value, _SCALAR_TYPES + _IPADDRESS_TYPES + (Enum,)):
        return
    if not require_dataclass and isinstance(value, tuple | frozenset):
        identity = id(value)
        if identity in seen:
            raise ValueError(f"{field_name} compiled profile 不得形成循环引用")
        seen.add(identity)
        try:
            for item in value:
                _require_immutable_value(item, field_name, require_dataclass=False, seen=seen)
        finally:
            seen.remove(identity)
        return
    if not _is_dataclass_instance(value):
        raise ValueError(f"{field_name} compiled profile 必须是深度不可变 dataclass")
    value_type = type(value)
    dataclass_params = getattr(value_type, "__dataclass_params__", None)
    if getattr(dataclass_params, "frozen", False) is not True or "__slots__" not in vars(value_type):
        raise ValueError(f"{field_name} compiled profile 必须声明 frozen=True, slots=True")
    identity = id(value)
    if identity in seen:
        raise ValueError(f"{field_name} compiled profile 不得形成循环引用")
    seen.add(identity)
    try:
        for item in fields(value):
            _require_immutable_value(
                getattr(value, item.name),
                field_name,
                require_dataclass=False,
                seen=seen,
            )
    finally:
        seen.remove(identity)


def _is_dataclass_instance(value: object) -> TypeGuard[DataclassInstance]:
    """识别 dataclass 实例，并排除 dataclass 类对象。"""

    is_instance: bool = not isinstance(value, type) and is_dataclass(value)
    return is_instance
