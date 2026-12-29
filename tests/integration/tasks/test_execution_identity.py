"""真实任务 PostgreSQL 持久委托的重启、前台重登与 CAS 上限；模型使用受控一步输出。"""

import asyncio
from datetime import timedelta

import pytest

from agent_contracts.knowledge.context import CurrentUserAccessSnapshotV1
from agent_contracts.tasks.models import TaskAskUser, TaskFinish
from app.application.auth.task_identity_models import (
    CurrentTaskIdentity,
    TaskWorkbenchExecutionGrant,
    TaskWorkbenchUploadGrant,
)
from app.application.tasks.authorization import TaskExecutionAuthorization, TaskKnowledgeAuthorization
from app.application.tasks.errors import TaskAuthorizationDenied, TaskAuthorizationUnavailable, TaskConflict
from app.application.tasks.models import TaskState
from app.application.tasks.runner import TaskRunner
from app.application.tasks.service import TaskService
from app.application.tasks.tools import TaskToolBindings
from app.application.tasks.user import task_summary
from app.infrastructure.postgres import PostgresDatabase
from app.infrastructure.task_store.store import PostgresTaskStore
from app.infrastructure.task_store.validation import validate_task_records
from app.schemas.context import TrustedContext, conversation_owner_partition_ref
from tests.unit.tasks.identity_support import CredentialReader, TaskAuthority, identity_run, identity_service
from tests.unit.tasks.support import Clock, ScriptModel, task_answer_turns, task_ask_user_turn

pytestmark = pytest.mark.anyio


async def test_durable_task_restarts_after_expiry_and_completed_read_uses_new_login(factory: PostgresDatabase) -> None:
    """销毁原身份适配后 65 秒恢复同轮；过十分钟读端用新 token，不给后台续旧委托。"""

    async def scenario() -> None:
        clock = Clock()
        reader, source = (CredentialReader(clock), TaskAuthority(clock))
        backend = PostgresTaskStore(factory, clock=clock)
        store = backend
        admission = TaskKnowledgeAuthorization(
            None,
            identity_reader=reader,
            workbench_execution_identity=identity_service(clock, reader, source),
            task_store=store,
            clock=clock,
        )
        admission.bind(reader.context)
        proposed = identity_run(clock, reader.context)
        prepared = proposed.model_copy(update={"round": await admission.prepare_round(proposed)})
        accepted = await store.admit(prepared)
        grant = accepted.round.execution_identity
        assert isinstance(grant, TaskWorkbenchExecutionGrant)
        del admission
        clock.now += timedelta(seconds=65)
        restored = TaskKnowledgeAuthorization(
            None,
            identity_reader=reader,
            workbench_execution_identity=identity_service(clock, reader, source),
            task_store=store,
            clock=clock,
        )
        model = ScriptModel(task_answer_turns(TaskFinish(answer="任务已完成。")))
        runner = TaskRunner(store, model, TaskToolBindings(()), TaskExecutionAuthorization(restored), clock=clock)
        result = await runner.run(accepted)
        assert result.state is TaskState.COMPLETED and result.round.model_calls == 1
        assert result.round.execution_identity == grant and result.round.deadline_at == proposed.round.deadline_at
        assert reader.sessions[reader.context.credential_ref] < clock()
        assert reader.frontend_calls == [reader.context.credential_ref]
        assert source.calls and all(item.delegation_ref == grant.delegation_ref for item in source.calls)
        async with factory.transaction() as connection:
            await validate_task_records(connection)
        serialized = task_summary(
            result.model_copy(update={"metadata": {**result.metadata, "conversation_id": "conversation_test"}})
        ).model_dump_json()
        assert "execution_identity" not in serialized and reader.context.credential_ref not in serialized
        assert reader.context.auth_session_ref not in serialized
        clock.now = proposed.round.deadline_at + timedelta(seconds=1)
        fresh = reader.login_again()
        restored.bind(fresh)
        service = TaskService(store, runner, restored, clock=clock, round_admission=restored)
        try:
            source_count = len(source.calls)
            final = await service.get(result.owner, result.task_ref)
            assert final.result and final.result.text == "任务已完成。"
            assert final.round.execution_identity == grant and len(source.calls) == source_count
            assert reader.frontend_calls == [reader.context.credential_ref, fresh.credential_ref]
            steps = await service.events(result.owner, result.task_ref)
            assert [(step.kind, step.state) for step in steps] == [
                ("model", "completed"),
                ("validation", "completed"),
            ]
        finally:
            await service.aclose()

    await scenario()


