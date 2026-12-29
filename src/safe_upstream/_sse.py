"""有界 UTF-8 SSE 解码；只交付完整事件，不解释模型 JSON 或结束标记。"""

import codecs
import re
from collections.abc import AsyncIterator, Awaitable, Callable
from dataclasses import dataclass
from io import StringIO


@dataclass(frozen=True, slots=True)
class SafeUpstreamSseEvent:
    """一次完整 SSE 数据事件；注释、重连提示及事件 ID 不改变请求语义。"""

    data: str
    event: str = "message"


class SseStreamError(ValueError):
    """响应编码、事件边界或空流不符合 SSE 合同。"""


async def read_events(
    chunks: AsyncIterator[bytes], *, maximum: int,
    receive: Callable[[SafeUpstreamSseEvent], Awaitable[None]],
    event_maximum: int | None = None,
) -> tuple[int, int]:
    """按累计解压字节限额读取完整事件；UTF-8 和 CRLF 可以跨网络分片。

    空行提交事件，多行 data 以换行连接；忽略注释和未消费的标准字段。EOF 不能提交尚未遇到空行的
    数据事件，以免把截断内容当作完整响应。接收端异常保持原类型，由共同 HTTP 生命周期关闭响应。
    """
    decoder = codecs.getincrementaldecoder("utf-8")("strict")
    pending = StringIO()
    skip_lf = False
    data: list[str] = []
    event = "message"
    total = count = 0
    event_size = 0
    event_limit = maximum if event_maximum is None else event_maximum
    first = True

    def append(fragment: str) -> None:
        """事件缓冲独立计量，长流不能放大单行或多行事件的内存上限。"""
        nonlocal event_size
        event_size += len(fragment.encode("utf-8"))
        if event_size > event_limit:
            raise OverflowError("sse_event_too_large")
        pending.write(fragment)

    async def consume() -> None:
        """只在事件结束处交付，正文不经过日志或全流复制。"""
        nonlocal event, count, event_size
        line = pending.getvalue()
        pending.seek(0)
        pending.truncate(0)
        if not line:
            if data:
                await receive(SafeUpstreamSseEvent("\n".join(data), event or "message"))
                count += 1
            data.clear()
            event = "message"
            event_size = 0
            return
        field, separator, value = line.partition(":")
        if separator and value.startswith(" "):
            value = value[1:]
        if field == "data":
            data.append(value)
        elif field == "event":
            event = value

    async def drain(text: str) -> None:
        """按 CR、LF 或 CRLF 立即结束一行，跨片的 CRLF 只计一次。"""
        nonlocal skip_lf
        if not text:
            return
        if skip_lf:
            text = text.removeprefix("\n")
        skip_lf = text.endswith("\r")
        start = 0
        for ending in re.finditer(r"\r\n|[\r\n]", text):
            if start < ending.start():
                append(text[start:ending.start()])
            start = ending.end()
            if event_size:
                await consume()
        if start < len(text):
            append(text[start:])

    async for chunk in chunks:
        total += len(chunk)
        if total > maximum:
            raise OverflowError("sse_response_too_large")
        try:
            decoded = decoder.decode(chunk)
        except UnicodeDecodeError as error:
            raise SseStreamError("sse_encoding_invalid") from error
        if first and decoded:
            decoded = decoded.removeprefix("\ufeff")
            first = False
        await drain(decoded)
    try:
        decoded = decoder.decode(b"", final=True)
    except UnicodeDecodeError as error:
        raise SseStreamError("sse_encoding_invalid") from error
    await drain(decoded)
    unfinished = pending.getvalue()
    if data or (unfinished and not unfinished.startswith(":")):
        raise SseStreamError("sse_event_incomplete")
    if not count:
        raise SseStreamError("sse_response_empty")
    return count, total
