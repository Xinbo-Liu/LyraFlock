"""验证唯一工具目录的不可变定义、选择闭包与实际参数边界。"""

import asyncio
from dataclasses import replace
from typing import Any

import pytest
from jsonschema.exceptions import SchemaError

from agent_contracts.foundation.strict_json import dumps_canonical_json
from agent_contracts.runtime.tool_catalog import (
    ToolArgumentIssue,
    ToolOperation,
    ToolParameterValidation,
    define_tool,
    schema_dialect,
)
from agent_runtime.tool_catalog import ToolCatalogError, validate_tool_bindings
from app.application.tasks.calculator import calculator_tool_spec
from app.application.tasks.control_tool_specs import TASK_CONTROL_SPECS
from app.application.tasks.runtime_catalog import runtime_spec
from app.application.tools import schema_worker
from app.application.tools._schema_validation import SchemaFailure, compile_schema
from app.application.tools.catalog import CompiledToolCatalog
from model_gateway.providers.vllm import tool_definition


@pytest.mark.parametrize(("schema", "code"), [
    ({"type": "object", "$defs": {"leaf": {"$ref": "#/$defs/leaf"}}}, "schema_reference_cycle"),
    ({"type": "object", "$ref": "#/default", "default": True}, "schema_reference_invalid"),
    ({"type": "object", "$dynamicRef": "#/$defs/leaf", "$defs": {"leaf": True}}, "schema_keyword_unsupported"),
    ({"type": "object", "properties": {"id": {"$schema": "http://json-schema.org/draft-07/schema#"}}},
     "schema_dialect_mismatch"),
    ({"$schema": "http://json-schema.org/draft-07/schema#", "type": "object", "dependencies": {
        "first": ["id"], "second": {"$ref": "https://example.invalid/schema"}}}, "schema_reference_unsupported"),
])
def test_external_schema_compiler_rejects_invalid_references(schema: dict[str, Any], code: str) -> None:
    """外部合同的引用和嵌套方言错误由编译器按实际 Schema 位置分类。"""
    policy = ToolParameterValidation(mode="isolated", dialect=schema_dialect(schema))
    with pytest.raises(SchemaFailure) as error:
        compile_schema(dumps_canonical_json(schema), policy, require_object=False)
    assert error.value.args == (code,)


def test_wire_fields_and_strict_diagnostics_share_nested_contract() -> None:
    schema = {"type": "object", "$defs": {"selection": {"type": "object", "allOf": [
        {"properties": {"limit": {"type": "integer"}, "active": {"type": "boolean"}, "ticker": {"type": "string"}}},
        {"properties": {"limit": {"type": "number", "minimum": 1, "maximum": 20}}}]}}, "allOf": [
        {"properties": {"records": {"type": "array", "items": {"$ref": "#/$defs/selection"}},
                        "choice": {"oneOf": [{"type": "string"}, {"type": "integer"}]}}}]}
    spec = define_tool(
        tool_ref="test.contract", description="嵌套查询", owner=__name__, category="local", parameters=schema
    )
    function = tool_definition(spec.model_definition())["function"]
    assert isinstance(function, dict)
    wire = function["parameters"]
    assert wire["allOf"] == schema["allOf"] and "type" not in wire["properties"].get("choice", {})
    fields = wire["properties"]["records"]["items"]["properties"]
    assert {name: rule["type"] for name, rule in fields.items()} == {
        "limit": "integer",
        "active": "boolean",
        "ticker": "string",
    }
    catalog = CompiledToolCatalog((spec,))
    def fields_for(limit: str | int, active: str | bool) -> tuple[ToolArgumentIssue, ...]:
        value = {"records": [{"limit": limit, "active": active, "ticker": "000005"}]}
        return asyncio.run(catalog.argument_issues(spec.tool_ref, dumps_canonical_json(value)))

    errors = {issue.path[-1]: issue.document() for issue in fields_for("5", "true")}
    assert errors["limit"] == {"path": ["records", 0, "limit"], "rule": "type", "actual_type": "string",
                               "expected_types": ["integer"], "bounds": {"minimum": 1, "maximum": 20}}
    assert errors["active"]["expected_types"] == ["boolean"]
    assert fields_for(21, True)[0].rule == "maximum" and not fields_for(5, True)


