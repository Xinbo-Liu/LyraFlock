"""尽力发布工具实例样本并核验进程创建身份；不进入工具调用、授权或恢复热路径。"""

from __future__ import annotations

import asyncio
import ctypes
import os
import platform
import stat
import sys
import tempfile
from collections.abc import Callable
from ctypes import wintypes
from datetime import UTC, datetime
from functools import partial
from hashlib import sha256
from pathlib import Path
from typing import TYPE_CHECKING, Literal

from agent_contracts.foundation.exceptions import (
    await_owned_task,
    consume_detached_task_result,
    create_boundary_task,
    task_needs_observation,
)
from agent_contracts.foundation.strict_json import canonical_json_bytes, dumps_canonical_json
from agent_contracts.runtime.tool_management import TOOL_SNAPSHOT_RELATIVE_PATH
from app.application.tools.management_models import ToolInstanceEntry, ToolInstanceSnapshot, ToolStatusDocument
from host_filesystem.file_identity import read_exact_regular_file_v1

if TYPE_CHECKING:
    from app.infrastructure.async_io import BlockingIoRunnerPort


def process_identity(pid: int) -> str | None:
    """读取存活进程的创建身份，避免 PID 被重用后把旧样本当成当前实例。"""
    if type(pid) is not int or pid <= 0:
        return None
    try:
        if sys.platform == "win32":
            kernel = ctypes.WinDLL("kernel32", use_last_error=True)
            kernel.OpenProcess.argtypes = (wintypes.DWORD, wintypes.BOOL, wintypes.DWORD)
            kernel.OpenProcess.restype = wintypes.HANDLE
            kernel.GetProcessTimes.argtypes = (wintypes.HANDLE, *([ctypes.POINTER(wintypes.FILETIME)] * 4))
            kernel.CloseHandle.argtypes = (wintypes.HANDLE,)
            handle = kernel.OpenProcess(0x1000, False, pid)
            if not handle:
                return None
            try:
                times = [wintypes.FILETIME() for _ in range(4)]
                if not kernel.GetProcessTimes(handle, *(ctypes.byref(value) for value in times)):
                    return None
                # 已退出但句柄仍可查询的进程不能证明运行态。
                if times[1].dwLowDateTime or times[1].dwHighDateTime:
                    return None
                value = str((times[0].dwHighDateTime << 32) | times[0].dwLowDateTime)
            finally:
                kernel.CloseHandle(handle)
        else:
            stat = Path(f"/proc/{pid}/stat").read_text(encoding="ascii")
            fields = stat[stat.rindex(")") + 2 :].split()
            if fields[0] == "Z":
                return None
            value = Path("/proc/sys/kernel/random/boot_id").read_text(encoding="ascii").strip() + ":" + fields[19]
        return sha256((platform.node() + ":" + str(pid) + ":" + value).encode()).hexdigest()
    except (OSError, ValueError, IndexError):
        return None


def instance_reference(runtime_root: Path) -> str:
    """实例根与主机共同限定本地管理样本，目录路径本身不出现在输出中。"""
    return sha256((platform.node() + "\0" + str(runtime_root.resolve())).encode()).hexdigest()


def configuration_digest(entries: tuple[ToolInstanceEntry, ...]) -> str:
    """只对脱敏的实际启用、绑定与资源投影求摘要，不读取凭据。"""
    return sha256(canonical_json_bytes([entry.document() for entry in entries])).hexdigest()


