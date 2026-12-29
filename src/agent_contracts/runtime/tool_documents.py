"""规范工具目录的无框架编码与语义比较；宿主管理入口不必安装业务依赖。"""

from __future__ import annotations

from collections.abc import Iterator
from dataclasses import fields
from hashlib import sha256
from typing import TYPE_CHECKING, Any

from agent_contracts.foundation.strict_json import JsonValue, canonical_json_bytes, dumps_canonical_json
from agent_contracts.runtime.native_model import read_json_object
from agent_contracts.runtime.tool_catalog import ToolOperation, ToolParameterValidation, ToolSpec
from agent_contracts.runtime.tool_management import TOOL_CATALOG_SCHEMA, TOOL_DIFF_SCHEMA

if TYPE_CHECKING:
    from _typeshed import DataclassInstance


def tool_contract_document(record: DataclassInstance) -> dict[str, Any]:
    """把冻结工具或插件合同的嵌套记录和元组展开为独立 JSON 对象及数组。"""
    return {field.name: _contract_value(getattr(record, field.name)) for field in fields(record)}


def _contract_value(value: Any) -> JsonValue:
    """合同成员由 JSON 标量、元组和嵌套 dataclass 组成。"""
    if value is None or isinstance(value, str | int | float):
        return value
    if isinstance(value, tuple):
        return [_contract_value(item) for item in value]
    return tool_contract_document(value)


def parse_tool_spec(value: object) -> ToolSpec:
    """严格恢复工具及操作字段，构造默认值不用于补全持久合同。"""
    expected = {field.name for field in fields(ToolSpec)}
    if not isinstance(value, dict) or set(value) != expected:
        raise ValueError("tool_contract_fields_invalid")
    raw_operations = value["operations"]
    if not isinstance(raw_operations, list):
        raise ValueError("tool_contract_operations_invalid")
    operations = []
    try:
        raw_validation = value["parameter_validation"]
        if (not isinstance(raw_validation, dict)
                or set(raw_validation) != {field.name for field in fields(ToolParameterValidation)}):
            raise ValueError("tool_parameter_validation_fields_invalid")
        validation = ToolParameterValidation(**raw_validation)
        for operation in raw_operations:
            if not isinstance(operation, dict) or set(operation) != {field.name for field in fields(ToolOperation)}:
                raise ValueError("tool_operation_fields_invalid")
            if any(not isinstance(operation[name], list) for name in ("required_scopes", "resources")):
                raise ValueError("tool_operation_references_invalid")
            operations.append(ToolOperation(**{**operation,
                "required_scopes": tuple(operation["required_scopes"]), "resources": tuple(operation["resources"])}))
        return ToolSpec(**{**value, "operations": tuple(operations), "parameter_validation": validation})
    except TypeError:
        raise ValueError("tool_contract_value_invalid") from None


def catalog_digest(body: dict[str, Any]) -> str:
    """工具顺序规范为稳定身份顺序；不纳入时间、进程和运行样本。"""
    normalized = {**body, "tools": sorted(body["tools"], key=lambda item: item["tool_ref"])}
    return sha256(canonical_json_bytes(normalized)).hexdigest()


def read_catalog_document(text: str) -> dict[str, Any]:
    """导入只接受完整版本及摘要匹配的规格，复用中立定义校验策略字段。"""
    value = read_json_object(text)
    if (set(value) != {"schema", "definition_hash", "tools", "result_schemas"}
            or value["schema"] != TOOL_CATALOG_SCHEMA):
        raise ValueError("tool_catalog_document_invalid")
    raw_tools = value["tools"]
    if not isinstance(raw_tools, list) or not isinstance(value["result_schemas"], dict):
        raise ValueError("tool_catalog_document_invalid")
    if any(not isinstance(item, dict) or not isinstance(item.get("tool_ref"), str) for item in raw_tools):
        raise ValueError("tool_catalog_document_invalid")
    original = {key: value[key] for key in ("schema", "tools", "result_schemas")}
    digest = catalog_digest(original)
    if digest != value["definition_hash"]:
        raise ValueError("tool_catalog_document_digest_mismatch")
    for raw in raw_tools:
        if "parameters" not in raw or "parameters_json" in raw:
            raise ValueError("tool_catalog_document_invalid")
        definition = dict(raw)
        definition["parameters_json"] = dumps_canonical_json(definition.pop("parameters"))
        parse_tool_spec(definition)
    if len({item["tool_ref"] for item in raw_tools}) != len(raw_tools):
        raise ValueError("tool_catalog_document_duplicate")
    result_schemas = value["result_schemas"]
    if any(not isinstance(schema, dict) for schema in result_schemas.values()) or any(
        item["result_contract"] not in result_schemas for item in raw_tools
    ):
        raise ValueError("tool_catalog_result_contract_invalid")
    return {**original, "tools": sorted(raw_tools, key=lambda item: item["tool_ref"]), "definition_hash": digest}


