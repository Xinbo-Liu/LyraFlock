"""当前会话 PostgreSQL 的授权空间、Scope 上限、严格结构、软删除与事实恢复测试。"""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta

import pytest
from pydantic import JsonValue

from agent_contracts.observability.audit import AUDIT_RETENTION_SECONDS
from agent_contracts.runtime.native_model import MessageRole as ModelMessageRole
from agent_contracts.runtime.native_model import ModelRequest, ModelTurn
from agent_contracts.runtime.tool_catalog import ToolOperation, ToolSpec, define_tool
from agent_contracts.tasks.models import TaskObservation
from app.application.conversation import commands as conversation_commands_module
from app.application.conversation.commands import UuidReferenceFactory
from app.application.conversation.contracts import StoredConversation, StoredMessage
from app.application.conversation.errors import ConversationServiceError
from app.application.conversation.service import ConversationService
from app.application.conversation.session_facts import ConversationSessionFact
from app.application.tasks.ports import TaskToolContext
from app.infrastructure.app_schema import (
    POSTGRES_SCHEMA_FINGERPRINT,
    POSTGRES_SCHEMA_VERSION,
    ConversationSchemaError,
)
from app.infrastructure.conversation_store import conversation_facts as postgres_conversation_facts_module
from app.infrastructure.conversation_store.persistence import _require_conversation as _require_postgres_conversation
from app.infrastructure.conversation_store.validation import validate_durable_records
from app.infrastructure.postgres import (
    PostgresDatabase,
    PostgresError,
    PostgresRow,
    PostgresTransaction,
    datetime_from_microseconds,
    utc_microseconds,
)
from app.schemas.context import RequestedScope, TrustedContext
from app.schemas.conversation import ConversationMessageCreate, MessageFinishReason, MessageRole
from app.schemas.window import ConversationCreateRequest
from tests.unit.conversation.conversation_api_test_support import (
    TEST_AUTHORIZATION_SPACE,
    _add_test_conversation,
    _await_message_task,
    _CapturingModelGateway,
    _create_direct_conversation,
    _delete_direct_conversation,
    _direct_conversation_service,
    _get_direct_conversation,
    _list_direct_conversations,
    _postgres_store,
    _prepare_direct_message_execution,
    _send_direct_message,
    _stored_conversation,
    _trusted_context,
    native_answer_turn,
    native_tool_turn,
)
from tests.unit.conversation.conversation_api_test_support import (
    postgres_conversation_context as postgres_conversation_context,
)

pytestmark = [pytest.mark.integration, pytest.mark.anyio, pytest.mark.usefixtures("postgres_conversation_context")]


