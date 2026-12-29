"""运行链实际消费的提供方契约安全引用测试。"""

from dataclasses import asdict, replace

import pytest

from agent_contracts.runtime.model import (
    ModelFinishReason,
    ModelProviderInvocationContext,
    ModelProviderRequest,
    ModelProviderResponse,
)
from agent_contracts.runtime.native_model import MessageRole, ModelMessage, ModelRequest, ModelTurn


def test_model_provider_contracts_preserve_safe_references() -> None:
    """请求从完整输入派生身份，结果保留两级身份，并拒绝把环境位置放入中立引用。"""
    request_hash = "mreq_contract_unit"
    native_request = ModelRequest(trace_id="trace_unit", messages=(
        ModelMessage(role=MessageRole.USER, content_text="合成调用正文"),))
    request = ModelProviderRequest(
        invocation=ModelProviderInvocationContext("trace_unit", "minv_" + "1" * 32),
        request_hash=request_hash,
        model_config_ref="model_config_unit",
        temperature=0.0, native_request=native_request,
    )
    identities = (
        request,
        replace(request, native_request=replace(native_request, messages=(
            ModelMessage(role=MessageRole.USER, content_text="另一份合成正文"),))),
        replace(request, model_config_ref="model_config_other"),
        replace(request, temperature=0.5),
    )
    assert len({value.provider_input_hash for value in identities}) == len(identities)
    assert all(value.request_hash == request_hash for value in identities)
    assert asdict(request)["provider_input_hash"] == request.provider_input_hash
    response = ModelProviderResponse(
        output_text="提供方原结果", request_hash=request.request_hash,
        provider_input_hash=request.provider_input_hash, finish_reason=ModelFinishReason.STOP,
        adapter_ref="test_provider_v1", native_turn=ModelTurn(
            message=ModelMessage(role=MessageRole.ASSISTANT, content_text="提供方原结果")),
    )
    assert response.request_hash == request.request_hash
    assert response.provider_input_hash == request.provider_input_hash
    with pytest.raises(ValueError):
        replace(request, model_config_ref="vendor.model:latest")
    with pytest.raises(ValueError):
        replace(response, request_hash="https://private.invalid/context")
