"""真实 PostgreSQL、认证外部账本与受控故障的回收和恢复一致性。"""

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import replace
from datetime import datetime, timedelta
from pathlib import Path

import pytest

from agent_contracts.runtime.execution_dispatch import ExternalCallDispatch, ExternalCallKind
from app.application.conversation.commands import UuidReferenceFactory
from app.application.conversation.contracts import StoredConversation
from app.application.conversation.service import ConversationService
from app.application.tasks.authorization import task_owner
from app.application.tasks.models import TaskState
from app.infrastructure.async_io import BoundedBlockingIoRunner, InlineBlockingIoRunner
from app.infrastructure.conversation_store.store import PostgresConversationStore
from app.infrastructure.postgres import PostgresDatabase, PostgresTransaction, utc_microseconds
from app.infrastructure.postgres.connection import open_installation_transaction
from app.infrastructure.storage.errors import StorageBackupConfigurationError, StorageBackupIntegrityError
from app.infrastructure.storage.recovery import load_deletion_tombstones
from app.infrastructure.storage.recovery import tombstones as tombstone_operations
from app.infrastructure.storage.recovery.contracts import DeletionTombstone, StorageLineage, TombstoneLedgerData
from app.infrastructure.storage.recovery.journal import ConversationTombstoneJournal
from app.infrastructure.storage.recovery.tombstone_ledger import write_tombstone_ledger
from app.infrastructure.storage.recovery.tombstones import replay_deletion_tombstones
from app.infrastructure.task_store.store import PostgresTaskStore
from app.schemas.window import ConversationCreateRequest
from tests.business_audit_test_support import (
    WorkbenchConversationOwner,
    build_test_creation_audit,
    build_test_deletion_audit,
)
from tests.identity_access_test_support import build_test_workbench_context
from tests.integration.tasks.support import _NOW, _run
from tests.postgres_store_fixtures import factory as factory
from tests.postgres_store_fixtures import postgres_test_deployment_kind as postgres_test_deployment_kind

pytestmark = [pytest.mark.anyio, pytest.mark.usefixtures("prevalidated_windows_private_acl")]


_OWNER = WorkbenchConversationOwner("principal_storage_boundary")


@asynccontextmanager
async def _context(
    database: PostgresDatabase, root: Path
) -> AsyncIterator[tuple[PostgresConversationStore, ConversationService, ConversationTombstoneJournal, Path, Path]]:
    """同一事件循环持有原生池；文件操作仅使用受限阻塞 IO runner。"""
    ledger, key = root / "ledger.aesgcm", root / "backup.key"
    key.write_bytes(b"t" * 32)
    key.chmod(0o600)
    write_tombstone_ledger(ledger, b"t" * 32, TombstoneLedgerData(
        _NOW, _NOW, (), database_id=database.profile.database_id,
        storage_generation=database.profile.storage_generation,
    ), replace_existing=False)
    async with BoundedBlockingIoRunner(max_workers=1, max_pending_operations=8) as io, database:
        async with database.transaction() as connection:
            await connection.execute(
                "UPDATE app_core.storage_metadata SET metadata_value='1' "
                "WHERE metadata_key='tombstone_ledger_initialized'"
            )
        journal = ConversationTombstoneJournal(database, ledger, key, io)
        backend = PostgresConversationStore(
            database, storage_generation=database.profile.storage_generation, deletion_journal=journal
        )
        await backend.astart()
        yield backend, ConversationService(backend, UuidReferenceFactory()), journal, ledger, key


