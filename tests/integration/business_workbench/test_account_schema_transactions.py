"""验证账户域启动核验迁移登记与实际结构，重开与事务失败不改写既有身份。"""

from __future__ import annotations

from functools import partial

import pytest

from app.infrastructure.postgres import PostgresDatabase, PostgresError
from business_workbench.accounts import AccountOperationReader, AccountStore
from tests.postgres_test_support import reject_statement
from tests.workbench_postgres_test_support import _values, unrecognized_registrations

pytestmark = pytest.mark.anyio


async def _current_database(database: PostgresDatabase) -> tuple[AccountStore, str, str]:
    """保存账户、会话与预算，供拒绝启动和重复打开场景观察。"""
    store = AccountStore(database, clock=lambda: 1_000_000.0)
    await store.astart()
    async with database.transaction() as tx:
        await tx.execute(
            "INSERT INTO account VALUES(%s,%s,'fixture-org','fixture-dept','platform_admin',1,%s,%s,1,1,0,0)",
            ("fixture-account", "fixture-admin", "fixture-space", "unused-hash"),
        )
    token, session = await store.issue_session("fixture-account", 1, 1)
    async with database.transaction() as tx:
        await tx.execute("UPDATE login_budget SET window_at=1000000000000,attempts=3")
    return store, token, session.session_ref


async def test_unrecognized_domain_is_not_rewritten(
    workbench_identity_database: PostgresDatabase,
    postgres_admin_database: PostgresDatabase,
) -> None:
    """迁移登记缺失或不匹配时，读写两种入口均失败关闭且保留业务数据和污染证据。"""
    store, _, _ = await _current_database(workbench_identity_database)
    async with postgres_admin_database as admin:
        async for reason in unrecognized_registrations(admin, "wb_identity"):
            for entry in (AccountStore, AccountOperationReader):
                with pytest.raises(PostgresError, match=reason):
                    await entry(store.database).astart()
        async with admin.transaction(read_only=True) as tx:
            assert await _values(tx, "SELECT password_hash FROM wb_identity.account") == ("unused-hash",)
            assert await _values(tx, "SELECT attempts FROM wb_identity.login_budget") == (3,)
            assert await _values(tx, "SELECT COUNT(*) FROM wb_identity.session") == (1,)


async def test_current_database_reopen_preserves_session_and_budget(
    workbench_identity_database: PostgresDatabase,
) -> None:
    """重复核验不安装结构、不清空会话或预算，运行角色本身也没有建表权限。"""
    store, token, session_ref = await _current_database(workbench_identity_database)
    reopened = AccountStore(store.database, clock=store.clock)
    await reopened.astart()
    await AccountOperationReader(store.database).astart()
    assert (await reopened.read_session(token=token)).session_ref == session_ref
    async with store.database.transaction() as tx:
        assert await _values(tx, "SELECT attempts FROM login_budget") == (3,)
        assert await _values(tx, "SELECT has_schema_privilege(current_user, 'wb_identity', 'CREATE')") == (False,)


async def test_revocation_marker_and_session_removal_rollback_together(
    workbench_identity_database: PostgresDatabase,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """单窗退出、全部退出和改密分别在删除会话时失败；每次都读回同一原始账号和会话。"""
    store, _, session_ref = await _current_database(workbench_identity_database)
    session = await store.read_session(ref=session_ref)
    reject_statement(monkeypatch, "DELETE FROM SESSION")
    for revoke in (
        partial(store.revoke, session_ref),
        partial(store.revoke, session_ref, all_sessions=True),
        partial(store.replace_password, "new-hash", expected_session=session, account_ref=session.account_ref),
    ):
        with pytest.raises(PostgresError) as failure:
            await revoke()
        assert failure.value.sqlstate == "22012"
        assert await store.read_authorization_session(
            ref=session_ref, account_ref=session.account_ref, authorization_space_ref=session.authorization_space_ref,
            permission_epoch=str(session.authorization_revision),
        ) == session
        async with store.database.transaction(read_only=True) as tx:
            assert await _values(tx, "SELECT COUNT(*) FROM session_revocation") == (0,)
            assert await _values(tx, "SELECT password_hash,credential_revision FROM account") == ("unused-hash", 1)
            assert await _values(tx, "SELECT COUNT(*) FROM account_audit") == (0,)


async def test_management_history_matches_committed_revisions(workbench_identity_database: PostgresDatabase) -> None:
    """按反馈号查回创建、身份变更和重置。相同身份保存与并发旧修订均不产生另一条成功记录。"""
    from business_workbench.account_contracts import AccountRole
    from business_workbench.accounts import AccountError

    store, _, session_ref = await _current_database(workbench_identity_database)
    admin = await store.read_session(ref=session_ref)
    target = await store.create_account(admin, username="audit-member", encoded="fixture-hash",
                                        organization_context_ref="fixture-org", department_ref="fixture-dept",
                                        role=AccountRole.MEMBER, trace_id="qa.create")
    change = partial(store.update_identity, admin, account_ref=target.account_ref,
                     organization_context_ref="fixture-org",
                  department_ref="fixture-dept", role=AccountRole.MEMBER, enabled=False)
    await change(expected_authorization_revision=1, trace_id="qa.change")
    await change(expected_authorization_revision=2, trace_id="qa.unchanged")
    with pytest.raises(AccountError, match="account_revision_conflict"):
        await change(expected_authorization_revision=1, trace_id="qa.conflict")
    await store.replace_password("next-fixture-hash", account_ref=target.account_ref, administrator=admin,
                                 trace_id="qa.reset")
    rows = await store.management_history(admin, account_ref=target.account_ref)
    assert {(row.trace_id, row.action, row.revision, row.actor_ref) for row in rows} == {
        ("qa.create", "account_created", 1, admin.account_ref), ("qa.change", "identity_changed", 2, admin.account_ref),
        ("qa.reset", "password_reset", 2, admin.account_ref),
    }
    assert len(await store.management_history(admin, trace_id="qa.reset")) == 1