@pytest.mark.parametrize("variant", ["anyOf", "oneOf"])
def test_nullable_parameter_reports_invariant_bounds_after_rejection(variant: str) -> None:
    """可空数值的上下界只约束非空数值。其他可选数值分支不能套用这些限制。"""
    nullable = [{"type": "integer", "minimum": 1, "maximum": 20}, {"type": "null"}]
    numeric = [{"type": "integer", "maximum": 1}, {"type": "integer", "minimum": 100}]
    parameters = {"type": "object", "properties": {
        "limit": {variant: nullable}, "size": {variant: numeric},
        "label": {variant: [{"type": "null"}, {"type": "string", "maxLength": 3}]},
    }}
    spec = define_tool(tool_ref="test.optional", description="可选范围", owner=__name__, category="local",
                       parameters=parameters)
    catalog = CompiledToolCatalog((spec,))
    issues = catalog.issues(spec.tool_ref, '{"limit":50,"size":10,"label":"private"}')
    results = {item.path[-1]: item.document() for item in issues}
    assert results["limit"]["bounds"] == {"minimum": 1, "maximum": 20}
    assert results["limit"]["expected_types"] == ["integer", "null"]
    assert results["size"]["bounds"] == {}
    assert results["label"]["bounds"] == {"maxLength": 3}
    assert "private" not in str(results)
    assert not catalog.issues(spec.tool_ref, '{"limit":null,"size":101,"label":null}')
    assert not catalog.issues(spec.tool_ref, '{"limit":20,"size":1,"label":"OK"}')


def test_document_arguments_reach_the_native_parser_as_objects() -> None:
    """原生解析器依字段的直接类型解码文档或原地址；字符串不能作为文档提交。"""
    spec = next(item for item in TASK_CONTROL_SPECS if item.tool_ref == "task.prepare_document")
    function = tool_definition(spec.model_definition())["function"]
    assert isinstance(function, dict)
    wire = function["parameters"]["properties"]
    assert wire["document"]["type"] == wire["reuse_document"]["type"] == "object"
    assert set(wire["document"]["required"]) == {"title", "headings", "counts"}
    title = wire["document"]["properties"]["title"]
    assert title["type"] == "string" and "title" not in title and "title" not in wire["document"]
    assert set(wire["reuse_document"]["required"]) == {"task_ref", "round_number", "output_ref"}
    catalog = CompiledToolCatalog((spec,))
    arguments = {"document": '{"title":"报告","headings":["报告"]}', "citation_ids": [],
                 "direct_quotes": [], "calculations": []}
    issue, = catalog.issues(spec.tool_ref, dumps_canonical_json(arguments))
    assert (issue.path, issue.actual_type, issue.expected_types) == (("document",), "string", ("object",))


def test_catalog_freezes_schema_and_reuses_validated_operation_contract() -> None:
    """调用方修改 Schema 视图不能放宽实际参数，合法数值请求仍接受。"""
    spec = calculator_tool_spec()
    catalog = CompiledToolCatalog((spec,))
    spec.parameters.clear()
    assert not catalog.issues(spec.tool_ref,
        '{"operation":"add","operands":[{"constant":"1"},{"constant":"2"}]}')
    assert catalog.issues(spec.tool_ref, '{"operation":"execute_code","operands":[]}')
    assert len(catalog.get(spec.tool_ref).operations) == 7
    assert catalog.document() == CompiledToolCatalog((spec,)).document()


def test_catalog_identifies_missing_fields_through_references_and_bounds_feedback() -> None:
    """必填错误指出缺失字段；引用和数组保留位置，错误反馈不复制参数值。"""
    required = [f"field_{index}" for index in range(40)]
    spec = define_tool(tool_ref="test.required", description="必填字段反馈", owner=__name__, category="local",
        parameters={"type": "object", "properties": {"rows": {"type": "array", "items": {"$ref": "#/$defs/row"}}},
                    "$defs": {"row": {"type": "object", "required": required}}})
    catalog = CompiledToolCatalog((spec,))
    arguments = dumps_canonical_json({"rows": [{required[0]: "private-input"}]})
    issues = catalog.issues(spec.tool_ref, arguments)
    assert tuple(issue.path for issue in issues) == tuple(("rows", 0, name) for name in required[1:33])
    assert "private-input" not in repr(issues)


@pytest.mark.parametrize("missing", ("type", "required"))
def test_operation_selector_requires_explicit_string_and_presence(missing: str) -> None:
    """在登记时拒绝不能按原计划复验的操作选择器。"""
    field: dict[str, object] = {"enum": ["read"]}
    schema: dict[str, object] = {"type": "object", "properties": {"action": field}}
    if missing == "type":
        schema["required"] = ["action"]
    else:
        field["type"] = "string"
    with pytest.raises(ValueError, match="选择字段"):
        define_tool(tool_ref="test.action", description="只读操作", owner=__name__, category="local",
                    parameters=schema, selector="action", operations=(ToolOperation("read"),))


