"""Ollama 原生工具轮次、续接私密字段和输入身份协议测试。"""

from __future__ import annotations

import asyncio
import json
from dataclasses import asdict, replace
from time import monotonic
from typing import Any

import httpx2
import pytest

from agent_contracts.observability.diagnostics import DiagnosticEmitter, DiagnosticEvent, DiagnosticEventName
from agent_contracts.observability.execution_context import (
    ExecutionCorrelation,
    bind_execution_correlation,
    current_execution_correlation,
)
from agent_contracts.runtime.execution_budget import ExecutionBudget, bind_execution_budget
from agent_contracts.runtime.execution_dispatch import ExternalCallDispatch, bind_dispatch_recorder
from agent_contracts.runtime.model import ModelProviderFailure, ModelProviderRequest, ModelProviderResponse
from agent_contracts.runtime.model_configuration import OLLAMA_NATIVE_HTTP_PROVIDER_REF
from agent_contracts.runtime.native_model import (
    HostToolObservation,
    MessageRole,
    ModelMessage,
    ModelRequest,
    ModelTurn,
    ModelUsage,
    ToolCall,
    ToolDefinition,
)
from agent_runtime.errors import ModelInputTooLarge, ModelNotDispatched, ModelResponseInvalid, ModelUnavailable
from model_gateway import native as native_gateway_module
from model_gateway.admission import ModelResourceAdmission
from model_gateway.native import NativeModelGateway
from model_gateway.providers.contracts import ModelProviderCompiledContract
from model_gateway.providers.ollama import (
    OLLAMA_MODEL_PROVIDER_REGISTRATION,
    OllamaNativeHttpModelProvider,
    compile_ollama_model_provider_profile,
)
from model_gateway.providers.ollama_tools import native_turn
from model_gateway.providers.registry import (
    CompiledModelProviderProfile,
    ModelProviderRegistry,
    prepare_model_provider_plan,
)
from model_gateway.runtime import ConfiguredChatModelGateway
from model_gateway.settings import ModelProviderRuntimeSettings, build_model_provider_settings
from safe_upstream import SafeUpstreamJsonClient, UpstreamJsonLimits
from tests.unit.model_gateway.model_gateway_test_support import (
    _MODEL_CIDR,
    _MODEL_HOST,
    _FakeSafeUpstreamClient,
    _material_gate,
)

_PRIVATE_THINKING = "PRIVATE_NATIVE_THINKING_SHOULD_NOT_APPEAR_IN_REPR"
_TOOL_PARAMETERS = (
    '{"type":"object","properties":{"query":{"type":"string"}},'
    '"required":["query"],"additionalProperties":false}'
)


def _ollama_settings() -> ModelProviderRuntimeSettings:
    """构造只访问 fake client 的 Ollama 原生配置。"""
    return build_model_provider_settings(
        provider_ref=OLLAMA_NATIVE_HTTP_PROVIDER_REF,
        timeout_seconds=1.0,
        temperature=0.1,
        provider_options={
            "endpoint_url": "http://model.invalid/api/chat",
            "model_id": "model_unit",
            "tools": "true",
            "allowed_hosts": _MODEL_HOST,
            "allowed_ip_cidrs": _MODEL_CIDR,
        },
    )


def _tool_definition(
    *,
    description: str = "按关键词查找记录",
    parameters_json: str = _TOOL_PARAMETERS,
) -> ToolDefinition:
    return ToolDefinition(tool_ref="lookup", description=description, parameters_json=parameters_json)


