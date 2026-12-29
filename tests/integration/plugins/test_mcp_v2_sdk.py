"""真实 SDK 与合成 HTTP 服务验证通用 MCP 合同；不访问公网或读取机器凭据。"""

import asyncio
import json
import socket
import ssl
import sys
from collections import Counter
from collections.abc import AsyncIterator
from dataclasses import asdict, replace
from pathlib import Path

import httpx2
import pytest
from jsonschema import Draft202012Validator
from starlette.types import ASGIApp

from agent_contracts.foundation.strict_json import dumps_canonical_json
from agent_contracts.plugins.models import (
    PluginCallContext,
    PluginConfiguration,
    PluginDeploymentBinding,
    PluginRuntimePort,
)
from app.application.plugins.configuration_policy import PluginConfigurationConflict
from app.application.plugins.instances import McpInstanceRegistry
from app.application.plugins.manager import PluginManager
from app.composition.mcp_instances import ManagedMcpHost
from app.infrastructure.plugins.configuration import (
    PluginDeploymentStore,
    PluginOperationStore,
    atomic_plugin_deployment,
)
from app.infrastructure.plugins.mcp import MCP_IMPLEMENTATION_REF, McpPluginError, McpPluginProvider
from app.infrastructure.plugins.mcp.configuration import compose_mcp_configuration
from app.infrastructure.plugins.policies import PostgresPluginPolicyStore
from app.infrastructure.postgres import PostgresDatabase
from app.schemas.context import TrustedContext
from app.schemas.mcp_configuration import McpPluginConfiguration
from app.schemas.mcp_instances import McpImportCommit, McpImportReceipt, McpInstanceFile, McpTrialRequest
from app.schemas.plugin_configuration import PluginConfigurationRevision
from scripts.testing.mcp_fixture import create_mcp_acceptance_app
from tests.identity_access_test_support import build_test_trusted_context

_HOST, _TOKEN = "10.20.0.8", "synthetic-v2-service-secret"


def _call_context(runtime: PluginRuntimePort, call_id: str) -> PluginCallContext:
    """每次 SDK 调用独立使用已发布的工具时限，不消耗握手或上次拒绝的时间。"""
    limits = runtime.contributions[0].execution_limits
    assert limits is not None
    return PluginCallContext(call_id, "sdk_trace", asyncio.get_running_loop().time() + limits.call_timeout_seconds)


def _instance_inputs(*, versions: list[str] | None = None, mode: str = "pinned",
                   compatibility: bool = False, rich_content: bool = False,
                   constrained: bool = False) -> tuple[PluginDeploymentBinding, McpPluginConfiguration]:
    """同一部署准入可选择协议与结果能力；所有值均为独立合成材料。"""
    binding = PluginDeploymentBinding("external", MCP_IMPLEMENTATION_REF, dumps_canonical_json({
        "profile_version": 2, "binding_identity": "fixture-account",
        "admission": {
            "targets": [{"target_id": "service", "scheme": "http", "host": _HOST, "port": 80,
                         "path": "/mcp", "query_parameters": {"locale": {"enum": ["en"]}}}],
            "network": {"mode": "explicit_cidrs", "allowed_ip_cidrs": ["10.20.0.0/24"], "allow_private_http": True},
            "auth_profiles": {"reader": {"authentication_subject": "fixture-reader",
                "allowed_target_ids": ["service"], "credential_slots": {"access": "service_token"},
                "allowed_headers": ["Authorization"]}},
            "permissions": {"fixture.read": {"remote_tools": ["read_value"], "testable_tools": ["read_value"],
                "required_scopes": ["ai.conversations.write"]}},
            "compatibility_rules": ["discovery_version_alias.v1"],
            "result": {"allowed_content_types": ["text", "resource_link", "resource_text"]},
        },
    }), '{"service_token":"fixture-reader"}')
    policy = McpPluginConfiguration.model_validate({"admission_profile_ref": "external", "enabled": True,
        "connection": {"endpoint": f"http://{_HOST}/mcp", "auth_profile": "reader",
            "query_parameters": {"locale": "en"},
            "headers": [{"name": "Authorization", "value_template": "Bearer ${credential:access}"}]},
        "protocol": {"mode": mode, "preferred_versions": versions or ["2026-07-28"],
            "compatibility_rules": ["discovery_version_alias.v1"] if compatibility else []},
        "tools": [{"remote_name": "read_value", "authorization_ref": "fixture.read",
                   "constraints": [{"pointer": "/value", "max_length": 7}] if constrained else []}],
        "result": {"allowed_content_types": ["text", "resource_link", "resource_text"] if rich_content else ["text"]},
    })
    return binding, policy


