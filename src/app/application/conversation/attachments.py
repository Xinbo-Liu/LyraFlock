"""会话附件的传输及访问用例。上传内容在短事务采用前完成限长、摘要与格式核对。"""

import asyncio
from collections.abc import AsyncIterable, AsyncIterator, Awaitable, Callable
from hashlib import sha256
from io import BytesIO
from mmap import ACCESS_READ, mmap
from tempfile import TemporaryFile
from typing import BinaryIO, Protocol

from agent_contracts.foundation.image import (
    ATTACHMENT_IMAGE_MAX_PIXELS,
    ImageHeaderError,
    ImagePixelLimitError,
    image_dimensions,
)
from app.application.conversation.errors import ConversationServiceError
from app.application.tasks.authorization import task_owner
from app.application.tasks.models import TaskOwner
from app.schemas.attachments import (
    ATTACHMENT_CHUNK_BYTES,
    ATTACHMENT_MAX_BYTES,
    AttachmentCreate,
    AttachmentData,
    attachment_size_limit_details,
)
from app.schemas.context import TrustedContext
from app.schemas.response import ErrorCode


def _length_error(expected: int, actual: int) -> ConversationServiceError:
    """保留超过登记长度时的 413，并向两个入口提供同一修正办法。"""
    if actual > ATTACHMENT_MAX_BYTES:
        return ConversationServiceError(ErrorCode.REQUEST_BODY_TOO_LARGE, attachment_size_limit_details())
    code = ErrorCode.REQUEST_BODY_TOO_LARGE if actual > expected else ErrorCode.REQUEST_BODY_INVALID
    return ConversationServiceError(code, {"field": "size_bytes", "size_bytes":
        f"上传内容与登记的 {expected} 字节不符，请重新选择原文件后发送。"})


def _check_header(spool: BinaryIO, media_type: str) -> None:
    """核对原件头部后回到起点。JPEG 帧头可能在元数据之后，按需映射已暂存的文件。"""
    spool.seek(0)
    if media_type == "image/png":
        image_dimensions(spool.read(33), media_type, ATTACHMENT_IMAGE_MAX_PIXELS)
    elif media_type == "image/jpeg":
        if isinstance(spool, BytesIO):
            image_dimensions(spool.getvalue(), media_type, ATTACHMENT_IMAGE_MAX_PIXELS)
        else:
            with mmap(spool.fileno(), 0, access=ACCESS_READ) as encoded:
                image_dimensions(encoded, media_type, ATTACHMENT_IMAGE_MAX_PIXELS)
    else:
        magic = b"%PDF-" if media_type == "application/pdf" else b"PK\x03\x04"
        if spool.read(len(magic)) != magic:
            raise ConversationServiceError(ErrorCode.REQUEST_BODY_INVALID, {"field": "media_type",
                "media_type": "文件内容与所选格式不符，请确认文件格式并重新导出后添加。"})
    spool.seek(0)


class AttachmentStore(Protocol):
    """归属检查覆盖原件和元数据；实现必须在原件写入事务内再次检查会话状态。"""

    async def register(self, owner: TaskOwner, conversation_id: str, payload: AttachmentCreate) -> AttachmentData:
        """为当前会话归属登记上传声明，并按请求键校验重复登记的一致性。"""
        ...

    async def get(self, owner: TaskOwner, conversation_id: str, ref: str) -> AttachmentData:
        """按会话归属读取仍有效的附件元数据。"""
        ...

    async def put(
        self, owner: TaskOwner, file: AttachmentData, digest: str, chunks: AsyncIterable[bytes]
    ) -> AttachmentData:
        """在事务内复核会话状态，保存分块原件并固定完整性摘要。"""
        ...

    def chunks(self, owner: TaskOwner, file: AttachmentData) -> AsyncIterator[bytes]:
        """按当前归属逐块读取已上传原件，访问失效时终止。"""
        ...


