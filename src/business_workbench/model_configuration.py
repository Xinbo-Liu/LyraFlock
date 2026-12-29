"""以工作台账户授权调用实例模型配置应用服务，提供档位查询和平台管理员管理接口。"""

from pathlib import Path

from fastapi import FastAPI, Query, Request
from fastapi.responses import JSONResponse

from agent_contracts.runtime.model_configuration import MODEL_CONFIGURATION_MAX_REVISION
from app.application.error_registry import error_spec
from app.application.model_configuration.service import (
    ModelConfigurationConflict,
    ModelConfigurationInvalid,
    ModelConfigurationService,
    ModelConfigurationUnavailable,
)
from app.schemas.model_configuration import (
    ChatModelDirectory,
    ModelActivation,
    ModelConfigurationHistory,
    ModelConfigurationRestore,
    ModelConfigurationRevision,
    ModelConfigurationUpdate,
    ModelProfileCatalog,
    ModelRegistrationCandidates,
    ModelRegistrationReceipt,
    ModelRegistrationRequest,
    ModelRegistrationServices,
    TextModelCheck,
)
from app.schemas.response import ErrorCode, ErrorObject, ResponseEnvelope, failure_envelope, success_envelope
from business_workbench.accounts import AccountService
from business_workbench.model_catalog import with_deployment
from business_workbench.model_registration_client import call_model_registration
from business_workbench.ports import WorkbenchConversationPort
from business_workbench.security import request_session
from business_workbench.transport import (
    BUSINESS_WORKBENCH_MODEL_CONFIGURATION_PATH,
    BUSINESS_WORKBENCH_MODEL_PROFILES_PATH,
    BUSINESS_WORKBENCH_MODELS_PATH,
)


