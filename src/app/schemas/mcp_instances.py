"""工作台登记、导入和手动试调的线缆合同，项目文件只保存策略与宿主档案引用。"""

from typing import Annotated, Literal

from pydantic import AfterValidator, Field, JsonValue

from agent_contracts.plugins.management import parse_plugin_operation_id
from agent_contracts.plugins.models import validate_plugin_identity
from app.schemas.common import StrictSchema, WireSafeRef
from app.schemas.mcp_configuration import McpPluginConfiguration

type OperationId = Annotated[str, AfterValidator(parse_plugin_operation_id)]
type Digest = Annotated[str, Field(pattern=r"^[0-9a-f]{64}$")]


class McpAdmissionProfiles(StrictSchema):
    """按准入档案 ID 返回可用于登记实例的初始策略。"""

    profiles: dict[str, McpPluginConfiguration]


class McpInstanceFile(StrictSchema):
    """导出与导入使用同一文件，首次写入始终停用。"""

    format_version: Literal[1] = 1
    plugin_id: Annotated[str, AfterValidator(validate_plugin_identity)]
    configuration: McpPluginConfiguration


class McpImportChange(StrictSchema):
    """一个策略字段在提交前后的公开值。"""

    field: str
    before: JsonValue
    after: JsonValue


class McpImportPreview(StrictSchema):
    """将拟执行的操作与当前修订、准入档案及字段差异绑定。"""

    action: Literal["create", "update", "unchanged"]
    expected_revision: int
    preview_digest: Digest
    changes: list[McpImportChange]


class McpImportCommit(StrictSchema):
    """携带预览凭据与幂等操作号，提交同一份实例文件。"""

    document: McpInstanceFile
    expected_revision: int = Field(ge=0, le=2**53 - 2)
    preview_digest: Digest
    operation_id: OperationId


class McpImportReceipt(StrictSchema):
    """区分策略已保存的修订和宿主应用该修订的进度。"""

    plugin_id: str
    saved_revision: int
    operation_id: str | None = None
    state: str
    phase: str
    error_code: str | None = None


class McpInstanceStatus(StrictSchema):
    """对照已保存、生效和可恢复的修订，只列出当前可试调的工具。"""

    saved_revision: int
    active_revision: int | None
    recoverable_revision: int | None
    state: str
    error_code: str | None
    test_tools: dict[str, dict[str, JsonValue]]


class McpUnchangedImport(StrictSchema):
    """相同内容只登记幂等回执，策略库不追加修订。"""

    action: Literal["unchanged"] = "unchanged"
    operation_id: OperationId
    requested_by: str
    plugin_id: str
    revision: int
    request_digest: Digest

    def receipt(self) -> McpImportReceipt:
        """重放未改动导入的原回执，不触发宿主应用。"""
        return McpImportReceipt(plugin_id=self.plugin_id, saved_revision=self.revision,
            operation_id=self.operation_id, state="unchanged", phase="complete")


class McpTrialRequest(StrictSchema):
    """指定目标修订、工具和参数，发起一次由操作号标识的试调。"""

    operation_id: OperationId
    expected_revision: int = Field(ge=1)
    tool_ref: WireSafeRef
    arguments: dict[str, JsonValue]


class McpTrialReceipt(StrictSchema):
    """记录试调主体、策略与结果摘要，不保存工具返回正文。"""

    operation_id: OperationId
    action: Literal["trial"] = "trial"
    plugin_id: str
    tool_ref: str
    requested_by: str
    policy_revision: int
    request_digest: Digest
    binding_identity: str
    state: Literal["running", "completed", "failed", "unknown"]
    result_status: str | None = None
    contract_ref: str | None = None
    result_digest: Digest | None = None
    error_code: str | None = None