@pytest.mark.platform_linux
@pytest.mark.skipif(sys.platform != "linux", reason="真实隔离校验器运行在 Linux")
@pytest.mark.anyio
async def test_register_activate_trial_reimport_and_restart(
    tmp_path: Path, postgres_test_databases: dict[str, PostgresDatabase]
) -> None:
    """从空库登记第二个实例，逐笔对账本地 SDK 调用、策略修订和重启后的原回执。"""
    binding, policy = _instance_inputs(constrained=True)
    deployments = PluginDeploymentStore(tmp_path / "plugins.json")
    atomic_plugin_deployment(deployments.path, {"schema": 2, "plugins": [{"plugin_id": binding.plugin_id,
        "implementation_ref": binding.implementation_ref, "configuration": json.loads(binding.configuration_json),
        "credential_refs": json.loads(binding.credential_refs_json)}]})
    operations = PluginOperationStore(tmp_path / "operations")
    document = McpInstanceFile(
        plugin_id="research", configuration=policy.model_copy(update={"admission_profile_ref": "external"})
    )
    app = create_mcp_acceptance_app(_TOKEN, host=_HOST)
    transport = _ServiceTransport(app)
    def runtime_config(host: ManagedMcpHost, row: PluginConfigurationRevision) -> PluginConfiguration:
        assert isinstance(row.configuration, McpPluginConfiguration)
        return compose_mcp_configuration(host.binding(row.plugin_id), row.configuration)

    def compose_runtime() -> tuple[PluginManager, ManagedMcpHost]:
        manager = PluginManager((McpPluginProvider(lambda _ref: _TOKEN, transport_factory=lambda: transport),),
                                operation_sink=operations.save)
        def install(row: PluginConfigurationRevision, operation_id: str | None) -> bool:
            target = runtime_config(host, row)
            manager.submit("enable" if target.enabled else "disable", target, operation_id=operation_id)
            return True
        host = ManagedMcpHost(deployments, operations, manager, install)
        return manager, host
    async def authorized() -> TrustedContext:
        return build_test_trusted_context(scope_refs=["ai.conversations.write"], visible_tool_refs=["fixture.read"])
    async with postgres_test_databases["app_core"] as database, app.router.lifespan_context(app):
        store = PostgresPluginPolicyStore(database)
        manager, host = compose_runtime()
        registry = McpInstanceRegistry(store, host, asyncio.Lock())
        async def commit(file: McpInstanceFile, op: str) -> tuple[McpImportCommit, McpImportReceipt]:
            preview = await registry.preview(file)
            body = McpImportCommit(document=file, expected_revision=preview.expected_revision,
                                   preview_digest=preview.preview_digest, operation_id=op)
            receipt = await registry.commit(body, "administrator")
            if receipt.operation_id:
                assert (await manager.wait(receipt.operation_id)).state == "completed"
            return body, receipt
        await manager.start(())
        try:
            create, result = await commit(document, "register_fixture")
            assert result.saved_revision == 1 and (await registry.status("research")).state == "disabled"
            assert not transport.methods.get("tools/list") and not transport.methods.get("tools/call")
            assert (await registry.commit(create, "administrator")).saved_revision == 1
            enable, _ = await commit(document, "enable_fixture")
            state = await registry.status("research")
            tool = "plugin.research.read_value"
            assert state.active_revision == state.saved_revision == 2 and tool in state.test_tools
            assert transport.methods["tools/list"] == 1 and not transport.methods.get("tools/call")
            current = await store.latest("research")
            invalid = McpTrialRequest(
                operation_id="bad_input", expected_revision=2, tool_ref=tool, arguments={"value": 9}
            )
            denied = await host.trial(current, invalid, "administrator", authorized)
            assert denied.error_code == "plugin_arguments_invalid" and not transport.methods.get("tools/call")
            corrected = invalid.model_copy(update={"operation_id": "valid_input", "arguments": {"value": "000005"}})
            verified = await host.trial(current, corrected, "administrator", authorized)
            assert verified.state == "completed" and verified.result_digest and transport.methods["tools/call"] == 1
            exported = await registry.export("research")
            unchanged = await registry.preview(exported)
            assert unchanged.action == "unchanged" and not unchanged.changes
            same = McpImportCommit(document=exported, expected_revision=2, preview_digest=unchanged.preview_digest,
                                   operation_id="identical_fixture")
            same_receipt = await registry.commit(same, "administrator")
            assert same_receipt.saved_revision == 2 and same_receipt.state == "unchanged"
            assert await registry.receipt("research", "identical_fixture", "administrator") == same_receipt
            renamed = exported.model_copy(
                update={"configuration": exported.configuration.model_copy(update={"display_name": "第二个名称"})}
            )
            assert [change.field for change in (await registry.preview(renamed)).changes] == ["display_name"]
            await commit(renamed, "rename_fixture")
            with pytest.raises(PluginConfigurationConflict):
                await registry.commit(enable.model_copy(update={"operation_id": "stale_fixture"}), "administrator")
        finally:
            await manager.aclose()
        manager, host = compose_runtime()
        rows = await store.mcp_instances()
        for row in rows:
            host.remember(row)
        operations.recover_interrupted()
        try:
            await manager.start(runtime_config(host, row) for row in rows)
            restored = McpInstanceRegistry(store, host, asyncio.Lock())
            assert (await restored.status("research")).active_revision == 3
            assert (await restored.receipt("research", "enable_fixture", "administrator")).saved_revision == 2
            assert host.trial_receipt("research", "valid_input", "administrator") == verified
            assert transport.methods["tools/call"] == 1
        finally:
            await manager.aclose()


