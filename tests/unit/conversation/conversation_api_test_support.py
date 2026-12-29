"""会话 HTTP、应用用例与内存/PostgreSQL 存储测试共享的客户端、替身和断言。"""

from __future__ import annotations

import json
from collections.abc import AsyncIterator, Callable, Mapping, Sequence
from contextlib import AsyncExitStack, asynccontextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from unittest.mock import patch
from weakref import WeakKeyDictionary

import pytest

from agent_contracts.foundation.context import PrincipalType
from agent_contracts.knowledge.context import CurrentUserAccessSnapshotV1
from agent_contracts.runtime.model_output import emit_model_content
from agent_contracts.runtime.native_model import MessageRole as NativeMessageRole
from agent_contracts.runtime.native_model import ModelMessage, ModelRequest, ModelTurn, ToolCall
from agent_contracts.workbench_operations import MEMBER_CONVERSATION_SCOPES
from app.application.auth.task_identity_models import (
    CurrentTaskIdentity,
    TaskIdentityDenied,
    TaskWorkbenchExecutionGrant,
    TaskWorkbenchUploadGrant,
)
from app.application.conversation.commands import UuidReferenceFactory
from app.application.conversation.contracts import (
    AsyncConversationStorePort,
    ConversationStoreBackend,
    StoredConversation,
    StoredMessage,
)
from app.application.conversation.service import ConversationService
from app.application.conversation.session_facts import ConversationSessionFact
from app.application.request_governance import (
    InMemoryRequestGovernanceStore,
    LocalRequestGovernanceConfig,
    LocalRequestGovernor,
)
from app.application.tasks.authorization import TaskExecutionAuthorization, TaskKnowledgeAuthorization
from app.application.tasks.models import TaskRun
from app.application.tasks.ports import TaskStorePort, TaskToolPort
from app.application.tasks.runner import TaskRunner
from app.application.tasks.service import TaskService
from app.application.tasks.tools import TaskToolBindings
from app.composition.tool_catalog import build_authorization_catalog
from app.infrastructure.async_io import (
    BlockingIoRunnerPort,
    InlineBlockingIoRunner,
)
from app.infrastructure.conversation_store.attachments import PostgresAttachmentStore
from app.infrastructure.conversation_store.request_governance import PostgresRequestGovernanceStore
from app.infrastructure.conversation_store.store import PostgresConversationStore
from app.infrastructure.memory_store_adapters import AsyncConversationStoreAdapter, AsyncRequestGovernanceStoreAdapter
from app.infrastructure.postgres import PostgresDatabase
from app.infrastructure.task_store.store import PostgresTaskStore
from app.schemas.common import now_utc
from app.schemas.context import (
    EffectiveScope,
    TrustedContext,
    TrustedIdentityContext,
    TrustedOrganizationContext,
)
from app.schemas.conversation import (
    ConversationCreateData,
    ConversationDeleteData,
    ConversationDetailData,
    ConversationListData,
    ConversationMessageCreate,
    ConversationMessageData,
    ConversationMessageDisplay,
    MessageFinishReason,
    MessageRole,
)
from app.schemas.window import ConversationCreateRequest
from tests.business_audit_test_support import WorkbenchConversationOwner, build_test_creation_audit
from tests.unit.tasks.identity_support import snapshot_for

ROOT = Path(__file__).resolve().parents[3]
TEST_AUTHORITY_PARTITION = "C" * 22
_OTHER_TEST_AUTHORITY_PARTITION = "B" * 22
TEST_AUTHORIZATION_SPACE = WorkbenchConversationOwner(TEST_AUTHORITY_PARTITION)
OTHER_TEST_AUTHORIZATION_SPACE = WorkbenchConversationOwner(_OTHER_TEST_AUTHORITY_PARTITION)
TEST_STORAGE_GENERATION = "generation_CCCCCCCCCCCCCCCCCC"
TEST_DISPLAY_TIMEZONE = "Asia/Shanghai"
TEST_HANDLER_ID = "test_handler"
TEST_HANDLER_VERSION = 1
_TEST_TOOL_CATALOG_SNAPSHOT = build_authorization_catalog().snapshot()
_TEST_SCOPE_REFS = tuple(
    dict.fromkeys(
        scope_ref
        for required_scope_refs in (
            tuple(sorted(MEMBER_CONVERSATION_SCOPES)),
            _TEST_TOOL_CATALOG_SNAPSHOT.required_scope_refs,
        )
        for scope_ref in required_scope_refs
    )
)
_TEST_TOOL_REFS = _TEST_TOOL_CATALOG_SNAPSHOT.supported_tool_refs