def _native_request(
    *,
    call_refs: tuple[str, str] = ("call_alpha", "call_beta"),
    definition: ToolDefinition | None = None,
    thinking: str = _PRIVATE_THINKING,
    user_content: str = "查找 Alpha 和 Beta。",
) -> ModelRequest:
    """创建包含完整 assistant 工具批次及配对 tool 返回的中立历史。"""
    calls = (
        ToolCall(call_ref=call_refs[0], tool_ref="lookup", arguments_json='{"query":"Alpha"}'),
        ToolCall(call_ref=call_refs[1], tool_ref="lookup", arguments_json='{"query":"Beta"}'),
    )
    assistant = ModelMessage(
        role=MessageRole.ASSISTANT,
        content_text="我会分别查询两项。",
        tool_calls=calls,
        continuation_state=json.dumps({"thinking": thinking}, ensure_ascii=False),
    )
    return ModelRequest(
        trace_id="trc_unit",
        messages=(
            ModelMessage(role=MessageRole.USER, content_text=user_content),
            assistant,
            ModelMessage(role=MessageRole.TOOL, content_text="Alpha 的结果。",
                         tool_call_ref=call_refs[0], tool_ref="lookup"),
            ModelMessage(role=MessageRole.TOOL, content_text="Beta 的结果。",
                         tool_call_ref=call_refs[1], tool_ref="lookup"),
        ),
        tools=(definition or _tool_definition(),),
    )


def _assistant_response(
    message: dict[str, object],
    **fields: object,
) -> dict[str, Any]:
    response: dict[str, Any] = {
        "model": "model_unit",
        "message": message,
        "done": True,
        "done_reason": "stop",
    }
    response.update(fields)
    return response


def _gateway(
    profile: CompiledModelProviderProfile,
    provider: OllamaNativeHttpModelProvider,
    *,
    model_config_ref: str | None = None,
    admission: ModelResourceAdmission | None = None,
    diagnostic_emitter: DiagnosticEmitter | None = None,
) -> NativeModelGateway:
    contract = ModelProviderCompiledContract(
        provider_ref=profile.provider_ref,
        model_config_ref=model_config_ref or profile.model_config_ref,
        resource_ref=profile.resource_ref,
        timeout_seconds=profile.timeout_seconds,
        temperature=profile.temperature,
    )
    return NativeModelGateway(
        provider=provider,
        contract=contract,
        admission=admission if admission is not None else ModelResourceAdmission(),
        new_ref=lambda kind: f"{kind}_" + "a" * 32,
        diagnostic_emitter=diagnostic_emitter,
    )


def _generate_turn(request: ModelRequest, response: dict[str, Any]) -> tuple[ModelTurn, _FakeSafeUpstreamClient]:
    profile = compile_ollama_model_provider_profile(_ollama_settings())
    client = _FakeSafeUpstreamClient(response)
    provider = OllamaNativeHttpModelProvider(profile, client)
    gateway = _gateway(profile, provider)

    async def generate_and_close() -> ModelTurn:
        try:
            return await gateway.generate_turn(request)
        finally:
            await provider.aclose()

    return asyncio.run(generate_and_close()), client


def _tool_call_payload(query: str, index: int) -> dict[str, object]:
    return {
        "type": "function",
        "function": {"index": index, "name": "lookup", "arguments": {"query": query}},
    }


def test_native_response_preserves_same_named_calls_and_hides_private_thinking() -> None:
    response = _assistant_response(
        {
            "role": "assistant",
            "content": "我会分别查询两项。",
            "thinking": _PRIVATE_THINKING,
            "tool_calls": [
                {"function": {"name": "lookup", "arguments": {"query": "Alpha"}}},
                {"function": {"name": "lookup", "arguments": {"query": "Beta"}}},
            ],
        },
        prompt_eval_count=31,
        eval_count=9,
    )
    request = ModelRequest(
        trace_id="trc_unit",
        messages=(ModelMessage(role=MessageRole.USER, content_text="查找 Alpha 和 Beta。"),),
        tools=(_tool_definition(),),
    )

    turn, client = _generate_turn(request, response)

    assert len(turn.message.tool_calls) == 2
    first, second = turn.message.tool_calls
    assert first.tool_ref == second.tool_ref == "lookup"
    assert first.call_ref != second.call_ref
    assert json.loads(first.arguments_json) == {"query": "Alpha"}
    assert json.loads(second.arguments_json) == {"query": "Beta"}
    assert turn.usage.input_tokens == 31
    assert turn.usage.output_tokens == 9
    assert turn.message.continuation_state is not None
    assert json.loads(turn.message.continuation_state) == {"thinking": _PRIVATE_THINKING}
    assert _PRIVATE_THINKING not in repr(turn.message)
    assert _PRIVATE_THINKING not in repr(turn)
    assert client.close_count == 1


