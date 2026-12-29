"""工作台会话审计持久化、脱敏和事务不变量测试。

本模块使用独占 PostgreSQL 测试实例和应用服务，验证创建、拒绝及恢复校验共享同一审计真源。
测试仅使用合成账号，校验伪造身份字段在写入前被拒绝。
"""

from __future__ import annotations

import json
from collections.abc import AsyncIterator
from datetime import UTC, datetime

import pytest
from jsonschema import Draft202012Validator
from pydantic import ValidationError

from agent_contracts.workbench_operations import (
    WORKBENCH_CREATE_CONVERSATION_OPERATION_ID,
    WORKBENCH_DELETE_CONVERSATION_OPERATION_ID,
)
from app.application.business_audit import (
    BusinessAuditEventType,
    BusinessAuditResult,
    RequestedScopeComparison,
    build_business_audit_record,
)
from app.application.conversation.commands import UuidReferenceFactory
from app.application.conversation.contracts import StoredConversation
from app.application.conversation.errors import ConversationServiceError
from app.application.conversation.service import ConversationService
from app.infrastructure.app_schema import ConversationSchemaError
from app.infrastructure.conversation_store.store import PostgresConversationStore
from app.infrastructure.conversation_store.validation import validate_durable_records
from app.infrastructure.postgres import PostgresDatabase, PostgresIntegrityError
from app.schemas.context import RequestedScope
from app.schemas.response import ErrorCode
from app.schemas.window import ConversationCreateRequest
from tests.business_audit_test_support import WorkbenchConversationOwner, build_test_creation_audit
from tests.identity_access_test_support import build_test_trusted_context
from tests.integration.tasks.row_support import require_row

_STORAGE_GENERATION = "generation_business_audit_AAAAAA"


pytestmark = pytest.mark.anyio


@pytest.fixture
async def database(postgres_core_database: PostgresDatabase) -> AsyncIterator[PostgresDatabase]:
    await postgres_core_database.astart()
    try:
        yield postgres_core_database
    finally:
        await postgres_core_database.aclose()


async def _postgres_service(database: PostgresDatabase) -> tuple[PostgresConversationStore, ConversationService]:
    """同一原生连接池交给会话服务，避免同步适配与跨循环连接。"""
    backend = PostgresConversationStore(database, storage_generation=database.profile.storage_generation)
    await backend.astart()
    return backend, ConversationService(store=backend, references=UuidReferenceFactory())


async def add_test_conversation(backend: PostgresConversationStore, conversation: StoredConversation) -> None:
    await backend.add_conversation(conversation, build_test_creation_audit(conversation))


async def _database_column_bytes(database: PostgresDatabase) -> bytes:
    """扫描核心域实际存储列用于敏感原值检查；物理页/WAL 退休由独立治理验收覆盖。"""
    payload: list[object] = []
    async with database.transaction(read_only=True) as connection:
        tables = await connection.fetch_all(
            "SELECT tablename FROM pg_tables WHERE schemaname='app_core' ORDER BY tablename"
        )
        for row in tables:
            name = row["tablename"]
            assert isinstance(name, str) and name.isidentifier()
            payload.extend(
                await connection.fetch_all(f'SELECT row_to_json(t)::text AS content FROM app_core."{name}" t')
            )
    return json.dumps(payload, ensure_ascii=False).encode()


async def _validate(database: PostgresDatabase) -> None:
    async with database.transaction(read_only=True) as connection:
        await validate_durable_records(connection)


