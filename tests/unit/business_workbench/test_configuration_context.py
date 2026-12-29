"""验证工作台身份进入共享会话后仍按原账户和认证来源重新核对。"""

from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta

import pytest

from agent_runtime.configuration import RuntimeConfiguration
from app.application.auth.session import SessionAuthorizationError
from app.application.auth.task_identity_models import TaskWorkbenchExecutionGrant
from app.application.tasks.authorization import TaskKnowledgeAuthorization, task_identity_reference, task_owner
from app.application.tasks.errors import TaskAuthorizationDenied, TaskAuthorizationUnavailable
from app.application.tasks.models import ExecutionRound, TaskRun
from app.composition.tool_catalog import build_authorization_catalog
from app.infrastructure.postgres import PostgresDatabase
from app.schemas.context import TrustedContext, conversation_owner_partition_ref
from app.schemas.response import ErrorCode
from app.schemas.time_calibration import TimeCalibrationSnapshot
from business_workbench.account_contracts import AccountRole
from business_workbench.accounts import (
    SESSION_MAX_SECONDS,
    AccountError,
    AccountIdentity,
    AccountService,
    AccountStore,
)
from business_workbench.context import BusinessWorkbenchRequestContextProvider
from tests.unit.tasks.support import MemoryStore

pytestmark = [pytest.mark.anyio, pytest.mark.integration]


async def _accepted_task(
    provider: BusinessWorkbenchRequestContextProvider, context: TrustedContext, timestamps: list[float],
) -> tuple[TaskKnowledgeAuthorization, TaskRun]:
    """通过真实账户前台核验受理一轮；任务存储用内存 CAS，账户访问使用真实 PostgreSQL。"""
    now = datetime.fromtimestamp(timestamps[0], UTC)
    tasks = MemoryStore()
    authorization = TaskKnowledgeAuthorization(
        None, identity_reader=provider, workbench_execution_identity=provider, task_store=tasks,
        clock=lambda: datetime.fromtimestamp(timestamps[0], UTC),
    )
    authorization.bind(context)
    run = TaskRun(
        task_ref="task_workbench", owner=task_owner(context), request_key="task_workbench_admission",
        input_digest="a" * 64, goal="解释当前资料。", created_at=now, updated_at=now,
        round=ExecutionRound(
            time_calibration=TimeCalibrationSnapshot(),
            number=1, started_at=now, deadline_at=now + timedelta(hours=1)),
        metadata={"identity_ref": task_identity_reference(context), "trace_id": context.trace_id},
    )
    return authorization, await tasks.admit(run.model_copy(update={"round": await authorization.prepare_round(run)}))


async def test_account_context_survives_restart_and_rechecks_session(
    workbench_identity_database: PostgresDatabase, monkeypatch: pytest.MonkeyPatch
) -> None:
    """按工作台会话核对资料权限，撤销会话后禁止继续读取。"""
    store = AccountStore(workbench_identity_database)
    await store.astart()
    # Cookie 可含 SafeRef 不接受的字符，持久化引用仍由独立随机值生成。
    monkeypatch.setattr("business_workbench.accounts.secrets.token_urlsafe", lambda size: "_" + "a" * 42)
    (
        await store.initialize(
            "admin",
            "a sufficiently long password",
            organization_context_ref="test_organization",
            department_ref="fixture-dept",
        )
    )
    _, session = await AccountService(store).login("admin", "a sufficiently long password")
    catalog = build_authorization_catalog()
    catalog.replace_plugin_permissions("internal", {"new_business.read": ("ai.conversations.write",)})
    provider = BusinessWorkbenchRequestContextProvider(store, catalog)
    trusted = provider.contexts(session)
    assert "new_business.read" in catalog.snapshot().supported_tool_refs
    assert "new_business.read" in trusted.visible_tool_refs
    assert set(trusted.visible_tool_refs) == set(catalog.snapshot().supported_tool_refs)
    snapshot = await provider.current_knowledge_access_snapshot(trusted)
    assert trusted.identity_source == snapshot.identity_source == "workbench"
    assert trusted.identity_partition_ref == session.authorization_space_ref
    assert trusted.authorization_space_ref == conversation_owner_partition_ref(
        "workbench",
        session.authorization_space_ref,
    )
    assert not hasattr(trusted, "service_client_ref")
    assert trusted.auth_session_ref == snapshot.auth_session_ref == session.session_ref
    assert snapshot.user_account_ref == session.account_ref
    (await store.revoke(session.session_ref))
    reopened = BusinessWorkbenchRequestContextProvider(
        AccountStore(workbench_identity_database),
        build_authorization_catalog(),
    )
    with pytest.raises(SessionAuthorizationError) as failure:
        (await reopened.current_knowledge_access_snapshot(trusted))
    assert failure.value.code is ErrorCode.AUTH_SESSION_REVOKED
    with pytest.raises(AccountError, match="login_required"):
        (await store.read_session(ref=session.session_ref))