class _ServiceTransport(httpx2.AsyncBaseTransport):
    """普通路径由官方服务完整处理，反例只改指定协议响应并记录真实发送次数。"""

    def __init__(self, app: ASGIApp, case: str = "normal") -> None:
        self.inner = httpx2.ASGITransport(app=app)
        self.case = case
        self.methods: Counter[str] = Counter()
        self.closed = False
        self.get_seen = asyncio.Event()

    async def handle_async_request(self, request: httpx2.Request) -> httpx2.Response:
        document = json.loads(await request.aread()) if request.method == "POST" else {}
        method = document.get("method", request.method)
        self.methods[method] += 1
        assert request.url.query == b"locale=en"
        assert request.headers["authorization"] == "Bearer " + _TOKEN
        if method == "subscriptions/listen" or self.case == "modern-only" and method == "initialize":
            return httpx2.Response(400, json={"jsonrpc": "2.0", "id": document["id"],
                "error": {"code": -32601, "message": "Method not found", "data": method}})
        if method == "server/discover" and self.case == "advertised-legacy":
            return httpx2.Response(400, json={"jsonrpc": "2.0", "id": document["id"],
                "error": {"code": -32022, "message": "Unsupported version",
                          "data": {"requested": "2026-07-28", "supported": ["2025-06-18"]}}})
        if self.case == "fallback-denied":
            if method == "server/discover":
                return httpx2.Response(400, content=b" \t\r\n")
            if method == "initialize":
                return httpx2.Response(200, json={"jsonrpc": "2.0", "id": document["id"],
                    "error": {"code": -32601, "message": "Unauthorized"}})
        if method == "server/discover" and self.case in {"401", "403", "429", "500", "bare400", "malformed"}:
            if self.case == "malformed":
                return httpx2.Response(200, content=b'{invalid', headers={"content-type": "application/json"})
            return httpx2.Response(400 if self.case == "bare400" else int(self.case), content=b"")
        if method == "GET":
            assert request.extensions.get("mcp_subscription") is True
            self.get_seen.set()
            return httpx2.Response(200, headers={"content-type": "text/event-stream"},
                stream=httpx2.ByteStream(b'retry: 0\nevent: message\ndata: {"jsonrpc":"2.0",'
                        b'"method":"notifications/tools/list_changed"}\n\n'))
        if method == "DELETE":
            return httpx2.Response(200)
        response = await self.inner.handle_async_request(request)
        if self.case == "notifications" and method == "initialize":
            response.headers["mcp-session-id"] = "fixture-session"
        if (method not in {"initialize", "server/discover", "tools/list", "tools/call"}
                or self.case in {"normal", "modern-only", "notifications"}):
            return response
        payload = json.loads(await response.aread())
        await response.aclose()
        if method == "initialize" and self.case == "echo-initialize":
            payload["result"]["instructions"] = _TOKEN
        if method == "server/discover" and self.case == "incomplete-discovery":
            payload["result"]["resultType"] = "input_required"
        if method == "server/discover" and self.case in {"alias", "alias-conflict"}:
            payload["result"]["protocolVersions"] = payload["result"].pop("supportedVersions")
            if self.case == "alias-conflict":
                payload["result"]["supportedVersions"] = ["2025-11-25"]
        if method == "tools/list":
            if self.case == "incomplete-page":
                if self.methods[method] == 1:
                    payload["result"]["tools"] = []
                    payload["result"]["nextCursor"] = "next-page"
                else:
                    payload["result"]["resultType"] = "task"
            if self.case == "large-catalog":
                payload["result"]["tools"].extend({"name": f"unselected_{index}", "description": "x" * 2100,
                    "inputSchema": {"type": "object", "$schema": "https://unselected.invalid/schema"}}
                    for index in range(150))
            for tool in payload["result"]["tools"]:
                if tool["name"] == "read_value":
                    if self.case == "echo":
                        tool["description"] = _TOKEN
                    if (self.case in {"array", "null", "missing"}
                            and request.headers.get("mcp-protocol-version") == "2026-07-28"):
                        tool["outputSchema"] = {"type": ["array", "null"], "items": {"type": "integer"}}
        if method == "tools/call":
            if self.case in {"array", "null", "missing", "invalid-output"}:
                if self.case == "missing":
                    payload["result"].pop("structuredContent", None)
                else:
                    payload["result"]["structuredContent"] = None if self.case == "null" else [1, 2]
            if self.case == "resource":
                payload["result"]["content"].append({"type": "resource_link", "uri": "https://resource.invalid/read-only",
                    "name": "fixture", "description": "synthetic metadata"})
        headers = dict(response.headers)
        headers.pop("content-length", None)
        if self.case == "echo-header":
            headers["x-synthetic-response"] = _TOKEN
        content = dumps_canonical_json(payload).encode("utf-8")
        if self.case == "echo-initialize":
            content = content.replace(_TOKEN.encode("ascii"), (r"\u0073" + _TOKEN[1:]).encode("ascii"))
        if method == "tools/list" and self.case == "whitespace-budget":
            content = b" " * 4096 + content
        return httpx2.Response(200, stream=httpx2.ByteStream(content), headers=headers)

    async def aclose(self) -> None:
        await self.inner.aclose()
        self.closed = True