def _trusted_context(
    authorization_space_ref: str = TEST_AUTHORIZATION_SPACE,
    *,
    scope_refs: Sequence[str] = _TEST_SCOPE_REFS,
) -> TrustedContext:
    """构造会话单测使用的不可变请求级授权上下文。

    参数:
        authorization_space_ref（str）表示来源与原认证分区投影后的会话归属分区。
        scope_refs（Sequence[str]）表示当前测试请求可使用的有效 Scope 闭集。

    返回:
        TrustedContext: 补齐工作台会话、组织、权限与工具目录绑定的测试快照。
    """

    principal_suffix = "other" if authorization_space_ref == OTHER_TEST_AUTHORIZATION_SPACE else "unit"
    identity_partition_ref = (
        _OTHER_TEST_AUTHORITY_PARTITION
        if authorization_space_ref == OTHER_TEST_AUTHORIZATION_SPACE
        else TEST_AUTHORITY_PARTITION
    )
    return TrustedContext(
        identity_source="workbench",
        identity_partition_ref=identity_partition_ref,
        authorization_space_ref=str(authorization_space_ref),
        trace_id="trace_unit",
        credential_ref=f"session_{principal_suffix}",
        auth_session_ref="J" * 43,
        org_context_ref=f"org_context_{principal_suffix}",
        permission_snapshot_ref=f"permission_snapshot_{principal_suffix}",
        permission_epoch=f"permission_epoch_{principal_suffix}",
        visible_tool_refs=_TEST_TOOL_REFS,
        tool_catalog_version=_TEST_TOOL_CATALOG_SNAPSHOT.tool_catalog_version,
        tool_catalog_hash=_TEST_TOOL_CATALOG_SNAPSHOT.tool_catalog_hash,
        identity=TrustedIdentityContext(
            principal_id=f"principal_{principal_suffix}",
            principal_type=PrincipalType.USER,
        ),
        organization=TrustedOrganizationContext(
            department_id=f"department_{principal_suffix}",
            position_ref=f"position_{principal_suffix}",
        ),
        effective_scope=EffectiveScope(scope_refs=list(scope_refs)),
    )


_DEFAULT_DIRECT_MESSAGE_CONTEXT = _trusted_context()


_BOUND_TEST_DATABASE: PostgresDatabase | None = None
_DIRECT_TASK_SERVICES: list[TaskService] = []


@pytest.fixture
async def postgres_conversation_context(
    postgres_core_database: PostgresDatabase, anyio_backend: str
) -> AsyncIterator[PostgresDatabase]:
    """测试显式绑定真实实例；直接服务与 fixture 使用同一 loop，HTTP 池由 lifespan 所有。"""
    @asynccontextmanager
    async def close_resource(resource: TaskService | PostgresDatabase) -> AsyncIterator[None]:
        """依次关闭所有资源；后续关闭失败保留先前异常链。"""
        try:
            yield
        finally:
            await resource.aclose()

    global _BOUND_TEST_DATABASE
    assert _BOUND_TEST_DATABASE is None
    _BOUND_TEST_DATABASE = postgres_core_database
    try:
        yield postgres_core_database
    finally:
        try:
            async with AsyncExitStack() as cleanup:
                await cleanup.enter_async_context(close_resource(postgres_core_database))
                for service in _DIRECT_TASK_SERVICES:
                    await cleanup.enter_async_context(close_resource(service))
                _DIRECT_TASK_SERVICES.clear()
        finally:
            _BOUND_TEST_DATABASE = None


