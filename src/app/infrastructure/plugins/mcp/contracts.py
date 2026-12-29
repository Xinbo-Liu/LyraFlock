"""MCP 的独立远端 Schema、模型参数与完整结果合同。"""

from __future__ import annotations

from copy import deepcopy
from dataclasses import dataclass
from typing import TYPE_CHECKING, Protocol
from urllib.parse import unquote

from referencing.jsonschema import DRAFT7, DRAFT201909, DRAFT202012

from agent_contracts.foundation.strict_json import dumps_canonical_json
from agent_contracts.plugins.models import (
    PLUGIN_RESULT_MAX_BYTES,
    PluginConfiguration,
    PluginExecutionLimits,
    PluginOperationPresentation,
    PluginResult,
    PluginToolContribution,
    document_digest,
)
from agent_contracts.plugins.source_result import MCP_RESULT_CONTRACT as MCP_RESULT_CONTRACT
from agent_contracts.runtime.tool_catalog import ToolOperation, ToolParameterValidation, ToolSpec, schema_dialect
from app.infrastructure.plugins.mcp.configuration import MCP_IMPLEMENTATION_REF, McpEffectiveProfile
from app.infrastructure.plugins.mcp.profile import McpPluginError
from app.schemas.mcp_configuration import McpParameterConstraint, mcp_scalar_identity

if TYPE_CHECKING:
    import mcp_types as types

class McpContentAdapter(Protocol):
    """受信业务解析器只处理已验证的 MCP 内容块，不持有传输或应用资源。"""

    def __call__(self, content: list[dict[str, object]], *, remote_name: str) -> PluginResult:
        """解释内容块并返回独立业务合同；不支持的结构抛出 ValueError。"""
        ...


@dataclass(frozen=True)
class McpResultAdapter:
    """组合根登记的版本身份、结果合同和内容解析器；配置不能指定代码导入路径。"""

    reference: str
    contract_ref: str
    schema_json: str
    adapt: McpContentAdapter


def validation_policy(schema: dict[str, object], profile: McpEffectiveProfile) -> ToolParameterValidation:
    """校验方言属于部署允许集合，计算预算显式进入原轮合同。"""
    dialect = schema_dialect(schema)
    if dialect not in profile.schema_dialects:
        raise McpPluginError("mcp_schema_unsupported", "MCP Schema 方言未获部署准入")
    return ToolParameterValidation(mode="isolated", dialect=dialect,
        timeout_ms=round(profile.limits.schema_timeout_seconds * 1000),
        schema_bytes=profile.limits.max_schema_bytes, schema_nodes=profile.limits.max_schema_nodes,
        schema_depth=profile.limits.max_schema_depth)


async def tool_contribution(
    configuration: PluginConfiguration, profile: McpEffectiveProfile, *, remote_name: str,
    description: str | None, input_schema: dict[str, object], output_schema: dict[str, object] | None,
    protocol_version: str, result_adapter: McpResultAdapter | None = None,
) -> PluginToolContribution:
    """构造工具声明并独立编译输出；输入由完整目录在发布前统一编译。"""
    from app.application.tools.schema_worker import prepare_schema

    permission = profile.tools[remote_name]
    parameters = dumps_canonical_json(effective_parameter_schema(input_schema, profile, remote_name))
    policy = validation_policy(input_schema, profile)
    if output_schema is not None:
        await prepare_schema(dumps_canonical_json(output_schema), validation_policy(output_schema, profile),
                             reference=permission.local_ref)
    text = permission.description if permission.description is not None else description
    if text is None:
        text = "调用已授权的 MCP 外部工具。"
    if not text.strip() or len(text) > 2048:
        raise McpPluginError("mcp_description_invalid", "MCP 工具说明为空或过长，请配置本地说明")
    binding = document_digest({
        "endpoint": profile.network_policy().request_url, "authentication_subject": profile.authentication_subject,
        "business_binding": profile.binding_identity, "protocol": protocol_version,
        "compatibility_rules": profile.protocol.compatibility_rules,
        "remote_name": remote_name, "local_ref": permission.local_ref,
        "authorization_ref": permission.authorization_ref, "scopes": permission.required_scopes,
        "constraints": [rule.model_dump(mode="json") for rule in permission.constraints],
        "input": input_schema, "output": output_schema,
        "result_policy": profile.result.model_dump(mode="json"),
        "validation": {"version": policy.version, "mode": policy.mode, "dialect": policy.dialect},
        "implementation_ref": MCP_IMPLEMENTATION_REF,
        "selection_required": True,
        "required_authorization_refs": permission.required_authorization_refs,
        "result_adapter_ref": profile.result_adapter_ref,
    })
    return PluginToolContribution(configuration.plugin_id,
        ToolSpec(tool_ref=permission.local_ref, description=text.strip(), owner=configuration.plugin_id,
            category="business", parameters_json=parameters, parameter_validation=policy,
            operations=(ToolOperation("execute", effect="external_read", authorization="scoped",
                required_scopes=tuple(permission.required_scopes), authorization_ref=permission.authorization_ref,
                recovery="block_unknown"),)),
        result_adapter.contract_ref if result_adapter is not None else MCP_RESULT_CONTRACT,
        result_adapter.schema_json if result_adapter is not None else dumps_canonical_json({
            "type": "object", "additionalProperties": False,
            "required": ["content"] if output_schema is None else ["content", "structuredContent"],
            "properties": {"content": {"type": "array", "items": {"type": "object"}}, "structuredContent": {}}}),
        binding, operation_presentations=(PluginOperationPresentation("execute", permission.local_ref,
            "在当前授权范围内调用 MCP 外部工具；完整结果支持按需读取。"),),
        execution_limits=PluginExecutionLimits(profile.limits.call_timeout_seconds,
            profile.limits.max_concurrent_calls, profile.limits.max_queued_calls),
        selection_required=True, required_authorization_refs=tuple(permission.required_authorization_refs))


