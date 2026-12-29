"""真实分片在终帧之前交付、私有字段隔离和 NDJSON 边界。"""

import asyncio
import json
from collections.abc import AsyncIterator

import pytest

from agent_contracts.foundation.strict_json import dumps_canonical_json
from agent_contracts.runtime.model_output import bind_model_content
from model_gateway.providers.ollama_stream import OllamaStreamError, OllamaTurnStream
from model_gateway.providers.ollama_tools import native_turn
from safe_upstream._ndjson import EmptyStreamError, read_objects


def test_incremental_utf8_body_precedes_terminal_and_private_fields_stay_private() -> None:
    """上游在收到下游首段确认前不会产出终帧，整包伪流式会直接卡住此用例。"""
    async def scenario() -> None:
        received, seen = [], asyncio.Event()
        arguments = {"词": "完整参数", "count": 3}
        records = [
            {"model": "model", "message": {"role": "assistant", "thinking": "私有分析", "content": "中文首段"},
             "done": False},
            {"model": "model", "message": {"role": "assistant", "content": "后段",
             "tool_calls": [{"function": {"index": 0, "name": "lookup", "arguments": arguments}}]},
             "done": False},
            {"model": "model", "message": {"role": "assistant", "content": ""}, "done": True,
             "done_reason": "stop", "eval_count": 8},
        ]
        async def chunks() -> AsyncIterator[bytes]:
            encoded = (json.dumps(records[0], ensure_ascii=False) + "\n").encode()
            for byte in encoded:
                yield bytes([byte])
            await asyncio.wait_for(seen.wait(), 1)
            # 同块多条记录、空 CRLF 行及无末尾换行仍按原顺序交付。
            yield b"\n \r\n" + b"\n".join(
                json.dumps(record, ensure_ascii=False).encode() for record in records[1:])

        stream = OllamaTurnStream("model")
        async def receive(text: str) -> None:
            assert stream.terminal is None
            received.append(text)
            seen.set()

        with bind_model_content(receive):
            await read_objects(chunks(), maximum=4096, decode=json.loads, receive=stream.receive)
        assert received == ["中文首段", "后段"]
        final = stream.response()
        message = final["message"]
        assert isinstance(message, dict)
        assert message["content"] == "中文首段后段"
        assert message["thinking"] == "私有分析"
        assert message["tool_calls"][0]["function"]["arguments"] == arguments
        assert native_turn(final).message.tool_calls[0].arguments_json == dumps_canonical_json(arguments)
        assert final["eval_count"] == 8
    asyncio.run(scenario())


@pytest.mark.parametrize("chunks,maximum,error", [
    ([b"{invalid}\n"], 100, json.JSONDecodeError),
    ([b"\xff\n"], 100, UnicodeDecodeError),
    ([b" "], 100, EmptyStreamError),
    ([b'{"message":"too big"}'], 5, OverflowError),
])
def test_ndjson_rejects_malformed_empty_or_oversized(chunks: list[bytes], maximum: int, error: type[Exception]) -> None:
    async def scenario() -> None:
        async def source() -> AsyncIterator[bytes]:
            for chunk in chunks:
                yield chunk
        async def receive(value: object) -> None:
            raise AssertionError("坏记录不能交付")
        with pytest.raises(error):
            await read_objects(source(), maximum=maximum, decode=json.loads, receive=receive)
    asyncio.run(scenario())


def test_missing_terminal_and_duplicate_tool_call_fail_closed() -> None:
    async def scenario() -> None:
        stream = OllamaTurnStream("model")
        call = {"function": {"index": 0, "name": "lookup", "arguments": {}}}
        await stream.receive({"model": "model", "message": {"role": "assistant", "tool_calls": [call]},
                              "done": False})
        with pytest.raises(OllamaStreamError, match="terminal_missing"):
            stream.response()
        with pytest.raises(OllamaStreamError, match="identity_invalid"):
            await stream.receive({"model": "model", "message": {"role": "assistant", "tool_calls": [call]},
                                  "done": True})
    asyncio.run(scenario())