def _postgres_store(database: PostgresDatabase | None = None) -> PostgresConversationStore:
    """只构造真实 PostgreSQL 仓储，不接受路径、不联网、不创建结构。"""
    database = database or _BOUND_TEST_DATABASE
    if database is None:
        raise RuntimeError("数据库测试必须显式请求 postgres_conversation_context fixture")
    return PostgresConversationStore(database, storage_generation=database.profile.storage_generation)


def native_tool_turn(tool_ref: str, arguments: Mapping[str, object]) -> ModelTurn:
    """显式构造一个完整原生助手工具轮，工具返回由 Runtime 按 call_ref 配对。"""
    if tool_ref in {"task.prepare_answer", "task.ask_user"} and "action" in arguments:
        raise ValueError(f"{tool_ref} 原生参数不得包含 action")
    call = ToolCall(
        call_ref=UuidReferenceFactory.new_ref("test_model_call"),
        tool_ref=tool_ref,
        arguments_json=json.dumps(dict(arguments), ensure_ascii=False, separators=(",", ":")),
    )
    return ModelTurn(message=ModelMessage(role=NativeMessageRole.ASSISTANT, tool_calls=(call,)))


def _json_text(value: object, field_name: str) -> str:
    """断言 JSON 字段为字符串。

    参数:
        value（object）表示待检查的 JSON 字段值。
        field_name（str）表示断言失败时展示的字段名。

    返回:
        str: 通过运行时结构校验的字符串。
    """

    assert isinstance(value, str), f"{field_name} 必须是字符串"
    return value


def _stored_conversation(
    conversation_id: str,
    *,
    authorization_space_ref: str = TEST_AUTHORIZATION_SPACE,
) -> StoredConversation:
    """构造直接写入存储端口的会话记录。

    参数:
        conversation_id（str）表示测试会话引用。
        authorization_space_ref（str）表示服务端 token 绑定的授权空间。

    返回:
        StoredConversation: 带授权空间、上下文和审计引用的测试会话。
    """

    return StoredConversation(
        conversation_id=conversation_id,
        authorization_space_ref=authorization_space_ref,
        context_snapshot_ref=f"ctxs_{conversation_id}",
        context_snapshot_hash=f"ctxh_{conversation_id}",
        audit_ref=f"aud_{authorization_space_ref}_{conversation_id}",
        created_at=datetime(2026, 6, 22, tzinfo=UTC),
        updated_at=datetime(2026, 6, 22, tzinfo=UTC),
    )


def _stored_user_message(message_id: str, text: str) -> StoredMessage:
    """构造直接写入存储端口的用户消息记录。

    参数:
        message_id（str）表示测试消息引用。
        text（str）表示用户可见文本。

    返回:
        StoredMessage: 已补齐公开结束原因和内容摘要的用户消息。
    """

    return StoredMessage(
        message_id=message_id,
        role=MessageRole.USER,
        created_at=datetime(2026, 6, 22, tzinfo=UTC),
        finish_reason=MessageFinishReason.COMPLETED,
        content_hash=f"hash_{message_id}",
        content_text=text,
    )


def _stored_assistant_message(message_id: str, text: str) -> StoredMessage:
    """构造直接写入存储端口的助手消息记录。

    参数:
        message_id（str）表示测试消息引用。
        text（str）表示助手公开回答文本。

    返回:
        StoredMessage: 已补齐公开结束原因和展示模型的助手消息。
    """

    return StoredMessage(
        message_id=message_id,
        role=MessageRole.ASSISTANT,
        created_at=datetime(2026, 6, 22, tzinfo=UTC),
        finish_reason=MessageFinishReason.COMPLETED,
        content_hash=f"hash_{message_id}",
        content_text=text,
        display=ConversationMessageDisplay(),
    )


