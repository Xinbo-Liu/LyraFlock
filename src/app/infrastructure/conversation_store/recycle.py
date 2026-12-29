"""当前会话库的回收目录、恢复和单条永久删除事务；到期清理复用相同清除原语。"""

from contextlib import nullcontext
from datetime import datetime

from app.application.business_audit import (
    BusinessAuditEventType,
    BusinessAuditRecord,
    BusinessAuditResult,
    require_business_audit_binding,
)
from app.application.conversation.errors import conversation_not_found_error
from app.application.conversation.recycle_contracts import (
    CONVERSATION_RECYCLE_RETENTION,
    ConversationRecycleConflict,
    require_recoverable,
)
from app.application.request_governance import stable_conversation_governance_key
from app.infrastructure.conversation_store.business_audit import insert_business_audit
from app.infrastructure.conversation_store.json_codec import dump_datetime, load_datetime
from app.infrastructure.conversation_store.maintenance_sql import delete_conversation_governance_state
from app.infrastructure.conversation_store.runtime_host import ConversationStoreRuntimeHost
from app.infrastructure.erasure_obligations import record_conversation_erasure
from app.infrastructure.postgres import PostgresTransaction
from app.infrastructure.task_locks import lock_conversation, lock_knowledge_projection
from app.infrastructure.task_metadata_sql import CONVERSATION_SQL
from app.schemas.conversation_recycle import ConversationTrashItem, ConversationTrashPage

UNSETTLED_CONVERSATION_SQL = (
    "EXISTS (SELECT 1 FROM message_idempotency_records i\n    WHERE "
    "i.authorization_space_ref=c.authorization_space_ref AND "
    "i.conversation_id=c.conversation_id\n    AND i.status NOT IN "
    "('completed','abandoned')\n    AND (i.dispatches_json IS NOT NULL OR "
    "i.prepared_finalization_json IS NOT NULL))"
)


async def purge_conversation_records(
    connection: PostgresTransaction, owner: str, conversation_id: str, *, observed_at: datetime
) -> tuple[int, int, int, int]:
    """调用方已持有写事务并核过状态；返回会话、审计、治理、任务删除数，不自行提交。"""
    if not connection.in_transaction:
        raise RuntimeError("聊天清理需要写事务")
    row = await connection.fetch_one(
        "SELECT deleted_at FROM conversations WHERE authorization_space_ref=%s AND conversation_id=%s FOR UPDATE",
        (owner, conversation_id),
    )
    if row is None or row["deleted_at"] is None:
        return (0, 0, 0, 0)
    await record_conversation_erasure(
        connection,
        owner=owner,
        conversation_id=conversation_id,
        deleted_at_us=row["deleted_at"],
        observed_at=observed_at,
    )
    governance = await delete_conversation_governance_state(
        connection, [stable_conversation_governance_key(owner, conversation_id)]
    )
    tasks = await connection.execute(
        (
            f"DELETE FROM agent_tasks WHERE owner_namespace=%s AND ({CONVERSATION_SQL})=%s"
        ),
        (owner, conversation_id),
    )
    audits = await connection.execute(
        (
            "DELETE FROM business_audit_events WHERE authorization_space_ref=%s AND "
            "object_ref=%s AND event_type IN "
            "('conversation_created','conversation_deleted','conversation_restored')"
        ),
        (owner, conversation_id),
    )
    deleted = await connection.execute(
        (
            "DELETE FROM conversations WHERE authorization_space_ref=%s AND "
            "conversation_id=%s AND deleted_at IS NOT NULL"
        ),
        (owner, conversation_id),
    )
    return (max(deleted, 0), max(audits, 0), max(governance, 0), max(tasks, 0))


