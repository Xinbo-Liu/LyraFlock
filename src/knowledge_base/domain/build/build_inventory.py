"""按固定二进制投影分别累计证据身份与向量写入清单。

持久证据与向量写入清单使用相同的集合绑定、UUID 排序和摘要字段；完整证据
清单仍保留自身算法，不把三种含义不同的摘要互相替代。
"""

from __future__ import annotations

import hashlib
import re
import struct
from collections.abc import Mapping
from uuid import UUID

from agent_contracts.knowledge.primitives import KnowledgeContractError

_DIGEST = re.compile(r"sha256:[0-9a-f]{64}")


class VectorInventoryAccumulatorV1:
    """以常量内存逐项累计同一集合的两个独立承诺链。"""

    def __init__(self, collection_ref: str) -> None:
        """绑定不可变集合引用，拒绝空引用和控制字符。

        参数:
            collection_ref（str）表示需要绑定的不可变 Qdrant 集合引用。
        """

        if not isinstance(collection_ref, str) or not collection_ref or any(ord(c) < 32 for c in collection_ref):
            raise KnowledgeContractError("vector_inventory_collection_invalid")
        collection = hashlib.sha256(collection_ref.encode("utf-8", errors="strict")).digest()
        self._evidence = hashlib.sha256(b"knowledge_qdrant_point_evidence_inventory_v3" + collection).digest()
        self._records = hashlib.sha256(b"knowledge_qdrant_point_write_inventory_v2" + collection).digest()
        self._previous = b""
        self._count = 0

    def append(
        self,
        *,
        point_ref: str,
        material_ref: str,
        source_ref: str,
        unit_identity_digest: str,
        dense_input_digest: str,
        lexical_input_digest: str,
        required_relations_digest: str,
        point_write_digest: str,
    ) -> None:
        """按严格递增 UUID 接受一个完整点，任何字段无效时不改变累计状态。

        参数:
            point_ref（str）表示按 UUID 字节严格递增的实际点引用。
            material_ref（str）表示本次实际单元或提取所属材料 UUIDv7。
            unit_identity_digest（str）表示完整证据单元元数据身份摘要，不能以正文摘要代替。
            dense_input_digest（str）表示用于生成稠密向量的实际输入摘要。
            lexical_input_digest（str）表示词法向量实际输入摘要。
            required_relations_digest（str）表示该单元必须共同使用的关系集合摘要。
            point_write_digest（str）表示真实写入点与向量内容的独立摘要。
        """

        point = _uuid_bytes(point_ref)
        material = _uuid_bytes(material_ref)
        source = _uuid_bytes(source_ref)
        digests = tuple(
            _digest_bytes(value)
            for value in (
                unit_identity_digest,
                dense_input_digest,
                lexical_input_digest,
                required_relations_digest,
                point_write_digest,
            )
        )
        if point <= self._previous or self._count >= (1 << 63) - 1:
            raise KnowledgeContractError("vector_inventory_order_invalid")
        self._evidence = hashlib.sha256(self._evidence + point + material + source + b"".join(digests[:4])).digest()
        self._records = hashlib.sha256(self._records + point + digests[4]).digest()
        self._previous = point
        self._count += 1

    def result(self) -> tuple[int, str, str]:
        """返回记录数、证据投影链和实际写入链，重复读取不会改变状态。

        返回:
            tuple[int, str, str]: 记录数、证据投影链和实际写入链摘要。
        """

        count = struct.pack("!q", self._count)
        return (
            self._count,
            "sha256:" + hashlib.sha256(self._evidence + count).hexdigest(),
            "sha256:" + hashlib.sha256(self._records + count).hexdigest(),
        )


