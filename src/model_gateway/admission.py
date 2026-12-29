"""按冻结模型资源身份约束实际容量，许可随真实提供方子任务清理。"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from contextvars import ContextVar
from time import monotonic

from agent_contracts.foundation.exceptions import preserve_boundary_control_flow
from agent_contracts.runtime.execution_budget import (
    ExecutionBudget,
    ExecutionBudgetExhausted,
    bind_execution_budget,
    remaining_execution_seconds,
)
from runtime_control.capacity import (
    ResourceCapacityPort,
    ResourceCapacityTimeout,
    ResourceCapacityUnavailable,
    ResourceLease,
)


class ModelAdmissionTimeout(ExecutionBudgetExhausted):
    """只有准入等待耗尽时抛出，不能吞掉提供方自身的 TimeoutError。"""


class ModelAdmissionUnavailable(RuntimeError):
    """运行资源已开始关闭，排队请求不得再登记或派发。"""


class ModelResourcePermit:
    """一个请求持有的精确任务闭集；外层超时不会提前归还实际资源。"""

    def __init__(self, admission: ModelResourceAdmission, resource_ref: str) -> None:
        self._admission = admission
        self._resource_ref = resource_ref
        self._children: set[asyncio.Task[object]] = set()
        self._closed = False
        self._released = False
        self._capacity_lease: ResourceLease | None = None

    def register(self, task: asyncio.Task[object]) -> None:
        """注册包装器在启动真实调用后立即绑定原 child，不以 invocation 或 PID 猜测。"""
        if self._closed:
            raise RuntimeError("模型准入许可已关闭")
        self._children.add(task)
        task.add_done_callback(self._completed)

    def _completed(self, task: asyncio.Task[object]) -> None:
        self._children.discard(task)
        if self._closed and not self._children and not self._released:
            self._admission.release(self)

    def close(self) -> None:
        """调用按原截止返回，迟到子任务退出前继续占用原资源许可。"""
        self._closed = True
        if not self._children and not self._released:
            self._admission.release(self)


_PERMIT: ContextVar[ModelResourcePermit | None] = ContextVar("model_resource_permit", default=None)


def register_model_resource_call(task: asyncio.Task[object]) -> None:
    """独立 wrapper 无准入 owner 时维持原调用合同；Gateway 调用绑定实际许可。"""
    permit = _PERMIT.get()
    if permit is not None:
        permit.register(task)


def require_model_resource_permit() -> None:
    """创建真实子任务前核继承许可；同步创建与登记之间没有可让出执行的步骤。"""
    permit = _PERMIT.get()
    if permit is not None and permit._closed:
        raise ModelAdmissionUnavailable("模型准入许可已关闭")


class ModelResourceAdmission:
    """同一资源的每次实际调用占一个槽位，进程内与共享容量均须满足。"""

    def __init__(self, *, capacity: ResourceCapacityPort | None = None, max_concurrency: int = 1) -> None:
        if type(max_concurrency) is not int or not 1 <= max_concurrency <= 64:
            raise ValueError("模型资源并发容量必须为 1 到 64 的整数")
        self._condition = asyncio.Condition()
        self._resources: dict[str, int] = {}
        self._notifications: set[asyncio.Task[None]] = set()
        self._closing = False
        self._capacity = capacity
        self._max_concurrency = max_concurrency

    async def begin_close(self) -> None:
        """先拒绝并唤醒所有尚未准入的请求，活动子任务仍由原 owner drain。"""
        async with self._condition:
            self._closing = True
            self._condition.notify_all()

    async def aclose(self) -> None:
        """关闭开始拒绝新准入；活动 child 仍由原调用和 provider 持有并完成 drain。"""
        await self.begin_close()
        if self._notifications:
            await asyncio.gather(*tuple(self._notifications))

    @asynccontextmanager
    async def exclusive(self, *, resource_ref: str, timeout_seconds: float) -> AsyncIterator[None]:
        """任务共用一次真实调用许可；迟到 child 仍占用资源，但不延迟未知结果返回。"""
        deadline = monotonic() + remaining_execution_seconds(timeout_seconds)
        async with self.acquire(resource_ref, remaining=lambda: deadline - monotonic()):
            with bind_execution_budget(ExecutionBudget(deadline)):
                yield

    def release(self, permit: ModelResourcePermit) -> None:
        """共享许可关闭失败也归还本地槽位并唤醒等待者，原关闭错误继续交付。"""
        if permit._released:
            return
        permit._released = True
        capacity_lease, permit._capacity_lease = permit._capacity_lease, None
        try:
            if capacity_lease is not None:
                capacity_lease.close()
        finally:
            self._resources[permit._resource_ref] -= 1
            task = asyncio.create_task(self._notify())
            self._notifications.add(task)
            task.add_done_callback(self._notifications.discard)

    async def _notify(self) -> None:
        async with self._condition:
            self._condition.notify_all()

    @asynccontextmanager
    async def acquire(
        self, resource_ref: str, *, remaining: Callable[[], float],
    ) -> AsyncIterator[ModelResourcePermit]:
        """等待消费原截止；准入后才能登记并派发，释放失败不覆盖原取消或退出。"""
        async with self._condition:
            self._resources.setdefault(resource_ref, 0)
            while self._resources[resource_ref] >= self._max_concurrency:
                if self._closing:
                    raise ModelAdmissionUnavailable("模型运行资源已关闭")
                seconds = remaining()
                if seconds <= 0:
                    raise ModelAdmissionTimeout("模型准入预算已耗尽")
                try:
                    async with asyncio.timeout(seconds):
                        await self._condition.wait()
                except TimeoutError:
                    raise ModelAdmissionTimeout("模型准入预算已耗尽") from None
            if self._closing:
                raise ModelAdmissionUnavailable("模型运行资源已关闭")
            if remaining() <= 0:
                raise ModelAdmissionTimeout("模型准入预算已耗尽")
            self._resources[resource_ref] += 1
        permit = ModelResourcePermit(self, resource_ref)
        primary_failure: BaseException | None = None
        try:
            try:
                if self._capacity is not None:
                    permit._capacity_lease = await self._capacity.acquire(
                        resource_ref, remaining=remaining, closing=lambda: self._closing)
                if self._closing:
                    raise ModelAdmissionUnavailable("模型运行资源已关闭")
                if remaining() <= 0:
                    raise ModelAdmissionTimeout("模型准入预算已耗尽")
            except ResourceCapacityTimeout:
                raise ModelAdmissionTimeout("模型准入预算已耗尽") from None
            except ResourceCapacityUnavailable:
                raise ModelAdmissionUnavailable("模型运行资源不可用") from None
            token = _PERMIT.set(permit)
            try:
                yield permit
            finally:
                _PERMIT.reset(token)
        except BaseException as error:
            primary_failure = error
            raise
        finally:
            try:
                permit.close()
            except BaseException as close_error:
                if primary_failure is not None:
                    control = preserve_boundary_control_flow(BaseExceptionGroup(
                        "MODEL_RESOURCE_CLEANUP_FAILED", [primary_failure, close_error],
                    ))
                    if control is not None:
                        cause = primary_failure if control is close_error else close_error
                        raise control from cause
                raise
