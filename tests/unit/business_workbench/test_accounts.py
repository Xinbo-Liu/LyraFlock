"""核对独立账户、会话截止、改密竞争与有界登录，不等待真实过期时间。"""

import asyncio
from collections.abc import Awaitable, Callable
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from hashlib import sha256
from unittest.mock import AsyncMock

import pytest

from app.infrastructure.postgres import PostgresDatabase
from business_workbench import accounts
from business_workbench.account_contracts import AccountRole
from business_workbench.accounts import AccountError, AccountService, AccountStore, hash_password, verify_password
from business_workbench.context import workbench_scope_refs

pytestmark = [pytest.mark.anyio, pytest.mark.integration]


async def test_argon2id_uses_random_salt_and_rejects_wrong_password() -> None:
    password = "test-足够长的独立工作台管理员测试密码"
    encoded = hash_password(password)
    assert encoded.startswith("$argon2id$v=19$m=19456,t=2,p=1$")
    assert verify_password(password, encoded)
    assert not verify_password("incorrect", encoded)
    assert encoded != hash_password(password)


@pytest.fixture
async def account_store(
    workbench_identity_database: PostgresDatabase, monkeypatch: pytest.MonkeyPatch
) -> tuple[AccountStore, list[float]]:
    """账户行为用可控时钟与轻量密码边界，真实散列另有专门验证。"""
    monkeypatch.setattr(accounts, "hash_password", lambda value: "test:" + value)
    monkeypatch.setattr(accounts, "verify_password", lambda value, encoded: encoded == "test:" + value)
    now = [1_000_000.0]
    store = AccountStore(workbench_identity_database, clock=lambda: now[0])
    await store.astart()
    (
        await store.initialize(
            "开发管理员",
            "initial password long enough",
            organization_context_ref="isolated_org",
            department_ref="platform_ops",
        )
    )
    return store, now


async def test_pending_initial_credentials_only_match_the_created_admin(
    account_store: tuple[AccountStore, list[float]],
) -> None:
    """待交付重试只核对原身份与密码，中文账户名也可安全比较。"""
    store, _ = account_store
    (await store.require_initialized_admin())
    assert await store.is_initialized()
    assert await store.matches_initial_credentials(
        "开发管理员",
        "initial password long enough",
        organization_context_ref="isolated_org",
        department_ref="platform_ops",
    )
    assert not (
        await store.matches_initial_credentials(
            "另一管理员",
            "initial password long enough",
            organization_context_ref="isolated_org",
            department_ref="platform_ops",
        )
    )
    assert not (
        await store.matches_initial_credentials(
            "开发管理员",
            "different password long enough",
            organization_context_ref="isolated_org",
            department_ref="platform_ops",
        )
    )
    assert not (
        await store.matches_initial_credentials(
            "开发管理员",
            "initial password long enough",
            organization_context_ref="another_org",
            department_ref="platform_ops",
        )
    )
    assert not (
        await store.matches_initial_credentials(
            "开发管理员",
            "initial password long enough",
            organization_context_ref="isolated_org",
            department_ref="changed_dept",
        )
    )


async def test_session_expiry_activity_and_reset(account_store: tuple[AccountStore, list[float]]) -> None:
    store, now = account_store
    service = AccountService(store)
    token, original = await service.login("开发管理员", "initial password long enough")
    assert (await store.read_session(token=token)).session_ref == original.session_ref
    now[0] += 1799
    (await store.read_session(token=token))  # 被动读取不续期。
    now[0] += 1
    with pytest.raises(AccountError, match="login_required"):
        (await store.read_session(token=token))
    token, active = await service.login("开发管理员", "initial password long enough")
    now[0] += 1000
    renewed = await store.read_session(token=token, touch=True)
    assert renewed.idle_expires_at == now[0] + 1800
    assert renewed.expires_at == active.expires_at
    (
        await store.replace_password(
            "test:new password long enough", expected_session=active, account_ref=active.account_ref
        )
    )
    with pytest.raises(AccountError, match="login_required"):
        (await store.read_session(ref=active.session_ref))
    with pytest.raises(AccountError, match="login_required"):
        (await store.replace_password("test:stale", expected_session=active, account_ref=active.account_ref))
    with pytest.raises(AccountError, match="session_revoked"):
        (await store.issue_session(active.account_ref, active.credential_revision, active.authorization_revision))


