"""验证 PostgreSQL 会话的归属、分页、消息幂等与容量，以及附件和持久记录的恢复校验。"""

from __future__ import annotations

import asyncio
import hashlib
import json
from collections.abc import AsyncIterator
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest

from agent_contracts.runtime.execution_dispatch import ExternalCallDispatch, ExternalCallKind
from app.application.conversation.contracts import StoredConversation, StoredMessage
from app.application.conversation.durable_json import JSON_KIND_IDEMPOTENCY_RESPONSE, JSON_KIND_SESSION_FACT
from app.application.conversation.errors import ConversationServiceError
from app.application.tasks.models import TaskOwner
from app.infrastructure.app_schema import ConversationSchemaError
from app.infrastructure.conversation_store.attachments import PostgresAttachmentStore
from app.infrastructure.conversation_store.maintenance_sql import delete_expired_message_idempotency
from app.infrastructure.conversation_store.store import PostgresConversationStore
from app.infrastructure.conversation_store.validation import validate_durable_records
from app.infrastructure.postgres import PostgresDatabase, utc_microseconds
from app.infrastructure.storage.governance import StorageGovernancePolicy
from app.schemas.attachments import ATTACHMENT_CHUNK_BYTES, AttachmentCreate
from app.schemas.conversation import ConversationMessageData, MessageFinishReason, MessageRole
from app.schemas.response import ErrorCode
from tests.business_audit_test_support import (
    WorkbenchConversationOwner,
    build_test_creation_audit,
    build_test_deletion_audit,
)
from tests.postgres_store_fixtures import factory as factory
from tests.postgres_store_fixtures import postgres_test_deployment_kind as postgres_test_deployment_kind

_OWNER = WorkbenchConversationOwner("principal_store_boundary")
_OTHER_OWNER = WorkbenchConversationOwner("principal_store_other")
_NOW = datetime(2026, 7, 2, 12, 0, tzinfo=UTC)
pytestmark = pytest.mark.anyio


async def _add_conversation(store: PostgresConversationStore, conversation: StoredConversation) -> None:
    await store.add_conversation(conversation, build_test_creation_audit(conversation))


def _message(message_id: str, role: MessageRole = MessageRole.USER) -> StoredMessage:
    """构造固定时间、带正文的会话消息。"""

    return StoredMessage(
        message_id=message_id,
        role=role,
        created_at=_NOW,
        finish_reason=MessageFinishReason.COMPLETED,
        content_hash=f"hash_{message_id}",
        content_text=f"text_{message_id}",
    )


def _conversation(
    conversation_id: str = "conversation_store_boundary",
    *,
    owner: str = _OWNER,
    messages: list[StoredMessage] | None = None,
) -> StoredConversation:
    """构造指定归属和初始消息的会话。"""

    return StoredConversation(
        conversation_id=conversation_id,
        authorization_space_ref=owner,
        context_snapshot_ref=f"context_{conversation_id}",
        context_snapshot_hash=f"hash_{conversation_id}",
        audit_ref=f"audit_{conversation_id}",
        created_at=_NOW,
        updated_at=_NOW,
        messages=messages or [],
    )


async def _store(
    database: PostgresDatabase,
    *,
    policy: StorageGovernancePolicy | None = None,
) -> PostgresConversationStore:
    """启动会话仓储并写入一条可见会话。"""

    store = PostgresConversationStore(
        database, storage_generation=database.profile.storage_generation, governance_policy=policy
    )
    await store.astart()
    await _add_conversation(store, _conversation())
    return store


