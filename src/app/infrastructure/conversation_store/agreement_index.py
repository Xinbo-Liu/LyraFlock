"""在当前会话的消息序号索引上增量登记用户约定。词项索引只保存原消息定位。"""

from app.application.answers.settings import requested_agreements
from app.application.conversation.agreements import (
    AGREEMENT_INDEX_KIND,
    INDEX_BATCH,
    agreement_candidate,
    related_agreements,
    term_prefixes,
    version_fields,
)
from app.application.conversation.contracts import AgreementSource
from app.application.conversation.durable_json import JSON_KIND_SESSION_FACT, dump_versioned_json
from app.application.conversation.finalization import content_hash
from app.infrastructure.conversation_store.persistence import _require_conversation
from app.infrastructure.conversation_store.row_mapping import _row_to_message
from app.infrastructure.conversation_store.runtime_host import ConversationStoreRuntimeHost
from app.infrastructure.postgres import PostgresTransaction
from app.infrastructure.task_locks import lock_knowledge_projection
from app.infrastructure.task_metadata_sql import PARENT_CONVERSATION_SQL, TASK_CONVERSATION_SQL

_CURSOR = "agreement.v6.cursor"
_CURSOR_QUERY = """SELECT (fact_payload_json::json->'payload'->>'sequence')::bigint AS seq
    FROM session_facts WHERE authorization_space_ref=%s AND conversation_id=%s
    AND fact_key=%s AND fact_kind=%s"""

_HITS_FOR_TERM = """SELECT fact_payload_json::json->'payload'->>'message_id' AS mid FROM session_facts
    WHERE authorization_space_ref=%s AND conversation_id=%s AND fact_kind=%s
      AND fact_key>=terms.prefix AND fact_key<=terms.prefix||%s
      AND fact_payload_json::json->'payload'->>'message_id' NOT IN (SELECT mid FROM replies WHERE mid IS NOT NULL)"""

async def _index_next_messages(connection: PostgresTransaction, space: str, conversation: str, through: int) -> bool:
    """按用户消息序号推进一页，同一事务写入词项和游标。没有后续消息或已到读取上界时返回真。"""
    cursor = await connection.fetch_one(_CURSOR_QUERY, (space, conversation, _CURSOR, AGREEMENT_INDEX_KIND))
    last = -1 if cursor is None else int(cursor["seq"])
    if last >= through:
        return True
    rows = await connection.fetch_all(
        """SELECT * FROM messages WHERE authorization_space_ref=%s AND conversation_id=%s AND role='user'
                  AND message_sequence>%s AND message_sequence<=%s ORDER BY message_sequence LIMIT %s""",
        (space, conversation, last, through, INDEX_BATCH),
    )
    if not rows:
        return True
    if cursor is None:
        # 词项与进度属于同一索引，重建时一并清除当前会话的旧记录。
        await connection.execute(
            "DELETE FROM session_facts WHERE authorization_space_ref=%s AND conversation_id=%s AND fact_kind=%s",
            (space, conversation, AGREEMENT_INDEX_KIND),
        )
    keys: list[str] = []
    payloads: list[str] = []
    hashes: list[str] = []
    timestamps: list[int] = []
    for row in rows:
        last = int(row["message_sequence"])
        message = _row_to_message(row)
        if not message.content_text or (candidate := agreement_candidate(message)) is None:
            continue
        digest = message.content_hash or content_hash(message.content_text)
        payload = dump_versioned_json(JSON_KIND_SESSION_FACT, {"message_id": message.message_id})
        for prefix in term_prefixes(candidate.text, candidate.fields):
            keys.append(f"{prefix}{last:016x}")
            payloads.append(payload)
            hashes.append(digest)
            timestamps.append(int(row["created_at"]))
    keys.append(_CURSOR)
    payloads.append(dump_versioned_json(JSON_KIND_SESSION_FACT,
                                        {"sequence": str(last), "message_id": str(rows[-1]["message_id"])}))
    hashes.append(str(rows[-1]["content_hash"] or content_hash(str(rows[-1]["content_text"] or ""))))
    timestamps.append(int(rows[-1]["created_at"]))
    await connection.execute(
        """INSERT INTO session_facts (authorization_space_ref,conversation_id,fact_key,fact_kind,
                  fact_payload_json,source_text_hash,updated_at)
           SELECT %s,%s,k,%s,p,h,t FROM unnest(%s::text[],%s::text[],%s::text[],%s::bigint[]) AS x(k,p,h,t)
           ON CONFLICT(authorization_space_ref,conversation_id,fact_key) DO UPDATE
           SET fact_payload_json=excluded.fact_payload_json,source_text_hash=excluded.source_text_hash,
               updated_at=excluded.updated_at""",
        (space, conversation, AGREEMENT_INDEX_KIND, keys, payloads, hashes, timestamps),
    )
    return last >= through


