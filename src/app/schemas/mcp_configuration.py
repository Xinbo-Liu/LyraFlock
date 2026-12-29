"""MCP 实例策略与部署准入的非秘密合同；解析不读取凭据或访问网络。"""

from __future__ import annotations

import math
import re
from typing import Annotated, Literal, Self

from pydantic import ConfigDict, Field, field_validator, model_validator

from agent_contracts.runtime.credentials import validate_sensitive_header_name
from app.schemas.common import StrictSchema

type McpProtocolVersion = Literal["2026-07-28", "2025-11-25", "2025-06-18", "2025-03-26"]
type McpSchemaDialect = Literal["2020-12", "2019-09", "draft-07"]
type McpContentType = Literal["text", "resource_link", "resource_text"]
type McpScalar = str | int | float | bool | None
type McpReference = Annotated[str, Field(pattern=r"^[A-Za-z][A-Za-z0-9_.-]{0,63}$")]
type McpAuthorizationRef = Annotated[str, Field(pattern=r"^[a-z][a-z0-9_.:-]{0,127}$")]

_TEMPLATE = re.compile(r"([\x20-\x7e]{0,64})\$\{credential:([A-Za-z][A-Za-z0-9_.-]{0,63})\}\Z")


class McpPolicyInvalid(ValueError):
    """只携带固定的字段位置和修正说明，不包含提交值或部署秘密。"""

    def __init__(self, field: str, message: str) -> None:
        """调用方提供受控字段路径，HTTP 层沿用公开详情校验。"""
        super().__init__(message)
        self.field = field


def mcp_scalar_identity(value: object) -> tuple[str, McpScalar] | None:
    """按 JSON 标量语义比较；整数与等值小数相同，布尔独立，数字不经浮点强转。"""
    if value is None:
        return "null", None
    if isinstance(value, bool):
        return "boolean", value
    if isinstance(value, int | float):
        return None if isinstance(value, float) and not math.isfinite(value) else ("number", value)
    if isinstance(value, str):
        return "string", value
    return None


def validate_mcp_header_name(value: str) -> str:
    """认证头不能覆盖协议、代理、路由与正文定界字段。"""
    if validate_sensitive_header_name(value).startswith("mcp-"):
        raise ValueError("MCP 认证头名称不允许")
    return value


def parse_credential_template(value: str) -> tuple[str, str]:
    """只解析固定前缀和一个逻辑槽；凭据值绝不再次解释为模板。"""
    matched = _TEMPLATE.fullmatch(value)
    if matched is None or "${" in matched[1]:
        raise ValueError("凭据模板必须是固定前缀和一个 credential 占位符")
    return matched[1], matched[2]


class McpModel(StrictSchema):
    """拒绝未知字段及隐式基础类型转换的不可变配置对象。"""

    model_config = ConfigDict(extra="forbid", frozen=True, strict=True, allow_inf_nan=False,
                              json_schema_serialization_defaults_required=True)


class McpHeaderTemplate(McpModel):
    """一个已批准认证头的占位符；不接受明文凭据。"""

    name: str = Field(min_length=1, max_length=64)
    value_template: str = Field(min_length=1, max_length=144)

    @field_validator("name")
    @classmethod
    def header_name(cls, value: str) -> str:
        """保留大小写用于展示，准入和去重使用不区分大小写的名字。"""
        return validate_mcp_header_name(value)

    @field_validator("value_template")
    @classmethod
    def template(cls, value: str) -> str:
        """纯语法检查不查找秘密槽或读取凭据。"""
        parse_credential_template(value)
        return value


class McpParameterConstraint(McpModel):
    """对一个确定 JSON Pointer 的有限标量约束；不接受脚本和正则。"""

    pointer: str = Field(min_length=1, max_length=512)
    required: bool = True
    allowed_values: list[McpScalar] | None = Field(default=None, min_length=1, max_length=128)
    minimum: int | float | None = None
    maximum: int | float | None = None
    max_length: int | None = Field(default=None, ge=0, le=65536)

    @model_validator(mode="after")
    def finite_rule(self) -> Self:
        """Pointer 保持字段身份，范围不能倒置或以无约束字段隐藏规则。"""
        if (not self.pointer.startswith("/") or re.search(r"~(?![01])", self.pointer)
                or any(ord(character) < 32 for character in self.pointer)):
            raise ValueError("MCP 参数约束必须使用确定的 JSON Pointer")
        if self.minimum is not None and self.maximum is not None and self.minimum > self.maximum:
            raise ValueError("MCP 参数范围倒置")
        if (not self.required and self.allowed_values is None and self.minimum is None
                and self.maximum is None and self.max_length is None):
            raise ValueError("MCP 参数约束不能为空")
        return self


