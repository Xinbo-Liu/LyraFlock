"""同一在线写事务中的资料撤权边界、派生内容擦除和独立回读。"""

from datetime import datetime

from agent_contracts.foundation.strict_json import loads_strict_json
from app.application.conversation.durable_json import (
    JSON_KIND_IDEMPOTENCY_RESPONSE,
    JSON_KIND_MESSAGE_DISPLAY,
    dump_versioned_json,
)
from app.application.conversation.finalization import content_hash
from app.application.conversation.knowledge_maintenance import ApplicationKnowledgeDeletionBindingV1
from app.application.tasks.models import task_identity_field
from app.infrastructure.app_schema import ConversationSchemaError
from app.infrastructure.conversation_store.row_mapping import (
    _row_to_message,
    load_message_display,
    load_message_response,
    load_prepared_message_finalization,
    message_display_from_payload,
)
from app.infrastructure.erasure_obligations import record_erasure_obligation
from app.infrastructure.postgres import PostgresRow, PostgresTransaction
from app.infrastructure.postgres.values import required_record_text
from app.infrastructure.task_locks import lock_knowledge_projection
from app.infrastructure.task_metadata_sql import TASK_CONVERSATION_SQL
from app.infrastructure.task_store.knowledge_maintenance import revoke_knowledge_tasks, verify_knowledge_tasks
from app.infrastructure.task_store.knowledge_revocations import (
    record_knowledge_revocation,
    revocation_scope,
    verify_knowledge_revocation,
)
from app.schemas.conversation import (
    ConversationMessageData,
    ConversationMessageDisplay,
    DisplayCard,
    MessageFinishReason,
)

_REVOKED_TEXT = "本轮资料权限或可用状态已变更，原回答不可访问。"


def _revoked_display(display: ConversationMessageDisplay) -> ConversationMessageDisplay:
    """仅保留原卡片、任务及轮次身份，重复治理和历史核权仍可定位全部关联任务。"""
    return ConversationMessageDisplay(cards=[
        DisplayCard(card_ref=card.card_ref, title="任务", text=_REVOKED_TEXT,
                    task_ref=card.task_ref, task_round_number=card.task_round_number)
        for card in display.cards if card.task_ref is not None
    ])


async def _projection_scopes(
    connection: PostgresTransaction, task_refs: list[str],
) -> dict[tuple[str, str], tuple[set[str], set[str]]]:
    """按已核对任务的原会话合并扫描，原用户消息保持未完成回执的定位。"""
    if not task_refs:
        return {}
    rows = await connection.fetch_all(
        "SELECT task_ref,owner_namespace,((payload_json)::json #>> '{metadata}') AS metadata_json,"
        "EXISTS (SELECT 1 FROM conversations c WHERE c.authorization_space_ref=t.owner_namespace "
        f"AND c.conversation_id=({TASK_CONVERSATION_SQL})) AS conversation_exists "
        "FROM agent_tasks t WHERE task_ref=ANY(%s)", (task_refs,),
    )
    scopes: dict[tuple[str, str], tuple[set[str], set[str]]] = {}
    if {row["task_ref"] for row in rows} != set(task_refs):
        raise ConversationSchemaError("资料清理缺少原任务")
    for row in rows:
        if row["conversation_exists"] is not True:
            raise ConversationSchemaError("资料清理缺少原任务会话")
        metadata = _projection_json(row["metadata_json"])
        if not isinstance(metadata, dict):
            raise ConversationSchemaError("资料清理缺少原任务会话身份")
        try:
            conversation = task_identity_field(metadata, "conversation_id")
            user_message = task_identity_field(metadata, "user_message_id")
        except ValueError as error:
            raise ConversationSchemaError("资料清理缺少原任务会话身份") from error
        if conversation is None or user_message is None:
            raise ConversationSchemaError("资料清理缺少原任务会话身份")
        owner = required_record_text(row["owner_namespace"], "agent_tasks.owner_namespace")
        references, users = scopes.setdefault((owner, conversation), (set(), set()))
        references.add(required_record_text(row["task_ref"], "agent_tasks.task_ref"))
        users.add(user_message)
    return scopes


def _projection_json(raw: object) -> object:
    """窄投影仍保留原 JSON 类型；缺失父键不能被当作空展示或空身份。"""
    try:
        return loads_strict_json(required_record_text(raw, "projection_json"))
    except (ValueError, RuntimeError) as error:
        raise ConversationSchemaError("资料清理投影 JSON 无效") from error