def _clock(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("app.application.conversation.commands.now_utc", lambda: _NOW)
    monkeypatch.setattr("app.application.conversation.recycle.now_utc", lambda: _NOW)
    monkeypatch.setattr("app.infrastructure.conversation_store.idempotency.now_utc", lambda: _NOW)


async def _replay(admin: PostgresDatabase, ledger: Path, key: Path) -> None:
    """同一测试实例模拟未开放恢复候选，生产重放仍要求迁移身份及独占事务。"""
    async with open_installation_transaction(admin.profile) as connection:
        await connection.execute("SET LOCAL search_path=app_core,app_ops,pg_catalog")
        await connection.execute("UPDATE app_ops.database_identity SET state='maintenance' WHERE singleton=1")
        await replay_deletion_tombstones(connection, load_deletion_tombstones(ledger, key,
            database_id=admin.profile.database_id, storage_generation=admin.profile.storage_generation))
        await connection.execute("UPDATE app_ops.database_identity SET state='ready' WHERE singleton=1")


@pytest.mark.parametrize("checkpoint_before_action", (False, True))
async def test_latest_recycle_decision_is_respected_by_older_candidate(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    postgres_core_database: PostgresDatabase,
    postgres_admin_database: PostgresDatabase,
    checkpoint_before_action: bool,
) -> None:
    """外部账本在 SQL 快照之外更新，额外周期 checkpoint 不改变恢复/永久删除的裁决。"""
    _clock(monkeypatch)

    async with _context(postgres_core_database, tmp_path) as (backend, service, journal, ledger, key):
        owner = build_test_workbench_context("A" * 22)
        survivors: set[str] = set()
        for purge in (False, True):
            reference = (
                await service.create_conversation(ConversationCreateRequest(), trusted_context=owner)
            ).conversation_id
            # 保留删除之前的候选数据，只把最新决定写入独立认证账本。
            async with journal.checkpoint(_NOW) as checkpoint:
                await checkpoint.record_delete(owner.authorization_space_ref, reference, _NOW)
            if checkpoint_before_action:
                async with journal.checkpoint(_NOW):
                    pass
            async with journal.checkpoint(_NOW) as checkpoint:
                if not purge:
                    await checkpoint.record_restore(owner.authorization_space_ref, reference)
                else:
                    await checkpoint.record_purge(owner.authorization_space_ref, reference, _NOW)
            records = load_deletion_tombstones(ledger, key, database_id=backend.database.profile.database_id,
                                              storage_generation=backend.database.profile.storage_generation)
            assert [(row.conversation_id, row.purged) for row in records] == ([(reference, True)] if purge else [])
            await _replay(postgres_admin_database, ledger, key)
            if not purge:
                survivors.add(reference)
            async with backend.database.transaction(read_only=True) as connection:
                rows = await connection.fetch_all("SELECT conversation_id FROM conversations")
                assert {row["conversation_id"] for row in rows} == survivors
            page = await backend.list_conversation_trash(
                authorization_space_ref=owner.authorization_space_ref, now=_NOW, limit=20, before_conversation_id=None
            )
            assert not page.items


async def test_soft_delete_replay_cancels_claim_and_restore_does_not_restart_task(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    postgres_core_database: PostgresDatabase,
    postgres_admin_database: PostgresDatabase,
) -> None:
    """旧候选 claim 随删除事实失效；随后恢复会话也不能重新启动已取消任务。"""
    _clock(monkeypatch)

    async with _context(postgres_core_database, tmp_path) as (backend, service, journal, ledger, key):
        owner = build_test_workbench_context("A" * 22)
        reference = (
            await service.create_conversation(ConversationCreateRequest(), trusted_context=owner)
        ).conversation_id
        tasks = PostgresTaskStore(backend.database, clock=lambda: _NOW)
        queued = await tasks.admit(
            _run(owner=task_owner(owner)).model_copy(update={"metadata": {"conversation_id": reference}})
        )
        await tasks.claim(
            queued.owner,
            queued.task_ref,
            expected_revision=queued.revision,
            claim_ref="old_claim",
            now=_NOW,
            lease_expires_at=_NOW + timedelta(seconds=40),
        )
        async with journal.checkpoint(_NOW) as checkpoint:
            await checkpoint.record_delete(owner.authorization_space_ref, reference, _NOW)
        await _replay(postgres_admin_database, ledger, key)
        await service.recycle.restore(owner, reference)
        current = await tasks.get(queued.owner, queued.task_ref)
        assert current.state is TaskState.CANCELLED and current.claim_ref is None
        assert current.reason == "conversation_deleted"


async def test_purged_candidate_with_unsettled_dispatch_cannot_be_published(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    postgres_core_database: PostgresDatabase,
    postgres_admin_database: PostgresDatabase,
) -> None:
    """永久事实不能抹掉候选的未结算派发；重放失败回滚 SQL，外部事实继续保留。"""
    _clock(monkeypatch)

    async with _context(postgres_core_database, tmp_path) as (backend, service, journal, ledger, key):
        owner = build_test_workbench_context("A" * 22)
        reference = (
            await service.create_conversation(ConversationCreateRequest(), trusted_context=owner)
        ).conversation_id
        inputs = dict(
            authorization_space_ref=owner.authorization_space_ref,
            conversation_id=reference,
            operation="message_send",
            idempotency_key_ref="key_pending",
            request_hash="a" * 64,
            execution_ref="execution_pending",
        )
        await backend.reserve_message_idempotency(**inputs, retention_seconds=604800, in_progress_ttl_seconds=180)
        await backend.register_message_dispatch(
            **inputs, dispatch=ExternalCallDispatch(ExternalCallKind.MODEL, "invocation_pending", "b" * 64)
        )
        async with journal.checkpoint(_NOW) as checkpoint:
            await checkpoint.record_purge(owner.authorization_space_ref, reference, _NOW)
        with pytest.raises(StorageBackupIntegrityError, match="未结算派发"):
            await _replay(postgres_admin_database, ledger, key)
        async with backend.database.transaction(read_only=True) as connection:
            row = await connection.fetch_one("SELECT deleted_at FROM conversations")
            assert row is not None and row["deleted_at"] is None
            count = await connection.fetch_one("SELECT count(*) AS count FROM message_idempotency_records")
            assert count is not None and count["count"] == 1
        assert load_deletion_tombstones(ledger, key, database_id=backend.database.profile.database_id,
                                        storage_generation=backend.database.profile.storage_generation)[0].purged


async def test_ledger_failure_is_retryable_without_false_success_or_duplicate_audit(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    postgres_core_database: PostgresDatabase,
) -> None:
    """永久删除先留账；恢复成功提交后撤事实。重试只补齐步骤，不重复业务审计。"""
    _clock(monkeypatch)

    async with _context(postgres_core_database, tmp_path) as (backend, service, _journal, ledger, key):
        owner = build_test_workbench_context("A" * 22)

        def fail_publish(*_args: object, **_kwargs: object) -> None:
            raise StorageBackupIntegrityError("模拟账本发布失败")

        for change, event, purged in (
            (service.recycle.restore, "conversation_restored", False),
            (service.recycle.purge, "conversation_purged", True),
        ):
            reference = (
                await service.create_conversation(ConversationCreateRequest(), trusted_context=owner)
            ).conversation_id
            await service.delete_conversation(reference, trusted_context=owner)
            original = ledger.read_bytes()

            with monkeypatch.context() as fault:
                fault.setattr("app.infrastructure.storage.recovery.journal.write_tombstone_ledger", fail_publish)
                with pytest.raises(StorageBackupIntegrityError, match="发布失败"):
                    await change(owner, reference)
            assert ledger.read_bytes() == original
            await change(owner, reference)
            async with backend.database.transaction(read_only=True) as connection:
                row = await connection.fetch_one(
                    "SELECT count(*) AS count FROM business_audit_events WHERE event_type=%s", (event,)
                )
                assert row is not None and row["count"] == 1
            records = load_deletion_tombstones(ledger, key, database_id=backend.database.profile.database_id,
                                              storage_generation=backend.database.profile.storage_generation)
            assert [(row.conversation_id, row.purged) for row in records] == ([(reference, True)] if purged else [])


@pytest.fixture
async def recovery_store(
    postgres_test_databases: dict[str, PostgresDatabase], anyio_backend: str,
) -> AsyncIterator[PostgresConversationStore]:
    """为候选重放提供维护状态下的会话仓储。"""
    async with postgres_test_databases["admin"] as admin, admin.transaction() as connection:
        await connection.execute("UPDATE app_ops.database_identity SET state='maintenance' WHERE singleton=1")
    async with postgres_test_databases["core_maintenance"] as database:
        store = PostgresConversationStore(database, storage_generation=database.profile.storage_generation)
        await store.astart()
        yield store


async def _add_candidate(
    store: PostgresConversationStore, reference: str, *, deleted_at: datetime | None = None,
) -> None:
    """写入带创建审计的候选会话，按给定时刻登记已有软删除。"""
    created_at = _NOW - timedelta(days=2)
    conversation = StoredConversation(
        conversation_id=reference, authorization_space_ref=_OWNER, audit_ref=f"audit_{reference}",
        context_snapshot_ref="context_storage_boundary", context_snapshot_hash="hash_storage_boundary",
        created_at=created_at, updated_at=created_at,
    )
    await store.add_conversation(conversation, build_test_creation_audit(conversation))
    if deleted_at is not None:
        await store.mark_conversation_deleted(
            authorization_space_ref=_OWNER, conversation_id=reference, deleted_at=deleted_at,
            deletion_audit=build_test_deletion_audit(
                authorization_space_ref=_OWNER, conversation_id=reference, trace_id=f"trace_delete_{reference}",
            ),
        )


async def test_replay_preserves_earliest_delete_time(recovery_store: PostgresConversationStore) -> None:
    """同一批次区分缺失会话、不同归属及早晚两种既有软删除，保留各会话的更新时间。"""
    earlier, later = _NOW - timedelta(days=1), _NOW + timedelta(days=1)
    for reference, deleted_at in (("earlier", earlier), ("later", later), ("other_owner", None)):
        await _add_candidate(recovery_store, reference, deleted_at=deleted_at)
    entries = (
        DeletionTombstone("missing", _OWNER, _NOW), DeletionTombstone("earlier", _OWNER, _NOW),
        DeletionTombstone("later", _OWNER, _NOW),
        DeletionTombstone("other_owner", WorkbenchConversationOwner("other"), _NOW, purged=True),
    )
    async with recovery_store.database.transaction() as connection:
        report = await replay_deletion_tombstones(connection, entries)
    assert (report.ledger_count, report.matched_count, report.newly_hidden_count) == (4, 2, 1)
    async with recovery_store.database.transaction(read_only=True) as connection:
        rows = await connection.fetch_all("SELECT conversation_id,deleted_at,updated_at FROM conversations")
    assert {row["conversation_id"]: (row["deleted_at"], row["updated_at"]) for row in rows} == {
        "earlier": (utc_microseconds(earlier), utc_microseconds(earlier)),
        "later": (utc_microseconds(_NOW), utc_microseconds(later)),
        "other_owner": (None, utc_microseconds(_NOW - timedelta(days=2))),
    }


async def test_replay_verification_rejects_false_success_and_rolls_back(
    recovery_store: PostgresConversationStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    """漏隐藏和只隐藏未清除分别报错，先前已应用的删除随整批回滚。"""
    pool = recovery_store.database
    first = DeletionTombstone("applied_first", _OWNER, _NOW)
    last = DeletionTombstone("incomplete_last", _OWNER, _NOW)
    for item in (first, last):
        await _add_candidate(recovery_store, item.conversation_id)
    apply = tombstone_operations._apply_tombstone

    async def incomplete_last(
        connection: PostgresTransaction, item: DeletionTombstone,
    ) -> tuple[int, int]:
        """首条正常应用。末条软删除只回报成功，永久删除只执行隐藏。"""
        if item == first or item.purged:
            return await apply(connection, replace(item, purged=False))
        return 1, 1

    monkeypatch.setattr(tombstone_operations, "_apply_tombstone", incomplete_last)
    for purged, reason in ((False, "仍存在可见会话"), (True, "永久删除重放后仍有会话记录")):
        with pytest.raises(StorageBackupIntegrityError, match=reason):
            async with pool.transaction() as connection:
                await tombstone_operations.replay_deletion_tombstones(connection, (first, replace(last, purged=purged)))
        async with pool.transaction(read_only=True) as connection:
            rows = await connection.fetch_all("SELECT conversation_id,deleted_at FROM conversations")
            marker = await connection.fetch_one(
                "SELECT metadata_value FROM storage_metadata WHERE metadata_key='tombstone_ledger_initialized'"
            )
        assert {row["conversation_id"]: row["deleted_at"] for row in rows} == {
            first.conversation_id: None, last.conversation_id: None,
        }
        assert marker is not None and marker["metadata_value"] == "0"


async def test_journal_requires_initialized_ledger_and_preserves_identical_facts(
    factory: PostgresDatabase, postgres_admin_database: PostgresDatabase, tmp_path: Path,
) -> None:
    """运行时不补建缺失账本或登记，已认证的相同事实不重写文件。"""
    key_file = tmp_path / "backup.key"
    key = b"t" * 32
    key_file.write_bytes(key)
    key_file.chmod(0o600)
    ledger = tmp_path / "backups" / "tombstones.aesgcm"
    binding: StorageLineage = {
        "database_id": factory.profile.database_id, "storage_generation": factory.profile.storage_generation,
    }
    journal = ConversationTombstoneJournal(factory, ledger, key_file, InlineBlockingIoRunner())
    with pytest.raises((OSError, StorageBackupConfigurationError)):
        async with journal.checkpoint(_NOW):
            pytest.fail("运行时不得补建缺失账本")
    assert not ledger.exists()
    write_tombstone_ledger(
        ledger, key, TombstoneLedgerData(_NOW, _NOW, (), **binding), replace_existing=False,
    )
    before = ledger.read_bytes()
    with pytest.raises(StorageBackupIntegrityError, match="初始化标记"):
        async with journal.checkpoint(_NOW):
            pytest.fail("运行时不得补登记初始化状态")
    assert ledger.read_bytes() == before
    async with postgres_admin_database as admin, admin.transaction() as connection:
        await connection.execute(
            "UPDATE app_core.storage_metadata SET metadata_value='1' WHERE metadata_key='tombstone_ledger_initialized'"
        )
    reference = "conversation_storage_boundary"
    async with journal.checkpoint(_NOW) as checkpoint:
        await checkpoint.record_delete(_OWNER, reference, _NOW)
    before = ledger.read_bytes()
    async with journal.checkpoint(_NOW + timedelta(hours=1)) as checkpoint:
        await checkpoint.record_delete(_OWNER, reference, _NOW)
    assert ledger.read_bytes() == before
    assert load_deletion_tombstones(ledger, key_file, **binding) == (
        DeletionTombstone(reference, _OWNER, _NOW),
    )
