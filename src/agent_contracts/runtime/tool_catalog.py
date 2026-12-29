"""工具与操作的不可变定义；模型、授权、执行绑定及管理输出共用同一身份。"""

from collections.abc import Mapping
from dataclasses import dataclass
from typing import Literal, Protocol

from agent_contracts.foundation.strict_json import JsonValue, dumps_canonical_json, validate_json_path
from agent_contracts.runtime.native_model import ToolDefinition, read_json_object

type ToolCategory = Literal["business", "knowledge", "local", "agent_control", "task_control"]
type ToolEffect = Literal["pure", "clock_read", "external_read", "runtime_control"]
type ToolAuthorization = Literal["task", "scoped", "knowledge", "child", "context"]
type ToolRecovery = Literal["safe_retry", "block_unknown"]
type ToolSchemaDialect = Literal["2020-12", "2019-09", "draft-07"]

SCHEMA_WORKER_ERROR_CODES = frozenset({
    "schema_budget_exceeded", "schema_dialect_mismatch", "schema_expansion_exceeded", "schema_invalid",
    "schema_isolation_unavailable", "schema_keyword_unsupported", "schema_reference_cycle",
    "schema_reference_invalid", "schema_reference_unsupported", "schema_request_invalid",
    "schema_request_too_large", "schema_response_too_large", "schema_root_invalid",
})

_SCHEMA_DIALECTS: dict[str, ToolSchemaDialect] = {
    "https://json-schema.org/draft/2020-12/schema": "2020-12",
    "https://json-schema.org/draft/2019-09/schema": "2019-09",
    "http://json-schema.org/draft-07/schema": "draft-07",
}


def schema_dialect(schema: object) -> ToolSchemaDialect:
    """根未声明时采用 2020-12；只识别内置元 Schema，不解析或请求 URI。"""
    if not isinstance(schema, dict):
        if type(schema) is bool:
            return "2020-12"
        raise ValueError("tool_schema_root_invalid")
    declaration = schema.get("$schema", "https://json-schema.org/draft/2020-12/schema")
    if not isinstance(declaration, str) or declaration.removesuffix("#") not in _SCHEMA_DIALECTS:
        raise ValueError("tool_schema_dialect_unsupported")
    return _SCHEMA_DIALECTS[declaration.removesuffix("#")]


@dataclass(frozen=True, slots=True)
class ToolParameterValidation:
    """参数合同的校验模式、方言和计算预算；隔离模式使用独立进程。"""

    version: int = 1
    mode: Literal["static", "isolated"] = "static"
    dialect: ToolSchemaDialect = "2020-12"
    timeout_ms: int = 500
    schema_bytes: int = 128 * 1024
    schema_nodes: int = 4096
    schema_depth: int = 32

    def limited_by(self, other: "ToolParameterValidation") -> "ToolParameterValidation":
        """保留本合同的方言与模式，仅将结构和计算额度收紧到两者交集。"""
        return ToolParameterValidation(version=self.version, mode=self.mode, dialect=self.dialect,
            timeout_ms=min(self.timeout_ms, other.timeout_ms), schema_bytes=min(self.schema_bytes, other.schema_bytes),
            schema_nodes=min(self.schema_nodes, other.schema_nodes),
            schema_depth=min(self.schema_depth, other.schema_depth))

    def __post_init__(self) -> None:
        """固定策略版本和宿主上界，拒绝布尔数值及静态合同的隐式方言切换。"""
        if (type(self.version) is not int or self.version != 1
                or not isinstance(self.mode, str) or self.mode not in {"static", "isolated"}
                or not isinstance(self.dialect, str) or self.dialect not in {"2020-12", "2019-09", "draft-07"}
                or (self.mode == "static" and self.dialect != "2020-12")):
            raise ValueError("tool_parameter_validation_invalid")
        for value, maximum in ((self.timeout_ms, 2000), (self.schema_bytes, 512 * 1024),
                               (self.schema_nodes, 16384), (self.schema_depth, 64)):
            if type(value) is not int or not 1 <= value <= maximum:
                raise ValueError("tool_parameter_validation_budget_invalid")


_STATIC_PARAMETER_VALIDATION = ToolParameterValidation()


class ToolCatalogError(ValueError):
    """目录、绑定与 Schema 执行的可定位错误，不携带调用参数或资源凭据。"""

    def __init__(self, reference: str, code: str, message: str) -> None:
        """维护输出使用稳定引用和错误码，启动异常保留可读原因。"""
        super().__init__(message)
        self.reference, self.code = reference, code


