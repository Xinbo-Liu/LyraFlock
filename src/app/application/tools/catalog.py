"""编译领域工具定义并生成确定目录；不构造外部资源、不读取权限或持久化任务。"""

from collections.abc import Iterable, Iterator
from dataclasses import asdict
from functools import cache, cached_property, lru_cache

from jsonschema import Draft202012Validator
from jsonschema.exceptions import SchemaError, ValidationError
from pydantic import TypeAdapter
from referencing import Registry
from referencing.exceptions import PointerToNowhere
from referencing.jsonschema import DRAFT202012

from agent_contracts.foundation.strict_json import dumps_canonical_json
from agent_contracts.runtime.native_model import read_json_object
from agent_contracts.runtime.tool_catalog import ToolArgumentIssue, ToolCatalogError, ToolSpec
from agent_contracts.runtime.tool_documents import catalog_digest
from agent_contracts.runtime.tool_management import TOOL_CATALOG_SCHEMA
from agent_contracts.tasks.models import TaskObservation
from agent_runtime.state import ToolResult
from app.application.tools._schema_validation import validation_issues
from app.application.tools.management_models import ToolCatalogDocument
from app.application.tools.schema_worker import prepare_schema, schema_issues


def iter_schema_objects(schema: dict[str, object]) -> Iterator[dict[str, object]]:
    """遍历已校验的 2020-12 Schema 节点，字段名、常量和注解数据保持不透明。"""
    pending: list[object] = [schema]
    while pending:
        node = pending.pop()
        if isinstance(node, dict):
            yield node
            pending.extend(DRAFT202012.subresources_of(node))


def check_local_schema_references(root: dict[str, object]) -> None:
    """Schema 只能引用自身契约，编译时拒绝悬空引用和验证期联网解析。"""
    nodes = tuple(iter_schema_objects(root))
    schema_ids = {id(node) for node in nodes}
    resource = DRAFT202012.create_resource(root)
    resolver = Registry().resolver_with_root(resource)
    for node in nodes:
        if node.get("$schema", Draft202012Validator.META_SCHEMA["$id"]) != Draft202012Validator.META_SCHEMA["$id"]:
            raise ValueError("工具 Schema 只支持 2020-12")
        # 每份领域 Schema 只有一个引用根；嵌套 $id 会改变解析根并绕过静态 Pointer 检查。
        if "$id" in node:
            raise ValueError("工具 Schema 不允许重设引用根")
        for keyword in ("$ref", "$dynamicRef"):
            reference = node.get(keyword)
            if reference is None:
                continue
            if not isinstance(reference, str) or not reference.startswith("#/"):
                raise ValueError("工具 Schema 只允许本地引用")
            try:
                target = resource.pointer(reference[1:], resolver).contents
            except (PointerToNowhere, TypeError, ValueError) as error:
                raise ValueError("工具 Schema 引用不存在") from error
            if not isinstance(target, bool) and id(target) not in schema_ids:
                raise ValueError("工具 Schema 引用目标不是 Schema")


def schema_errors(reference: str, validator: Draft202012Validator, value: object) -> Iterator[ValidationError]:
    """Schema 执行失败属于能力合同故障，不作为调用参数或业务结果的字段错误。"""
    try:
        yield from validator.iter_errors(value)
    except RecursionError as error:
        raise ToolCatalogError(reference, "schema_evaluation_failed", "工具 Schema 无法完成校验") from error


@cache
def _result_schemas_json() -> str:
    """缓存 TaskObservation 与 ToolResult 的结果 Schema，供目录导出和摘要计算使用。"""
    return dumps_canonical_json({
        "task_observation": TypeAdapter(TaskObservation).json_schema(),
        "runtime_result": TypeAdapter(ToolResult).json_schema(),
    })


