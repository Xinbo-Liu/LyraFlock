"""单次来源重核独占连接；每次借用仍开启新事务，不保存授权结论或事务快照。"""

from __future__ import annotations

import asyncio
import sys
import time
from collections.abc import AsyncIterator, Callable
from contextlib import AbstractAsyncContextManager, AsyncExitStack, asynccontextmanager
from contextvars import ContextVar
from dataclasses import dataclass

from agent_contracts.knowledge.primitives import KnowledgeContractError, KnowledgeReadUnavailable
from agent_contracts.observability.knowledge_read import measure_knowledge_read
from knowledge_base.adapters.postgres.connection import (
    open_postgres_async_transaction_connection,
    postgres_async_connection_idle_v1,
)
from knowledge_base.adapters.postgres.contract import (
    PostgresConnectionError,
    PostgresCredentialError,
    PostgresCredentialProfileV1,
    PostgresStatementExecutionError,
    PostgresStatementRejectedError,
)
from knowledge_base.adapters.postgres.protocol import AsyncPostgresTransactionConnectionPort
from knowledge_base.domain.execution.service_endpoints import KnowledgeServiceEndpointsV1


@dataclass(slots=True)
class _ReadLease:
    """只属于一个异步任务的短连接状态；退出后继承此状态的任务不能继续借用。"""

    owner: object
    deadline: int
    manager: AbstractAsyncContextManager[AsyncPostgresTransactionConnectionPort] | None = None
    connection: AsyncPostgresTransactionConnectionPort | None = None
    borrowing: bool = False
    closed: bool = False


def _boottime_ns() -> int:
    """读取与知识调用截止相同的 Linux BOOTTIME。"""
    return time.clock_gettime_ns(time.CLOCK_BOOTTIME)


class PostgresKnowledgeReadScopeV1:
    """查询和全文适配器共用的请求资源边界，不建立跨请求连接池。"""

    def __init__(
        self, *, endpoints: KnowledgeServiceEndpointsV1 | None = None,
        boottime_ns: Callable[[], int] | None = None,
    ) -> None:
        """绑定可信端点和截止时钟，调用请求不能替换凭据、角色或地址。

        参数:
            endpoints（KnowledgeServiceEndpointsV1 | None）表示部署选择的固定端点。
            boottime_ns（Callable[[], int] | None）表示受控测试时钟；正式装配使用 Linux BOOTTIME。
        """
        self._endpoints = endpoints
        self._clock = boottime_ns or _boottime_ns
        self._lease: ContextVar[_ReadLease | None] = ContextVar("knowledge_read_lease", default=None)

    def require_endpoints(self, endpoints: KnowledgeServiceEndpointsV1 | None) -> None:
        """适配器只允许借用同一部署端点下的资源。

        参数:
            endpoints（KnowledgeServiceEndpointsV1 | None）表示消费者已选择的固定端点。
        """
        if endpoints != self._endpoints:
            raise PostgresConnectionError("knowledge_read_scope_endpoint_mismatch")

    @asynccontextmanager
    async def scope(self, *, deadline_boottime_ns: int) -> AsyncIterator[None]:
        """限定一次来源重核的连接生命期，不延长原截止，结束时关闭连接。

        参数:
            deadline_boottime_ns（int）表示调用方原 BOOTTIME 绝对截止。
        产出:
            只提供资源范围，不提供权限或可复用的允许值。
        """
        owner = asyncio.current_task()
        previous = self._lease.get()
        if (
            owner is None or type(deadline_boottime_ns) is not int
            or deadline_boottime_ns <= 0
            or previous is not None and not previous.closed and previous.owner is owner
        ):
            raise KnowledgeContractError("knowledge_read_scope_invalid")
        if self._clock() >= deadline_boottime_ns:
            raise KnowledgeReadUnavailable(timed_out=True)
        lease = _ReadLease(owner, deadline_boottime_ns)
        token = self._lease.set(lease)
        try:
            try:
                yield
            finally:
                lease.closed = True
                self._lease.reset(token)
                manager, lease.manager = lease.manager, None
                lease.connection = None
                if manager is not None:
                    await manager.__aexit__(None, None, None)
            if self._clock() >= lease.deadline:
                raise KnowledgeReadUnavailable(timed_out=True)
        except (
            PostgresConnectionError, PostgresCredentialError,
            PostgresStatementExecutionError, PostgresStatementRejectedError,
        ) as error:
            if isinstance(error, PostgresConnectionError | PostgresStatementExecutionError) and error.retryable:
                raise KnowledgeReadUnavailable(
                    timed_out=isinstance(error, PostgresStatementExecutionError) and error.sqlstate == "57014",
                ) from error
            raise KnowledgeContractError("knowledge_read_scope_unavailable") from error

    @asynccontextmanager
    async def connection(self) -> AsyncIterator[AsyncPostgresTransactionConnectionPort]:
        """串行借用固定查询连接，调用方必须结束事务后归还，错误立即关闭。

        无请求资源范围时仍逐次创建并关闭连接。范围内只复用连接和驱动计划，
        目录与采用保护各自的事务隔离级别、当前 ACL、撤回检查及时间观测不变。

        产出:
            AsyncPostgresTransactionConnectionPort: 本次适配器独占的固定角色连接。
        """
        lease = self._lease.get()
        if lease is None:
            async with AsyncExitStack() as stack:
                with measure_knowledge_read("connection"):
                    connection = await stack.enter_async_context(open_postgres_async_transaction_connection(
                        PostgresCredentialProfileV1.QUERY_READER, endpoints=self._endpoints,
                    ))
                yield connection
            return
        if lease.closed or lease.borrowing or lease.owner is not asyncio.current_task():
            raise PostgresConnectionError("knowledge_read_scope_unavailable")
        if self._clock() >= lease.deadline:
            raise KnowledgeReadUnavailable(timed_out=True)
        lease.borrowing = True
        manager: AbstractAsyncContextManager[AsyncPostgresTransactionConnectionPort] | None
        try:
            if lease.connection is None:
                manager = open_postgres_async_transaction_connection(
                    PostgresCredentialProfileV1.QUERY_READER, endpoints=self._endpoints,
                )
                with measure_knowledge_read("connection"):
                    connection = await manager.__aenter__()
                lease.manager, lease.connection = manager, connection
            else:
                with measure_knowledge_read("connection_reuse"):
                    connection = lease.connection
            if not postgres_async_connection_idle_v1(connection):
                raise PostgresConnectionError("knowledge_read_scope_transaction_open")
            yield connection
            if not postgres_async_connection_idle_v1(connection):
                raise PostgresConnectionError("knowledge_read_scope_transaction_open")
        except BaseException:
            # 原驱动异常交还唯一连接边界脱敏；取消和业务异常仍原样传播。
            manager, lease.manager = lease.manager, None
            lease.connection = None
            if manager is not None:
                await manager.__aexit__(*sys.exc_info())
            raise
        finally:
            lease.borrowing = False
