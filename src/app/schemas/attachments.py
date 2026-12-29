"""会话私有附件的公开合同；上传声明、内容和任务选择分别提交。"""

from collections.abc import Mapping, Sequence
from typing import Annotated, Literal

from pydantic import AfterValidator, Field, field_validator
from pydantic_core import PydanticCustomError

from agent_contracts.foundation.document_media import DOCUMENT_INPUT_MAX_BYTES
from agent_contracts.foundation.image import ATTACHMENT_IMAGE_MAX_PIXELS
from app.schemas.common import StrictSchema, WireDateTime, WireSafeRef

ATTACHMENT_MAX_BYTES = DOCUMENT_INPUT_MAX_BYTES
_SIZE_ERROR = "attachment_size_exceeded"
_SIZE_MESSAGE = f"单个附件不能超过 {ATTACHMENT_MAX_BYTES // 1024**2} MiB，请压缩文件或拆分后重新添加。"
ATTACHMENT_MAX_COUNT = 8
ATTACHMENT_CHUNK_BYTES = 1024 * 1024
AttachmentMediaType = Literal[
    "image/png",
    "image/jpeg",
    "application/pdf",
    "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
    "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
]
ATTACHMENT_OVERVIEW = "请简要概述本次所附文件的内容，并指出无法辨认的部分。"


def _unique_refs(refs: list[str]) -> list[str]:
    if len(refs) != len(set(refs)):
        raise ValueError("同一附件不能重复选择")
    return refs


AttachmentRefs = Annotated[list[WireSafeRef], Field(max_length=ATTACHMENT_MAX_COUNT), AfterValidator(_unique_refs)]
AttachmentFilename = Annotated[str, Field(min_length=1, max_length=240)]


def attachment_size_limit_details() -> dict[str, str]:
    """生成附件超出字节上限时对外公开的字段和处理办法。"""
    return {"field": "size_bytes", "size_bytes": _SIZE_MESSAGE}


def attachment_size_error(errors: Sequence[Mapping[str, object]]) -> dict[str, str] | None:
    """从附件声明的校验结果生成公开字段提示，两个 HTTP 入口共用。"""
    if any(error.get("type") == _SIZE_ERROR for error in errors):
        return attachment_size_limit_details()
    return None


class AttachmentCreate(StrictSchema):
    """登记长度和可选摘要；服务端首次采用原件后固定内容身份。"""

    request_key: WireSafeRef
    filename: AttachmentFilename
    media_type: AttachmentMediaType = Field(json_schema_extra={"x-max-image-pixels": ATTACHMENT_IMAGE_MAX_PIXELS})
    size_bytes: int = Field(ge=1, json_schema_extra={"maximum": ATTACHMENT_MAX_BYTES})
    sha256: str | None = Field(default=None, pattern=r"^[a-f0-9]{64}$", description="可选的客户端完整性校验值")

    @field_validator("size_bytes")
    @classmethod
    def check_size(cls, value: int) -> int:
        """标识附件自身的字节上限，供客户端精确定位超限字段。"""
        if value > ATTACHMENT_MAX_BYTES:
            raise PydanticCustomError(_SIZE_ERROR, _SIZE_MESSAGE)
        return value

    @field_validator("filename")
    @classmethod
    def plain_filename(cls, value: str) -> str:
        """验证非空白单文件名称，拒绝路径分隔符及 ASCII 控制字符。"""
        if not value.strip() or any(c in "/\\" or ord(c) < 32 or ord(c) == 127 for c in value):
            raise ValueError("文件名必须是可显示的单个名称")
        return value


class MessageAttachment(StrictSchema):
    """已随用户消息发送的原件，下载仍须会话授权。"""

    attachment_ref: WireSafeRef
    filename: AttachmentFilename


class AttachmentData(StrictSchema):
    """原件可用性与内容识别独立；未采用的草稿带明确到期时间。"""

    attachment_ref: WireSafeRef
    conversation_id: WireSafeRef
    filename: str
    media_type: AttachmentMediaType
    size_bytes: int
    sha256: str | None
    state: Literal["pending", "ready", "attached"]
    expires_at: WireDateTime | None
