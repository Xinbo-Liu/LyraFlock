"""把明确应用用例适配为独立登录的工作台 HTTP 应用。

本模块负责工作台传输适配、账户上下文适配和静态页面托管；本包持有账号、登录会话、上传暂存及 OCR 批次与历史。
聊天会话与消息、任务正文流持久化、限流、模型配置与调用及能力目录由 ``app`` 的应用端口与运行容器提供。
"""

from __future__ import annotations

import re
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Annotated, Literal

from fastapi import FastAPI, Query, Request, Response
from fastapi.exceptions import RequestValidationError
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from starlette.exceptions import HTTPException as StarletteHTTPException
from starlette.types import Scope

from agent_contracts.runtime.timezone import PROJECT_DISPLAY_TIMEZONE
from agent_contracts.workbench_operations import (
    WORKBENCH_BOOTSTRAP_OPERATION_ID,
    WORKBENCH_CREATE_CONVERSATION_OPERATION_ID,
    WORKBENCH_DELETE_CONVERSATION_OPERATION_ID,
    WORKBENCH_LIST_CONVERSATIONS_OPERATION_ID,
    WORKBENCH_PURGE_CONVERSATION_OPERATION_ID,
    WORKBENCH_READ_CONVERSATION_OPERATION_ID,
    WORKBENCH_RESTORE_CONVERSATION_OPERATION_ID,
    WORKBENCH_SEND_MESSAGE_OPERATION_ID,
)
from app.application.auth.session import SessionAuthorizationError
from app.application.conversation.errors import ConversationServiceError
from app.application.conversation.recycle_contracts import ConversationRecycleConflict
from app.application.error_registry import error_spec
from app.application.readiness import INTERNAL_TRANSPORT_READINESS_CHECK_REF
from app.application.storage_errors import StorageUnavailableError
from app.attachment_transport import create_attachment_router
from app.http.request_limits import BoundedJsonRoute
from app.request_contracts import ApiRequestError
from app.schemas.attachments import attachment_size_error
from app.schemas.common import WireIdempotencyRef, WireSafeRef
from app.schemas.conversation import (
    ConversationCreateData,
    ConversationDeleteData,
    ConversationListData,
    ConversationMessageData,
    WorkbenchMessageCreate,
)
from app.schemas.conversation_recycle import ConversationRecycleResult, ConversationTrashPage
from app.schemas.feedback import FeedbackReference
from app.schemas.health import ReadinessCheck, ReadinessCheckStatus
from app.schemas.limits import (
    CONVERSATION_DETAIL_DEFAULT_MESSAGE_LIMIT,
    CONVERSATION_DETAIL_MAX_MESSAGE_LIMIT,
    CONVERSATION_LIST_DEFAULT_LIMIT,
    CONVERSATION_LIST_MAX_LIMIT,
)
from app.schemas.model_configuration import ModelProfileCatalog
from app.schemas.response import (
    ErrorCode,
    ErrorEnvelope,
    ErrorObject,
    ResponseEnvelope,
    failure_envelope,
    success_envelope,
)
from app.schemas.window import ConversationCreateRequest
from app.schemas.workbench import require_https_origin
from business_workbench.accounts import CSRF_HEADER, AccountError, AccountService, AccountStore
from business_workbench.citations import WorkbenchConversationCitations, present_citations
from business_workbench.context import (
    BusinessWorkbenchRequestContextProvider,
    require_workbench_operation,
)
from business_workbench.contracts import (
    BusinessWorkbenchBootstrapData,
    BusinessWorkbenchConversationDetail,
)
from business_workbench.diagnostic_events import WorkbenchFailureV1, emit_workbench_failure_v1
from business_workbench.knowledge import register_knowledge_routes
from business_workbench.ocr.routes import register_ocr_routes
from business_workbench.ocr.service import OcrService
from business_workbench.ports import WorkbenchApplicationServices, WorkbenchControlServices
from business_workbench.security import (
    account_error_response,
    authorize_request,
    register_account_routes,
    request_session,
)
from business_workbench.transport import (
    BUSINESS_WORKBENCH_ASSETS_PATH,
    BUSINESS_WORKBENCH_BOOTSTRAP_PATH,
    BUSINESS_WORKBENCH_CITATIONS_PATH,
    BUSINESS_WORKBENCH_CONVERSATION_PATH,
    BUSINESS_WORKBENCH_CONVERSATIONS_PATH,
    BUSINESS_WORKBENCH_DOCUMENT_FRAME_PATH,
    BUSINESS_WORKBENCH_MESSAGES_PATH,
    BUSINESS_WORKBENCH_READ_CITATIONS_OPERATION_ID,
    BUSINESS_WORKBENCH_UI_PATH,
)
from business_workbench.upload_handoff import ImportPreparationPort
from business_workbench.upload_routes import register_upload_routes
from business_workbench.uploads import UploadStore
from host_filesystem.path_safety import has_redirect_path_component