class ConversationAttachments:
    """两个 HTTP 入口使用相同的归属、流式上传和授权读取语义。"""

    def __init__(self, store: AttachmentStore, authorize: Callable[..., Awaitable[TrustedContext]]) -> None:
        self._store, self._authorize = store, authorize

    async def _owner(self, context: TrustedContext, conversation_id: str) -> TaskOwner:
        current = await self._authorize(conversation_id, trusted_context=context)
        return task_owner(current)

    async def register(
        self, context: TrustedContext, conversation_id: str, payload: AttachmentCreate
    ) -> AttachmentData:
        """核对当前会话权限后登记上传声明。"""
        return await self._store.register(await self._owner(context, conversation_id), conversation_id, payload)

    async def get(self, context: TrustedContext, conversation_id: str, ref: str) -> AttachmentData:
        """核对当前会话权限后读取附件状态与元数据。"""
        return await self._store.get(await self._owner(context, conversation_id), conversation_id, ref)

    async def upload(
        self,
        context: TrustedContext,
        conversation_id: str,
        ref: str,
        source: AsyncIterable[bytes],
        declared_length: int | None = None,
    ) -> AttachmentData:
        """单块原件在内存中暂存，较大原件使用临时文件。核验长度、摘要与格式后重新核对会话权限。"""
        owner = await self._owner(context, conversation_id)
        file = await self._store.get(owner, conversation_id, ref)
        if declared_length is not None and declared_length != file.size_bytes:
            raise _length_error(file.size_bytes, declared_length)
        length, digest = 0, sha256()
        with (BytesIO() if file.size_bytes <= ATTACHMENT_CHUNK_BYTES else TemporaryFile()) as spool:
            async for chunk in source:
                if not chunk:
                    continue
                length += len(chunk)
                if length > file.size_bytes:
                    raise _length_error(file.size_bytes, length)
                digest.update(chunk)
                if isinstance(spool, BytesIO):
                    spool.write(chunk)
                else:
                    await asyncio.to_thread(spool.write, chunk)
            checksum = digest.hexdigest()
            if length != file.size_bytes:
                raise _length_error(file.size_bytes, length)
            if file.sha256 is not None and checksum != file.sha256:
                raise ConversationServiceError(ErrorCode.REQUEST_BODY_INVALID, {"field": "sha256",
                    "sha256": "文件内容与登记的校验值不符，请重新选择原文件后发送。"})
            try:
                await asyncio.to_thread(_check_header, spool, file.media_type)
            except ImagePixelLimitError as exc:
                message = (f"图片为 {exc.width} × {exc.height} 像素，"
                           f"超过单图 {ATTACHMENT_IMAGE_MAX_PIXELS // 10000} 万像素上限。"
                           "请降低分辨率或拆成多张图片后重新添加。")
                raise ConversationServiceError(ErrorCode.REQUEST_BODY_INVALID,
                                               {"field": "content", "content": message}) from exc
            except ImageHeaderError as exc:
                raise ConversationServiceError(ErrorCode.REQUEST_BODY_INVALID, {"field": "content",
                    "content": "图片头部无效或与所选格式不符，请重新导出为 PNG 或 JPEG 后添加。"}) from exc

            async def chunks() -> AsyncIterator[bytes]:
                if isinstance(spool, BytesIO):
                    yield spool.getvalue()
                else:
                    while part := await asyncio.to_thread(spool.read, ATTACHMENT_CHUNK_BYTES):
                        yield part

            return await self._store.put(await self._owner(context, conversation_id), file, checksum, chunks())

    async def download(
        self, context: TrustedContext, conversation_id: str, ref: str
    ) -> tuple[AttachmentData, AsyncIterator[bytes]]:
        """核对会话权限后提供已上传附件的元数据和分块流；待上传状态不可下载。"""
        owner = await self._owner(context, conversation_id)
        file = await self._store.get(owner, conversation_id, ref)
        if file.state == "pending":
            raise ConversationServiceError(ErrorCode.CONVERSATION_NOT_FOUND)
        return file, self._store.chunks(owner, file)
