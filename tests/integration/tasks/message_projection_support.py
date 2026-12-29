"""真实消息投影集成场景的资料模型、授权与共享数据库构造器。"""

import json
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass

from pydantic import JsonValue

from agent_contracts.foundation.context import PrincipalType
from agent_contracts.knowledge.context import KnowledgeAudienceKind, KnowledgeScopeV1
from agent_contracts.runtime.model_output import emit_model_content
from agent_contracts.runtime.native_model import MessageRole, ModelMessage, ModelRequest, ModelTurn, ToolCall
from agent_contracts.runtime.tool_catalog import ToolOperation, define_tool
from agent_contracts.tasks.models import SourceCitation, TaskObservation
from agent_contracts.tasks.sources import CatalogSourceBinding, TaskSourceBinding
from app.application.conversation.commands import UuidReferenceFactory
from app.application.conversation.service import ConversationService
from app.application.tasks.authorization import TaskKnowledgeAuthorization, task_owner
from app.application.tasks.errors import TaskAuthorizationDenied
from app.application.tasks.models import TaskRun
from app.application.tasks.ports import TaskToolAccess, TaskToolContext
from app.application.tasks.runner import TaskRunner
from app.application.tasks.service import TaskService
from app.application.tasks.tools import TaskToolBindings
from app.infrastructure.conversation_store.store import PostgresConversationStore
from app.infrastructure.postgres import PostgresDatabase
from app.infrastructure.task_store.store import PostgresTaskStore
from app.schemas.context import (
    EffectiveScope,
    TrustedContext,
    TrustedIdentityContext,
    TrustedOrganizationContext,
    conversation_owner_partition_ref,
)
from app.schemas.conversation import ConversationMessageCreate, ConversationMessageData
from app.schemas.window import ConversationCreateRequest

SPACE = "01991e44-1122-7111-8111-000000000001"
SOURCE = "01991e44-1122-7111-8111-000000000002"
VERSION = "01991e44-1122-7111-8111-000000000003"
FACT = "原始预算为5000万元。"


class Authorization(TaskKnowledgeAuthorization):
    """可实时撤销的受控资料权限；任务、消息与实际事务仍使用产品实现。"""

    def __init__(self) -> None:
        super().__init__(None)
        self.allowed = True

    async def authorize(self, run: TaskRun, *, source_bindings: tuple[TaskSourceBinding, ...] = ()) -> TaskToolAccess:
        if not self.allowed:
            raise TaskAuthorizationDenied("fixture_revoked")
        return TaskToolAccess()

    async def authorize_execution(
        self,
        run: TaskRun,
        *,
        source_bindings: tuple[TaskSourceBinding, ...] = (),
    ) -> TaskToolAccess:
        return await self.authorize(run, source_bindings=source_bindings)


class Model:
    """依次读取材料、声明依据并生成正文，不接管应用结果写入。"""

    def __init__(self) -> None:
        self.calls = 0

    def validate_request(self, request: ModelRequest) -> None:
        pass

    async def generate_turn(self, request: ModelRequest) -> ModelTurn:
        self.calls += 1
        if not request.tools:
            body = FACT + "[^citation_budget]"
            await emit_model_content(body)
            return ModelTurn(message=ModelMessage(role=MessageRole.ASSISTANT, content_text=body))
        if any(message.role is MessageRole.TOOL for message in request.messages):
            call = ToolCall(
                call_ref="call_prepare",
                tool_ref="task.prepare_answer",
                arguments_json=json.dumps(
                    {"citation_ids": ["citation_budget"], "direct_quotes": [], "calculations": [], "limitations": []}
                ),
            )
        else:
            call = ToolCall(call_ref="call_read", tool_ref="document.read", arguments_json="{}")
        return ModelTurn(message=ModelMessage(role=MessageRole.ASSISTANT, tool_calls=(call,)))


