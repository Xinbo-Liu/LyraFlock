"""会话软删除与当前事实的受控写入职责。

所有操作先按 owner 读取目标会话；软删除采用幂等更新，事实写入与会话活动高水位更新在短事务内完成。
本模块不物理清除会话；生命周期清理由 maintenance 负责。
"""

from __future__ import annotations

from contextlib import nullcontext
from datetime import datetime

from app.application.business_audit import (
    BusinessAuditEventType,
    BusinessAuditRecord,
    BusinessAuditResult,
    require_business_audit_binding,
)
from app.application.conversation.errors import conversation_not_found_error
from app.application.conversation.session_facts import ConversationSessionFact
from app.infrastructure.conversation_store.business_audit import insert_business_audit
from app.infrastructure.conversation_store.json_codec import dump_datetime as _dump_datetime
from app.infrastructure.conversation_store.json_codec import load_datetime as _load_datetime
from app.infrastructure.conversation_store.persistence import _require_conversation, _upsert_fact
from app.infrastructure.conversation_store.runtime_host import ConversationStoreRuntimeHost
from app.infrastructure.postgres.values import (
    optional_record_integer,
    required_record_integer,
)
from app.infrastructure.task_locks import lock_conversation, lock_knowledge_projection
from app.infrastructure.task_store.lifecycle import cancel_conversation_tasks


class ConversationFactsMixin(ConversationStoreRuntimeHost):
    """实现软删除和事实表的 owner-qualified 写入。

    职责:
        保存会话软删除审计和消息流恢复所需的已脱敏会话事实。

    边界:
        本 mixin 不物理清除会话、不执行工具 adapter，也不保存原始模型或上游响应；物理生命周期由
        maintenance 负责。

    实现约束:
        写入在短事务内依次取得知识投影共享屏障、会话身份锁和已有会话行锁，再按 owner 与 conversation
        核对可见性和既有更新时间。事实保留自身更新时间，会话活动高水位与软删除时间不得倒退。
        跨 owner 或缺失会话不得写入，软删除保持幂等；普通事实写入对已删除会话按不可见处理。
    """

    async def mark_conversation_deleted(
        self,
        *,
        authorization_space_ref: str,
        conversation_id: str,
        deletion_audit: BusinessAuditRecord,
        deleted_at: datetime,
    ) -> datetime:
        """把会话标记为软删除并原子保存删除审计。

        参数:
            authorization_space_ref（str）表示可信 owner 标识。
            conversation_id（str）表示目标会话引用。
            deletion_audit（BusinessAuditRecord）表示首次软删除必须原子保存的完整业务审计。
            deleted_at（datetime）表示服务端观测到的删除候选时间。

        返回:
            datetime: 不早于会话既有更新时间的首次有效删除时间；重复删除时返回已保存时间。

        异常:
            ConversationServiceError: 会话不存在时抛出。
        """
        require_business_audit_binding(
            deletion_audit,
            event_type=BusinessAuditEventType.CONVERSATION_DELETED,
            result=BusinessAuditResult.SUCCEEDED,
            authorization_space_ref=authorization_space_ref,
            object_ref=conversation_id,
        )
        async with (
            self._deletion_journal.checkpoint(deleted_at) if self._deletion_journal else nullcontext() as checkpoint,
            self._connect() as connection,
        ):
            await lock_knowledge_projection(connection, shared=True)
            row = await lock_conversation(connection, authorization_space_ref, conversation_id)
            if row is None:
                raise conversation_not_found_error()
            existing_deleted_at = optional_record_integer(row["deleted_at"], "conversations.deleted_at")
            if existing_deleted_at is not None:
                if checkpoint is not None:
                    await checkpoint.record_delete(
                        authorization_space_ref,
                        conversation_id,
                        _load_datetime(existing_deleted_at, field_name="conversations.deleted_at"),
                    )
                await cancel_conversation_tasks(
                    connection, namespace=authorization_space_ref, conversation_id=conversation_id, now=deleted_at
                )
                return _load_datetime(existing_deleted_at, field_name="conversations.deleted_at")
            effective_deleted_at = max(
                _load_datetime(
                    required_record_integer(row["updated_at"], "conversations.updated_at"),
                    field_name="conversations.updated_at",
                ),
                deleted_at,
            )
            if checkpoint is not None:
                await checkpoint.record_delete(authorization_space_ref, conversation_id, effective_deleted_at)
            await connection.execute(
                (
                    "\n                UPDATE conversations\n                SET deleted_at = %s, "
                    "updated_at = %s\n                WHERE authorization_space_ref = %s AND "
                    "conversation_id = %s\n                "
                ),
                (
                    _dump_datetime(effective_deleted_at),
                    _dump_datetime(effective_deleted_at),
                    authorization_space_ref,
                    conversation_id,
                ),
            )
            await cancel_conversation_tasks(
                connection, namespace=authorization_space_ref, conversation_id=conversation_id, now=effective_deleted_at
            )
            await insert_business_audit(connection, deletion_audit)
            return effective_deleted_at

    async def upsert_session_fact(
        self, *, authorization_space_ref: str, conversation_id: str, fact: ConversationSessionFact
    ) -> None:
        """写入当前会话结构化事实。

        参数:
            authorization_space_ref（str）表示可信 owner 标识。
            conversation_id（str）表示目标会话引用。
            fact（ConversationSessionFact）表示需要新增或覆盖的会话级事实。

        返回:
            None: 事实行与会话活动高水位在同一个 PostgreSQL 短事务内完成更新。

        异常:
            ConversationServiceError: 会话不存在时抛出。
        """
        async with self._connect() as connection:
            await lock_knowledge_projection(connection, shared=True)
            row = await _require_conversation(connection, authorization_space_ref, conversation_id, for_update=True)
            updated_at = max(
                _load_datetime(
                    required_record_integer(row["updated_at"], "conversations.updated_at"),
                    field_name="conversations.updated_at",
                ),
                fact.updated_at,
            )
            await _upsert_fact(connection, authorization_space_ref, conversation_id, fact)
            await connection.execute(
                (
                    "\n                UPDATE conversations\n                SET updated_at = %s\n  "
                    "              WHERE authorization_space_ref = %s AND conversation_id = %s\n  "
                    "              "
                ),
                (_dump_datetime(updated_at), authorization_space_ref, conversation_id),
            )
