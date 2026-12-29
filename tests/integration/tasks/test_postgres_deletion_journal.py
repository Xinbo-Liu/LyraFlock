"""外部删除账本必须先于 PostgreSQL 清理提交，文件锁与数据库锁顺序固定。"""

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import datetime, timedelta

import pytest

from app.application.conversation.commands import UuidReferenceFactory
from app.application.conversation.service import ConversationService
from app.infrastructure.conversation_store.store import PostgresConversationStore
from app.infrastructure.postgres import PostgresDatabase, PostgresTransaction
from app.schemas.common import now_utc
from app.schemas.window import ConversationCreateRequest
from tests.identity_access_test_support import build_test_trusted_context
from tests.integration.tasks.row_support import require_row

pytestmark = pytest.mark.anyio


class Journal:
    """记录真实事务使用的外部端口顺序；只替代文件系统，不替代数据库。"""

    def __init__(self) -> None:
        self.active = False
        self.fail_purge = False
        self.events: list[str] = []
        self.deleted: tuple[str, str, datetime] | None = None
        self.purged: tuple[str, str, datetime] | None = None

    @asynccontextmanager
    async def checkpoint(self, now: datetime) -> AsyncIterator["Journal"]:
        """模拟互斥账本锁，跨整个数据库事务保留持锁状态。"""
        assert not self.active and now.tzinfo is not None
        self.active = True
        self.events.append("journal.enter")
        try:
            yield self
        finally:
            self.events.append("journal.exit")
            self.active = False

    async def record_delete(self, owner: str, conversation_id: str, deleted_at: datetime) -> None:
        """软删除记录与原删除时刻一并留存。"""
        assert self.active
        self.deleted = owner, conversation_id, deleted_at
        self.events.append("journal.delete")

    async def record_purge(self, owner: str, conversation_id: str, deleted_at: datetime) -> None:
        """写永久事实后模拟故障，数据库必须保持可重试且不能撤销外部事实。"""
        assert self.active and self.deleted == (owner, conversation_id, deleted_at)
        self.purged = owner, conversation_id, deleted_at
        self.events.append("journal.purge")
        if self.fail_purge:
            raise OSError("controlled_journal_failure")

    async def record_restore(self, owner: str, conversation_id: str) -> None:
        """恢复只有数据库提交成功后才可以撤销原删除事实。"""
        assert self.active and self.deleted is not None
        assert self.deleted[:2] == (owner, conversation_id)
        self.deleted = None
        self.events.append("journal.restore")


@pytest.mark.parametrize("fail_first", (False, True))
async def test_soft_delete_and_retention_persist_external_facts_before_sql(
    factory: PostgresDatabase,
    monkeypatch: pytest.MonkeyPatch,
    fail_first: bool,
) -> None:
    """软删即时写账本；每批清理先文件锁后事务，账本故障阻止清理而不丢永久事实。"""
    journal = Journal()
    store = PostgresConversationStore(
        factory, storage_generation=factory.profile.storage_generation, deletion_journal=journal
    )
    await store.astart()
    service = ConversationService(store, UuidReferenceFactory())
    trusted = build_test_trusted_context(scope_refs=("ai.conversations.create", "ai.conversations.write"))
    created = await service.create_conversation(ConversationCreateRequest(), trusted_context=trusted)
    execute = PostgresTransaction.execute
    transaction = factory.transaction

    @asynccontextmanager
    async def tracked_transaction(
        *, deadline: float | None = None, read_only: bool = False
    ) -> AsyncIterator[PostgresTransaction]:
        journal.events.append("db.begin")
        async with transaction(deadline=deadline, read_only=read_only) as connection:
            yield connection
        journal.events.append("db.commit")

    async def tracked_execute(connection: PostgresTransaction, sql: str, params: tuple[object, ...] = ()) -> int:
        normalized = " ".join(sql.split())
        if normalized.startswith("UPDATE conversations SET deleted_at ="):
            assert journal.active and journal.deleted is not None
            journal.events.append("db.delete")
        if normalized.startswith("DELETE FROM conversations"):
            assert journal.active and journal.purged is not None
            journal.events.append("db.purge")
        return await execute(connection, sql, params)

    monkeypatch.setattr(factory, "transaction", tracked_transaction)
    monkeypatch.setattr(PostgresTransaction, "execute", tracked_execute)
    await service.delete_conversation(created.conversation_id, trusted_context=trusted)
    assert journal.deleted is not None
    assert journal.events.index("journal.enter") < journal.events.index("journal.delete")
    assert journal.events.index("journal.delete") < journal.events.index("db.delete")
    assert journal.events.index("db.delete") < journal.events.index("journal.exit")
    journal.events.clear()
    at = now_utc() + timedelta(seconds=store._governance_policy.deleted_retention_seconds + 1)
    journal.fail_purge = fail_first
    if fail_first:
        with pytest.raises(OSError, match="controlled_journal_failure"):
            await store.run_storage_maintenance(current_time=at)
        assert journal.purged == journal.deleted and "db.purge" not in journal.events
        async with factory.transaction(read_only=True) as connection:
            assert (require_row(await connection.fetch_one("SELECT count(*) AS n FROM conversations")))["n"] == 1
            assert (require_row(await connection.fetch_one("SELECT count(*) AS n FROM physical_erasure_obligations")))[
                "n"
            ] == 0
        journal.fail_purge = False
        journal.events.clear()
    report = await store.run_storage_maintenance(current_time=at)
    assert report.purged_conversations == 1
    ordered = ["journal.enter", "db.begin", "journal.purge", "db.purge", "db.commit", "journal.exit"]
    assert [journal.events.index(event) for event in ordered] == sorted(
        journal.events.index(event) for event in ordered
    )
    async with factory.transaction(read_only=True) as connection:
        assert (require_row(await connection.fetch_one("SELECT count(*) AS n FROM conversations")))["n"] == 0
        obligations = await connection.fetch_all("SELECT state,scope_json FROM physical_erasure_obligations")
    assert len(obligations) == 1 and obligations[0]["state"] == "pending"
    assert created.conversation_id in obligations[0]["scope_json"]