@pytest.fixture
async def authorization_context(
    workbench_identity_database: PostgresDatabase,
    monkeypatch: pytest.MonkeyPatch,
) -> tuple[AccountStore, list[float], BusinessWorkbenchRequestContextProvider, TrustedContext]:
    """用真实账户事务和可控时钟建立原会话，不从 Task 元数据伪造允许结论。"""
    monkeypatch.setattr("business_workbench.accounts.hash_password", lambda value: "test:" + value)
    now = [1_000_000.0]
    store = AccountStore(workbench_identity_database, clock=lambda: now[0])
    await store.astart()
    (
        await store.initialize(
            "admin",
            "a sufficiently long password",
            organization_context_ref="test_organization",
            department_ref="fixture-dept",
        )
    )
    _, session = await store.issue_session((await store.account_by_username("admin")).account_ref, 1, 1)
    provider = BusinessWorkbenchRequestContextProvider(
        store,
        build_authorization_catalog(),
    )
    return store, now, provider, provider.contexts(session)


async def test_expiry_and_login_cleanup_are_unavailable_without_becoming_a_logout(
    authorization_context: tuple[AccountStore, list[float], BusinessWorkbenchRequestContextProvider, TrustedContext],
) -> None:
    store, now, provider, context = authorization_context
    now[0] += 1800
    for after_cleanup in (False, True):
        if after_cleanup:
            _, fresh = await store.issue_session((await store.account_by_username("admin")).account_ref, 1, 1)
            assert await provider.current_knowledge_access_snapshot(provider.contexts(fresh))
        with pytest.raises(SessionAuthorizationError) as failure:
            (await provider.current_knowledge_access_snapshot(context))
        assert failure.value.code is ErrorCode.AUTH_SERVICE_UNAVAILABLE


async def test_session_capacity_cleanup_does_not_fabricate_explicit_revocation(
    authorization_context: tuple[AccountStore, list[float], BusinessWorkbenchRequestContextProvider, TrustedContext],
) -> None:
    store, now, provider, context = authorization_context
    for _ in range(8):
        now[0] += 1
        (await store.issue_session((await store.account_by_username("admin")).account_ref, 1, 1))
    with pytest.raises(SessionAuthorizationError) as failure:
        (await provider.current_knowledge_access_snapshot(context))
    assert failure.value.code is ErrorCode.AUTH_SERVICE_UNAVAILABLE


async def test_explicit_logout_survives_cleanup_and_restart_beyond_original_task_deadline(
    authorization_context: tuple[AccountStore, list[float], BusinessWorkbenchRequestContextProvider, TrustedContext],
) -> None:
    store, now, _, context = authorization_context
    (await store.revoke(context.credential_ref))
    now[0] += 1801
    reopened = AccountStore(store.database, clock=lambda: now[0])
    _, fresh = await reopened.issue_session((await reopened.account_by_username("admin")).account_ref, 1, 1)
    provider = BusinessWorkbenchRequestContextProvider(
        reopened,
        build_authorization_catalog(),
    )
    with pytest.raises(SessionAuthorizationError) as failure:
        (await provider.current_knowledge_access_snapshot(context))
    assert failure.value.code is ErrorCode.AUTH_SESSION_REVOKED
    assert await provider.current_knowledge_access_snapshot(provider.contexts(fresh))


