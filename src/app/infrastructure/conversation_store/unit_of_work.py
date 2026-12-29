"""把容量与预算检查、owner 可见性、消息序号、事实和幂等终态提交封装为原子工作单元。

本模块唯一编排跨表业务写事务：容量/会话预算检查、owner 可见性、消息序号、事实及幂等终态
必须在同一短事务内成功或整体回滚。它不负责幂等预占/心跳，也不打开外部 adapter。
"""

from __future__ import annotations

from collections.abc import Sequence
from datetime import datetime

from app.application.business_audit import (
    BusinessAuditEventType,
    BusinessAuditRecord,
    BusinessAuditResult,
    require_business_audit_binding,
)
from app.application.conversation.contracts import ConversationOperationAdmission, StoredConversation, StoredMessage
from app.application.conversation.durable_json import JSON_KIND_IDEMPOTENCY_RESPONSE as _JSON_KIND_IDEMPOTENCY_RESPONSE
from app.application.conversation.durable_json import dump_versioned_json as _dump_versioned_json
from app.application.conversation.errors import (
    conversation_limit_reached_error,
    message_execution_commit_error,
    translate_task_errors,
)
from app.application.conversation.finalization import content_hash
from app.application.conversation.idempotency import (
    MESSAGE_SEND_IDEMPOTENCY_OPERATION,
    message_idempotency_binding_required,
    message_idempotency_completion_required,
    require_message_execution_ref,
)
from app.application.conversation.message_finalization import PreparedMessageFinalization
from app.application.conversation.session_facts import ConversationSessionFact
from app.application.tasks.models import TaskMessageCommit, TaskOwner
from app.infrastructure.conversation_store.business_audit import insert_business_audit
from app.infrastructure.conversation_store.idempotency_rows import message_idempotency_logical_time_from_row
from app.infrastructure.conversation_store.json_codec import dump_datetime as _dump_datetime
from app.infrastructure.conversation_store.json_codec import load_datetime as _load_datetime
from app.infrastructure.conversation_store.json_codec import load_optional_datetime as _load_optional_datetime
from app.infrastructure.conversation_store.maintenance import ConversationMaintenanceMixin
from app.infrastructure.conversation_store.persistence import (
    _append_message,
    _insert_conversation_records,
    _require_conversation,
    _upsert_fact,
)
from app.infrastructure.postgres import PostgresTransaction
from app.infrastructure.postgres.values import (
    optional_record_integer,
    required_record_integer,
)
from app.infrastructure.task_locks import lock_conversation, lock_knowledge_projection
from app.infrastructure.task_store.store import require_current_task_projections
from app.schemas.common import now_utc
from app.schemas.conversation import (
    ConversationMessageData,
    ConversationMessageDisplay,
    MessageFinishReason,
    MessageRole,
)


