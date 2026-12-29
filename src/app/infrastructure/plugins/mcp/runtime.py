"""用官方 MCP SDK 执行受限只读工具；独立任务拥有完整网络资源生命周期。"""

from __future__ import annotations

import asyncio
import socket
import ssl
import unicodedata
from collections.abc import Callable
from contextlib import AsyncExitStack, suppress
from typing import TYPE_CHECKING, Literal

import httpx2

from agent_contracts.foundation.exceptions import (
    await_owned_task,
    create_boundary_task,
    preserve_boundary_control_flow,
    task_needs_observation,
)
from agent_contracts.foundation.strict_json import dumps_canonical_json
from agent_contracts.plugins.models import (
    PluginCallContext,
    PluginConfiguration,
    PluginDeploymentBinding,
    PluginManifest,
    PluginProbeSummary,
    PluginResult,
    PluginToolContribution,
    document_digest,
)
from agent_contracts.runtime.execution_dispatch import ExternalCallDispatch, ExternalCallKind, record_external_dispatch
from agent_contracts.runtime.native_model import read_json_object
from agent_contracts.runtime.network import NetworkEndpoint
from agent_contracts.runtime.tool_catalog import ToolCatalogError, ToolParameterValidation
from app.application.tools.catalog import CompiledToolCatalog
from app.application.tools.schema_worker import schema_issues
from app.infrastructure.plugins.mcp.configuration import (
    MCP_IMPLEMENTATION_REF,
    McpEffectiveProfile,
    mcp_admission_projection,
)
from app.infrastructure.plugins.mcp.contracts import (
    MCP_RESULT_CONTRACT,
    McpResultAdapter,
    tool_contribution,
    tool_result,
    validate_parameter_constraints,
)
from app.infrastructure.plugins.mcp.credentials import resolve_headers
from app.infrastructure.plugins.mcp.profile import McpPluginError, parse_mcp_profile
from app.infrastructure.plugins.mcp.protocol import MODERN_VERSION, metadata_request, negotiate_mcp
from app.infrastructure.plugins.mcp.resources import McpCallBudget, McpQueueFull
from app.infrastructure.plugins.mcp.transport import McpTransportObserver
from app.observability.diagnostics import emit_internal_failure
from app.observability.tracing import create_trace_id
from safe_upstream.credentials import SensitiveRequestHeaders
from safe_upstream.sdk_http import create_sdk_http_client

if TYPE_CHECKING:
    from mcp.client.session import ClientSession
    from mcp.client.subscriptions import Subscription

type CredentialResolver = Callable[[str], str]
type HttpTransportFactory = Callable[[], httpx2.AsyncBaseTransport]

__all__ = ["McpPluginProvider"]


