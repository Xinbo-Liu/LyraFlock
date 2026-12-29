"""用真实 PostgreSQL 验证会话时间、登录预算和操作身份绑定的事务边界。"""

from __future__ import annotations

import asyncio
import inspect
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager

import pytest

from app.infrastructure.postgres import PostgresDatabase, PostgresRow, PostgresTransaction, PostgresUnavailableError
from business_workbench.accounts import (
    SESSION_IDLE_SECONDS,
    SESSION_MAX_SECONDS,
    AccountError,
    AccountSession,
    AccountStore,
)
from business_workbench.context import workbench_scope_refs
from business_workbench.management_identity import SessionOperationOrigin
from business_workbench.storage_time import timestamp_microseconds
from tests.postgres_test_support import reject_statement
from tests.workbench_postgres_test_support import _values

pytestmark = pytest.mark.anyio


@pytest.fixture
async def signed_session(
    workbench_identity_database: PostgresDatabase,
) -> tuple[AccountStore, list[float], str, AccountSession]:
    """只构造本测试的账户行；不重复计算与事务时序无关的密码散列。"""
    now = [1_000_000.0]
    store = AccountStore(workbench_identity_database, clock=lambda: now[0])
    await store.astart()
    async with store.database.transaction() as db:
        (
            await db.execute(
                "INSERT INTO account VALUES(%s,%s,'fixture-org','fixture-dept','platform_admin',1,%s,%s,1,1,0,0)",
                ("fixture-account", "fixture-admin", "fixture-space", "unused-password-hash"),
            )
        )
    token, session = await store.issue_session("fixture-account", 1, 1)
    return store, now, token, session


@pytest.fixture
async def competing_account_store(
    signed_session: tuple[AccountStore, list[float], str, AccountSession],
) -> AsyncIterator[AccountStore]:
    """竞争方在交错事务开始前完成真实连接就绪，避免把临时扩池延迟混入授权竞态。"""
    store, _, _, _ = signed_session
    async with PostgresDatabase(store.database.profile) as database:
        yield AccountStore(database, clock=store.clock)


def _at_transaction_boundary(
    monkeypatch: pytest.MonkeyPatch,
    prefix: str,
    action: Callable[[], Awaitable[None] | None],
) -> list[str]:
    """在原生事务锁或 SQL 执行前推进时钟/提交独立事务，不伪造查询结果。"""
    reached: list[str] = []
    original_lock = PostgresTransaction.lock
    original_fetch = PostgresTransaction.fetch_one
    original_execute = PostgresTransaction.execute

    async def observe(sql: str) -> None:
        if not reached and sql.lstrip().upper().startswith(prefix):
            reached.append(prefix)
            result = action()
            if inspect.isawaitable(result):
                await result

    async def lock(tx: PostgresTransaction, namespace: str, key: str, shared: bool = False) -> None:
        if namespace == "wb_identity" and key == "security":
            await observe("SECURITY LOCK")
        await original_lock(tx, namespace, key, shared)

    async def fetch(tx: PostgresTransaction, sql: str, params: tuple[object, ...] = ()) -> PostgresRow | None:
        await observe(sql)
        return await original_fetch(tx, sql, params)

    async def execute(tx: PostgresTransaction, sql: str, params: tuple[object, ...] = ()) -> int:
        await observe(sql)
        return await original_execute(tx, sql, params)

    monkeypatch.setattr(PostgresTransaction, "lock", lock)
    monkeypatch.setattr(PostgresTransaction, "fetch_one", fetch)
    monkeypatch.setattr(PostgresTransaction, "execute", execute)
    return reached


@pytest.mark.parametrize("expiry", ["idle", "absolute"])
@pytest.mark.parametrize("boundary", ["SECURITY LOCK", "SELECT S."])
async def test_session_expiring_during_database_wait_is_not_read_or_renewed(
    signed_session: tuple[AccountStore, list[float], str, AccountSession],
    monkeypatch: pytest.MonkeyPatch,
    expiry: str,
    boundary: str,
) -> None:
    """事务等待跨过截止后，两种凭据的活动和被动读取均拒绝，原活动时间保持不变。"""
    store, now, token, session = signed_session
    expires = session.idle_expires_at if expiry == "idle" else session.expires_at
    used_at = now[0] if expiry == "idle" else expires - 1
    async with store.database.transaction() as db:
        await db.execute("UPDATE session SET used_at=%s", (timestamp_microseconds(used_at),))
    for cookie, reference in ((token, None), (None, session.session_ref)):
        for touch in (False, True):
            now[0] = expires - 0.001
            with monkeypatch.context() as patch:
                reached = _at_transaction_boundary(patch, boundary, lambda: now.__setitem__(0, expires))
                with pytest.raises(AccountError, match="^login_required$"):
                    await store.read_session(token=cookie, ref=reference, touch=touch)
            assert reached == [boundary]
            async with store.database.transaction(read_only=True) as db:
                assert await _values(db, "SELECT used_at FROM session") == (timestamp_microseconds(used_at),)


