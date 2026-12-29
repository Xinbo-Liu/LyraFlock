"""发布工作区 HTTP 适配；账户绑定属于工作台，发布状态及执行属于知识核心。"""

from typing import Annotated, Literal

from fastapi import FastAPI, Request, Response
from pydantic import AfterValidator, BeforeValidator, Field, model_validator

from app.schemas.common import StrictSchema
from business_workbench.accounts import AccountStore
from business_workbench.control.publication import start_publication
from business_workbench.http_types import ContentDigest, Uuid7
from business_workbench.management_contracts import (
    KnowledgeManagementError,
    ManagementCapability,
)
from business_workbench.management_identity import SessionOperationOrigin, management_access_context
from business_workbench.security import request_session, require_management_capability
from business_workbench.transport import BUSINESS_WORKBENCH_KNOWLEDGE_PATH
from knowledge_base.domain.governance.control import SourceGovernanceReviewItemV1
from knowledge_base.domain.governance.publication import (
    PublicationActionV1,
    PublicationDraftChangeV1,
    PublicationDraftV1,
    PublicationPolicyV1,
    PublicationPreflightV1,
    PublicationSourcePageV1,
    PublicationViewV1,
)
from knowledge_base.domain.governance.rights import SourceUseTermsV1
from knowledge_base.ports.publication import PublicationRepositoryPortV1


def _revision(value: str) -> str:
    """数据库修订是有符号 bigint，提前拒绝溢出而非进入 SQL 异常。"""
    if int(value) > 2**63 - 1:
        raise ValueError("publication_revision_invalid")
    return value


Revision = Annotated[str, Field(pattern=r"^(0|[1-9][0-9]{0,18})$"), AfterValidator(_revision)]
UseTerms = Annotated[SourceUseTermsV1, BeforeValidator(SourceUseTermsV1.from_object)]


class PublicationPolicyRequest(StrictSchema):
    """策略使用预期修订，防止其他管理员的更新被覆盖。"""

    expected_revision: Revision
    require_second_confirmation: bool


class PublicationExceptionRequest(StrictSchema):
    """单个版本例外与草稿修订一同保存；空条款表示移除。"""

    expected_revision: Revision
    exception_terms: UseTerms | None


class PublicationConflictRequest(StrictSchema):
    """显式无冲突也是决定，不能由缺省字段自动补造。"""

    source_version_ref: Uuid7
    conflict_group_ref: Uuid7 | None


class PublicationDraftRequest(StrictSchema):
    """当前管理员的可恢复草稿，保存行为不提交实际业务操作。"""

    expected_revision: Revision
    excluded_version_refs: list[Uuid7] = Field(default_factory=list, max_length=1000)
    conflicts: list[PublicationConflictRequest] = Field(default_factory=list, max_length=1000)
    mode: Literal["all", "selected"] = "all"
    included_version_refs: list[Uuid7] = Field(default_factory=list, max_length=1000)
    remove_exception_refs: list[Uuid7] = Field(default_factory=list, max_length=1000)

    @model_validator(mode="after")
    def validate_selection(self) -> "PublicationDraftRequest":
        """在 HTTP 边界将重复身份和矛盾模式作为无效请求拒绝。"""
        self.selection()
        return self

    def selection(self) -> PublicationDraftChangeV1:
        """按稳定身份排序后由领域层核对重复项。"""
        return PublicationDraftChangeV1(
            tuple(sorted(self.excluded_version_refs)),
            tuple(
                SourceGovernanceReviewItemV1(item.source_version_ref, item.conflict_group_ref)
                for item in sorted(self.conflicts, key=lambda item: item.source_version_ref)
            ),
            self.mode,
            tuple(sorted(self.included_version_refs)),
            tuple(sorted(self.remove_exception_refs)),
        )


class PublicationStartRequest(StrictSchema):
    """首次确认固定服务端预检摘要，响应丢失沿同一发布引用恢复。"""

    publication_ref: Uuid7
    snapshot_digest: ContentDigest
    draft_revision: Revision


class PublicationActionRequest(StrictSchema):
    """人工动作携带原修订和幂等身份，不接收操作者身份或业务成功状态。"""

    command_ref: Uuid7
    expected_revision: Revision
    action: PublicationActionV1
    snapshot_digest: ContentDigest | None = None
    draft_revision: Revision | None = None