async def test_login_budget_is_bounded_and_persists_restart(account_store: tuple[AccountStore, list[float]]) -> None:
    store, now = account_store
    service = AccountService(store)
    for _ in range(5):
        with pytest.raises(AccountError, match="login_failed"):
            (await service.login("开发管理员", "incorrect"))
    reopened = AccountStore(store.database, clock=lambda: now[0])
    with pytest.raises(AccountError, match="login_rate_limited"):
        (await reopened.login_candidate("开发管理员"))
    now[0] += 60
    assert (await reopened.login_candidate("开发管理员")) is not None


async def test_six_accounts_isolate_session_capacity_passwords_and_login_budgets(
    account_store: tuple[AccountStore, list[float]],
) -> None:
    """同一实例六账号共存；成员失败、会话挤出和改密都不影响其他账号。"""
    store, now = account_store
    service = AccountService(store)
    _, admin = await service.login("开发管理员", "initial password long enough")
    identities = [
        (
            await store.create_account(
                admin,
                username=name,
                encoded="test:member password long enough",
                organization_context_ref=org,
                department_ref=department,
                role=role,
            )
        )
        for name, org, department, role in (
            ("org_a_admin", "isolated_org", "administration", AccountRole.ORGANIZATION_ADMIN),
            ("org_b_admin", "org_b", "administration", AccountRole.ORGANIZATION_ADMIN),
            ("a_research", "isolated_org", "research", AccountRole.MEMBER),
            ("a_finance", "isolated_org", "finance", AccountRole.MEMBER),
            ("b_research", "org_b", "research", AccountRole.MEMBER),
        )
    ]
    sessions = [(await store.issue_session(identity.account_ref, 1, 1))[1] for identity in identities]
    assert len({session.account_ref for session in [admin, *sessions]}) == 6
    for _ in range(5):
        with pytest.raises(AccountError, match="login_failed"):
            (await service.login("a_research", "incorrect"))
    with pytest.raises(AccountError, match="login_rate_limited"):
        (await service.login("a_research", "incorrect"))
    _, unaffected = await service.login("b_research", "member password long enough")
    for _ in range(8):
        now[0] += 1
        (await store.issue_session(sessions[2].account_ref, 1, 1))
    with pytest.raises(AccountError, match="login_required"):
        (await store.read_session(ref=sessions[2].session_ref))
    assert (await store.read_session(ref=unaffected.session_ref)).account_ref == unaffected.account_ref
    (
        await store.replace_password(
            "test:reset password long enough", account_ref=sessions[3].account_ref, administrator=admin
        )
    )
    with pytest.raises(AccountError, match="login_required"):
        (await store.read_session(ref=sessions[3].session_ref))
    assert (await store.read_session(ref=admin.session_ref)) == admin
    updated = await store.account_by_username("a_finance")
    assert (updated.credential_revision, updated.authorization_revision) == (2, 1)
    assert updated.authorization_space_ref == sessions[3].authorization_space_ref
    with pytest.raises(AccountError, match="account_management_forbidden"):
        (await store.list_accounts(unaffected))