class _CapturingModelGateway:
    """记录原生模型请求，并为明确的测试输入返回受控原生轮次。"""

    def validate_request(self, request: ModelRequest) -> None:
        """只验证原生请求类型，不记录请求或改变替身状态。"""
        if type(request) is not ModelRequest:
            raise TypeError("_CapturingModelGateway 只接受 agent_contracts.runtime.native_model.ModelRequest")

    def __init__(
        self,
        answer_text: str = "模型替身回答",
        error: BaseException | None = None,
        steps_by_input: Mapping[str, ModelTurn | Callable[[ModelRequest], ModelTurn]] | None = None,
    ) -> None:
        """每个场景可按用户消息和工具回复定义原生模型轮次。"""
        self.answer_text, self.error = answer_text, error
        self.steps_by_input = dict(steps_by_input or {})
        self.requests: list[ModelRequest] = []

    async def generate_turn(self, request: ModelRequest) -> ModelTurn:
        """保留完整原生消息；普通回答直接输出，实际开放依据准备时才声明。"""
        self.validate_request(request)
        self.requests.append(request)
        if self.error is not None:
            raise self.error
        user_messages = tuple(
            message.content_text
            for message in request.messages
            if message.role is NativeMessageRole.USER
        )
        configured = next(
            (
                scenario
                for user_text in reversed(user_messages)
                for input_text, scenario in self.steps_by_input.items()
                if user_text == input_text or user_text.startswith(input_text + "\n")
            ),
            None,
        )
        if configured is not None:
            turn = configured(request) if callable(configured) else configured
            if type(turn) is not ModelTurn:
                raise TypeError("steps_by_input 场景必须接收 ModelRequest 并返回 ModelTurn")
            await emit_model_content(turn.message.content_text)
            return turn
        if not any(tool.tool_ref == "task.prepare_answer" for tool in request.tools):
            await emit_model_content(self.answer_text)
            return native_answer_turn(self.answer_text)
        call = ToolCall(
            call_ref=f"conversation-test-finish-{len(self.requests)}",
            tool_ref="task.prepare_answer",
            arguments_json=json.dumps(
                {"citation_ids": [], "direct_quotes": [], "calculations": [], "limitations": []},
                ensure_ascii=False,
                separators=(",", ":"),
            ),
        )
        return ModelTurn(message=ModelMessage(role=NativeMessageRole.ASSISTANT, tool_calls=(call,)))


def native_answer_turn(text: str) -> ModelTurn:
    """无工具正文轮；模型网关在返回完整轮次前通过正文接收器发布。"""
    return ModelTurn(message=ModelMessage(role=NativeMessageRole.ASSISTANT, content_text=text))


async def _await_message_task(
    service: ConversationService,
    response: ConversationMessageData,
    *,
    context: TrustedContext | None = None,
) -> TaskRun:
    """按会话测试的统一等待预算返回任务快照。调用方按场景断言暂停或完成。"""
    from app.application.tasks.authorization import task_owner

    card = response.display.cards[0]
    assert card.task_ref is not None
    return await service.tasks.service.wait(task_owner(context or _trusted_context()), card.task_ref, timeout_seconds=3)


class _NoUnpagedReadConversationStore(PostgresConversationStore):
    """拒绝读取完整会话详情的测试存储。"""

    def __init__(self) -> None:
        """复用当前测试登记的 PostgreSQL 数据库。"""
        database = _postgres_store().database
        super().__init__(database, storage_generation=database.profile.storage_generation)

    async def get_conversation(
        self,
        *,
        authorization_space_ref: str,
        conversation_id: str,
    ) -> StoredConversation | None:
        """禁止消息发送路径读取未分页会话。

        参数:
            authorization_space_ref（str）表示本次未分页读取携带的可信会话所有者。
            conversation_id（str）表示被错误未分页读取的会话引用。

        返回:
            StoredConversation | None: 该存储固定抛错，不会正常返回。

        异常:
            AssertionError: 任何未分页读取都视为测试失败。
        """

        raise AssertionError(f"不应未分页读取主体 {authorization_space_ref} 的会话 {conversation_id}")


