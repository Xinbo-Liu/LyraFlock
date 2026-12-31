"""插件的中立身份、配置、执行与目录合同；不持有宿主任务、存储或网络实现。"""

from __future__ import annotations

import hashlib
import re
import unicodedata
from collections.abc import Awaitable, Callable
from dataclasses import asdict, dataclass, field, fields
from math import isfinite
from typing import Literal, Protocol, runtime_checkable

from agent_contracts.foundation.document_media import BINARY_INPUT_MAX_BYTES
from agent_contracts.foundation.references import is_wire_safe_reference
from agent_contracts.foundation.strict_json import canonical_json_bytes, dumps_canonical_json
from agent_contracts.plugins.web import WebSearchBatch
from agent_contracts.runtime.native_model import read_json_object
from agent_contracts.runtime.network import NetworkEndpoint
from agent_contracts.runtime.tool_catalog import ToolParameterValidation, ToolSpec
from agent_contracts.runtime.tool_documents import parse_tool_spec, tool_contract_document

PLUGIN_API_VERSION = 1
PLUGIN_BINARY_INPUT_MAX_BYTES = BINARY_INPUT_MAX_BYTES
PLUGIN_RESULT_MAX_BYTES = 4 * 1024 * 1024
PLUGIN_RUNTIME_MAX_CONTRIBUTIONS = 256
PLUGIN_CATALOG_MAX_PUBLIC_ITEMS = 256
METHOD_REFERENCE_CONTRACT = "plugin.method_reference.v1"
_IDENTITY = re.compile(r"[a-z][a-z0-9_.-]{0,95}\Z")


class PluginFailure(RuntimeError):
    """插件实现与宿主共享的稳定失败码；错误码和说明均由本地定义，不含上游正文或凭据。"""

    def __init__(self, code: str, message: str | None = None) -> None:
        """管理边界只投影错误码，受控说明供本地调用方使用。"""
        self.code = code
        super().__init__(code if message is None else message)


def validate_plugin_identity(value: str) -> str:
    """限定稳定机器身份，拒绝路径、空白及控制字符。"""
    if not isinstance(value, str) or _IDENTITY.fullmatch(value) is None:
        raise ValueError("plugin_identity_invalid")
    return value


def document_digest(value: object) -> str:
    """对规范 JSON 求摘要；调用方不得把凭证原文加入文档。"""
    return hashlib.sha256(canonical_json_bytes(value)).hexdigest()


@dataclass(frozen=True, slots=True)
class PluginManifest:
    """受信插件身份与合同版本；能力分类和接入实现不混入插件身份。"""

    plugin_id: str
    version: str
    implementation_ref: str
    api_version: int = PLUGIN_API_VERSION
    configuration_schema_json: str = "{}"
    display_name: str | None = None

    def __post_init__(self) -> None:
        """加载代码和配置前核对公共合同兼容性。"""
        validate_plugin_identity(self.plugin_id)
        validate_plugin_identity(self.implementation_ref)
        if self.display_name is not None and (
            not isinstance(self.display_name, str) or not self.display_name.strip() or len(self.display_name) > 128
            or any(ord(character) < 32 for character in self.display_name)
        ):
            raise ValueError("plugin_display_name_invalid")
        if not self.version or type(self.api_version) is not int or self.api_version != PLUGIN_API_VERSION:
            raise ValueError("plugin_api_version_unsupported")
        object.__setattr__(self, "configuration_schema_json",
                           dumps_canonical_json(read_json_object(self.configuration_schema_json)))