async def test_requested_scope_ceiling_survives_restart_and_narrows_later_message_context() -> None:
    """显式 requested Scope 必须形成可恢复上限，换发 token 后也不能在工具前恢复全量范围。"""
    await _postgres_store().database.astart()
    initial_context = _trusted_context(scope_refs=("scope.allowed", "scope.future"))
    replacement_context = initial_context.model_copy(
        update={"credential_ref": "token_scope_replacement_unit"}, deep=True
    )

    class ScopeTool:
        """记录实际调用，普通工具不接收原身份及后台委托。"""

        def __init__(self) -> None:
            """本场景独立收集工具调用上下文。"""
            self.contexts: list[TaskToolContext] = []

        @property
        def definition(self) -> ToolSpec:
            """模型参数不能提供身份或 scope。"""
            return define_tool(
                tool_ref="test.scope",
                description="验证当前任务范围。",
                parameters={"type": "object", "properties": {}, "additionalProperties": False},
                owner=__name__,
                category="local",
                operations=(
                    ToolOperation(
                        "execute",
                        effect="external_read",
                        authorization="task",
                        recovery="block_unknown",
                        delegatable=True,
                    ),
                ),
            )

        async def execute(self, arguments: dict[str, JsonValue], context: TaskToolContext) -> TaskObservation:
            """记录执行器实际传入的范围，不合成扩大范围的业务结果。"""
            self.contexts.append(context)
            return TaskObservation(tool_ref="test.scope", status="success", text="范围已验证。")

    def decision(request: ModelRequest) -> ModelTurn:
        """观察实际 test.scope TOOL 回复后才交付成功结果。"""
        succeeded = any(
            message.role is ModelMessageRole.TOOL
            and message.tool_ref == "test.scope"
            and (json.loads(message.content_text).get("status") == "success")
            for message in request.messages
        )
        if not request.tools:
            return native_answer_turn("范围已验证。")
        if succeeded:
            return native_answer_turn("范围已验证。")
        return native_tool_turn("test.scope", {})

    async def scenario() -> tuple[StoredConversation, TrustedContext, ScopeTool]:
        """创建带 Scope 上限的会话，重开 Store 后由替换 token 执行一条工具消息。"""
        first_service = await _direct_conversation_service(_CapturingModelGateway(), store=_postgres_store())
        created = await _create_direct_conversation(
            first_service,
            ConversationCreateRequest(requested_scope=RequestedScope(scope_refs=["scope.allowed"])),
            "trc_scope_ceiling_create",
            trusted_context=initial_context,
        )
        persisted = await _postgres_store().get_conversation(
            authorization_space_ref=TEST_AUTHORIZATION_SPACE, conversation_id=created.conversation_id
        )
        assert persisted is not None
        tool = ScopeTool()
        restored_service = await _direct_conversation_service(
            _CapturingModelGateway(steps_by_input={"执行范围检查": decision}),
            task_tools=(tool,),
            store=_postgres_store(),
        )
        prepared_context = await _prepare_direct_message_execution(
            restored_service, created.conversation_id, trusted_context=replacement_context
        )
        submitted = await _send_direct_message(
            restored_service,
            created.conversation_id,
            ConversationMessageCreate(message_text="执行范围检查"),
            "trc_scope_ceiling_message",
            trusted_context=replacement_context,
        )
        completed = await _await_message_task(restored_service, submitted, context=replacement_context)
        reference = completed.origin.identity
        assert isinstance(reference, dict) and reference["scope_refs"] == ["scope.allowed"]
        assert "scope.future" not in reference["scope_refs"]
        return (persisted, prepared_context, tool)

    persisted_conversation, prepared_context, tool = await scenario()
    assert persisted_conversation.scope_ceiling_refs == ("scope.allowed",)
    assert prepared_context.effective_scope.scope_refs == ["scope.allowed"]
    assert len(tool.contexts) == 1
    assert tool.contexts[0].origin.identity is None and tool.contexts[0].execution_identity is None
    assert not tool.contexts[0].attachments.directory and tool.contexts[0].knowledge_scope is None


@pytest.mark.parametrize(
    "bad_value",
    (
        json.dumps(
            {"version": 1, "kind": "conversation_scope_ceiling", "payload": ["scope.z", "scope.a"]}, sort_keys=True
        ),
        json.dumps({"version": 1, "kind": "conversation_scope_ceiling", "payload": [1]}, sort_keys=True),
        json.dumps(
            {"version": 1, "kind": "conversation_scope_ceiling", "payload": ["scope.a", "scope.a"]}, sort_keys=True
        ),
        b"not-text",
    ),
)
async def test_requested_scope_ceiling_corruption_fails_closed_on_restart(bad_value: object) -> None:
    """损坏或非规范 Scope 上限不能被当成未声明范围并静默放宽。

    bad_value（object）表示非规范顺序、非字符串成员、重复成员或非文本 PostgreSQL 值。
    """
    await _postgres_store().database.astart()

    async def create() -> str:
        """创建一条带显式 Scope 上限的持久会话并返回其引用。"""
        service = await _direct_conversation_service(_CapturingModelGateway(), store=_postgres_store())
        created = await _create_direct_conversation(
            service,
            ConversationCreateRequest(requested_scope=RequestedScope(scope_refs=["scope.allowed"])),
            "trc_scope_corruption_create",
            trusted_context=_trusted_context(scope_refs=("scope.allowed",)),
        )
        return created.conversation_id

    conversation_id = await create()
    async with _postgres_store().database.transaction() as connection:
        await connection.execute(
            "UPDATE conversations SET scope_ceiling_json=%s WHERE conversation_id=%s", (bad_value, conversation_id)
        )
    with pytest.raises(ConversationSchemaError, match="Scope 上限|durable JSON"):
        async with _postgres_store().database.transaction(read_only=True) as connection:
            await validate_durable_records(connection)


