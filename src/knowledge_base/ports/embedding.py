"""单文本 嵌入服务嵌入的无连接端口、响应和受控失败；构建与查询共同消费。"""

from __future__ import annotations

import math
from dataclasses import dataclass
from typing import Protocol, runtime_checkable

__all__ = [
    "EmbeddingClientPort",
    "ManagedEmbeddingClientPort",
    "EmbeddingResponseV1",
    "EmbeddingRateLimited",
    "EmbeddingRequestTimedOut",
    "EmbeddingServiceUnavailable",
    "EmbeddingUpstreamUnavailable",
]


class EmbeddingUpstreamUnavailable(RuntimeError):
    """嵌入服务未返回可验证的单输入向量。"""

    def __init__(self, reason_code: str) -> None:
        """只保留固定原因码，不携带 URL、正文或上游响应。

        参数:
            reason_code（str）表示调用方可安全映射且不含端点或正文的失败分类。
        """

        self.reason_code = reason_code
        super().__init__(f"embedding_unavailable:{reason_code}")


class EmbeddingRateLimited(EmbeddingUpstreamUnavailable):
    """嵌入服务返回 429；调用方必须失败且不得自动重试。"""


class EmbeddingServiceUnavailable(EmbeddingUpstreamUnavailable):
    """固定嵌入服务未接受连接，或明确报告服务暂不可用。"""


class EmbeddingRequestTimedOut(EmbeddingUpstreamUnavailable):
    """嵌入服务请求用完调用方分配的剩余时间或客户端单次调用上限。"""


@dataclass(frozen=True, slots=True)
class EmbeddingResponseV1:
    """嵌入服务单输入 `/embed` 的供应商响应。"""

    vector: tuple[float, ...]

    def __post_init__(self) -> None:
        """要求非空有限 float 元组；维数与 L2 归一化由文档向量适配器核对。"""

        if type(self.vector) is not tuple or not self.vector:
            raise ValueError("嵌入服务向量响应必须为非空 tuple")
        if any(type(value) is not float or not math.isfinite(value) for value in self.vector):
            raise ValueError("嵌入服务向量响应只能包含有限 float")


@runtime_checkable
class EmbeddingClientPort(Protocol):
    """只暴露固定 嵌入服务地址的单输入向量操作。"""

    async def embed_single(self, text: str, *, timeout_seconds: float) -> EmbeddingResponseV1:
        """发送一个字符串输入；不提供批量、路径或地址参数。

        参数:
            text（str）表示已经由上层预算约束的单个非空向量输入文本。
            timeout_seconds（float）表示当前绝对截止剩余的有限正秒数。

        返回:
            EmbeddingResponseV1: 已解码为有限浮点元组的单个供应商向量响应。
        """

        ...


class ManagedEmbeddingClientPort(EmbeddingClientPort, Protocol):
    """组合根承担真实连接池的生命周期。"""

    async def aclose(self) -> None:
        """等待所有连接资源释放。"""
