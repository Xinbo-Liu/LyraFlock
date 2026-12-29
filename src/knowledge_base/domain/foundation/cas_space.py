"""定义知识库空间到内容寻址存储单层目录名的唯一映射。"""

from __future__ import annotations

from uuid import RFC_4122, UUID

from agent_contracts.knowledge.primitives import KnowledgeContractError

__all__ = ["canonical_space_cas_leaf_v1"]


def canonical_space_cas_leaf_v1(space_ref: str) -> str:
    """把规范 UUIDv7 空间引用映射为唯一 32 位小写十六进制目录名。

    宿主挂载、资料导入存储和索引构建读取必须共同调用本函数。带连字符的
    UUID 文本不得作为兼容目录回退，否则同一空间会出现两棵可写 CAS。

    参数:
        space_ref（str）表示必须逐字满足规范小写 UUIDv7 的知识空间引用。

    返回:
        str: 去除连字符后的 32 位小写十六进制空间目录名。
    """

    if not isinstance(space_ref, str):
        raise KnowledgeContractError("space_ref 必须为规范 UUIDv7")
    try:
        value = UUID(space_ref)
    except ValueError:
        raise KnowledgeContractError("space_ref 必须为规范 UUIDv7") from None
    if value.version != 7 or value.variant != RFC_4122 or str(value) != space_ref:
        raise KnowledgeContractError("space_ref 必须为规范 UUIDv7")
    return value.hex