async def test_postgres_conversation_store_uses_versioned_separated_schema() -> None:
    """统一安装元数据与领域独立表共同定义会话、审计、事实、幂等的原生结构。"""
    database = _postgres_store().database
    await database.astart()
    async with database.transaction(read_only=True) as connection:
        rows = await connection.fetch_all(
            "SELECT table_name,column_name,data_type,is_nullable,column_default FROM informatio"
            "n_schema.columns WHERE table_schema='app_core'"
        )
        columns = {(row["table_name"], row["column_name"]): row for row in rows}
        assert columns["conversations", "deleted_at"]["data_type"] == "bigint"
        assert columns["message_idempotency_records", "execution_ref"]["is_nullable"] == "NO"
        assert columns["message_idempotency_records", "execution_ref"]["column_default"] is None
        metadata = await connection.fetch_one(
            "SELECT schema_version,schema_fingerprint,storage_generation FROM app_ops.schema_ve"
            "rsions WHERE domain='app_core'"
        )
        assert metadata == {
            "schema_version": POSTGRES_SCHEMA_VERSION,
            "schema_fingerprint": POSTGRES_SCHEMA_FINGERPRINT,
            "storage_generation": database.profile.storage_generation,
        }
        state = await connection.fetch_all("SELECT metadata_key,metadata_value FROM storage_metadata")
        assert {row["metadata_key"]: row["metadata_value"] for row in state} == {
            "isolation_mode": "authorization_space",
            "tombstone_ledger_initialized": "0",
        }


async def test_postgres_current_schema_rejects_unsafe_durable_execution_ref() -> None:
    """精确当前结构中的不安全幂等执行引用也必须在启动复核时失败关闭。"""
    await _postgres_store().database.astart()
    store = _postgres_store()
    await _add_test_conversation(store, _stored_conversation("conv_unsafe_execution_ref"))
    await store.reserve_message_idempotency(
        authorization_space_ref=TEST_AUTHORIZATION_SPACE,
        conversation_id="conv_unsafe_execution_ref",
        operation="message_send",
        idempotency_key_ref="idem_unsafe_execution_ref",
        request_hash="hash_unsafe_execution_ref",
        retention_seconds=604800,
        execution_ref="execution_safe_seed",
    )
    async with _postgres_store().database.transaction() as connection:
        await connection.execute(
            "UPDATE message_idempotency_records SET execution_ref = %s", ("execution" + chr(9) + "unsafe",)
        )
    with pytest.raises(ConversationSchemaError, match="execution_ref"):
        async with _postgres_store().database.transaction(read_only=True) as connection:
            await validate_durable_records(connection)


@pytest.mark.parametrize(
    ("drift_seconds", "expected_rejection"),
    ((-1, True), (1, True), (0, False)),
    ids=("minus-one-second", "plus-one-second", "exact-seven-days"),
)
async def test_restore_candidate_validates_business_audit_retention_by_absolute_instant(
    drift_seconds: int, expected_rejection: bool
) -> None:
    """恢复候选复核拒绝七天窗口偏移，接受精确七天的 UTC 微秒时间。

    drift_seconds（int）表示七天窗口的秒数偏移，零表示精确七天。
    expected_rejection（bool）表示持久记录复核是否必须拒绝该窗口。
    """
    await _postgres_store().database.astart()
    store = _postgres_store()
    await _add_test_conversation(store, _stored_conversation("conv_audit_window"))
    async with _postgres_store().database.transaction() as connection:
        row = await connection.fetch_one("SELECT audit_ref, created_at FROM business_audit_events LIMIT 1")
        assert row is not None
        created_at = datetime_from_microseconds(row["created_at"])
        retention_expires_at = created_at + timedelta(seconds=AUDIT_RETENTION_SECONDS + drift_seconds)
        retention_expires_at_value = utc_microseconds(retention_expires_at)
        await connection.execute(
            "UPDATE business_audit_events SET retention_expires_at = %s WHERE audit_ref = %s",
            (retention_expires_at_value, row["audit_ref"]),
        )
    if expected_rejection:
        with pytest.raises(ConversationSchemaError) as captured:
            async with _postgres_store().database.transaction(read_only=True) as connection:
                await validate_durable_records(connection)
        assert isinstance(captured.value.__cause__, ValueError)
        assert str(captured.value.__cause__) == "业务审计保留窗口必须精确为固定七天"
    else:
        async with _postgres_store().database.transaction(read_only=True) as connection:
            await validate_durable_records(connection)


