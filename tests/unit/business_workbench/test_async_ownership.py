"""统一验证工作台真实异步操作的取消所有权；调用方取消不能提前释放底层资源。"""

from __future__ import annotations

import asyncio
from threading import Event
from unittest.mock import create_autospec

import pytest

from business_workbench.accounts import AccountService, AccountStore


async def _cancellation_checkpoint() -> None:
    """推进已排队的取消及其完成回调，不以真实时间休眠猜测线程进度。"""
    loop = asyncio.get_running_loop()
    reached = loop.create_future()
    loop.call_soon(loop.call_soon, reached.set_result, None)
    await reached


@pytest.mark.anyio
@pytest.mark.parametrize("cancellations", [1, 2])
@pytest.mark.parametrize("worker_fails", [False, True])
async def test_password_work_owns_slots_until_threads_finish(cancellations: int, worker_fails: bool) -> None:
    """真实线程以事件同步；取消不能提前交还名额，线程失败不能覆盖首次取消。"""
    service = AccountService(create_autospec(AccountStore, instance=True))
    loop = asyncio.get_running_loop()
    started: asyncio.Queue[None] = asyncio.Queue()
    release = Event()

    def work() -> int:
        loop.call_soon_threadsafe(started.put_nowait, None)
        release.wait()
        if worker_fails:
            raise RuntimeError("password_worker_failed")
        return 7

    tasks = [asyncio.create_task(service._password_work(work)) for _ in range(2)]
    try:
        for _ in tasks:
            await asyncio.wait_for(started.get(), timeout=5)
        for number in range(cancellations):
            for task in tasks:
                task.cancel(f"cancel_{number}")
            await _cancellation_checkpoint()
        still_owned = all(not task.done() for task in tasks)
        slots_held = service._password_slots.locked()
    finally:
        release.set()
        results = await asyncio.gather(*tasks, return_exceptions=True)
    assert still_owned, "同步计算未退出时不得完成取消"
    assert slots_held, "同步计算未退出时不得释放密码名额"
    assert all(isinstance(result, asyncio.CancelledError) for result in results)
    assert service._password_slots._value == 2
    assert await service._password_work(lambda: 11) == 11


@pytest.mark.anyio
async def test_password_work_preserves_uncancelled_result_and_failure() -> None:
    """没有取消时结果及原始失败保持不变，失败后名额可以复用。"""
    service = AccountService(create_autospec(AccountStore, instance=True))

    def fail() -> int:
        raise RuntimeError("password_worker_failed")

    assert await service._password_work(lambda: 7) == 7
    with pytest.raises(RuntimeError, match="password_worker_failed"):
        await service._password_work(fail)
    assert service._password_slots._value == 2


@pytest.mark.anyio
async def test_password_work_cancelled_before_capacity_does_not_submit() -> None:
    """尚未获得名额的取消立即结束，不提交新的后台计算。"""
    service = AccountService(create_autospec(AccountStore, instance=True))
    called = Event()

    async with service._password_slots, service._password_slots:
        task = asyncio.create_task(service._password_work(called.set))
        await _cancellation_checkpoint()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert not called.is_set()
    assert service._password_slots._value == 2