async def test_durable_validation_reads_registered_attachment_chunks(factory: PostgresDatabase) -> None:
    """正式登记和分块写入形成的原件通过候选读取；破坏末块后完整持久校验拒绝发布。"""
    await _store(factory)
    owner = TaskOwner(source="workbench", namespace=_OWNER, principal_id="principal_test_store")
    store = PostgresAttachmentStore(factory)
    parts = (b"%PDF-", b"current attachment", b"\n%%EOF\n")
    checksum = hashlib.sha256(b"".join(parts)).hexdigest()
    file = await store.register(owner, "conversation_store_boundary", AttachmentCreate(
        request_key="attachment_recovery", filename="report.pdf", media_type="application/pdf",
        size_bytes=sum(map(len, parts)), sha256=checksum,
    ))
    async with factory.transaction(read_only=True) as tx:
        await validate_durable_records(tx)

    async def chunks() -> AsyncIterator[bytes]:
        for part in parts:
            yield part

    await store.put(owner, file, checksum, chunks())
    async with factory.transaction() as tx:
        await validate_durable_records(tx)
        await tx.execute(
            "UPDATE conversation_attachment_chunks SET content=%s WHERE attachment_ref=%s AND part=%s",
            (b"x" * len(parts[-1]), file.attachment_ref, len(parts) - 1),
        )
        with pytest.raises(ConversationSchemaError) as failure:
            await validate_durable_records(tx)
        assert str(failure.value.__cause__) == f"attachment_content_mismatch:{file.attachment_ref}:parts={len(parts)}"
        await tx.execute(
            "UPDATE conversation_attachment_chunks SET content=%s WHERE attachment_ref=%s AND part=0",
            (b"x" * (ATTACHMENT_CHUNK_BYTES + 1), file.attachment_ref),
        )
        with pytest.raises(ConversationSchemaError) as failure:
            await validate_durable_records(tx)
        assert str(failure.value.__cause__) == f"attachment_chunks_invalid:{file.attachment_ref}:part=0"


async def test_add_conversation_accepts_multiple_spaces_and_enforces_initial_record_limits(
    factory: PostgresDatabase,
) -> None:
    """多授权空间保持隔离，初始消息数量受单会话硬上限约束。"""

    policy = replace(StorageGovernancePolicy(), conversation_max_messages=1)
    store = PostgresConversationStore(
        factory,
        storage_generation=factory.profile.storage_generation,
        governance_policy=policy,
    )

    other_conversation = _conversation("conversation_other_space", owner=_OTHER_OWNER)
    await _add_conversation(store, other_conversation)
    assert (
        await store.get_conversation(
            authorization_space_ref=_OTHER_OWNER,
            conversation_id=other_conversation.conversation_id,
        )
        is not None
    )
    assert (
        await store.get_conversation(
            authorization_space_ref=_OWNER,
            conversation_id=other_conversation.conversation_id,
        )
        is None
    )

    with pytest.raises(ConversationServiceError) as message_error:
        await _add_conversation(
            store,
            _conversation(
                "conversation_too_many_messages",
                messages=[_message("message_1"), _message("message_2")],
            ),
        )
    assert message_error.value.code is ErrorCode.CONVERSATION_LIMIT_REACHED


async def test_history_and_message_pagination_reject_unknown_owner_qualified_cursors(
    factory: PostgresDatabase,
) -> None:
    """列表与消息分页游标必须同时属于当前 owner 和目标会话。"""

    store = await _store(factory)
    await store.append_user_message_and_bind_idempotency(
        authorization_space_ref=_OWNER,
        conversation_id="conversation_store_boundary",
        message=_message("message_page"),
        operation=None,
        idempotency_key_ref=None,
        request_hash=None,
        execution_ref="execution_pagination_seed",
    )

    with pytest.raises(ConversationServiceError) as history_error:
        await store.list_conversations_page(
            authorization_space_ref=_OWNER,
            limit=10,
            before_conversation_id="conversation_missing",
        )
    assert history_error.value.code is ErrorCode.CONVERSATION_INVALID

    with pytest.raises(ConversationServiceError) as message_error:
        await store.list_messages_page(
            authorization_space_ref=_OWNER,
            conversation_id="conversation_store_boundary",
            limit=10,
            before_message_id="message_missing",
        )
    assert message_error.value.code is ErrorCode.CONVERSATION_INVALID


