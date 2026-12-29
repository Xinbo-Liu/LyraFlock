"""原生多轮消息、工具及结果。具体模型协议和续接字段由适配器解释。"""

import json
from collections.abc import Iterator
from dataclasses import dataclass, field
from enum import StrEnum
from typing import Literal

from agent_contracts.foundation.strict_json import loads_strict_json


def read_json_object(value: str) -> dict[str, object]:
    """读取有限 JSON 对象并拒绝重复键，返回的新对象不会修改已保存消息。"""

    result = loads_strict_json(value)
    if not isinstance(result, dict):
        raise ValueError("工具 JSON 必须是对象")
    json.dumps(result, ensure_ascii=False, allow_nan=False).encode("utf-8")
    return result


class MessageRole(StrEnum):
    """保留模型轮次和工具返回之间的角色边界。"""

    SYSTEM = "system"
    USER = "user"
    ASSISTANT = "assistant"
    TOOL = "tool"


@dataclass(frozen=True, slots=True, kw_only=True)
class ToolCall:
    """一个已采用调用的稳定身份和参数。一轮可包含多个调用。"""

    call_ref: str
    tool_ref: str
    arguments_json: str = "{}"

    def __post_init__(self) -> None:
        """工具名称及调用身份必须有效，参数在采用时固定。"""
        if any(not isinstance(value, str) or not value.strip() for value in (self.call_ref, self.tool_ref)):
            raise ValueError("工具调用缺少身份或名称")
        read_json_object(self.arguments_json)


@dataclass(frozen=True, slots=True, kw_only=True)
class ToolDefinition:
    """模型可选择的工具及参数合同，实际权限继续由执行端裁定。"""

    tool_ref: str
    description: str
    parameters_json: str

    def __post_init__(self) -> None:
        """冻结参数 Schema，避免调用期间修改工具定义。"""
        if any(not isinstance(value, str) or not value.strip() for value in (self.tool_ref, self.description)):
            raise ValueError("工具定义缺少名称或说明")
        read_json_object(self.parameters_json)


@dataclass(frozen=True, slots=True, kw_only=True)
class ModelMessage:
    """一条可持久化消息。续接状态仅交回其模型适配器，不用于公开呈现。"""

    role: MessageRole
    content_text: str = ""
    tool_calls: tuple[ToolCall, ...] = ()
    tool_call_ref: str | None = None
    tool_ref: str | None = None
    continuation_state: str | None = field(default=None, repr=False)

    def __post_init__(self) -> None:
        """拒绝错配角色和重复调用，允许仅含工具调用的助手轮次。"""
        if not isinstance(self.role, MessageRole) or not isinstance(self.content_text, str):
            raise ValueError("模型消息角色或正文类型错误")
        self.content_text.encode("utf-8")
        if type(self.tool_calls) is not tuple or any(type(call) is not ToolCall for call in self.tool_calls):
            raise ValueError("模型消息工具调用必须为固定序列")
        if len({call.call_ref for call in self.tool_calls}) != len(self.tool_calls):
            raise ValueError("同一轮工具调用身份重复")
        if self.role is MessageRole.ASSISTANT:
            if self.tool_call_ref is not None or self.tool_ref is not None:
                raise ValueError("助手消息不能冒充工具返回")
            if not self.content_text.strip() and not self.tool_calls:
                raise ValueError("助手消息缺少正文或工具调用")
            if self.continuation_state is not None:
                read_json_object(self.continuation_state)
        elif self.role is MessageRole.TOOL:
            if self.tool_calls or self.continuation_state is not None:
                raise ValueError("工具返回不能发起新调用或持有模型续接状态")
            if any(not isinstance(value, str) or not value.strip()
                   for value in (self.tool_call_ref, self.tool_ref)):
                raise ValueError("工具返回必须绑定原调用身份和名称")
        elif (self.tool_calls or self.tool_call_ref is not None or self.tool_ref is not None
              or self.continuation_state is not None or not self.content_text.strip()):
            raise ValueError("系统或用户消息只能包含有效正文")


def model_message_groups(
    messages: tuple[ModelMessage, ...], *, pending_refs: frozenset[str] = frozenset(),
) -> tuple[tuple[int, ...], ...]:
    """按身份核对工具交换。只有执行计划的尾批可保留指定的未完成调用。"""
    pending: dict[str, str] = {}
    seen: set[str] = set()
    groups: list[tuple[int, ...]] = []
    start = 0
    for index, message in enumerate(messages):
        if pending and message.role is not MessageRole.TOOL:
            raise ValueError("新消息不能跨过尚未返回的工具批次")
        if message.role is MessageRole.TOOL:
            if message.tool_call_ref is None or message.tool_ref is None:
                raise ValueError("工具返回缺少原调用身份或名称")
            if pending.pop(message.tool_call_ref, None) != message.tool_ref:
                raise ValueError("工具返回与原调用身份或名称不匹配")
        for call in message.tool_calls:
            if call.call_ref in seen:
                raise ValueError("模型请求重复采用同一工具调用")
            pending[call.call_ref] = call.tool_ref
            seen.add(call.call_ref)
        if not pending:
            groups.append(tuple(range(start, index + 1)))
            start = index + 1
    if pending.keys() != pending_refs:
        raise ValueError("模型调用前必须收齐本轮工具返回")
    return tuple(groups)


@dataclass(frozen=True, slots=True, kw_only=True)
class ModelUsage:
    """模型实际报告的输入输出用量。缺失表示未报告。"""

    input_tokens: int | None = None
    output_tokens: int | None = None

    def __post_init__(self) -> None:
        """用量不得接受布尔值或负数。"""
        if any(value is not None and (type(value) is not int or value < 0)
               for value in (self.input_tokens, self.output_tokens)):
            raise ValueError("模型用量必须为非负整数或空值")