def _scalar_constraint(rule: McpParameterConstraint) -> dict[str, object]:
    """有限标量约束与执行检查使用相同 JSON 类型语义；不把布尔当作数字。"""
    result: dict[str, object] = {"type": ["null", "boolean", "number", "string"]}
    if rule.allowed_values is not None:
        result["enum"] = list({mcp_scalar_identity(value): value for value in rule.allowed_values}.values())
    if rule.minimum is not None or rule.maximum is not None:
        result["type"] = "number"
        if rule.minimum is not None:
            result["minimum"] = rule.minimum
        if rule.maximum is not None:
            result["maximum"] = rule.maximum
    if rule.max_length is not None:
        if result["type"] == "number":
            raise McpPluginError("mcp_parameter_constraints_invalid", "同一字段不能同时要求数字范围和文本长度")
        result.update(type="string", maxLength=rule.max_length)
    result["description"] = "本地有效参数限制：" + dumps_canonical_json(rule.model_dump(exclude_none=True))
    return result


def _pointer_constraint(rule: McpParameterConstraint, profile: McpEffectiveProfile,
                        dialect: str) -> dict[str, object]:
    """JSON Pointer 可同时指向数字对象键和数组位置；可选路径缺失时不约束父级类型。"""
    result = _scalar_constraint(rule)
    nodes = 1 + sum(1 + len(value) if isinstance(value, list) else 1 for value in result.values())
    parts = [part.replace("~1", "/").replace("~0", "~") for part in rule.pointer[1:].split("/")]
    if len(parts) >= profile.limits.max_schema_depth:
        raise McpPluginError("mcp_parameter_constraints_invalid", "参数约束路径超过 Schema 深度预算")
    for part in reversed(parts):
        object_rule: dict[str, object] = {"properties": {part: result}}
        if rule.required:
            object_rule.update(type="object", required=[part])
        if part.isascii() and part.isdigit() and (part == "0" or not part.startswith("0")):
            index = int(part)
            # 数字键同时展开对象和数组分支；在分配数组或序列化之前限制重复子树的成本。
            nodes = 2 * nodes + index + (11 if rule.required else 9)
            if nodes > profile.limits.max_schema_nodes:
                raise McpPluginError("mcp_parameter_constraints_invalid", "参数数组位置超过 Schema 结构预算")
            array_rule: dict[str, object] = {
                "prefixItems" if dialect == "2020-12" else "items": [True] * index + [result]}
            if rule.required:
                array_rule.update(type="array", minItems=index + 1)
                result = {"anyOf": [object_rule, array_rule]}
            else:
                result = {"allOf": [object_rule, {"if": {"type": "array"}, "then": array_rule}]}
        else:
            nodes += 5 if rule.required else 2
            if nodes > profile.limits.max_schema_nodes:
                raise McpPluginError("mcp_parameter_constraints_invalid", "参数路径超过 Schema 结构预算")
            result = object_rule
    return result