class _FailingAssistantCommitStore(PostgresConversationStore):
    """首次助手提交前抛错的测试存储。"""

    def __init__(self) -> None:
        """初始化只失败一次的提交故障开关。"""

        database = _postgres_store().database
        super().__init__(database, storage_generation=database.profile.storage_generation)
        self.fail_next_assistant_commit = True

    async def append_assistant_message_and_complete_idempotency(
        self,
        *,
        authorization_space_ref: str,
        conversation_id: str,
        message: StoredMessage,
        operation: str | None,
        idempotency_key_ref: str | None,
        request_hash: str | None,
        user_message_id: str | None,
        response: ConversationMessageData | None,
        session_fact_updates: Sequence[ConversationSessionFact] = (),
        execution_ref: str,
        prepared_finalization_json: str | None = None,
        recover_prepared: bool = False,
    ) -> None:
        """在首次助手提交前抛错，模拟 final commit 未落库。

        参数:
            authorization_space_ref（str）表示本次 final commit 绑定的可信会话所有者。
            conversation_id（str）表示目标会话引用。
            message（StoredMessage）表示待写入助手消息。
            operation（str | None）表示消息发送幂等操作名。
            idempotency_key_ref（str | None）表示调用方幂等引用。
            request_hash（str | None）表示规范化请求体摘要。
            user_message_id（str | None）表示已绑定或待绑定的用户消息引用。
            response（ConversationMessageData | None）表示可重放的成功响应。
            session_fact_updates（Sequence[ConversationSessionFact]）表示成功提交后应保存的会话事实。
            execution_ref（str）表示当前有权完成 final commit 的执行引用。

        返回:
            None: 非首次调用时委托 PostgreSQL 存储完成原子提交。

        异常:
            RuntimeError: 首次调用固定抛出，用于验证失败重试不会留下重复助手消息。
        """

        if self.fail_next_assistant_commit:
            self.fail_next_assistant_commit = False
            raise RuntimeError("assistant final commit failed")
        await super().append_assistant_message_and_complete_idempotency(
            authorization_space_ref=authorization_space_ref,
            conversation_id=conversation_id,
            message=message,
            operation=operation,
            idempotency_key_ref=idempotency_key_ref,
            request_hash=request_hash,
            user_message_id=user_message_id,
            response=response,
            session_fact_updates=session_fact_updates,
            execution_ref=execution_ref,
            prepared_finalization_json=prepared_finalization_json,
            recover_prepared=recover_prepared,
        )


_DIRECT_MESSAGE_CLOCKS: WeakKeyDictionary[ConversationService, Callable[[], datetime]] = WeakKeyDictionary()
_SERVICE_RUNTIME_RESOURCES: WeakKeyDictionary[ConversationService, tuple[Any, ...]] = WeakKeyDictionary()


class _ConversationIdentitySource:
    """在直接会话测试中以账号与原始分区绑定当前授权。"""

    def __init__(self, clock: Callable[[], datetime]) -> None:
        self.clock = clock
        self.members: dict[tuple[str, str], TrustedContext] = {}

    def bind(self, context: TrustedContext) -> None:
        self.members[context.authorization_space_ref, context.identity.principal_id] = context

    async def current_knowledge_access_snapshot(self, context: TrustedContext) -> CurrentUserAccessSnapshotV1:
        now = self.clock()
        return snapshot_for(context, now, now + timedelta(seconds=60))

    async def current_task_identity(self, grant: TaskWorkbenchExecutionGrant, trace_id: str) -> CurrentTaskIdentity:
        context = self.members.get((grant.authorization_space_ref, grant.principal_id))
        if context is None or context.org_context_ref != grant.identity_reference.organization_ref:
            raise TaskIdentityDenied("task_current_account_revoked")
        scopes = set(context.effective_scope.scope_refs) & set(grant.identity_reference.scope_refs)
        current = context.model_copy(update={
            "effective_scope": context.effective_scope.model_copy(update={"scope_refs": sorted(scopes)}),
            "visible_tool_refs": tuple(ref for ref in context.visible_tool_refs
                                       if ref in grant.identity_reference.tool_refs),
            "credential_ref": grant.delegation_ref, "auth_session_ref": grant.delegation_ref, "trace_id": trace_id,
        })
        return CurrentTaskIdentity(current, await self.current_knowledge_access_snapshot(current))

    async def current_upload_membership(self, grant: TaskWorkbenchUploadGrant, trace_id: str) -> CurrentTaskIdentity:
        return await self.current_task_identity(grant, trace_id)


