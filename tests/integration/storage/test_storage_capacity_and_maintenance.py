"""用正式应用数据库验证容量采样、写入限额和到期清理。"""

from __future__ import annotations

from dataclasses import replace
from datetime import UTC, datetime, timedelta, timezone
from unittest.mock import Mock

import pytest

from app.application.conversation.contracts import StoredConversation
from app.application.conversation.errors import ConversationServiceError
from app.application.conversation.session_facts import ConversationSessionFact
from app.application.request_governance import (
    LocalRequestGovernanceConfig,
    RequestGovernanceLease,
    stable_conversation_governance_key,
)
from app.application.tasks.models import TaskOwner
from app.infrastructure.conversation_store.attachments import PostgresAttachmentStore
from app.infrastructure.conversation_store.request_governance import PostgresRequestGovernanceStore
from app.infrastructure.conversation_store.store import PostgresConversationStore
from app.infrastructure.postgres import (
    PostgresDatabase,
    PostgresIntegrityError,
    PostgresUnavailableError,
    utc_microseconds,
)
from app.infrastructure.storage.governance import StorageCapacityLevel, StorageGovernancePolicy
from app.schemas.attachments import AttachmentCreate
from app.schemas.conversation import MessageRole
from app.schemas.response import ErrorCode
from tests.business_audit_test_support import (
    WorkbenchConversationOwner,
    build_test_creation_audit,
    build_test_deletion_audit,
)
from tests.postgres_store_fixtures import factory as factory
from tests.postgres_store_fixtures import postgres_test_deployment_kind as postgres_test_deployment_kind
from tests.unit.storage.storage_test_support import stored_message as _message

pytestmark = pytest.mark.anyio

_OWNER = WorkbenchConversationOwner("principal_storage_unit")


def _conversation(conversation_id: str, *, created_at: datetime | None = None) -> StoredConversation:
    """构造不含业务原文之外内部信息的最小会话记录。

    参数:
        conversation_id（str）表示测试会话稳定引用。
        created_at（datetime | None）表示可选冻结创建时间；为空时使用固定 UTC 时间。

    返回:
        StoredConversation: 绑定固定 owner 且尚无消息的会话记录。
    """

    active_time = created_at or datetime(2026, 7, 1, tzinfo=UTC)
    return StoredConversation(
        conversation_id=conversation_id,
        authorization_space_ref=_OWNER,
        context_snapshot_ref=f"context_{conversation_id}",
        context_snapshot_hash=f"hash_{conversation_id}",
        audit_ref=f"audit_{conversation_id}",
        created_at=active_time,
        updated_at=active_time,
    )


async def _store(
    database: PostgresDatabase, *, policy: StorageGovernancePolicy | None = None
) -> PostgresConversationStore:
    """绑定真实候选池和测试策略，完整 Schema 由迁移 fixture 安装。"""
    store = PostgresConversationStore(
        database, storage_generation=database.profile.storage_generation, governance_policy=policy
    )
    await store.astart()
    return store


async def _add_conversation(store: PostgresConversationStore, conversation: StoredConversation) -> None:
    """通过原生异步工作单元一起写入会话及创建审计。"""
    await store.add_conversation(conversation, build_test_creation_audit(conversation))


async def _sample(admin: PostgresDatabase, *, total: int, free: int) -> None:
    """维护身份提交当前时点的卷容量样本。"""
    async with admin.transaction() as tx:
        await tx.execute(
            "UPDATE app_ops.capacity_sample SET disk_total_bytes=%s,disk_free_bytes=%s,observed_at_us=%s",
            (total, free, utc_microseconds(datetime.now(UTC))),
        )


async def test_capacity_uses_actual_database_size_and_stricter_host_condition(
    factory: PostgresDatabase,
    postgres_admin_database: PostgresDatabase,
) -> None:
    """宿主报告零占用时数据库仍有已分配的数据页，宿主绝对线或比例线均可升级水位。"""
    host_bytes = 100 * 1024**3
    async with postgres_admin_database as admin:
        await _sample(admin, total=host_bytes, free=host_bytes)
        store = await _store(factory)
        async with factory.transaction(read_only=True) as connection:
            relation = await connection.fetch_one("SELECT pg_relation_size('app_ops.capacity_sample') AS bytes")
        snapshot = await store.inspect_storage_capacity()
        assert relation is not None and 0 < relation["bytes"] <= snapshot.logical_used_bytes
        assert snapshot.disk_total_bytes == snapshot.disk_free_bytes == host_bytes
        await _sample(admin, total=10 * 1024**3, free=int(1.5 * 1024**3))
        warning = await store.inspect_storage_capacity()
        assert warning.level is StorageCapacityLevel.DEGRADED and warning.reason_code == "STORAGE_DISK_SOFT_LIMIT"
        await _sample(admin, total=100 * 1024**3, free=4 * 1024**3)
        blocked = await store.inspect_storage_capacity()
        assert blocked.level is StorageCapacityLevel.BLOCKED and blocked.reason_code == "STORAGE_DISK_HARD_LIMIT"