@pytest.mark.platform_linux
@pytest.mark.skipif(sys.platform != "linux", reason="外部 Schema 成功发布需要 Linux 隔离服务")
@pytest.mark.parametrize("version", ["2026-07-28", "2025-11-25", "2025-06-18", "2025-03-26"])
def test_all_supported_versions_use_real_metadata_and_one_business_call(version: str) -> None:
    """各版本握手、发布有效 Schema 并调用；本地限制同时出现在模型合同和真实派发校验中。"""
    async def scenario() -> None:
        app = create_mcp_acceptance_app(_TOKEN, host=_HOST)
        transport = _ServiceTransport(app)
        async with app.router.lifespan_context(app):
            configuration = compose_mcp_configuration(*_instance_inputs(versions=[version], constrained=True))
            runtime = await McpPluginProvider(lambda _reference: _TOKEN,
                transport_factory=lambda: transport).open(configuration)
            try:
                spec = runtime.contributions[0].spec
                model_schema = Draft202012Validator(json.loads(spec.model_definition().parameters_json))
                assert model_schema.is_valid({"value": "fixture"}) and not model_schema.is_valid({"value": "too long"})
                rejected = await runtime.invoke(spec.tool_ref, '{"value":"too long"}',
                                                _call_context(runtime, "invalid"))
                assert rejected.status == "failed" and transport.methods["tools/call"] == 0
                result = await runtime.invoke(spec.tool_ref, '{"value":"fixture"}', _call_context(runtime, "valid"))
                assert result.status == "success" and result.value_json is not None, result
                assert result.contract_ref == "mcp.tool_result.v2"
                assert json.loads(result.value_json)["structuredContent"]["value"] == "fixture"
                assert _TOKEN not in dumps_canonical_json(runtime.contributions[0].document())
            finally:
                await runtime.aclose()
        assert transport.closed and transport.methods["tools/list"] == transport.methods["tools/call"] == 1
        assert transport.methods["server/discover"] == (version == "2026-07-28")
        assert transport.methods["initialize"] == (version != "2026-07-28")
    asyncio.run(scenario())


@pytest.mark.parametrize("case,versions,compatibility,success", [
    pytest.param("modern-only", ["2025-11-25", "2026-07-28"], False, True,
        marks=(pytest.mark.platform_linux,
            pytest.mark.skipif(sys.platform != "linux", reason="外部 Schema 成功发布需要 Linux 隔离服务"))),
    pytest.param("bare400", ["2026-07-28", "2025-11-25"], False, True,
        marks=(pytest.mark.platform_linux,
            pytest.mark.skipif(sys.platform != "linux", reason="外部 Schema 成功发布需要 Linux 隔离服务"))),
    pytest.param("advertised-legacy", ["2026-07-28", "2025-11-25", "2025-06-18"], False, True,
        marks=(pytest.mark.platform_linux,
            pytest.mark.skipif(sys.platform != "linux", reason="外部 Schema 成功发布需要 Linux 隔离服务"))),
    ("401", ["2026-07-28", "2025-11-25"], False, False),
    ("403", ["2026-07-28", "2025-11-25"], False, False),
    ("429", ["2026-07-28", "2025-11-25"], False, False),
    ("500", ["2026-07-28", "2025-11-25"], False, False),
    ("malformed", ["2026-07-28", "2025-11-25"], False, False),
    ("fallback-denied", ["2026-07-28", "2025-06-18"], False, False),
    pytest.param("alias", ["2026-07-28"], True, True, marks=(pytest.mark.platform_linux,
        pytest.mark.skipif(sys.platform != "linux", reason="外部 Schema 成功发布需要 Linux 隔离服务"))),
    ("alias", ["2026-07-28"], False, False),
    ("alias-conflict", ["2026-07-28"], True, False),
    pytest.param("large-catalog", ["2026-07-28"], False, True, marks=(pytest.mark.platform_linux,
        pytest.mark.skipif(sys.platform != "linux", reason="外部 Schema 成功发布需要 Linux 隔离服务"))),
    ("echo", ["2026-07-28"], False, False),
    ("echo-header", ["2026-07-28"], False, False),
    ("whitespace-budget", ["2026-07-28"], False, False),
    ("echo-initialize", ["2025-11-25"], False, False),
    ("incomplete-discovery", ["2026-07-28", "2025-11-25"], False, False),
    ("incomplete-page", ["2026-07-28", "2025-11-25"], False, False),
])
def test_metadata_admission_is_bounded_and_does_not_call_business(
    case: str, versions: list[str], compatibility: bool, success: bool,
) -> None:
    """认证和坏成功响应不降级；未选中 Schema 不阻断合法工具，明文秘密不进入目录。"""
    async def scenario() -> None:
        app = create_mcp_acceptance_app(_TOKEN, host=_HOST)
        transport = _ServiceTransport(app, case)
        provider = McpPluginProvider(lambda _reference: _TOKEN, transport_factory=lambda: transport)
        async with app.router.lifespan_context(app):
            configuration = compose_mcp_configuration(*_instance_inputs(
                versions=versions, mode="negotiate", compatibility=compatibility))
            if case == "whitespace-budget":
                document = json.loads(configuration.configuration_json)
                document["limits"]["max_discovery_bytes"] = 4096
                configuration = replace(configuration, configuration_json=dumps_canonical_json(document))
            if success:
                runtime = await provider.open(configuration)
                assert len(runtime.contributions) == 1
                if case == "advertised-legacy":
                    assert runtime.probe_summary.protocol_version == "2025-06-18"
                await runtime.aclose()
            else:
                with pytest.raises(McpPluginError) as failure:
                    await provider.open(configuration)
                if case in {"echo", "echo-header", "echo-initialize", "whitespace-budget"}:
                    assert failure.value.code == ("mcp_discovery_limit" if case == "whitespace-budget"
                                                  else "mcp_credential_echo")
                if case.startswith("incomplete-"):
                    assert failure.value.code == "mcp_result_content_unsupported"
                if case == "fallback-denied":
                    assert failure.value.code == "mcp_authorization_denied"
                    assert transport.methods["notifications/initialized"] == transport.methods["tools/list"] == 0
            assert transport.closed and not transport.methods["tools/call"]
            assert transport.methods["server/discover"] == (case != "echo-initialize")
            initialized = case in {"modern-only", "bare400", "advertised-legacy", "fallback-denied", "echo-initialize"}
            assert transport.methods["initialize"] == initialized
            if case.startswith("incomplete-") or case == "echo-initialize":
                assert not transport.methods["notifications/initialized"]
                assert transport.methods["tools/list"] == (2 if case == "incomplete-page" else 0)
    asyncio.run(scenario())


