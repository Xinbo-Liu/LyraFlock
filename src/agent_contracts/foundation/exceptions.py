"""运行边界共用的异步任务、异常捕获与控制流保留原语。"""

from __future__ import annotations

import asyncio
from collections.abc import Callable, Coroutine
from contextlib import suppress
from enum import StrEnum
from types import TracebackType
from typing import Any, Protocol, Self, runtime_checkable

from agent_contracts.observability.diagnostics import ExceptionDiagnostic, exception_diagnostic_from_exception


@runtime_checkable
class DeferredCleanupPort(Protocol):
    """资源所有者向上层公开的只读清理状态；通过所有者的 ``aclose`` 观察或推进清理。"""

    @property
    def has_deferred_cleanup(self) -> bool:
        """返回是否有未调度关闭、未完成任务或可报告的延迟失败；读取不创建任务或执行 I/O。"""
        ...


def resource_has_deferred_cleanup(resource: object) -> bool:
    """读取资源的清理待办状态；未实现 ``DeferredCleanupPort`` 时返回 ``False``。"""
    return isinstance(resource, DeferredCleanupPort) and resource.has_deferred_cleanup


def task_needs_observation(task: asyncio.Task[Any] | None, *, cancelled_is_failure: bool = True) -> bool:
    """判断任务是否仍运行或留有失败；成功终态和调用方声明可消费的取消不再构成待办。"""
    if task is None:
        return False
    if not task.done():
        return True
    if task.cancelled():
        return cancelled_is_failure
    return task.exception() is not None


def create_boundary_task[ResultT](operation: Coroutine[Any, Any, ResultT]) -> asyncio.Task[ResultT]:
    """用独立任务执行协程，将进程中断与退出异常留给调用方处理。

    裸 ``KeyboardInterrupt``、``SystemExit`` 以固定异常组保存原对象，避免迟到任务直接中断事件循环；
    普通异常、取消和已有异常组直接传播。任务创建失败或首次执行前取消时关闭尚未执行的原协程。
    """
    started = False

    async def run_operation() -> ResultT:
        """在同一任务内执行原协程，并保留进程控制流叶子。"""
        nonlocal started
        started = True
        try:
            return await operation
        except (KeyboardInterrupt, SystemExit) as error:
            raise BaseExceptionGroup(BoundaryControlFlowGroup.BOUNDARY.value, [error]) from None

    def close_unstarted_operation(_task: asyncio.Task[ResultT]) -> None:
        """任务尚未执行就结束时，释放仍由创建边界持有的原协程。"""
        if not started:
            operation.close()

    guarded_operation = run_operation()
    try:
        task = asyncio.create_task(guarded_operation)
    except BaseException:
        guarded_operation.close()
        operation.close()
        raise
    task.add_done_callback(close_unstarted_operation)
    return task


def consume_detached_task_result(task: asyncio.Task[Any]) -> None:
    """静默消费迟到任务终态；任务所有者负责资源清理和脱敏诊断，结果不再改变原调用结论。"""
    with suppress(BaseException):
        task.exception()


async def await_owned_task[ResultT](task: asyncio.Task[ResultT]) -> ResultT:
    """等待调用方持有的任务结束；等待者被取消时，不向该任务发送取消。

    等待者被取消后仍等到任务结束，再传播第一次取消。若任务同时留下普通失败，取消优先，
    失败保存在原任务中，供所有者后续显式观察。``KeyboardInterrupt``、``SystemExit``
    及异常组中的这两类异常优先传播，不被等待者取消覆盖。

    调用方负责创建和持有任务，并决定预算、失败交付与重试；本函数不接管或清除任务。
    """
    cancellation: asyncio.CancelledError | None = None
    observer = asyncio.current_task()
    while not task.done():
        try:
            await asyncio.shield(task)
        except asyncio.CancelledError as error:
            if observer is not None and observer.cancelling() and cancellation is None:
                cancellation = error
        except BaseException:
            if not task.done():
                raise
            break
    if cancellation is not None:
        failure = None if task.cancelled() else task.exception()
        strong_control = (
            failure.subgroup((KeyboardInterrupt, SystemExit)) if isinstance(failure, BaseExceptionGroup)
            else failure if isinstance(failure, KeyboardInterrupt | SystemExit) else None
        )
        if strong_control is not None:
            raise strong_control from None
        raise cancellation from None
    return task.result()


