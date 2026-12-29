"""模型策略管理与档位选择的公开数据结构；不保存服务地址或凭据。"""

from datetime import datetime
from typing import Literal

from pydantic import ConfigDict, Field, field_validator, model_validator

from agent_contracts.runtime.model_configuration import (
    ALL_GENERATION_CAPABILITIES,
    MAX_REGISTERED_MODEL_ID_LENGTH,
    MODEL_CONFIGURATION_MAX_REVISION,
    REGISTRATION_OPERATION_PATTERN,
    GenerationCapabilities,
    ModelGeneration,
    ModelRegistration,
    ReasoningMode,
    TextCheckResult,
    initial_model_generations,
    is_registered_model_id,
)
from app.schemas.common import StrictSchema
from app.schemas.model_catalog import DeploymentModelCatalog


class ConfigurationModel(StrictSchema):
    """拒绝多余字段，持久化和接口共用明确的生成配置形状。"""

    model_config = ConfigDict(extra="forbid", frozen=True)


class ModelProfile(ConfigurationModel):
    """一个固定档位的启用状态和完整生成参数。"""

    enabled: bool = Field(strict=True)
    generation: ModelGeneration

    @field_validator("generation", mode="before")
    @classmethod
    def validate_generation(cls, value: object) -> ModelGeneration:
        """保留输入原始数值类型，再进入通用合同校验。"""
        return ModelGeneration.from_object(value)


class ModelConfiguration(ConfigurationModel):
    """实例策略只包含该服务支持的档位，提交时另行对照实际绑定校验。"""

    default_mode: ReasoningMode
    profiles: tuple[ModelProfile, ...]

    @model_validator(mode="after")
    def valid_profiles(self) -> "ModelConfiguration":
        """默认档位必须启用，并按合同顺序保存以形成稳定身份。"""
        modes = tuple(profile.generation.mode for profile in self.profiles)
        if not modes or modes != tuple(mode for mode in ReasoningMode if mode in modes):
            raise ValueError("模型档位不能为空、重复或乱序")
        if not any(profile.enabled and profile.generation.mode is self.default_mode for profile in self.profiles):
            raise ValueError("默认模型档位必须启用")
        return self


def initial_model_configuration(
    context_length: int | None = None, capabilities: GenerationCapabilities = ALL_GENERATION_CAPABILITIES,
) -> ModelConfiguration:
    """仅初始化登记时明确支持的选项，缺少推理能力的服务默认关闭思考。"""
    profiles = tuple(ModelProfile(enabled=True, generation=item)
                     for item in initial_model_generations(context_length, capabilities))
    return ModelConfiguration(default_mode=capabilities.default_mode, profiles=profiles)


class ModelConfigurationRevision(ConfigurationModel):
    """一个完整且不可变的实例策略修订。"""

    model_ref: str = Field(min_length=1, max_length=128)
    revision: int = Field(ge=1, le=MODEL_CONFIGURATION_MAX_REVISION, strict=True)
    configuration: ModelConfiguration
    created_at: datetime
    modified_by: str = Field(min_length=1, max_length=256)


class ModelProfileSelection(ConfigurationModel):
    """用户明确选择的档位及看到它时的实例修订。"""

    mode: ReasoningMode
    model_ref: str = Field(min_length=1, max_length=128)
    revision: int = Field(ge=1, le=MODEL_CONFIGURATION_MAX_REVISION, strict=True)


class ModelProfileCatalog(ConfigurationModel):
    """普通成员可选择的当前档位，不返回管理员身份或禁用档位。"""

    available: bool
    chat: Literal["not_configured", "not_selected", "text", "tools"] = "not_configured"
    model_ref: str | None = None
    revision: int | None = Field(default=None, ge=1, le=MODEL_CONFIGURATION_MAX_REVISION)
    default_mode: ReasoningMode | None = None
    profiles: tuple[ModelProfile, ...] = ()


class ModelConfigurationUpdate(ConfigurationModel):
    """保存时带上读取修订，避免并发管理员互相覆盖。"""

    expected_revision: int = Field(ge=1, le=MODEL_CONFIGURATION_MAX_REVISION, strict=True)
    configuration: ModelConfiguration