async def test_identity_change_revokes_only_target_and_preserves_original_operation_ceiling(
    account_store: tuple[AccountStore, list[float]],
) -> None:
    """部门变更不为旧操作加入新部门；跨组织轮换分区后旧操作永久不能复用。"""
    from business_workbench.operation_access import WorkbenchOperationAccess

    store, _ = account_store
    service = AccountService(store)
    _, admin = await service.login("开发管理员", "initial password long enough")
    identity = await store.create_account(
        admin,
        username="governor",
        encoded="test:member password long enough",
        organization_context_ref="isolated_org",
        department_ref="research",
        role=AccountRole.ORGANIZATION_ADMIN,
    )
    _, member = await store.issue_session(identity.account_ref, 1, 1)
    operation_ref = "01a07ab7-4ae4-799a-bec1-000000000701"
    digest = sha256(b"original accepted command").digest()
    scopes = workbench_scope_refs(member.role)
    (
        await store.bind_operation_origin(
            operation_ref=operation_ref,
            request_digest=digest,
            session=member,
            organization_context_ref=member.organization_context_ref,
            scope_refs=scopes,
        )
    )
    original = await store.read_operation_actor(operation_ref=operation_ref, request_digest=digest)
    revised = sha256(b"same batch at next revision").digest()
    for _ in range(2):
        await store.bind_batch_revision(operation_ref, digest, revised)
        assert await store.read_operation_actor(operation_ref=operation_ref, request_digest=revised) == original
    with pytest.raises(AccountError, match="operation_origin_invalid"):
        await store.bind_batch_revision(operation_ref, bytes(32), revised)
    access = WorkbenchOperationAccess(store, operation_ref=operation_ref, actor=original)
    assert (await access.current_snapshot()).department_refs == ("research",)
    changed = await store.update_identity(
        admin,
        account_ref=member.account_ref,
        organization_context_ref="isolated_org",
        department_ref="finance",
        role=AccountRole.PLATFORM_ADMIN,
        enabled=True,
        expected_authorization_revision=1,
    )
    with pytest.raises(AccountError, match="login_required"):
        (await store.read_session(ref=member.session_ref))
    snapshot = await access.current_snapshot()
    assert snapshot.department_refs == ()
    assert (await access.current_management_access_context()).role is AccountRole.ORGANIZATION_ADMIN
    assert frozenset(snapshot.effective_scope_refs) <= original.scope_refs
    assert "knowledge.organization.admin" in snapshot.effective_scope_refs
    assert "knowledge.platform.admin" not in snapshot.effective_scope_refs
    assert changed.credential_revision == 1 and changed.authorization_revision == 2
    demoted = await store.update_identity(
        admin,
        account_ref=member.account_ref,
        organization_context_ref="isolated_org",
        department_ref="finance",
        role=AccountRole.MEMBER,
        enabled=True,
        expected_authorization_revision=2,
    )
    assert (await access.current_management_access_context()).role is AccountRole.MEMBER
    assert not {"knowledge.organization.admin", "knowledge.platform.admin"} & set(
        (await access.current_management_access_context()).actor.effective_scope_refs
    )
    with pytest.raises(AccountError, match="operation_actor_unavailable"):
        (await access.current_snapshot())
    moved = await store.update_identity(
        admin,
        account_ref=member.account_ref,
        organization_context_ref="org_b",
        department_ref="finance",
        role=AccountRole.ORGANIZATION_ADMIN,
        enabled=True,
        expected_authorization_revision=demoted.authorization_revision,
    )
    assert moved.authorization_space_ref != original.authorization_space_ref
    with pytest.raises(AccountError, match="operation_actor_unavailable"):
        (await access.current_snapshot())
    assert (await store.read_session(ref=admin.session_ref)).organization_context_ref == "isolated_org"


