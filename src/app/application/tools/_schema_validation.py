"""Schema 错误位置投影及外部合同编译；外部合同计算仅在隔离 worker 中执行。"""

from collections.abc import Iterable, Iterator, Mapping
from itertools import islice
from typing import Any
from urllib.parse import unquote

from jsonschema import Draft7Validator, Draft201909Validator, Draft202012Validator
from jsonschema.exceptions import ValidationError
from jsonschema.protocols import Validator
from referencing import Registry

from agent_contracts.foundation.strict_json import loads_strict_json
from agent_contracts.runtime.schema_fields import SchemaFields
from agent_contracts.runtime.tool_catalog import (
    ToolArgumentIssue,
    ToolParameterValidation,
    ToolSchemaDialect,
    schema_dialect,
)

type SchemaPath = tuple[str | int, ...]


class SchemaFailure(ValueError):
    """只携带有限机器错误码，不能回显 Schema 或实例内容。"""


def validation_issues(
    schema: Mapping[str, Any] | bool, errors: Iterable[ValidationError]
) -> tuple[ToolArgumentIssue, ...]:
    """把原校验器的错误投影到有效合同；不解析异常消息，不回显参数或未知属性名。"""
    fields = SchemaFields(schema if isinstance(schema, (dict, bool)) else dict(schema))
    issues: dict[tuple[SchemaPath, str], ToolArgumentIssue] = {}
    for error in islice(errors, 32):
        path = tuple(error.absolute_path)
        rule = error.validator if isinstance(error.validator, str) and error.validator.isalpha() else "schema"
        constraint, instance = error.validator_value, error.instance
        paths: Iterator[tuple[SchemaPath, bool]]
        if rule == "required" and isinstance(constraint, list) and isinstance(instance, dict):
            paths = ((path + (key,), True) for key in constraint if key not in instance)
        else:
            paths = iter(((path, False),))
        for location, missing in paths:
            if (location, rule) in issues:
                continue
            terms = fields.at(location)
            if not missing and isinstance(error.schema, dict):
                terms.extend(fields.terms([error.schema]))
            expected, bounds = fields.facts(terms)
            if rule == "enum" and isinstance(constraint, list):
                bounds["enumSize"] = len(constraint)
            if rule == "multipleOf" and isinstance(constraint, (int, float)) and not isinstance(constraint, bool):
                bounds["multipleOf"] = constraint
            actual = "missing" if missing else {
                str: "string", bool: "boolean", int: "integer", float: "number", type(None): "null",
                list: "array", dict: "object",
            }[type(error.instance)]
            issues[location, rule] = ToolArgumentIssue(location, rule, actual, expected, tuple(sorted(bounds.items())))
            if len(issues) == 32:
                return tuple(issues.values())
    return tuple(issues.values())


def _children(node: dict[str, Any], dialect: ToolSchemaDialect) -> Iterator[tuple[SchemaPath, object]]:
    """按方言识别 Schema 位置，业务字段、默认值和示例不参与关键字检查。"""
    single = {"additionalProperties", "contains", "if", "then", "else", "not", "propertyNames"}
    mappings = {"definitions", "properties", "patternProperties"}
    sequences = {"allOf", "anyOf", "oneOf"}
    if dialect != "draft-07":
        single |= {"contentSchema", "unevaluatedItems", "unevaluatedProperties"}
        mappings |= {"$defs", "dependentSchemas"}
    if dialect == "2020-12":
        sequences.add("prefixItems")
        single.add("items")
    else:
        single.add("additionalItems")
        items = node.get("items")
        if isinstance(items, list):
            for index, item in enumerate(items):
                yield ("items", index), item
        elif isinstance(items, dict | bool):
            yield ("items",), items
    for keyword in single & node.keys():
        yield (keyword,), node[keyword]
    for keyword in mappings & node.keys():
        for key, item in node[keyword].items():
            yield (keyword, key), item
    for keyword in sequences & node.keys():
        for index, item in enumerate(node[keyword]):
            yield (keyword, index), item
    if dialect == "draft-07":
        for key, item in node.get("dependencies", {}).items():
            if isinstance(item, dict | bool):
                yield ("dependencies", key), item