def register_model_configuration_routes(app: FastAPI, conversations: WorkbenchConversationPort,
                                        accounts: AccountService, plugin_file: Path | None = None) -> None:
    """普通成员只能读可选目录；管理操作在当前账户授权锁内执行。"""
    def service() -> ModelConfigurationService:
        """运行时未装配时返回明确不可用，不在 HTTP 请求中初始化策略。"""
        value = conversations.model_configuration
        if value is None:
            raise ModelConfigurationUnavailable("当前实例未装配模型配置服务")
        return value

    async def failure(request: Request, error: Exception) -> JSONResponse:
        """仅公开中央错误摘要，不回显原始配置或底层异常。"""
        code = (ErrorCode.MODEL_CONFIGURATION_CONFLICT if isinstance(error, ModelConfigurationConflict)
                else ErrorCode.REQUEST_FIELD_INVALID if isinstance(error, ModelConfigurationInvalid)
                else ErrorCode.SERVICE_NOT_READY)
        spec = error_spec(code)
        envelope = failure_envelope(request.state.trace_id, ErrorObject(code=code, message=spec.public_message))
        return JSONResponse(status_code=spec.http_status, content=envelope.model_dump(mode="json"))

    for error in (ModelConfigurationConflict, ModelConfigurationInvalid, ModelConfigurationUnavailable):
        app.add_exception_handler(error, failure)

    @app.get(BUSINESS_WORKBENCH_MODEL_PROFILES_PATH, response_model=ResponseEnvelope[ModelProfileCatalog],
             operation_id="businessWorkbenchModelProfiles")
    async def catalog(request: Request) -> ResponseEnvelope[ModelProfileCatalog]:
        """普通成员读取当前启用档位，不返回管理员修订历史。"""
        request_session(request)
        configuration = conversations.model_configuration
        result = ModelProfileCatalog(available=False) if configuration is None else await configuration.catalog()
        return success_envelope(request.state.trace_id, result)

    @app.get(BUSINESS_WORKBENCH_MODELS_PATH, response_model=ResponseEnvelope[ChatModelDirectory],
             operation_id="businessWorkbenchChatModels")
    async def directory(request: Request) -> ResponseEnvelope[ChatModelDirectory]:
        """管理员可以查看全部已登记模型，包括静态提供方。"""
        async with accounts.store.administrator_context(request_session(request)):
            configuration = conversations.model_configuration
            result = (await configuration.directory() if configuration is not None
                      else ChatModelDirectory(models=(), active_model_ref=None))
            return success_envelope(request.state.trace_id, await with_deployment(result, plugin_file, conversations))

    @app.post(BUSINESS_WORKBENCH_MODELS_PATH + "/{model_ref}/text-check",
              response_model=ResponseEnvelope[TextModelCheck], operation_id="businessWorkbenchCheckChatModel")
    async def check_chat_model(request: Request, model_ref: str) -> ResponseEnvelope[TextModelCheck]:
        """仅平台管理员可发起一次真实文本检查。等待远端期间不占用账号数据库事务。"""
        actor = request_session(request)
        async with accounts.store.administrator_context(actor):
            configuration = service()
        check = await configuration.check_text(model_ref)
        async with accounts.store.administrator_context(actor):
            return success_envelope(request.state.trace_id, check)

    @app.get(BUSINESS_WORKBENCH_MODELS_PATH + "/registration-services",
             response_model=ResponseEnvelope[ModelRegistrationServices],
             operation_id="businessWorkbenchRegistrationServices")
    async def registration_services(request: Request) -> ResponseEnvelope[ModelRegistrationServices]:
        async with accounts.store.administrator_context(request_session(request)):
            result = await call_model_registration(plugin_file, {"action": "services"})
        return success_envelope(request.state.trace_id, ModelRegistrationServices.model_validate(result))

    @app.get(BUSINESS_WORKBENCH_MODELS_PATH + "/registration-services/{service_ref}/models",
             response_model=ResponseEnvelope[ModelRegistrationCandidates],
             operation_id="businessWorkbenchRegistrationCandidates")
    async def candidates(
        request: Request, service_ref: str, generation: str,
    ) -> ResponseEnvelope[ModelRegistrationCandidates]:
        """在管理员所选服务枚举模型，网络授权和凭据由宿主解析。"""
        async with accounts.store.administrator_context(request_session(request)):
            result = await call_model_registration(plugin_file, {
                "action": "discover", "generation": generation, "service_ref": service_ref,
            })
        return success_envelope(request.state.trace_id, ModelRegistrationCandidates.model_validate(result))

    @app.post(BUSINESS_WORKBENCH_MODELS_PATH, response_model=ResponseEnvelope[ModelRegistrationReceipt],
              status_code=202, operation_id="businessWorkbenchRegisterModel")
    async def register(request: Request, body: ModelRegistrationRequest) -> ResponseEnvelope[ModelRegistrationReceipt]:
        actor = request_session(request)
        async with accounts.store.administrator_context(actor):
            result = await call_model_registration(plugin_file, {"action": "register", "actor": actor.account_ref,
                                                            "request": body.model_dump()})
        return success_envelope(request.state.trace_id, ModelRegistrationReceipt.model_validate(result))

    @app.get(BUSINESS_WORKBENCH_MODELS_PATH + "/registrations/{operation_ref}",
             response_model=ResponseEnvelope[ModelRegistrationReceipt],
             operation_id="businessWorkbenchRegistrationStatus")
    async def registration_status(request: Request, operation_ref: str) -> ResponseEnvelope[ModelRegistrationReceipt]:
        async with accounts.store.administrator_context(request_session(request)):
            result = await call_model_registration(plugin_file, {"action": "status", "operation": operation_ref})
        return success_envelope(request.state.trace_id, ModelRegistrationReceipt.model_validate(result))

    @app.put(
        BUSINESS_WORKBENCH_MODELS_PATH + "/{model_ref}/activation",
        response_model=ResponseEnvelope[ChatModelDirectory],
        operation_id="businessWorkbenchActivateChatModel",
    )
    async def activate(request: Request, model_ref: str, body: ModelActivation) -> ResponseEnvelope[ChatModelDirectory]:
        """返回已提交的默认模型选择，部署目录由独立读取请求取得。"""
        async with accounts.store.administrator_context(request_session(request)):
            result = await service().activate(model_ref, body.expected_model_ref)
        return success_envelope(request.state.trace_id, result)

    @app.get(BUSINESS_WORKBENCH_MODEL_CONFIGURATION_PATH, response_model=ResponseEnvelope[ModelConfigurationRevision],
             operation_id="businessWorkbenchModelConfiguration")
    async def current(request: Request, model_ref: str) -> ResponseEnvelope[ModelConfigurationRevision]:
        """管理员读取当前模型的全部档位策略。"""
        async with accounts.store.administrator_context(request_session(request)):
            return success_envelope(request.state.trace_id, await service().current(model_ref))

    @app.put(BUSINESS_WORKBENCH_MODEL_CONFIGURATION_PATH, response_model=ResponseEnvelope[ModelConfigurationRevision],
             operation_id="businessWorkbenchModelConfigurationUpdate")
    async def update(
        request: Request, model_ref: str, body: ModelConfigurationUpdate
    ) -> ResponseEnvelope[ModelConfigurationRevision]:
        """同一策略全部验证并以修订比较保存，运行中的任务继续使用旧快照。"""
        actor = request_session(request)
        async with accounts.store.administrator_context(actor):
            result = await service().update(model_ref, body.configuration, expected_revision=body.expected_revision,
                                             modified_by=actor.account_ref)
        return success_envelope(request.state.trace_id, result)

    @app.get(BUSINESS_WORKBENCH_MODEL_CONFIGURATION_PATH + "/history",
             response_model=ResponseEnvelope[ModelConfigurationHistory],
             operation_id="businessWorkbenchModelConfigurationHistory")
    async def history(
        request: Request,
        model_ref: str,
        before: int | None = Query(default=None, ge=1, le=MODEL_CONFIGURATION_MAX_REVISION),
    ) -> ResponseEnvelope[ModelConfigurationHistory]:
        """修订历史按游标每页最多二十项。"""
        async with accounts.store.administrator_context(request_session(request)):
            result = await service().history(model_ref, before=before)
        return success_envelope(request.state.trace_id, ModelConfigurationHistory(revisions=result))

    @app.post(BUSINESS_WORKBENCH_MODEL_CONFIGURATION_PATH + "/restore",
              response_model=ResponseEnvelope[ModelConfigurationRevision],
              operation_id="businessWorkbenchModelConfigurationRestore")
    async def restore(
        request: Request, model_ref: str, body: ModelConfigurationRestore,
    ) -> ResponseEnvelope[ModelConfigurationRevision]:
        """恢复历史参数会追加修订，不能改写历史或已受理任务。"""
        actor = request_session(request)
        async with accounts.store.administrator_context(actor):
            result = await service().restore(model_ref, body.target_revision, expected_revision=body.expected_revision,
                                              modified_by=actor.account_ref)
        return success_envelope(request.state.trace_id, result)
