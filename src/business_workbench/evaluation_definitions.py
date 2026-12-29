"""评测定义 HTTP 适配：只提取参数、当前账户与管理能力，调用具名用例。"""

from fastapi import FastAPI, Request, Response

from agent_contracts.knowledge.context import CurrentUserAccessSnapshotV1
from business_workbench.content_access import ContentAccess
from business_workbench.context import BusinessWorkbenchRequestContextProvider
from business_workbench.control.evaluation import CurrentOperator
from business_workbench.control.evaluation_definitions import (
    DevelopmentPositiveSampleRequest,
    DevelopmentRefusalSampleRequest,
    EvaluationDefinitionConfirmation,
    EvaluationDefinitionManagement,
    EvaluationDefinitionState,
    EvaluationSampleDetail,
    EvaluationSampleEditRequest,
    EvaluationSampleEvidence,
    EvaluationSampleExclusionRequest,
    InternalDevelopmentDraftRequest,
)
from business_workbench.http_types import ContentDigest, Uuid7
from business_workbench.management_contracts import (
    KnowledgeManagementError,
    ManagementCapability,
)
from business_workbench.security import request_session, require_management_capability
from business_workbench.transport import BUSINESS_WORKBENCH_KNOWLEDGE_PATH


def register_evaluation_definition_routes(
    app: FastAPI,
    *,
    contexts: BusinessWorkbenchRequestContextProvider,
    management: EvaluationDefinitionManagement | None,
) -> None:
    """只接入工作台；确认账户来自当前会话，接口中没有可提交的操作者字段。"""
    path = BUSINESS_WORKBENCH_KNOWLEDGE_PATH + "/spaces/{space_ref}/evaluation-definitions/{dataset_ref}"

    def service(
        request: Request,
        response: Response,
        capability: ManagementCapability = ManagementCapability.VIEW,
    ) -> tuple[EvaluationDefinitionManagement, CurrentOperator]:
        require_management_capability(request, capability)
        if management is None:
            raise KnowledgeManagementError("knowledge_not_configured", 409)
        response.headers["Cache-Control"] = "no-store"
        context = contexts.contexts(request_session(request))

        async def current() -> CurrentUserAccessSnapshotV1:
            return await contexts.current_knowledge_access_snapshot(context)

        return management, current

    @app.post(
        BUSINESS_WORKBENCH_KNOWLEDGE_PATH + "/spaces/{space_ref}/internal-development-drafts",
        response_model=EvaluationDefinitionState,
        status_code=201,
        summary="新建或接续开发校准草稿",
        operation_id="businessWorkbenchCreateInternalDevelopmentDraft",
    )
    async def create_internal_development_draft(
        request: Request,
        response: Response,
        space_ref: Uuid7,
        body: InternalDevelopmentDraftRequest,
    ) -> EvaluationDefinitionState:
        """只从当前授权的来源拟稿；发布须由操作者通过评测定义确认接口提交。"""
        manager, current = service(request, response, ManagementCapability.REVIEW)
        return await manager.create_internal_development_draft(space_ref, body, current=current)

    @app.post(
        path + "/development-refusal-samples",
        response_model=EvaluationDefinitionState,
        operation_id="businessWorkbenchAddDevelopmentRefusalSample",
    )
    async def add_development_refusal(
        request: Request,
        response: Response,
        space_ref: Uuid7,
        dataset_ref: Uuid7,
        body: DevelopmentRefusalSampleRequest,
    ) -> EvaluationDefinitionState:
        """编制无答案或来源歧义题；操作者核对后由真实校准执行验证预期。"""
        manager, current = service(request, response, ManagementCapability.REVIEW)
        return await manager.add_development_refusal(space_ref, dataset_ref, body, current=current)

    @app.post(
        path + "/development-positive-samples",
        response_model=EvaluationDefinitionState,
        operation_id="businessWorkbenchAddDevelopmentPositiveSample",
    )
    async def add_development_positive(
        request: Request,
        response: Response,
        space_ref: Uuid7,
        dataset_ref: Uuid7,
        body: DevelopmentPositiveSampleRequest,
    ) -> EvaluationDefinitionState:
        """从已授权完整片段补正例，待原确认与实际校准重放。"""
        manager, current = service(request, response, ManagementCapability.REVIEW)
        return await manager.add_development_positive(space_ref, dataset_ref, body, current=current)

    @app.get(path, response_model=EvaluationDefinitionState, operation_id="businessWorkbenchEvaluationDefinition")
    async def definition_state(
        request: Request,
        response: Response,
        space_ref: Uuid7,
        dataset_ref: Uuid7,
        definition_digest: ContentDigest | None = None,
        after_ref: Uuid7 | None = None,
    ) -> EvaluationDefinitionState:
        manager, current = service(request, response)
        return await manager.definition_state(space_ref, dataset_ref, definition_digest, after_ref, current=current)

    @app.get(
        path + "/samples/{sample_ref}",
        response_model=EvaluationSampleDetail,
        operation_id="businessWorkbenchEvaluationSample",
    )
    async def sample_detail(
        request: Request,
        response: Response,
        space_ref: Uuid7,
        dataset_ref: Uuid7,
        sample_ref: Uuid7,
        definition_digest: ContentDigest,
    ) -> EvaluationSampleDetail:
        manager, current = service(request, response)
        return await manager.sample_detail(space_ref, dataset_ref, sample_ref, definition_digest, current=current)

    @app.get(
        path + "/samples/{sample_ref}/evidence/{evidence_atom_ref}",
        response_model=EvaluationSampleEvidence,
        operation_id="businessWorkbenchEvaluationSampleEvidence",
    )
    async def sample_evidence(
        request: Request,
        response: Response,
        space_ref: Uuid7,
        dataset_ref: Uuid7,
        sample_ref: Uuid7,
        evidence_atom_ref: Uuid7,
        definition_digest: ContentDigest,
    ) -> EvaluationSampleEvidence:
        manager, current = service(request, response)
        return await manager.sample_evidence(
            space_ref, dataset_ref, sample_ref, evidence_atom_ref, definition_digest, current=current
        )

    @app.get(
        path + "/samples/{sample_ref}/access",
        response_model=ContentAccess,
        operation_id="businessWorkbenchEvaluationSampleAccess",
    )
    async def sample_access(
        request: Request,
        response: Response,
        space_ref: Uuid7,
        dataset_ref: Uuid7,
        sample_ref: Uuid7,
        definition_digest: ContentDigest,
    ) -> ContentAccess:
        manager, current = service(request, response)
        return await manager.sample_access(space_ref, dataset_ref, sample_ref, definition_digest, current=current)

    @app.put(
        path + "/samples/{sample_ref}",
        response_model=EvaluationDefinitionState,
        operation_id="businessWorkbenchEvaluationSampleEdit",
    )
    async def edit_sample(
        request: Request,
        response: Response,
        space_ref: Uuid7,
        dataset_ref: Uuid7,
        sample_ref: Uuid7,
        body: EvaluationSampleEditRequest,
    ) -> EvaluationDefinitionState:
        manager, current = service(request, response, ManagementCapability.REVIEW)
        return await manager.edit_sample(space_ref, dataset_ref, sample_ref, body, current=current)

    @app.post(
        path + "/exclude-samples",
        response_model=EvaluationDefinitionState,
        summary="从当前开发校准草稿排除已核对的不适用题目",
        operation_id="businessWorkbenchExcludeEvaluationSamples",
    )
    async def exclude_samples(
        request: Request,
        response: Response,
        space_ref: Uuid7,
        dataset_ref: Uuid7,
        body: EvaluationSampleExclusionRequest,
    ) -> EvaluationDefinitionState:
        """对当前未确认开发集做一次 CAS 排除，返回新定义供继续逐题审阅。"""
        manager, current = service(request, response, ManagementCapability.REVIEW)
        return await manager.exclude_samples(space_ref, dataset_ref, body, current=current)

    @app.post(
        path + "/confirm",
        response_model=EvaluationDefinitionState,
        operation_id="businessWorkbenchEvaluationDefinitionConfirm",
    )
    async def confirm(
        request: Request,
        response: Response,
        space_ref: Uuid7,
        dataset_ref: Uuid7,
        body: EvaluationDefinitionConfirmation,
    ) -> EvaluationDefinitionState:
        manager, current = service(request, response, ManagementCapability.REVIEW)
        return await manager.confirm(space_ref, dataset_ref, body, current=current)
