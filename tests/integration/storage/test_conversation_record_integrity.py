"""核对会话仓储的结构指纹、时间关系及恢复记录的版本化载荷。"""

import json
from datetime import UTC, datetime, timedelta

import pytest

from app.application.conversation.contracts import StoredConversation
from app.application.conversation.session_facts import ConversationSessionFact
from app.infrastructure.app_schema import POSTGRES_SCHEMA_VERSION, ConversationSchemaError
from app.infrastructure.conversation_store.json_codec import dump_datetime
from app.infrastructure.conversation_store.store import PostgresConversationStore
from app.infrastructure.conversation_store.validation import validate_durable_records
from app.infrastructure.postgres import PostgresDatabase, PostgresError
from app.infrastructure.postgres.connection import open_installation_transaction
from app.schemas.conversation import ConversationMessageData, MessageFinishReason, MessageRole
from tests.business_audit_test_support import WorkbenchConversationOwner, build_test_creation_audit
from tests.postgres_store_fixtures import conversation_database as conversation_database
from tests.postgres_store_fixtures import factory as factory
from tests.postgres_store_fixtures import postgres_test_deployment_kind as postgres_test_deployment_kind
from tests.unit.storage.storage_test_support import stored_message

pytestmark = pytest.mark.anyio


async def _seed_conversation(store: PostgresConversationStore) -> StoredConversation:
    """通过仓储写入带创建审计的会话。"""
    now = datetime(2026, 7, 10, 9, tzinfo=UTC)
    conversation = StoredConversation(
        conversation_id="conversation_timestamp_integrity",
        authorization_space_ref=WorkbenchConversationOwner("A" * 22),
        context_snapshot_ref="context_timestamp_integrity", context_snapshot_hash="hash_timestamp_integrity",
        audit_ref="audit_timestamp_integrity", created_at=now, updated_at=now,
    )
    await store.add_conversation(conversation, build_test_creation_audit(conversation))
    return conversation


async def _seed_failed_execution(store: PostgresConversationStore) -> None:
    """为时间与归属校验写入一条合法的失败幂等记录。"""
    conversation = await _seed_conversation(store)
    created = dump_datetime(conversation.created_at + timedelta(minutes=1))
    heartbeat = created + 1_000_000
    async with store.database.transaction() as connection:
        await connection.execute(
            "INSERT INTO message_idempotency_records (authorization_space_ref,conversation_id,operation,"
            "idempotency_key_ref,request_hash,status,execution_ref,attempt_count,heartbeat_at,expires_at,"
            "created_at,updated_at) VALUES (%s,%s,'message_send','idempotency_timestamp','request_hash',"
            "'failed','execution_timestamp',1,%s,%s,%s,%s)",
            (conversation.authorization_space_ref, conversation.conversation_id,
             heartbeat, heartbeat + 180_000_000, created, heartbeat),
        )


async def test_timestamp_columns_reject_text(conversation_database: PostgresConversationStore) -> None:
    """每列在独立写事务拒绝非法文本，错误保留 SQLSTATE 并隐去输入值。"""
    await _seed_failed_execution(conversation_database)
    database = conversation_database.database
    for table, columns in (
        ("conversations", ("created_at", "updated_at", "deleted_at")),
        ("message_idempotency_records", ("created_at", "updated_at", "heartbeat_at", "expires_at")),
    ):
        for column in columns:
            with pytest.raises(PostgresError) as rejected:
                async with database.transaction() as connection:
                    await connection.execute(f"UPDATE {table} SET {column}=%s", ("private-invalid-timestamp",))
            assert rejected.value.sqlstate == "22P02", (table, column)
            assert "private-invalid-timestamp" not in str(rejected.value), (table, column)
    async with database.transaction(read_only=True) as connection:
        await validate_durable_records(connection)


