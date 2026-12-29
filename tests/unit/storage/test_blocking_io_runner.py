"""有界阻塞 I/O 执行器的容量、取消、资源退出和关闭行为。"""

from __future__ import annotations

import asyncio
import threading
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from io import BytesIO
from unittest.mock import Mock

import pytest

from app.infrastructure.async_io import BoundedBlockingIoRunner, InlineBlockingIoRunner, blocking_io_resource


async def _wait_until(predicate: Callable[[], bool], *, timeout_seconds: float = 1.0) -> None:
    """异步等待线程侧条件成立，且不阻塞事件循环。

    参数:
        predicate（Callable[[], bool]）表示线程安全的完成条件。
        timeout_seconds（float）表示最多等待秒数。

    异常:
        AssertionError: 超时前条件仍未成立时抛出。
    """

    deadline = asyncio.get_running_loop().time() + timeout_seconds
    while not predicate():
        if asyncio.get_running_loop().time() >= deadline:
            raise AssertionError("等待线程侧条件超时")
        await asyncio.sleep(0.001)


@pytest.mark.parametrize(("create", "message"), [
    (lambda: BoundedBlockingIoRunner(max_workers=0), "max_workers"),
    (lambda: BoundedBlockingIoRunner(max_pending_operations=-1), "max_pending_operations"),
    (lambda: BoundedBlockingIoRunner(thread_name_prefix=" "), "thread_name_prefix"),
])
def test_bounded_runner_rejects_invalid_capacity(create: Callable[[], BoundedBlockingIoRunner], message: str) -> None:
    """拒绝无工作线程、负队列与空线程名，并指出对应的配置字段。"""
    with pytest.raises(ValueError, match=message):
        create()


def test_bounded_runner_limits_executor_submissions_before_internal_queue() -> None:
    """线程与排队容量占满后，第三项取消不得进入 executor 并延迟执行。"""

    async def scenario() -> tuple[list[int], bool]:
        """占满一个工作线程和一个队列位置，再取消第三项。

        返回:
            tuple[list[int], bool]: 实际执行序号和第三项是否立即取消。
        """

        runner = BoundedBlockingIoRunner(max_workers=1, max_pending_operations=1)
        first_started = threading.Event()
        second_started = threading.Event()
        release_first = threading.Event()
        release_second = threading.Event()
        recorded_indexes: list[int] = []
        executed_lock = threading.Lock()

        def operation(index: int, started: threading.Event, release: threading.Event) -> int:
            """在线程池记录执行并等待测试释放。

            参数:
                index（int）表示当前工作单元的顺序编号。
                started（threading.Event）表示工作线程已经开始执行的通知事件。
                release（threading.Event）表示允许工作线程结束的控制事件。

            返回:
                int: 返回原顺序编号，供异步调用方确认结果未被适配器改写。
            """

            with executed_lock:
                recorded_indexes.append(index)
            started.set()
            if not release.wait(timeout=2):
                raise TimeoutError("测试未及时释放阻塞工作")
            return index

        first = asyncio.create_task(runner.run(lambda: operation(1, first_started, release_first)))
        await _wait_until(first_started.is_set)
        second = asyncio.create_task(runner.run(lambda: operation(2, second_started, release_second)))
        third = asyncio.create_task(runner.run(lambda: operation(3, threading.Event(), threading.Event())))
        await asyncio.sleep(0.01)
        third.cancel()
        with pytest.raises(asyncio.CancelledError):
            await third
        release_first.set()
        await _wait_until(second_started.is_set)
        release_second.set()
        assert await first == 1
        assert await second == 2
        await runner.aclose()
        return recorded_indexes, third.cancelled()

    executed_indexes, third_cancelled = asyncio.run(scenario())
    assert executed_indexes == [1, 2]
    assert third_cancelled is True