def test_native_followup_sends_complete_assistant_tool_history_without_json_mode() -> None:
    first_turn = native_turn(_assistant_response(
        {
            "role": "assistant",
            "content": "我会分别查询两项。",
            "thinking": _PRIVATE_THINKING,
            "tool_calls": [
                {"function": {"name": "lookup", "arguments": {"query": "Alpha"}}},
                {"function": {"name": "lookup", "arguments": {"query": "Beta"}}},
            ],
        },
    ))
    first_call, second_call = first_turn.message.tool_calls
    request = ModelRequest(
        trace_id="trc_unit",
        messages=(
            ModelMessage(role=MessageRole.USER, content_text="查找 Alpha 和 Beta。"),
            first_turn.message,
            ModelMessage(role=MessageRole.TOOL, content_text="Alpha 的结果。",
                         tool_call_ref=first_call.call_ref, tool_ref=first_call.tool_ref),
            ModelMessage(role=MessageRole.TOOL, content_text="Beta 的结果。",
                         tool_call_ref=second_call.call_ref, tool_ref=second_call.tool_ref),
        ),
        tools=(_tool_definition(),),
        host_observation=HostToolObservation("time_calibration", "23:59:59"),
    )

    turn, client = _generate_turn(request, _assistant_response(
        {"role": "assistant", "content": "Alpha 和 Beta 都已查到。"},
    ))

    assert turn.message.content_text == "Alpha 和 Beta 都已查到。"
    assert _PRIVATE_THINKING not in repr(turn)
    payload = client.calls[0][1]
    assert payload["messages"] == [
        {"role": "user", "content": "查找 Alpha 和 Beta。"},
        {
            "role": "assistant",
            "content": "我会分别查询两项。",
            "tool_calls": [_tool_call_payload("Alpha", 0), _tool_call_payload("Beta", 1)],
            "thinking": _PRIVATE_THINKING,
        },
        {"role": "tool", "content": "Alpha 的结果。", "tool_name": "lookup"},
        {"role": "tool", "content": "Beta 的结果。", "tool_name": "lookup"},
        {"role": "assistant", "content": "", "tool_calls": [
            {"type": "function", "function": {"index": 0, "name": "time_calibration", "arguments": {}}}]},
        {"role": "tool", "content": "23:59:59", "tool_name": "time_calibration"},
    ]
    assert payload["tools"] == [{
        "type": "function",
        "function": {
            "name": "lookup",
            "description": "按关键词查找记录",
            "parameters": json.loads(_TOOL_PARAMETERS),
        },
    }]
    assert "format" not in payload
    assert client.close_count == 1


def test_native_provider_preserves_nested_tool_schema_without_rewriting_references() -> None:
    schema = {
        "type": "object",
        "$defs": {"Selection": {"type": "string", "enum": ["current"]}},
        "properties": {"selection": {"$ref": "#/$defs/Selection"}},
        "required": ["selection"],
        "additionalProperties": False,
    }
    request = _native_request(definition=_tool_definition(
        parameters_json=json.dumps(schema, ensure_ascii=False, separators=(",", ":")),
    ))

    _, client = _generate_turn(request, _assistant_response({"role": "assistant", "content": "已完成。"}))

    tools = client.calls[0][1]["tools"]
    assert isinstance(tools, list) and len(tools) == 1
    tool = tools[0]
    assert isinstance(tool, dict)
    function = tool["function"]
    assert isinstance(function, dict)
    parameters = function["parameters"]
    assert parameters == schema and isinstance(parameters, dict)
    properties = parameters["properties"]
    assert isinstance(properties, dict)
    selection = properties["selection"]
    assert isinstance(selection, dict) and selection["$ref"] == "#/$defs/Selection"