async def test_successful_create_persists_full_authoritative_attribution_without_claimed_values(
    database: PostgresDatabase,
) -> None:
    """创建使用服务端归因，伪造身份在受理之前拒绝，新审计仅比较范围。

    参数:
        database（PostgresDatabase）表示独立测试实例中的核心域原生连接池。
    """

    _backend, service = await _postgres_service(database)
    context = build_test_trusted_context(
        trace_id="trace_conversation_created",
        scope_refs=("ai.conversations.write", "scope.allowed"),
    )
    with pytest.raises(ValidationError) as rejected:
        ConversationCreateRequest.model_validate({
            "claimed_identity_context": {"user_ref": "forged_principal_value", "display_name": "伪造展示名不可落盘"},
            "claimed_organization_context": {"department_ref": "forged_department_value"},
        })
    assert [e["type"] for e in rejected.value.errors()] == ["extra_forbidden"] * 2
    request = ConversationCreateRequest(
        requested_scope=RequestedScope(scope_refs=["scope.allowed"]),
    )

    created = await service.create_conversation(request, trusted_context=context)
    # 真实生产者及 PostgreSQL 重开后的响应均须符合工作台契约。
    _restored_backend, restored = await _postgres_service(database)
    detail = await restored.get_conversation(created.conversation_id, trusted_context=context)
    assert detail.context_snapshot_hash == created.context_snapshot_hash
    for response in (created, detail):
        Draft202012Validator(type(response).model_json_schema()).validate(response.model_dump(mode="json"))

    async with database.transaction() as connection:
        row = await connection.fetch_one(
            "SELECT * FROM business_audit_events WHERE audit_ref = %s", (created.audit_ref,)
        )
    assert row is not None
    binding = context
    assert row["event_type"] == "conversation_created"
    assert row["result"] == "succeeded"
    assert row["operation_id"] == WORKBENCH_CREATE_CONVERSATION_OPERATION_ID
    assert row["trace_id"] == context.trace_id
    assert row["identity_source"] == "workbench"
    assert row["identity_partition_ref"] == binding.identity_partition_ref
    assert row["credential_ref"] == binding.credential_ref
    assert row["auth_session_ref"] == binding.auth_session_ref
    assert row["principal_id"] == binding.identity.principal_id
    assert row["org_context_ref"] == binding.org_context_ref
    assert row["permission_epoch"] == binding.permission_epoch
    assert row["object_ref"] == created.conversation_id
    assert set(row) == {
        "authorization_space_ref", "audit_ref", "event_type", "result", "operation_id", "trace_id",
        "identity_source", "identity_partition_ref", "credential_ref", "auth_session_ref",
        "principal_id", "org_context_ref", "department_id", "permission_epoch", "object_ref",
        "error_code", "http_status", "requested_scope_state", "created_at", "retention_expires_at",
    }
    assert row["requested_scope_state"] == "narrowed"
    assert row["error_code"] is None
    assert row["http_status"] is None
    artifact = await _database_column_bytes(database)
    assert b"forged_principal_value" not in artifact
    assert b"forged_department_value" not in artifact
    assert "伪造展示名不可落盘".encode() not in artifact
    with pytest.raises(PostgresIntegrityError):
        async with database.transaction() as connection:
            await connection.execute(
                "UPDATE business_audit_events SET requested_scope_state='expanded' WHERE audit_ref=%s",
                (created.audit_ref,),
            )
    await _validate(database)


async def test_scope_expansion_records_denial_before_conversation_write(database: PostgresDatabase) -> None:
    """扩大权限的请求禁止写入会话，并留下含错误码及范围状态的拒绝审计。

    参数:
        database（PostgresDatabase）表示独立测试实例中的核心域原生连接池。
    """

    _backend, service = await _postgres_service(database)
    context = build_test_trusted_context(
        trace_id="trace_scope_expansion",
        scope_refs=("ai.conversations.write", "scope.allowed"),
    )
    request = ConversationCreateRequest(
        requested_scope=RequestedScope(scope_refs=["scope.not_granted"]),
    )

    with pytest.raises(ConversationServiceError) as captured:
        await service.create_conversation(request, trusted_context=context)

    assert captured.value.code is ErrorCode.SCOPE_DENIED
    assert captured.value.business_audit_recorded is True
    async with database.transaction() as connection:
        conversation_count = int(
            (require_row(await connection.fetch_one("SELECT COUNT(*) AS count FROM conversations")))["count"]
        )
        row = await connection.fetch_one("SELECT * FROM business_audit_events")
    assert conversation_count == 0
    assert row is not None
    assert row["event_type"] == "conversation_create_denied"
    assert row["result"] == "denied"
    assert row["error_code"] == ErrorCode.SCOPE_DENIED.value
    assert row["http_status"] == 403
    assert row["requested_scope_state"] == "expanded"
    assert b"scope.not_granted" not in (await _database_column_bytes(database))


async def test_failed_conversation_insert_rolls_back_creation_audit(database: PostgresDatabase) -> None:
    """会话唯一键冲突时，同事务先插入的创建审计也必须完整回滚。

    参数:
        database（PostgresDatabase）表示独立测试实例中的核心域原生连接池。
    """

    backend, _service = await _postgres_service(database)
    first = StoredConversation(
        conversation_id="conv_atomic_audit",
        authorization_space_ref=WorkbenchConversationOwner("A" * 22),
        context_snapshot_ref="ctx_atomic_audit",
        context_snapshot_hash="hash_atomic_audit",
        audit_ref="aud_atomic_first",
        created_at=datetime(2026, 7, 1, tzinfo=UTC),
        updated_at=datetime(2026, 7, 1, tzinfo=UTC),
    )
    second = StoredConversation(
        conversation_id=first.conversation_id,
        authorization_space_ref=first.authorization_space_ref,
        context_snapshot_ref="ctx_atomic_audit_second",
        context_snapshot_hash="hash_atomic_audit_second",
        audit_ref="aud_atomic_second",
        created_at=datetime(2026, 7, 1, tzinfo=UTC),
        updated_at=datetime(2026, 7, 1, tzinfo=UTC),
    )
    await add_test_conversation(backend, first)

    with pytest.raises(PostgresIntegrityError):
        await backend.add_conversation(second, build_test_creation_audit(second))

    async with database.transaction() as connection:
        audit_refs = [
            str(row["audit_ref"])
            for row in await connection.fetch_all("SELECT audit_ref FROM business_audit_events ORDER BY audit_ref")
        ]
        conversation_count = int(
            (require_row(await connection.fetch_one("SELECT COUNT(*) AS count FROM conversations")))["count"]
        )
    assert audit_refs == ["aud_atomic_first"]
    assert conversation_count == 1


