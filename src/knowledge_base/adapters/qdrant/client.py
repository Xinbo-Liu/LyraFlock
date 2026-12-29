"""Qdrant 构建写入的三项固定 HTTP 操作与请求、响应边界。"""

from __future__ import annotations

import asyncio
import math
import re
import time
from typing import Final

import httpx2

from knowledge_base.adapters.qdrant.collection_schema import QDRANT_POINT_PAYLOAD_FIELDS_V1
from knowledge_base.adapters.qdrant.protocol import (
    JsonObject,
    QdrantCredentialError,
    QdrantJsonObjectV1,
    QdrantRequestRejected,
    QdrantUpsertResultUnknown,
    QdrantUpstreamUnavailable,
    ValidatedQdrantWriterJwtV1,
    decode_json_object,
    encode_json_object,
    read_bounded_body,
    require_collection_ref,
    require_json_media_type,
)
from knowledge_base.domain.execution.network_policy import (
    KNOWLEDGE_HTTP_MAXIMUM_CALL_SECONDS_V1,
    KNOWLEDGE_HTTP_TIMEOUTS_V1,
)
from knowledge_base.domain.execution.service_endpoints import KnowledgeServiceEndpointsV1

__all__ = [
    "FixedQdrantBuildClientV1",
]


_MAXIMUM_COLLECTION_RESPONSE_BYTES: Final[int] = 256 * 1024
_MAXIMUM_UPSERT_RESPONSE_BYTES: Final[int] = 64 * 1024
# 十六点的 1,024 维稠密向量和最多 512 项稀疏向量仍小于 2 MiB。
_MAXIMUM_POINTS_RESPONSE_BYTES: Final[int] = 2 * 1024 * 1024
_MAXIMUM_CALL_SECONDS: Final[float] = KNOWLEDGE_HTTP_MAXIMUM_CALL_SECONDS_V1
_POINT_ID_PATTERN: Final[re.Pattern[str]] = re.compile(
    r"[0-9a-f]{8}-[0-9a-f]{4}-7[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}"
)


