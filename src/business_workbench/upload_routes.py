"""适配上传 HTTP 请求与当前认证，交接顺序由上传协调者维护。"""

from __future__ import annotations

from collections.abc import Awaitable, Callable

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse

from agent_contracts.knowledge.context import KnowledgeAudienceKind
from agent_contracts.knowledge.primitives import KnowledgeContractError
from agent_contracts.observability.phases import observe_runtime_phase_v1
from app.schemas.common import StrictSchema
from business_workbench.account_contracts import AccountRole
from business_workbench.accounts import AccountStore
from business_workbench.http_types import Uuid7
from business_workbench.management_contracts import (
    KnowledgeIntakePort,
    KnowledgeManagementError,
    ManagementCapability,
    ManagementOperationOrigin,
)
from business_workbench.management_identity import SessionOperationOrigin, management_access_context
from business_workbench.security import request_session, require_management_capability
from business_workbench.transport import BUSINESS_WORKBENCH_KNOWLEDGE_PATH
from business_workbench.upload_contracts import UploadDetails, UploadReconfirmation, UploadRequest, UploadView
from business_workbench.upload_files import (
    UploadError,
)
from business_workbench.upload_handoff import ImportPreparationPort, UploadHandoffCoordinator
from business_workbench.uploads import (
    UploadStore,
    receive_content,
)
from knowledge_base.domain.governance.management import ManagementQueryV1, ManagementViewV1
from knowledge_base.domain.governance.management_catalog import SpaceCatalogRowV1


class UploadPage(StrictSchema):
    """有界暂存列表；不复制知识处理状态。"""

    items: list[UploadView]
    next_after_ref: str | None


_UPLOAD_HTTP_STATUS = {
    "upload_access_revoked": 403,
    "upload_not_found": 404,
    "upload_expired": 410,
    "request_digest_conflict": 409,
    "upload_rights_not_current": 422,
    "upload_quota_exceeded": 507,
    "upload_storage_insufficient": 507,
    "upload_content_already_received_or_receiving": 409,
    "upload_receivers_busy": 429,
    "upload_receiver_conflict": 409,
    "upload_content_required": 409,
    "upload_reconfirmation_disallowed": 409,
    "upload_revision_conflict": 409,
    "upload_size_mismatch": 422,
    "upload_format_mismatch": 422,
}