class ConversationRecycleMixin(ConversationStoreRuntimeHost):
    """身份限定与竞态裁决在 会话行锁保护下完成，恢复只清除删除标记。"""

    async def list_conversation_trash(
        self, *, authorization_space_ref: str, now: datetime, limit: int, before_conversation_id: str | None
    ) -> ConversationTrashPage:
        """索引分页读取仍可恢复的聊天，游标不得引用其他账户的记录。"""
        if not 1 <= limit <= 100:
            raise ValueError("回收目录窗口无效")
        async with self._connect(read_only=True) as connection:
            parameters: list[str | int] = [authorization_space_ref, dump_datetime(now - CONVERSATION_RECYCLE_RETENTION)]
            cursor = ""
            if before_conversation_id:
                anchor = await connection.fetch_one(
                    (
                        "SELECT deleted_at FROM conversations WHERE authorization_space_ref=%s AND "
                        "conversation_id=%s AND deleted_at IS NOT NULL"
                    ),
                    (authorization_space_ref, before_conversation_id),
                )
                if anchor is None:
                    raise conversation_not_found_error()
                cursor = "AND (deleted_at,conversation_id)<(%s,%s)"
                parameters.extend([anchor["deleted_at"], before_conversation_id])
            parameters.append(limit + 1)
            rows = await connection.fetch_all(
                (
                    "SELECT conversation_id,title,deleted_at FROM conversations WHERE "
                    "authorization_space_ref=%s AND deleted_at>%s "
                )
                + cursor
                + " ORDER BY deleted_at DESC,conversation_id DESC LIMIT %s",
                tuple(parameters),
            )
            items = []
            for row in rows[:limit]:
                deleted = load_datetime(row["deleted_at"], field_name="conversations.deleted_at")
                items.append(
                    ConversationTrashItem(
                        conversation_id=row["conversation_id"],
                        title=row["title"],
                        deleted_at=deleted,
                        expires_at=deleted + CONVERSATION_RECYCLE_RETENTION,
                    )
                )
            return ConversationTrashPage(
                items=items,
                limit=limit,
                next_before_conversation_id=items[-1].conversation_id if len(rows) > limit else None,
            )

    async def restore_conversation(
        self, *, authorization_space_ref: str, conversation_id: str, now: datetime, audit: BusinessAuditRecord
    ) -> None:
        """恢复与到期清理互斥；正常记录的重复恢复不改时间、不追加审计。"""
        require_business_audit_binding(
            audit,
            event_type=BusinessAuditEventType.CONVERSATION_RESTORED,
            result=BusinessAuditResult.SUCCEEDED,
            authorization_space_ref=authorization_space_ref,
            object_ref=conversation_id,
        )
        async with self._deletion_journal.checkpoint(now) if self._deletion_journal else nullcontext() as checkpoint:
            async with self._connect() as connection:
                await lock_knowledge_projection(connection, shared=True)
                row = await lock_conversation(connection, authorization_space_ref, conversation_id)
                if row is None:
                    raise conversation_not_found_error()
                deleted = (
                    None
                    if row["deleted_at"] is None
                    else load_datetime(row["deleted_at"], field_name="conversations.deleted_at")
                )
                require_recoverable(deleted, now)
                if deleted is not None:
                    await connection.execute(
                        (
                            "UPDATE conversations SET deleted_at=NULL,updated_at=GREATEST(updated_at,%s) "
                            "WHERE authorization_space_ref=%s AND conversation_id=%s"
                        ),
                        (dump_datetime(now), authorization_space_ref, conversation_id),
                    )
                    await insert_business_audit(connection, audit)
            if checkpoint is not None:
                await checkpoint.record_restore(authorization_space_ref, conversation_id)

    async def purge_conversation(
        self, *, authorization_space_ref: str, conversation_id: str, audit: BusinessAuditRecord
    ) -> None:
        """一次明确删除仅处理回收记录，待外部结算的消息保留原记录。"""
        require_business_audit_binding(
            audit,
            event_type=BusinessAuditEventType.CONVERSATION_PURGED,
            result=BusinessAuditResult.SUCCEEDED,
            authorization_space_ref=authorization_space_ref,
            object_ref=conversation_id,
        )
        async with (
            (
                self._deletion_journal.checkpoint(audit.created_at) if self._deletion_journal else nullcontext()
            ) as checkpoint,
            self._connect() as connection,
        ):
            await lock_knowledge_projection(connection, shared=True)
            await lock_conversation(connection, authorization_space_ref, conversation_id)
            row = await connection.fetch_one(
                (
                    "SELECT deleted_at,"
                    f"{UNSETTLED_CONVERSATION_SQL}"
                    " AS pending FROM conversations c WHERE authorization_space_ref=%s AND "
                    "conversation_id=%s"
                ),
                (authorization_space_ref, conversation_id),
            )
            if row is None:
                raise conversation_not_found_error()
            if row["deleted_at"] is None:
                raise ConversationRecycleConflict("conversation_not_recycled")
            if row["pending"]:
                raise ConversationRecycleConflict("conversation_settlement_pending")
            if checkpoint is not None:
                await checkpoint.record_purge(
                    authorization_space_ref,
                    conversation_id,
                    load_datetime(row["deleted_at"], field_name="conversations.deleted_at"),
                )
            await purge_conversation_records(
                connection, authorization_space_ref, conversation_id, observed_at=audit.created_at
            )
            await insert_business_audit(connection, audit)
