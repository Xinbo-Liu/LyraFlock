"""覆盖请求治理的阈值、双后端时钟边界与租约生命周期。"""

from __future__ import annotations

import asyncio
from collections import deque
from collections.abc import AsyncIterator
from dataclasses import dataclass, replace
from typing import Any

import pytest

from app.application.request_governance import (
    InMemoryRequestGovernanceStore,
    LocalRequestGovernanceConfig,
    LocalRequestGovernor,
    RateLimitRejection,
    RequestGovernanceLease,
    default_local_request_governance_config,
)
from app.infrastructure.async_io import InlineBlockingIoRunner
from app.infrastructure.conversation_store.request_governance import PostgresRequestGovernanceStore
from app.infrastructure.memory_store_adapters import AsyncRequestGovernanceStoreAdapter
from app.infrastructure.postgres import PostgresDatabase
from tests.postgres_store_fixtures import postgres_test_deployment_kind as postgres_test_deployment_kind

_REQUEST_LIMITS = replace(default_local_request_governance_config(), message_concurrency_lease_seconds=10)


@dataclass(frozen=True)
class _GovernanceWorld:
    """同一异步行为矩阵绑定纯内存 adapter 或真实 PostgreSQL。"""

    store: AsyncRequestGovernanceStoreAdapter | PostgresRequestGovernanceStore
    memory: InMemoryRequestGovernanceStore | None = None
    database: PostgresDatabase | None = None


@pytest.fixture(
    params=("memory", pytest.param("postgres", marks=(pytest.mark.integration, pytest.mark.requires_postgres)))
)
def governance_pool(request: pytest.FixtureRequest) -> PostgresDatabase | None:
    """内存用例直接运行，PostgreSQL 用例加载正式应用数据库。"""
    if request.param == "memory":
        return None
    pool = request.getfixturevalue("postgres_core_database")
    assert isinstance(pool, PostgresDatabase)
    return pool


@pytest.fixture
async def governance_world(
    governance_pool: PostgresDatabase | None, anyio_backend: str
) -> AsyncIterator[_GovernanceWorld]:
    """保持池启动和使用处于同一事件循环，关闭时不遗留后台连接。"""
    if governance_pool is None:
        memory = InMemoryRequestGovernanceStore()
        yield _GovernanceWorld(AsyncRequestGovernanceStoreAdapter(memory, InlineBlockingIoRunner()), memory=memory)
        return
    async with governance_pool:
        store = PostgresRequestGovernanceStore(governance_pool)
        await store.astart()
        yield _GovernanceWorld(store, database=governance_pool)


async def _rate_event_times(backend: _GovernanceWorld, *, scope: str, key: str) -> tuple[float, ...]:
    """读取精确限流键的原事件；PG 整数微秒解码回外部秒合同。"""
    if backend.memory is not None:
        return tuple(backend.memory._message_timestamps.get((scope, key), ()))
    assert backend.database is not None
    async with backend.database.transaction(read_only=True) as connection:
        rows = await connection.fetch_all(
            "SELECT created_at FROM request_rate_events WHERE scope=%s AND key=%s ORDER BY event_id",
            (scope, key),
        )
    return tuple(row["created_at"] / 1_000_000 for row in rows)


async def _seed_rate_event(backend: _GovernanceWorld, *, scope: str, key: str, created_at: float) -> None:
    """写入另一键的受控未来时间，验证当前请求不能误用全局高水位。"""
    if backend.memory is not None:
        backend.memory._message_timestamps[(scope, key)] = deque([created_at])
        return
    assert backend.database is not None
    async with backend.database.transaction() as connection:
        await connection.execute(
            "INSERT INTO request_rate_events(scope,key,created_at) VALUES (%s,%s,%s)",
            (scope, key, round(created_at * 1_000_000)),
        )


