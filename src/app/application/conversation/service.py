"""会话应用入口，组合命令、查询、消息执行与任务投影，并绑定当前请求身份。

``ConversationService`` 接收认证入口显式传入的可信上下文，通过任务应用核对原轮来源权限、
读取结果并投影公开引用。会话持久化与幂等流程交给所属用例，模型和工具执行由任务核心负责，
最终消息事务由 ``AssistantResponseFinalizer`` 持有；下层组件依赖窄合同，不反向导入本模块。
"""

from collections.abc import Callable

from pydantic import JsonValue

from agent_contracts.knowledge.context import KnowledgeCallerDeadlineV1
from agent_contracts.tasks.sources import TaskSourceBinding
from app.application.agents.directory import AgentDirectoryPort
from app.application.authorized_request_context import narrow_trusted_context_to_conversation_scope
from app.application.conversation.attachments import AttachmentStore, ConversationAttachments
from app.application.conversation.commands import ConversationCommandService, ReferenceFactory
from app.application.conversation.context_flow import ConversationMessageContextService
from app.application.conversation.contracts import AsyncConversationStorePort, StoredMessage
from app.application.conversation.errors import ConversationServiceError, translate_task_errors
from app.application.conversation.finalization import (
    AssistantResponseFinalizer,
    DurableMessageCommitReceipt,
)
from app.application.conversation.idempotency import MessageExecutionSuccessOutcome, MessageSubmission
from app.application.conversation.knowledge_runtime import KnowledgeConversationRuntime
from app.application.conversation.limits import ConversationServiceLimits
from app.application.conversation.message_actor import http_message_actor
from app.application.conversation.message_use_case import ConversationMessageUseCase
from app.application.conversation.queries import ConversationQueryService
from app.application.conversation.recycle import ConversationRecycleService
from app.application.conversation.task_context import ConversationTaskContextBuilder
from app.application.conversation.task_flow import ConversationTaskFlow
from app.application.conversation.task_projection import TaskMessageProjectionAccess
from app.application.model_configuration.service import ModelConfigurationService
from app.application.plugins.configuration import PluginConfigurationService
from app.application.plugins.directory import PluginDirectoryService
from app.application.tasks.authorization import TaskKnowledgeAuthorization, task_owner
from app.application.tasks.errors import TaskAuthorizationUnavailable
from app.application.tasks.service import TaskService
from app.application.tasks.user import TaskUserUseCases
from app.schemas.context import TrustedContext
from app.schemas.conversation import (
    ConversationCitationsData,
    ConversationCreateData,
    ConversationDeleteData,
    ConversationDetailData,
    ConversationListData,
    ConversationMessageCreate,
    ConversationMessageData,
    ConversationMessageDisplay,
)
from app.schemas.feedback import FeedbackReference
from app.schemas.limits import (
    CONVERSATION_DETAIL_DEFAULT_MESSAGE_LIMIT,
    CONVERSATION_LIST_DEFAULT_LIMIT,
)
from app.schemas.response import ErrorCode
from app.schemas.tasks import TaskCreate
from app.schemas.web import WebCapabilities
from app.schemas.window import ConversationCreateRequest