async def test_password_reset_does_not_restore_a_session_already_removed_by_natural_cleanup(
    authorization_context: tuple[AccountStore, list[float], BusinessWorkbenchRequestContextProvider, TrustedContext],
) -> None:
    """凭据修订独立于授权修订；已到期且清理的会话仍不可核验，不伪造原会话的主动撤销事实。"""
    store, now, provider, context = authorization_context
    now[0] += 1800
    (await store.issue_session((await store.account_by_username("admin")).account_ref, 1, 1))
    (
        await store.replace_password(
            "test:changed sufficiently long password",
            account_ref=(await store.account_by_username("admin")).account_ref,
        )
    )
    with pytest.raises(SessionAuthorizationError) as failure:
        (await provider.current_knowledge_access_snapshot(context))
    assert failure.value.code is ErrorCode.AUTH_SERVICE_UNAVAILABLE


async def test_all_session_logout_records_each_actual_session_without_changing_account_revision(
    authorization_context: tuple[AccountStore, list[float], BusinessWorkbenchRequestContextProvider, TrustedContext],
) -> None:
    store, _, provider, context = authorization_context
    _, second = await store.issue_session((await store.account_by_username("admin")).account_ref, 1, 1)
    (await store.revoke(context.credential_ref, all_sessions=True))
    for previous in (context, provider.contexts(second)):
        with pytest.raises(SessionAuthorizationError) as failure:
            (await provider.current_knowledge_access_snapshot(previous))
        assert failure.value.code is ErrorCode.AUTH_SESSION_REVOKED
    _, fresh = await store.issue_session((await store.account_by_username("admin")).account_ref, 1, 1)
    assert fresh.credential_revision == second.credential_revision


async def test_revocation_retention_covers_every_execution_round_and_cleanup_never_restores_old_authority(
    authorization_context: tuple[AccountStore, list[float], BusinessWorkbenchRequestContextProvider, TrustedContext],
) -> None:
    store, now, provider, context = authorization_context
    assert RuntimeConfiguration().timeout_seconds < SESSION_MAX_SECONDS
    (await store.revoke(context.credential_ref))
    now[0] += SESSION_MAX_SECONDS
    (await store.issue_session((await store.account_by_username("admin")).account_ref, 1, 1))
    with pytest.raises(SessionAuthorizationError) as failure:
        (await provider.current_knowledge_access_snapshot(context))
    assert failure.value.code is ErrorCode.AUTH_SERVICE_UNAVAILABLE


