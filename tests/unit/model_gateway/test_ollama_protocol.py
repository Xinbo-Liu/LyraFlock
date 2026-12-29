"""Ollama 目标规范化、readiness、原生请求/响应映射和模型输出安全边界测试。"""

from __future__ import annotations

import asyncio
import subprocess
import sys
from dataclasses import replace
from ipaddress import ip_address
from pathlib import Path
from time import monotonic
from types import SimpleNamespace

import httpx2
import pytest

import model_gateway.providers.ollama as ollama_provider
from agent_contracts.foundation.strict_json import dumps_canonical_json
from agent_contracts.runtime.execution_budget import ExecutionBudget, bind_execution_budget
from agent_contracts.runtime.model import (
    ModelFinishReason,
    ModelProviderFailure,
    ModelProviderFailureReason,
    ModelProviderPort,
    ModelProviderResponse,
)
from agent_contracts.runtime.model_configuration import OLLAMA_NATIVE_HTTP_PROVIDER_REF
from agent_contracts.runtime.native_model import (
    MessageRole,
    ModelMessage,
    ModelRequest,
    ModelTurn,
    StructuredModelRequest,
    ToolDefinition,
)
from agent_contracts.runtime.options import ImplementationOptions
from agent_contracts.runtime.tool_catalog import ToolCatalogError
from model_gateway.providers.ollama import (
    OLLAMA_MODEL_PROVIDER_REGISTRATION,
    OllamaNativeHttpModelProvider,
    build_ollama_model_provider,
    build_ollama_readiness_contributions,
    compile_ollama_model_provider_profile,
)
from model_gateway.providers.registry import (
    CompiledModelProviderProfile,
    ModelProviderConfigurationError,
    ModelProviderConfigurationReason,
    ModelProviderRegistry,
)
from model_gateway.settings import ModelProviderRuntimeSettings, build_model_provider_settings
from safe_upstream import SafeUpstreamError, SafeUpstreamErrorReason, SafeUpstreamJsonClient
from tests.unit.model_gateway.model_gateway_test_support import (
    _MODEL_CIDR,
    _MODEL_HOST,
    _build_test_provider,
    _FakeProvider,
    _FakeSafeUpstreamClient,
    _provider_registration,
    _provider_request,
    _settings,
)

_OLLAMA_ENDPOINT_URL = "http://model.invalid/api/chat"


@pytest.mark.parametrize("schema", [
    {"type": "object", "properties": {}, "additionalProperties": False},
    {"type": "object", "properties": {"n": {"type": "integer", "minimum": 1}}},
    {"type": "object", "properties": {"n": {"const": 1}}},
    {"type": "object", "$defs": {"n": {"type": "integer"}}, "properties": {"n": {"$ref": "#/$defs/n"}}},
    {"type": "object", "properties": {"n": False}},
    {"type": "object", "properties": {"n": {"enum": []}}},
    {"type": "object", "properties": {"n": {"anyOf": [{"enum": []}, {"type": "string"}]}}},
    {"type": "object", "properties": {"n": {"enum": [9007199254740993]}}},
    {"type": "object"},
])
def test_external_ollama_schema_rejects_fields_lost_by_native_decoding(schema: dict[str, object]) -> None:
    """官方原生类型会丢失的字段或数值必须在发布前拒绝，不删除关键字冒充支持。"""
    definition = ToolDefinition(tool_ref="external.read", description="读取外部数据",
                                parameters_json=dumps_canonical_json(schema))
    compile_definition = OLLAMA_MODEL_PROVIDER_REGISTRATION.external_tool_definition
    assert compile_definition is not None
    with pytest.raises(ToolCatalogError) as failure:
        compile_definition(definition)
    assert failure.value.code == "model_tool_schema_unsupported"
    assert definition.parameters_json == dumps_canonical_json(schema)