@pytest.mark.parametrize("offset,valid", [
    (-1, False), (0, True), (SESSION_IDLE_SECONDS - 0.001, True), (SESSION_IDLE_SECONDS, False),
])
async def test_session_cutoff_and_passive_read_contract_remain_exact(
    signed_session: tuple[AccountStore, list[float], str, AccountSession],
    offset: float,
    valid: bool,
) -> None:
    """先被动读取，再登记活动。会话在创建时生效，到空闲截止即失效。"""
    store, now, token, session = signed_session
    now[0] += offset
    for touch in (False, True):
        if valid:
            result = await store.read_session(token=token, touch=touch)
            assert result.expires_at == session.expires_at
            assert result.idle_expires_at == (now[0] + SESSION_IDLE_SECONDS if touch else session.idle_expires_at)
        else:
            with pytest.raises(AccountError, match="^login_required$"):
                await store.read_session(token=token, touch=touch)


async def test_queued_login_does_not_reset_newer_exhausted_budget(
    signed_session: tuple[AccountStore, list[float], str, AccountSession],
    competing_account_store: AccountStore,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """早到请求晚获写锁时，不得把先提交的较新预算误判成时钟回退而清零。"""
    store, now, _, _ = signed_session

    async def newer_attempts_committed() -> None:
        now[0] += 1
        async with competing_account_store.database.transaction() as db:
            (await db.execute("UPDATE login_budget SET window_at=%s,attempts=60", (timestamp_microseconds(now[0]),)))

    reached = _at_transaction_boundary(monkeypatch, "SECURITY LOCK", newer_attempts_committed)
    with pytest.raises(AccountError, match="^login_rate_limited$"):
        (await store.login_candidate("fixture-admin"))
    assert reached == ["SECURITY LOCK"]
    async with store.database.transaction() as db:
        assert (await _values(db, "SELECT window_at,attempts FROM login_budget")) == (
            timestamp_microseconds(now[0]),
            60,
        )


async def test_budget_window_expiring_while_queued_uses_current_window(
    signed_session: tuple[AccountStore, list[float], str, AccountSession],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """锁等待已跨过旧预算截止时，当前请求只能占用当前新窗口的一个名额。"""
    store, now, _, _ = signed_session
    start = now[0]
    async with store.database.transaction() as db:
        (await db.execute("UPDATE login_budget SET window_at=%s,attempts=60", (timestamp_microseconds(start),)))
    now[0] = start + 59.999
    reached = _at_transaction_boundary(monkeypatch, "SECURITY LOCK", lambda: now.__setitem__(0, start + 60))
    candidate = await store.login_candidate("fixture-admin")
    assert candidate is not None and candidate.account_ref == "fixture-account"
    assert reached == ["SECURITY LOCK"]
    async with store.database.transaction() as db:
        assert (await _values(db, "SELECT window_at,attempts FROM login_budget")) == (
            timestamp_microseconds(start + 60),
            1,
        )


@pytest.mark.parametrize("boundary", ["SECURITY LOCK", "SELECT * FROM ACCOUNT"])
async def test_session_issuance_starts_after_database_wait(
    signed_session: tuple[AccountStore, list[float], str, AccountSession],
    monkeypatch: pytest.MonkeyPatch,
    boundary: str,
) -> None:
    """会话签发期限不应把连接、写锁或账户查询的等待时间扣进新会话。"""
    store, now, _, _ = signed_session
    reached = _at_transaction_boundary(monkeypatch, boundary, lambda: now.__setitem__(0, now[0] + 4))
    _, session = await store.issue_session("fixture-account", 1, 1)
    assert reached == [boundary]
    assert session.expires_at == now[0] + SESSION_MAX_SECONDS
    assert session.idle_expires_at == now[0] + SESSION_IDLE_SECONDS


@pytest.mark.parametrize("revocation", ["logout", "password"])
async def test_revocation_remains_effective(
    signed_session: tuple[AccountStore, list[float], str, AccountSession],
    revocation: str,
) -> None:
    """取时调整不改变会话撤销和密码修订号绑定。"""
    store, _, token, session = signed_session
    if revocation == "logout":
        (await store.revoke(session.session_ref))
    else:
        (await store.replace_password("unused-new-hash", expected_session=session, account_ref="fixture-account"))
    with pytest.raises(AccountError, match="^login_required$"):
        (await store.read_session(token=token, touch=True))


@pytest.mark.parametrize("method", ["GET", "POST"])
@pytest.mark.parametrize("boundary", ["SECURITY LOCK", "SELECT S."])
async def test_http_authorization_does_not_publish_a_session_that_expired_while_reading(
    signed_session: tuple[AccountStore, list[float], str, AccountSession],
    monkeypatch: pytest.MonkeyPatch,
    method: str,
    boundary: str,
) -> None:
    """直接调用请求授权入口并读取真实账户库；读取期间到期的会话不得写入 Request.state。"""

    from starlette.requests import Request

    from business_workbench.accounts import CSRF_HEADER, SESSION_COOKIE, AccountService
    from business_workbench.security import authorize_request, request_session
    from business_workbench.transport import BUSINESS_WORKBENCH_ACCOUNT_PATH

    store, now, token, session = signed_session
    now[0] = session.idle_expires_at - 0.001
    reached = _at_transaction_boundary(
        monkeypatch,
        boundary,
        lambda: now.__setitem__(0, session.idle_expires_at),
    )
    base_url = "https://workbench.example"
    request = Request(
        {
            "type": "http",
            "method": method,
            "scheme": "https",
            "path": f"{BUSINESS_WORKBENCH_ACCOUNT_PATH}/activity",
            "query_string": b"",
            "headers": [
                (b"host", b"workbench.example"),
                (b"origin", base_url.encode()),
                (b"cookie", f"{SESSION_COOKIE}={token}".encode()),
                (CSRF_HEADER.lower().encode(), session.csrf_token.encode()),
            ],
        }
    )
    with pytest.raises(AccountError, match="^login_required$") as failure:
        (await authorize_request(request, AccountService(store), base_url))
    assert failure.value.status == 401
    assert reached == [boundary]
    with pytest.raises(AccountError, match="^login_required$"):
        request_session(request)


_OPERATION_REF = "01a07ab7-4ae4-799a-bec1-000000000701"
_REQUEST_DIGEST = bytes(range(32))


async def _bind(store: AccountStore, session: AccountSession, *, digest: bytes = _REQUEST_DIGEST) -> None:
    """同一受理身份始终携带完整操作引用、原请求摘要和组织上下文。"""
    await SessionOperationOrigin(store, session).bind(_OPERATION_REF, digest)


@pytest.mark.parametrize("change", ["logout", "revoke-all", "password", "expiry"])
@pytest.mark.parametrize("replay", [False, True], ids=["first-bind", "replay"])
async def test_origin_binding_rechecks_session_inside_its_write_transaction(
    signed_session: tuple[AccountStore, list[float], str, AccountSession],
    competing_account_store: AccountStore,
    monkeypatch: pytest.MonkeyPatch,
    change: str,
    replay: bool,
) -> None:
    """撤销或过期先于写事务时，首次绑定和重复受理都不得使用事务外已失效的检查结果。"""
    store, now, _, session = signed_session
    if replay:
        (await _bind(store, session))
    other = competing_account_store

    async def revoke_before_write_lock() -> None:
        if change == "logout":
            (await other.revoke(session.session_ref))
        elif change == "revoke-all":
            (await other.revoke(session.session_ref, all_sessions=True))
        elif change == "password":
            (await other.replace_password("unused-new-password-hash", account_ref="fixture-account"))
        else:
            now[0] = session.idle_expires_at

    reached = _at_transaction_boundary(monkeypatch, "SECURITY LOCK", revoke_before_write_lock)
    with pytest.raises(AccountError, match="^login_required$"):
        (await _bind(store, session))
    assert reached == ["SECURITY LOCK"]
    async with store.database.transaction() as db:
        assert (await _values(db, "SELECT COUNT(*) FROM operation_origin"))[0] == int(replay)


@pytest.mark.parametrize("field", ["account_ref", "revision"])
async def test_origin_binding_rejects_changed_session_identity(
    signed_session: tuple[AccountStore, list[float], str, AccountSession],
    field: str,
) -> None:
    """会话存在不等于调用方携带的账户与修订号仍匹配；拒绝后不能残留来源行。"""
    from dataclasses import replace

    store, _, _, session = signed_session
    altered = (
        replace(session, account_ref="different-account")
        if field == "account_ref"
        else replace(
            session,
            credential_revision=session.credential_revision + 1,
        )
    )
    with pytest.raises(AccountError, match="^session_context_changed$"):
        (await _bind(store, altered))
    async with store.database.transaction() as db:
        assert (await _values(db, "SELECT COUNT(*) FROM operation_origin"))[0] == 0


async def test_origin_binding_owns_one_transaction_until_identity_is_recorded(
    signed_session: tuple[AccountStore, list[float], str, AccountSession],
    competing_account_store: AccountStore,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """来源落库前共享安全锁仍归同一事务，竞争撤权不能穿过验证与插入之间。"""
    store, _, _, session = signed_session
    reached = _at_transaction_boundary(
        monkeypatch, "INSERT INTO OPERATION_ORIGIN", lambda: _assert_security_fenced(competing_account_store)
    )
    await _bind(store, session)
    assert reached == ["INSERT INTO OPERATION_ORIGIN"]


@pytest.mark.parametrize("revocation", ["logout", "password"])
async def test_recorded_origin_survives_later_browser_revocation(
    signed_session: tuple[AccountStore, list[float], str, AccountSession],
    revocation: str,
) -> None:
    """来源已绑定后不随浏览器退出删除；后台仍通过实际原请求摘要读取原操作者。"""
    from business_workbench.accounts import AccountOperationReader

    store, _, _, session = signed_session
    (await _bind(store, session))
    (await _bind(store, session))
    # 未受理候选可追加，但原关联不覆盖；不同组织仍须拒绝。
    (await _bind(store, session, digest=b"x" * 32))
    with pytest.raises(AccountError, match="^operation_origin_invalid$"):
        (
            await store.bind_operation_origin(
                operation_ref=_OPERATION_REF,
                request_digest=b"x" * 32,
                session=session,
                organization_context_ref="another-org",
                scope_refs=workbench_scope_refs(),
            )
        )
    if revocation == "logout":
        (await store.revoke(session.session_ref))
    else:
        (await store.replace_password("unused-new-hash", account_ref="fixture-account"))
    reader = AccountOperationReader(store.database, clock=store.clock)
    actor = await reader.read_operation_actor(operation_ref=_OPERATION_REF, request_digest=_REQUEST_DIGEST)
    assert actor.account_ref == session.account_ref
    (await reader.require_operation_actor(actor))
    with pytest.raises(AccountError, match="^operation_origin_unavailable$"):
        (await reader.read_operation_actor(operation_ref=_OPERATION_REF, request_digest=b"z" * 32))


async def test_failed_origin_insert_rolls_back_without_poisoning_next_transaction(
    signed_session: tuple[AccountStore, list[float], str, AccountSession],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """实际 PostgreSQL 语句失败使来源事务回滚，连接归还后下一次绑定可成功。"""
    store, _, _, session = signed_session
    with monkeypatch.context() as patch:
        reject_statement(patch, "INSERT INTO OPERATION_ORIGIN")
        with pytest.raises(PostgresUnavailableError) as failure:
            await _bind(store, session)
        assert failure.value.sqlstate == "22012"
    async with store.database.transaction() as tx:
        assert await _values(tx, "SELECT COUNT(*) FROM operation_origin") == (0,)
    await _bind(store, session)
    async with store.database.transaction() as tx:
        assert await _values(tx, "SELECT COUNT(*) FROM operation_origin") == (1,)


async def _invalidate_requester(store: AccountStore, now: list[float], session: AccountSession, change: str) -> None:
    """在独立连接中执行真实撤销或推进可控时钟，不伪造会话查询结果。"""
    other = AccountStore(store.database, clock=store.clock)
    if change == "logout":
        (await other.revoke(session.session_ref))
    elif change == "revoke-all":
        (await other.revoke(session.session_ref, all_sessions=True))
    elif change == "password-reset":
        (await other.replace_password("local-reset-password-hash", account_ref="fixture-account"))
    else:
        now[0] = session.idle_expires_at if change == "idle" else session.expires_at


@pytest.mark.parametrize("phase", ["verify", "hash", "write-entry"])
@pytest.mark.parametrize("change", ["logout", "revoke-all", "idle", "absolute", "password-reset"])
async def test_password_change_rechecks_requester_after_expensive_work(
    signed_session: tuple[AccountStore, list[float], str, AccountSession],
    competing_account_store: AccountStore,
    monkeypatch: pytest.MonkeyPatch,
    phase: str,
    change: str,
) -> None:
    """原密码验证通过不等于最终写入仍获授权；散列和写锁等待期间的失效不能修改密码。"""

    from business_workbench import accounts

    store, now, _, session = signed_session
    reached: list[str] = []

    loop = asyncio.get_running_loop()

    async def invalidate_async() -> None:
        await _invalidate_requester(competing_account_store, now, session, change)
        reached.append(change)

    def invalidate() -> None:
        asyncio.run_coroutine_threadsafe(invalidate_async(), loop).result(timeout=5)

    def verify(_password: str, encoded: str) -> bool:
        assert encoded == "unused-password-hash"
        if phase == "verify":
            invalidate()
        return True

    def hash_new(_password: str) -> str:
        if phase == "hash":
            invalidate()
        elif phase == "write-entry":
            _at_transaction_boundary(monkeypatch, "SECURITY LOCK", invalidate_async)
        return "replacement-password-hash"

    monkeypatch.setattr(accounts, "verify_password", verify)
    monkeypatch.setattr(accounts, "hash_password", hash_new)
    with pytest.raises(AccountError) as failure:
        (await accounts.AccountService(store).change_password(session, "old", "new password long enough"))
    assert failure.value.reason == "login_required"
    assert reached == [change]
    async with store.database.transaction() as db:
        expected = ("local-reset-password-hash", 2) if change == "password-reset" else ("unused-password-hash", 1)
        assert (await _values(db, "SELECT password_hash,credential_revision FROM account")) == expected


@pytest.mark.parametrize("change", ["missing", "logout", "idle", "absolute", "password-reset"])
async def test_revoke_all_requires_a_current_requester_and_preserves_other_sessions(
    signed_session: tuple[AccountStore, list[float], str, AccountSession],
    change: str,
) -> None:
    """全局撤销不是幂等单会话退出；旧请求不能撤销其他窗口或重新登录后的新会话。"""
    store, now, _, session = signed_session
    requester = session.session_ref
    if change == "password-reset":
        (await store.replace_password("local-reset-password-hash", account_ref="fixture-account"))
        _, survivor = await store.issue_session("fixture-account", 2, 1)
    else:
        _, survivor = await store.issue_session("fixture-account", 1, 1)
        if change == "missing":
            requester = "missing-session"
        elif change == "logout":
            (await store.revoke(requester))
        else:
            async with store.database.transaction() as db:
                if change == "idle":
                    (
                        await db.execute(
                            "UPDATE session SET used_at=%s WHERE session_ref=%s",
                            (timestamp_microseconds(now[0] - SESSION_IDLE_SECONDS), requester),
                        )
                    )
                else:
                    (
                        await db.execute(
                            "UPDATE session SET expires_at=%s WHERE session_ref=%s",
                            (timestamp_microseconds(now[0]), requester),
                        )
                    )
    with pytest.raises(AccountError, match="^login_required$"):
        (await store.revoke(requester, all_sessions=True))
    assert (await store.read_session(ref=survivor.session_ref)).account_ref == session.account_ref


@pytest.mark.parametrize("field", ["account_ref", "authorization_space_ref"])
async def test_password_candidate_is_bound_to_the_supplied_account_context(
    signed_session: tuple[AccountStore, list[float], str, AccountSession],
    field: str,
) -> None:
    """引用存在不代替原账户上下文匹配；候选读取与写入使用同一主体核对。"""
    from dataclasses import replace

    store, _, _, session = signed_session
    altered = (
        replace(session, account_ref="other-context")
        if field == "account_ref"
        else replace(session, authorization_space_ref="other-context")
    )
    with pytest.raises(AccountError, match="^session_context_changed$"):
        (await store.password_candidate(altered))


async def test_single_logout_remains_idempotent_and_scoped(
    signed_session: tuple[AccountStore, list[float], str, AccountSession],
) -> None:
    """单会话退出可重复清理旧引用，不要求失效 Cookie 重新获得授权，也不影响其他窗口。"""
    store, _, _, session = signed_session
    _, survivor = await store.issue_session("fixture-account", 1, 1)
    (await store.revoke(session.session_ref))
    (await store.revoke(session.session_ref))
    (await store.revoke("missing-session"))
    assert (await store.read_session(ref=survivor.session_ref)).account_ref == session.account_ref


async def test_live_revoke_all_preserves_recorded_background_origin(
    signed_session: tuple[AccountStore, list[float], str, AccountSession],
) -> None:
    """有效请求仍能撤销全部浏览器会话；已经绑定的后台来源不受影响。"""
    store, _, _, session = signed_session
    (await _bind(store, session))
    (await store.issue_session("fixture-account", 1, 1))
    (await store.revoke(session.session_ref, all_sessions=True))
    async with store.database.transaction() as db:
        assert (await _values(db, "SELECT COUNT(*) FROM session"))[0] == 0
    assert (
        await store.read_operation_actor(
            operation_ref=_OPERATION_REF,
            request_digest=_REQUEST_DIGEST,
        )
    ).account_ref == session.account_ref


@pytest.mark.parametrize("operation", ["password", "revoke-all"])
async def test_authorized_account_mutations_keep_writer_ownership(
    signed_session: tuple[AccountStore, list[float], str, AccountSession],
    competing_account_store: AccountStore,
    monkeypatch: pytest.MonkeyPatch,
    operation: str,
) -> None:
    """授权核对后至首条修改仍持有排他安全锁，竞争撤销不能改变判断所依据的身份。"""
    store, _, _, session = signed_session
    prefix = "UPDATE ACCOUNT SET" if operation == "password" else "DELETE FROM SESSION"
    reached = _at_transaction_boundary(monkeypatch, prefix, lambda: _assert_security_fenced(competing_account_store))
    if operation == "password":
        await store.replace_password(
            "replacement-password-hash", expected_session=session, account_ref="fixture-account"
        )
    else:
        await store.revoke(session.session_ref, all_sessions=True)
    assert reached == [prefix]


@pytest.mark.parametrize("operation", ["password", "revoke-all"])
async def test_failed_account_mutation_rolls_back_and_releases_transaction(
    signed_session: tuple[AccountStore, list[float], str, AccountSession],
    operation: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """会话删除处的真实 SQL 错误使密码、撤销标记、预算及会话一起回滚。"""
    store, _, _, session = signed_session
    async with store.database.transaction() as tx:
        before_account = await _values(tx, "SELECT password_hash,credential_revision FROM account")
        before_budget = await _values(tx, "SELECT window_at,attempts FROM login_budget")

    async def mutate() -> None:
        if operation == "password":
            await store.replace_password(
                "replacement-password-hash", expected_session=session, account_ref="fixture-account"
            )
        else:
            await store.revoke(session.session_ref, all_sessions=True)

    with monkeypatch.context() as patch:
        reject_statement(patch, "DELETE FROM SESSION")
        with pytest.raises(PostgresUnavailableError) as failure:
            await mutate()
        assert failure.value.sqlstate == "22012"
    assert await store.read_session(ref=session.session_ref) == session
    async with store.database.transaction() as tx:
        assert await _values(tx, "SELECT password_hash,credential_revision FROM account") == before_account
        assert await _values(tx, "SELECT window_at,attempts FROM login_budget") == before_budget
        assert await _values(tx, "SELECT COUNT(*) FROM session_revocation") == (0,)
    await mutate()
    async with store.database.transaction() as tx:
        assert await _values(tx, "SELECT COUNT(*) FROM session") == (0,)


@pytest.mark.parametrize("field", ["account_ref", "authorization_space_ref", "revision"])
async def test_password_write_rejects_mismatched_session_context(
    signed_session: tuple[AccountStore, list[float], str, AccountSession],
    field: str,
) -> None:
    """最终写入口直接核对全部主体字段，不能依赖之前候选读取已经核对过。"""
    from dataclasses import replace

    store, _, _, session = signed_session
    if field == "revision":
        altered = replace(session, credential_revision=session.credential_revision + 1)
    elif field == "account_ref":
        altered = replace(session, account_ref="other-context")
    else:
        altered = replace(session, authorization_space_ref="other-context")
    with pytest.raises(AccountError, match="^session_context_changed$"):
        (
            await store.replace_password(
                "rejected-password-hash", expected_session=altered, account_ref="fixture-account"
            )
        )
    assert (await store.read_session(ref=session.session_ref)) == session
    async with store.database.transaction() as db:
        assert (await _values(db, "SELECT password_hash,credential_revision FROM account")) == (
            "unused-password-hash",
            1,
        )


async def test_password_service_success_preserves_background_identity_and_allows_local_reset(
    signed_session: tuple[AccountStore, list[float], str, AccountSession],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """网页改密成功仍清空全部会话与预算；本机救援不依赖旧会话，账户和后台来源保持不变。"""

    from business_workbench import accounts

    store, _, _, session = signed_session
    (await _bind(store, session))
    (await store.issue_session("fixture-account", 1, 1))
    monkeypatch.setattr(accounts, "verify_password", lambda value, encoded: encoded == "unused-password-hash")
    monkeypatch.setattr(accounts, "hash_password", lambda value: "replacement-password-hash")
    (await accounts.AccountService(store).change_password(session, "old", "new password long enough"))
    async with store.database.transaction() as db:
        assert (await _values(db, "SELECT password_hash,credential_revision FROM account")) == (
            "replacement-password-hash",
            2,
        )
        assert (await _values(db, "SELECT COUNT(*) FROM session"))[0] == 0
        assert (await _values(db, "SELECT login_attempts FROM account"))[0] == 0
    (await store.replace_password("local-recovery-password-hash", account_ref="fixture-account"))
    async with store.database.transaction() as db:
        assert (await _values(db, "SELECT credential_revision,authorization_space_ref FROM account")) == (
            3,
            session.authorization_space_ref,
        )
    assert (
        await store.read_operation_actor(
            operation_ref=_OPERATION_REF,
            request_digest=_REQUEST_DIGEST,
        )
    ).account_ref == session.account_ref


async def test_password_attempt_reserves_budget_with_its_subject_in_one_transaction(
    signed_session: tuple[AccountStore, list[float], str, AccountSession],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """密码计算前提交唯一预算事务并归还池连接，昂贵验证不占用数据库事务。"""
    from business_workbench import accounts

    store, _, _, session = signed_session
    original = store.database.transaction
    closed: list[list[bool]] = []

    @asynccontextmanager
    async def transaction() -> AsyncIterator[PostgresTransaction]:
        state = [False]
        async with original() as tx:
            closed.append(state)
            yield tx
        state[0] = True

    def reject_password(_password: str, encoded: str) -> bool:
        assert encoded == "unused-password-hash"
        assert closed == [[True]]
        return False

    with monkeypatch.context() as patch:
        patch.setattr(store.database, "transaction", transaction)
        patch.setattr(accounts, "verify_password", reject_password)
        with pytest.raises(AccountError, match="^login_failed$"):
            await accounts.AccountService(store).change_password(session, "wrong", "new password long enough")
    assert closed == [[True]]
    async with store.database.transaction() as tx:
        assert await _values(tx, "SELECT login_attempts FROM account") == (1,)


async def test_login_and_password_change_share_the_same_attempt_budget(
    signed_session: tuple[AccountStore, list[float], str, AccountSession],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """两种入口交替消耗同一个固定窗口，不能因移除登录用例依赖而得到额外尝试。"""

    from business_workbench import accounts

    store, now, _, session = signed_session
    monkeypatch.setattr(accounts, "verify_password", lambda value, encoded: False)
    service = accounts.AccountService(store)
    for index in range(5):
        with pytest.raises(AccountError, match="^login_failed$"):
            if index % 2:
                (await service.change_password(session, "wrong", "new password long enough"))
            else:
                (await service.login("fixture-admin", "wrong"))
    with pytest.raises(AccountError, match="^login_rate_limited$"):
        (await service.change_password(session, "wrong", "new password long enough"))
    now[0] += 60
    with pytest.raises(AccountError, match="^login_failed$"):
        (await service.change_password(session, "wrong", "new password long enough"))
    async with store.database.transaction() as db:
        assert (await _values(db, "SELECT window_at,attempts FROM login_budget")) == (timestamp_microseconds(now[0]), 1)


async def _assert_security_fenced(store: AccountStore) -> None:
    """独立 PostgreSQL 事务在当前业务事务提交前无法取得撤权排他锁。"""
    async with store.database.transaction() as tx:
        await tx.execute("SET LOCAL lock_timeout = '25ms'")
        with pytest.raises(PostgresUnavailableError) as failure:
            await tx.lock("wb_identity", "security")
        assert failure.value.sqlstate == "55P03"
