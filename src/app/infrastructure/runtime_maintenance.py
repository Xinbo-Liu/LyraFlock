"""调度组合根注册的固定维护能力，复用启动、周期运行和关闭收口语义。

调度器不解释业务进度，不选择数据库或执行目标。维护服务负责实际事务、可恢复故障退避及业务健康状态；
本模块等待首轮返回后串行调度，关闭时先通知停止并等待，超时才取消；已开始工作的收口仍由实际所有者负责。
"""

from __future__ import annotations

import asyncio
import math
from datetime import datetime
from typing import Protocol

from agent_contracts.foundation.exceptions import BoundaryFailureCapture
from app.observability.diagnostics import emit_internal_failure
from app.observability.tracing import create_trace_id
from app.schemas.common import now_utc


class PeriodicMaintenancePort(Protocol):
    """组合根注册的固定维护能力；调度器不读取或决定业务状态。"""

    async def run_once(self, *, current_time: datetime | None = None) -> object:
        """执行一个维护轮次，底层所有者负责实际事务与取消收口。"""
        ...


class PeriodicMaintenanceRuntime:
    """管理单个已注册维护服务的启动、周期任务和停止。

    职责:
        在 HTTP 开放前等待首轮维护返回，随后按固定间隔串行调用同一服务；关闭时通知停止并优雅等待，
        超时才取消并等待当前维护收口。

    边界:
        不选择 PostgreSQL、文件目录或清理规则；异步维护服务拥有各类操作的执行边界。

    并发不变量:
        同一实例串行启动和关闭，最多运行一个后台任务。首轮维护在 ``astart`` 返回前完成。
        未恢复的周期维护异常由调度器记录诊断并停止后台任务。业务健康状态和可恢复故障退避由具体服务负责，
        事务及文件适配器负责完成取消后的清理。资源所有者决定等待 ``aclose`` 的硬时限。
    """

    def __init__(
        self,
        service: PeriodicMaintenancePort,
        *,
        interval_seconds: float,
        shutdown_timeout_seconds: float = 30.0,
        task_name: str = "storage-maintenance",
        work_available: asyncio.Event | None = None,
    ) -> None:
        """保存维护服务与有界时间配置。

        参数:
            service（PeriodicMaintenancePort）表示组合根已绑定其专属依赖的固定维护服务。
            interval_seconds（float）表示两轮维护之间的最长等待秒数。收到工作通知后可以提前运行。
            shutdown_timeout_seconds（float）表示发出取消前等待后台任务自行退出的优雅等待秒数；取消
                后仍须等待已提交工作结束。
            task_name（str）表示后台任务的名称及周期故障诊断的操作名。
            work_available（asyncio.Event | None）表示触发提前维护的共享事件，缺省时使用本次启动的私有事件。

        异常:
            ValueError: 周期或关闭等待不是有限正数时抛出。
        """

        if not math.isfinite(interval_seconds) or interval_seconds <= 0:
            raise ValueError("维护周期必须大于 0 且有限")
        if not math.isfinite(shutdown_timeout_seconds) or shutdown_timeout_seconds <= 0:
            raise ValueError("维护关闭等待必须大于 0 且有限")
        self._service = service
        self._task_name = task_name
        self._interval_seconds = interval_seconds
        self._shutdown_timeout_seconds = shutdown_timeout_seconds
        self._work_available = work_available
        self._lifecycle_lock = asyncio.Lock()
        self._closing = False
        self._periodic: tuple[asyncio.Task[None], asyncio.Event] | None = None

    async def astart(self) -> None:
        """在入口开放前执行首轮维护并启动周期任务。

        返回:
            None: 首轮维护返回且后台任务已经登记时返回。

        异常:
            RuntimeError: 同一实例已启动时抛出。
            Exception: 首轮维护未处理的异常原样传播，使应用启动失败关闭。
        """

        async with self._lifecycle_lock:
            if self._periodic is not None:
                raise RuntimeError("维护运行时不得重复启动")
            await self._service.run_once(current_time=now_utc())
            wake = self._work_available if self._work_available is not None else asyncio.Event()
            self._closing = False
            periodic_work = self._run_periodically(wake)
            try:
                task = asyncio.create_task(periodic_work, name=self._task_name)
            except BaseException:
                periodic_work.close()
                raise
            self._periodic = task, wake

    async def aclose(self) -> None:
        """通知周期任务停止并优雅等待，超时后取消并等待当前维护收口。

        返回:
            None: 未启动时幂等返回；已启动时完成停止和任务引用清理。

        副作用:
            先设置停止信号；优雅等待阈值到达后请求取消周期协程，并等待已开始的工作收口。
            外层资源所有者可用独立硬预算停止观察，但不能撤销实际执行者对工作的所有权。
        """

        async with self._lifecycle_lock:
            if self._periodic is None:
                return
            task, wake = self._periodic
            self._closing = True
            wake.set()
            try:
                async with asyncio.timeout(self._shutdown_timeout_seconds):
                    await task
            except TimeoutError:
                task.cancel()
                await _await_cancelled_task(task)
            finally:
                self._periodic = None

    async def _run_periodically(self, wake: asyncio.Event) -> None:
        """收到工作通知或周期到达时串行执行维护，直到停止或一次维护失败。

        wake 保存本次启动的通知。停止信号可唤醒等待中的任务，工作期间到达的通知留给下一轮。
        """

        while True:
            try:
                async with asyncio.timeout(self._interval_seconds):
                    await wake.wait()
            except TimeoutError:
                pass
            if self._closing:
                return
            # 领取前消费通知，执行期间到达的提交保留给下一轮。
            wake.clear()
            maintenance_failure = BoundaryFailureCapture(lambda _error: True)
            with maintenance_failure:
                await self._service.run_once(current_time=now_utc())
            maintenance_failure.raise_control_flow()
            if maintenance_failure.failure is not None:
                emit_internal_failure(
                    maintenance_failure.source_exception,
                    trace_id=create_trace_id(),
                    operation_id=self._task_name + ".periodic",
                    context={"failure_stage": "periodic_maintenance"},
                )
                return


async def _await_cancelled_task(task: asyncio.Task[None]) -> None:
    """等待 shutdown 已取消的周期任务真实结束，并区分等待者自身取消。

    参数:
        task（asyncio.Task[None]）表示已经调用 ``cancel`` 的维护任务。

    返回:
        None: 仅在确认异常来自目标子任务自己的取消时吸收；等待者新收到的取消继续传播。目标任务经
        runner 延迟取消时，本方法保持 drain，直到同步工作单元已经收口。
    """

    waiting_task = asyncio.current_task()
    waiting_cancellation_count = waiting_task.cancelling() if waiting_task is not None else 0
    try:
        await task
    except asyncio.CancelledError:
        if task.cancelled() and (waiting_task is None or waiting_task.cancelling() <= waiting_cancellation_count):
            return
        raise
