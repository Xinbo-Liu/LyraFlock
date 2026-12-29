"""运行时和宿主共享同一套中立合同，包含消息类型和调用上下文。"""

from agent_contracts.runtime.native_model import (
    HostToolObservation,
    MessageRole,
    ModelInputCapacity,
    ModelMessage,
    ModelRequest,
    ModelTurn,
    ModelUsage,
    StructuredModelRequest,
    ToolCall,
    ToolDefinition,
    model_message_groups,
    native_request_fields,
    read_json_object,
)

__all__ = [
    "HostToolObservation",
    "MessageRole",
    "ModelInputCapacity",
    "ModelMessage",
    "ModelRequest",
    "ModelTurn",
    "ModelUsage",
    "StructuredModelRequest",
    "ToolCall",
    "ToolDefinition",
    "model_message_groups",
    "native_request_fields",
    "read_json_object",
]
