"""显式选件在受理及恢复前重核；没有读取观察也不能启动越权模型任务。"""

import json
from typing import cast

import pytest

from agent_contracts.knowledge.context import CurrentUserAccessSnapshotV1, KnowledgeAudienceKind, KnowledgeScopeV1
from agent_contracts.knowledge.documents import DocumentSourceChoice
from agent_contracts.knowledge.ports import KnowledgeAnalysisPort, KnowledgeQueryPort
from agent_contracts.knowledge.purpose import GENERAL_KNOWLEDGE_POLICY_V1
from agent_contracts.tasks.models import TaskFinish
from app.application.conversation.knowledge_runtime import KnowledgeConversationRuntime
from app.application.tasks.authorization import TaskExecutionAuthorization, TaskKnowledgeAuthorization
from app.application.tasks.errors import TaskAuthorizationDenied
from app.application.tasks.models import TaskRun, TaskState
from app.application.tasks.runner import TaskRunner
from app.application.tasks.service import TaskService
from app.application.tasks.tools import TaskToolBindings
from app.infrastructure.conversation_store.store import PostgresConversationStore
from app.infrastructure.postgres import PostgresDatabase
from app.infrastructure.task_store.store import PostgresTaskStore
from tests.unit.tasks.identity_support import CredentialReader, TaskAuthority, identity_run, identity_service
from tests.unit.tasks.support import Clock, ScriptModel, task_answer_turns

pytestmark = pytest.mark.anyio
_SPACE = "01940000-0000-7000-8000-000000000001"
_SOURCE = "01940000-0000-7000-8000-000000000002"
_VERSION = "01940000-0000-7000-8000-000000000003"


class _SelectedCatalog:
    """只实现当前选件目录裁决，显式记录调用；正文查询不参与受理。"""

    def __init__(self) -> None:
        self.allowed = True
        self.calls = 0

    async def describe_documents(
        self,
        *,
        scope: KnowledgeScopeV1,
        snapshot: CurrentUserAccessSnapshotV1,
        source_refs: tuple[str, ...],
        deadline_boottime_ns: int,
        expected_space_ref: str | None = None,
        canonical_document_refs: tuple[str, ...] = (),
        source_version_refs: tuple[str, ...] = (),
    ) -> tuple[DocumentSourceChoice, ...]:
        """返回当前允许的选件，撤权不返回旧允许事实。"""
        assert source_refs == (_SOURCE,) and expected_space_ref == _SPACE
        assert scope.organization_context_ref == "org_context_unit"
        self.calls += 1
        return (DocumentSourceChoice(_SOURCE, _VERSION, "选定资料", published=True),) if self.allowed else ()


async def _dependencies(
    factory: PostgresDatabase,
) -> tuple[Clock, TaskRun, _SelectedCatalog, TaskKnowledgeAuthorization, PostgresTaskStore, ScriptModel]:
    """真实 PostgreSQL 受理与恢复配合当前身份读取，模型只返回不使用资料的普通正文。"""
    clock = Clock()
    reader = CredentialReader(clock)
    run = identity_run(clock, reader.context)
    scope = KnowledgeScopeV1(
        KnowledgeAudienceKind.ORGANIZATION_PRIVATE, "org_context_unit", use_context="general_assistance"
    )
    run = run.model_copy(
        update={
            "source_scope": (_SOURCE,),
            "metadata": {
                **run.metadata,
                "knowledge_mode": "auto",
                "space_ref": _SPACE,
                "knowledge_scope": json.loads(scope.canonical_bytes()),
            },
        }
    )
    catalog = _SelectedCatalog()
    runtime = KnowledgeConversationRuntime(
        # 故障注入替身：只允许当前目录授权路径，通用查询与其他分析操作不应调用。
        cast(KnowledgeQueryPort, object()),
        reader,
        lambda: (clock(), 0),
        lambda: _SPACE,
        lambda _: None,
        # 故障注入替身：只允许当前目录授权路径，通用查询与其他分析操作不应调用。
        analysis=cast(KnowledgeAnalysisPort, catalog),
        use_policy=GENERAL_KNOWLEDGE_POLICY_V1,
    )
    database = PostgresConversationStore(factory, storage_generation=factory.profile.storage_generation)
    await database.astart()
    store = PostgresTaskStore(database.database, clock=clock)
    authorization = TaskKnowledgeAuthorization(
        runtime, workbench_execution_identity=identity_service(clock, reader, TaskAuthority(clock)), task_store=store,
    )
    authorization.bind(reader.context)
    model = ScriptModel(task_answer_turns(TaskFinish(answer="普通回答。")))
    return (clock, run, catalog, authorization, store, model)


