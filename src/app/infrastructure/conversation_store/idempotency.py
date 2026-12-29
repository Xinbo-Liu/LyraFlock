"""以 owner、会话、操作和键引用联合限定消息幂等记录。

预占、派发和准备先锁定会话及目标幂等行，失败和续权使用 execution_ref CAS；
最终跨表提交由 unit_of_work 单独拥有。
"""

from __future__ import annotations

from datetime import timedelta

from agent_contracts.runtime.execution_dispatch import ExternalCallDispatch
from app.application.conversation.contracts import MessageFinalizationMetadata, MessageProjectionRecovery
from app.application.conversation.errors import (
    ConversationServiceError,
    message_execution_commit_error,
    translate_task_errors,
)
from app.application.conversation.idempotency import (
    MessageIdempotencyReservation,
    MessageSubmission,
    dump_message_dispatches,
    load_message_dispatches,
    message_projection_recoverable,
    renewed_message_idempotency_expiry,
    require_message_execution_ref,
)
from app.application.conversation.message_finalization import (
    PreparedMessageFinalization,
    read_message_finalization_metadata,
)
from app.infrastructure.app_schema import ConversationSchemaError
from app.infrastructure.conversation_store.idempotency_rows import message_idempotency_logical_time_from_row
from app.infrastructure.conversation_store.json_codec import dump_datetime as _dump_datetime
from app.infrastructure.conversation_store.json_codec import load_datetime as _load_datetime
from app.infrastructure.conversation_store.json_codec import load_optional_datetime as _load_optional_datetime
from app.infrastructure.conversation_store.maintenance_sql import delete_expired_message_idempotency
from app.infrastructure.conversation_store.persistence import _require_conversation
from app.infrastructure.conversation_store.row_mapping import load_message_response, load_prepared_message_finalization
from app.infrastructure.conversation_store.runtime_host import ConversationStoreRuntimeHost
from app.infrastructure.postgres import PostgresTransaction
from app.infrastructure.postgres.values import (
    optional_record_integer,
    optional_record_text,
    required_record_integer,
    required_record_text,
)
from app.infrastructure.task_locks import lock_conversation, lock_knowledge_projection
from app.infrastructure.task_store.store import require_current_task_projections
from app.schemas.common import now_utc
from app.schemas.response import ErrorCode

_RESERVATION_COLUMNS = """request_hash, status, user_message_id, created_at, expires_at,
    CASE WHEN status='completed' AND request_hash=%s THEN response_json END AS response_json,
    dispatches_json IS NOT NULL AS has_dispatches, prepared_finalization_json IS NOT NULL AS has_prepared"""


