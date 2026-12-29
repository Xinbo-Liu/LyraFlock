"""严格读取 PostgreSQL 返回值，拒绝用 ``str`` 或 ``int`` 强转掩盖 BLOB、布尔和错误亲和类型。

数据库列类型不等于运行时类型保证；持久化 DTO 和 Schema 验证使用本模块拒绝 BLOB、数字或布尔值
被 ``str()``、``int()`` 等构造器伪装成合法业务字段。函数只判断存储类型与可空性，不复制领域规则。
"""

from __future__ import annotations


class RecordValueError(RuntimeError):
    """持久字段的实际存储类型不符合当前读取合同。"""


def required_record_text(value: object, field_name: str) -> str:
    """读取一个必填 PostgreSQL TEXT 值。

    参数:
        value（object）表示驱动返回的未信任字段值。
        field_name（str）表示固定 ``table.column`` 名称，用于脱敏定位。

    返回:
        str: 保持原样的文本；空字符串是否允许由领域调用方继续判断。

    异常:
        RecordValueError: 实际值不是 ``str`` 时抛出。
    """
    if not isinstance(value, str):
        raise RecordValueError(f"{field_name} 不是 PostgreSQL TEXT")
    return value


def optional_record_text(value: object, field_name: str) -> str | None:
    """读取一个可空 PostgreSQL TEXT 值。

    参数:
        value（object）表示驱动返回的文本或 ``None``。
        field_name（str）表示固定 ``table.column`` 名称。

    返回:
        str | None: SQL NULL 保持为空，否则返回未经转换的文本。
    """
    return None if value is None else required_record_text(value, field_name)


def required_record_integer(value: object, field_name: str) -> int:
    """读取一个必填 PostgreSQL BIGINT 值并拒绝 Python ``bool``。

    参数:
        value（object）表示驱动返回的未信任字段值。
        field_name（str）表示固定 ``table.column`` 名称。

    返回:
        int: 未经数值强制转换的整数。

    异常:
        RecordValueError: 实际值不是纯 ``int`` 或是 ``bool`` 时抛出。
    """
    if not isinstance(value, int) or isinstance(value, bool):
        raise RecordValueError(f"{field_name} 不是 PostgreSQL BIGINT")
    return value


def optional_record_integer(value: object, field_name: str) -> int | None:
    """读取一个可空 PostgreSQL BIGINT 值。

    参数:
        value（object）表示驱动返回的整数或 ``None``。
        field_name（str）表示固定 ``table.column`` 名称。

    返回:
        int | None: SQL NULL 保持为空，否则返回未经转换的整数。
    """
    return None if value is None else required_record_integer(value, field_name)
