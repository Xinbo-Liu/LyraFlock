"""vLLM 精确分词、流式正文、工具续接及零生成拒绝的边界测试。"""

import asyncio
import json
from collections.abc import AsyncIterator
from dataclasses import asdict, replace
from ipaddress import ip_address
from uuid import uuid4

import httpx2
import pytest

import model_gateway.native as native_module
import model_gateway.providers.ollama as ollama_module
import model_gateway.providers.vllm as vllm_module
from agent_contracts.observability.diagnostics import DiagnosticEmitter, DiagnosticEvent
from agent_contracts.runtime.model_configuration import (
    OLLAMA_NATIVE_HTTP_PROVIDER_REF,
    VLLM_CHAT_HTTP_PROVIDER_REF,
    ModelGeneration,
    ReasoningMode,
    initial_model_generations,
)
from agent_contracts.runtime.model_output import bind_model_content, emit_model_content
from agent_contracts.runtime.native_model import (
    HostToolObservation,
    MessageRole,
    ModelMessage,
    ModelRequest,
    StructuredModelRequest,
    ToolDefinition,
)
from agent_contracts.tasks.outputs import DocumentOutput
from agent_runtime.context import project_model_request
from agent_runtime.errors import ModelInputTooLarge, ModelNotDispatched, ModelUnavailable
from agent_runtime.state import RuntimeJob
from app.application.tasks.errors import TaskAuthorizationDenied, TaskAuthorizationUnavailable, TaskLeaseLost
from app.application.tasks.models import TaskState
from app.application.tasks.runtime_snapshot import RUNTIME_SNAPSHOT
from model_gateway.admission import ModelResourceAdmission
from model_gateway.native import NativeModelGateway
from model_gateway.providers.catalog import DEFAULT_MODEL_PROVIDER_REGISTRY
from model_gateway.providers.contracts import ModelProviderCompiledContract, ModelProviderConfigurationError
from model_gateway.providers.registry import build_model_provider, prepare_model_provider_plan
from model_gateway.providers.vllm import (
    VLLM_MODEL_PROVIDER_REGISTRATION,
    VllmChatHttpModelProvider,
    VllmModelProviderProfile,
    build_vllm_readiness_contributions,
    compile_vllm_model_provider_profile,
)
from model_gateway.settings import build_model_provider_settings
from safe_upstream import SafeUpstreamJsonClient
from tests.unit.tasks.support import setup_run

_HOST = "model.invalid"
_IP = ".".join(("10", "20", "0", "8"))
_CIDR = ".".join(("10", "20", "0", "0")) + "/16"


def _profile(**options: object) -> VllmModelProviderProfile:
    """只提供 MockTransport 目标及显式服务容量。"""
    sampling = {key: options.pop(key) for key in tuple(options) if key in ModelGeneration.__dataclass_fields__}
    values = {"endpoint_url": f"http://{_HOST}/v1/chat/completions", "model_id": "model_unit",
              "allowed_hosts": _HOST, "allowed_ip_cidrs": _CIDR,
              "tools": "true", "structured_output": "true",
              "template_profile": "qwen", "context_length": "262144", **options}
    profile = compile_vllm_model_provider_profile(build_model_provider_settings(
        provider_ref=VLLM_CHAT_HTTP_PROVIDER_REF, timeout_seconds=5.0, temperature=0.1, provider_options=values))
    generation = ModelGeneration.from_object({**asdict(profile.generation), "max_output_tokens": 128, **sampling})
    return profile.bind_generation(generation)


def _request(content: str = "请查询两项") -> ModelRequest:
    """保持中立工具合同，容量由独立试验实例显式放开。"""
    return ModelRequest(trace_id="trc_vllm_unit", max_input_bytes=4 * 1024 * 1024,
        messages=(ModelMessage(role=MessageRole.USER, content_text=content),),
        tools=(ToolDefinition(tool_ref="lookup", description="查询",
                              parameters_json='{"type":"object","properties":{"query":{"type":"string"}}}'),))


@pytest.mark.parametrize(("declaration", "items"), [
    ("https://json-schema.org/draft/2020-12/schema", {"prefixItems": [{"type": "integer"}]}),
    ("https://json-schema.org/draft/2019-09/schema", {"items": [{"type": "integer"}]}),
    ("http://json-schema.org/draft-07/schema#", {"items": [{"type": "integer"}]}),
])
def test_external_vllm_definition_preserves_each_dialect_in_actual_payload(
    declaration: str, items: dict[str, object],
) -> None:
    """真实 HTTP 请求编译保留方言与约束；此检查不代替远端模型服务的模板验收。"""
    parameters = {"$schema": declaration, "type": "object", "additionalProperties": False,
                  "properties": {"values": {"type": "array", **items}}}
    definition = replace(_request().tools[0], parameters_json=json.dumps(parameters))
    compile_definition = VLLM_MODEL_PROVIDER_REGISTRATION.external_tool_definition
    assert compile_definition is not None
    profile = _profile()
    provider = VllmChatHttpModelProvider(profile, SafeUpstreamJsonClient())
    payload = provider._payload(replace(_request(), tools=(definition,)), generation=profile.generation)
    assert payload["tools"] == [compile_definition(definition)] == [{"type": "function", "function": {
        "name": "lookup", "description": "查询", "parameters": parameters}}]


def test_structured_response_applies_only_to_generation_and_retains_input_identity() -> None:
    """结构化请求只有一个响应合同，无工具调用；普通请求和历史哈希保持原形状。"""
    profile = _profile()
    gateway, provider = _gateway(profile, SafeUpstreamJsonClient())
    plain = replace(_request(), tools=())
    schema = {"type": "object", "properties": {"text": {"type": "string"}}, "required": ["text"]}
    structured = StructuredModelRequest(trace_id=plain.trace_id, messages=plain.messages,
                                        max_input_bytes=plain.max_input_bytes, response_schema_json=json.dumps(schema))
    payload = provider._payload(structured, generation=profile.generation)
    assert payload["response_format"] == {"type": "json_schema", "json_schema": {
        "name": "response", "strict": True, "schema": schema}}
    assert "tools" not in payload and "tool_choice" not in payload
    assert "response_format" not in provider._payload(plain, generation=profile.generation)
    assert "response_schema_json" not in asdict(plain)
    assert gateway._compile(plain).provider_input_hash != gateway._compile(structured).provider_input_hash
    with pytest.raises(ValueError):
        replace(structured, tools=_request().tools)