def test_external_ollama_definition_matches_the_actual_chat_payload() -> None:
    """通过准入的嵌套参数使用真实请求编译器；业务字段名和枚举内容不误判为 Schema 关键字。"""
    schema = {"type": "object", "$defs": {"empty": {"enum": []}}, "required": ["minimum"], "properties": {
        "minimum": {"type": "integer", "enum": [1, 2]},
        "selection": {"anyOf": [{"type": "string"}, {"type": "object", "properties": {
            "const": {"type": "string", "enum": ["$ref", "minimum"]}}}]},
        "values": {"type": "array", "items": {"type": "integer", "minimum": 1}},
        "empty_items": {"type": "array", "items": {"enum": []}},
        "no_items": {"type": "array", "items": False},
        "empty_required": {"type": ["object"], "required": [], "properties": {}},
    }}
    definition = ToolDefinition(tool_ref="external.read", description="读取外部数据",
                                parameters_json=dumps_canonical_json(schema))
    compile_definition = OLLAMA_MODEL_PROVIDER_REGISTRATION.external_tool_definition
    assert compile_definition is not None
    compiled = compile_definition(definition)
    request = replace(_provider_request("读取数据").native_request, tools=(definition,))
    client = _FakeSafeUpstreamClient({})
    settings = _ollama_settings(tools="true", structured_output="true")
    provider = OllamaNativeHttpModelProvider(compile_ollama_model_provider_profile(settings), client)
    payload = provider._native_payload(request, temperature=0.1)
    assert payload["tools"] == [compiled] == [{"type": "function", "function": {
        "name": "external.read", "description": "读取外部数据", "parameters": schema}}]
    assert not client.calls
    structured = StructuredModelRequest(trace_id=request.trace_id, messages=request.messages,
                                        response_schema_json='{"type":"object"}')
    formatted = provider._native_payload(structured, temperature=0.1)
    assert formatted["format"] == {"type": "object"} and "tools" not in formatted
    assert "format" not in payload


def _ollama_settings(**capabilities: str) -> ModelProviderRuntimeSettings:
    """构造 Ollama 完整实现参数；中立共享 fixture 保持空 options。"""
    return build_model_provider_settings(
        provider_ref=OLLAMA_NATIVE_HTTP_PROVIDER_REF,
        timeout_seconds=1.0,
        temperature=0.1,
        provider_options={
            "endpoint_url": _OLLAMA_ENDPOINT_URL,
            "model_id": "model_unit",
            "allowed_hosts": _MODEL_HOST,
            "allowed_ip_cidrs": _MODEL_CIDR,
            **capabilities,
        },
    )


def test_ollama_compiled_reference_normalizes_url_default_port_and_numeric_forms() -> None:
    """等价 URL 大小写、显式默认端口和 int/float 配置必须归并到同一 compiled 指纹。"""

    first = build_model_provider_settings(
        provider_ref=OLLAMA_NATIVE_HTTP_PROVIDER_REF,
        timeout_seconds=1,
        temperature=0,
        provider_options={
            "endpoint_url": "HTTP://MODEL.INVALID:80/api/chat",
            "model_id": "model_unit",
            "allowed_hosts": "MODEL.INVALID:80",
            "allowed_ip_cidrs": _MODEL_CIDR,
        },
    )
    second = build_model_provider_settings(
        provider_ref=OLLAMA_NATIVE_HTTP_PROVIDER_REF,
        timeout_seconds=1.0,
        temperature=0.0,
        provider_options={
            "endpoint_url": _OLLAMA_ENDPOINT_URL,
            "model_id": "model_unit",
            "allowed_hosts": "model.invalid",
            "allowed_ip_cidrs": _MODEL_CIDR,
        },
    )

    assert (
        compile_ollama_model_provider_profile(first).model_config_ref
        == compile_ollama_model_provider_profile(second).model_config_ref
    )


def test_ollama_readiness_spec_contains_only_transport_neutral_parsed_target() -> None:
    """Ollama readiness 贡献不得把 HTTP URL、path 或字符串 CIDR 泄漏到通用契约。"""

    profile = compile_ollama_model_provider_profile(_ollama_settings())

    contributions = build_ollama_readiness_contributions(profile)

    assert len(contributions) == 1
    contribution = contributions[0]
    assert contribution.check_ref == "upstream"
    spec = contribution.target
    assert spec.host == _MODEL_HOST
    assert spec.port == 80
    assert spec.allowed_ip_networks == profile.allowed_ip_cidrs
    assert spec.use_tls is False
    assert not hasattr(spec, "url")
    assert not hasattr(spec, "allowed_paths")
    assert not hasattr(spec, "allowed_ip_cidrs")


