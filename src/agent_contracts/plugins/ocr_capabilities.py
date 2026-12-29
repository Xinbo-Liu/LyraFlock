"""图像识别能力和传输协议的受信登记，运行时不得用模型名称推测能力。"""

from dataclasses import dataclass
from typing import Literal, get_args

OcrAdapter = Literal["unlimited", "vision_chat"]
RecognitionTask = Literal["auto", "text", "table"]


@dataclass(frozen=True, slots=True)
class RecognitionCapabilities:
    """由部署声明能提取的原始证据以及支持的模板，策略只能缩小能力。"""

    text: bool
    table: bool
    visual_question: bool
    template_profile: Literal["standard", "thinking", "qwen"] = "standard"
    structured_output: bool = False

    def __post_init__(self) -> None:
        """至少声明一种已经验证的识别能力。"""
        flags = self.text, self.table, self.visual_question, self.structured_output
        if (not all(type(value) is bool for value in flags)
                or self.template_profile not in ("standard", "thinking", "qwen")):
            raise ValueError("ocr_capabilities_invalid")
        if not (self.text or self.table or self.visual_question):
            raise ValueError("ocr_capabilities_empty")

    def supports(self, task: RecognitionTask, *, question: bool = False) -> bool:
        """看图问答必须显式支持，不能把提取到的文字当作图像理解。"""
        if question:
            return self.visual_question and task == "auto"
        if task == "text":
            return self.text
        if task == "table":
            return self.table
        return self.text or self.table

    @property
    def thinking(self) -> bool:
        """只有经声明的模板开关才允许选择思考。"""
        return self.template_profile != "standard"


def vision_transport(adapter: str) -> bool:
    """视觉对话走同一受控推理队列，专用引擎在上游控制容量。"""
    if adapter not in get_args(OcrAdapter):
        raise ValueError("ocr_adapter_unsupported")
    return adapter == "vision_chat"


def recognition_declaration(value: object) -> RecognitionCapabilities | None:
    """登记、公开目录和历史快照共用严格字段校验，拒绝字符串伪布尔及未知字段。"""
    if value is None or isinstance(value, RecognitionCapabilities):
        return value
    if not isinstance(value, dict):
        raise ValueError("ocr_capabilities_invalid")
    try:
        return RecognitionCapabilities(**value)
    except TypeError:
        raise ValueError("ocr_capabilities_invalid") from None


def resolve_recognition(adapter: str, declared: RecognitionCapabilities | None) -> RecognitionCapabilities:
    """专用引擎固定提供文字与表格。视觉服务逐项声明能力，模板只控制请求参数。"""
    if not vision_transport(adapter):
        native = RecognitionCapabilities(text=True, table=True, visual_question=False)
        if declared is not None and declared != native:
            raise ValueError("ocr_native_capability_mismatch")
        return native
    if declared is None:
        raise ValueError("ocr_capabilities_required")
    return declared
