"""资料切换沿真实 PostgreSQL 会话、任务和模型上下文验证，目录名称授权由测试端口提供。"""

import asyncio
from datetime import timedelta
from typing import cast

import pytest
from pydantic import TypeAdapter

from agent_contracts.knowledge.context import KnowledgeCallerDeadlineV1
from agent_contracts.knowledge.documents import DocumentSourceChoice
from agent_contracts.knowledge.ports import KnowledgeAnalysisPort
from agent_contracts.knowledge.purpose import GENERAL_KNOWLEDGE_POLICY_V1
from agent_contracts.knowledge.query_result import KnowledgeResultReason
from agent_contracts.knowledge.selection import KnowledgeScopeResolutionV1
from agent_contracts.runtime.native_model import MessageRole, ModelRequest
from agent_contracts.tasks.models import TaskFinish
from app.application.conversation.commands import UuidReferenceFactory
from app.application.conversation.errors import ConversationServiceError
from app.application.conversation.knowledge_runtime import KnowledgeConversationRuntime
from app.application.conversation.service import ConversationService
from app.application.tasks.authorization import TaskExecutionAuthorization, TaskKnowledgeAuthorization, task_owner
from app.application.tasks.errors import TaskAuthorizationUnavailable
from app.application.tasks.models import TaskRun
from app.application.tasks.observation_projection import ModelObservation
from app.application.tasks.runner import TaskRunner
from app.application.tasks.service import TaskService
from app.application.tasks.tools import TaskToolBindings
from app.composition.knowledge_tools import build_knowledge_task_tool
from app.infrastructure.conversation_store.store import PostgresConversationStore
from app.infrastructure.postgres import PostgresDatabase
from app.infrastructure.task_store.store import PostgresTaskStore
from app.schemas.conversation import ConversationMessageCreate
from app.schemas.message_knowledge import ConversationMessageKnowledge
from app.schemas.response import ErrorCode
from app.schemas.tasks import TaskCreate
from app.schemas.window import ConversationCreateRequest
from tests.identity_access_test_support import build_test_trusted_context
from tests.unit.knowledge_base.agent_tools.query_support import _NOW, _Auth, _Query, _uuid
from tests.unit.tasks.identity_support import CredentialReader, TaskAuthority, identity_service
from tests.unit.tasks.support import Clock, ScriptModel, ScriptResult, native_tool_turn, task_answer_turns

_OBSERVATION = TypeAdapter(ModelObservation)


class _Catalog:
    """仅为此历史边界用例提供当前已授权目录，读取权限测试在知识服务切片验证。"""

    async def list_documents(self, *, source_refs: tuple[str, ...], **_: object) -> tuple[DocumentSourceChoice, ...]:
        """原请求选件决定实际目录，未选择来源不返回。"""
        return tuple(
            DocumentSourceChoice(
                ref,
                _uuid(20),
                "A资料" if ref == _uuid(10) else "B资料",
                material_refs=(_uuid(30 if ref == _uuid(10) else 31),),
                access_revision=1,
                knowledge_version_ref=_uuid(22),
            )
            for ref in source_refs
        )

    async def describe_documents(
        self, *, source_refs: tuple[str, ...], **kwargs: object
    ) -> tuple[DocumentSourceChoice, ...]:
        """当前读端返回同一选择的真实目录，允许结果不保存为永久权限。"""
        return await self.list_documents(source_refs=source_refs, **kwargs)


def _selection_turn(request: ModelRequest) -> ScriptResult:
    """模型依据当前原生请求中的目录观察选择结论。"""
    tool_messages = [message for message in request.messages if message.role is MessageRole.TOOL]
    if not tool_messages:
        return native_tool_turn(("knowledge.catalog", {}))
    catalog = _OBSERVATION.validate_json(tool_messages[-1].content_text)
    documents = catalog.data.get("documents")
    if not isinstance(documents, list):
        raise AssertionError("模型请求中的目录观察缺少文档列表")
    labels: set[str] = set()
    for item in documents:
        if isinstance(item, dict):
            label = item.get("source_label")
            if isinstance(label, str):
                labels.add(label)
    if labels == {"A资料"}:
        return task_answer_turns(TaskFinish(answer="A来源结论"))
    if labels == {"B资料"}:
        return task_answer_turns(TaskFinish(answer="B来源结论"))
    raise AssertionError(f"模型请求中的当前目录不符合本次选择：{labels!r}")