async def test_capacity_monitor_rejects_untrusted_or_expired_host_samples(
    factory: PostgresDatabase, postgres_admin_database: PostgresDatabase,
    monkeypatch: pytest.MonkeyPatch, subtests: pytest.Subtests,
) -> None:
    """每种异常单独提交，容量读取与新会话受理均报告采样不可用。"""
    now = datetime(2026, 7, 1, tzinfo=UTC)
    clock = Mock(wraps=datetime)
    clock.now.return_value = now
    monkeypatch.setattr("app.infrastructure.postgres.capacity.datetime", clock)
    store = await _store(factory)
    async with postgres_admin_database as admin:
        for fault, observed_at in (
            ("missing", None), ("stale", now - timedelta(seconds=61)),
            ("future", now + timedelta(seconds=6)), ("wrong_instance", now),
        ):
            with subtests.test(fault=fault):
                async with admin.transaction() as tx:
                    await tx.execute("DELETE FROM app_ops.capacity_sample")
                    if observed_at is not None:
                        await tx.execute(
                            "INSERT INTO app_ops.capacity_sample "
                            "(singleton,instance_id,disk_total_bytes,disk_free_bytes,observed_at_us) "
                            "VALUES (1,%s,%s,%s,%s)",
                            ("other_instance" if fault == "wrong_instance" else admin.profile.instance_id,
                             100 * 1024**3, 80 * 1024**3, utc_microseconds(observed_at)),
                        )
                with pytest.raises(PostgresUnavailableError, match="postgres_capacity_sample_stale"):
                    await store.inspect_storage_capacity()
                with pytest.raises(PostgresUnavailableError, match="postgres_capacity_sample_stale"):
                    await _add_conversation(store, _conversation("unavailable_capacity"))
                async with factory.transaction(read_only=True) as tx:
                    assert await tx.fetch_all("SELECT conversation_id FROM conversations") == []


async def test_capacity_sample_constraints_reject_impossible_host_values(
    factory: PostgresDatabase, postgres_admin_database: PostgresDatabase, subtests: pytest.Subtests,
) -> None:
    """每次写入分别触发容量 CHECK，独立只读事务确认原采样完整。"""
    async with factory.transaction(read_only=True) as tx:
        original = await tx.fetch_one("SELECT * FROM app_ops.capacity_sample WHERE singleton=1")
    assert original is not None
    async with postgres_admin_database as admin:
        for total, free in ((0, 1), (100, -1), (100, 101)):
            with subtests.test(total=total, free=free):
                with pytest.raises(PostgresIntegrityError) as rejected:
                    await _sample(admin, total=total, free=free)
                assert rejected.value.sqlstate == "23514"
                async with factory.transaction(read_only=True) as tx:
                    assert await tx.fetch_one("SELECT * FROM app_ops.capacity_sample WHERE singleton=1") == original


async def test_logical_soft_threshold_is_degraded(factory: PostgresDatabase) -> None:
    """实际数据库大小达到 80% 但低于 95% 时只降级，不得阻写。

    参数:
        factory（PostgresDatabase）表示当前测试独立的已启动 PostgreSQL 池。
    """

    initial = await _store(factory)
    baseline = (await initial.inspect_storage_capacity()).logical_used_bytes
    policy = StorageGovernancePolicy(max_logical_bytes=max(1, int(baseline / 0.85)))
    snapshot = await (await _store(factory, policy=policy)).inspect_storage_capacity()
    assert snapshot.level is StorageCapacityLevel.DEGRADED
    assert snapshot.reason_code == "STORAGE_LOGICAL_SOFT_LIMIT"


