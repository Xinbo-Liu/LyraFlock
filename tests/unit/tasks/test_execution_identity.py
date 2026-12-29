"""检查任务委托、当前工作台成员权限与前台会话的独立生命周期。"""

import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import replace
from datetime import timedelta
from types import SimpleNamespace
from typing import Never, cast
from unittest.mock import Mock

import pytest

from agent_contracts.knowledge.context import CurrentUserAccessSnapshotV1
from agent_contracts.knowledge.ports import KnowledgeQueryPort, KnowledgeReadScopePort
from agent_contracts.knowledge.purpose import GENERAL_KNOWLEDGE_POLICY_V1
from agent_contracts.runtime.model import ModelProviderRequest
from agent_contracts.runtime.native_model import ModelRequest
from agent_contracts.tasks.sources import AttachmentSourceBinding
from app.application.auth.catalog import AuthorizationCatalogState
from app.application.auth.session import SessionAuthorizationError
from app.application.auth.task_identity_models import CurrentTaskIdentity, TaskWorkbenchExecutionGrant
from app.application.conversation.knowledge_runtime import KnowledgeConversationRuntime
from app.application.tasks.authorization import (
    TaskExecutionAuthorization,
    TaskKnowledgeAuthorization,
    restore_task_identity,
    task_identity_reference,
    task_owner,
)
from app.application.tasks.errors import TaskAuthorizationDenied, TaskAuthorizationUnavailable
from app.application.tasks.models import TaskOwner, TaskRun, TaskState
from app.application.tasks.runner import TaskRunner
from app.application.tasks.service import TaskService
from app.application.tasks.tools import TaskToolBindings
from app.schemas.context import TrustedContext
from app.schemas.response import ErrorCode
from business_workbench.account_contracts import AccountRole
from business_workbench.accounts import AccountIdentity, AccountSession, AccountStore
from business_workbench.context import BusinessWorkbenchRequestContextProvider
from model_gateway.admission import ModelResourceAdmission
from model_gateway.native import NativeModelGateway
from model_gateway.providers.contracts import ModelProviderCompiledContract
from tests.unit.tasks.identity_support import CredentialReader, TaskAuthority, identity_run, identity_service
from tests.unit.tasks.support import Clock, MemoryStore, ScriptModel


@pytest.mark.parametrize("length", (120, 121, 256))
def test_member_reference_keeps_its_full_length_without_becoming_a_display_name(length: int) -> None:
    """受理、恢复及当前授权均保留完整的主体标识，不向任务传递账号展示名。"""
    async def scenario() -> None:
        clock, store = Clock(), MemoryStore()
        principal_id = "tenant_member_" + "m" * (length - len("tenant_member_"))
        reader, source = CredentialReader(clock, principal_id=principal_id), TaskAuthority(clock)
        identity = identity_service(clock, reader, source)
        authorization = TaskKnowledgeAuthorization(
            None, identity_reader=reader, workbench_execution_identity=identity, task_store=store, clock=clock,
        )
        authorization.bind(reader.context)
        run = identity_run(clock, reader.context)
        run = await store.admit(run.model_copy(update={"round": await authorization.prepare_round(run)}))
        restored = restore_task_identity(run.owner, run.metadata)
        grant = run.round.execution_identity
        assert isinstance(grant, TaskWorkbenchExecutionGrant)
        current = await identity.current_task_identity(grant, "trace_current")
        assert restored.identity.principal_id == current.context.identity.principal_id == principal_id
        assert task_owner(restored) == task_owner(current.context) == run.owner
        for context in (restored, current.context, reader.context):
            assert "principal_display_name" not in context.model_dump()
        assert source.calls[0].principal_id == principal_id
        assert source.calls[0].deadline_at == run.round.deadline_at
        assert len(source.calls) == 1 and reader.frontend_calls == [reader.context.credential_ref]

    asyncio.run(scenario())