async def _lease_times(backend: _GovernanceWorld, lease_id: str) -> tuple[tuple[float, float], ...]:
    """读取同一租约双行的 heartbeat 与 expiry，保持秒单位比较。"""
    if backend.memory is not None:
        rows = (
            backend.memory._leases.get(f"{lease_id}:conversation"),
            backend.memory._leases.get(f"{lease_id}:global"),
        )
        return tuple((row[2], row[3]) for row in rows if row is not None)
    assert backend.database is not None
    async with backend.database.transaction(read_only=True) as connection:
        records = await connection.fetch_all(
            "SELECT heartbeat_at,expires_at FROM request_concurrency_leases WHERE lease_id=%s ORDER BY scope",
            (lease_id,),
        )
    return tuple((row["heartbeat_at"] / 1_000_000, row["expires_at"] / 1_000_000) for row in records)


class _ReleaseRetryStore:
    """首次释放失败、随后成功的异步治理端口替身。"""

    def __init__(self) -> None:
        """初始化释放次数和续期次数。"""

        self.release_calls = 0
        self.renew_calls = 0

    @staticmethod
    async def acquire_message_send(
        *,
        config: LocalRequestGovernanceConfig,
        account_key: str,
        conversation_id: str,
        now_seconds: float,
        lease_id: str,
    ) -> RequestGovernanceLease | RateLimitRejection:
        """返回调用方生成的成功租约。

        参数:
            config（LocalRequestGovernanceConfig）表示测试治理阈值。
            account_key（str）表示测试账号治理键。
            conversation_id（str）表示测试会话治理键。
            now_seconds（float）表示测试调用时间。
            lease_id（str）表示调用方生成的唯一租约引用。

        返回:
            RequestGovernanceLease | RateLimitRejection: 固定返回成功租约。
        """

        _ = (config, account_key, conversation_id, now_seconds)
        return RequestGovernanceLease(lease_id)

    async def release_message_send(self, lease_id: str) -> None:
        """首次释放抛出瞬时错误，第二次成功。

        参数:
            lease_id（str）表示待释放的测试租约引用。
        """

        _ = lease_id
        self.release_calls += 1
        if self.release_calls == 1:
            raise OSError("transient release failure")

    async def renew_message_send(self, *, lease_id: str, now_seconds: float, lease_seconds: int) -> bool:
        """记录续期并返回成功。

        参数:
            lease_id（str）表示待续期的测试租约引用。
            now_seconds（float）表示续期使用的测试 Unix 时间。
            lease_seconds（int）表示续期后的有效秒数。

        返回:
            bool: 固定返回 ``True`` 表示底层 CAS 成功。
        """

        _ = (lease_id, now_seconds, lease_seconds)
        self.renew_calls += 1
        return True


def test_message_request_lease_retries_failed_release_and_blocks_renew_after_success() -> None:
    """释放失败不得固化本地终态；成功后重复释放与续期必须短路。"""

    async def scenario() -> tuple[int, int]:
        """获取租约，验证释放重试及成功后的短路语义。

        返回:
            tuple[int, int]: 底层实际释放和续期调用次数。
        """

        store = _ReleaseRetryStore()
        governor = LocalRequestGovernor(_REQUEST_LIMITS, store=store)
        lease = await governor.acquire_message_send(account_key="client", conversation_id="conversation")
        assert not isinstance(lease, RateLimitRejection)
        assert await lease.renew() is True
        with pytest.raises(OSError, match="transient"):
            await lease.release()
        await lease.release()
        await lease.release()
        assert await lease.renew() is False
        return store.release_calls, store.renew_calls

    assert asyncio.run(scenario()) == (2, 1)


@pytest.mark.parametrize(
    "overrides",
    [
        {"message_account_rate_limit_per_minute": 0},
        {"message_conversation_rate_limit_per_minute": 0},
        {"message_rate_window_seconds": 59},
        {"message_rate_window_seconds": 61},
        {"message_global_concurrency_limit": 0},
        {"message_conversation_concurrency_limit": 2},
        {"message_concurrency_lease_seconds": 0},
        {"message_concurrency_lease_seconds": 1.5},
        {"message_conversation_concurrency_limit": True},
        {"message_account_rate_limit_per_minute": 19, "message_conversation_rate_limit_per_minute": 20},
    ],
)
def test_request_governance_config_rejects_each_invalid_threshold(overrides: dict[str, Any]) -> None:
    """计数、时长和限额之间的大小关系均在构造时校验。"""
    with pytest.raises(ValueError):
        replace(_REQUEST_LIMITS, **overrides)