@pytest.mark.parametrize("failure,action,expected", [
    ("401", "enable", "mcp_authentication_failed"),
    ("401", "probe", "mcp_authentication_failed"),
    ("403", "enable", "mcp_authorization_denied"),
    ("rpc-denied", "enable", "mcp_authorization_denied"),
    ("rpc-denied", "probe", "mcp_authorization_denied"),
    ("escaped-error-echo", "probe", "mcp_credential_echo"),
    ("dns", "enable", "mcp_dns_resolution_failed"),
    ("tls", "probe", "mcp_tls_failed"),
    ("connect", "enable", "mcp_connection_failed"),
    ("timeout", "probe", "mcp_transport_timeout"),
    ("tls-want-read", "enable", "mcp_transport_timeout"),
    ("tls-want-write", "probe", "mcp_transport_timeout"),
])
def test_metadata_failures_keep_safe_codes_in_management_receipts(
    failure: str, action: str, expected: str, caplog: pytest.LogCaptureFixture, tmp_path: Path,
) -> None:
    """SDK 异常组保留可证明的失败类型；管理回执不覆盖原因，也不包含上游异常文本。"""
    async def scenario() -> None:
        methods: list[str] = []

        async def request(request: httpx2.Request) -> httpx2.Response:
            document = json.loads(await request.aread())
            methods.append(document["method"])
            if failure in {"401", "403"}:
                return httpx2.Response(int(failure), json={"jsonrpc": "2.0", "id": document["id"],
                    "error": {"code": -32601, "message": "Method not found"}})
            if failure in {"rpc-denied", "escaped-error-echo"}:
                error = {"code": -32601, "message": "Request failed: Unauthorized"}
                if failure == "escaped-error-echo":
                    error["data"] = _TOKEN
                payload = json.dumps({"jsonrpc": "2.0", "id": document["id"], "error": error})
                return httpx2.Response(200, headers={"content-type": "application/json"},
                    content=payload.replace(_TOKEN, r"\u0073" + _TOKEN[1:]).encode())
            if failure == "dns":
                raise socket.gaierror(socket.EAI_NONAME, _TOKEN)
            if failure == "tls":
                raise httpx2.ConnectError(_TOKEN) from ssl.SSLCertVerificationError(_TOKEN)
            if failure == "connect":
                raise httpx2.ConnectError(_TOKEN)
            if failure in {"tls-want-read", "tls-want-write"}:
                # 非阻塞握手的中间等待可能残留在真实超时的异常链，不能作为 TLS 校验失败。
                waiting = ssl.SSLWantReadError if failure == "tls-want-read" else ssl.SSLWantWriteError
                raise httpx2.ConnectTimeout(_TOKEN) from waiting(_TOKEN)
            raise httpx2.ReadTimeout(_TOKEN)

        provider = McpPluginProvider(lambda _reference: _TOKEN,
                                    transport_factory=lambda: httpx2.MockTransport(request))
        store = PluginOperationStore(tmp_path / "operations")
        manager = PluginManager((provider,), operation_sink=store.save)
        if failure in {"rpc-denied", "escaped-error-echo"}:
            versions = ["2025-06-18", "2026-07-28"] if action == "enable" else ["2025-06-18"]
            candidate = compose_mcp_configuration(*_instance_inputs(
                versions=versions, mode="negotiate" if action == "enable" else "pinned"))
        else:
            candidate = compose_mcp_configuration(*_instance_inputs())
        await manager.start((replace(candidate, enabled=False),))
        try:
            operation = (manager.submit("enable", candidate) if action == "enable" else
                         manager.submit_probe(candidate, operation_id="probe_metadata_failure", policy_revision=1,
                                              requested_by="fixture", timeout_seconds=3))
            receipt = await manager.wait(operation.operation_id)
            assert receipt.state == "failed" and receipt.error_code == expected
            assert store.load(operation.operation_id) == receipt
            status = manager.status()
            assert not status[0]["cleanup_pending"] and manager.snapshot() == ()
            if action == "enable":
                assert status[0]["error_code"] == expected
            assert _TOKEN not in dumps_canonical_json((asdict(receipt), status))
            first_method = "initialize" if failure in {"rpc-denied", "escaped-error-echo"} else "server/discover"
            assert methods == [first_method]
        finally:
            await manager.aclose()
    asyncio.run(scenario())
    assert _TOKEN not in caplog.text


