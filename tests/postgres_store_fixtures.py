"""为正式应用测试选择 PostgreSQL 部署范围，并按需启动核心连接池和会话仓储。"""

from __future__ import annotations

from collections.abc import AsyncIterator
from typing import TYPE_CHECKING

import pytest

if TYPE_CHECKING:
    from agent_contracts.deployment.postgres_roles import ApplicationDeploymentKind
    from app.infrastructure.conversation_store.store import PostgresConversationStore
    from app.infrastructure.postgres import PostgresDatabase


@pytest.fixture
def postgres_test_deployment_kind() -> ApplicationDeploymentKind:
    """按正式应用的核心、认证与控制域重建数据库。"""
    return "production"


@pytest.fixture
async def factory(postgres_core_database: PostgresDatabase, anyio_backend: str) -> AsyncIterator[PostgresDatabase]:
    """每例使用所选正式部署的完整 Schema 和独立职责池，池与测试共享事件循环。"""
    await postgres_core_database.astart()
    try:
        yield postgres_core_database
    finally:
        await postgres_core_database.aclose()


@pytest.fixture
async def conversation_database(factory: PostgresDatabase) -> PostgresConversationStore:
    """共享完整核心结构，仓储启动核对迁移登记与实际目录。"""
    from app.infrastructure.conversation_store.store import PostgresConversationStore

    store = PostgresConversationStore(factory, storage_generation=factory.profile.storage_generation)
    await store.astart()
    return store