class EvidenceInventoryAccumulatorV2:
    """复算既有完整持久证据链，新 point_write 字段不改变此算法。"""

    def __init__(self, *, space_ref: str, knowledge_version_ref: str, attempt_ref: str) -> None:
        """用空间、版本和尝试 UUID 的二进制表示绑定固定 v2 域。

        参数:
            space_ref（str）表示当前独立知识库空间的 UUIDv7 引用。
            knowledge_version_ref（str）表示本次核验或累计所绑定的知识版本 UUIDv7 引用。
            attempt_ref（str）表示已领取并须完整匹配的构建尝试 UUIDv7 引用。
        """

        self._attempt_ref = attempt_ref
        self._version_ref = knowledge_version_ref
        self._digest = hashlib.sha256(
            b"knowledge_evidence_inventory_chain_v2"
            + _uuid_bytes(space_ref)
            + _uuid_bytes(knowledge_version_ref)
            + _uuid_bytes(attempt_ref)
        ).digest()
        self._previous = b""
        self._count = 0

    def append(self, row: Mapping[str, object]) -> None:
        """逐项核对范围和顺序，再按既有证据清单字段顺序累计。

        参数:
            row（Mapping[str, object]）表示受控持久仓储回读的单条完整证据元数据。
        """

        point = _uuid_bytes(_text(row, "evidence_unit_ref"))
        if (
            point <= self._previous
            or row.get("attempt_ref") != self._attempt_ref
            or row.get("knowledge_version_ref") != self._version_ref
        ):
            raise KnowledgeContractError("evidence_inventory_identity_invalid")
        parent = row.get("parent_unit_ref")
        token_range, byte_range = row.get("token_range"), row.get("content_byte_range")
        if not isinstance(token_range, dict) or not isinstance(byte_range, dict):
            raise KnowledgeContractError("evidence_inventory_range_invalid")
        fields = (
            point,
            _uuid_bytes(self._attempt_ref),
            _uuid_bytes(_text(row, "material_ref")),
            bytes(16) if parent is None else _uuid_bytes(_text(row, "parent_unit_ref")),
            _int8(row, "unit_ordinal"),
            *(_text_hash(row, key) for key in ("unit_kind", "stable_locator_ref", "parent_stable_locator_ref")),
            _int8(token_range, "start_token"),
            _int8(token_range, "end_token_exclusive"),
            _int8(byte_range, "start_byte"),
            _int8(byte_range, "end_byte_exclusive"),
            _digest_bytes("sha256:" + _text(row, "unit_identity_digest_hex")),
            _text_hash(row, "content_object_ref"),
            _digest_bytes("sha256:" + _text(row, "content_digest_hex")),
            _digest_bytes("sha256:" + _text(row, "required_relations_digest_hex")),
            _int8(row, "token_count"),
        )
        self._digest = hashlib.sha256(self._digest + b"".join(fields)).digest()
        self._previous = point
        self._count += 1

    def result(self) -> tuple[int, str]:
        """返回固定算法相同的计数尾缀和带算法前缀摘要。

        返回:
            tuple[int, str]: 记录数及与数据库算法一致的完整证据链摘要。
        """

        return self._count, "sha256:" + hashlib.sha256(self._digest + struct.pack("!q", self._count)).hexdigest()


def _text(row: Mapping[str, object], key: str) -> str:
    """读取固定非空文本字段。"""

    value = row.get(key)
    if not isinstance(value, str) or not value:
        raise KnowledgeContractError("evidence_inventory_field_invalid")
    return value


def _text_hash(row: Mapping[str, object], key: str) -> bytes:
    """按固定 UTF-8 字节计算 SHA-256。"""

    return hashlib.sha256(_text(row, key).encode("utf-8")).digest()


def _int8(row: Mapping[str, object], key: str) -> bytes:
    """固定有符号八字节网络序整数，不把布尔当作整数。"""

    value = row.get(key)
    if type(value) is not int or not 0 <= value < 1 << 63:
        raise KnowledgeContractError("evidence_inventory_integer_invalid")
    return struct.pack("!q", value)


def _uuid_bytes(value: str) -> bytes:
    """只接受规范 UUIDv7 文本，保证证据与外部集合的排序等价。"""

    try:
        parsed = UUID(value)
    except (AttributeError, TypeError, ValueError):
        raise KnowledgeContractError("vector_inventory_uuid_invalid") from None
    if str(parsed) != value or parsed.version != 7:
        raise KnowledgeContractError("vector_inventory_uuid_invalid")
    return parsed.bytes


def _digest_bytes(value: str) -> bytes:
    """解码固定 SHA-256 文本，不接受别名或其他摘要算法。"""

    if not isinstance(value, str) or _DIGEST.fullmatch(value) is None:
        raise KnowledgeContractError("vector_inventory_digest_invalid")
    return bytes.fromhex(value[7:])