async def test_user_message_binding_requires_current_execution_and_rolls_back_message(
    factory: PostgresDatabase,
) -> None:
    """没有对应幂等预占的 execution 不得绑定用户消息，失败事务不得留下孤立消息。"""

    store = await _store(factory)
    with pytest.raises(ConversationServiceError) as captured:
        await store.append_user_message_and_bind_idempotency(
            authorization_space_ref=_OWNER,
            conversation_id="conversation_store_boundary",
            message=_message("message_unowned_execution"),
            operation="send_message",
            idempotency_key_ref="idem_missing",
            request_hash="request_hash_missing",
            execution_ref="execution_missing",
        )
    assert captured.value.code is ErrorCode.REQUEST_LEASE_LOST
    page = await store.list_messages_page(
        authorization_space_ref=_OWNER,
        conversation_id="conversation_store_boundary",
        limit=10,
        before_message_id=None,
    )
    assert page.items == []


async def test_idempotency_reservation_conflict_in_progress_takeover_and_get_paths(factory: PostgresDatabase) -> None:
    """幂等状态分别裁决；并发清理提交后重新预占，只有新执行取得派发许可。"""

    store = await _store(factory)
    common: dict[str, Any] = {
        "authorization_space_ref": _OWNER,
        "conversation_id": "conversation_store_boundary",
        "operation": "send_message",
        "idempotency_key_ref": "idem_state",
        "retention_seconds": 3600,
    }
    first = await store.reserve_message_idempotency(
        **common,
        request_hash="hash_one",
        execution_ref="execution_one",
    )
    conflict = await store.reserve_message_idempotency(
        **common,
        request_hash="hash_two",
        execution_ref="execution_two",
    )
    active = await store.reserve_message_idempotency(
        **common,
        request_hash="hash_one",
        execution_ref="execution_two",
    )
    assert first.status == "reserved"
    assert conflict.status == "conflict"
    assert active.status == "in_progress"

    read_conflict = await store.get_message_idempotency(**common, request_hash="hash_two")
    read_active = await store.get_message_idempotency(**common, request_hash="hash_one")
    assert read_conflict is not None and read_conflict.status == "conflict"
    assert read_active is not None and read_active.status == "in_progress"

    last_heartbeat = datetime.now(UTC) - timedelta(minutes=2)
    heartbeat_us = utc_microseconds(last_heartbeat)
    async with factory.transaction() as connection:
        await connection.execute(
            "UPDATE message_idempotency_records SET created_at=%s,updated_at=%s,heartbeat_at=%s,expires_at=%s "
            "WHERE idempotency_key_ref=%s",
            (heartbeat_us, heartbeat_us, heartbeat_us, utc_microseconds(last_heartbeat + timedelta(minutes=1)),
             "idem_state"),
        )
    takeover = await store.reserve_message_idempotency(
        **common,
        request_hash="hash_one",
        execution_ref="execution_takeover",
    )
    assert takeover.status == "takeover"

    await store.fail_message_idempotency(
        authorization_space_ref=_OWNER,
        conversation_id="conversation_store_boundary",
        operation="send_message",
        idempotency_key_ref="idem_state",
        request_hash="hash_one",
        execution_ref="execution_takeover",
    )
    assert (await store.get_message_idempotency(**common, request_hash="hash_one")) is None

    expired = utc_microseconds(datetime.now(UTC) - timedelta(hours=2))
    async with factory.transaction() as connection:
        await connection.execute(
            "UPDATE message_idempotency_records SET created_at=%s,updated_at=%s,heartbeat_at=%s,expires_at=%s "
            "WHERE idempotency_key_ref=%s",
            (expired, expired, expired, expired, "idem_state"),
        )
    async with asyncio.timeout(3), asyncio.TaskGroup() as group, factory.transaction() as cleanup:
        assert await delete_expired_message_idempotency(cleanup, 3600) == 1
        pending = group.create_task(store.reserve_message_idempotency(
            **common, request_hash="hash_one", execution_ref="execution_after_cleanup"
        ))
        while True:
            # 刷新事务内统计快照，纳入池中新建立的等待连接。
            await cleanup.execute("SELECT pg_catalog.pg_stat_clear_snapshot()")
            waiting = await cleanup.fetch_one(
                "SELECT EXISTS(SELECT 1 FROM pg_catalog.pg_stat_activity "
                "WHERE pg_catalog.pg_backend_pid()=ANY(pg_catalog.pg_blocking_pids(pid))) AS waiting"
            )
            if waiting is not None and waiting["waiting"]:
                break
            await asyncio.sleep(0.01)
        assert not pending.done()
    assert pending.result().status == "reserved"
    async with factory.transaction() as connection:
        row = await connection.fetch_one(
            "SELECT status,execution_ref,attempt_count FROM message_idempotency_records WHERE idempotency_key_ref=%s",
            ("idem_state",),
        )
    assert row == {"status": "in_progress", "execution_ref": "execution_after_cleanup", "attempt_count": 1}
    dispatch = ExternalCallDispatch(ExternalCallKind.MODEL, "call_after_cleanup", "a" * 64)
    dispatch_key = {key: value for key, value in common.items() if key != "retention_seconds"}
    with pytest.raises(ConversationServiceError) as old_execution:
        await store.register_message_dispatch(
            **dispatch_key, request_hash="hash_one", execution_ref="execution_takeover", dispatch=dispatch
        )
    assert old_execution.value.code is ErrorCode.REQUEST_LEASE_LOST
    await store.register_message_dispatch(
        **dispatch_key, request_hash="hash_one", execution_ref="execution_after_cleanup", dispatch=dispatch
    )
    with pytest.raises(ConversationServiceError) as repeated_dispatch:
        await store.register_message_dispatch(
            **dispatch_key, request_hash="hash_one", execution_ref="execution_after_cleanup", dispatch=dispatch
        )
    assert repeated_dispatch.value.code is ErrorCode.REQUEST_LEASE_LOST