class ModelConfigurationRestore(ConfigurationModel):
    """恢复历史参数会创建新修订，不修改历史记录或已受理任务。"""

    expected_revision: int = Field(ge=1, le=MODEL_CONFIGURATION_MAX_REVISION, strict=True)
    target_revision: int = Field(ge=1, le=MODEL_CONFIGURATION_MAX_REVISION, strict=True)


class ModelConfigurationHistory(ConfigurationModel):
    """一页有界修订历史，游标使用最后一项的修订号。"""

    revisions: tuple[ModelConfigurationRevision, ...]


class TextModelCheck(ConfigurationModel):
    """本次服务运行期间最近完成的文本生成检查，不包含模型正文、上游地址或访问凭据。"""

    result: TextCheckResult
    checked_at: datetime


class RegisteredChatModel(ConfigurationModel):
    """管理员可见的登记摘要，仅返回公开标识和参数管理能力。"""

    model_ref: str
    name: str
    provider_ref: str
    managed: bool
    context_length: int | None = None
    static_timeout_seconds: float | None = None
    static_temperature: float | None = None
    last_text_check: TextModelCheck | None = None
    capabilities: GenerationCapabilities | None = None

    @property
    def supports_tools(self) -> bool:
        """工具能力和文本生成独立声明，缺少声明时不暴露工具。"""
        return self.capabilities is not None and self.capabilities.tools

    def initial_registration(self) -> ModelRegistration:
        """安装、宿主准备与工作台使用相同的服务登记。"""
        if not self.managed:
            # 静态参数只登记模型引用，能力随部署绑定读取，不创建可编辑档位。
            return self.model_ref, None, None
        if self.capabilities is None or self.context_length is None:
            raise ValueError("托管模型缺少生成能力或服务窗口")
        return self.model_ref, self.context_length, self.capabilities


class ChatModelDirectory(ConfigurationModel):
    """部署拥有模型清单，数据库拥有默认选择；只读投影状态不代表策略写入结果。"""

    models: tuple[RegisteredChatModel, ...]
    active_model_ref: str | None
    deployment: DeploymentModelCatalog | None = None
    deployment_status: Literal["not_loaded", "not_deployed", "unprepared", "stale", "available", "unavailable"] = Field(
        default="not_loaded", description="目录与当前发布代证明的核验状态；写入回执不重新读取目录。",
    )
    deployment_checks_status: Literal[
        "not_loaded", "not_checked", "stale", "available", "unavailable"
    ] = Field(default="not_loaded", description="协议回执文件状态；具体绑定的检查结果见 latest_check。")


class ModelRegistrationServices(ConfigurationModel):
    """列出本代已授权管理员追加模型的推理服务。"""

    generation: str | None = None
    services: tuple[str, ...] = ()


class ModelRegistrationCandidates(ConfigurationModel):
    """服务直接报告的模型名；无法枚举时仍可手填并执行注册验证。"""

    provider_ref: str
    models: tuple[str, ...] = ()
    status: Literal["available", "partial", "unavailable"]


class ModelRegistrationRequest(ConfigurationModel):
    """模型服务引用来自活动代，地址、凭据和物理资源由该代提供。"""

    generation: str = Field(pattern=r"^sha256:[0-9a-f]{64}$")
    service_ref: str = Field(pattern=r"^[a-z][a-z0-9_-]{0,62}$")
    model_id: str = Field(
        min_length=1,
        max_length=MAX_REGISTERED_MODEL_ID_LENGTH,
        pattern=r"^[^\s;\u0000-\u001f\u007f-\u009f]+$",
        description="仅允许可打印字符，禁止空白和分号",
    )

    @field_validator("model_id")
    @classmethod
    def printable_model_id(cls, value: str) -> str:
        """按当前运行时的 Unicode 字表与服务发现、宿主受理保持一致。"""
        if not is_registered_model_id(value):
            raise ValueError("模型名含当前运行时不支持的字符")
        return value


class ModelRegistrationReceipt(ConfigurationModel):
    """同一登记可在工作台切换版本后继续查询。"""

    operation: str = Field(pattern=REGISTRATION_OPERATION_PATTERN)
    state: Literal["pending", "registered", "failed"]
    message: str = Field(max_length=256)
    model_ref: str | None = None
    retry_request: ModelRegistrationRequest | None = None


class ModelActivation(ConfigurationModel):
    """提交列表读取时的默认模型，识别并发切换。"""

    expected_model_ref: str
