"""评测拟稿HTTP适配；只核当前账户能力并调用原操作受理和状态用例。"""

from fastapi import FastAPI, Request, Response

from business_workbench.control.evaluation_preparation import (
    EvaluationPreparationRequest,
    EvaluationPreparationUseCases,
    EvaluationPreparationView,
)
from business_workbench.http_types import Uuid7
from business_workbench.management_contracts import (
    MANAGEMENT_COMMAND_POLICIES,
    KnowledgeManagementError,
    ManagementCapability,
    OperationView,
)
from business_workbench.security import request_session, require_management_capability
from business_workbench.transport import BUSINESS_WORKBENCH_KNOWLEDGE_PATH
from knowledge_base.evaluation.preparation import EVALUATION_PREPARATION_COMMAND_V1


def register_evaluation_preparation_routes(app: FastAPI, *, use_cases: EvaluationPreparationUseCases | None) -> None:
    """已认证账户身份从请求边界取得，执行与恢复属于后台控制用例。"""
    path = BUSINESS_WORKBENCH_KNOWLEDGE_PATH + "/spaces/{space_ref}/evaluation-preparations"

    def service(request: Request, capability: ManagementCapability) -> EvaluationPreparationUseCases:
        """每个动作核当前管理能力，缺失用例时明确不可用。"""
        require_management_capability(request, capability)
        if use_cases is None:
            raise KnowledgeManagementError("knowledge_not_configured", 409)
        return use_cases

    @app.post(path, response_model=OperationView, status_code=202, operation_id="businessWorkbenchPrepareEvaluation")
    async def prepare(
        request: Request, response: Response, space_ref: Uuid7, body: EvaluationPreparationRequest
    ) -> OperationView:
        """以当前登录账户受理拟稿，不等待模型或后台完成。"""
        selected = service(request, MANAGEMENT_COMMAND_POLICIES[EVALUATION_PREPARATION_COMMAND_V1].capability)
        response.headers["Cache-Control"] = "no-store"
        return await selected.prepare(space_ref, body, request_session(request))

    @app.get(
        path + "/{operation_ref}",
        response_model=EvaluationPreparationView,
        operation_id="businessWorkbenchEvaluationPreparation",
    )
    async def state(
        request: Request, response: Response, space_ref: Uuid7, operation_ref: Uuid7
    ) -> EvaluationPreparationView:
        """只读取原拟稿结果，不隐式启动新任务。"""
        selected = service(request, ManagementCapability.VIEW)
        response.headers["Cache-Control"] = "no-store"
        return await selected.state(space_ref, operation_ref, request_session(request))
