"""固定只读 Qdrant 查询与 嵌入服务查询嵌入；只返回不可变元数据负载，不返回正文。"""

from __future__ import annotations

import asyncio
import math
import time
from pathlib import Path

import httpx2

from agent_contracts.knowledge.primitives import KnowledgeContractError
from agent_contracts.knowledge.query_request import KnowledgeQueryPlan
from agent_contracts.knowledge.query_result import KnowledgeResultReason
from knowledge_base.adapters.embedding_instance import installed_embedding_profile_v1
from knowledge_base.adapters.embedding_profile import EmbeddingProfileV1
from knowledge_base.adapters.qdrant.collection_schema import QDRANT_POINT_PAYLOAD_FIELDS_V1, fixed_bm25_options_v1
from knowledge_base.adapters.qdrant.point_protocol import _float32_values_and_bytes
from knowledge_base.adapters.qdrant.protocol import (
    QdrantCredentialError,
    QdrantUpstreamUnavailable,
    decode_json_object,
    encode_json_object,
    read_bounded_body,
    read_stable_secret,
    require_collection_ref,
    require_json_media_type,
)
from knowledge_base.domain.build.vector_build import DenseVectorV1
from knowledge_base.domain.execution.network_policy import KNOWLEDGE_QUERY_INITIAL_TIMEOUT_SECONDS_V1
from knowledge_base.domain.execution.service_endpoints import KnowledgeServiceEndpointsV1
from knowledge_base.domain.foundation.collection_identity import retrieval_collection_prefix
from knowledge_base.domain.query.models import KnowledgeQueryFailure, QueryIndexHitV1
from knowledge_base.ports.embedding import (
    EmbeddingClientPort,
    EmbeddingRequestTimedOut,
    EmbeddingServiceUnavailable,
    EmbeddingUpstreamUnavailable,
)
from knowledge_base.ports.query import QueryChannelsV1

__all__ = ["FixedQdrantKnowledgeQueryV1"]