def test_in_memory_governance_renew_cas_covers_missing_expired_and_success_states() -> None:
    """内存治理续期必须仅在两个租约槽位都存在且未过期时成功。"""

    store = InMemoryRequestGovernanceStore()
    assert store.renew_message_send(lease_id="missing", now_seconds=100.0, lease_seconds=10) is False
    store._leases["lease_conversation_missing:global"] = ("global", "message_send", 90.0, 200.0)
    assert (
        store.renew_message_send(
            lease_id="lease_conversation_missing",
            now_seconds=100.0,
            lease_seconds=10,
        )
        is False
    )
    store._leases["lease_global_expired:global"] = ("global", "message_send", 90.0, 100.0)
    store._leases["lease_global_expired:conversation"] = ("conversation", "conv", 90.0, 200.0)
    assert store.renew_message_send(lease_id="lease_global_expired", now_seconds=100.0, lease_seconds=10) is False
    store._leases["lease_conversation_expired:global"] = ("global", "message_send", 90.0, 200.0)
    store._leases["lease_conversation_expired:conversation"] = ("conversation", "conv", 90.0, 100.0)
    assert (
        store.renew_message_send(
            lease_id="lease_conversation_expired",
            now_seconds=100.0,
            lease_seconds=10,
        )
        is False
    )
    store._leases["lease_live:global"] = ("global", "message_send", 90.0, 200.0)
    store._leases["lease_live:conversation"] = ("conversation", "conv", 90.0, 200.0)
    assert store.renew_message_send(lease_id="lease_live", now_seconds=100.0, lease_seconds=10) is True
    assert store._leases["lease_live:global"][2:] == (100.0, 200.0)
    assert store._leases["lease_live:conversation"][2:] == (100.0, 200.0)


def test_in_memory_governance_compacts_expired_lease_before_new_acquire() -> None:
    """新 acquire 必须先清除已过期租约，避免假并发拒绝。"""

    store = InMemoryRequestGovernanceStore()
    store._leases["lease_stale:global"] = ("global", "message_send", 90.0, 99.0)
    store._leases["lease_stale:conversation"] = ("conversation", "conv", 90.0, 99.0)
    result = store.acquire_message_send(
        config=replace(_REQUEST_LIMITS, message_global_concurrency_limit=1),
        account_key="client",
        conversation_id="conv",
        now_seconds=100.0,
        lease_id="lease_fresh",
    )
    assert isinstance(result, RequestGovernanceLease)
    assert all("stale" not in key for key in store._leases)
    store.release_message_send("lease_fresh")
    assert store._leases == {}


