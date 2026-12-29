"""用真实 PostgreSQL 验证请求治理的锁、目录、约束与租约事实。"""

import asyncio
from dataclasses import replace

import pytest

from app.application.request_governance import (
    LocalRequestGovernor,
    RateLimitRejection,
    RequestGovernanceLease,
    default_local_request_governance_config,
)
from app.infrastructure.async_io import BoundedBlockingIoRunner
from app.infrastructure.conversation_store.request_governance import PostgresRequestGovernanceStore
from app.infrastructure.postgres import PostgresDatabase, PostgresError, PostgresRow
from tests.postgres_store_fixtures import postgres_test_deployment_kind as postgres_test_deployment_kind

pytestmark = [pytest.mark.integration, pytest.mark.anyio]

_REQUEST_LIMITS = default_local_request_governance_config()
_INSERT_RATE = "INSERT INTO request_rate_events(scope,key,created_at) VALUES (%s,%s,%s)"
_INSERT_LEASE = (
    "INSERT INTO request_concurrency_leases (lease_id,scope,key,heartbeat_at,expires_at) VALUES (%s,%s,%s,%s,%s)"
)


async def test_native_postgres_wait_and_cancellation_keep_event_loop_responsive(
    postgres_core_database: PostgresDatabase,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """真实 PG 锁等待可取消且不占阻塞 runner，独立异步事务仍能完成。"""

    async def forbidden_thread_dispatch(*_args: object, **_kwargs: object) -> object:
        """原生数据库事务不得被转交同步执行器。"""
        raise AssertionError("native_postgres_used_blocking_runner")

    monkeypatch.setattr(BoundedBlockingIoRunner, "run", forbidden_thread_dispatch)
    async with postgres_core_database as pool:
        store = PostgresRequestGovernanceStore(pool)
        await store.astart()
        async with pool.transaction() as blocker:
            await blocker.lock("request-governance", "message_send")
            pending = asyncio.create_task(
                store.acquire_message_send(
                    config=_REQUEST_LIMITS,
                    account_key="client_native",
                    conversation_id="conversation_native",
                    now_seconds=100.0,
                    lease_id="lease_native_cancelled",
                )
            )
            try:
                # 独立事务看到实际 advisory 等待后才取消，不用调度先后猜测是否进入数据库。
                async with asyncio.timeout(2):
                    while True:
                        async with pool.transaction(read_only=True) as probe:
                            result = await probe.fetch_one(
                                "SELECT EXISTS(SELECT 1 FROM pg_catalog.pg_stat_activity WHERE "
                                "datname=current_database() AND usename=current_user AND wait_event='advisory' "
                                "AND pid<>pg_backend_pid()) AS waiting"
                            )
                        if result is not None and result["waiting"]:
                            break
                        await asyncio.sleep(0)
                assert not pending.done()
            finally:
                pending.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await pending
        assert await _stored_facts(pool) == ([], [])
        acquired = await store.acquire_message_send(
            config=_REQUEST_LIMITS,
            account_key="client_native",
            conversation_id="conversation_native",
            now_seconds=100.0,
            lease_id="lease_native_after_cancel",
        )
        assert isinstance(acquired, RequestGovernanceLease)
        await store.release_message_send(acquired.lease_id)


async def test_postgres_governance_checks_catalog_before_current_lease_operations(
    postgres_core_database: PostgresDatabase,
    postgres_admin_database: PostgresDatabase,
) -> None:
    """当前租约完整工作；目录漂移必须只读拒绝且不重建表或删除现有事实。"""
    async with postgres_core_database as pool, postgres_admin_database as admin:
        store = PostgresRequestGovernanceStore(pool)
        await store.astart()
        acquired = await store.acquire_message_send(
            config=_REQUEST_LIMITS,
            account_key="client",
            conversation_id="conv",
            now_seconds=100.0,
            lease_id="lease_live",
        )
        assert isinstance(acquired, RequestGovernanceLease)
        await PostgresRequestGovernanceStore(pool).astart()
        assert await store.renew_message_send(lease_id="lease_live", now_seconds=101.0, lease_seconds=10)
        assert not await store.renew_message_send(lease_id="missing", now_seconds=101.0, lease_seconds=10)
        await store.release_message_send("lease_live")
        limited = await store.acquire_message_send(
            config=replace(_REQUEST_LIMITS, message_conversation_rate_limit_per_minute=1),
            account_key="other_client",
            conversation_id="conv",
            now_seconds=101.0,
            lease_id="lease_conversation_rate",
        )
        assert isinstance(limited, RateLimitRejection)
        assert limited.reason == "conversation_message_rate_limited" and limited.retry_after_seconds == 59
        await store.release_message_send("lease_live")
        assert not await store.renew_message_send(lease_id="lease_live", now_seconds=101.0, lease_seconds=10)
        async with admin.transaction() as connection:
            await connection.execute(
                "ALTER TABLE app_core.request_concurrency_leases RENAME COLUMN heartbeat_at TO obsolete_heartbeat"
            )
        async with pool.transaction(read_only=True) as connection:
            before = await connection.fetch_all("SELECT * FROM request_rate_events ORDER BY event_id")
        with pytest.raises(PostgresError, match="postgres_schema_catalog_drift"):
            await PostgresRequestGovernanceStore(pool).astart()
        async with pool.transaction(read_only=True) as connection:
            after = await connection.fetch_all("SELECT * FROM request_rate_events ORDER BY event_id")
            columns = await connection.fetch_all(
                "SELECT attname FROM pg_catalog.pg_attribute WHERE "
                "attrelid='app_core.request_concurrency_leases'::regclass AND attnum>0 AND NOT attisdropped"
            )
        assert before == after
        assert "obsolete_heartbeat" in {row["attname"] for row in columns}
        assert "heartbeat_at" not in {row["attname"] for row in columns}


async def _stored_facts(pool: PostgresDatabase) -> tuple[list[PostgresRow], list[PostgresRow]]:
    """在独立只读事务中观察已提交的限流事件及租约。"""
    async with pool.transaction(read_only=True) as connection:
        return (
            await connection.fetch_all("SELECT * FROM request_rate_events ORDER BY event_id"),
            await connection.fetch_all("SELECT * FROM request_concurrency_leases ORDER BY lease_id,scope,key"),
        )


async def test_postgres_governance_preserves_facts_on_invalid_rows_and_incomplete_lease(
    postgres_core_database: PostgresDatabase,
) -> None:
    """越界写入各自回滚，非法治理键和不完整租约保留已有事实。"""
    async with postgres_core_database as pool:
        store = PostgresRequestGovernanceStore(pool)
        await store.astart()
        async with pool.transaction() as connection:
            await connection.execute(_INSERT_RATE, ("message_token", "../unsafe", 100_000_000))
            await connection.execute(
                _INSERT_LEASE, ("lease_corrupt", "global", "message_send", 100_000_000, 101_000_000),
            )
        before = await _stored_facts(pool)
        for statement, values, sqlstate in (
            (_INSERT_RATE, ("unexpected_scope", "client", 100_000_000), "23514"),
            (_INSERT_RATE, ("message_token", "client", float("inf")), "22003"),
            (_INSERT_LEASE, ("invalid_duration", "global", "message_send", 100_000_000, 100_000_000), "23514"),
        ):
            with pytest.raises(PostgresError) as rejected:
                async with pool.transaction() as connection:
                    await connection.execute(statement, values)
            assert rejected.value.sqlstate == sqlstate, values
        assert await _stored_facts(pool) == before
        with pytest.raises(ValueError):
            await store.acquire_message_send(
                config=_REQUEST_LIMITS, account_key="../unsafe", conversation_id="conversation",
                now_seconds=100.0, lease_id="lease_corrupt",
            )
        assert await _stored_facts(pool) == before
        assert not await store.renew_message_send(lease_id="lease_corrupt", now_seconds=100.0, lease_seconds=10)
        assert await _stored_facts(pool) == before


async def test_postgres_request_governance_store_shares_rate_and_concurrency_state(
    postgres_core_database: PostgresDatabase,
) -> None:
    """两个独立连接池共享全局与会话并发占位，以及释放后保留的 token 限额。"""
    async with postgres_core_database as first_pool, PostgresDatabase(postgres_core_database.profile) as second_pool:
        first_store = PostgresRequestGovernanceStore(first_pool)
        second_store = PostgresRequestGovernanceStore(second_pool)
        config = replace(_REQUEST_LIMITS, message_global_concurrency_limit=1)
        first = LocalRequestGovernor(config, store=first_store)
        second = LocalRequestGovernor(config, store=second_store)
        lease = await first.acquire_message_send(account_key="first", conversation_id="same")
        assert not isinstance(lease, RateLimitRejection)
        same = await second.acquire_message_send(account_key="second", conversation_id="same")
        other = await second.acquire_message_send(account_key="third", conversation_id="other")
        await lease.release()
        assert isinstance(same, RateLimitRejection) and same.reason == "conversation_message_in_flight"
        assert isinstance(other, RateLimitRejection) and other.reason == "service_message_concurrency_limited"

        config = replace(
            _REQUEST_LIMITS, message_account_rate_limit_per_minute=1, message_conversation_rate_limit_per_minute=1,
        )
        first = LocalRequestGovernor(config, store=first_store)
        second = LocalRequestGovernor(config, store=second_store)
        lease = await first.acquire_message_send(account_key="shared", conversation_id="rate_first")
        assert not isinstance(lease, RateLimitRejection)
        await lease.release()
        limited = await second.acquire_message_send(account_key="shared", conversation_id="rate_second")
        assert isinstance(limited, RateLimitRejection) and limited.reason == "account_message_rate_limited"