def _readiness_reason_for_workbench(check: ReadinessCheck) -> str:
    """把稳定就绪码解释为工作台可读提示，不改动原始 readiness 字段。"""

    match (check.check_ref, check.reason_code):
        case ("material_model_service", "MATERIAL_DOMAIN_NOT_READY"):
            return "问答模型所需材料尚未获准用于真实调用；模型问答不可用。请维护人员核对模型材料登记。"
        case ("storage", "STORAGE_LOGICAL_SOFT_LIMIT"):
            return "应用数据库接近存储容量警戒线。请维护人员检查数据占用并安排清理或扩容。"
        case ("storage", "STORAGE_DISK_SOFT_LIMIT"):
            return "应用数据所在磁盘的剩余空间接近警戒线。请维护人员检查磁盘占用并安排清理或扩容。"
        case ("storage", "STORAGE_LOGICAL_HARD_LIMIT"):
            return "应用数据库已达到容量阻写线。请维护人员按数据保留规则清理或扩容。"
        case ("storage", "STORAGE_DISK_HARD_LIMIT"):
            return "应用数据所在磁盘的剩余空间低于安全线。请维护人员清理已确认可删的文件或扩容。"
        case ("storage", "STORAGE_CHECK_FAILED"):
            return "无法检查应用数据存储容量。请维护人员查看运行日志并修复容量检查。"
        case ("storage", "STORAGE_MAINTENANCE_NOT_RUN"):
            return "应用数据的定期清理尚未完成。请等待维护任务完成，持续未完成时联系维护人员。"
        case ("storage", "STORAGE_MAINTENANCE_FAILED"):
            return "应用数据的定期清理失败。请维护人员查看运行日志并修复清理任务。"
        case ("storage", "STORAGE_RETENTION_OVERDUE"):
            return "系统产物仍有到期残留，或无法安全确认清理完成。请维护人员检查并完成存储维护任务。"
        case ("storage", "STORAGE_MAINTENANCE_OVERDUE"):
            return "应用数据的定期清理已超过预定时间。请维护人员检查维护任务是否仍在运行。"

    if check.reason_code == "OPTIONAL_UPSTREAM_UNAVAILABLE":
        target = "问答模型" if check.check_ref.startswith("model_") else "一项可选上游服务"
        return f"{target}的连接检查未通过；相关能力可能暂不可用。请维护人员检查服务运行状态和网络连接。"

    if check.required and check.status is ReadinessCheckStatus.NOT_READY:
        return "一项必需的运行检查未通过。请维护人员核对运行就绪检查和日志。"
    if check.status is ReadinessCheckStatus.NOT_READY:
        return "一项运行检查未就绪；相关能力可能暂不可用。请维护人员核对运行就绪检查和日志。"
    return "一项运行检查提示风险；当前功能是否受影响尚不明确。请维护人员核对运行就绪检查和日志。"