def _constrained_annotations(root: dict[str, object], rule: McpParameterConstraint) -> None:
    """沿实例路径及本地引用替换取值注解，不遍历常量、示例中的业务数据或修改校验断言。"""
    parts = tuple(part.replace("~1", "/").replace("~0", "~") for part in rule.pointer[1:].split("/"))
    pending: list[tuple[object, tuple[str, ...]]] = [(root, parts)]
    visited: set[tuple[int, tuple[str, ...]]] = set()
    while pending:
        candidate, remaining = pending.pop()
        if not isinstance(candidate, dict) or (id(candidate), remaining) in visited:
            continue
        visited.add((id(candidate), remaining))
        candidate.pop("default", None)
        candidate.pop("examples", None)
        if not remaining:
            candidate["description"] = _scalar_constraint(rule)["description"]
        reference = candidate.get("$ref")
        if isinstance(reference, str) and reference.startswith("#/"):
            target: object = root
            for encoded in unquote(reference[2:]).split("/"):
                name = encoded.replace("~1", "/").replace("~0", "~")
                if isinstance(target, dict):
                    target = target.get(name)
                elif isinstance(target, list) and name.isascii() and name.isdigit() and int(name) < len(target):
                    target = target[int(name)]
                else:
                    target = None
            pending.append((target, remaining))
        for keyword in ("allOf", "anyOf", "oneOf"):
            branches = candidate.get(keyword)
            if isinstance(branches, list):
                pending.extend((branch, remaining) for branch in branches)
        for keyword in ("if", "then", "else", "not"):
            pending.append((candidate.get(keyword), remaining))
        if not remaining:
            continue
        name, rest = remaining[0], remaining[1:]
        properties = candidate.get("properties")
        if isinstance(properties, dict):
            pending.append((properties.get(name), rest))
        # 模式属性可能匹配该路径；不在宿主解释远端正则。
        patterns = candidate.get("patternProperties")
        if isinstance(patterns, dict):
            pending.extend((item, rest) for item in patterns.values())
        pending.append((candidate.get("additionalProperties"), rest))
        if name.isascii() and name.isdigit() and (name == "0" or not name.startswith("0")):
            index = int(name)
            items = candidate.get("prefixItems", candidate.get("items"))
            if isinstance(items, list):
                pending.append((items[index] if index < len(items) else candidate.get("additionalItems"), rest))
            else:
                pending.append((items, rest))


def effective_parameter_schema(input_schema: dict[str, object], profile: McpEffectiveProfile,
                               remote: str) -> dict[str, object]:
    """隔离原远端断言与本地约束后取交集；重定位本地引用，避免放宽 unevaluatedProperties。"""
    rules = profile.tools[remote].constraints
    if not rules:
        return input_schema
    dialect = schema_dialect(input_schema)
    original = deepcopy(input_schema)
    for rule in rules:
        _constrained_annotations(original, rule)
    specification = {"2020-12": DRAFT202012, "2019-09": DRAFT201909, "draft-07": DRAFT7}[dialect]
    pending: list[object] = [original]
    while pending:
        node = pending.pop()
        if not isinstance(node, dict):
            continue
        reference = node.get("$ref")
        if isinstance(reference, str) and (reference == "#" or reference.startswith("#/")):
            node["$ref"] = "#/allOf/0" + reference[1:]
        pending.extend(specification.subresources_of(node))
    effective: dict[str, object] = {"type": "object", "allOf": [original,
        *(_pointer_constraint(rule, profile, dialect) for rule in rules)]}
    if "$schema" in input_schema:
        effective["$schema"] = input_schema["$schema"]
    return effective


