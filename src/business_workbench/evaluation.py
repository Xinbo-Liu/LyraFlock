"""评测结果 HTTP 适配：当前账户授权后调用评测应用用例。"""

from fastapi import FastAPI, Request, Response

from agent_contracts.knowledge.context import CurrentUserAccessSnapshotV1
from business_workbench.content_access import ContentAccess
from business_workbench.context import BusinessWorkbenchRequestContextProvider
from business_workbench.control.evaluation import (
    CurrentOperator,
    EvaluationAxisDetail,
    EvaluationAxisPage,
    EvaluationFinalization,
    EvaluationManagement,
    EvaluationReviewRequest,
    EvaluationReviewSaved,
    _evaluation_errors,
)
from business_workbench.http_types import Uuid7
from business_workbench.management_contracts import (
    KnowledgeManagementError,
    ManagementCapability,
)
from business_workbench.security import request_session, require_management_capability
from business_workbench.transport import BUSINESS_WORKBENCH_KNOWLEDGE_PATH


def register_evaluation_routes(
    app: FastAPI, *, contexts: BusinessWorkbenchRequestContextProvider, management: EvaluationManagement | None
) -> None:
    """只在工作台注册；能力判断、账户重读和正文无缓存覆盖每个入口。"""
    path = BUSINESS_WORKBENCH_KNOWLEDGE_PATH + "/spaces/{space_ref}/evaluations/{run_ref}"

    def service(
        request: Request, response: Response, capability: ManagementCapability
    ) -> tuple[EvaluationManagement, CurrentOperator]:
        require_management_capability(request, capability)
        if management is None:
            raise KnowledgeManagementError("knowledge_not_configured", 409)
        response.headers["Cache-Control"] = "no-store"
        context = contexts.contexts(request_session(request))

        async def current() -> CurrentUserAccessSnapshotV1:
            return await contexts.current_knowledge_access_snapshot(context)

        return management, current

    @app.get(path + "/axes", response_model=EvaluationAxisPage, operation_id="businessWorkbenchEvaluationAxes")
    async def axes(
        request: Request,
        response: Response,
        space_ref: Uuid7,
        run_ref: Uuid7,
        after_sample_ref: Uuid7 | None = None,
        after_axis_code: str | None = None,
    ) -> EvaluationAxisPage:
        selected, current = service(request, response, ManagementCapability.VIEW)
        if (after_sample_ref is None) != (after_axis_code is None):
            raise KnowledgeManagementError("evaluation_cursor_invalid", 422)
        with _evaluation_errors():
            return await selected.page(
                space_ref,
                run_ref,
                None if after_sample_ref is None or after_axis_code is None else (after_sample_ref, after_axis_code),
                current,
            )

    @app.get(
        path + "/samples/{sample_ref}/axes/{axis_code}",
        response_model=EvaluationAxisDetail,
        operation_id="businessWorkbenchEvaluationAxis",
    )
    async def axis(
        request: Request, response: Response, space_ref: Uuid7, run_ref: Uuid7, sample_ref: Uuid7, axis_code: str
    ) -> EvaluationAxisDetail:
        selected, current = service(request, response, ManagementCapability.VIEW)
        with _evaluation_errors():
            return await selected.detail(space_ref, run_ref, sample_ref, axis_code, current)

    @app.get(
        path + "/samples/{sample_ref}/axes/{axis_code}/access",
        response_model=ContentAccess,
        operation_id="businessWorkbenchEvaluationAxisAccess",
    )
    async def axis_access(
        request: Request,
        response: Response,
        space_ref: Uuid7,
        run_ref: Uuid7,
        sample_ref: Uuid7,
        axis_code: str,
    ) -> ContentAccess:
        selected, current = service(request, response, ManagementCapability.VIEW)
        with _evaluation_errors():
            return await selected.access(space_ref, run_ref, sample_ref, axis_code, current)

    @app.put(
        path + "/samples/{sample_ref}/axes/{axis_code}/review",
        response_model=EvaluationReviewSaved,
        operation_id="businessWorkbenchEvaluationReview",
    )
    async def review(
        request: Request,
        response: Response,
        space_ref: Uuid7,
        run_ref: Uuid7,
        sample_ref: Uuid7,
        axis_code: str,
        body: EvaluationReviewRequest,
    ) -> EvaluationReviewSaved:
        selected, current = service(request, response, ManagementCapability.REVIEW)
        with _evaluation_errors():
            return await selected.review(space_ref, run_ref, sample_ref, axis_code, body, current)

    @app.post(
        path + "/finalize", response_model=EvaluationFinalization, operation_id="businessWorkbenchEvaluationFinalize"
    )
    async def finalize(
        request: Request, response: Response, space_ref: Uuid7, run_ref: Uuid7
    ) -> EvaluationFinalization:
        selected, current = service(request, response, ManagementCapability.REVIEW)
        with _evaluation_errors():
            return await selected.finalize(space_ref, run_ref, current)