async def test_sharing_directory_is_current_same_organization_and_paged(
    account_store: tuple[AccountStore, list[float]],
) -> None:
    """分页不遗漏启用成员；停用、跨组织和不存在的分享目标统一拒绝。"""
    store, _ = account_store
    _, admin = await AccountService(store).login("开发管理员", "initial password long enough")
    peers = [
        (
            await store.create_account(
                admin,
                username=f"peer_{index}",
                encoded="test:member password long enough",
                organization_context_ref="isolated_org",
                department_ref="research",
                role=AccountRole.MEMBER,
            )
        )
        for index in range(51)
    ]
    outside = await store.create_account(
        admin,
        username="outside",
        encoded="test:member password long enough",
        organization_context_ref="other_org",
        department_ref="outside_dept",
        role=AccountRole.MEMBER,
    )
    _, member = await store.issue_session(peers[0].account_ref, 1, 1)
    first = await store.sharing_directory(member, "user")
    assert len(first) == 51
    second = await store.sharing_directory(member, "user", after_ref=first[49][0])
    observed = {row[0] for row in (*first[:50], *second)}
    assert observed == {admin.account_ref, *(peer.account_ref for peer in peers)}
    assert (await store.sharing_directory(member, "department")) == (
        ("platform_ops", "platform_ops"),
        ("research", "research"),
    )
    (
        await store.require_sharing_targets(
            member, (peers[1].account_ref,), ("research",), organization_context_ref=member.organization_context_ref
        )
    )
    (
        await store.update_identity(
            admin,
            account_ref=peers[1].account_ref,
            organization_context_ref="isolated_org",
            department_ref="research",
            role=AccountRole.MEMBER,
            enabled=False,
            expected_authorization_revision=1,
        )
    )
    for users, departments in (
        ((peers[1].account_ref,), ()),
        ((outside.account_ref,), ()),
        (("missing-account",), ()),
        ((), ("outside_dept",)),
    ):
        with pytest.raises(AccountError, match="sharing_target_unavailable"):
            (
                await store.require_sharing_targets(
                    member, users, departments, organization_context_ref=member.organization_context_ref
                )
            )
    assert peers[1].account_ref not in {row[0] for row in (await store.sharing_directory(member, "user"))}
    assert (await store.catalog_owner_names(member, (peers[1].account_ref, outside.account_ref))) == {
        peers[1].account_ref: peers[1].username,
    }
    assert (await store.catalog_owner_names(admin, (outside.account_ref,))) == {outside.account_ref: "outside"}
    assert (await store.sharing_directory(admin, "user", organization_context_ref="other_org")) == (
        (outside.account_ref, "outside"),
    )
    (
        await store.require_sharing_targets(
            admin, (outside.account_ref,), ("outside_dept",), organization_context_ref="other_org"
        )
    )
    with pytest.raises(AccountError, match="sharing_target_unavailable"):
        (await store.sharing_directory(member, "user", organization_context_ref="other_org"))
    with pytest.raises(AccountError, match="sharing_target_unavailable"):
        (await store.require_sharing_targets(admin, (peers[0].account_ref,), (), organization_context_ref="other_org"))


@pytest.mark.parametrize("role,enabled", [(AccountRole.MEMBER, True), (AccountRole.PLATFORM_ADMIN, False)])
async def test_last_platform_administrator_cannot_be_disabled_or_demoted(
    account_store: tuple[AccountStore, list[float]],
    role: AccountRole,
    enabled: bool,
) -> None:
    """拒绝发生在持有写锁的当前事实上，失败保留原身份及会话。"""
    store, _ = account_store
    _, admin = await AccountService(store).login("开发管理员", "initial password long enough")
    with pytest.raises(AccountError, match="last_platform_administrator_required"):
        (
            await store.update_identity(
                admin,
                account_ref=admin.account_ref,
                organization_context_ref="isolated_org",
                department_ref="platform_ops",
                role=role,
                enabled=enabled,
                expected_authorization_revision=1,
            )
        )
    assert (await store.read_session(ref=admin.session_ref)) == admin


