"""真实空间目录与会话库的创建闭环；一次数据库准备覆盖缺失、空空间和规范范围回读。"""

import time
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from unittest.mock import Mock

import pytest

from agent_contracts.knowledge.context import KnowledgeAudienceKind, KnowledgeScopeV1
from agent_contracts.knowledge.purpose import GENERAL_KNOWLEDGE_POLICY_V1
from agent_contracts.knowledge.query_request import KnowledgeQueryPlan
from app.application.conversation.commands import UuidReferenceFactory
from app.application.conversation.knowledge_runtime import KnowledgeConversationRuntime
from app.application.conversation.service import ConversationService
from app.infrastructure.conversation_store.store import PostgresConversationStore
from app.infrastructure.postgres import PostgresDatabase
from knowledge_base.adapters.postgres.query import _Session
from knowledge_base.application.query.service import KnowledgeQueryServiceV1
from knowledge_base.ports.query import QueryCatalogSessionPort
from tests.identity_access_test_support import build_test_trusted_context
from tests.integration.knowledge_base.storage.postgres_catalog_test_support import (
    _delete_registered_space,
    _digest,
    _register_space,
    _uuid7,
)
from tests.integration.knowledge_base.storage.postgres_integration_support import _Pg18Harness

pytestmark = [pytest.mark.anyio, pytest.mark.skipif(
    not hasattr(time, "CLOCK_BOOTTIME"), reason="知识 PostgreSQL 查询截止使用 Linux CLOCK_BOOTTIME",
)]


class _Catalog:
    """只把测试角色连接交给正式 SQL 读取器，空间状态及唯一性均由真实数据库裁决。"""

    def __init__(self, database: _Pg18Harness) -> None:
        self._database = database

    @asynccontextmanager
    async def session(self, *, deadline_boottime_ns: int) -> AsyncIterator[QueryCatalogSessionPort]:
        """按正式查询器开启只读可重复读事务，不缓存空间或授权状态。"""
        async with await self._database.connect_async() as connection, connection.transaction():
            await connection.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY")
            async with connection.cursor() as cursor:
                yield _Session(cursor, deadline_boottime_ns)

    async def require_unchanged(self, plan: KnowledgeQueryPlan) -> None:
        """创建只解析空间，不应进入检索计划或活动知识版本核验。"""
        raise AssertionError("创建会话不应核验知识查询计划")


async def test_conversation_creation_checks_live_space_before_persistence(
    pg18: _Pg18Harness, postgres_core_database: PostgresDatabase,
) -> None:
    """两类缺失空间返回 503 且不落库；登记未发布空空间后创建及所有回读成功，普通聊天始终可创建。"""
    database = postgres_core_database
    await database.astart()
    operations: list[str] = []
    try:
        store = PostgresConversationStore(database, storage_generation=database.profile.storage_generation)
        await store.astart()
        unused = Mock()
        query = KnowledgeQueryServiceV1(
            catalog=_Catalog(pg18), index=unused, verification=unused, tokenizer=unused, content=unused, numeric=unused,
            use_policy=GENERAL_KNOWLEDGE_POLICY_V1,
        )
        runtime = KnowledgeConversationRuntime(
            query=query, authenticator=None,
            clock=lambda: (datetime.now(UTC), time.clock_gettime_ns(time.CLOCK_BOOTTIME)),
            new_uuidv7=unused, as_of_label=unused,
            use_policy=GENERAL_KNOWLEDGE_POLICY_V1,
        )
        from app.application.conversation.errors import ConversationServiceError
        from app.schemas.window import ConversationCreateRequest

        trusted = build_test_trusted_context(scope_refs=("ai.conversations.write",))
        service = ConversationService(store, UuidReferenceFactory(), knowledge_runtime=runtime)
        plain = await service.create_conversation(ConversationCreateRequest(), trusted_context=trusted)
        for audience in KnowledgeAudienceKind:
            with pytest.raises(ConversationServiceError) as rejected:
                await service.create_conversation(
                    ConversationCreateRequest(knowledge_audience_kind=audience), trusted_context=trusted)
            assert rejected.value.status_code == 503 and rejected.value.code.value == "SERVICE_NOT_READY"
        async with database.transaction(read_only=True) as connection:
            row = await connection.fetch_one("SELECT count(*) AS count FROM conversations")
            assert row is not None and row["count"] == 1

        expected: list[tuple[str, KnowledgeScopeV1 | None]] = [(plain.conversation_id, None)]
        for index, audience in enumerate(KnowledgeAudienceKind):
            scope = KnowledgeScopeV1(
                audience,
                trusted.org_context_ref if audience is KnowledgeAudienceKind.ORGANIZATION_PRIVATE else None,
                use_context="general_assistance",
            )
            operation = _uuid7(9000 + index)
            operations.append(operation)
            with pg18.connect("control") as connection, connection.transaction(), connection.cursor() as cursor:
                _register_space(cursor, operation_ref=operation, audience_kind=audience.value,
                                organization_context_ref=scope.organization_context_ref,
                                request_digest=_digest(f"create-conversation-{audience.value}"))
            created = await service.create_conversation(
                ConversationCreateRequest(knowledge_audience_kind=audience), trusted_context=trusted)
            expected.append((created.conversation_id, scope))
        for conversation_id, expected_scope in expected:
            for history_limit in (0, 8):
                loaded = await store.get_conversation_context(
                    authorization_space_ref=trusted.authorization_space_ref,
                    conversation_id=conversation_id, history_limit=history_limit,
                )
                assert loaded is not None and loaded.conversation.knowledge_scope == expected_scope
            full = await store.get_conversation(
                authorization_space_ref=trusted.authorization_space_ref, conversation_id=conversation_id,
            )
            assert full is not None and full.knowledge_scope == expected_scope
        assert unused.mock_calls == []
    finally:
        await database.aclose()
        for operation in operations:
            _delete_registered_space(pg18, operation)
