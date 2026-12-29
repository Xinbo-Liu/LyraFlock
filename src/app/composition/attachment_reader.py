"""把会话资料读取连接到宿主已装配的 OCR 与视觉模型。每次调用共用任务剩余期限和模型容量。"""

import asyncio
from collections.abc import AsyncIterator, Awaitable, Callable
from dataclasses import asdict
from datetime import datetime
from hashlib import sha256
from typing import assert_never

from pydantic import JsonValue

from agent_contracts.foundation.document_media import BINARY_INPUT_MAX_BYTES, DocumentPassage
from agent_contracts.foundation.image import IMAGE_MAX_PIXELS, ImageHeaderError, ImagePixelLimitError, image_dimensions
from agent_contracts.tasks.models import ReadingCoverage
from app.application.plugins.configuration import PluginConfigurationService
from app.application.plugins.manager import PluginManager
from app.application.tasks.attachment_tool import AttachmentRead, AttachmentReading
from app.composition.visual_recognition import InstanceImageReader
from app.schemas.attachments import AttachmentData
from knowledge_base.adapters.document_processing.private_document import IsolatedDocumentReader


async def _original_bytes(content: bytes) -> AsyncIterator[bytes]:
    yield content


class ConversationMediaReader:
    """组合隔离文档解析与实例图片识别，保留附件内的位置和读取限制。"""

    def __init__(self, plugins: PluginManager | None, policy: PluginConfigurationService | None) -> None:
        self._images = InstanceImageReader(plugins, policy)
        self._documents = IsolatedDocumentReader()

    async def read(
        self,
        file: AttachmentData,
        stream: AsyncIterator[bytes],
        request: AttachmentRead,
        *,
        deadline: datetime,
        authorize: Callable[[], Awaitable[bool]],
    ) -> AttachmentReading:
        """按选定页或部件读取材料，保留来源位置，并用限制说明表达解析失败或尚未覆盖的内容。"""
        match file.media_type:
            case "image/jpeg" | "image/png":
                if request.page != 1 or request.image != 1:
                    return AttachmentReading(limitations=("独立图片的 page 和 image 均为 1。",))
                if request.offset != 0:
                    return AttachmentReading(limitations=("独立图片不支持片段续读，请使用 offset=0 读取整图。",))
                kind = file.media_type.removeprefix("image/")
                if file.size_bytes <= BINARY_INPUT_MAX_BYTES:
                    content = b"".join([part async for part in stream])
                    try:
                        await asyncio.to_thread(image_dimensions, content, file.media_type, IMAGE_MAX_PIXELS)
                    except ImagePixelLimitError:
                        stream = _original_bytes(content)
                    except ImageHeaderError:
                        return AttachmentReading(limitations=("图片头部无法读取，请重新导出 PNG 或 JPEG。",))
                    else:
                        if request.question and (b"Exif\x00\x00" in content or b"eXIf" in content):
                            # 交给已有的隔离图片读取器按显示方向还原整图，避免对旋转前的像素判断方向。
                            stream = _original_bytes(content)
                        else:
                            return await self._image(file.attachment_ref, file.media_type, content, request,
                                                     {"page": 1}, deadline, authorize)
            case "application/pdf":
                if request.image != 1:
                    return AttachmentReading(limitations=("PDF 按整页画面读取，image 必须为 1。",))
                kind = "pdf"
            case "application/vnd.openxmlformats-officedocument.wordprocessingml.document":
                kind = "docx"
            case "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet":
                kind = "xlsx"
            case _ as unsupported:
                assert_never(unsupported)
        try:
            result, pixels = await self._documents.read(
                stream,
                kind=kind,
                image=request.image,
                page=request.page,
                offset=request.offset,
                render=bool(request.question),
                deadline=deadline,
            )
        except (ValueError, OSError, EOFError, TimeoutError):
            if kind in {"png", "jpeg"}:
                return AttachmentReading(limitations=("未能生成图片识别副本。可查看原图，或将图片分段后重新添加。",))
            return AttachmentReading(limitations=("本次未能解析所选文档位置，可以保留原件并重试。",))
        limits = list(result.limitations)
        visual = (
            await self._image(
                file.attachment_ref, result.image_type, pixels, request, result.image_location, deadline, authorize
            )
            if result.image_type is not None
            else AttachmentReading()
        )
        coverage = None
        if result.native_passage_count is not None:
            read_characters = sum(len(p.text) for p in result.passages[:result.native_passage_count])
            end_unit = request.page if result.next_offset is None else request.page - 1
            coverage = ReadingCoverage(reading_ref="attachment:" + file.attachment_ref, total_units=result.units,
                start_unit=request.page - 1, start_character=result.start_character, end_unit=end_unit,
                end_character=0 if result.next_offset is None else result.start_character + read_characters,
                read_characters=read_characters, reached_end=end_unit == result.units)
        return AttachmentReading((*result.passages, *visual.passages), (*limits, *visual.limitations),
            coverage=coverage, window_passage_count=result.native_passage_count or 0,
            next_offset=result.next_offset, image_count=result.images, image_read=visual.image_read,
            vision_unavailable=visual.vision_unavailable, visual_frame_digest=visual.visual_frame_digest)

    async def _image(
        self,
        ref: str,
        media_type: str,
        content: bytes,
        request: AttachmentRead,
        location: dict[str, JsonValue],
        deadline: datetime,
        authorize: Callable[[], Awaitable[bool]],
    ) -> AttachmentReading:
        result = await self._images.read(ref, media_type, content, request.question, deadline, authorize)
        passages: list[DocumentPassage] = []
        digest = "sha256:" + sha256(content).hexdigest() if request.question else None
        frame: dict[str, JsonValue] = {**location, "page": request.page, "image": request.image,
                                       "frame_digest": digest}
        for index, block in enumerate(result.blocks, 1):
            if block.method != "ocr" or request.question:
                continue
            position: dict[str, JsonValue] = {**location, "block": index, "method": "ocr"}
            if block.bbox is not None:
                position["bbox"] = list(block.bbox)
            passages.append(DocumentPassage(block.text, position, verbatim=True))
        for item in result.attributes:
            position = {**frame, "method": "visual", "block": len(passages) + 1,
                        "visual_kind": "attribute", "attribute": asdict(item)}
            if item.bbox is not None:
                position["bbox"] = list(item.bbox)
            passages.append(DocumentPassage(item.text, position, verbatim=False))
        positions = result.positions
        limits = result.limitations
        if request.return_visual == "comparison":
            positions = tuple(p for p in positions if p.reference is not None)
            if not positions:
                limits = (*limits, "尚未取得两个对象可区分的定位，无法核实相对位置。")
        for relation in positions:
            location = {**frame, "method": "visual", "block": len(passages) + 1,
                        "bbox": list(relation.bbox), "visual_kind": "position", "position": asdict(relation)}
            passages.append(DocumentPassage(relation.statement, location, verbatim=False))
        return AttachmentReading(tuple(passages), limits,
            image_count=1, image_read=bool(passages) and result.completed and not limits,
            vision_unavailable=result.vision_unavailable,
            visual_frame_digest=digest)