async def test_restore_validates_conversation_and_execution_records(
    conversation_database: PostgresConversationStore,
) -> None:
    """逐项回滚不合法的时间关系，再从只读事务复核已落库的错误授权空间。"""
    await _seed_failed_execution(conversation_database)
    database = conversation_database.database
    for table, assignment, expected in (
        ("conversations", "updated_at=created_at-1", "updated_at 早于 created_at"),
        ("conversations", "deleted_at=created_at-1", "deleted_at 超出创建与更新时间范围"),
        ("conversations", "deleted_at=updated_at+1", "deleted_at 超出创建与更新时间范围"),
        ("message_idempotency_records", "updated_at=created_at-1", "updated_at 早于 created_at"),
        ("message_idempotency_records", "heartbeat_at=created_at-1", "heartbeat_at 早于 created_at"),
        ("message_idempotency_records", "expires_at=heartbeat_at", "expires_at 未晚于 heartbeat_at"),
    ):
        with pytest.raises(ConversationSchemaError) as rejected:
            async with database.transaction() as connection:
                assert await connection.execute(f"UPDATE {table} SET {assignment}") == 1
                await validate_durable_records(connection)
        assert str(rejected.value) == f"{table}.{expected}", assignment
    async with database.transaction() as connection:
        await connection.execute("DELETE FROM message_idempotency_records")
        await connection.execute("UPDATE conversations SET authorization_space_ref='invalid space'")
    with pytest.raises(ConversationSchemaError, match="authorization_space_ref"):
        async with database.transaction(read_only=True) as connection:
            await validate_durable_records(connection)


async def test_store_start_rejects_incompatible_registered_versions(
    conversation_database: PostgresConversationStore, postgres_admin_database: PostgresDatabase,
) -> None:
    """版本登记早于或晚于当前合同均阻止仓储启动，已存会话保持原值。"""
    await _seed_failed_execution(conversation_database)
    database = conversation_database.database
    async with database.transaction(read_only=True) as connection:
        before = await connection.fetch_all("SELECT * FROM conversations")
    async with postgres_admin_database as admin:
        for version in (POSTGRES_SCHEMA_VERSION - 1, POSTGRES_SCHEMA_VERSION + 1):
            async with admin.transaction() as connection:
                await connection.execute(
                    "UPDATE app_ops.schema_versions SET schema_version=%s WHERE domain='app_core'", (version,),
                )
            with pytest.raises(PostgresError, match="schema_identity_mismatch"):
                await conversation_database.astart()
            async with database.transaction(read_only=True) as connection:
                assert await connection.fetch_all("SELECT * FROM conversations") == before


async def test_store_rejects_incomplete_metadata_without_repair(
    factory: PostgresDatabase,
    postgres_admin_database: PostgresDatabase,
) -> None:
    """已有 Schema 缺版本登记时运行 Store 不自行补表或改写元数据。"""
    async with open_installation_transaction(postgres_admin_database.profile) as connection:
        await connection.execute("DELETE FROM app_ops.schema_catalog WHERE domain='app_core'")
        await connection.execute("DELETE FROM app_ops.schema_versions WHERE domain='app_core'")
    with pytest.raises(PostgresError, match="postgres_schema_catalog_drift"):
        await PostgresConversationStore(factory, storage_generation=factory.profile.storage_generation).astart()
    async with factory.transaction(read_only=True) as connection:
        assert await connection.fetch_one("SELECT 1 FROM app_ops.schema_versions WHERE domain='app_core'") is None


@pytest.mark.parametrize(
    "statement",
    [
        "CREATE TABLE app_core.unexpected_payload(value TEXT)",
        "ALTER TABLE app_core.messages ADD COLUMN unexpected_note TEXT",
        "CREATE INDEX unexpected_message_role ON app_core.messages(role)",
        'ALTER TABLE app_core.messages ALTER COLUMN content_hash TYPE TEXT COLLATE "default"',
        "GRANT SELECT ON app_core.messages TO PUBLIC",
        "GRANT SELECT(message_id) ON app_core.messages TO PUBLIC",
        "GRANT USAGE ON SCHEMA app_core TO PUBLIC",
        "CREATE POLICY unexpected_message_policy ON app_core.messages USING (true)",
    ],
)
async def test_store_rejects_catalogue_drift_without_repair(
    factory: PostgresDatabase,
    postgres_admin_database: PostgresDatabase,
    statement: str,
) -> None:
    """版本相同也不能掩盖结构、对象授权或行访问策略的变更。"""
    async with open_installation_transaction(postgres_admin_database.profile) as connection:
        await connection.execute(statement)
    with pytest.raises(PostgresError, match="postgres_schema_catalog_drift"):
        await PostgresConversationStore(factory, storage_generation=factory.profile.storage_generation).astart()