async def test_hard_capacity_blocks_only_new_conversations_and_messages(factory: PostgresDatabase) -> None:
    """507 阻写不得影响读取、软删除和到期物理清理。

    参数:
        factory（PostgresDatabase）表示当前测试独立的已启动 PostgreSQL 池。
    """

    initial = await _store(factory)
    await _add_conversation(initial, _conversation("conversation_existing"))
    # 验证阻写行为，不用两次采样之间可变的数据库大小反推临界值。
    blocked = await _store(factory, policy=StorageGovernancePolicy(max_logical_bytes=1))
    snapshot = await blocked.inspect_storage_capacity()
    assert snapshot.level is StorageCapacityLevel.BLOCKED and snapshot.reason_code == "STORAGE_LOGICAL_HARD_LIMIT"

    with pytest.raises(ConversationServiceError) as create_error:
        await _add_conversation(blocked, _conversation("conversation_rejected"))
    assert create_error.value.code is ErrorCode.STORAGE_CAPACITY_EXCEEDED
    assert create_error.value.status_code == 507
    with pytest.raises(ConversationServiceError) as message_error:
        await blocked.append_user_message_and_bind_idempotency(
            authorization_space_ref=_OWNER, conversation_id="conversation_existing",
            message=_message("message_blocked", MessageRole.USER, "容量不足"), operation=None, idempotency_key_ref=None,
            request_hash=None, execution_ref="execution_blocked",
        )
    assert message_error.value.code is ErrorCode.STORAGE_CAPACITY_EXCEEDED
    existing = await blocked.get_conversation(authorization_space_ref=_OWNER, conversation_id="conversation_existing")
    assert existing is not None and not existing.messages

    deleted_at = datetime(2026, 7, 2, tzinfo=UTC)
    await blocked.mark_conversation_deleted(
        authorization_space_ref=_OWNER,
        conversation_id="conversation_existing",
        deletion_audit=build_test_deletion_audit(
            authorization_space_ref=_OWNER,
            conversation_id="conversation_existing",
            trace_id="trace_delete",
        ),
        deleted_at=deleted_at,
    )
    report = await blocked.run_storage_maintenance(current_time=deleted_at + timedelta(days=8))
    assert report.purged_conversations == 1


async def test_audit_and_attachment_expiry_use_the_maintenance_instant(factory: PostgresDatabase) -> None:
    """审计和附件共用维护时点，正负十四小时时区下仍区分截止瞬间和后一微秒。"""
    store = await _store(factory)
    attachments = PostgresAttachmentStore(factory)
    owner = TaskOwner(source="workbench", namespace=_OWNER, principal_id="principal_storage_unit")
    exact = _conversation("conversation_audit_exact")
    future = _conversation("conversation_audit_future")
    await _add_conversation(store, exact)
    await _add_conversation(store, future)
    cutoff = exact.created_at + timedelta(days=7)
    exact_expiry = cutoff.astimezone(timezone(timedelta(hours=14)))
    future_expiry = (cutoff + timedelta(microseconds=1)).astimezone(timezone(-timedelta(hours=14)))
    for conversation, expiry, audit_ref in (
        (exact, exact_expiry, "aud_offset_exact"),
        (future, future_expiry, "aud_offset_future"),
    ):
        record = build_test_deletion_audit(
            authorization_space_ref=_OWNER, conversation_id=conversation.conversation_id, trace_id=f"trace_{audit_ref}"
        )
        await store.append_business_audit(
            replace(record, audit_ref=audit_ref, created_at=expiry - timedelta(days=7), retention_expires_at=expiry)
        )
        file = await attachments.register(owner, conversation.conversation_id, AttachmentCreate(
            request_key=audit_ref, filename="report.pdf", media_type="application/pdf", size_bytes=4,
        ))
        async with factory.transaction() as connection:
            await connection.execute("UPDATE conversation_attachments SET expires_at=%s WHERE attachment_ref=%s",
                                     (expiry, file.attachment_ref))

    report = await store.run_storage_maintenance(current_time=cutoff)

    async with factory.transaction(read_only=True) as connection:
        remaining = {
            str(row["audit_ref"]) for row in await connection.fetch_all("SELECT audit_ref FROM business_audit_events")
        }
        assert await connection.fetch_all("SELECT request_key FROM conversation_attachments") == [
            {"request_key": "aud_offset_future"}
        ]
    assert report.purged_business_audit_records == 1
    assert "aud_offset_exact" not in remaining
    assert "aud_offset_future" in remaining
    assert exact.audit_ref in remaining and future.audit_ref in remaining


async def test_conversation_limit_reserves_complete_user_assistant_commit(factory: PostgresDatabase) -> None:
    """接收用户消息时为同轮助手答复预留空间，被拒的用户消息不会落库。

    参数:
        factory（PostgresDatabase）表示当前测试独立的已启动 PostgreSQL 池。
    """

    policy = StorageGovernancePolicy(
        conversation_max_messages=2,
    )
    store = await _store(factory, policy=policy)
    await _add_conversation(store, _conversation("conversation_limit"))
    await store.append_user_message_and_bind_idempotency(
        authorization_space_ref=_OWNER,
        conversation_id="conversation_limit",
        message=_message("message_user", MessageRole.USER, "第一条消息"),
        operation=None,
        idempotency_key_ref=None,
        request_hash=None,
        execution_ref="execution_limit_initial",
    )
    await store.append_assistant_message_and_complete_idempotency(
        authorization_space_ref=_OWNER,
        conversation_id="conversation_limit",
        message=_message("message_assistant", MessageRole.ASSISTANT, "第一条回答"),
        operation=None,
        idempotency_key_ref=None,
        request_hash=None,
        user_message_id=None,
        response=None,
        execution_ref="execution_limit_initial",
    )

    with pytest.raises(ConversationServiceError) as limit_error:
        await store.append_user_message_and_bind_idempotency(
            authorization_space_ref=_OWNER,
            conversation_id="conversation_limit",
            message=_message("message_rejected", MessageRole.USER, "不应落库"),
            operation=None,
            idempotency_key_ref=None,
            request_hash=None,
            execution_ref="execution_limit_rejected",
        )
    assert limit_error.value.code is ErrorCode.CONVERSATION_LIMIT_REACHED
    conversation = await store.get_conversation(authorization_space_ref=_OWNER, conversation_id="conversation_limit")
    assert conversation is not None
    assert [message.message_id for message in conversation.messages] == ["message_user", "message_assistant"]