class _ConversationTaskAuthorization(TaskKnowledgeAuthorization):
    """将交互与后台两类复核接到同一账号源。"""

    def __init__(self, store: TaskStorePort, clock: Callable[[], datetime]) -> None:
        self.identity_source = _ConversationIdentitySource(clock)
        super().__init__(None, identity_reader=self.identity_source, task_store=store,
                         workbench_execution_identity=self.identity_source, clock=clock)

    def bind(self, context: TrustedContext) -> None:
        self.identity_source.bind(context)
        super().bind(context)


class _ConversationTestService(ConversationService):
    """在会话候选 Scope 收窄前登记 HTTP 已认证输入，供测试权威独立核验后续请求。"""

    async def prepare_message_execution(
        self, conversation_id: str, *, trusted_context: TrustedContext,
    ) -> TrustedContext:
        self._bind_projection_context(trusted_context)
        return await super().prepare_message_execution(conversation_id, trusted_context=trusted_context)


def _build_direct_conversation_service(
    capturing_model_gateway: _CapturingModelGateway,
    *,
    now_factory: Callable[[], datetime] | None = None,
    store: ConversationStoreBackend | PostgresConversationStore | None = None,
    blocking_io_runner: BlockingIoRunnerPort | None = None,
    task_tools: tuple[TaskToolPort, ...] = (),
) -> ConversationService:
    """直接应用测试默认使用真实 PostgreSQL 任务核心，显式内存 Store 仅用于存储读写边界。"""
    active_store = store if store is not None else _postgres_store()
    io = blocking_io_runner if blocking_io_runner is not None else InlineBlockingIoRunner()
    authorization = TaskKnowledgeAuthorization(None)
    tasks = None
    if isinstance(active_store, PostgresConversationStore):
        clock = now_factory or now_utc
        task_store = PostgresTaskStore(
            active_store.database, message_writer=active_store.commit_task_message, clock=clock,
        )
        authorization = _ConversationTaskAuthorization(task_store, clock)
        tasks = TaskService(
            task_store,
            TaskRunner(task_store, capturing_model_gateway, TaskToolBindings(task_tools),
                       TaskExecutionAuthorization(authorization), clock=clock),
            authorization, clock=clock, round_admission=authorization,
        )
    service = _ConversationTestService(
        attachment_store=PostgresAttachmentStore(active_store.database)
        if isinstance(active_store, PostgresConversationStore)
        else None,
        store=_async_test_store(active_store, blocking_io_runner=io),
        references=UuidReferenceFactory(),
        task_service=tasks,
        task_authorization=authorization,
    )
    if now_factory is not None:
        _DIRECT_MESSAGE_CLOCKS[service] = now_factory
    _SERVICE_RUNTIME_RESOURCES[service] = (
        (active_store.database, active_store, tasks) if isinstance(active_store, PostgresConversationStore) else ()
    )
    return service


def _conversation_runtime_resources(service: ConversationService) -> tuple[Any, ...]:
    """为自定义 HTTP 应用交付相同顺序的池、会话仓储和任务生命周期。"""
    return _SERVICE_RUNTIME_RESOURCES[service]


async def _direct_conversation_service(
    capturing_model_gateway: _CapturingModelGateway,
    *,
    now_factory: Callable[[], datetime] | None = None,
    store: ConversationStoreBackend | PostgresConversationStore | None = None,
    blocking_io_runner: BlockingIoRunnerPort | None = None,
    task_tools: tuple[TaskToolPort, ...] = (),
) -> ConversationService:
    """直接场景在调用方事件循环打开池，测试 fixture 负责同 loop 关闭。"""
    active_store = store if store is not None else _postgres_store()
    if isinstance(active_store, PostgresConversationStore):
        await active_store.database.astart()
        await active_store.astart()
    service = _build_direct_conversation_service(
        capturing_model_gateway,
        now_factory=now_factory,
        store=active_store,
        blocking_io_runner=blocking_io_runner,
        task_tools=task_tools,
    )
    if isinstance(active_store, PostgresConversationStore):
        _DIRECT_TASK_SERVICES.append(service.tasks.service)
    return service