async def test_account_management_http_uses_current_session_and_returns_no_credentials(
    account_store: tuple[AccountStore, list[float]],
) -> None:
    """真实 HTTP 会话贯通账号用例；成员不能借路径或载荷声明管理员身份。"""
    import httpx2 as httpx
    from fastapi import FastAPI, Request, Response

    from app.http.request_state import get_or_create_request_trace_id
    from business_workbench.account_management import register_account_management_routes
    from business_workbench.accounts import CSRF_HEADER, SESSION_COOKIE
    from business_workbench.security import account_error_response, authorize_request, register_account_routes
    from business_workbench.transport import BUSINESS_WORKBENCH_ACCOUNT_PATH

    store, _ = account_store
    service = AccountService(store)
    token, admin = await service.login("开发管理员", "initial password long enough")
    app = FastAPI()
    register_account_routes(app, service)
    register_account_management_routes(app, service)

    @app.middleware("http")
    async def authorize(request: Request, call_next: Callable[[Request], Awaitable[Response]]) -> Response:
        request.state.trace_id = get_or_create_request_trace_id(request.scope)
        try:
            await authorize_request(request, service, "https://workbench.example")
        except AccountError as error:
            return account_error_response(error)
        return await call_next(request)

    path = BUSINESS_WORKBENCH_ACCOUNT_PATH + "/accounts"
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="https://workbench.example"
    ) as client:
        client.cookies.set(SESSION_COOKIE, token)
        client.headers.update({"Origin": "https://workbench.example", CSRF_HEADER: admin.csrf_token})
        created = await client.post(
            path,
            json={
                "username": "member",
                "password": "member password long enough",
                "organization_context_ref": "isolated_org",
                "department_ref": "research",
                "role": "member",
            },
        )
        assert created.status_code == 201
        member = created.json()
        assert set(member) == {
            "account_ref",
            "username",
            "organization_context_ref",
            "department_ref",
            "role",
            "enabled",
            "authorization_revision",
        }
        assert len((await client.get(path)).json()["items"]) == 2
        reset = await client.post(
            f"{path}/{member['account_ref']}/password", json={"password": "new password long enough"}
        )
        assert reset.status_code == 204
        member_token, member_session = await service.login("member", "new password long enough")
        client.cookies.set(SESSION_COOKIE, member_token)
        client.headers[CSRF_HEADER] = member_session.csrf_token
        assert (await client.get(path)).status_code == 403
        assert (
            await client.put(
                f"{path}/{admin.account_ref}",
                json={
                    "organization_context_ref": "isolated_org",
                    "department_ref": "research",
                    "role": "member",
                    "enabled": False,
                    "expected_authorization_revision": 1,
                },
            )
        ).status_code == 403
        assert (await store.read_session(ref=admin.session_ref)).role is AccountRole.PLATFORM_ADMIN


async def test_logout_does_not_change_account_authorization_space(
    account_store: tuple[AccountStore, list[float]],
) -> None:
    from agent_contracts.knowledge.context import KnowledgeCallerDeadlineV1
    from agent_contracts.knowledge.primitives import KnowledgeContractError
    from deploy.workbench_host.evaluation_authority import (
        WorkbenchEvaluationAuthorityV1,
        load_workbench_operation_actor_v1,
    )
    from knowledge_base.adapters.postgres.control import (
        KnowledgeControlAdapterError,
        PostgresControlOperationRepository,
    )

    store, now = account_store
    service = AccountService(store)
    _, first = await service.login("开发管理员", "initial password long enough")
    operation_ref = "01a07ab7-4ae4-799a-bec1-000000000700"
    digest = sha256(b"accepted command fixture").digest()
    for _ in range(2):
        (
            await store.bind_operation_origin(
                operation_ref=operation_ref,
                request_digest=digest,
                session=first,
                organization_context_ref="isolated_org",
                scope_refs=workbench_scope_refs(),
            )
        )
    with pytest.raises(AccountError, match="operation_origin_invalid"):
        (
            await store.bind_operation_origin(
                operation_ref=operation_ref,
                request_digest=bytes(32),
                session=first,
                organization_context_ref="another_org",
                scope_refs=workbench_scope_refs(),
            )
        )
    operations = AsyncMock(spec=PostgresControlOperationRepository)
    operations.read_operation_request_digest.return_value = digest
    reader = accounts.AccountOperationReader(store.database, clock=store.clock)
    publications = AsyncMock()
    actor = await load_workbench_operation_actor_v1(reader, operations, publications, operation_ref=operation_ref)
    publications.parent.assert_not_awaited()
    authority = WorkbenchEvaluationAuthorityV1(
        reader,
        actor=actor,
        operation_ref=operation_ref,
        scenario_refs=frozenset({"current_operator"}),
    )
    operations.read_operation_request_digest.side_effect = KnowledgeControlAdapterError("operation_not_found")
    with pytest.raises(KnowledgeControlAdapterError, match="operation_not_found"):
        (await load_workbench_operation_actor_v1(store, operations, publications, operation_ref=operation_ref))
    with pytest.raises(AccountError, match="operation_origin_unavailable"):
        (await store.read_operation_actor(operation_ref=operation_ref, request_digest=bytes(32)))
    deadline = KnowledgeCallerDeadlineV1(datetime.fromtimestamp(now[0], UTC) + timedelta(seconds=30), 1_000_000)
    before = await authority.current_snapshot("current_operator", caller_deadline=deadline)
    (await store.revoke(first.session_ref))
    with pytest.raises(AccountError, match="login_required"):
        (await store.read_session(ref=first.session_ref))
    _, second = await service.login("开发管理员", "initial password long enough")
    assert first.session_ref != second.session_ref
    assert first.authorization_space_ref == second.authorization_space_ref
    after = await authority.current_snapshot("current_operator", caller_deadline=deadline)
    assert after.has_same_subject_and_session(before)
    assert after.auth_session_ref == operation_ref and after.expires_at == deadline.expires_at
    with pytest.raises(KnowledgeContractError, match="scenario_unbound"):
        (await authority.current_snapshot("pretend_denied_user", caller_deadline=deadline))
    with pytest.raises(AccountError, match="operation_actor_unavailable"):
        (
            await store.require_operation_actor(
                replace(
                    (
                        await store.read_operation_actor(
                            operation_ref=operation_ref,
                            request_digest=digest,
                        )
                    ),
                    account_ref="another_account",
                )
            )
        )
    (await store.replace_password("test:changed password long enough", account_ref=first.account_ref))
    assert (await authority.current_snapshot("current_operator", caller_deadline=deadline)).user_account_ref == (
        first.account_ref
    )
    now[0] += 30
    with pytest.raises(KnowledgeContractError, match="deadline_exhausted"):
        (await authority.current_snapshot("current_operator", caller_deadline=deadline))


