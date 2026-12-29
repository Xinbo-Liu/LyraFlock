"""锁定 TEI 文档向量接口的固定地址、单输入和有界响应边界。"""

from __future__ import annotations

import asyncio
import json
import math
import time
from typing import Final, NoReturn

import httpx2

from knowledge_base.adapters.embedding_instance import pinned_instance_v1, require_serving_identity_v1
from knowledge_base.domain.execution.network_policy import (
    KNOWLEDGE_HTTP_MAXIMUM_CALL_SECONDS_V1,
    KNOWLEDGE_HTTP_TIMEOUTS_V1,
)
from knowledge_base.domain.execution.service_endpoints import KnowledgeServiceEndpointsV1
from knowledge_base.ports.embedding import (
    EmbeddingRateLimited,
    EmbeddingRequestTimedOut,
    EmbeddingResponseV1,
    EmbeddingServiceUnavailable,
    EmbeddingUpstreamUnavailable,
)

__all__ = [
    "FixedTeiEmbeddingClientV1",
]


_MAXIMUM_REQUEST_BYTES: Final[int] = 262_144
_MAXIMUM_RESPONSE_BYTES: Final[int] = 32 * 4096 + 256
_MAXIMUM_CALL_SECONDS: Final[float] = KNOWLEDGE_HTTP_MAXIMUM_CALL_SECONDS_V1


class FixedTeiEmbeddingClientV1:
    """不读环境、不重试并流式限制响应字节的 TEI HTTP 客户端。"""

    def __init__(
        self,
        *,
        endpoints: KnowledgeServiceEndpointsV1,
        transport: httpx2.AsyncBaseTransport | None = None,
    ) -> None:
        """建立仅连接冻结内部 IP 的连接池；transport 只供协议级单元测试。

        参数:
            endpoints（KnowledgeServiceEndpointsV1）表示候选合同解析出的固定 TEI 内部端点。
            transport（httpx2.AsyncBaseTransport | None）表示协议测试可注入的传输，测试负责禁止外部副作用；
                为空时创建禁用代理、重定向与重试的生产连接池。
        """

        if not isinstance(endpoints, KnowledgeServiceEndpointsV1):
            raise TypeError("TEI service endpoints invalid")
        self._url = endpoints.tei_url
        self._authority = endpoints.tei_authority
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
        """关闭连接池；重复关闭不产生新网络行为。"""

        if self._closed:
            return
        self._closed = True
        await self._client.aclose()

    async def _verify_instance(self) -> None:
        """只向同一内部服务读取有界元数据，任何异常均阻止发送正文。"""
        try:
            async with self._client.stream(
                "GET", self._url.removesuffix("/embed") + "/info",
                headers={"Accept": "application/json", "Accept-Encoding": "identity", "Host": self._authority},
            ) as response:
                if response.status_code != 200:
                    raise EmbeddingServiceUnavailable("embedding_identity_unavailable")
                _require_json_media_type(response)
                require_serving_identity_v1(await _read_bounded_body(response, 16384), endpoint=self._url)
        except (OSError, ValueError, RecursionError) as error:
            raise EmbeddingUpstreamUnavailable("embedding_identity_invalid") from error

    async def embed_single(self, text: str, *, timeout_seconds: float) -> EmbeddingResponseV1:
        """以固定参数调用 `/embed`，成功响应必须是单个向量。

        请求编码耗时从网络预算扣除；网络读取后执行有字节上限的同步解码，解码不在异步超时块内。
        连接、读取、写入、连接池和总预算超时统一为 EmbeddingRequestTimedOut；调用取消不转换、不重试。
        本方法不证明任务租约仍有效，维数和归一化也由业务适配器继续核对。

        参数:
            text（str）表示已经由上层预算约束的单个非空向量输入文本。
            timeout_seconds（float）表示包含编码和网络读取的剩余有限正秒数。

        返回:
            EmbeddingResponseV1: 媒体类型、响应上限和有限浮点结构均通过验证的单向量响应。
        """

        if self._closed:
            raise EmbeddingUpstreamUnavailable("client_closed")
        if not isinstance(text, str) or not text:
            raise ValueError("TEI 单输入必须为非空文本")
        if (
            isinstance(timeout_seconds, bool)
            or not isinstance(timeout_seconds, int | float)
            or not math.isfinite(timeout_seconds)
            or timeout_seconds <= 0
        ):
            raise ValueError("TEI timeout_seconds 必须为有限正数")
        timeout = min(float(timeout_seconds), _MAXIMUM_CALL_SECONDS)
        encoding_started_ns = time.monotonic_ns()
        request_body = _encode_request(text)
        headers = {
            "Accept": "application/json",
            "Accept-Encoding": "identity",
            "Content-Type": "application/json; charset=utf-8",
            "Host": self._authority,
        }
        timeout -= (time.monotonic_ns() - encoding_started_ns) / 1_000_000_000
        if timeout <= 0:
            raise EmbeddingRequestTimedOut("deadline_before_network")
        try:
            async with asyncio.timeout(timeout):
                if pinned_instance_v1() is not None:
                    await self._verify_instance()
                async with self._client.stream(
                    "POST",
                    self._url,
                    content=request_body,
                    headers=headers,
                ) as response:
                    if response.status_code == 429:
                        raise EmbeddingRateLimited("http_429")
                    if response.status_code in {502, 503, 504}:
                        raise EmbeddingServiceUnavailable("service_unavailable")
                    if not 200 <= response.status_code < 300:
                        raise EmbeddingUpstreamUnavailable("http_status_rejected")
                    _require_json_media_type(response)
                    response_body = await _read_bounded_body(response, _MAXIMUM_RESPONSE_BYTES)
        except (TimeoutError, httpx2.TimeoutException) as error:
            raise EmbeddingRequestTimedOut("deadline_exceeded") from error
        except EmbeddingUpstreamUnavailable:
            raise
        except httpx2.ConnectError as error:
            raise EmbeddingServiceUnavailable("network_error") from error
        except (httpx2.HTTPError, OSError) as error:
            raise EmbeddingUpstreamUnavailable("network_error") from error
        return _decode_single_embedding(response_body)


