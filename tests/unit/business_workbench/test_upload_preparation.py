"""验证上传交接调用的进程所有权与取消边界；自有子进程只执行受控测试载荷。"""

import asyncio
import os
import sys
import uuid
from pathlib import Path

import pytest

from business_workbench.management_contracts import KnowledgeManagementError
from lyraflock_server.native.import_preparation_client import LocalImportPreparation


@pytest.mark.skipif(os.name != "posix", reason="需要 POSIX 继承文件描述符")
@pytest.mark.parametrize(("boundary", "exit_code", "communication_error", "cancellations"), [
    ("communicate", 0, False, 0),
    ("communicate", 1, False, 0),
    ("communicate", 0, True, 0),
    ("spawn", 0, False, 1),
    ("spawn", 1, False, 3),
    ("communicate", 0, False, 1),
    ("communicate", 1, False, 3),
    ("communicate", 0, True, 3),
])
def test_import_preparation_owns_process_until_exit(
    monkeypatch: pytest.MonkeyPatch, cancellations: int, exit_code: int, boundary: str,
    communication_error: bool,
) -> None:
    """真实子进程由管道控制退出；通信失败和重复取消均等待原进程，保留首次取消。"""
    preparation = LocalImportPreparation(helper_path=Path("/fixture/candidate/libexec/prepare-import"))
    upload_ref = str(uuid.UUID(int=(1_789_459_200_000 << 80) | (7 << 76) | (2 << 62) | 1))
    expected_digest = "sha256:" + "a" * 64

    async def exercise() -> None:
        started = asyncio.Event()
        release_spawn = asyncio.Event()
        processes: list[asyncio.subprocess.Process] = []
        observed_cancellations: list[tuple[object, ...]] = []
        read_fd, write_fd = os.pipe()
        original_spawn = asyncio.create_subprocess_exec

        async def spawn(*arguments: str, **options: object) -> asyncio.subprocess.Process:
            # 只替代固定命令的执行目标；适配器的等待、输出读取和失败映射仍执行实际代码。
            assert arguments == (
                "/usr/bin/sudo", "-n", "--", "/fixture/candidate/libexec/prepare-import", upload_ref,
            )
            assert options == {
                "stdin": asyncio.subprocess.DEVNULL, "stdout": asyncio.subprocess.PIPE,
                "stderr": asyncio.subprocess.DEVNULL,
            }
            process = await original_spawn(
                sys.executable, "-S", "-c",
                "import os,sys; os.read(int(sys.argv[1]),1); "
                "sys.stdout.write(sys.argv[2]+'\\n'); sys.exit(int(sys.argv[3]))",
                str(read_fd), expected_digest, str(exit_code), pass_fds=(read_fd,),
                stdin=asyncio.subprocess.DEVNULL, stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.DEVNULL,
            )
            processes.append(process)
            if communication_error:
                async def fail_communication() -> tuple[bytes, bytes]:
                    raise OSError("controlled_pipe_failure")

                monkeypatch.setattr(process, "communicate", fail_communication)
            started.set()
            if boundary == "spawn":
                await release_spawn.wait()
            return process

        async def invoke() -> str:
            try:
                return await preparation.prepare(upload_ref)
            except asyncio.CancelledError as error:
                observed_cancellations.append(error.args)
                raise

        monkeypatch.setattr(asyncio, "create_subprocess_exec", spawn)
        request = asyncio.create_task(invoke())
        try:
            await asyncio.wait_for(started.wait(), timeout=5)
            for number in range(cancellations):
                request.cancel(f"original_cancel_{number}")
                checkpoint = asyncio.get_running_loop().create_future()
                asyncio.get_running_loop().call_soon(
                    asyncio.get_running_loop().call_soon, checkpoint.set_result, None,
                )
                await checkpoint
            completed_before_exit = request.done()
            process_was_running = len(processes) == 1 and processes[0].returncode is None
        finally:
            # 反例失败也明确放行并回收真实子进程，不向后续测试遗留运行任务。
            release_spawn.set()
            os.write(write_fd, b"x")
            os.close(write_fd)
            results = await asyncio.gather(request, return_exceptions=True)
            await asyncio.gather(*(process.wait() for process in processes))
            os.close(read_fd)
        assert process_was_running
        assert not completed_before_exit, "固定交接进程未退出时不得完成调用取消"
        assert len(processes) == 1 and processes[0].returncode == exit_code
        if cancellations:
            assert isinstance(results[0], asyncio.CancelledError)
            assert observed_cancellations == [("original_cancel_0",)]
        elif exit_code or communication_error:
            assert isinstance(results[0], KnowledgeManagementError)
            assert results[0].reason == "upload_handoff_unavailable"
        else:
            assert results[0] == expected_digest

    asyncio.run(exercise())