def test_ollama_provider_starts_its_owned_json_client() -> None:
    """Ollama provider 启动必须显式创建业务 JSON 连接池，readiness 探针不承担该生命周期。"""

    client = _FakeSafeUpstreamClient({})
    provider = OllamaNativeHttpModelProvider(
        compile_ollama_model_provider_profile(_ollama_settings()),
        client,
    )

    asyncio.run(provider.astart())

    assert client.start_count == 1


@pytest.mark.parametrize(
    ("output_text", "finish_reason", "message"),
    (
        ("x" * (1024 * 1024 + 1), ModelFinishReason.STOP, "1 MiB"),
        ("\ud800", ModelFinishReason.STOP, "UTF-8"),
        ("错误终态", ModelFinishReason.ERROR, "stop 或 length_limit"),
        ("超时终态", ModelFinishReason.TIMEOUT, "stop 或 length_limit"),
    ),
    ids=("oversized_utf8", "invalid_utf8", "error_terminal", "timeout_terminal"),
)
def test_provider_response_enforces_global_utf8_size_and_success_terminal_contract(
    output_text: str,
    finish_reason: ModelFinishReason,
    message: str,
) -> None:
    """非 HTTP provider 也必须遵守统一响应字节上限与成功终态闭集。"""

    with pytest.raises(ValueError, match=message):
        request = _provider_request()
        ModelProviderResponse(
            output_text=output_text,
            request_hash=request.request_hash,
            provider_input_hash=request.provider_input_hash,
            finish_reason=finish_reason,
            adapter_ref="native_chat_sdk_v1",
            native_turn=ModelTurn(message=ModelMessage(role=MessageRole.ASSISTANT, content_text="有效轮次")),
        )


def test_importing_neutral_provider_registry_does_not_load_catalog_or_ollama() -> None:
    """通用注册表导入必须保持实现中立，不能借包初始化隐式加载默认 catalog 或 Ollama。"""

    probe = subprocess.run(
        [
            sys.executable,
            "-I",
            "-B",
            "-c",
            (
                "import sys; sys.path.insert(0, sys.argv[1]); import model_gateway.providers.registry; "
                "assert 'model_gateway.providers.catalog' not in sys.modules; "
                "assert 'model_gateway.providers.ollama' not in sys.modules; "
                "assert 'safe_upstream' not in sys.modules; "
                "assert 'httpx2' not in sys.modules"
            ),
            str(Path(ollama_provider.__file__).resolve().parents[2]),
        ],
        check=False,
        capture_output=True,
        text=True,
        timeout=10,
    )

    assert probe.returncode == 0, probe.stderr


def test_custom_registry_builds_exact_selected_provider_without_ollama_branching() -> None:
    """中立注册表应按 provider_ref 选择工厂，不让上层写死 Ollama 条件。"""

    created: list[CompiledModelProviderProfile] = []
    concrete = _FakeProvider(None)

    def factory(profile: CompiledModelProviderProfile) -> ModelProviderPort:
        """记录工厂收到的同一中立配置。"""

        created.append(profile)
        return concrete

    registry = ModelProviderRegistry((_provider_registration("custom_http_v1", factory),))
    settings = _settings(provider_ref="custom_http_v1")
    provider = _build_test_provider(settings, registry=registry)

    assert provider is not None
    asyncio.run(provider.astart())
    assert len(created) == 1
    assert created[0].provider_ref == settings.provider_ref
    assert concrete.start_count == 1