async def test_migration_validation_rejects_conversation_whose_creation_audit_was_removed(
    database: PostgresDatabase,
) -> None:
    """当前 Schema 字段合法但审计链断裂时，迁移全量验证必须失败关闭。

    参数:
        database（PostgresDatabase）表示独立测试实例中的核心域原生连接池。
    """

    backend, _service = await _postgres_service(database)
    conversation = StoredConversation(
        conversation_id="conv_missing_audit",
        authorization_space_ref=WorkbenchConversationOwner("B" * 22),
        context_snapshot_ref="ctx_missing_audit",
        context_snapshot_hash="hash_missing_audit",
        audit_ref="aud_missing_audit",
        created_at=datetime(2026, 7, 1, tzinfo=UTC),
        updated_at=datetime(2026, 7, 1, tzinfo=UTC),
    )
    await add_test_conversation(backend, conversation)
    async with database.transaction() as connection:
        await connection.execute("DELETE FROM business_audit_events WHERE audit_ref = %s", (conversation.audit_ref,))

    with pytest.raises(ConversationSchemaError, match="创建审计"):
        await _validate(database)


async def test_migration_validation_rejects_audit_with_mismatched_original_partition(
    database: PostgresDatabase,
) -> None:
    """候选全量验证拒绝来源分区与会话归属不一致的持久行。"""

    backend, _service = await _postgres_service(database)
    context = build_test_trusted_context(trace_id="trace_audit_partition", scope_refs=("ai.conversations.write",))
    created = await _service.create_conversation(ConversationCreateRequest(), trusted_context=context)
    async with database.transaction() as connection:
        await connection.execute(
            "UPDATE business_audit_events SET identity_partition_ref = %s WHERE audit_ref = %s",
            ("different_authority_partition", created.audit_ref),
        )

    with pytest.raises(ConversationSchemaError) as caught:
        await _validate(database)
    assert isinstance(caught.value.__cause__, ValueError)
    assert "会话归属分区与认证来源或原分区不一致" in str(caught.value.__cause__)


async def test_physical_conversation_purge_preserves_recent_creation_denial_audit(database: PostgresDatabase) -> None:
    """物理清理会话只能带走到期生命周期审计，近期同对象拒绝记录必须保留满自身七天。

    参数:
        database（PostgresDatabase）表示独立测试实例中的核心域原生连接池。
    """

    backend, _service = await _postgres_service(database)
    identity_partition_ref = "R" * 22
    authorization_space_ref = WorkbenchConversationOwner(identity_partition_ref)
    conversation = StoredConversation(
        conversation_id="conv_audit_retention",
        authorization_space_ref=authorization_space_ref,
        context_snapshot_ref="ctx_audit_retention",
        context_snapshot_hash="hash_audit_retention",
        audit_ref="aud_audit_retention_created",
        created_at=datetime(2026, 7, 1, tzinfo=UTC),
        updated_at=datetime(2026, 7, 1, tzinfo=UTC),
    )
    context = build_test_trusted_context(
        trace_id="trace_audit_retention",
        scope_refs=("ai.conversations.read", "ai.conversations.write"),
        authorization_space_ref=identity_partition_ref,
    )
    await add_test_conversation(backend, conversation)
    deletion_time = datetime(2026, 7, 2, tzinfo=UTC)
    await backend.mark_conversation_deleted(
        authorization_space_ref=authorization_space_ref,
        conversation_id=conversation.conversation_id,
        deletion_audit=build_business_audit_record(
            audit_ref="aud_audit_retention_deleted",
            event_type=BusinessAuditEventType.CONVERSATION_DELETED,
            result=BusinessAuditResult.SUCCEEDED,
            operation_id=WORKBENCH_DELETE_CONVERSATION_OPERATION_ID,
            object_ref=conversation.conversation_id,
            context=context,
            retention_seconds=604_800,
            created_at=deletion_time,
        ),
        deleted_at=deletion_time,
    )
    await backend.append_business_audit(
        build_business_audit_record(
            audit_ref="aud_audit_retention_recent_denial",
            event_type=BusinessAuditEventType.CONVERSATION_CREATE_DENIED,
            result=BusinessAuditResult.DENIED,
            operation_id=WORKBENCH_CREATE_CONVERSATION_OPERATION_ID,
            object_ref=WORKBENCH_CREATE_CONVERSATION_OPERATION_ID,
            context=context,
            retention_seconds=604_800,
            requested_scope_state=RequestedScopeComparison.EXPANDED,
            error_code=ErrorCode.SCOPE_DENIED,
            http_status=403,
            created_at=datetime(2026, 7, 9, tzinfo=UTC),
        )
    )

    report = await backend.run_storage_maintenance(current_time=datetime(2026, 7, 10, tzinfo=UTC))

    async with database.transaction() as connection:
        remaining = await connection.fetch_all(
            "SELECT audit_ref, event_type FROM business_audit_events ORDER BY audit_ref"
        )
    assert report.purged_conversations == 1
    assert report.purged_business_audit_records == 2
    assert [tuple(row.values()) for row in remaining] == [
        (
            "aud_audit_retention_recent_denial",
            BusinessAuditEventType.CONVERSATION_CREATE_DENIED.value,
        )
    ]