@pytest.mark.parametrize(("boundary", "change"), (
    ("store", "current"), ("store", "expired"), ("store", "clock_backwards"),
    ("store", "clock_naive"), ("resource_exit", "expired"),
    ("attachment", "current"), ("attachment", "expired"),
))
def test_execution_authority_remains_current_after_store_read_and_resource_cleanup(
    monkeypatch: pytest.MonkeyPatch, boundary: str, change: str,
) -> None:
    """权限返回后的持久回读、附件核验和资源退出都受快照期限约束；失败不撤权、不追加源调用。"""
    async def scenario() -> None:
        clock, store = Clock(), MemoryStore()
        reader, source = CredentialReader(clock), TaskAuthority(clock)
        source.snapshot_ttl = timedelta(seconds=1)
        inspections, inspect = 0, store.inspect

        def change_time() -> None:
            if change == "clock_naive":
                clock.now = clock().replace(tzinfo=None)
            else:
                clock.now += timedelta(seconds={"current": 0.5, "expired": 2, "clock_backwards": -1}[change])

        async def read(owner: TaskOwner, task_ref: str) -> TaskRun:
            nonlocal inspections
            current = await inspect(owner, task_ref)
            inspections += 1
            if boundary == "store" and inspections == 2:
                change_time()
            return current

        @asynccontextmanager
        async def scope(*, deadline_boottime_ns: int) -> AsyncIterator[None]:
            yield
            change_time()

        async def authorize_attachment(owner: TaskOwner, binding: AttachmentSourceBinding) -> bool:
            assert owner == run.owner and binding.conversation_id == run.metadata["conversation_id"]
            change_time()
            return True

        runtime = None if boundary != "resource_exit" else KnowledgeConversationRuntime(
            cast(KnowledgeQueryPort, object()), reader, lambda: (clock(), 0),
            lambda: "01940000-0000-7000-8000-000000000001", lambda _: None,
            read_scope=cast(KnowledgeReadScopePort, SimpleNamespace(scope=scope)),
            use_policy=GENERAL_KNOWLEDGE_POLICY_V1,
        )
        authorization = TaskKnowledgeAuthorization(
            runtime, identity_reader=reader, workbench_execution_identity=identity_service(clock, reader, source),
            task_store=store, clock=clock, authorize_attachment=authorize_attachment,
        )
        run = identity_run(clock, reader.context)
        run = run.model_copy(update={"metadata": {**run.metadata, "conversation_id": "conversation"}})
        run = await store.admit(run.model_copy(update={"round": await authorization.prepare_round(run)}))
        monkeypatch.setattr(store, "inspect", read)
        bindings = (AttachmentSourceBinding(conversation_id="conversation",
            attachment_ref="01940000-0000-7000-8000-000000000001", content_digest="a" * 64),
        ) if boundary == "attachment" else ()
        if change == "current":
            access = await authorization.authorize_execution(run, source_bindings=bindings)
            assert access.tool_refs == {"Recognition"}
            assert access.scope_refs == set(reader.context.effective_scope.scope_refs)
        else:
            with pytest.raises(TaskAuthorizationUnavailable) as unavailable:
                await authorization.authorize_execution(run, source_bindings=bindings)
            assert not unavailable.value.retryable
        assert len(source.calls) == 1 and inspections == 2
        assert store.runs[run.task_ref] == run and run.state is TaskState.QUEUED
        assert reader.frontend_calls == [reader.context.credential_ref]

    asyncio.run(scenario())


@pytest.mark.parametrize("fault", ("expired", "revoked", "organization", "department", "session", "scope", "clock"))
def test_round_admission_requires_a_live_session_for_the_original_member(fault: str) -> None:
    """不同组织、失效会话或换绑快照均不能派生新委托。"""
    async def scenario() -> None:
        clock = Clock()

        class Reader(CredentialReader):
            async def current_knowledge_access_snapshot(self, context: TrustedContext) -> CurrentUserAccessSnapshotV1:
                snapshot = await super().current_knowledge_access_snapshot(context)
                if fault == "session":
                    return replace(snapshot, auth_session_ref="other_session")
                if fault == "scope":
                    return replace(snapshot, effective_scope_refs=("other.scope",))
                if fault == "clock":
                    clock.now += timedelta(minutes=2)
                return snapshot

        reader = Reader(clock)
        authorization = TaskKnowledgeAuthorization(
            None, identity_reader=reader, clock=clock, workbench_execution_identity=TaskAuthority(clock),
        )
        current = reader.context
        if fault == "expired":
            clock.now += timedelta(seconds=61)
        elif fault == "revoked":
            reader.sessions.clear()
        elif fault == "organization":
            current = current.model_copy(update={"org_context_ref": "different_organization"})
        elif fault == "department":
            current = current.model_copy(update={"organization": current.organization.model_copy(
                update={"department_id": "different_department"}
            )})
        authorization.bind(current)
        denial = TaskAuthorizationUnavailable if fault in {"scope", "session", "clock"} else TaskAuthorizationDenied
        with pytest.raises(denial):
            await authorization.prepare_round(identity_run(clock, reader.context))

    asyncio.run(scenario())


