"""MCP 目录绑定、完整结果与运行配置的严格边界。"""

import json
import sys
from dataclasses import replace

import pytest
from jsonschema import Draft202012Validator
from mcp import types

from agent_contracts.foundation.strict_json import dumps_canonical_json
from app.infrastructure.plugins.mcp import McpPluginError, McpPluginProvider
from app.infrastructure.plugins.mcp.contracts import tool_contribution, tool_result
from app.infrastructure.plugins.mcp.profile import parse_mcp_profile
from app.infrastructure.plugins.mcp.protocol import MODERN_VERSION
from tests.mcp_test_support import mcp_configuration


@pytest.mark.anyio
@pytest.mark.parametrize("structured", [None, [1, 2], "text", 7, True])
async def test_mcp_result_preserves_any_json_structured_value(structured: object) -> None:
    """结构化结果不是只允许 object，显式 null 也不能当作字段缺失。"""
    profile = parse_mcp_profile(mcp_configuration())
    result = await tool_result(types.CallToolResult(content=[types.TextContent(type="text", text="完整文本")],
        structured_content=structured), profile, None, MODERN_VERSION)
    assert result.value_json is not None
    assert json.loads(result.value_json) == {"content": [{"type": "text", "text": "完整文本"}],
                                           "structuredContent": structured}


@pytest.mark.anyio
async def test_mcp_result_rejects_unsupported_content_instead_of_dropping() -> None:
    """任何不支持的内容块都会使当前调用明确失败，不能返回不完整成功结果。"""
    profile = parse_mcp_profile(mcp_configuration())
    with pytest.raises(McpPluginError, match="未启用的内容类型"):
        await tool_result(types.CallToolResult(content=[
            types.ImageContent(type="image", data="AA==", mime_type="image/png")]), profile, None, MODERN_VERSION)


@pytest.mark.platform_linux
@pytest.mark.skipif(sys.platform != "linux", reason="远端输出 Schema 编译使用 Linux 隔离服务")
@pytest.mark.anyio
@pytest.mark.parametrize("output", [
    {"$defs": {"value": {"type": "integer"}}, "type": "array", "items": {"$ref": "#/$defs/value"}},
    {"$defs": {"value": {"type": "string"}}, "const": {"$ref": "#/$defs/value"}},
])
async def test_output_schema_has_its_own_binding_and_host_envelope(output: dict[str, object]) -> None:
    """远端输出只参与绑定；宿主外壳不搬移引用或再次执行外部 Schema。"""
    configuration = mcp_configuration(tools={"read": "internal.read"})
    profile = parse_mcp_profile(configuration)
    original = dumps_canonical_json(output)
    contribution = await tool_contribution(configuration, profile, remote_name="read",
        description="读取引用记录", input_schema={"type": "object"}, output_schema=output,
        protocol_version=MODERN_VERSION)
    assert contribution.spec.parameter_validation.mode == "isolated"
    assert contribution.spec.parameter_validation.timeout_ms == 500
    assert json.loads(contribution.result_schema_json)["properties"]["structuredContent"] == {}
    validator = Draft202012Validator(json.loads(contribution.result_schema_json))
    assert validator.is_valid({"content": [], "structuredContent": None})
    assert not validator.is_valid({"content": []})
    replacement = await tool_contribution(configuration, profile, remote_name="read",
        description="读取引用记录", input_schema={"type": "object"}, output_schema={"type": "null"},
        protocol_version=MODERN_VERSION)
    assert replacement.result_schema_json == contribution.result_schema_json
    assert replacement.binding_identity != contribution.binding_identity
    assert dumps_canonical_json(output) == original


@pytest.mark.anyio
async def test_mcp_schema_keeps_literal_keywords_in_annotations_and_property_names() -> None:
    """字段名及默认值、示例里的协议同名键不参与 Schema 引用或扩展检查。"""
    value = {"$ref": "https://example.invalid/data", "$id": "record", "$dynamicRef": "literal",
             "x-mcp-header": "ordinary data"}
    schema: dict[str, object] = {
        "type": "object", "properties": {name: {"type": "string"} for name in value},
        "default": value, "examples": [value], "const": value,
    }
    configuration = mcp_configuration(tools={"read": "internal.read"})
    profile = parse_mcp_profile(configuration)
    contribution = await tool_contribution(configuration, profile, remote_name="read",
        description="读取同名业务字段", input_schema=schema, output_schema=None, protocol_version=MODERN_VERSION)
    assert json.loads(contribution.spec.parameters_json) == schema


def test_mcp_runtime_rejects_flat_configuration_before_reading_credentials() -> None:
    """运行入口只接受部署准入与实例策略编译出的完整配置，非法形状不能读取凭据。"""
    configuration = replace(mcp_configuration(), configuration_json=dumps_canonical_json({
        "endpoint": "http://10.20.0.8/mcp", "allowed_hosts": ["10.20.0.8"],
        "allowed_ip_cidrs": ["10.20.0.8/32"], "authentication_subject": "fixture-reader",
        "binding_identity": "fixture-account", "tools": {
            "read": {"authorization_ref": "internal.read", "required_scopes": ["ai.conversations.write"]}},
    }))
    with pytest.raises(McpPluginError) as failure:
        McpPluginProvider(lambda _: pytest.fail("配置校验不能读取凭据")).validate(configuration)
    assert failure.value.code == "mcp_configuration_invalid"