@dataclass(frozen=True, slots=True)
class PluginConfiguration:
    """单个插件的不可变配置；凭证只保存受控引用，修订号从内容派生。"""

    plugin_id: str
    implementation_ref: str
    enabled: bool
    configuration_json: str = "{}"
    credential_refs_json: str = "{}"
    display_name: str | None = field(default=None, kw_only=True, compare=False)

    def __post_init__(self) -> None:
        """冻结 JSON 并拒绝非文本凭证引用，避免共享字典被运行时修改。"""
        validate_plugin_identity(self.plugin_id)
        validate_plugin_identity(self.implementation_ref)
        if type(self.enabled) is not bool:
            raise ValueError("plugin_enabled_invalid")
        if self.display_name is not None and (
            not isinstance(self.display_name, str) or not self.display_name.strip() or len(self.display_name) > 128
            or any(ord(character) < 32 for character in self.display_name)
        ):
            raise ValueError("plugin_display_name_invalid")
        configuration = read_json_object(self.configuration_json)
        refs = read_json_object(self.credential_refs_json)
        if any(not isinstance(value, str) or not value.strip() for value in refs.values()):
            raise ValueError("plugin_credential_reference_invalid")
        object.__setattr__(self, "configuration_json", dumps_canonical_json(configuration))
        object.__setattr__(self, "credential_refs_json", dumps_canonical_json(refs))

    @property
    def revision(self) -> str:
        """返回执行配置身份；展示名称更新不重建资源，也不改变历史执行绑定。"""
        return document_digest({key: value for key, value in asdict(self).items() if key != "display_name"})


@dataclass(frozen=True, slots=True)
class PluginDeploymentBinding:
    """部署声明只提供实现、连接参数及凭证引用，启用状态由实例策略决定。"""

    plugin_id: str
    implementation_ref: str
    configuration_json: str = "{}"
    credential_refs_json: str = "{}"

    def __post_init__(self) -> None:
        """复用运行配置的严格字段校验及规范 JSON，不创建资源。"""
        validated = self.runtime_configuration(enabled=False)
        object.__setattr__(self, "configuration_json", validated.configuration_json)
        object.__setattr__(self, "credential_refs_json", validated.credential_refs_json)

    def runtime_configuration(self, *, enabled: bool, configuration_json: str | None = None) -> PluginConfiguration:
        """将明确的实例策略合入部署绑定；可覆盖已验证的非敏感运行参数。"""
        return PluginConfiguration(self.plugin_id, self.implementation_ref, enabled,
                                   self.configuration_json if configuration_json is None else configuration_json,
                                   self.credential_refs_json)

    @property
    def revision(self) -> str:
        """部署绑定身份独立于用户策略修订，不包含秘密值。"""
        return document_digest(asdict(self))


@dataclass(frozen=True, slots=True)
class PluginBinaryResource:
    """宿主已授权的单次只读输入；字节不进入工具参数、目录或日志。"""

    resource_ref: str
    media_type: str
    content: bytes = field(repr=False)

    def __post_init__(self) -> None:
        """在调用前拒绝路径引用、非法媒体类型及无界或可变载荷。"""
        if not is_wire_safe_reference(self.resource_ref, maximum=128):
            raise ValueError("plugin_binary_reference_invalid")
        if (not isinstance(self.media_type, str) or len(self.media_type) > 128
                or re.fullmatch(r"[a-z0-9][a-z0-9.+-]*/[a-z0-9][a-z0-9.+-]*", self.media_type) is None):
            raise ValueError("plugin_binary_media_type_invalid")
        if type(self.content) is not bytes or not 0 < len(self.content) <= PLUGIN_BINARY_INPUT_MAX_BYTES:
            raise ValueError("plugin_binary_size_invalid")


@dataclass(frozen=True, slots=True)
class PluginCallContext:
    """宿主完成授权后提供的调用预算与追踪信息；不承载可自行扩权的令牌。"""

    call_id: str
    trace_id: str
    deadline_monotonic: float
    resources: tuple[PluginBinaryResource, ...] = field(default=(), repr=False)
    require_admission: Callable[[], Awaitable[None]] | None = field(default=None, repr=False, compare=False)
    parameter_validation: ToolParameterValidation | None = None
    execution_limits: PluginExecutionLimits | None = None
    web: WebSearchBatch | None = field(default=None, repr=False, compare=False, kw_only=True)

    def __post_init__(self) -> None:
        """把资源限制落实到整次调用，禁止重复引用和分片绕过总量上限。"""
        if (type(self.resources) is not tuple
                or any(not isinstance(item, PluginBinaryResource) for item in self.resources)
                or len({item.resource_ref for item in self.resources}) != len(self.resources)
                or sum(len(item.content) for item in self.resources) > PLUGIN_BINARY_INPUT_MAX_BYTES):
            raise ValueError("plugin_call_resources_invalid")