def register_publication_routes(
    app: FastAPI, *, repository: PublicationRepositoryPortV1 | None, accounts: AccountStore, caller_uid: int | None
) -> None:
    """所有人工动作重新核验当前会话，后台不依赖浏览器保活。"""
    path = BUSINESS_WORKBENCH_KNOWLEDGE_PATH + "/spaces/{space_ref}/publication"

    def service(request: Request, response: Response) -> PublicationRepositoryPortV1:
        """能力检查用于 HTTP 边界，空间范围仍由核心事务独立校验。"""
        require_management_capability(request, ManagementCapability.ACTIVATE)
        response.headers["Cache-Control"] = "no-store"
        if repository is None:
            raise KnowledgeManagementError("knowledge_not_configured", 409)
        return repository

    @app.get(path + "/policy", response_model=PublicationPolicyV1, operation_id="businessWorkbenchPublicationPolicy")
    async def policy(request: Request, response: Response, space_ref: Uuid7) -> PublicationPolicyV1:
        """读取当前策略，已确认发布保留自己的策略快照。"""
        return await service(request, response).policy(space_ref, management_access_context(request_session(request)))

    @app.put(
        path + "/policy", response_model=PublicationPolicyV1, operation_id="businessWorkbenchSavePublicationPolicy"
    )
    async def save_policy(
        request: Request, response: Response, space_ref: Uuid7, body: PublicationPolicyRequest
    ) -> PublicationPolicyV1:
        """修改空间策略并保留原操作者和修订。"""
        return await service(request, response).save_policy(
            space_ref,
            body.expected_revision,
            body.require_second_confirmation,
            management_access_context(request_session(request)),
        )

    @app.get(path + "/draft", response_model=PublicationDraftV1, operation_id="businessWorkbenchPublicationDraft")
    async def draft(request: Request, response: Response, space_ref: Uuid7) -> PublicationDraftV1:
        """恢复当前操作者的草稿，不读取其他管理员尚未确认的编辑。"""
        return await service(request, response).draft(space_ref, management_access_context(request_session(request)))

    @app.put(path + "/draft", response_model=PublicationDraftV1, operation_id="businessWorkbenchSavePublicationDraft")
    async def save_draft(
        request: Request, response: Response, space_ref: Uuid7, body: PublicationDraftRequest
    ) -> PublicationDraftV1:
        """只保存草稿，使用条件确认留待用户首次确认发布。"""
        return await service(request, response).save_draft(
            space_ref, body.expected_revision, body.selection(), management_access_context(request_session(request))
        )

    @app.get(
        path + "/draft/exceptions/{source_version_ref}", response_model=SourceUseTermsV1 | None,
        operation_id="businessWorkbenchPublicationDraftException",
    )
    async def draft_exception(
        request: Request, response: Response, space_ref: Uuid7, source_version_ref: Uuid7
    ) -> SourceUseTermsV1 | None:
        """只读取当前管理员此版本的例外条款。"""
        return await service(request, response).draft_exception(
            space_ref, source_version_ref, management_access_context(request_session(request))
        )

    @app.put(
        path + "/draft/exceptions/{source_version_ref}", response_model=PublicationDraftV1,
        operation_id="businessWorkbenchSavePublicationDraftException",
    )
    async def save_draft_exception(
        request: Request, response: Response, space_ref: Uuid7, source_version_ref: Uuid7,
        body: PublicationExceptionRequest,
    ) -> PublicationDraftV1:
        """只保存一个版本的例外，不能由客户端声明其他管理员身份。"""
        return await service(request, response).save_draft_exception(
            space_ref, source_version_ref, body.expected_revision, body.exception_terms,
            management_access_context(request_session(request)),
        )

    @app.get(
        path + "/preflight", response_model=PublicationPreflightV1, operation_id="businessWorkbenchPublicationPreflight"
    )
    async def preflight(request: Request, response: Response, space_ref: Uuid7) -> PublicationPreflightV1:
        """预检范围、规则和阻断项由知识库在一致快照内计算。"""
        return await service(request, response).preflight(
            space_ref, management_access_context(request_session(request))
        )

    @app.get(
        path + "/sources", response_model=PublicationSourcePageV1, operation_id="businessWorkbenchPublicationSources"
    )
    async def sources(
        request: Request, response: Response, space_ref: Uuid7, after_ref: Uuid7 | None = None
    ) -> PublicationSourcePageV1:
        """资料分页只用于浏览，发布集合由服务端快照独立核验。"""
        return await service(request, response).sources_page(
            space_ref, management_access_context(request_session(request)), after_ref
        )

    @app.get(
        path + "/active", response_model=PublicationViewV1 | None, operation_id="businessWorkbenchActivePublication"
    )
    async def active(request: Request, response: Response, space_ref: Uuid7) -> PublicationViewV1 | None:
        """刷新或其他管理员打开工作区时恢复空间内的同一活动流程。"""
        return await service(request, response).read(space_ref, management_access_context(request_session(request)))

    @app.get(
        path + "/runs/{publication_ref}",
        response_model=PublicationViewV1 | None,
        operation_id="businessWorkbenchPublication",
    )
    async def read(
        request: Request, response: Response, space_ref: Uuid7, publication_ref: Uuid7
    ) -> PublicationViewV1 | None:
        """按已知引用读取历史或活动发布，始终限定当前空间和权限。"""
        return await service(request, response).read(
            space_ref, management_access_context(request_session(request)), publication_ref
        )

    @app.post(
        path + "/runs",
        response_model=PublicationViewV1,
        status_code=202,
        operation_id="businessWorkbenchStartPublication",
    )
    async def start(
        request: Request, response: Response, space_ref: Uuid7, body: PublicationStartRequest
    ) -> PublicationViewV1:
        """先固定原受理主体，再受理核心发布；账号停用会阻断后续步骤。"""
        selected = service(request, response)
        if caller_uid is None:
            raise KnowledgeManagementError("knowledge_environment_unavailable")
        return await start_publication(
            selected, body.publication_ref, space_ref, body.snapshot_digest, body.draft_revision,
            origin=SessionOperationOrigin(accounts, request_session(request)), caller_uid=caller_uid,
        )

    @app.post(
        path + "/runs/{publication_ref}/actions",
        response_model=PublicationViewV1,
        operation_id="businessWorkbenchPublicationAction",
    )
    async def action(
        request: Request, response: Response, space_ref: Uuid7, publication_ref: Uuid7, body: PublicationActionRequest
    ) -> PublicationViewV1:
        """同空间当前管理员可确认或停止，不能替换自动推进的原发起人。"""
        selected = service(request, response)
        authority = management_access_context(request_session(request))
        if await selected.read(space_ref, authority, publication_ref) is None:
            raise KnowledgeManagementError("knowledge_operation_unavailable", 404)
        return await selected.act(
            publication_ref,
            body.action,
            body.expected_revision,
            body.command_ref,
            authority,
            snapshot_digest=body.snapshot_digest,
            draft_revision=body.draft_revision,
        )