async def test_current_login_cannot_override_revoked_task_access(factory: PostgresDatabase) -> None:
    """普通退出后委托可继续，当前任务撤权仍在执行前拦截模型，前台新登录不能覆盖。"""

    async def scenario() -> None:
        clock = Clock()
        reader, source = (CredentialReader(clock), TaskAuthority(clock))
        store = PostgresTaskStore(factory, clock=clock)
        authorization = TaskKnowledgeAuthorization(
            None,
            identity_reader=reader,
            workbench_execution_identity=identity_service(clock, reader, source),
            task_store=store,
            clock=clock,
        )
        authorization.bind(reader.context)
        proposed = identity_run(clock, reader.context)
        run = await store.admit(proposed.model_copy(update={"round": await authorization.prepare_round(proposed)}))
        clock.now += timedelta(seconds=65)
        del reader.sessions[reader.context.credential_ref]
        authorization.bind(reader.login_again())
        await authorization.authorize(run)
        await authorization.authorize_execution(run)
        source.revoked = True
        with pytest.raises(TaskAuthorizationDenied):
            await authorization.authorize_execution(run)
        assert len(source.calls) == 2
        model = ScriptModel(task_answer_turns(TaskFinish(answer="不得执行")))
        runner = TaskRunner(
            store, model, TaskToolBindings(()), TaskExecutionAuthorization(authorization), clock=clock
        )
        service = TaskService(store, runner, authorization, clock=clock)
        try:
            result = await service._execute(run)
            assert result.state is TaskState.REVOKED and result.result is None and (not model.requests)
        finally:
            await service.aclose()

    await scenario()


async def test_explicit_reply_creates_new_grant_but_store_rejects_renewing_claimed_round(
    factory: PostgresDatabase,
) -> None:
    """明确补答重新受理一轮，旧 grant 不变；运行中的同轮 grant 不能经 save 替换。"""

    async def scenario() -> None:
        clock = Clock()
        reader, source = (CredentialReader(clock), TaskAuthority(clock))
        backend = PostgresTaskStore(factory, clock=clock)
        store = backend
        authorization = TaskKnowledgeAuthorization(
            None,
            identity_reader=reader,
            workbench_execution_identity=identity_service(clock, reader, source),
            task_store=store,
            clock=clock,
        )
        authorization.bind(reader.context)
        proposed = identity_run(clock, reader.context)
        run = await store.admit(proposed.model_copy(update={"round": await authorization.prepare_round(proposed)}))
        claimed = await store.claim(
            run.owner,
            run.task_ref,
            expected_revision=run.revision,
            claim_ref="claim_original",
            now=clock(),
            lease_expires_at=clock() + timedelta(seconds=45),
        )
        assert isinstance(claimed.round.execution_identity, TaskWorkbenchExecutionGrant)
        replaced_grant = claimed.round.execution_identity.model_copy(update={"delegation_ref": "delegation_other"})
        with pytest.raises(TaskConflict):
            await store.save(
                claimed.model_copy(
                    update={"round": claimed.round.model_copy(update={"execution_identity": replaced_grant})}
                ),
                expected_revision=claimed.revision,
                claim_ref=claimed.claim_ref,
            )
        clock.now += timedelta(seconds=65)
        recovered = await store.recover(run.owner, run.task_ref, now=clock())
        assert recovered.round.execution_identity == run.round.execution_identity
        model = ScriptModel(
            task_ask_user_turn(TaskAskUser(question="要采用哪个口径？")),
            task_answer_turns(TaskFinish(answer="按补充口径完成。")),
        )
        runner = TaskRunner(
            store, model, TaskToolBindings(()), TaskExecutionAuthorization(authorization), clock=clock
        )
        waiting = await runner.run(run)
        assert waiting.state is TaskState.WAITING_INPUT
        assert waiting.question_step_ref is not None
        fresh = reader.login_again()
        authorization.bind(fresh)
        service = TaskService(store, runner, authorization, clock=clock, round_admission=authorization)
        try:
            receipt = await service.answer_input(
                run.owner,
                run.task_ref,
                expected_revision=waiting.revision,
                answer="采用原选件口径",
                request_key="input_request_identity",
                round_number=waiting.round.number,
                question_step_ref=waiting.question_step_ref,
            )
            assert receipt.accepted_round_number == 2
            result = await service.wait(run.owner, run.task_ref, timeout_seconds=2)
            assert result.state is TaskState.COMPLETED
            assert result.round.number == receipt.accepted_round_number
            assert isinstance(result.round.execution_identity, TaskWorkbenchExecutionGrant)
            assert reader.frontend_calls[-1] == fresh.credential_ref
            assert "original_credential_ref" not in result.round.execution_identity.model_dump()
            assert result.round.execution_identity.delegation_ref != replaced_grant.delegation_ref
            assert result.round.execution_identity != run.round.execution_identity
            assert result.round.deadline_at == clock() + timedelta(seconds=3600)
            async with factory.transaction() as connection:
                await validate_task_records(connection)
        finally:
            await service.aclose()

    await scenario()


