"""工作台插件目录、个人默认选择与管理员策略接口，分别核验当前主体权限。"""

from typing import Annotated

from fastapi import FastAPI, Path, Query, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from pydantic import Field

from app.application.error_registry import error_spec
from app.application.plugins.configuration import (
    PluginConfigurationService,
)
from app.application.plugins.configuration_policy import (
    PluginConfigurationConflict,
    PluginConfigurationInvalid,
    PluginConfigurationUnavailable,
)
from app.schemas.common import StrictSchema
from app.schemas.mcp_configuration import (
    McpAdmission,
    McpPluginConfiguration,
    McpPolicyInvalid,
    McpProbeConfiguration,
    McpReference,
)
from app.schemas.plugin_configuration import (
    PluginConfigurationRevision,
    PluginConfigurationUpdate,
    PluginConfigurationValidation,
    PluginProbeReceipt,
    PluginProbeRequest,
    TimezoneCatalog,
)
from app.schemas.plugin_directory import PluginDirectory
from app.schemas.response import ErrorCode, ErrorObject, ResponseEnvelope, failure_envelope, success_envelope
from app.schemas.time_calibration import time_calibration_timezones
from business_workbench.accounts import AccountService
from business_workbench.context import BusinessWorkbenchRequestContextProvider
from business_workbench.mcp_instances import register_mcp_instance_routes
from business_workbench.ocr_configuration import register_ocr_configuration_routes
from business_workbench.ports import WorkbenchConversationPort
from business_workbench.security import request_session
from business_workbench.transport import BUSINESS_WORKBENCH_PLUGINS_PATH


class McpPreferences(StrictSchema):
    """当前账号与组织的长期服务选择；不代表当前服务可用或获得执行权限。"""

    plugin_ids: tuple[McpReference, ...]


class McpPreferenceUpdate(StrictSchema):
    """独立修改一个服务，不覆盖其他服务或本条消息的显式选择。"""

    selected: bool = Field(strict=True)


def mcp_request_error_details(error: RequestValidationError) -> dict[str, str] | None:
    """只投影 MCP 已声明字段和受控原因，丢弃输入、上下文及任意对象键。"""
    details: dict[str, str] = {}
    for item in error.errors():
        location = item.get("loc", ())
        if tuple(location[:2]) != ("body", "configuration"):
            continue
        if len(location) > 2 and location[2] == "mcp":
            fields, offset = McpPluginConfiguration.model_fields, 3
        elif len(location) > 2 and location[2] in McpProbeConfiguration.model_fields:
            fields, offset = McpProbeConfiguration.model_fields, 2
        else:
            continue
        cause = item.get("ctx", {}).get("error")
        if isinstance(cause, McpPolicyInvalid):
            details[cause.field] = str(cause)
        else:
            field = location[offset] if len(location) > offset else "configuration"
            if field not in fields:
                field = "configuration"
            if field == "tools" and len(location) > offset + 1 and type(location[offset + 1]) is int:
                field = f"tools[{location[offset + 1]}]"
            details[field] = "字段值不符合要求，请检查必填项、格式与范围。"
        if len(details) >= 16:
            break
    return details or None


