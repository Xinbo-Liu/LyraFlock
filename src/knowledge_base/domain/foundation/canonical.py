"""领域记录共用的规范对象、自身摘要与标量校验；不依赖导入、查询或控制用例。"""
from __future__ import annotations

import re
import unicodedata
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
from hashlib import sha256
from typing import Final, TypeGuard

from agent_contracts.knowledge.primitives import (
    KnowledgeContractError,
    canonical_json_bytes_v1,
    decode_canonical_json_object_v1,
    require_scalar_unicode_v1,
)

_SHA256_TEXT: Final[re.Pattern[str]] = re.compile(r"sha256:[0-9a-f]{64}")


_RFC3339_MICROSECOND_UTC: Final[re.Pattern[str]] = re.compile(
    r"[0-9]{4}-(?:0[1-9]|1[0-2])-(?:0[1-9]|[12][0-9]|3[01])T" r"(?:[01][0-9]|2[0-3]):[0-5][0-9]:[0-5][0-9]\.[0-9]{6}Z"
)


_CONTROL_CHARACTER: Final[re.Pattern[str]] = re.compile(r"[\x00-\x1f\x7f]")


_MAX_SAFE_INTEGER: Final[int] = (1 << 53) - 1


@dataclass(frozen=True, slots=True)
class CanonicalSelfDigestObjectV1:
    """一份带自身 SHA-256 字段的原样规范 JSON 对象。"""

    full_canonical_bytes: bytes
    digest_input_canonical_bytes: bytes
    digest_field: str
    digest: str

    @classmethod
    def from_mapping(
        cls,
        value: Mapping[str, object],
        *,
        digest_field: str,
        field_name: str,
    ) -> CanonicalSelfDigestObjectV1:
        """从同一份私有规范快照验证并保存完整对象与自身摘要输入。

        参数:
            value（Mapping[str, object]）表示待执行结构、范围或标识格式校验的输入值。
            digest_field（str）表示承载摘要的固定记录字段名称。
            field_name（str）表示错误信息和记录中使用的固定字段名称。

        返回:
            CanonicalSelfDigestObjectV1: 绑定同一规范快照的完整字节、摘要输入及摘要值的对象。
        """

        full_bytes = canonical_json_bytes_v1(value)
        snapshot = decode_canonical_json_object_v1(full_bytes, field_name=field_name)
        digest_text = require_sha256_v1(
            snapshot.get(digest_field),
            field_name=f"{field_name}.{digest_field}",
        )
        digest_input = dict(snapshot)
        del digest_input[digest_field]
        digest_input_bytes = canonical_json_bytes_v1(digest_input)
        actual_digest = f"sha256:{sha256(digest_input_bytes).hexdigest()}"
        if actual_digest != digest_text:
            raise KnowledgeContractError(f"{field_name} 自身摘要与规范输入字节不一致")
        return cls(
            full_canonical_bytes=full_bytes,
            digest_input_canonical_bytes=digest_input_bytes,
            digest_field=digest_field,
            digest=digest_text,
        )

    def validation_envelope(self) -> dict[str, str]:
        """形成数据库二次核验使用的两份原字节，不携带业务旁路字段。

        返回:
            dict[str, str]: 包含完整对象字节和摘要输入字节两份十六进制文本的核验参数。
        """

        return {
            "full_canonical_bytes_hex": self.full_canonical_bytes.hex(),
            "digest_input_canonical_bytes_hex": self.digest_input_canonical_bytes.hex(),
        }


def require_nfc_text_v1(value: object, *, field_name: str, maximum_scalars: int) -> str:
    """返回非空 NFC 标量文本并执行固定长度和控制字符检查。"""

    if not isinstance(value, str) or not value or len(value) > maximum_scalars:
        raise KnowledgeContractError(f"{field_name} 必须是 1..{maximum_scalars} 个标量的文本")
    require_scalar_unicode_v1(value, field_name=field_name)
    if unicodedata.normalize("NFC", value) != value or _CONTROL_CHARACTER.search(value):
        raise KnowledgeContractError(f"{field_name} 必须是无控制字符的 NFC 文本")
    return value


def is_sha256_v1(value: object) -> TypeGuard[str]:
    """判断值是否由 sha256: 前缀及 64 个小写十六进制字符组成。"""
    return isinstance(value, str) and _SHA256_TEXT.fullmatch(value) is not None