@pytest.mark.parametrize("method", ["GET", "HEAD", "OPTIONS", "POST"])
async def test_authorization_preserves_valid_requests_and_rechecks_revocation(
    account_store: tuple[AccountStore, list[float]],
    method: str,
) -> None:
    """合法写请求需 CSRF；只读请求不强制 Origin，全部受保护请求仍核对真实会话。"""
    from starlette.requests import Request

    from business_workbench.security import authorize_request, request_session
    from business_workbench.transport import BUSINESS_WORKBENCH_ACCOUNT_PATH

    store, _ = account_store
    token, session = await store.issue_session((await store.account_by_username("开发管理员")).account_ref, 1, 1)
    base_url = "https://workbench.example"
    headers = [
        (b"host", b"WORKBENCH.EXAMPLE"),
        (b"cookie", f"{accounts.SESSION_COOKIE}={token}".encode()),
    ]
    if method == "POST":
        headers.extend(
            [
                (b"origin", base_url.encode()),
                (accounts.CSRF_HEADER.lower().encode(), session.csrf_token.encode()),
            ]
        )

    def request() -> Request:
        return Request(
            {
                "type": "http",
                "method": method,
                "scheme": "https",
                "path": f"{BUSINESS_WORKBENCH_ACCOUNT_PATH}/session",
                "query_string": b"",
                "headers": headers,
            }
        )

    accepted = request()
    (await authorize_request(accepted, AccountService(store), base_url))
    assert request_session(accepted) == session
    (await store.revoke(session.session_ref))
    with pytest.raises(AccountError, match="login_required"):
        (await authorize_request(request(), AccountService(store), base_url))