def register_plugin_routes(
    app: FastAPI,
    conversations: WorkbenchConversationPort,
    accounts: AccountService,
    contexts: BusinessWorkbenchRequestContextProvider,
) -> None:
    """个人选择绑定当前会话；实例策略另由管理员授权，服务缺失时明确返回不可用。"""

    def service() -> PluginConfigurationService:
        """从已装配实例取得唯一用例，不初始化或回填配置。"""
        value = conversations.plugin_configuration
        if value is None:
            raise PluginConfigurationUnavailable("当前实例未装配插件配置服务")
        return value

    register_mcp_instance_routes(app, service, accounts, contexts)
    register_ocr_configuration_routes(app, service, accounts)

    async def failure(request: Request, error: Exception) -> JSONResponse:
        """只公开固定原因或登记摘要，不回显配置或数据库诊断。"""
        if isinstance(error, PluginConfigurationConflict):
            return JSONResponse(
                {"reason": "plugin_configuration_conflict"},
                status_code=409,
                headers={"X-Trace-Id": request.state.trace_id},
            )
        code = (
            ErrorCode.REQUEST_FIELD_INVALID
            if isinstance(error, PluginConfigurationInvalid)
            else ErrorCode.SERVICE_NOT_READY
        )
        spec = error_spec(code)
        details = error.details if isinstance(error, PluginConfigurationInvalid) else None
        envelope = failure_envelope(request.state.trace_id, ErrorObject(
            code=code, message="配置未通过校验，请修正标出的字段。" if details else spec.public_message,
            details=details))
        return JSONResponse(status_code=spec.http_status, content=envelope.model_dump(mode="json"))

    for error in (PluginConfigurationConflict, PluginConfigurationInvalid, PluginConfigurationUnavailable):
        app.add_exception_handler(error, failure)

    @app.get(
        BUSINESS_WORKBENCH_PLUGINS_PATH,
        response_model=ResponseEnvelope[PluginDirectory],
        operation_id="businessWorkbenchPlugins",
    )
    async def catalog(request: Request) -> ResponseEnvelope[PluginDirectory]:
        """成员读取当前授权目录，平台管理员同时看到可管理的未就绪插件。"""
        actor = request_session(request)
        directory = conversations.plugin_directory
        if directory is None:
            raise PluginConfigurationUnavailable("当前实例未装配插件目录")
        trusted = contexts.contexts(actor, trace_id=request.state.trace_id)
        return success_envelope(
            request.state.trace_id, await directory.catalog(trusted, administrator=actor.role == "platform_admin")
        )

    @app.get(
        BUSINESS_WORKBENCH_PLUGINS_PATH + "/mcp/preferences",
        response_model=ResponseEnvelope[McpPreferences],
        operation_id="businessWorkbenchMcpPreferences",
    )
    async def preferences(request: Request) -> ResponseEnvelope[McpPreferences]:
        """读取本人的默认选择，暂不可用的服务仍可由用户关闭。"""
        ids = await accounts.store.mcp_preferences(request_session(request))
        return success_envelope(request.state.trace_id, McpPreferences(plugin_ids=ids))

    @app.put(
        BUSINESS_WORKBENCH_PLUGINS_PATH + "/mcp/preferences/{plugin_id}",
        response_model=ResponseEnvelope[McpPreferences],
        operation_id="businessWorkbenchMcpPreferenceUpdate",
    )
    async def update_preference(
        request: Request, plugin_id: McpReference, body: McpPreferenceUpdate,
    ) -> ResponseEnvelope[McpPreferences]:
        """开启前核对当前可选目录；关闭不依赖服务在线，读写身份只取自当前会话。"""
        actor = request_session(request)
        if body.selected:
            directory = conversations.plugin_directory
            if directory is None:
                raise PluginConfigurationUnavailable("当前实例未装配插件目录")
            trusted = contexts.contexts(actor, trace_id=request.state.trace_id)
            current = await directory.catalog(trusted, administrator=actor.role == "platform_admin")
            if not any(item.plugin_id == plugin_id and item.integration_kind == "mcp" and item.enabled
                       and item.configured and item.state == "ready" and item.configuration_applied
                       and item.published_tool_count > 0 for item in current.items):
                raise PluginConfigurationInvalid(
                    "当前服务不可选", details={"plugin_id": "当前服务不可选，请刷新服务状态。"},
                )
        ids = await accounts.store.update_mcp_preference(actor, plugin_id, body.selected)
        return success_envelope(request.state.trace_id, McpPreferences(plugin_ids=ids))

    @app.get(
        BUSINESS_WORKBENCH_PLUGINS_PATH + "/timezones",
        response_model=ResponseEnvelope[TimezoneCatalog],
        operation_id="businessWorkbenchPluginTimezones",
    )
    async def timezones(request: Request) -> ResponseEnvelope[TimezoneCatalog]:
        """管理员查询应用时区目录；保存时仍独立验证所选时区。"""
        async with accounts.store.administrator_context(request_session(request)):
            return success_envelope(
                request.state.trace_id, TimezoneCatalog(timezones=list(time_calibration_timezones()))
            )

    @app.get(
        BUSINESS_WORKBENCH_PLUGINS_PATH + "/{plugin_id}/configuration",
        response_model=ResponseEnvelope[PluginConfigurationRevision],
        operation_id="businessWorkbenchPluginConfiguration",
    )
    async def current(request: Request, plugin_id: str) -> ResponseEnvelope[PluginConfigurationRevision]:
        """管理员读取本实例指定插件策略。"""
        async with accounts.store.administrator_context(request_session(request)):
            return success_envelope(request.state.trace_id, await service().current(plugin_id))

    @app.get(
        BUSINESS_WORKBENCH_PLUGINS_PATH + "/{plugin_id}/mcp-admission",
        response_model=ResponseEnvelope[McpAdmission],
        operation_id="businessWorkbenchMcpAdmission",
    )
    async def mcp_admission(request: Request, plugin_id: str) -> ResponseEnvelope[McpAdmission]:
        """管理员读取指定实例的部署准入选项；查询不连接远端或读取秘密。"""
        async with accounts.store.administrator_context(request_session(request)):
            return success_envelope(request.state.trace_id, service().mcp_admission(plugin_id))

    @app.post(
        BUSINESS_WORKBENCH_PLUGINS_PATH + "/{plugin_id}/validate",
        response_model=ResponseEnvelope[PluginConfigurationValidation],
        operation_id="businessWorkbenchPluginValidateDraft",
    )
    async def validate_draft(
        request: Request, plugin_id: str, body: PluginConfigurationUpdate
    ) -> ResponseEnvelope[PluginConfigurationValidation]:
        """管理员纯校验当前修订的草稿，不保存配置或启动网络资源。"""
        async with accounts.store.administrator_context(request_session(request)):
            result = await service().validate_draft(
                plugin_id, body.configuration, expected_revision=body.expected_revision
            )
            return success_envelope(request.state.trace_id, result)

    @app.post(
        BUSINESS_WORKBENCH_PLUGINS_PATH + "/{plugin_id}/probe",
        response_model=ResponseEnvelope[PluginProbeReceipt],
        operation_id="businessWorkbenchPluginProbe",
    )
    async def probe(request: Request, plugin_id: str, body: PluginProbeRequest) -> ResponseEnvelope[PluginProbeReceipt]:
        """持权限锁完成受理，网络和清理等待不占用账户事务，交付前再核管理权限。"""
        actor = request_session(request)
        async with accounts.store.administrator_context(actor):
            operation = await service().submit_probe(
                plugin_id,
                body.configuration,
                expected_revision=body.expected_revision,
                operation_id=body.operation_id,
                requested_by=actor.account_ref,
            )
        result = await service().wait_probe(plugin_id, operation.operation_id)
        async with accounts.store.administrator_context(actor):
            return success_envelope(
                request.state.trace_id, PluginProbeReceipt.model_validate(result, from_attributes=True)
            )

    @app.get(
        BUSINESS_WORKBENCH_PLUGINS_PATH + "/{plugin_id}/probe/{operation_id}",
        response_model=ResponseEnvelope[PluginProbeReceipt],
        operation_id="businessWorkbenchPluginProbeOperation",
    )
    async def probe_operation(
        request: Request,
        plugin_id: str,
        operation_id: Annotated[str, Path(min_length=1, max_length=128, pattern=r"^[A-Za-z0-9_-]+$")],
    ) -> ResponseEnvelope[PluginProbeReceipt]:
        """查询原探测回执，断线后的查询不会重新连接上游。"""
        async with accounts.store.administrator_context(request_session(request)):
            result = service().probe_operation(plugin_id, operation_id)
            return success_envelope(
                request.state.trace_id, PluginProbeReceipt.model_validate(result, from_attributes=True)
            )

    @app.put(
        BUSINESS_WORKBENCH_PLUGINS_PATH + "/{plugin_id}/configuration",
        response_model=ResponseEnvelope[PluginConfigurationRevision],
        operation_id="businessWorkbenchPluginConfigurationUpdate",
    )
    async def update(
        request: Request, plugin_id: str, body: PluginConfigurationUpdate
    ) -> ResponseEnvelope[PluginConfigurationRevision]:
        """校验当前修订后保存完整策略，已受理执行保留自己的原快照。"""
        actor = request_session(request)
        async with accounts.store.administrator_context(actor):
            result = await service().update(
                plugin_id, body.configuration, expected_revision=body.expected_revision, modified_by=actor.account_ref
            )
        return success_envelope(request.state.trace_id, result)

    @app.post(
        BUSINESS_WORKBENCH_PLUGINS_PATH + "/{plugin_id}/apply",
        response_model=ResponseEnvelope[PluginConfigurationRevision],
        operation_id="businessWorkbenchPluginApply",
    )
    async def apply(
        request: Request, plugin_id: str, expected_revision: Annotated[int, Query(ge=1, le=2**53 - 1)]
    ) -> ResponseEnvelope[PluginConfigurationRevision]:
        """管理员重试已保存策略的应用；接收成功不等于运行资源已经就绪。"""
        async with accounts.store.administrator_context(request_session(request)):
            result = await service().apply_current(plugin_id, expected_revision=expected_revision)
        return success_envelope(request.state.trace_id, result)
