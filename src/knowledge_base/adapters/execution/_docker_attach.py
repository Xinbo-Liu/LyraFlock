"""启动唯一 Docker attach 管道并返回异步进程；评测业务层不直接持有 subprocess 能力。"""

from __future__ import annotations

import asyncio
from contextlib import suppress

from agent_contracts.foundation.exceptions import await_owned_task, create_boundary_task, preserve_boundary_control_flow
from runtime_control.container_identity import is_full_docker_container_id_v1
from runtime_control.docker import DockerClientEnvironmentV1, PosixBoundedDockerExecutorV1


def _evaluation_docker_executable_v1(executor: PosixBoundedDockerExecutorV1) -> str:
    """从已验证 Docker executor 返回唯一绝对 CLI，不接受独立可执行文件参数。"""

    if not isinstance(executor, PosixBoundedDockerExecutorV1):
        raise ValueError("evaluation docker executor invalid")
    return str(executor.docker_binary_v1)


async def start_evaluation_docker_attach_v1(
    executor: PosixBoundedDockerExecutorV1,
    container_id: str,
) -> asyncio.subprocess.Process:
    """以固定 attach/interactive 参数启动刚创建的完整 ID 容器。

    参数:
        executor（PosixBoundedDockerExecutorV1）表示绑定本机 Unix socket 环境的 Docker executor。
        container_id（str）表示已经过准备身份核验的完整容器 ID。

    返回:
        asyncio.subprocess.Process: 只开放 stdin 的 attach 进程，stdout/stderr 不承载业务正文。

    创建期间取消时先回收已创建的 CLI；返回后由调用方负责进程回收和容器清理。
    """

    if not is_full_docker_container_id_v1(container_id):
        raise ValueError("evaluation container full identity required")
    executable = _evaluation_docker_executable_v1(executor)
    creation = create_boundary_task(asyncio.create_subprocess_exec(
        executable,
        "start",
        "--attach",
        "--interactive",
        container_id,
        stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.DEVNULL,
        stderr=asyncio.subprocess.DEVNULL,
        close_fds=True,
        env=dict(DockerClientEnvironmentV1.LOCAL_UNIX_SOCKET.subprocess_environment_v1()),
    ))
    try:
        return await await_owned_task(creation)
    except BaseException as failure:
        if creation.cancelled() or creation.exception() is not None:
            raise
        process = creation.result()
        if process.stdin is not None:
            process.stdin.close()
        if process.returncode is None:
            with suppress(ProcessLookupError):
                process.kill()

        async def reap() -> None:
            async with asyncio.timeout(5):
                await process.communicate()

        cleanup = create_boundary_task(reap())
        try:
            await await_owned_task(cleanup)
        except BaseException as cleanup_error:
            cleanup_failure = cleanup_error if cleanup.cancelled() else cleanup.exception()
            if preserve_boundary_control_flow(failure) is not None:
                raise failure from cleanup_failure
            if cleanup_failure is not cleanup_error:
                raise cleanup_error from cleanup_failure
            raise
        raise


__all__ = ["start_evaluation_docker_attach_v1"]