def register_business_workbench_routes(
    *,
    app: FastAPI,
    request_trace_id: Callable[[Scope], str],
    services: WorkbenchApplicationServices,
    contexts: BusinessWorkbenchRequestContextProvider,
    account_store: AccountStore,
    static_root: Path,
    base_url: str,
    controls: WorkbenchControlServices | None,
    upload_store: UploadStore | None,
    import_preparation: ImportPreparationPort | None,
    ocr_service: OcrService | None,
    plugin_file: Path | None = None,
) -> FastAPI:
    """将已创建的共用应用资源适配为工作台 HTTP 路由。

    参数:
        base_url 表示安装配置中的精确 HTTPS Origin，与监听地址和账户身份分别管理。
        services 提供独立的应用端口；生命周期只由宿主组合入口持有。
        controls 仅在知识服务已装配时可用，未装配仍按相同会话边界响应。
    """

    require_https_origin(base_url)
    if not isinstance(contexts, BusinessWorkbenchRequestContextProvider):
        raise TypeError("业务工作台应用必须接收账户认证适配器")
    index_file = static_root / "index.html"
    assets_root = static_root / "assets"
    if (
        has_redirect_path_component(index_file)
        or has_redirect_path_component(assets_root)
        or not index_file.is_file()
        or not assets_root.is_dir()
    ):
        raise ValueError("业务工作台静态页面制品不可用：index.html 或 assets 缺失、类型不符或路径发生重定向")
    accounts = AccountService(account_store)
    context_provider = contexts
    message_execution = services.execution

    app.router.route_class = BoundedJsonRoute
    register_account_routes(app, accounts)
    from business_workbench.account_management import register_account_management_routes

    register_account_management_routes(app, accounts)
    from business_workbench.agents import register_agent_routes
    from business_workbench.collaboration import register_collaboration_routes

    register_agent_routes(app, services.conversation, context_provider)
    register_collaboration_routes(app, services.conversation, context_provider)
    from business_workbench.model_configuration import register_model_configuration_routes

    register_model_configuration_routes(app, services.conversation, accounts, plugin_file)
    from business_workbench.plugins import mcp_request_error_details, register_plugin_routes

    register_plugin_routes(app, services.conversation, accounts, context_provider)
    from business_workbench.diagnostics import register_diagnostic_routes

    management = controls.knowledge if controls is not None else None
    register_diagnostic_routes(app, services.diagnostics, management)
    register_knowledge_routes(
        app,
        management=management,
        contexts=context_provider,
        accounts=account_store,
        read_preview_time=controls.read_preview_time if controls is not None else None,
        inspect_active_sources=services.inspect_active_sources,
    )
    from business_workbench.processing import register_processing_routes

    register_processing_routes(app, reader=controls.processing if controls is not None else None, management=management)
    from business_workbench.publication import register_publication_routes

    register_publication_routes(
        app,
        repository=controls.publications if controls is not None else None,
        accounts=account_store,
        caller_uid=controls.caller_uid if controls is not None else None,
    )
    from business_workbench.evaluation import register_evaluation_routes
    from business_workbench.evaluation_definitions import register_evaluation_definition_routes
    from business_workbench.evaluation_preparation_routes import register_evaluation_preparation_routes
    from business_workbench.preview import register_preview_routes

    register_preview_routes(
        app,
        contexts=context_provider,
        catalog=controls.preview if controls is not None else None,
        material_reader=controls.material_content if controls is not None else None,
    )
    register_evaluation_routes(
        app, contexts=context_provider, management=controls.evaluation if controls is not None else None
    )
    register_evaluation_definition_routes(
        app, contexts=context_provider, management=controls.definitions if controls is not None else None
    )
    register_evaluation_preparation_routes(app, use_cases=controls.preparation if controls is not None else None)

    async def revalidate_session(request: Request) -> None:
        """长上传交接前重新检查会话撤销和截止。"""
        await authorize_request(request, accounts, base_url)

    app.include_router(create_attachment_router(
        services.conversation, BUSINESS_WORKBENCH_CONVERSATION_PATH, "businessWorkbench",
        lambda request, _write: context_provider.contexts(request_session(request), trace_id=request.state.trace_id),
        revalidate_session))
    register_ocr_routes(app, service=ocr_service, revalidate_session=revalidate_session)
    register_upload_routes(
        app,
        accounts=account_store,
        store=upload_store,
        management=management,
        preparation=import_preparation,
        revalidate_session=revalidate_session,
    )
    app.mount(
        BUSINESS_WORKBENCH_ASSETS_PATH,
        StaticFiles(directory=assets_root, check_dir=True),
        name="business_workbench-assets",
    )

    @app.middleware("http")
    async def enforce_session_boundary(
        request: Request, call_next: Callable[[Request], Awaitable[Response]],
    ) -> Response:
        """每次请求校验来源和账户会话，并统一添加浏览器安全头。"""
        request.state.trace_id = request_trace_id(request.scope)
        try:
            await authorize_request(request, accounts, base_url)
        except AccountError as error:
            response: Response = account_error_response(error)
        except StorageUnavailableError as error:
            response = await handle_storage_unavailable(request, error)
        else:
            response = await call_next(request)
        headers = response.headers
        headers["Cache-Control"] = "no-store"
        headers["X-Content-Type-Options"] = "nosniff"
        headers["X-Frame-Options"] = "DENY"
        headers["Referrer-Policy"] = "no-referrer"
        headers["Content-Security-Policy"] = (
            "default-src 'self'; script-src 'self'; style-src 'self'; "
            "img-src 'self' blob: data:; connect-src 'self'; frame-src 'self'; worker-src 'self'; "
            "frame-ancestors 'none'; base-uri 'none'"
        )
        if request.url.path == BUSINESS_WORKBENCH_DOCUMENT_FRAME_PATH:
            # 仅 Office 隔离文档允许生成的排版样式；不扩大工作台主页面的内容策略。
            headers["X-Frame-Options"] = "SAMEORIGIN"
            headers["Content-Security-Policy"] = (
                "default-src 'none'; script-src 'self'; style-src 'self' 'unsafe-inline'; "
                "img-src blob: data:; font-src blob: data:; connect-src 'none'; "
                "frame-ancestors 'self'; base-uri 'none'; form-action 'none'"
            )
        elif re.fullmatch(r"/assets/pdf\.worker\.min-[A-Za-z0-9_-]+\.mjs", request.url.path):
            # PDF 图像解码器只在独立 Worker 使用随制品交付的 WASM，不放宽主页面脚本策略。
            headers["Content-Security-Policy"] = (
                "default-src 'none'; script-src 'self' 'wasm-unsafe-eval'; connect-src 'self'; "
                "worker-src 'none'; base-uri 'none'"
            )
        return response

    @app.exception_handler(StorageUnavailableError)
    async def handle_storage_unavailable(request: Request, exc: StorageUnavailableError) -> JSONResponse:
        """连接或等待预算耗尽沿用未就绪合同；提交结果未知不落入可重试分类。"""
        emit_workbench_failure_v1(
            exc, trace_id=request.state.trace_id, failure=WorkbenchFailureV1.CONVERSATION_UNAVAILABLE
        )
        spec = error_spec(ErrorCode.SERVICE_NOT_READY)
        return _failure_response(request.state.trace_id, spec.http_status, spec.code)

    @app.exception_handler(ConversationRecycleConflict)
    async def handle_recycle_conflict(_request: Request, exc: ConversationRecycleConflict) -> JSONResponse:
        """公开可纠正的回收状态冲突，不将未完成清理报告为成功。"""
        return JSONResponse({"reason": exc.reason}, status_code=409)

    @app.exception_handler(SessionAuthorizationError)
    async def handle_identity_error(request: Request, exc: SessionAuthorizationError) -> JSONResponse:
        """账号复核的明确失效沿登录处理，认证服务故障保留原状态与公开摘要。"""
        if exc.status_code == 401:
            return account_error_response(AccountError("login_required"))
        return _failure_response(request.state.trace_id, exc.status_code, exc.code)

    @app.exception_handler(ApiRequestError)
    @app.exception_handler(ConversationServiceError)
    async def handle_conversation_error(
        _request: Request, exc: ApiRequestError | ConversationServiceError,
    ) -> JSONResponse:
        """保留公开请求与会话错误的状态、消息、详情和 Retry-After。"""

        if exc.code is ErrorCode.SERVICE_NOT_READY:
            emit_workbench_failure_v1(
                exc,
                trace_id=_request.state.trace_id,
                failure=WorkbenchFailureV1.CONVERSATION_UNAVAILABLE,
            )
        envelope = failure_envelope(
            trace_id=_request.state.trace_id,
            error=ErrorObject(code=exc.code, message=exc.message, details=exc.details),
        )
        headers = {**(exc.headers or {}), "Cache-Control": "no-store"}
        return JSONResponse(status_code=exc.status_code, content=envelope.model_dump(mode="json"), headers=headers)

    @app.exception_handler(RequestValidationError)
    async def handle_validation_error(_request: Request, _exc: RequestValidationError) -> JSONResponse:
        """展示附件大小与 MCP 配置的受控说明，其余框架错误保留固定响应。"""

        spec = error_spec(ErrorCode.REQUEST_FIELD_INVALID)
        details = attachment_size_error(_exc.errors()) or mcp_request_error_details(_exc)
        if details:
            message = details.get("size_bytes", "配置未通过校验，请修正标出的字段。")
            envelope = failure_envelope(_request.state.trace_id, ErrorObject(
                code=spec.code, message=message, details=details))
            return JSONResponse(status_code=spec.http_status, content=envelope.model_dump(mode="json"))
        return _failure_response(_request.state.trace_id, spec.http_status, spec.code)

    @app.exception_handler(StarletteHTTPException)
    async def handle_http_error(_request: Request, exc: StarletteHTTPException) -> JSONResponse:
        """把未知路径和方法转换为无内部路径细节的错误响应体。"""

        code = {
            400: ErrorCode.REQUEST_BODY_INVALID,
            405: ErrorCode.METHOD_NOT_ALLOWED,
            413: ErrorCode.REQUEST_BODY_TOO_LARGE,
            415: ErrorCode.UNSUPPORTED_MEDIA_TYPE,
        }.get(exc.status_code, ErrorCode.REQUEST_FIELD_INVALID)
        return _failure_response(_request.state.trace_id, exc.status_code, code)

    @app.exception_handler(Exception)
    async def handle_unexpected_error(request: Request, exc: Exception) -> JSONResponse:
        """记录有界内部诊断并只返回登记的通用错误。"""

        trace_id = request.state.trace_id
        emit_workbench_failure_v1(
            exc,
            trace_id=trace_id,
            failure=WorkbenchFailureV1.HTTP_UNHANDLED,
        )
        return _failure_response(trace_id, 500, ErrorCode.INTERNAL_ERROR)

    @app.get(BUSINESS_WORKBENCH_UI_PATH, include_in_schema=False)
    async def index() -> FileResponse:
        """返回唯一 SPA 入口。"""

        return FileResponse(index_file)

    @app.get(
        BUSINESS_WORKBENCH_BOOTSTRAP_PATH,
        response_model=ResponseEnvelope[BusinessWorkbenchBootstrapData],
        tags=["business_workbench"],
        operation_id=WORKBENCH_BOOTSTRAP_OPERATION_ID,
    )
    async def bootstrap(request: Request) -> ResponseEnvelope[BusinessWorkbenchBootstrapData]:
        """返回当前会话、运行 readiness 和按账户上下文裁剪的能力目录。"""

        trace_id = request.state.trace_id
        trusted = context_provider.contexts(request_session(request), trace_id=trace_id)
        require_workbench_operation(trusted, WORKBENCH_BOOTSTRAP_OPERATION_ID)
        readiness = await services.readiness.check_readiness()
        capabilities = services.capabilities.get_catalog(trusted)
        # 顶部提示汇总资料查询和运行异常；内部 HTTP、来源网段仅保留在原始检查中，边缘状态由宿主核验。
        # 模拟模式及未开放功能属于能力范围，随能力目录独立交付。
        limited_reasons = tuple(
            dict.fromkeys(
                (
                    *(
                        ("资料查询服务尚未就绪；资料上传和浏览仍可使用。",)
                        if management is not None and not services.knowledge_ready()
                        else ()
                    ),
                    *(
                        _readiness_reason_for_workbench(check)
                        for check in readiness.checks
                        if check.status is not ReadinessCheckStatus.READY
                        and check.check_ref not in {INTERNAL_TRANSPORT_READINESS_CHECK_REF, "source_exposure"}
                    ),
                )
            )
        )
        status: Literal["ready", "limited"] = "limited" if limited_reasons else "ready"
        parallel_limit, account_limit = services.conversation.parallel_limits()
        return success_envelope(
            trace_id,
            BusinessWorkbenchBootstrapData(
                web=await services.conversation.web_capabilities(trusted),
                display_timezone=PROJECT_DISPLAY_TIMEZONE,
                agents_enabled=services.conversation.agent_directory is not None,
                parallel_task_limit=parallel_limit,
                account_task_limit=account_limit,
                knowledge_configured=management is not None,
                knowledge_query_available=services.knowledge_ready(),
                username=request_session(request).username,
                csrf_header=CSRF_HEADER,
                csrf_token=request_session(request).csrf_token,
                status=status,
                limited_reasons=limited_reasons,
                readiness=readiness,
                capabilities=capabilities,
                model_profiles=(ModelProfileCatalog(available=False)
                                if services.conversation.model_configuration is None
                                else await services.conversation.model_configuration.catalog()),
            ),
        )

    @app.get(
        BUSINESS_WORKBENCH_CONVERSATIONS_PATH,
        response_model=ResponseEnvelope[ConversationListData],
        tags=["conversations"],
        operation_id=WORKBENCH_LIST_CONVERSATIONS_OPERATION_ID,
    )
    async def list_conversations(
        request: Request,
        limit: Annotated[int, Query(ge=1, le=CONVERSATION_LIST_MAX_LIMIT)] = CONVERSATION_LIST_DEFAULT_LIMIT,
        before_conversation_id: str | None = None,
    ) -> ResponseEnvelope[ConversationListData]:
        """读取当前账户的会话目录；标题来自本人首问，消息预览为空，正文与引用由详情入口实时核权。"""

        trace_id = request.state.trace_id
        trusted = context_provider.contexts(request_session(request), trace_id=trace_id)
        require_workbench_operation(trusted, WORKBENCH_LIST_CONVERSATIONS_OPERATION_ID)
        data = await services.conversation.list_conversations(
            limit, before_conversation_id, trusted_context=trusted, include_preview=False
        )
        return success_envelope(trace_id, data)

    @app.post(
        BUSINESS_WORKBENCH_CONVERSATIONS_PATH,
        response_model=ResponseEnvelope[ConversationCreateData],
        tags=["conversations"],
        operation_id=WORKBENCH_CREATE_CONVERSATION_OPERATION_ID,
    )
    async def create_conversation(
        payload: ConversationCreateRequest,
        request: Request,
    ) -> ResponseEnvelope[ConversationCreateData]:
        """以当前已认证账户上下文创建会话。"""

        trace_id = request.state.trace_id
        trusted = context_provider.contexts(request_session(request), trace_id=trace_id)
        require_workbench_operation(trusted, WORKBENCH_CREATE_CONVERSATION_OPERATION_ID)
        data = await services.conversation.create_conversation(payload, trusted_context=trusted)
        return success_envelope(trace_id, data)

    @app.get(
        BUSINESS_WORKBENCH_CONVERSATIONS_PATH + "/trash",
        response_model=ResponseEnvelope[ConversationTrashPage],
        tags=["conversations"],
        operation_id="businessWorkbenchConversationTrash",
    )
    async def conversation_trash(
        request: Request, limit: Annotated[int, Query(ge=1, le=100)] = 30, before_conversation_id: str | None = None
    ) -> ResponseEnvelope[ConversationTrashPage]:
        """只列当前账户七天内可恢复的聊天，不读取受保护答案。"""
        trusted = context_provider.contexts(request_session(request), trace_id=request.state.trace_id)
        return success_envelope(
            request.state.trace_id, await services.conversation.recycle.list(trusted, limit, before_conversation_id)
        )

    @app.post(
        BUSINESS_WORKBENCH_CONVERSATION_PATH + "/restore",
        response_model=ResponseEnvelope[ConversationRecycleResult],
        tags=["conversations"],
        operation_id=WORKBENCH_RESTORE_CONVERSATION_OPERATION_ID,
    )
    async def restore_conversation(
        conversation_id: str, request: Request
    ) -> ResponseEnvelope[ConversationRecycleResult]:
        """恢复记录不重启已经取消的任务；读取继续经当前权限核对。"""
        trusted = context_provider.contexts(request_session(request), trace_id=request.state.trace_id)
        return success_envelope(
            request.state.trace_id, await services.conversation.recycle.restore(trusted, conversation_id)
        )

    @app.delete(
        BUSINESS_WORKBENCH_CONVERSATIONS_PATH + "/trash/{conversation_id}",
        response_model=ResponseEnvelope[ConversationRecycleResult],
        tags=["conversations"],
        operation_id=WORKBENCH_PURGE_CONVERSATION_OPERATION_ID,
    )
    async def purge_conversation(conversation_id: str, request: Request) -> ResponseEnvelope[ConversationRecycleResult]:
        """单条永久清除，仍有外部结算时返回明确冲突。"""
        trusted = context_provider.contexts(request_session(request), trace_id=request.state.trace_id)
        return success_envelope(
            request.state.trace_id, await services.conversation.recycle.purge(trusted, conversation_id)
        )

    @app.get(
        BUSINESS_WORKBENCH_CONVERSATION_PATH,
        response_model=ResponseEnvelope[BusinessWorkbenchConversationDetail],
        tags=["conversations"],
        operation_id=WORKBENCH_READ_CONVERSATION_OPERATION_ID,
    )
    async def read_conversation(
        conversation_id: str,
        request: Request,
        message_limit: Annotated[int, Query(ge=1, le=CONVERSATION_DETAIL_MAX_MESSAGE_LIMIT)] = (
            CONVERSATION_DETAIL_DEFAULT_MESSAGE_LIMIT
        ),
        before_message_id: str | None = None,
        pending_idempotency_key_ref: WireIdempotencyRef | None = None,
    ) -> ResponseEnvelope[BusinessWorkbenchConversationDetail]:
        """读取会话消息和展示卡片；携带原幂等引用时核对并恢复原提交。

        核对可能补写已受理任务的原消息投影，不创建任务或重派模型、工具。
        """

        trace_id = request.state.trace_id
        trusted = context_provider.contexts(request_session(request), trace_id=trace_id)
        require_workbench_operation(trusted, WORKBENCH_READ_CONVERSATION_OPERATION_ID)
        submission = (
            None
            if pending_idempotency_key_ref is None
            else await services.conversation.read_message_submission(
                conversation_id,
                pending_idempotency_key_ref,
                trusted_context=trusted,
            )
        )
        data = await services.conversation.get_conversation(
            conversation_id,
            message_limit,
            before_message_id,
            trusted_context=trusted,
            unavailable_placeholders=True,
        )
        return success_envelope(
            trace_id, BusinessWorkbenchConversationDetail(**data.model_dump(), submission=submission)
        )

    @app.get(
        BUSINESS_WORKBENCH_CONVERSATION_PATH + "/messages/{message_id}/feedback-reference",
        response_model=ResponseEnvelope[FeedbackReference],
        operation_id="businessWorkbenchMessageFeedbackReference",
    )
    async def message_feedback(
        conversation_id: WireSafeRef, message_id: WireSafeRef, request: Request
    ) -> ResponseEnvelope[FeedbackReference]:
        """成员、组织管理员和平台管理员均可复制本人消息定位，角色不扩大归属范围。"""
        trusted = context_provider.contexts(request_session(request), trace_id=request.state.trace_id)
        return success_envelope(
            request.state.trace_id,
            await services.conversation.message_feedback(conversation_id, message_id, trusted_context=trusted),
        )

    @app.get(
        BUSINESS_WORKBENCH_CITATIONS_PATH,
        response_model=ResponseEnvelope[WorkbenchConversationCitations],
        tags=["conversations"],
        operation_id=BUSINESS_WORKBENCH_READ_CITATIONS_OPERATION_ID,
    )
    async def read_citations(
        conversation_id: str, message_id: str, request: Request
    ) -> ResponseEnvelope[WorkbenchConversationCitations]:
        """每次打开引用都经原历史读取入口重授权，不从页面缓存推导权限。"""
        trace_id = request.state.trace_id
        trusted = context_provider.contexts(request_session(request), trace_id=trace_id)
        data, bindings = await services.conversation.get_conversation_citation_sources(
            conversation_id, message_id, trusted_context=trusted
        )
        return success_envelope(
            trace_id,
            WorkbenchConversationCitations(
                **data.model_dump(), citation_presentations=present_citations(data.citations, bindings)
            ),
        )

    @app.delete(
        BUSINESS_WORKBENCH_CONVERSATION_PATH,
        response_model=ResponseEnvelope[ConversationDeleteData],
        tags=["conversations"],
        operation_id=WORKBENCH_DELETE_CONVERSATION_OPERATION_ID,
    )
    async def delete_conversation(
        conversation_id: str,
        request: Request,
    ) -> ResponseEnvelope[ConversationDeleteData]:
        """软删除当前账号拥有的会话。"""

        trace_id = request.state.trace_id
        trusted = context_provider.contexts(request_session(request), trace_id=trace_id)
        require_workbench_operation(trusted, WORKBENCH_DELETE_CONVERSATION_OPERATION_ID)
        data = await services.conversation.delete_conversation(
            conversation_id,
            trusted_context=trusted,
        )
        return success_envelope(trace_id, data)

    @app.post(
        BUSINESS_WORKBENCH_MESSAGES_PATH,
        response_model=ResponseEnvelope[ConversationMessageData],
        tags=["conversations"],
        operation_id=WORKBENCH_SEND_MESSAGE_OPERATION_ID,
    )
    async def send_message(
        conversation_id: str,
        payload: WorkbenchMessageCreate,
        request: Request,
    ) -> ResponseEnvelope[ConversationMessageData]:
        """复用限流、租约和幂等协调，返回任务受理或原请求回执。"""

        trace_id = request.state.trace_id
        trusted = context_provider.contexts(request_session(request), trace_id=trace_id)
        require_workbench_operation(trusted, WORKBENCH_SEND_MESSAGE_OPERATION_ID)
        data = await message_execution.execute(
            conversation_id=conversation_id,
            request=payload,
            trace_id=trace_id,
            trusted_context=trusted,
        )
        return success_envelope(trace_id, data)

    from business_workbench.tasks import register_task_routes

    register_task_routes(
        app,
        services.conversation,
        lambda request: context_provider.contexts(request_session(request), trace_id=request.state.trace_id),
    )
    return app


def _failure_response(trace_id: str, status_code: int, code: ErrorCode) -> JSONResponse:
    """把已登记业务工作台边界错误序列化为统一响应体。"""

    spec = error_spec(code)
    envelope: ErrorEnvelope = failure_envelope(
        trace_id=trace_id, error=ErrorObject(code=code, message=spec.public_message),
    )
    return JSONResponse(
        status_code=status_code,
        content=envelope.model_dump(mode="json"),
        headers={"Cache-Control": "no-store", "X-Trace-Id": trace_id},
    )


__all__ = ("register_business_workbench_routes",)