def _encode_request(text: str) -> bytes:
    """编码冻结字段集并在联网前执行 TEI 载荷限制。"""

    try:
        body = json.dumps(
            {
                "dimensions": None,
                "inputs": text,
                "normalize": True,
                "prompt_name": None,
                "truncate": False,
            },
            ensure_ascii=False,
            allow_nan=False,
            separators=(",", ":"),
        ).encode("utf-8", errors="strict")
    except ValueError:
        raise ValueError("TEI 单输入不能编码为严格 UTF-8 JSON") from None
    if len(body) > _MAXIMUM_REQUEST_BYTES:
        raise ValueError("TEI 单输入请求超过固定载荷上限")
    return body


def _require_json_media_type(response: httpx2.Response) -> None:
    """检查 JSON 媒体类型及无压缩声明；UTF-8 正文由后续解码入口严格核对。"""

    content_encoding = response.headers.get("Content-Encoding")
    if content_encoding not in {None, "", "identity"}:
        raise EmbeddingUpstreamUnavailable("content_encoding_rejected")
    media_type = response.headers.get("Content-Type", "").split(";", 1)[0].strip().lower()
    if media_type != "application/json":
        raise EmbeddingUpstreamUnavailable("content_type_rejected")


async def _read_bounded_body(response: httpx2.Response, maximum_bytes: int) -> bytes:
    """按响应块累计字节，遇到超限块即失败；不返回截断正文。"""

    body = bytearray()
    async for chunk in response.aiter_bytes():
        if len(body) + len(chunk) > maximum_bytes:
            raise EmbeddingUpstreamUnavailable("response_too_large")
        body.extend(chunk)
    if not body:
        raise EmbeddingUpstreamUnavailable("empty_response")
    return bytes(body)


def _decode_single_embedding(raw: bytes) -> EmbeddingResponseV1:
    """严格解码单输入 TEI 数组，拒绝对象、多输入和非有限 JSON 常量。"""

    try:
        decoded = json.loads(
            raw.decode("utf-8", errors="strict"),
            parse_constant=_reject_json_constant,
        )
    except (ValueError, RecursionError):
        raise EmbeddingUpstreamUnavailable("response_json_invalid") from None
    if not isinstance(decoded, list) or len(decoded) != 1 or not isinstance(decoded[0], list):
        raise EmbeddingUpstreamUnavailable("response_shape_invalid")
    values: list[float] = []
    for value in decoded[0]:
        if isinstance(value, bool) or not isinstance(value, int | float):
            raise EmbeddingUpstreamUnavailable("vector_value_invalid")
        try:
            converted = float(value)
        except OverflowError:
            raise EmbeddingUpstreamUnavailable("vector_value_invalid") from None
        if not math.isfinite(converted):
            raise EmbeddingUpstreamUnavailable("vector_value_invalid")
        values.append(converted)
    try:
        return EmbeddingResponseV1(vector=tuple(values))
    except ValueError as error:
        raise EmbeddingUpstreamUnavailable("vector_value_invalid") from error


def _reject_json_constant(_value: str) -> NoReturn:
    """拒绝 JSON 标准以外的 NaN 与 Infinity。"""

    raise ValueError("non_finite_json_number")