def test_bounded_runner_deadline_while_all_execution_slots_are_occupied() -> None:
    """截止取消未开始的排队工作，不能因无关工作占满线程而延长 PG guard。"""

    async def scenario() -> None:
        runner = BoundedBlockingIoRunner(max_workers=4, max_pending_operations=16)
        started = [threading.Event() for _ in range(4)]
        release = threading.Event()
        queued_executed = threading.Event()

        def occupy(index: int) -> None:
            started[index].set()
            if not release.wait(2):
                raise TimeoutError("测试未释放执行槽位")

        async def run_occupied(index: int) -> None:
            await runner.run(lambda: occupy(index))

        active = [asyncio.create_task(run_occupied(index)) for index in range(4)]
        try:
            await _wait_until(lambda: all(event.is_set() for event in started))
            with pytest.raises(TimeoutError):
                async with asyncio.timeout(0.1):
                    await runner.run(queued_executed.set)
            assert not release.is_set() and not queued_executed.is_set()
        finally:
            release.set()
            await asyncio.gather(*active)
            await runner.aclose()
        assert not queued_executed.is_set()

    asyncio.run(scenario())


def test_bounded_runner_waits_for_submitted_transaction_through_repeated_cancel() -> None:
    """已提交同步事务遭重复取消时仍须先完成，禁止租约释放后后台继续提交。"""

    async def scenario() -> tuple[bool, bool, bool]:
        """连续两次取消正在工作线程中执行的方法，再允许其完成。

        返回:
            tuple[bool, bool, bool]: 二次取消后是否仍在等待、取消传播前工作是否完成，以及任务取消态。
        """

        runner = BoundedBlockingIoRunner(max_workers=1, max_pending_operations=0)
        started = threading.Event()
        release = threading.Event()
        completed = threading.Event()

        def operation() -> None:
            """模拟不可在线程外拆分或强杀的同步事务。"""

            started.set()
            if not release.wait(timeout=2):
                raise TimeoutError("测试未及时释放事务")
            completed.set()

        task = asyncio.create_task(runner.run(operation))
        await _wait_until(started.is_set)
        task.cancel()
        await asyncio.sleep(0)
        task.cancel()
        await asyncio.sleep(0)
        waited_after_repeated_cancel = not task.done()
        release.set()
        with pytest.raises(asyncio.CancelledError):
            await task
        was_completed_when_cancel_returned = completed.is_set()
        await runner.aclose()
        return waited_after_repeated_cancel, was_completed_when_cancel_returned, task.cancelled()

    waited_after_repeated_cancel, completed_when_cancel_returned, task_cancelled = asyncio.run(scenario())
    assert waited_after_repeated_cancel is True
    assert completed_when_cancel_returned is True
    assert task_cancelled is True


@pytest.mark.parametrize("entered_before_cancel", (False, True), ids=("queued-enter", "started-enter"))
def test_blocking_resource_closes_only_successfully_entered_context(entered_before_cancel: bool) -> None:
    """取消未开始的进入不误关闭；线程取得资源后即使返回值丢弃，仍退出一次。"""
    async def scenario() -> None:
        runner = BoundedBlockingIoRunner(max_workers=1)
        entered, paused, release = threading.Event(), threading.Event(), threading.Event()
        starting = asyncio.Event()
        closed: list[bool] = []

        def pause() -> None:
            paused.set()
            assert release.wait(2), "test did not release resource entry"

        @contextmanager
        def resource() -> Iterator[None]:
            entered.set()
            pause()
            try:
                yield
            finally:
                closed.append(True)

        holder = None if entered_before_cancel else asyncio.create_task(runner.run(pause))
        if holder is not None:
            await _wait_until(paused.is_set)

        async def use() -> None:
            starting.set()
            async with blocking_io_resource(resource(), runner):
                raise AssertionError("cancelled entry reached body")

        parent = asyncio.create_task(use())
        try:
            await starting.wait()
            await _wait_until(paused.is_set)
            parent.cancel("entry_cancel")
            await asyncio.sleep(0)
            release.set()
            with pytest.raises(asyncio.CancelledError) as captured:
                await parent
            assert captured.value.args == ("entry_cancel",)
            assert entered.is_set() is entered_before_cancel
            assert closed == ([True] if entered_before_cancel else [])
        finally:
            release.set()
            if holder is not None:
                await holder
            await runner.aclose()

    asyncio.run(scenario())