class ConversationAgreementIndexMixin(ConversationStoreRuntimeHost):
    """用现有事实表主键完成有界词项查找，交付前从同一可见性快照重读消息本体。"""

    async def recall_user_agreements(self, *, authorization_space_ref: str, conversation_id: str,
                                    query: str) -> tuple[AgreementSource, ...]:
        """对每个命中词项读有限条目。索引无正文，来源已删除、过滤或改变时自然失效。"""
        space = authorization_space_ref
        requested = requested_agreements(query)
        versions = version_fields(query, requested)
        version_keys = {key for group in versions for key in group}
        prefixes = term_prefixes(query, requested | version_keys)
        first_prefixes = term_prefixes("", version_keys)
        async with self._connect(read_only=True) as connection:
            await _require_conversation(connection, space, conversation_id)
            if not prefixes:
                return ()
            row = await connection.fetch_one(
                f"""SELECT message_sequence, ({_CURSOR_QUERY}) AS indexed_through FROM messages
                    WHERE authorization_space_ref=%s AND conversation_id=%s AND role='user'
                    ORDER BY message_sequence DESC LIMIT 1""",
                (space, conversation_id, _CURSOR, AGREEMENT_INDEX_KIND, space, conversation_id))
        if row is None:
            return ()
        through = int(row["message_sequence"])
        complete = row["indexed_through"] is not None and int(row["indexed_through"]) >= through
        while not complete:
            async with self._connect() as connection:
                await lock_knowledge_projection(connection, shared=True)
                await _require_conversation(connection, space, conversation_id, for_update=True)
                complete = await _index_next_messages(connection, space, conversation_id, through)
        async with self._connect(read_only=True) as connection:
            await _require_conversation(connection, space, conversation_id)
            # 补答身份来自当前回执，按本会话读一次。先排除再分别取首条和最近条目，
            # 避免补答占满任一方向的候选；没有消息编号的继续执行回执不参与排除。
            bounds = (space, conversation_id, AGREEMENT_INDEX_KIND, f"{through:016x}")
            rows = await connection.fetch_all(
                f"""WITH replies AS MATERIALIZED (
                       SELECT i.receipt_json::json->>'user_message_id' AS mid
                       FROM agent_tasks parent JOIN agent_task_input_receipts i ON i.task_ref=parent.task_ref
                       WHERE parent.owner_namespace=%s AND {PARENT_CONVERSATION_SQL}=%s
                   ), hits AS (SELECT DISTINCT f.mid FROM unnest(%s::text[]) AS terms(prefix)
                     CROSS JOIN LATERAL (
                        ({_HITS_FOR_TERM} ORDER BY fact_key DESC LIMIT 8)
                        UNION ALL
                        ({_HITS_FOR_TERM} AND terms.prefix=ANY(%s::text[]) ORDER BY fact_key LIMIT 1)
                     ) AS f)
                   SELECT m.*, t.task_ref AS source_task_ref FROM hits
                   JOIN messages m ON m.authorization_space_ref=%s AND m.conversation_id=%s AND m.message_id=hits.mid
                   LEFT JOIN agent_tasks t ON t.owner_namespace=m.authorization_space_ref
                       AND t.request_key=m.conversation_id||':'||m.message_id
                       AND {TASK_CONVERSATION_SQL}=m.conversation_id
                   WHERE m.role='user' AND m.finish_reason='completed' AND m.message_sequence<=%s
                   ORDER BY m.message_sequence""",
                (space, conversation_id, list(prefixes), *bounds, *bounds, list(first_prefixes),
                 space, conversation_id, through),
            )
            sources = []
            for row in rows:
                message = _row_to_message(row)
                if message.content_text and (candidate := agreement_candidate(message)) is not None:
                    sources.append((AgreementSource(int(row["message_sequence"]), message.message_id,
                                                    message.content_text, row["source_task_ref"]), candidate))
        return related_agreements(query, sources, requested, versions)
