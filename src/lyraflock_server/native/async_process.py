"""工作台子进程的创建、管道与回收归属；请求取消不能遗弃已经创建的进程。"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Coroutine
from contextlib import asynccontextmanager, suppress
from typing import Any

from agent_contracts.foundation.exceptions import await_owned_task, create_boundary_task, preserve_boundary_control_flow


@asynccontextmanager
async def owned_process_v1(
    creation: Coroutine[Any, Any, asyncio.subprocess.Process],
) -> AsyncIterator[asyncio.subprocess.Process]:
    """持有创建任务，结束时终止未退出的子进程，排空 stdout 并回收后传播原取消或清理异常。

    调用方传入创建协程并负责 stdin 的写入与关闭，stderr 不使用管道。输出只在原调用中消费；
    清理阶段分块丢弃剩余 stdout，解除管道背压，不累积正文。重复取消不能遗弃回收任务。
    """
    task = create_boundary_task(creation)
    failure: BaseException | None = None
    try:
        process = await await_owned_task(task)
        yield process
    except BaseException as error:
        failure = error
        raise
    finally:
        if not task.cancelled() and task.exception() is None:
            process = task.result()
            if process.returncode is None:
                with suppress(ProcessLookupError):
                    process.kill()

            async def reap() -> None:
                try:
                    if process.stdout is not None:
                        while await process.stdout.read(65536):
                            pass
                finally:
                    await process.wait()

            cleanup = create_boundary_task(reap())
            try:
                await await_owned_task(cleanup)
            except BaseException as cleanup_error:
                cleanup_failure = cleanup_error if cleanup.cancelled() else cleanup.exception()
                if failure is not None and preserve_boundary_control_flow(failure) is not None:
                    raise failure from cleanup_failure
                if cleanup_failure is not cleanup_error:
                    raise cleanup_error from cleanup_failure
                raise