@dataclass(frozen=True, slots=True)
class ToolOperation:
    """一个工具操作的策略；只读不能推导安全重试，授权引用也不是执行许可。"""

    operation_id: str
    effect: ToolEffect = "external_read"
    authorization: ToolAuthorization = "task"
    recovery: ToolRecovery = "block_unknown"
    execution: Literal["inline", "await", "spawn", "wait"] = "await"
    delegatable: bool = True
    required_scopes: tuple[str, ...] = ()
    authorization_ref: str | None = None
    resources: tuple[str, ...] = ()
    risk: Literal["low", "medium"] = "low"

    def __post_init__(self) -> None:
        """拒绝未知策略、可变集合和缺少授权叶引用的受限操作。"""
        if (not isinstance(self.operation_id, str) or not self.operation_id
                or self.operation_id.strip() != self.operation_id):
            raise ValueError("工具操作缺少稳定身份")
        if (self.effect not in {"pure", "clock_read", "external_read", "runtime_control"}
                or self.authorization not in {"task", "scoped", "knowledge", "child", "context"}
                or self.recovery not in {"safe_retry", "block_unknown"}
                or self.execution not in {"inline", "await", "spawn", "wait"}
                or self.risk not in {"low", "medium"} or type(self.delegatable) is not bool):
            raise ValueError("工具操作策略不属于已支持闭集")
        for values in (self.required_scopes, self.resources):
            if type(values) is not tuple or any(not isinstance(v, str) or not v.strip() for v in values):
                raise ValueError("工具操作策略必须使用不可变文本集合")
            if len(set(values)) != len(values):
                raise ValueError("工具操作策略引用重复")
        if (self.authorization == "scoped") != (self.authorization_ref is not None):
            raise ValueError("受限操作必须绑定唯一授权叶引用")
        if self.authorization_ref is not None and (
            not isinstance(self.authorization_ref, str) or not self.authorization_ref.strip()
        ):
            raise ValueError("工具授权叶引用非法")


@dataclass(frozen=True, slots=True, kw_only=True)
class ToolSpec:
    """领域持有的唯一工具定义；JSON 文本防止共享嵌套字典被调用方改写。"""

    tool_ref: str
    description: str
    owner: str
    category: ToolCategory
    parameters_json: str
    operations: tuple[ToolOperation, ...]
    parameter_validation: ToolParameterValidation = _STATIC_PARAMETER_VALIDATION
    selector: str | None = None
    result_contract: Literal["task_observation", "runtime_result"] = "task_observation"
    contract_version: int = 1
    lifecycle: Literal["draft", "active", "deprecated", "retired"] = "active"

    def __post_init__(self) -> None:
        """核对稳定身份、策略闭包与参数对象；完整 Schema 由编译器一次校验。"""
        for text in (self.tool_ref, self.description, self.owner):
            if not isinstance(text, str) or not text.strip() or text != text.strip():
                raise ValueError("工具身份、说明及责任模块必须明确")
        if (self.category not in {"business", "knowledge", "local", "agent_control", "task_control"}
                or self.lifecycle not in {"draft", "active", "deprecated", "retired"}
                or self.result_contract not in {"task_observation", "runtime_result"}
                or type(self.contract_version) is not int or self.contract_version < 1):
            raise ValueError("工具分类、生命周期或契约版本非法")
        if type(self.operations) is not tuple or not self.operations or any(
            type(operation) is not ToolOperation for operation in self.operations
        ):
            raise ValueError("工具必须声明不可变操作集合")
        if type(self.parameter_validation) is not ToolParameterValidation:
            raise ValueError("工具参数验证策略必须为不可变合同")
        if len({operation.operation_id for operation in self.operations}) != len(self.operations):
            raise ToolCatalogError(self.tool_ref, "duplicate_operation", "工具操作身份重复")
        if not isinstance(self.parameters_json, str):
            raise ValueError("工具参数 Schema 必须为 JSON 文本")
        if (self.parameter_validation.mode == "isolated"
                and len(self.parameters_json.encode("utf-8")) > self.parameter_validation.schema_bytes):
            raise ValueError("工具参数 Schema 超过结构预算")
        parameters = read_json_object(self.parameters_json)
        if parameters.get("type") != "object":
            raise ValueError("工具参数根必须为对象")
        if self.selector is None and len(self.operations) != 1:
            raise ValueError("多操作工具必须声明选择字段")
        if self.selector is not None and (not self.selector or not isinstance(self.selector, str)):
            raise ValueError("操作选择字段非法")
        if self.selector is not None:
            properties = parameters.get("properties")
            selected = properties.get(self.selector) if isinstance(properties, dict) else None
            expected = [operation.operation_id for operation in self.operations]
            required = parameters.get("required")
            if (not isinstance(selected, dict) or selected.get("type") != "string"
                    or selected.get("enum") != expected or not isinstance(required, list)
                    or self.selector not in required):
                raise ToolCatalogError(self.tool_ref, "selector_mismatch",
                                       "选择字段须为必填字符串，枚举值须与操作集合一致：" + self.tool_ref)
        object.__setattr__(self, "parameters_json", dumps_canonical_json(parameters))

    @property
    def parameters(self) -> dict[str, object]:
        """返回独立参数视图，修改视图不会修改已登记的定义。"""
        return read_json_object(self.parameters_json)

    @property
    def lifecycle_allows_calls(self) -> bool:
        """仅表示定义生命周期允许派发，授权、资源和操作范围仍须分别核对。"""
        return self.lifecycle in {"active", "deprecated"}

    @property
    def read_only(self) -> bool:
        """本地及外部读取与运行控制分开表达，控制工具不能冒充业务只读。"""
        return all(operation.effect in {"pure", "clock_read", "external_read"} for operation in self.operations)

    @property
    def requires_knowledge(self) -> bool:
        """知识范围要求从实际操作策略派生。"""
        return any(operation.authorization == "knowledge" for operation in self.operations)

    @property
    def delegatable(self) -> bool:
        """说明所有操作是否都可委派；单次调用使用具体操作的策略。"""
        return all(operation.delegatable for operation in self.operations)

    def selected_operation(self, arguments: Mapping[str, object]) -> ToolOperation | None:
        """精确选择当前调用操作，未知选择不能借用其他操作的策略。"""
        selected = arguments.get(self.selector) if self.selector is not None else self.operations[0].operation_id
        return next((operation for operation in self.operations if operation.operation_id == selected), None)

    def retry_safe(self, arguments_json: str) -> bool:
        """按原调用选择的操作判定恢复资格；同工具其他操作不能借出重试许可。"""
        operation = self.selected_operation(read_json_object(arguments_json))
        return operation is not None and operation.recovery == "safe_retry"

    def model_definition(self) -> ToolDefinition:
        """模型协议只投影名称、说明和参数，管理策略不作为模型输入。"""
        return ToolDefinition(
            tool_ref=self.tool_ref, description=self.description, parameters_json=self.parameters_json,
        )


