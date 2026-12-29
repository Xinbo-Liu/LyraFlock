"""PostgreSQL 容量门禁与生命周期清理；物理重写和 WAL 退休由独立维护身份完成。"""

from contextlib import nullcontext
from datetime import datetime, timedelta

from app.application.conversation.errors import conversation_limit_reached_error, storage_capacity_exceeded_error
from app.infrastructure.conversation_store.json_codec import dump_datetime, load_datetime
from app.infrastructure.conversation_store.maintenance_sql import (
    conversation_record_counts,
    delete_expired_governance_state,
    delete_expired_message_idempotency,
)
from app.infrastructure.conversation_store.recycle import UNSETTLED_CONVERSATION_SQL, purge_conversation_records
from app.infrastructure.conversation_store.runtime_host import ConversationStoreRuntimeHost
from app.infrastructure.postgres import PostgresTransaction
from app.infrastructure.storage.governance import (
    StorageCapacityLevel,
    StorageCapacitySnapshot,
    StorageMaintenanceReport,
)
from app.infrastructure.task_locks import lock_conversation, lock_knowledge_projection
from app.infrastructure.task_store.lifecycle import purge_expired_tasks
from app.schemas.common import now_utc


class ConversationMaintenanceMixin(ConversationStoreRuntimeHost):
    """每批独立提交；在线删除仅完成逻辑清理，不宣称磁盘或备份已擦除。"""

    async def inspect_storage_capacity(self) -> StorageCapacitySnapshot:
        """读取数据库大小和受限维护角色提供的宿主卷采样。"""
        async with self._connect() as connection:
            return await self._capacity_monitor.inspect(connection)

    async def run_storage_maintenance(self, *, current_time: datetime | None = None) -> StorageMaintenanceReport:
        """按保留期清理记录，跳过存在待结算派发的会话。

        会话候选按策略分批，关联数据在同一事务中清理；独立处理的幂等、审计和任务候选各有数量限制。
        到期的限流事件与租约按时间条件清理，不设记录数额度。
        """
        active_time = current_time or now_utc()
        cutoff = active_time - timedelta(seconds=self._governance_policy.deleted_retention_seconds)
        conversations = tasks = audits = governance = batches = 0
        for _ in range(self._governance_policy.maintenance_max_batches):
            async with (
                (
                    self._deletion_journal.checkpoint(active_time) if self._deletion_journal else nullcontext()
                ) as checkpoint,
                self._connect() as connection,
            ):
                await lock_knowledge_projection(connection, shared=True)
                rows = await connection.fetch_all(
                    (
                        "SELECT authorization_space_ref,conversation_id FROM conversations c WHERE "
                        "deleted_at<=%s AND NOT "
                        f"{UNSETTLED_CONVERSATION_SQL}"
                        " ORDER BY deleted_at,authorization_space_ref,conversation_id LIMIT %s"
                    ),
                    (dump_datetime(cutoff), self._governance_policy.maintenance_batch_size),
                )
                if not rows:
                    break
                for row in sorted(rows, key=lambda item: (item["authorization_space_ref"], item["conversation_id"])):
                    owner, reference = row["authorization_space_ref"], row["conversation_id"]
                    await lock_conversation(connection, owner, reference)
                    eligible = await connection.fetch_one(
                        (
                            "SELECT deleted_at FROM conversations c WHERE authorization_space_ref=%s "
                            "AND conversation_id=%s AND deleted_at<=%s AND NOT "
                            f"{UNSETTLED_CONVERSATION_SQL}"
                        ),
                        (owner, reference, dump_datetime(cutoff)),
                    )
                    if eligible is None:
                        continue
                    if checkpoint is not None:
                        await checkpoint.record_purge(
                            owner,
                            reference,
                            load_datetime(eligible["deleted_at"], field_name="conversations.deleted_at"),
                        )
                    deleted, removed_audits, removed_governance, removed_tasks = await purge_conversation_records(
                        connection, owner, reference, observed_at=active_time
                    )
                    conversations += deleted
                    audits += removed_audits
                    governance += removed_governance
                    tasks += removed_tasks
                batches += 1
        limit = self._governance_policy.maintenance_batch_size * self._governance_policy.maintenance_max_batches
        async with self._connect() as connection:
            await lock_knowledge_projection(connection, shared=True)
            governance += await delete_expired_governance_state(connection, active_time)
            stale = await connection.execute(
                (
                    "WITH candidates AS (SELECT authorization_space_ref,conversation_id,operation"
                    ",idempotency_key_ref FROM message_idempotency_records WHERE "
                    "status='in_progress' AND expires_at<=%s ORDER BY expires_at LIMIT %s FOR "
                    "UPDATE SKIP LOCKED) UPDATE message_idempotency_records i SET status=CASE "
                    "WHEN dispatches_json IS NOT NULL THEN 'unknown' ELSE 'failed' "
                    "END,updated_at=GREATEST(created_at,updated_at,COALESCE(heartbeat_at,updated_"
                    "at),%s) FROM candidates c WHERE "
                    "(i.authorization_space_ref,i.conversation_id,i.operation,i.idempotency_key_r"
                    "ef)=(c.authorization_space_ref,c.conversation_id,c.operation,c.idempotency_k"
                    "ey_ref)"
                ),
                (dump_datetime(active_time), limit, dump_datetime(active_time)),
            )
            idempotency = await delete_expired_message_idempotency(
                connection, self._governance_policy.idempotency_retention_seconds, current_time=active_time, limit=limit
            )
            audits += await connection.execute(
                (
                    "DELETE FROM business_audit_events WHERE audit_ref IN (SELECT a.audit_ref "
                    "FROM business_audit_events a LEFT JOIN conversations c ON "
                    "c.audit_ref=a.audit_ref WHERE a.retention_expires_at<=%s AND c.audit_ref IS "
                    "NULL ORDER BY a.retention_expires_at,a.audit_ref LIMIT %s)"
                ),
                (dump_datetime(active_time), limit),
            )
            await connection.execute(
                "DELETE FROM conversation_attachments WHERE attachment_ref IN (SELECT attachment_ref FROM "
                "conversation_attachments WHERE expires_at<=%s ORDER BY expires_at LIMIT %s "
                "FOR UPDATE SKIP LOCKED)", (active_time, limit))
            tasks += await purge_expired_tasks(connection, cutoff=cutoff, now=active_time, limit=limit)
        return StorageMaintenanceReport(
            purged_conversations=conversations,
            purged_idempotency_records=idempotency,
            failed_stale_idempotency_records=stale,
            purged_business_audit_records=audits,
            purged_governance_records=governance,
            batches=batches,
            purged_tasks=tasks,
        )

    async def _ensure_capacity_allows_new_write(self, connection: PostgresTransaction) -> None:
        """容量不足仅拒绝新受理，已受理结果和删除维护继续完成。"""
        snapshot = await self._capacity_monitor.inspect(connection)
        if snapshot.level is StorageCapacityLevel.BLOCKED:
            raise storage_capacity_exceeded_error()

    async def _ensure_message_execution_budget(
        self, connection: PostgresTransaction, authorization_space_ref: str, conversation_id: str
    ) -> None:
        """在已锁定会话中为用户和助手各预留一条消息。"""
        count = await conversation_record_counts(connection, authorization_space_ref, conversation_id)
        if count + 2 > self._governance_policy.conversation_max_messages:
            raise conversation_limit_reached_error()

    async def _ensure_final_message_budget(
        self, connection: PostgresTransaction, authorization_space_ref: str, conversation_id: str
    ) -> None:
        """最终提交复核原消息预算，不重新套用全局容量门禁。"""
        count = await conversation_record_counts(connection, authorization_space_ref, conversation_id)
        if count + 1 > self._governance_policy.conversation_max_messages:
            raise conversation_limit_reached_error()
