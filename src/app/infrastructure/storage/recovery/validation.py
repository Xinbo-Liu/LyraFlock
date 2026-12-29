"""校验恢复引用与 UTC 时间，并拒绝 JSON 重复键。

本模块只做值校验和时间规范化，不访问文件系统或数据库；错误只包含字段名与规则，
不回显原始引用、路径或密钥。墓碑写入与恢复流程由调用方编排。
"""

from __future__ import annotations

from datetime import UTC, datetime

from app.infrastructure.storage.errors import StorageBackupConfigurationError, StorageBackupIntegrityError
from app.schemas.common import validate_safe_reference_text


def reject_duplicate_keys(pairs: list[tuple[str, object]]) -> dict[str, object]:
    """构造严格 JSON object 并拒绝重复键。

    参数:
        pairs（list[tuple[str, object]]）表示 JSON 解码器按输入顺序提供的键值对。

    返回:
        dict[str, object]: 每个键只出现一次的普通字典。

    异常:
        ValueError: 同一 object 出现重复键时抛出，避免后值覆盖安全字段。
    """

    result: dict[str, object] = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("JSON object 包含重复键")
        result[key] = value
    return result


def validate_reference(value: str, field_name: str, *, maximum_length: int) -> str:
    """校验内部安全引用并施加调用边界长度上限。

    参数:
        value（str）表示待验证的主体、会话或其他内部引用原值。
        field_name（str）表示固定字段名，只用于形成不含原值的错误定位。
        maximum_length（int）表示该调用边界允许的最大字符数。

    返回:
        str: 去除歧义且通过空白、环境引用和凭据形态检查的原引用。

    异常:
        StorageBackupConfigurationError: 安全引用规则或长度上限不满足时抛出。
    """

    try:
        normalized = validate_safe_reference_text(value, field_name)
    except ValueError as exc:
        raise StorageBackupConfigurationError(f"{field_name} 不是合法安全引用") from exc
    if len(normalized) > maximum_length:
        raise StorageBackupConfigurationError(f"{field_name} 超过 {maximum_length} 字符")
    return normalized


def normalize_utc(value: datetime) -> datetime:
    """校验显式时间并规范为带时区 UTC 时间。

    参数:
        value（datetime）表示调用方提供的带时区时间，不以当前时间补齐缺失字段。

    返回:
        datetime: 保留同一时刻并转换为 UTC 时区的时间对象。

    异常:
        StorageBackupConfigurationError: 值不是 datetime 或缺少时区时抛出。
    """

    if not isinstance(value, datetime):
        raise StorageBackupConfigurationError("存储恢复治理时间必须是 datetime")
    if value.tzinfo is None or value.utcoffset() is None:
        raise StorageBackupConfigurationError("存储恢复治理时间必须包含时区")
    return value.astimezone(UTC)


def parse_utc_datetime(value: object, *, field_name: str) -> datetime:
    """解析必须带时区的 ISO 8601 时间文本。

    参数:
        value（object）表示待校验的时间文本。
        field_name（str）表示固定字段名，用于形成不含原值的完整性错误。

    返回:
        datetime: 成功解析并转换为 UTC 时区的时间。

    异常:
        StorageBackupIntegrityError: 类型、ISO 8601 格式或时区信息非法时抛出。
    """

    if not isinstance(value, str):
        raise StorageBackupIntegrityError(f"{field_name} 时间字段类型非法")
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError as exc:
        raise StorageBackupIntegrityError(f"{field_name} 时间格式非法") from exc
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        raise StorageBackupIntegrityError(f"{field_name} 时间缺少时区")
    return parsed.astimezone(UTC)
