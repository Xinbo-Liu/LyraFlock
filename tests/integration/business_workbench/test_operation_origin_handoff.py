"""核对本地授权候选与权威受理分属两个存储时，拒绝、响应丢失和修订重提的身份流转。"""

from __future__ import annotations

import hashlib
from pathlib import Path

import pytest

from agent_contracts.knowledge.primitives import canonical_json_bytes_v1
from app.infrastructure.postgres import PostgresDatabase
from business_workbench.accounts import AccountError, AccountOperationReader, AccountStore
from business_workbench.context import workbench_scope_refs
from business_workbench.management_identity import SessionOperationOrigin
from tests.workbench_postgres_test_support import _values

pytestmark = pytest.mark.anyio
_OPERATION = "01a07ab7-4ae4-799a-bec1-000000000703"
_SPACE = "01a07ab7-4ae4-799a-bec1-000000000704"
_ORGANIZATION = "fixture-org"


def _command(revision: int) -> bytes:
    """固定资料和操作身份，只改变操作者重新确认的访问修订；摘要覆盖完整规范请求。"""
    return canonical_json_bytes_v1(
        {
            "schema_version": 1,
            "operation_ref": _OPERATION,
            "command_type": "import_package.accept.v1",
            "space_ref": _SPACE,
            "expected_access_revision": str(revision),
            "payload": {"manifest_digest": "sha256:" + hashlib.sha256(b"immutable package").hexdigest()},
        }
    )


async def _store(database: PostgresDatabase) -> AccountStore:
    """使用真实独立账户库；不为跨库时序重复执行无关的密码散列。"""
    store = AccountStore(database, clock=lambda: 1_000_000.0)
    await store.astart()
    async with database.transaction() as db:
        await db.execute(
            "INSERT INTO account VALUES(%s,%s,'fixture-org','fixture-dept','platform_admin',1,%s,%s,1,1,0,0)",
            ("fixture-account", "fixture-admin", "fixture-space", "unused-password-hash"),
        )
    return store


class _DurableAuthority:
    """独立文件仅模拟受理端口的幂等和丢失回执，真实知识 PG 由其集成测试验证。"""

    def __init__(self, path: Path) -> None:
        self.path = path

    def accept(self, payload: bytes, *, reject: bool = False, lose_response: bool = False) -> None:
        if reject:
            raise ValueError("space_access_revision_conflict")
        if self.path.exists() and self.path.read_bytes() != payload:
            raise ValueError("request_digest_conflict")
        if not self.path.exists():
            self.path.write_bytes(payload)
        if lose_response:
            raise TimeoutError("response_lost_after_commit")

    def digest(self) -> bytes:
        if not self.path.exists():
            raise ValueError("operation_not_found")
        return hashlib.sha256(self.path.read_bytes()).digest()


@pytest.mark.parametrize("winner", ["first", "reconfirmed"])
@pytest.mark.parametrize("lose_response", [False, True], ids=["acknowledged", "response-lost"])
async def test_only_the_authoritative_digest_selects_the_origin(
    tmp_path: Path,
    workbench_identity_database: PostgresDatabase,
    winner: str,
    lose_response: bool,
) -> None:
    """本地候选可先于受理存在；重提不能覆盖任何候选，后台必须以权威受理摘要选中原身份。"""
    store = await _store(workbench_identity_database)
    _, actor = await store.issue_session("fixture-account", 1, 1)
    authority = _DurableAuthority(tmp_path / "authority.json")
    first, reconfirmed = _command(1), _command(2)

    origin = SessionOperationOrigin(store, actor)

    async def bind(payload: bytes) -> None:
        await origin.bind(_OPERATION, hashlib.sha256(payload).digest())

    def accept(payload: bytes) -> None:
        if lose_response:
            with pytest.raises(TimeoutError):
                authority.accept(payload, lose_response=True)
        else:
            authority.accept(payload)

    await bind(first)
    with pytest.raises(ValueError, match="operation_not_found"):
        authority.digest()
    if winner == "reconfirmed":
        with pytest.raises(ValueError, match="space_access_revision_conflict"):
            authority.accept(first, reject=True)
    else:
        accept(first)
    await bind(reconfirmed)
    if winner == "reconfirmed":
        accept(reconfirmed)
    else:
        with pytest.raises(ValueError, match="request_digest_conflict"):
            authority.accept(reconfirmed)
    # 回放任一候选不改其时间或已受理身份；退出后后台独立读者仍据权威摘要读取。
    async with store.database.transaction() as db:
        before = await db.fetch_all("SELECT * FROM operation_origin ORDER BY request_digest")
    await bind(first)
    await bind(reconfirmed)
    await store.revoke(actor.session_ref)
    reader = AccountOperationReader(store.database)
    assert (
        await reader.read_operation_actor(
            operation_ref=_OPERATION,
            request_digest=authority.digest(),
        )
    ).account_ref == actor.account_ref
    async with store.database.transaction() as db:
        after = await db.fetch_all("SELECT * FROM operation_origin ORDER BY request_digest")
    assert before == after and len(after) == 2


