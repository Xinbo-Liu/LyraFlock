"""PostgreSQL 适配器共用的无连接游标与事务协议，不持有 psycopg 或凭据能力。"""

from __future__ import annotations

from collections.abc import Sequence
from contextlib import AbstractAsyncContextManager, AbstractContextManager
from types import TracebackType
from typing import Protocol, Self


class PostgresCursorPort(Protocol):
    """固定 SQL 适配器需要的最小同步游标。"""

    def __enter__(self) -> Self:
        """进入游标上下文。

        返回:
            Self: 当前已打开的同一游标。
        """

        ...

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc_value: BaseException | None,
        traceback: TracebackType | None,
    ) -> bool | None:
        """退出游标上下文。

        参数:
            exc_type（type[BaseException] | None）表示退出时的异常类型。
            exc_value（BaseException | None）表示退出时的异常实例。
            traceback（TracebackType | None）表示原异常堆栈。
        返回:
            bool | None: 底层上下文是否抑制异常的标准结果。
        """

        ...

    def execute(self, query: str, params: Sequence[object] | None = None) -> object:
        """执行固定 SQL。

        参数:
            query（str）表示适配器拥有的固定 SQL 文本。
            params（Sequence[object] | None）表示与固定占位符对应的绑定参数。
        返回:
            object: 驱动执行返回值；业务层不从此值推断提交结果。
        """

        ...

    def fetchone(self) -> Sequence[object] | None:
        """读取单行。

        返回:
            Sequence[object] | None: 本次结果集下一行；没有剩余行时为空。
        """

        ...

    def fetchall(self) -> Sequence[Sequence[object]]:
        """读取全部行。

        返回:
            Sequence[Sequence[object]]: 当前结果集的全部剩余行。
        """

        ...


class AsyncPostgresCursorPort(Protocol):
    """控制适配器需要的最小异步游标。"""

    async def __aenter__(self) -> Self:
        """进入异步游标上下文。

        返回:
            Self: 当前已打开的同一异步游标。
        """

        ...

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc_value: BaseException | None,
        traceback: TracebackType | None,
    ) -> bool | None:
        """退出异步游标上下文。

        参数:
            exc_type（type[BaseException] | None）表示退出时的异常类型。
            exc_value（BaseException | None）表示退出时的异常实例。
            traceback（TracebackType | None）表示原异常堆栈。
        返回:
            bool | None: 底层上下文是否抑制异常的标准结果。
        """

        ...

    async def execute(self, query: str, params: Sequence[object] | None = None) -> object:
        """执行固定 SQL。

        参数:
            query（str）表示适配器拥有的固定 SQL 文本。
            params（Sequence[object] | None）表示与固定占位符对应的绑定参数。
        返回:
            object: 驱动执行返回值；业务层不从此值推断提交结果。
        """

        ...

    async def fetchone(self) -> Sequence[object] | None:
        """读取单行。

        返回:
            Sequence[object] | None: 本次结果集下一行；没有剩余行时为空。
        """

        ...


class PostgresTransactionConnectionPort(Protocol):
    """固定事务与删除维护适配器使用的最小同步连接。"""

    @property
    def autocommit(self) -> bool:
        """返回当前自动提交状态。"""

        ...

    def cursor(self) -> PostgresCursorPort:
        """创建同步游标。

        返回:
            PostgresCursorPort: 与当前显式事务连接绑定的最小同步游标。
        """

        ...

    def transaction(self) -> AbstractContextManager[object]:
        """创建显式事务上下文。

        返回:
            AbstractContextManager[object]: 成功时提交、异常时回滚的事务上下文。
        """

        ...


class AsyncPostgresTransactionConnectionPort(Protocol):
    """控制适配器使用的最小异步事务连接。"""

    @property
    def autocommit(self) -> bool:
        """返回当前自动提交状态。"""

        ...

    def cursor(self) -> AsyncPostgresCursorPort:
        """创建异步游标。

        返回:
            AsyncPostgresCursorPort: 与当前显式事务连接绑定的最小异步游标。
        """

        ...

    def transaction(self) -> AbstractAsyncContextManager[object]:
        """创建显式异步事务上下文。

        返回:
            AbstractAsyncContextManager[object]: 成功时提交、异常时回滚的异步事务上下文。
        """

        ...


__all__ = [
    "AsyncPostgresCursorPort",
    "AsyncPostgresTransactionConnectionPort",
    "PostgresCursorPort",
    "PostgresTransactionConnectionPort",
]
