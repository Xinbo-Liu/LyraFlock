"""组装 vLLM Chat SSE 的完整助手轮次，隔离私有推理和分片工具参数。"""

from dataclasses import dataclass, field

from agent_contracts.foundation.strict_json import dumps_canonical_json, loads_strict_json
from agent_contracts.runtime.model import ModelResponseIssue
from agent_contracts.runtime.model_output import emit_model_content, emit_model_stream_event
from agent_contracts.runtime.native_model import (
    MessageRole,
    ModelMessage,
    ModelTurn,
    ModelUsage,
    ToolCall,
    read_json_object,
)
from safe_upstream import SafeUpstreamSseEvent


class VllmStreamError(ValueError):
    """服务端协议无效；不把业务正文接收端的异常改成协议错误。"""

    def __init__(self, issue: ModelResponseIssue) -> None:
        self.issue = issue
        super().__init__(issue.value)


@dataclass(slots=True)
class _ToolFragments:
    """一个工具索引的身份和参数片段，完成前不得派发。"""

    identifier: str = ""
    name: str = ""
    arguments: list[str] = field(default_factory=list)


class VllmTurnStream:
    """只允许单个 assistant choice，完成原因、usage 和 [DONE] 必须完整且一致。"""

    def __init__(self, model_id: str, *, expected_input_tokens: int | None = None,
                 allowed_tools: frozenset[str] | None = None) -> None:
        """每次调用独占聚合状态；可核对生成服务与 tokenize 的真实输入计数。"""
        self.model_id = model_id
        self.expected_input_tokens = expected_input_tokens
        self.allowed_tools = allowed_tools
        self.identifier: str | None = None
        self.content: list[str] = []
        self.reasoning: list[str] = []
        self.reasoning_field: str | None = None
        self.calls: dict[int, _ToolFragments] = {}
        self.finish_reason: str | None = None
        self.usage: ModelUsage | None = None
        self.reasoning_tokens: int | None = None
        self._reasoning_usage_invalid = False
        self.done = False
        self.assistant_seen = False

    async def receive(self, event: SafeUpstreamSseEvent) -> None:
        """严格解析每个数据事件，只向已绑定接收端立即交付普通正文。"""
        if self.done or event.event != "message":
            raise VllmStreamError(ModelResponseIssue.ENVELOPE)
        if event.data == "[DONE]":
            self.done = True
            return
        try:
            value = loads_strict_json(event.data)
        except ValueError as error:
            raise VllmStreamError(ModelResponseIssue.ENVELOPE) from error
        if not isinstance(value, dict) or value.get("object") != "chat.completion.chunk" or "error" in value:
            raise VllmStreamError(ModelResponseIssue.ENVELOPE)
        if value.get("model") != self.model_id:
            raise VllmStreamError(ModelResponseIssue.IDENTITY)
        identifier = value.get("id")
        if not isinstance(identifier, str) or not identifier or (self.identifier is not None
                                                               and identifier != self.identifier):
            raise VllmStreamError(ModelResponseIssue.IDENTITY)
        self.identifier = identifier
        choices = value.get("choices")
        if not isinstance(choices, list) or len(choices) > 1:
            raise VllmStreamError(ModelResponseIssue.ENVELOPE)
        usage = value.get("usage")
        if usage is not None:
            if (self.finish_reason is None and not (choices and isinstance(choices[0], dict)
                                                    and choices[0].get("finish_reason") is not None)):
                raise VllmStreamError(ModelResponseIssue.USAGE)
            self._usage(usage)
        if not choices:
            if self.finish_reason is None or usage is None:
                raise VllmStreamError(ModelResponseIssue.USAGE)
            return
        choice = choices[0]
        if (self.finish_reason is not None or not isinstance(choice, dict)
                or type(choice.get("index")) is not int or choice["index"] != 0):
            raise VllmStreamError(ModelResponseIssue.ENVELOPE)
        delta = choice.get("delta")
        if not isinstance(delta, dict) or delta.get("role", "assistant") != "assistant":
            raise VllmStreamError(ModelResponseIssue.DELTA)
        if delta.get("role") == "assistant":
            self.assistant_seen = True
        if delta.get("refusal") is not None or delta.get("function_call") is not None:
            raise VllmStreamError(ModelResponseIssue.DELTA)
        content = delta.get("content")
        if content is not None and not isinstance(content, str):
            raise VllmStreamError(ModelResponseIssue.DELTA)
        generated = bool(content)
        for key in ("reasoning", "reasoning_content"):
            reasoning = delta.get(key)
            if reasoning is not None:
                if (not isinstance(reasoning, str)
                        or self.reasoning_field is not None and self.reasoning_field != key):
                    raise VllmStreamError(ModelResponseIssue.DELTA)
                self.reasoning_field = key
                self.reasoning.append(reasoning)
                generated |= bool(reasoning)
        generated |= self._tools(delta.get("tool_calls"))
        finish = choice.get("finish_reason")
        if finish is not None:
            if finish not in ("stop", "tool_calls", "length"):
                raise VllmStreamError(ModelResponseIssue.FINISH)
            self.finish_reason = finish
        if generated:
            emit_model_stream_event("generation")
        if content:
            self.content.append(content)
            await emit_model_content(content)

    def _usage(self, value: object) -> None:
        """核对核心整数用量；可选推理分项仅供观测，不以估算补齐缺失值。"""
        if not isinstance(value, dict):
            raise VllmStreamError(ModelResponseIssue.USAGE)
        prompt, completion, total = (value.get(key) for key in ("prompt_tokens", "completion_tokens", "total_tokens"))
        if (type(prompt) is not int or type(completion) is not int or type(total) is not int
                or prompt < 0 or completion < 0 or total != prompt + completion):
            raise VllmStreamError(ModelResponseIssue.USAGE)
        if self.expected_input_tokens is not None and prompt != self.expected_input_tokens:
            raise VllmStreamError(ModelResponseIssue.USAGE)
        usage = ModelUsage(input_tokens=prompt, output_tokens=completion)
        if self.usage is not None and self.usage != usage:
            raise VllmStreamError(ModelResponseIssue.USAGE)
        self.usage = usage
        details = value.get("completion_tokens_details")
        if details is not None:
            reasoning = details.get("reasoning_tokens") if isinstance(details, dict) else None
            if (not isinstance(details, dict) or reasoning is not None and (
                    type(reasoning) is not int or not 0 <= reasoning <= completion
                    or self.reasoning_tokens is not None and self.reasoning_tokens != reasoning)):
                # 可选分项不参与业务采用或预算裁决；畸形、矛盾回执只使该观测保持未知。
                self._reasoning_usage_invalid = True
            elif reasoning is not None:
                self.reasoning_tokens = reasoning
        emit_model_stream_event("input_token_count", prompt)
        emit_model_stream_event("output_token_count", completion)
        if self._reasoning_usage_invalid:
            self.reasoning_tokens = None
            emit_model_stream_event("reasoning_token_count", None)
        elif self.reasoning_tokens is not None:
            emit_model_stream_event("reasoning_token_count", self.reasoning_tokens)

    def _tools(self, values: object) -> bool:
        """聚合名称和参数并报告是否有生成内容；调用 ID 是首次分片的原子身份，禁止重赋值。"""
        if values is None:
            return False
        if not isinstance(values, list):
            raise VllmStreamError(ModelResponseIssue.TOOL_CALL)
        generated = False
        for value in values:
            if (not isinstance(value, dict) or type(value.get("index")) is not int
                    or value["index"] < 0 or value.get("type", "function") != "function"):
                raise VllmStreamError(ModelResponseIssue.TOOL_CALL)
            call = self.calls.setdefault(value["index"], _ToolFragments())
            function = value.get("function", {})
            if not isinstance(function, dict):
                raise VllmStreamError(ModelResponseIssue.TOOL_CALL)
            for key, candidate in (("identifier", value.get("id")), ("name", function.get("name"))):
                if candidate is not None:
                    current = getattr(call, key)
                    if (not isinstance(candidate, str) or len(current + candidate) > 256
                            or key == "identifier" and bool(current)
                            or any(ord(character) < 33 for character in candidate)):
                        raise VllmStreamError(ModelResponseIssue.TOOL_CALL)
                    setattr(call, key, current + candidate)
                    generated |= key == "name" and bool(candidate)
            arguments = function.get("arguments")
            if arguments is not None:
                if not isinstance(arguments, str):
                    raise VllmStreamError(ModelResponseIssue.TOOL_CALL)
                call.arguments.append(arguments)
                generated |= bool(arguments)
        return generated

    def turn(self) -> ModelTurn:
        """终态完整后才构造工具调用；缺失、重复或截断的工具参数不会被采用。"""
        if not self.done:
            raise VllmStreamError(ModelResponseIssue.INCOMPLETE)
        if not self.assistant_seen:
            raise VllmStreamError(ModelResponseIssue.DELTA)
        if self.finish_reason is None or (self.finish_reason == "tool_calls") != bool(self.calls):
            raise VllmStreamError(ModelResponseIssue.FINISH)
        if self.usage is None:
            raise VllmStreamError(ModelResponseIssue.USAGE)
        if set(self.calls) != set(range(len(self.calls))):
            raise VllmStreamError(ModelResponseIssue.TOOL_CALL)
        if (self.allowed_tools is not None
                and any(call.name not in self.allowed_tools for call in self.calls.values())):
            raise VllmStreamError(ModelResponseIssue.UNREQUESTED_TOOL)
        content = "".join(self.content)
        if not self.calls and not content.strip():
            raise VllmStreamError(ModelResponseIssue.EMPTY)
        try:
            calls = tuple(ToolCall(call_ref=call.identifier, tool_ref=call.name,
                                  arguments_json=dumps_canonical_json(read_json_object("".join(call.arguments))))
                          for _, call in sorted(self.calls.items()))
            continuation = None if self.reasoning_field is None else dumps_canonical_json({
                "adapter_ref": "vllm_chat_http_v1", self.reasoning_field: "".join(self.reasoning)})
            return ModelTurn(message=ModelMessage(role=MessageRole.ASSISTANT,
                content_text=content, tool_calls=calls, continuation_state=continuation),
                finish_reason="length_limit" if self.finish_reason == "length" else "stop", usage=self.usage)
        except (TypeError, ValueError) as error:
            raise VllmStreamError(ModelResponseIssue.TOOL_CALL if self.calls else ModelResponseIssue.TURN) from error
