"""OCR 模型策略、能力与执行选择；独立于聊天生成参数和部署凭证。"""

from collections.abc import Mapping
from dataclasses import fields
from typing import Annotated, Literal, Self

from pydantic import BaseModel, ConfigDict, Field, ValidatorFunctionWrapHandler, field_validator, model_validator

from agent_contracts.plugins.ocr_capabilities import (
    OcrAdapter as OcrAdapter,
)
from agent_contracts.plugins.ocr_capabilities import (
    RecognitionCapabilities,
    RecognitionTask,
    recognition_declaration,
    resolve_recognition,
    vision_transport,
)

type OcrMode = Literal["off", "on"]
type OcrModelAvailability = Literal[
    "ready", "ocr_service_access_unbound", "ocr_service_access_denied", "ocr_engine_unavailable",
]


class OcrValue(BaseModel):
    """非敏感值对象拒绝未知字段，快照不能原地改写。"""

    model_config = ConfigDict(extra="forbid", frozen=True)


class NativeOcrParameters(OcrValue):
    """专用引擎的有效推理参数；不提供思考强度。"""

    adapter: Literal["unlimited"] = "unlimited"
    max_crops: int = Field(default=16, ge=1, le=16, strict=True)
    max_new_tokens: int = Field(default=16384, ge=1, le=16384, strict=True)
    max_page_tokens: Literal[0] = 0
    timeout_seconds: float = Field(default=600, gt=0, le=600, allow_inf_nan=False, strict=True)

    @field_validator("max_page_tokens", mode="before")
    @classmethod
    def integer_page_limit(cls, value: object) -> object:
        """固定页上限使用 JSON 整数，布尔值和浮点零不能代替整数零。"""
        if type(value) is not int:
            raise ValueError("max_page_tokens 必须为整数 0")
        return value


class VisionOcrParameters(OcrValue):
    """视觉语言模型独立使用输出、采样与时间预算，不读取聊天档位。"""

    adapter: Literal["vision_chat"] = "vision_chat"
    max_output_tokens: int = Field(default=8192, ge=1, le=32768, strict=True)
    timeout_seconds: float = Field(default=180, gt=0, le=600, allow_inf_nan=False, strict=True)
    temperature: float = Field(default=0.1, ge=0, le=2, allow_inf_nan=False, strict=True)
    top_p: float = Field(default=0.8, gt=0, le=1, allow_inf_nan=False, strict=True)


OcrParameters = Annotated[NativeOcrParameters | VisionOcrParameters, Field(discriminator="adapter")]


class OcrModelPolicy(OcrValue):
    """管理员选择已部署模型及真实支持的模式，不能从页面指定服务地址。"""

    model_ref: str = Field(pattern=r"^[a-z][a-z0-9_-]{0,63}$")
    enabled: bool = Field(default=True, strict=True)
    modes: tuple[OcrMode, ...] = ("off",)
    default_mode: OcrMode = "off"
    parameters: OcrParameters

    @model_validator(mode="after")
    def supported_modes(self) -> Self:
        """模式由实际适配器限定；专用引擎不能以配置宣称支持思考。"""
        if not self.modes or len(set(self.modes)) != len(self.modes) or self.default_mode not in self.modes:
            raise ValueError("OCR 默认模式必须在不重复的可选模式内")
        if not vision_transport(self.parameters.adapter) and self.modes != ("off",):
            raise ValueError("专用 OCR 不支持思考模式")
        return self


class OcrPluginConfiguration(OcrValue):
    """实例 OCR 模型策略与默认选择；默认模型须在清单中启用。"""

    kind: Literal["ocr"] = "ocr"
    enabled: bool = Field(default=True, strict=True)
    default_model: str = Field(min_length=1, max_length=64)
    models: tuple[OcrModelPolicy, ...] = Field(min_length=1, max_length=8)

    @model_validator(mode="after")
    def default_available(self) -> Self:
        """关闭整个插件不丢失模型策略；默认模型始终指向已启用的清单项。"""
        if len({model.model_ref for model in self.models}) != len(self.models):
            raise ValueError("OCR 模型身份不能重复")
        if not any(model.model_ref == self.default_model and model.enabled for model in self.models):
            raise ValueError("OCR 默认模型必须启用")
        return self