class McpPluginProvider:
    """组合根显式登记的 MCP 工厂；凭证解析与测试传输均由受信宿主注入。"""

    implementation_ref = MCP_IMPLEMENTATION_REF

    def __init__(self, credential_resolver: CredentialResolver, *,
                 transport_factory: HttpTransportFactory | None = None,
                 result_adapters: tuple[McpResultAdapter, ...] = ()) -> None:
        """不在构造阶段读取凭证或创建连接池。"""
        self._credential_resolver = credential_resolver
        self._transport_factory = transport_factory
        self._result_adapters = {item.reference: item for item in result_adapters}
        if len(self._result_adapters) != len(result_adapters) or "mcp.raw.v2" in self._result_adapters:
            raise ValueError("mcp_result_adapter_registration_invalid")
        self._startup_slots = asyncio.Semaphore(2)
        self._calls = McpCallBudget()

    def validate(self, configuration: PluginConfiguration) -> None:
        """纯校验全部插件字段，不提前建立候选网络资源。"""
        self._result_adapter(parse_mcp_profile(configuration))

    def _result_adapter(self, profile: McpEffectiveProfile) -> McpResultAdapter | None:
        """受信登记与部署选择必须精确匹配，不根据名称、域名或结果猜测解析器。"""
        if profile.result_adapter_ref == "mcp.raw.v2":
            return None
        adapter = self._result_adapters.get(profile.result_adapter_ref)
        if adapter is None:
            raise McpPluginError("mcp_result_adapter_unregistered", "MCP 结果适配身份未登记")
        return adapter

    def startup_timeout_seconds(self, configuration: PluginConfiguration) -> float:
        """管理器与凭据、发现、Schema 编译共用启动截止，不在每个阶段重新计时。"""
        profile = parse_mcp_profile(configuration)
        return profile.limits.startup_timeout_seconds

    def network_endpoints(self, configuration: PluginConfiguration) -> tuple[NetworkEndpoint, ...]:
        """部署诊断只投影已批准目标，不读取策略或凭据，也不公开查询值。"""
        from urllib.parse import urlsplit

        from safe_upstream.timeouts import sdk_transport_timeouts

        try:
            document = read_json_object(configuration.configuration_json)
            if document.get("profile_version") == 2 and "admission" in document:
                admission = mcp_admission_projection(PluginDeploymentBinding(configuration.plugin_id,
                    configuration.implementation_ref, configuration.configuration_json,
                    configuration.credential_refs_json))
                endpoints = []
                for target in admission.targets:
                    host = f"[{target.host}]" if ":" in target.host else target.host
                    endpoints.append(NetworkEndpoint(f"{target.scheme}://{host}:{target.port}{target.path}",
                        (f"{host}:{target.port}",), tuple(admission.network.allowed_ip_cidrs),
                        admission.limits.call_timeout_seconds))
                return tuple(endpoints)
            profile = parse_mcp_profile(configuration)
            if profile.endpoint is None:
                return ()
            policy = profile.network_policy()
            parsed = urlsplit(policy.endpoint)
            if parsed.query or parsed.fragment:
                raise ValueError("plugin_network_configuration_invalid")
            return (NetworkEndpoint(policy.endpoint, policy.allowed_hosts, policy.allowed_ip_cidrs,
                policy.timeout_seconds, transport_timeouts=sdk_transport_timeouts(
                    policy.timeout_seconds, allow_idle_stream=True)),)
        except (ValueError, McpPluginError) as exc:
            raise ValueError("plugin_network_configuration_invalid") from exc

    async def open(self, configuration: PluginConfiguration) -> McpPluginRuntime:
        """独立打开资源时也从入口计算一次启动截止。"""
        deadline = asyncio.get_running_loop().time() + self.startup_timeout_seconds(configuration)
        return await self.open_until(configuration, deadline)

    async def open_until(self, configuration: PluginConfiguration, deadline: float) -> McpPluginRuntime:
        """凭据、排队与元数据流程消费管理器原截止，失败保留真实清理状态。"""
        return await self._open(configuration, deadline)

    async def probe(self, configuration: PluginConfiguration, deadline: float) -> _McpProbeResource:
        """候选探测使用同一工厂，计算许可一直持有到真实关闭成功，不提供调用入口。"""
        async with asyncio.timeout_at(deadline):
            await self._startup_slots.acquire()
        try:
            runtime = await self._open(configuration, deadline, for_probe=True)
        except BaseException:
            self._startup_slots.release()
            raise
        return _McpProbeResource(runtime, self._startup_slots)

    async def _open(self, configuration: PluginConfiguration, deadline: float, *,
                    for_probe: bool = False) -> McpPluginRuntime:
        """激活与探测共用唯一 SDK 资源路径，前者释放启动位，后者转交关闭责任。"""
        profile = parse_mcp_profile(configuration)
        result_adapter = self._result_adapter(profile)
        if profile.endpoint is None or not for_probe and not profile.tools:
            raise McpPluginError("mcp_unconfigured", "MCP 实例尚未完成连接和工具配置")
        if asyncio.get_running_loop().time() >= deadline:
            raise TimeoutError
        if not for_probe:
            async with asyncio.timeout_at(deadline):
                await self._startup_slots.acquire()
        runtime: McpPluginRuntime | None = None
        try:
            async with asyncio.timeout_at(deadline):
                try:
                    headers, secrets = await resolve_headers(configuration, profile, self._credential_resolver)
                except (ValueError, KeyError, OSError):
                    raise McpPluginError("mcp_credential_unavailable", "MCP 凭证引用无法读取或格式非法") from None
                runtime = McpPluginRuntime(configuration, profile, headers, self._transport_factory,
                    secrets=secrets, calls=self._calls, startup_deadline=deadline, for_probe=for_probe,
                    result_adapter=result_adapter)
                await runtime.start()
        except BaseException as start_error:
            if runtime is None:
                raise
            try:
                await runtime.aclose()
            except BaseException as close_error:
                failures = [start_error, close_error]
                owner = runtime._owner
                if isinstance(close_error, asyncio.CancelledError) and owner is not None and owner.done():
                    # 未发布资源的关闭终态由工厂交付，不能留给下一次关闭。
                    if not owner.cancelled() and (failure := owner.exception()) is not None:
                        failures.append(failure)
                    runtime._owner = None
                raise BaseExceptionGroup(
                    "MCP_PLUGIN_STARTUP_CLEANUP_FAILED", failures,
                ) from None
            raise
        finally:
            if not for_probe:
                self._startup_slots.release()
        return runtime