@pytest.mark.parametrize("exit_failure", (None, KeyboardInterrupt("resource_exit")), ids=(
    "new-cancellation", "exit-control-failure",
))
def test_blocking_resource_delivers_exit_failure_before_waiter_cancellation(
    exit_failure: BaseException | None,
) -> None:
    """退出失败保留原异常和原因链；退出成功时向等待者交付第一次取消。"""
    async def scenario() -> None:
        runner = BoundedBlockingIoRunner(max_workers=1)
        loop = asyncio.get_running_loop()
        closing, release = asyncio.Event(), threading.Event()
        closed: list[bool] = []
        cause = ValueError("exit_cause")

        @contextmanager
        def resource() -> Iterator[None]:
            try:
                yield
            finally:
                loop.call_soon_threadsafe(closing.set)
                assert release.wait(2), "test did not release resource exit"
                closed.append(True)
                if exit_failure is not None:
                    raise exit_failure from cause

        async def observe() -> BaseException:
            try:
                async with blocking_io_resource(resource(), runner):
                    raise ValueError("ordinary_body_failure")
            except BaseException as error:
                return error

        parent = asyncio.create_task(observe())
        try:
            try:
                await asyncio.wait_for(closing.wait(), 1)
                parent.cancel("first_exit_cancel")
                await asyncio.sleep(0)
                parent.cancel("second_exit_cancel")
                await asyncio.sleep(0)
                still_waiting = not parent.done()
            finally:
                release.set()
            delivered = await parent
            if exit_failure is None:
                assert isinstance(delivered, asyncio.CancelledError) and delivered.args == ("first_exit_cancel",)
            else:
                assert delivered is exit_failure and delivered.__cause__ is cause
            assert still_waiting and closed == [True]
        finally:
            await runner.aclose()

    asyncio.run(scenario())


@pytest.mark.anyio
async def test_blocking_resource_releases_queued_exit_after_repeated_cancellation() -> None:
    """退出排队时保留第一次取消；即使循环拒绝新任务，已有资源仍完成释放。"""
    loop = asyncio.get_running_loop()
    entered, leave, occupied = asyncio.Event(), asyncio.Event(), asyncio.Event()
    release = threading.Event()
    stream = BytesIO()
    async with BoundedBlockingIoRunner(max_workers=1) as runner:
        async def use() -> None:
            async with blocking_io_resource(stream, runner):
                entered.set()
                await leave.wait()

        def occupy() -> None:
            loop.call_soon_threadsafe(occupied.set)
            assert release.wait(2), "测试未释放执行槽位"

        owner = asyncio.create_task(use())
        await asyncio.wait_for(entered.wait(), 1)
        holder = asyncio.create_task(runner.run(occupy))
        factory = loop.get_task_factory()
        try:
            await asyncio.wait_for(occupied.wait(), 1)
            loop.set_task_factory(Mock(side_effect=RuntimeError("task_creation_rejected")))
            leave.set()
            await asyncio.sleep(0)
            owner.cancel("first")
            await asyncio.sleep(0)
            owner.cancel("second")
            await asyncio.sleep(0)
            assert not owner.done() and not stream.closed
            release.set()
            with pytest.raises(asyncio.CancelledError) as caught:
                await owner
            assert caught.value.args == ("first",) and stream.closed
        finally:
            loop.set_task_factory(factory)
            leave.set()
            release.set()
            await asyncio.gather(owner, holder, return_exceptions=True)
            stream.close()