class ToolSnapshotPublisher:
    """串行发布最新诊断样本；组合根先排空发布任务，再关闭其借用的 I/O runner。"""

    def __init__(self, runtime_root: Path, software_identity: str, *, runner: BlockingIoRunnerPort) -> None:
        """保存实例身份与受管 runner；构造不访问文件或创建任务。"""
        self.root, self.software_identity = runtime_root, software_identity
        self._runner = runner
        self._projection: tuple[str, str, tuple[ToolInstanceEntry, ...]] = ("", "", ())
        self._pending: Callable[[], None] | None = None
        self._task: asyncio.Task[None] | None = None
        self._scheduling_failure: BaseException | None = None
        self._closed = False

    def publish(
        self,
        *,
        state: Literal["starting", "ready", "stopped", "failed"],
        definition_hash: str = "",
        software_definition_hash: str = "",
        entries: tuple[ToolInstanceEntry, ...] = (),
    ) -> None:
        """登记最新样本；终态保留完整装配，关闭或发布任务失败后不再重试。"""
        if self._closed or self._task is not None and self._task.done() and task_needs_observation(self._task):
            return
        if state == "ready":
            self._projection = (definition_hash, software_definition_hash, entries)
        definition_hash, software_definition_hash, entries = self._projection
        self._pending = partial(self._write, state=state, definition_hash=definition_hash,
                                software_definition_hash=software_definition_hash, entries=entries)
        if not task_needs_observation(self._task):
            try:
                self._task = create_boundary_task(self._publish_pending())
            except BaseException as error:
                self._closed, self._pending = True, None
                self._scheduling_failure = error
            else:
                self._task.add_done_callback(consume_detached_task_result)

    async def _publish_pending(self) -> None:
        """一个任务依次提交完整写入；等待期间的新样本只占一个待写位置。"""
        while self._pending is not None:
            operation, self._pending = self._pending, None
            await self._runner.run(operation)

    async def flush(self) -> None:
        """观察已登记样本；观察者取消不取消实际写入，也不消费未交付的失败。"""
        if self._scheduling_failure is not None:
            raise self._scheduling_failure
        task = self._task
        if task is not None:
            await asyncio.shield(task)

    async def aclose(self) -> None:
        """停止接收并等待真实排空；取消或写入失败均不让组合关闭栈提前释放 runner。"""
        self._closed = True
        if self._scheduling_failure is not None:
            raise self._scheduling_failure
        task = self._task
        if task is None:
            return
        try:
            await await_owned_task(task)
        except asyncio.CancelledError as cancellation:
            failure = None if task.cancelled() else task.exception()
            if failure is not None:
                raise BaseExceptionGroup("TOOL_SNAPSHOT_CLOSE_FAILED", [cancellation, failure]) from None
            raise
        finally:
            if task.done():
                self._pending = None

    def _write(
        self,
        *,
        state: Literal["starting", "ready", "stopped", "failed"],
        definition_hash: str = "",
        software_definition_hash: str = "",
        entries: tuple[ToolInstanceEntry, ...] = (),
    ) -> None:
        """在完整阻塞工作单元内原子写入样本；文件不可用时保留原文件。"""
        try:
            identity = process_identity(os.getpid())
            if identity is None:
                raise OSError("tool_snapshot_process_identity_unavailable")
            reference = instance_reference(self.root)
            snapshot = ToolInstanceSnapshot(
                software_identity=self.software_identity,
                instance_ref=reference,
                startup_ref=sha256((reference + identity).encode()).hexdigest(),
                process_id=os.getpid(),
                process_identity=identity,
                definition_hash=definition_hash,
                software_definition_hash=software_definition_hash,
                configuration_hash=configuration_digest(entries),
                sampled_at=datetime.now(UTC),
                state=state,
                tools=entries,
            )
            path = self.root / TOOL_SNAPSHOT_RELATIVE_PATH
            path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
            if path.parent.is_symlink() or path.parent.is_junction() or path.is_symlink():
                raise OSError("tool_snapshot_path_invalid")
            descriptor, temporary = tempfile.mkstemp(prefix=".tool-instance-", suffix=".json", dir=path.parent)
            try:
                with os.fdopen(descriptor, "w", encoding="utf-8", newline="\n") as output:
                    output.write(dumps_canonical_json(snapshot.document()))
                os.replace(temporary, path)
            finally:
                Path(temporary).unlink(missing_ok=True)
        except (OSError, ValueError):
            return


def read_tool_status(
    runtime_root: Path, *, software_definition_hash: str, software_identity: str | None = None
) -> ToolStatusDocument:
    """只读核验样本的实例、软件及存活进程身份；返回记录的更新时间，不重新探测资源。"""
    path = runtime_root / TOOL_SNAPSHOT_RELATIVE_PATH
    try:
        if path.parent.is_symlink() or path.parent.is_junction() or path.is_symlink():
            raise ValueError("invalid_snapshot_file")
        metadata = path.lstat()
        content = read_exact_regular_file_v1(
            path,
            owner_uid=metadata.st_uid,
            owner_gid=metadata.st_gid,
            mode=stat.S_IMODE(metadata.st_mode),
            maximum_bytes=2 * 1024 * 1024,
        )
        snapshot = ToolInstanceSnapshot.model_validate_json(content)
        expected_process = process_identity(snapshot.process_id)
        if (
            snapshot.sampled_at.utcoffset() is None
            or snapshot.sampled_at > datetime.now(UTC)
            or configuration_digest(snapshot.tools) != snapshot.configuration_hash
        ):
            reason = "snapshot_invalid"
        elif snapshot.instance_ref != instance_reference(runtime_root):
            reason = "instance_mismatch"
        elif snapshot.state != "ready":
            reason = "instance_not_ready"
        elif (
            expected_process is None
            or expected_process != snapshot.process_identity
            or snapshot.startup_ref != sha256((snapshot.instance_ref + expected_process).encode()).hexdigest()
        ):
            reason = "process_unverifiable"
        elif (
            snapshot.software_definition_hash != software_definition_hash
            or software_identity is not None
            and snapshot.software_identity != software_identity
        ):
            reason = "software_mismatch"
        else:
            return ToolStatusDocument(status="verified", reason=None, snapshot=snapshot)
        return ToolStatusDocument(status="unverifiable", reason=reason, snapshot=snapshot, exit_code=1)
    except FileNotFoundError:
        return ToolStatusDocument(status="unverifiable", reason="snapshot_missing", exit_code=1)
    except (OSError, ValueError):
        return ToolStatusDocument(status="unverifiable", reason="snapshot_invalid", exit_code=1)