def test_ollama_provider_maps_neutral_request_to_exact_native_payload() -> None:
    """Ollama 协议字段只能由 Ollama provider 生成，并复用注入的安全客户端。"""

    client = _FakeSafeUpstreamClient({"model": "model_unit", "message": {
        "role": "assistant", "content": '{"module":"list_records"}'}, "done": True, "done_reason": "length"})
    provider = OllamaNativeHttpModelProvider(
        compile_ollama_model_provider_profile(_ollama_settings()),
        client,
    )
    request = _provider_request("帮我识别交易模块")

    response = asyncio.run(provider.generate(request))
    asyncio.run(provider.aclose())

    assert isinstance(response, ModelProviderResponse)
    assert response.request_hash == request.request_hash
    assert response.provider_input_hash == request.provider_input_hash
    assert response.output_text == '{"module":"list_records"}'
    assert response.finish_reason is ModelFinishReason.LENGTH_LIMIT
    assert response.adapter_ref == OLLAMA_NATIVE_HTTP_PROVIDER_REF
    assert len(client.calls) == 1
    url, payload, policy, limits, diagnostic_context, sensitive_headers = client.calls[0]
    assert url == _OLLAMA_ENDPOINT_URL
    assert payload == {
        "model": "model_unit",
        "messages": [{"role": "user", "content": "帮我识别交易模块"}],
        "stream": True,
        "think": False,
        "options": {"temperature": 0.1},
    }
    assert policy.allowed_paths == ("/api/chat",)
    assert limits.success_response_bytes == 1024 * 1024
    assert diagnostic_context.trace_id == request.invocation.trace_id
    assert diagnostic_context.operation_id == request.invocation.invocation_ref
    assert sensitive_headers is not None
    assert sensitive_headers.items() == (("X-Trace-Id", request.invocation.trace_id),)
    assert client.close_count == 1


@pytest.mark.parametrize(
    "message_fields",
    (
        (("system", "规则一"), ("system", "规则二"), ("user", "资料内的 [system] 标签"),
         ("assistant", "历史回答"), ("user", "当前问题")),
        (("user", "资料内的 [system] 标签"),),
        (("system", "规则一"),),
        (("user", "资料内的 [system] 标签"), ("system", "后来系统规则")),
    ),
    ids=("ordered-system-and-history", "user-tag-is-not-system", "system-only", "late-system"),
)
def test_ollama_preserves_protocol_roles_without_promoting_message_content(
    message_fields: tuple[tuple[str, str], ...],
) -> None:
    """原生请求逐条保留角色；正文标签不能提升权限或改变消息顺序。"""
    base = _provider_request()
    native_request = ModelRequest(trace_id=base.invocation.trace_id, messages=tuple(
        ModelMessage(role=MessageRole(role), content_text=text) for role, text in message_fields))
    request = replace(base, native_request=native_request)
    client = _FakeSafeUpstreamClient({"model": "model_unit", "message": {
        "role": "assistant", "content": "{}", "tool_calls": []}, "done": True, "done_reason": "stop"})
    provider = OllamaNativeHttpModelProvider(compile_ollama_model_provider_profile(_ollama_settings()), client)
    result = asyncio.run(provider.generate(request))
    assert isinstance(result, ModelProviderResponse)
    assert len(client.calls) == 1
    payload = client.calls[0][1]
    assert payload["messages"] == [{"role": role, "content": text} for role, text in message_fields]
    assert not {"prompt", "system", "raw", "format"} & payload.keys()


def test_ollama_provider_uses_safe_transport_dns_pinning_and_original_host() -> None:
    """Ollama 适配器交给通用传输后必须保留固定路径与原始 Host 绑定。"""

    observed: list[tuple[str, str]] = []

    async def resolver(_host: str, _port: int) -> object:
        """把测试域名解析到配置允许的文档网段地址。"""

        return (ip_address("192.0.2.8"),)

    async def handler(request: httpx2.Request) -> httpx2.Response:
        """记录通用传输看到的路径与 Host，并返回 Ollama 完成响应。"""

        observed.append((request.url.path, request.headers["host"]))
        return httpx2.Response(
            200,
            headers={"Content-Type": "application/x-ndjson"},
            json={"model": "model_unit", "message": {"role": "assistant", "content": "model-unit"},
                  "done": True, "done_reason": "stop"},
        )

    async def scenario() -> ModelProviderResponse | ModelProviderFailure:
        """在独立单 origin 客户端生命周期内执行一次真实协议映射。"""

        async with SafeUpstreamJsonClient(
            resolver=resolver,
            transport=httpx2.MockTransport(handler),
        ) as client:
            provider = OllamaNativeHttpModelProvider(
                compile_ollama_model_provider_profile(_ollama_settings()),
                client,
            )
            return await provider.generate(_provider_request())

    result = asyncio.run(scenario())

    assert isinstance(result, ModelProviderResponse)
    assert result.output_text == "model-unit"
    assert observed == [("/api/chat", _MODEL_HOST)]