class _McpProbeResource:
    """仅将观测摘要和真实关闭交给管理器，不能把候选资源作为活动工具使用。"""

    def __init__(self, runtime: McpPluginRuntime, slots: asyncio.Semaphore) -> None:
        self._runtime, self._slots = runtime, slots
        self._released = False

    @property
    def summary(self) -> PluginProbeSummary:
        return self._runtime.probe_summary

    async def aclose(self) -> None:
        await self._runtime.aclose()
        if not self._released:
            self._slots.release()
            self._released = True


class McpPluginRuntime:
    """只提供发布时的工具目录；refresh 必须销毁本实例后重新启动。"""

    def __init__(self, configuration: PluginConfiguration, profile: McpEffectiveProfile,
                 headers: SensitiveRequestHeaders | None, transport_factory: HttpTransportFactory | None, *,
                 secrets: tuple[str, ...] = (), calls: McpCallBudget | None = None,
                 startup_deadline: float | None = None, for_probe: bool = False,
                 result_adapter: McpResultAdapter | None = None) -> None:
        """保存配置及资源信号，实际 SDK 上下文只由 owner 任务进入和退出。"""
        self.manifest = PluginManifest(configuration.plugin_id, "1.0.0", MCP_IMPLEMENTATION_REF,
            configuration_schema_json=dumps_canonical_json(McpEffectiveProfile.model_json_schema()))
        self._configuration, self._profile = configuration, profile
        self._for_probe = for_probe
        self._probe_summary: PluginProbeSummary | None = None
        self._transport_observer = McpTransportObserver(profile.limits.max_discovery_bytes,
                                                        self._notification_state, secrets)
        self._timeout = profile.limits.call_timeout_seconds
        self._startup_deadline = (asyncio.get_running_loop().time() + self._timeout
                                  if startup_deadline is None else startup_deadline)
        self._calls = calls or McpCallBudget()
        self._protocol_version = MODERN_VERSION
        self._result_adapter = result_adapter
        if profile.result_adapter_ref != (
            "mcp.raw.v2" if result_adapter is None else result_adapter.reference
        ):
            raise McpPluginError("mcp_result_adapter_unregistered", "MCP 结果适配身份未登记")
        self._contract_ref = result_adapter.contract_ref if result_adapter is not None else MCP_RESULT_CONTRACT
        self._output_schemas: dict[str, dict[str, object] | None] = {}
        self._headers, self._transport_factory = headers, transport_factory
        self._stop = asyncio.Event()
        self._ready: asyncio.Future[None] = asyncio.get_running_loop().create_future()
        self._owner: asyncio.Task[None] | None = None
        self._client: ClientSession | None = None
        self._closed = False
        self._contributions: tuple[PluginToolContribution, ...] = ()
        self._remote_by_ref: dict[str, str] = {}
        self._catalog: CompiledToolCatalog | None = None
        self._refresh_required = False
        self._catalog_notifications: Literal["not_applicable", "active", "unavailable", "lost"] = "unavailable"

    @property
    def contributions(self) -> tuple[PluginToolContribution, ...]:
        """仅在启动成功后提供已冻结的完整目录。"""
        return self._contributions

    @property
    def probe_summary(self) -> PluginProbeSummary:
        """只有完整元数据流程成功后才交付摘要，候选集合不等同于发布目录。"""
        if self._probe_summary is None:
            raise McpPluginError("mcp_probe_incomplete", "MCP 元数据流程尚未完成")
        return self._probe_summary

    @property
    def health_code(self) -> str | None:
        """只报告本地已知资源状态；不作远端探活，也不保证服务瞬时可达。"""
        if self._transport_observer.failure_code == "mcp_credential_echo":
            return "mcp_credential_echo"
        if self._closed or self._client is None or self._owner is None or self._owner.done():
            return "mcp_resource_unavailable"
        return None

    @property
    def refresh_required(self) -> bool:
        """只记录观察到的目录变化或监听丢失，不在后台改变目录。"""
        return self._refresh_required or self.health_code == "mcp_credential_echo"

    @property
    def catalog_notifications(self) -> Literal["not_applicable", "active", "unavailable", "lost"]:
        """区分正在监听、服务不支持和监听中断。"""
        return self._catalog_notifications

    async def start(self) -> None:
        """等待 owner 建立资源；不把 AnyIO 上下文跨任务交给管理请求。"""
        if self._owner is not None or self._closed:
            raise McpPluginError("mcp_resource_reused", "MCP 资源不能重复启动")
        self._owner = create_boundary_task(self._own_resource())
        self._owner.set_name("mcp-plugin-resource")
        await asyncio.shield(self._ready)

    async def _own_resource(self) -> None:
        """同一任务拥有 HTTP 和 SDK 会话；发现、订阅与全目录编译共享启动截止。"""
        from mcp.client.session import ClientSession
        from mcp.client.streamable_http import streamable_http_client

        try:
            transport = None if self._transport_factory is None else self._transport_factory()
            policy = self._profile.network_policy()
            async with AsyncExitStack() as stack:
                async with asyncio.timeout_at(self._startup_deadline):
                    http_client = await stack.enter_async_context(create_sdk_http_client(
                        policy, sensitive_headers=self._headers, transport=transport, allow_idle_stream=True))
                    limits = self._profile.limits
                    observer = self._transport_observer
                    http_client.event_hooks["request"].append(observer.request)
                    http_client.event_hooks["response"].append(observer.response)
                    streams = await stack.enter_async_context(streamable_http_client(
                        policy.request_url, http_client=http_client, max_sse_event_size=limits.max_sse_event_bytes))
                    client = await stack.enter_async_context(ClientSession(*streams,
                        read_timeout_seconds=self._timeout, message_handler=self._legacy_message))
                    self._client = client
                    self._protocol_version = await negotiate_mcp(client, self._profile.protocol, observer,
                        inspect_result=self._require_complete_result)
                    watcher = None if self._for_probe else await self._start_catalog_listener(client, stack)
                    await self._list_tools(client)
                    self._ready.set_result(None)
                try:
                    await self._stop.wait()
                finally:
                    if watcher is not None:
                        watcher.cancel()
                        with suppress(asyncio.CancelledError):
                            await watcher
        except BaseException as exc:
            control = preserve_boundary_control_flow(exc)
            if not self._ready.done():
                observed = self._transport_observer.failure_code
                self._ready.set_exception(control if control is not None else _startup_error(
                    exc, observed, plugin_id=self._configuration.plugin_id))
            elif control is not None:
                raise control from None
            else:
                raise McpPluginError("mcp_resource_failed", "MCP 资源关闭或后台连接失败") from None
        finally:
            self._client = None
            self._closed = True
            self._headers = None
            self._transport_observer.clear_secrets()

    async def _start_catalog_listener(self, client: ClientSession, stack: AsyncExitStack) -> asyncio.Task[None] | None:
        """先订阅再列目录，无法订阅时显式标记不可观察，不阻止只读工具使用。"""
        from mcp import MCPError
        from mcp.client.subscriptions import listen

        if self._protocol_version != MODERN_VERSION:
            return None
        try:
            async with asyncio.timeout(min(2.0, max(0.0, self._startup_deadline - asyncio.get_running_loop().time()))):
                subscription = await stack.enter_async_context(listen(client, tools_list_changed=True))
            if subscription.honored.tools_list_changed is not True:
                self._catalog_notifications = "unavailable"
                return None
            self._catalog_notifications = "active"
            watcher = create_boundary_task(self._watch_catalog(subscription))
            watcher.set_name("mcp-catalog-notifications")
            return watcher
        except (MCPError, RuntimeError, TimeoutError):
            self._catalog_notifications = "unavailable"
            return None

    async def _watch_catalog(self, subscription: Subscription) -> None:
        """只置待刷新标记；监听断开后不重订阅、不重新发现也不重发调用。"""
        try:
            async for _event in subscription:
                self._refresh_required = True
        except Exception:
            pass
        if not self._stop.is_set():
            self._catalog_notifications = "lost"
            self._refresh_required = True

    async def _list_tools(self, client: ClientSession) -> None:
        """只列举一次已发现的服务目录，通知不会触发隐式重列举。"""
        from mcp import types

        cursor: str | None = None
        cursors: set[str] = set()
        names: set[str] = set()
        contributions: list[PluginToolContribution] = []
        max_pages = self._profile.limits.max_pages
        max_tools = self._profile.limits.max_discovered_tools
        for _page in range(max_pages):
            with metadata_request(self._transport_observer, "tools/list", self._protocol_version):
                page = await client.send_request(types.ListToolsRequest(
                    params=types.PaginatedRequestParams(cursor=cursor)), types.ListToolsResult)
            self._require_complete_result(page.model_dump(mode="json", by_alias=True, exclude_none=True))
            for tool in page.tools:
                if tool.name in names or len(names) >= max_tools:
                    raise McpPluginError("mcp_catalog_invalid", "MCP 工具目录重复或超过数量上限")
                names.add(tool.name)
                if tool.name not in self._profile.tools:
                    continue
                contribution = await tool_contribution(self._configuration, self._profile, remote_name=tool.name,
                    description=tool.description, input_schema=tool.input_schema, output_schema=tool.output_schema,
                    protocol_version=self._protocol_version, result_adapter=self._result_adapter)
                if len(contributions) >= self._profile.limits.max_published_tools:
                    raise McpPluginError("mcp_publication_limit", "MCP 选中工具超过发布预算")
                self._output_schemas[tool.name] = tool.output_schema
                contributions.append(contribution)
                self._remote_by_ref[contribution.spec.tool_ref] = tool.name
            cursor = page.next_cursor
            if cursor is None:
                break
            if cursor in cursors:
                raise McpPluginError("mcp_catalog_invalid", "MCP 分页游标重复，目录不完整")
            cursors.add(cursor)
        else:
            raise McpPluginError("mcp_catalog_invalid", "MCP 目录分页超过允许上限")
        if set(self._profile.tools) - names:
            raise McpPluginError("mcp_required_tool_missing", "MCP 服务缺少本地配置要求的工具")
        preview = tuple(name for name in sorted(names) if 0 < len(name.encode("utf-8")) <= 512
                        and not any(unicodedata.category(char).startswith("C") for char in name))[:32]
        self._probe_summary = PluginProbeSummary(self._protocol_version, len(names), preview, len(preview) < len(names))
        self._contributions = tuple(sorted(contributions, key=lambda item: item.spec.tool_ref))
        self._catalog = CompiledToolCatalog(item.spec for item in self._contributions)
        await self._catalog.prepare()

    def _require_complete_result(self, value: dict[str, object]) -> None:
        """采用已解码响应前，先检查凭据回显，再核对普通完成语义。"""
        self._transport_observer.check_decoded(value)
        if value.get("resultType", "complete") != "complete":
            raise McpPluginError("mcp_result_content_unsupported", "MCP 返回不受支持的交互或任务结果")

    def _notification_state(self, state: str) -> None:
        """旧通知通道按真实流状态投影；关闭期间不把主动清理误记为监听丢失。"""
        if not self._stop.is_set():
            self._catalog_notifications = "active" if state == "active" else "lost"
            if state == "lost":
                self._refresh_required = True

    async def _legacy_message(self, message: object) -> None:
        """旧协议通知只标记待刷新；通道异常保守标为丢失，不主动重连或重列目录。"""
        from mcp import types

        if self._protocol_version == MODERN_VERSION:
            return
        if isinstance(message, Exception):
            self._catalog_notifications, self._refresh_required = "lost", True
        elif isinstance(message, types.ToolListChangedNotification):
            self._refresh_required = True

    def _failure(self, code: str, text: str, *, unavailable: bool = False) -> PluginResult:
        return PluginResult("unavailable" if unavailable else "failed", text, self._contract_ref,
                            preview_json=dumps_canonical_json({"code": code}), warnings=(code,))

    async def invoke(self, tool_ref: str, arguments_json: str, context: PluginCallContext) -> PluginResult:
        """排队、参数校验与单次派发共用截止；派发后失败不透明重放。"""
        from mcp import MCPError

        client, catalog = self._client, self._catalog
        if self.health_code is not None or self._stop.is_set() or client is None or catalog is None:
            return self._failure("mcp_unavailable", "MCP 插件当前不可用", unavailable=True)
        remote = self._remote_by_ref.get(tool_ref)
        if remote is None:
            return self._failure("mcp_tool_denied", "MCP 工具不在已准入目录")
        loop = asyncio.get_running_loop()
        deadline = min(context.deadline_monotonic, loop.time() + self._timeout)
        if deadline <= loop.time():
            return self._failure("mcp_deadline_exceeded", "MCP 调用预算已经耗尽", unavailable=True)
        spec = catalog.get(tool_ref)
        validation = spec.parameter_validation
        if context.parameter_validation is not None:
            validation = validation.limited_by(context.parameter_validation)
        limits = next(item.execution_limits for item in self._contributions if item.spec.tool_ref == tool_ref)
        assert limits is not None
        if context.execution_limits is not None:
            limits = limits.limited_by(context.execution_limits)
            deadline = min(deadline, loop.time() + limits.call_timeout_seconds)
        dispatched, phase = False, "validate"
        try:
            async with asyncio.timeout_at(deadline):
                try:
                    issues = await schema_issues(spec.parameters_json, arguments_json, validation,
                        require_object=True, reference=tool_ref)
                    if issues:
                        return self._failure("mcp_arguments_invalid", "MCP 工具参数不符合当前合同")
                    arguments = read_json_object(arguments_json)
                    validate_parameter_constraints(arguments, self._profile, remote)
                except ToolCatalogError:
                    return self._failure("mcp_schema_unavailable", "MCP 工具合同无法完成校验", unavailable=True)
                except ValueError:
                    return self._failure("mcp_arguments_invalid", "MCP 工具参数不符合当前合同")
                phase = "queue"
                async with self._calls.lease(self._configuration.plugin_id,
                        limit=limits.max_concurrent_calls, queued=limits.max_queued_calls, deadline=deadline):
                    phase = "admission"
                    if context.require_admission is not None:
                        await context.require_admission()
                    contribution = next(item for item in self._contributions if item.spec.tool_ref == tool_ref)
                    # 登记失败原样交回任务所有者；不能伪装为已发出的 MCP 调用。
                    phase = "record"
                    await record_external_dispatch(ExternalCallDispatch(ExternalCallKind.PLUGIN, context.call_id,
                        document_digest({"tool_ref": tool_ref, "binding": contribution.binding_identity,
                                         "arguments": arguments})))
                    phase = "admission"
                    if context.require_admission is not None:
                        await context.require_admission()
                    if self.health_code is not None or self._stop.is_set():
                        return self._failure("mcp_unavailable", "MCP 插件当前不可用", unavailable=True)
                    remaining = deadline - loop.time()
                    if remaining <= 0:
                        return self._failure("mcp_deadline_exceeded", "MCP 调用预算已经耗尽", unavailable=True)
                    dispatched = True
                    return await self._invoke_remote(remote, arguments, deadline, remaining, validation)
        except TimeoutError:
            if dispatched:
                return self._failure("mcp_outcome_unknown", "MCP 调用超时，执行结果未知，请勿自动重试")
            if phase in {"validate", "queue"}:
                return self._failure("mcp_deadline_exceeded", "MCP 调用预算已经耗尽", unavailable=True)
            raise
        except McpQueueFull:
            return self._failure("mcp_queue_full", "MCP 调用等待队列已满", unavailable=True)
        except MCPError as error:
            if not dispatched:
                raise
            if self._transport_observer.failure_code == "mcp_credential_echo":
                return self._failure("mcp_credential_echo", "MCP 响应包含凭据回显，内容已拒绝")
            if error.code == -32020:
                self._refresh_required = True
            return self._failure("mcp_outcome_unknown", "MCP 请求已派发但未取得可用结果，请勿自动重试")
        except McpPluginError as error:
            return self._failure(error.code, str(error))
        except (ValueError, RuntimeError, httpx2.HTTPError):
            if not dispatched:
                raise
            return self._failure("mcp_outcome_unknown", "MCP 请求已派发但未取得可用结果，请勿自动重试")

    async def _invoke_remote(self, remote: str, arguments: dict[str, object], deadline: float,
                             remaining: float, validation: ToolParameterValidation) -> PluginResult:
        """类型化 SDK 只发送一次调用；远端输出按独立根和隔离计算预算校验。"""
        from mcp import types

        client = self._client
        if client is None:
            raise McpPluginError("mcp_unavailable", "MCP 资源已关闭")
        result = await client.send_request(types.CallToolRequest(params=types.CallToolRequestParams(
            name=remote, arguments=arguments)), types.CallToolResult, request_read_timeout_seconds=remaining)
        self._require_complete_result(result.model_dump(mode="json", by_alias=True, exclude_none=False))
        if result.is_error:
            return self._failure("mcp_tool_error", "MCP 工具返回执行失败")
        output_schema = self._output_schemas[remote]
        plugin_result = await tool_result(result, self._profile, output_schema, self._protocol_version, validation,
                                          remote_name=remote, result_adapter=self._result_adapter)
        if asyncio.get_running_loop().time() >= deadline:
            raise TimeoutError
        return plugin_result

    async def aclose(self) -> None:
        """通知同一个 owner 退出，等待真实资源终态后才允许管理器启动替代资源。"""
        self._closed = True
        self._stop.set()
        owner = self._owner
        if owner is None:
            self._headers = None
            self._transport_observer.clear_secrets()
            return
        delivered = True
        try:
            await await_owned_task(owner)
        except asyncio.CancelledError:
            # 观察者取消遮蔽的普通失败仍由原任务保存，留待后续关闭交付。
            delivered = not task_needs_observation(owner, cancelled_is_failure=False)
            raise
        finally:
            if owner.done():
                if delivered and self._owner is owner:
                    self._owner = None
                if self._ready.done() and not self._ready.cancelled():
                    self._ready.exception()


