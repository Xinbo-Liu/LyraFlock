"""使用真实 SDK 服务和 Streamable HTTP ASGI 传输验证插件协议与资源边界。"""

from __future__ import annotations

import asyncio
import json
import sys
from collections import Counter
from collections.abc import AsyncIterator
from typing import Any

import httpx2
import pytest
from mcp import ClientSession

from agent_contracts.foundation.strict_json import dumps_canonical_json
from agent_contracts.plugins.models import PluginCallContext, PluginConfiguration, PluginResult, PluginRuntimePort
from agent_contracts.runtime.execution_dispatch import ExternalCallDispatch, ExternalCallKind, bind_dispatch_recorder
from app.infrastructure.plugins.mcp import McpPluginError, McpPluginProvider
from app.infrastructure.plugins.mcp import runtime as mcp_runtime
from app.infrastructure.plugins.mcp.contracts import tool_result as build_result
from app.infrastructure.plugins.mcp.runtime import McpPluginRuntime
from app.schemas.mcp_configuration import McpLimits
from scripts.testing.mcp_fixture import create_mcp_acceptance_app
from tests.mcp_test_support import mcp_configuration

_HOST = "10.20.0.8"
_TOKEN = "synthetic-mcp-fixture-token"


def _configuration(tools: dict[str, str] | None = None) -> PluginConfiguration:
    """固定合成端点和最小权限，测试不读取机器认证环境。"""
    return mcp_configuration(host=_HOST, tools=tools)


def _context() -> PluginCallContext:
    """使用真实单调时钟预算，避免无界等待。"""
    return PluginCallContext("call_fixture", "trace_fixture", asyncio.get_running_loop().time() + 2)


@pytest.mark.platform_linux
@pytest.mark.skipif(sys.platform != "linux", reason="外部 Schema 成功发布需要 Linux 隔离服务")
def test_tools_call_requires_durable_dispatch_before_send() -> None:
    """登记失败原样交回任务所有者，不能归为 MCP 失败，也不能发出 tools/call。"""
    async def scenario() -> None:
        app = create_mcp_acceptance_app(expected_bearer_token=_TOKEN, host=_HOST)
        transport = _ObservedTransport(httpx2.ASGITransport(app=app))
        provider = McpPluginProvider(lambda _ref: _TOKEN, transport_factory=lambda: transport)
        records: list[ExternalCallDispatch] = []
        failure: Exception | None = None

        async def record(dispatch: ExternalCallDispatch) -> None:
            """在传输观察器之前模拟宿主持久化确认，不接受发现请求冒充业务。"""
            assert transport.methods["tools/call"] == 0
            records.append(dispatch)
            if failure is not None:
                raise failure

        async with app.router.lifespan_context(app):
            with bind_dispatch_recorder(record):
                # 发送登记用例共用一次真实发现，给首次启动的隔离进程留出与 HTTP 集成相同的计算预算。
                limits = McpLimits(startup_timeout_seconds=2, call_timeout_seconds=2, schema_timeout_seconds=1.5)
                runtime = await provider.open(mcp_configuration(host=_HOST, limits=limits))
                assert records == []
                try:
                    for failure_type in (ValueError, RuntimeError, TimeoutError):
                        failure = failure_type("synthetic journal unavailable")
                        with pytest.raises(type(failure)) as captured:
                            await runtime.invoke("plugin.internal.read_value", '{"value":"journal"}', _context())
                        assert captured.value is failure
                    failure = None
                    result = await runtime.invoke("plugin.internal.read_value", '{"value":"journal"}', _context())
                    assert result.status == "success"
                finally:
                    await runtime.aclose()
            assert len(records) == 4
            assert all(recorded.kind == ExternalCallKind.PLUGIN and recorded.invocation_ref == "call_fixture"
                       for recorded in records)
            assert transport.methods["tools/call"] == 1
    asyncio.run(scenario())