def validate_parameter_constraints(arguments: dict[str, object], profile: McpEffectiveProfile, remote: str) -> None:
    """远端 Schema 与部署参数约束分别通过后才允许派发，不借 Schema 覆盖本地权限。"""
    absent = object()
    for rule in profile.tools[remote].constraints:
        value: object = arguments
        for part in rule.pointer[1:].split("/"):
            name = part.replace("~1", "/").replace("~0", "~")
            if isinstance(value, dict):
                value = value.get(name, absent)
            elif (isinstance(value, list) and name.isascii() and name.isdigit()
                    and (name == "0" or not name.startswith("0"))):
                index = int(name)
                value = value[index] if index < len(value) else absent
            else:
                value = absent
            if value is absent:
                break
        if value is absent:
            if not rule.required:
                continue
            raise ValueError("mcp_parameter_constraint")
        if isinstance(value, dict | list):
            raise ValueError("mcp_parameter_constraint")
        if rule.allowed_values is not None and mcp_scalar_identity(value) not in {
            mcp_scalar_identity(allowed) for allowed in rule.allowed_values
        }:
            raise ValueError("mcp_parameter_constraint")
        if rule.minimum is not None or rule.maximum is not None:
            if isinstance(value, bool) or not isinstance(value, int | float):
                raise ValueError("mcp_parameter_constraint")
            if (rule.minimum is not None and value < rule.minimum
                    or rule.maximum is not None and value > rule.maximum):
                raise ValueError("mcp_parameter_constraint")
        if rule.max_length is not None and (not isinstance(value, str) or len(value) > rule.max_length):
            raise ValueError("mcp_parameter_constraint")


async def tool_result(result: types.CallToolResult, profile: McpEffectiveProfile,
                    output_schema: dict[str, object] | None, protocol_version: str,
                    original_validation: ToolParameterValidation | None = None, *,
                    remote_name: str = "", result_adapter: McpResultAdapter | None = None) -> PluginResult:
    """按协商版本保留缺失/null差异，链接仅为元数据，富媒体不静默丢弃。"""
    import mcp_types as types

    from app.application.tools.schema_worker import schema_issues

    content: list[dict[str, object]] = []
    allowed = profile.result.allowed_content_types
    for item in result.content:
        accepted = isinstance(item, types.TextContent) and "text" in allowed
        if isinstance(item, types.ResourceLink):
            accepted = "resource_link" in allowed
            _metadata_size(str(item.uri), 8192)
            _metadata_size(item.name, 512)
            _metadata_size(item.description, 2048)
            _metadata_size(item.mime_type, 128)
        if isinstance(item, types.EmbeddedResource):
            accepted = "resource_text" in allowed and isinstance(item.resource, types.TextResourceContents)
            _metadata_size(str(item.resource.uri), 8192)
            _metadata_size(item.resource.mime_type, 128)
        if not accepted:
            raise McpPluginError("mcp_result_content_unsupported", "MCP 结果含未启用的内容类型")
        content.append(item.model_dump(mode="json", by_alias=True, exclude_none=True))
    value: dict[str, object] = {"content": content}
    present = "structured_content" in result.model_fields_set
    if present:
        if not profile.result.allow_structured_content:
            raise McpPluginError("mcp_result_content_unsupported", "MCP 结构化结果未获准入")
        if protocol_version != "2026-07-28" and not isinstance(result.structured_content, dict):
            raise McpPluginError("mcp_result_invalid", "MCP 结果不符合协商版本的对象合同")
        value["structuredContent"] = result.structured_content
    if output_schema is not None:
        output_policy = validation_policy(output_schema, profile)
        if original_validation is not None:
            output_policy = output_policy.limited_by(original_validation)
        if not present or await schema_issues(dumps_canonical_json(output_schema),
                dumps_canonical_json(result.structured_content), output_policy):
            raise McpPluginError("mcp_result_invalid", "MCP 结构化结果不符合远端输出合同")
    if result_adapter is not None:
        if present:
            raise McpPluginError("mcp_result_adapter_unsupported", "MCP 内容适配不接受结构化传输结果")
        try:
            return result_adapter.adapt(content, remote_name=remote_name)
        except ValueError as error:
            raise McpPluginError("mcp_result_adapter_invalid", "MCP 结果不符合已登记业务适配合同") from error
    encoded = dumps_canonical_json(value)
    if len(encoded.encode("utf-8")) > PLUGIN_RESULT_MAX_BYTES:
        raise McpPluginError("mcp_result_too_large", "MCP 完整结果超过允许上限")
    return PluginResult("success", "MCP 外部工具调用完成", MCP_RESULT_CONTRACT, encoded,
        dumps_canonical_json({"content_count": len(content), "has_structured_content": present}))


def _metadata_size(value: str | None, maximum: int) -> None:
    """引用字段有独立长度边界，资源链接不会触发下载或替换完整结果预算。"""
    if value is not None and len(value.encode("utf-8")) > maximum:
        raise McpPluginError("mcp_result_metadata_invalid", "MCP 资源元数据超过允许长度")
