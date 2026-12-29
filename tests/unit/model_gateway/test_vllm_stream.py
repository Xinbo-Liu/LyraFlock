"""vLLM 流终态、严格 JSON 和工具身份不能因分片而失去验证。"""

import asyncio
import json

import pytest

from agent_contracts.runtime.model_output import bind_model_content, observe_model_stream
from model_gateway.providers.vllm_stream import VllmStreamError, VllmTurnStream
from safe_upstream import SafeUpstreamSseEvent


def _event(delta: dict[str, object], finish: str | None = None, **extra: object) -> SafeUpstreamSseEvent:
    """构造一个真实单 choice 增量事件。"""
    return SafeUpstreamSseEvent(json.dumps({"id": "chat_one", "object": "chat.completion.chunk", "model": "unit",
        "choices": [{"index": 0, "delta": delta, "finish_reason": finish}], **extra}))


@pytest.mark.parametrize("variant", ["no-done", "no-usage", "no-finish", "usage-mismatch", "duplicate-json",
    "invalid-args", "duplicate-id", "length-tool", "after-done", "foreign-model", "changed-id",
    "multiple-choice", "tool-id-conflict", "tool-name-conflict", "mixed-reasoning", "premature-usage"])
def test_invalid_terminal_or_tool_data_fail_closed(variant: str) -> None:
    """任何未完整证明的终态或工具参数都不能构造可派发 ModelTurn。"""
    async def scenario() -> None:
        stream = VllmTurnStream("unit", expected_input_tokens=10, allowed_tools=frozenset({"lookup"}))
        first = _event({"role": "assistant", "content": "答复"})
        await stream.receive(first)
        with pytest.raises(VllmStreamError):
            if variant == "duplicate-json":
                await stream.receive(SafeUpstreamSseEvent('{"choices":[],"choices":[]}'))
            if variant == "foreign-model":
                await stream.receive(_event({}, model="other"))
            if variant == "changed-id":
                await stream.receive(_event({}, id="other"))
            if variant == "multiple-choice":
                await stream.receive(_event({}, choices=[{"index": 0}, {"index": 1}]))
            if variant == "mixed-reasoning":
                await stream.receive(_event({"reasoning": "私有", "reasoning_content": "不得合并"}))
            if variant == "premature-usage":
                await stream.receive(_event({}, usage={"prompt_tokens": 10, "completion_tokens": 2,
                                                      "total_tokens": 12}))
            if variant in {"tool-id-conflict", "tool-name-conflict"}:
                await stream.receive(_event({"tool_calls": [{"index": 0, "id": "call_a",
                    "function": {"name": "lookup", "arguments": "{}"}}]}))
                await stream.receive(_event({"tool_calls": [{"index": 0,
                    **({"id": "call_changed"} if variant == "tool-id-conflict"
                       else {"function": {"name": "other"}})}]}))
            if variant in {"invalid-args", "duplicate-id", "length-tool"}:
                arguments = '{"x":1,"x":2}' if variant == "invalid-args" else '{}'
                calls = [{"index": 0, "id": "call_a", "function": {"name": "lookup", "arguments": arguments}}]
                if variant == "duplicate-id":
                    calls.append({"index": 1, "id": "call_a", "function": {"name": "lookup", "arguments": "{}"}})
                await stream.receive(_event({"tool_calls": calls}))
            if variant != "no-finish":
                finish = "length" if variant == "length-tool" else (
                    "tool_calls" if variant in {"invalid-args", "duplicate-id", "tool-name-conflict"} else "stop")
                await stream.receive(_event({}, finish))
            if variant != "no-usage":
                count = 9 if variant == "usage-mismatch" else 10
                await stream.receive(SafeUpstreamSseEvent(json.dumps({"id": "chat_one", "model": "unit",
                    "object": "chat.completion.chunk", "choices": [],
                    "usage": {"prompt_tokens": count, "completion_tokens": 2, "total_tokens": count + 2}})))
            if variant != "no-done":
                await stream.receive(SafeUpstreamSseEvent("[DONE]"))
            if variant == "after-done":
                await stream.receive(SafeUpstreamSseEvent("[DONE]"))
            stream.turn()
    asyncio.run(scenario())


def test_length_text_is_valid_but_still_requires_usage_and_done() -> None:
    """正文截断保留 length_limit，让上层既有修复逻辑裁决；不伪装自然完成。"""
    async def scenario() -> None:
        stream = VllmTurnStream("unit")
        await stream.receive(_event({"role": "assistant", "content": "未完"}, "length",
            usage={"prompt_tokens": 10, "completion_tokens": 2, "total_tokens": 12}))
        await stream.receive(SafeUpstreamSseEvent("[DONE]"))
        assert stream.turn().finish_reason == "length_limit"
    asyncio.run(scenario())


@pytest.mark.parametrize("reasoning_tokens", (
    None, 0, 1, True, -1, 3, "1", pytest.param("conflicting", id="contradictory_reports"),
))
def test_reported_reasoning_usage_is_optional_and_never_enters_the_body(reasoning_tokens: object) -> None:
    """缺失或无效分项保持未知且不阻断正文；观测端不取得任何私有文本。"""
    valid = reasoning_tokens is None or type(reasoning_tokens) is int and 0 <= reasoning_tokens <= 2
    observed: list[tuple[str, int | None]] = []
    received: list[str] = []

    async def receive(text: str) -> None:
        received.append(text)

    async def scenario() -> None:
        stream = VllmTurnStream("unit")
        usage: dict[str, object] = {"prompt_tokens": 10, "completion_tokens": 2, "total_tokens": 12}
        if reasoning_tokens is not None:
            usage["completion_tokens_details"] = {
                "reasoning_tokens": 1 if reasoning_tokens == "conflicting" else reasoning_tokens}
        with bind_model_content(receive), observe_model_stream(lambda event, value: observed.append((event, value))):
            await stream.receive(_event({"role": "assistant", "reasoning": "private-reasoning", "content": "正文"}))
            await stream.receive(_event({}, "stop", usage=usage))
            if reasoning_tokens == "conflicting":
                usage["completion_tokens_details"] = {"reasoning_tokens": 0}
                await stream.receive(_event({}, choices=[], usage=usage))
            await stream.receive(SafeUpstreamSseEvent("[DONE]"))
            assert stream.turn().usage.output_tokens == 2

    asyncio.run(scenario())
    assert received == ["正文"] and "private-reasoning" not in repr(observed)
    counts = dict(observed)
    assert counts.get("reasoning_token_count") == (reasoning_tokens if valid else None)