class ConversationUnitOfWorkMixin(ConversationMaintenanceMixin):
    """实现必须跨多张表原子提交的会话写入工作单元。

    职责:
        原子创建会话、绑定恰好一条用户消息到当前幂等 execution，并在最终提交中同时写入助手消息、
        会话事实与幂等终态，保证强杀或接管后不会产生重复业务结果。

    边界:
        本 mixin 不预占、接管或 heartbeat 幂等执行权，不执行模型/工具调用或周期清理；所有 SQL 只针对
        启动时已验证的当前表执行，不创建或修改结构。调用前的请求租约顺序属于应用层 coordinator，
        幂等状态裁决属于 idempotency mixin。

    实现约束:
        写入在短事务内依次取得知识投影共享屏障、会话身份锁和已有会话行锁，并限定可信 owner；容量/会话预算、execution
        ref CAS、消息序号和事实变更任一失败都必须整体回滚，不允许部分提交。
    """

    async def add_conversation(self, conversation: StoredConversation, creation_audit: BusinessAuditRecord) -> None:
        """创建会话记录。

        参数:
            conversation（StoredConversation）表示应用层生成的新会话记录。
            creation_audit（BusinessAuditRecord）表示与会话同事务提交的完整成功创建审计。

        返回:
            None: 本方法只写入 PostgreSQL。

        异常:
            ConversationServiceError: 创建会话所需的消息容量已经达到硬上限时抛出。
        """
        require_business_audit_binding(
            creation_audit,
            event_type=BusinessAuditEventType.CONVERSATION_CREATED,
            result=BusinessAuditResult.SUCCEEDED,
            authorization_space_ref=conversation.authorization_space_ref,
            object_ref=conversation.conversation_id,
            audit_ref=conversation.audit_ref,
        )
        async with self._connect() as connection:
            await lock_knowledge_projection(connection, shared=True)
            await lock_conversation(connection, conversation.authorization_space_ref, conversation.conversation_id)
            await self._ensure_initial_conversation_capacity(connection, conversation)
            await insert_business_audit(connection, creation_audit)
            await _insert_conversation_records(connection, conversation)

    async def add_operation_conversation(
        self, conversation: StoredConversation, admission: ConversationOperationAdmission
    ) -> None:
        """同一事务创建会话和已受理作业审计事实，不生成前台成员操作审计。"""
        if (
            type(admission) is not ConversationOperationAdmission
            or admission.audit_ref != conversation.audit_ref
            or admission.original_deadline <= conversation.created_at
        ):
            raise ValueError("作业会话与原受理审计绑定无效")
        async with self._connect() as connection:
            await lock_knowledge_projection(connection, shared=True)
            await lock_conversation(connection, conversation.authorization_space_ref, conversation.conversation_id)
            await self._ensure_initial_conversation_capacity(connection, conversation)
            await _insert_conversation_records(connection, conversation)
            await connection.execute(
                (
                    "\n                INSERT INTO conversation_operation_admissions (\n           "
                    "         authorization_space_ref, conversation_id, audit_ref, run_ref, "
                    "target_digest, scenario_ref,\n                    identity_source, "
                    "principal_id, auth_session_ref, organization_context_ref, "
                    "original_deadline\n                ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, "
                    "%s, %s, %s)\n                "
                ),
                (
                    conversation.authorization_space_ref,
                    conversation.conversation_id,
                    admission.audit_ref,
                    admission.run_ref,
                    admission.target_digest,
                    admission.scenario_ref,
                    admission.identity_source,
                    admission.principal_id,
                    admission.auth_session_ref,
                    admission.organization_context_ref,
                    _dump_datetime(admission.original_deadline),
                ),
            )

    async def _ensure_initial_conversation_capacity(
        self, connection: PostgresTransaction, conversation: StoredConversation
    ) -> None:
        """统一在会话创建工作单元中核对容量门禁与初始消息上限。"""
        await self._ensure_capacity_allows_new_write(connection)
        if len(conversation.messages) > self._governance_policy.conversation_max_messages:
            raise conversation_limit_reached_error()

    async def append_user_message_and_bind_idempotency(
        self,
        *,
        authorization_space_ref: str,
        conversation_id: str,
        message: StoredMessage,
        operation: str | None,
        idempotency_key_ref: str | None,
        request_hash: str | None,
        execution_ref: str,
    ) -> None:
        """先校验执行引用，再在独立事务中提交用户消息；任务受理复用已有事务。"""
        execution_ref = require_message_execution_ref(execution_ref)
        async with self._connect() as connection:
            await lock_knowledge_projection(connection, shared=True)
            await lock_conversation(connection, authorization_space_ref, conversation_id)
            await self._append_user_message_in_transaction(
                connection,
                authorization_space_ref=authorization_space_ref,
                conversation_id=conversation_id,
                message=message,
                operation=operation,
                idempotency_key_ref=idempotency_key_ref,
                request_hash=request_hash,
                execution_ref=execution_ref,
            )

    async def _append_user_message_in_transaction(
        self,
        connection: PostgresTransaction,
        *,
        authorization_space_ref: str,
        conversation_id: str,
        message: StoredMessage,
        operation: str | None,
        idempotency_key_ref: str | None,
        request_hash: str | None,
        execution_ref: str,
    ) -> None:
        """调用方拥有写事务；消息、幂等绑定和任务推进一起提交或回滚。"""
        execution_ref = require_message_execution_ref(execution_ref)
        bind_idempotency = message_idempotency_binding_required(
            operation=operation, idempotency_key_ref=idempotency_key_ref, request_hash=request_hash
        )
        await self._ensure_capacity_allows_new_write(connection)
        row = await _require_conversation(connection, authorization_space_ref, conversation_id)
        await self._ensure_message_execution_budget(connection, authorization_space_ref, conversation_id)
        await _append_message(connection, authorization_space_ref, conversation_id, message)
        updated_at = max(
            _load_datetime(
                required_record_integer(row["updated_at"], "conversations.updated_at"),
                field_name="conversations.updated_at",
            ),
            message.created_at,
        )
        await connection.execute(
            (
                "\n            UPDATE conversations\n            SET updated_at = %s\n          "
                "  WHERE authorization_space_ref = %s AND conversation_id = %s\n            "
            ),
            (_dump_datetime(updated_at), authorization_space_ref, conversation_id),
        )
        if not bind_idempotency:
            return
        assert operation is not None and idempotency_key_ref is not None and (request_hash is not None)
        idempotency_row = await connection.fetch_one(
            (
                "\n            SELECT heartbeat_at, expires_at, created_at, updated_at\n       "
                "     FROM message_idempotency_records\n            WHERE "
                "authorization_space_ref = %s AND conversation_id = %s\n              AND "
                "operation = %s AND idempotency_key_ref = %s\n              AND request_hash "
                "= %s AND execution_ref = %s\n              AND status = 'in_progress'\n       "
                "     "
            ),
            (authorization_space_ref, conversation_id, operation, idempotency_key_ref, request_hash, execution_ref),
        )
        if idempotency_row is None:
            raise message_execution_commit_error()
        bind_time = message_idempotency_logical_time_from_row(idempotency_row, now_utc())
        expires_at = _load_optional_datetime(
            optional_record_integer(idempotency_row["expires_at"], "message_idempotency_records.expires_at"),
            field_name="message_idempotency_records.expires_at",
        )
        if expires_at is None or expires_at <= bind_time:
            raise message_execution_commit_error()
        bind_time_us = _dump_datetime(bind_time)
        cursor = await connection.execute(
            (
                "\n            UPDATE message_idempotency_records\n            SET "
                "user_message_id = %s, updated_at = %s\n            WHERE "
                "authorization_space_ref = %s AND conversation_id = %s\n              AND "
                "operation = %s\n              AND idempotency_key_ref = %s\n              AND "
                "request_hash = %s\n              AND status = 'in_progress'\n              "
                "AND execution_ref = %s\n              AND expires_at > %s\n            "
            ),
            (
                message.message_id,
                bind_time_us,
                authorization_space_ref,
                conversation_id,
                operation,
                idempotency_key_ref,
                request_hash,
                execution_ref,
                bind_time_us,
            ),
        )
        if cursor != 1:
            raise message_execution_commit_error()

    async def commit_task_message(
        self, connection: PostgresTransaction, owner: TaskOwner, submission: TaskMessageCommit
    ) -> None:
        """复用会话容量和幂等租约检查；不在任务工作单元中另开事务。"""
        await self._append_user_message_in_transaction(
            connection,
            authorization_space_ref=owner.namespace,
            conversation_id=submission.conversation_id,
            message=StoredMessage(
                message_id=submission.message_id,
                role=MessageRole.USER,
                created_at=submission.created_at,
                finish_reason=MessageFinishReason.COMPLETED,
                content_hash=content_hash(submission.text),
                content_text=submission.text,
                display=ConversationMessageDisplay(attachments=list(submission.attachments)),
                trace_id=submission.trace_id,
            ),
            operation=MESSAGE_SEND_IDEMPOTENCY_OPERATION if submission.idempotency_key_ref is not None else None,
            idempotency_key_ref=submission.idempotency_key_ref,
            request_hash=submission.request_hash,
            execution_ref=submission.execution_ref,
        )

    async def append_assistant_message_and_complete_idempotency(
        self,
        *,
        authorization_space_ref: str,
        conversation_id: str,
        message: StoredMessage,
        operation: str | None,
        idempotency_key_ref: str | None,
        request_hash: str | None,
        user_message_id: str | None,
        response: ConversationMessageData | None,
        session_fact_updates: Sequence[ConversationSessionFact] = (),
        execution_ref: str,
        prepared_finalization_json: str | None = None,
        recover_prepared: bool = False,
    ) -> None:
        """原子追加助手消息、会话事实并完成消息发送幂等记录。

        参数:
            authorization_space_ref（str）表示可信 owner 标识。
            conversation_id（str）表示目标会话引用。
            message（StoredMessage）表示已通过应用层治理的助手消息。
            operation（str | None）表示幂等操作名；为空时不更新幂等记录。
            idempotency_key_ref（str | None）表示应用层按消息主体分区派生的内部幂等键；为空时不更新记录。
            request_hash（str | None）表示规范化请求体摘要；为空时不更新幂等记录。
            user_message_id（str | None）表示当前请求对应的用户消息引用；为空时不更新幂等记录。
            response（ConversationMessageData | None）表示可复用的公开成功响应；为空时不更新幂等记录。
            session_fact_updates（Sequence[ConversationSessionFact]）表示消息响应成功后应写入的会话事实。
            execution_ref（str）表示原唯一执行引用；普通完成核验有效租约，冻结结果恢复核验原计划身份。

        返回:
            None: 助手消息、会话事实和幂等完成状态在同一 PostgreSQL 事务中提交。

        异常:
            ConversationServiceError: 会话不存在，或 execution 已过期、失权时抛出。
        """
        execution_ref = require_message_execution_ref(execution_ref)
        complete_idempotency = message_idempotency_completion_required(
            operation=operation,
            idempotency_key_ref=idempotency_key_ref,
            request_hash=request_hash,
            user_message_id=user_message_id,
            response=response,
        )
        fact_updates = tuple(session_fact_updates)
        response_json = (
            _dump_versioned_json(_JSON_KIND_IDEMPOTENCY_RESPONSE, response.model_dump(mode="json"))
            if response is not None
            else None
        )
        incoming_plan = (
            None
            if prepared_finalization_json is None
            else PreparedMessageFinalization.from_json(prepared_finalization_json)
        )
        async with self._connect() as connection:
            await lock_knowledge_projection(connection, shared=True)
            row = await _require_conversation(connection, authorization_space_ref, conversation_id, for_update=True)
            with translate_task_errors():
                await require_current_task_projections(
                    connection,
                    namespace=authorization_space_ref,
                    conversation_id=conversation_id,
                    references=(
                        (card.task_ref, card.task_round_number)
                        for card in message.display.cards
                        if card.task_ref is not None and card.task_round_number is not None
                    ),
                )
            commit_time = now_utc()
            idempotency_commit_time: datetime | None = None
            prepared = None
            if complete_idempotency:
                assert operation is not None and idempotency_key_ref is not None and (request_hash is not None)
                if prepared_finalization_json is not None:
                    prepared = incoming_plan
                    assert prepared is not None
                    prepared.verify_submission(
                        authorization_space_ref=authorization_space_ref,
                        conversation_id=conversation_id,
                        idempotency_key_ref=idempotency_key_ref,
                        request_hash=request_hash,
                        execution_ref=execution_ref,
                        user_message_id=user_message_id,
                        message=message,
                        response=response,
                        session_fact_updates=fact_updates,
                    )
                idempotency_row = await connection.fetch_one(
                    (
                        "\n                    SELECT heartbeat_at, expires_at, created_at, "
                        "updated_at, prepared_finalization_json,\n                           "
                        "status,user_message_id,assistant_message_id\n                    FROM "
                        "message_idempotency_records\n                    WHERE "
                        "authorization_space_ref = %s AND conversation_id = %s\n                      "
                        "AND operation = %s AND idempotency_key_ref = %s\n                      AND "
                        "request_hash = %s AND execution_ref = %s\n                    "
                    ),
                    (
                        authorization_space_ref,
                        conversation_id,
                        operation,
                        idempotency_key_ref,
                        request_hash,
                        execution_ref,
                    ),
                )
                if idempotency_row is None:
                    raise message_execution_commit_error()
                if (
                    prepared is not None
                    and idempotency_row["status"] == "completed"
                    and (
                        idempotency_row["user_message_id"] == user_message_id
                        and idempotency_row["assistant_message_id"] == message.message_id
                    )
                ):
                    return
                if idempotency_row["status"] not in (
                    {"in_progress", "unknown", "failed"} if recover_prepared else {"in_progress"}
                ):
                    raise message_execution_commit_error()
                idempotency_commit_time = message_idempotency_logical_time_from_row(idempotency_row, commit_time)
                expires_at = _load_optional_datetime(
                    optional_record_integer(idempotency_row["expires_at"], "message_idempotency_records.expires_at"),
                    field_name="message_idempotency_records.expires_at",
                )
                if idempotency_row["prepared_finalization_json"] != prepared_finalization_json or (
                    recover_prepared and prepared_finalization_json is None
                ):
                    raise message_execution_commit_error()
                if prepared is not None and row["next_sequence"] != prepared.metadata.expected_next_sequence:
                    raise message_execution_commit_error()
                if not recover_prepared and (expires_at is None or expires_at <= idempotency_commit_time):
                    raise message_execution_commit_error()
            await self._ensure_final_message_budget(connection, authorization_space_ref, conversation_id)
            await _append_message(connection, authorization_space_ref, conversation_id, message)
            next_sequence = 1 + required_record_integer(row["next_sequence"], "conversations.next_sequence")
            for fact in fact_updates:
                await _upsert_fact(connection, authorization_space_ref, conversation_id, fact)
            latest_fact_updated_at = max((fact.updated_at for fact in fact_updates), default=commit_time)
            updated_at = max(
                _load_datetime(
                    required_record_integer(row["updated_at"], "conversations.updated_at"),
                    field_name="conversations.updated_at",
                ),
                message.created_at,
                commit_time,
                latest_fact_updated_at,
            )
            await connection.execute(
                (
                    "\n                UPDATE conversations\n                SET next_sequence = "
                    "%s, updated_at = %s\n                WHERE authorization_space_ref = %s AND "
                    "conversation_id = %s\n                "
                ),
                (next_sequence, _dump_datetime(updated_at), authorization_space_ref, conversation_id),
            )
            if not complete_idempotency:
                return
            assert operation is not None and idempotency_key_ref is not None and (request_hash is not None)
            assert user_message_id is not None and response is not None and (response_json is not None)
            assert idempotency_commit_time is not None
            idempotency_commit_time_us = _dump_datetime(idempotency_commit_time)
            cursor = await connection.execute(
                (
                    "\n                UPDATE message_idempotency_records\n                SET "
                    "status = 'completed',\n                    user_message_id = %s,\n            "
                    "        assistant_message_id = %s,\n                    response_json = %s, "
                    "prepared_finalization_json = NULL,\n                    updated_at = %s\n     "
                    "           WHERE authorization_space_ref = %s AND conversation_id = %s\n     "
                    "             AND operation = %s\n                  AND idempotency_key_ref = "
                    "%s\n                  AND request_hash = %s\n                  AND (status = "
                    "'in_progress' OR (%s AND status IN ('unknown','failed')))\n                  "
                    "AND execution_ref = %s\n                  AND (%s OR expires_at > %s)\n       "
                    "         "
                ),
                (
                    user_message_id,
                    response.message_id,
                    response_json,
                    idempotency_commit_time_us,
                    authorization_space_ref,
                    conversation_id,
                    operation,
                    idempotency_key_ref,
                    request_hash,
                    recover_prepared,
                    execution_ref,
                    recover_prepared,
                    idempotency_commit_time_us,
                ),
            )
            if cursor != 1:
                raise message_execution_commit_error()