@dataclass(frozen=True, slots=True, kw_only=True)
class ModelTurn:
    """一次已完成模型调用的完整助手消息，保留批次和适配器续接状态。"""

    message: ModelMessage
    finish_reason: Literal["stop", "length_limit"] = "stop"
    usage: ModelUsage = field(default_factory=ModelUsage)

    def __post_init__(self) -> None:
        """只有助手消息和已知完成原因能进入执行 journal。"""
        if type(self.message) is not ModelMessage or self.message.role is not MessageRole.ASSISTANT:
            raise ValueError("模型轮次必须返回助手消息")
        if self.finish_reason not in {"stop", "length_limit"}:
            raise ValueError("模型轮次结束原因无效")
        if type(self.usage) is not ModelUsage:
            raise ValueError("模型轮次用量类型无效")


@dataclass(frozen=True, slots=True)
class HostToolObservation:
    """宿主观测以完整调用和结果进入模型上下文。观测可随任务保存，也可在单次请求时提供。"""

    tool_ref: str
    content_text: str
    after_user: bool = False

    def __post_init__(self) -> None:
        """观测必须具名且含可编码的正文，避免构造无效的工具结果。"""
        if type(self.after_user) is not bool:
            raise ValueError("宿主观测位置无效")
        if not isinstance(self.tool_ref, str) or not self.tool_ref.strip():
            raise ValueError("宿主观测缺少工具名称")
        if not isinstance(self.content_text, str) or not self.content_text.strip():
            raise ValueError("宿主观测缺少内容")
        self.content_text.encode("utf-8")

    def exchange(self, messages: tuple[ModelMessage, ...], *,
                 prefix: str = "host_observation") -> tuple[ModelMessage, ModelMessage]:
        """宿主观测与引擎反馈各自编号，同一输入重复构造时保持稳定。"""
        used = {call.call_ref for message in messages for call in message.tool_calls}
        index = 0
        while (reference := f"{prefix}_{index}") in used:
            index += 1
        call = ToolCall(call_ref=reference, tool_ref=self.tool_ref)
        return (
            ModelMessage(role=MessageRole.ASSISTANT, tool_calls=(call,)),
            ModelMessage(role=MessageRole.TOOL, content_text=self.content_text,
                         tool_call_ref=reference, tool_ref=self.tool_ref),
        )


def native_request_fields(fields: list[tuple[str, object]]) -> dict[str, object]:
    """供 asdict 编码请求及其外层回执。无宿主观测时沿用原始记录形状和摘要。"""
    return {name: value for name, value in fields if not (
        name == "host_observation" and value is None or name == "after_user" and value is False
    )}


@dataclass(frozen=True, slots=True, kw_only=True)
class ModelRequest:
    """模型端口接收的完整多轮输入。输入容量由模型网关和协议适配器检查。"""

    trace_id: str
    messages: tuple[ModelMessage, ...]
    tools: tuple[ToolDefinition, ...] = ()
    max_input_bytes: int = 262144
    host_observation: HostToolObservation | None = field(default=None, repr=False)

    def __post_init__(self) -> None:
        """检查当前输入中的调用与返回关联，防止恢复后拼接错误批次。"""
        if not self.trace_id or not self.messages or type(self.max_input_bytes) is not int or self.max_input_bytes <= 0:
            raise ValueError("模型请求缺少身份、消息或有效容量")
        if type(self.messages) is not tuple or any(type(message) is not ModelMessage for message in self.messages):
            raise ValueError("模型请求消息必须为固定序列")
        if type(self.tools) is not tuple or any(type(tool) is not ToolDefinition for tool in self.tools):
            raise ValueError("模型请求工具定义必须为固定序列")
        if self.host_observation is not None and type(self.host_observation) is not HostToolObservation:
            raise ValueError("宿主观测类型无效")
        model_message_groups(self.messages)
        if len({tool.tool_ref for tool in self.tools}) != len(self.tools):
            raise ValueError("模型请求工具名称重复")

    def provider_messages(self) -> Iterator[ModelMessage]:
        """通用观测默认置尾。请求上下文随最后一条用户消息投递，不拆开工具批次及其回执。"""
        observation = self.host_observation
        if observation is None:
            yield from self.messages
            return
        anchor = len(self.messages)
        if observation.after_user:
            anchor = next((i + 1 for i in range(len(self.messages) - 1, -1, -1)
                           if self.messages[i].role is MessageRole.USER), anchor)
        yield from self.messages[:anchor]
        yield from observation.exchange(self.messages)
        yield from self.messages[anchor:]


@dataclass(frozen=True, slots=True, kw_only=True)
class StructuredModelRequest(ModelRequest):
    """用本轮批准的对象 Schema 约束一次正文生成，保留原消息及已完成的工具交换。"""

    response_schema_json: str

    def __post_init__(self) -> None:
        """结构化正文和新工具调用互斥，普通请求继续使用原持久形状。"""
        ModelRequest.__post_init__(self)
        if self.tools or read_json_object(self.response_schema_json).get("type") != "object":
            raise ValueError("结构化正文须单独生成并使用对象 Schema")


@dataclass(frozen=True, slots=True)
class ModelInputCapacity:
    """同一生成模板实测的 Token 容量。不包含输入正文或模型私有状态。"""

    input_tokens: int
    output_tokens: int
    context_tokens: int

    def __post_init__(self) -> None:
        """容量字段必须是实际正整数，不能用估算值或布尔值代替。"""
        if any(type(value) is not int or value < 1 for value in (
            self.input_tokens, self.output_tokens, self.context_tokens,
        )):
            raise ValueError("model_input_capacity_invalid")
