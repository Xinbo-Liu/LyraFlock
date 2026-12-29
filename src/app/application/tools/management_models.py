"""工具维护的有版本输出合同；规格内容从领域定义投影，不保存执行对象或凭据。"""

from datetime import datetime
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, JsonValue

from agent_contracts.runtime.tool_catalog import ToolCategory, ToolOperation, ToolParameterValidation


class ManagementModel(BaseModel):
    """只接收登记字段；规范 JSON 输出统一使用 schema 别名。"""

    model_config = ConfigDict(extra="forbid", frozen=True, populate_by_name=True, strict=True)

    def document(self) -> dict[str, object]:
        """生成机器输出，不包含进程对象或 Python 地址。"""
        return self.model_dump(mode="json", by_alias=True)


class ToolDescription(ManagementModel):
    """领域定义的 JSON 视图；参数以对象呈现，操作策略直接使用中立强类型。"""

    tool_ref: str
    description: str
    owner: str
    category: ToolCategory
    parameters: dict[str, JsonValue]
    operations: tuple[ToolOperation, ...]
    parameter_validation: ToolParameterValidation
    selector: str | None
    result_contract: Literal["task_observation", "runtime_result"]
    contract_version: int
    lifecycle: Literal["draft", "active", "deprecated", "retired"]


class ToolCatalogDocument(ManagementModel):
    """完整软件目录；定义摘要不包含实例、采样时间或运行噪声。"""

    schema_id: Literal["lyraflockToolCatalog/v2"] = Field(default="lyraflockToolCatalog/v2", alias="schema")
    definition_hash: str
    tools: tuple[ToolDescription, ...]
    result_schemas: dict[str, JsonValue]


class ToolDescriptionDocument(ManagementModel):
    """一个工具的输入、结果和操作策略。"""

    schema_id: Literal["lyraflockToolDescription/v2"] = Field(default="lyraflockToolDescription/v2", alias="schema")
    definition_hash: str
    tool: ToolDescription
    result_schema: dict[str, JsonValue]


class ToolValidationIssue(ManagementModel):
    """可定位且不携带参数或凭据的验证问题。"""

    reference: str
    code: str


class ToolValidationDocument(ManagementModel):
    """纯目录与装配检查结果；资源与用户授权不由维护命令推断。"""

    schema_id: Literal["lyraflockToolValidation/v1"] = Field(default="lyraflockToolValidation/v1", alias="schema")
    valid: bool
    definition_hash: str | None
    tool_count: int
    operation_count: int
    authorization_ref_count: int
    binding_scope: Literal["software", "instance"]
    issues: tuple[ToolValidationIssue, ...] = ()
    authorization_state: Literal["not_evaluated"] = "not_evaluated"
    exit_code: Literal[0, 1, 2] = 0


class ToolInstanceEntry(ManagementModel):
    """实例绑定与操作配置的投影；资源表示装配事实，不含用户授权或实时健康结论。"""

    tool_ref: str
    supported: bool
    enabled: bool
    bound: bool
    available_operations: tuple[str, ...]
    resources: dict[str, Literal["initialized", "unavailable", "unknown"]]
    authorization_state: Literal["not_evaluated"] = "not_evaluated"
    model_visibility: Literal["not_evaluated"] = "not_evaluated"


class ToolInstanceSnapshot(ManagementModel):
    """组合根发布的诊断样本；sampled_at 为状态更新时间，失败或关闭时可沿用先前装配内容。

    资源只表示最近记录的装配事实；本样本不作为授权、运行快照或任务恢复输入。
    """

    schema_id: Literal["lyraflockToolInstance/v1"] = Field(default="lyraflockToolInstance/v1", alias="schema")
    software_identity: str
    instance_ref: str
    startup_ref: str
    process_id: int
    process_identity: str
    definition_hash: str
    software_definition_hash: str
    configuration_hash: str
    sampled_at: datetime
    state: Literal["starting", "ready", "stopped", "failed"]
    tools: tuple[ToolInstanceEntry, ...]


class ToolStatusDocument(ManagementModel):
    """核对就绪样本的实例、软件及存活进程身份；verified 不表示依赖实时健康。"""

    schema_id: Literal["lyraflockToolStatus/v1"] = Field(default="lyraflockToolStatus/v1", alias="schema")
    status: Literal["verified", "unverifiable"]
    reason: str | None
    snapshot: ToolInstanceSnapshot | None = None
    exit_code: Literal[0, 1, 2] = 0


class ToolChange(ManagementModel):
    """按工具及变更职责归类，不把运行噪声作为契约差异。"""

    tool_ref: str
    kind: Literal["added", "removed", "contract", "authorization", "policy", "description"]


class ToolDiffDocument(ManagementModel):
    """两份规范目录的语义变化；工具身份不随列表排序改变。"""

    schema_id: Literal["lyraflockToolDiff/v1"] = Field(default="lyraflockToolDiff/v1", alias="schema")
    from_hash: str
    to_hash: str
    changes: tuple[ToolChange, ...]
