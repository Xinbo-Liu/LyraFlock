"""以固定内存上限并发排空外部进程的标准输出与标准错误。"""

from __future__ import annotations

import math
import os
import re
import signal
import stat
import subprocess
import sys
import threading
import time
from collections.abc import Callable, Mapping, Sequence
from contextlib import suppress
from dataclasses import dataclass, field
from enum import StrEnum
from pathlib import Path
from typing import IO, Final

from deploy.host_file_security import validate_root_exclusive_directory_chain
from scripts.operations.edge_security.runtime import resolve_host_control_executable

_READ_CHUNK_BYTES: Final[int] = 64 * 1024
_PROCESS_CLEANUP_TIMEOUT_SECONDS: Final[float] = 5.0
_HEARTBEAT_CALLBACK_SLOT: Final = threading.Lock()
_HEARTBEAT_THREAD_NAME: Final[str] = "lyraflock-bounded-process-heartbeat"
_PYTHON_EXECUTABLE_NAME: Final = re.compile(r"python(?:[0-9]+(?:\.[0-9]+)*)?(?:\.exe)?\Z", re.IGNORECASE)


class BoundedProcessExecutable(StrEnum):
    """部署控制面允许交给有界进程执行器的可执行原语。"""

    GIT = "git"
    DOCKER = "docker"
    IP = "ip"
    NSENTER = "nsenter"
    SYSTEMCTL = "systemctl"
    CURRENT_PYTHON = "current-python"


class RegisteredPythonExecutable(str):
    """由已校验的实例绑定取得的解释器路径；实际执行前再次检查宿主文件边界。"""


def _registered_python_path(executable: RegisteredPythonExecutable) -> str:
    """解析实际文件并复核别名和目标父链，拒绝非 root 可替换的执行文件。"""
    path = Path(executable)
    if not path.is_absolute():
        raise ValueError("registered_python_path_invalid")
    if _PYTHON_EXECUTABLE_NAME.fullmatch(path.name) is None:
        raise ValueError("registered_python_name_invalid")
    validate_root_exclusive_directory_chain(path.parent, set())
    resolved = path.resolve(strict=True)
    if _PYTHON_EXECUTABLE_NAME.fullmatch(resolved.name) is None:
        raise ValueError("registered_python_target_invalid")
    validate_root_exclusive_directory_chain(resolved.parent, set())
    metadata = resolved.stat()
    if (not stat.S_ISREG(metadata.st_mode) or not os.access(resolved, os.X_OK)
            or os.name == "posix" and (metadata.st_uid != 0 or metadata.st_mode & 0o022)):
        raise ValueError("registered_python_unprotected")
    return str(path)


def _registered_python_command(executable: RegisteredPythonExecutable, arguments: Sequence[str]) -> list[str]:
    """在唯一进程边界固定禁写字节码；隔离模式或清空环境不能重写解释器缓存。"""
    return [_registered_python_path(executable), "-B", *arguments]


class BoundedProcessTimeoutKind(StrEnum):
    """区分外部进程耗尽总时长与持续无输出两类终止原因。"""

    HARD = "hard"
    INACTIVITY = "inactivity"


@dataclass(frozen=True, slots=True)
class BoundedProcessProgress:
    """提供不含命令和输出内容、可由后台线程尽力投递的外部进程存活进度。"""

    elapsed_seconds: float
    idle_seconds: float


def _deliver_heartbeat(
    callback: Callable[[BoundedProcessProgress], None],
    progress: BoundedProcessProgress,
) -> None:
    """投递不含进程或输出引用的计时快照，隔离心跳回调的全部异常。

    所有退出路径均释放模块级投递槽；心跳仅供观测，不改变子进程结果。
    """

    try:
        callback(progress)
    except BaseException:
        # 心跳不是取消、授权或结果通道；worker 内的控制流异常也不得改变外部进程结论。
        return
    finally:
        _HEARTBEAT_CALLBACK_SLOT.release()


def _try_dispatch_heartbeat(
    callback: Callable[[BoundedProcessProgress], None],
    progress: BoundedProcessProgress,
) -> None:
    """非阻塞投递心跳，已有回调未返回时丢弃新快照。

    整个进程最多有一个执行中或阻塞的 daemon 回调；调用方不等待它，进程超时和清理由主流程负责。
    线程资源不可用时释放投递槽，只丢失此次心跳。
    """

    if not _HEARTBEAT_CALLBACK_SLOT.acquire(blocking=False):
        return
    try:
        worker = threading.Thread(
            target=_deliver_heartbeat,
            args=(callback, progress),
            name=_HEARTBEAT_THREAD_NAME,
            daemon=True,
        )
        worker.start()
    except RuntimeError:
        # 线程资源暂不可用时只丢失非权威心跳，不得终止或接管当前外部事务。
        _HEARTBEAT_CALLBACK_SLOT.release()