class McpLimits(McpModel):
    """实例可收紧的有界预算；同一类型也用于部署上限。"""

    startup_timeout_seconds: float = Field(default=30, gt=0, le=120, allow_inf_nan=False)
    call_timeout_seconds: float = Field(default=30, gt=0, le=120, allow_inf_nan=False)
    max_discovered_tools: int = Field(default=1024, ge=1, le=4096)
    max_pages: int = Field(default=64, ge=1, le=256)
    max_discovery_bytes: int = Field(default=16 * 1024 * 1024, ge=1, le=64 * 1024 * 1024)
    max_published_tools: int = Field(default=128, ge=1, le=256)
    max_concurrent_calls: int = Field(default=4, ge=1, le=16)
    max_queued_calls: int = Field(default=16, ge=1, le=64)
    max_schema_bytes: int = Field(default=128 * 1024, ge=1, le=512 * 1024)
    max_schema_nodes: int = Field(default=4096, ge=1, le=16384)
    max_schema_depth: int = Field(default=32, ge=1, le=64)
    schema_timeout_seconds: float = Field(default=0.5, ge=0.001, le=2, multiple_of=0.001, allow_inf_nan=False)
    max_sse_event_bytes: int = Field(default=1024 * 1024, ge=1, le=4 * 1024 * 1024)
    subscription_window_bytes: int = Field(default=16 * 1024 * 1024, ge=1, le=64 * 1024 * 1024)
    subscription_idle_seconds: float = Field(default=60, gt=0, le=60, allow_inf_nan=False)


class McpProtocolPolicy(McpModel):
    """明确的协议偏好与兼容规则；固定模式必须只指定一个版本。"""

    mode: Literal["negotiate", "pinned"] = "negotiate"
    preferred_versions: list[McpProtocolVersion] = Field(
        default=["2026-07-28", "2025-11-25", "2025-06-18", "2025-03-26"], min_length=1, max_length=4)
    compatibility_rules: list[Literal["discovery_version_alias.v1"]] = Field(default_factory=list, max_length=1)

    @model_validator(mode="after")
    def version_mode(self) -> Self:
        """重复协议或固定模式中的多版本配置均明确拒绝。"""
        if len(set(self.preferred_versions)) != len(self.preferred_versions):
            raise McpPolicyInvalid("protocol", "协议版本不能重复，请移除重复项。")
        if self.mode == "pinned" and len(self.preferred_versions) != 1:
            raise McpPolicyInvalid("protocol", "固定协议模式必须选择一个版本，请移除其余版本。")
        return self


class McpResultPolicy(McpModel):
    """完整结果允许的内容类型；链接和内嵌文本必须显式启用。"""

    allowed_content_types: list[McpContentType] = Field(default=["text"], min_length=1, max_length=3)
    allow_structured_content: bool = True


class McpToolSelection(McpModel):
    """实例从部署已审查的工具权限映射中作出选择。"""

    remote_name: str = Field(min_length=1, max_length=512)
    authorization_ref: McpAuthorizationRef
    local_ref: str | None = Field(default=None, pattern=r"^[A-Za-z_][A-Za-z0-9_.-]{0,63}$")
    description: str | None = Field(default=None, min_length=1, max_length=2048)
    constraints: list[McpParameterConstraint] = Field(default_factory=list, max_length=64)


class McpConnectionPolicy(McpModel):
    """端点与非秘密查询参数分别保存；认证档案绑定目标和逻辑槽。"""

    endpoint: str = Field(min_length=1, max_length=4096)
    query_parameters: dict[str, str] = Field(default_factory=dict, max_length=32)
    auth_profile: McpReference
    headers: list[McpHeaderTemplate] = Field(default_factory=list, max_length=8)


class McpProbeConfiguration(McpModel):
    """只接受连接、协议和预算；目录探测不携带启用意图或工具发布策略。"""

    connection: McpConnectionPolicy
    protocol: McpProtocolPolicy = Field(default_factory=McpProtocolPolicy)
    limits: McpLimits = Field(default_factory=McpLimits)


class McpPluginConfiguration(McpModel):
    """实例 MCP 策略；只有停用草稿允许缺少连接和工具。"""

    kind: Literal["mcp"] = "mcp"
    admission_profile_ref: McpReference = Field(description="登记时明确选择的宿主准入档案，跨档案须创建新实例")
    enabled: bool = False
    display_name: str = Field(default="MCP 外部工具", min_length=1, max_length=128)
    connection: McpConnectionPolicy | None = None
    protocol: McpProtocolPolicy = Field(default_factory=McpProtocolPolicy)
    tools: list[McpToolSelection] = Field(default_factory=list, max_length=256)
    limits: McpLimits = Field(default_factory=McpLimits)
    result: McpResultPolicy = Field(default_factory=McpResultPolicy)
    allow_unicode_names: bool = False

    @model_validator(mode="after")
    def complete_when_enabled(self) -> Self:
        """保存不能以启用草稿或超大单条配置绕过后续资源准备。"""
        if not self.display_name.strip():
            raise McpPolicyInvalid("display_name", "显示名称不能为空，请填写名称。")
        if self.enabled and (self.connection is None or not self.tools):
            raise McpPolicyInvalid("connection" if self.connection is None else "tools",
                                   "启用 MCP 需要完整连接和工具选择，请完成配置后再启用。")
        if len(self.model_dump_json().encode("utf-8")) > 65536:
            raise ValueError("MCP 策略超过单条配置上限")
        return self