async def test_completed_idempotency_replays_through_reserve_and_read_only_get(factory: PostgresDatabase) -> None:
    """已完成 execution 的公开响应必须可重放，且不追加第二条用户消息。"""

    store = await _store(factory)
    common: dict[str, Any] = {
        "authorization_space_ref": _OWNER,
        "conversation_id": "conversation_store_boundary",
        "operation": "send_message",
        "idempotency_key_ref": "idem_replay",
        "request_hash": "hash_replay",
    }
    reserved = await store.reserve_message_idempotency(
        **common,
        retention_seconds=3600,
        execution_ref="execution_replay",
    )
    assert reserved.status == "reserved"
    await store.append_user_message_and_bind_idempotency(
        **common,
        message=_message("message_user_replay"),
        execution_ref="execution_replay",
    )
    response = ConversationMessageData(
        conversation_id="conversation_store_boundary",
        message_id="message_assistant_replay",
        answer="幂等重放回答",
        finish_reason=MessageFinishReason.COMPLETED,
    )
    await store.append_assistant_message_and_complete_idempotency(
        **common,
        message=_message("message_assistant_replay", MessageRole.ASSISTANT),
        user_message_id="message_user_replay",
        response=response,
        execution_ref="execution_replay",
    )

    replay_from_reserve = await store.reserve_message_idempotency(
        **common,
        retention_seconds=3600,
        execution_ref="execution_should_not_run",
    )
    replay_from_get = await store.get_message_idempotency(**common, retention_seconds=3600)
    assert replay_from_reserve.status == "replay"
    assert replay_from_reserve.response == response
    assert replay_from_get is not None and replay_from_get.status == "replay"
    assert replay_from_get.response == response
    page = await store.list_messages_page(
        authorization_space_ref=_OWNER, conversation_id=common["conversation_id"], limit=3, before_message_id=None,
    )
    assert [message.message_id for message in page.items] == ["message_user_replay", "message_assistant_replay"]


