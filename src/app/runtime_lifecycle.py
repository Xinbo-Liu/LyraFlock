"""以统一硬 deadline 启停异步资源，隔离迟到启动结果，并串行化关闭与失败补偿。

本模块服务 HTTP lifespan、正式运行容器和工具运行 bundle 三个资源所有者。它只认识通用
``AsyncStartPort``/``AsyncClosePort`` 与只读清理状态，不读取配置、不选择实现，也不记录第三方异常文本。
所有者确定启停顺序、总预算和对外错误分组；本模块持有越过 deadline 的任务、未调度的清理和未交付的失败。
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from contextlib import AbstractContextManager, nullcontext, suppress
from dataclasses import dataclass, field
from typing import Any

from agent_contracts.foundation.exceptions import (
    BoundaryControlFlowGroup,
    await_boundary_operation,
    consume_detached_task_result,
    create_boundary_task,
    preserve_boundary_control_flow,
    resource_has_deferred_cleanup,
    task_needs_observation,
)
from app.application.runtime_resources import AsyncClosePort, AsyncLifecyclePort
from app.observability.diagnostics import emit_internal_failure
from app.observability.tracing import create_trace_id


class HardLifecycleDeadlineExceeded(RuntimeError):
    """标记资源所有者主动触发的稳定硬 deadline，不混淆实现自身 ``RuntimeError``。"""


def preserve_lifecycle_control_flow(error: BaseException) -> BaseException | None:
    """提取取消与进程退出叶子，并丢弃第三方异常组的原始说明。

    混合组中不再传播的普通失败仅记录安全定位信息；诊断失败不改变原控制流。

    参数:
        error（BaseException）表示生命周期实现抛出的普通异常、控制流异常或嵌套异常组。

    返回:
        BaseException | None: 不含控制流叶子时返回 ``None``；单个叶子保持原对象；多个叶子用固定中立
        ``BaseExceptionGroup`` 重组，禁止第三方分组文本越过资源边界。
    """

    control_failure = preserve_boundary_control_flow(
        error,
        group=BoundaryControlFlowGroup.LIFECYCLE,
    )
    if control_failure is not None and isinstance(error, BaseExceptionGroup):
        with suppress(BaseException):
            ordinary_failure = error.subgroup(Exception)
            if ordinary_failure is not None:
                emit_internal_failure(ordinary_failure, trace_id=create_trace_id(), operation_id="runtime.lifecycle",
                                      context={"failure_stage": "unhandled"})
    return control_failure


@dataclass(slots=True)
class _SupervisedResourceState:
    """单个资源在一个所有者内的关闭锁与迟到启动补偿状态。

    字段:
        resource（AsyncClosePort）表示由当前 supervisor 强引用并负责关闭的真实资源。
        close_lock（asyncio.Lock）表示正常关闭、迟到关闭与补偿关闭共用的串行化边界。
        close_pending（bool）表示关闭尚未成功创建任务，由显式观察重试；已执行的关闭失败不重试。
        late_start_task（asyncio.Task[Any] | None）保存尚未成功交给补偿任务的原启动；创建失败后继续持有。
        late_start_cleanup_task（asyncio.Task[None] | None）表示唯一迟到启动的补偿关闭任务；未登记时为空。
        late_start_failures（list[BaseException]）保存迟到启动或补偿关闭的普通源异常，供显式延迟观察
            以固定外层错误和原异常 cause 返回。
        late_start_control_failure（BaseException | None）表示迟到启动或补偿关闭产生的受保护控制流叶子。
    """

    resource: AsyncClosePort
    close_lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    close_pending: bool = False
    late_start_task: asyncio.Task[Any] | None = None
    late_start_cleanup_task: asyncio.Task[None] | None = None
    late_start_failures: list[BaseException] = field(default_factory=list)
    late_start_control_failure: BaseException | None = None


class LifecycleTaskSupervisor:
    """持有资源迟到启动，并在真实启动结束后串行执行补偿关闭。

    职责:
        - 每个资源最多允许一个遗留启动；
        - 所有正常关闭、启动失败回滚和迟到启动补偿共享同一资源关闭锁；
        - 关闭任务吞掉取消时继续持有其真实任务，补偿关闭会等它真实退出后再执行；
        - 嵌套所有者已交出的失败保留到观察成功返回，不随观察者取消而丢失；
        - shutdown 在独立预算内观察补偿结果；观察超时后继续持有补偿任务。

    边界:
        不决定资源顺序、不聚合业务错误、不输出实现异常。所有公开失败均由调用者提供固定原因码。
    """

    def __init__(self, *, close_scope_factory: Callable[[], AbstractContextManager[None]] | None = None) -> None:
        """创建不含资源的 supervisor；构造阶段不创建任务或访问 I/O。

        参数:
            close_scope_factory（Callable[[], AbstractContextManager[None]] | None）表示所有者为实际资源
                关闭建立的执行归属作用域；正常关闭和迟到启动补偿共用，未指定时不增加作用域。
        """

        self._resource_states: dict[int, _SupervisedResourceState] = {}
        self._owned_detached_tasks: set[asyncio.Task[Any]] = set()
        self._detached_failures: list[BaseException] = []
        self._detached_control_failures: list[BaseException] = []
        self._pending_observation_failures: list[BaseException] = []
        self._close_scope_factory: Callable[[], AbstractContextManager[None]] = close_scope_factory or nullcontext

    @property
    def has_deferred_cleanup(self) -> bool:
        """聚合自有任务与嵌套所有者的清理待办；已成功结束的历史任务不构成待办。"""
        return bool(
            self._detached_failures or self._detached_control_failures or self._pending_observation_failures
        ) or any(
            task_needs_observation(task, cancelled_is_failure=False) for task in self._owned_detached_tasks
        ) or any(
            state.close_pending or state.late_start_task is not None
            or task_needs_observation(state.late_start_cleanup_task)
            or bool(state.late_start_failures) or state.late_start_control_failure is not None
            or resource_has_deferred_cleanup(state.resource)
            for state in self._resource_states.values()
        )

    async def start(
        self,
        resource: AsyncClosePort,
        *,
        timeout_seconds: float,
        timeout_reason: str,
    ) -> None:
        """启动一个同时具备关闭端口的资源，并接管越过 deadline 的真实启动。

        参数:
            resource（AsyncClosePort）表示所有者登记的资源；运行时还必须满足 ``AsyncStartPort``。
            timeout_seconds（float）表示该资源当前可用的启动预算秒数。
            timeout_reason（str）表示所有者定义的稳定启动超时原因码。

        异常:
            TypeError: 资源未实现异步启动端口时抛出。
            RuntimeError: 同一 supervisor 已为该资源登记过迟到启动时失败关闭，禁止第二个遗留启动累积。
            HardLifecycleDeadlineExceeded: 启动越过 deadline 且迟到任务已交给所有者时抛出。
            BaseException: 启动或任务调度失败时传播；等待与接管同时失败时以固定异常组保留两者。
        """

        if not isinstance(resource, AsyncLifecyclePort):
            raise TypeError("受监督启动资源必须同时实现 AsyncStartPort 与 AsyncClosePort")
        state = self._state_for(resource)
        if state.late_start_task is not None or state.late_start_cleanup_task is not None:
            raise RuntimeError("LIFECYCLE_LATE_START_ALREADY_OWNED")

        await await_boundary_operation(
            resource.astart(),
            timeout_error=HardLifecycleDeadlineExceeded,
            timeout_seconds=timeout_seconds,
            timeout_reason=timeout_reason,
            isolated_task_callback=lambda task: self.track_late_start(resource, task),
        )

    def track_late_start(self, resource: AsyncClosePort, start_task: asyncio.Task[Any]) -> None:
        """持有资源的迟到装配，结束后沿同一关闭锁补偿；调度失败仍保留任务供重试。"""
        state = self._state_for(resource)
        if state.late_start_task is not None or state.late_start_cleanup_task is not None:
            raise RuntimeError("LIFECYCLE_LATE_START_OWNERSHIP_CONFLICT")
        state.late_start_task = start_task
        self._start_late_cleanup(state)

    async def close(
        self,
        resource: AsyncClosePort,
        *,
        timeout_seconds: float,
        timeout_reason: str,
    ) -> None:
        """在资源专属锁内有界关闭，并继续持有吞掉取消的真实关闭任务。

        参数:
            resource（AsyncClosePort）表示当前所有者要关闭的资源。
            timeout_seconds（float）表示本次关闭独占预算秒数。
            timeout_reason（str）表示所有者定义的稳定关闭超时原因码。

        异常:
            HardLifecycleDeadlineExceeded: 关闭越过 deadline 时抛出；真实关闭任务仍由 supervisor 持有。
            BaseException: 关闭、补偿任务调度或控制流失败时传播；任务创建失败的关闭与补偿留待显式重试。
        """

        state = self._state_for(resource)
        self._start_late_cleanup(state)

        async def serialized_close() -> None:
            """通过资源专属锁串行执行一次具体关闭。"""

            async with state.close_lock:
                with self._close_scope_factory():
                    await resource.aclose()

        state.close_pending = True
        close_task = create_boundary_task(serialized_close())
        state.close_pending = False
        await await_boundary_operation(
            close_task,
            timeout_error=HardLifecycleDeadlineExceeded,
            timeout_seconds=timeout_seconds,
            timeout_reason=timeout_reason,
            isolated_task_callback=self._track_detached_task,
        )

    async def observe_deferred_cleanup(
        self,
        *,
        timeout_seconds: float,
        timeout_reason: str,
        failure_reason: str,
    ) -> list[BaseException]:
        """有界观察迟到启动补偿与延迟关闭，观察超时后继续持有清理任务。

        参数:
            timeout_seconds（float）表示本轮观察共享的总预算秒数。
            timeout_reason（str）表示预算到期时使用的固定原因码。
            failure_reason（str）表示迟到启动、补偿关闭或延迟关闭真实失败时使用的固定原因码。

        返回:
            list[BaseException]: 未完成的迟到启动补偿或预算不足的清理重试对应固定超时，普通源异常
            对应保留 cause 的固定失败，控制流叶子原样保留。空列表只表示没有可报告失败；清理是否
            仍有待办由 ``has_deferred_cleanup`` 表示。

        并发不变量:
            关闭或补偿尚未调度时显式重试，创建失败也按上述规则报告；已有任务只等待、不取消。
            已从嵌套所有者取回的失败先由 supervisor 持有，在全部等待结束后的同步返回阶段交付；
            观察者取消不丢弃这些结果，调用方可再次观察，直到迟到启动和补偿关闭真实结束。
        """

        loop = asyncio.get_running_loop()
        deadline = loop.time() + timeout_seconds
        failures: list[BaseException] = []
        for state in tuple(self._resource_states.values()):
            try:
                self._start_late_cleanup(state)
                if state.close_pending or resource_has_deferred_cleanup(state.resource):
                    remaining = deadline - loop.time()
                    if remaining <= 0:
                        failures.append(RuntimeError(timeout_reason))
                        continue
                    await self.close(state.resource, timeout_seconds=remaining, timeout_reason=timeout_reason)
            except BaseException as error:
                self._pending_observation_failures.append(error)
        states = tuple(state for state in self._resource_states.values() if state.late_start_cleanup_task is not None)
        late_start_tasks = tuple(task for state in states if (task := state.late_start_cleanup_task) is not None)
        detached_tasks = tuple(self._owned_detached_tasks)
        tasks = (*late_start_tasks, *detached_tasks)
        done: set[asyncio.Task[Any]] = set()
        pending: set[asyncio.Task[Any]] = set()
        if tasks:
            done, pending = await asyncio.wait(tasks, timeout=max(0.0, deadline - loop.time()))
        # 结果移交与返回之间没有 await，观察者取消无法打断失败队列的交付。
        failures.extend(
            preserve_lifecycle_control_flow(error) or lifecycle_failure(failure_reason, error)
            for error in self._pending_observation_failures
        )
        self._pending_observation_failures.clear()
        for task in done:
            if task in self._owned_detached_tasks:
                self._discard_detached_task(task)
            else:
                consume_detached_task_result(task)
        pending_late_starts = (task for task in pending if task in late_start_tasks)
        failures.extend(RuntimeError(timeout_reason) for _task in pending_late_starts)
        for state in states:
            if state.late_start_cleanup_task not in done:
                continue
            control_failure = state.late_start_control_failure
            if control_failure is not None:
                failures.append(control_failure)
                state.late_start_control_failure = None
            failures.extend(
                lifecycle_failure(failure_reason, source_exception)
                for source_exception in state.late_start_failures
            )
            state.late_start_failures.clear()
        failures.extend(self._detached_control_failures)
        self._detached_control_failures.clear()
        failures.extend(
            lifecycle_failure(failure_reason, source_exception) for source_exception in self._detached_failures
        )
        self._detached_failures.clear()
        return failures

    def _start_late_cleanup(self, state: _SupervisedResourceState) -> None:
        """调度已登记的迟到补偿；创建失败保留原启动，由显式关闭或观察重试。"""
        start_task = state.late_start_task
        if start_task is None:
            return
        cleanup_task = create_boundary_task(self._compensate_late_start(state, start_task))
        state.late_start_cleanup_task = cleanup_task
        state.late_start_task = None
        cleanup_task.add_done_callback(consume_detached_task_result)

    def _state_for(self, resource: AsyncClosePort) -> _SupervisedResourceState:
        """按对象身份返回资源状态，强引用资源以防对象编号复用。

        参数:
            resource（AsyncClosePort）表示当前所有者登记的真实资源对象。

        返回:
            _SupervisedResourceState: 与该对象一一对应的关闭锁和补偿状态。
        """

        resource_id = id(resource)
        state = self._resource_states.get(resource_id)
        if state is None:
            state = _SupervisedResourceState(resource)
            self._resource_states[resource_id] = state
        return state

    def _track_detached_task(self, task: asyncio.Task[Any]) -> None:
        """持有越过关闭预算的真实任务，直到回调消费并移除。

        参数:
            task（asyncio.Task[Any]）表示仍持有资源关闭锁的迟到关闭任务。
        """

        self._owned_detached_tasks.add(task)
        task.add_done_callback(self._discard_detached_task)

    def _discard_detached_task(self, task: asyncio.Task[Any]) -> None:
        """在迟到关闭真实结束时移除所有权并保存需要显式观察的失败。

        参数:
            task（asyncio.Task[Any]）表示已经终止的迟到关闭任务。
        """

        if task not in self._owned_detached_tasks:
            return
        self._owned_detached_tasks.discard(task)
        try:
            failure = task.exception()
        except asyncio.CancelledError:
            return
        if failure is None:
            return
        control_failure = preserve_lifecycle_control_flow(failure)
        if control_failure is not None:
            self._detached_control_failures.append(control_failure)
        else:
            self._detached_failures.append(failure)

    async def _compensate_late_start(
        self,
        state: _SupervisedResourceState,
        start_task: asyncio.Task[Any],
    ) -> None:
        """等待迟到启动真实结束，再在专属锁内无界执行补偿关闭。

        参数:
            state（_SupervisedResourceState）表示同一资源的关闭锁与失败状态。
            start_task（asyncio.Task[Any]）表示已经越过启动 deadline 的真实任务。

        安全不变量:
            迟到启动结果不作为可用资源发布；无论启动成功、失败或抛出控制流异常，都在同一资源关闭锁内
            调用 ``aclose``，避免与其他关闭并发执行。普通源异常保存在 supervisor 内部，显式观察时
            以固定外层错误和 cause 返回；控制流叶子按原语义返回。
        """

        try:
            await start_task
        except BaseException as exc:
            start_control_failure = preserve_lifecycle_control_flow(exc)
            if start_control_failure is None:
                state.late_start_failures.append(exc)
            else:
                state.late_start_control_failure = start_control_failure
        try:
            async with state.close_lock:
                with self._close_scope_factory():
                    await state.resource.aclose()
        except BaseException as exc:
            close_control_failure = preserve_lifecycle_control_flow(exc)
            if close_control_failure is None:
                state.late_start_failures.append(exc)
            elif state.late_start_control_failure is None:
                state.late_start_control_failure = close_control_failure
            else:
                state.late_start_control_failure = BaseExceptionGroup(
                    "LIFECYCLE_LATE_START_CONTROL_FLOW",
                    [state.late_start_control_failure, close_control_failure],
                )


def lifecycle_failure(reason: str, source_exception: BaseException) -> RuntimeError:
    """构造稳定生命周期失败，并通过 cause 保留真实异常诊断。

    参数:
        reason（str）表示资源所有者定义的稳定失败原因码。
        source_exception（BaseException）表示原始异常，作为 cause 保留且不拼接到公开消息。

    返回:
        RuntimeError: 消息为固定原因码，原异常及 traceback 由 ``__cause__`` 保留。
    """

    failure = RuntimeError(reason)
    failure.__cause__ = source_exception
    return failure