@pytest.mark.parametrize("phase", ["admission", "recovery"])
async def test_denied_selected_source_cannot_admit_or_recover_model_task(factory: PostgresDatabase, phase: str) -> None:
    """请求及恢复均在首个模型调用前拒绝，即使模型计划完全不用知识工具。"""

    async def scenario() -> None:
        clock, run, catalog, authorization, store, model = await _dependencies(factory)
        catalog.allowed = False
        runner = TaskRunner(store, model, TaskToolBindings(()), TaskExecutionAuthorization(authorization), clock=clock)
        service = TaskService(store, runner, authorization, clock=clock, round_admission=authorization)
        try:
            if phase == "admission":
                with pytest.raises(TaskAuthorizationDenied):
                    await service.submit(
                        run.owner,
                        request_key=run.request_key,
                        goal=run.goal,
                        metadata=run.metadata,
                        source_scope=run.source_scope,
                    )
                assert await store.list(run.owner, 10) == ()
            else:
                accepted = await store.admit(run.model_copy(update={"round": await authorization.prepare_round(run)}))
                result = await service._execute(accepted)
                assert result.state is TaskState.REVOKED and result.result is None
            assert catalog.calls == 1 and (not model.requests)
        finally:
            await service.aclose()

    await scenario()


async def test_authorized_selected_source_allows_normal_answer_and_is_not_frozen_to_old_permission(
    factory: PostgresDatabase,
) -> None:
    """正常选件可以受理并完成；随后读取仍查当前目录，不缓存最初允许结论。"""

    async def scenario() -> None:
        clock, run, catalog, authorization, store, model = await _dependencies(factory)
        service = TaskService(
            store,
            TaskRunner(store, model, TaskToolBindings(()), TaskExecutionAuthorization(authorization), clock=clock),
            authorization,
            clock=clock, round_admission=authorization,
        )
        try:
            accepted = await service.submit(
                run.owner,
                request_key=run.request_key,
                goal=run.goal,
                metadata=run.metadata,
                source_scope=run.source_scope,
            )
            completed = await service.wait(run.owner, accepted.task_ref, timeout_seconds=5)
            assert completed.state is TaskState.COMPLETED and len(model.requests) == 1
            catalog.allowed = False
            with pytest.raises(TaskAuthorizationDenied):
                await service.get(run.owner, accepted.task_ref)
        finally:
            await service.aclose()

    await scenario()


async def test_selected_source_is_rechecked_after_admission_without_observed_bindings(
    factory: PostgresDatabase,
) -> None:
    """队列等待期间撤权不能因来源观察为空而继续派发模型。"""

    async def scenario() -> None:
        clock, run, catalog, authorization, store, model = await _dependencies(factory)
        await authorization.authorize(run)
        assert catalog.calls == 1
        accepted = await store.admit(run.model_copy(update={"round": await authorization.prepare_round(run)}))
        catalog.allowed = False
        service = TaskService(
            store,
            TaskRunner(store, model, TaskToolBindings(()), TaskExecutionAuthorization(authorization), clock=clock),
            authorization,
            clock=clock,
        )
        try:
            result = await service._execute(accepted)
            assert result.state is TaskState.REVOKED and (not model.requests) and (catalog.calls == 2)
        finally:
            await service.aclose()

    await scenario()
