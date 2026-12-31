"""知识管理 HTTP 适配：核验当前会话、转换请求并投影权威目录与回执。"""

from __future__ import annotations

import logging
from collections.abc import Callable
from dataclasses import fields
from datetime import UTC
from hashlib import sha256
from typing import Annotated, Literal, TypeGuard

from fastapi import FastAPI, Query, Request, Response
from pydantic import AwareDatetime, BeforeValidator, Field
from starlette.responses import JSONResponse

from agent_contracts.knowledge.primitives import KnowledgeContractError, canonical_json_bytes_v1
from agent_contracts.knowledge.purpose import GENERAL_KNOWLEDGE_POLICY_V1
from agent_contracts.knowledge.query_request import MAX_SELECTED_SOURCE_REFS_V1
from agent_contracts.knowledge.query_result import KnowledgeResultReason
from app.application.answers.definitions import DefinitionConflict, DefinitionDirectory, DefinitionScope
from app.schemas.common import StrictSchema, WireSafeRef
from app.schemas.domain_definitions import DefinitionCommand, DefinitionView
from business_workbench import http_types as _http_types
from business_workbench import management_contracts as _management
from business_workbench.accounts import AccountStore
from business_workbench.context import BusinessWorkbenchRequestContextProvider
from business_workbench.diagnostic_events import WorkbenchFailureV1, emit_workbench_failure_v1
from business_workbench.management_identity import SessionOperationOrigin, management_access_context
from business_workbench.operation_contracts import OperationExecution
from business_workbench.ports import ActiveSourceInspector, PreviewReceiptReader
from business_workbench.security import request_session, require_management_capability
from business_workbench.transport import BUSINESS_WORKBENCH_KNOWLEDGE_PATH
from knowledge_base.domain.governance.control import (
    OperationStatusV1,
    parse_canonical_administrative_request_v1,
)
from knowledge_base.domain.governance.management import ManagementQueryV1, ManagementViewV1
from knowledge_base.domain.governance.management_access_context import ManagementRoleV1
from knowledge_base.domain.governance.management_catalog import (
    BuildCapacityCatalogRowV1,
    BuildPreparationV1,
    EvaluationDatasetChoiceV1,
    ManagementCatalogV1,
    ManagementPageV1,
    OperationTaskV1,
    SourceCatalogRowV1,
    catalog_payload_v1,
)
from knowledge_base.domain.governance.rights import SourceUseTermsV1
from knowledge_base.domain.query.models import KnowledgeQueryFailure
from knowledge_base.ports.errors import (
    KnowledgeCommandError,
    KnowledgeCommandFailureV1,
    KnowledgeReadError,
    KnowledgeReadFailureV1,
)

UseTerms = Annotated[SourceUseTermsV1, BeforeValidator(SourceUseTermsV1.from_object)]


def _is_catalog_projection(
    page: ManagementPageV1[str, object], original: ManagementCatalogV1,
) -> TypeGuard[_management.CatalogPage]:
    """投影保留核心目录的视图、游标和行次序，只允许资料行增加工作台展示字段。"""
    return page.view == original.view and page.next_after_ref == original.next_after_ref and (
        len(page.items) == len(original.items) and all(
            isinstance(item, _management.WorkbenchSourceCatalogRow)
            if isinstance(source, SourceCatalogRowV1) else item is source
            for item, source in zip(page.items, original.items, strict=True)
        )
    )


OperationTaskView = OperationTaskV1


class OperationTaskPage(StrictSchema):
    """默认五十项的实际任务页。"""

    items: list[OperationTaskView] = Field(max_length=50)
    next_after_ref: _http_types.Uuid7 | None


class ActiveSourceVersion(StrictSchema):
    """活动版本收录的资料版本及同次服务端观察的权利有效性。"""

    source_ref: _http_types.Uuid7
    source_version_ref: _http_types.Uuid7
    rights_valid: bool


class SelectedSourceSummary(StrictSchema):
    """本次所选资料的目录摘要；活动版本收录情况与当前目录状态保持独立。"""

    source_ref: _http_types.Uuid7
    source_label: str
    current_source_version_ref: _http_types.Uuid7 | None
    state: str
    rights_state: str | None
    active_rights_state: str | None
    active_rights_valid: bool


class ActiveSourcesView(StrictSchema):
    """活动版本收录的资料及本次选中资料的只读目录状态。"""

    space_ref: _http_types.Uuid7
    active_knowledge_version_ref: _http_types.Uuid7 | None
    observed_at: str | None
    sources: list[ActiveSourceVersion] = Field(max_length=1000)
    selected_sources: list[SelectedSourceSummary] = Field(max_length=MAX_SELECTED_SOURCE_REFS_V1)


class SpaceRequest(StrictSchema):
    """创建当前组织的开发知识空间，不接受客户端声明其他组织。"""

    operation_ref: _http_types.Uuid7
    audience_kind: Literal["organization_private", "platform_public"] = "organization_private"