def _same_schema(left: JsonValue, right: JsonValue) -> bool:
    """按 JSON 值逐层比较，区分布尔与数字，保留数组位置和数值等价。"""
    levels: list[Iterator[tuple[JsonValue, JsonValue]]] = [iter(((left, right),))]
    while levels:
        pair = next(levels[-1], None)
        if pair is None:
            levels.pop()
            continue
        left, right = pair
        if left is right:
            continue
        if isinstance(left, dict) and isinstance(right, dict):
            if left.keys() != right.keys():
                return False
            levels.append(zip(left.values(), map(right.__getitem__, left), strict=True))
        elif isinstance(left, list) and isinstance(right, list):
            if len(left) != len(right):
                return False
            levels.append(zip(left, right, strict=True))
        elif isinstance(left, bool) != isinstance(right, bool) or left != right:
            return False
    return True


def diff_catalogs(before: dict[str, Any], after: dict[str, Any]) -> dict[str, Any]:
    """按工具和操作身份比较合同；授权范围与资源按成员比较，参数和结果保留 JSON 类型。"""
    old = {item["tool_ref"]: item for item in before["tools"]}
    new = {item["tool_ref"]: item for item in after["tools"]}
    changes = []
    old_results, new_results = before["result_schemas"], after["result_schemas"]
    changed_results = {
        name for name in old_results.keys() | new_results
        if not _same_schema(old_results.get(name), new_results.get(name))
    }
    authorization_fields = ("authorization", "authorization_ref", "delegatable")
    policy_fields = ("effect", "execution", "recovery", "risk")
    for reference in sorted(old.keys() | new.keys()):
        if reference not in old or reference not in new:
            changes.append({"tool_ref": reference, "kind": "added" if reference in new else "removed"})
            continue
        previous, current = old[reference], new[reference]
        previous_ops = {op["operation_id"]: op for op in previous["operations"]}
        current_ops = {op["operation_id"]: op for op in current["operations"]}
        contract_fields = ("selector", "result_contract", "contract_version", "parameter_validation")
        if (
            any(previous[field] != current[field] for field in contract_fields)
            or previous_ops.keys() != current_ops.keys()
            or previous["result_contract"] in changed_results
            or not _same_schema(previous["parameters"], current["parameters"])
        ):
            changes.append({"tool_ref": reference, "kind": "contract"})
        common = [(previous_ops[key], current_ops[key]) for key in previous_ops.keys() & current_ops]
        for kind, compared_fields, members in (
            ("authorization", authorization_fields, "required_scopes"), ("policy", policy_fields, "resources"),
        ):
            if any(
                set(old_op[members]) != set(new_op[members])
                or any(old_op[field] != new_op[field] for field in compared_fields)
                for old_op, new_op in common
            ) or (kind == "policy" and previous["lifecycle"] != current["lifecycle"]):
                changes.append({"tool_ref": reference, "kind": kind})
        if any(previous[field] != current[field] for field in ("description", "owner", "category")):
            changes.append({"tool_ref": reference, "kind": "description"})
    return {
        "schema": TOOL_DIFF_SCHEMA,
        "from_hash": before["definition_hash"],
        "to_hash": after["definition_hash"],
        "changes": changes,
    }