class Document:
    """固定公开资料保留真实引用和来源绑定，便于维护按空间精确定位。"""

    definition = define_tool(
        tool_ref="document.read",
        description="读取预算资料。",
        parameters={"type": "object", "properties": {}, "additionalProperties": False},
        owner=__name__,
        category="local",
        operations=(
            ToolOperation(
                "execute",
                effect="external_read",
                authorization="task",
                recovery="safe_retry",
                delegatable=True,
            ),
        ),
    )

    async def execute(self, arguments: dict[str, JsonValue], context: TaskToolContext) -> TaskObservation:
        return TaskObservation(
            tool_ref="document.read",
            status="success",
            text=FACT,
            citations=(
                SourceCitation(
                    citation_id="citation_budget",
                    source_ref=SOURCE,
                    source_version_ref=VERSION,
                    locator="第1页",
                    quote=FACT,
                ),
            ),
            source_bindings=(
                CatalogSourceBinding(
                    space_ref=SPACE,
                    source_versions=((SOURCE, VERSION),),
                    scope_json=KnowledgeScopeV1(
                        KnowledgeAudienceKind.PLATFORM_PUBLIC, None, use_context="general_assistance"
                    )
                    .canonical_bytes()
                    .decode(),
                    material_refs=None,
                    access_revision=None,
                ),
            ),
        )


def context() -> TrustedContext:
    """从工作台会话生成认证分区。"""
    partition = "account_projection_test"
    return TrustedContext(
        identity_source="workbench",
        identity_partition_ref=partition,
        authorization_space_ref=conversation_owner_partition_ref("workbench", partition),
        trace_id="trace_projection",
        credential_ref="session_projection",
        auth_session_ref="session_projection",
        org_context_ref="organization_projection",
        permission_snapshot_ref="permission_projection",
        permission_epoch="epoch_projection",
        visible_tool_refs=(),
        tool_catalog_version="tools_projection",
        tool_catalog_hash="a" * 64,
        identity=TrustedIdentityContext(principal_id="user_projection", principal_type=PrincipalType.USER),
        organization=TrustedOrganizationContext(department_id="department_projection"),
        effective_scope=EffectiveScope(scope_refs=[]),
    )


@dataclass
class World:
    """将真实会话、任务与可撤销授权交给测试，模型只提供受控材料轮次。"""

    database: PostgresConversationStore
    store: PostgresConversationStore
    service: ConversationService
    tasks: TaskService
    authorization: Authorization
    model: Model
    trusted: TrustedContext
    conversation_id: str

    async def send(self) -> ConversationMessageData:
        """先走正式消息受理，再单独等待后台任务；返回值仍是原受理回执。"""
        response = await self.service.send_message(
            self.conversation_id,
            ConversationMessageCreate(message_text="请说明原始预算。", idempotency_key_ref="request_projection"),
            self.trusted.trace_id,
            trusted_context=self.trusted,
            execution_ref="execution_projection",
        )
        await self.finish()
        return response

    async def finish(self) -> TaskRun:
        """等待已受理的唯一任务，提交失败后的恢复场景也由原任务执行。"""
        (run,) = await self.tasks.list(task_owner(self.trusted), conversation_id=self.conversation_id)
        return await self.tasks.wait(run.owner, run.task_ref, timeout_seconds=3)


@asynccontextmanager
async def message_projection_world(factory: PostgresDatabase) -> AsyncIterator[World]:
    """完整会话及任务表共享真实数据库与唯一 TaskRunner。"""
    database = PostgresConversationStore(factory, storage_generation=factory.profile.storage_generation)
    await database.astart()
    store = database
    task_store = PostgresTaskStore(factory, message_writer=database.commit_task_message)
    authorization, model = Authorization(), Model()
    runner = TaskRunner(task_store, model, TaskToolBindings((Document(),)), authorization)
    tasks = TaskService(task_store, runner, authorization)
    service = ConversationService(store, UuidReferenceFactory(), task_service=tasks, task_authorization=authorization)
    trusted = context()
    created = await service.create_conversation(ConversationCreateRequest(), trusted_context=trusted)
    try:
        yield World(database, store, service, tasks, authorization, model, trusted, created.conversation_id)
    finally:
        await tasks.aclose()
