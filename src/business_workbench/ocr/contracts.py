"""OCR 工作台输入、状态与资源默认值的唯一声明。"""

from typing import Literal

from pydantic import Field, field_validator

from agent_contracts.plugins.models import PLUGIN_BINARY_INPUT_MAX_BYTES
from agent_contracts.plugins.ocr_capabilities import RecognitionTask
from app.schemas.common import StrictSchema
from business_workbench.http_types import Uuid7
from internal_plugins.ocr.models import OcrExecutionSelection, OcrMode

type AttemptState = Literal["queued", "running", "succeeded", "degraded", "failed", "cancelled"]
type ImageState = Literal["pending", "ready", "failed"]


class OcrError(RuntimeError):
    """有限机器失败码；不把数据库或模型原始异常转交浏览器。"""

    def __init__(self, code: str, status: int = 409) -> None:
        super().__init__(code)
        self.code, self.status = code, status


class ImageRequest(StrictSchema):
    """元数据只用于限额预留与显示，文件名不能成为存储路径。"""

    filename: str = Field(min_length=1, max_length=255)
    media_type: Literal["image/png", "image/jpeg"]
    size_bytes: int = Field(gt=0, le=PLUGIN_BINARY_INPUT_MAX_BYTES)

    @field_validator("filename")
    @classmethod
    def readable_filename(cls, value: str) -> str:
        """文件名只作显示，拒绝不可见控制字符和首尾空白。"""
        if not value.isprintable() or value != value.strip():
            raise ValueError("ocr_filename_invalid")
        return value


class OcrSelectionRequest(StrictSchema):
    """调用方显式选择读取的策略修订，默认值也必须由用户当前看到的清单解析。"""

    configuration_revision: int = Field(ge=1, le=2**53 - 1, strict=True)
    model_ref: str = Field(min_length=1, max_length=64)
    mode: OcrMode
    recognition: RecognitionTask = "auto"


class BatchRequest(OcrSelectionRequest):
    """客户端重发元数据仍定位同一批次；不同内容不得复用原请求引用。"""

    request_ref: Uuid7
    images: list[ImageRequest] = Field(min_length=1, max_length=20)


class AttemptView(StrictSchema):
    """尝试元数据与结果正文分离；失败与取消也保留独立历史。"""

    attempt_ref: Uuid7
    state: AttemptState
    created_at: str
    started_at: str | None
    finished_at: str | None
    failure_code: str | None
    result_available: bool
    selection: OcrExecutionSelection


class ImageView(StrictSchema):
    """批次页面仅加载图片元数据，原图与完整结果按需单独读取。"""

    image_ref: Uuid7
    filename: str
    media_type: str
    size_bytes: int
    width: int | None
    height: int | None
    state: ImageState
    failure_code: str | None
    latest_attempt: AttemptView | None


class BatchView(StrictSchema):
    """单批次的真实阶段由提交时间、取消状态及逐图尝试组成，不伪造百分比。"""

    batch_ref: Uuid7
    created_at: str
    submitted_at: str | None
    deleted_at: str | None
    recover_until: str | None
    cancelled: bool
    images: list[ImageView]
    selection: OcrExecutionSelection


class BatchSummary(StrictSchema):
    """历史分页只包含计数和时间，不隐式读取图片或识别正文。"""

    batch_ref: Uuid7
    created_at: str
    deleted_at: str | None
    image_count: int
    active_count: int
    completed_count: int
    failed_count: int


class BatchPage(StrictSchema):
    """历史列表的元数据页；游标不包含原图或识别正文。"""
    items: list[BatchSummary]
    next_after_ref: str | None


class AttemptPage(StrictSchema):
    """单图尝试历史页，调用方按需另取已完成结果。"""
    items: list[AttemptView]
    next_after_ref: str | None


class QuotaView(StrictSchema):
    """用量包括回收站和在途预留；不公开其他账号的全局用量。"""

    account_used_bytes: int
    account_limit_bytes: int
    max_images: int
    max_image_bytes: int
    max_pixels: int
    media_types: tuple[str, ...]