def test_bounded_runner_close_drains_work_and_rejects_new_submission() -> None:
    """关闭等待已提交的同步工作，新请求立即收到拒绝，同一执行器可重复关闭。"""

    async def scenario() -> None:
        runner = BoundedBlockingIoRunner(max_workers=1, max_pending_operations=0)
        started = threading.Event()
        release = threading.Event()

        def operation() -> str:
            """占住唯一槽位，直到调用方允许收尾。"""
            started.set()
            if not release.wait(timeout=2):
                raise TimeoutError("测试未及时释放关闭工作")
            return "done"

        task = asyncio.create_task(runner.run(operation))
        await _wait_until(started.is_set)
        # 关闭协程可能在 create_task 返回前开始执行。
        asyncio.get_running_loop().set_task_factory(asyncio.eager_task_factory)
        close_task = asyncio.create_task(runner.aclose())
        await asyncio.sleep(0)
        late = asyncio.create_task(runner.run(lambda: "forbidden"))
        await asyncio.sleep(0)
        try:
            assert not close_task.done() and late.done()
        finally:
            release.set()
            assert await task == "done"
            await close_task
            with pytest.raises(RuntimeError, match="已关闭"):
                await late
        await runner.aclose()
        with pytest.raises(RuntimeError, match="已关闭"):
            await runner.run(lambda: "forbidden")

    asyncio.run(scenario())


def test_bounded_runner_cancelled_close_waiters_do_not_abandon_executor_shutdown(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """取消与并发关闭者必须共享唯一任务，并在线程工作完成后恰好关闭一次 executor。

    参数:
        monkeypatch（pytest.MonkeyPatch）表示记录专用 executor 的真实 shutdown 调用。
    """

    async def scenario() -> tuple[list[tuple[bool, bool, bool]], bool, bool]:
        """取消两代关闭等待者，再由并发等待者观察同一关闭终态。

        返回:
            tuple[list[tuple[bool, bool, bool]], bool, bool]: 依次返回 shutdown 时工作完成态、调用参数，
            以及前两个等待者的取消终态。
        """

        runner = BoundedBlockingIoRunner(max_workers=1, max_pending_operations=0)
        started = threading.Event()
        release = threading.Event()
        completed = threading.Event()
        shutdown_observations: list[tuple[bool, bool, bool]] = []
        original_shutdown = runner._executor.shutdown

        def record_shutdown(wait: bool = True, *, cancel_futures: bool = False) -> None:
            """记录关闭发生时真实工作是否已经结束，并继续调用原 executor。"""

            shutdown_observations.append((completed.is_set(), wait, cancel_futures))
            original_shutdown(wait=wait, cancel_futures=cancel_futures)

        monkeypatch.setattr(runner._executor, "shutdown", record_shutdown)

        def operation() -> str:
            """阻塞到测试允许结束，并在返回前发布真实线程完成态。"""

            started.set()
            if not release.wait(timeout=2):
                raise TimeoutError("测试未及时释放关闭工作")
            completed.set()
            return "done"

        operation_task = asyncio.create_task(runner.run(operation))
        await _wait_until(started.is_set)

        first_waiter = asyncio.create_task(runner.aclose())
        await asyncio.sleep(0)
        first_waiter.cancel()
        with pytest.raises(asyncio.CancelledError):
            await first_waiter

        second_waiter = asyncio.create_task(runner.aclose())
        await asyncio.sleep(0)
        second_waiter.cancel()
        with pytest.raises(asyncio.CancelledError):
            await second_waiter

        assert shutdown_observations == []
        assert completed.is_set() is False
        final_waiters = [asyncio.create_task(runner.aclose()) for _ in range(2)]
        await asyncio.sleep(0)
        assert all(not waiter.done() for waiter in final_waiters)
        release.set()
        assert await operation_task == "done"
        await asyncio.gather(*final_waiters)
        await runner.aclose()
        return shutdown_observations, first_waiter.cancelled(), second_waiter.cancelled()

    observations, first_cancelled, second_cancelled = asyncio.run(scenario())
    assert observations == [(True, False, True)]
    assert first_cancelled is True
    assert second_cancelled is True


def test_inline_runner_propagates_operation_result_and_exception() -> None:
    """纯内存直通 runner 必须保留返回值和异常语义。"""

    async def scenario() -> None:
        """验证直通工作单元的成功和失败分支。"""

        runner = InlineBlockingIoRunner()
        assert await runner.run(lambda: 7) == 7
        with pytest.raises(RuntimeError, match="inline failure"):
            await runner.run(lambda: (_ for _ in ()).throw(RuntimeError("inline failure")))

    asyncio.run(scenario())
