"""按可信 owner 限定读取会话、历史和消息，并在同一 owner 边界内解析分页游标。

所有查询都要求调用方显式提供可信 owner；跨 owner、缺失与软删除对象不得通过查询形状泄露。
本模块只对启动时已验证的当前 Schema 执行查询，不发出 DML/DDL，也不持有跨方法连接；分页游标只在
同一 owner 边界内解析。
"""

from __future__ import annotations

from dataclasses import replace
from itertools import batched

from app.application.conversation.agreements import AGREEMENT_INDEX_KIND
from app.application.conversation.contracts import (
    StoredConversation,
    StoredConversationContext,
    StoredConversationSummary,
    StoredConversationSummaryPage,
    StoredMessage,
    StoredMessagePage,
)
from app.application.conversation.errors import ConversationServiceError
from app.application.conversation.limits import ensure_window_limit
from app.application.conversation.titles import first_question_title
from app.infrastructure.conversation_store.json_codec import load_datetime as _load_datetime
from app.infrastructure.conversation_store.persistence import _require_conversation
from app.infrastructure.conversation_store.row_mapping import (
    _row_to_conversation,
    _row_to_message,
    _row_to_session_fact,
    history_preview_text,
)
from app.infrastructure.conversation_store.runtime_host import ConversationStoreRuntimeHost
from app.infrastructure.postgres import PostgresRow, PostgresTransaction
from app.infrastructure.postgres.values import required_record_integer, required_record_text
from app.infrastructure.task_metadata_sql import CONVERSATION_SQL, TASK_CONVERSATION_SQL, USER_MESSAGE_SQL
from app.schemas.conversation import MessageRole, QuestionReplyReference
from app.schemas.feedback import FeedbackReference
from app.schemas.limits import CONVERSATION_DETAIL_MAX_MESSAGE_LIMIT, CONVERSATION_LIST_MAX_LIMIT
from app.schemas.response import ErrorCode


async def _context_messages(
    connection: PostgresTransaction, namespace: str, conversation_id: str, limit: int | None, *,
    include_task_inputs: bool,
) -> tuple[list[StoredMessage], dict[str, tuple[str, int]]]:
    """按会话顺序还原消息，短窗可同时读取受理输入的任务轮次。"""
    if limit is not None and limit <= 0:
        return [], {}
    recent = """SELECT * FROM messages WHERE authorization_space_ref=%s AND conversation_id=%s
                ORDER BY message_sequence DESC LIMIT %s"""
    params = (namespace, conversation_id, limit)
    if not include_task_inputs:
        rows = await connection.fetch_all(recent, params)
        return [_row_to_message(row) for row in reversed(rows)], {}
    # 仅对短窗请求键命中的首轮解码用户身份；补答使用本会话任务的回执主键前缀。
    rows = await connection.fetch_all(
        f"WITH recent AS MATERIALIZED ({recent}), " + f"""
        scoped_tasks AS NOT MATERIALIZED (
            SELECT task_ref, request_key, payload_json FROM agent_tasks
            WHERE owner_namespace=%s AND {CONVERSATION_SQL}=%s
        ), initial AS MATERIALIZED (
            SELECT m.message_id, t.task_ref, t.payload_json FROM recent m JOIN scoped_tasks t
                ON t.request_key=m.conversation_id||':'||m.message_id WHERE m.role='user'
        ), accepted AS (
            SELECT message_id, task_ref, 1 AS round_number FROM initial
            WHERE {USER_MESSAGE_SQL}=message_id
            UNION ALL
            SELECT receipt_json::json->>'user_message_id', task_ref,
                   (receipt_json::json->>'accepted_round_number')::bigint
            FROM agent_task_input_receipts
            WHERE task_ref=ANY(ARRAY(SELECT task_ref FROM scoped_tasks))
              AND receipt_json::json->>'user_message_id'=ANY(ARRAY(SELECT message_id FROM recent WHERE role='user'))
        )
        SELECT m.*,a.task_ref,a.round_number FROM recent m LEFT JOIN accepted a USING(message_id)
        ORDER BY m.message_sequence""",
        (*params, namespace, conversation_id),
    )
    if len({row["message_id"] for row in rows}) != len(rows):
        raise ValueError("同一用户消息不能对应多项任务受理记录")
    return ([_row_to_message(row) for row in rows],
            {row["message_id"]: (row["task_ref"], row["round_number"]) for row in rows if row["task_ref"] is not None})