async def _projection_rows(
    connection: PostgresTransaction, scope: tuple[str, str], task_refs: set[str], user_messages: set[str],
) -> tuple[list[PostgresRow], list[tuple[PostgresRow, ConversationMessageData | None]]]:
    """完整展示及原回执分别定位助手消息；两者均核对后才读取选中正文。"""
    candidates = await connection.fetch_all(
        "SELECT message_id,display_json FROM messages WHERE authorization_space_ref=%s AND conversation_id=%s", scope,
    )
    available = {row["message_id"] for row in candidates}
    selected = {row["message_id"] for row in candidates
                if any(card.task_ref in task_refs for card in load_message_display(row["display_json"]).cards)}
    ledger: list[tuple[PostgresRow, ConversationMessageData | None]] = []
    for row in await _ledger_rows(connection, scope, task_refs, user_messages):
        response = _ledger_response(row)
        await load_prepared_message_finalization(connection, row)
        if response is not None:
            if response.message_id not in available:
                raise ConversationSchemaError("资料清理回执缺少原助手消息")
            selected.add(response.message_id)
        ledger.append((row, response))
    rows = [] if not selected else await connection.fetch_all(
        "SELECT * FROM messages WHERE authorization_space_ref=%s AND conversation_id=%s AND message_id=ANY(%s)",
        (*scope, sorted(selected)),
    )
    if {row["message_id"] for row in rows} != selected:
        raise ConversationSchemaError("资料清理缺少原助手消息")
    if any(row["role"] != "assistant" for row in rows):
        raise ConversationSchemaError("资料清理任务展示不属于助手消息")
    return rows, ledger


async def _ledger_rows(
    connection: PostgresTransaction, scope: tuple[str, str], task_refs: set[str], user_messages: set[str],
) -> list[PostgresRow]:
    """父 JSON 的唯一键及完整展示先于任务筛选，未完成回执仍按原用户消息定位。"""
    candidates = await connection.fetch_all(
        "SELECT operation,idempotency_key_ref,user_message_id,status,"
        "response_json IS NULL AS response_absent,"
        "response_json IS JSON OBJECT WITH UNIQUE KEYS AS response_valid,"
        "CASE WHEN response_json IS JSON OBJECT WITH UNIQUE KEYS THEN "
        "(response_json::json #>> '{payload,display}') END AS response_display,"
        "prepared_finalization_json IS NULL AS prepared_absent,"
        "prepared_finalization_json IS JSON OBJECT WITH UNIQUE KEYS AS prepared_valid,"
        "CASE WHEN prepared_finalization_json IS JSON OBJECT WITH UNIQUE KEYS THEN "
        "(prepared_finalization_json::json #>> '{response,display}') END AS prepared_display,"
        "CASE WHEN prepared_finalization_json IS JSON OBJECT WITH UNIQUE KEYS THEN "
        "(prepared_finalization_json::json #>> '{message,display}') END AS prepared_message_display "
        "FROM message_idempotency_records WHERE authorization_space_ref=%s AND conversation_id=%s", scope,
    )
    selected: list[tuple[str, str]] = []
    for row in candidates:
        if (row["status"] == "completed") == row["response_absent"]:
            raise ConversationSchemaError("资料清理回执状态与响应不符")
        matches = row["user_message_id"] in user_messages
        for prefix in ("response", "prepared"):
            if row[prefix + "_absent"] is True:
                continue
            if row[prefix + "_valid"] is not True:
                raise ConversationSchemaError("资料清理回执 JSON 无效")
            display = message_display_from_payload(_projection_json(row[prefix + "_display"]))
            if prefix == "prepared" and display != message_display_from_payload(
                _projection_json(row["prepared_message_display"])
            ):
                raise ConversationSchemaError("资料清理冻结计划展示不一致")
            matches |= any(card.task_ref in task_refs for card in display.cards)
        if matches:
            selected.append((row["operation"], row["idempotency_key_ref"]))
    return [] if not selected else await connection.fetch_all(
        "SELECT * FROM message_idempotency_records WHERE authorization_space_ref=%s AND conversation_id=%s "
        "AND (operation,idempotency_key_ref) IN (SELECT * FROM unnest(%s::text[],%s::text[]))",
        (*scope, [item[0] for item in selected], [item[1] for item in selected]),
    )


def _ledger_response(row: PostgresRow) -> ConversationMessageData | None:
    """完整回执必须仍属于原 ledger 行，展示关联不能替代消息归属。"""
    if row["response_json"] is None:
        return None
    response = load_message_response(row["response_json"])
    if (response.conversation_id, response.message_id) != (row["conversation_id"], row["assistant_message_id"]):
        raise ConversationSchemaError("资料清理回执消息身份不符")
    return response