def _startup_error(exc: BaseException, boundary_code: str | None = None, *,
                   plugin_id: str | None = None) -> McpPluginError:
    """传递已归类的元数据失败，识别本地网络及启动边界，不暴露上游异常正文。"""
    if boundary_code is not None:
        return McpPluginError(boundary_code, "MCP 响应超过安全内容边界")
    if isinstance(exc, BaseExceptionGroup):
        for nested in exc.exceptions:
            error = _startup_error(nested, plugin_id=plugin_id)
            if error.code != "mcp_start_failed":
                return error
    if isinstance(exc, McpPluginError):
        return exc
    if isinstance(exc, ToolCatalogError):
        return McpPluginError("mcp_" + exc.code, "MCP Schema 未通过有界校验")
    seen: set[int] = set()
    cause: BaseException | None = exc
    while cause is not None and id(cause) not in seen:
        seen.add(id(cause))
        if isinstance(cause, socket.gaierror):
            return McpPluginError("mcp_dns_resolution_failed", "MCP 服务域名解析失败")
        # 非阻塞 TLS 的正常等待会残留在超时异常链，不能据此误判证书或 TLS 协议失败。
        if isinstance(cause, ssl.SSLError) and not isinstance(cause, (ssl.SSLWantReadError, ssl.SSLWantWriteError)):
            reason = getattr(cause, "reason", None)
            verification = getattr(cause, "verify_code", None)
            context = {"failure_stage": "tls", "reason_code": (
                "verify_" + str(verification) if type(verification) is int and 0 <= verification <= 65535
                else "tls_failed")}
            if (isinstance(reason, str) and 0 < len(reason) <= 96 and reason.isascii()
                    and reason.replace("_", "").isalnum()):
                context["upstream_reason"] = reason.lower()
            emit_internal_failure(exc, trace_id=create_trace_id(),
                operation_id="plugin.mcp.startup" + ("" if plugin_id is None else "." + plugin_id), context=context)
            return McpPluginError("mcp_tls_failed", "MCP 服务 TLS 通信或证书校验失败")
        cause = cause.__cause__ or cause.__context__
    if isinstance(exc, httpx2.ConnectError):
        return McpPluginError("mcp_connection_failed", "MCP 服务连接失败")
    if isinstance(exc, httpx2.TimeoutException):
        emit_internal_failure(exc, trace_id=create_trace_id(),
            operation_id="plugin.mcp.startup" + ("" if plugin_id is None else "." + plugin_id),
            context={"failure_stage": "unhandled"})
        return McpPluginError("mcp_transport_timeout", "MCP 服务传输等待超时")
    return McpPluginError("mcp_start_failed", "MCP 发现或资源启动失败，请检查端点、凭证和服务状态")