def test_oversized_native_request_fails_before_allocating_invocation_or_provider_call() -> None:
    from agent_runtime.errors import ModelInputTooLarge

    profile = compile_ollama_model_provider_profile(_ollama_settings())
    client = _FakeSafeUpstreamClient({})
    provider = OllamaNativeHttpModelProvider(profile, client)
    references: list[str] = []

    def new_ref(kind: str) -> str:
        references.append(kind)
        return kind + "_" + "a" * 32

    contract = ModelProviderCompiledContract(
        provider_ref=profile.provider_ref,
        model_config_ref=profile.model_config_ref,
        resource_ref=profile.resource_ref,
        timeout_seconds=profile.timeout_seconds,
        temperature=profile.temperature,
    )
    gateway = NativeModelGateway(provider=provider, contract=contract,
        admission=ModelResourceAdmission(), new_ref=new_ref)
    request = ModelRequest(
        trace_id="trace_oversized",
        messages=(ModelMessage(role=MessageRole.USER, content_text="原文" * 1000),),
        max_input_bytes=1024,
    )

    with pytest.raises(ModelInputTooLarge, match="model_context_capacity_exhausted"):
        asyncio.run(gateway.generate_turn(request))

    assert references == []
    assert client.calls == []


@pytest.mark.parametrize("registered", [False, True], ids=["direct-provider", "registered-provider"])
def test_final_protocol_capacity_rejection_precedes_dispatch_and_invocation(registered: bool) -> None:
    """中立正文未超限、真实厂商包装超限时仍是已知输入拒绝，不能伪造未知外呼。"""
    original = _ollama_settings()
    settings = build_model_provider_settings(provider_ref=original.provider_ref,
        timeout_seconds=original.timeout_seconds, temperature=original.temperature,
        provider_options={**dict(original.provider_options.items()), "model_id": "model_" + "x" * 240})
    profile = compile_ollama_model_provider_profile(settings)
    client = _FakeSafeUpstreamClient({})
    provider = OllamaNativeHttpModelProvider(profile, client)
    references: list[str] = []
    dispatches: list[ExternalCallDispatch] = []

    def new_ref(kind: str) -> str:
        """调用身份也只能在纯输入门禁通过后分配。"""
        references.append(kind)
        return kind + "_" + "a" * 32

    async def record(dispatch: ExternalCallDispatch) -> None:
        """记录真实网关是否尝试把零网络副作用标成已派发。"""
        dispatches.append(dispatch)

    if registered:
        registration = replace(OLLAMA_MODEL_PROVIDER_REGISTRATION, factory=lambda _: provider)
        plan = prepare_model_provider_plan(settings, registry=ModelProviderRegistry((registration,)))
        gateway: NativeModelGateway | ConfiguredChatModelGateway = ConfiguredChatModelGateway(
            plan, new_ref, _material_gate(allowed=True),
        )
    else:
        gateway = NativeModelGateway(provider=provider, contract=ModelProviderCompiledContract(
            provider_ref=profile.provider_ref, model_config_ref=profile.model_config_ref,
            resource_ref=profile.resource_ref, timeout_seconds=profile.timeout_seconds,
            temperature=profile.temperature), admission=ModelResourceAdmission(), new_ref=new_ref)
    request = ModelRequest(trace_id="trace_wire_capacity",
        messages=(ModelMessage(role=MessageRole.USER, content_text="x" * 720),), max_input_bytes=1024)
    wire = provider._native_payload(replace(request, max_input_bytes=2048), temperature=profile.temperature)
    assert "tools" not in wire
    assert len(json.dumps(wire, separators=(",", ":")).encode()) > request.max_input_bytes

    async def scenario() -> None:
        """通过真实注册包装链检查预检和独立调用，不以 mock 异常替代协议编译。"""
        if isinstance(gateway, ConfiguredChatModelGateway):
            await gateway.astart()
        try:
            with bind_dispatch_recorder(record):
                with pytest.raises(ModelInputTooLarge, match="model_wire_context_capacity_exhausted"):
                    gateway.validate_request(request)
                with pytest.raises(ModelInputTooLarge, match="model_wire_context_capacity_exhausted"):
                    await gateway.generate_turn(request)
        finally:
            if isinstance(gateway, ConfiguredChatModelGateway):
                await gateway.aclose()
            else:
                await provider.aclose()

    asyncio.run(scenario())
    assert references == [] and dispatches == [] and client.calls == []