async def test_restore_validates_each_committed_json_field(
    conversation_database: PostgresConversationStore, subtests: pytest.Subtests,
) -> None:
    """每次只提交一种损坏值，从独立只读事务核对错误并恢复该列的原始字节。"""
    store = conversation_database
    conversation = await _seed_conversation(store)
    owner, cid = conversation.authorization_space_ref, conversation.conversation_id
    operation, key, digest, execution = "message_send", "idempotency_json", "request_json", "execution_json"
    await store.reserve_message_idempotency(
        authorization_space_ref=owner, conversation_id=cid, operation=operation, idempotency_key_ref=key,
        request_hash=digest, execution_ref=execution, retention_seconds=3600,
    )
    user = stored_message("message_user", MessageRole.USER, "绑定消息")
    await store.append_user_message_and_bind_idempotency(
        authorization_space_ref=owner, conversation_id=cid, operation=operation, idempotency_key_ref=key,
        request_hash=digest, execution_ref=execution, message=user,
    )
    assistant = stored_message("message_response", MessageRole.ASSISTANT, "完成")
    response = ConversationMessageData(conversation_id=cid, message_id=assistant.message_id,
                                       answer="完成", finish_reason=MessageFinishReason.COMPLETED)
    fact = ConversationSessionFact("fact_json", "unit", {"value": "one"}, "source_json", assistant.created_at)
    await store.append_assistant_message_and_complete_idempotency(
        authorization_space_ref=owner, conversation_id=cid, operation=operation, idempotency_key_ref=key,
        request_hash=digest, execution_ref=execution, message=assistant, user_message_id=user.message_id,
        response=response, session_fact_updates=(fact,),
    )

    display_errors = (
        ("not-json", "json_invalid"),
        ('{"version":1,"kind":"wrong_kind","payload":{}}', "kind_mismatch"),
        ('{"version":1,"kind":"message_display","payload":{"value":NaN}}', "json_invalid"),
        ('{"version":1,"kind":"message_display","kind":"message_display","payload":{}}', "json_invalid"),
        ('{"version":1,"kind":"message_display","payload":{"message_id":"a","message_id":"b"}}', "json_invalid"),
    )
    database = store.database
    for table, column, kind, errors in (
        ("messages", "display_json", "message_display", display_errors),
        ("session_facts", "fact_payload_json", "session_fact_payload", (("[]", "envelope_invalid"),)),
        ("message_idempotency_records", "response_json", "message_response", (("{}", "envelope_invalid"),)),
    ):
        async with database.transaction(read_only=True) as tx:
            row = await tx.fetch_one(f"SELECT {column} AS value FROM {table} WHERE {column} IS NOT NULL LIMIT 1")
        assert row is not None
        original = row["value"]
        envelope = json.loads(original)
        assert envelope == {"version": 1, "kind": kind, "payload": envelope["payload"]}
        update = f"UPDATE {table} SET {column}=%s WHERE {column}=%s"
        for malformed, reason in ((json.dumps(envelope["payload"]), "envelope_invalid"), *errors):
            with subtests.test(column=column, sample=malformed):
                async with database.transaction() as tx:
                    changed = await tx.execute(update, (malformed, original))
                    assert changed > 0
                try:
                    with pytest.raises(ConversationSchemaError) as rejected:
                        async with database.transaction(read_only=True) as tx:
                            await validate_durable_records(tx)
                    assert str(rejected.value.__cause__) == reason
                finally:
                    async with database.transaction() as tx:
                        assert await tx.execute(update, (original, malformed)) == changed
    async with database.transaction(read_only=True) as tx:
        await validate_durable_records(tx)
