"""用事件控制 HTTP 正文和关闭次序的异步响应流与传输替身。"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator

import httpx2


class ControlledResponseStream(httpx2.AsyncByteStream):
    """用事件控制正文读取与真实响应流关闭终态。"""

    def __init__(
        self,
        *,
        close_started: asyncio.Event,
        resume_close: asyncio.Event,
        body_started: asyncio.Event | None = None,
        resume_body: asyncio.Event | None = None,
        close_failure: Exception | None = None,
    ) -> None:
        """保存确定性同步点和可选关闭异常，不使用真实时钟等待。"""

        self._close_started = close_started
        self._resume_close = resume_close
        self._body_started = body_started
        self._resume_body = resume_body
        self._close_failure = close_failure
        self.closed = False

    async def __aiter__(self) -> AsyncIterator[bytes]:
        """可选暂停正文后返回一个合法 JSON object。"""

        if self._body_started is not None:
            self._body_started.set()
        if self._resume_body is not None:
            await self._resume_body.wait()
        yield b'{"ok":true}'

    async def aclose(self) -> None:
        """在测试放行前保持未关闭，放行后先记录真实终态再抛可选异常。"""

        self._close_started.set()
        await self._resume_close.wait()
        self.closed = True
        if self._close_failure is not None:
            raise self._close_failure


class ControlledResponseTransport(httpx2.AsyncBaseTransport):
    """返回真实异步字节流，并记录客户端传输关闭是否晚于响应流终态。"""

    def __init__(self, stream: ControlledResponseStream) -> None:
        """保存唯一响应流和关闭顺序记录。"""

        self._stream = stream
        self.closed = False
        self.stream_closed_when_transport_closed: bool | None = None

    async def handle_async_request(self, _request: httpx2.Request) -> httpx2.Response:
        """返回由测试同步点控制关闭的流式成功响应。"""

        return httpx2.Response(
            200,
            headers={"Content-Type": "application/json"},
            stream=self._stream,
        )

    async def aclose(self) -> None:
        """记录连接池关闭时响应流是否已经真实关闭。"""

        self.stream_closed_when_transport_closed = self._stream.closed
        self.closed = True
