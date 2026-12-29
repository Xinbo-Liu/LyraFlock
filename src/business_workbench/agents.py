"""工作台内部的智能体目录、版本、个人偏好与会话选择接口。"""

from typing import Annotated

from fastapi import FastAPI, Query, Request
from fastapi.responses import JSONResponse

from app.application.agents.directory import AgentActor, AgentDirectoryPort, AgentError
from app.schemas.agents import (
    AgentCard,
    AgentCatalog,
    AgentChange,
    AgentCreate,
    AgentEditor,
    AgentFavorite,
    AgentKey,
    ConversationAgent,
    ConversationAgentChange,
)
from app.schemas.common import WireSafeRef
from app.schemas.context import TrustedContext
from app.schemas.response import ResponseEnvelope, success_envelope
from business_workbench.context import BusinessWorkbenchRequestContextProvider
from business_workbench.ports import WorkbenchConversationPort
from business_workbench.security import request_session
from business_workbench.transport import BUSINESS_WORKBENCH_AGENTS_PATH, BUSINESS_WORKBENCH_CONVERSATION_PATH


def register_agent_routes(
    app: FastAPI, conversations: WorkbenchConversationPort, contexts: BusinessWorkbenchRequestContextProvider
) -> None:
    """沿用同一会话中间件的登录、同源、CSRF 和缓存限制，不增加客户端凭据。"""

    def service() -> AgentDirectoryPort:
        """未装配目录的入口不回退到本地假数据。"""
        if conversations.agent_directory is None:
            raise AgentError("agent_directory_unavailable", 503)
        return conversations.agent_directory

    def context(request: Request) -> TrustedContext:
        """只从本次认证结果构建主体。"""
        return contexts.contexts(request_session(request), trace_id=request.state.trace_id)

    def actor(request: Request) -> AgentActor:
        """投影管理与使用判断所需的最小账号事实。"""
        return AgentActor.from_context(context(request))

    @app.exception_handler(AgentError)
    async def agent_error(request: Request, error: AgentError) -> JSONResponse:
        """响应只含已知原因和可供日志定位的追踪引用。"""
        return JSONResponse({"reason": error.reason}, status_code=error.status,
                            headers={"X-Trace-Id": request.state.trace_id})

    @app.get(BUSINESS_WORKBENCH_AGENTS_PATH, operation_id="businessWorkbenchAgents")
    async def catalog(request: Request) -> ResponseEnvelope[AgentCatalog]:
        """返回可用条目和本人可管理的草稿，其他用户看不到草稿或指令。"""
        trusted = context(request)
        user = AgentActor.from_context(trusted)
        services: frozenset[str] = frozenset()
        tools = conversations.agent_tool_refs()
        if conversations.plugin_directory is not None:
            plugins = await conversations.plugin_directory.catalog(trusted, administrator=False)
            tools.update(p.tool_ref for p in plugins.items if p.tool_ref and p.integration_kind != "mcp")
            services = frozenset(p.plugin_id for p in plugins.items if p.plugin_id and p.integration_kind == "mcp")
        items = await service().catalog(user, services=services)
        return success_envelope(
            request.state.trace_id, AgentCatalog(items=items, scopes=user.scopes, tool_refs=sorted(tools),
                                                 collaboration_enabled=conversations.collaboration is not None,
                                                 collaboration_mode=(conversations.collaboration.mode
                                                                     if conversations.collaboration else "paused")),
        )

    @app.post(BUSINESS_WORKBENCH_AGENTS_PATH, operation_id="businessWorkbenchCreateAgent")
    async def create(payload: AgentCreate, request: Request) -> ResponseEnvelope[AgentEditor]:
        """在当前角色可管理的层级创建首个草稿；重复操作身份不会生成多份。"""
        return success_envelope(request.state.trace_id, await service().create(actor(request), payload))

    entry = BUSINESS_WORKBENCH_AGENTS_PATH + "/{agent_id}"

    @app.get(entry, operation_id="businessWorkbenchAgentEditor")
    async def editor(
        agent_id: AgentKey, request: Request, version: Annotated[int | None, Query(ge=1, le=2147483647)] = None
    ) -> ResponseEnvelope[AgentEditor]:
        """只向有管理权的当前账号返回指定版本及历史。"""
        return success_envelope(request.state.trace_id, await service().editor(actor(request), agent_id, version))

    @app.put(entry, operation_id="businessWorkbenchChangeAgent")
    async def change(agent_id: AgentKey, payload: AgentChange, request: Request) -> ResponseEnvelope[AgentEditor]:
        """按预期修订保存新草稿、发布、停用或从历史恢复新草稿。"""
        return success_envelope(request.state.trace_id, await service().change(actor(request), agent_id, payload))

    @app.put(entry + "/favorite", operation_id="businessWorkbenchFavoriteAgent")
    async def favorite(agent_id: AgentKey, payload: AgentFavorite, request: Request) -> ResponseEnvelope[AgentCard]:
        """收藏只影响个人目录排序，不提供使用或管理授权。"""
        data = await service().favorite(actor(request), agent_id, payload.favorite)
        return success_envelope(request.state.trace_id, data)

    selection = BUSINESS_WORKBENCH_CONVERSATION_PATH + "/agent"

    async def conversation_actor(request: Request, conversation_id: str) -> AgentActor:
        """使用消息入口相同的会话可见性和受理权限上限。"""
        trusted = await conversations.prepare_message_execution(conversation_id, trusted_context=context(request))
        return AgentActor.from_context(trusted)

    @app.get(selection, operation_id="businessWorkbenchConversationAgent")
    async def read_selection(conversation_id: WireSafeRef, request: Request) -> ResponseEnvelope[ConversationAgent]:
        """读取当前选择，失效时明确要求重选。"""
        user = await conversation_actor(request, conversation_id)
        return success_envelope(request.state.trace_id, await service().selection(user, conversation_id))

    @app.put(selection, operation_id="businessWorkbenchSelectAgent")
    async def select_agent(
        conversation_id: WireSafeRef, payload: ConversationAgentChange, request: Request
    ) -> ResponseEnvelope[ConversationAgent]:
        """原子切换会话的下一条消息身份，不更改任何已受理的任务或消息。"""
        user = await conversation_actor(request, conversation_id)
        return success_envelope(request.state.trace_id, await service().selection(user, conversation_id, payload))