@dataclass(frozen=True, slots=True)
class BoundedProcessResult:
    """记录进程退出、有界输出及管道排空完整性。"""

    returncode: int
    stdout: bytes
    stderr: bytes
    stdout_truncated: bool
    stderr_truncated: bool
    timed_out: bool
    capture_complete: bool
    stdout_tail: bytes = b""
    stderr_tail: bytes = b""
    timeout_kind: BoundedProcessTimeoutKind | None = None


@dataclass(slots=True)
class _BoundedCapture:
    """保存单个管道的有界前缀、失败尾部及排空状态。"""

    maximum_bytes: int
    maximum_tail_bytes: int
    retained: bytearray = field(default_factory=bytearray)
    tail: bytearray = field(default_factory=bytearray)
    truncated: bool = False
    complete: bool = False

    def consume(self, chunk: bytes) -> None:
        """保留上限内的输出前缀及独立的尾部窗口，超出前缀预算时标记截断。"""

        remaining = self.maximum_bytes - len(self.retained)
        if remaining > 0:
            self.retained.extend(chunk[:remaining])
        if len(chunk) > remaining:
            self.truncated = True
        if self.maximum_tail_bytes > 0:
            if len(chunk) >= self.maximum_tail_bytes:
                self.tail[:] = chunk[-self.maximum_tail_bytes :]
            else:
                self.tail.extend(chunk)
                overflow = len(self.tail) - self.maximum_tail_bytes
                if overflow > 0:
                    del self.tail[:overflow]


@dataclass(slots=True)
class _ProcessActivity:
    """以 monotonic 时钟维护并发管道最近一次真实输出时间。"""

    last_activity_at: float
    lock: threading.Lock = field(default_factory=threading.Lock)

    def mark(self) -> None:
        """记录任一输出管道刚产生了新字节。"""

        with self.lock:
            self.last_activity_at = time.monotonic()

    def idle_seconds(self, now: float) -> float:
        """按同源单调时钟计算距最近输出的非负秒数。"""

        with self.lock:
            return max(0.0, now - self.last_activity_at)


def _drain_pipe(
    stream: IO[bytes],
    capture: _BoundedCapture,
    activity: _ProcessActivity,
) -> None:
    """持续排空一个二进制管道，更新有界输出和两管道共享的最近活动时刻。

    正常 EOF 标记完成；读取异常保留未完成状态。
    """

    try:
        while chunk := stream.read(_READ_CHUNK_BYTES):
            capture.consume(chunk)
            activity.mark()
        capture.complete = True
    except (OSError, ValueError):
        capture.complete = False


def _finish_pipe_threads(
    *,
    streams: Sequence[IO[bytes]],
    threads: Sequence[threading.Thread],
    deadline: float,
) -> bool:
    """在进程清理共用的单调时钟期限内等待 EOF，并关闭本进程持有的管道。

    只等待已经启动的排空线程；所有管道关闭且全部线程按期结束时返回 True。
    """

    for thread in threads:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            break
        thread.join(remaining)
    streams_closed = True
    for stream in streams:
        try:
            stream.close()
        except (OSError, ValueError):
            streams_closed = False
    for thread in threads:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            break
        thread.join(remaining)
    return streams_closed and all(not thread.is_alive() for thread in threads)


def _terminate_and_reap_process(
    process: subprocess.Popen[bytes],
    *,
    deadline: float,
) -> int:
    """终止本次 POSIX 进程组并回收直属进程；其他平台只终止并回收直属进程。

    组长退出不代表继承输出管道的同组后代已退出。终止、直属进程 wait 与管道收口共用
    同一单调时钟期限；终止失败或回收超时抛出 OSError。
    """

    if os.name == "posix":
        with suppress(ProcessLookupError):
            os.killpg(process.pid, signal.SIGKILL)
    elif process.poll() is None:
        process.kill()
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise OSError("外部进程强制终止未在清理预算内闭合")
    try:
        return process.wait(timeout=remaining)
    except subprocess.TimeoutExpired as exc:
        raise OSError("外部进程强制终止未在清理预算内闭合") from exc