class McpQueryParameter(McpModel):
    """部署批准的非秘密查询参数值域。"""

    enum: list[str] = Field(min_length=1, max_length=64)


class McpTarget(McpModel):
    """一个精确目标；查询参数不属于自由 URL 文本。"""

    target_id: McpReference
    scheme: Literal["https", "http"] = "https"
    host: str = Field(min_length=1, max_length=253)
    port: int = Field(default=443, ge=1, le=65535)
    path: str = Field(default="/mcp", min_length=1, max_length=2048)
    query_parameters: dict[str, McpQueryParameter] = Field(default_factory=dict, max_length=32)


class McpNetworkPolicy(McpModel):
    """公网 DNS 与显式网段各有独立准入语义。"""

    mode: Literal["public_dns", "explicit_cidrs"] = "public_dns"
    allowed_ip_cidrs: list[str] = Field(default_factory=list, max_length=32)
    allow_private_http: bool = False

    @model_validator(mode="after")
    def explicit_network(self) -> Self:
        """HTTP 例外只能属于显式网段，不将空 CIDR 解释为任意网络。"""
        if self.mode == "public_dns" and (self.allowed_ip_cidrs or self.allow_private_http):
            raise ValueError("公网 DNS 模式只允许 HTTPS 且不接受私网例外")
        if self.mode == "explicit_cidrs" and not self.allowed_ip_cidrs:
            raise ValueError("显式网段模式必须提供 CIDR")
        return self


class McpAuthProfile(McpModel):
    """部署中的认证主体及其目标、凭据槽和头字段上界。"""

    authentication_subject: str = Field(min_length=1, max_length=128)
    allowed_target_ids: list[McpReference] = Field(min_length=1, max_length=32)
    credential_slots: dict[McpReference, McpReference] = Field(default_factory=dict, max_length=8)
    allowed_headers: list[str] = Field(default_factory=list, max_length=8)
    default_headers: list[McpHeaderTemplate] = Field(default_factory=list, max_length=8)
    allow_anonymous: bool = False

    @model_validator(mode="after")
    def approved_defaults(self) -> Self:
        """认证预设必须属于同一档案的头与逻辑槽，不能以默认值扩大准入。"""
        names = [header.name.lower() for header in self.default_headers]
        if len(set(names)) != len(names):
            raise ValueError("MCP 默认认证头名称重复")
        for header in self.default_headers:
            _, slot = parse_credential_template(header.value_template)
            if (header.name.lower() not in {name.lower() for name in self.allowed_headers}
                    or slot not in self.credential_slots):
                raise ValueError("MCP 默认认证头必须属于当前档案的准入范围")
        return self

    @field_validator("allowed_headers")
    @classmethod
    def header_names(cls, values: list[str]) -> list[str]:
        """不区分大小写判重，禁止受传输层拥有的认证头目标。"""
        for value in values:
            validate_mcp_header_name(value)
        if len({value.lower() for value in values}) != len(values):
            raise ValueError("MCP 认证头名称重复")
        return values


class McpPermission(McpModel):
    """部署已审查的远端工具集合与不可扩张的本地授权。"""

    remote_tools: list[str] = Field(min_length=1, max_length=4096)
    required_scopes: list[McpAuthorizationRef] = Field(min_length=1, max_length=32)
    effect: Literal["external_read"] = "external_read"
    testable_tools: list[str] = Field(default_factory=list, max_length=256,
                                      description="宿主明确允许管理员手动试调的只读工具")
    constraints: list[McpParameterConstraint] = Field(default_factory=list, max_length=64)
    required_authorization_refs: list[McpAuthorizationRef] = Field(default_factory=list, max_length=256)


class McpAdmission(McpModel):
    """部署端控制网络、认证、权限及能力上界，工作台只能从中选择。"""

    targets: list[McpTarget] = Field(min_length=1, max_length=32)
    network: McpNetworkPolicy = Field(default_factory=McpNetworkPolicy)
    auth_profiles: dict[McpReference, McpAuthProfile] = Field(min_length=1, max_length=32)
    permissions: dict[McpAuthorizationRef, McpPermission] = Field(min_length=1, max_length=256)
    protocol_versions: list[McpProtocolVersion] = Field(
        default=["2026-07-28", "2025-11-25", "2025-06-18", "2025-03-26"], min_length=1, max_length=4)
    compatibility_rules: list[Literal["discovery_version_alias.v1"]] = Field(default_factory=list, max_length=1)
    schema_dialects: list[McpSchemaDialect] = Field(default=["2020-12"], min_length=1, max_length=3)
    limits: McpLimits = Field(default_factory=McpLimits)
    result: McpResultPolicy = Field(default_factory=McpResultPolicy)
    allow_unicode_names: bool = False
    result_adapter_ref: McpReference = "mcp.raw.v2"


class McpDeploymentProfile(McpModel):
    """schema 2 部署记录中的 MCP v2 声明；不保存用户启用状态。"""

    profile_version: Literal[2] = 2
    binding_identity: str = Field(min_length=1, max_length=128)
    admission: McpAdmission
