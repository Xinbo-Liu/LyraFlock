"""读取构建尝试固定基准的计算结果；目标集合写入由向量写入端口承担。"""

from __future__ import annotations

from collections.abc import AsyncIterator
from typing import Protocol

from knowledge_base.domain.build.build_attempts import BuildAttemptClaimV1
from knowledge_base.domain.build.build_execution import BuildEvidenceUnitDraftV1
from knowledge_base.domain.build.build_reuse import BuildVectorReuseResultV1, SealedFilePointV1
from knowledge_base.domain.build.vector_build import AbsoluteBuildDeadlineV1, DocumentEmbeddingInputV1


class BuildVectorReuseReaderPort(Protocol):
    """对当前已核验输入给出逐项复用或重算决定，不允许客户端选择任意旧集合。"""

    def sealed_points(self, claim: BuildAttemptClaimV1) -> AsyncIterator[SealedFilePointV1]:
        """按材料、物理点标识依序分页读出当前尝试采用的已封存点。"""
        ...

    async def read_batch(
        self, *, claim: BuildAttemptClaimV1, units: tuple[BuildEvidenceUnitDraftV1, ...],
        inputs: tuple[DocumentEmbeddingInputV1, ...], deadline: AbsoluteBuildDeadlineV1,
    ) -> tuple[BuildVectorReuseResultV1, ...]:
        """按输入顺序返回已核向量或重算原因，每批接受 1～16 项。

        当前绑定、输入、凭据或目录响应不合法时失败；向量读取使用原构建剩余时限。
        """
        ...