@dataclass(frozen=True, slots=True)
class PluginResult:
    """完整领域结果与有限展示元数据；引用及会话归属由宿主生成。"""

    status: Literal["success", "empty", "failed", "unavailable", "needs_clarification", "degraded"]
    text: str
    contract_ref: str
    value_json: str | None = None
    preview_json: str = "{}"
    warnings: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class PluginOperationPresentation:
    """插件提供的公开操作说明；身份和权限仍由工具操作合同决定。"""

    operation_id: str
    title: str
    summary: str
    example_messages: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        """约束形状和大小；公开文本安全策略由宿主在发布前校验。"""
        for value, maximum in ((self.operation_id, 128), (self.title, 120), (self.summary, 500)):
            if not isinstance(value, str) or not value.strip() or value != value.strip() or len(value) > maximum:
                raise ValueError("plugin_operation_presentation_invalid")
        if (type(self.example_messages) is not tuple or len(self.example_messages) > 6
                or any(not isinstance(value, str) or not value.strip() or value != value.strip() or len(value) > 300
                       for value in self.example_messages)):
            raise ValueError("plugin_operation_examples_invalid")


@dataclass(frozen=True, slots=True)
class PluginExecutionLimits:
    """插件贡献记录的单次调用时长、并发数和等待容量声明。"""

    call_timeout_seconds: float = 30.0
    max_concurrent_calls: int = 4
    max_queued_calls: int = 16

    def limited_by(self, other: PluginExecutionLimits) -> PluginExecutionLimits:
        """同一工具沿用原轮合同，当前上限不能扩大原调用的时间或资源容量。"""
        return PluginExecutionLimits(min(self.call_timeout_seconds, other.call_timeout_seconds),
            min(self.max_concurrent_calls, other.max_concurrent_calls),
            min(self.max_queued_calls, other.max_queued_calls))

    def __post_init__(self) -> None:
        """只接受有限正数，任何持久值均不能越过宿主执行上界。"""
        if (type(self.call_timeout_seconds) not in {int, float} or not isfinite(self.call_timeout_seconds)
                or not 0 < self.call_timeout_seconds <= 120):
            raise ValueError("plugin_execution_timeout_invalid")
        for value, maximum in ((self.max_concurrent_calls, 16), (self.max_queued_calls, 64)):
            if type(value) is not int or not 1 <= value <= maximum:
                raise ValueError("plugin_execution_capacity_invalid")


