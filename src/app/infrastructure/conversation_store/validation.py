"""校验 PostgreSQL 候选中的会话持久记录，异常数据阻止发布。

这里验证授权空间绑定、严格时间、版本化 JSON 和幂等终态，不修复也不默认填充损坏数据。
任何异常都应阻止当前数据库进入运行态。
"""

from __future__ import annotations

from app.application.conversation.contracts import ConversationOperationAdmission
from app.application.conversation.idempotency import load_message_dispatches, require_message_execution_ref
from app.infrastructure.app_schema import ConversationSchemaError
from app.infrastructure.conversation_store.attachments import validate_attachment_records
from app.infrastructure.conversation_store.business_audit import row_to_business_audit
from app.infrastructure.conversation_store.json_codec import load_datetime as _load_datetime
from app.infrastructure.conversation_store.json_codec import load_optional_datetime as _load_optional_datetime
from app.infrastructure.conversation_store.row_mapping import (
    _row_to_conversation,
    _row_to_message,
    _row_to_session_fact,
    load_message_response,
    load_prepared_message_finalization,
)
from app.infrastructure.postgres import PostgresTransaction
from app.infrastructure.postgres.values import required_record_text
from app.infrastructure.task_store.validation import validate_task_records
from app.schemas.context import IdentitySource


async def validate_durable_records(connection: PostgresTransaction) -> None:
    """逐行验证会话持久格式、时间关系与附件原件完整性。

    参数:
        connection（PostgresTransaction）表示当前离线复核连接。

    会话、消息、会话事实、幂等终态和附件原件都会影响后续请求；时间列类型或范围非法、时间逆序、
    坏 JSON、业务 Schema 不可解析或原件字节不完整均会阻止恢复候选发布。本函数只读验证，
    不删除或替换损坏状态。
    """
    await _validate_conversation_rows(connection)
    try:
        for row in await connection.fetch_all("SELECT * FROM business_audit_events"):
            row_to_business_audit(row)
        await _validate_operation_admission_records(connection)
        for row in await connection.fetch_all("SELECT * FROM messages"):
            _row_to_message(row)
        for row in await connection.fetch_all("SELECT * FROM session_facts"):
            _row_to_session_fact(row)
        await _validate_message_execution_records(connection)
        await validate_attachment_records(connection)
        await validate_task_records(connection)
        await _validate_business_audit_links(connection)
    except ConversationSchemaError:
        raise
    except Exception as exc:
        raise ConversationSchemaError("PostgreSQL 持久记录格式或内容完整性无效") from exc


async def _validate_message_execution_records(connection: PostgresTransaction) -> None:
    """一次读取幂等行，核对执行身份、时间、终态响应及原外呼与最终计划；不采用或重发请求。"""
    for row in await connection.fetch_all("SELECT * FROM message_idempotency_records"):
        try:
            require_message_execution_ref(
                required_record_text(row["execution_ref"], "message_idempotency_records.execution_ref")
            )
        except ValueError as exc:
            raise ConversationSchemaError("消息幂等 durable execution_ref 不符合安全约束") from exc
        created_at = _load_datetime(row["created_at"], field_name="message_idempotency_records.created_at")
        updated_at = _load_datetime(row["updated_at"], field_name="message_idempotency_records.updated_at")
        heartbeat_at = _load_optional_datetime(
            row["heartbeat_at"], field_name="message_idempotency_records.heartbeat_at"
        )
        expires_at = _load_optional_datetime(row["expires_at"], field_name="message_idempotency_records.expires_at")
        if updated_at < created_at:
            raise ConversationSchemaError("message_idempotency_records.updated_at 早于 created_at")
        if heartbeat_at is not None and heartbeat_at < created_at:
            raise ConversationSchemaError("message_idempotency_records.heartbeat_at 早于 created_at")
        if heartbeat_at is not None and expires_at is not None and (expires_at <= heartbeat_at):
            raise ConversationSchemaError("message_idempotency_records.expires_at 未晚于 heartbeat_at")
        if row["response_json"] is not None:
            if required_record_text(row["status"], "message_idempotency_records.status") != "completed":
                raise ConversationSchemaError("非 completed 幂等记录不得保存 response_json")
            load_message_response(row["response_json"])
        elif row["status"] == "completed":
            raise ConversationSchemaError("completed 幂等记录缺少 durable response_json")
        calls = () if row["dispatches_json"] is None else load_message_dispatches(row["dispatches_json"])
        if row["status"] == "unknown" and not calls:
            raise ConversationSchemaError("未知消息执行缺少原外呼身份")
        await load_prepared_message_finalization(connection, row)


async def _validate_conversation_rows(connection: PostgresTransaction) -> None:
    """通过正式核心映射器验证全部 conversations 行及时间关系。

    参数:
        connection（PostgresTransaction）表示已通过当前精确结构识别的恢复候选复核连接。

    异常:
        ConversationSchemaError: 核心引用、PostgreSQL 类型、Scope、序号或时间关系不符合当前合同时抛出。
    """
    for row in await connection.fetch_all("SELECT * FROM conversations"):
        conversation = _row_to_conversation(row)
        if conversation.updated_at < conversation.created_at:
            raise ConversationSchemaError("conversations.updated_at 早于 created_at")
        if conversation.deleted_at is not None and not (
            conversation.created_at <= conversation.deleted_at <= conversation.updated_at
        ):
            raise ConversationSchemaError("conversations.deleted_at 超出创建与更新时间范围")