class SourceSharingRequest(_management.OperationRequest):
    """分享模式、组织内目标及幂等策略时间；主体、空间和所有权由服务端决定。"""

    mode: Literal["private", "selected", "organization"]
    user_refs: list[WireSafeRef] = Field(default_factory=list, max_length=1000)
    department_refs: list[WireSafeRef] = Field(default_factory=list, max_length=1000)
    effective_at: AwareDatetime


class SourceReview(StrictSchema):
    """明确本次构建采用的来源版本和操作者确认的冲突处理结果。"""

    source_version_ref: _http_types.Uuid7
    conflict_group_ref: _http_types.Uuid7 | None = None


class BuildRequest(_management.OperationRequest):
    """明确文档诊断或整空间发布范围；开发评测使用独立命令。"""

    build_scope: Literal["document", "space"]
    source_governance_review: list[SourceReview] = Field(min_length=1, max_length=1000)


EvaluationDefinitionChoice = EvaluationDatasetChoiceV1


class EvaluationDefinitionPage(StrictSchema):
    """开发评测定义目录；草稿及已确认修订与正式构建分离。"""

    items: list[EvaluationDefinitionChoice] = Field(max_length=50)
    next_after_ref: _http_types.Uuid7 | None


BuildPreparation = BuildPreparationV1


class UsageRuleRequest(_management.OperationRequest):
    """设置组织空间后续版本可采用的声明；空值停止套用，操作账户来自当前会话。"""

    expected_rule_revision: _http_types.RuleRevision
    terms: UseTerms | None
    auto_publish_new_sources: bool = False


class RightsConfirmationItem(StrictSchema):
    """以来源版本指定确认对象；空例外采用空间规则，非空采用本次声明。"""

    source_version_ref: _http_types.Uuid7
    exception_terms: UseTerms | None = None


class RightsConfirmationRequest(_management.OperationRequest):
    """同批来源版本在受理事务中确认；未知结果沿用原操作身份查询。"""

    expected_rule_revision: _http_types.RuleRevision
    confirmations: list[RightsConfirmationItem] = Field(min_length=1, max_length=50)


class VersionRequest(_management.OperationRequest):
    """修改当前页面读到的明确知识版本，核对该对象的状态修订。"""

    expected_version_revision: _http_types.Revision


class ActivationRequest(VersionRequest):
    """提交用户实际看到的替换目标；空值明确表示当前没有活动版本。"""

    expected_active_knowledge_version_ref: _http_types.Uuid7 | None


class DevelopmentEvaluationRequest(VersionRequest):
    """独立开发评测的冻结输入；结果不改变正式启用状态。"""

    evaluation_dataset_ref: _http_types.Uuid7
    evaluation_definition_digest: _http_types.ContentDigest