def _selection_model() -> ScriptModel:
    """两次真实目录和答复调用分别消耗原生脚本。"""
    return ScriptModel(*(_selection_turn for _ in range(4)))


@pytest.mark.parametrize("first_entry", ("message", "task"))
@pytest.mark.parametrize("second_entry", ("message", "task"))
@pytest.mark.parametrize("switch_source", (False, True))
async def test_message_and_standalone_task_history_obey_current_selected_documents(
    factory: PostgresDatabase, first_entry: str, second_entry: str, switch_source: bool
) -> None:
    """两个入口共享真实结论；同一选件能继承，明确改选 B 时不能继承只选 A 的答案。"""

    async def scenario() -> None:
        database = PostgresConversationStore(factory, storage_generation=factory.profile.storage_generation)
        await database.astart()
        store = database
        task_store = PostgresTaskStore(
            database.database, clock=lambda: _NOW, message_writer=database.commit_task_message
        )
        model = _selection_model()
        # 故障注入替身：受控目录只实现本例来源选择路径，其他分析操作不应调用。
        analysis = cast(KnowledgeAnalysisPort, _Catalog())
        runtime = KnowledgeConversationRuntime(
            _Query(change_before_write=False),
            _Auth(),
            lambda: (_NOW, 1000000000),
            lambda: _uuid(91),
            lambda _: None,
            analysis,
            use_policy=GENERAL_KNOWLEDGE_POLICY_V1,
        )
        clock = Clock()
        clock.now = _NOW
        reader = CredentialReader(
            clock, scopes=("ai.conversations.create", "ai.conversations.write"), tools=(), principal_id="user_test",
        )
        current_authority = TaskAuthority(clock)
        current_authority.scopes, current_authority.tools = list(reader.context.effective_scope.scope_refs), []
        authority = TaskKnowledgeAuthorization(
            runtime,
            workbench_execution_identity=identity_service(clock, reader, current_authority),
            task_store=task_store,
        )
        tools = TaskToolBindings((build_knowledge_task_tool("catalog", runtime, authority),))
        completions: asyncio.Queue[TaskRun | Exception] = asyncio.Queue()

        class ObservedRunner(TaskRunner):
            """只观察真实执行结束；选件历史断言不以一次服务层等待窗口推定任务已完成。"""

            async def run(self, scheduled: TaskRun) -> TaskRun:
                """执行与持久化仍走产品路径，异常立即交回测试，不靠定时轮询。"""
                try:
                    result = await super().run(scheduled)
                except Exception as error:
                    completions.put_nowait(error)
                    raise
                completions.put_nowait(result)
                return result

        tasks = TaskService(
            task_store,
            ObservedRunner(task_store, model, tools, TaskExecutionAuthorization(authority), clock=clock),
            authority,
            clock=clock, round_admission=authority,
        )
        conversation = ConversationService(
            store, UuidReferenceFactory(), knowledge_runtime=runtime, task_service=tasks, task_authorization=authority
        )
        trusted = reader.context
        try:
            created = await conversation.create_conversation(ConversationCreateRequest(), trusted_context=trusted)
            last_ref = None
            second_source = _uuid(11) if switch_source else _uuid(10)
            for index, (entry, source) in enumerate(((first_entry, _uuid(10)), (second_entry, second_source)), 1):
                selection = ConversationMessageKnowledge(space_ref=_uuid(1), source_refs=[source])
                if entry == "message":
                    reply = await conversation.send_message(
                        created.conversation_id,
                        ConversationMessageCreate(
                            message_text="只依据当前选中文件说明。",
                            idempotency_key_ref=f"selection_{index}",
                            knowledge=selection,
                        ),
                        trusted.trace_id,
                        trusted_context=trusted,
                        execution_ref=f"selection_execution_{index}",
                        caller_deadline=KnowledgeCallerDeadlineV1(_NOW + timedelta(seconds=45), 46000000000),
                    )
                    last_ref = reply.display.cards[0].task_ref
                else:
                    summary = await conversation.tasks.create(
                        trusted,
                        TaskCreate(
                            conversation_id=created.conversation_id,
                            request_key=f"selection_{index}",
                            goal="只依据当前选中文件说明。",
                            knowledge=selection,
                        ),
                    )
                    last_ref = summary.task_ref
                assert last_ref is not None
                executed = await completions.get()
                if isinstance(executed, Exception):
                    raise executed
                assert executed.task_ref == last_ref
                completed = await tasks.get(task_owner(trusted), last_ref)
                assert completed.result is not None
            assert last_ref is not None
            assert len(model.requests) == 6
            inherited_answers = [
                message.content_text
                for message in model.requests[3].messages
                if message.role is MessageRole.ASSISTANT and message.content_text
            ]
            assert inherited_answers == ([] if switch_source else ["A来源结论"])
            last = await tasks.get(task_owner(trusted), last_ref)
            assert last.result is not None and last.result.text == ("B来源结论" if switch_source else "A来源结论")
            assert bool(last.metadata["inherited_bindings"]) is (not switch_source)
        finally:
            await tasks.aclose()

    await scenario()