class _ObservedTransport(httpx2.AsyncBaseTransport):
    """保留真实 ASGI 传输，仅在指定反例注入协议响应并记录调用次数。"""

    def __init__(self, inner: httpx2.AsyncBaseTransport, *, failure: str | None = None) -> None:
        """每个资源独占传输及观察值。"""
        self.inner, self.failure = inner, failure
        self.methods: Counter[str] = Counter()
        self.closed = False

    async def handle_async_request(self, request: httpx2.Request) -> httpx2.Response:
        """无反例时完整交给官方 MCP 服务处理真实请求。"""
        document = json.loads(await request.aread()) if request.method == "POST" else {}
        method = document.get("method", request.method)
        self.methods[method] += 1
        code = None
        # ASGITransport 等待响应结束才交付流；用真实协议拒绝模拟不支持订阅的服务。
        if method == "subscriptions/listen":
            code = -32601
        if self.failure == "legacy" and method == "server/discover":
            code = -32601
        if self.failure == "mismatch" and method == "tools/call":
            code = -32020
        if code is not None:
            return httpx2.Response(400, json={"jsonrpc": "2.0", "id": document["id"],
                "error": {"code": code, "message": "合成协议拒绝"}})
        response = await self.inner.handle_async_request(request)
        if (self.failure in {"cursor", "missing_capability", "recursive_schema", "input-pattern", "output-pattern",
                            "refs", "const", "null", "missing", "invalid-output", "input-required", "claimed",
                            "incomplete-discovery", "incomplete-page"}
                and method in {"tools/list", "server/discover", "tools/call"}):
            payload = json.loads(await response.aread())
            if self.failure == "cursor" and method == "tools/list":
                payload["result"]["tools"] = []
                payload["result"]["nextCursor"] = "same"
            if self.failure == "missing_capability" and method == "server/discover":
                payload["result"]["capabilities"].pop("tools", None)
            if self.failure == "incomplete-discovery" and method == "server/discover":
                payload["result"]["resultType"] = "input_required"
            if self.failure == "incomplete-page" and method == "tools/list":
                if self.methods[method] == 1:
                    payload["result"]["tools"] = []
                    payload["result"]["nextCursor"] = "next-page"
                else:
                    payload["result"]["resultType"] = "task"
            if self.failure == "recursive_schema" and method == "tools/list":
                for tool in payload["result"]["tools"]:
                    tool["inputSchema"] = {"type": "object", "$defs": {"loop": {"$ref": "#/$defs/loop"}},
                                           "properties": {"value": {"$ref": "#/$defs/loop"}}}
            if method == "tools/list":
                selected = next((tool for tool in payload["result"]["tools"] if tool["name"] == "read_value"), None)
                if selected is not None:
                    if self.failure in {"input-pattern", "output-pattern"}:
                        selected["inputSchema" if self.failure == "input-pattern" else "outputSchema"] = {
                            "type": "object", "properties": {"value": {"type": "string", "pattern": "^(a+)+$"}}}
                    if self.failure in {"refs", "invalid-output"}:
                        selected["outputSchema"] = {"$defs": {"value": {"type": "integer"}},
                            "type": "array", "items": {"$ref": "#/$defs/value"}}
                    if self.failure == "const":
                        selected["outputSchema"] = {"$defs": {"value": {"type": "string"}},
                            "const": {"$ref": "#/$defs/value"}}
                    if self.failure in {"null", "missing"}:
                        selected["outputSchema"] = {"type": "null"}
            if method == "tools/call":
                if self.failure in {"input-required", "claimed"}:
                    payload["result"]["resultType"] = "input_required" if self.failure == "input-required" else "task"
                    payload["result"]["requestState"] = "synthetic-continuation"
                if self.failure == "missing":
                    payload["result"].pop("structuredContent", None)
                elif self.failure in {"refs", "const", "null", "invalid-output"}:
                    payload["result"]["structuredContent"] = {
                        "refs": [1, 2], "const": {"$ref": "#/$defs/value"}, "null": None,
                        "invalid-output": ["bad"],
                    }[self.failure]
            await response.aclose()
            return httpx2.Response(200, json=payload)
        return response

    async def aclose(self) -> None:
        """记录真正的连接池终态。"""
        await self.inner.aclose()
        self.closed = True


