"""PostgreSQL durable 行到应用 DTO 的严格映射。

本模块只负责 owner 已限定查询结果的反序列化、版本化 JSON 校验与历史摘要投影。它不打开连接、
不拥有事务，也不执行跨会话查询；损坏 durable 数据必须抛出 Schema 错误，禁止静默填默认值。
"""

from __future__ import annotations

from agent_contracts.knowledge.context import KnowledgeScopeV1
from agent_contracts.knowledge.primitives import KnowledgeContractError
from app.application.conversation.contracts import StoredConversation, StoredMessage
from app.application.conversation.durable_json import (
    JSON_KIND_CONVERSATION_SCOPE_CEILING as _JSON_KIND_CONVERSATION_SCOPE_CEILING,
)
from app.application.conversation.durable_json import JSON_KIND_IDEMPOTENCY_RESPONSE as _JSON_KIND_IDEMPOTENCY_RESPONSE
from app.application.conversation.durable_json import JSON_KIND_MESSAGE_DISPLAY as _JSON_KIND_MESSAGE_DISPLAY
from app.application.conversation.durable_json import JSON_KIND_SESSION_FACT as _JSON_KIND_SESSION_FACT
from app.application.conversation.message_finalization import PreparedMessageFinalization
from app.application.conversation.queries import normalize_conversation_message_history_preview_text
from app.application.conversation.session_facts import ConversationSessionFact
from app.application.conversation.titles import first_question_title
from app.infrastructure.app_schema import ConversationSchemaError
from app.infrastructure.conversation_store.json_codec import load_datetime as _load_datetime
from app.infrastructure.conversation_store.json_codec import load_json_array as _load_json_array
from app.infrastructure.conversation_store.json_codec import load_json_object as _load_json_object
from app.infrastructure.postgres import PostgresRow, PostgresTransaction
from app.infrastructure.postgres.values import (
    optional_record_text,
    required_record_integer,
    required_record_text,
)
from app.schemas.common import validate_safe_reference_text
from app.schemas.context import RequestedScope
from app.schemas.conversation import (
    ConversationMessageData,
    ConversationMessageDisplay,
    MessageFinishReason,
    MessageRole,
)

__all__ = [
    "_load_scope_ceiling_refs",
    "_row_to_conversation",
    "_row_to_message",
    "_row_to_session_fact",
    "history_preview_text",
    "load_message_display",
    "load_message_response",
    "load_prepared_message_finalization",
    "message_display_from_payload",
]


def _load_knowledge_scope(value: object) -> KnowledgeScopeV1 | None:
    """严格解码当前会话 Schema 的完整范围列。

    参数:
        value（object）表示已选择的当前列值；只有 SQL NULL 表示普通聊天。

    返回:
        KnowledgeScopeV1 | None: 原样规范范围或普通聊天空值，损坏值不会降级为普通聊天。
    """
    if value is None:
        return None
    if not isinstance(value, str):
        raise ConversationSchemaError("conversations.knowledge_scope_json 必须为规范文本或 NULL")
    try:
        return KnowledgeScopeV1.from_canonical_bytes(value.encode("utf-8", errors="strict"))
    except (KnowledgeContractError, UnicodeError):
        raise ConversationSchemaError("conversations.knowledge_scope_json 不符合当前合同") from None


def _row_to_conversation(row: PostgresRow) -> StoredConversation:
    """解码一条会话记录，包括固定知识范围。消息、事实和任务受理关系由查询窗口填充。"""
    next_sequence = _required_conversation_integer(row["next_sequence"], "conversations.next_sequence")
    if next_sequence < 0:
        raise ConversationSchemaError("conversations.next_sequence 不能为负数")
    title = _required_conversation_text(row["title"], "conversations.title")
    if title != first_question_title(title):
        raise ConversationSchemaError("conversations.title 必须是非空短文本")
    return StoredConversation(
        conversation_id=_required_conversation_reference(row["conversation_id"], "conversations.conversation_id"),
        authorization_space_ref=_required_conversation_reference(
            row["authorization_space_ref"], "conversations.authorization_space_ref"
        ),
        context_snapshot_ref=_required_conversation_reference(
            row["context_snapshot_ref"], "conversations.context_snapshot_ref"
        ),
        context_snapshot_hash=_required_conversation_reference(
            row["context_snapshot_hash"], "conversations.context_snapshot_hash"
        ),
        audit_ref=_required_conversation_reference(row["audit_ref"], "conversations.audit_ref"),
        scope_ceiling_refs=_load_scope_ceiling_refs(row["scope_ceiling_json"]),
        knowledge_scope=_load_knowledge_scope(row["knowledge_scope_json"]),
        created_at=_load_datetime(
            required_record_integer(row["created_at"], "conversations.created_at"),
            field_name="conversations.created_at",
        ),
        updated_at=_load_datetime(
            required_record_integer(row["updated_at"], "conversations.updated_at"),
            field_name="conversations.updated_at",
        ),
        deleted_at=None
        if row["deleted_at"] is None
        else _load_datetime(
            required_record_integer(row["deleted_at"], "conversations.deleted_at"),
            field_name="conversations.deleted_at",
        ),
        next_sequence=next_sequence,
        title=title,
        title_seed_message_id=optional_record_text(row["title_seed_message_id"], "conversations.title_seed_message_id"),
    )