class OcrModelIdentity(OcrValue):
    """脱敏部署身份；服务绑定变化不能冒充同一个历史模型。"""

    model_ref: str = Field(pattern=r"^[a-z][a-z0-9_-]{0,63}$")
    title: str = Field(min_length=1, max_length=128)
    adapter: OcrAdapter
    model_id: str = Field(min_length=1, max_length=256)
    model_revision: str = Field(min_length=1, max_length=256)
    runtime_revision: str = Field(pattern=r"^[0-9a-f]{64}$")
    preprocessing_revision: str = Field(min_length=1, max_length=128)
    deployment_revision: str = Field(pattern=r"^[0-9a-f]{64}$")
    capabilities: RecognitionCapabilities

    @field_validator("capabilities", mode="before")
    @classmethod
    def declared_features(cls, value: object) -> RecognitionCapabilities:
        """执行时只读取完整声明。缺失的值不能用部署初值补齐。"""
        if isinstance(value, Mapping) and set(value) != {item.name for item in fields(RecognitionCapabilities)}:
            raise ValueError("ocr_capabilities_incomplete")
        features = recognition_declaration(value)
        if features is None:
            raise ValueError("ocr_capabilities_required")
        return features

    @model_validator(mode="after")
    def recognized_service(self) -> Self:
        """执行身份使用部署封存的能力，仍须符合对应传输协议。"""
        resolve_recognition(self.adapter, self.capabilities)
        return self


class OcrExecutionSelection(OcrValue):
    """执行时固定的模型身份、模式与全部参数；使用实例配置时同时记录其修订。"""

    configuration_revision: int | None = Field(
        ge=1,
        le=2**53 - 1,
        strict=True,
        description="实例配置修订；独立执行未绑定实例配置时为空，模型身份和参数完整保留。",
    )
    model: OcrModelIdentity
    mode: OcrMode
    parameters: OcrParameters
    recognition: RecognitionTask = "auto"
    visual_question: str | None = Field(default=None, min_length=1, max_length=2000)

    @field_validator("parameters", mode="wrap")
    @classmethod
    def complete_parameters(
        cls, value: object, handler: ValidatorFunctionWrapHandler,
    ) -> NativeOcrParameters | VisionOcrParameters:
        """执行文档须包含全部参数；已解析的配置对象按原值冻结。"""
        parameters: NativeOcrParameters | VisionOcrParameters = handler(value)
        if isinstance(value, Mapping) and set(value) != set(type(parameters).model_fields):
            raise ValueError("OCR 执行参数必须完整")
        return parameters

    @model_validator(mode="after")
    def coherent_selection(self) -> Self:
        """执行快照的参数与模型适配器一致，不允许换类型解释旧参数。"""
        if self.visual_question is not None and not self.visual_question.strip():
            raise ValueError("视觉问题不能为空")
        if not self.model.capabilities.supports(self.recognition, question=self.visual_question is not None):
            raise ValueError("视觉问题需要视觉模型" if self.visual_question else "模型未声明所选识别能力")
        if self.model.adapter != self.parameters.adapter or self.mode == "on" and not self.model.capabilities.thinking:
            raise ValueError("OCR 执行选择与模型能力不一致")
        return self


class OcrModelOption(OcrValue):
    """用户仅获得可选模型和模式，默认参数作为执行摘要供核对。"""

    model: OcrModelIdentity
    modes: tuple[OcrMode, ...]
    default_mode: OcrMode
    parameters: OcrParameters
    availability: OcrModelAvailability


class OcrModelOptions(OcrValue):
    """一次读取对应一个实例配置修订，批次提交携带同一修订。"""

    configuration_revision: int
    default_model: str
    models: tuple[OcrModelOption, ...]
    deployed_models: tuple[OcrModelIdentity, ...]


class OcrRuntimeCatalog(OcrValue):
    """原插件贡献中可公开的模型身份和启动探测结果，不包含服务端点。"""

    deployment_revision: str = Field(pattern=r"^[0-9a-f]{64}$")
    models: tuple[OcrModelIdentity, ...]
    availability: dict[str, OcrModelAvailability]

    @model_validator(mode="after")
    def require_model_status(self) -> Self:
        if set(self.availability) != {model.model_ref for model in self.models}:
            raise ValueError("ocr_model_status_inventory_invalid")
        return self
