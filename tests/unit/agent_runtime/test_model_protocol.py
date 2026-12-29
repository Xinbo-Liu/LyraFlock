"""验证原生多轮批次关联、续接隔离及持久消息的恢复语义。"""

from dataclasses import asdict

import pytest
from pydantic import TypeAdapter

from agent_contracts.runtime.native_model import (
    MessageRole,
    ModelMessage,
    ModelRequest,
    ModelTurn,
    ModelUsage,
    ToolCall,
)


def test_two_tool_results_resume_the_same_assistant_batch_in_return_order() -> None:
    """并行工具可按完成顺序返回，调用身份继续关联到原助手轮。"""
    calls = (
        ToolCall(call_ref="call_a", tool_ref="knowledge.read", arguments_json='{"source_ref":"A"}'),
        ToolCall(call_ref="call_b", tool_ref="knowledge.read", arguments_json='{"source_ref":"B"}'),
    )
    messages = (
        ModelMessage(role=MessageRole.USER, content_text="比较两份资料"),
        ModelMessage(role=MessageRole.ASSISTANT, tool_calls=calls),
        ModelMessage(role=MessageRole.TOOL, tool_call_ref="call_b", tool_ref="knowledge.read", content_text="乙资料"),
        ModelMessage(role=MessageRole.TOOL, tool_call_ref="call_a", tool_ref="knowledge.read", content_text="甲资料"),
    )
    adapter = TypeAdapter(tuple[ModelMessage, ...])
    restored = adapter.validate_json(adapter.dump_json(messages))
    request = ModelRequest(trace_id="trace_fixture", messages=restored)
    assert request.messages == messages
    assert tuple(message.tool_call_ref for message in request.messages[-2:]) == ("call_b", "call_a")


@pytest.mark.parametrize("result_ref,result_tool", [
    pytest.param("call_missing", "knowledge.read", id="wrong-call"),
    pytest.param("call_a", "calculator.compute", id="wrong-tool"),
])
def test_result_cannot_replace_another_call_or_tool(result_ref: str, result_tool: str) -> None:
    """来源结果不能被拼接到错误工具或另一调用。"""
    with pytest.raises(ValueError, match="原调用身份或名称"):
        ModelRequest(trace_id="trace_fixture", messages=(
            ModelMessage(role=MessageRole.ASSISTANT,
                         tool_calls=(ToolCall(call_ref="call_a", tool_ref="knowledge.read"),)),
            ModelMessage(role=MessageRole.TOOL, tool_call_ref=result_ref, tool_ref=result_tool, content_text="结果"),
        ))


def test_partially_completed_batch_cannot_start_another_model_turn() -> None:
    """崩溃后只保存一个工具结果时，必须补齐原批次再续接模型。"""
    with pytest.raises(ValueError, match="收齐"):
        ModelRequest(trace_id="trace_fixture", messages=(
            ModelMessage(role=MessageRole.ASSISTANT, tool_calls=(
                ToolCall(call_ref="call_a", tool_ref="knowledge.read"),
                ToolCall(call_ref="call_b", tool_ref="knowledge.read"),
            )),
            ModelMessage(role=MessageRole.TOOL, tool_call_ref="call_a", tool_ref="knowledge.read",
                         content_text="甲资料"),
        ))


def test_model_continuation_survives_private_storage_and_stays_out_of_representation() -> None:
    """适配器私有续接状态可回放，常规诊断不会显示其内容。"""
    turn = ModelTurn(message=ModelMessage(role=MessageRole.ASSISTANT, content_text="回答",
                                         continuation_state='{"private_token":"internal-fixture"}'),
                     usage=ModelUsage(input_tokens=120, output_tokens=8))
    adapter = TypeAdapter(ModelTurn)
    restored = adapter.validate_json(adapter.dump_json(turn))
    assert restored == turn
    assert restored.message.continuation_state == turn.message.continuation_state
    assert "internal-fixture" not in repr(turn)
    assert asdict(turn)["usage"] == {"input_tokens": 120, "output_tokens": 8}


@pytest.mark.parametrize("arguments", [
    pytest.param('{"query":"甲","query":"乙"}', id="duplicate-argument"),
    pytest.param('{"value":NaN}', id="nonfinite-number"),
])
def test_tool_arguments_reject_ambiguous_input_before_dispatch(arguments: str) -> None:
    """参数不能在恢复时因重复键或非有限数改变含义。"""
    with pytest.raises(ValueError):
        ToolCall(call_ref="call_a", tool_ref="knowledge.read", arguments_json=arguments)