class ConversationReaderMixin(ConversationStoreRuntimeHost):
    """实现 owner-qualified 会话、上下文、分页消息查询端口。

    职责:
        从当前规范化表重建应用层会话对象、消息窗口、历史摘要、当前事实，
        并校验游标只能在当前 owner、会话和筛选边界内使用。

    边界:
        本 mixin 只读取已通过启动结构校验的当前 PostgreSQL 表，不发出业务 DML 或结构 DDL，也不调用模型
        或工具 adapter；跨 owner、缺失与软删除对象均按不可见处理，查询形状不得泄露对象是否属于其他主体。

    实现约束:
        每个公共查询使用受管只读事务，多次读取共享同一 PostgreSQL 快照；所有会话级 SQL 必须同时限定
        ``authorization_space_ref`` 与 ``conversation_id``，分页排序和游标解析必须保持稳定且同域。
    """

    async def get_conversation(
        self, *, authorization_space_ref: str, conversation_id: str
    ) -> StoredConversation | None:
        """按引用读取会话。

        参数:
            authorization_space_ref（str）表示可信 owner 标识。
            conversation_id（str）表示目标会话引用。

        返回:
            StoredConversation | None: 找到时返回完整可恢复会话；不存在时返回 `None`。
        """
        return await self._read_conversation(
            authorization_space_ref, conversation_id, history_limit=None, include_task_inputs=False,
        )

    async def get_message(
        self, *, authorization_space_ref: str, conversation_id: str, message_id: str
    ) -> StoredMessage | None:
        """只读取当前 owner 可见会话内的精确消息，不扫描窗口或读取任务答案。"""
        async with self._connect(read_only=True) as connection:
            await _require_conversation(connection, authorization_space_ref, conversation_id)
            row = await connection.fetch_one(
                ("SELECT * FROM messages WHERE authorization_space_ref=%s AND " "conversation_id=%s AND message_id=%s"),
                (authorization_space_ref, conversation_id, message_id),
            )
            return None if row is None else _row_to_message(row)

    async def get_conversation_context(
        self, *, authorization_space_ref: str, conversation_id: str, history_limit: int,
        include_task_inputs: bool = False,
    ) -> StoredConversationContext | None:
        """读取普通消息短窗；带资料依赖的回答正文只通过逐条重授权入口读取。

        参数:
            authorization_space_ref（str）表示可信 owner 标识。
            conversation_id（str）表示目标会话引用。
            history_limit（int）表示最多读取的最近消息数量。
            include_task_inputs（bool）表示模型历史是否需要受理输入的原轮次。

        返回:
            StoredConversationContext | None: 找到时返回只含短窗消息的会话上下文；不存在时返回 `None`。
        """
        conversation = await self._read_conversation(
            authorization_space_ref, conversation_id, history_limit=history_limit,
            include_task_inputs=include_task_inputs,
        )
        return None if conversation is None else StoredConversationContext(conversation=conversation)

    async def _read_conversation(
        self, owner: str, conversation_id: str, *, history_limit: int | None, include_task_inputs: bool,
    ) -> StoredConversation | None:
        """在同一快照中读取归属已核的会话、指定消息范围和当前事实。"""
        async with self._connect(read_only=True) as connection:
            identity = (owner, conversation_id)
            row = await connection.fetch_one(
                """SELECT * FROM conversations
                   WHERE authorization_space_ref=%s AND conversation_id=%s AND deleted_at IS NULL""",
                identity,
            )
            if row is None:
                return None
            conversation = _row_to_conversation(row)
            conversation.messages, conversation.task_inputs = await _context_messages(
                connection, owner, conversation_id, history_limit, include_task_inputs=include_task_inputs,
            )
            facts = await connection.fetch_all(
                """SELECT fact_key, fact_kind, fact_payload_json, source_text_hash, updated_at FROM session_facts
                   WHERE authorization_space_ref=%s AND conversation_id=%s AND fact_kind<>%s ORDER BY updated_at""",
                (*identity, AGREEMENT_INDEX_KIND),
            )
            for fact_row in facts:
                fact = _row_to_session_fact(fact_row)
                conversation.session_facts[fact.fact_key] = fact
            return conversation

    async def list_conversations_page(
        self,
        *,
        authorization_space_ref: str,
        limit: int,
        before_conversation_id: str | None,
        include_preview: bool = True,
    ) -> StoredConversationSummaryPage:
        """在同一只读快照中选取会话窗口，再读取消息计数、标题和预览。

        参数:
            authorization_space_ref（str）表示可信 owner 标识。
            limit（int）表示最多返回的会话摘要数量。
            before_conversation_id（str | None）表示读取该会话之前更早摘要的游标。
            include_preview（bool）表示是否读取待授权的消息预览；关闭时只取本人首问和导航元数据。

        返回:
            StoredConversationSummaryPage: 当前窗口、更多标记和下一页游标。

        异常:
            ConversationServiceError: 会话游标不存在或不可读时抛出。
        """
        ensure_window_limit(limit, "limit")
        async with self._connect(read_only=True) as connection:
            parameters: list[object] = [authorization_space_ref]
            cursor_clause = ""
            if before_conversation_id is not None:
                anchor = await connection.fetch_one(
                    """SELECT updated_at, created_at, conversation_id FROM conversations
                       WHERE authorization_space_ref=%s AND conversation_id=%s AND deleted_at IS NULL""",
                    (authorization_space_ref, before_conversation_id),
                )
                if anchor is None:
                    raise ConversationServiceError(
                        ErrorCode.CONVERSATION_INVALID, details={"before_conversation_id": "未找到会话游标"},
                    )
                cursor_clause = "AND (c.updated_at, c.created_at, c.conversation_id) < (%s, %s, %s)"
                parameters.extend((
                    required_record_integer(anchor["updated_at"], "conversations.updated_at"),
                    required_record_integer(anchor["created_at"], "conversations.created_at"),
                    required_record_text(anchor["conversation_id"], "conversations.conversation_id"),
                ))
            title = "p.title" if include_preview else """COALESCE((
                SELECT first.content_text FROM messages first
                WHERE first.authorization_space_ref=p.authorization_space_ref
                  AND first.conversation_id=p.conversation_id AND first.role='user'
                ORDER BY first.message_sequence LIMIT 1
            ), '')"""
            rows = await connection.fetch_all(
                f"""WITH candidates AS (
                    SELECT c.authorization_space_ref, c.conversation_id, c.created_at, c.updated_at, c.title
                    FROM conversations c WHERE c.authorization_space_ref=%s AND c.deleted_at IS NULL {cursor_clause}
                    ORDER BY c.updated_at DESC, c.created_at DESC, c.conversation_id DESC LIMIT %s
                ), page AS (
                    SELECT candidates.*, COUNT(*) OVER () AS window_size FROM candidates
                    ORDER BY updated_at DESC, created_at DESC, conversation_id DESC LIMIT %s
                )
                SELECT p.conversation_id, p.created_at, p.updated_at, p.window_size, {title} AS title,
                    (SELECT COUNT(*) FROM messages m WHERE m.authorization_space_ref=p.authorization_space_ref
                        AND m.conversation_id=p.conversation_id) AS message_count
                FROM page p ORDER BY p.updated_at DESC, p.created_at DESC, p.conversation_id DESC""",
                (*parameters, limit + 1, limit),
            )
            previews = await _history_previews(connection, rows, authorization_space_ref) if include_preview else {}
            items = [
                StoredConversationSummary(
                    conversation_id=required_record_text(row["conversation_id"], "conversations.conversation_id"),
                    created_at=_load_datetime(
                        required_record_integer(row["created_at"], "conversations.created_at"),
                        field_name="conversations.created_at",
                    ),
                    updated_at=_load_datetime(
                        required_record_integer(row["updated_at"], "conversations.updated_at"),
                        field_name="conversations.updated_at",
                    ),
                    title=required_record_text(row["title"], "conversations.title") if include_preview
                    else first_question_title(required_record_text(row["title"], "conversations.first_question")),
                    message_count=required_record_integer(row["message_count"], "conversation_summary.message_count"),
                    last_message_preview=previews.get(row["conversation_id"], ""),
                )
                for row in rows
            ]
            has_more = bool(rows) and rows[0]["window_size"] > limit
            next_cursor = items[-1].conversation_id if has_more else None
            return StoredConversationSummaryPage(
                items=items, has_more=has_more, next_before_conversation_id=next_cursor,
            )

    async def message_feedback(
        self, *, authorization_space_ref: str, conversation_id: str, message_id: str
    ) -> FeedbackReference:
        """取被点击消息的创建时间，以及对应应答的 Trace 和第一张关联任务卡片。"""
        async with self._connect(read_only=True) as connection:
            row = await connection.fetch_one(
                """SELECT m.created_at,reply.trace_id,task.task_ref,task.round_number
                   FROM messages m JOIN conversations c USING (authorization_space_ref,conversation_id)
                   LEFT JOIN messages reply ON reply.authorization_space_ref=m.authorization_space_ref
                     AND reply.conversation_id=m.conversation_id AND reply.message_id=COALESCE((
                         SELECT i.assistant_message_id FROM message_idempotency_records i
                         WHERE i.authorization_space_ref=m.authorization_space_ref
                           AND i.conversation_id=m.conversation_id AND i.user_message_id=m.message_id
                           AND i.status='completed' LIMIT 1
                     ),m.message_id)
                   LEFT JOIN LATERAL (
                       SELECT card->>'task_ref' AS task_ref,(card->>'task_round_number')::bigint AS round_number
                       FROM json_array_elements((reply.display_json::json#>>'{payload,cards}')::json)
                            WITH ORDINALITY AS cards(card,position)
                       WHERE card->>'task_ref' IS NOT NULL ORDER BY position LIMIT 1
                   ) task ON true
                   WHERE m.authorization_space_ref=%s AND m.conversation_id=%s AND m.message_id=%s
                     AND c.deleted_at IS NULL""",
                (authorization_space_ref, conversation_id, message_id),
            )
            if row is None:
                raise ConversationServiceError(ErrorCode.CONVERSATION_NOT_FOUND)
            return FeedbackReference(
                conversation_id=conversation_id, message_id=message_id,
                created_at=_load_datetime(row["created_at"], field_name="messages.created_at"),
                trace_id=row["trace_id"], task_ref=row["task_ref"], original_round_number=row["round_number"],
            )

    async def latest_task_message(
        self, *, authorization_space_ref: str, conversation_id: str, task_ref: str
    ) -> str | None:
        """按完整消息序号倒序查找关联，只返回消息引用，不读取任何消息正文。"""
        async with self._connect(read_only=True) as connection:
            await _require_conversation(connection, authorization_space_ref, conversation_id)
            row = await connection.fetch_one(
                (
                    "SELECT message_id FROM messages m WHERE authorization_space_ref=%s AND "
                    "conversation_id=%s AND EXISTS (SELECT 1 FROM "
                    "json_array_elements((((m.display_json)::json #>> '{payload,cards}'))::json) "
                    "card WHERE ((card.value)::json #>> '{task_ref}')=%s) ORDER BY "
                    "message_sequence DESC LIMIT 1"
                ),
                (authorization_space_ref, conversation_id, task_ref),
            )
            return row["message_id"] if row is not None else None

    async def list_messages_page(
        self, *, authorization_space_ref: str, conversation_id: str, limit: int, before_message_id: str | None
    ) -> StoredMessagePage:
        """分页读取会话消息。

        参数:
            authorization_space_ref（str）表示可信 owner 标识。
            conversation_id（str）表示目标会话引用。
            limit（int）表示最多返回的消息数量。
            before_message_id（str | None）表示读取该消息之前更早消息的游标。

        返回:
            StoredMessagePage: 当前窗口、更多标记和下一页游标。

        异常:
            ConversationServiceError: 会话或消息游标不存在时抛出。
        """
        ensure_window_limit(limit, "message_limit")
        async with self._connect(read_only=True) as connection:
            await _require_conversation(connection, authorization_space_ref, conversation_id)
            cursor_sequence: int | None = None
            if before_message_id is not None:
                cursor_row = await connection.fetch_one(
                    (
                        "\n                    SELECT message_sequence\n                    FROM "
                        "messages\n                    WHERE authorization_space_ref = %s AND "
                        "conversation_id = %s AND message_id = %s\n                    "
                    ),
                    (authorization_space_ref, conversation_id, before_message_id),
                )
                if cursor_row is None:
                    raise ConversationServiceError(
                        ErrorCode.CONVERSATION_INVALID, details={"before_message_id": "未找到消息游标"}
                    )
                cursor_sequence = required_record_integer(cursor_row["message_sequence"], "messages.message_sequence")
            cursor_clause = "AND message_sequence < %s" if cursor_sequence is not None else ""
            parameters: tuple[object, ...] = (
                (authorization_space_ref, conversation_id, cursor_sequence, limit + 1)
                if cursor_sequence is not None
                else (authorization_space_ref, conversation_id, limit + 1)
            )
            rows = await connection.fetch_all(
                (
                    "\n                SELECT *\n                FROM messages\n                "
                    "WHERE authorization_space_ref = %s AND conversation_id = %s\n                "
                    f"{cursor_clause}"
                    "\n                ORDER BY message_sequence DESC\n                LIMIT %s\n   "
                    "             "
                ),
                parameters,
            )
            has_more = len(rows) > limit
            page_rows = rows[:limit]
            messages = [_row_to_message(message_row) for message_row in reversed(page_rows)]
            user_ids = [message.message_id for message in messages if message.role is MessageRole.USER]
            if user_ids:
                replies = await connection.fetch_all(
                    "SELECT r.receipt_json::json->>'user_message_id' AS message_id, r.task_ref, "
                    "r.receipt_json::json->>'answered_round_number' AS round_number, "
                    "r.receipt_json::json->>'question_step_ref' AS question_step_ref "
                    "FROM agent_task_input_receipts r JOIN agent_tasks t ON t.task_ref=r.task_ref "
                    f"WHERE t.owner_namespace=%s AND {TASK_CONVERSATION_SQL}=%s "
                    "AND r.receipt_json::json->>'question_step_ref' IS NOT NULL "
                    "AND r.receipt_json::json->>'user_message_id'=ANY(%s)",
                    (authorization_space_ref, conversation_id, user_ids),
                )
                bindings = {
                    row["message_id"]: QuestionReplyReference(task_ref=row["task_ref"],
                        round_number=int(row["round_number"]), question_step_ref=row["question_step_ref"])
                    for row in replies
                }
                if len(bindings) != len(replies):
                    raise ValueError("同一消息不能受理为多个问题的补答")
                messages = [replace(message, reply_to_question=bindings.get(message.message_id))
                            for message in messages]
            next_cursor = messages[0].message_id if has_more and messages else None
            return StoredMessagePage(items=messages, has_more=has_more, next_before_message_id=next_cursor)