async def test_message_reservation_and_final_budget_fail_before_commit(factory: PostgresDatabase) -> None:
    """受理预留和最终消息提交分别复核消息数量预算，超限时拒绝提交。"""

    message_policy = replace(StorageGovernancePolicy(), conversation_max_messages=1)
    message_store = await _store(factory, policy=message_policy)
    with pytest.raises(ConversationServiceError) as admission_message_error:
        await message_store.append_user_message_and_bind_idempotency(
            authorization_space_ref=_OWNER,
            conversation_id="conversation_store_boundary",
            message=_message("message_admission_limit"),
            operation=None,
            idempotency_key_ref=None,
            request_hash=None,
            execution_ref="execution_message_admission_limit",
        )
    assert admission_message_error.value.code is ErrorCode.CONVERSATION_LIMIT_REACHED

    await _add_conversation(
        message_store, _conversation("conversation_final", messages=[_message("message_existing")])
    )
    with pytest.raises(ConversationServiceError) as final_message_error:
        await message_store.append_assistant_message_and_complete_idempotency(
            authorization_space_ref=_OWNER,
            conversation_id="conversation_final",
            message=_message("message_final_limit", MessageRole.ASSISTANT),
            operation=None,
            idempotency_key_ref=None,
            request_hash=None,
            user_message_id=None,
            response=None,
            execution_ref="execution_final_message_limit",
        )
    assert final_message_error.value.code is ErrorCode.CONVERSATION_LIMIT_REACHED


async def test_delete_unknown_conversation_returns_uniform_not_found(factory: PostgresDatabase) -> None:
    """删除不可见会话必须返回统一 404，不能暴露对象是否存在。"""

    store = await _store(factory)
    with pytest.raises(ConversationServiceError) as captured:
        await store.mark_conversation_deleted(
            authorization_space_ref=_OWNER,
            conversation_id="conversation_missing",
            deletion_audit=build_test_deletion_audit(
                authorization_space_ref=_OWNER,
                conversation_id="conversation_missing",
                trace_id="trace_delete_missing",
            ),
            deleted_at=_NOW,
        )
    assert captured.value.code is ErrorCode.CONVERSATION_NOT_FOUND


@pytest.mark.parametrize("corruption", ["fact_value", "failed_response", "completed_without_response"])
async def test_migration_validation_rejects_durable_json_contradictions(
    factory: PostgresDatabase, corruption: str
) -> None:
    """候选全量验证保留事实值类型及幂等状态和响应一致性的拒绝合同。"""
    await _store(factory)
    now = utc_microseconds(_NOW)
    async with factory.transaction() as connection:
        if corruption == "fact_value":
            payload = json.dumps({"version": 1, "kind": JSON_KIND_SESSION_FACT, "payload": {"value": 7}})
            await connection.execute(
                "INSERT INTO session_facts VALUES (%s,%s,%s,%s,%s,%s,%s)",
                (_OWNER, "conversation_store_boundary", "fact_bad", "test", payload, "hash_fact", now),
            )
        else:
            response = ConversationMessageData(
                conversation_id="conversation_store_boundary",
                message_id="message_response",
                answer="response",
                finish_reason=MessageFinishReason.COMPLETED,
            )
            payload = json.dumps(
                {"version": 1, "kind": JSON_KIND_IDEMPOTENCY_RESPONSE, "payload": response.model_dump(mode="json")}
            )
            await connection.execute(
                "INSERT INTO message_idempotency_records(authorization_space_ref,conversation_id,operation,"
                "idempotency_key_ref,request_hash,status,execution_ref,response_json,created_at,updated_at) "
                "VALUES (%s,%s,'send_message','idem_invalid','hash_invalid',%s,'execution_invalid',%s,%s,%s)",
                (
                    _OWNER,
                    "conversation_store_boundary",
                    "failed" if corruption == "failed_response" else "completed",
                    payload if corruption == "failed_response" else None,
                    now,
                    now,
                ),
            )
    with pytest.raises(ConversationSchemaError):
        async with factory.transaction(read_only=True) as connection:
            await validate_durable_records(connection)