def test_background_grant_obeys_current_membership_after_logout_password_and_role_changes() -> None:
    """退出或改密保留原责任人。降权、调岗和停用在下次执行前生效。"""
    async def scenario() -> None:
        clock, store = Clock(), MemoryStore()
        catalog = AuthorizationCatalogState()
        from app.application.agents.directory import PLATFORM_SCOPE

        catalog.replace_plugin_permissions("files", {"files.list": ("ai.conversations.read",),
                                                      "files.admin": (PLATFORM_SCOPE,)})
        session = AccountSession(
            session_ref="session_test", account_ref="member_test", username="reader",
            authorization_space_ref="P" * 32, credential_revision=1, authorization_revision=1,
            organization_context_ref="organization_test", department_ref="department_test",
            role=AccountRole.PLATFORM_ADMIN, csrf_token="only_used_for_tests",
            expires_at=int(clock().timestamp()) + 60, idle_expires_at=int(clock().timestamp()) + 50,
        )
        member = AccountIdentity(
            session.account_ref, session.username, session.organization_context_ref, session.department_ref,
            session.role, True, session.authorization_space_ref, 1, 1,
        )
        accounts = Mock(spec=AccountStore)
        accounts.clock = lambda: clock().timestamp()

        @asynccontextmanager
        async def checkpoint(**kwargs: str) -> AsyncIterator[AccountIdentity]:
            from business_workbench.accounts import AccountError

            assert kwargs == {
                "account_ref": session.account_ref,
                "organization_context_ref": session.organization_context_ref,
                "authorization_space_ref": session.authorization_space_ref,
            }
            if not member.enabled:
                raise AccountError("operation_actor_unavailable", 403)
            yield member

        accounts.current_account_checkpoint = checkpoint
        provider = BusinessWorkbenchRequestContextProvider(accounts, catalog)
        context = provider.contexts(session)
        reader = CredentialReader(clock, context=context)
        authority = TaskKnowledgeAuthorization(
            None, identity_reader=reader, workbench_execution_identity=provider, task_store=store, clock=clock,
        )
        run = identity_run(clock, context)
        run = await store.admit(run.model_copy(update={"round": await authority.prepare_round(run)}))
        grant = run.round.execution_identity
        assert isinstance(grant, TaskWorkbenchExecutionGrant)
        reader.sessions.clear()
        clock.now += timedelta(seconds=61)
        member = replace(member, credential_revision=2, username="renamed")
        with pytest.raises(TaskAuthorizationDenied):
            await authority.authorize(run)
        current = await authority.execution_context(run.owner, run.metadata, grant)
        assert task_owner(current) == run.owner
        assert current.credential_ref == grant.delegation_ref != session.session_ref
        assert set(current.visible_tool_refs) == {"files.list", "files.admin"}
        member = replace(member, role=AccountRole.MEMBER, authorization_revision=2)
        catalog.replace_plugin_permissions("files", {"files.list": ("ai.conversations.read",),
                                                      "files.more": ("ai.conversations.read",)})
        reduced = await authority.authorize_execution(run)
        assert PLATFORM_SCOPE not in reduced.scope_refs and reduced.tool_refs == {"files.list"}
        member = replace(member, department_ref="new_department")
        with pytest.raises(TaskAuthorizationDenied):
            await authority.authorize_execution(run)
        member = replace(member, enabled=False, department_ref=session.department_ref)
        with pytest.raises(TaskAuthorizationDenied):
            await authority.authorize_execution(run)
        assert store.runs[run.task_ref] == run
        assert len(reader.frontend_calls) == 2

    asyncio.run(scenario())


