"""知识空间、构建尝试与 Qdrant 物理集合名称的映射。"""

import re
from typing import Literal

CollectionKind = Literal["retrieval", "credentials"]

_HEX_ID = r"[0-9a-f]{32}"
RETRIEVAL_COLLECTION = re.compile(rf"kb_(?P<space>{_HEX_ID})_(?P<attempt>{_HEX_ID})")
CREDENTIAL_COLLECTION = re.compile(rf"kb_credential_{_HEX_ID}")


def retrieval_collection_prefix(space_ref: str) -> str:
    """返回已核验空间的检索集合前缀，末尾分隔符划定完整空间标识。"""
    return f"kb_{space_ref.replace('-', '')}_"


def retrieval_collection_ref(space_ref: str, attempt_ref: str) -> str:
    """由已核验的空间和构建尝试组成检索集合名称。"""
    return retrieval_collection_prefix(space_ref) + attempt_ref.replace("-", "")


def credential_collection_ref(space_ref: str) -> str:
    """由空间 UUID 或集合中已核验的紧凑空间标识取得凭据集合名称。"""
    return "kb_credential_" + space_ref.replace("-", "")