def register_upload_routes(
    app: FastAPI,
    *,
    store: UploadStore | None,
    accounts: AccountStore,
    management: KnowledgeIntakePort | None,
    preparation: ImportPreparationPort | None,
    revalidate_session: Callable[[Request], Awaitable[None]],
) -> None:
    """登记单文件上传与重连接续入口；接口定义直接进入工作台 OpenAPI。"""

    @app.exception_handler(UploadError)
    async def upload_error(_request: Request, error: UploadError) -> JSONResponse:
        """存储只报告固定失败原因，HTTP 入口维持原公开状态与刷新动作。"""
        status = 413 if error.size_limit_exceeded else _UPLOAD_HTTP_STATUS.get(error.reason, 503)
        return JSONResponse(
            {
                "reason": error.reason,
                "operation_ref": None,
                "existing_source_ref": None,
                "next_action": "refresh",
            },
            status_code=status,
        )

    def storage() -> UploadStore:
        if store is None:
            raise KnowledgeManagementError("knowledge_environment_unavailable")
        return store

    def handoff(request: Request) -> UploadHandoffCoordinator:
        """只把当前 HTTP 认证适配为应用协调者的账户能力。"""

        async def authorize() -> ManagementOperationOrigin:
            await revalidate_session(request)
            return SessionOperationOrigin(accounts, request_session(request))

        return UploadHandoffCoordinator(
            store=store,
            management=management,
            preparation=preparation,
            authorize=authorize,
            require_capability=lambda: require_management_capability(request, ManagementCapability.IMPORT),
        )

    async def require_space(
        request: Request,
        space_ref: str,
        *,
        analysis_only: bool = False,
    ) -> tuple[KnowledgeIntakePort, SpaceCatalogRowV1]:
        await revalidate_session(request)
        return await handoff(request).require_space(
            space_ref, management_access_context(request_session(request)), analysis_only=analysis_only,
        )

    @app.post(
        BUSINESS_WORKBENCH_KNOWLEDGE_PATH + "/spaces/{space_ref}/uploads",
        response_model=UploadView,
        status_code=201,
        operation_id="businessWorkbenchCreateUpload",
    )
    async def create(request: Request, space_ref: Uuid7, body: UploadRequest) -> UploadView:
        service, space = await require_space(request, space_ref, analysis_only=body.public_rights is None)
        replay = await storage().find_replay(body, space_ref, request_session(request).account_ref)
        if replay is not None:
            return replay
        source_ref = body.source_ref
        previous_ref = body.previous_source_version_ref
        if source_ref is not None:
            page = await service.page(
                ManagementQueryV1(
                    ManagementViewV1.SOURCE,
                    request_session(request).organization_context_ref,
                    space_ref,
                    source_ref,
                    authority=management_access_context(request_session(request)),
                )
            )
            if page.view != "source":
                raise KnowledgeManagementError("knowledge_catalog_view_conflict")
            if not any(
                (item.owned or request_session(request).role is not AccountRole.MEMBER)
                and item.current_source_version_ref == previous_ref
                and (item.source_label == body.source_label and item.classification == body.source_classification)
                for item in page.items
            ):
                raise KnowledgeManagementError("source_update_revision_conflict", 409)
        try:
            return await storage().create(
                body,
                space_ref,
                request_session(request).account_ref,
                audience_kind=KnowledgeAudienceKind(space.audience_kind.value),
                rule_operation_ref=(space.usage_rule.operation_ref if space.usage_rule is not None
                                    and space.usage_rule.auto_publish_new_sources else None),
            )
        except KnowledgeContractError:
            raise KnowledgeManagementError("upload_metadata_invalid", 422) from None

    @app.get(
        BUSINESS_WORKBENCH_KNOWLEDGE_PATH + "/uploads",
        response_model=UploadPage,
        operation_id="businessWorkbenchUploads",
    )
    async def uploads(
        request: Request,
        after_ref: Uuid7 | None = None,
        space_ref: Uuid7 | None = None,
        operation_ref: Uuid7 | None = None,
    ) -> UploadPage:
        require_management_capability(request, ManagementCapability.IMPORT)
        if space_ref is not None:
            await require_space(request, space_ref)
        page = UploadPage.model_validate(
            await storage().list_page(request_session(request).account_ref, after_ref, space_ref, operation_ref)
        )
        # 账户归属不能代替当前空间授权；只核验本页去重空间，保留存储游标而不扫描补满。
        if space_ref is None:
            allowed: set[str] = set()
            for reference in dict.fromkeys(item.space_ref for item in page.items):
                try:
                    await require_space(request, reference)
                except KnowledgeManagementError as error:
                    if operation_ref is not None or error.status not in {403, 404}:
                        raise
                else:
                    allowed.add(reference)
            page = page.model_copy(update={"items": [item for item in page.items if item.space_ref in allowed]})
        return page

    @app.get(
        BUSINESS_WORKBENCH_KNOWLEDGE_PATH + "/uploads/{upload_ref}",
        response_model=UploadDetails,
        operation_id="businessWorkbenchUpload",
    )
    async def upload(request: Request, upload_ref: Uuid7) -> UploadDetails:
        require_management_capability(request, ManagementCapability.IMPORT)
        view = await storage().read_details(upload_ref, request_session(request).account_ref)
        await require_space(request, view.space_ref)
        return view

    @app.put(
        BUSINESS_WORKBENCH_KNOWLEDGE_PATH + "/uploads/{upload_ref}/content",
        response_model=UploadView,
        status_code=202,
        operation_id="businessWorkbenchReceiveUpload",
        openapi_extra={
            "requestBody": {
                "required": True,
                "content": {"application/octet-stream": {"schema": {"type": "string", "format": "binary"}}},
            }
        },
    )
    async def content(request: Request, upload_ref: Uuid7) -> UploadView:
        details = await upload(request, upload_ref)
        with observe_runtime_phase_v1("upload_receive", operation_ref=details.operation_ref):
            await receive_content(storage(), upload_ref, request_session(request).account_ref, request.stream())
        return await handoff(request).submit(upload_ref)

    @app.post(
        BUSINESS_WORKBENCH_KNOWLEDGE_PATH + "/uploads/{upload_ref}/submit",
        response_model=UploadView,
        status_code=202,
        operation_id="businessWorkbenchSubmitUpload",
    )
    async def submit(request: Request, upload_ref: Uuid7) -> UploadView:
        return await handoff(request).submit(upload_ref)

    @app.post(
        BUSINESS_WORKBENCH_KNOWLEDGE_PATH + "/uploads/{upload_ref}/confirm-revision",
        response_model=UploadView,
        operation_id="businessWorkbenchConfirmUploadRevision",
    )
    async def confirm_revision(request: Request, upload_ref: Uuid7, body: UploadReconfirmation) -> UploadView:
        """原操作先对账；只有明确未受理才更改当前上传确认修订。"""
        return await handoff(request).confirm_revision(upload_ref, body)