@dataclass(frozen=True, slots=True)
class PluginToolContribution:
    """单个工具的执行、结果与绑定合同；合同身份不受其他工具加入影响。"""

    plugin_id: str
    spec: ToolSpec
    result_contract_ref: str
    result_schema_json: str
    # 绑定身份不含秘密；主体、目标或业务语义改变时必须变化。
    binding_identity: str
    # 展示说明不参与执行合同比较；原轮快照省略，完整文档保留用于展示核对。
    operation_presentations: tuple[PluginOperationPresentation, ...] = field(default=(), compare=False)
    model_callable: bool = True
    execution_limits: PluginExecutionLimits | None = None
    # 外部服务必须经本次请求选择；依赖只收窄权限，不代表运行状态或授予。
    selection_required: bool = False
    required_authorization_refs: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        """只允许显式只读能力，并把结果 Schema 冻结为独立 JSON。"""
        validate_plugin_identity(self.plugin_id)
        if type(self.model_callable) is not bool:
            raise ValueError("plugin_invocation_visibility_invalid")
        if type(self.selection_required) is not bool:
            raise ValueError("plugin_selection_requirement_invalid")
        if (type(self.required_authorization_refs) is not tuple
                or len(self.required_authorization_refs) > 256
                or len(set(self.required_authorization_refs)) != len(self.required_authorization_refs)
                or any(not is_wire_safe_reference(ref, maximum=256) for ref in self.required_authorization_refs)):
            raise ValueError("plugin_authorization_dependencies_invalid")
        if self.execution_limits is not None and type(self.execution_limits) is not PluginExecutionLimits:
            raise ValueError("plugin_execution_limits_invalid")
        if (not self.spec.read_only or not is_wire_safe_reference(self.result_contract_ref, maximum=128)
                or not isinstance(self.binding_identity, str) or not self.binding_identity):
            raise ValueError("plugin_tool_contract_invalid")
        if any(operation.authorization != "scoped" or not operation.required_scopes
               for operation in self.spec.operations):
            raise ValueError("plugin_tool_authorization_required")
        if (type(self.operation_presentations) is not tuple
                or any(not isinstance(item, PluginOperationPresentation) for item in self.operation_presentations)):
            raise ValueError("plugin_operation_presentations_invalid")
        if self.operation_presentations:
            identities = tuple(item.operation_id for item in self.operation_presentations)
            if len(identities) != len(set(identities)) or set(identities) != {
                item.operation_id for item in self.spec.operations
            }:
                raise ValueError("plugin_operation_presentations_mismatch")
        object.__setattr__(self, "result_schema_json", dumps_canonical_json(read_json_object(self.result_schema_json)))

    def document(self, *, include_presentations: bool = False) -> dict[str, object]:
        """冻结执行合同；完整文档同时保留展示元数据，不保存资源对象或秘密。"""
        document = tool_contract_document(self)
        if not include_presentations:
            del document["operation_presentations"]
        return document


def parse_plugin_contribution(value: object, *, include_presentations: bool = False) -> PluginToolContribution:
    """按声明投影严格回读贡献，工具、操作与展示对象均拒绝缺失或未知字段。"""
    expected = {field.name for field in fields(PluginToolContribution)}
    if not include_presentations:
        expected.remove("operation_presentations")
    if not isinstance(value, dict) or set(value) != expected:
        raise ValueError("plugin_contribution_fields_invalid")
    document = {**value, "spec": parse_tool_spec(value["spec"])}
    dependencies = value["required_authorization_refs"]
    if not isinstance(dependencies, list):
        raise ValueError("plugin_authorization_dependencies_invalid")
    document["required_authorization_refs"] = tuple(dependencies)
    limits = value["execution_limits"]
    if limits is not None:
        if not isinstance(limits, dict) or set(limits) != {field.name for field in fields(PluginExecutionLimits)}:
            raise ValueError("plugin_execution_limits_fields_invalid")
        limits = PluginExecutionLimits(**limits)
    document["execution_limits"] = limits
    if include_presentations:
        raw_presentations = value["operation_presentations"]
        if not isinstance(raw_presentations, list):
            raise ValueError("plugin_presentations_invalid")
        presentations = []
        for item in raw_presentations:
            if (not isinstance(item, dict) or set(item) != {field.name for field in fields(PluginOperationPresentation)}
                    or not isinstance(item["example_messages"], list)):
                raise ValueError("plugin_presentation_fields_invalid")
            presentations.append(PluginOperationPresentation(**{**item,
                "example_messages": tuple(item["example_messages"])}))
        document["operation_presentations"] = tuple(presentations)
    return PluginToolContribution(**document)


class PluginRuntimePort(Protocol):
    """已启动的单插件资源；发布后不得原地刷新其目录或隐式重发调用。"""

    @property
    def manifest(self) -> PluginManifest:
        """返回当前实现身份。"""
        ...

    @property
    def contributions(self) -> tuple[PluginToolContribution, ...]:
        """返回初始化时完整验证的不可变工具集合。"""
        ...

    @property
    def health_code(self) -> str | None:
        """只报告资源已经观察到的稳定失败码；None 不表示远端业务探测成功。"""
        ...

    @property
    def refresh_required(self) -> bool:
        """目录可能变化时只标记待刷新，不自行更换本轮合同。"""
        ...

    @property
    def catalog_notifications(self) -> Literal["not_applicable", "active", "unavailable", "lost"]:
        """报告目录变化通知是否可观察；不可观察不能冒充目录未发生变化。"""
        ...

    async def invoke(self, tool_ref: str, arguments_json: str, context: PluginCallContext) -> PluginResult:
        """仅执行宿主已经准入的一次调用；不得重新获取目录并透明重试。"""
        ...

    async def aclose(self) -> None:
        """释放当前资源，完成前宿主不会启动替代资源。"""
        ...