async def test_audit_time_rejects_non_numeric_text_at_database_boundary() -> None:
    """时间列只接受 UTC 微秒整数，周日期文本不能绕过索引时序语义。"""
    store = _postgres_store()
    await store.database.astart()
    await _add_test_conversation(store, _stored_conversation("conv_audit_week_date"))
    with pytest.raises(PostgresError):
        async with store.database.transaction() as connection:
            await connection.execute("UPDATE business_audit_events SET created_at = %s", ("2026-W33-3T04:00:00Z",))
    async with store.database.transaction(read_only=True) as connection:
        await validate_durable_records(connection)


@pytest.mark.parametrize(
    "schema_version", (POSTGRES_SCHEMA_VERSION - 1, POSTGRES_SCHEMA_VERSION + 1)
)
async def test_postgres_store_rejects_non_current_version_without_mutation(
    postgres_admin_database: PostgresDatabase, schema_version: int
) -> None:
    """运行时拒绝非当前版本，保持已安装元数据及领域结构不变。"""
    database = _postgres_store().database
    await database.astart()
    await postgres_admin_database.astart()
    try:
        if schema_version <= 0:
            with pytest.raises(PostgresError):
                async with postgres_admin_database.transaction() as connection:
                    await connection.execute(
                        "UPDATE app_ops.schema_versions SET schema_version=%s WHERE domain='app_core'",
                        (schema_version,),
                    )
            await _postgres_store().astart()
            return
        async with postgres_admin_database.transaction() as connection:
            await connection.execute(
                "UPDATE app_ops.schema_versions SET schema_version=%s WHERE domain='app_core'", (schema_version,)
            )
        with pytest.raises(PostgresError):
            await _postgres_store().astart()
        async with postgres_admin_database.transaction(read_only=True) as connection:
            row = await connection.fetch_one(
                "SELECT schema_version FROM app_ops.schema_versions WHERE domain='app_core'"
            )
            assert row is not None and row["schema_version"] == schema_version
    finally:
        await postgres_admin_database.aclose()