def define_tool(
    *, tool_ref: str, description: str, owner: str, category: ToolCategory,
    parameters: object, operations: tuple[ToolOperation, ...] = (ToolOperation("execute"),),
    parameter_validation: ToolParameterValidation = _STATIC_PARAMETER_VALIDATION,
    selector: str | None = None, result_contract: Literal["task_observation", "runtime_result"] = "task_observation",
) -> ToolSpec:
    """把领域 Schema 序列化一次，单操作工具不额外增加模型参数。"""
    return ToolSpec(tool_ref=tool_ref, description=description, owner=owner, category=category,
        parameters_json=dumps_canonical_json(parameters), operations=operations, selector=selector,
        parameter_validation=parameter_validation, result_contract=result_contract)


@dataclass(frozen=True, slots=True)
class ToolArgumentIssue:
    """一次可修正的字段诊断，只含合同事实与 JSON 类型。"""

    path: tuple[str | int, ...]
    rule: str
    actual_type: str
    expected_types: tuple[str, ...]
    bounds: tuple[tuple[str, int | float], ...]

    def document(self) -> dict[str, JsonValue]:
        """输出字段诊断，不包含用户输入的原值。"""
        return {"path": list(self.path), "rule": self.rule, "actual_type": self.actual_type,
                "expected_types": list(self.expected_types), "bounds": dict(self.bounds)}

    @classmethod
    def from_document(cls, value: object) -> "ToolArgumentIssue":
        """校验隔离进程或持久记录中的字段诊断，拒绝未知字段和非法路径。"""
        if not isinstance(value, dict) or set(value) != {"path", "rule", "actual_type", "expected_types", "bounds"}:
            raise ValueError("schema_issue_invalid")
        validate_json_path(value["path"])
        kinds = {"integer", "number", "boolean", "array", "object", "string", "null"}
        expected, bounds = value["expected_types"], value["bounds"]
        if (not isinstance(value["rule"], str) or not value["rule"].isascii() or not value["rule"].isalpha()
                or len(value["rule"]) > 40 or not isinstance(value["actual_type"], str)
                or value["actual_type"] not in kinds | {"missing"} or not isinstance(expected, list)
                or any(not isinstance(item, str) or item not in kinds for item in expected)
                or not isinstance(bounds, dict) or any(key not in {
                    "minimum", "maximum", "exclusiveMinimum", "exclusiveMaximum", "minLength", "maxLength",
                    "minItems", "maxItems", "minProperties", "maxProperties", "enumSize", "multipleOf",
                } or type(bound) not in (int, float) for key, bound in bounds.items())):
            raise ValueError("schema_issue_invalid")
        return cls(
            tuple(value["path"]), value["rule"], value["actual_type"], tuple(expected), tuple(sorted(bounds.items()))
        )


class ToolCatalogPort(Protocol):
    """执行核心消费已编译目录，不依赖 Schema 库或具体业务模块。"""

    @property
    def specs(self) -> tuple[ToolSpec, ...]:
        """按确定顺序返回不可变定义。"""

    def get(self, tool_ref: str) -> ToolSpec:
        """读取实际登记的定义，未知引用失败。"""

    async def argument_issues(self, tool_ref: str, arguments_json: str) -> tuple[ToolArgumentIssue, ...]:
        """按冻结策略核参数；返回有界字段诊断，合同执行失败抛 ToolCatalogError。"""