async def await_boundary_operation[ResultT](
    operation: Coroutine[Any, Any, ResultT] | asyncio.Task[ResultT],
    *,
    timeout_seconds: float,
    timeout_reason: str,
    timeout_error: type[RuntimeError],
    isolated_task_callback: Callable[[asyncio.Task[Any]], None] | None = None,
) -> ResultT:
    """在给定时限内等待协程或任务，并按调用方指定的类型报告超时。

    调用方提供有限正数预算、稳定原因码和异常类型，并通过可选回调接管迟到任务。
    本函数不持有业务资源，也不决定补偿顺序。

    时限内完成时，交付原任务的结果或异常。传入协程时会创建受保护任务，将裸进程中断与退出
    异常保存为固定异常组，由上层边界恢复原叶子。传入任务时保留其身份及异常表示，执行保护
    由创建方负责；本函数不包装或替换该任务。

    超时或等待失败（包括外层取消）时，请求取消任务，并静默消费其迟到异常。需要移交的任务
    由回调接管，终态消费不依赖接管成功。接管回调失败会传播；若等待本身也已失败，则用固定
    异常组同时保留等待失败与接管失败，避免丢失取消。超时分支在接管成功后抛出指定超时异常。
    上层边界负责保留控制流并决定公开错误。
    """
    task = operation if isinstance(operation, asyncio.Task) else create_boundary_task(operation)
    try:
        done, _pending = await asyncio.wait((task,), timeout=timeout_seconds)
    except BaseException as wait_error:
        task.cancel()
        task.add_done_callback(consume_detached_task_result)
        if isolated_task_callback is not None and not task.done():
            try:
                isolated_task_callback(task)
            except BaseException as ownership_error:
                raise BaseExceptionGroup(
                    "BOUNDARY_OPERATION_OWNERSHIP_FAILED", [wait_error, ownership_error]
                ) from None
        raise
    if task not in done:
        task.cancel()
        task.add_done_callback(consume_detached_task_result)
        if isolated_task_callback is not None:
            isolated_task_callback(task)
        raise timeout_error(timeout_reason)
    return task.result()


async def publish_condition_terminal_state(
    condition: asyncio.Condition,
    publish: Callable[[], None],
    *,
    protected_control_flow_active: bool,
) -> None:
    """在反复取消下完成终态发布与通知，再传播第一次取消。

    参数:
        condition（asyncio.Condition）表示状态读取者共享的生命周期锁。
        publish（Callable[[], None]）表示持锁执行的同步终态赋值，不负责资源关闭。
        protected_control_flow_active（bool）表示外层已有必须保留的退出或取消控制流。

    外层控制流活跃时，发布期间的取消不替换它；其他情况下先可靠通知等待者，再抛出原取消。
    """
    cancellation: asyncio.CancelledError | None = None
    while True:
        try:
            async with condition:
                publish()
                condition.notify_all()
            break
        except asyncio.CancelledError as error:
            if cancellation is None:
                cancellation = error
    if not protected_control_flow_active and cancellation is not None:
        raise cancellation from None


class BoundaryControlFlowGroup(StrEnum):
    """登记不同运行边界允许对外使用的固定控制流分组码。"""

    BOUNDARY = "BOUNDARY_CONTROL_FLOW"
    LIFECYCLE = "LIFECYCLE_CONTROL_FLOW"
    MODEL_PROVIDER = "MODEL_PROVIDER_CONTROL_FLOW"