@pytest.mark.anyio
async def test_request_governance_rate_time_uses_only_relevant_key_high_watermarks(
    governance_world: _GovernanceWorld,
) -> None:
    """回拨裁决须以当前账号与会话高水位写事件，且不得受另一键的未来时间污染。

    参数:
        governance_world 表示纯内存或原生 PostgreSQL 的同一异步行为合同。
    """

    backend = governance_world
    config = replace(
        _REQUEST_LIMITS,
        message_account_rate_limit_per_minute=2,
        message_conversation_rate_limit_per_minute=2,
        message_global_concurrency_limit=8,
    )

    first = await backend.store.acquire_message_send(
        config=config,
        account_key="token_target",
        conversation_id="conversation_first",
        now_seconds=100.0,
        lease_id="lease_rate_first",
    )
    assert isinstance(first, RequestGovernanceLease)
    await backend.store.release_message_send(first.lease_id)
    await _seed_rate_event(backend, scope="message_token", key="token_unrelated", created_at=1000.0)
    conversation_rollback = await backend.store.acquire_message_send(
        config=config,
        account_key="token_conversation_rollback",
        conversation_id="conversation_first",
        now_seconds=50.0,
        lease_id="lease_conversation_rollback",
    )
    assert isinstance(conversation_rollback, RequestGovernanceLease)
    assert await _lease_times(backend, conversation_rollback.lease_id) == ((100.0, 110.0), (100.0, 110.0))
    await backend.store.release_message_send(conversation_rollback.lease_id)

    rollback = await backend.store.acquire_message_send(
        config=config,
        account_key="token_target",
        conversation_id="conversation_second",
        now_seconds=50.0,
        lease_id="lease_rate_rollback",
    )
    assert isinstance(rollback, RequestGovernanceLease)
    assert await _lease_times(backend, rollback.lease_id) == ((100.0, 110.0), (100.0, 110.0))
    await backend.store.release_message_send(rollback.lease_id)
    assert await _rate_event_times(backend, scope="message_token", key="token_target") == (100.0, 100.0)
    assert await _rate_event_times(backend, scope="message_conversation", key="conversation_second") == (100.0,)
    assert await _rate_event_times(backend, scope="message_token", key="token_unrelated") == (1000.0,)

    rolled_back_rejection = await backend.store.acquire_message_send(
        config=config,
        account_key="token_target",
        conversation_id="conversation_third",
        now_seconds=50.0,
        lease_id="lease_rate_rejected",
    )
    assert isinstance(rolled_back_rejection, RateLimitRejection)
    assert rolled_back_rejection.retry_after_seconds == config.message_rate_window_seconds
    just_before_boundary = await backend.store.acquire_message_send(
        config=config,
        account_key="token_target",
        conversation_id="conversation_third",
        now_seconds=159.999,
        lease_id="lease_rate_before_boundary",
    )
    assert isinstance(just_before_boundary, RateLimitRejection)
    assert just_before_boundary.retry_after_seconds == 1
    at_boundary = await backend.store.acquire_message_send(
        config=config,
        account_key="token_target",
        conversation_id="conversation_third",
        now_seconds=160.0,
        lease_id="lease_rate_boundary",
    )
    assert isinstance(at_boundary, RequestGovernanceLease)
    await backend.store.release_message_send(at_boundary.lease_id)
    assert await _rate_event_times(backend, scope="message_token", key="token_target") == (160.0,)
    assert await _rate_event_times(backend, scope="message_token", key="token_unrelated") == (1000.0,)


@pytest.mark.anyio
async def test_request_governance_renew_uses_lease_high_water_and_never_shrinks_or_revives(
    governance_world: _GovernanceWorld,
) -> None:
    """续期须保持 heartbeat/expiry 单调，并在精确截止删除租约以抵御后续回拨复活。

    参数:
        governance_world 表示纯内存或原生 PostgreSQL 的同一异步行为合同。
    """

    backend = governance_world
    acquired = await backend.store.acquire_message_send(
        config=replace(_REQUEST_LIMITS, message_concurrency_lease_seconds=100),
        account_key="token_lease",
        conversation_id="conversation_lease",
        now_seconds=100.0,
        lease_id="lease_clock",
    )
    assert isinstance(acquired, RequestGovernanceLease)
    assert await _lease_times(backend, acquired.lease_id) == ((100.0, 200.0), (100.0, 200.0))
    lease_id = acquired.lease_id
    for now, duration, expected in (
        (110.0, 10, (110.0, 200.0)),
        (105.0, 20, (110.0, 200.0)),
        (150.0, 100, (150.0, 250.0)),
    ):
        assert await backend.store.renew_message_send(lease_id=lease_id, now_seconds=now, lease_seconds=duration)
        assert await _lease_times(backend, acquired.lease_id) == (expected, expected)

    for now in (250.0, 100.0):
        assert not await backend.store.renew_message_send(lease_id=lease_id, now_seconds=now, lease_seconds=100)
        assert await _lease_times(backend, acquired.lease_id) == ()