async def _send_direct_message(
    service: ConversationService,
    conversation_id: str,
    request: ConversationMessageCreate,
    trace_id: str,
    *,
    trusted_context: TrustedContext = _DEFAULT_DIRECT_MESSAGE_CONTEXT,
) -> ConversationMessageData:
    """以显式可信上下文和非空执行引用调用会话消息服务。

    参数:
        service（ConversationService）表示当前单元场景直接验证的会话应用服务。
        conversation_id（str）表示已经由同一授权空间创建或预置的会话引用。
        request（ConversationMessageCreate）表示待执行的规范消息请求。
        trace_id（str）表示当前测试场景使用的格式有效关联标识。
        trusted_context（TrustedContext）表示测试显式指定的主体、组织、授权空间与有效 Scope。

    返回:
        ConversationMessageData: 会话服务完成原子提交后返回的公开助手响应。
    """

    # 固定真实受理时钟；规则服务不能绕过 ledger 的不可变业务时点另取“今天”。
    clock = _DIRECT_MESSAGE_CLOCKS.get(service)
    with (
        patch("app.application.conversation.memory_store.now_utc", clock or now_utc),
        patch("app.infrastructure.conversation_store.idempotency.now_utc", clock or now_utc),
        patch("app.infrastructure.conversation_store.unit_of_work.now_utc", clock or now_utc),
    ):
        return await service.send_message(
            conversation_id,
            request,
            trace_id,
            trusted_context=trusted_context,
            execution_ref=UuidReferenceFactory.new_ref("execution"),
        )


async def _create_direct_conversation(
    service: ConversationService,
    request: ConversationCreateRequest,
    trace_id: str,
    *,
    trusted_context: TrustedContext = _DEFAULT_DIRECT_MESSAGE_CONTEXT,
) -> ConversationCreateData:
    """以显式授权上下文直接创建测试会话。

    参数:
        service（ConversationService）表示待验证的会话应用服务。
        request（ConversationCreateRequest）表示不含窗口原值的创建请求。
        trace_id（str）表示当前测试链路引用。
        trusted_context（TrustedContext）表示当前 token 的不可变授权快照。

    返回:
        ConversationCreateData: 服务创建的公开会话数据。
    """

    return await service.create_conversation(
        request,
        trusted_context=trusted_context.model_copy(update={"trace_id": trace_id}),
    )


async def _get_direct_conversation(
    service: ConversationService,
    conversation_id: str,
    message_limit: int = 100,
    before_message_id: str | None = None,
    *,
    trusted_context: TrustedContext = _DEFAULT_DIRECT_MESSAGE_CONTEXT,
) -> ConversationDetailData:
    """以显式授权上下文读取测试会话详情。

    参数:
        service（ConversationService）表示执行真实授权校验和会话详情读取的应用服务。
        conversation_id（str）表示目标会话的稳定测试标识。
        message_limit（int）表示读取会话详情时允许返回的最大消息数量。
        before_message_id（str | None）表示消息倒序分页的排他游标；为空表示从最新消息开始。
        trusted_context（TrustedContext）表示生产边界传入、用于验证授权身份和 Scope 传播的可信上下文。

    返回:
        ConversationDetailData: 以显式授权上下文读取测试会话详情。
    """

    return await service.get_conversation(
        conversation_id,
        message_limit,
        before_message_id,
        trusted_context=trusted_context,
    )


async def _list_direct_conversations(
    service: ConversationService,
    limit: int = 50,
    before_conversation_id: str | None = None,
    *,
    trusted_context: TrustedContext = _DEFAULT_DIRECT_MESSAGE_CONTEXT,
) -> ConversationListData:
    """以显式授权上下文读取测试会话摘要窗口。

    参数:
        service（ConversationService）表示执行真实授权校验和会话摘要分页的应用服务。
        limit（int）表示当前列表、事件或转换操作允许处理的数量上限。
        before_conversation_id（str | None）表示会话列表倒序分页的排他游标；为空表示从最新会话开始。
        trusted_context（TrustedContext）表示生产边界传入、用于验证授权身份和 Scope 传播的可信上下文。

    返回:
        ConversationListData: 以显式授权上下文读取测试会话摘要窗口。
    """

    return await service.list_conversations(
        limit,
        before_conversation_id,
        trusted_context=trusted_context,
    )