def _required_conversation_reference(value: object, field_name: str) -> str:
    """读取并验证一个 conversations 安全引用字段。

    参数:
        value（object）表示 PostgreSQL 返回的未信任字段。
        field_name（str）表示固定表字段名。

    返回:
        str: 未经强制转换且通过安全引用约束的文本。
    """
    text = _required_conversation_text(value, field_name)
    try:
        return validate_safe_reference_text(text, field_name)
    except ValueError as exc:
        raise ConversationSchemaError(f"{field_name} 不符合安全引用约束") from exc


def _required_conversation_text(value: object, field_name: str) -> str:
    """读取 conversations 必填 TEXT 并统一为 Schema 错误。

    参数:
        value（object）表示 PostgreSQL 返回的未信任字段。
        field_name（str）表示固定表字段名。

    返回:
        str: 未经转换的 PostgreSQL TEXT。
    """
    try:
        return required_record_text(value, field_name)
    except RuntimeError as exc:
        raise ConversationSchemaError(f"{field_name} 不是 文本") from exc


def _required_conversation_integer(value: object, field_name: str) -> int:
    """读取 conversations 必填 INTEGER 并统一为 Schema 错误。

    参数:
        value（object）表示 PostgreSQL 返回的未信任字段。
        field_name（str）表示固定表字段名。

    返回:
        int: 未经转换且拒绝布尔值的 PostgreSQL INTEGER。
    """
    try:
        return required_record_integer(value, field_name)
    except RuntimeError as exc:
        raise ConversationSchemaError(f"{field_name} 不是 整数") from exc


def _load_scope_ceiling_refs(value: object) -> tuple[str, ...] | None:
    """严格读取会话创建时显式 requested Scope 的持久上限。

    参数:
        value（object）表示 ``conversations.scope_ceiling_json`` 的 PostgreSQL 原始值；``None`` 表示创建时
            未声明 requested Scope。

    返回:
        tuple[str, ...] | None: 按字典序规范化的唯一 Scope 闭集；显式空数组返回空元组，未声明返回
        ``None``。

    异常:
        ConversationSchemaError: 非文本、错误 version/kind/payload 持久化 JSON 格式、
            非字符串成员、越界、重复或非规范排序时抛出。

    安全:
        durable 上限不得被损坏数据静默放宽；因此读取只接受写入端生成的当前 kind 与规范顺序。
    """
    if value is None:
        return None
    if not isinstance(value, str):
        raise ConversationSchemaError("会话 Scope 上限 durable 字段必须是 JSON 文本或 null")
    raw_items = _load_json_array(value, expected_kind=_JSON_KIND_CONVERSATION_SCOPE_CEILING)
    if any(not isinstance(item, str) for item in raw_items):
        raise ConversationSchemaError("会话 Scope 上限 durable 数组只能包含字符串")
    try:
        validated_items = RequestedScope(scope_refs=raw_items).scope_refs
    except ValueError as exc:
        raise ConversationSchemaError("会话 Scope 上限 durable 数组不符合 wire 安全约束") from exc
    canonical = tuple(sorted(validated_items))
    if tuple(validated_items) != canonical:
        raise ConversationSchemaError("会话 Scope 上限 durable 数组必须按规范顺序保存")
    return canonical


def load_message_display(value: object) -> ConversationMessageDisplay:
    """读取完整的持久消息展示；字段顺序不影响语义，缺损字段不能由默认值补齐。"""
    payload = _load_json_object(
        required_record_text(value, "messages.display_json"), expected_kind=_JSON_KIND_MESSAGE_DISPLAY
    )
    return message_display_from_payload(payload)


def message_display_from_payload(payload: object) -> ConversationMessageDisplay:
    """消息及回执的展示投影共用完整字段校验，不补齐持久记录中的缺损字段。"""
    try:
        display = ConversationMessageDisplay.model_validate(payload)
    except ValueError as exc:
        raise ConversationSchemaError("消息展示 durable 业务结构无效") from exc
    if payload != display.model_dump(mode="json"):
        raise ConversationSchemaError("消息展示 durable 字段不完整或不符合当前格式")
    return display


def load_message_response(value: object) -> ConversationMessageData:
    """读取完整的持久幂等回执，包含原 answer、展示及其全部嵌套字段。"""
    payload = _load_json_object(
        required_record_text(value, "message_idempotency_records.response_json"),
        expected_kind=_JSON_KIND_IDEMPOTENCY_RESPONSE,
    )
    try:
        response = ConversationMessageData.model_validate(payload)
    except ValueError as exc:
        raise ConversationSchemaError("消息回执 durable 业务结构无效") from exc
    if payload != response.model_dump(mode="json"):
        raise ConversationSchemaError("消息回执 durable 字段不完整或不符合当前格式")
    return response