class ConversationIdempotencyMixin(ConversationStoreRuntimeHost):
    """实现幂等执行权状态机的 PostgreSQL 原子裁决。

    职责:
        在 owner-qualified 会话内完成幂等预占、已完成响应回放、同请求 stale takeover、失败标记和
        heartbeat 续权，并以 ``execution_ref`` CAS 区分当前执行者与已经失权的旧执行。

    边界:
        本 mixin 只管理 ``message_idempotency_records`` 状态及其会话可见性，不绑定用户消息、不提交
        助手结果，也不拥有请求租约；跨表最终提交由 ``ConversationUnitOfWorkMixin`` 负责。

    实现约束:
        状态转换在短事务内依次取得知识投影共享屏障、会话身份锁和已有会话行锁。读取与更新始终
        限定 owner 与 conversation；逐记录裁决再核对操作、幂等键及 execution_ref，失权执行不得恢复提交资格。
    """

    async def reserve_message_idempotency(
        self,
        *,
        authorization_space_ref: str,
        conversation_id: str,
        operation: str,
        idempotency_key_ref: str,
        request_hash: str,
        retention_seconds: int,
        execution_ref: str,
        in_progress_ttl_seconds: int = 180,
    ) -> MessageIdempotencyReservation:
        """预占或读取消息发送幂等记录。

        参数:
            authorization_space_ref（str）表示可信 owner 标识。
            conversation_id（str）表示目标会话引用。
            operation（str）表示幂等操作名。
            idempotency_key_ref（str）表示应用层按消息主体分区派生的内部幂等键。
            request_hash（str）表示规范化请求体摘要。
            retention_seconds（int）表示过期记录保留秒数。
            execution_ref（str）表示本次预占或 stale takeover 的 execution 引用。
            in_progress_ttl_seconds（int）表示处理中 execution 有效秒数。

        返回:
            MessageIdempotencyReservation: 新预占、已完成复用、冲突或处理中状态。

        异常:
            ConversationServiceError: 会话不存在或已删除时抛出。
        """
        execution_ref = require_message_execution_ref(execution_ref)
        async with self._connect() as connection:
            await lock_knowledge_projection(connection, shared=True)
            await _require_conversation(connection, authorization_space_ref, conversation_id, for_update=True)
            key = (authorization_space_ref, conversation_id, operation, idempotency_key_ref)
            row = await connection.fetch_one(
                f"""SELECT {_RESERVATION_COLUMNS}, heartbeat_at, updated_at FROM message_idempotency_records
                    WHERE authorization_space_ref=%s AND conversation_id=%s AND operation=%s AND idempotency_key_ref=%s
                    FOR UPDATE""",
                (request_hash, *key),
            )
            observed_at = now_utc()
            if row is not None and await delete_expired_message_idempotency(
                connection, retention_seconds, current_time=observed_at, key=key
            ):
                row = None
            observed_at_us = _dump_datetime(observed_at)
            expires_at_us = _dump_datetime(
                renewed_message_idempotency_expiry(
                    None, logical_at=observed_at, in_progress_ttl_seconds=in_progress_ttl_seconds
                )
            )
            if row is None:
                await connection.execute(
                    (
                        "\n                    INSERT INTO message_idempotency_records (\n             "
                        "           conversation_id,\n                        "
                        "authorization_space_ref,\n                        operation,\n                "
                        "        idempotency_key_ref,\n                        request_hash,\n         "
                        "               status,\n                        execution_ref,\n              "
                        "          attempt_count,\n                        heartbeat_at,\n             "
                        "           expires_at,\n                        created_at,\n                 "
                        "       updated_at\n                    )\n                    VALUES (%s, %s, "
                        "%s, %s, %s, 'in_progress', %s, 1, %s, %s, %s, %s)\n                    "
                    ),
                    (
                        conversation_id,
                        authorization_space_ref,
                        operation,
                        idempotency_key_ref,
                        request_hash,
                        execution_ref,
                        observed_at_us,
                        expires_at_us,
                        observed_at_us,
                        observed_at_us,
                    ),
                )
                return MessageIdempotencyReservation(status="reserved", accepted_at=observed_at)
            if row["status"] == "abandoned":
                return MessageIdempotencyReservation(
                    status="aborted",
                    accepted_at=_load_datetime(
                        required_record_integer(row["created_at"], "message_idempotency_records.created_at"),
                        field_name="message_idempotency_records.created_at",
                    ),
                )
            if required_record_text(row["request_hash"], "message_idempotency_records.request_hash") != request_hash:
                return MessageIdempotencyReservation(status="conflict")
            status = required_record_text(row["status"], "message_idempotency_records.status")
            user_message_id = optional_record_text(
                row["user_message_id"], "message_idempotency_records.user_message_id"
            )
            accepted_at = _load_datetime(
                required_record_integer(row["created_at"], "message_idempotency_records.created_at"),
                field_name="message_idempotency_records.created_at",
            )
            if status == "completed" and row["response_json"] is not None:
                response = load_message_response(row["response_json"])
                return MessageIdempotencyReservation(
                    status="replay", response=response, user_message_id=user_message_id, accepted_at=accepted_at
                )
            if row["has_prepared"]:
                return MessageIdempotencyReservation(
                    status="prepared", user_message_id=user_message_id, accepted_at=accepted_at
                )
            if row["has_dispatches"]:
                return MessageIdempotencyReservation(
                    status="in_progress", user_message_id=user_message_id, accepted_at=accepted_at
                )
            expires_at = _load_optional_datetime(
                optional_record_integer(row["expires_at"], "message_idempotency_records.expires_at"),
                field_name="message_idempotency_records.expires_at",
            )
            logical_at = message_idempotency_logical_time_from_row(row, observed_at)
            if status == "in_progress" and expires_at is not None and (expires_at > logical_at):
                return MessageIdempotencyReservation(
                    status="in_progress", user_message_id=user_message_id, accepted_at=accepted_at
                )
            logical_at_us = _dump_datetime(logical_at)
            expires_at_us = _dump_datetime(
                renewed_message_idempotency_expiry(
                    expires_at, logical_at=logical_at, in_progress_ttl_seconds=in_progress_ttl_seconds
                )
            )
            await connection.execute(
                (
                    "\n                UPDATE message_idempotency_records\n                SET "
                    "status = 'in_progress',\n                    execution_ref = %s,\n            "
                    "        attempt_count = attempt_count + 1,\n                    heartbeat_at "
                    "= %s,\n                    expires_at = %s,\n                    updated_at = "
                    "%s\n                WHERE authorization_space_ref = %s AND conversation_id = "
                    "%s\n                  AND operation = %s AND idempotency_key_ref = %s\n       "
                    "         "
                ),
                (execution_ref, logical_at_us, expires_at_us, logical_at_us, *key),
            )
            return MessageIdempotencyReservation(
                status="takeover", user_message_id=user_message_id, accepted_at=accepted_at
            )

    async def read_message_submission(
        self, *, authorization_space_ref: str, conversation_id: str, operation: str, idempotency_key_ref: str
    ) -> MessageSubmission | None:
        """读取同 owner、会话和 token 键的原关联，不读取知识响应缓存。"""
        async with self._connect(read_only=True) as connection:
            await _require_conversation(connection, authorization_space_ref, conversation_id)
            row = await connection.fetch_one(
                (
                    "SELECT status,user_message_id,assistant_message_id,created_at FROM "
                    "message_idempotency_records WHERE authorization_space_ref=%s AND "
                    "conversation_id=%s AND operation=%s AND idempotency_key_ref=%s"
                ),
                (authorization_space_ref, conversation_id, operation, idempotency_key_ref),
            )
            if row is None:
                return None
            accepted_at = _load_datetime(
                required_record_integer(row["created_at"], "message_idempotency_records.created_at"),
                field_name="message_idempotency_records.created_at",
            )
            return MessageSubmission(
                "aborted" if row["status"] == "abandoned" else row["status"],
                row["user_message_id"],
                row["assistant_message_id"],
                accepted_at,
            )

    async def read_message_projection_recovery(
        self, *, authorization_space_ref: str, conversation_id: str, idempotency_key_ref: str
    ) -> MessageProjectionRecovery | None:
        """只读取当前键的原用户消息和恢复资格，不取得执行权。"""
        async with self._connect(read_only=True) as connection:
            return await self._message_projection_recovery(
                connection, authorization_space_ref, conversation_id, idempotency_key_ref
            )

    @staticmethod
    async def _message_projection_recovery(
        connection: PostgresTransaction, owner: str, conversation_id: str, key: str, *, for_update: bool = False
    ) -> MessageProjectionRecovery | None:
        """候选读取和准备 CAS 共用相同受理、截止与消息顺序裁决。"""
        conversation = await _require_conversation(connection, owner, conversation_id, for_update=for_update)
        row = await connection.fetch_one(
            (
                "SELECT request_hash,execution_ref,user_message_id,status,expires_at,created_"
                "at,updated_at,heartbeat_at,dispatches_json IS NOT NULL AS "
                "dispatched,prepared_finalization_json IS NOT NULL AS prepared FROM "
                "message_idempotency_records WHERE authorization_space_ref=%s AND "
                "conversation_id=%s AND operation='message_send' AND idempotency_key_ref=%s"
            ) + (" FOR UPDATE" if for_update else ""),
            (owner, conversation_id, key),
        )
        if row is None or not message_projection_recoverable(
            status=row["status"],
            user_message_id=row["user_message_id"],
            expires_at=_load_optional_datetime(row["expires_at"], field_name="message_idempotency_records.expires_at"),
            logical_at=message_idempotency_logical_time_from_row(row, now_utc()),
            dispatched=bool(row["dispatched"]),
            prepared=bool(row["prepared"]),
        ):
            return None
        message = await connection.fetch_one(
            (
                "SELECT role,message_sequence FROM messages WHERE authorization_space_ref=%s "
                "AND conversation_id=%s AND message_id=%s"
            ),
            (owner, conversation_id, row["user_message_id"]),
        )
        if message is None or message["role"] != "user":
            raise message_execution_commit_error()
        sequence = required_record_integer(message["message_sequence"], "messages.message_sequence")
        if await connection.fetch_one(
            (
                "SELECT 1 FROM messages WHERE authorization_space_ref=%s AND "
                "conversation_id=%s AND message_sequence>%s"
            ),
            (owner, conversation_id, sequence),
        ):
            raise ConversationServiceError(ErrorCode.TASK_CONFLICT)
        return MessageProjectionRecovery(
            owner,
            conversation_id,
            key,
            row["request_hash"],
            row["execution_ref"],
            row["user_message_id"],
            sequence,
            required_record_integer(conversation["next_sequence"], "conversations.next_sequence"),
        )

    async def prepare_message_projection_finalization(
        self, recovery: MessageProjectionRecovery, prepared_json: str
    ) -> bool:
        """仅冻结已授权的原任务投影；竞争失配不覆盖赢家、不续租、不登记派发。"""
        plan = PreparedMessageFinalization.from_json(prepared_json)
        plan.verify_projection_recovery(recovery)
        async with self._connect() as connection:
            await lock_knowledge_projection(connection, shared=True)
            # 与消息提交及幂等状态变更共用会话锁，竞争者必须先观察赢家已冻结的计划。
            current = await self._message_projection_recovery(
                connection, recovery.authorization_space_ref, recovery.conversation_id, recovery.idempotency_key_ref,
                for_update=True,
            )
            if current != recovery:
                return False
            with translate_task_errors():
                await require_current_task_projections(
                    connection,
                    namespace=recovery.authorization_space_ref,
                    conversation_id=recovery.conversation_id,
                    references=(
                        (card.task_ref, card.task_round_number)
                        for card in plan.message.display.cards
                        if card.task_ref is not None and card.task_round_number is not None
                    ),
                )
            if await connection.fetch_one(
                (
                    "SELECT 1 FROM message_idempotency_records WHERE authorization_space_ref=%s "
                    "AND conversation_id=%s AND prepared_finalization_json IS NOT NULL AND "
                    "status!='completed'"
                ),
                (recovery.authorization_space_ref, recovery.conversation_id),
            ):
                raise ConversationServiceError(ErrorCode.TASK_CONFLICT)
            await connection.execute(
                (
                    "UPDATE message_idempotency_records SET prepared_finalization_json=%s WHERE "
                    "authorization_space_ref=%s AND conversation_id=%s AND "
                    "operation='message_send' AND idempotency_key_ref=%s"
                ),
                (
                    prepared_json,
                    recovery.authorization_space_ref,
                    recovery.conversation_id,
                    recovery.idempotency_key_ref,
                ),
            )
            return True

    async def get_message_idempotency(
        self,
        *,
        authorization_space_ref: str,
        conversation_id: str,
        operation: str,
        idempotency_key_ref: str,
        request_hash: str,
        retention_seconds: int,
    ) -> MessageIdempotencyReservation | None:
        """只读读取消息发送幂等记录。

        参数:
            authorization_space_ref（str）表示可信 owner 标识。
            conversation_id（str）表示目标会话引用。
            operation（str）表示幂等操作名。
            idempotency_key_ref（str）表示应用层按消息主体分区派生的内部幂等键。
            request_hash（str）表示规范化请求体摘要。
            retention_seconds（int）表示过期记录保留秒数。

        返回:
            MessageIdempotencyReservation | None: 已有可判定状态；缺失或失败可重试时返回 `None`。

        异常:
            ConversationServiceError: 会话不存在或已删除时抛出。
        """
        async with self._connect(read_only=True) as connection:
            await _require_conversation(connection, authorization_space_ref, conversation_id)
            cutoff_us = _dump_datetime(now_utc() - timedelta(seconds=retention_seconds))
            row = await connection.fetch_one(
                f"""SELECT {_RESERVATION_COLUMNS} FROM message_idempotency_records
                    WHERE authorization_space_ref=%s AND conversation_id=%s AND operation=%s AND idempotency_key_ref=%s
                      AND (updated_at > %s OR status IN ('abandoned','unknown')
                           OR (status NOT IN ('completed','abandoned')
                               AND (dispatches_json IS NOT NULL OR prepared_finalization_json IS NOT NULL)))""",
                (request_hash, authorization_space_ref, conversation_id, operation, idempotency_key_ref, cutoff_us),
            )
            if row is None:
                return None
            if row["status"] == "abandoned":
                return MessageIdempotencyReservation(status="aborted")
            if required_record_text(row["request_hash"], "message_idempotency_records.request_hash") != request_hash:
                return MessageIdempotencyReservation(status="conflict")
            status = required_record_text(row["status"], "message_idempotency_records.status")
            user_message_id = optional_record_text(
                row["user_message_id"], "message_idempotency_records.user_message_id"
            )
            accepted_at = _load_datetime(
                required_record_integer(row["created_at"], "message_idempotency_records.created_at"),
                field_name="message_idempotency_records.created_at",
            )
            if status == "completed" and row["response_json"] is not None:
                response = load_message_response(row["response_json"])
                return MessageIdempotencyReservation(
                    status="replay", response=response, user_message_id=user_message_id, accepted_at=accepted_at
                )
            expires_at = _load_optional_datetime(
                optional_record_integer(row["expires_at"], "message_idempotency_records.expires_at"),
                field_name="message_idempotency_records.expires_at",
            )
            if row["has_prepared"]:
                return MessageIdempotencyReservation(
                    status="prepared", user_message_id=user_message_id, accepted_at=accepted_at
                )
            if row["has_dispatches"] or (
                status == "in_progress" and expires_at is not None and (expires_at > now_utc())
            ):
                return MessageIdempotencyReservation(
                    status="in_progress", user_message_id=user_message_id, accepted_at=accepted_at
                )
            return None

    async def fail_message_idempotency(
        self,
        *,
        authorization_space_ref: str,
        conversation_id: str,
        operation: str,
        idempotency_key_ref: str,
        request_hash: str,
        execution_ref: str,
    ) -> None:
        """把消息发送幂等记录标记为失败。

        参数:
            authorization_space_ref（str）表示可信 owner 标识。
            conversation_id（str）表示目标会话引用。
            operation（str）表示幂等操作名。
            idempotency_key_ref（str）表示应用层按消息主体分区派生的内部幂等键。
            request_hash（str）表示规范化请求体摘要。
            execution_ref（str）表示仅允许匹配并改写的 execution 引用。

        返回:
            None: 原 execution 按派发阶段转为失败或未知并保留用户消息及冻结计划；缺失、失权或终态时
            幂等返回，不刷新终态保留时间。
        """
        execution_ref = require_message_execution_ref(execution_ref)
        async with self._connect() as connection:
            await lock_knowledge_projection(connection, shared=True)
            await lock_conversation(connection, authorization_space_ref, conversation_id)
            key = (
                authorization_space_ref,
                conversation_id,
                operation,
                idempotency_key_ref,
                request_hash,
                execution_ref,
            )
            row = await connection.fetch_one(
                (
                    "\n                SELECT status, heartbeat_at, created_at, updated_at\n       "
                    "         FROM message_idempotency_records\n                WHERE "
                    "authorization_space_ref = %s AND conversation_id = %s\n                  AND "
                    "operation = %s AND idempotency_key_ref = %s\n                  AND "
                    "request_hash = %s AND execution_ref = %s\n                "
                ),
                key,
            )
            if (
                row is None
                or required_record_text(row["status"], "message_idempotency_records.status") != "in_progress"
            ):
                return
            logical_at = message_idempotency_logical_time_from_row(row, now_utc())
            await connection.execute(
                (
                    "\n                UPDATE message_idempotency_records\n                SET "
                    "status = CASE WHEN dispatches_json IS NOT NULL THEN 'unknown' ELSE 'failed' "
                    "END, updated_at = %s\n                WHERE authorization_space_ref = %s AND "
                    "conversation_id = %s\n                  AND operation = %s\n                  "
                    "AND idempotency_key_ref = %s\n                  AND request_hash = %s\n       "
                    "           AND execution_ref = %s\n                  AND status = "
                    "'in_progress'\n                "
                ),
                (_dump_datetime(logical_at), *key),
            )

    async def register_message_dispatch(
        self,
        *,
        authorization_space_ref: str,
        conversation_id: str,
        operation: str,
        idempotency_key_ref: str,
        request_hash: str,
        execution_ref: str,
        dispatch: ExternalCallDispatch,
    ) -> None:
        """原引用与摘要在有效执行权内独立提交；同一调用不能再次取得派发许可。"""
        async with self._connect() as connection:
            await lock_knowledge_projection(connection, shared=True)
            await _require_conversation(connection, authorization_space_ref, conversation_id, for_update=True)
            dispatches = await self._require_message_execution(
                connection,
                authorization_space_ref,
                conversation_id,
                operation,
                idempotency_key_ref,
                request_hash,
                execution_ref,
                read_dispatches=True,
            )
            calls = () if dispatches is None else load_message_dispatches(dispatches)
            if any(call.invocation_ref == dispatch.invocation_ref for call in calls):
                raise message_execution_commit_error()
            await connection.execute(
                (
                    "UPDATE message_idempotency_records SET dispatches_json=%s WHERE "
                    "authorization_space_ref=%s AND conversation_id=%s AND operation=%s AND "
                    "idempotency_key_ref=%s"
                ),
                (
                    dump_message_dispatches((*calls, dispatch)),
                    authorization_space_ref,
                    conversation_id,
                    operation,
                    idempotency_key_ref,
                ),
            )

    async def prepare_message_finalization(
        self,
        *,
        authorization_space_ref: str,
        conversation_id: str,
        operation: str,
        idempotency_key_ref: str,
        request_hash: str,
        execution_ref: str,
        prepared_json: str,
    ) -> None:
        """冻结原最终计划；准备失败或回执未知不能重新派发。"""
        plan = PreparedMessageFinalization.from_json(prepared_json)
        metadata = plan.metadata
        if (
            metadata.authorization_space_ref != authorization_space_ref
            or metadata.conversation_id != conversation_id
            or metadata.idempotency_key_ref != idempotency_key_ref
            or (metadata.request_hash != request_hash)
            or (metadata.execution_ref != execution_ref)
        ):
            raise message_execution_commit_error()
        async with self._connect() as connection:
            await lock_knowledge_projection(connection, shared=True)
            conversation = await _require_conversation(
                connection, authorization_space_ref, conversation_id, for_update=True,
            )
            await self._require_message_execution(
                connection,
                authorization_space_ref,
                conversation_id,
                operation,
                idempotency_key_ref,
                request_hash,
                execution_ref,
                read_dispatches=False,
            )
            if conversation["next_sequence"] != metadata.expected_next_sequence:
                raise message_execution_commit_error()
            with translate_task_errors():
                await require_current_task_projections(
                    connection,
                    namespace=authorization_space_ref,
                    conversation_id=conversation_id,
                    references=(
                        (card.task_ref, card.task_round_number)
                        for card in plan.message.display.cards
                        if card.task_ref is not None and card.task_round_number is not None
                    ),
                )
            await connection.execute(
                (
                    "UPDATE message_idempotency_records SET prepared_finalization_json=%s WHERE "
                    "authorization_space_ref=%s AND conversation_id=%s AND operation=%s AND "
                    "idempotency_key_ref=%s"
                ),
                (prepared_json, authorization_space_ref, conversation_id, operation, idempotency_key_ref),
            )

    async def get_pending_message_finalization(
        self, *, authorization_space_ref: str, conversation_id: str
    ) -> MessageFinalizationMetadata | None:
        """PostgreSQL 仅投影元数据，不在当前资料授权前读取准备正文。"""
        async with self._connect(read_only=True) as connection:
            await _require_conversation(connection, authorization_space_ref, conversation_id)
            row = await connection.fetch_one(
                (
                    "SELECT operation,idempotency_key_ref,request_hash,execution_ref,user_message_id,status,"
                    "prepared_finalization_json IS JSON OBJECT WITH UNIQUE KEYS AS plan_valid,"
                    "CASE WHEN prepared_finalization_json IS JSON OBJECT WITH UNIQUE KEYS THEN "
                    "prepared_finalization_json::json #>> '{metadata}' END AS metadata_json FROM "
                    "message_idempotency_records WHERE authorization_space_ref=%s AND "
                    "conversation_id=%s AND prepared_finalization_json IS NOT NULL AND "
                    "status!='completed'"
                ),
                (authorization_space_ref, conversation_id),
            )
            if row is None:
                return None
            if (row["operation"] != "message_send" or row["status"] not in {"in_progress", "unknown", "failed"}
                    or row["plan_valid"] is not True):
                raise ConversationSchemaError("消息最终计划与原 ledger 状态或 JSON 不符")
            try:
                return read_message_finalization_metadata(
                    row["metadata_json"], authorization_space_ref=authorization_space_ref,
                    conversation_id=conversation_id, idempotency_key_ref=row["idempotency_key_ref"],
                    request_hash=row["request_hash"], execution_ref=row["execution_ref"],
                    user_message_id=row["user_message_id"],
                )
            except (ValueError, RuntimeError) as error:
                raise ConversationSchemaError("消息最终计划与原 ledger 身份不符") from error

    async def read_pending_message_finalization(self, metadata: MessageFinalizationMetadata) -> str | None:
        """读取原 ledger 身份及原用户消息均匹配的完整计划，发布仍需当前授权。"""
        async with self._connect(read_only=True) as connection:
            await _require_conversation(connection, metadata.authorization_space_ref, metadata.conversation_id)
            row = await connection.fetch_one(
                (
                    "SELECT operation,status,prepared_finalization_json,authorization_space_ref,conversation_id,"
                    "idempotency_key_ref,request_hash,execution_ref,user_message_id "
                    "FROM message_idempotency_records WHERE "
                    "authorization_space_ref=%s AND conversation_id=%s AND "
                    "operation='message_send' AND idempotency_key_ref=%s AND request_hash=%s AND "
                    "execution_ref=%s AND status!='completed' AND "
                    "((prepared_finalization_json)::json #>> '{metadata,plan_digest}')=%s"
                ),
                (
                    metadata.authorization_space_ref,
                    metadata.conversation_id,
                    metadata.idempotency_key_ref,
                    metadata.request_hash,
                    metadata.execution_ref,
                    metadata.plan_digest,
                ),
            )
            if row is None:
                settled = await connection.fetch_one(
                    (
                        "SELECT status,user_message_id,assistant_message_id FROM "
                        "message_idempotency_records WHERE authorization_space_ref=%s AND "
                        "conversation_id=%s AND operation='message_send' AND idempotency_key_ref=%s "
                        "AND request_hash=%s AND execution_ref=%s"
                    ),
                    (
                        metadata.authorization_space_ref,
                        metadata.conversation_id,
                        metadata.idempotency_key_ref,
                        metadata.request_hash,
                        metadata.execution_ref,
                    ),
                )
                if (
                    settled is not None
                    and tuple(settled.values())[1] == metadata.user_message_id
                    and (
                        tuple(settled.values())[0] == "completed"
                        and tuple(settled.values())[2] == metadata.expected_assistant_message_id
                        or (tuple(settled.values())[0] == "abandoned" and tuple(settled.values())[2] is None)
                    )
                ):
                    return None
                raise message_execution_commit_error()
            plan = await load_prepared_message_finalization(connection, row)
            if plan is None or plan.metadata != metadata:
                raise message_execution_commit_error()
            return required_record_text(row["prepared_finalization_json"],
                                        "message_idempotency_records.prepared_finalization_json")

    async def abandon_pending_message_finalization(self, metadata: MessageFinalizationMetadata) -> None:
        """只清除与原身份精确匹配且尚未采用的正文，原外呼不能重发。"""
        async with self._connect() as connection:
            await lock_knowledge_projection(connection, shared=True)
            await lock_conversation(connection, metadata.authorization_space_ref, metadata.conversation_id)
            await connection.execute(
                (
                    "UPDATE message_idempotency_records SET "
                    "status='abandoned',prepared_finalization_json=NULL, "
                    "updated_at=GREATEST(updated_at,%s) WHERE authorization_space_ref=%s AND "
                    "conversation_id=%s AND idempotency_key_ref=%s AND request_hash=%s AND "
                    "execution_ref=%s AND status!='completed' AND "
                    "((prepared_finalization_json)::json #>> '{metadata,plan_digest}')=%s"
                ),
                (
                    _dump_datetime(now_utc()),
                    metadata.authorization_space_ref,
                    metadata.conversation_id,
                    metadata.idempotency_key_ref,
                    metadata.request_hash,
                    metadata.execution_ref,
                    metadata.plan_digest,
                ),
            )

    @staticmethod
    async def _require_message_execution(
        connection: PostgresTransaction,
        authorization_space_ref: str,
        conversation_id: str,
        operation: str,
        idempotency_key_ref: str,
        request_hash: str,
        execution_ref: str,
        *,
        read_dispatches: bool,
    ) -> str | None:
        """在已锁定的可见会话内核对原请求、执行身份和截止时间。只有追加外呼时需要已有登记。"""
        row = await connection.fetch_one(
            """SELECT created_at, updated_at, heartbeat_at, expires_at,
                      prepared_finalization_json IS NOT NULL AS has_prepared,
                      CASE WHEN %s AND prepared_finalization_json IS NULL THEN dispatches_json END AS dispatches_json
               FROM message_idempotency_records
               WHERE authorization_space_ref=%s AND conversation_id=%s AND operation=%s AND idempotency_key_ref=%s
                 AND request_hash=%s AND execution_ref=%s AND status='in_progress' FOR UPDATE""",
            (read_dispatches, authorization_space_ref, conversation_id, operation, idempotency_key_ref,
             request_hash, require_message_execution_ref(execution_ref)),
        )
        if row is None:
            raise message_execution_commit_error()
        logical_at = message_idempotency_logical_time_from_row(row, now_utc())
        expires_at = _load_optional_datetime(row["expires_at"], field_name="message_idempotency_records.expires_at")
        if expires_at is None or expires_at <= logical_at or row["has_prepared"]:
            raise message_execution_commit_error()
        return optional_record_text(row["dispatches_json"], "message_idempotency_records.dispatches_json")

    async def heartbeat_message_idempotency(
        self,
        *,
        authorization_space_ref: str,
        conversation_id: str,
        operation: str,
        idempotency_key_ref: str,
        request_hash: str,
        execution_ref: str,
        in_progress_ttl_seconds: int,
    ) -> bool:
        """以 execution ref CAS 续期 PostgreSQL 幂等执行权。

        参数:
            authorization_space_ref（str）表示可信 owner 标识。
            conversation_id（str）表示目标会话引用。
            operation（str）表示幂等操作名。
            idempotency_key_ref（str）表示应用层按消息主体分区派生的内部幂等键。
            request_hash（str）表示规范化请求摘要。
            execution_ref（str）表示当前唯一 execution 引用。
            in_progress_ttl_seconds（int）表示续期后的有效秒数。

        返回:
            bool: execution 与处理中状态匹配且原有效期严格晚于记录逻辑高水位时返回 ``True``；
            失权、终态或已到期时零写入并返回 ``False``。
        """
        execution_ref = require_message_execution_ref(execution_ref)
        async with self._connect() as connection:
            await lock_knowledge_projection(connection, shared=True)
            await lock_conversation(connection, authorization_space_ref, conversation_id)
            key = (
                authorization_space_ref,
                conversation_id,
                operation,
                idempotency_key_ref,
                request_hash,
                execution_ref,
            )
            row = await connection.fetch_one(
                (
                    "\n                SELECT status, heartbeat_at, expires_at, created_at, "
                    "updated_at\n                FROM message_idempotency_records\n                "
                    "WHERE authorization_space_ref = %s AND conversation_id = %s\n                "
                    "  AND operation = %s AND idempotency_key_ref = %s\n                  AND "
                    "request_hash = %s AND execution_ref = %s\n                "
                ),
                key,
            )
            if (
                row is None
                or required_record_text(row["status"], "message_idempotency_records.status") != "in_progress"
            ):
                return False
            logical_at = message_idempotency_logical_time_from_row(row, now_utc())
            expires_at = _load_optional_datetime(
                optional_record_integer(row["expires_at"], "message_idempotency_records.expires_at"),
                field_name="message_idempotency_records.expires_at",
            )
            if expires_at is None or expires_at <= logical_at:
                return False
            logical_at_us = _dump_datetime(logical_at)
            renewed_expires_at_us = _dump_datetime(
                renewed_message_idempotency_expiry(
                    expires_at, logical_at=logical_at, in_progress_ttl_seconds=in_progress_ttl_seconds
                )
            )
            cursor = await connection.execute(
                (
                    "\n                UPDATE message_idempotency_records\n                SET "
                    "heartbeat_at = %s, expires_at = %s, updated_at = %s\n                WHERE "
                    "authorization_space_ref = %s AND conversation_id = %s\n                  AND "
                    "operation = %s AND idempotency_key_ref = %s\n                  AND "
                    "request_hash = %s AND execution_ref = %s\n                  AND status = "
                    "'in_progress'\n                "
                ),
                (logical_at_us, renewed_expires_at_us, logical_at_us, *key),
            )
            return cursor == 1