def run_bounded_process(
    executable: BoundedProcessExecutable | RegisteredPythonExecutable,
    arguments: Sequence[str],
    *,
    cwd: Path | None,
    env: Mapping[str, str] | None,
    timeout_seconds: float,
    maximum_stdout_bytes: int,
    maximum_stderr_bytes: int,
    inactivity_timeout_seconds: float | None = None,
    failure_tail_bytes: int = 0,
    heartbeat_interval_seconds: float | None = None,
    heartbeat_callback: Callable[[BoundedProcessProgress], None] | None = None,
) -> BoundedProcessResult:
    """无 shell 启动登记进程，并发排空输出，返回退出码及有界采集、截断和超时状态。

    ``arguments`` 不含可执行文件。宿主原语须使用策略环境，已登记解释器须使用隔离环境；
    只有 ``CURRENT_PYTHON`` 可继承当前环境。两个输出流分别保留字节上限内的前缀，以及
    ``failure_tail_bytes`` 指定的独立尾部窗口。

    总时长及可选的持续无输出时限均为有限正数，终止与管道收口共用固定清理预算。
    心跳间隔和回调须同时提供；daemon 回调忙时丢弃快照，阻塞或异常不改变进程结果。

    参数非法抛出 ValueError；启动、终止或回收失败抛出 OSError；宿主环境或可执行文件
    不受信时保留 EdgeSecurityError。已有执行异常或取消时，原异常继续传播，终止或回收的
    OSError 作为其原因保留。
    """

    if (
        not math.isfinite(timeout_seconds)
        or timeout_seconds <= 0
        or any(not isinstance(item, str) or "\x00" in item for item in arguments)
        or (
            executable is not BoundedProcessExecutable.CURRENT_PYTHON
            and env is None
        )
        or type(maximum_stdout_bytes) is not int
        or maximum_stdout_bytes < 0
        or type(maximum_stderr_bytes) is not int
        or maximum_stderr_bytes < 0
        or (
            inactivity_timeout_seconds is not None
            and (
                not math.isfinite(inactivity_timeout_seconds)
                or inactivity_timeout_seconds <= 0
            )
        )
        or type(failure_tail_bytes) is not int
        or failure_tail_bytes < 0
        or ((heartbeat_interval_seconds is None) != (heartbeat_callback is None))
        or (
            heartbeat_interval_seconds is not None
            and (
                not math.isfinite(heartbeat_interval_seconds)
                or heartbeat_interval_seconds <= 0
            )
        )
    ):
        raise ValueError("有界进程参数非法")
    if isinstance(executable, RegisteredPythonExecutable):
        command = _registered_python_command(executable, arguments)
    elif executable is BoundedProcessExecutable.CURRENT_PYTHON:
        command = [sys.executable, "-B", *arguments]
    else:
        if env is None:
            raise AssertionError("宿主原语缺少策略控制环境")
        if not isinstance(executable, BoundedProcessExecutable):
            raise ValueError("有界进程可执行原语未登记")
        # 用闭合原语选择明确宿主命令，静态出站审计也能复核每个真实执行身份。
        match executable:
            case BoundedProcessExecutable.GIT:
                resolved_executable = resolve_host_control_executable(env, "git")
            case BoundedProcessExecutable.DOCKER:
                resolved_executable = resolve_host_control_executable(env, "docker")
            case BoundedProcessExecutable.IP:
                resolved_executable = resolve_host_control_executable(env, "ip")
            case BoundedProcessExecutable.NSENTER:
                resolved_executable = resolve_host_control_executable(env, "nsenter")
                ip_arguments = tuple(arguments[3:])
                if (len(arguments) < 4 or not arguments[0].startswith("--net=/")
                        or ".." in Path(arguments[0][6:]).parts or tuple(arguments[1:3]) != ("--", "ip")
                        or not (ip_arguments in (("-j", "-4", "route", "show", "table", "main"),
                                                 ("-j", "-4", "rule", "show"))
                            or len(ip_arguments) == 5 and ip_arguments[:4] == ("-j", "link", "show", "dev")
                            and re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,14}", ip_arguments[4]))):
                    raise ValueError("网络命名空间只接受受信 ip 的只读查询")
                arguments = (*arguments[:2], resolve_host_control_executable(env, "ip").as_posix(), *ip_arguments)
            case BoundedProcessExecutable.SYSTEMCTL:
                resolved_executable = resolve_host_control_executable(env, "systemctl")
            case _:
                raise ValueError("有界进程可执行原语未登记")
        command = [resolved_executable.as_posix(), *arguments]
    process_environment = dict(env) if env is not None else None
    if executable is BoundedProcessExecutable.GIT:
        if process_environment is None:
            raise AssertionError("Git 原语缺少宿主策略环境")
        # 源码身份只消费原始对象及本次检出；禁用全局配置与可能漏报改动的 fsmonitor。
        process_environment.update(
            GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL=os.devnull, GIT_NO_REPLACE_OBJECTS="1",
            GIT_CONFIG_COUNT="1", GIT_CONFIG_KEY_0="core.fsmonitor", GIT_CONFIG_VALUE_0="false",
        )
    process = subprocess.Popen(
        command,
        cwd=str(cwd) if cwd is not None else None,
        env=process_environment,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        shell=False,
        text=False,
        bufsize=0,
        start_new_session=os.name == "posix",
    )
    if process.stdout is None or process.stderr is None:
        _terminate_and_reap_process(
            process,
            deadline=time.monotonic() + _PROCESS_CLEANUP_TIMEOUT_SECONDS,
        )
        raise OSError("外部进程管道未建立")
    streams = (process.stdout, process.stderr)
    started_threads: list[threading.Thread] = []
    timeout_kind: BoundedProcessTimeoutKind | None = None
    cleanup_deadline: float | None = None
    termination_attempted = False
    try:
        try:
            # Popen 已提交进程所有权；采集准备或 worker 启动失败均进入同一有界清理边界。
            started_at = time.monotonic()
            activity = _ProcessActivity(last_activity_at=started_at)
            stdout_capture = _BoundedCapture(maximum_stdout_bytes, failure_tail_bytes)
            stderr_capture = _BoundedCapture(maximum_stderr_bytes, failure_tail_bytes)
            captures = (stdout_capture, stderr_capture)
            threads = tuple(
                threading.Thread(
                    target=_drain_pipe,
                    args=(stream, capture, activity),
                    daemon=True,
                )
                for stream, capture in zip(streams, captures, strict=True)
            )
            heartbeat_interval = heartbeat_interval_seconds
            next_heartbeat_at = (
                started_at + heartbeat_interval if heartbeat_interval is not None else None
            )
            for thread in threads:
                thread.start()
                started_threads.append(thread)
            while True:
                now = time.monotonic()
                elapsed = now - started_at
                if elapsed >= timeout_seconds:
                    timeout_kind = BoundedProcessTimeoutKind.HARD
                    break
                pending_output = None
                if process.returncode is not None:
                    pending_output = next((thread for thread in started_threads if thread.is_alive()), None)
                    if pending_output is None:
                        returncode = process.returncode
                        break
                idle = activity.idle_seconds(now)
                if (
                    inactivity_timeout_seconds is not None
                    and idle >= inactivity_timeout_seconds
                ):
                    timeout_kind = BoundedProcessTimeoutKind.INACTIVITY
                    break
                if (
                    next_heartbeat_at is not None
                    and heartbeat_callback is not None
                    and now >= next_heartbeat_at
                ):
                    _try_dispatch_heartbeat(
                        heartbeat_callback,
                        BoundedProcessProgress(
                            elapsed_seconds=elapsed,
                            idle_seconds=idle,
                        )
                    )
                    if heartbeat_interval is None:
                        raise AssertionError("心跳回调缺少登记间隔")
                    next_heartbeat_at = now + heartbeat_interval
                waits = [timeout_seconds - elapsed]
                if inactivity_timeout_seconds is not None:
                    waits.append(inactivity_timeout_seconds - idle)
                if next_heartbeat_at is not None:
                    waits.append(next_heartbeat_at - now)
                wait_timeout = max(0.01, min(waits))
                if pending_output is not None:
                    pending_output.join(wait_timeout)
                    continue
                try:
                    returncode = process.wait(timeout=wait_timeout)
                except subprocess.TimeoutExpired:
                    continue
            if timeout_kind is not None:
                # 运行期限只决定何时强杀；从该提交点起，wait 与管道收口不得各自重开宽限期。
                cleanup_deadline = time.monotonic() + _PROCESS_CLEANUP_TIMEOUT_SECONDS
                termination_attempted = True
                returncode = _terminate_and_reap_process(
                    process,
                    deadline=cleanup_deadline,
                )
        except BaseException as error:
            if not termination_attempted:
                cleanup_deadline = time.monotonic() + _PROCESS_CLEANUP_TIMEOUT_SECONDS
                try:
                    _terminate_and_reap_process(
                        process,
                        deadline=cleanup_deadline,
                    )
                except OSError as cleanup_error:
                    raise error from cleanup_error
            raise
    finally:
        if cleanup_deadline is None:
            cleanup_deadline = time.monotonic() + _PROCESS_CLEANUP_TIMEOUT_SECONDS
        threads_finished = _finish_pipe_threads(
            streams=streams,
            threads=started_threads,
            deadline=cleanup_deadline,
        )

    return BoundedProcessResult(
        returncode=returncode,
        stdout=bytes(stdout_capture.retained),
        stderr=bytes(stderr_capture.retained),
        stdout_truncated=stdout_capture.truncated,
        stderr_truncated=stderr_capture.truncated,
        timed_out=timeout_kind is not None,
        capture_complete=(
            threads_finished
            and stdout_capture.complete
            and stderr_capture.complete
        ),
        stdout_tail=bytes(stdout_capture.tail),
        stderr_tail=bytes(stderr_capture.tail),
        timeout_kind=timeout_kind,
    )


__all__ = [
    "BoundedProcessExecutable",
    "BoundedProcessProgress",
    "BoundedProcessResult",
    "BoundedProcessTimeoutKind",
    "RegisteredPythonExecutable",
    "run_bounded_process",
]
