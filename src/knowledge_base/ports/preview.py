"""管理预览与评测共用的有界目录读取端口和快照；不提供正文或执行授权裁决。"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime
from typing import Protocol

from agent_contracts.knowledge.context import KnowledgeScopeV1


@dataclass(frozen=True, slots=True)
class MaterialPreviewPageV1:
    """同一只读事务取得的有界目录页，不保存或复制正文。

    observed_at 在目录和策略读取完成后取得，供调用方核对当前身份与访问期限。
    """

    observed_at: datetime
    header: Mapping[str, object]
    materials: tuple[Mapping[str, object], ...]
    next_after_ref: str | None


@dataclass(frozen=True, slots=True)
class SourceFilesSnapshotV1:
    """原文件目录与逐文件完整 ACL 集合，同一事务读取，不携带原文件正文。

    observed_at 在完整文件集合读取完成后取得，供调用方核对当前身份与访问期限。
    """

    observed_at: datetime
    header: Mapping[str, object]
    files: tuple[Mapping[str, object], ...]

class MaterialPreviewCatalogPortV1(Protocol):
    """解析目录的有界读取；预览与评测准备共用，既不依赖知识版本，也不提供正文。"""

    async def scope(self, *, space_ref: str, organization_context_ref: str,
                    effective_scope_refs: tuple[str, ...]) -> KnowledgeScopeV1:
        """按可信主体范围读取空间的实际归属；不以操作者组织代替空间组织。"""
        ...

    async def page(self, *, space_ref: str, source_version_ref: str,
                   after_ref: str | None = None) -> MaterialPreviewPageV1:
        """按资料版本与材料游标读取一页当前目录关系。"""
        ...


class SourcePreviewCatalogPortV1(MaterialPreviewCatalogPortV1, Protocol):
    """完整资料查看需要的位置、原文件与构建切片；评测不依赖这些读取能力。"""

    async def page(self, *, space_ref: str, source_version_ref: str,
                   after_ref: str | None = None, locate_node: int | None = None) -> MaterialPreviewPageV1:
        """按原节点顺序分页；locate_node 限定最小节点序号，after_ref 限定材料游标之后的范围。"""
        ...

    async def files(self, *, space_ref: str, source_version_ref: str) -> SourceFilesSnapshotV1:
        """读取原文件身份和覆盖其完整内容的策略，供原文预览及下载核权。"""
        ...

    async def slices(self, *, space_ref: str, source_version_ref: str, material_ref: str,
                     knowledge_version_ref: str | None = None, after_ref: str | None = None) -> MaterialPreviewPageV1:
        """读取材料在已采用构建中的切片，版本、可选版本与切片身份附于 header。

        显式版本必须可用；未指定时优先选择包含该材料的活动版本，否则按版本引用倒序选择。
        没有可用版本时返回空切片页；after_ref 只在所选版本的材料内续读，不重新切分原文。
        """
        ...