def test_transport_limit_rejects_large_native_input_before_invocation_or_dispatch() -> None:
    """任务配置可大于传输限额；真实安全客户端的编码拒绝必须前移到纯协议门禁。"""
    profile = compile_ollama_model_provider_profile(_ollama_settings())
    references: list[str] = []
    dispatches: list[ExternalCallDispatch] = []
    network_calls: list[str] = []

    def new_ref(kind: str) -> str:
        """输入门禁拒绝前不分配外呼身份。"""
        references.append(kind)
        return kind + "_" + "a" * 32

    async def record(dispatch: ExternalCallDispatch) -> None:
        """只记录真实网关产生的耐久派发请求。"""
        dispatches.append(dispatch)

    async def resolver(_host: str, _port: int) -> object:
        """纯输入拒绝不得开始 DNS 或网络连接。"""
        network_calls.append("dns")
        raise AssertionError("容量拒绝不应解析上游")

    async def handler(_request: httpx2.Request) -> httpx2.Response:
        """即使门禁回归也不访问外部服务，并保留传输调用证据。"""
        network_calls.append("http")
        raise AssertionError("容量拒绝不应发送 HTTP")

    client = SafeUpstreamJsonClient(resolver=resolver, transport=httpx2.MockTransport(handler))
    provider = OllamaNativeHttpModelProvider(profile, client)
    gateway = NativeModelGateway(provider=provider, contract=ModelProviderCompiledContract(
        provider_ref=profile.provider_ref, model_config_ref=profile.model_config_ref,
        resource_ref=profile.resource_ref, timeout_seconds=profile.timeout_seconds,
        temperature=profile.temperature), admission=ModelResourceAdmission(), new_ref=new_ref)
    request_bytes = UpstreamJsonLimits().request_bytes
    request = ModelRequest(trace_id="trace_transport_capacity",
        messages=(ModelMessage(role=MessageRole.USER, content_text="x" * (request_bytes + 4096)),),
        max_input_bytes=request_bytes * 2)
    neutral_size = len(json.dumps(asdict(request), ensure_ascii=False, separators=(",", ":")).encode())
    assert neutral_size < request.max_input_bytes

    async def scenario() -> None:
        """实际客户端拥有固定传输上限，网关仍须在生成调用身份前拒绝。"""
        await provider.astart()
        try:
            with bind_dispatch_recorder(record), pytest.raises(ModelInputTooLarge,
                    match="model_wire_context_capacity_exhausted"):
                await gateway.generate_turn(request)
        finally:
            await provider.aclose()

    asyncio.run(scenario())
    assert references == [] and dispatches == [] and network_calls == []


@pytest.mark.parametrize("arguments", (None, "{\"query\":\"Alpha\"}", ["Alpha"]))
def test_native_response_rejects_non_object_tool_arguments(arguments: object) -> None:
    response = _assistant_response({
        "role": "assistant",
        "content": "",
        "tool_calls": [{"function": {"name": "lookup", "arguments": arguments}}],
    })

    with pytest.raises(ValueError, match="ollama_tool_arguments_invalid"):
        native_turn(response)


@pytest.mark.parametrize(
    ("field", "value"),
    (
        ("prompt_eval_count", True),
        ("prompt_eval_count", -1),
        ("eval_count", 1.5),
        ("eval_count", "9"),
    ),
)
def test_native_response_rejects_malformed_usage_counts(field: str, value: object) -> None:
    response = _assistant_response({"role": "assistant", "content": "完成。"}, **{field: value})

    with pytest.raises(ValueError, match="ollama_usage_invalid"):
        native_turn(response)