async def load_prepared_message_finalization(
    connection: PostgresTransaction, row: PostgresRow,
) -> PreparedMessageFinalization | None:
    """核对冻结计划原字节、回执绑定和原用户消息；不读取用户正文。"""
    if row["prepared_finalization_json"] is None:
        return None
    if row["operation"] != "message_send" or row["status"] not in {"in_progress", "unknown", "failed"}:
        raise ConversationSchemaError("消息最终计划与原 ledger 状态不符")
    try:
        plan = PreparedMessageFinalization.from_json(
            required_record_text(row["prepared_finalization_json"],
                                 "message_idempotency_records.prepared_finalization_json")
        )
        plan.verify_submission(
            authorization_space_ref=row["authorization_space_ref"], conversation_id=row["conversation_id"],
            idempotency_key_ref=row["idempotency_key_ref"], request_hash=row["request_hash"],
            execution_ref=row["execution_ref"], user_message_id=row["user_message_id"],
            message=plan.message, response=plan.response, session_fact_updates=plan.session_fact_updates,
        )
    except (ValueError, RuntimeError) as error:
        raise ConversationSchemaError("消息最终计划与原 ledger 身份不符") from error
    metadata = plan.metadata
    user = await connection.fetch_one(
        "SELECT role FROM messages WHERE authorization_space_ref=%s AND conversation_id=%s AND message_id=%s",
        (metadata.authorization_space_ref, metadata.conversation_id, metadata.user_message_id),
    )
    if user is None or user["role"] != "user":
        raise ConversationSchemaError("消息最终计划缺少原受理用户消息")
    return plan


def _row_to_message(row: PostgresRow) -> StoredMessage:
    """把 PostgreSQL 消息行转换为应用层消息对象。

    参数:
        row（PostgresRow）表示 messages 表行。

    返回:
        StoredMessage: 应用层可消费的消息记录。
    """
    return StoredMessage(
        message_id=required_record_text(row["message_id"], "messages.message_id"),
        role=MessageRole(required_record_text(row["role"], "messages.role")),
        created_at=_load_datetime(
            required_record_integer(row["created_at"], "messages.created_at"), field_name="messages.created_at"
        ),
        finish_reason=MessageFinishReason(required_record_text(row["finish_reason"], "messages.finish_reason")),
        citation_count=required_record_integer(row["citation_count"], "messages.citation_count"),
        task_count=required_record_integer(row["task_count"], "messages.task_count"),
        content_hash=optional_record_text(row["content_hash"], "messages.content_hash"),
        content_text=optional_record_text(row["content_text"], "messages.content_text"),
        display=load_message_display(row["display_json"]),
        trace_id=optional_record_text(row["trace_id"], "messages.trace_id"),
    )


def history_preview_text(role: str | None, finish_reason: str | None, message_text: str | None) -> str:
    """供 PostgreSQL 列表查询调用的历史摘要候选函数。

    参数:
        role（str | None）表示 messages.role 字段值。
        finish_reason（str | None）表示 messages.finish_reason 字段值。
        message_text（str | None）表示 messages.content_text 字段值。

    返回:
        str: 已按会话应用层统一规则整理并截断的摘要候选。

    异常:
        ValueError: 必填角色、结束原因缺失，或正文不是字符串时抛出。
    """
    if not isinstance(role, str):
        raise ValueError("messages.role 必须是字符串")
    if not isinstance(finish_reason, str):
        raise ValueError("messages.finish_reason 必须是字符串")
    if message_text is not None and (not isinstance(message_text, str)):
        raise ValueError("messages.content_text 必须是字符串或 null")
    return normalize_conversation_message_history_preview_text(
        role=MessageRole(role), content_text=message_text, finish_reason=MessageFinishReason(finish_reason)
    )


def _row_to_session_fact(row: PostgresRow) -> ConversationSessionFact:
    """把 PostgreSQL facts 行转换为应用层事实对象。

    参数:
        row（PostgresRow）表示 session_facts 表行。

    返回:
        ConversationSessionFact: 当前会话可消费的结构化事实。
    """
    raw_payload = _load_json_object(
        required_record_text(row["fact_payload_json"], "session_facts.fact_payload_json"),
        expected_kind=_JSON_KIND_SESSION_FACT,
    )
    if any((not isinstance(key, str) or not isinstance(value, str) for key, value in raw_payload.items())):
        raise ConversationSchemaError("会话事实 durable JSON 只能包含字符串键值")
    return ConversationSessionFact(
        fact_key=required_record_text(row["fact_key"], "session_facts.fact_key"),
        fact_kind=required_record_text(row["fact_kind"], "session_facts.fact_kind"),
        fact_payload=raw_payload,
        source_text_hash=required_record_text(row["source_text_hash"], "session_facts.source_text_hash"),
        updated_at=_load_datetime(
            required_record_integer(row["updated_at"], "session_facts.updated_at"),
            field_name="session_facts.updated_at",
        ),
    )
