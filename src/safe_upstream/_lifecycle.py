"""统一 HTTP 请求预算与资源清理所有权；错误码和诊断由各调用边界裁决。"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from dataclasses import dataclass

import httpx2

__all__ = ["DeferredResponseStream", "RequestBudget", "await_owned_cleanup", "close_response"]


@dataclass(frozen=True, slots=True)
class RequestBudget:
    """在同一单调时钟起点预留清理时间，不在阶段切换时续签预算。

    字段:
        data_deadline（float）是连接、读取与解析的绝对单调截止时间。
        total_deadline（float）是包括清理在内的绝对单调截止时间。
        data_timeout_seconds（float）是扣除清理预留后的时长，供底层阶段 timeout 使用。
    """

    data_deadline: float
    total_deadline: float
    data_timeout_seconds: float

    @classmethod
    def start(cls, timeout_seconds: float) -> RequestBudget:
        """从同一单调时钟起点为总预算预留至多一秒、至多百分之二十的清理时间。

        调用方须先将 timeout_seconds 校验为正且有限；数据阶段与清理阶段不续签预算。
        """
        cleanup_reserve = min(1.0, timeout_seconds * 0.2)
        data_timeout = timeout_seconds - cleanup_reserve
        started = asyncio.get_running_loop().time()
        return cls(started + data_timeout, started + timeout_seconds, data_timeout)


class DeferredResponseStream(httpx2.AsyncByteStream):
    """把 HTTPX 自动关闭降为逻辑关闭，真实流只由请求清理任务持有。"""

    def __init__(self, stream: httpx2.AsyncByteStream) -> None:
        """独占接管 HTTPX 返回的真实流，由请求唯一清理任务最终关闭。"""
        self._stream = stream

    async def __aiter__(self) -> AsyncIterator[bytes]:
        """原样交付正文，不预读或缓存整流；解压、容量和解析由响应读取边界负责。"""
        async for chunk in self._stream:
            yield chunk

    async def aclose(self) -> None:
        """仅完成 HTTPX 逻辑关闭，不在正文迭代中等待物理关闭。"""

    async def aclose_underlying(self) -> None:
        """由唯一清理任务关闭真实流，异常和取消交给该任务消费。"""
        await self._stream.aclose()


async def close_response(
    response: httpx2.Response,
    stream: DeferredResponseStream | None,
    *,
    deadline: float,
) -> None:
    """依次完成逻辑和物理关闭；前步失败仍尝试后步，并保留首次失败。

    每步沿用入口固定的绝对总截止，前步取消不增加后步预算。未接管 stream 时只关闭 response。
    """
    failure: BaseException | None = None
    try:
        async with asyncio.timeout_at(deadline):
            await response.aclose()
    except BaseException as exc:
        failure = exc
    if stream is not None:
        try:
            async with asyncio.timeout_at(deadline):
                await stream.aclose_underlying()
        except BaseException as exc:
            if failure is None:
                failure = exc
    if failure is not None:
        raise failure


async def await_owned_cleanup(
    close_task: asyncio.Task[None],
) -> tuple[BaseException | None, asyncio.CancelledError | None]:
    """等待唯一清理任务真实终止，分别返回清理失败与首次父任务取消。

    父任务重复取消不穿透 shield；清理期限由 close_task 自身约束。调用方不能再次关闭相同资源，
    应保留主失败、记录附加清理诊断，再传播取消或映射错误码。

    注入的 transport 必须响应取消；同进程无法强制终止永久吞取消的实现。
    """
    cancellation: asyncio.CancelledError | None = None
    current_task = asyncio.current_task()
    while not close_task.done():
        try:
            await asyncio.shield(close_task)
        except asyncio.CancelledError as exc:
            if current_task is not None and current_task.cancelling() > 0 and cancellation is None:
                cancellation = exc
            if close_task.done():
                break
        except BaseException:
            break

    failure: BaseException | None = None
    try:
        close_task.result()
    except BaseException as exc:
        failure = exc
    return failure, cancellation
