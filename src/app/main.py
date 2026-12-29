"""为平台 HTTP 服务按依赖顺序启动资源，结束或启动失败时逆序释放。"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Callable, Coroutine
from contextlib import AbstractAsyncContextManager, asynccontextmanager
from typing import Any, Final

from fastapi import FastAPI

from agent_contracts.foundation.exceptions import await_boundary_operation
from app.application.runtime_resources import AsyncClosePort, AsyncLifecyclePort
from app.runtime_lifecycle import (
    HardLifecycleDeadlineExceeded,
    LifecycleTaskSupervisor,
    lifecycle_failure,
    preserve_lifecycle_control_flow,
)

# HTTP lifespan 内的权限预登记与资源启动共用总预算；关闭则给每个登记资源独立预算，
# 防止靠后的资源因前一个实现挂起而永远得不到释放机会。单位均为秒。
_HTTP_RUNTIME_STARTUP_TOTAL_TIMEOUT_SECONDS: Final[float] = 60.0
_HTTP_RUNTIME_RESOURCE_CLOSE_TIMEOUT_SECONDS: Final[float] = 30.0


def build_runtime_lifespan(
    runtime_resources: tuple[AsyncClosePort, ...],
    *,
    startup_preparation: Callable[[], Coroutine[Any, Any, None]] | None = None,
) -> Callable[[FastAPI], AbstractAsyncContextManager[None]]:
    """构造在统一启动预算内预登记配置并管理组合根资源的 FastAPI lifespan。

    参数:
        runtime_resources（tuple[AsyncClosePort, ...]）表示按组合根所有权顺序登记的异步资源。
        startup_preparation（Callable[[], Coroutine[Any, Any, None]] | None）表示不打开运行资源的配置预登记，
            必须先于全部资源启动。

    返回:
        Callable[[FastAPI], AbstractAsyncContextManager[None]]: 先启动、后逆序关闭资源的 lifespan 工厂。
    """

    @asynccontextmanager
    async def lifespan(_app: FastAPI) -> AsyncIterator[None]:
        """依次启动已登记资源后开放入口；退出时逆序尝试关闭资源并观察延迟清理。

        参数:
            _app（FastAPI）表示框架传入的当前应用；资源生命周期不依赖其可变状态。

        产出:
            所有启动钩子完成后让出应用运行阶段；上下文退出时逆序关闭。

        时间边界:
            配置预登记与全部启动资源共享本模块定义的总预算；每个关闭资源各有独立预算。
            单个实现吞掉取消时也不会阻断其余资源的关闭尝试。预算限制等待时长，不保证底层清理已结束。
        """

        primary_error: BaseException | None = None
        lifecycle_supervisor = LifecycleTaskSupervisor()
        startup_deadline = asyncio.get_running_loop().time() + _HTTP_RUNTIME_STARTUP_TOTAL_TIMEOUT_SECONDS
        try:
            if startup_preparation is not None:
                remaining_seconds = startup_deadline - asyncio.get_running_loop().time()
                if remaining_seconds <= 0:
                    raise HardLifecycleDeadlineExceeded("HTTP_RUNTIME_STARTUP_TIMEOUT")
                await await_boundary_operation(
                    startup_preparation(),
                    timeout_seconds=remaining_seconds,
                    timeout_reason="HTTP_RUNTIME_STARTUP_TIMEOUT",
                    timeout_error=HardLifecycleDeadlineExceeded,
                )
            for resource in runtime_resources:
                if isinstance(resource, AsyncLifecyclePort):
                    remaining_seconds = startup_deadline - asyncio.get_running_loop().time()
                    if remaining_seconds <= 0:
                        raise HardLifecycleDeadlineExceeded("HTTP_RUNTIME_STARTUP_TIMEOUT")
                    await lifecycle_supervisor.start(
                        resource,
                        timeout_seconds=remaining_seconds,
                        timeout_reason="HTTP_RUNTIME_STARTUP_TIMEOUT",
                    )
            yield
        except BaseException as exc:
            primary_error = exc

        failures: list[BaseException] = []
        for resource in reversed(runtime_resources):
            try:
                await lifecycle_supervisor.close(
                    resource,
                    timeout_seconds=_HTTP_RUNTIME_RESOURCE_CLOSE_TIMEOUT_SECONDS,
                    timeout_reason="HTTP_RUNTIME_RESOURCE_CLOSE_TIMEOUT",
                )
            except HardLifecycleDeadlineExceeded as exc:
                failures.append(lifecycle_failure(str(exc), exc))
            except BaseException as exc:
                control_failure = preserve_lifecycle_control_flow(exc)
                failures.append(
                    control_failure
                    if control_failure is not None
                    else lifecycle_failure("HTTP_RUNTIME_RESOURCE_CLOSE_FAILED", exc)
                )
        failures.extend(
            await lifecycle_supervisor.observe_deferred_cleanup(
                timeout_seconds=_HTTP_RUNTIME_RESOURCE_CLOSE_TIMEOUT_SECONDS,
                timeout_reason="HTTP_RUNTIME_DEFERRED_CLEANUP_TIMEOUT",
                failure_reason="HTTP_RUNTIME_DEFERRED_CLEANUP_FAILED",
            )
        )
        if primary_error is not None:
            if failures:
                raise BaseExceptionGroup(
                    "HTTP 应用运行与资源关闭同时失败",
                    [primary_error, *failures],
                ) from None
            raise primary_error
        if failures:
            raise BaseExceptionGroup("HTTP 应用运行资源关闭失败", failures)

    return lifespan