@pytest.mark.parametrize("fault", ("grant", "changed", "expanded", "revoked", "wrong_session", "expired"))
def test_background_grant_is_bounded_by_original_owner_stored_round_and_current_authority(fault: str) -> None:
    """伪造或过期的委托、变化中的状态和被撤销的权限均不得派发。"""
    async def scenario() -> None:
        clock, store = Clock(), MemoryStore()

        class Source(TaskAuthority):
            async def current_task_identity(
                self, grant: TaskWorkbenchExecutionGrant, trace_id: str
            ) -> CurrentTaskIdentity:
                identity = await super().current_task_identity(grant, trace_id)
                if fault == "changed":
                    store.runs[run.task_ref] = run.model_copy(update={
                        "round": run.round.model_copy(update={"execution_identity": None}),
                    })
                if fault == "expanded":
                    return replace(
                        identity, context=identity.context.model_copy(update={"visible_tool_refs": ("new",)})
                    )
                if fault == "wrong_session":
                    return replace(identity, snapshot=replace(identity.snapshot, auth_session_ref="other"))
                return identity

        reader, source = CredentialReader(clock), Source(clock)
        authority = TaskKnowledgeAuthorization(
            None, identity_reader=reader, workbench_execution_identity=identity_service(clock, reader, source),
            clock=clock, task_store=store,
        )
        run = identity_run(clock, reader.context)
        run = await store.admit(run.model_copy(update={"round": await authority.prepare_round(run)}))
        grant = run.round.execution_identity
        assert isinstance(grant, TaskWorkbenchExecutionGrant)
        if fault == "grant":
            grant = grant.model_copy(update={"principal_id": "different_owner"})
        elif fault == "expired":
            clock.now = run.round.deadline_at
        source.revoked = fault == "revoked"
        error = TaskAuthorizationDenied if fault in {"grant", "revoked", "expanded"} else TaskAuthorizationUnavailable
        with pytest.raises(error):
            await authority.execution_context(run.owner, run.metadata, grant)
        assert len(source.calls) == int(fault != "grant")

    asyncio.run(scenario())


def test_new_login_cannot_supply_missing_background_grant() -> None:
    """新登录可读历史，但原轮缺委托不能执行，执行身份端口缺失也不能受理新轮。"""
    async def scenario() -> None:
        clock = Clock()
        reader = CredentialReader(clock)
        base = reader.context
        old = base.model_copy(update={"credential_ref": "session_old", "auth_session_ref": "session_old"})
        fresh = old.model_copy(update={"credential_ref": "session_new", "auth_session_ref": "session_new"})

        class CurrentSource:
            """模拟权威旧会话已注销；错误采用新 binder 会使断言失败。"""

            async def current_knowledge_access_snapshot(self, context: TrustedContext) -> CurrentUserAccessSnapshotV1:
                """仅新前台会话可读，旧会话明确拒绝。"""
                if context.credential_ref == old.credential_ref:
                    raise SessionAuthorizationError(ErrorCode.AUTH_SESSION_REVOKED)
                snapshot = await reader.current_knowledge_access_snapshot(base)
                return replace(snapshot, auth_session_ref=context.auth_session_ref)

        authorization = TaskKnowledgeAuthorization(None, identity_reader=CurrentSource(), clock=clock)
        authorization.bind(fresh)
        run = identity_run(clock, old)
        assert (await authorization.snapshot(task_owner(old), run.metadata)).auth_session_ref == "session_new"
        with pytest.raises(TaskAuthorizationUnavailable, match="task_execution_identity_missing"):
            await authorization.authorize_execution(run)
        with pytest.raises(TaskAuthorizationUnavailable, match="task_execution_identity_missing"):
            await authorization.snapshot(run.owner, run.metadata, execution=True)
        with pytest.raises(TaskAuthorizationUnavailable, match="task_execution_identity_missing"):
            await authorization.execution_context(run.owner, run.metadata, None)
        assert run.metadata["identity_ref"] == task_identity_reference(old)

        store, model = MemoryStore(), ScriptModel()
        runner = TaskRunner(store, model, TaskToolBindings(()), TaskExecutionAuthorization(authorization), clock=clock)
        service = TaskService(store, runner, authorization, clock=clock, round_admission=authorization)
        try:
            with pytest.raises(TaskAuthorizationUnavailable, match="task_execution_identity_not_available"):
                await service.submit(run.owner, request_key=run.request_key, goal=run.goal, metadata=run.metadata)
            assert not store.runs and not model.requests
        finally:
            await service.aclose()
    asyncio.run(scenario())