@pytest.mark.parametrize("remaining_seconds", (90.0, 240.0))
def test_generation_deadline_reaches_transport_with_root_budget_and_short_connection_caps(
    remaining_seconds: float,
) -> None:
    """长生成截止抵达 HTTP 读取层，但不扩展根预算、连接时限或重试次数。"""
    observed: list[dict[str, float | None]] = []

    async def resolver(_host: str, _port: int) -> object:
        """使用封闭测试网段，不产生真实网络请求。"""
        return (ip_address("192.0.2.8"),)

    async def handler(request: httpx2.Request) -> httpx2.Response:
        """在实际传输边界核验时限，立即返回而不真实等待长模型预算。"""
        observed.append(dict(request.extensions["timeout"]))
        return httpx2.Response(200, headers={"Content-Type": "application/x-ndjson"}, json={
            "model": "model_unit", "message": {
            "role": "assistant", "content": "done"}, "done": True, "done_reason": "stop"})

    async def scenario() -> ModelProviderResponse | ModelProviderFailure:
        """共享原执行截止；安全客户端仍拥有完整请求与响应清理。"""
        async with SafeUpstreamJsonClient(resolver=resolver, transport=httpx2.MockTransport(handler)) as client:
            provider = OllamaNativeHttpModelProvider(
                compile_ollama_model_provider_profile(replace(_ollama_settings(), timeout_seconds=180.0)), client,
            )
            with bind_execution_budget(ExecutionBudget(monotonic() + remaining_seconds)):
                return await provider.generate(_provider_request())

    assert isinstance(asyncio.run(scenario()), ModelProviderResponse)
    assert len(observed) == 1
    timeout = observed[0]
    assert timeout["connect"] == 3.0 and timeout["pool"] == 1.0 and timeout["write"] == 5.0
    read_seconds = timeout["read"]
    ceiling = min(180.0, remaining_seconds)
    assert read_seconds is not None and ceiling - 2.0 < read_seconds <= ceiling - 1.0


@pytest.mark.parametrize(("elapsed", "remaining", "succeeds"), ((31.0, 240.0, True),
                                                              (181.0, 240.0, False),
                                                              (21.0, 20.0, False)))
def test_generation_waits_for_first_byte_only_within_original_deadline(
    monkeypatch: pytest.MonkeyPatch, elapsed: float, remaining: float, succeeds: bool,
) -> None:
    """推进事件循环时钟验证长首字节与根截止，普通用例不真实等待 30 秒。"""
    attempts = 0

    async def scenario() -> ModelProviderResponse | ModelProviderFailure:
        """保留实际 timeout_at 取消机制，仅替换耗时来源为可控单调时钟。"""
        loop = asyncio.get_running_loop()
        real_clock = loop.time
        offset = 0.0

        async def resolver(_host: str, _port: int) -> object:
            """提供已授权的测试目标。"""
            return (ip_address("192.0.2.8"),)

        async def handler(_request: httpx2.Request) -> httpx2.Response:
            """模拟尚无响应头的生成等待，让原绝对截止回调得到调度机会。"""
            nonlocal attempts, offset
            attempts += 1
            offset = elapsed
            await asyncio.sleep(0)
            await asyncio.sleep(0)
            return httpx2.Response(200, headers={"Content-Type": "application/x-ndjson"}, json={
                "model": "model_unit", "message": {
                "role": "assistant", "content": "done"}, "done": True, "done_reason": "stop"})

        with monkeypatch.context() as clock_patch:
            clock_patch.setattr(loop, "time", lambda: real_clock() + offset)
            async with SafeUpstreamJsonClient(resolver=resolver, transport=httpx2.MockTransport(handler)) as client:
                provider = OllamaNativeHttpModelProvider(
                    compile_ollama_model_provider_profile(replace(_ollama_settings(), timeout_seconds=180.0)),
                    client,
                )
                with bind_execution_budget(ExecutionBudget(monotonic() + remaining)):
                    return await provider.generate(_provider_request())

    result = asyncio.run(scenario())
    assert attempts == 1
    if succeeds:
        assert isinstance(result, ModelProviderResponse)
    else:
        assert isinstance(result, ModelProviderFailure)
        assert result.upstream_reason is SafeUpstreamErrorReason.DEADLINE_EXCEEDED


