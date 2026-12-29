"""固定新发布对象集合及其原生产者身份，不从物理目录推导业务状态。"""

from __future__ import annotations

import re
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from hashlib import sha256

from agent_contracts.knowledge.primitives import KnowledgeContractError, canonical_json_bytes_v1


@dataclass(frozen=True, slots=True, order=True)
class CasPublicationObjectV1:
    """同一空间内一个不可变 CAS 对象的摘要与精确字节数。"""

    digest: str
    size_bytes: int

    def __post_init__(self) -> None:
        """拒绝非规范摘要、布尔大小及负数。"""
        if (
            not isinstance(self.digest, str)
            or re.fullmatch(r"sha256:[0-9a-f]{64}", self.digest) is None
            or type(self.size_bytes) is not int
            or self.size_bytes < 0
        ):
            raise KnowledgeContractError("cas_publication_object_invalid")

    def to_object(self) -> dict[str, object]:
        """返回受控登记和集合摘要共用的两个固定字段。"""
        return {"digest": self.digest, "size_bytes": self.size_bytes}


def normalize_cas_publication_objects_v1(
    objects: Iterable[CasPublicationObjectV1],
) -> tuple[CasPublicationObjectV1, ...]:
    """按摘要去重并排序；共享摘要只有大小相同才属于一个对象。

    参数:
        objects（Iterable[CasPublicationObjectV1]）表示整包或已生成批次的完整候选。

    返回:
        tuple[CasPublicationObjectV1, ...]: 非空、摘要唯一且大小一致的规范集合。
    """
    by_digest: dict[str, CasPublicationObjectV1] = {}
    for item in objects:
        if not isinstance(item, CasPublicationObjectV1):
            raise KnowledgeContractError("cas_publication_object_invalid")
        previous = by_digest.setdefault(item.digest, item)
        if previous.size_bytes != item.size_bytes:
            raise KnowledgeContractError("cas_publication_size_conflict")
    if not by_digest:
        raise KnowledgeContractError("cas_publication_objects_empty")
    return tuple(by_digest[digest] for digest in sorted(by_digest))


def cas_publication_collection_digest_v1(objects: Iterable[CasPublicationObjectV1]) -> str:
    """从同一规范集合计算摘要，数据库明细是登记后的唯一集合真源。"""
    rows = [item.to_object() for item in normalize_cas_publication_objects_v1(objects)]
    return "sha256:" + sha256(b"[" + b",".join(canonical_json_bytes_v1(row) for row in rows) + b"]").hexdigest()


def require_cas_publication_receipt_v1(
    value: object,
    *,
    publication_ref: str,
    objects: Iterable[CasPublicationObjectV1],
) -> None:
    """只在完整回执匹配原发布组和集合时允许调用者开始物理写入。"""
    if (
        not isinstance(value, Mapping)
        or set(value) != {"publication_ref", "collection_digest", "object_count"}
        or value["publication_ref"] != publication_ref
        or value["collection_digest"] != cas_publication_collection_digest_v1(objects)
        or type(value["object_count"]) is not int
        or value["object_count"] != len(normalize_cas_publication_objects_v1(objects))
    ):
        raise KnowledgeContractError("cas_publication_receipt_unknown")
