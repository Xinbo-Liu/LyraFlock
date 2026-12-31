"""协作组与分支控制接口，沿用工作台认证、同源检查与原消息权限边界。"""

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse

from app.application.agents.directory import AgentError
from app.application.collaboration.access import CollaborationStepError
from app.application.collaboration.service import CollaborationService
from app.schemas.collaboration import (
    CollaborationControl,
    CollaborationCreate,
    CollaborationDetail,
    CollaborationPage,
    CollaborationView,
    GroupKey,
)
from app.schemas.common import WireSafeRef
from app.schemas.context import TrustedContext
from app.schemas.planning import PlanningRequest, PlanningResult
from app.schemas.response import ResponseEnvelope, success_envelope
from business_workbench.context import BusinessWorkbenchRequestContextProvider
from business_workbench.ports import WorkbenchConversationPort
from business_workbench.security import request_session
from business_workbench.transport import BUSINESS_WORKBENCH_CONVERSATION_PATH


def register_collaboration_routes(
    app: FastAPI, conversations: WorkbenchConversationPort, contexts: BusinessWorkbenchRequestContextProvider,
) -> None:
    """组内不接受客户端提供的受理状态、结果正文或身份凭据。"""
    collection = BUSINESS_WORKBENCH_CONVERSATION_PATH + "/collaborations"
    entry = collection + "/{group_ref}"

    def service() -> CollaborationService:
        """并行关闭或未启用目录时拒绝受理。"""
        if conversations.collaboration is None:
            raise AgentError("collaboration_unavailable", 503)
        return conversations.collaboration

    def user(request: Request) -> TrustedContext:
        """始终从当前认证请求投影成员。"""
        return contexts.contexts(request_session(request), trace_id=request.state.trace_id)

    @app.exception_handler(CollaborationStepError)
    async def step_error(request: Request, error: CollaborationStepError) -> JSONResponse:
        """步骤校验被拒时返回公开原因和计划中的位置，保留原状态码。"""
        return JSONResponse({"reason": error.reason, "step_number": error.step_number}, status_code=error.status,
                            headers={"X-Trace-Id": request.state.trace_id})

    @app.get(collection, operation_id="businessWorkbenchCollaborations")
    async def groups(
        conversation_id: WireSafeRef, request: Request, before: GroupKey | None = None,
    ) -> ResponseEnvelope[CollaborationPage]:
        """分页读取当前会话协作组。"""
        return success_envelope(request.state.trace_id, await service().page(user(request), conversation_id, before))

    @app.post(collection, operation_id="businessWorkbenchStartCollaboration")
    async def start(
        conversation_id: WireSafeRef, payload: CollaborationCreate, request: Request,
    ) -> ResponseEnvelope[CollaborationView]:
        """受理一张经过授权核验和依赖检查的计划。"""
        return success_envelope(request.state.trace_id, await service().create(user(request), conversation_id, payload))

    @app.post(collection + "/plan", operation_id="businessWorkbenchPlanCollaboration")
    async def plan(
        conversation_id: WireSafeRef, payload: PlanningRequest, request: Request,
    ) -> ResponseEnvelope[PlanningResult]:
        """先校验可用角色和输入，生成受限计划或追问，按请求决定是否直接执行。"""
        return success_envelope(request.state.trace_id,
                                await service().plan(user(request), conversation_id, payload))

    @app.get(entry, operation_id="businessWorkbenchCollaboration")
    async def get(
        conversation_id: WireSafeRef, group_ref: GroupKey, request: Request,
    ) -> ResponseEnvelope[CollaborationDetail]:
        """读取指定协作组版本与分支结果来源。"""
        return success_envelope(request.state.trace_id, await service().get(user(request), conversation_id, group_ref))

    @app.post(entry + "/control", operation_id="businessWorkbenchControlCollaboration")
    async def decide(
        conversation_id: WireSafeRef, group_ref: GroupKey, payload: CollaborationControl, request: Request,
    ) -> ResponseEnvelope[CollaborationView]:
        """按当前版本停止、调整或继续，过时窗口不会覆盖其他决定。"""
        return success_envelope(request.state.trace_id,
                                await service().decide(user(request), conversation_id, group_ref, payload))