def test_ollama_boundaries_reject_invalid_cidr_and_foreign_profiles(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Ollama 编译保留非法 CIDR 的脱敏原因与异常链，构建和 readiness 拒绝无效 profile。"""

    settings = _ollama_settings()
    invalid_cidr = "192.0.2.1/24"
    with pytest.raises(ModelProviderConfigurationError) as captured:
        compile_ollama_model_provider_profile(
            replace(settings, provider_options=ImplementationOptions.parse({
                **dict(settings.provider_options), "allowed_ip_cidrs": invalid_cidr,
            })),
        )
    assert captured.value.field_ref == "provider_options"
    assert captured.value.reason_code is ModelProviderConfigurationReason.OPTION_INVALID
    assert invalid_cidr not in str(captured.value)
    cause = captured.value.__cause__
    assert isinstance(cause, ValueError)
    assert isinstance(cause.__cause__, ValueError)
    assert invalid_cidr in str(cause.__cause__)

    with pytest.raises(ValueError, match="OllamaModelProviderProfile"):
        OllamaNativeHttpModelProvider(object(), _FakeSafeUpstreamClient({}))
    with pytest.raises(ValueError, match="compiled profile"):
        build_ollama_model_provider(object())
    assert isinstance(
        build_ollama_model_provider(compile_ollama_model_provider_profile(_ollama_settings())),
        OllamaNativeHttpModelProvider,
    )
    with pytest.raises(ValueError, match="compiled profile"):
        build_ollama_readiness_contributions(object())

    profile = compile_ollama_model_provider_profile(_ollama_settings())
    monkeypatch.setattr(ollama_provider, "urlsplit", lambda _value: SimpleNamespace(hostname=None))
    with pytest.raises(ValueError, match="缺少已编译 host"):
        build_ollama_readiness_contributions(profile)


@pytest.mark.parametrize(
    "provider_payload",
    (
        {"done": False, "done_reason": "stop"},
        {"done_reason": "stop"},
        {"done": True, "done_reason": "other"},
        {"done": True, "done_reason": "stop", "error": "failed"},
    ),
)
def test_ollama_provider_rejects_non_terminal_or_ambiguous_success_payloads(
    provider_payload: dict[str, object],
) -> None:
    """Ollama 片段必须收齐明确终态与受支持结束原因，不能把中间块记为完成。

    参数:
        provider_payload（dict[str, object]）表示缺终态、未完成、未知结束原因或矛盾错误的响应。
    """

    provider = OllamaNativeHttpModelProvider(
        compile_ollama_model_provider_profile(_ollama_settings()),
        _FakeSafeUpstreamClient({"model": "model_unit", "message": {
            "role": "assistant", "content": "正文"}, **provider_payload}),
    )
    request = _provider_request()

    result = asyncio.run(provider.generate(request))
    assert isinstance(result, ModelProviderFailure)
    assert result.reason is ModelProviderFailureReason.RESPONSE_CONTRACT_INVALID
    assert result.upstream_reason is None


@pytest.mark.parametrize("response_changes", (
    {"message": None},
    {"message": "private_output_fixture"},
    {"message": {"role": "user", "content": "private_output_fixture"}},
    {"message": {"role": "assistant", "content": 7}},
    {"message": {"role": "assistant", "content": "正文", "thinking": {"private": "fixture"}}},
    {"message": {"role": "assistant", "content": "正文", "tool_calls": "private_tool_fixture"}},
    {"response": "private_legacy_fixture"},
    {"model": "unexpected_model"},
), ids=("missing-message", "nonobject-message", "wrong-role", "nontext-content", "invalid-thinking",
        "invalid-tool-calls", "legacy-response", "wrong-model"))
def test_ollama_rejects_invalid_envelope_without_retry(
    response_changes: dict[str, object],
) -> None:
    """错误角色、模型、工具结构或旧响应均不重试，也不回显私有内容。"""
    client = _FakeSafeUpstreamClient({"model": "model_unit", "message": {
        "role": "assistant", "content": "正文"}, "done": True, "done_reason": "stop", **response_changes})
    provider = OllamaNativeHttpModelProvider(compile_ollama_model_provider_profile(_ollama_settings()), client)
    result = asyncio.run(provider.generate(_provider_request()))
    assert isinstance(result, ModelProviderFailure)
    assert result.reason is ModelProviderFailureReason.RESPONSE_CONTRACT_INVALID
    assert result.attempt_count == 1 and len(client.calls) == 1
    assert client.calls[0][0] == _OLLAMA_ENDPOINT_URL
    assert "private" not in repr(result)


@pytest.mark.parametrize("upstream_reason", tuple(SafeUpstreamErrorReason))
def test_ollama_provider_preserves_each_safe_upstream_reason(
    upstream_reason: SafeUpstreamErrorReason,
) -> None:
    """Ollama 必须逐项保留安全客户端闭集原因，且只在真实 HTTP 失败时携带实际状态。"""

    http_status = 503 if upstream_reason is SafeUpstreamErrorReason.UPSTREAM_HTTP_ERROR else None
    client = _FakeSafeUpstreamClient(
        {},
        failure=SafeUpstreamError(upstream_reason, http_status=http_status),
    )
    provider = OllamaNativeHttpModelProvider(
        compile_ollama_model_provider_profile(_ollama_settings()),
        client,
    )
    result = asyncio.run(provider.generate(_provider_request()))

    assert isinstance(result, ModelProviderFailure)
    assert result.reason is ModelProviderFailureReason.UPSTREAM_FAILED
    assert result.upstream_reason is upstream_reason
    assert result.upstream_http_status == http_status
    assert result.attempt_count == 1


@pytest.mark.parametrize(("tools", "structured"), [(False, False), (False, True), (True, False), (True, True)])
def test_ollama_wire_capabilities_are_independent(tools: bool, structured: bool) -> None:
    """发送前拒绝未登记能力，纯文本请求不会携带可选协议字段。"""
    settings = _ollama_settings(tools=str(tools).lower(), structured_output=str(structured).lower())
    compiled = compile_ollama_model_provider_profile(settings)
    client = _FakeSafeUpstreamClient({})
    provider = OllamaNativeHttpModelProvider(compiled, client)
    request = _provider_request("读取数据").native_request
    payload = provider._native_payload(request, temperature=0.1)
    assert "tools" not in payload and "format" not in payload
    definition = ToolDefinition(tool_ref="lookup", description="读取", parameters_json='{"type":"object"}')
    with_tool = replace(request, tools=(definition,))
    formatted = StructuredModelRequest(trace_id=request.trace_id, messages=request.messages,
                                       response_schema_json='{"type":"object"}')
    for native, allowed, key in ((with_tool, tools, "tools"), (formatted, structured, "format")):
        if allowed:
            assert key in provider._native_payload(native, temperature=0.1)
        else:
            with pytest.raises(ValueError, match="未声明"):
                provider.validate_native_request(native, temperature=0.1)
    assert not client.calls


def test_ollama_tracking_requires_explicit_valid_capabilities() -> None:
    """能力进入服务配置身份，未声明和显式关闭等价，启用任意一项均更新身份。"""
    default = compile_ollama_model_provider_profile(_ollama_settings())
    assert not default.capabilities.tools and not default.capabilities.structured_output
    assert default == compile_ollama_model_provider_profile(_ollama_settings(tools="false", structured_output="false"))
    assert len({compile_ollama_model_provider_profile(_ollama_settings(tools=a, structured_output=b)).model_config_ref
                for a in ("true", "false") for b in ("true", "false")}) == 4
    for name in ("tools", "structured_output"):
        with pytest.raises(ModelProviderConfigurationError):
            compile_ollama_model_provider_profile(_ollama_settings(**{name: "yes"}))
