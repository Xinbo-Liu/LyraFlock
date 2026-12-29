"""验证 PostgreSQL 来源读取范围的连接租约与事务边界。"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from contextlib import AbstractAsyncContextManager, asynccontextmanager
from types import SimpleNamespace, TracebackType
from typing import cast

import pytest

import knowledge_base.adapters.postgres.analysis as analysis_catalog
import knowledge_base.adapters.postgres.read_scope as read_scope
from agent_contracts.knowledge.analysis import (
    FrozenKnowledgeAnalysisAccessSnapshotV1,
    KnowledgeAnalysisFailure,
    KnowledgeAnalysisFailureCode,
)
from agent_contracts.knowledge.primitives import KnowledgeContractError, KnowledgeReadUnavailable
from agent_contracts.knowledge.query_result import KnowledgeResultReason
from agent_contracts.observability.knowledge_read import collect_knowledge_read_metrics
from knowledge_base.adapters.postgres.contract import (
    PostgresConnectionError,
    PostgresCredentialError,
    PostgresCredentialProfileV1,
    PostgresStatementExecutionError,
    PostgresStatementRejectedError,
)
from knowledge_base.adapters.postgres.query import PostgresKnowledgeQueryCatalogV1
from knowledge_base.domain.execution.service_endpoints import (
    KnowledgeServiceEndpointProfileV1,
    KnowledgeServiceEndpointsV1,
)
from knowledge_base.domain.query.models import KnowledgeQueryFailure

_ENDPOINTS = KnowledgeServiceEndpointsV1(KnowledgeServiceEndpointProfileV1.PRODUCTION)
_OTHER_ENDPOINTS = KnowledgeServiceEndpointsV1(KnowledgeServiceEndpointProfileV1.REMOTE_INTEGRATION)


class _Connection:
    """最小事务替身，显式暴露事务前后是否回到空闲状态。"""

    def __init__(self, *, idle: bool = True) -> None:
        self.idle = idle
        self.transaction_count = 0

    @asynccontextmanager
    async def transaction(self) -> AsyncIterator[None]:
        assert self.idle
        self.idle = False
        self.transaction_count += 1
        try:
            yield
        finally:
            self.idle = True


class _ConnectionManager:
    def __init__(self, connection: _Connection) -> None:
        self.connection = connection
        self.enter_count = 0
        self.exit_args: list[tuple[type[BaseException] | None, BaseException | None, TracebackType | None]] = []

    async def __aenter__(self) -> _Connection:
        self.enter_count += 1
        return self.connection

    async def __aexit__(
        self,
        exception_type: type[BaseException] | None,
        exception: BaseException | None,
        traceback: TracebackType | None,
    ) -> bool:
        self.exit_args.append((exception_type, exception, traceback))
        return False


def _install_fakes(
    monkeypatch: pytest.MonkeyPatch,
    *,
    clock: list[int] | None = None,
    endpoint: KnowledgeServiceEndpointsV1 = _ENDPOINTS,
    initial_idle: list[bool] | None = None,
) -> tuple[read_scope.PostgresKnowledgeReadScopeV1, list[_ConnectionManager], list[tuple[object, object]]]:
    selected_clock = clock if clock is not None else [0]
    initial_states = initial_idle if initial_idle is not None else []
    managers: list[_ConnectionManager] = []
    calls: list[tuple[object, object]] = []

    def open_connection(
        profile: PostgresCredentialProfileV1,
        *,
        endpoints: KnowledgeServiceEndpointsV1 | None,
    ) -> _ConnectionManager:
        assert profile is PostgresCredentialProfileV1.QUERY_READER
        assert endpoints == endpoint
        calls.append((profile, endpoints))
        idle = initial_states.pop(0) if initial_states else True
        manager = _ConnectionManager(_Connection(idle=idle))
        managers.append(manager)
        return manager

    monkeypatch.setattr(read_scope, "open_postgres_async_transaction_connection", open_connection)
    monkeypatch.setattr(read_scope, "postgres_async_connection_idle_v1", lambda connection: connection.idle)
    scope = read_scope.PostgresKnowledgeReadScopeV1(endpoints=endpoint, boottime_ns=lambda: selected_clock[0])
    return scope, managers, calls


def test_scope_reuses_one_connection_but_starts_a_fresh_transaction_for_each_borrow(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def scenario() -> None:
        scope, managers, calls = _install_fakes(monkeypatch)
        borrowed: list[_Connection] = []
        async with scope.scope(deadline_boottime_ns=100):
            for _ in range(2):
                async with scope.connection() as connection:
                    assert isinstance(connection, _Connection)
                    borrowed.append(connection)
                    async with connection.transaction():
                        assert not connection.idle
                assert connection.idle

        assert len(calls) == 1
        assert borrowed[0] is borrowed[1] is managers[0].connection
        assert borrowed[0].transaction_count == 2
        assert managers[0].enter_count == 1
        assert len(managers[0].exit_args) == 1
        assert managers[0].exit_args[0][1] is None

        async with scope.scope(deadline_boottime_ns=100), scope.connection() as next_connection:
            assert isinstance(next_connection, _Connection)
            assert next_connection is not borrowed[0]
            async with next_connection.transaction():
                pass
        assert len(calls) == 2
        assert all(len(manager.exit_args) == 1 for manager in managers)

    with collect_knowledge_read_metrics() as metrics:
        asyncio.run(scenario())
    assert metrics.snapshot()["connection_count"] == 2 and metrics.snapshot()["connection_reuse_count"] == 1


def test_unscoped_borrows_still_open_and_close_independent_connections(monkeypatch: pytest.MonkeyPatch) -> None:
    async def scenario() -> None:
        scope, managers, calls = _install_fakes(monkeypatch)
        borrowed: list[_Connection] = []
        for _ in range(2):
            async with scope.connection() as connection:
                assert isinstance(connection, _Connection)
                borrowed.append(connection)
                async with connection.transaction():
                    pass
        assert len(calls) == 2
        assert borrowed[0] is not borrowed[1]
        assert [manager.enter_count for manager in managers] == [1, 1]
        assert all(len(manager.exit_args) == 1 and manager.exit_args[0][1] is None for manager in managers)

    asyncio.run(scenario())


def test_child_cannot_borrow_inherited_lease_but_its_own_scope_gets_a_separate_connection(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def scenario() -> None:
        scope, managers, calls = _install_fakes(monkeypatch)
        async with scope.scope(deadline_boottime_ns=100):
            async with scope.connection() as parent_connection, parent_connection.transaction():
                pass

            async def child() -> None:
                with pytest.raises(PostgresConnectionError, match="knowledge_read_scope_unavailable"):
                    async with scope.connection():
                        pytest.fail("子任务不能借用父任务继承的连接租约")

                async with scope.scope(deadline_boottime_ns=100), scope.connection() as child_connection:
                    assert child_connection is not parent_connection
                    async with child_connection.transaction():
                        pass

            await asyncio.create_task(child())
            async with scope.connection() as borrowed_again:
                assert borrowed_again is parent_connection
                async with borrowed_again.transaction():
                    pass

        assert len(calls) == 2
        assert [len(manager.exit_args) for manager in managers] == [1, 1]

    asyncio.run(scenario())


def test_same_task_cannot_nest_scopes_and_endpoints_must_match() -> None:
    async def scenario() -> None:
        scope = read_scope.PostgresKnowledgeReadScopeV1(endpoints=_ENDPOINTS, boottime_ns=lambda: 0)
        with pytest.raises(KnowledgeContractError, match="knowledge_read_scope_invalid"):
            async with scope.scope(deadline_boottime_ns=100), scope.scope(deadline_boottime_ns=100):
                pytest.fail("同一任务的嵌套 scope 必须在打开连接前拒绝")
        with pytest.raises(PostgresConnectionError, match="knowledge_read_scope_endpoint_mismatch"):
            scope.require_endpoints(_OTHER_ENDPOINTS)

    asyncio.run(scenario())


def test_expired_deadline_rejects_scope_or_borrow_without_opening_a_connection(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def scenario() -> None:
        clock = [10]
        scope, managers, calls = _install_fakes(monkeypatch, clock=clock)
        for deadline in (0, -1, False, True, 10.0):
            with pytest.raises(KnowledgeContractError, match="knowledge_read_scope_invalid"):
                async with scope.scope(deadline_boottime_ns=cast(int, deadline)):
                    pytest.fail("无效截止不能建立范围或获得恢复资格")
        with pytest.raises(KnowledgeReadUnavailable, match="knowledge_read_scope_deadline_exhausted") as expired:
            async with scope.scope(deadline_boottime_ns=10):
                pytest.fail("进入时已过期的截止不能建立范围")
        assert expired.value.timed_out

        clock[0] = 0
        with pytest.raises(KnowledgeReadUnavailable, match="knowledge_read_scope_deadline_exhausted"):
            async with scope.scope(deadline_boottime_ns=10):
                clock[0] = 10
                async with scope.connection():
                    pytest.fail("借用时已过期的截止不能打开连接")

        # 查询目录必须把同一租约截止翻译为查询失败，不能让重授权误判为绑定完整性错误。
        catalog = PostgresKnowledgeQueryCatalogV1(endpoints=_ENDPOINTS, read_scope=scope)
        clock[0] = 0
        with pytest.raises(KnowledgeQueryFailure) as caught:
            async with scope.scope(deadline_boottime_ns=10):
                clock[0] = 10
                async with catalog.session(deadline_boottime_ns=10):
                    pytest.fail("目录借用过期租约不能打开事务")
        assert caught.value.reason is KnowledgeResultReason.DEADLINE_EXHAUSTED
        assert isinstance(caught.value.__cause__, KnowledgeReadUnavailable)
        assert calls == []
        assert managers == []

    asyncio.run(scenario())


@pytest.mark.parametrize("consumer", ("query", "analysis", "adoption_guard"))
@pytest.mark.parametrize("timed_out", (False, True))
def test_catalogs_preserve_read_resource_failure_kind(
    monkeypatch: pytest.MonkeyPatch, consumer: str, timed_out: bool,
) -> None:
    """连接借用失败保留超时与不可用分类；目录和采用保护均不进入 SQL 或材料读取。"""
    async def scenario() -> None:
        scope, _managers, calls = _install_fakes(monkeypatch)
        failure = KnowledgeReadUnavailable(timed_out=timed_out)

        async def fail_open(_manager: _ConnectionManager) -> _Connection:
            raise failure

        monkeypatch.setattr(_ConnectionManager, "__aenter__", fail_open)
        monkeypatch.setattr(analysis_catalog, "time",
                            SimpleNamespace(CLOCK_BOOTTIME=0, clock_gettime_ns=lambda _: 0))
        entry: AbstractAsyncContextManager[object]
        if consumer == "query":
            catalog = PostgresKnowledgeQueryCatalogV1(endpoints=_ENDPOINTS, read_scope=scope)
            entry = catalog.session(deadline_boottime_ns=1_000_000_000)
        else:
            analysis = analysis_catalog.PostgresKnowledgeAnalysisCatalogV1(endpoints=_ENDPOINTS, read_scope=scope)
            entry = (analysis.session(deadline_boottime_ns=1_000_000_000) if consumer == "analysis"
                     else analysis.adoption_guard(authority=cast(FrozenKnowledgeAnalysisAccessSnapshotV1, object()),
                                                  deadline_boottime_ns=1_000_000_000))
        with pytest.raises(KnowledgeQueryFailure if consumer == "query" else KnowledgeAnalysisFailure) as caught:
            async with scope.scope(deadline_boottime_ns=1_000_000_000), entry:
                pytest.fail("资源失败不能产出查询或采用保护能力")
        assert caught.value.__cause__ is failure
        if isinstance(caught.value, KnowledgeQueryFailure):
            assert caught.value.reason is (KnowledgeResultReason.DEADLINE_EXHAUSTED if timed_out
                                          else KnowledgeResultReason.ACCESS_STATE_UNAVAILABLE)
        else:
            assert isinstance(caught.value, KnowledgeAnalysisFailure)
            assert caught.value.code is (KnowledgeAnalysisFailureCode.DEADLINE_EXHAUSTED if timed_out
                                        else KnowledgeAnalysisFailureCode.UNAVAILABLE)
        assert calls == [(PostgresCredentialProfileV1.QUERY_READER, _ENDPOINTS)]

    asyncio.run(scenario())


@pytest.mark.parametrize("dirty_stage", ["before_borrow", "after_borrow"])
def test_dirty_transaction_is_rejected_and_original_pg_error_reaches_connection_close(
    monkeypatch: pytest.MonkeyPatch,
    dirty_stage: str,
) -> None:
    async def scenario() -> None:
        initial_idle = [dirty_stage != "before_borrow"]
        scope, managers, _calls = _install_fakes(monkeypatch, initial_idle=initial_idle)
        with pytest.raises(KnowledgeContractError, match="knowledge_read_scope_unavailable") as caught:
            async with scope.scope(deadline_boottime_ns=100), scope.connection() as connection:
                assert isinstance(connection, _Connection)
                if dirty_stage == "before_borrow":
                    pytest.fail("事务未回到 IDLE 时不能产出连接")
                connection.idle = False

        cause = caught.value.__cause__
        assert not isinstance(caught.value, KnowledgeReadUnavailable)
        assert isinstance(cause, PostgresConnectionError)
        assert str(cause) == "knowledge_read_scope_transaction_open"
        assert len(managers) == 1
        assert len(managers[0].exit_args) == 1
        assert managers[0].exit_args[0][1] is cause

    asyncio.run(scenario())


@pytest.mark.parametrize("failure_kind", ["cancelled", "business"])
def test_borrow_failure_preserves_original_object_and_closes_connection_once(
    monkeypatch: pytest.MonkeyPatch,
    failure_kind: str,
) -> None:
    async def scenario() -> None:
        scope, managers, _calls = _install_fakes(monkeypatch)
        failure: BaseException = (
            asyncio.CancelledError("cancel marker") if failure_kind == "cancelled"
            else RuntimeError("business marker")
        )
        expected_type = type(failure)
        with pytest.raises(expected_type) as caught:
            async with scope.scope(deadline_boottime_ns=100), scope.connection():
                raise failure

        assert caught.value is failure
        assert len(managers) == 1
        assert len(managers[0].exit_args) == 1
        assert managers[0].exit_args[0][0] is expected_type
        assert managers[0].exit_args[0][1] is failure

    asyncio.run(scenario())


@pytest.mark.parametrize(
    "failure",
    [
        PostgresConnectionError("connection"),
        PostgresConnectionError("connection", retryable=True),
        PostgresCredentialError("credential"),
        PostgresStatementExecutionError("08006"),
        PostgresStatementExecutionError("57014"),
        PostgresStatementExecutionError("42725"),
        PostgresStatementRejectedError("source_access_revision_conflict"),
    ],
    ids=["connection-identity", "connection-transient", "credential", "connection-statement",
         "deadline-statement", "invalid-statement", "rejected-statement"],
)
def test_scoped_postgres_resource_failures_are_converted_after_original_exception_is_closed(
    monkeypatch: pytest.MonkeyPatch,
    failure: BaseException,
) -> None:
    async def scenario() -> None:
        scope, managers, _calls = _install_fakes(monkeypatch)
        with pytest.raises(KnowledgeContractError) as caught:
            async with scope.scope(deadline_boottime_ns=100), scope.connection():
                raise failure

        assert caught.value.__cause__ is failure
        assert isinstance(caught.value, KnowledgeReadUnavailable) is getattr(failure, "retryable", False)
        assert str(caught.value) == (
            "knowledge_read_scope_deadline_exhausted"
            if isinstance(failure, PostgresStatementExecutionError) and failure.sqlstate == "57014"
            else "knowledge_read_scope_unavailable"
        )
        assert len(managers) == 1
        assert len(managers[0].exit_args) == 1
        assert managers[0].exit_args[0][1] is failure

    asyncio.run(scenario())