@pytest.mark.parametrize("method,encoding", [
    ("server/discover", "raw"), ("server/discover", "escaped"),
    ("server/discover", "escaped-tagged"),
    ("tools/list", "raw"), ("tools/list", "escaped"),
    pytest.param("tools/call", "raw", marks=(pytest.mark.platform_linux,
        pytest.mark.skipif(sys.platform != "linux", reason="结果回显检查需要已发布的外部 Schema"))),
    pytest.param("tools/call", "escaped", marks=(pytest.mark.platform_linux,
        pytest.mark.skipif(sys.platform != "linux", reason="结果回显检查需要已发布的外部 Schema"))),
    pytest.param("tools/call", "escaped-tagged", marks=(pytest.mark.platform_linux,
        pytest.mark.skipif(sys.platform != "linux", reason="结果回显检查需要已发布的外部 Schema"))),
    pytest.param("tools/call", "header", marks=(pytest.mark.platform_linux,
        pytest.mark.skipif(sys.platform != "linux", reason="结果回显检查需要已发布的外部 Schema"))),
])
def test_credential_echo_is_rejected_before_catalog_or_result_publication(
    method: str, encoding: str, caplog: pytest.LogCaptureFixture,
) -> None:
    """v1 的元数据、目录和结果共用凭据边界；原始回显跨块，JSON 转义在解码后拒绝。"""
    async def scenario() -> None:
        app = create_mcp_acceptance_app(_TOKEN, host=_HOST)

        class EchoTransport(_ObservedTransport):
            async def handle_async_request(self, request: httpx2.Request) -> httpx2.Response:
                document = json.loads(await request.aread()) if request.method == "POST" else {}
                response = await super().handle_async_request(request)
                if document.get("method") != method:
                    return response
                payload = json.loads(await response.aread())
                await response.aclose()
                if encoding != "header":
                    if method == "server/discover":
                        payload["result"]["instructions"] = _TOKEN
                    elif method == "tools/list":
                        payload["result"]["tools"][0]["description"] = _TOKEN
                    else:
                        payload["result"]["structuredContent"]["value"] = _TOKEN
                    if encoding == "escaped-tagged":
                        payload["result"]["resultType"] = "task"
                content = dumps_canonical_json(payload).encode("utf-8")
                if encoding.startswith("escaped"):
                    content = content.replace(_TOKEN.encode("ascii"), (r"\u0073" + _TOKEN[1:]).encode("ascii"))
                headers = dict(response.headers)
                headers.pop("content-length", None)
                if encoding == "header":
                    headers["x-upstream-echo"] = _TOKEN

                class ResponseStream(httpx2.AsyncByteStream):
                    async def __aiter__(self) -> AsyncIterator[bytes]:
                        if encoding == "raw":
                            split = content.index(_TOKEN.encode("ascii")) + len(_TOKEN) // 2
                            yield content[:split]
                            yield content[split:]
                        else:
                            yield content

                return httpx2.Response(200, stream=ResponseStream(), headers=headers)

        transport = EchoTransport(httpx2.ASGITransport(app=app))
        provider = McpPluginProvider(lambda _ref: _TOKEN, transport_factory=lambda: transport)
        async with app.router.lifespan_context(app):
            if method != "tools/call":
                with pytest.raises(McpPluginError) as failure:
                    await provider.open(_configuration())
                assert failure.value.code == "mcp_credential_echo"
                assert not transport.methods["tools/call"]
            else:
                runtime = await provider.open(_configuration())
                try:
                    result = await runtime.invoke("plugin.internal.read_value", '{"value":"fixture"}', _context())
                    assert result.status == "failed" and result.warnings == ("mcp_credential_echo",)
                    assert result.value_json is None and runtime.health_code == "mcp_credential_echo"
                    assert runtime.refresh_required
                    second = await runtime.invoke("plugin.internal.read_value", '{"value":"fixture"}', _context())
                    assert second.status == "unavailable" and second.warnings == ("mcp_unavailable",)
                    assert transport.methods["tools/call"] == 1
                finally:
                    try:
                        await runtime.aclose()
                    except McpPluginError as error:
                        assert not encoding.startswith("escaped") and error.code == "mcp_resource_failed"
                        await runtime.aclose()
            assert transport.closed and transport.methods["server/discover"] == 1
    asyncio.run(scenario())
    assert _TOKEN not in caplog.text


@pytest.mark.platform_linux
@pytest.mark.skipif(sys.platform != "linux", reason="外部 Schema 成功发布需要 Linux 隔离服务")
@pytest.mark.parametrize("case", ["complete", "local-deadline", "refs", "const", "null", "missing", "invalid-output",
                                 "input-required", "claimed"])
