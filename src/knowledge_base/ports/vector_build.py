"""文档向量生成和构建集合写入的供应商中立端口。"""

from __future__ import annotations

from typing import Protocol

from knowledge_base.domain.build.build_reuse import SealedFileCopyBatchV1
from knowledge_base.domain.build.vector_build import (
    DocumentEmbeddingBatchV1,
    DocumentEmbeddingResultV1,
    VectorBatchWriteResultV1,
    VectorWriteBatchRequestV1,
)

__all__ = [
    "DocumentEmbeddingPort",
    "VectorIndexBuildWriterPort",
]


class DocumentEmbeddingPort(Protocol):
    """按稳定顺序为文档证据单元生成稠密向量。"""

    async def embed_documents(
        self,
        batch: DocumentEmbeddingBatchV1,
    ) -> tuple[DocumentEmbeddingResultV1, ...]:
        """逐项生成并返回与输入同序的向量；任一项失败时不返回部分结果。

        参数:
            batch（DocumentEmbeddingBatchV1）表示本次向量写入或状态提交所覆盖的有序批次。

        返回:
            tuple[DocumentEmbeddingResultV1, ...]: 返回与输入顺序一一对应的定长嵌入向量。
        """

        ...


class VectorIndexBuildWriterPort(Protocol):
    """只向数据库已分配的本次隔离向量索引写入稳定点。"""

    async def copy_sealed(self, batch: SealedFileCopyBatchV1) -> tuple[str, tuple[str, ...]]:
        """复制并核对获准的已封存点，返回目标集合模式与各点的实际写入摘要。"""
        ...

    async def write_batch(self, request: VectorWriteBatchRequestV1) -> VectorBatchWriteResultV1:
        """写入固定批次；结果未知时只按原点身份读取并核对。

        参数:
            request（VectorWriteBatchRequestV1）表示已经形成身份、范围与期限约束的调用请求。

        返回:
            VectorBatchWriteResultV1: 返回向量批次写入后可供对账的持久化证明。
        """

        ...