def require_sha256_v1(value: object, *, field_name: str) -> str:
    """返回带算法前缀的小写 SHA-256 文本。"""

    if not is_sha256_v1(value):
        raise KnowledgeContractError(f"{field_name} 必须为 sha256: 加 64 位小写十六进制")
    return value


def require_uint_v1(
    value: object,
    *,
    field_name: str,
    minimum: int = 0,
    maximum: int = _MAX_SAFE_INTEGER,
) -> int:
    """返回 JSON 安全范围内的非布尔整数。"""

    if type(value) is not int or not minimum <= value <= maximum:
        raise KnowledgeContractError(f"{field_name} 必须是 {minimum}..{maximum} 的整数")
    return value


def require_enum_text_v1(value: object, allowed: set[str], *, field_name: str) -> str:
    """返回冻结枚举文本。"""

    if not isinstance(value, str) or value not in allowed:
        raise KnowledgeContractError(f"{field_name} 不在冻结枚举中")
    return value


def require_exact_fields_v1(
    value: Mapping[str, object],
    expected: frozenset[str],
    *,
    field_name: str,
) -> None:
    """拒绝缺少字段或额外字段。"""

    if set(value) != expected:
        raise KnowledgeContractError(f"{field_name} 字段集合不完整或包含额外字段")


def require_mapping_v1(value: object, *, field_name: str) -> Mapping[str, object]:
    """返回文本键 JSON 对象。"""

    if not isinstance(value, Mapping):
        raise KnowledgeContractError(f"{field_name} 必须是 JSON 对象")
    result: dict[str, object] = {}
    for key, nested in value.items():
        if not isinstance(key, str):
            raise KnowledgeContractError(f"{field_name} 必须是 JSON 对象")
        result[key] = nested
    return result


def require_object_sequence_v1(
    value: object,
    *,
    field_name: str,
    maximum: int,
    minimum: int = 1,
) -> tuple[Mapping[str, object], ...]:
    """返回指定数量范围内的文本键对象，不让可空权利集放宽其他必填集合。"""

    if not isinstance(value, Sequence) or isinstance(value, str | bytes | bytearray):
        raise KnowledgeContractError(f"{field_name} 必须是 JSON 数组")
    if not minimum <= len(value) <= maximum:
        raise KnowledgeContractError(f"{field_name} 数量必须为 {minimum}..{maximum}")
    return tuple(require_mapping_v1(item, field_name=f"{field_name}[]") for item in value)


def require_sorted_unique_texts_v1(value: object, *, field_name: str, maximum: int) -> tuple[str, ...]:
    """返回按 UTF-8 字节严格递增的无重复文本数组。"""

    if not isinstance(value, Sequence) or isinstance(value, str | bytes | bytearray):
        raise KnowledgeContractError(f"{field_name} 必须是文本数组")
    if len(value) > maximum:
        raise KnowledgeContractError(f"{field_name} 数量或元素类型不合法")
    text_items: list[str] = []
    for item in value:
        if not isinstance(item, str):
            raise KnowledgeContractError(f"{field_name} 数量或元素类型不合法")
        text_items.append(item)
    items = tuple(text_items)
    for item in items:
        require_nfc_text_v1(item, field_name=f"{field_name}[]", maximum_scalars=256)
    if list(items) != sorted(items, key=lambda item: item.encode("utf-8")) or len(set(items)) != len(items):
        raise KnowledgeContractError(f"{field_name} 未按 UTF-8 字节严格递增")
    return items


def require_utc_text_v1(value: object, *, field_name: str) -> str:
    """返回以 Z 结尾且可解析的 UTC 时间文本。"""

    if not isinstance(value, str) or not value.endswith("Z"):
        raise KnowledgeContractError(f"{field_name} 必须为以 Z 结尾的 UTC 时间")
    parse_utc_v1(value, field_name=field_name)
    return value


def parse_utc_v1(value: object, *, field_name: str) -> datetime:
    """解析以 Z 结尾的有限 UTC 时间。"""

    if not isinstance(value, str) or _RFC3339_MICROSECOND_UTC.fullmatch(value) is None:
        raise KnowledgeContractError(f"{field_name} 必须为带六位微秒和 Z 的 RFC 3339 UTC 时间")
    try:
        parsed = datetime.fromisoformat(f"{value[:-1]}+00:00")
    except ValueError:
        raise KnowledgeContractError(f"{field_name} 不是有效 UTC 时间") from None
    offset = parsed.utcoffset()
    if offset is None or offset.total_seconds() != 0:
        raise KnowledgeContractError(f"{field_name} 必须为 UTC 时间")
    return parsed