def preserve_boundary_control_flow(
    error: BaseException,
    *,
    group: BoundaryControlFlowGroup = BoundaryControlFlowGroup.BOUNDARY,
) -> BaseException | None:
    """从任意实现异常中提取必须继续传播的取消、退出和中断叶子。

    单个控制流异常保持原对象；异常组中的多个控制流叶子使用固定分组码重新组合。普通异常返回
    ``None``，由边界捕获器保存为 ``source_exception``。

    参数:
        error（BaseException）表示需要拆分普通失败与控制流叶子的原始异常或异常组。
        group（BoundaryControlFlowGroup）表示重组多个控制流叶子时使用的稳定分组码。

    返回:
        BaseException | None: 存在取消、退出或中断叶子时返回原对象或固定异常组，否则返回 ``None``。
    """

    if not isinstance(group, BoundaryControlFlowGroup):
        raise TypeError("控制流分组必须使用中央登记枚举")
    if isinstance(error, asyncio.CancelledError | KeyboardInterrupt | SystemExit):
        _detach_control_flow_context(error)
        return error
    if not isinstance(error, BaseExceptionGroup):
        return None
    leaves = tuple(
        leaf
        for child in error.exceptions
        if (preserved := preserve_boundary_control_flow(child, group=group)) is not None
        for leaf in (preserved.exceptions if isinstance(preserved, BaseExceptionGroup) else (preserved,))
    )
    if not leaves:
        return None
    if len(leaves) == 1:
        return leaves[0]
    grouped = BaseExceptionGroup(group.value, list(leaves))
    _detach_control_flow_context(grouped)
    return grouped


def _detach_control_flow_context(error: BaseException) -> None:
    """递归移除控制流叶子的既有异常链，不改变对象身份或分组结构。"""

    if isinstance(error, BaseExceptionGroup):
        for child in error.exceptions:
            _detach_control_flow_context(child)
    error.__cause__ = None
    error.__context__ = None
    error.__suppress_context__ = False


class BoundaryFailureCapture[FailureT]:
    """捕获实现异常：优先保留控制流，否则保存源异常并归一为稳定域失败。

    当前调用要立即处理异常时，应在 ``with`` 之后先调用 ``raise_control_flow``。延迟清理任务
    则将捕获结果留给资源所有者，由后续显式观察交付。

    调用方用领域异常替换普通失败时，应将 ``source_exception`` 保留为 cause；若选择降级或
    忽略普通失败，应先用源异常发出一次 ``internal.failure``。
    """

    __slots__ = ("_normalizer", "control_failure", "failure", "source_exception")

    def __init__(self, normalizer: Callable[[BaseException], FailureT]) -> None:
        """登记普通实现异常到稳定域失败的归一函数。

        参数:
            normalizer（Callable[[BaseException], FailureT]）表示把普通源异常映射为稳定域失败的函数。
        """

        self._normalizer = normalizer
        self.control_failure: BaseException | None = None
        self.failure: FailureT | None = None
        self.source_exception: BaseException | None = None

    def __enter__(self) -> Self:
        """返回当前捕获器。

        返回:
            Self: 已进入上下文且等待保存一次边界失败的当前实例。
        """

        return self

    def __exit__(
        self,
        exception_type: type[BaseException] | None,
        exception: BaseException | None,
        traceback: TracebackType | None,
    ) -> bool:
        """保存控制流或普通源异常，并抑制到 ``with`` 语句之后统一处理。

        参数:
            exception_type（type[BaseException] | None）表示上下文抛出的异常类型；正常退出时为空。
            exception（BaseException | None）表示上下文抛出的原异常；正常退出时为空。
            traceback（TracebackType | None）表示原异常 traceback；正常退出时为空。

        返回:
            bool: 捕获到异常时返回 ``True`` 延后处理；正常退出时返回 ``False``。
        """

        del exception_type, traceback
        if exception is None:
            return False
        control_failure = preserve_boundary_control_flow(exception)
        if control_failure is not None:
            self.control_failure = control_failure
            return True
        self.source_exception = exception
        self.failure = self._normalizer(exception)
        return True

    def raise_control_flow(self) -> None:
        """传播已保存的取消、退出、中断或其异常组。"""

        if self.control_failure is not None:
            raise self.control_failure


__all__ = (
    "BoundaryControlFlowGroup",
    "BoundaryFailureCapture",
    "DeferredCleanupPort",
    "ExceptionDiagnostic",
    "await_boundary_operation",
    "await_owned_task",
    "consume_detached_task_result",
    "create_boundary_task",
    "exception_diagnostic_from_exception",
    "preserve_boundary_control_flow",
    "publish_condition_terminal_state",
    "resource_has_deferred_cleanup",
    "task_needs_observation",
)