class ConversationService:
    """连接会话用例与任务读取的应用服务。

    职责:
        装配命令、查询、消息执行和最终提交组件；绑定当前请求身份，协调任务授权、结果投影与删除通知。

    边界:
        不直接调用 Store、模型或工具；幂等状态转换与消息最终事务由对应组件持有。

    可信上下文:
        上下文由认证入口投影并显式传入。消息请求先经 ``prepare_message_execution`` 核对 owner
        可见性并应用会话 Scope 上限；回放、心跳和执行沿用同一准备结果。业务上下文构建再次应用
        会话上限，可能形成不可变副本；本服务不重新投影认证身份。
    """

    def __init__(
        self,
        store: AsyncConversationStorePort,
        references: ReferenceFactory,
        limits: ConversationServiceLimits | None = None,
        knowledge_runtime: KnowledgeConversationRuntime | None = None,
        task_service: TaskService | None = None,
        task_authorization: TaskKnowledgeAuthorization | None = None,
        model_configuration: ModelConfigurationService | None = None,
        plugin_configuration: PluginConfigurationService | None = None,
        plugin_directory: PluginDirectoryService | None = None,
        attachment_store: AttachmentStore | None = None,
        agent_directory: AgentDirectoryPort | None = None,
    ) -> None:
        """组合会话 commands、queries、message flow 与 finalizer。

        参数:
            store（AsyncConversationStorePort）表示组合根适配完成的异步会话存储端口集合。
            references（ReferenceFactory）表示会话、消息、上下文和审计脱敏引用工厂。
            limits（ConversationServiceLimits | None）表示窗口和幂等治理上限；为空时使用冻结默认值。
            knowledge_runtime（KnowledgeConversationRuntime | None）表示由组合根注入的当前认证、查询和时钟能力。

        副作用:
            构造过程只连接内存中的职责对象，不读取环境、打开数据库、启动任务或执行上游调用。
        """

        self.agent_directory = agent_directory
        self._agent_service = task_service
        active_limits = limits or ConversationServiceLimits()
        self._active_limits = active_limits
        self.recycle = ConversationRecycleService(
            store, references.new_ref, active_limits.audit_retention_seconds
        )
        self._attachments = (ConversationAttachments(attachment_store, self.prepare_message_execution)
                             if attachment_store is not None else None)
        self._task_authorization = task_authorization
        self.model_configuration = model_configuration
        self.plugin_configuration = plugin_configuration
        self.plugin_directory = plugin_directory
        self._projection_access = TaskMessageProjectionAccess(task_service)
        finalizer = AssistantResponseFinalizer(
            store, references.new_ref, authorize_projection=self._authorize_bound_projection
        )
        context_service = ConversationMessageContextService(
            store,
            knowledge_runtime=knowledge_runtime,
            tasks=task_service,
        )
        self._context_service = context_service
        self._task_context = (None if task_service is None
                              else ConversationTaskContextBuilder(task_service, attachment_store, queries=store))
        message_flow = ConversationTaskFlow(
            context_service, finalizer, task_service, task_authorization, self._task_context,
            directory=agent_directory,
        )
        self._commands = ConversationCommandService(
            store,
            references,
            audit_retention_seconds=active_limits.audit_retention_seconds,
            knowledge_runtime=knowledge_runtime,
        )
        self._queries = ConversationQueryService(
            store,
            active_limits,
            authorize_projection=self._authorize_projection,
            read_task_message=self._read_task_message,
        )
        self._messages = ConversationMessageUseCase(
            store,
            store,
            store,
            message_flow,
            references.new_ref,
            active_limits,
            actor_for=http_message_actor,
            narrow_context=narrow_trusted_context_to_conversation_scope,
            finalizer=finalizer,
            recover_task_projection=message_flow.recover_task_projection,
        )
        self._task_use_cases = (
            None
            if task_service is None or task_authorization is None
            else TaskUserUseCases(task_service, task_authorization, self, attachments=self._attachments)
        )

    @property
    def attachments(self) -> ConversationAttachments:
        """取得已装配的会话附件用例；未装配时报告服务未就绪。"""
        if self._attachments is None:
            raise ConversationServiceError(ErrorCode.SERVICE_NOT_READY)
        return self._attachments

    def _bind_projection_context(self, context: TrustedContext) -> None:
        """当前请求显式绑定，冻结计划恢复不能借另一请求的登录身份。"""
        if self._task_authorization is not None:
            self._task_authorization.bind(context)

    async def authorize_message_response(
        self, conversation_id: str, response: ConversationMessageData, *, trusted_context: TrustedContext
    ) -> None:
        """包括取消收口后的提交收据在内，最后一次交付仍检查本次来源权限。"""
        if response.conversation_id != conversation_id:
            raise ConversationServiceError(ErrorCode.SERVICE_NOT_READY)
        await self._authorize_projection(trusted_context, conversation_id, response.display)

    async def _authorize_projection(
        self, context: TrustedContext, conversation_id: str, display: ConversationMessageDisplay
    ) -> None:
        """消息副本和结果入口共用任务原轮次授权。"""
        self._bind_projection_context(context)
        await self._projection_access.authorize(task_owner(context), conversation_id, display)

    async def _read_task_message(
        self, context: TrustedContext, conversation_id: str, message: StoredMessage,
    ) -> StoredMessage:
        """历史正文使用当前请求身份读取唯一任务结果，不改变持久受理消息。"""
        self._bind_projection_context(context)
        return await self._projection_access.read_message(task_owner(context), conversation_id, message)


    async def _authorize_bound_projection(
        self, namespace: str, conversation_id: str, display: ConversationMessageDisplay
    ) -> None:
        """提交及恢复回调使用同一当前请求身份；普通消息不依赖任务能力。"""
        if not any(card.task_ref is not None for card in display.cards):
            return
        if self._task_authorization is None:
            raise ConversationServiceError(ErrorCode.SERVICE_NOT_READY)
        try:
            context = self._task_authorization.request_context(namespace)
        except TaskAuthorizationUnavailable as error:
            raise ConversationServiceError(ErrorCode.SERVICE_NOT_READY) from error
        await self._authorize_projection(context, conversation_id, display)

    def parallel_limits(self) -> tuple[int, int]:
        """提供界面可使用的并行上限，最终容量由任务受理事务裁决。"""
        if self.agent_directory is None:
            return 0, 0
        return (self._active_limits.workbench_conversation_active_tasks,
                self._active_limits.workbench_account_active_tasks)

    async def web_capabilities(self, context: TrustedContext) -> WebCapabilities | None:
        """未装配任务服务的实例继续正常启动。"""
        return None if self._task_use_cases is None else await self.tasks.service.web.capabilities(context)

    def agent_tool_refs(self) -> set[str]:
        """当前已装配的宿主工具标识只供配置上限使用。"""
        return set() if self._agent_service is None else self._agent_service.tool_bindings.agent_tool_refs()

    @property
    def tasks(self) -> TaskUserUseCases:
        """向工作台提供任务应用用例。"""
        if self._task_use_cases is None:
            raise ConversationServiceError(ErrorCode.SERVICE_NOT_READY)
        return self._task_use_cases


    async def create_conversation(
        self,
        request: ConversationCreateRequest,
        *,
        trusted_context: TrustedContext,
    ) -> ConversationCreateData:
        """创建归属于当前可信主体的会话。

        参数:
            request（ConversationCreateRequest）表示业务会话创建请求。
            trusted_context（TrustedContext）表示入口认证并投影的来源绑定上下文。

        返回:
            ConversationCreateData: 新会话、上下文快照与审计的公开引用。
        """

        return await self._commands.create(request, trusted_context=trusted_context)

    async def read_message_submission(
        self,
        conversation_id: str,
        idempotency_key_ref: str,
        *,
        trusted_context: TrustedContext,
    ) -> MessageSubmission | None:
        """按当前授权恢复可提交的原消息投影，返回原提交的精确消息关联。"""
        self._bind_projection_context(trusted_context)
        with translate_task_errors():
            return await self._messages.read_submission(
                conversation_id, idempotency_key_ref, trusted_context=trusted_context
            )

    async def message_feedback(self, conversation_id: str, message_id: str, *,
                                trusted_context: TrustedContext) -> FeedbackReference:
        """消息反馈只转交安全关联查询，不读取私有任务账本。"""
        return await self._queries.message_feedback(conversation_id, message_id, trusted_context=trusted_context)

    async def latest_task_message(self, conversation_id: str, task_ref: str, *,
                                  trusted_context: TrustedContext) -> str | None:
        """任务卡片跟随规则由完整会话关联决定，持久消息的原轮次不被改写。"""
        return await self._queries.latest_task_message(conversation_id, task_ref, trusted_context=trusted_context)

    async def get_conversation(
        self,
        conversation_id: str,
        message_limit: int = CONVERSATION_DETAIL_DEFAULT_MESSAGE_LIMIT,
        before_message_id: str | None = None,
        *,
        trusted_context: TrustedContext,
        unavailable_placeholders: bool = False,
    ) -> ConversationDetailData:
        """读取当前可信主体可见的会话详情。

        参数:
            conversation_id（str）表示目标会话脱敏引用。
            message_limit（int）表示本次最多返回的可恢复消息数量。
            before_message_id（str | None）表示向更早消息分页的游标。
            trusted_context（TrustedContext）提供本次请求的身份与授权信息。
            unavailable_placeholders（bool）控制单条回答因权限不足或任务不存在而无法读取时，
                是以提示代替该回答，还是直接报告错误。默认报告错误。

        返回:
            ConversationDetailData: 当前用户可见的会话、消息窗口及任务控制信息。

        异常:
            ConversationServiceError: 会话不可见、游标无效或窗口非法时抛出。
        """

        detail = await self._queries.get(
            conversation_id,
            trusted_context=trusted_context,
            message_limit=message_limit,
            before_message_id=before_message_id,
            unavailable_placeholders=unavailable_placeholders,
        )
        self._bind_projection_context(trusted_context)
        with translate_task_errors():
            control = await self._projection_access.control(task_owner(trusted_context), conversation_id)
        return detail.model_copy(update={"task_control": control})

    async def get_conversation_citations(
        self, conversation_id: str, message_id: str, *, trusted_context: TrustedContext
    ) -> ConversationCitationsData:
        """按当前用户的权限读取指定消息所关联轮次的引用。

        参数:
            conversation_id（str）指定会话。
            message_id（str）指定该会话中的消息。
            trusted_context（TrustedContext）提供当前请求的认证信息。

        返回:
            ConversationCitationsData: 原轮次的公开引用。消息没有关联轮次时，引用列表为空。

        异常:
            ConversationServiceError: 消息不存在或当前用户无权读取该轮结果时抛出。
        """
        data, _ = await self.get_conversation_citation_sources(
            conversation_id, message_id, trusted_context=trusted_context)
        return data

    async def get_conversation_citation_sources(
        self, conversation_id: str, message_id: str, *, trusted_context: TrustedContext,
    ) -> tuple[ConversationCitationsData, dict[str, tuple[TaskSourceBinding, ...]]]:
        """同时读取原消息所关联轮次的引用和来源绑定，供展示层生成可访问的原文位置。"""
        binding = await self._queries.message_task_round(conversation_id, message_id, trusted_context=trusted_context)
        if binding is None:
            return ConversationCitationsData(message_id=message_id, citation_count=0, citations=[]), {}
        with translate_task_errors():
            data, sources = await self.tasks.round_sources(trusted_context, *binding)
        return ConversationCitationsData(
            message_id=message_id, citation_count=len(data.result.citations), citations=data.result.citations), sources

    async def list_conversations(
        self,
        limit: int = CONVERSATION_LIST_DEFAULT_LIMIT,
        before_conversation_id: str | None = None,
        *,
        trusted_context: TrustedContext,
        include_preview: bool = True,
    ) -> ConversationListData:
        """读取当前可信主体的会话摘要窗口。

        参数:
            limit（int）表示本次最多返回的会话摘要数量。
            before_conversation_id（str | None）表示继续读取更早摘要的会话游标。
            trusted_context（TrustedContext）表示当前认证来源绑定的不可变请求级授权快照。
            include_preview（bool）表示是否读取受保护的消息预览；导航读取只交付本人首问标题和元数据。

        返回:
            ConversationListData: 按最近更新时间稳定排序的公开摘要窗口。

        异常:
            ConversationServiceError: 游标不属于当前 owner 或窗口非法时抛出。
        """

        return await self._queries.list_conversations(
            trusted_context=trusted_context,
            limit=limit,
            before_conversation_id=before_conversation_id,
            include_preview=include_preview,
        )

    async def delete_conversation(
        self,
        conversation_id: str,
        *,
        trusted_context: TrustedContext,
    ) -> ConversationDeleteData:
        """幂等软删除当前可信主体拥有的会话。

        参数:
            conversation_id（str）表示目标会话脱敏引用。
            trusted_context（TrustedContext）表示入口认证并投影的来源绑定上下文。

        返回:
            ConversationDeleteData: 首次删除时间与删除状态。

        异常:
            ConversationServiceError: 会话不可见或删除写入失败时抛出。
        """

        result = await self._commands.delete(conversation_id, trusted_context=trusted_context)
        if self._task_use_cases is not None:
            await self._task_use_cases.service.conversation_deleted(task_owner(trusted_context), conversation_id)
        return result

    async def prepare_message_execution(
        self,
        conversation_id: str,
        *,
        trusted_context: TrustedContext,
    ) -> TrustedContext:
        """在请求治理前按显式授权空间检查会话可见性。

        参数:
            conversation_id（str）表示目标会话脱敏引用。
            trusted_context（TrustedContext）表示入口已经从实际认证状态投影一次的授权快照。

        返回:
            TrustedContext: 已核对 owner 并应用会话 Scope 上限、供后续回放、治理与执行显式传递的授权快照。

        异常:
            ConversationServiceError: 会话不存在、已删除或属于其他 owner 时统一抛出 404。
        """

        context = await self._messages.ensure_visible(conversation_id, trusted_context=trusted_context)
        self._bind_projection_context(context)
        return context

    async def prepare_task_metadata(
        self,
        request: TaskCreate,
        *,
        trusted_context: TrustedContext,
    ) -> tuple[dict[str, JsonValue], tuple[str, ...]]:
        """独立任务按同一会话短窗解析选件与历史，返回元数据及显式来源范围。"""
        if self._task_context is None:
            raise ConversationServiceError(ErrorCode.SERVICE_NOT_READY)
        context = await self._context_service.begin(
            request.conversation_id,
            ConversationMessageCreate(message_text=request.task_goal, attachment_refs=request.attachment_refs,
                                      knowledge=request.knowledge, mcp=request.mcp),
            trusted_context.trace_id,
            trusted_context=trusted_context,
            user_message_id=request.request_key,
            idempotency_key_ref=None,
            idempotency_request_hash=None,
            execution_ref=request.request_key,
        )
        context = await self._context_service.resolve_knowledge_selection(context)
        if context.knowledge_service_unavailable:
            raise TaskAuthorizationUnavailable("knowledge_source_scope_unavailable")
        assert context.knowledge_options is not None
        return await self._task_context.build(context), context.knowledge_options.source_refs

    async def try_replay_completed_message(
        self,
        conversation_id: str,
        request: ConversationMessageCreate,
        *,
        trusted_context: TrustedContext,
    ) -> ConversationMessageData | None:
        """在治理前或执行收口后读取已完成幂等响应，供协调器在交付前核权。

        参数:
            conversation_id（str）表示 owner 已验证可见的会话引用。
            request（ConversationMessageCreate）表示当前消息请求。
            trusted_context（TrustedContext）表示本请求唯一解析的可信上下文。

        返回:
            ConversationMessageData | None: 命中完成态时返回响应；否则由调用方继续治理顺序或保留原失败。
        """

        self._bind_projection_context(trusted_context)
        return await self._messages.try_replay_completed(
            conversation_id,
            request,
            trusted_context=trusted_context,
        )

    async def heartbeat_message_execution(
        self,
        conversation_id: str,
        request: ConversationMessageCreate,
        *,
        trusted_context: TrustedContext,
        execution_ref: str,
    ) -> bool:
        """以 execution ref CAS 续期消息幂等执行权。

        参数:
            conversation_id（str）表示 owner 已验证可见的会话引用。
            request（ConversationMessageCreate）表示定位幂等记录的原消息请求。
            trusted_context（TrustedContext）表示本请求唯一解析的可信上下文。
            execution_ref（str）表示请求租约与幂等记录共用的当前执行引用。

        返回:
            bool: 非幂等消息或当前 execution 成功续权时返回 ``True``。
        """

        return await self._messages.heartbeat(
            conversation_id,
            request,
            trusted_context=trusted_context,
            execution_ref=execution_ref,
        )

    async def send_message(
        self,
        conversation_id: str,
        request: ConversationMessageCreate,
        trace_id: str,
        *,
        trusted_context: TrustedContext,
        execution_ref: str,
        report_execution_outcome: Callable[[MessageExecutionSuccessOutcome], None] | None = None,
        commit_receipt: DurableMessageCommitReceipt | None = None,
        caller_deadline: KnowledgeCallerDeadlineV1 | None = None,
    ) -> ConversationMessageData:
        """在已取得请求租约后执行幂等消息用例。

        参数:
            conversation_id（str）表示 owner 已验证可见的会话引用。
            request（ConversationMessageCreate）表示当前消息请求。
            trace_id（str）表示服务端请求关联标识。
            trusted_context（TrustedContext）表示已核对会话可见性与 Scope 上限、供消息受理与回执提交使用的可信上下文。
            execution_ref（str）表示租约、幂等预占/续权与 final commit 共用的执行引用。
            report_execution_outcome（Callable[[MessageExecutionSuccessOutcome], None] | None）表示可选的
                内部成功裁决回调，供外层生命周期区分新提交、并发重放与 stale takeover。
            commit_receipt（DurableMessageCommitReceipt | None）表示可选的请求内 final transaction 收据，
                供外层在取消收口后读取已提交公开响应。
            caller_deadline（KnowledgeCallerDeadlineV1 | None）表示消息协调器固定的原执行双时钟截止。

        返回:
            ConversationMessageData: 原子提交的任务受理回执或原幂等回执。

        异常:
            ConversationServiceError: 会话、幂等、容量、任务受理或 execution 状态失败时抛出。
            ValueError: execution 引用为空、不安全或超长时抛出。
        """

        with translate_task_errors():
            self._bind_projection_context(trusted_context)
            response = await self._messages.send(
                conversation_id,
                request,
                trace_id,
                trusted_context=trusted_context,
                execution_ref=execution_ref,
                report_execution_outcome=report_execution_outcome,
                commit_receipt=commit_receipt,
                caller_deadline=caller_deadline,
            )
            await self._authorize_projection(trusted_context, conversation_id, response.display)
            return response