async def _redact_message_projections(connection: PostgresTransaction, task_refs: list[str]) -> None:
    """资料撤权同步擦除消息和完成回执中的派生投影；保留原消息引用。"""
    for scope, (references, users) in (await _projection_scopes(connection, task_refs)).items():
        messages, ledger = await _projection_rows(connection, scope, references, users)
        for row in messages:
            display = _revoked_display(_row_to_message(row).display)
            identity = (row["authorization_space_ref"], row["conversation_id"], row["message_id"])
            await connection.execute(
                (
                    "UPDATE messages SET content_text=%s,content_hash=%s,display_json=%s,task_count=%s,"
                    "finish_reason='content_filtered',citation_count=0 WHERE authorization_space_ref=%s AND "
                    "conversation_id=%s AND message_id=%s"
                ),
                (_REVOKED_TEXT, content_hash(_REVOKED_TEXT),
                 dump_versioned_json(JSON_KIND_MESSAGE_DISPLAY, display.model_dump(mode="json")),
                 len({card.task_ref for card in display.cards}), *identity),
            )
        for row, saved in ledger:
            response = row["response_json"]
            status = row["status"]
            if saved is not None:
                payload = saved.model_dump(mode="json")
                payload.update(answer=_REVOKED_TEXT, finish_reason="content_filtered",
                               display=_revoked_display(saved.display).model_dump(mode="json"))
                response = dump_versioned_json(JSON_KIND_IDEMPOTENCY_RESPONSE, payload)
            elif status != "completed":
                status = "failed"
            await connection.execute(
                (
                    "UPDATE message_idempotency_records SET "
                    "response_json=%s,prepared_finalization_json=NULL,status=%s WHERE "
                    "authorization_space_ref=%s AND conversation_id=%s AND operation=%s AND "
                    "idempotency_key_ref=%s"
                ),
                (
                    response,
                    status,
                    row["authorization_space_ref"],
                    row["conversation_id"],
                    row["operation"],
                    row["idempotency_key_ref"],
                ),
            )


async def _verify_message_projections(connection: PostgresTransaction, task_refs: list[str]) -> None:
    """独立回读所有投影，不把任务本体擦除成功当作消息副本已删除的证据。"""
    for scope, (references, users) in (await _projection_scopes(connection, task_refs)).items():
        messages, ledger = await _projection_rows(connection, scope, references, users)
        for row in messages:
            message = _row_to_message(row)
            if (message.content_text != _REVOKED_TEXT or message.citation_count != 0
                    or message.content_hash != content_hash(_REVOKED_TEXT)
                    or message.finish_reason is not MessageFinishReason.CONTENT_FILTERED):
                raise ConversationSchemaError("资料清理仍留有消息正文")
            if (message.display != _revoked_display(message.display)
                    or message.task_count != len({card.task_ref for card in message.display.cards})):
                raise ConversationSchemaError("资料清理仍留有消息展示")
        for row, response in ledger:
            if row["prepared_finalization_json"] is not None:
                raise ConversationSchemaError("资料清理仍留有冻结回答计划")
            if response is not None:
                if (response.answer != _REVOKED_TEXT
                        or response.finish_reason is not MessageFinishReason.CONTENT_FILTERED):
                    raise ConversationSchemaError("资料清理仍留有消息回执正文")
                if response.display != _revoked_display(response.display):
                    raise ConversationSchemaError("资料清理仍留有消息回执展示")


async def apply_application_knowledge_revocation(
    connection: PostgresTransaction, binding: ApplicationKnowledgeDeletionBindingV1, *, observed_at: datetime
) -> None:
    """同一写事务按原来源擦除任务及消息副本，最后独立回读验证残留。"""
    if not connection.in_transaction or observed_at < binding.effective_at:
        raise ConversationSchemaError("应用治理替换缺少事务或原生效时点")
    await lock_knowledge_projection(connection)
    await record_erasure_obligation(
        connection,
        operation_ref=binding.governance_operation_ref,
        scope=revocation_scope(binding),
        observed_at=observed_at,
    )
    await record_knowledge_revocation(connection, binding)
    references = await revoke_knowledge_tasks(connection, binding, observed_at=observed_at)
    await _redact_message_projections(connection, references)
    await observe_application_knowledge_revocation(connection, binding)


async def observe_application_knowledge_revocation(
    connection: PostgresTransaction, binding: ApplicationKnowledgeDeletionBindingV1
) -> dict[str, object]:
    """独立按当前完整任务绑定验证残留，不采信写入方的计数。"""
    if not connection.in_transaction:
        raise ConversationSchemaError("应用治理观察必须使用同一事务")
    await verify_knowledge_revocation(connection, binding)
    refs = await verify_knowledge_tasks(connection, binding)
    await _verify_message_projections(connection, refs)
    physical = await connection.fetch_one(
        "SELECT state FROM physical_erasure_obligations WHERE operation_ref=%s",
        (binding.governance_operation_ref,),
    )
    return {
        "revocation_scope": list(revocation_scope(binding)),
        "remaining_matches": 0,
        "physical_erasure_state": None if physical is None else physical["state"],
    }
