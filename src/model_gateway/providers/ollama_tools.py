"""Ollama 原生工具协议映射；工具身份和私有 thinking 只在适配器解释。"""

import json
from collections.abc import Mapping
from uuid import uuid4

from agent_contracts.foundation.strict_json import dumps_canonical_json
from agent_contracts.runtime.native_model import (
    MessageRole,
    ModelRequest,
    ModelTurn,
    ModelUsage,
    ToolCall,
    ToolDefinition,
    read_json_object,
)
from agent_contracts.runtime.tool_catalog import ToolCatalogError


def native_messages(request: ModelRequest) -> list[dict[str, object]]:
    """按官方协议保留全部 assistant 调用和 tool_name 结果，不合并或扁平化角色。"""
    messages: list[dict[str, object]] = []
    for message in request.provider_messages():
        item: dict[str, object] = {"role": message.role.value, "content": message.content_text}
        if message.tool_calls:
            item["tool_calls"] = [{"type": "function", "function": {
                "index": index, "name": call.tool_ref, "arguments": read_json_object(call.arguments_json)}}
                for index, call in enumerate(message.tool_calls)]
        if message.role is MessageRole.TOOL:
            item["tool_name"] = message.tool_ref
        if message.continuation_state is not None:
            continuation = read_json_object(message.continuation_state)
            if set(continuation) != {"thinking"} or not isinstance(continuation["thinking"], str):
                raise ValueError("ollama_continuation_invalid")
            item["thinking"] = continuation["thinking"]
        messages.append(item)
    return messages


def native_tools(request: ModelRequest) -> list[dict[str, object]]:
    """只把中立函数定义映射成 Ollama 结构，工具业务实现留在所属领域。"""
    return [native_tool_definition(tool) for tool in request.tools]


def native_tool_definition(tool: ToolDefinition) -> dict[str, object]:
    """模型请求与发布预检使用同一函数定义，不改写原参数 Schema。"""
    return {"type": "function", "function": {"name": tool.tool_ref, "description": tool.description,
            "parameters": read_json_object(tool.parameters_json)}}


def external_tool_definition(tool: ToolDefinition) -> dict[str, object]:
    """只接受 Ollama 原生类型能够完整表达的外部合同，避免服务解码时静默丢字段。"""
    # https://github.com/ollama/ollama/blob/v0.32.15/api/types.go
    # ToolFunctionParameters 与 ToolProperty 分别解析根和属性；items/$defs/enum 按任意 JSON 读取。
    parameters = read_json_object(tool.parameters_json)
    root_keys = {"type", "$defs", "items", "required", "properties"}
    property_keys = {"anyOf", "type", "items", "description", "enum", "properties", "required"}
    pending: list[tuple[object, bool]] = [(parameters, True)]
    while pending:
        node, root = pending.pop()
        # 原生 enum 切片使用 omitempty；空枚举是拒绝全部值的有效约束，不能被省略。
        if (not isinstance(node, dict) or node.keys() - (root_keys if root else property_keys)
                or node.get("enum") == []
                or root and (node.get("type") != "object" or not isinstance(node.get("properties"), dict))):
            raise ToolCatalogError(tool.tool_ref, "model_tool_schema_unsupported",
                                   "模型协议不能完整表示工具参数 Schema")
        properties = node.get("properties", {})
        variants = node.get("anyOf", [])
        if not isinstance(properties, dict) or not isinstance(variants, list):
            raise ToolCatalogError(tool.tool_ref, "model_tool_schema_unsupported",
                                   "模型协议不能完整表示工具参数 Schema")
        pending.extend((value, False) for value in properties.values())
        pending.extend((value, False) for value in variants)
    # 原生 API 的任意 JSON 数值经 float64 解析，超出安全整数范围不能保证约束值不变。
    values: list[object] = [parameters]
    while values:
        value = values.pop()
        if type(value) is int and abs(value) > 2**53 - 1:
            raise ToolCatalogError(tool.tool_ref, "model_tool_schema_unsupported",
                                   "模型协议不能完整表示工具参数 Schema")
        if isinstance(value, dict):
            values.extend(value.values())
        elif isinstance(value, list):
            values.extend(value)
    return native_tool_definition(tool)


class OllamaEmptyResponse(ValueError):
    """终帧有效，工具列表和对外可见的正文都为空。"""


def native_turn(response: Mapping[str, object]) -> ModelTurn:
    """生成稳定内部调用引用，保留适配器私有续接信息和实际 token 用量。"""
    from agent_contracts.runtime.native_model import ModelMessage

    message = response.get("message")
    if not isinstance(message, dict) or message.get("role") != "assistant":
        raise ValueError("ollama_message_invalid")
    content, thinking = message.get("content", ""), message.get("thinking")
    if not isinstance(content, str) or (thinking is not None and not isinstance(thinking, str)):
        raise ValueError("ollama_message_text_invalid")
    raw_calls = message.get("tool_calls", [])
    if not isinstance(raw_calls, list):
        raise ValueError("ollama_tool_calls_invalid")
    calls: list[ToolCall] = []
    for raw in raw_calls:
        if not isinstance(raw, dict) or not isinstance(raw.get("function"), dict):
            raise ValueError("ollama_tool_call_invalid")
        function = raw["function"]
        name, arguments = function.get("name"), function.get("arguments")
        if not isinstance(name, str) or not isinstance(arguments, dict):
            raise ValueError("ollama_tool_arguments_invalid")
        calls.append(ToolCall(call_ref="call_" + uuid4().hex, tool_ref=name,
            arguments_json=dumps_canonical_json(arguments)))
    reason = response.get("done_reason")
    if reason not in {"stop", "length"}:
        raise ValueError("ollama_finish_reason_invalid")
    if not calls and not content.strip():
        raise OllamaEmptyResponse("ollama_response_empty")
    return ModelTurn(message=ModelMessage(role=MessageRole.ASSISTANT, content_text=content, tool_calls=tuple(calls),
        continuation_state=None if thinking is None else json.dumps({"thinking": thinking}, ensure_ascii=False)),
        finish_reason="stop" if reason == "stop" else "length_limit",
        usage=native_usage(response) or ModelUsage())


def native_usage(response: Mapping[str, object]) -> ModelUsage | None:
    """输入和输出用量取自同一终帧，与正文能否采用分别核验。"""
    prompt, output = (_token_count(response.get(field)) for field in ("prompt_eval_count", "eval_count"))
    return None if prompt is None and output is None else ModelUsage(input_tokens=prompt, output_tokens=output)


def _token_count(value: object) -> int | None:
    """缺少统计使用 None，不把未知用量视为零。"""
    if value is None:
        return None
    if type(value) is not int or value < 0:
        raise ValueError("ollama_usage_invalid")
    return value
