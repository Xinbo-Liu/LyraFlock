"""把固定 嵌入服务单输入响应收窄为供应商中立文档向量。"""

from __future__ import annotations

import asyncio
import time
from collections.abc import Callable

from agent_contracts.knowledge.primitives import KnowledgeContractError
from knowledge_base.adapters.embedding_instance import installed_embedding_profile_v1
from knowledge_base.adapters.embedding_profile import EmbeddingProfileV1
from knowledge_base.domain.build.vector_build import (
    DenseVectorV1,
    DocumentEmbeddingBatchV1,
    DocumentEmbeddingResultV1,
    VectorBuildIntegrityError,
    VectorBuildUnavailable,
)
from knowledge_base.ports.embedding import (
    EmbeddingClientPort,
    EmbeddingRateLimited,
    EmbeddingRequestTimedOut,
    EmbeddingResponseV1,
    EmbeddingUpstreamUnavailable,
)

__all__ = ["DocumentEmbeddingAdapterV1"]


class DocumentEmbeddingAdapterV1:
    """把逻辑批稳定拆成串行单输入请求，并重新核对每个向量。"""

    def __init__(
        self,
        *,
        client: EmbeddingClientPort,
        profile: EmbeddingProfileV1 | None = None,
        monotonic_ns: Callable[[], int] = time.monotonic_ns,
    ) -> None:
        """注入固定 嵌入服务客户端与同一单调时钟，不接收 host、port 或环境配置。

        参数:
            client（EmbeddingClientPort）表示已经绑定内部固定端点的单文本向量客户端。
            monotonic_ns（Callable[[], int]）表示排队与请求共享的单调纳秒时钟。
        """

        if not isinstance(client, EmbeddingClientPort):
            raise TypeError("嵌入服务文档向量适配器需要 EmbeddingClientPort")
        if not callable(monotonic_ns):
            raise TypeError("monotonic_ns 必须可调用")
        self._client = client
        self._profile = profile or installed_embedding_profile_v1()
        self._monotonic_ns = monotonic_ns
        self._single_build_embedding_call = asyncio.Lock()

    async def embed_documents(
        self,
        batch: DocumentEmbeddingBatchV1,
    ) -> tuple[DocumentEmbeddingResultV1, ...]:
        """在一个绝对截止内逐项请求；429、超时或部分结果都整体失败。

        参数:
            batch（DocumentEmbeddingBatchV1）表示带绝对截止和稳定输入摘要的有序文档向量批次。

        返回:
            tuple[DocumentEmbeddingResultV1, ...]: 与输入顺序一一对应且维数、归一化均有效的向量结果。
        """

        if not isinstance(batch, DocumentEmbeddingBatchV1):
            raise TypeError("文档向量生成必须使用 DocumentEmbeddingBatchV1")
        try:
            async with asyncio.timeout(batch.deadline.remaining_seconds(monotonic_now_ns=self._monotonic_ns())):
                await self._single_build_embedding_call.acquire()
        except TimeoutError as error:
            raise VectorBuildUnavailable("embedding_build_embedding_queue_deadline_exceeded") from error
        results: list[DocumentEmbeddingResultV1] = []
        try:
            for item in batch.items:
                remaining = batch.deadline.remaining_seconds(monotonic_now_ns=self._monotonic_ns())
                try:
                    response = await self._client.embed_single(
                        self._profile.render(item.text, query=False), timeout_seconds=remaining)
                except EmbeddingRateLimited as error:
                    raise VectorBuildUnavailable("embedding_rate_limited_no_retry") from error
                except EmbeddingRequestTimedOut as error:
                    raise VectorBuildUnavailable("embedding_deadline_exceeded_no_retry") from error
                except EmbeddingUpstreamUnavailable as error:
                    raise VectorBuildUnavailable("embedding_unavailable_no_retry") from error
                vector = _validated_vector(response, self._profile)
                results.append(
                    DocumentEmbeddingResultV1(
                        evidence_unit_ref=item.evidence_unit_ref,
                        dense_input_digest=item.dense_input_digest,
                        vector=vector,
                    )
                )
        finally:
            self._single_build_embedding_call.release()
        return tuple(results)


def _validated_vector(response: EmbeddingResponseV1, profile: EmbeddingProfileV1) -> DenseVectorV1:
    """把供应商响应转换为中立向量；维数不符或向量未按要求归一化时失败。"""

    if not isinstance(response, EmbeddingResponseV1):
        raise VectorBuildIntegrityError("embedding_response_type_mismatch")
    try:
        return DenseVectorV1(values=response.vector, dimension=profile.dimension)
    except KnowledgeContractError as error:
        raise VectorBuildIntegrityError("embedding_vector_identity_mismatch") from error
