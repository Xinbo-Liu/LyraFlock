"""受控时钟覆盖回收事务的身份、期限、恢复幂等和清理竞争，不真实等待七天。"""

from collections.abc import AsyncIterator
from datetime import timedelta

import pytest

from agent_contracts.runtime.execution_dispatch import ExternalCallDispatch, ExternalCallKind
from app.application.conversation.commands import UuidReferenceFactory
from app.application.conversation.errors import ConversationServiceError
from app.application.conversation.memory_store import InMemoryConversationStore
from app.application.conversation.recycle_contracts import ConversationRecycleConflict
from app.application.conversation.service import ConversationService
from app.infrastructure.async_io import InlineBlockingIoRunner
from app.infrastructure.conversation_store.store import PostgresConversationStore
from app.infrastructure.memory_store_adapters import AsyncConversationStoreAdapter
from app.infrastructure.postgres import PostgresDatabase
from app.schemas.window import ConversationCreateRequest
from tests.identity_access_test_support import build_test_workbench_context
from tests.integration.tasks.support import _NOW


@pytest.fixture(params=(False, pytest.param(True, marks=(pytest.mark.integration, pytest.mark.requires_postgres))))
def recycle_database(request: pytest.FixtureRequest) -> PostgresDatabase | None:
    """纯内存维度无 PostgreSQL 依赖，持久维度只使用显式候选。"""
    if not request.param:
        return None
    pool = request.getfixturevalue("postgres_core_database")
    assert isinstance(pool, PostgresDatabase)
    return pool


@pytest.fixture
async def backend(
    recycle_database: PostgresDatabase | None, anyio_backend: str
) -> AsyncIterator[PostgresConversationStore | InMemoryConversationStore]:
    """生命周期与本例同环，生产仓储不经过线程 adapter。"""
    if recycle_database is None:
        yield InMemoryConversationStore()
        return
    await recycle_database.astart()
    try:
        store = PostgresConversationStore(
            recycle_database, storage_generation=recycle_database.profile.storage_generation
        )
        await store.astart()
        yield store
    finally:
        await recycle_database.aclose()


@pytest.mark.anyio
async def test_recycle_expiry_isolation_and_repeated_restore(
    backend: PostgresConversationStore | InMemoryConversationStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    """满七天不可恢复；另一个账户不能读、恢复或永久删除；正常恢复不追加审计。"""
    clock = [_NOW]
    monkeypatch.setattr("app.application.conversation.commands.now_utc", lambda: clock[0])
    monkeypatch.setattr("app.application.conversation.recycle.now_utc", lambda: clock[0])
    store = (
        backend
        if isinstance(backend, PostgresConversationStore)
        else AsyncConversationStoreAdapter(backend, InlineBlockingIoRunner())
    )
    service = ConversationService(store, UuidReferenceFactory())
    owner, stranger = build_test_workbench_context("A" * 22), build_test_workbench_context("B" * 22)
    first = (await service.create_conversation(ConversationCreateRequest(), trusted_context=owner)).conversation_id
    second = (await service.create_conversation(ConversationCreateRequest(), trusted_context=owner)).conversation_id
    await service.delete_conversation(first, trusted_context=owner)
    await service.delete_conversation(second, trusted_context=owner)
    page = await service.recycle.list(owner, 1)
    assert len(page.items) == 1 and page.next_before_conversation_id
    other = await service.recycle.list(owner, 1, page.next_before_conversation_id)
    assert other.items[0].conversation_id != page.items[0].conversation_id
    assert not (await service.recycle.list(stranger)).items
    for action in (service.recycle.restore, service.recycle.purge):
        with pytest.raises(ConversationServiceError):
            await action(stranger, first)
    clock[0] += timedelta(days=7) - timedelta(microseconds=1)
    await service.recycle.restore(owner, first)
    await service.recycle.restore(owner, first)
    clock[0] += timedelta(microseconds=1)
    with pytest.raises(ConversationServiceError):
        await service.recycle.restore(owner, second)
    assert not (await service.recycle.list(owner)).items
    if isinstance(backend, PostgresConversationStore):
        async with backend.database.transaction(read_only=True) as connection:
            row = await connection.fetch_one(
                "SELECT COUNT(*) AS count FROM business_audit_events WHERE event_type='conversation_restored'"
            )
            assert row is not None and row["count"] == 1
        # 恢复先提交，随后同一截止时刻的到期清理只能清除另一条。
        assert (await backend.run_storage_maintenance(current_time=clock[0])).purged_conversations == 1
        assert await backend.get_conversation(
            authorization_space_ref=owner.authorization_space_ref, conversation_id=first
        )
        await PostgresConversationStore(
            backend.database, storage_generation=backend.database.profile.storage_generation
        ).astart()
    await service.delete_conversation(first, trusted_context=owner)
    await service.recycle.purge(owner, first)
    with pytest.raises(ConversationServiceError):
        await service.recycle.restore(owner, first)


@pytest.mark.anyio
async def test_unsettled_dispatch_blocks_permanent_and_expired_cleanup(
    backend: PostgresConversationStore | InMemoryConversationStore,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """真实幂等预占与派发仍待结算时，手动删除和过期维护都保留原记录。"""
    monkeypatch.setattr("app.application.conversation.commands.now_utc", lambda: _NOW)
    monkeypatch.setattr("app.application.conversation.recycle.now_utc", lambda: _NOW)
    monkeypatch.setattr("app.application.conversation.memory_store.now_utc", lambda: _NOW)
    monkeypatch.setattr("app.infrastructure.conversation_store.idempotency.now_utc", lambda: _NOW)

    store = (
        backend
        if isinstance(backend, PostgresConversationStore)
        else AsyncConversationStoreAdapter(backend, InlineBlockingIoRunner())
    )
    service = ConversationService(store, UuidReferenceFactory())
    owner = build_test_workbench_context("A" * 22)
    reference = (await service.create_conversation(ConversationCreateRequest(), trusted_context=owner)).conversation_id
    inputs = dict(
        authorization_space_ref=owner.authorization_space_ref,
        conversation_id=reference,
        operation="message_send",
        idempotency_key_ref="key_pending",
        request_hash="a" * 64,
        execution_ref="execution_pending",
    )
    await store.reserve_message_idempotency(**inputs, retention_seconds=604800, in_progress_ttl_seconds=180)
    await store.register_message_dispatch(
        **inputs, dispatch=ExternalCallDispatch(ExternalCallKind.MODEL, "invocation_pending", "b" * 64)
    )
    await service.delete_conversation(reference, trusted_context=owner)
    with pytest.raises(ConversationRecycleConflict, match="settlement_pending"):
        await service.recycle.purge(owner, reference)
    if isinstance(backend, PostgresConversationStore):
        assert (await backend.run_storage_maintenance(current_time=_NOW + timedelta(days=8))).purged_conversations == 0
        async with backend.database.transaction(read_only=True) as connection:
            row = await connection.fetch_one("SELECT status FROM message_idempotency_records")
            assert row is not None and row["status"] == "unknown"
        with pytest.raises(ConversationRecycleConflict, match="settlement_pending"):
            await service.recycle.purge(owner, reference)
