"""资料处理父操作在 launcher、broker 与父容器之间共享的唯一身份。"""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from hashlib import sha256
from typing import Final

from agent_contracts.knowledge.primitives import (
    KnowledgeContractError,
    canonical_json_bytes_v1,
    decode_canonical_json_object_v1,
)
from knowledge_base.domain.foundation.wire_uint64 import (
    UINT64_MAXIMUM,
    encode_positive_uint64_decimal_v1,
    parse_positive_uint64_decimal_v1,
)

__all__ = [
    "IMPORT_OPERATION_DEADLINE_SECONDS_V1",
    "ImportOperationIdentityV1",
    "decode_import_operation_identity_v1",
]

IMPORT_OPERATION_DEADLINE_SECONDS_V1: Final[int] = 691_200
_IMPORT_OPERATION_DEADLINE_NS_V1: Final[int] = IMPORT_OPERATION_DEADLINE_SECONDS_V1 * 1_000_000_000
_OPERATION_IDENTITY_FIELDS_V1: Final[frozenset[str]] = frozenset(
    {
        "operation_ref",
        "parent_deadline_boottime_ns",
        "parent_started_boottime_ns",
        "schema_version",
    }
)


@dataclass(frozen=True, slots=True)
class ImportOperationIdentityV1:
    """四字段父操作身份；boottime 在领域内为整数，在 JSON wire 上为十进制文本。"""

    operation_ref: str
    parent_started_boottime_ns: int
    parent_deadline_boottime_ns: int
    schema_version: int = 1

    def __post_init__(self) -> None:
        """统一核对 UUIDv7、正 uint64 和锁定的八天截止关系。"""

        _require_uuidv7_v1(self.operation_ref)
        _require_positive_uint64_v1(self.parent_started_boottime_ns)
        _require_positive_uint64_v1(self.parent_deadline_boottime_ns)
        if (
            type(self.schema_version) is not int
            or self.schema_version != 1
            or self.parent_deadline_boottime_ns - self.parent_started_boottime_ns != _IMPORT_OPERATION_DEADLINE_NS_V1
        ):
            raise KnowledgeContractError("资料处理父操作身份关系无效")

    @property
    def canonical_bytes(self) -> bytes:
        """返回四字段身份的唯一 RFC 8785 JSON 字节。

        返回:
            bytes: 返回字段顺序稳定、可直接参与摘要计算的规范字节。
        """

        return canonical_json_bytes_v1(
            {
                "operation_ref": self.operation_ref,
                "parent_deadline_boottime_ns": encode_positive_uint64_decimal_v1(self.parent_deadline_boottime_ns),
                "parent_started_boottime_ns": encode_positive_uint64_decimal_v1(self.parent_started_boottime_ns),
                "schema_version": self.schema_version,
            }
        )

    @property
    def digest(self) -> str:
        """返回规范四字段字节的唯一带算法前缀 SHA-256。

        返回:
            str: 返回当前值对象规范内容的 SHA-256 摘要。
        """

        return "sha256:" + sha256(self.canonical_bytes).hexdigest()


def decode_import_operation_identity_v1(raw: bytes) -> ImportOperationIdentityV1:
    """严格解析原样规范四字段身份，拒绝等价但非规范的 wire 表示。

    参数:
        raw（bytes）表示尚未解码且必须先完成结构和边界校验的输入。

    返回:
        ImportOperationIdentityV1: 返回通过字段闭包、UUIDv7 与摘要格式校验的导入操作身份。
    """

    document = decode_canonical_json_object_v1(raw, field_name="资料处理父操作身份")
    if set(document) != _OPERATION_IDENTITY_FIELDS_V1:
        raise KnowledgeContractError("资料处理父操作身份字段无效")
    try:
        started = parse_positive_uint64_decimal_v1(document.get("parent_started_boottime_ns"))
        deadline = parse_positive_uint64_decimal_v1(document.get("parent_deadline_boottime_ns"))
    except ValueError as error:
        raise KnowledgeContractError("资料处理父操作身份时钟无效") from error
    operation_ref = document.get("operation_ref")
    schema_version = document.get("schema_version")
    if not isinstance(operation_ref, str) or type(schema_version) is not int:
        raise KnowledgeContractError("资料处理父操作身份类型无效")
    return ImportOperationIdentityV1(
        operation_ref=operation_ref,
        parent_started_boottime_ns=started,
        parent_deadline_boottime_ns=deadline,
        schema_version=schema_version,
    )


def _require_uuidv7_v1(value: object) -> str:
    if not isinstance(value, str) or len(value) != 36 or value.lower() != value:
        raise KnowledgeContractError("资料处理父操作引用必须是规范 UUIDv7")
    try:
        parsed = uuid.UUID(value)
    except (AttributeError, ValueError):
        raise KnowledgeContractError("资料处理父操作引用必须是规范 UUIDv7") from None
    if str(parsed) != value or parsed.version != 7 or parsed.variant != uuid.RFC_4122:
        raise KnowledgeContractError("资料处理父操作引用必须是规范 UUIDv7")
    return value


def _require_positive_uint64_v1(value: object) -> int:
    if type(value) is not int or not 1 <= value <= UINT64_MAXIMUM:
        raise KnowledgeContractError("资料处理父操作时钟必须是正 uint64")
    return value
