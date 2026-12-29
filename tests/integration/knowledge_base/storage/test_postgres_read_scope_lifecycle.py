"""在 PostgreSQL 18 验证共享 session 库上的只读 scope 连接与事务生命周期。"""

from __future__ import annotations

import asyncio
import time
from decimal import Decimal
from types import TracebackType
from typing import Any

import pytest

import knowledge_base.adapters.postgres.read_scope as read_scope
from knowledge_base.adapters.postgres.connection import postgres_async_connection_idle_v1
from knowledge_base.adapters.postgres.contract import PostgresCredentialProfileV1
from knowledge_base.adapters.postgres.query_session import PostgresQuerySessionDriverV1
from tests.integration.knowledge_base.storage.postgres_integration_support import _Pg18Harness

_SPACE_REF = "0199b313-7d42-7b9b-a8cf-000000000001"


class _QueryRoleConnectionManager:
    """用 storage 共享 harness 的 query role 连接并在退出时关闭。"""

    def __init__(self, pg18: _Pg18Harness) -> None:
        self._pg18 = pg18
        self.connection: Any | None = None
        self.exit_exception: BaseException | None = None
        self.exit_count = 0

    async def __aenter__(self) -> Any:
        self.connection = await self._pg18.connect_async(role="query")
        return self.connection

    async def __aexit__(
        self,
        _exception_type: type[BaseException] | None,
        exception: BaseException | None,
        _traceback: TracebackType | None,
    ) -> bool:
        self.exit_count += 1
        self.exit_exception = exception
        if self.connection is not None:
            await self.connection.close()
        return False


@pytest.mark.integration
def test_postgres_read_scope_reuses_idle_query_connection_with_fresh_read_only_transactions(
    pg18: _Pg18Harness,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """同 scope 复用同一真实 backend，但事务与本地 GUC 重置；scope 退出关闭且下次新建。"""

    async def scenario() -> None:
        managers: list[_QueryRoleConnectionManager] = []

        def open_query_connection(
            profile: PostgresCredentialProfileV1,
            *,
            endpoints: object | None = None,
        ) -> _QueryRoleConnectionManager:
            assert profile is PostgresCredentialProfileV1.QUERY_READER
            assert endpoints is None
            manager = _QueryRoleConnectionManager(pg18)
            managers.append(manager)
            return manager

        monkeypatch.setattr(read_scope, "open_postgres_async_transaction_connection", open_query_connection)
        scope = read_scope.PostgresKnowledgeReadScopeV1()

        deadline = time.clock_gettime_ns(time.CLOCK_BOOTTIME) + 3_000_000_000
        first_connection: Any | None = None
        async with scope.scope(deadline_boottime_ns=deadline):
            async with scope.connection() as connection:
                first_connection = connection
                assert postgres_async_connection_idle_v1(connection)
                async with connection.transaction(), connection.cursor() as cursor:
                    await cursor.execute("SET TRANSACTION READ ONLY")
                    await cursor.execute(
                        "SELECT pg_catalog.current_setting('jit'), pg_catalog.current_setting('statement_timeout')"
                    )
                    original_settings = await cursor.fetchone()
                    await cursor.execute("SET LOCAL jit=on")
                    driver = PostgresQuerySessionDriverV1(cursor, deadline)
                    await driver._execute(
                        "SELECT pg_catalog.pg_backend_pid(), pg_catalog.transaction_timestamp(), "
                        "pg_catalog.current_setting('transaction_read_only'), pg_catalog.current_setting('jit'), "
                        "extract(epoch FROM pg_catalog.current_setting('statement_timeout')::interval)*1000"
                    )
                    first_row = await cursor.fetchone()
                    assert first_row is not None
                    first_pid, first_started_at, first_read_only, query_jit, query_timeout = first_row
                    assert query_jit == "off"
                    assert isinstance(query_timeout, Decimal)
                    assert 0 < query_timeout <= 3000
                    await cursor.execute(
                        "SELECT pg_catalog.set_config('kb_control.space_ref', %s, true)",
                        (_SPACE_REF,),
                    )
                    space_row = await cursor.fetchone()
                    assert space_row is not None
                    assert space_row[0] == _SPACE_REF
                    assert first_read_only == "on"
                    assert not postgres_async_connection_idle_v1(connection)
                assert postgres_async_connection_idle_v1(connection)

            async with scope.connection() as reused_connection:
                assert reused_connection is first_connection
                async with reused_connection.transaction(), reused_connection.cursor() as cursor:
                    await cursor.execute("SET TRANSACTION READ ONLY")
                    await cursor.execute(
                        "SELECT pg_catalog.pg_backend_pid(), pg_catalog.transaction_timestamp(), "
                        "pg_catalog.current_setting('transaction_read_only'), "
                        "pg_catalog.current_setting('kb_control.space_ref', true)"
                    )
                    second_row = await cursor.fetchone()
                    assert second_row is not None
                    second_pid, second_started_at, second_read_only, second_space_ref = second_row
                    assert second_read_only == "on"
                    assert second_space_ref in (None, "")
                    await cursor.execute(
                        "SELECT pg_catalog.current_setting('jit'), pg_catalog.current_setting('statement_timeout')"
                    )
                    assert await cursor.fetchone() == original_settings
                assert postgres_async_connection_idle_v1(reused_connection)

        assert first_connection is not None
        assert managers[0].connection is not None
        assert managers[0].connection.closed
        assert managers[0].connection is first_connection
        assert first_pid == second_pid
        assert first_started_at != second_started_at
        assert len(managers) == 1
        assert managers[0].exit_count == 1
        assert managers[0].exit_exception is None

        next_deadline = time.clock_gettime_ns(time.CLOCK_BOOTTIME) + 3_000_000_000
        second_scope_connection: Any | None = None
        async with scope.scope(deadline_boottime_ns=next_deadline), scope.connection() as connection:
            second_scope_connection = connection
            async with connection.transaction(), connection.cursor() as cursor:
                await cursor.execute("SET TRANSACTION READ ONLY")
                await cursor.execute("SELECT pg_catalog.pg_backend_pid()")
                next_scope_row = await cursor.fetchone()
                assert next_scope_row is not None
                second_scope_pid = next_scope_row[0]

        assert second_scope_connection is not None
        assert second_scope_connection is not first_connection
        assert managers[1].connection is not None
        assert managers[1].connection.closed
        assert managers[1].connection is second_scope_connection
        assert second_scope_pid != first_pid
        assert len(managers) == 2
        assert all(manager.exit_count == 1 and manager.exit_exception is None for manager in managers)

        business_error = RuntimeError("read-scope close identity marker")
        failure_deadline = time.clock_gettime_ns(time.CLOCK_BOOTTIME) + 3_000_000_000
        with pytest.raises(RuntimeError) as caught:
            async with scope.scope(deadline_boottime_ns=failure_deadline), scope.connection():
                raise business_error
        assert caught.value is business_error
        assert len(managers) == 3
        assert managers[-1].exit_count == 1
        assert managers[-1].exit_exception is business_error
        assert managers[-1].connection is not None and managers[-1].connection.closed

    asyncio.run(scenario())
