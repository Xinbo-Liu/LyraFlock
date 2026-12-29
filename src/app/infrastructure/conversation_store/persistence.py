"""在调用方已打开的 PostgreSQL 事务内执行 owner 限定会话检查及消息和事实单表写入。

本模块只接收调用方已打开且已持有事务的 PostgreSQL 连接，负责 owner-qualified 会话存在性检查及
消息、事实的单表写入。函数不得自行提交、回滚或打开连接，事务边界由上层工作单元统一拥有。
"""

from __future__ import annotations

from app.application.conversation.contracts import StoredConversation, StoredMessage
from app.application.conversation.durable_json import JSON_KIND_CONVERSATION_SCOPE_CEILING, dump_versioned_json
from app.application.conversation.durable_json import JSON_KIND_MESSAGE_DISPLAY as _JSON_KIND_MESSAGE_DISPLAY
from app.application.conversation.durable_json import JSON_KIND_SESSION_FACT as _JSON_KIND_SESSION_FACT
from app.application.conversation.durable_json import dump_versioned_json as _dump_versioned_json
from app.application.conversation.errors import conversation_not_found_error
from app.application.conversation.session_facts import ConversationSessionFact
from app.application.conversation.titles import first_question_title, initial_conversation_title
from app.infrastructure.conversation_store.json_codec import dump_datetime as _dump_datetime
from app.infrastructure.conversation_store.json_codec import dump_optional_datetime as _dump_optional_datetime
from app.infrastructure.postgres import PostgresRow, PostgresTransaction
from app.infrastructure.task_locks import CONVERSATION_STATE_BY_OWNER, lock_conversation
from app.schemas.conversation import MessageRole


async def _insert_conversation_records(connection: PostgresTransaction, conversation: StoredConversation) -> None:
    """在调用方事务内插入会话及其初始消息和事实记录。"""
    await connection.execute(
        (
            "\n        INSERT INTO conversations (\n            authorization_space_ref, "
            "conversation_id, context_snapshot_ref, context_snapshot_hash,\n            "
            "audit_ref, scope_ceiling_json, knowledge_scope_json, created_at, "
            "updated_at, deleted_at, next_sequence,\n            title, "
            "title_seed_message_id\n        ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, "
            "%s, %s, %s, %s)\n        "
        ),
        (
            conversation.authorization_space_ref,
            conversation.conversation_id,
            conversation.context_snapshot_ref,
            conversation.context_snapshot_hash,
            conversation.audit_ref,
            None
            if conversation.scope_ceiling_refs is None
            else dump_versioned_json(JSON_KIND_CONVERSATION_SCOPE_CEILING, list(conversation.scope_ceiling_refs)),
            None if conversation.knowledge_scope is None else conversation.knowledge_scope.canonical_bytes().decode(),
            _dump_datetime(conversation.created_at),
            _dump_datetime(conversation.updated_at),
            _dump_optional_datetime(conversation.deleted_at),
            conversation.next_sequence,
            *initial_conversation_title(conversation),
        ),
    )
    for message_sequence, message in enumerate(conversation.messages):
        await _insert_message(
            connection, conversation.authorization_space_ref, conversation.conversation_id, message, message_sequence
        )
    for fact in conversation.session_facts.values():
        await _upsert_fact(connection, conversation.authorization_space_ref, conversation.conversation_id, fact)


async def _require_conversation(
    connection: PostgresTransaction, authorization_space_ref: str, conversation_id: str, *, for_update: bool = False,
) -> PostgresRow:
    """按归属读取可见会话的时间与提交序号。指定 for_update 时锁定会话身份及对应数据行。"""
    if for_update:
        row = await lock_conversation(connection, authorization_space_ref, conversation_id)
    else:
        row = await connection.fetch_one(
            CONVERSATION_STATE_BY_OWNER + " AND deleted_at IS NULL", (authorization_space_ref, conversation_id),
        )
    if row is None or row["deleted_at"] is not None:
        raise conversation_not_found_error()
    return row


async def _insert_message(
    connection: PostgresTransaction,
    authorization_space_ref: str,
    conversation_id: str,
    message: StoredMessage,
    message_sequence: int | None,
) -> None:
    """创建时保存原消息顺序，追加时在已持有的会话写锁内取下一个序号。"""
    display_json = _dump_versioned_json(_JSON_KIND_MESSAGE_DISPLAY, message.display.model_dump(mode="json"))
    await connection.execute(
        """INSERT INTO messages (
               message_id, authorization_space_ref, conversation_id, message_sequence, role, created_at,
               finish_reason, citation_count, task_count, content_hash, content_text, display_json, trace_id
           ) VALUES (%s, %s, %s, COALESCE(%s::bigint, (
               SELECT COALESCE(MAX(message_sequence) + 1, 0) FROM messages
               WHERE authorization_space_ref=%s AND conversation_id=%s
           )), %s, %s, %s, %s, %s, %s, %s, %s, %s)""",
        (
            message.message_id,
            authorization_space_ref,
            conversation_id,
            message_sequence,
            authorization_space_ref,
            conversation_id,
            message.role.value,
            _dump_datetime(message.created_at),
            message.finish_reason.value,
            message.citation_count,
            message.task_count,
            message.content_hash,
            message.content_text,
            display_json,
            message.trace_id,
        ),
    )


async def _append_message(
    connection: PostgresTransaction, authorization_space_ref: str, conversation_id: str, message: StoredMessage,
) -> None:
    """在调用方的写事务内追加消息，由首次用户输入确定新会话的标题。"""
    await _insert_message(connection, authorization_space_ref, conversation_id, message, None)
    if message.role is MessageRole.USER:
        await connection.execute(
            (
                "UPDATE conversations SET title=%s, title_seed_message_id=%s WHERE "
                "authorization_space_ref=%s AND conversation_id=%s AND title_seed_message_id "
                "IS NULL"
            ),
            (
                first_question_title(message.content_text or ""),
                message.message_id,
                authorization_space_ref,
                conversation_id,
            ),
        )


async def _upsert_fact(
    connection: PostgresTransaction, authorization_space_ref: str, conversation_id: str, fact: ConversationSessionFact
) -> None:
    """新增或覆盖当前会话事实行。

    参数:
        connection（PostgresTransaction）表示当前数据库连接。
        authorization_space_ref（str）表示可信 owner 标识。
        conversation_id（str）表示目标会话引用。
        fact（ConversationSessionFact）表示需要保存的结构化事实。

    返回:
        None: 本方法只维护 session_facts 表。
    """
    payload_json = _dump_versioned_json(_JSON_KIND_SESSION_FACT, fact.fact_payload)
    await connection.execute(
        (
            "\n        INSERT INTO session_facts (\n            conversation_id,\n          "
            "  authorization_space_ref,\n            fact_key,\n            fact_kind,\n    "
            "        fact_payload_json,\n            source_text_hash,\n            "
            "updated_at\n        )\n        VALUES (%s, %s, %s, %s, %s, %s, %s)\n        ON "
            "CONFLICT(authorization_space_ref, conversation_id, fact_key) DO UPDATE SET\n "
            "           fact_kind = excluded.fact_kind,\n            fact_payload_json = "
            "excluded.fact_payload_json,\n            source_text_hash = "
            "excluded.source_text_hash,\n            updated_at = excluded.updated_at\n    "
            "    "
        ),
        (
            conversation_id,
            authorization_space_ref,
            fact.fact_key,
            fact.fact_kind,
            payload_json,
            fact.source_text_hash,
            _dump_datetime(fact.updated_at),
        ),
    )
