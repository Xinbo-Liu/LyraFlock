"""会话 PostgreSQL 字段形状、格式异常和 UTC 时间的存储边界。

读取统一消费应用层的 ``version/kind/payload`` 格式；坏格式、错误类型或非当前版本一律
失败关闭。本模块不理解业务 DTO，具体 Pydantic 校验仍由 Store 行映射边界完成。

完成态幂等响应的 payload 直接复用公开 ConversationMessageData，由 Store 行映射验证业务字段。
存储只接受当前 JSON 格式与精确会话 Schema；格式或结构不符时失败，不转换或改写记录。
"""

from datetime import datetime
from typing import Any

from app.application.conversation.durable_json import ConversationPayloadError, load_versioned_json
from app.infrastructure.app_schema import ConversationSchemaError


def load_json_object(payload: str, *, expected_kind: str | None = None) -> dict[str, Any]:
    """读取持久化 JSON 对象中的 object 类型 payload。

    参数:
        payload（str）表示数据库 JSON 文本。
        expected_kind（str | None）表示 持久化 JSON 中 kind 必须匹配的字段类型。

    返回:
        dict[str, Any]: 解封后的对象。

    异常:
        ConversationSchemaError: JSON 语法、版本、kind、完整字段集合或 object 类型 payload 不符合要求时抛出。
    """
    loaded = _load_versioned_json(payload, expected_kind=expected_kind)
    if isinstance(loaded, dict):
        return loaded
    raise ConversationSchemaError("PostgreSQL durable JSON payload 不是 object")


def load_json_array(payload: str, *, expected_kind: str | None = None) -> list[Any]:
    """读取持久化 JSON 对象中的 array 类型 payload。

    参数:
        payload（str）表示数据库 JSON 文本。
        expected_kind（str | None）表示 持久化 JSON 中 kind 必须匹配的字段类型。

    返回:
        list[Any]: 解封数组。

    异常:
        ConversationSchemaError: JSON 语法、版本、kind、完整字段集合或 array 类型 payload 不符合要求时抛出。
    """
    loaded = _load_versioned_json(payload, expected_kind=expected_kind)
    if isinstance(loaded, list):
        return loaded
    raise ConversationSchemaError("PostgreSQL durable JSON payload 不是 array")


def _load_versioned_json(payload: str, *, expected_kind: str | None) -> object:
    """解析并严格校验当前 version/kind/payload 持久化 JSON 格式。

    参数:
        payload（str）表示数据库 JSON 文本。
        expected_kind（str | None）表示期望的字段级类型。

    返回:
        object: 解封后的 payload。

    异常:
        ConversationSchemaError: JSON、持久化 JSON 字段结构、版本或 kind 不符合当前合同时抛出。
    """
    try:
        return load_versioned_json(payload, expected_kind=expected_kind)
    except ConversationPayloadError as error:
        messages = {
            "json_invalid": "PostgreSQL durable JSON payload 无法解析",
            "envelope_invalid": "PostgreSQL durable JSON 必须使用当前 version/kind/payload envelope",
            "version_or_kind_invalid": "PostgreSQL durable JSON envelope 版本或 kind 非法",
            "kind_mismatch": "PostgreSQL durable JSON envelope kind 不匹配",
        }
        raise ConversationSchemaError(messages[str(error)]) from error


def dump_datetime(value: datetime) -> int:
    """把明确时区的时间转换为精确 UTC 整数微秒，不使用浮点 timestamp。"""
    from app.infrastructure.postgres import utc_microseconds

    return utc_microseconds(value)


def dump_optional_datetime(value: datetime | None) -> int | None:
    """保持 SQL NULL，其余时间按统一微秒规则持久化。"""
    return None if value is None else dump_datetime(value)


def load_datetime(value: int, *, field_name: str) -> datetime:
    """严格读取 BIGINT 时间列；错误仅报告固定字段名。"""
    from app.infrastructure.postgres import datetime_from_microseconds

    if type(value) is not int:
        raise ConversationSchemaError(f"{field_name} 必须为 UTC 整数微秒")
    try:
        return datetime_from_microseconds(value)
    except (ValueError, OverflowError) as exc:
        raise ConversationSchemaError(f"{field_name} 时间越界") from exc


def load_optional_datetime(value: int | None, *, field_name: str) -> datetime | None:
    """只把 SQL NULL 解释为空时间，不宽松接受文本或浮点数。"""
    return None if value is None else load_datetime(value, field_name=field_name)