async def test_maintenance_is_bounded_cascading_and_idempotent(factory: PostgresDatabase) -> None:
    """每轮最多两批，满七天级联清理，未到期的软删除会话保留，重复执行保持幂等。

    参数:
        factory（PostgresDatabase）表示当前测试独立的已启动 PostgreSQL 池。
    """

    policy = StorageGovernancePolicy(maintenance_batch_size=2, maintenance_max_batches=2)
    store = await _store(factory, policy=policy)
    governance = PostgresRequestGovernanceStore(factory)
    governance_config = LocalRequestGovernanceConfig(
        message_account_rate_limit_per_minute=100,
        message_conversation_rate_limit_per_minute=100,
        message_rate_window_seconds=60,
        message_global_concurrency_limit=10,
        message_conversation_concurrency_limit=1,
    )
    current_time = datetime(2026, 7, 10, tzinfo=UTC)
    expired_delete_time = current_time - timedelta(days=8)
    recent_delete_time = current_time - timedelta(days=6)
    for index in range(6):
        conversation_id = f"conversation_{index}"
        conversation = _conversation(conversation_id)
        conversation.messages.append(_message(f"message_{index}", MessageRole.USER, "待级联消息"))
        conversation.next_sequence = 1
        conversation.session_facts["fact"] = ConversationSessionFact(
            fact_key="fact",
            fact_kind="unit",
            fact_payload={"value": str(index)},
            source_text_hash=f"source_{index}",
            updated_at=datetime(2026, 7, 1, tzinfo=UTC),
        )
        await _add_conversation(store, conversation)
        await store.reserve_message_idempotency(
            authorization_space_ref=_OWNER,
            conversation_id=conversation_id,
            operation="message_send",
            idempotency_key_ref=f"idempotency_{index}",
            request_hash=f"request_{index}",
            retention_seconds=7 * 24 * 60 * 60,
            execution_ref=f"execution_{index}",
        )
        lease = await governance.acquire_message_send(
            config=governance_config,
            account_key=f"workbench_account:synthetic_{index}",
            conversation_id=stable_conversation_governance_key(_OWNER, conversation_id),
            now_seconds=current_time.timestamp(),
            lease_id=f"governance_lease_{index}",
        )
        assert isinstance(lease, RequestGovernanceLease)
        await store.mark_conversation_deleted(
            authorization_space_ref=_OWNER, conversation_id=conversation_id,
            deletion_audit=build_test_deletion_audit(
                authorization_space_ref=_OWNER, conversation_id=conversation_id, trace_id=f"trace_delete_{index}",
            ),
            deleted_at=expired_delete_time if index < 5 else recent_delete_time,
        )

    first = await store.run_storage_maintenance(current_time=current_time)
    assert (first.purged_conversations, first.batches) == (4, 2)
    async with factory.transaction() as connection:
        counts: dict[str, int] = {}
        for table in ("conversations", "messages", "session_facts", "message_idempotency_records"):
            row = await connection.fetch_one(f"SELECT COUNT(*) AS count FROM {table}")
            assert row is not None
            counts[table] = row["count"]
        rates = await connection.fetch_one(
            "SELECT COUNT(*) AS count FROM request_rate_events WHERE scope='message_conversation'"
        )
        leases = await connection.fetch_one("SELECT COUNT(*) AS count FROM request_concurrency_leases")
        assert rates is not None and leases is not None
        conversation_rate_count, lease_count = rates["count"], leases["count"]
    assert counts == {
        "conversations": 2,
        "messages": 2,
        "session_facts": 2,
        "message_idempotency_records": 2,
    }
    assert (conversation_rate_count, lease_count) == (2, 4)

    second = await store.run_storage_maintenance(current_time=current_time)
    third = await store.run_storage_maintenance(current_time=current_time)
    assert (second.purged_conversations, second.batches) == (1, 1)
    assert (third.purged_conversations, third.batches) == (0, 0)
    async with factory.transaction() as connection:
        remaining = await connection.fetch_all("SELECT conversation_id FROM conversations")
    assert [row["conversation_id"] for row in remaining] == ["conversation_5"]