async def test_soft_delete_preserves_history_and_audit_time_across_clock_rollback(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """时钟回拨后首次删除保留会话时间高水位，重试沿用该时间，两条消息和首次审计可从原库复核。"""
    store = _postgres_store()
    await store.database.astart()
    service = ConversationService(store=store, references=UuidReferenceFactory())
    created_at = datetime(2026, 8, 10, 9, tzinfo=UTC)
    message_time = created_at + timedelta(hours=1)
    request_time = created_at
    monkeypatch.setattr(conversation_commands_module, "now_utc", lambda: request_time)
    created = await _create_direct_conversation(service, ConversationCreateRequest(), "trc_unit")
    reference = created.conversation_id
    await store.append_user_message_and_bind_idempotency(
        authorization_space_ref=TEST_AUTHORIZATION_SPACE,
        conversation_id=reference,
        message=StoredMessage(
            message_id="msg_soft_delete_user",
            role=MessageRole.USER,
            created_at=message_time,
            finish_reason=MessageFinishReason.COMPLETED,
            content_hash="hash_soft_delete_user",
            content_text="请给出摘要",
        ),
        operation=None,
        idempotency_key_ref=None,
        request_hash=None,
        execution_ref="execution_soft_delete_user",
    )
    await store.append_assistant_message_and_complete_idempotency(
        authorization_space_ref=TEST_AUTHORIZATION_SPACE,
        conversation_id=reference,
        message=StoredMessage(
            message_id="msg_soft_delete_assistant",
            role=MessageRole.ASSISTANT,
            created_at=message_time,
            finish_reason=MessageFinishReason.COMPLETED,
            content_hash="hash_soft_delete_assistant",
            content_text="摘要已准备。",
        ),
        operation=None,
        idempotency_key_ref=None,
        request_hash=None,
        user_message_id=None,
        response=None,
        execution_ref="execution_soft_delete_assistant",
    )

    saved = await store.get_conversation(authorization_space_ref=TEST_AUTHORIZATION_SPACE, conversation_id=reference)
    assert saved is not None and saved.updated_at >= message_time
    last_activity = saved.updated_at
    rolled_back_at = created_at - timedelta(days=1)
    request_time = rolled_back_at
    first = await _delete_direct_conversation(service, reference, "trc_delete")
    request_time = last_activity + timedelta(days=1)
    retry = await _delete_direct_conversation(service, reference, "trc_delete_retry")
    assert first.deleted_at == retry.deleted_at == last_activity
    history = await _list_direct_conversations(service)
    assert reference not in {item.conversation_id for item in history.conversations}
    with pytest.raises(ConversationServiceError) as missing:
        await _get_direct_conversation(service, reference)
    assert missing.value.code.value == "CONVERSATION_NOT_FOUND"
    with pytest.raises(ConversationServiceError) as rejected:
        await _send_direct_message(
            service, reference, ConversationMessageCreate(message_text="删除后发送"), "trc_after_delete",
        )
    assert rejected.value.code.value == "CONVERSATION_NOT_FOUND"

    async with store.database.transaction(read_only=True) as connection:
        audits = await connection.fetch_all(
            """
            SELECT c.created_at, c.updated_at, c.deleted_at, a.created_at AS audit_created_at,
                   a.trace_id, a.operation_id, a.error_code
            FROM conversations c JOIN business_audit_events a
              ON a.authorization_space_ref=c.authorization_space_ref AND a.object_ref=c.conversation_id
            WHERE c.conversation_id=%s AND a.event_type='conversation_deleted'
            """,
            (reference,),
        )
        messages = await connection.fetch_all(
            "SELECT message_id FROM messages WHERE conversation_id=%s ORDER BY message_id", (reference,),
        )
    assert audits == [{
        "created_at": utc_microseconds(created_at), "updated_at": utc_microseconds(last_activity),
        "deleted_at": utc_microseconds(last_activity), "audit_created_at": utc_microseconds(rolled_back_at),
        "trace_id": "trc_delete", "operation_id": "businessWorkbenchDeleteConversation", "error_code": None,
    }]
    assert [row["message_id"] for row in messages] == ["msg_soft_delete_assistant", "msg_soft_delete_user"]
    assert await _postgres_store().get_conversation(
        authorization_space_ref=TEST_AUTHORIZATION_SPACE, conversation_id=reference,
    ) is None


async def test_postgres_session_fact_upsert_keeps_conversation_time_monotonic() -> None:
    """迟到事实不得倒退会话活动时间，较新事实仍应推进时间并可在重启后恢复。"""
    await _postgres_store().database.astart()
    created_at = datetime(2026, 8, 19, 9, 0, tzinfo=UTC)
    current_updated_at = created_at + timedelta(hours=3)
    older_fact_time = created_at + timedelta(hours=1)
    newer_fact_time = created_at + timedelta(hours=4)
    store = _postgres_store()
    await _add_test_conversation(
        store,
        StoredConversation(
            conversation_id="conv_fact_time",
            authorization_space_ref=TEST_AUTHORIZATION_SPACE,
            context_snapshot_ref="ctxs_fact_time",
            context_snapshot_hash="ctxh_fact_time",
            audit_ref="aud_fact_time",
            created_at=created_at,
            updated_at=current_updated_at,
        ),
    )
    await store.upsert_session_fact(
        authorization_space_ref=TEST_AUTHORIZATION_SPACE,
        conversation_id="conv_fact_time",
        fact=ConversationSessionFact(
            fact_key="context.task_state",
            fact_kind="task_state",
            fact_payload={"kind": "older"},
            source_text_hash="inh_fact_older",
            updated_at=older_fact_time,
        ),
    )
    after_older = await store.get_conversation(
        authorization_space_ref=TEST_AUTHORIZATION_SPACE, conversation_id="conv_fact_time"
    )
    assert after_older is not None
    assert after_older.updated_at == current_updated_at
    assert after_older.session_facts["context.task_state"].updated_at == older_fact_time
    await store.upsert_session_fact(
        authorization_space_ref=TEST_AUTHORIZATION_SPACE,
        conversation_id="conv_fact_time",
        fact=ConversationSessionFact(
            fact_key="context.task_state",
            fact_kind="task_state",
            fact_payload={"kind": "newer"},
            source_text_hash="inh_fact_newer",
            updated_at=newer_fact_time,
        ),
    )
    restored = await _postgres_store().get_conversation(
        authorization_space_ref=TEST_AUTHORIZATION_SPACE, conversation_id="conv_fact_time"
    )
    assert restored is not None
    assert restored.updated_at == newer_fact_time
    assert restored.session_facts["context.task_state"].updated_at == newer_fact_time


async def test_postgres_session_fact_upsert_reserves_writer_before_high_water_read(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """事实高水位读写必须阻断第二连接插入，并按串行提交顺序保留较新时间。

    monkeypatch（pytest.MonkeyPatch）表示在 owner 读取后注入第二连接写入尝试。
    """
    await _postgres_store().database.astart()
    conversation_id = "conv_fact_writer_reservation"
    created_at = datetime(2026, 8, 19, 9, 0, tzinfo=UTC)
    durable_updated_at = created_at + timedelta(hours=1)
    fact_updated_at = created_at + timedelta(hours=2)
    competing_updated_at = created_at + timedelta(hours=3)
    store = _postgres_store()
    await _add_test_conversation(
        store,
        StoredConversation(
            conversation_id=conversation_id,
            authorization_space_ref=TEST_AUTHORIZATION_SPACE,
            context_snapshot_ref="ctxs_fact_writer_reservation",
            context_snapshot_hash="ctxh_fact_writer_reservation",
            audit_ref="aud_fact_writer_reservation",
            created_at=created_at,
            updated_at=durable_updated_at,
        ),
    )
    competing_write_blocked = False
    competing_write_committed_in_gap = False

    async def write_competing_time() -> None:
        """第二事务先以 NOWAIT 尝试锁定同一行，再推进较新时间。"""
        async with store.database.transaction() as connection:
            await connection.fetch_one(
                (
                    "SELECT conversation_id FROM conversations WHERE authorization_space_ref=%s AND con"
                    "versation_id=%s FOR UPDATE NOWAIT"
                ),
                (TEST_AUTHORIZATION_SPACE, conversation_id),
            )
            assert (
                await connection.execute(
                    "UPDATE conversations SET updated_at=%s WHERE authorization_space_ref=%s AND conversation_id=%s",
                    (utc_microseconds(competing_updated_at), TEST_AUTHORIZATION_SPACE, conversation_id),
                )
                == 1
            )

    async def require_then_try_competing_write(
        connection: PostgresTransaction, authorization_space_ref: str, target_conversation_id: str, *, for_update: bool,
    ) -> PostgresRow:
        """正式读高水位后立即尝试独立行锁，第一事务结束前必须失败。"""
        nonlocal competing_write_blocked, competing_write_committed_in_gap
        row = await _require_postgres_conversation(connection, authorization_space_ref, target_conversation_id,
                                                   for_update=for_update)
        try:
            await write_competing_time()
        except PostgresError as exc:
            assert exc.sqlstate == "55P03"
            competing_write_blocked = True
        else:
            competing_write_committed_in_gap = True
        return row

    monkeypatch.setattr(postgres_conversation_facts_module, "_require_conversation", require_then_try_competing_write)
    await store.upsert_session_fact(
        authorization_space_ref=TEST_AUTHORIZATION_SPACE,
        conversation_id=conversation_id,
        fact=ConversationSessionFact(
            fact_key="context.task_state",
            fact_kind="task_state",
            fact_payload={"kind": "serialized"},
            source_text_hash="inh_fact_writer_reservation",
            updated_at=fact_updated_at,
        ),
    )
    if competing_write_blocked:
        await write_competing_time()
    restored = await _postgres_store().get_conversation(
        authorization_space_ref=TEST_AUTHORIZATION_SPACE, conversation_id=conversation_id
    )
    assert competing_write_blocked is True
    assert competing_write_committed_in_gap is False
    assert restored is not None
    assert restored.updated_at == competing_updated_at
    assert restored.session_facts["context.task_state"].updated_at == fact_updated_at