@pytest.mark.parametrize("method,status,error,expected", [
    ("initialize", 404, {"code": -32601, "message": "Not found", "data": "initialize"}, "mcp_method_not_found"),
    ("tools/list", 200, {"code": -32601, "message": "Method not found"}, "mcp_method_not_found"),
    ("server/discover", 200, {"code": -32601, "message": "Unauthorized: invalid credentials"},
     "mcp_authorization_denied"),
    ("server/discover", 200, {"code": -32601, "message": "Not unauthorized"}, "mcp_start_failed"),
    ("server/discover", 200, {"code": -32601, "message": "Authentication failed: method not found"},
     "mcp_start_failed"),
    ("server/discover", 200, {"code": -32601, "message": "Unknown method: Unauthorized",
                              "data": {"detail": "Unauthorized"}}, "mcp_start_failed"),
    ("server/discover", 200, {"code": -32601, "message": "Method not found", "data": "another"}, "mcp_start_failed"),
    ("server/discover", 200, {"code": -32601, "message": " " * 512 + "Unauthorized"}, "mcp_start_failed"),
    ("server/discover", 200, {"code": -32022, "message": "version",
                              "data": {"requested": "2026-07-28", "supported": ["other"]}}, "mcp_protocol_unsupported"),
    ("server/discover", 400, {"code": -32022, "message": "version",
                              "data": {"requested": "other", "supported": ["2025-06-18"]}}, "mcp_start_failed"),
    ("server/discover", 400, {"code": -32022, "message": "version"}, "mcp_start_failed"),
    ("server/discover", 400, b"<p>Unauthorized</p>", "mcp_start_failed"),
    ("server/discover", 404, b"", "mcp_start_failed"),
    ("server/discover", 404, b'{"jsonrpc":"2.0","id":"other","error":{"code":-32601,"message":"Method not found"}}',
     "mcp_start_failed"),
    pytest.param("server/discover", 200, {"code": -32601, "message": "Maybe method unavailable"},
                 "mcp_start_failed", id="uncertain-method"),
])
def test_metadata_error_evidence_matches_the_requested_method(
    method: str, status: int, error: dict[str, object] | bytes, expected: str,
) -> None:
    """实际 SDK 可合成方法缺失；矛盾、超长或其他字段的文本均不能放行下一次握手。"""
    async def scenario() -> None:
        app = create_mcp_acceptance_app(_TOKEN, host=_HOST)
        upstream = httpx2.ASGITransport(app=app)
        methods = []

        async def respond(request: httpx2.Request) -> httpx2.Response:
            document = json.loads(await request.aread())
            methods.append(document["method"])
            if document["method"] != method:
                return await upstream.handle_async_request(request)
            if isinstance(error, bytes):
                return httpx2.Response(status, headers={"content-type": "application/json"}, content=error)
            return httpx2.Response(status, json={"jsonrpc": "2.0", "id": document["id"], "error": error})

        inputs = (_instance_inputs(versions=["2025-06-18"]) if method == "initialize" else
                  _instance_inputs(versions=["2026-07-28", "2025-06-18"], mode="negotiate"))
        candidate = compose_mcp_configuration(*inputs)
        async with app.router.lifespan_context(app):
            provider = McpPluginProvider(lambda _: _TOKEN, transport_factory=lambda: httpx2.MockTransport(respond))
            with pytest.raises(McpPluginError) as failure:
                await provider.probe(candidate, asyncio.get_running_loop().time() + 3)
        assert failure.value.code == expected
        assert methods == (["server/discover", "tools/list"] if method == "tools/list" else [method])

    asyncio.run(scenario())


def test_probe_without_selected_tools_returns_bounded_metadata_and_no_business_call() -> None:
    """未配置工具的候选仍可列举；资源关闭前后都不能把探测目录作为活动工具。"""
    async def scenario() -> None:
        app = create_mcp_acceptance_app(_TOKEN, host=_HOST)
        transport = _ServiceTransport(app, "large-catalog")
        candidate = compose_mcp_configuration(*_instance_inputs())
        document = json.loads(candidate.configuration_json)
        document["tools"] = {}
        candidate = replace(candidate, enabled=False, configuration_json=dumps_canonical_json(document))
        async with app.router.lifespan_context(app):
            resource = await McpPluginProvider(lambda reference: _TOKEN, transport_factory=lambda: transport).probe(
                candidate, asyncio.get_running_loop().time() + 3)
            try:
                assert resource.summary.discovered_tool_count == 154
                assert len(resource.summary.tool_names) == 32 and resource.summary.truncated
                assert transport.methods["tools/list"] == 1 and not transport.methods["tools/call"]
            finally:
                await resource.aclose()
            assert transport.closed
    asyncio.run(scenario())