def test_native_provider_input_identity_covers_call_ids_definitions_and_private_continuation() -> None:
    profile = compile_ollama_model_provider_profile(_ollama_settings())
    provider = OllamaNativeHttpModelProvider(profile, _FakeSafeUpstreamClient({}))
    gateway = _gateway(profile, provider)
    base_request = _native_request()
    base = gateway._compile(base_request)
    variants = (
        gateway._compile(_native_request(call_refs=("call_new_alpha", "call_new_beta"))),
        gateway._compile(_native_request(definition=_tool_definition(
            parameters_json='{"type":"object","properties":{"query":{"type":"string"},'
            '"limit":{"type":"integer"}}}',
        ))),
        gateway._compile(_native_request(thinking="A different private continuation.")),
        gateway._compile(_native_request(user_content="只核对 Beta 的实际用量。")),
        gateway._compile(replace(base_request, host_observation=HostToolObservation("time_calibration", "23:59:59"))),
        gateway._compile(replace(base_request, host_observation=HostToolObservation("time_calibration", "00:00:00"))),
    )
    changed_config = _gateway(profile, provider, model_config_ref="model_config_other")._compile(base_request)

    identities = (base, *variants)
    assert len({request.request_hash for request in identities}) == len(identities)
    assert changed_config.request_hash == base.request_hash
    assert changed_config.model_config_ref != base.model_config_ref
    assert len({request.provider_input_hash for request in identities}) == len(identities)
    assert changed_config.provider_input_hash != base.provider_input_hash
    assert _PRIVATE_THINKING not in repr(base)


@pytest.mark.parametrize("bound", (False, True))
def test_native_phase_timings_separate_resource_wait_from_dispatch_and_provider(
    monkeypatch: pytest.MonkeyPatch, bound: bool,
) -> None:
    """真实许可先阻塞；派发记录耗时不归入提供方，诊断不复制私有历史。"""
    clock = 0
    events: list[DiagnosticEvent] = []
    correlation = ExecutionCorrelation("trc_" + "f" * 32, "task_" + "b" * 32, 2, "step_" + "c" * 32) if bound else None
    profile = compile_ollama_model_provider_profile(_ollama_settings())
    client = _FakeSafeUpstreamClient(_assistant_response({"role": "assistant", "content": "已完成。"}))
    monkeypatch.setattr(native_gateway_module, "monotonic_ns", lambda: clock)

    def emit(event: DiagnosticEvent) -> None:
        events.append(event)

    class TimedProvider(OllamaNativeHttpModelProvider):
        async def generate(self, request: ModelProviderRequest) -> ModelProviderResponse | ModelProviderFailure:
            nonlocal clock
            assert len(events) == 1 and events[0].context == {
                "invocation_ref": "minv_" + "a" * 32,
                "phase": "admission_wait", "duration_ms": 50, "model_config_ref": profile.model_config_ref,
                **(correlation.metadata() if correlation else {}),
            }
            assert request.invocation.trace_id == (correlation.trace_id if correlation else "trc_unit")
            assert request.native_request is not None and request.native_request.trace_id == request.invocation.trace_id
            result = await super().generate(request)
            clock += 13_000_000
            return result

    async def dispatch_record(dispatch: ExternalCallDispatch) -> None:
        nonlocal clock
        assert dispatch.invocation_ref == "minv_" + "a" * 32
        clock += 7_000_000

    monkeypatch.setattr(native_gateway_module, "record_external_dispatch", dispatch_record)

    async def scenario() -> ModelTurn:
        nonlocal clock
        admission = ModelResourceAdmission()
        provider = TimedProvider(profile, client)
        gateway = _gateway(profile, provider, admission=admission, diagnostic_emitter=emit)
        try:
            async with admission.exclusive(resource_ref=profile.resource_ref, timeout_seconds=1):
                with bind_execution_correlation(correlation):
                    pending = asyncio.create_task(gateway.generate_turn(_native_request()))
                assert current_execution_correlation() is None
                await asyncio.sleep(0)
                assert not pending.done() and not events and not client.calls
                clock = 50_000_000
            return await pending
        finally:
            await provider.aclose()
            await admission.aclose()

    turn = asyncio.run(scenario())
    assert turn.message.content_text == "已完成。"
    assert [event.status for event in events] == ["succeeded"] * 4
    for event, phase in zip(events[1:3], ("first_generation", "first_public_content"), strict=True):
        assert event.context == {
            "invocation_ref": "minv_" + "a" * 32,
            "phase": phase, "duration_ms": 0, "model_config_ref": profile.model_config_ref,
            **(correlation.metadata() if correlation else {}),
        }
    assert events[3].context == {
        "invocation_ref": "minv_" + "a" * 32,
        "phase": "provider_execution", "duration_ms": 13, "model_config_ref": profile.model_config_ref,
        "content_chunk_count": 1, "generation_event_count": 1, "provider_precheck_ms": 0,
        "request_first_generation_ms": 0, "request_first_content_ms": 0, "finish_reason": "stop",
        **(correlation.metadata() if correlation else {}),
    }
    assert all(event.event_name == DiagnosticEventName.MODEL_GATEWAY_PHASE
               and event.trace_id == (correlation.trace_id if correlation else "trc_unit")
               and event.operation_id == "minv_" + "a" * 32
               and event.exception is None for event in events)
    assert _PRIVATE_THINKING not in repr([event.context for event in events])
    assert "Alpha" not in repr([event.context for event in events])