async def _delete_direct_conversation(
    service: ConversationService,
    conversation_id: str,
    trace_id: str,
    *,
    trusted_context: TrustedContext = _DEFAULT_DIRECT_MESSAGE_CONTEXT,
) -> ConversationDeleteData:
    """以显式授权上下文软删除测试会话。

    参数:
        service（ConversationService）表示执行真实授权校验和会话软删除的应用服务。
        conversation_id（str）表示目标会话的稳定测试标识。
        trace_id（str）表示贯穿测试调用并由替身记录的关联标识。
        trusted_context（TrustedContext）表示生产边界传入、用于验证授权身份和 Scope 传播的可信上下文。

    返回:
        ConversationDeleteData: 以显式授权上下文软删除测试会话。
    """

    return await service.delete_conversation(
        conversation_id,
        trusted_context=trusted_context.model_copy(update={"trace_id": trace_id}),
    )


async def _prepare_direct_message_execution(
    service: ConversationService,
    conversation_id: str,
    *,
    trusted_context: TrustedContext = _DEFAULT_DIRECT_MESSAGE_CONTEXT,
) -> TrustedContext:
    """以同一授权快照验证会话可见性并返回该对象。

    参数:
        service（ConversationService）表示在同一可信快照下准备消息执行权的应用服务。
        conversation_id（str）表示目标会话的稳定测试标识。
        trusted_context（TrustedContext）表示生产边界传入、用于验证授权身份和 Scope 传播的可信上下文。

    返回:
        TrustedContext: 以同一授权快照验证会话可见性并返回该对象。
    """

    return await service.prepare_message_execution(
        conversation_id,
        trusted_context=trusted_context,
    )


def _async_test_store(
    store: ConversationStoreBackend | PostgresConversationStore,
    *,
    blocking_io_runner: BlockingIoRunnerPort | None = None,
) -> AsyncConversationStorePort:
    """复用原生异步存储，并将同步测试存储适配为应用层异步端口。

    参数:
        store（ConversationStoreBackend | PostgresConversationStore）表示场景持有的存储后端。
        blocking_io_runner（BlockingIoRunnerPort | None）表示同步后端使用的执行器；
            为空时在当前线程执行，不影响原生异步后端。

    返回:
        AsyncConversationStorePort: PostgreSQL 存储及既有异步适配器原样返回，同步存储使用显式适配器。
    """

    if isinstance(store, PostgresConversationStore | AsyncConversationStoreAdapter):
        return store
    return AsyncConversationStoreAdapter(
        store,
        blocking_io_runner or InlineBlockingIoRunner(),
    )


def _local_request_governor(
    config: LocalRequestGovernanceConfig,
    *,
    store: InMemoryRequestGovernanceStore | PostgresRequestGovernanceStore | None = None,
) -> LocalRequestGovernor:
    """按后端的异步能力构造测试请求治理器。

    参数:
        config（LocalRequestGovernanceConfig）表示测试频率、并发与租约阈值。
        store（InMemoryRequestGovernanceStore | PostgresRequestGovernanceStore | None）表示治理后端；
            为空时创建当前用例的内存后端，显式 PostgreSQL 后端原样使用。

    返回:
        LocalRequestGovernor: 应用链只依赖异步治理端口的测试治理器。
    """

    backend = store or InMemoryRequestGovernanceStore()
    return LocalRequestGovernor(
        config,
        store=(
            backend
            if isinstance(backend, PostgresRequestGovernanceStore)
            else AsyncRequestGovernanceStoreAdapter(backend, InlineBlockingIoRunner())
        ),
    )


async def _add_test_conversation(store: Any, conversation: StoredConversation) -> None:
    """用共同异步端口提交会话与审计；内存替身仍由原显式适配器处理。"""
    await _async_test_store(store).add_conversation(conversation, build_test_creation_audit(conversation))