def _structure(root: object, policy: ToolParameterValidation) -> None:
    """所有 JSON 节点均计入结构预算，包括不执行的注解数据。"""
    pending = [(root, 1)]
    count = 0
    while pending:
        node, depth = pending.pop()
        count += 1
        if count > policy.schema_nodes or depth > policy.schema_depth:
            raise SchemaFailure("schema_budget_exceeded")
        if isinstance(node, dict):
            pending.extend((item, depth + 1) for item in node.values())
        elif isinstance(node, list):
            pending.extend((item, depth + 1) for item in node)


def _pointer(root: object, reference: object) -> SchemaPath:
    """本地 JSON Pointer 保留实际键和数组下标，拒绝锚点及含糊的转义。"""
    if not isinstance(reference, str) or (reference != "#" and not reference.startswith("#/")):
        raise SchemaFailure("schema_reference_unsupported")
    if reference == "#":
        return ()
    path: list[str | int] = []
    node = root
    for encoded in unquote(reference[2:], errors="strict").split("/"):
        for index, character in enumerate(encoded):
            if character == "~" and (index + 1 == len(encoded) or encoded[index + 1] not in "01"):
                raise SchemaFailure("schema_reference_invalid")
        key = encoded.replace("~1", "/").replace("~0", "~")
        if isinstance(node, dict) and key in node:
            node = node[key]
            path.append(key)
        elif isinstance(node, list) and key.isascii() and key.isdecimal() and str(int(key)) == key:
            index = int(key)
            if index >= len(node):
                raise SchemaFailure("schema_reference_invalid")
            node = node[index]
            path.append(index)
        else:
            raise SchemaFailure("schema_reference_invalid")
    return tuple(path)


def _references(root: object, policy: ToolParameterValidation) -> None:
    """验证真实 Schema 位置，按引用图拒绝循环、深链及重复展开超限。"""
    nodes: dict[SchemaPath, object] = {}
    edges: dict[SchemaPath, list[SchemaPath]] = {}
    pending: list[tuple[SchemaPath, object]] = [((), root)]
    while pending:
        path, node = pending.pop()
        nodes[path], edges[path] = node, []
        if not isinstance(node, dict):
            continue
        if "$schema" in node and schema_dialect(node) != policy.dialect:
            raise SchemaFailure("schema_dialect_mismatch")
        if {"$id", "$dynamicRef", "$recursiveRef", "$dynamicAnchor", "$recursiveAnchor", "x-mcp-header"} & node.keys():
            raise SchemaFailure("schema_keyword_unsupported")
        for suffix, child in _children(node, policy.dialect):
            child_path = (*path, *suffix)
            edges[path].append(child_path)
            pending.append((child_path, child))
    for path, node in nodes.items():
        if isinstance(node, dict) and "$ref" in node:
            target = _pointer(root, node["$ref"])
            if target not in nodes:
                raise SchemaFailure("schema_reference_invalid")
            edges[path].append(target)
    colors: dict[SchemaPath, int] = {}
    sizes: dict[SchemaPath, int] = {}
    depths: dict[SchemaPath, int] = {}
    for start in nodes:
        stack = [(start, False)]
        while stack:
            path, finish = stack.pop()
            if finish:
                sizes[path] = 1 + sum(sizes[child] for child in edges[path])
                depths[path] = 1 + max((depths[child] for child in edges[path]), default=0)
                if sizes[path] > policy.schema_nodes or depths[path] > policy.schema_depth:
                    raise SchemaFailure("schema_expansion_exceeded")
                colors[path] = 2
            elif colors.get(path) == 1:
                raise SchemaFailure("schema_reference_cycle")
            elif colors.get(path) != 2:
                colors[path] = 1
                stack.append((path, True))
                stack.extend((child, False) for child in edges[path])


def compile_schema(document: str, policy: ToolParameterValidation, *, require_object: bool) -> Validator:
    """先限制结构，再由对应本地元 Schema 校验；实例解析器不具备远端取回入口。"""
    if len(document.encode("utf-8")) > policy.schema_bytes:
        raise SchemaFailure("schema_budget_exceeded")
    root = loads_strict_json(document)
    if not isinstance(root, dict | bool) or (require_object and (
        not isinstance(root, dict) or root.get("type") != "object"
    )):
        raise SchemaFailure("schema_root_invalid")
    _structure(root, policy)
    if schema_dialect(root) != policy.dialect:
        raise SchemaFailure("schema_dialect_mismatch")
    validator_type = {"2020-12": Draft202012Validator, "2019-09": Draft201909Validator,
                      "draft-07": Draft7Validator}[policy.dialect]
    validator_type.check_schema(root)
    _references(root, policy)
    return validator_type(root, registry=Registry())