@pytest.mark.platform_linux
@pytest.mark.skipif(sys.platform != "linux", reason="外部 Schema 成功发布需要 Linux 隔离服务")
@pytest.mark.parametrize("case,version,enabled,success", [
    ("array", "2026-07-28", False, True), ("null", "2026-07-28", False, True),
    ("missing", "2026-07-28", False, False), ("invalid-output", "2026-07-28", False, False),
    ("null", "2025-11-25", False, False), ("array", "2025-11-25", False, False),
    ("resource", "2026-07-28", True, True), ("resource", "2026-07-28", False, False),
])
def test_result_semantics_follow_version_and_explicit_content_policy(
    case: str, version: str, enabled: bool, success: bool,
) -> None:
    """输出用独立根校验；缺失不等于null，链接只保留元数据且不会额外联网。"""
    async def scenario() -> None:
        app = create_mcp_acceptance_app(_TOKEN, host=_HOST)
        transport = _ServiceTransport(app, case)
        async with app.router.lifespan_context(app):
            runtime = await McpPluginProvider(lambda _reference: _TOKEN, transport_factory=lambda: transport).open(
                compose_mcp_configuration(*_instance_inputs(versions=[version], rich_content=enabled)))
            try:
                result = await runtime.invoke("plugin.external.read_value", '{"value":"fixture"}',
                    _call_context(runtime, "v2_call"))
                assert (result.status == "success") is success, result
                if success and case == "null":
                    assert result.value_json is not None
                    assert "structuredContent" in json.loads(result.value_json)
                    assert json.loads(result.value_json)["structuredContent"] is None
                assert transport.methods["tools/call"] == 1 and transport.methods["GET"] == 0
            finally:
                await runtime.aclose()
    asyncio.run(scenario())


@pytest.mark.platform_linux
@pytest.mark.skipif(sys.platform != "linux", reason="通知发生在外部 Schema 成功发布之后")
def test_legacy_notification_eof_marks_lost_without_network_reconnection() -> None:
    """旧通知流的正常EOF也只结束本代资源的监听，不自动重置流量预算并重新连接。"""
    async def scenario() -> None:
        app = create_mcp_acceptance_app(_TOKEN, host=_HOST)
        transport = _ServiceTransport(app, "notifications")
        async with app.router.lifespan_context(app):
            runtime = await McpPluginProvider(lambda _reference: _TOKEN, transport_factory=lambda: transport).open(
                compose_mcp_configuration(*_instance_inputs(versions=["2025-11-25"])))
            try:
                await asyncio.wait_for(transport.get_seen.wait(), timeout=1)
                for _ in range(3):
                    await asyncio.sleep(0)
                assert runtime.catalog_notifications == "lost" and runtime.refresh_required
                assert transport.methods["GET"] == 1
            finally:
                await runtime.aclose()
    asyncio.run(scenario())


