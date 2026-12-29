"""实例插件的非秘密策略与修订；MCP 连接选择受独立部署准入约束。"""

from datetime import datetime
from typing import Annotated, Literal

from pydantic import AfterValidator, ConfigDict, Field

from agent_contracts.plugins.management import parse_plugin_operation_id
from agent_contracts.plugins.models import PluginProbeSummary
from app.schemas.common import StrictSchema
from app.schemas.mcp_configuration import McpPluginConfiguration, McpProbeConfiguration
from app.schemas.time_calibration import TimeCalibrationConfiguration
from internal_plugins.ocr.models import OcrModelPolicy, OcrPluginConfiguration


class PluginPolicyModel(StrictSchema):
    """拒绝额外字段，保证保存及执行的策略不可原地修改。"""

    model_config = ConfigDict(extra="forbid", frozen=True)


class PluginActivationConfiguration(PluginPolicyModel):
    """已部署插件的期望启用状态；不携带实现选择或连接参数。"""

    kind: Literal["activation"] = "activation"
    enabled: bool = Field(strict=True)


class OcrActivationPatch(PluginPolicyModel):
    """插件入口只修改 OCR 总开关，模型策略由同一修订保留。"""

    kind: Literal["ocr_activation"] = "ocr_activation"
    enabled: bool = Field(strict=True)


class OcrModelPolicyPatch(PluginPolicyModel):
    """模型入口修改默认模型与模型策略，不携带 OCR 总开关。"""

    kind: Literal["ocr_models"] = "ocr_models"
    default_model: str = Field(min_length=1, max_length=64)
    models: tuple[OcrModelPolicy, ...] = Field(min_length=1, max_length=8)


PluginConfiguration = Annotated[
    TimeCalibrationConfiguration | PluginActivationConfiguration | OcrPluginConfiguration | McpPluginConfiguration,
    Field(discriminator="kind"),
]


PluginConfigurationChange = Annotated[
    TimeCalibrationConfiguration | PluginActivationConfiguration | McpPluginConfiguration
    | OcrActivationPatch | OcrModelPolicyPatch,
    Field(discriminator="kind"),
]


class PluginConfigurationRevision(PluginPolicyModel):
    """完整策略修订及本次请求的应用受理状态；读取不推断资源是否生效。"""

    plugin_id: str = Field(min_length=1, max_length=128)
    revision: int = Field(ge=1, le=2**53 - 1, strict=True)
    configuration: PluginConfiguration
    created_at: datetime
    modified_by: str = Field(min_length=1, max_length=256)
    application_status: Literal["not_requested", "submitted", "unavailable"] = "not_requested"


class PluginConfigurationUpdate(PluginPolicyModel):
    """管理员提交当前修订；OCR 仅接受启停或模型字段补丁。"""

    expected_revision: int = Field(ge=1, le=2**53 - 1, strict=True)
    configuration: PluginConfigurationChange


class OcrActivationUpdate(PluginConfigurationUpdate):
    """OCR 插件入口的启停请求。"""

    configuration: OcrActivationPatch


class OcrModelPolicyUpdate(PluginConfigurationUpdate):
    """OCR 模型入口的策略请求。"""

    configuration: OcrModelPolicyPatch


class PluginProbeDraft(PluginPolicyModel):
    """连接草稿与当前修订绑定；不得附带工具策略或启用状态。"""

    expected_revision: int = Field(ge=1, le=2**53 - 1, strict=True)
    configuration: McpProbeConfiguration


class PluginProbeRequest(PluginProbeDraft):
    """同一探测超时后按原操作 ID 查询，不因重试自动创建新的元数据连接。"""

    operation_id: Annotated[str, AfterValidator(parse_plugin_operation_id)]


class PluginConfigurationValidation(PluginPolicyModel):
    """纯校验只证明当前部署准入下的配置合法，不证明连接或业务调用可用。"""

    plugin_id: str = Field(min_length=1, max_length=96)
    configuration_revision: int = Field(ge=1, le=2**53 - 1, strict=True)
    configuration_digest: str = Field(pattern=r"^[0-9a-f]{64}$")
    validated_at: datetime
    scope: Literal["configuration"] = "configuration"
    valid: Literal[True] = True


class PluginProbeReceipt(PluginPolicyModel):
    """管理员读取的探测回执；摘要和时间仅证明所列候选配置的协议元数据检查。"""

    operation_id: str
    plugin_id: str
    desired_revision: str
    policy_revision: int
    requested_by: str
    created_at: datetime
    action: Literal["probe"]
    scope: Literal["protocol_metadata"]
    state: Literal["pending", "running", "completed", "failed", "interrupted"]
    phase: str
    error_code: str | None
    completed_at: datetime | None
    summary: PluginProbeSummary | None


class TimezoneCatalog(StrictSchema):
    """应用安装的 IANA 时区候选；不属于持久化插件配置。"""

    timezones: list[str]