async def test_workbench_expired_round_waits_and_explicit_continue_accepts_new_session(
    factory: PostgresDatabase,
) -> None:
    """前台重登不自动复活旧轮；明确继续才把新工作台会话受理为同 owner 的下一轮。"""

    async def scenario() -> None:
        clock = Clock()
        base = CredentialReader(clock).context
        old = TrustedContext.model_validate(
            {
                **base.model_dump(),
                "identity_source": "workbench",
                "organization": {"department_id": "department_unit", "position_ref": None},
                "authorization_space_ref": conversation_owner_partition_ref("workbench", base.identity_partition_ref),
                "credential_ref": "session_old",
                "auth_session_ref": "session_old",
            }
        )
        fresh = old.model_copy(update={"credential_ref": "session_new", "auth_session_ref": "session_new"})
        original_time = clock()

        class Source:
            """仅控制真实认证端口的期限事实，执行器和任务存储使用产品实现。"""

            def __init__(self) -> None:
                """记录采用哪个原会话，而不是检查 HTTP binder 的内部结构。"""
                self.calls: list[str] = []

            async def current_knowledge_access_snapshot(self, context: TrustedContext) -> CurrentUserAccessSnapshotV1:
                """旧会话自然到期只暂停；新会话的当前事实可供明确受理。"""
                self.calls.append(context.credential_ref)
                if context.credential_ref == "session_old" and clock() >= original_time + timedelta(seconds=60):
                    raise TaskAuthorizationUnavailable("workbench_session_expired")
                return CurrentUserAccessSnapshotV1(
                    identity_source="workbench",
                    user_account_ref=context.identity.principal_id,
                    organization_context_ref=context.org_context_ref,
                    department_refs=(context.organization.department_id,),
                    position_refs=(),
                    effective_scope_refs=tuple(context.effective_scope.scope_refs),
                    auth_session_ref=context.auth_session_ref,
                    created_at=clock(),
                    expires_at=clock() + timedelta(seconds=45),
                )

            async def current_task_identity(
                self, grant: TaskWorkbenchExecutionGrant, trace_id: str,
            ) -> CurrentTaskIdentity:
                """返回任务委托下的当前账户；原登录的期限不参与后台裁决。"""
                context = old.model_copy(update={"trace_id": trace_id, "credential_ref": grant.delegation_ref,
                                                 "auth_session_ref": grant.delegation_ref})
                return CurrentTaskIdentity(context, CurrentUserAccessSnapshotV1(
                    identity_source="workbench", user_account_ref=grant.principal_id,
                    organization_context_ref=grant.identity_reference.organization_ref,
                    department_refs=(grant.identity_reference.department_ref,), position_refs=(),
                    effective_scope_refs=tuple(grant.identity_reference.scope_refs),
                    auth_session_ref=grant.delegation_ref, created_at=clock(),
                    expires_at=min(grant.deadline_at, clock() + timedelta(seconds=45)),
                ))

            async def current_upload_membership(
                self, grant: TaskWorkbenchUploadGrant, trace_id: str,
            ) -> CurrentTaskIdentity:
                """普通任务重登场景不应进入上传等待观察。"""
                raise AssertionError("普通任务不读取上传等待身份")

        source = Source()
        store = PostgresTaskStore(factory, clock=clock)
        authorization = TaskKnowledgeAuthorization(None, identity_reader=source, task_store=store,
                                                  workbench_execution_identity=source, clock=clock)
        authorization.bind(old)
        proposed = identity_run(clock, old)
        run = await store.admit(proposed.model_copy(update={"round": await authorization.prepare_round(proposed)}))
        grant = run.round.execution_identity
        assert isinstance(grant, TaskWorkbenchExecutionGrant)
        assert grant.identity_reference.partition == old.identity_partition_ref
        clock.now = run.round.deadline_at + timedelta(seconds=1)
        authorization.bind(fresh)
        model = ScriptModel(task_answer_turns(TaskFinish(answer="按新受理轮完成。")))
        runner = TaskRunner(
            store, model, TaskToolBindings(()), TaskExecutionAuthorization(authorization), clock=clock
        )
        waiting = await runner.run(run)
        assert waiting.state is TaskState.WAITING_INPUT
        assert not model.requests
        assert waiting.round.execution_identity == grant
        service = TaskService(store, runner, authorization, clock=clock, round_admission=authorization)
        try:
            await service.continue_task(run.owner, run.task_ref, expected_revision=waiting.revision,
                round_number=waiting.round.number, request_key="continue_test")
            next_round = await service.get(run.owner, run.task_ref)
            assert isinstance(next_round.round.execution_identity, TaskWorkbenchExecutionGrant)
            assert next_round.round.execution_identity.delegation_ref != grant.delegation_ref
            assert next_round.round.execution_identity.identity_reference == grant.identity_reference
            assert next_round.round.number == 2 and next_round.metadata == run.metadata
            result = await service.wait(run.owner, run.task_ref, timeout_seconds=2)
            assert result.state is TaskState.COMPLETED and result.round.model_calls == 1
            async with factory.transaction() as connection:
                await validate_task_records(connection)
        finally:
            await service.aclose()

    await scenario()