def _chunk(delta: dict[str, object], finish: str | None = None) -> str:
    """按 Chat Completion 格式合成流事件，不把 NDJSON 当 SSE。"""
    return json.dumps({"id": "chat_unit", "object": "chat.completion.chunk", "model": "model_unit",
                       "choices": [{"index": 0, "delta": delta, "finish_reason": finish}]}, ensure_ascii=False)


def _usage(prompt: int = 12) -> str:
    """完成后的独立 usage 帧与合成 tokenize 回执的计数一致。"""
    return json.dumps({"id": "chat_unit", "object": "chat.completion.chunk", "model": "model_unit",
                       "choices": [], "usage": {"prompt_tokens": prompt, "completion_tokens": 8,
                                                "total_tokens": prompt + 8}})


class _Stream(httpx2.AsyncByteStream):
    """可证明正文已交付才继续上游终帧，同时记录关闭。"""

    def __init__(self, events: list[str], received: asyncio.Event | None = None) -> None:
        self.events, self.received, self.closed = events, received, False

    async def __aiter__(self) -> AsyncIterator[bytes]:
        for index, event in enumerate(self.events):
            for byte in ("data: " + event + "\r\n\r\n").encode():
                yield bytes([byte])
            if index == 0 and self.received is not None:
                await asyncio.wait_for(self.received.wait(), 1)

    async def aclose(self) -> None:
        self.closed = True


def _gateway(profile: VllmModelProviderProfile, client: SafeUpstreamJsonClient,
             diagnostic_emitter: DiagnosticEmitter | None = None) -> tuple[
        NativeModelGateway, VllmChatHttpModelProvider]:
    """经实际网关的纯输入验证、许可和失败映射执行。"""
    provider = VllmChatHttpModelProvider(profile, client)
    contract = ModelProviderCompiledContract(provider_ref=profile.provider_ref,
        model_config_ref=profile.model_config_ref, resource_ref=profile.resource_ref,
        timeout_seconds=profile.timeout_seconds, temperature=profile.temperature)
    return NativeModelGateway(provider=provider, contract=contract, admission=ModelResourceAdmission(),
                              new_ref=lambda kind: kind + "_" + "a" * 32,
                              diagnostic_emitter=diagnostic_emitter), provider