class _UnavailableSpaceQuery(_Query):
    """空间解析失败不返回替代范围，任务不能静默当作普通聊天。"""

    async def resolve_message_scope(self, **_: object) -> KnowledgeScopeResolutionV1:
        """明确报告当前不可用，没有副作用或检索结果。"""
        return KnowledgeScopeResolutionV1(None, KnowledgeResultReason.ACCESS_STATE_UNAVAILABLE)


@pytest.mark.parametrize("entry", ["message", "task"])
async def test_explicit_unavailable_space_never_executes_unscoped_model(factory: PostgresDatabase, entry: str) -> None:
    """两个受理入口都拒绝未解析的显式选件，不创建任务或调普通模型回退。"""

    async def scenario() -> None:
        database = PostgresConversationStore(factory, storage_generation=factory.profile.storage_generation)
        await database.astart()
        store = database
        task_store = PostgresTaskStore(
            database.database, clock=lambda: _NOW, message_writer=database.commit_task_message
        )
        model = _selection_model()
        # 故障注入替身：受控目录只实现本例来源选择路径，其他分析操作不应调用。
        analysis = cast(KnowledgeAnalysisPort, _Catalog())
        runtime = KnowledgeConversationRuntime(
            _UnavailableSpaceQuery(change_before_write=False),
            _Auth(),
            lambda: (_NOW, 1000000000),
            lambda: _uuid(91),
            lambda _: None,
            analysis,
            use_policy=GENERAL_KNOWLEDGE_POLICY_V1,
        )
        authority = TaskKnowledgeAuthorization(runtime)
        tasks = TaskService(
            task_store,
            TaskRunner(task_store, model, TaskToolBindings(()), authority, clock=lambda: _NOW),
            authority,
            clock=lambda: _NOW,
        )
        conversation = ConversationService(
            store, UuidReferenceFactory(), knowledge_runtime=runtime, task_service=tasks, task_authorization=authority
        )
        trusted = build_test_trusted_context(
            scope_refs=("ai.conversations.create", "ai.conversations.write"), principal_id="user_test"
        )
        try:
            created = await conversation.create_conversation(ConversationCreateRequest(), trusted_context=trusted)
            selection = ConversationMessageKnowledge(space_ref=_uuid(1), source_refs=[_uuid(10)])
            if entry == "message":
                with pytest.raises(ConversationServiceError) as caught:
                    await conversation.send_message(
                        created.conversation_id,
                        ConversationMessageCreate(message_text="依据所选文件分析。", knowledge=selection),
                        trusted.trace_id,
                        trusted_context=trusted,
                        execution_ref="unavailable_execution",
                        caller_deadline=KnowledgeCallerDeadlineV1(_NOW + timedelta(seconds=45), 46000000000),
                    )
                assert caught.value.code is ErrorCode.SERVICE_NOT_READY
            else:
                with pytest.raises(TaskAuthorizationUnavailable, match="knowledge_source_scope_unavailable"):
                    await conversation.tasks.create(
                        trusted,
                        TaskCreate(
                            conversation_id=created.conversation_id,
                            request_key="unavailable_request",
                            goal="依据所选文件分析。",
                            knowledge=selection,
                        ),
                    )
            assert model.requests == []
            assert await tasks.list(task_owner(trusted)) == ()
        finally:
            await tasks.aclose()

    await scenario()
