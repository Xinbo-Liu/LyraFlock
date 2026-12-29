"""工作台管理员的实例登记与试调入口，所有策略和授权决策交给已装配服务。"""

from collections.abc import Callable

from fastapi import FastAPI, Request

from app.application.plugins.configuration import (
    PluginConfigurationService,
)
from app.application.plugins.configuration_policy import (
    PluginConfigurationUnavailable,
)
from app.application.plugins.instances import McpInstanceRegistry
from app.schemas.context import TrustedContext
from app.schemas.mcp_instances import (
    McpAdmissionProfiles,
    McpImportCommit,
    McpImportPreview,
    McpImportReceipt,
    McpInstanceFile,
    McpInstanceStatus,
    McpTrialReceipt,
    McpTrialRequest,
    OperationId,
)
from app.schemas.response import ResponseEnvelope, success_envelope
from business_workbench.accounts import AccountService
from business_workbench.context import BusinessWorkbenchRequestContextProvider
from business_workbench.security import request_session
from business_workbench.transport import BUSINESS_WORKBENCH_PLUGINS_PATH


def register_mcp_instance_routes(
    app: FastAPI,
    service: Callable[[], PluginConfigurationService],
    accounts: AccountService,
    contexts: BusinessWorkbenchRequestContextProvider,
) -> None:
    """在工作台注册实例管理接口；每次读取、提交和试调均由管理员会话授权。"""
    prefix = BUSINESS_WORKBENCH_PLUGINS_PATH + "/mcp-instances"

    def instances() -> McpInstanceRegistry:
        registry = service().instances
        if registry is None:
            raise PluginConfigurationUnavailable("当前宿主未配置 MCP 准入档案。")
        return registry

    @app.get(prefix + "/profiles", operation_id="businessWorkbenchMcpProfiles")
    async def profiles(request: Request) -> ResponseEnvelope[McpAdmissionProfiles]:
        async with accounts.store.administrator_context(request_session(request)):
            return success_envelope(request.state.trace_id, McpAdmissionProfiles(profiles=instances().host.profiles()))

    @app.post(prefix + "/preview", operation_id="businessWorkbenchMcpImportPreview")
    async def preview(request: Request, body: McpInstanceFile) -> ResponseEnvelope[McpImportPreview]:
        async with accounts.store.administrator_context(request_session(request)):
            return success_envelope(request.state.trace_id, await instances().preview(body))

    @app.post(prefix + "/commit", operation_id="businessWorkbenchMcpImportCommit")
    async def commit(request: Request, body: McpImportCommit) -> ResponseEnvelope[McpImportReceipt]:
        actor = request_session(request)
        async with accounts.store.administrator_context(actor):
            return success_envelope(request.state.trace_id, await instances().commit(body, actor.account_ref))

    @app.get(prefix + "/{plugin_id}/imports/{operation_id}", operation_id="businessWorkbenchMcpImportReceipt")
    async def receipt(
        request: Request, plugin_id: str, operation_id: OperationId
    ) -> ResponseEnvelope[McpImportReceipt]:
        actor = request_session(request)
        async with accounts.store.administrator_context(actor):
            result = await instances().receipt(plugin_id, operation_id, actor.account_ref)
            return success_envelope(request.state.trace_id, result)

    @app.get(prefix + "/{plugin_id}/export", operation_id="businessWorkbenchMcpExport")
    async def export(request: Request, plugin_id: str) -> McpInstanceFile:
        async with accounts.store.administrator_context(request_session(request)):
            return await instances().export(plugin_id)

    @app.get(prefix + "/{plugin_id}/status", operation_id="businessWorkbenchMcpStatus")
    async def status(request: Request, plugin_id: str) -> ResponseEnvelope[McpInstanceStatus]:
        actor = request_session(request)
        async with accounts.store.administrator_context(actor):
            viewer = contexts.contexts(actor, trace_id=request.state.trace_id)
            return success_envelope(request.state.trace_id, await instances().status(plugin_id, viewer))

    @app.get(prefix + "/{plugin_id}/recovery", operation_id="businessWorkbenchMcpRecoveryFile")
    async def recovery(request: Request, plugin_id: str) -> McpInstanceFile:
        async with accounts.store.administrator_context(request_session(request)):
            return await instances().recovery_file(plugin_id)

    @app.post(prefix + "/{plugin_id}/trial", operation_id="businessWorkbenchMcpTrial")
    async def trial(request: Request, plugin_id: str, body: McpTrialRequest) -> ResponseEnvelope[McpTrialReceipt]:
        actor = request_session(request)

        async def authorized() -> TrustedContext:
            async with accounts.store.administrator_context(actor):
                return contexts.contexts(actor, trace_id=request.state.trace_id)

        await authorized()
        registry = instances()
        current = await registry.store.latest(plugin_id)
        result = await registry.host.trial(current, body, actor.account_ref, authorized)
        await authorized()
        return success_envelope(request.state.trace_id, result)

    @app.get(prefix + "/{plugin_id}/trial/{operation_id}", operation_id="businessWorkbenchMcpTrialReceipt")
    async def trial_receipt(
        request: Request, plugin_id: str, operation_id: OperationId
    ) -> ResponseEnvelope[McpTrialReceipt]:
        actor = request_session(request)
        async with accounts.store.administrator_context(actor):
            return success_envelope(
                request.state.trace_id, instances().host.trial_receipt(plugin_id, operation_id, actor.account_ref)
            )