async def _validate_business_audit_links(connection: PostgresTransaction) -> None:
    """验证每个会话恰有关联一条 business creation 或 operation admission。

    参数:
        connection（PostgresTransaction）表示待发布候选的校验事务连接。

    返回:
        None: 会话与创建审计一一对应且字段关系完整时不产生额外值。

    异常:
        ConversationSchemaError: 创建审计类别缺失/重复/错绑，或审计脱离会话时抛出。
    """
    invalid_conversation = await connection.fetch_one(
        """
        SELECT 1 FROM conversations AS conversation
        LEFT JOIN business_audit_events AS audit ON audit.audit_ref = conversation.audit_ref
        LEFT JOIN conversation_operation_admissions AS admission ON admission.audit_ref = conversation.audit_ref
        WHERE (audit.audit_ref IS NULL AND admission.audit_ref IS NULL)
           OR (audit.audit_ref IS NOT NULL AND admission.audit_ref IS NOT NULL)
           OR (audit.audit_ref IS NOT NULL AND (
                audit.event_type != 'conversation_created' OR audit.result != 'succeeded'
                OR audit.authorization_space_ref != conversation.authorization_space_ref
                OR audit.object_ref != conversation.conversation_id))
           OR (admission.audit_ref IS NOT NULL AND (
                admission.authorization_space_ref != conversation.authorization_space_ref
                OR admission.conversation_id != conversation.conversation_id))
        LIMIT 1
        """
    )
    if invalid_conversation is not None:
        raise ConversationSchemaError("会话缺少一一对应的完整成功创建审计")
    unattached_creation = await connection.fetch_one(
        """
        SELECT 1 FROM business_audit_events AS audit
        LEFT JOIN conversations AS conversation
          ON conversation.audit_ref = audit.audit_ref
         AND conversation.authorization_space_ref = audit.authorization_space_ref
         AND conversation.conversation_id = audit.object_ref
        WHERE audit.event_type = 'conversation_created' AND conversation.audit_ref IS NULL
        LIMIT 1
        """
    )
    if unattached_creation is not None:
        raise ConversationSchemaError("成功创建审计不得脱离对应会话")
    unattached_operation = await connection.fetch_one(
        """
        SELECT 1 FROM conversation_operation_admissions AS admission
        LEFT JOIN conversations AS conversation
          ON conversation.audit_ref = admission.audit_ref
         AND conversation.authorization_space_ref = admission.authorization_space_ref
         AND conversation.conversation_id = admission.conversation_id
        WHERE conversation.audit_ref IS NULL
        LIMIT 1
        """
    )
    if unattached_operation is not None:
        raise ConversationSchemaError("作业会话受理审计不得脱离对应会话")


async def _validate_operation_admission_records(connection: PostgresTransaction) -> None:
    """一次读取受理记录及关联会话时间，验证字段合同和原截止；不按记录重复查询会话。"""
    for row in await connection.fetch_all("""
        SELECT admission.*, conversation.created_at AS conversation_created_at
        FROM conversation_operation_admissions AS admission
        LEFT JOIN conversations AS conversation
          ON conversation.authorization_space_ref = admission.authorization_space_ref
         AND conversation.conversation_id = admission.conversation_id
    """):
        identity_source = required_record_text(
            row["identity_source"], "conversation_operation_admissions.identity_source"
        )
        if identity_source != "workbench":
            raise ConversationSchemaError("作业会话受理认证来源无效")
        identity_source_value: IdentitySource = "workbench"
        admission = ConversationOperationAdmission(
            audit_ref=required_record_text(row["audit_ref"], "conversation_operation_admissions.audit_ref"),
            run_ref=required_record_text(row["run_ref"], "conversation_operation_admissions.run_ref"),
            target_digest=required_record_text(row["target_digest"], "conversation_operation_admissions.target_digest"),
            scenario_ref=required_record_text(row["scenario_ref"], "conversation_operation_admissions.scenario_ref"),
            identity_source=identity_source_value,
            principal_id=required_record_text(row["principal_id"], "conversation_operation_admissions.principal_id"),
            auth_session_ref=required_record_text(
                row["auth_session_ref"], "conversation_operation_admissions.auth_session_ref"
            ),
            organization_context_ref=required_record_text(
                row["organization_context_ref"], "conversation_operation_admissions.organization_context_ref"
            ),
            original_deadline=_load_datetime(
                row["original_deadline"], field_name="conversation_operation_admissions.original_deadline"
            ),
        )
        required_record_text(
            row["authorization_space_ref"], "conversation_operation_admissions.authorization_space_ref"
        )
        required_record_text(row["conversation_id"], "conversation_operation_admissions.conversation_id")
        if row["conversation_created_at"] is None or admission.original_deadline <= _load_datetime(
            row["conversation_created_at"], field_name="conversations.created_at"
        ):
            raise ConversationSchemaError("作业会话原截止必须晚于受理会话创建时间")