async def _history_previews(
    connection: PostgresTransaction, rows: list[PostgresRow], owner: str,
) -> dict[str, str]:
    """先读每个会话的末条消息，仅为未找到预览的会话继续向前取有界窗口。"""
    previews: dict[str, str] = {}
    for batch in batched((row for row in rows if row["message_count"]), CONVERSATION_LIST_MAX_LIMIT):
        remaining = {row["conversation_id"]: row["message_count"] for row in batch}
        cursors: dict[str, int | None] = dict.fromkeys(remaining)
        cursor_clause = ""
        window = 1
        while cursors:
            # 连续不可读时逐步扩大回查深度，每次的候选总数仍受单页消息上限约束。
            limit = min(window, max(1, CONVERSATION_DETAIL_MAX_MESSAGE_LIMIT // len(cursors)))
            messages = await connection.fetch_all(
                f"""SELECT ids.conversation_id, m.*
                    FROM unnest(%s::text[], %s::bigint[]) ids(conversation_id, before_seq)
                    CROSS JOIN LATERAL (
                        SELECT role, finish_reason, content_text, message_sequence FROM messages
                        WHERE authorization_space_ref=%s AND conversation_id=ids.conversation_id {cursor_clause}
                        ORDER BY message_sequence DESC LIMIT %s
                    ) m ORDER BY ids.conversation_id, m.message_sequence DESC""",
                (list(cursors), list(cursors.values()), owner, limit),
            )
            cursors.clear()
            for message in messages:
                ref = message["conversation_id"]
                if ref in previews:
                    continue
                remaining[ref] -= 1
                preview = history_preview_text(message["role"], message["finish_reason"], message["content_text"])
                if preview or not remaining[ref]:
                    previews[ref] = preview
                    cursors.pop(ref, None)
                else:
                    cursors[ref] = message["message_sequence"]
            cursor_clause = "AND message_sequence < ids.before_seq"
            window = 2 * limit
    return previews