def test_catalog_rejects_duplicate_bindings_and_selector_drift() -> None:
    """重复身份及未出现在模型契约中的操作不能进入运行目录。"""
    spec = calculator_tool_spec()
    with pytest.raises(ValueError, match="重复"):
        CompiledToolCatalog((spec, spec))
    with pytest.raises(ValueError, match="选择字段"):
        CompiledToolCatalog((replace(spec, operations=(ToolOperation("unsupported"),)),))
    with pytest.raises(ToolCatalogError, match="绑定") as error:
        validate_tool_bindings((runtime_spec(spec).tool_ref,), ())
    assert (error.value.reference, error.value.code) == (spec.tool_ref, "missing_binding")


@pytest.mark.parametrize("schema", [
    {"type": "object", "properties": {"invalid": {"type": "unknown"}}},
    {"type": "object", "$ref": "https://example.invalid/schema"},
    {"type": "object", "$ref": "#/$defs/missing"},
    {"type": "object", "title": "说明文本", "$ref": "#/title"},
    {"type": "object", "$dynamicRef": "#/$defs/missing"},
    {"type": "object", "$dynamicRef": "https://example.invalid/schema"},
    {"type": "object", "$id": "https://example.invalid/schema"},
    {"type": "object", "$ref": "#/default", "default": {"$ref": "https://example.invalid/schema"}},
    {"type": "object", "$ref": "#/const/x", "const": 1},
    {"type": "object", "properties": {"x": {"$schema": "http://json-schema.org/draft-07/schema#",
        "dependencies": {"x": {"$ref": "https://example.invalid/schema"}}}}},
])
def test_invalid_schema_cannot_enter_active_catalog(schema: dict[str, object]) -> None:
    """无效合同在启动阶段失败，不留到首次调用或通过联网解析补全。"""
    spec = define_tool(
        tool_ref="test.invalid",
        description="非法合同",
        owner=__name__,
        category="local",
        parameters=schema,
    )
    with pytest.raises((ValueError, SchemaError)):
        CompiledToolCatalog((spec,))


def test_catalog_preserves_schema_keyword_names_in_business_data() -> None:
    """业务字段和示例中的引用同名键仍按普通数据验证，不能扩大或改变参数合同。"""
    value = {"$ref": "https://example.invalid/data", "$id": "record", "$dynamicRef": "literal"}
    spec = define_tool(tool_ref="test.references", description="读取引用记录", owner=__name__, category="local",
        parameters={"type": "object", "properties": {key: {"type": "string"} for key in value},
                    "const": value, "default": value, "examples": [value]})
    catalog = CompiledToolCatalog((spec,))
    assert catalog.issues(spec.tool_ref, dumps_canonical_json(value)) == ()
    assert catalog.issues(spec.tool_ref, dumps_canonical_json({**value, "$id": "other"}))


def test_read_only_does_not_imply_unknown_call_retry() -> None:
    """默认外部读取不能自动重发；恢复资格来自明确的领域操作声明。"""
    spec = define_tool(
        tool_ref="test.read",
        description="测试只读调用",
        owner=__name__,
        category="local",
        parameters={"type": "object"},
    )
    assert spec.read_only and not spec.retry_safe("{}")
    assert replace(spec, operations=(ToolOperation("execute", recovery="safe_retry"),)).retry_safe("{}")
    calculator = calculator_tool_spec()
    mixed = replace(calculator, operations=(
        replace(calculator.operations[0], recovery="block_unknown"), *calculator.operations[1:],
    ))
    assert not mixed.retry_safe('{"operation":"add"}')
    assert mixed.retry_safe('{"operation":"subtract"}')
    assert not mixed.retry_safe('{"operation":"unknown"}')


def test_failed_loop_handoff_does_not_release_an_ungranted_permit(monkeypatch: pytest.MonkeyPatch) -> None:
    """事件循环在移交许可时关闭，随后取消该等待者不能再次扣减活动计数。"""
    async def run() -> None:
        workers = schema_worker._Workers()
        await workers.acquire("first")
        await workers.acquire("second")
        waiting = asyncio.create_task(workers.acquire("waiting"))
        await asyncio.sleep(0)
        def closed_loop(*args: Any, **kwargs: Any) -> None:
            raise RuntimeError("event loop closed")
        with monkeypatch.context() as patch:
            patch.setattr(asyncio.get_running_loop(), "call_soon_threadsafe", closed_loop)
            with workers.lock:
                workers._release_locked()
        assert workers.active == 1
        waiting.cancel()
        with pytest.raises(asyncio.CancelledError):
            await waiting
        assert workers.active == 1
        with workers.lock:
            workers._release_locked()
        assert workers.active == 0 and not workers.waiting
    asyncio.run(run())
