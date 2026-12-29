"""JSON 与 HTTP 响应测试共用的运行时结构收窄。"""

from __future__ import annotations

from typing import Any, Protocol, TypeGuard


class JsonResponse(Protocol):
    """只声明接口测试读取响应 JSON 所需的最小能力。"""

    def json(self) -> object:
        """同步解码响应体；返回结构与解码异常由响应实现决定。"""

        ...


def is_json_object(value: object) -> TypeGuard[dict[str, Any]]:
    """判断 ``value`` 是否为字符串键字典；接受空字典，不递归验证值的 JSON 可编码性。"""

    return isinstance(value, dict) and all(isinstance(key, str) for key in value)


def json_object(value: object, field_name: str = "value") -> dict[str, Any]:
    """按 ``is_json_object`` 断言结构并返回原字典；失败时用 ``field_name`` 定位字段。"""

    assert is_json_object(value), f"{field_name} 必须是字符串键 JSON object"
    return value


def is_json_object_list(value: object) -> TypeGuard[list[dict[str, Any]]]:
    """判断列表各项是否为字符串键字典；接受空列表，字典值不做递归校验。"""

    return isinstance(value, list) and all(is_json_object(item) for item in value)


def json_object_list(value: object, field_name: str = "value") -> list[dict[str, Any]]:
    """按 ``is_json_object_list`` 断言结构并返回原列表；失败时用 ``field_name`` 定位字段。"""

    assert is_json_object_list(value), f"{field_name} 必须是 JSON object 数组"
    return value


def json_list(value: object, field_name: str) -> list[Any]:
    """仅断言 ``value`` 是列表并返回原对象，不检查成员；失败时用 ``field_name`` 定位字段。"""

    assert isinstance(value, list), f"{field_name} 必须是 JSON list"
    return value


def json_body(response: JsonResponse) -> dict[str, Any]:
    """调用 ``response.json()``，按 ``json_object`` 检查顶层并返回原解码对象。

    解码异常原样传播；顶层结构错误以 ``body`` 定位，不校验嵌套业务字段。
    """

    return json_object(response.json(), "body")
