"""组装 Ollama 原生分片；正文接收端只取得 content，完整轮次交回执行器。"""

from agent_contracts.runtime.model_output import emit_model_content, emit_model_stream_event


class OllamaStreamError(ValueError):
    """提供方分片协议无效；不混淆业务接收端的取消或授权失败。"""


class OllamaTurnStream:
    """校验模型身份及终态；thinking 保留于私有轮次，完整工具调用交执行器调度。"""

    def __init__(self, model_id: str) -> None:
        """本对象只属于一次已派发请求，不能跨请求复用内容或调用序号。"""
        self.model_id = model_id
        self.content: list[str] = []
        self.thinking: list[str] = []
        self.calls: list[object] = []
        self.indices: set[int] = set()
        self.terminal: dict[str, object] | None = None

    async def receive(self, chunk: dict[str, object]) -> None:
        """记录到达时立即交付正文，不把完整 tool arguments 当作文本分片。"""
        if (self.terminal is not None or chunk.get("model") != self.model_id
                or type(chunk.get("done")) is not bool or chunk.get("error") or "response" in chunk):
            raise OllamaStreamError("ollama_stream_envelope_invalid")
        message = chunk.get("message")
        if not isinstance(message, dict) or message.get("role") != "assistant":
            raise OllamaStreamError("ollama_stream_message_invalid")
        content, thinking = message.get("content", ""), message.get("thinking", "")
        calls = message.get("tool_calls", [])
        if not isinstance(content, str) or not isinstance(thinking, str) or not isinstance(calls, list):
            raise OllamaStreamError("ollama_stream_fields_invalid")
        generated = bool(content or thinking)
        for call in calls:
            if not isinstance(call, dict) or not isinstance(call.get("function"), dict):
                raise OllamaStreamError("ollama_stream_tool_invalid")
            function = call["function"]
            index = function.get("index", len(self.calls))
            if (type(index) is not int or index < 0 or index in self.indices
                    or not isinstance(function.get("name"), str)
                    or not isinstance(function.get("arguments"), dict)):
                raise OllamaStreamError("ollama_stream_tool_identity_invalid")
            self.indices.add(index)
            self.calls.append(call)
            generated |= bool(function["name"] or function["arguments"])
        if content:
            self.content.append(content)
        if thinking:
            self.thinking.append(thinking)
        if chunk["done"]:
            self.terminal = chunk
        if generated:
            emit_model_stream_event("generation")
        if content:
            await emit_model_content(content)

    def response(self) -> dict[str, object]:
        """缺少明确结束帧不得采用部分答案；用量只取结束帧的真实报告。"""
        if self.terminal is None:
            raise OllamaStreamError("ollama_stream_terminal_missing")
        return {**self.terminal, "message": {
            "role": "assistant", "content": "".join(self.content),
            "thinking": "".join(self.thinking), "tool_calls": self.calls,
        }}
