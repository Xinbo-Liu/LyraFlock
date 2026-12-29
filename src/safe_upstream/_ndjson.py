"""有界 NDJSON 解码；按完整 UTF-8 记录交付，不缓存整条模型响应。"""

from collections.abc import AsyncIterator, Awaitable, Callable


class EmptyStreamError(ValueError):
    """响应未包含任何 JSON 记录。"""


async def read_objects(
    chunks: AsyncIterator[bytes], *, maximum: int,
    decode: Callable[[bytes], dict[str, object]],
    receive: Callable[[dict[str, object]], Awaitable[None]],
) -> tuple[dict[str, object], int]:
    """从已解压字节流逐条解码记录，并等待接收方处理，返回最后一条记录和累计字节数。

    ``maximum`` 限制整个流的累计字节；``decode`` 负责 UTF-8 与 JSON object 校验。空行忽略，
    末尾无换行的非空记录也会交付；无记录时抛出 ``EmptyStreamError``，超限时抛出含固定原因码的
    ``OverflowError``。解码与接收方异常直接传播，已交付记录不撤回。
    """
    pending = bytearray()
    total = 0
    last: dict[str, object] | None = None
    async for chunk in chunks:
        total += len(chunk)
        if total > maximum:
            raise OverflowError("ndjson_response_too_large")
        start = 0
        while (end := chunk.find(b"\n", start)) >= 0:
            if pending:
                line = b"".join((pending, memoryview(chunk)[start:end]))
                pending.clear()
            else:
                line = chunk[start:end]
            if line and not line.isspace():
                last = decode(line)
                await receive(last)
            start = end + 1
        pending.extend(chunk[start:])
    if pending and not pending.isspace():
        last = decode(bytes(pending))
        await receive(last)
    if last is None:
        raise EmptyStreamError("ndjson_response_empty")
    return last, total