@pytest.mark.anyio
@pytest.mark.parametrize("mode", ["recover", "repeat", "tool-stage"])
async def test_reasoning_only_response_has_a_receipt_and_only_retries_prepared_text(
    mode: str, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """从正式提供方包装器到任务账本核对原轮、无工具重试、失败诊断和每次真实用量。"""
    requests: list[dict[str, object]] = []
    events: list[DiagnosticEvent] = []
    prefix = "# 需求\n\n保留已确认的范围。\n\n"
    tail = "建议在 3 秒内返回。"
    prepare = {"document": {"title": "需求", "counts": [], "headings": []}, "citation_ids": [],
               "direct_quotes": [], "calculations": [], "body_complete": mode != "recover"}

    def handler(request: httpx2.Request) -> httpx2.Response:
        if request.url.path == "/tokenize":
            return httpx2.Response(200, json={"count": 12, "max_model_len": 262144, "tokens": [1] * 12})
        requests.append(json.loads(request.content))
        delta: dict[str, object] = {"role": "assistant"}
        finish = "stop"
        if len(requests) == 1 and mode != "tool-stage":
            delta["tool_calls"] = [{"index": 0, "id": "call_doc", "function": {
                "name": "task.prepare_document", "arguments": json.dumps(prepare)}}]
            if mode == "recover":
                delta["content"] = prefix
            finish = "tool_calls"
        elif mode == "recover" and len(requests) == 3:
            delta["content"] = tail
        else:
            delta["reasoning_content"] = "private-reasoning-only"
        return httpx2.Response(200, headers={"Content-Type": "text/event-stream"},
                               stream=_Stream([_chunk(delta, finish), _usage(), "[DONE]"]))

    async def resolve(host: str, port: int) -> tuple[object, ...]:
        return (ip_address(_IP),)

    client = SafeUpstreamJsonClient(transport=httpx2.MockTransport(handler), resolver=resolve)
    monkeypatch.setattr(vllm_module, "SafeUpstreamJsonClient", lambda: client)
    def emit(event: DiagnosticEvent) -> None:
        events.append(event)

    settings = build_model_provider_settings(provider_ref=VLLM_CHAT_HTTP_PROVIDER_REF,
        timeout_seconds=5, temperature=0.1, provider_options={"endpoint_url": f"http://{_HOST}/v1/chat/completions",
        "model_id": "model_unit", "allowed_hosts": _HOST, "allowed_ip_cidrs": _CIDR,
        "tools": "true", "context_length": "262144"})
    plan = prepare_model_provider_plan(settings, registry=DEFAULT_MODEL_PROVIDER_REGISTRY)
    provider = build_model_provider(plan, diagnostic_emitter=emit)
    assert provider is not None and plan.compiled_contract is not None
    gateway = NativeModelGateway(provider=provider, contract=plan.compiled_contract,
        admission=ModelResourceAdmission(), new_ref=lambda kind: kind + "_" + uuid4().hex)
    await provider.astart()
    try:
        runner, store, _, _, admitted = await setup_run(gateway)
        run = await runner.run(admitted)
    finally:
        await provider.aclose()
    count = 1 if mode == "tool-stage" else 3
    assert len(requests) == run.round.model_calls == count and run.round.number == 1
    assert run.round.tool_calls == int(mode != "tool-stage")
    assert requests[0]["tools"] and all("tools" not in request for request in requests[1:])
    assert run.round.token_usage.input_tokens == 12 * count and run.round.token_usage.output_tokens == 8 * count
    invalid = [s for s in store.journal[run.task_ref] if s.error_code == "model_response_invalid"]
    assert len(invalid) == (2 if mode == "repeat" else 1)
    assert all(s.state == "completed" and s.result_json is None and len(s.dispatches) == len(s.model_usage) == 1
               for s in invalid)
    errors = [e.context for e in events if e.event_name == "model.provider.response" and e.status == "failed"]
    assert len(errors) == len(invalid) and all(isinstance(e, dict) and e.get("error_code") == "response_content_empty"
                                                for e in errors)
    assert "private-reasoning-only" not in str([e.context for e in events]) + str(requests)
    if mode == "recover":
        assert run.state is TaskState.COMPLETED and run.result
        output = run.result.outputs[0]
        assert isinstance(output, DocumentOutput)
        assert output.markdown == prefix + tail
    else:
        assert (run.state, run.reason, run.result) == (TaskState.WAITING_INPUT, "model_response_invalid", None)


def test_long_generation_budget_is_not_truncated_by_json_response_limit() -> None:
    """真实安全 transport 解析超过 2 MiB 的合成 Token 流，既不调用模型也不扩大单事件预算。"""
    async def scenario() -> None:
        output_tokens = 14000
        frame = ("data: " + _chunk({"role": "assistant", "content": "字"}) + "\n\n").encode()
        assert len(frame) * output_tokens > 2 * 1024 * 1024
        class TokenStream(httpx2.AsyncByteStream):
            closed = False

            async def __aiter__(self) -> AsyncIterator[bytes]:
                for _ in range(output_tokens):
                    yield frame
                usage = json.loads(_usage())
                usage["usage"].update(completion_tokens=output_tokens, total_tokens=12 + output_tokens)
                for event in (_chunk({}, "stop"), json.dumps(usage), "[DONE]"):
                    yield ("data: " + event + "\n\n").encode()

            async def aclose(self) -> None:
                self.closed = True

        stream = TokenStream()
        def handler(request: httpx2.Request) -> httpx2.Response:
            if request.url.path == "/tokenize":
                return httpx2.Response(200, json={"count": 12, "max_model_len": 262144, "tokens": [1] * 12})
            return httpx2.Response(200, headers={"Content-Type": "text/event-stream"}, stream=stream)

        async def resolve(host: str, port: int) -> tuple[object, ...]:
            return (ip_address(_IP),)

        client = SafeUpstreamJsonClient(transport=httpx2.MockTransport(handler), resolver=resolve)
        gateway, provider = _gateway(_profile(mode=ReasoningMode.LOW, max_output_tokens=16384,
                                              timeout_seconds=240), client)
        await provider.astart()
        try:
            turn = await gateway.generate_turn(_request())
            assert turn.message.content_text == "字" * output_tokens
            assert turn.usage.output_tokens == output_tokens and stream.closed
        finally:
            await provider.aclose()
    asyncio.run(scenario())


def test_precise_tokenize_precedes_incremental_body_and_complete_same_named_tools() -> None:
    """正文先于终态到达；推理私密、工具参数跨分片、后续历史完整回放。"""
    async def scenario() -> None:
        observed: list[dict[str, object]] = []
        seen, body = asyncio.Event(), []
        stream = _Stream([
            _chunk({"role": "assistant", "content": "中文首段", "reasoning": "私有推理"}),
            _chunk({"tool_calls": [{"index": 0, "id": "call_a", "type": "function",
                                    "function": {"name": "look", "arguments": '{"query":"甲'}}]}),
            _chunk({"tool_calls": [{"index": 0, "function": {"name": "up", "arguments": '"}'}},
                                   {"index": 1, "id": "call_b", "type": "function",
                                    "function": {"name": "lookup", "arguments": '{"query":"乙"}'}}]}),
            _chunk({}, "tool_calls"), _usage(), "[DONE]"], seen)

        def handler(request: httpx2.Request) -> httpx2.Response:
            assert request.url.host == _IP and request.headers["host"] == _HOST
            observed.append(json.loads(request.content))
            if request.url.path == "/tokenize":
                return httpx2.Response(200, json={"count": 12, "max_model_len": 262144, "tokens": [1] * 12})
            assert request.headers["accept"] == "text/event-stream"
            return httpx2.Response(200, headers={"Content-Type": "text/event-stream"}, stream=stream)

        async def resolve(host: str, port: int) -> tuple[object, ...]:
            return (ip_address(_IP),)

        client = SafeUpstreamJsonClient(transport=httpx2.MockTransport(handler), resolver=resolve)
        gateway, provider = _gateway(_profile(top_p=0.8, seed=0), client)
        async def receive(text: str) -> None:
            body.append(text)
            seen.set()
        await provider.astart()
        try:
            with bind_model_content(receive):
                turn = await gateway.generate_turn(_request())
            assert stream.closed and body == ["中文首段"]
            assert turn.usage.input_tokens == 12 and turn.usage.output_tokens == 8
            assert [call.call_ref for call in turn.message.tool_calls] == ["call_a", "call_b"]
            assert [call.tool_ref for call in turn.message.tool_calls] == ["lookup", "lookup"]
            assert json.loads(turn.message.tool_calls[0].arguments_json) == {"query": "甲"}
            assert "私有推理" not in repr(turn)
            assert observed[1]["top_p"] == 0.8 and observed[1]["seed"] == 0
            assert "top_p" not in observed[0] and "seed" not in observed[0]
            for key in observed[0]:
                assert observed[0][key] == observed[1][key]
            continuation = replace(_request(), messages=(*_request().messages, turn.message,
                ModelMessage(role=MessageRole.TOOL, content_text="甲", tool_call_ref="call_a", tool_ref="lookup"),
                ModelMessage(role=MessageRole.TOOL, content_text="乙", tool_call_ref="call_b", tool_ref="lookup")))
            payload = provider._payload(continuation, generation=provider._profile.generation)
            messages = payload["messages"]
            assert isinstance(messages, list)
            assert messages[1]["reasoning"] == "私有推理"
            assert messages[2]["tool_call_id"] == "call_a"
        finally:
            await provider.aclose()
    asyncio.run(scenario())


@pytest.mark.parametrize("adapter,error_type,cancel_owner", [
    ("vllm", TaskAuthorizationUnavailable, False),
    ("ollama", TaskAuthorizationDenied, False),
    ("vllm", TimeoutError, False),
    ("ollama", OverflowError, False),
    ("vllm", TaskLeaseLost, False),
    ("ollama", asyncio.CancelledError, False),
    ("vllm", TaskAuthorizationDenied, True),
])
def test_receiver_failure_crosses_registered_transport_without_reclassification(
    adapter: str, error_type: type[BaseException], cancel_owner: bool, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """正文接收失败跨任务日志保留业务裁决；真实取消优先，原响应关闭且生成不重发。"""
    async def scenario() -> None:
        failure = error_type("synthetic-receiver-failure")
        cause, context = ValueError("synthetic-cause"), LookupError("synthetic-context")
        failure.__cause__, failure.__context__ = cause, context
        closing, release = asyncio.Event(), asyncio.Event()
        paths: list[str] = []
        is_vllm = adapter == "vllm"

        class Stream(httpx2.AsyncByteStream):
            closed = False
            receiving = False

            async def __aiter__(self) -> AsyncIterator[bytes]:
                self.receiving = True
                if is_vllm:
                    yield ("data: " + _chunk({"role": "assistant", "content": "正文"}) + "\n\n").encode()
                else:
                    yield json.dumps({"model": "model_unit", "done": False,
                                      "message": {"role": "assistant", "content": "正文"}}).encode() + b"\n"
                raise AssertionError("接收失败后不得继续读取响应")

            async def aclose(self) -> None:
                closing.set()
                if cancel_owner:
                    await release.wait()
                self.closed = True

        stream = Stream()

        def handler(request: httpx2.Request) -> httpx2.Response:
            paths.append(request.url.path)
            if request.url.path == "/tokenize":
                return httpx2.Response(200, json={"count": 12, "max_model_len": 262144, "tokens": [1] * 12})
            return httpx2.Response(200, headers={"Content-Type": (
                "text/event-stream" if is_vllm else "application/x-ndjson")}, stream=stream)

        async def resolve(host: str, port: int) -> tuple[object, ...]:
            return (ip_address(_IP),)

        async def receive(text: str) -> None:
            raise failure

        module = vllm_module if is_vllm else ollama_module
        provider_ref = VLLM_CHAT_HTTP_PROVIDER_REF if is_vllm else OLLAMA_NATIVE_HTTP_PROVIDER_REF
        endpoint = "/v1/chat/completions" if is_vllm else "/api/chat"
        options = {"endpoint_url": f"http://{_HOST}{endpoint}", "model_id": "model_unit",
                   "allowed_hosts": _HOST, "allowed_ip_cidrs": _CIDR, "tools": "true"}
        if is_vllm:
            options.update(context_length="262144")
        settings = build_model_provider_settings(provider_ref=provider_ref, timeout_seconds=5, temperature=0.1,
                                                 provider_options=options)
        client = SafeUpstreamJsonClient(transport=httpx2.MockTransport(handler), resolver=resolve)
        monkeypatch.setattr(module, "SafeUpstreamJsonClient", lambda: client)
        plan = prepare_model_provider_plan(settings, registry=DEFAULT_MODEL_PROVIDER_REGISTRY)
        provider = build_model_provider(plan)
        assert provider is not None and plan.compiled_contract is not None
        gateway = NativeModelGateway(provider=provider, contract=plan.compiled_contract,
            admission=ModelResourceAdmission(), new_ref=lambda kind: kind + "_" + "a" * 32)

        async def generate() -> None:
            with bind_model_content(receive):
                await gateway.generate_turn(_request())

        await provider.astart()
        try:
            if not cancel_owner and error_type in {
                TaskAuthorizationDenied, TaskAuthorizationUnavailable, TaskLeaseLost,
            }:
                runner, store, authorization, _, run = await setup_run(gateway)

                async def authorize(*args: object, **kwargs: object) -> None:
                    """仅在真实正文到达后的草稿授权边界注入失败，不阻断任务领取和模型派发。"""
                    if stream.receiving:
                        raise failure

                monkeypatch.setattr(authorization, "authorize", authorize)
                result = await runner.run(run)
                expected = {
                    TaskAuthorizationDenied: (TaskState.REVOKED, "authorization_revoked"),
                    TaskAuthorizationUnavailable: (TaskState.WAITING_INPUT, "reauthorization_unavailable"),
                    TaskLeaseLost: (TaskState.RUNNING, None),
                }
                assert (result.state, result.reason) == expected[error_type]
                assert result.round.model_calls == 1 and result.result is None
                steps = [step for step in store.journal[run.task_ref] if step.kind == "model"]
                assert len(steps) == 1 and len(steps[0].dispatches) == 1
                assert steps[0].state != "completed" and steps[0].error_code != "model_not_dispatched"
                assert steps[0].result_json is None
                stored = store.runs[run.task_ref]
                if error_type is TaskAuthorizationDenied:
                    assert stored.runtime_state is None and stored.claim_ref is None
                else:
                    snapshot = RUNTIME_SNAPSHOT.validate_json(stored.runtime_state or "null")
                    assert snapshot.job(snapshot.root_ref).model_inflight
                    assert (stored.claim_ref is None) is (error_type is TaskAuthorizationUnavailable)
            else:
                call = asyncio.create_task(generate())
                if cancel_owner:
                    await asyncio.wait_for(closing.wait(), 1)
                    call.cancel("synthetic-owner-cancelled")
                with pytest.raises(asyncio.CancelledError if cancel_owner else error_type) as caught:
                    await call
                if cancel_owner:
                    assert caught.value.args == ("synthetic-owner-cancelled",)
                else:
                    assert caught.value is failure
            if not cancel_owner and isinstance(failure, Exception):
                assert failure.__cause__ is cause and failure.__context__ is context
        finally:
            release.set()
            await provider.aclose()
        assert stream.closed
        assert paths == (["/tokenize", endpoint] if is_vllm else [endpoint])

    asyncio.run(scenario())


def test_agent_system_context_compiles_once_for_tokenize_and_generation() -> None:
    """约束和历史后的能力说明编译为同一条 system；分词与生成均保留原顺序。"""
    messages = (
        ModelMessage(role=MessageRole.SYSTEM, content_text="执行约束"),
        ModelMessage(role=MessageRole.USER, content_text="旧问题"),
        ModelMessage(role=MessageRole.ASSISTANT, content_text="旧回答"),
        ModelMessage(role=MessageRole.SYSTEM, content_text="当前知识关闭，旧历史不授予资料访问权限。"),
        ModelMessage(role=MessageRole.USER, content_text="请回答42"),
    )
    job = RuntimeJob(job_ref="trc_context_projection", goal="请回答42", messages=messages)
    observation = HostToolObservation("time_calibration", "23:59:59")
    projected = replace(project_model_request(job, _request().tools, 262144).request,
                        host_observation=observation)
    assert projected.messages == messages

    async def scenario() -> None:
        observed: list[dict[str, object]] = []

        def handler(request: httpx2.Request) -> httpx2.Response:
            payload = json.loads(request.content)
            observed.append(payload)
            wire = payload["messages"]
            if [i for i, item in enumerate(wire) if item["role"] == "system"] != [0]:
                return httpx2.Response(400, json={"error": "System message must be at the beginning."})
            if request.url.path == "/tokenize":
                return httpx2.Response(200, json={"count": 12, "max_model_len": 262144, "tokens": [1] * 12})
            return httpx2.Response(200, headers={"Content-Type": "text/event-stream"},
                stream=_Stream([_chunk({"role": "assistant", "content": "42"}), _chunk({}, "stop"),
                                _usage(), "[DONE]"]))

        async def resolve(host: str, port: int) -> tuple[object, ...]:
            return (ip_address(_IP),)

        client = SafeUpstreamJsonClient(transport=httpx2.MockTransport(handler), resolver=resolve)
        gateway, provider = _gateway(_profile(), client)
        await provider.astart()
        try:
            turn = await gateway.generate_turn(projected)
            assert turn.message.content_text == "42"
            assert len(observed) == 2 and observed[0]["messages"] == observed[1]["messages"]
            wire = observed[0]["messages"]
            assert isinstance(wire, list)
            assert wire[0]["content"] == "\n\n".join(
                message.content_text for message in projected.messages if message.role is MessageRole.SYSTEM)
            assert wire[1:-2] == [{"role": item.role.value, "content": item.content_text}
                               for item in messages if item.role is not MessageRole.SYSTEM]
            call = wire[-2]["tool_calls"][0]
            assert wire[-2]["role"] == "assistant" and call["function"]["name"] == observation.tool_ref
            assert wire[-1] == {"role": "tool", "content": observation.content_text,
                                "name": observation.tool_ref, "tool_call_id": call["id"]}
            offered = observed[1]["tools"]
            assert isinstance(offered, list)
            assert all(tool["function"]["name"] != observation.tool_ref for tool in offered)
            assert job.messages == messages
        finally:
            await provider.aclose()
    asyncio.run(scenario())


@pytest.mark.parametrize("options", [
    {"top_p": "NaN"}, {"top_p": "Infinity"}, {"top_p": "0"}, {"top_p": "1.1"},
    {"top_p": "0 .8"}, {"seed": "-1"}, {"seed": "0.0"}, {"seed": str(2**63)},
])
def test_sampling_options_reject_invalid_configuration(options: dict[str, str]) -> None:
    """非有限概率和不合法种子在纯配置阶段失败，不等到真实派发。"""
    with pytest.raises(ValueError):
        _profile(**options)


def test_sampling_options_change_configuration_but_share_service_capacity() -> None:
    """不同采样参数不能冒充相同运行配置，也不能拆成独立 GPU 容量绑定。"""
    default, frozen, equivalent = _profile(), _profile(top_p=0.8, seed=0), _profile(top_p=0.80, seed=0)
    assert default.generation.top_p == 0.95 and default.generation.seed == 0
    assert frozen.model_config_ref != default.model_config_ref
    assert equivalent.model_config_ref == frozen.model_config_ref
    assert default.resource_ref == frozen.resource_ref == equivalent.resource_ref


def test_four_profiles_share_client_and_compile_identical_tokenize_template(monkeypatch: pytest.MonkeyPatch) -> None:
    """并行四档经真实注册包装器派发，各自参数隔离，连接和容量保持同一所有者。"""
    async def scenario() -> None:
        observed: dict[str, list[dict[str, object]]] = {}
        clients: list[SafeUpstreamJsonClient] = []

        def handle(request: httpx2.Request) -> httpx2.Response:
            payload = json.loads(request.content)
            mode = payload["messages"][0]["content"]
            observed.setdefault(mode, []).append(payload)
            if request.url.path == "/tokenize":
                return httpx2.Response(200, json={"count": 12, "max_model_len": 65536, "tokens": [1] * 12})
            return httpx2.Response(200, headers={"Content-Type": "text/event-stream"},
                stream=_Stream([_chunk({"role": "assistant", "content": "结果"}),
                                _chunk({}, "stop"), _usage(), "[DONE]"]))

        async def resolve(host: str, port: int) -> tuple[object, ...]:
            return (ip_address(_IP),)

        def create() -> SafeUpstreamJsonClient:
            client = SafeUpstreamJsonClient(transport=httpx2.MockTransport(handle), resolver=resolve)
            clients.append(client)
            return client

        monkeypatch.setattr(vllm_module, "SafeUpstreamJsonClient", create)
        plan = prepare_model_provider_plan(build_model_provider_settings(
            provider_ref=VLLM_CHAT_HTTP_PROVIDER_REF, timeout_seconds=30, temperature=0.2,
            provider_options={"endpoint_url": f"http://{_HOST}/v1/chat/completions", "model_id": "model_unit",
                "allowed_hosts": _HOST, "allowed_ip_cidrs": _CIDR,
                "tools": "true", "structured_output": "true",
                "template_profile": "qwen", "context_length": "65536"}),
            registry=DEFAULT_MODEL_PROVIDER_REGISTRY)
        provider = build_model_provider(plan)
        assert provider is not None and isinstance(plan.compiled_profile, VllmModelProviderProfile)
        original = plan.compiled_profile
        admission = ModelResourceAdmission(max_concurrency=4)
        await provider.astart()
        try:
            gateways = []
            for generation in initial_model_generations():
                profile = original.bind_generation(generation)
                contract = ModelProviderCompiledContract(provider_ref=profile.provider_ref,
                    model_config_ref=profile.model_config_ref, resource_ref=profile.resource_ref,
                    timeout_seconds=profile.timeout_seconds, temperature=profile.temperature)
                gateways.append(NativeModelGateway(provider=provider, contract=contract, admission=admission,
                    generation=generation, new_ref=lambda kind: kind + "_" + uuid4().hex))
            await asyncio.gather(*(gateway.generate_turn(_request(generation.mode.value))
                for gateway, generation in zip(gateways, initial_model_generations(), strict=True)))
            assert len(clients) == 1
            for generation in initial_model_generations():
                tokenize, generate = observed[generation.mode.value]
                assert all(generate[key] == value for key, value in tokenize.items())
                assert generate["max_tokens"] == generation.max_output_tokens
                assert generate["temperature"] == generation.temperature
                assert generate["top_p"] == generation.top_p
                assert generate["presence_penalty"] == generation.presence_penalty
                template = generate["chat_template_kwargs"]
                assert isinstance(template, dict)
                assert template["enable_thinking"] is (generation.mode is not ReasoningMode.OFF)
                assert template["preserve_thinking"] is True
                if generation.mode is ReasoningMode.OFF:
                    assert "reasoning_effort" not in template
                else:
                    assert template["reasoning_effort"] == generation.mode.value
            assert original.timeout_seconds == 30 and original.temperature == 0.2
        finally:
            await provider.aclose()
    asyncio.run(scenario())


@pytest.mark.parametrize("mode", ["body-tools", "tools-only", "missing-done", "invalid-json", "length-tools"])
def test_gateway_milestones_follow_public_content_and_validated_tool_terminal(
    monkeypatch: pytest.MonkeyPatch, mode: str,
) -> None:
    """真实分片证明推理不计正文、参数不能提前可用，缺失终态和无效 JSON 不产生工具就绪。"""
    clock = 0
    diagnostics: list[DiagnosticEvent] = []
    monkeypatch.setattr(native_module, "monotonic_ns", lambda: clock)

    def emit(event: DiagnosticEvent) -> None:
        diagnostics.append(event)

    def context(event: DiagnosticEvent) -> dict[str, object]:
        assert isinstance(event.context, dict)
        return event.context

    body = mode != "tools-only"
    valid = mode in {"body-tools", "tools-only"}
    usage = json.loads(_usage())
    if mode == "body-tools":
        usage["usage"]["completion_tokens_details"] = {"reasoning_tokens": 3}
    frames = [
        _chunk({"role": "assistant", "content": "", "reasoning": ""}),
        _chunk({"role": "assistant", "content": "", "reasoning": "private-reasoning"}),
        _chunk({"content": "public-body" if body else ""}),
        _chunk({"content": "public-tail" if body else "", "tool_calls": [{
            "index": 0, "id": "call_secret", "type": "function", "function": {
            "name": "lookup", "arguments": '{"query":"secret-argument"}' if mode != "invalid-json" else '{"query":',
        }}]}),
        _chunk({}, "length" if mode == "length-tools" else "tool_calls"), json.dumps(usage),
    ]
    if mode != "missing-done":
        frames.append("[DONE]")

    class TimedStream(_Stream):
        async def __aiter__(self) -> AsyncIterator[bytes]:
            """每帧到达推进时钟；最终帧之前不得发布参数已完整可用。"""
            nonlocal clock
            for frame in self.events:
                assert not any(context(event).get("phase") == "tool_parameters_ready" for event in diagnostics)
                clock += 10_000_000
                yield ("data: " + frame + "\n\n").encode()

    async def scenario() -> None:
        nonlocal clock
        stream = TimedStream(frames)
        received: list[str] = []

        def handler(request: httpx2.Request) -> httpx2.Response:
            nonlocal clock
            if request.url.path == "/tokenize":
                clock += 7_000_000
                return httpx2.Response(200, json={"count": 12, "max_model_len": 262144, "tokens": [1] * 12})
            return httpx2.Response(200, headers={"Content-Type": "text/event-stream"}, stream=stream)

        async def resolve(host: str, port: int) -> tuple[object, ...]:
            return (ip_address(_IP),)

        async def receive(text: str) -> None:
            received.append(text)

        client = SafeUpstreamJsonClient(transport=httpx2.MockTransport(handler), resolver=resolve)
        gateway, provider = _gateway(_profile(), client, emit)
        await provider.astart()
        try:
            with bind_model_content(receive):
                if valid:
                    await gateway.generate_turn(_request())
                else:
                    with pytest.raises(ModelUnavailable):
                        await gateway.generate_turn(_request())
                before = len(diagnostics)
                await emit_model_content("outside-call")
                assert len(diagnostics) == before
            assert received == (["public-body", "public-tail"] if body else []) + ["outside-call"]
        finally:
            await provider.aclose()
        assert stream.closed

    asyncio.run(scenario())
    phases = {str(context(event)["phase"]): event for event in diagnostics}
    assert ("first_public_content" in phases) == body
    assert ("tool_parameters_ready" in phases) == valid
    assert context(phases["first_generation"])["duration_ms"] == 27
    if body:
        assert context(phases["first_public_content"])["duration_ms"] == 37
        assert sum(context(event)["phase"] == "first_public_content" for event in diagnostics) == 1
    if valid:
        assert context(phases["tool_parameters_ready"])["duration_ms"] == 77
    assert phases["provider_execution"].status == ("succeeded" if valid else "failed")
    summary = context(phases["provider_execution"])
    assert summary["provider_precheck_ms"] == 7 and summary["request_first_generation_ms"] == 20
    assert summary["content_chunk_count"] == (2 if body else 0)
    assert summary["generation_event_count"] == (3 if body else 2)
    assert ("request_first_content_ms" in summary) == body
    if body:
        assert summary["request_first_content_ms"] == 30
    assert summary["input_token_count"] == 12 and summary["output_token_count"] == 8
    assert summary["token_count_source"] == "provider"
    assert summary.get("reasoning_token_count") == (3 if mode == "body-tools" else None)
    assert "body_token_count" not in summary
    assert all(event.trace_id == "trc_vllm_unit" and event.operation_id == "minv_" + "a" * 32
               and type(context(event)["duration_ms"]) is int for event in diagnostics)
    assert not any(secret in repr(diagnostics) for secret in ("private-reasoning", "public-body", "secret-argument"))


@pytest.mark.parametrize("count,maximum,tokens,error", [
    pytest.param(262020, 262144, None, ModelInputTooLarge, id="capacity"),
    pytest.param(12, 65536, None, ModelNotDispatched, id="service-context-drift"),
    pytest.param(12, 262144, [], ModelNotDispatched, id="incompatible-tokenize"),
    pytest.param(True, 262144, [], ModelNotDispatched, id="invalid-count-type"),
])
def test_tokenize_rejection_has_zero_chat_dispatch(count: int, maximum: int,
        tokens: list[int] | None, error: type[Exception]) -> None:
    """超限不是生成结果未知；tokenize 合同变化也不会隐式估算后继续。"""
    async def scenario() -> None:
        calls = []
        def handler(request: httpx2.Request) -> httpx2.Response:
            calls.append(request.url.path)
            return httpx2.Response(200, json={"count": count, "max_model_len": maximum,
                                            "tokens": [1] * count if tokens is None else tokens})
        async def resolve(host: str, port: int) -> tuple[object, ...]:
            return (ip_address(_IP),)
        gateway, provider = _gateway(_profile(), SafeUpstreamJsonClient(
            transport=httpx2.MockTransport(handler), resolver=resolve))
        await provider.astart()
        try:
            with pytest.raises(error) as caught:
                await gateway.generate_turn(_request())
            if isinstance(caught.value, ModelInputTooLarge):
                capacity = caught.value.capacity
                assert capacity is not None and capacity.input_tokens == count
                assert capacity.context_tokens == maximum
                assert capacity.output_tokens == _profile().generation.max_output_tokens
            assert calls == ["/tokenize"]
        finally:
            await provider.aclose()
    asyncio.run(scenario())


def test_compilation_and_byte_validation_are_pure_and_keep_default_small() -> None:
    """4 MiB 只由实例显式开启，纯 validator 不触发精确计数 HTTP。"""
    default, larger = _profile(), _profile(max_request_bytes=str(4 * 1024 * 1024))
    assert default.max_request_bytes == 256 * 1024
    assert default.model_config_ref != larger.model_config_ref
    assert default.resource_ref == larger.resource_ref
    assert build_vllm_readiness_contributions(default)[0].target.host == _HOST
    request = _request("文" * 100000)
    default_provider = VllmChatHttpModelProvider(default, SafeUpstreamJsonClient())
    with pytest.raises(ModelInputTooLarge):
        default_provider.validate_native_request(request, temperature=0.1)
    VllmChatHttpModelProvider(larger, SafeUpstreamJsonClient()).validate_native_request(request, temperature=0.1)
    with pytest.raises(ModelProviderConfigurationError):
        _profile(max_request_bytes=str(4 * 1024 * 1024 + 1))
    assert DEFAULT_MODEL_PROVIDER_REGISTRY.require_registration(
        VLLM_CHAT_HTTP_PROVIDER_REF).provider_ref == VLLM_CHAT_HTTP_PROVIDER_REF


def test_second_http_cannot_receive_a_fresh_timeout(monkeypatch: pytest.MonkeyPatch) -> None:
    """分词用完绝对预算后停止，不能启动生成或重新获得 timeout。"""
    clock = iter([1.0, 1.1, 7.0])
    monkeypatch.setattr(vllm_module, "monotonic", lambda: next(clock))
    async def scenario() -> None:
        calls = []
        def handler(request: httpx2.Request) -> httpx2.Response:
            calls.append(request.url.path)
            return httpx2.Response(200, json={"count": 12, "max_model_len": 262144, "tokens": [1] * 12})
        async def resolve(host: str, port: int) -> tuple[object, ...]:
            return (ip_address(_IP),)
        gateway, provider = _gateway(_profile(), SafeUpstreamJsonClient(
            transport=httpx2.MockTransport(handler), resolver=resolve))
        await provider.astart()
        try:
            with pytest.raises(ModelNotDispatched):
                await gateway.generate_turn(_request())
            assert calls == ["/tokenize"]
        finally:
            await provider.aclose()
    asyncio.run(scenario())


def test_tokenize_http_refusal_remains_not_dispatched() -> None:
    """服务缺少分词能力时明确阻断；不能回退本地估算或把生成结果标为未知。"""
    async def scenario() -> None:
        calls = []
        def handler(request: httpx2.Request) -> httpx2.Response:
            calls.append(request.url.path)
            return httpx2.Response(404, json={"error": "tokenize unavailable"})
        async def resolve(host: str, port: int) -> tuple[object, ...]:
            return (ip_address(_IP),)
        gateway, provider = _gateway(_profile(), SafeUpstreamJsonClient(
            transport=httpx2.MockTransport(handler), resolver=resolve))
        await provider.astart()
        try:
            with pytest.raises(ModelNotDispatched, match="input_precheck_failed"):
                await gateway.generate_turn(_request())
            assert calls == ["/tokenize"]
        finally:
            await provider.aclose()
    asyncio.run(scenario())


def test_plain_template_is_default_even_when_name_looks_like_a_specific_model() -> None:
    """未声明扩展时不接收专用字段，也不能把旧任务的模板能力带入新服务。"""
    settings = build_model_provider_settings(
        provider_ref=VLLM_CHAT_HTTP_PROVIDER_REF, timeout_seconds=30, temperature=0.2,
        provider_options={"endpoint_url": f"http://{_HOST}/v1/chat/completions", "model_id": "Qwen-unit",
                          "allowed_hosts": _HOST, "allowed_ip_cidrs": _CIDR, "context_length": "8192"})
    plain = compile_vllm_model_provider_profile(settings)
    assert plain.capabilities.modes == (ReasoningMode.OFF,)
    assert not plain.generation.preserve_thinking
    provider = VllmChatHttpModelProvider(plain, SafeUpstreamJsonClient())
    assert not plain.capabilities.tools and not plain.capabilities.structured_output
    with pytest.raises(ValueError, match="工具调用"):
        provider._payload(_request(), generation=plain.generation)
    payload = provider._payload(replace(_request(), tools=()), generation=plain.generation)
    assert "chat_template_kwargs" not in payload and "tools" not in payload
    with pytest.raises(ValueError, match="思考模式"):
        plain.bind_generation(replace(plain.generation, mode=ReasoningMode.MEDIUM))
    with pytest.raises(ValueError, match="续推材料"):
        plain.bind_generation(replace(plain.generation, preserve_thinking=True))


def test_binary_template_only_sends_the_declared_switch_and_has_distinct_identity() -> None:
    """同名同端点使用不同协议时不复用生成身份，物理资源额度仍共享。"""
    toggle = _profile(template_profile="thinking")
    plain = _profile(template_profile="standard")
    assert toggle.capabilities.modes == (ReasoningMode.OFF, ReasoningMode.MEDIUM)
    provider = VllmChatHttpModelProvider(toggle, SafeUpstreamJsonClient())
    assert provider._payload(_request(), generation=toggle.generation)["chat_template_kwargs"] == {
        "enable_thinking": True}
    assert provider._payload(_request(), generation=plain.generation)["chat_template_kwargs"] == {
        "enable_thinking": False}
    assert toggle.bind_generation(plain.generation).model_config_ref != plain.model_config_ref
    assert toggle.resource_ref == plain.resource_ref
    with pytest.raises(ValueError, match="思考模式"):
        toggle.bind_generation(replace(toggle.generation, mode=ReasoningMode.XHIGH))


def test_capability_mismatch_fails_before_tokenization() -> None:
    """缺少必需功能的请求不能静默去掉工具或响应合同。"""
    profile = _profile(tools="false", structured_output="false")
    provider = VllmChatHttpModelProvider(profile, SafeUpstreamJsonClient())
    with pytest.raises(ValueError, match="工具调用"):
        provider._payload(_request(), generation=profile.generation)
    plain = replace(_request(), tools=())
    structured = StructuredModelRequest(trace_id=plain.trace_id, max_input_bytes=plain.max_input_bytes,
        messages=plain.messages, response_schema_json='{"type":"object"}')
    assert not profile.capabilities.tools and not profile.capabilities.structured_output
    with pytest.raises(ValueError, match="结构化输出"):
        provider._payload(structured, generation=profile.generation)
    with pytest.raises(ModelProviderConfigurationError):
        _profile(template_profile="guess")
    with pytest.raises(ModelProviderConfigurationError):
        _profile(tools="optional")


@pytest.mark.parametrize(("case", "expected"), [
    ("complete", "verified"), ("empty", "empty_response"), ("partial", "stream_incomplete"),
    ("invalid_window", "protocol_invalid"), ("rejected", "authorization_failed"), ("busy", "capacity_unavailable"),
])
def test_text_probe_checks_token_binding_and_delivered_response(case: str, expected: str) -> None:
    """验证真实解码器，空正文、缺少结束信号与鉴权失败不能冒充通过，不额外发送工具或重试。"""
    from model_gateway.providers.text_check import check_text

    async def run() -> None:
        calls = []
        events = [_chunk({"role": "assistant", "content": " " if case == "empty" else "OK"}),
                  _chunk({}, "stop"), _usage(), "[DONE]"]

        async def handler(request: httpx2.Request) -> httpx2.Response:
            assert "tools" not in json.loads(request.content)
            calls.append(request.url.path)
            if case in ("rejected", "busy"):
                return httpx2.Response(403 if case == "rejected" else 429, json={"error": "refused"})
            if request.url.path == "/tokenize":
                return httpx2.Response(200, json={"count": 12, "tokens": [1] * 12,
                                                  "max_model_len": 262144.0 if case == "invalid_window" else 262144})
            return httpx2.Response(200, headers={"Content-Type": "text/event-stream"},
                                   stream=_Stream(events[:-1] if case == "partial" else events))

        async def resolve(host: str, port: int) -> tuple[object, ...]:
            return (ip_address(_IP),)

        async with SafeUpstreamJsonClient(transport=httpx2.MockTransport(handler), resolver=resolve) as client:
            assert await check_text(_profile(), client, timeout=5) == expected
        if case in ("rejected", "busy", "invalid_window"):
            assert calls == ["/tokenize"]
        else:
            assert calls == ["/tokenize", "/v1/chat/completions"]

    asyncio.run(run())
