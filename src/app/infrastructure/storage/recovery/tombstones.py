"""在未开放的 PostgreSQL 恢复候选中重放当前外部删除事实。"""

from collections.abc import Sequence

from app.infrastructure.conversation_store.recycle import UNSETTLED_CONVERSATION_SQL, purge_conversation_records
from app.infrastructure.postgres import PostgresTransaction, utc_microseconds
from app.infrastructure.storage.errors import StorageBackupIntegrityError
from app.infrastructure.storage.recovery.contracts import DeletionTombstone, TombstoneReplayReport
from app.infrastructure.task_locks import lock_conversation, lock_knowledge_projection
from app.infrastructure.task_store.lifecycle import cancel_conversation_tasks


async def replay_deletion_tombstones(
    connection: PostgresTransaction, tombstones: Sequence[DeletionTombstone],
) -> TombstoneReplayReport:
    """调用方持最新账本锁和恢复事务，重放失败时整个恢复候选不能开放。

    墓碑来自独立的当前账本。调用方在提交并验证发布前持续持有外部锁，
    避免重放之后的新删除事实被恢复过程越过。
    """
    identity = await connection.fetch_one("SELECT state FROM app_ops.database_identity WHERE singleton=1 FOR UPDATE")
    if identity is None or identity["state"] not in {"unpublished", "maintenance"}:
        raise StorageBackupIntegrityError("删除重放只能用于尚未开放的恢复候选")
    await lock_knowledge_projection(connection)
    matched = changed = 0
    for tombstone in tombstones:
        found, updated = await _apply_tombstone(connection, tombstone)
        matched += found
        changed += updated
    if tombstones:
        remaining = await connection.fetch_one(
            """
            SELECT expected.purged
            FROM unnest(%s::text[], %s::text[], %s::boolean[]) AS expected(owner_ref, conversation_id, purged)
            JOIN app_core.conversations c ON c.authorization_space_ref=expected.owner_ref
                                        AND c.conversation_id=expected.conversation_id
            WHERE expected.purged OR c.deleted_at IS NULL
            LIMIT 1
            """,
            ([item.authorization_space_ref for item in tombstones], [item.conversation_id for item in tombstones],
             [item.purged for item in tombstones]),
        )
        if remaining is not None:
            if remaining["purged"]:
                raise StorageBackupIntegrityError("永久删除重放后仍有会话记录")
            raise StorageBackupIntegrityError("删除重放后仍存在可见会话")
    await connection.execute(
        "UPDATE app_core.storage_metadata SET metadata_value='1' WHERE metadata_key='tombstone_ledger_initialized'"
    )
    return TombstoneReplayReport(len(tombstones), matched, changed)


async def _apply_tombstone(connection: PostgresTransaction, tombstone: DeletionTombstone) -> tuple[int, int]:
    """复合归属键限定删除对象，复用在线取消和清理原语及其未结算副作用保护。"""
    owner, reference = tombstone.authorization_space_ref, tombstone.conversation_id
    row = await lock_conversation(connection, owner, reference)
    if row is None:
        return 0, 0
    deleted_at = utc_microseconds(tombstone.deleted_at)
    if row["created_at"] > deleted_at:
        raise StorageBackupIntegrityError("删除对象创建时间晚于已认证治理事实")
    if tombstone.purged:
        pending = await connection.fetch_one(
            f"SELECT {UNSETTLED_CONVERSATION_SQL} AS pending FROM app_core.conversations c "
            "WHERE authorization_space_ref=%s AND conversation_id=%s", (owner, reference),
        )
        if pending is None or pending["pending"]:
            raise StorageBackupIntegrityError("永久删除对象仍有未结算派发，恢复保持关闭")
    await cancel_conversation_tasks(connection, namespace=owner, conversation_id=reference, now=tombstone.deleted_at)
    changed = row["deleted_at"] is None or row["deleted_at"] > deleted_at
    if changed:
        await connection.execute(
            "UPDATE app_core.conversations SET deleted_at=%s,updated_at=GREATEST(updated_at,%s) "
            "WHERE authorization_space_ref=%s AND conversation_id=%s",
            (deleted_at, deleted_at, owner, reference),
        )
    if tombstone.purged:
        await purge_conversation_records(connection, owner, reference, observed_at=tombstone.deleted_at)
        return 1, 1
    return 1, int(changed)