async def test_accepted_task_survives_login_lifecycle_but_keeps_its_deadline(
    authorization_context: tuple[AccountStore, list[float], BusinessWorkbenchRequestContextProvider, TrustedContext],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """原会话到期、清理、普通退出与改密均不替代当前账户裁决；未知和原轮截止仍阻止执行。"""
    store, now, provider, context = authorization_context
    authorization, run = await _accepted_task(provider, context, now)
    grant = run.round.execution_identity
    assert isinstance(grant, TaskWorkbenchExecutionGrant)
    assert not {"credential_ref", "session_ref", "window_ref"} & grant.identity_reference.model_dump().keys()
    now[0] += 1801
    with pytest.raises(SessionAuthorizationError):
        await provider.current_knowledge_access_snapshot(context)
    await authorization.authorize_execution(run)
    account = await store.account_by_username("admin")
    assert account is not None
    _, fresh = await store.issue_session(
        account.account_ref, account.credential_revision, account.authorization_revision,
    )
    authorization.bind(provider.contexts(fresh))
    await store.revoke(fresh.session_ref, all_sessions=True)
    await authorization.authorize_execution(run)
    with pytest.raises(AccountError, match="login_required"):
        await store.read_session(ref=fresh.session_ref)
    await store.replace_password("test:changed sufficiently long password", account_ref=account.account_ref)
    current = await authorization.execution_context(run.owner, run.metadata, grant)
    assert current.auth_session_ref == grant.delegation_ref
    assert current.credential_ref == grant.delegation_ref
    assert current.effective_scope.scope_refs == grant.identity_reference.scope_refs
    assert current.visible_tool_refs == tuple(grant.identity_reference.tool_refs)
    assert run.round.execution_identity == grant

    @asynccontextmanager
    async def unavailable(**_identity: str) -> AsyncIterator[AccountIdentity]:
        if _identity.get("account_ref") == account.account_ref:
            raise OSError("account storage unavailable")
        yield account

    with monkeypatch.context() as patch:
        patch.setattr(store, "current_account_checkpoint", unavailable)
        with pytest.raises(TaskAuthorizationUnavailable):
            await authorization.authorize_execution(run)
    now[0] = grant.deadline_at.timestamp()
    with pytest.raises(TaskAuthorizationUnavailable):
        await authorization.authorize_execution(run)


@pytest.mark.parametrize("change", ("disabled", "organization", "department", "scope"))
async def test_accepted_task_rechecks_current_account_and_original_permission_boundary(
    authorization_context: tuple[AccountStore, list[float], BusinessWorkbenchRequestContextProvider, TrustedContext],
    change: str,
) -> None:
    """账户、组织、部门和必要权限的真实改变均不能沿用受理时的允许结果。"""
    store, now, provider, administrator_context = authorization_context
    administrator = await store.read_session(ref=administrator_context.credential_ref)
    account = await store.create_account(
        administrator, username="task_member", encoded="test:a sufficiently long password",
        organization_context_ref=administrator.organization_context_ref,
        department_ref=administrator.department_ref, role=AccountRole.ORGANIZATION_ADMIN,
    )
    _, session = await store.issue_session(
        account.account_ref, account.credential_revision, account.authorization_revision,
    )
    authorization, run = await _accepted_task(provider, provider.contexts(session), now)
    await authorization.authorize_execution(run)
    await store.update_identity(
        administrator, account_ref=account.account_ref,
        organization_context_ref="organization_other" if change == "organization" else account.organization_context_ref,
        department_ref="department_other" if change == "department" else account.department_ref,
        role=AccountRole.MEMBER if change == "scope" else account.role,
        enabled=change != "disabled", expected_authorization_revision=account.authorization_revision,
    )
    if change == "scope":
        current = await authorization.execution_context(run.owner, run.metadata, run.round.execution_identity)
        original = run.metadata["identity_ref"]
        assert isinstance(original, dict)
        original_scopes = original["scope_refs"]
        assert isinstance(original_scopes, list)
        assert set(current.effective_scope.scope_refs) < set(original_scopes)
        await authorization.authorize_execution(run)
    else:
        with pytest.raises(TaskAuthorizationDenied):
            await authorization.authorize_execution(run)


async def test_accepted_task_does_not_gain_permissions_after_account_promotion(
    authorization_context: tuple[AccountStore, list[float], BusinessWorkbenchRequestContextProvider, TrustedContext],
) -> None:
    """更高角色可以继续原任务，但当前账户和新登录均不能扩大原轮 Scope 或工具上限。"""
    store, now, provider, administrator_context = authorization_context
    administrator = await store.read_session(ref=administrator_context.credential_ref)
    account = await store.create_account(
        administrator, username="task_member", encoded="test:a sufficiently long password",
        organization_context_ref=administrator.organization_context_ref,
        department_ref=administrator.department_ref, role=AccountRole.MEMBER,
    )
    _, session = await store.issue_session(
        account.account_ref, account.credential_revision, account.authorization_revision,
    )
    context = provider.contexts(session)
    authorization, run = await _accepted_task(provider, context, now)
    promoted = await store.update_identity(
        administrator, account_ref=account.account_ref, organization_context_ref=account.organization_context_ref,
        department_ref=account.department_ref, role=AccountRole.ORGANIZATION_ADMIN,
        enabled=True, expected_authorization_revision=account.authorization_revision,
    )
    _, fresh = await store.issue_session(
        promoted.account_ref, promoted.credential_revision, promoted.authorization_revision,
    )
    fresh_context = provider.contexts(fresh)
    assert set(context.effective_scope.scope_refs) < set(fresh_context.effective_scope.scope_refs)
    authorization.bind(fresh_context)
    current = await authorization.execution_context(run.owner, run.metadata, run.round.execution_identity)
    assert current.effective_scope.scope_refs == context.effective_scope.scope_refs
    assert current.visible_tool_refs == context.visible_tool_refs
