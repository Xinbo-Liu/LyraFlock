"""为同步 I/O 提供有界线程执行、取消后的收尾和资源释放。"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Callable
from concurrent.futures import Future, ThreadPoolExecutor
from contextlib import AbstractContextManager, asynccontextmanager
from threading import Lock
from types import TracebackType
from typing import Any, Protocol, Self, TypeVar

from agent_contracts.foundation.exceptions import await_owned_task, create_boundary_task

_T = TypeVar("_T")


class BlockingIoRunnerPort(Protocol):
    """基础设施异步适配器依赖的单工作单元执行端口。

    职责:
        接收完整的同步文件操作或内存工作单元，并异步返回其结果。

    边界:
        本端口不定义线程数、队列实现或具体存储，只描述阻塞工作单元的异步交付语义。

    实现约束:
        调用取消后必须先收口已经开始的同步操作；PostgreSQL 异步事务不得包装成此端口的工作单元。
    """

    async def run(self, operation: Callable[[], _T]) -> _T:
        """执行一个完整同步工作单元。

        参数:
            operation（Callable[[], _T]）表示资源获取、文件读写或内存变更边界明确的同步调用。

        返回:
            _T: 返回同步调用的原始结果。
        """


@asynccontextmanager
async def blocking_io_resource[T](
    context: AbstractContextManager[T], runner: BlockingIoRunnerPort,
) -> AsyncIterator[T]:
    """在线程成功进入后登记资源，并等到唯一退出操作结束才交付取消。

    仅适配无需线程亲和的资源上下文；退出以 ``(None, None, None)`` 执行资源核验与释放，
    当前调用者通过执行器释放资源。退出失败优先；成功退出后保留主体原控制异常及完整组。
    """
    entered = False
    protected_control_flow = False

    def enter() -> T:
        nonlocal entered
        value = context.__enter__()
        entered = True
        return value

    def exit_resource() -> None:
        try:
            context.__exit__(None, None, None)
        except BaseException as error:
            exited.set_exception(error)
        else:
            exited.set_result(None)

    try:
        yield await runner.run(enter)
    except BaseException as error:
        protected_control_flow = isinstance(error, asyncio.CancelledError | KeyboardInterrupt | SystemExit) or (
            isinstance(error, BaseExceptionGroup)
            and error.subgroup((asyncio.CancelledError, KeyboardInterrupt, SystemExit)) is not None
        )
        raise
    finally:
        if entered:
            exited: Future[None] = Future()
            owner = asyncio.current_task()
            observed_cancels = 0
            cancellation: asyncio.CancelledError | None = None
            while not exited.done():
                try:
                    await runner.run(exit_resource)
                except asyncio.CancelledError as error:
                    # 已提交的退出会在 run 返回前完成。只在仍排队时为新到的取消重试。
                    count = owner.cancelling() if owner is not None else 0
                    if not exited.done() and count <= observed_cancels:
                        raise
                    observed_cancels = count
                    if cancellation is None:
                        cancellation = error
            exited.result()
            if cancellation is not None and not protected_control_flow:
                raise cancellation


class BoundedBlockingIoRunner:
    """使用有界提交容量的专用 ``ThreadPoolExecutor`` 执行同步 I/O。

    安全不变量:
        只有获得提交容量和执行槽位的协程才能提交 executor；取消方必须等待已经开始的同步方法结束后再传播
        ``CancelledError``，避免同步文件操作在调用方释放资源所有权后继续修改文件。独立 ``aclose`` 等待者可取消，
        唯一关闭任务继续收口；原生上下文等待真实关闭终态，并一起交付关闭失败与主体控制异常或等待者取消。
    """

    def __init__(
        self,
        *,
        max_workers: int = 4,
        max_pending_operations: int = 16,
        thread_name_prefix: str = "lyraflock-blocking-io",
    ) -> None:
        """创建专用受限线程池。

        参数:
            max_workers（int）表示最多同时执行的阻塞方法数量，默认与全局消息并发基线一致。
            max_pending_operations（int）表示 runner 内等待执行槽位的方法容量，不包含正在执行的工作。
            thread_name_prefix（str）表示工作线程前缀，便于诊断阻塞 I/O 边界。

        异常:
            ValueError: 工作线程数小于 1、排队容量为负或线程名前缀为空时抛出。
        """

        if max_workers < 1:
            raise ValueError("max_workers 必须大于 0")
        if max_pending_operations < 0:
            raise ValueError("max_pending_operations 不得小于 0")
        if not thread_name_prefix.strip():
            raise ValueError("thread_name_prefix 不得为空")
        self._executor = ThreadPoolExecutor(
            max_workers=max_workers,
            thread_name_prefix=thread_name_prefix,
        )
        # 等待发生在 runner 内；未获得执行槽位的取消请求不会留下 executor 队列项。
        self._submission_capacity = asyncio.Semaphore(max_workers + max_pending_operations)
        self._execution_capacity = asyncio.Semaphore(max_workers)
        self._state_lock = Lock()
        self._inflight: set[Future[Any]] = set()
        self._closed = False
        self._close_task: asyncio.Task[BaseException | None] | None = None

    async def run(self, operation: Callable[[], _T]) -> _T:
        """把一个完整同步方法提交为单一受限工作单元。

        参数:
            operation（Callable[[], _T]）表示应在返回前完成资源操作与收尾的同步方法调用。

        返回:
            _T: 同步方法返回的原始结果，不改变异常类型和业务语义。

        异常:
            RuntimeError: runner 已关闭时拒绝新工作。
            asyncio.CancelledError: 等待执行槽位时直接取消；已提交工作先收口再传播取消。
            BaseException: 同步方法抛出的异常原样传播。
        """

        self._require_open()
        await self._submission_capacity.acquire()
        try:
            async with self._execution_capacity:
                with self._state_lock:
                    self._require_open()
                    future = self._executor.submit(operation)
                    self._inflight.add(future)
                future.add_done_callback(self._discard_future)
                wrapped = asyncio.wrap_future(future)
                cancellation: asyncio.CancelledError | None = None
                while not wrapped.done():
                    try:
                        await asyncio.shield(wrapped)
                    except asyncio.CancelledError as exc:
                        # executor 无法安全中止已开始的同步操作；重复取消也不能越过操作收口点。
                        if cancellation is None:
                            cancellation = exc
                    except BaseException:
                        # 同步异常已经结束工作单元，统一在下方读取并按取消优先级处理。
                        break
                try:
                    result = wrapped.result()
                except BaseException:
                    if cancellation is not None:
                        raise cancellation from None
                    raise
                if cancellation is not None:
                    raise cancellation
                return result
        finally:
            self._submission_capacity.release()

    def _require_open(self) -> None:
        """进入队列前和实际提交时都核对关闭状态。"""
        if self._closed:
            raise RuntimeError("阻塞 I/O runner 已关闭")

    async def __aenter__(self) -> Self:
        """将专用线程池的关闭责任交给当前上下文。"""
        return self

    async def __aexit__(
        self,
        error_type: type[BaseException] | None,
        error: BaseException | None,
        traceback: TracebackType | None,
    ) -> None:
        """等待唯一关闭任务结束，保留真实关闭失败及主体或观察者的控制异常。"""
        cleanup = self._ensure_close_task()
        cancellation = None
        try:
            failure = await await_owned_task(cleanup)
        except asyncio.CancelledError as cancelled:
            failure = cleanup.result()
            cancellation = cancelled
        protected_control_flow = isinstance(error, asyncio.CancelledError | KeyboardInterrupt | SystemExit) or (
            isinstance(error, BaseExceptionGroup)
            and error.subgroup((asyncio.CancelledError, KeyboardInterrupt, SystemExit)) is not None
        )
        if failure is not None:
            control_error = error if protected_control_flow else cancellation
            if control_error is not None:
                raise BaseExceptionGroup("BLOCKING_IO_RUNNER_CLOSE_FAILED", [control_error, failure])
            raise failure
        if cancellation is not None and not protected_control_flow:
            raise cancellation

    async def aclose(self) -> None:
        """停止接收新工作，等待已提交方法完成并关闭专用线程池。

        并发与取消:
            首个调用创建唯一内部关闭任务并立即阻止新提交；全部调用以 ``shield`` 等待同一终态。等待者
            被取消不会取消真实清理，后续 ``aclose`` 仍可等待线程池关闭完成。
        """

        failure = await asyncio.shield(self._ensure_close_task())
        if failure is not None:
            raise failure

    def _ensure_close_task(self) -> asyncio.Task[BaseException | None]:
        """停止接收新工作，并返回由全部关闭调用共享的唯一任务。"""
        with self._state_lock:
            self._closed = True
            close_task = self._close_task
            if close_task is None:
                close_task = create_boundary_task(self._close_owned(tuple(self._inflight)))
                close_task.set_name("bounded-blocking-io-runner-close")
                self._close_task = close_task
        return close_task

    async def _close_owned(self, pending: tuple[Future[Any], ...]) -> BaseException | None:
        """等待停止提交时锁内取得的全部线程任务，向各关闭者交付同一结果。"""
        try:
            if pending:
                await asyncio.gather(
                    *(asyncio.wrap_future(future) for future in pending),
                    return_exceptions=True,
                )
            # 所有已提交任务均已完成，此处不会在事件循环上等待文件 I/O。
            self._executor.shutdown(wait=False, cancel_futures=True)
        except BaseException as error:
            return error
        return None

    def _discard_future(self, future: Future[Any]) -> None:
        """从运行集合移除已完成工作。

        参数:
            future（Future[Any]）表示刚结束的 executor 工作；其结果由原调用协程负责消费。
        """

        with self._state_lock:
            self._inflight.discard(future)


class InlineBlockingIoRunner:
    """只供确定性内存后端和单元测试使用的无切线程执行器。

    边界:
        组合根不得把文件 I/O 或网络操作交给本实现；阻塞文件操作使用 ``BoundedBlockingIoRunner``，
        PostgreSQL 仓储直接执行异步数据库操作。
    """

    @staticmethod
    async def run(operation: Callable[[], _T]) -> _T:
        """在当前事件循环执行纯内存工作单元。

        参数:
            operation（Callable[[], _T]）表示不得包含数据库、网络或文件 I/O 的同步内存调用。

        返回:
            _T: 返回纯内存调用的原始结果。
        """

        return operation()