class FixedQdrantKnowledgeQueryV1:
    """两个冻结通道共用同一只读凭据；未知结果和超时不重试、不改路由。"""

    def __init__(
        self,
        *,
        endpoints: KnowledgeServiceEndpointsV1,
        embedding: EmbeddingClientPort,
        profile: EmbeddingProfileV1 | None = None,
        transport: httpx2.AsyncBaseTransport | None = None,
    ) -> None:
        """只在组合根注入固定网络和已有 嵌入服务客户端；transport 只用于无网协议测试。

        参数:
            endpoints（KnowledgeServiceEndpointsV1）表示已验证部署选定的内部端点集合，不接受请求提供的地址。
            embedding（EmbeddingClientPort）表示与查询服务共用生命周期的冻结 嵌入服务查询嵌入端口。
            transport（httpx2.AsyncBaseTransport | None）表示受控协议测试可注入的 HTTP 传输；正式组合根不提供测试替身。
        """
        self._endpoints, self._embedding = endpoints, embedding
        self._profile = profile or installed_embedding_profile_v1()
        active_transport = transport or httpx2.AsyncHTTPTransport(
            retries=0, trust_env=False, proxy=None, limits=httpx2.Limits(max_connections=8, max_keepalive_connections=8)
        )
        self._client = httpx2.AsyncClient(
            transport=active_transport,
            proxy=None,
            trust_env=False,
            follow_redirects=False,
            timeout=httpx2.Timeout(KNOWLEDGE_QUERY_INITIAL_TIMEOUT_SECONDS_V1),
            auth=None,
        )

    async def aclose(self) -> None:
        """关闭唯一只读客户端的连接池，生命周期由应用组合根管理。"""
        await self._client.aclose()

    async def retrieve(self, plan: KnowledgeQueryPlan, *, collection_ref: str) -> QueryChannelsV1:
        """同时发出词法查询与查询嵌入；任一失败取消另一分支，不保留半份窗口。

        嵌入服务超时保持原截止耗尽语义；不可验证的响应保持完整性失败，调用取消直接向上传播。

        参数:
            plan（KnowledgeQueryPlan）表示当前调用已经绑定空间、版本、访问修订和原单调截止的查询计划。
            collection_ref（str）表示当前已采用知识版本绑定的唯一 Qdrant 集合引用。

        返回:
            QueryChannelsV1: 两个均已完成且负载完整的有限检索窗口。
        """
        require_collection_ref(collection_ref)
        if not collection_ref.startswith(retrieval_collection_prefix(plan.space_ref)):
            raise KnowledgeQueryFailure(KnowledgeResultReason.INTEGRITY_FAILED)
        try:
            credential = read_stable_secret(Path("/run/secrets/qdrant_read_only_api_key")).decode(
                "ascii", errors="strict"
            )
            if (
                not credential
                or credential.strip() != credential
                or any(ord(char) <= 32 or ord(char) >= 127 for char in credential)
            ):
                raise QdrantCredentialError("query credential invalid")
            tasks = (
                asyncio.create_task(self._channel(plan, collection_ref, credential, dense=False)),
                asyncio.create_task(self._channel(plan, collection_ref, credential, dense=True)),
            )
            try:
                lexical, dense = await asyncio.gather(*tasks)
            finally:
                for task in tasks:
                    if not task.done():
                        task.cancel()
                await asyncio.gather(*tasks, return_exceptions=True)
        except KnowledgeQueryFailure:
            raise
        except (TimeoutError, httpx2.TimeoutException, EmbeddingRequestTimedOut) as error:
            raise KnowledgeQueryFailure(KnowledgeResultReason.DEADLINE_EXHAUSTED) from error
        except (EmbeddingServiceUnavailable, httpx2.ConnectError) as error:
            raise KnowledgeQueryFailure(KnowledgeResultReason.RETRIEVAL_UNAVAILABLE) from error
        except (
            OSError,
            ValueError,
            KnowledgeContractError,
            QdrantUpstreamUnavailable,
            QdrantCredentialError,
            EmbeddingUpstreamUnavailable,
            httpx2.HTTPError,
        ) as error:
            raise KnowledgeQueryFailure(KnowledgeResultReason.INTEGRITY_FAILED) from error
        return QueryChannelsV1(lexical[:50], dense[:50], len(lexical) == 51, len(dense) == 51)

    async def _channel(
        self, plan: KnowledgeQueryPlan, collection: str, credential: str, *, dense: bool
    ) -> tuple[QueryIndexHitV1, ...]:
        """第 51 项只作为实际窗口截断证据，响应 JSON 严格有界且不包含正文向量。"""
        if dense:
            response = await self._embedding.embed_single(
                self._profile.render(plan.query_text, query=True), timeout_seconds=_remaining(plan)
            )
            vector = DenseVectorV1(values=response.vector, dimension=self._profile.dimension)
            values, _ = _float32_values_and_bytes(vector)
            query: object = list(values)
        else:
            query = {"text": plan.query_text, "model": "qdrant/bm25", "options": fixed_bm25_options_v1()}
        body: dict[str, object] = {
            "query": query,
            "using": "dense" if dense else "lexical_bm25",
            "limit": 51,
            "with_payload": list(QDRANT_POINT_PAYLOAD_FIELDS_V1),
            "with_vector": False,
            "params": {"hnsw_ef": 128, "exact": False},
        }
        # 范围在两个通道生成候选之前收紧，避免同来源的其他文件占用有限检索窗口。
        conditions: list[dict[str, object]] = []
        if plan.source_refs:
            conditions.append({"key": "source_ref", "match": {"any": list(plan.source_refs)}})
        if plan.material_refs_filter:
            conditions.append({"key": "material_ref", "match": {"any": list(plan.material_refs_filter)}})
        if conditions:
            body["filter"] = {"must": conditions}
        timeout = min(_remaining(plan), KNOWLEDGE_QUERY_INITIAL_TIMEOUT_SECONDS_V1)
        async with self._client.stream(
            "POST",
            f"{self._endpoints.qdrant_origin}/collections/{collection}/points/query",
            headers={
                "Host": self._endpoints.qdrant_authority,
                "api-key": credential,
                "Content-Type": "application/json",
                "Accept": "application/json",
                "Accept-Encoding": "identity",
            },
            content=encode_json_object(body),
            timeout=httpx2.Timeout(timeout),
        ) as response_http:
            if response_http.status_code in {502, 503, 504}:
                raise KnowledgeQueryFailure(KnowledgeResultReason.RETRIEVAL_UNAVAILABLE)
            if response_http.status_code != 200:
                raise QdrantUpstreamUnavailable("query_status_invalid")
            require_json_media_type(response_http)
            document = decode_json_object(await read_bounded_body(response_http, 131072))
        if document.get("status") != "ok" or set(document) - {"status", "result", "time", "usage"}:
            raise KnowledgeQueryFailure(KnowledgeResultReason.INTEGRITY_FAILED)
        result = document.get("result")
        if not isinstance(result, dict) or set(result) != {"points"}:
            raise KnowledgeQueryFailure(KnowledgeResultReason.INTEGRITY_FAILED)
        points = result["points"]
        if not isinstance(points, list) or len(points) > 51:
            raise KnowledgeQueryFailure(KnowledgeResultReason.INTEGRITY_FAILED)
        parsed = tuple(_decode_hit(point, dense=dense) for point in points)
        if len({item.evidence_unit_ref for item in parsed}) != len(parsed):
            raise KnowledgeQueryFailure(KnowledgeResultReason.INTEGRITY_FAILED)
        if plan.source_refs and any(item.source_ref not in plan.source_refs for item in parsed):
            raise KnowledgeQueryFailure(KnowledgeResultReason.INTEGRITY_FAILED)
        if plan.material_refs_filter and any(item.material_ref not in plan.material_refs_filter for item in parsed):
            raise KnowledgeQueryFailure(KnowledgeResultReason.INTEGRITY_FAILED)
        if any(a.score < b.score for a, b in zip(parsed, parsed[1:], strict=False)):
            raise KnowledgeQueryFailure(KnowledgeResultReason.INTEGRITY_FAILED)
        return parsed