@pytest.mark.parametrize("failure", ("closed", "cancelled", "exhausted"))
def test_native_phase_admission_failure_does_not_claim_provider_execution(failure: str) -> None:
    """排队取消、关闭及预算耗尽只记录等待，保持原控制流且不触发外呼。"""
    events: list[DiagnosticEvent] = []
    profile = compile_ollama_model_provider_profile(_ollama_settings())
    client = _FakeSafeUpstreamClient({})

    def emit(event: DiagnosticEvent) -> None:
        events.append(event)

    async def scenario() -> None:
        admission = ModelResourceAdmission()
        provider = OllamaNativeHttpModelProvider(profile, client)
        gateway = _gateway(profile, provider, admission=admission, diagnostic_emitter=emit)
        try:
            if failure == "closed":
                await admission.begin_close()
                with pytest.raises(ModelNotDispatched, match="model_unavailable"):
                    await gateway.generate_turn(_native_request())
            elif failure == "exhausted":
                with (
                    bind_execution_budget(ExecutionBudget(monotonic() - 1)),
                    pytest.raises(ModelNotDispatched, match="model_unavailable"),
                ):
                    await gateway.generate_turn(_native_request())
            else:
                async with admission.exclusive(resource_ref=profile.resource_ref, timeout_seconds=1):
                    pending = asyncio.create_task(gateway.generate_turn(_native_request()))
                    await asyncio.sleep(0)
                    pending.cancel()
                    with pytest.raises(asyncio.CancelledError):
                        await pending
        finally:
            await provider.aclose()
            await admission.aclose()

    asyncio.run(scenario())
    assert not client.calls
    assert len(events) == 1
    assert events[0].status == ("cancelled" if failure == "cancelled" else "failed")
    assert isinstance(events[0].context, dict) and events[0].context["phase"] == "admission_wait"
    assert type(events[0].context["duration_ms"]) is int and events[0].context["duration_ms"] >= 0