def test_model_deadline_stops_dispatch_authorization_without_sending_or_refunding_quota() -> None:
    """准入后的资料核权受单次模型截止约束；未派发退出释放许可并保留原轮用量。"""
    async def scenario() -> None:
        clock, store = Clock(), MemoryStore()
        semaphore = asyncio.Semaphore(1)
        entered, release = asyncio.Event(), asyncio.Event()
        sent = 0

        class WaitingSource(TaskAuthority):
            """只阻塞已取得模型许可后的源核权，保留真实执行身份与授权链。"""

            async def current_task_identity(
                self, grant: TaskWorkbenchExecutionGrant, trace_id: str,
            ) -> CurrentTaskIdentity:
                if semaphore.locked():
                    entered.set()
                    await release.wait()
                return await super().current_task_identity(grant, trace_id)

        class Provider:
            """记录真正进入提供方的载荷；源核权未完成时不得执行。"""

            def validate_native_request(self, request: ModelRequest, *, temperature: float) -> None:
                """本用例的中立请求有效。"""

            async def astart(self) -> None:
                """本端口没有外部资源。"""

            async def aclose(self) -> None:
                """本端口没有外部资源。"""

            async def generate(self, request: ModelProviderRequest) -> Never:
                nonlocal sent
                sent += 1
                raise AssertionError("派发核权超时后不得向提供方发送资料")

        reader = CredentialReader(clock)
        authority = TaskKnowledgeAuthorization(
            None,
            identity_reader=reader,
            workbench_execution_identity=identity_service(clock, reader, WaitingSource(clock)),
            task_store=store,
            clock=clock,
        )
        run = identity_run(clock, reader.context)
        run = run.model_copy(update={"round": await authority.prepare_round(run)})
        await store.admit(run)
        admission = ModelResourceAdmission()
        model = NativeModelGateway(provider=Provider(), admission=admission,
            contract=ModelProviderCompiledContract("provider_test_v1", "config_test", "resource_test", 2.0, 0.0),
            new_ref=lambda kind: kind + "_" + "a" * 32)
        runner = TaskRunner(store, model, TaskToolBindings(()), TaskExecutionAuthorization(authority),
            clock=clock, model_timeout_seconds=0.1, model_semaphore=semaphore)
        running = asyncio.create_task(runner.run(run))
        try:
            await asyncio.wait_for(entered.wait(), timeout=1)
            result = await asyncio.wait_for(running, timeout=1)
            assert result.state is TaskState.WAITING_INPUT and result.reason == "model_not_dispatched"
            assert sent == 0 and not any(step.dispatches for step in store.journal[run.task_ref])
            assert (result.round.model_calls, result.round.tool_calls, result.round.delegation_tasks) == (1, 0, 0)
            assert result.round.deadline_at == run.round.deadline_at and result.round.limits == run.round.limits
            assert result.claim_ref is None and result.lease_expires_at is None
            assert not semaphore.locked()
            async with admission.exclusive(resource_ref="resource_test", timeout_seconds=0.1):
                pass
        finally:
            release.set()
            running.cancel()
            await asyncio.gather(running, return_exceptions=True)
            await admission.aclose()

    asyncio.run(scenario())


def test_parallel_frontend_requests_do_not_borrow_other_login_credential() -> None:
    """同 owner 两个请求交错时，旧请求不能借新请求写入 LRU 的合法凭据绕过注销。"""
    async def scenario() -> None:
        clock = Clock()
        reader = CredentialReader(clock)
        original, fresh = reader.context, reader.login_again()
        del reader.sessions[original.credential_ref]
        authorization = TaskKnowledgeAuthorization(None, identity_reader=reader, clock=clock)
        run = identity_run(clock, original)
        old_bound, new_bound = asyncio.Event(), asyncio.Event()

        async def old_request() -> None:
            """在授权前的仓储等待点让另一个同账户请求进入。"""
            authorization.bind(original)
            old_bound.set()
            await new_bound.wait()
            with pytest.raises(TaskAuthorizationDenied):
                await authorization.authorize(run)

        async def new_request() -> None:
            """当前合法身份独立通过，其授权不传给旧请求。"""
            await old_bound.wait()
            authorization.bind(fresh)
            new_bound.set()
            await authorization.authorize(run)

        await asyncio.gather(old_request(), new_request())
        assert sorted(reader.frontend_calls) == sorted([original.credential_ref, fresh.credential_ref])
    asyncio.run(scenario())