async def test_concurrent_administrators_cannot_both_remove_the_last_admin(
    account_store: tuple[AccountStore, list[float]],
) -> None:
    """两个真实事务同时降级各自账号时，仅一个成功，另一个保留管理员与有效会话。"""
    store, _ = account_store
    _, first = await AccountService(store).login("开发管理员", "initial password long enough")
    second_identity = await store.create_account(
        first,
        username="second-admin",
        encoded="test:second password long enough",
        organization_context_ref="isolated_org",
        department_ref="platform_ops",
        role=AccountRole.PLATFORM_ADMIN,
    )
    _, second = await store.issue_session(second_identity.account_ref, 1, 1)
    results = await asyncio.gather(
        *(
            store.update_identity(
                actor,
                account_ref=actor.account_ref,
                organization_context_ref="isolated_org",
                department_ref="platform_ops",
                role=AccountRole.MEMBER,
                enabled=True,
                expected_authorization_revision=1,
            )
            for actor in (first, second)
        ),
        return_exceptions=True,
    )
    failures = [result for result in results if isinstance(result, AccountError)]
    assert len(failures) == 1 and failures[0].reason == "last_platform_administrator_required"
    async with store.database.transaction() as tx:
        row = await tx.fetch_one("SELECT count(*) AS total FROM account WHERE role='platform_admin' AND enabled=1")
        assert row is not None and row["total"] == 1
    survivor = first if isinstance(results[0], AccountError) else second
    assert await store.read_session(ref=survivor.session_ref) == survivor


async def test_concurrent_username_creation_preserves_unique_identity(
    account_store: tuple[AccountStore, list[float]],
) -> None:
    """并发首次创建同一用户名只登记一次，失败者不覆盖密码、主体或授权分区。"""
    store, _ = account_store
    _, admin = await AccountService(store).login("开发管理员", "initial password long enough")
    results = await asyncio.gather(
        *(
            store.create_account(
                admin,
                username="same-name",
                encoded=f"distinct-{number}",
                organization_context_ref="isolated_org",
                department_ref="research",
                role=AccountRole.MEMBER,
            )
            for number in range(2)
        ),
        return_exceptions=True,
    )
    failures = [result for result in results if isinstance(result, AccountError)]
    assert len(failures) == 1 and failures[0].reason == "username_already_exists"
    async with store.database.transaction() as tx:
        rows = await tx.fetch_all("SELECT account_ref,password_hash FROM account WHERE username='same-name'")
    assert len(rows) == 1
    winner = next(index for index, result in enumerate(results) if not isinstance(result, BaseException))
    assert rows[0]["password_hash"] == f"distinct-{winner}"


def test_default_scopes_do_not_grow_with_the_operation_registry(monkeypatch: pytest.MonkeyPatch) -> None:
    """新增操作不得改变现有三类账号的授权，成员不获得管理权限。"""
    from agent_contracts.plugins.ocr import OCR_SCOPE
    from agent_contracts.plugins.web import WEB_AUTO_SCOPE, WEB_SCOPE
    from agent_contracts.workbench_operations import WORKBENCH_OPERATION_SCOPES
    from app.application.agents.directory import ORGANIZATION_SCOPE, PLATFORM_SCOPE
    from business_workbench.account_contracts import AccountRole

    baseline = {role: workbench_scope_refs(role) for role in AccountRole}
    assert baseline[AccountRole.MEMBER] == {
        "ai.capabilities.read", "ai.conversations.read", "ai.conversations.write", OCR_SCOPE, WEB_SCOPE,
    }
    assert {ORGANIZATION_SCOPE, WEB_SCOPE, WEB_AUTO_SCOPE} <= baseline[AccountRole.ORGANIZATION_ADMIN]
    assert {WEB_SCOPE, WEB_AUTO_SCOPE} <= baseline[AccountRole.PLATFORM_ADMIN]
    assert PLATFORM_SCOPE not in baseline[AccountRole.ORGANIZATION_ADMIN]
    assert {PLATFORM_SCOPE, ORGANIZATION_SCOPE} <= baseline[AccountRole.PLATFORM_ADMIN]
    monkeypatch.setattr("business_workbench.context.WORKBENCH_OPERATION_SCOPES", {
        **WORKBENCH_OPERATION_SCOPES, "futureOperation": "future.admin",
    })
    assert baseline == {role: workbench_scope_refs(role) for role in AccountRole}