def register_knowledge_routes(
    app: FastAPI,
    *,
    management: _management.KnowledgeManagementPort | None,
    contexts: BusinessWorkbenchRequestContextProvider,
    accounts: AccountStore,
    read_preview_time: PreviewReceiptReader | None = None,
    inspect_active_sources: ActiveSourceInspector | None = None,
    definitions: Callable[[], DefinitionDirectory | None] | None = None,
) -> None:
    """注册知识库接口。完整实例必须装配知识库，离线生成接口定义时可以省略运行依赖。"""

    def service() -> _management.KnowledgeManagementPort:
        if management is None:
            raise _management.KnowledgeManagementError("knowledge_not_configured", 409)
        return management

    async def submit(
        request: Request,
        command: str,
        body: _management.OperationRequest | SpaceRequest,
        space_ref: str | None,
        payload: dict[str, object],
    ) -> _management.OperationView:
        require_management_capability(
            request,
            _management.MANAGEMENT_COMMAND_POLICIES[command].capability,
        )
        raw = canonical_json_bytes_v1(
            {
                "schema_version": 1,
                "operation_ref": body.operation_ref,
                "command_type": command,
                "space_ref": space_ref,
                "expected_access_revision": body.expected_access_revision
                if isinstance(body, _management.OperationRequest)
                else None,
                "payload": payload,
            }
        )
        if len(raw) > 65_536:
            raise _management.KnowledgeManagementError("knowledge_request_too_large", 422)
        try:
            command_request = parse_canonical_administrative_request_v1(raw)
        except KnowledgeContractError:
            raise _management.KnowledgeManagementError("knowledge_request_invalid", 422) from None
        status = await service().accept(
            command_request, origin=SessionOperationOrigin(accounts, request_session(request)),
        )
        logging.getLogger(__name__).info(
            "workbench_knowledge_operation account_ref=%s operation_ref=%s command=%s state=%s",
            request_session(request).account_ref,
            status.operation_ref,
            command,
            status.state.value,
        )
        return _management.OperationView.from_status(status)

    @app.exception_handler(_management.KnowledgeManagementError)
    async def management_error(request: Request, error: _management.KnowledgeManagementError) -> JSONResponse:
        trace_id = getattr(request.state, "trace_id", None)
        headers = {"Cache-Control": "no-store"}
        if isinstance(trace_id, str) and trace_id:
            headers["X-Trace-Id"] = trace_id
        return JSONResponse(
            {
                "reason": error.reason,
                "operation_ref": error.operation_ref,
                "existing_source_ref": error.existing_source_ref,
                "submission_state": error.submission_state,
                "next_action": (
                    "configure_knowledge"
                    if error.reason == "knowledge_not_configured"
                    else "review_active_version"
                    if error.reason == "knowledge_source_not_active"
                    else "review_rights"
                    if error.reason == "knowledge_source_rights_unavailable"
                    else "read_operation"
                    if error.operation_ref
                    else "refresh"
                ),
            },
            status_code=error.status,
            headers=headers,
        )

    @app.exception_handler(KnowledgeReadError)
    async def knowledge_read_failed(request: Request, error: KnowledgeReadError) -> JSONResponse:
        """读取失败与 HTTP 方法无关；POST 提交前的读取也只能提示刷新。"""
        if error.reason is not KnowledgeReadFailureV1.NOT_FOUND:
            emit_workbench_failure_v1(
                error.__cause__ or error,
                trace_id=request.state.trace_id,
                failure=WorkbenchFailureV1.KNOWLEDGE_READ,
            )
        return JSONResponse(
            {
                "reason": "knowledge_environment_unavailable"
                if error.reason is KnowledgeReadFailureV1.UNAVAILABLE
                else "knowledge_operation_unavailable",
                "next_action": "refresh",
            },
            status_code=404 if error.reason is KnowledgeReadFailureV1.NOT_FOUND else 503,
            headers={"Cache-Control": "no-store", "X-Trace-Id": request.state.trace_id},
        )

    @app.exception_handler(KnowledgeCommandError)
    async def knowledge_command_failed(request: Request, error: KnowledgeCommandError) -> JSONResponse:
        """命令明确拒绝保留原业务码；结果未知时读取原操作，不自动重试。"""
        if error.reason is KnowledgeCommandFailureV1.REJECTED:
            return JSONResponse(
                {"reason": error.failure_code, "next_action": "refresh"},
                status_code=403 if error.failure_code == "management_access_denied" else 409,
                headers={"Cache-Control": "no-store", "X-Trace-Id": request.state.trace_id},
            )
        emit_workbench_failure_v1(
            error.__cause__ or error,
            trace_id=request.state.trace_id,
            failure=WorkbenchFailureV1.KNOWLEDGE_COMMAND,
        )
        unavailable = error.reason is KnowledgeCommandFailureV1.UNAVAILABLE
        return JSONResponse(
            {
                "reason": "knowledge_environment_unavailable" if unavailable else "postgres_statement_failed",
                "next_action": "read_operation",
            },
            status_code=503 if unavailable else 500,
            headers={"Cache-Control": "no-store", "X-Trace-Id": request.state.trace_id},
        )

    @app.get(
        BUSINESS_WORKBENCH_KNOWLEDGE_PATH + "/catalog/{view}",
        response_model=_management.CatalogPage,
        operation_id="businessWorkbenchKnowledgeCatalog",
    )
    async def catalog(
        request: Request,
        response: Response,
        view: ManagementViewV1,
        space_ref: _http_types.Uuid7 | None = None,
        subject_ref: _http_types.Uuid7 | None = None,
        after_ref: _http_types.Uuid7 | None = None,
        limit: Annotated[int, Query(ge=1, le=50)] = 50,
        content_digest: Annotated[str, Query(pattern=r"^sha256:[0-9a-f]{64}$")] | None = None,
    ) -> _management.CatalogPage:
        require_management_capability(
            request,
            _management.ManagementCapability.BUILD
            if view is ManagementViewV1.BUILD_PREPARATION
            else _management.ManagementCapability.VIEW,
        )
        try:
            actor = request_session(request)
            query = ManagementQueryV1(
                view,
                actor.organization_context_ref,
                space_ref,
                subject_ref,
                after_ref,
                limit,
                content_digest,
                authority=management_access_context(actor),
            )
        except ValueError:
            raise _management.KnowledgeManagementError("management_query_invalid", 422) from None
        result = await service().page(query)
        if result.view != view.value:
            raise _management.KnowledgeManagementError("knowledge_catalog_view_conflict")
        source_rows = tuple(item for item in result.items if isinstance(item, SourceCatalogRowV1))
        names = (
            await accounts.catalog_owner_names(
                actor,
                tuple(
                    {
                        item.owner.ref
                        for item in source_rows
                        if item.owner is not None and item.owner.identity_source == "workbench"
                    }
                ),
            )
            if source_rows
            else {}
        )
        projected = ManagementPageV1(
            result.view,
            tuple(
                _management.WorkbenchSourceCatalogRow(
                    **{field.name: getattr(item, field.name) for field in fields(SourceCatalogRowV1)},
                    owner_display_name=names.get(item.owner.ref)
                    if item.owner is not None and item.owner.identity_source == "workbench"
                    else None,
                )
                if isinstance(item, SourceCatalogRowV1)
                else item
                for item in result.items
            ),
            result.next_after_ref,
        )
        if not _is_catalog_projection(projected, result):
            raise _management.KnowledgeManagementError("knowledge_catalog_view_conflict")
        if result.view == "analysis" and read_preview_time is not None and space_ref and subject_ref and result.items:
            try:
                observed = await read_preview_time(space_ref, subject_ref, management_access_context(actor))
            except KnowledgeCommandError:
                logging.getLogger(__name__).warning("upload_preview_timing_unavailable")
            else:
                if observed:
                    response.headers["X-Workbench-Preview-Observed-At"] = observed
        return projected

    @app.get(
        BUSINESS_WORKBENCH_KNOWLEDGE_PATH + "/spaces/{space_ref}/active-sources",
        response_model=ActiveSourcesView,
        operation_id="businessWorkbenchKnowledgeActiveSources",
    )
    async def active_sources(
        request: Request,
        space_ref: _http_types.Uuid7,
        source_refs: Annotated[list[_http_types.Uuid7] | None, Query(max_length=MAX_SELECTED_SOURCE_REFS_V1)] = None,
    ) -> ActiveSourcesView:
        """一次查询当前活动版本收录的资料；是否能读正文仍由会话查询重新授权。"""
        require_management_capability(request, _management.ManagementCapability.VIEW)
        scope, space = await _management.resolve_knowledge_space(
            service(), management_access_context(request_session(request)), space_ref,
        )
        if inspect_active_sources is None:
            raise _management.KnowledgeManagementError("knowledge_active_sources_unavailable", 503)
        refs = tuple(sorted(source_refs or []))
        if len(refs) != len(set(refs)):
            raise _management.KnowledgeManagementError("knowledge_source_selection_invalid", 422)
        access = await contexts.current_knowledge_access_snapshot(contexts.contexts(request_session(request)))
        try:
            snapshot = await inspect_active_sources(scope, refs, snapshot=access)
        except KnowledgeQueryFailure as error:
            emit_workbench_failure_v1(
                error, trace_id=request.state.trace_id, failure=WorkbenchFailureV1.ACTIVE_SOURCES,
                reason_code=error.reason.value,
            )
            if error.reason is KnowledgeResultReason.USE_CONTEXT_POLICY_BLOCKED:
                raise _management.KnowledgeManagementError("management_access_denied", 403) from None
            if error.reason in (
                KnowledgeResultReason.KNOWLEDGE_VERSION_CHANGED, KnowledgeResultReason.ACTIVE_VERSION_MISSING,
            ):
                raise _management.KnowledgeManagementError("knowledge_version_changed", 409) from None
            raise _management.KnowledgeManagementError("knowledge_active_sources_unavailable", 503) from None
        except RuntimeError as error:
            emit_workbench_failure_v1(
                error, trace_id=request.state.trace_id, failure=WorkbenchFailureV1.ACTIVE_SOURCES,
                reason_code="unexpected_exception",
            )
            raise _management.KnowledgeManagementError("knowledge_active_sources_unavailable", 503) from None
        if snapshot.space_ref != space_ref or snapshot.knowledge_version_ref != space.active_knowledge_version_ref:
            raise _management.KnowledgeManagementError("knowledge_version_changed", 409)
        return ActiveSourcesView(
            space_ref=space_ref,
            active_knowledge_version_ref=snapshot.knowledge_version_ref,
            observed_at=snapshot.observed_at.isoformat(),
            sources=[
                ActiveSourceVersion(source_ref=member.source_ref, source_version_ref=member.source_version_ref,
                                    rights_valid=member.rights_valid)
                for member in snapshot.source_versions
            ],
            selected_sources=[
                SelectedSourceSummary(
                    source_ref=item.source_ref,
                    source_label=item.source_label,
                    current_source_version_ref=item.current_source_version_ref,
                    state=item.state,
                    rights_state=item.rights_state,
                    active_rights_state=item.active_rights_state,
                    active_rights_valid=item.active_rights_valid,
                )
                for item in snapshot.selected_sources
            ],
        )

    definitions_path = BUSINESS_WORKBENCH_KNOWLEDGE_PATH + "/spaces/{space_ref}/definitions/{source_ref}/{version_ref}"

    async def definition_view(
        request: Request, space_ref: str, source_ref: str, version_ref: str, command: DefinitionCommand | None,
    ) -> DefinitionView:
        """每次变更都重新解析会话、当前权限和活动资料版本，不接受客户端指定审核角色。"""
        if definitions is None or (directory := definitions()) is None:
            raise _management.KnowledgeManagementError("definitions_unavailable", 503)
        session = request_session(request)
        inventory = await active_sources(request, space_ref, [source_ref])
        if not any(item.source_ref == source_ref and item.source_version_ref == version_ref and item.rights_valid
                   for item in inventory.sources):
            raise _management.KnowledgeManagementError("knowledge_version_changed", 409)
        platform = session.role is ManagementRoleV1.PLATFORM_ADMIN
        administrator = platform
        if session.role is ManagementRoleV1.ORGANIZATION_ADMIN:
            _, space = await _management.resolve_knowledge_space(
                service(), management_access_context(session), space_ref,
            )
            administrator = (space.audience_kind.value == "organization_private"
                             and space.organization_context_ref == session.organization_context_ref)
        if command and command.action in {"publish", "reject", "enable", "disable"}:
            require_management_capability(request, _management.ManagementCapability.ACTIVATE)
            if not administrator or (command.action in {"enable", "disable"} and not platform):
                raise _management.KnowledgeManagementError("management_access_denied", 403)
        try:
            return await directory.manage(
                DefinitionScope(space_ref, source_ref, version_ref), actor=session.account_ref,
                administrator=administrator, platform=platform, command=command,
            )
        except DefinitionConflict:
            raise _management.KnowledgeManagementError("definition_conflict", 409) from None

    @app.get(definitions_path, response_model=DefinitionView, operation_id="businessWorkbenchKnowledgeDefinitions")
    async def list_definitions(
        request: Request, space_ref: _http_types.Uuid7, source_ref: _http_types.Uuid7, version_ref: _http_types.Uuid7,
    ) -> DefinitionView:
        """读取可见的业务定义与试点状态。"""
        return await definition_view(request, space_ref, source_ref, version_ref, None)

    @app.post(definitions_path, response_model=DefinitionView,
              operation_id="businessWorkbenchChangeKnowledgeDefinition")
    async def change_definition(
        request: Request, space_ref: _http_types.Uuid7, source_ref: _http_types.Uuid7, version_ref: _http_types.Uuid7,
        body: DefinitionCommand,
    ) -> DefinitionView:
        """显式提交、审核、修订、撤销定义或切换本空间的试点策略。"""
        return await definition_view(request, space_ref, source_ref, version_ref, body)

    @app.get(
        BUSINESS_WORKBENCH_KNOWLEDGE_PATH + "/spaces/{space_ref}/build-preparation",
        response_model=BuildPreparation,
        operation_id="businessWorkbenchKnowledgeBuildPreparation",
    )
    async def prepare_build(
        request: Request,
        space_ref: _http_types.Uuid7,
        build_scope: Literal["document", "space"],
        source_ref: _http_types.Uuid7 | None = None,
        after_ref: _http_types.Uuid7 | None = None,
    ) -> BuildPreparation:
        """只在操作者准备构建或翻页时读取集合，确认提交仍经过原构建事务。"""
        require_management_capability(request, _management.ManagementCapability.BUILD)
        if (build_scope == "document") != (source_ref is not None):
            raise _management.KnowledgeManagementError("build_scope_source_invalid", 422)
        actor = request_session(request)
        result = await service().page(
            ManagementQueryV1(
                ManagementViewV1.BUILD_PREPARATION,
                actor.organization_context_ref,
                space_ref,
                source_ref,
                after_ref=after_ref,
                authority=management_access_context(actor),
            )
        )
        if result.view != "build_preparation":
            raise _management.KnowledgeManagementError("knowledge_catalog_view_conflict")
        if not result.items:
            raise _management.KnowledgeManagementError("knowledge_space_unavailable", 404)
        item = result.items[0]
        if isinstance(item, BuildCapacityCatalogRowV1):
            raise _management.KnowledgeManagementError("build_preparation_too_large", 409)
        preparation = catalog_payload_v1(item, BuildPreparation)
        if preparation.build_scope != build_scope or preparation.source_ref != source_ref:
            raise _management.KnowledgeManagementError("build_preparation_scope_changed", 409)
        return preparation

    @app.get(
        BUSINESS_WORKBENCH_KNOWLEDGE_PATH + "/spaces/{space_ref}/evaluation-definitions",
        response_model=EvaluationDefinitionPage,
        operation_id="businessWorkbenchKnowledgeEvaluationDefinitions",
    )
    async def evaluation_definitions(
        request: Request,
        space_ref: _http_types.Uuid7,
        source_ref: _http_types.Uuid7 | None = None,
        after_ref: _http_types.Uuid7 | None = None,
    ) -> EvaluationDefinitionPage:
        """按文件或空间读取获权题集的当前修订摘要；题目和原文按需读取。"""
        require_management_capability(request, _management.ManagementCapability.VIEW)
        actor = request_session(request)
        page = await service().page(
            ManagementQueryV1(
                ManagementViewV1.EVALUATION_DATASETS,
                actor.organization_context_ref,
                space_ref,
                source_ref,
                after_ref=after_ref,
                authority=management_access_context(actor),
            )
        )
        if page.view != "evaluation_datasets":
            raise _management.KnowledgeManagementError("knowledge_catalog_view_conflict")
        return EvaluationDefinitionPage(
            items=[catalog_payload_v1(item, EvaluationDefinitionChoice) for item in page.items],
            next_after_ref=page.next_after_ref,
        )

    async def accessible_operation(request: Request, operation_ref: str) -> OperationStatusV1:
        """共享状态用例核对主体与对象可见性；运行观察复用该结果，不依赖空间列表查询。"""
        require_management_capability(request, _management.ManagementCapability.VIEW)
        actor = request_session(request)
        status = await service().status(operation_ref, authority=management_access_context(actor))
        if status.space_ref is None:
            raise _management.KnowledgeManagementError("knowledge_operation_unavailable", 404)
        return status

    @app.get(
        BUSINESS_WORKBENCH_KNOWLEDGE_PATH + "/operations/{operation_ref}/diagnostics",
        response_model=list[OperationExecution],
        operation_id="businessWorkbenchKnowledgeOperationDiagnostics",
    )
    async def operation_diagnostics(request: Request, operation_ref: _http_types.Uuid7) -> list[OperationExecution]:
        """只有展开技术诊断时才检查固定宿主单元，不以进程存活推断成功。"""
        return await service().execution(await accessible_operation(request, operation_ref))

    @app.get(
        BUSINESS_WORKBENCH_KNOWLEDGE_PATH + "/operations/{operation_ref}",
        response_model=_management.OperationView,
        operation_id="businessWorkbenchKnowledgeOperation",
    )
    async def operation(request: Request, operation_ref: _http_types.Uuid7) -> _management.OperationView:
        status = await accessible_operation(request, operation_ref)
        return _management.OperationView.from_status(status, service().import_wait_reason)

    @app.get(
        BUSINESS_WORKBENCH_KNOWLEDGE_PATH + "/operations/{operation_ref}/tasks",
        response_model=OperationTaskPage,
        operation_id="businessWorkbenchKnowledgeOperationTasks",
    )
    async def operation_tasks(
        request: Request,
        operation_ref: _http_types.Uuid7,
        after_ref: _http_types.Uuid7 | None = None,
    ) -> OperationTaskPage:
        """打开详情时才读取任务页，沿原操作的组织和空间范围授权。"""
        status = await accessible_operation(request, operation_ref)
        actor = request_session(request)
        page = await service().page(
            ManagementQueryV1(
                ManagementViewV1.OPERATION_TASKS,
                actor.organization_context_ref,
                status.space_ref,
                operation_ref,
                after_ref,
                authority=management_access_context(actor),
            )
        )
        if page.view != "operation_tasks":
            raise _management.KnowledgeManagementError("knowledge_catalog_view_conflict")
        return OperationTaskPage(
            items=[catalog_payload_v1(item, OperationTaskView) for item in page.items],
            next_after_ref=page.next_after_ref,
        )

    @app.post(
        BUSINESS_WORKBENCH_KNOWLEDGE_PATH + "/operations/{operation_ref}/continue",
        response_model=_management.OperationView,
        status_code=202,
        operation_id="businessWorkbenchKnowledgeContinueOperation",
    )
    async def continue_operation(request: Request, operation_ref: _http_types.Uuid7) -> _management.OperationView:
        status = await accessible_operation(request, operation_ref)
        policy = _management.MANAGEMENT_COMMAND_POLICIES.get(status.command_type.value)
        if policy is None or not policy.can_resume:
            raise _management.KnowledgeManagementError("knowledge_operation_cannot_continue", 409)
        require_management_capability(request, policy.capability)
        await service().resume(status)
        return _management.OperationView.from_status(await service().status(
            operation_ref, authority=management_access_context(request_session(request)),
        ))

    @app.post(
        BUSINESS_WORKBENCH_KNOWLEDGE_PATH + "/operations/{operation_ref}/retry-import",
        response_model=_management.OperationView,
        status_code=202,
        operation_id="businessWorkbenchKnowledgeRetryImport",
    )
    async def retry_import(
        request: Request,
        operation_ref: _http_types.Uuid7,
        body: _management.OperationRequest,
    ) -> _management.OperationView:
        """仅为已确认可重试的失败原包建立后续操作，包内容和历次结果保持原身份。"""
        previous = await accessible_operation(request, operation_ref)
        if (
            previous.command_type.value != "import_package.accept.v1"
            or previous.state.value != "failed_retryable"
            or body.operation_ref == operation_ref
        ):
            raise _management.KnowledgeManagementError("import_operation_not_retryable", 409)
        digest = previous.status_detail.to_json_object().get("import_manifest_digest")
        if not isinstance(digest, str):
            raise _management.KnowledgeManagementError("import_operation_not_retryable", 409)
        return await submit(
            request,
            "import_package.accept.v1",
            body,
            previous.space_ref,
            {"manifest_digest": digest, "retry_previous_operation_ref": operation_ref},
        )

    @app.post(
        BUSINESS_WORKBENCH_KNOWLEDGE_PATH + "/spaces",
        response_model=_management.OperationView,
        status_code=202,
        operation_id="businessWorkbenchKnowledgeCreateSpace",
    )
    async def create_space(request: Request, body: SpaceRequest) -> _management.OperationView:
        return await submit(
            request,
            "space.register.v1",
            body,
            None,
            {
                "audience_kind": body.audience_kind,
                "organization_context_ref": request_session(request).organization_context_ref
                if body.audience_kind == "organization_private"
                else None,
                "use_context": GENERAL_KNOWLEDGE_POLICY_V1.default_use_context,
            },
        )

    @app.post(
        BUSINESS_WORKBENCH_KNOWLEDGE_PATH + "/spaces/{space_ref}/usage-rule",
        response_model=_management.OperationView,
        status_code=202,
        operation_id="businessWorkbenchKnowledgeSetUsageRule",
    )
    async def set_usage_rule(
        request: Request,
        space_ref: _http_types.Uuid7,
        body: UsageRuleRequest,
    ) -> _management.OperationView:
        return await submit(
            request,
            "space.usage_rule.set.v1",
            body,
            space_ref,
            {
                "operator_ref": request_session(request).account_ref,
                "operator_identity_source": "workbench",
                "expected_rule_revision": body.expected_rule_revision,
                "terms": None if body.terms is None else body.terms.to_canonical_object(),
                **({"auto_publish_new_sources": True} if body.auto_publish_new_sources else {}),
            },
        )

    @app.post(
        BUSINESS_WORKBENCH_KNOWLEDGE_PATH + "/spaces/{space_ref}/confirm-use",
        response_model=_management.OperationView,
        status_code=202,
        operation_id="businessWorkbenchKnowledgeConfirmUse",
    )
    async def confirm_use(
        request: Request,
        space_ref: _http_types.Uuid7,
        body: RightsConfirmationRequest,
    ) -> _management.OperationView:
        items = sorted(body.confirmations, key=lambda item: item.source_version_ref)
        if len({item.source_version_ref for item in items}) != len(items):
            raise _management.KnowledgeManagementError("rights_confirmation_order_invalid", 422)
        return await submit(
            request,
            "source.rights.confirm.v1",
            body,
            space_ref,
            {
                "operator_ref": request_session(request).account_ref,
                "operator_identity_source": "workbench",
                "expected_rule_revision": body.expected_rule_revision,
                "confirmations": [item.model_dump() for item in items],
            },
        )

    @app.post(
        BUSINESS_WORKBENCH_KNOWLEDGE_PATH + "/spaces/{space_ref}/sources/{source_ref}/{action}",
        response_model=_management.OperationView,
        status_code=202,
        operation_id="businessWorkbenchKnowledgeSourceAction",
    )
    async def source_action(
        request: Request,
        space_ref: _http_types.Uuid7,
        source_ref: _http_types.Uuid7,
        action: Annotated[str, Field(pattern="^(recycle|restore|purge)$")],
        body: _management.OperationRequest,
    ) -> _management.OperationView:
        return await submit(
            request,
            f"source.{'revoke' if action=='purge' else action}.v1",
            body,
            space_ref,
            {"source_ref": source_ref},
        )

    @app.put(
        BUSINESS_WORKBENCH_KNOWLEDGE_PATH + "/spaces/{space_ref}/sources/{source_ref}/access",
        response_model=_management.OperationView,
        status_code=202,
        operation_id="businessWorkbenchShareSource",
    )
    async def share_source(
        request: Request,
        space_ref: _http_types.Uuid7,
        source_ref: _http_types.Uuid7,
        body: SourceSharingRequest,
    ) -> _management.OperationView:
        """按空间组织核对分享目标并保留原归属人；管理员操作不把资料改归自己。"""
        actor = request_session(request)
        has_targets = bool(body.user_refs or body.department_refs)
        if (body.mode == "selected") != has_targets:
            raise _management.KnowledgeManagementError("sharing_targets_invalid", 422)
        _scope, space = await _management.resolve_knowledge_space(
            service(), management_access_context(actor), space_ref,
        )
        if space.organization_context_ref is None:
            raise _management.KnowledgeManagementError("management_access_denied", 403)
        page = await service().page(
            ManagementQueryV1(
                ManagementViewV1.SOURCE,
                actor.organization_context_ref,
                space_ref,
                source_ref,
                authority=management_access_context(actor),
            )
        )
        if page.view != "source" or len(page.items) != 1:
            raise _management.KnowledgeManagementError("knowledge_source_unavailable", 404)
        source = page.items[0]
        if source.owner is None or (not source.owned and actor.role is ManagementRoleV1.MEMBER):
            raise _management.KnowledgeManagementError("management_access_denied", 403)
        await accounts.require_sharing_targets(
            actor,
            tuple(body.user_refs),
            tuple(body.department_refs),
            organization_context_ref=space.organization_context_ref,
        )
        empty: dict[str, object] = {"user_account_refs": [], "department_refs": [], "position_refs": []}
        allow = (
            empty
            if body.mode == "organization"
            else {
                "user_account_refs": [
                    {"identity_source": identity, "ref": ref}
                    for identity, ref in sorted(
                        {
                            (source.owner.identity_source, source.owner.ref),
                            *(("workbench", ref) for ref in body.user_refs),
                        }
                    )
                ],
                "department_refs": [
                    {"identity_source": "workbench", "ref": ref} for ref in sorted(set(body.department_refs))
                ],
                "position_refs": [],
            }
        )
        policy: dict[str, object] = {
            "acl_policy_ref": body.operation_ref,
            "policy_version": 1,
            "space_ref": space_ref,
            "policy_kind": "space_authenticated" if body.mode == "organization" else "restricted",
            "allow": allow,
            "deny": empty,
            "required_scope_refs": [],
            "effective_at": body.effective_at.astimezone(UTC).isoformat(timespec="microseconds").replace("+00:00", "Z"),
            "expires_at": None,
        }
        policy["canonical_digest"] = "sha256:" + sha256(canonical_json_bytes_v1(policy)).hexdigest()
        return await submit(
            request, "source_access.assign.v1", body, space_ref, {"source_ref": source_ref, "acl_policy": policy}
        )

    @app.post(
        BUSINESS_WORKBENCH_KNOWLEDGE_PATH + "/spaces/{space_ref}/build",
        response_model=_management.OperationView,
        status_code=202,
        operation_id="businessWorkbenchKnowledgeBuild",
    )
    async def build(
        request: Request,
        space_ref: _http_types.Uuid7,
        body: BuildRequest,
    ) -> _management.OperationView:
        return await submit(
            request,
            "knowledge_version.build.v1",
            body,
            space_ref,
            {
                "build_scope": body.build_scope,
                "source_governance_review": [item.model_dump() for item in body.source_governance_review],
            },
        )

    @app.post(
        BUSINESS_WORKBENCH_KNOWLEDGE_PATH + "/spaces/{space_ref}/versions/{version_ref}/evaluate",
        response_model=_management.OperationView,
        status_code=202,
        operation_id="businessWorkbenchKnowledgeVersionEvaluate",
    )
    async def evaluate_version(
        request: Request,
        space_ref: _http_types.Uuid7,
        version_ref: _http_types.Uuid7,
        body: DevelopmentEvaluationRequest,
    ) -> _management.OperationView:
        return await submit(
            request,
            "knowledge_version.evaluate.v1",
            body,
            space_ref,
            {
                "knowledge_version_ref": version_ref,
                "expected_version_revision": body.expected_version_revision,
                "evaluation_dataset_ref": body.evaluation_dataset_ref,
                "evaluation_definition_digest": body.evaluation_definition_digest,
            },
        )

    @app.post(
        BUSINESS_WORKBENCH_KNOWLEDGE_PATH + "/spaces/{space_ref}/versions/{version_ref}/activate",
        response_model=_management.OperationView,
        status_code=202,
        operation_id="businessWorkbenchKnowledgeVersionActivate",
    )
    async def activate_version(
        request: Request,
        space_ref: _http_types.Uuid7,
        version_ref: _http_types.Uuid7,
        body: ActivationRequest,
    ) -> _management.OperationView:
        """启用前核对用户确认的活动版本，来源授权继续由控制事务读取。"""
        # 规范命令正文要求修订号保持十进制字符串，不在路由中转成 JSON 数值。
        return await submit(
            request,
            "knowledge_version.activate.v1",
            body,
            space_ref,
            {
                "knowledge_version_ref": version_ref,
                "expected_version_revision": body.expected_version_revision,
                "expected_active_knowledge_version_ref": body.expected_active_knowledge_version_ref,
            },
        )

    @app.post(
        BUSINESS_WORKBENCH_KNOWLEDGE_PATH + "/spaces/{space_ref}/versions/{version_ref}/deactivate",
        response_model=_management.OperationView,
        status_code=202,
        operation_id="businessWorkbenchKnowledgeVersionDeactivate",
    )
    async def deactivate_version(
        request: Request,
        space_ref: _http_types.Uuid7,
        version_ref: _http_types.Uuid7,
        body: VersionRequest,
    ) -> _management.OperationView:
        """停用明确的活动版本，不替用户选择其他候选。"""
        return await submit(
            request,
            "knowledge_version.deactivate.v1",
            body,
            space_ref,
            {"knowledge_version_ref": version_ref, "expected_version_revision": body.expected_version_revision},
        )