def test_sdk_http_discovers_once_and_keeps_complete_result(
    case: str, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """输出按原根隔离校验；类型化 SDK 不额外编译、重列目录或重发调用。"""
    async def reject_sdk_validation(*_args: object, **_kwargs: object) -> None:
        raise AssertionError("外部 Schema 不得进入 SDK 高层同步验证路径")

    for method in ("list_tools", "call_tool", "validate_tool_result"):
        monkeypatch.setattr(ClientSession, method, reject_sdk_validation)

    async def scenario() -> None:
        app = create_mcp_acceptance_app(_TOKEN, host=_HOST)
        transport = _ObservedTransport(httpx2.ASGITransport(app=app), failure=case)
        provider = McpPluginProvider(lambda _ref: _TOKEN, transport_factory=lambda: transport)
        async with app.router.lifespan_context(app):
            runtime = await provider.open(_configuration())
            try:
                assert isinstance(runtime, McpPluginRuntime) and runtime._client is not None
                assert runtime.catalog_notifications == "unavailable" and not runtime.refresh_required
                assert [item.spec.tool_ref for item in runtime.contributions] == ["plugin.internal.read_value"]
                definition = runtime.contributions[0]
                assert _HOST not in dumps_canonical_json(definition.document())
                assert definition.spec.operations[0].authorization == "scoped"
                assert definition.spec.operations[0].required_scopes == ("ai.conversations.write",)
                dispatches: list[ExternalCallDispatch] = []

                async def record(dispatch: ExternalCallDispatch) -> None:
                    """确认实际 tools/call 前只有一次耐久派发。"""
                    assert transport.methods["tools/call"] == 0
                    dispatches.append(dispatch)

                loop = asyncio.get_running_loop()
                context = PluginCallContext("call_fixture", "trace_fixture", loop.time() + 30)
                with monkeypatch.context() as clock_patch:
                    if case == "local-deadline":
                        original_clock, offset = loop.time, [0.0]

                        async def late_result(*args: Any, **kwargs: Any) -> PluginResult:
                            """完整结果生成后模拟同步收尾耗时，不实际等待。"""
                            value = await build_result(*args, **kwargs)
                            offset[0] += 3.0
                            return value

                        clock_patch.setattr(loop, "time", lambda: original_clock() + offset[0])
                        clock_patch.setattr(mcp_runtime, "tool_result", late_result)
                    with bind_dispatch_recorder(record):
                        result = await runtime.invoke("plugin.internal.read_value", '{"value":"完整业务值"}', context)
                    assert loop.time() < context.deadline_monotonic
                assert len(dispatches) == 1 and dispatches[0].invocation_ref == context.call_id
                if case == "local-deadline":
                    assert result.status == "failed" and result.warnings == ("mcp_outcome_unknown",)
                    assert result.value_json is None
                elif case in {"missing", "invalid-output"}:
                    assert result.status == "failed" and result.warnings == ("mcp_result_invalid",)
                    assert result.value_json is None
                elif case in {"input-required", "claimed"}:
                    assert result.status == "failed" and result.warnings == ("mcp_result_content_unsupported",)
                    assert result.value_json is None
                else:
                    assert result.status == "success"
                    assert result.value_json is not None
                    value = json.loads(result.value_json)
                    assert value["structuredContent"] == {
                        "complete": {"fixture": True, "value": "完整业务值"}, "refs": [1, 2],
                        "const": {"$ref": "#/$defs/value"}, "null": None,
                    }[case]
                    assert value["content"][0]["type"] == "text"
                denied = await runtime.invoke("plugin.internal.excluded_read", "{}", _context())
                assert denied.warnings == ("mcp_tool_denied",)
            finally:
                await asyncio.create_task(runtime.aclose())
            assert transport.closed
            assert transport.methods == Counter({"server/discover": 1, "subscriptions/listen": 1,
                                                 "tools/list": 1, "tools/call": 1})
    asyncio.run(scenario())


@pytest.mark.parametrize("failure", ["legacy", "missing_capability", "cursor",
                                     "incomplete-discovery", "incomplete-page"])
def test_sdk_activation_rejects_invalid_discovery_and_closes(failure: str) -> None:
    """固定现代路径上，含糊的 RPC 拒绝、缺失能力、不完整结果或重复分页均终止启动。"""
    async def scenario() -> None:
        app = create_mcp_acceptance_app(_TOKEN, host=_HOST)
        transport = _ObservedTransport(httpx2.ASGITransport(app=app), failure=failure)
        provider = McpPluginProvider(lambda _ref: _TOKEN, transport_factory=lambda: transport)
        async with app.router.lifespan_context(app):
            with pytest.raises(McpPluginError) as captured:
                await provider.open(_configuration())
            assert captured.value.code == ({"legacy": "mcp_start_failed", "cursor": "mcp_catalog_invalid",
                "missing_capability": "mcp_tools_unsupported",
                "incomplete-discovery": "mcp_result_content_unsupported",
                "incomplete-page": "mcp_result_content_unsupported"}[failure])
        assert transport.closed
        assert not transport.methods["initialize"] and not transport.methods["tools/call"]
        assert transport.methods["server/discover"] == 1
        if failure.startswith("incomplete-"):
            assert transport.methods["tools/list"] == (2 if failure == "incomplete-page" else 0)
    asyncio.run(scenario())


@pytest.mark.platform_linux
@pytest.mark.skipif(sys.platform != "linux", reason="外部 Schema 成功发布需要 Linux 隔离服务")
@pytest.mark.parametrize("failure", ["mismatch", "recursive_schema", "input-pattern", "output-pattern"])
def test_sdk_schema_failure_is_not_relisted_or_retried(failure: str, monkeypatch: pytest.MonkeyPatch) -> None:
    """循环引用不能发布；输入、输出正则均有计算截止，派发前后失败语义分别保留。"""
    async def reject_sdk_call(*_args: object, **_kwargs: object) -> None:
        raise AssertionError("外部输出不得进入 SDK 同步校验")

    monkeypatch.setattr(ClientSession, "call_tool", reject_sdk_call)

    async def scenario() -> None:
        app = create_mcp_acceptance_app(_TOKEN, host=_HOST)
        transport = _ObservedTransport(httpx2.ASGITransport(app=app), failure=failure)
        provider = McpPluginProvider(lambda _ref: _TOKEN, transport_factory=lambda: transport)
        async with app.router.lifespan_context(app):
            runtime = None
            try:
                if failure == "recursive_schema":
                    with pytest.raises(McpPluginError) as captured:
                        runtime = await provider.open(_configuration())
                    assert captured.value.code == "mcp_schema_reference_cycle"
                else:
                    runtime = await provider.open(_configuration())
                    assert runtime.contributions[0].spec.parameter_validation.mode == "isolated"
                    ticks = 0

                    async def heartbeat() -> None:
                        nonlocal ticks
                        while True:
                            ticks += 1
                            await asyncio.sleep(0.01)

                    pulse = asyncio.create_task(heartbeat())
                    try:
                        value = "a" * 1000 + "!" if failure.endswith("pattern") else "test"
                        result = await runtime.invoke("plugin.internal.read_value",
                            dumps_canonical_json({"value": value}), _context())
                    finally:
                        pulse.cancel()
                        await asyncio.gather(pulse, return_exceptions=True)
                    if failure.endswith("pattern"):
                        assert ticks >= 3
                    assert result.warnings == ({
                        "mismatch": "mcp_outcome_unknown", "input-pattern": "mcp_schema_unavailable",
                        "output-pattern": "mcp_outcome_unknown",
                    }[failure],)
                    assert result.status == ("unavailable" if failure == "input-pattern" else "failed")
                    assert runtime.refresh_required == (failure == "mismatch")
            finally:
                if runtime is not None:
                    await runtime.aclose()
        assert transport.closed
        assert transport.methods["tools/list"] == 1
        assert transport.methods["tools/call"] == (1 if failure in {"mismatch", "output-pattern"} else 0)
    asyncio.run(scenario())


@pytest.mark.platform_linux
@pytest.mark.skipif(sys.platform != "linux", reason="外部 Schema 成功发布需要 Linux 隔离服务")
def test_sdk_tool_error_is_not_a_success_result() -> None:
    """isError 不是 JSON-RPC 异常，仍必须映射为宿主失败结果。"""
    async def scenario() -> None:
        app = create_mcp_acceptance_app(_TOKEN, host=_HOST)
        transport = _ObservedTransport(httpx2.ASGITransport(app=app))
        provider = McpPluginProvider(lambda _ref: _TOKEN, transport_factory=lambda: transport)
        async with app.router.lifespan_context(app):
            runtime = await provider.open(_configuration({"read_error": "internal.read"}))
            result = await runtime.invoke("plugin.internal.read_error", "{}", _context())
            assert result.status == "failed" and result.warnings == ("mcp_tool_error",)
            assert result.value_json is None
            await runtime.aclose()
    asyncio.run(scenario())


@pytest.mark.platform_linux
@pytest.mark.skipif(sys.platform != "linux", reason="外部 Schema 成功发布需要 Linux 隔离服务")
def test_sdk_new_resource_reads_fresh_credentials_without_reusing_old_session() -> None:
    """凭证 refresh 创建新资源，上一资源已关闭，新旧目录合同身份仍可保持一致。"""
    def current_health(runtime: PluginRuntimePort) -> str | None:
        """每个生命周期转换后重新读取实时健康，不把先前属性断言当成跨 await 的恒定值。"""
        return runtime.health_code

    async def scenario() -> None:
        token = [_TOKEN]
        app = create_mcp_acceptance_app(_TOKEN, host=_HOST)
        replacement_app = create_mcp_acceptance_app(_TOKEN + "-rotated", host=_HOST)
        active_app = [app]
        transports: list[_ObservedTransport] = []

        def factory() -> httpx2.AsyncBaseTransport:
            transport = _ObservedTransport(httpx2.ASGITransport(app=active_app[0]))
            transports.append(transport)
            return transport

        provider = McpPluginProvider(lambda _ref: token[0], transport_factory=factory)
        async with app.router.lifespan_context(app), replacement_app.router.lifespan_context(replacement_app):
            first = await provider.open(_configuration())
            assert current_health(first) is None
            original_contribution = first.contributions[0]
            await first.aclose()
            assert transports[0].closed and current_health(first) is not None
            token[0], active_app[0] = _TOKEN + "-rotated", replacement_app
            second = await provider.open(_configuration())
            assert second is not first and current_health(second) is None
            assert second.contributions[0] == original_contribution
            await second.aclose()
        assert len(transports) == 2 and all(item.closed for item in transports)
    asyncio.run(scenario())


def test_sdk_missing_configured_tool_fails_activation() -> None:
    """空目录或缺少本地要求的工具不能被当成启用成功。"""
    async def scenario() -> None:
        app = create_mcp_acceptance_app(_TOKEN, host=_HOST)
        transport = _ObservedTransport(httpx2.ASGITransport(app=app))
        provider = McpPluginProvider(lambda _ref: _TOKEN, transport_factory=lambda: transport)
        async with app.router.lifespan_context(app):
            with pytest.raises(McpPluginError) as captured:
                await provider.open(_configuration({"missing": "internal.read"}))
            assert captured.value.code == "mcp_required_tool_missing"
        assert transport.closed
    asyncio.run(scenario())


@pytest.mark.platform_linux
@pytest.mark.skipif(sys.platform != "linux", reason="资源所有者到就绪阶段须完成外部 Schema 编译")
@pytest.mark.parametrize(("cancel_observer", "cancel_start"), [
    pytest.param(False, False, id="False"), pytest.param(True, False, id="True"),
    pytest.param(True, True, id="cancel-unpublished"),
])
def test_sdk_closed_owner_failure_is_delivered_before_retirement(
    monkeypatch: pytest.MonkeyPatch, cancel_observer: bool, cancel_start: bool,
) -> None:
    """已发布和未发布资源都须交付实际关闭失败；取消等待不提前释放活动 owner。"""
    async def scenario() -> None:
        entered, release = asyncio.Event(), asyncio.Event()
        unpublished: list[McpPluginRuntime] = []

        if cancel_start:
            original_start = McpPluginRuntime.start

            async def cancel_before_publication(runtime: McpPluginRuntime) -> None:
                """就绪交付前取消工厂，实际 SDK 资源仍由原 owner 关闭。"""
                unpublished.append(runtime)
                opener = asyncio.current_task()
                assert opener is not None
                runtime._ready.add_done_callback(lambda _ready: opener.cancel("startup cancelled"))
                await original_start(runtime)

            monkeypatch.setattr(McpPluginRuntime, "start", cancel_before_publication)

        class FailingCloseTransport(_ObservedTransport):
            """先完成真实 ASGI 传输关闭，再仅首次报告关闭失败。"""

            close_calls = 0

            async def aclose(self) -> None:
                """用门闩区分仍在退出的资源与已经退出的失败终态。"""
                self.close_calls += 1
                entered.set()
                await release.wait()
                await super().aclose()
                if self.close_calls == 1:
                    raise OSError("synthetic completed transport close failure")

        app = create_mcp_acceptance_app(_TOKEN, host=_HOST)
        transport = FailingCloseTransport(httpx2.ASGITransport(app=app))
        provider = McpPluginProvider(lambda _ref: _TOKEN, transport_factory=lambda: transport)
        async with app.router.lifespan_context(app):
            observer: asyncio.Task[object]
            if cancel_start:
                observer = asyncio.create_task(provider.open(_configuration()))
            else:
                runtime = await provider.open(_configuration())
                observer = asyncio.create_task(runtime.aclose())
            try:
                await asyncio.wait_for(entered.wait(), timeout=2)
                if cancel_observer:
                    observer.cancel("close observer cancelled")
                    await asyncio.sleep(0)
                assert (observer.done(), transport.closed) == (False, False)
                release.set()
                if cancel_start:
                    with pytest.raises(BaseExceptionGroup) as failures:
                        await observer
                    cancellations = failures.value.subgroup(asyncio.CancelledError)
                    assert cancellations is not None and len(cancellations.exceptions) == 2
                    assert failures.value.subgroup(
                        lambda error: isinstance(error, McpPluginError) and error.code == "mcp_resource_failed"
                    ) is not None
                elif cancel_observer:
                    with pytest.raises(asyncio.CancelledError, match="close observer cancelled"):
                        await observer
                    with pytest.raises(McpPluginError) as captured:
                        await runtime.aclose()
                else:
                    with pytest.raises(McpPluginError) as captured:
                        await observer
                if not cancel_start:
                    assert captured.value.code == "mcp_resource_failed"
                assert transport.closed and transport.close_calls == 1
                await (unpublished[0] if cancel_start else runtime).aclose()
                assert transport.close_calls == 1
            finally:
                release.set()
                await asyncio.gather(observer, return_exceptions=True)
    asyncio.run(scenario())


@pytest.mark.parametrize(("start_error_type", "close_error_type"), [
    (SystemExit, None), (SystemExit, OSError), (asyncio.CancelledError, RuntimeError),
    (RuntimeError, asyncio.CancelledError), (RuntimeError, OSError),
])
def test_sdk_startup_preserves_startup_and_cleanup_failures(
    monkeypatch: pytest.MonkeyPatch,
    start_error_type: type[BaseException], close_error_type: type[BaseException] | None,
) -> None:
    """资源 owner 交付的启动控制流保持原对象；清理失败同时保留，不覆盖启动失败。"""
    async def scenario() -> None:
        start_error = start_error_type("synthetic SDK startup failure")
        close_error = None if close_error_type is None else close_error_type("synthetic SDK close failure")
        original_close = McpPluginRuntime.aclose
        close_calls = 0

        def fail_transport() -> httpx2.AsyncBaseTransport:
            raise start_error

        async def close(runtime: McpPluginRuntime) -> None:
            """完成真实 owner 回收后，再交付指定的清理失败。"""
            nonlocal close_calls
            close_calls += 1
            await original_close(runtime)
            if close_error is not None:
                raise close_error

        monkeypatch.setattr(McpPluginRuntime, "aclose", close)
        provider = McpPluginProvider(lambda _ref: _TOKEN, transport_factory=fail_transport)
        with pytest.raises(start_error_type if close_error is None else BaseExceptionGroup) as caught:
            await provider.open(_configuration())
        failures = caught.value.exceptions if isinstance(caught.value, BaseExceptionGroup) else (caught.value,)
        if isinstance(start_error, Exception):
            assert isinstance(failures[0], McpPluginError) and failures[0].code == "mcp_start_failed"
        else:
            assert failures[0] is start_error
        assert failures[1:] == (() if close_error is None else (close_error,))
        assert close_calls == 1
    asyncio.run(scenario())