class FixedQdrantBuildClientV1:
    """地址、路径、方法和 query 均不可由调用方扩展的 Qdrant 客户端。"""

    def __init__(
        self,
        *,
        endpoints: KnowledgeServiceEndpointsV1,
        transport: httpx2.AsyncBaseTransport | None = None,
    ) -> None:
        """建立无环境代理、无重定向、无重试的内部数据网连接池。

        参数:
            endpoints（KnowledgeServiceEndpointsV1）表示父任务密封并认证的固定内部 Qdrant 端点。
            transport（httpx2.AsyncBaseTransport | None）表示测试可注入的传输；为空时创建正式连接池。
        """

        if not isinstance(endpoints, KnowledgeServiceEndpointsV1):
            raise TypeError("Qdrant service endpoints invalid")
        self._origin = endpoints.qdrant_origin
        self._authority = endpoints.qdrant_authority
        active_transport = transport
        if active_transport is None:
            active_transport = httpx2.AsyncHTTPTransport(
                retries=0,
                trust_env=False,
                proxy=None,
                limits=httpx2.Limits(max_connections=1, max_keepalive_connections=1),
            )
        self._client = httpx2.AsyncClient(
            auth=None,
            cookies=None,
            follow_redirects=False,
            proxy=None,
            transport=active_transport,
            trust_env=False,
            timeout=httpx2.Timeout(**dict(KNOWLEDGE_HTTP_TIMEOUTS_V1)),
        )
        self._closed = False

    async def aclose(self) -> None:
        """关闭写入连接池；重复关闭不产生新请求。"""

        if self._closed:
            return
        self._closed = True
        await self._client.aclose()

    async def get_collection(
        self,
        *,
        collection_ref: str,
        credential: ValidatedQdrantWriterJwtV1,
        timeout_seconds: float,
    ) -> QdrantJsonObjectV1:
        """执行唯一允许的集合模式预检操作。

        参数:
            collection_ref（str）表示凭据绑定的目标集合或同空间只读基准集合标识。
            credential（ValidatedQdrantWriterJwtV1）表示由上层完成声明与任务绑定核对的 JWT。
            timeout_seconds（float）表示不得超过客户端硬上限的本次读取预算。

        返回:
            QdrantJsonObjectV1: 通过响应状态、媒体类型及容量核对的集合模式。
        """

        require_collection_ref(collection_ref)
        _require_credential_collection(credential, collection_ref, write=False)
        return await self._request(
            operation="get_collection",
            method="GET",
            url=f"{self._origin}/collections/{collection_ref}",
            payload=None,
            credential=credential,
            timeout_seconds=timeout_seconds,
            success_limit=_MAXIMUM_COLLECTION_RESPONSE_BYTES,
        )

    async def upsert_points(
        self,
        *,
        collection_ref: str,
        points: tuple[JsonObject, ...],
        credential: ValidatedQdrantWriterJwtV1,
        timeout_seconds: float,
    ) -> QdrantJsonObjectV1:
        """以固定 query 写入 1..16 个已由适配器冻结的点对象。

        参数:
            collection_ref（str）表示任务独占集合标识。
            points（tuple[JsonObject, ...]）表示已冻结字段的一至十六个点对象。
            credential（ValidatedQdrantWriterJwtV1）表示与集合和尝试绑定的 JWT。
            timeout_seconds（float）表示本次强顺序写入的最大等待秒数。

        返回:
            QdrantJsonObjectV1: 同步强顺序写请求的有界 JSON 响应；不在此处确认业务完成状态。
        """

        require_collection_ref(collection_ref)
        _require_credential_collection(credential, collection_ref, write=True)
        if type(points) is not tuple or not 1 <= len(points) <= 16:
            raise ValueError("Qdrant upsert 必须包含 1..16 个点")
        if any(not isinstance(point, dict) for point in points):
            raise ValueError("Qdrant upsert 点必须为 JSON 对象")
        return await self._request(
            operation="upsert_points",
            method="PUT",
            url=f"{self._origin}/collections/{collection_ref}/points?wait=true&ordering=strong",
            payload={"points": list(points)},
            credential=credential,
            timeout_seconds=timeout_seconds,
            success_limit=_MAXIMUM_UPSERT_RESPONSE_BYTES,
        )

    async def get_points(
        self,
        *,
        collection_ref: str,
        point_ids: tuple[str, ...],
        credential: ValidatedQdrantWriterJwtV1,
        timeout_seconds: float,
    ) -> QdrantJsonObjectV1:
        """只按显式稳定标识读取 1..16 个点，不提供滚动或检索能力。

        参数:
            collection_ref（str）表示凭据绑定的目标集合或同空间只读基准集合标识。
            point_ids（tuple[str, ...]）表示精确回读的唯一 UUIDv7 点标识。
            credential（ValidatedQdrantWriterJwtV1）表示与当前尝试绑定的 JWT。
            timeout_seconds（float）表示精确回读可占用的最大秒数。

        返回:
            QdrantJsonObjectV1: 按固定投影发起请求后取得的有界响应；点集合与记录内容仍需上层核验。
        """

        require_collection_ref(collection_ref)
        _require_credential_collection(credential, collection_ref, write=False)
        if type(point_ids) is not tuple or not 1 <= len(point_ids) <= 16:
            raise ValueError("Qdrant get_points 必须包含 1..16 个显式点标识")
        if any(_POINT_ID_PATTERN.fullmatch(point_id) is None for point_id in point_ids):
            raise ValueError("Qdrant get_points 包含非法稳定点标识")
        if len(set(point_ids)) != len(point_ids):
            raise ValueError("Qdrant get_points 不得包含重复点标识")
        return await self._request(
            operation="get_points",
            method="POST",
            url=f"{self._origin}/collections/{collection_ref}/points",
            payload={
                "ids": list(point_ids),
                "with_payload": list(QDRANT_POINT_PAYLOAD_FIELDS_V1),
                "with_vector": ["dense", "lexical_bm25"],
            },
            credential=credential,
            timeout_seconds=timeout_seconds,
            success_limit=_MAXIMUM_POINTS_RESPONSE_BYTES,
        )

    async def _request(
        self,
        *,
        operation: str,
        method: str,
        url: str,
        payload: JsonObject | None,
        credential: ValidatedQdrantWriterJwtV1,
        timeout_seconds: float,
        success_limit: int,
    ) -> QdrantJsonObjectV1:
        """执行三项固定操作之一，并按操作区分普通失败与写结果未知。"""

        if self._closed:
            raise QdrantUpstreamUnavailable("client_closed")
        if operation not in {"get_collection", "get_points", "upsert_points"}:
            raise RuntimeError("Qdrant 构建客户端拒绝未登记操作")
        if not isinstance(credential, ValidatedQdrantWriterJwtV1):
            raise QdrantCredentialError("Qdrant 构建客户端需要已核对 JWT")
        timeout = _require_timeout(timeout_seconds)
        encoding_started_ns = time.monotonic_ns()
        request_body = None if payload is None else encode_json_object(payload)
        headers = {
            "Accept": "application/json",
            "Accept-Encoding": "identity",
            "Authorization": credential._authorization_header(),
            "Host": self._authority,
        }
        if request_body is not None:
            headers["Content-Type"] = "application/json; charset=utf-8"
        timeout -= (time.monotonic_ns() - encoding_started_ns) / 1_000_000_000
        if timeout <= 0:
            raise QdrantUpstreamUnavailable("deadline_before_network")
        try:
            async with asyncio.timeout(timeout):
                async with self._client.stream(
                    method,
                    url,
                    content=request_body,
                    headers=headers,
                ) as response:
                    if not 200 <= response.status_code < 300:
                        raise QdrantRequestRejected(
                            "credential_rejected" if response.status_code in {401, 403} else "http_status_rejected"
                        )
                    require_json_media_type(response)
                    raw = await read_bounded_body(response, success_limit)
                    return QdrantJsonObjectV1(decode_json_object(raw))
        except QdrantRequestRejected:
            raise
        except (httpx2.HTTPError, OSError):
            if operation == "upsert_points":
                raise QdrantUpsertResultUnknown("upsert_response_unknown") from None
            raise QdrantUpstreamUnavailable("network_or_deadline") from None
        except QdrantUpstreamUnavailable as error:
            if operation == "upsert_points":
                raise QdrantUpsertResultUnknown("upsert_response_unverifiable") from error
            raise
        except (ValueError, RecursionError) as error:
            if operation == "upsert_points":
                raise QdrantUpsertResultUnknown("upsert_response_unverifiable") from error
            raise QdrantUpstreamUnavailable("response_json_invalid") from error


def _require_credential_collection(
    credential: ValidatedQdrantWriterJwtV1, collection_ref: str, *, write: bool,
) -> None:
    """客户端同样执行集合边界，禁止经通用写方法修改只读基准。"""
    if not isinstance(credential, ValidatedQdrantWriterJwtV1):
        raise QdrantCredentialError("Qdrant 构建客户端需要已核对 JWT")
    if collection_ref != credential.collection_ref and (write or collection_ref != credential.reuse_collection_ref):
        raise QdrantCredentialError("Qdrant 操作超出本次尝试的集合权限")


def _require_timeout(value: float) -> float:
    """核对调用方传入的正有限秒数并限制为最多三十秒；不读取时钟或计算任务剩余期限。"""

    if isinstance(value, bool) or not isinstance(value, int | float) or not math.isfinite(value) or value <= 0:
        raise ValueError("Qdrant timeout_seconds 必须为有限正数")
    return min(float(value), _MAXIMUM_CALL_SECONDS)