async def test_late_candidate_cannot_replace_the_winning_binding(
    tmp_path: Path, workbench_identity_database: PostgresDatabase,
) -> None:
    """两份已登记候选具有不同的权限上限，后台按控制库受理的摘要取回对应权限。"""
    store = await _store(workbench_identity_database)
    _, actor = await store.issue_session("fixture-account", 1, 1)
    scopes = (workbench_scope_refs(), workbench_scope_refs(actor.role))
    assert scopes[0] < scopes[1]
    for revision, scope_refs in enumerate(scopes, 1):
        await store.bind_operation_origin(
            operation_ref=_OPERATION, request_digest=hashlib.sha256(_command(revision)).digest(),
            session=actor, organization_context_ref=_ORGANIZATION, scope_refs=scope_refs,
        )
    reader = AccountOperationReader(store.database)
    for revision, scope_refs in enumerate(scopes, 1):
        authority = _DurableAuthority(tmp_path / f"authority-{revision}.json")
        authority.accept(_command(revision))
        with pytest.raises(ValueError, match="request_digest_conflict"):
            authority.accept(_command(3 - revision))
        selected = await reader.read_operation_actor(operation_ref=_OPERATION, request_digest=authority.digest())
        assert (selected.account_ref, selected.scope_refs) == (actor.account_ref, scope_refs)
    with pytest.raises(AccountError, match="operation_origin_unavailable"):
        await reader.read_operation_actor(
            operation_ref=_OPERATION, request_digest=hashlib.sha256(_command(3)).digest()
        )


async def test_other_organization_cannot_attach_a_candidate(
    workbench_identity_database: PostgresDatabase
) -> None:
    """候选重提不是跨主体覆盖；同一操作的组织绑定仍唯一，拒绝不留行。"""
    store = await _store(workbench_identity_database)
    _, actor = await store.issue_session("fixture-account", 1, 1)

    async def bind(digest: bytes, organization: str) -> None:
        await store.bind_operation_origin(
            operation_ref=_OPERATION, request_digest=digest, session=actor,
            organization_context_ref=organization, scope_refs=workbench_scope_refs(),
        )

    await bind(bytes(32), _ORGANIZATION)
    for digest in (bytes(32), b"x" * 32):
        with pytest.raises(AccountError, match="operation_origin_invalid"):
            await bind(digest, "another-org")
    async with store.database.transaction() as db:
        assert (await _values(db, "SELECT COUNT(*) FROM operation_origin"))[0] == 1


async def test_append_does_not_bypass_current_session_or_change_subject(
    workbench_identity_database: PostgresDatabase
) -> None:
    """追加候选仍需要当前会话；已有候选不能授予过期或另一个账户追加权限。"""
    store = await _store(workbench_identity_database)
    _, actor = await store.issue_session("fixture-account", 1, 1)
    origin = SessionOperationOrigin(store, actor)
    await origin.bind(_OPERATION, bytes(32))
    await store.revoke(actor.session_ref)
    with pytest.raises(AccountError, match="login_required"):
        await origin.bind(_OPERATION, b"x" * 32)
    async with store.database.transaction() as db:
        await db.execute(
            "INSERT INTO account SELECT 'replacement-account','replacement-admin',organization_context_ref,"
            "department_ref,role,enabled,'replacement-space',password_hash,1,1,0,0 FROM account"
        )
    _, replacement = await store.issue_session("replacement-account", 1, 1)
    with pytest.raises(AccountError, match="operation_origin_conflict"):
        await SessionOperationOrigin(store, replacement).bind(_OPERATION, b"x" * 32)
    async with store.database.transaction() as db:
        assert (await _values(db, "SELECT COUNT(*) FROM operation_origin"))[0] == 1
