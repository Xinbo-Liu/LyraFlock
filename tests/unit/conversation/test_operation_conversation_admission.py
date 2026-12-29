"""内部作业真实会话与受理审计的 PostgreSQL 原子合同。"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest

from app.application.conversation.contracts import ConversationOperationAdmission, StoredConversation
from app.infrastructure.app_schema import ConversationSchemaError
from app.infrastructure.conversation_store.store import PostgresConversationStore
from app.infrastructure.conversation_store.validation import validate_durable_records
from app.infrastructure.postgres import PostgresDatabase, PostgresIntegrityError, utc_microseconds
from tests.integration.tasks.row_support import require_row
from tests.postgres_store_fixtures import factory as factory

_OWNER = "A" * 22
_GENERATION = "generation_operation_admission_tests"
_CREATED_AT = datetime(2026, 10, 9, 3, 0, tzinfo=UTC)
_RUN_REF = "0199abcd-0000-7000-8000-000000000001"
_SCENARIO_REF = "0199abcd-0000-7000-8000-000000000002"


def _store(database: PostgresDatabase) -> PostgresConversationStore:
    """构造实例不联网；测试 fixture 已持有同一个事件循环的真实连接池。"""
    return PostgresConversationStore(database, storage_generation=database.profile.storage_generation)


def _conversation(conversation_id: str, audit_ref: str) -> StoredConversation:
    return StoredConversation(
        conversation_id=conversation_id,
        authorization_space_ref=_OWNER,
        context_snapshot_ref=f"ctx_snapshot_{conversation_id}",
        context_snapshot_hash=f"context_hash_{conversation_id}",
        audit_ref=audit_ref,
        created_at=_CREATED_AT,
        updated_at=_CREATED_AT,
    )


def _admission(audit_ref: str, *, deadline: datetime | None = None) -> ConversationOperationAdmission:
    return ConversationOperationAdmission(
        audit_ref=audit_ref,
        run_ref=_RUN_REF,
        target_digest=f"sha256:{'a' * 64}",
        scenario_ref=_SCENARIO_REF,
        identity_source="workbench",
        principal_id="principal_evaluation_owner",
        auth_session_ref="auth_session_source_001",
        organization_context_ref="organization_context_001",
        original_deadline=deadline or _CREATED_AT + timedelta(hours=1),
    )


async def test_operation_admission_creates_real_conversation_and_reopens_without_business_credentials(
    factory: PostgresDatabase,
) -> None:
    database = factory
    store = _store(database)
    await store.astart()
    conversation = _conversation("conv_operation_001", "audit_operation_001")
    await store.add_operation_conversation(conversation, _admission(conversation.audit_ref))
    reopened = _store(database)
    await reopened.astart()
    async with reopened.database.transaction() as connection:
        admission = await connection.fetch_one(
            "SELECT * FROM conversation_operation_admissions WHERE audit_ref = %s", (conversation.audit_ref,)
        )
        assert admission is not None
        assert admission["authorization_space_ref"] == _OWNER
        assert admission["conversation_id"] == conversation.conversation_id
        assert admission["run_ref"] == _RUN_REF
        assert admission["target_digest"] == f"sha256:{'a' * 64}"
        assert admission["original_deadline"] == utc_microseconds(_CREATED_AT + timedelta(hours=1))
        assert (
            require_row(
                await connection.fetch_one(
                    "SELECT count(*) FROM business_audit_events WHERE audit_ref = %s", (conversation.audit_ref,)
                )
            )
        )["count"] == 0
        columns = {
            row["column_name"]
            for row in await connection.fetch_all(
                "SELECT column_name FROM information_schema.columns WHERE table_schema='app_core' "
                "AND table_name='conversation_operation_admissions'"
            )
        }
        assert not columns.intersection({"credential_ref", "permission_epoch", "prompt", "content_text"})
        assert (
            require_row(
                await connection.fetch_one(
                    "SELECT count(*) FROM conversations WHERE authorization_space_ref = %s AND conversation_id = %s",
                    (_OWNER, conversation.conversation_id),
                )
            )
        )["count"] == 1


async def test_operation_admission_insert_failure_rolls_back_conversation_and_binding_must_match(
    factory: PostgresDatabase,
) -> None:
    database = factory
    store = _store(database)
    await store.astart()
    first = _conversation("conv_operation_002", "audit_operation_duplicate")
    await store.add_operation_conversation(first, _admission(first.audit_ref))
    second = _conversation("conv_operation_003", first.audit_ref)
    with pytest.raises(PostgresIntegrityError):
        await store.add_operation_conversation(second, _admission(second.audit_ref))
    async with store.database.transaction() as connection:
        assert (
            require_row(
                await connection.fetch_one(
                    "SELECT count(*) FROM conversations WHERE authorization_space_ref = %s AND conversation_id = %s",
                    (_OWNER, second.conversation_id),
                )
            )
        )["count"] == 0
    mismatched = _conversation("conv_operation_004", "audit_operation_mismatch")
    with pytest.raises(ValueError, match="绑定无效"):
        await store.add_operation_conversation(mismatched, _admission("audit_operation_other"))
    async with store.database.transaction() as connection:
        assert (
            require_row(
                await connection.fetch_one(
                    "SELECT count(*) FROM conversations WHERE authorization_space_ref = %s AND conversation_id = %s",
                    (_OWNER, mismatched.conversation_id),
                )
            )
        )["count"] == 0


@pytest.mark.parametrize("corruption", ["missing-admission", "deadline-not-after-created"])
async def test_startup_rejects_operation_conversation_without_valid_admission(
    factory: PostgresDatabase, corruption: str
) -> None:
    database = factory
    store = _store(database)
    await store.astart()
    conversation = _conversation("conv_operation_corrupt", "audit_operation_corrupt")
    await store.add_operation_conversation(conversation, _admission(conversation.audit_ref))
    async with factory.transaction() as connection:
        if corruption == "missing-admission":
            await connection.execute(
                "DELETE FROM conversation_operation_admissions WHERE audit_ref = %s", (conversation.audit_ref,)
            )
        else:
            created_at = (
                require_row(
                    await connection.fetch_one(
                        "SELECT created_at FROM conversations WHERE conversation_id = %s",
                        (conversation.conversation_id,),
                    )
                )
            )["created_at"]
            await connection.execute(
                "UPDATE conversation_operation_admissions SET original_deadline = %s WHERE audit_ref = %s",
                (created_at, conversation.audit_ref),
            )
    async with factory.transaction(read_only=True) as connection:
        with pytest.raises(ConversationSchemaError):
            await validate_durable_records(connection)


pytestmark = [pytest.mark.anyio, pytest.mark.integration]