class PluginProviderPort(Protocol):
    """组合根登记的受信实现工厂；验证阶段无网络、无资源初始化副作用。"""

    @property
    def implementation_ref(self) -> str:
        """返回配置选择使用的稳定实现引用。"""
        ...

    def validate(self, configuration: PluginConfiguration) -> None:
        """纯校验字段、Schema、目标准入及凭证引用形态。"""
        ...

    async def open(self, configuration: PluginConfiguration) -> PluginRuntimePort:
        """创建并验证一个资源；失败时工厂负责清理未返回的资源。"""
        ...


@runtime_checkable
class PluginStartupBudgetPort(PluginProviderPort, Protocol):
    """可配置启动预算的工厂；管理器与资源内部共同消费同一绝对截止。"""

    def startup_timeout_seconds(self, configuration: PluginConfiguration) -> float:
        """返回已纯校验的启动预算。"""
        ...

    async def open_until(self, configuration: PluginConfiguration, deadline: float) -> PluginRuntimePort:
        """凭据读取、排队、握手和目录准备均不得重新领取完整预算。"""
        ...


@runtime_checkable
class PluginNetworkProjectionPort(PluginProviderPort, Protocol):
    """插件工厂可选的纯网络投影能力；未提供该能力的实现仍可沿基础端口运行。"""

    def network_endpoints(self, configuration: PluginConfiguration) -> tuple[NetworkEndpoint, ...]:
        """复用实现自己的编译器，不读取凭据或打开资源；非法配置统一抛出 ValueError。"""
        ...


@dataclass(frozen=True, slots=True)
class PluginProbeSummary:
    """协议和目录元数据的有界观测；候选名称不是已发布或已获授权的工具集合。"""

    protocol_version: str
    discovered_tool_count: int
    tool_names: tuple[str, ...]
    truncated: bool

    def __post_init__(self) -> None:
        """摘要最多保留 32 个合法名称，不携带端点、Schema、业务结果或凭据。"""
        if not is_wire_safe_reference(self.protocol_version, maximum=64):
            raise ValueError("plugin_probe_protocol_invalid")
        if (type(self.discovered_tool_count) is not int or not 0 <= self.discovered_tool_count <= 4096
                or type(self.tool_names) is not tuple or len(self.tool_names) > min(32, self.discovered_tool_count)
                or len(set(self.tool_names)) != len(self.tool_names)
                or any(not isinstance(name, str) or not 0 < len(name.encode("utf-8")) <= 512
                       or any(unicodedata.category(char).startswith("C") for char in name) for name in self.tool_names)
                or type(self.truncated) is not bool
                or self.truncated != (len(self.tool_names) < self.discovered_tool_count)):
            raise ValueError("plugin_probe_summary_invalid")


class PluginProbeResourcePort(Protocol):
    """探测资源只提供只读摘要和关闭，不提供业务调用或目录发布端口。"""

    @property
    def summary(self) -> PluginProbeSummary:
        """元数据读取完成后的不可变摘要。"""
        ...

    async def aclose(self) -> None:
        """释放本次探测所有资源，失败时所有者继续持有本对象。"""
        ...


@runtime_checkable
class PluginProbePort(PluginProviderPort, Protocol):
    """可选的管理员元数据探测，使用同一受信工厂及启动计算预算。"""

    async def probe(self, configuration: PluginConfiguration, deadline: float) -> PluginProbeResourcePort:
        """在原绝对截止内完成协议和目录元数据读取；不调用业务工具。"""
        ...