@lru_cache(maxsize=128)
def _parameter_validator(document: str) -> Draft202012Validator:
    """有界复用不可变参数合同的验证器；身份、授权和执行绑定仍由每个目录独立处理。"""
    schema = read_json_object(document)
    Draft202012Validator.check_schema(schema)
    check_local_schema_references(schema)
    # 空 Registry 禁用远程引用取回，参数验证只使用编译时核验的本地 Schema。
    return Draft202012Validator(schema, registry=Registry())


class CompiledToolCatalog:
    """按参数合同复用编译结果，目录身份和操作映射独立校验。"""

    def __init__(self, specs: Iterable[ToolSpec]) -> None:
        """拒绝重复身份和操作选择漂移，不静默覆盖注册。"""
        self._specs = tuple(specs)
        self._by_ref: dict[str, ToolSpec] = {}
        self._validators: dict[str, Draft202012Validator] = {}
        for spec in self._specs:
            if spec.tool_ref in self._by_ref:
                raise ToolCatalogError(spec.tool_ref, "duplicate_tool", "工具身份重复：" + spec.tool_ref)
            if spec.parameter_validation.mode == "static":
                try:
                    self._validators[spec.tool_ref] = _parameter_validator(spec.parameters_json)
                except (ValueError, SchemaError) as exc:
                    raise ToolCatalogError(spec.tool_ref, "invalid_schema",
                                           "工具 Schema 无效：" + spec.tool_ref) from exc
            self._by_ref[spec.tool_ref] = spec

    async def prepare(self) -> None:
        """发布前编译隔离模式的合同；静态模式在目录构造时编译。"""
        for spec in self._specs:
            if spec.parameter_validation.mode == "isolated":
                await prepare_schema(spec.parameters_json, spec.parameter_validation,
                                     require_object=True, reference=spec.tool_ref)

    @property
    def specs(self) -> tuple[ToolSpec, ...]:
        """固定顺序只读提供定义，不暴露内部索引。"""
        return self._specs

    def get(self, tool_ref: str) -> ToolSpec:
        """未知工具由调用边界转换成有限拒绝，不猜测近似名称。"""
        return self._by_ref[tool_ref]

    def issues(self, tool_ref: str, arguments_json: str) -> tuple[ToolArgumentIssue, ...]:
        """只供静态模式同步检查；隔离模式通过可等待的校验边界。"""
        if self._by_ref[tool_ref].parameter_validation.mode != "static":
            raise ToolCatalogError(tool_ref, "schema_async_required", "外部 Schema 需要异步隔离校验")
        value = read_json_object(arguments_json)
        validator = self._validators[tool_ref]
        return validation_issues(validator.schema, schema_errors(tool_ref, validator, value))

    async def argument_issues(self, tool_ref: str, arguments_json: str) -> tuple[ToolArgumentIssue, ...]:
        """按声明模式校验参数；隔离模式在调用前完成有界编译与实例校验。"""
        spec = self._by_ref[tool_ref]
        if spec.parameter_validation.mode == "static":
            return self.issues(tool_ref, arguments_json)
        return await schema_issues(spec.parameters_json, arguments_json, spec.parameter_validation,
                                   require_object=True, reference=tool_ref)

    @cached_property
    def definition_hash(self) -> str:
        """同一份不可变规格共用一个定义摘要；实例绑定变化时使用新目录。"""
        return str(self.document()["definition_hash"])

    def document(self) -> dict[str, object]:
        """导出工具目录，同时计算工具规格与结果契约的摘要。"""
        tools = []
        for spec in sorted(self._specs, key=lambda item: item.tool_ref):
            item = asdict(spec)
            item["parameters"] = read_json_object(item.pop("parameters_json"))
            tools.append(item)
        body = {"schema": TOOL_CATALOG_SCHEMA, "tools": tools,
                "result_schemas": read_json_object(_result_schemas_json())}
        return ToolCatalogDocument.model_validate_json(dumps_canonical_json({
            **body, "definition_hash": catalog_digest(body),
        })).document()