def _remaining(plan: KnowledgeQueryPlan) -> float:
    """唯一 BOOTTIME 截止不能被每个 HTTP 请求重置。"""
    remaining = (plan.deadline_boottime_ns - time.clock_gettime_ns(time.CLOCK_BOOTTIME)) / 1_000_000_000
    if remaining <= 0:
        raise KnowledgeQueryFailure(KnowledgeResultReason.DEADLINE_EXHAUSTED)
    return min(remaining, plan.budgets.retrieval_milliseconds / 1000)


def _decode_hit(value: object, *, dense: bool) -> QueryIndexHitV1:
    """返回精确字段负载，拒绝 Qdrant 未声明的向量、正文或任意附加字段。"""
    if not isinstance(value, dict) or set(value) != {"id", "version", "score", "payload"}:
        raise KnowledgeQueryFailure(KnowledgeResultReason.INTEGRITY_FAILED)
    score, payload, version = value["score"], value["payload"], value["version"]
    if type(score) not in {int, float} or type(version) is not int or version < 0:
        raise KnowledgeQueryFailure(KnowledgeResultReason.INTEGRITY_FAILED)
    score = float(score)
    if not math.isfinite(score) or (dense and not -1 <= score <= 1):
        raise KnowledgeQueryFailure(KnowledgeResultReason.INTEGRITY_FAILED)
    if not isinstance(payload, dict) or set(payload) != set(QDRANT_POINT_PAYLOAD_FIELDS_V1):
        raise KnowledgeQueryFailure(KnowledgeResultReason.INTEGRITY_FAILED)
    if not isinstance(value["id"], str) or any(
        not isinstance(payload[key], str) for key in QDRANT_POINT_PAYLOAD_FIELDS_V1
    ):
        raise KnowledgeQueryFailure(KnowledgeResultReason.INTEGRITY_FAILED)
    return QueryIndexHitV1(value["id"], score, **{key: payload[key] for key in QDRANT_POINT_PAYLOAD_FIELDS_V1})