async def test_cancel_during_source_check_stays_cancelled_without_model_dispatch(factory: PostgresDatabase) -> None:
    """网络核验期间取消仍能提交短事务；迟到允许不能将取消误改为撤权或继续模型。"""

    async def scenario() -> None:
        clock = Clock()
        reader = CredentialReader(clock)
        store = PostgresTaskStore(factory, clock=clock)
        proposed = identity_run(clock, reader.context)

        class Source(TaskAuthority):
            """真实授权读取等待点内执行独立取消事务，证明不持任务事务跨 source 调用。"""

            async def current_task_identity(
                self, request: TaskWorkbenchExecutionGrant, trace_id: str
            ) -> CurrentTaskIdentity:
                current = await store.inspect(proposed.owner, proposed.task_ref)
                await store.control(
                    current.owner, current.task_ref, expected_revision=current.revision, action="cancel", now=clock()
                )
                return await super().current_task_identity(request, trace_id)

        source = Source(clock)
        authorization = TaskKnowledgeAuthorization(
            None,
            identity_reader=reader,
            workbench_execution_identity=identity_service(clock, reader, source),
            task_store=store,
            clock=clock,
        )
        authorization.bind(reader.context)
        run = await store.admit(proposed.model_copy(update={"round": await authorization.prepare_round(proposed)}))
        model = ScriptModel(task_answer_turns(TaskFinish(answer="不能采用")))
        runner = TaskRunner(
            store, model, TaskToolBindings(()), TaskExecutionAuthorization(authorization), clock=clock
        )
        service = TaskService(store, runner, authorization, clock=clock)
        try:
            with pytest.raises(TaskConflict):
                await asyncio.wait_for(service._execute(run), timeout=2)
            current = await store.inspect(run.owner, run.task_ref)
            assert current.state is TaskState.CANCELLED and (not model.requests)
            assert not await store.steps(run.owner, run.task_ref)
        finally:
            await service.aclose()

    await scenario()