@pytest.mark.parametrize("failure", ("unavailable", "cancelled"))
def test_native_phase_provider_failure_preserves_original_failure(failure: str) -> None:
    """已经准入的提供方失败与取消产生唯一执行阶段记录，原异常对象不被诊断替换。"""
    events: list[DiagnosticEvent] = []
    profile = compile_ollama_model_provider_profile(_ollama_settings())
    provider_error = ModelUnavailable("synthetic_unavailable") if failure == "unavailable" else asyncio.CancelledError()

    def emit(event: DiagnosticEvent) -> None:
        events.append(event)

    class FailingProvider(OllamaNativeHttpModelProvider):
        async def generate(self, request: ModelProviderRequest) -> ModelProviderResponse | ModelProviderFailure:
            raise provider_error

    provider = FailingProvider(profile, _FakeSafeUpstreamClient({}))
    gateway = _gateway(profile, provider, diagnostic_emitter=emit)
    with pytest.raises(type(provider_error)) as captured:
        asyncio.run(gateway.generate_turn(_native_request()))
    assert captured.value is provider_error
    assert [event.status for event in events] == ["succeeded", "failed" if failure == "unavailable" else "cancelled"]
    assert isinstance(events[1].context, dict) and events[1].context["phase"] == "provider_execution"


@pytest.mark.parametrize("emitter_failure", (RuntimeError, asyncio.CancelledError))
def test_native_phase_diagnostic_failure_does_not_replace_model_result(
    emitter_failure: type[BaseException],
) -> None:
    """包括诊断端自身取消在内的输出故障不取消已授权模型执行。"""
    profile = compile_ollama_model_provider_profile(_ollama_settings())
    provider = OllamaNativeHttpModelProvider(profile, _FakeSafeUpstreamClient(
        _assistant_response({"role": "assistant", "content": "已完成。"}),
    ))
    attempted: list[str] = []

    def broken_emitter(event: DiagnosticEvent) -> None:
        attempted.append(event.event_name)
        raise emitter_failure()

    gateway = _gateway(profile, provider, diagnostic_emitter=broken_emitter)

    async def scenario() -> ModelTurn:
        try:
            return await gateway.generate_turn(_native_request())
        finally:
            await provider.aclose()

    turn = asyncio.run(scenario())
    assert turn.message.content_text == "已完成。"
    assert attempted == [DiagnosticEventName.MODEL_GATEWAY_PHASE] * 4


@pytest.mark.parametrize(
    "done_reason", ("unknown", "length", "stop"), ids=("unknown-terminal", "length-tools", "empty"),
)
def test_native_phase_provider_failure_result_is_not_reported_as_success(done_reason: str) -> None:
    """协议失败保留派发身份与终帧报告的单项用量。"""
    events: list[DiagnosticEvent] = []
    dispatches: list[ExternalCallDispatch] = []
    usage: list[tuple[str, ModelUsage]] = []
    profile = compile_ollama_model_provider_profile(_ollama_settings())

    def emit(event: DiagnosticEvent) -> None:
        events.append(event)

    async def record(dispatch: ExternalCallDispatch) -> None:
        dispatches.append(dispatch)

    async def record_usage(invocation_ref: str, counts: ModelUsage) -> None:
        usage.append((invocation_ref, counts))

    from agent_runtime.errors import ModelResponseEmpty

    calls = [] if done_reason == "stop" else [{"function": {"name": "lookup", "arguments": {"query": "Alpha"}}}]
    provider = OllamaNativeHttpModelProvider(profile, _FakeSafeUpstreamClient(_assistant_response({
        "role": "assistant", "content": "", "tool_calls": calls,
    }, done_reason=done_reason, eval_count=9)))
    gateway = _gateway(profile, provider, diagnostic_emitter=emit)
    recorder = bind_dispatch_recorder(record, model_usage_recorder=record_usage)
    with recorder, pytest.raises(ModelResponseInvalid) as error:
        asyncio.run(gateway.generate_turn(_native_request()))
    assert isinstance(error.value, ModelResponseEmpty) is (done_reason == "stop")
    dispatch, = dispatches
    assert usage == [(dispatch.invocation_ref, ModelUsage(output_tokens=9))]
    generated = int(done_reason != "stop")
    assert [event.status for event in events] == ["succeeded"] * (1 + generated) + ["failed"]
    assert isinstance(events[-1].context, dict)
    assert events[-1].context["generation_event_count"] == generated
    assert events[-1].context["content_chunk_count"] == 0
    assert "request_first_content_ms" not in events[-1].context