@pytest.mark.parametrize("wire,version,session,success", [
    ("json", "2026-07-28", True, False),
    ("sse", "2026-07-28", True, False),
    pytest.param("sse", "2025-11-25", True, True, marks=(pytest.mark.platform_linux,
        pytest.mark.skipif(sys.platform != "linux", reason="外部 Schema 成功发布需要 Linux 隔离服务"))),
    pytest.param("json", "2026-07-28", False, True, marks=(pytest.mark.platform_linux,
        pytest.mark.skipif(sys.platform != "linux", reason="外部 Schema 成功发布需要 Linux 隔离服务"))),
])
def test_legacy_session_cannot_be_adopted_by_modern_negotiation(
    wire: str, version: str, session: bool, success: bool,
) -> None:
    """非法 JSON 会话在 SDK 采用前拒绝；旧 SSE 保持流式关闭，不发送现代会话删除。"""
    async def scenario() -> None:
        app = create_mcp_acceptance_app(_TOKEN, host=_HOST)

        class InitializeStream(httpx2.AsyncByteStream):
            """初始化响应完整后仍可保持连接，客户端必须按响应结束关闭而非等 EOF。"""

            def __init__(self, payload: bytes) -> None:
                self.payload, self.closed = payload, asyncio.Event()

            async def __aiter__(self) -> AsyncIterator[bytes]:
                yield b"event: message\ndata: " + self.payload + b"\n\n"
                await self.closed.wait()

            async def aclose(self) -> None:
                self.closed.set()

        class SessionTransport(_ServiceTransport):
            def __init__(self) -> None:
                super().__init__(app)
                self.sent: list[tuple[str, str | None]] = []
                self.initialize_stream: InitializeStream | None = None

            async def handle_async_request(self, request: httpx2.Request) -> httpx2.Response:
                document = json.loads(await request.aread()) if request.method == "POST" else {}
                method = document.get("method", request.method)
                self.sent.append((method, request.headers.get("mcp-protocol-version")))
                response = await super().handle_async_request(request)
                if method != "initialize":
                    return response
                payload = json.loads(await response.aread())
                await response.aclose()
                payload["result"]["protocolVersion"] = version
                encoded = dumps_canonical_json(payload).encode("utf-8")
                headers = {"mcp-session-id": "synthetic-legacy-session"} if session else {}
                headers["content-type"] = "text/event-stream" if wire == "sse" else "application/json"
                if wire == "sse":
                    self.initialize_stream = InitializeStream(encoded)
                    return httpx2.Response(200, headers=headers, stream=self.initialize_stream)
                return httpx2.Response(200, headers=headers, content=encoded)

        transport = SessionTransport()
        provider = McpPluginProvider(lambda _reference: _TOKEN, transport_factory=lambda: transport)
        candidate = compose_mcp_configuration(*_instance_inputs(
            versions=["2025-11-25", "2026-07-28"], mode="negotiate"))
        async with app.router.lifespan_context(app):
            if success:
                runtime = await provider.open_until(candidate, asyncio.get_running_loop().time() + 3)
                try:
                    assert runtime.probe_summary.protocol_version == version
                finally:
                    await runtime.aclose()
            else:
                with pytest.raises(McpPluginError) as caught:
                    await provider.open_until(candidate, asyncio.get_running_loop().time() + 3)
                assert caught.value.code == "mcp_protocol_session_mismatch"
                assert transport.methods["server/discover"] == transport.methods["tools/list"] == 0
                assert not any(sent_version == "2026-07-28" for _method, sent_version in transport.sent)
                if wire == "json":
                    assert transport.methods["DELETE"] == 0
                else:
                    assert transport.sent == [("initialize", None), ("DELETE", None)]
            assert transport.methods["tools/call"] == 0 and transport.closed
            if success and session:
                assert transport.sent[-1] == ("DELETE", version)
            if transport.initialize_stream is not None:
                assert transport.initialize_stream.closed.is_set()
    asyncio.run(scenario())


@pytest.mark.platform_linux
@pytest.mark.skipif(sys.platform != "linux", reason="结果回显检查需要已发布的外部 Schema")
@pytest.mark.parametrize("echo_location", ("header", "escaped_body"))
def test_credential_echo_closes_admission_without_reusing_the_previous_response_code(echo_location: str) -> None:
    """回显关闭新调用和已等待的调用；拒绝后不再发送，也不复用旧回显诊断。"""
    async def scenario() -> None:
        app = create_mcp_acceptance_app(_TOKEN, host=_HOST)

        class EchoTransport(_ServiceTransport):
            async def handle_async_request(self, request: httpx2.Request) -> httpx2.Response:
                document = json.loads(await request.aread()) if request.method == "POST" else {}
                response = await super().handle_async_request(request)
                if document.get("method") != "tools/call":
                    return response
                payload = json.loads(await response.aread())
                await response.aclose()
                if echo_location == "escaped_body":
                    payload["result"]["structuredContent"]["value"] = _TOKEN
                encoded = dumps_canonical_json(payload).replace(_TOKEN, r"\u0073" + _TOKEN[1:]).encode("utf-8")
                headers = dict(response.headers)
                headers.pop("content-length", None)
                if echo_location == "header":
                    headers["x-upstream-echo"] = _TOKEN
                return httpx2.Response(200, content=encoded, headers=headers)

        transport = EchoTransport(app)
        async with app.router.lifespan_context(app):
            runtime = await McpPluginProvider(lambda _reference: _TOKEN,
                transport_factory=lambda: transport).open(compose_mcp_configuration(*_instance_inputs()))
            waiting, release = asyncio.Event(), asyncio.Event()

            async def admit_waiter() -> None:
                waiting.set()
                await release.wait()

            pending = asyncio.create_task(runtime.invoke("plugin.external.read_value", '{"value":"waiting"}',
                replace(_call_context(runtime, "pending_echo"), require_admission=admit_waiter)))
            try:
                await asyncio.wait_for(waiting.wait(), timeout=3)
                first = await runtime.invoke("plugin.external.read_value", '{"value":"fixture"}',
                    _call_context(runtime, "echo_call"))
                assert first.status == "failed" and json.loads(first.preview_json)["code"] == "mcp_credential_echo"
                assert first.value_json is None and runtime.health_code == "mcp_credential_echo"
                assert runtime.refresh_required
                release.set()
                queued = await pending
                assert (queued.status, transport.methods["tools/call"]) == ("unavailable", 1)
                assert json.loads(queued.preview_json)["code"] == "mcp_unavailable"
                second = await runtime.invoke("plugin.external.read_value", '{"value":"fixture"}',
                    _call_context(runtime, "after_echo"))
                assert second.status == "unavailable" and json.loads(second.preview_json)["code"] == "mcp_unavailable"
                assert transport.methods["tools/call"] == 1
            finally:
                release.set()
                try:
                    await pending
                finally:
                    try:
                        await runtime.aclose()
                    except McpPluginError as error:
                        assert echo_location == "header" and error.code == "mcp_resource_failed"
                        await runtime.aclose()
            assert transport.closed
    asyncio.run(scenario())
