"""验证部署外部进程边界在异常输出和超时下仍保持有界。"""

from __future__ import annotations

import io
import json
import os
import subprocess
import sys
import threading
import time
from collections.abc import Sequence
from pathlib import Path
from types import SimpleNamespace
from typing import cast
from unittest.mock import Mock

import pytest

import deploy.control_plane.local_io as control
from deploy import bounded_subprocess as bounded
from deploy.bounded_subprocess import (
    BoundedProcessExecutable,
    BoundedProcessProgress,
    BoundedProcessResult,
    BoundedProcessTimeoutKind,
    RegisteredPythonExecutable,
    run_bounded_process,
)
from deploy.control_plane.contracts import (
    CommandExecutionPolicy,
    DeploymentControlError,
)
from deploy.control_plane.local_io import SubprocessCommandRunner
from scripts.operations.edge_security.runtime import EdgeSecurityError
from tests.unit.deployment.support import TEST_CONTROL_ENVIRONMENT, diagnostic_code


def test_bounded_process_drains_both_pipes_and_only_retains_prefix(
    tmp_path: Path,
) -> None:
    """两个管道都超过上限时不得死锁，也不得在内存中保留越界内容。"""

    result = run_bounded_process(
        BoundedProcessExecutable.CURRENT_PYTHON,
        (
            "-S",
            "-c",
            (
                "import sys; assert sys.flags.no_site; "
                "sys.stdout.buffer.write(b'o' * 1048576); sys.stderr.buffer.write(b'e' * 1048576)"
            ),
        ),
        cwd=tmp_path,
        env=None,
        timeout_seconds=10.0,
        maximum_stdout_bytes=257,
        maximum_stderr_bytes=193,
    )

    assert result.returncode == 0
    assert result.stdout == b"o" * 257
    assert result.stderr == b"e" * 193
    assert result.stdout_truncated is True
    assert result.stderr_truncated is True
    assert result.timed_out is False
    assert result.capture_complete is True


def test_bounded_process_resolves_host_primitive_inside_launch_boundary(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """最终 Popen 边界解析宿主原语，并固定 Git 不读取系统及用户全局配置。"""

    resolver = Mock(return_value=Path(sys.executable))
    monkeypatch.setattr(bounded, "resolve_host_control_executable", resolver, raising=False)

    result = run_bounded_process(
        BoundedProcessExecutable.GIT,
        ("-B", "-S", "-c", "import os,sys; assert sys.flags.no_site; "
         "assert os.environ['GIT_CONFIG_NOSYSTEM'] == '1'; "
         "assert os.environ['GIT_CONFIG_GLOBAL'] == os.devnull; print('resolved')"),
        cwd=tmp_path,
        env=TEST_CONTROL_ENVIRONMENT,
        timeout_seconds=10.0,
        maximum_stdout_bytes=64,
        maximum_stderr_bytes=64,
    )

    assert result.returncode == 0
    assert result.stdout.strip() == b"resolved"
    resolver.assert_called_once_with(TEST_CONTROL_ENVIRONMENT, "git")


def test_namespace_query_uses_actual_runner_and_trusted_host_ip(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    """生产 runner 经真实子进程传递 netns 参数，子命令使用宿主受信绝对路径。"""
    executable = tmp_path / "nsenter"
    trusted_ip = tmp_path / "trusted bin" / "ip"
    resolver = Mock(side_effect=lambda _environment, name: {"nsenter": executable, "ip": trusted_ip}[name])
    monkeypatch.setattr(bounded, "resolve_host_control_executable", resolver)
    # 用当前解释器回显最终实参，在 Windows 与 Linux 上均可验证包含空格的路径。
    popen = subprocess.Popen
    probe = (sys.executable, "-IB", "-c", "import json,sys; print(json.dumps(sys.argv[1:]))")
    launch = Mock(side_effect=lambda argv, **options: popen((*probe, *argv[1:]), **options))
    monkeypatch.setattr(subprocess, "Popen", launch)
    runner = SubprocessCommandRunner(control_environment=TEST_CONTROL_ENVIRONMENT)
    arguments = ("nsenter", "--net=/run/docker/netns/aaaaaaaaaaaa", "--", "ip",
                 "-j", "-4", "route", "show", "table", "main")

    result = runner.run(arguments, check=False)

    assert result.returncode == 0 and not result.stderr
    assert launch.call_args.args[0][0] == executable.as_posix()
    assert json.loads(result.stdout) == [*arguments[1:3], trusted_ip.as_posix(), *arguments[4:]]
    assert [call.args[1] for call in resolver.call_args_list] == ["nsenter", "ip"]


@pytest.mark.parametrize("arguments", [
    ("--net=/run/docker/netns/aaaaaaaaaaaa", "--mount", "--", "ip", "-j", "-4", "rule", "show"),
    ("--net=/run/docker/netns/aaaaaaaaaaaa", "--", "sh", "-c", "ip -j -4 rule show"),
    ("--net=/run/docker/netns/aaaaaaaaaaaa", "--", "ip", "link", "set", "dev", "eth0", "mtu", "1480"),
    ("--net=/run/docker/netns/../aaaaaaaaaaaa", "--", "ip", "-j", "-4", "rule", "show"),
])
def test_namespace_query_rejects_mount_shell_or_mutation_before_launch(
    monkeypatch: pytest.MonkeyPatch, arguments: tuple[str, ...],
) -> None:
    """nsenter 原语不扩展 mount、shell 或写操作，非法参数在创建进程前拒绝。"""
    monkeypatch.setattr(bounded, "resolve_host_control_executable", Mock(return_value=Path("/trusted/bin/nsenter")))
    process_launch = Mock()
    monkeypatch.setattr("deploy.bounded_subprocess.subprocess.Popen", process_launch)
    runner = SubprocessCommandRunner(control_environment=TEST_CONTROL_ENVIRONMENT)
    with pytest.raises(ValueError, match="网络命名空间只接受"):
        runner.run(("nsenter", *arguments), check=False)
    process_launch.assert_not_called()


def test_registered_python_executes_directly_and_rejects_relative_path(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """已登记路径的解释器实际执行；相对路径和错误名称仍经真实入口拒绝。"""
    def execute(executable: RegisteredPythonExecutable, arguments: tuple[str, ...]) -> BoundedProcessResult:
        return run_bounded_process(executable, arguments, cwd=tmp_path, env=control.isolated_host_python_environment(),
                                   timeout_seconds=10.0, maximum_stdout_bytes=64, maximum_stderr_bytes=64)

    with monkeypatch.context() as registered:
        registered.setattr(bounded, "_registered_python_path", lambda executable: str(executable))
        result = execute(RegisteredPythonExecutable(sys.executable), ("-I", "-c", "print('registered')"))
    assert result.returncode == 0 and result.stdout.strip() == b"registered"
    with pytest.raises(ValueError, match="registered_python_path_invalid"):
        execute(RegisteredPythonExecutable("python"), ("-V",))
    with pytest.raises(ValueError, match="registered_python_name_invalid"):
        execute(RegisteredPythonExecutable(str(Path(sys.executable).parent / "curl")), ())


@pytest.mark.parametrize("registered", (False, True))
@pytest.mark.parametrize("isolation", ((), ("-I",), ("-E",)))
def test_python_boundary_forbids_bytecode_with_isolated_or_cleared_environment(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, registered: bool, isolation: tuple[str, ...],
) -> None:
    """真实子进程在隔离或清空环境时也禁写；回归时缓存只能落在测试私有前缀内。"""
    module_root, cache = tmp_path / "modules", tmp_path / "bytecode"
    module_root.mkdir()
    (module_root / "probe.py").write_text("value = 73\n", encoding="utf-8")
    executable = (RegisteredPythonExecutable(sys.executable) if registered
                  else BoundedProcessExecutable.CURRENT_PYTHON)
    if registered:
        monkeypatch.setattr(bounded, "_registered_python_path", lambda _value: sys.executable)
    result = run_bounded_process(
        executable,
        (*isolation, "-X", "pycache_prefix=" + str(cache), "-c",
         "import sys; sys.path.insert(0, sys.argv[1]); import probe; "
         "assert probe.value == 73; print(sys.flags.dont_write_bytecode)", str(module_root)),
        cwd=tmp_path, env=control.isolated_host_python_environment(), timeout_seconds=10,
        maximum_stdout_bytes=64, maximum_stderr_bytes=256,
    )
    assert result.returncode == 0 and result.stdout.strip() == b"1", result.stderr
    assert not cache.exists()
    assert not (module_root / "__pycache__").exists()


def test_bounded_process_rejects_untrusted_host_before_popen(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """宿主解析失败必须在最终进程创建前原样失败关闭。"""

    process_launch = Mock()
    monkeypatch.setattr(
        bounded,
        "resolve_host_control_executable",
        Mock(side_effect=EdgeSecurityError("untrusted")),
        raising=False,
    )
    monkeypatch.setattr("deploy.bounded_subprocess.subprocess.Popen", process_launch)

    with pytest.raises(EdgeSecurityError):
        run_bounded_process(
            BoundedProcessExecutable.DOCKER,
            ("version",),
            cwd=None,
            env=TEST_CONTROL_ENVIRONMENT,
            timeout_seconds=10.0,
            maximum_stdout_bytes=64,
            maximum_stderr_bytes=64,
        )

    process_launch.assert_not_called()


def test_failure_summary_replaces_oversized_source_line_without_copying_it() -> None:
    """失败证据不保留异常大单行的任何原始片段，后续安全行仍可诊断。"""

    oversized = "sensitive-prefix-" + "x" * (1024 * 1024)
    summary, truncated = control._external_failure_summary(
        f"before\n{oversized}\nafter",
        "second-stream",
    )

    assert summary == (
        "before",
        "[REDACTED_OVERSIZED_LINE]",
        "after",
        "second-stream",
    )
    assert truncated is True
    assert "sensitive-prefix" not in repr(summary)


@pytest.mark.parametrize(
    ("timeout_seconds", "maximum_stdout_bytes", "maximum_stderr_bytes"),
    (
        (0.0, 1, 1),
        (float("inf"), 1, 1),
        (1.0, -1, 1),
        (1.0, 1, -1),
    ),
)
def test_bounded_process_rejects_invalid_resource_limits(
    timeout_seconds: float,
    maximum_stdout_bytes: int,
    maximum_stderr_bytes: int,
) -> None:
    """非法时间或容量上限必须在启动任何外部进程前失败。"""

    with pytest.raises(ValueError):
        run_bounded_process(
            BoundedProcessExecutable.CURRENT_PYTHON,
            ("-c", "pass"),
            cwd=None,
            env=None,
            timeout_seconds=timeout_seconds,
            maximum_stdout_bytes=maximum_stdout_bytes,
            maximum_stderr_bytes=maximum_stderr_bytes,
        )


@pytest.mark.parametrize(
    ("script", "hard_timeout", "inactivity_timeout", "expected_kind", "expected_stdout"),
    (
        (
            "import sys,time; sys.stdout.write('ready'); sys.stdout.flush(); time.sleep(10)",
            0.35,
            None,
            BoundedProcessTimeoutKind.HARD,
            b"ready",
        ),
        (
            "import time; time.sleep(10)",
            1.0,
            0.3,
            BoundedProcessTimeoutKind.INACTIVITY,
            b"",
        ),
        (
            ("import sys,time\n" "while True:\n" " print('active', flush=True)\n" " time.sleep(0.05)\n"),
            0.5,
            0.3,
            BoundedProcessTimeoutKind.HARD,
            None,
        ),
    ),
)
def test_bounded_process_distinguishes_inactivity_and_hard_timeout(
    tmp_path: Path,
    script: str,
    hard_timeout: float,
    inactivity_timeout: float | None,
    expected_kind: BoundedProcessTimeoutKind,
    expected_stdout: bytes | None,
) -> None:
    """终止进程、保留前缀并区分无输出与总时长上限。

    子进程关闭 ``site`` 自动加载，避免被本测试故意强杀时留下半写入的父进程覆盖率数据库；
    被测行为只依赖 Python 标准库，不依赖站点包初始化。
    """

    result = run_bounded_process(
        BoundedProcessExecutable.CURRENT_PYTHON,
        ("-S", "-c", script),
        cwd=tmp_path,
        env=None,
        timeout_seconds=hard_timeout,
        inactivity_timeout_seconds=inactivity_timeout,
        maximum_stdout_bytes=1024,
        maximum_stderr_bytes=1024,
    )

    assert result.timed_out is True
    assert result.timeout_kind is expected_kind
    assert result.capture_complete is True
    if expected_stdout is not None:
        assert result.stdout == expected_stdout


def test_bounded_process_terminates_group_after_leader_exits(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """组长已退出但继承的管道仍开放时，原运行期限仍须终止所属组并排空管道。"""

    pipes = (os.pipe(), os.pipe())
    readers = tuple(os.fdopen(reader, "rb", buffering=0) for reader, _ in pipes)
    writers = tuple(os.fdopen(writer, "wb", buffering=0) for _, writer in pipes)
    process = Mock(pid=1234567, returncode=0, stdout=readers[0], stderr=readers[1])
    process.poll.return_value = process.wait.return_value = 0
    launched = Mock(return_value=process)
    # 保留真实管道与排空线程，只控制已退出组长的 wait 和组终止后的写端关闭。
    def terminate_group(*_args: object) -> None:
        for writer in writers:
            writer.close()

    killed = Mock(side_effect=terminate_group)
    monkeypatch.setattr(subprocess, "Popen", launched)
    monkeypatch.setattr(bounded, "os", SimpleNamespace(name="posix", killpg=killed))
    monkeypatch.setattr(bounded, "signal", SimpleNamespace(SIGKILL=9))
    existing_threads = set(threading.enumerate())
    try:
        result = run_bounded_process(
            BoundedProcessExecutable.CURRENT_PYTHON, ("-c", "pass"),
            cwd=None, env=None, timeout_seconds=0.01,
            maximum_stdout_bytes=16, maximum_stderr_bytes=16,
        )
    finally:
        for writer in writers:
            writer.close()
        for thread in set(threading.enumerate()) - existing_threads:
            thread.join(1)
        for reader in readers:
            reader.close()
    assert result.returncode == 0
    assert result.timed_out is True
    assert result.timeout_kind is BoundedProcessTimeoutKind.HARD
    assert result.capture_complete is True
    killed.assert_called_once_with(process.pid, 9)
    assert launched.call_args.kwargs["start_new_session"] is True


def test_forced_process_reap_never_uses_unbounded_wait(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """kill 后仍不退出的进程只能消费共享清理预算，不得退回无期限 wait。"""

    wait_timeouts: list[float | None] = []

    class NeverReapedProcess:
        """模拟收到 kill 后仍无法在清理预算内形成退出观察的直属进程。"""

        pid = 1234567
        stdout = io.BytesIO()
        stderr = io.BytesIO()
        returncode = None
        killed = False

        def poll(self) -> None:
            return None

        def kill(self) -> None:
            self.killed = True

        def wait(self, timeout: float | None = None) -> int:
            wait_timeouts.append(timeout)
            if timeout is None:
                raise AssertionError("强制终止后不得调用无期限 wait")
            if not self.killed:
                time.sleep(min(timeout, 0.002))
            raise subprocess.TimeoutExpired("synthetic-never-reaped", timeout)

    fake_process = NeverReapedProcess()
    # 故障注入替身：用最小协议进程精确模拟 kill 后仍无法回收。
    process = cast(subprocess.Popen[bytes], fake_process)
    monkeypatch.setattr(subprocess, "Popen", Mock(return_value=process))
    if os.name == "posix":
        monkeypatch.setattr(os, "killpg", lambda *_args: fake_process.kill())

    with pytest.raises(OSError, match="未在清理预算内闭合"):
        run_bounded_process(
            BoundedProcessExecutable.CURRENT_PYTHON,
            ("-c", "pass"),
            cwd=None,
            env=None,
            timeout_seconds=0.001,
            maximum_stdout_bytes=16,
            maximum_stderr_bytes=16,
        )

    assert fake_process.killed is True
    assert wait_timeouts
    assert all(timeout is not None and 0 < timeout <= 5.0 for timeout in wait_timeouts)


def test_pipe_drain_threads_share_the_process_cleanup_deadline(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """多个阻塞排空线程只能顺序消费同一清理 deadline，不能各自重开宽限期。"""

    clock = [100.0]
    join_timeouts: list[float | None] = []

    class NeverFinishedThread:
        """模拟 join 消费全部剩余预算后仍未结束的排空线程。"""

        def join(self, timeout: float | None = None) -> None:
            join_timeouts.append(timeout)
            if timeout is not None:
                clock[0] += timeout

        def is_alive(self) -> bool:
            return True

    streams = (io.BytesIO(), io.BytesIO())
    threads = (
        # 故障注入替身：用可控 join 时钟证明多线程共享同一截止时间。
        cast(threading.Thread, NeverFinishedThread()),
        # 故障注入替身：第二个同构替身不得获得独立的清理预算。
        cast(threading.Thread, NeverFinishedThread()),
    )
    monkeypatch.setattr(time, "monotonic", lambda: clock[0])

    complete = bounded._finish_pipe_threads(
        streams=streams,
        threads=threads,
        deadline=102.0,
    )

    assert complete is False
    assert join_timeouts == [2.0]
    assert all(stream.closed for stream in streams)


@pytest.mark.parametrize("failed_stream", (0, 1))
def test_pipe_cleanup_attempts_both_streams_when_close_fails(failed_stream: int) -> None:
    """一条管道关闭失败仍尝试另一条，并且不能报告完整采集。"""
    closed: list[int] = []

    class Stream(io.BytesIO):
        def close(self) -> None:
            index = streams.index(self)
            closed.append(index)
            super().close()
            if index == failed_stream:
                raise OSError("synthetic close failure")

    streams = (Stream(), Stream())
    assert bounded._finish_pipe_threads(streams=streams, threads=(), deadline=time.monotonic() + 1) is False
    assert closed == [0, 1]
    assert all(stream.closed for stream in streams)


@pytest.mark.parametrize(("failed_start", "cleanup_failure"), (
    pytest.param(None, None, id="construction-cancel"),
    pytest.param(1, None, id="first-start"),
    pytest.param(2, None, id="second-start"),
    pytest.param(None, "kill", id="cancel-kill-failure"),
    pytest.param(None, "reap", id="cancel-reap-failure"),
))
def test_drain_thread_setup_failure_reaps_process_and_started_workers(
    monkeypatch: pytest.MonkeyPatch,
    failed_start: int | None,
    cleanup_failure: str | None,
) -> None:
    """采集准备失败保留原异常及清理失败原因，并关闭管道与已启动线程。"""

    wait_timeouts: list[float | None] = []
    started_threads: list[threading.Thread] = []
    cleanup_error = OSError("synthetic process cleanup failure")

    class DrainStartFailureProcess:
        """提供可确认 kill/reap 与管道关闭的最小直属进程替身。"""

        pid = 1234567
        stdout = io.BytesIO()
        stderr = io.BytesIO()
        returncode = None
        killed = False
        kill_calls = 0

        def poll(self) -> int | None:
            return -9 if self.killed else None

        def kill(self) -> None:
            self.kill_calls += 1
            if cleanup_failure == "kill":
                raise cleanup_error
            self.killed = True
            self.returncode = -9

        def wait(self, timeout: float | None = None) -> int:
            wait_timeouts.append(timeout)
            if timeout is None:
                raise AssertionError("drain 启动失败后不得无期限等待 child")
            if not self.killed:
                raise subprocess.TimeoutExpired("synthetic-drain-start-failure", timeout)
            if cleanup_failure == "reap":
                raise cleanup_error
            return -9

    fake_process = DrainStartFailureProcess()
    if failed_start is None:
        class CloseFailureStream(io.BytesIO):
            def close(self) -> None:
                super().close()
                raise OSError("synthetic close failure during cancellation")

        fake_process.stdout = CloseFailureStream()
    # 故障注入替身：用最小协议进程精确观察 worker 启动失败后的 kill/reap。
    process = cast(subprocess.Popen[bytes], fake_process)
    original_start = threading.Thread.start
    start_calls = 0
    failure = KeyboardInterrupt() if failed_start is None else RuntimeError(f"synthetic drain start {failed_start}")

    def fail_selected_start(thread: threading.Thread) -> None:
        """只在选定序号抛错，其余 worker 使用真实 Thread 启动协议。"""

        nonlocal start_calls
        start_calls += 1
        if start_calls == failed_start:
            raise failure
        original_start(thread)
        started_threads.append(thread)

    monkeypatch.setattr(subprocess, "Popen", Mock(return_value=process))
    if os.name == "posix":
        monkeypatch.setattr(os, "killpg", lambda *_args: fake_process.kill())
    if failed_start is None:
        monkeypatch.setattr(threading, "Thread", Mock(side_effect=failure))
    else:
        monkeypatch.setattr(threading.Thread, "start", fail_selected_start)

    with pytest.raises(type(failure)) as captured:
        run_bounded_process(
            BoundedProcessExecutable.CURRENT_PYTHON,
            ("-c", "pass"),
            cwd=None,
            env=None,
            timeout_seconds=1.0,
            maximum_stdout_bytes=16,
            maximum_stderr_bytes=16,
        )

    assert captured.value is failure
    if cleanup_failure is not None:
        assert captured.value.__cause__ is cleanup_error
    assert fake_process.kill_calls == 1
    assert fake_process.killed is (cleanup_failure != "kill")
    assert bool(wait_timeouts) is (cleanup_failure != "kill")
    assert all(
        timeout is not None and 0 < timeout <= bounded._PROCESS_CLEANUP_TIMEOUT_SECONDS
        for timeout in wait_timeouts
    )
    assert fake_process.stdout.closed is True
    assert fake_process.stderr.closed is True
    assert len(started_threads) == (0 if failed_start is None else failed_start - 1)
    assert all(thread.is_alive() is False for thread in started_threads)


def test_heartbeat_recovers_after_callback_failure_without_changing_process_result(tmp_path: Path) -> None:
    """报告首个心跳失败后仍能收到计时快照，子进程正常退出并排空输出。"""

    progress: list[BoundedProcessProgress] = []

    def record_progress(item: BoundedProcessProgress) -> None:
        progress.append(item)
        if len(progress) == 1:
            raise RuntimeError("synthetic reporter failure")
        if len(progress) == 2:
            (tmp_path / "reported").touch()

    result = run_bounded_process(
        BoundedProcessExecutable.CURRENT_PYTHON,
        ("-S", "-c", "import os, sys, time\nassert sys.flags.no_site\n"
         "while not os.path.exists('reported'):\n    time.sleep(0.01)"),
        cwd=tmp_path,
        env=None,
        timeout_seconds=2.0,
        maximum_stdout_bytes=16,
        maximum_stderr_bytes=16,
        heartbeat_interval_seconds=0.05,
        heartbeat_callback=record_progress,
    )

    assert result.returncode == 0
    assert result.timed_out is False and result.capture_complete is True
    assert bounded._HEARTBEAT_CALLBACK_SLOT.acquire(timeout=2.0)
    bounded._HEARTBEAT_CALLBACK_SLOT.release()
    assert len(progress) >= 2
    assert all(item.elapsed_seconds >= item.idle_seconds >= 0 for item in progress)


@pytest.mark.parametrize(
    ("hard_timeout", "inactivity_timeout", "expected_kind"),
    (
        (0.15, None, BoundedProcessTimeoutKind.HARD),
        (3.0, 0.15, BoundedProcessTimeoutKind.INACTIVITY),
    ),
)
def test_blocking_heartbeat_cannot_take_over_process_timeout(
    tmp_path: Path,
    hard_timeout: float,
    inactivity_timeout: float | None,
    expected_kind: BoundedProcessTimeoutKind,
) -> None:
    """阻塞观测出口时 supervisor 仍须按 hard/inactivity 期限杀进程并完整收口管道。"""

    callback_entered = threading.Event()
    callback_release = threading.Event()
    execution_finished = threading.Event()
    callback_threads: list[int] = []
    supervisor_threads: list[int] = []
    callback_calls: list[None] = []
    results: list[BoundedProcessResult] = []
    failures: list[BaseException] = []

    def blocking_heartbeat(_progress: BoundedProcessProgress) -> None:
        callback_threads.append(threading.get_ident())
        callback_calls.append(None)
        callback_entered.set()
        callback_release.wait(5.0)

    def execute() -> None:
        supervisor_threads.append(threading.get_ident())
        try:
            results.append(
                run_bounded_process(
                    BoundedProcessExecutable.CURRENT_PYTHON,
                    ("-S", "-c", "import time; time.sleep(10)"),
                    cwd=tmp_path,
                    env=None,
                    timeout_seconds=hard_timeout,
                    inactivity_timeout_seconds=inactivity_timeout,
                    maximum_stdout_bytes=16,
                    maximum_stderr_bytes=16,
                    heartbeat_interval_seconds=0.02,
                    heartbeat_callback=blocking_heartbeat,
                )
            )
        except BaseException as exc:
            failures.append(exc)
        finally:
            execution_finished.set()

    supervisor = threading.Thread(target=execute, daemon=True)
    supervisor.start()
    completed_while_callback_blocked = False
    try:
        assert callback_entered.wait(2.0)
        completed_while_callback_blocked = execution_finished.wait(1.0)
    finally:
        callback_release.set()
        supervisor.join(5.0)

    assert completed_while_callback_blocked is True
    assert supervisor.is_alive() is False
    assert failures == []
    assert len(results) == 1
    assert results[0].timed_out is True
    assert results[0].timeout_kind is expected_kind
    assert results[0].capture_complete is True
    assert len(callback_calls) == 1
    assert callback_threads[0] != supervisor_threads[0]
    assert bounded._HEARTBEAT_CALLBACK_SLOT.acquire(timeout=2.0)
    bounded._HEARTBEAT_CALLBACK_SLOT.release()


def test_command_runner_applies_dedicated_policy_and_failure_tail(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """专用预算可越过默认 1800 秒，失败 journal 只消费有界脱敏尾部。"""

    observed: list[dict[str, object]] = []

    def fake_run(
        _executable: BoundedProcessExecutable,
        _arguments: Sequence[str],
        **options: object,
    ) -> BoundedProcessResult:
        observed.append(options)
        return BoundedProcessResult(
            7,
            b"old-prefix",
            b"",
            True,
            False,
            False,
            True,
            b"Authorization: Bearer synthetic-test-credential-build-failure-invalid\nlatest-build-failure",
            b"",
        )

    monkeypatch.setattr(control, "run_bounded_process", fake_run)
    monkeypatch.setattr(control, "project_buildx_arguments", lambda _root, arguments: arguments)
    runner = SubprocessCommandRunner(
        control_environment=TEST_CONTROL_ENVIRONMENT,
        command_timeout_seconds=1800,
    )
    policy = CommandExecutionPolicy(
        hard_timeout_seconds=3600,
        inactivity_timeout_seconds=600,
        heartbeat_interval_seconds=60,
        progress_label="build-backend",
    )

    with pytest.raises(DeploymentControlError) as captured:
        runner.run(("docker", "buildx", "build"), execution_policy=policy)

    assert diagnostic_code(captured) == "EXTERNAL_COMMAND_FAILED"
    assert observed[0]["timeout_seconds"] == 3600.0
    assert observed[0]["inactivity_timeout_seconds"] == 600
    evidence = runner.last_failure_evidence
    assert evidence is not None
    assert "latest-build-failure" in evidence.summary
    assert "old-prefix" not in repr(evidence.summary)
    assert "synthetic-secret" not in repr(evidence.summary)
    assert evidence.truncated is True


def test_command_runner_closes_executables_arguments_and_failures(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """命令执行器只接受登记原语，并按 check 语义转换失败。"""

    observed: list[
        tuple[BoundedProcessExecutable | RegisteredPythonExecutable, tuple[str, ...], dict[str, object]]
    ] = []

    def fake_run(
        executable: BoundedProcessExecutable | RegisteredPythonExecutable,
        arguments: tuple[str, ...],
        **options: object,
    ) -> BoundedProcessResult:
        observed.append((executable, arguments, options))
        return BoundedProcessResult(7, b"out", b"err", False, False, False, True)

    monkeypatch.setattr(control, "run_bounded_process", fake_run)
    runner = SubprocessCommandRunner(control_environment=TEST_CONTROL_ENVIRONMENT)
    for invalid in ((), ("git\x00",)):
        with pytest.raises(DeploymentControlError) as captured:
            runner.run(invalid)
        assert diagnostic_code(captured) == "COMMAND_ARGUMENT_INVALID"
    with pytest.raises(DeploymentControlError) as captured:
        runner.run(("unknown",))
    assert diagnostic_code(captured) == "COMMAND_EXECUTABLE_UNREGISTERED"

    executables = ("git", "docker", "ip", "systemctl", sys.executable)
    for executable in executables:
        result = runner.run((executable, "version"), check=False)
        assert result.returncode == 7
        assert result.args == (executable, "version")
    with pytest.raises(DeploymentControlError) as captured:
        runner.run(("git", "version"))
    assert diagnostic_code(captured) == "EXTERNAL_COMMAND_FAILED"
    assert [item[0] for item in observed] == [
        BoundedProcessExecutable.GIT,
        BoundedProcessExecutable.DOCKER,
        BoundedProcessExecutable.IP,
        BoundedProcessExecutable.SYSTEMCTL,
        BoundedProcessExecutable.CURRENT_PYTHON,
        BoundedProcessExecutable.GIT,
    ]
    assert all(item[1] == ("version",) for item in observed)
    assert all(item[2]["timeout_seconds"] == 1800.0 for item in observed)
    assert all(item[2]["env"] == TEST_CONTROL_ENVIRONMENT for item in observed)
    assert all("resolved_executable" not in item[2] for item in observed)

    with pytest.raises(DeploymentControlError) as environment_override_error:
        runner.run(("docker", "version"), env={"PATH": "/tmp"})
    assert diagnostic_code(environment_override_error) == "COMMAND_ENVIRONMENT_OVERRIDE_INVALID"

    isolated_python_environment = {"PYTHONPATH": "/srv/isolated"}
    runner.run(
        (sys.executable, "version"),
        env=isolated_python_environment,
        check=False,
    )
    assert observed[-1][2]["env"] == isolated_python_environment

    registered = RegisteredPythonExecutable(sys.executable)
    runner.run((registered, "version"), env=isolated_python_environment, check=False)
    assert observed[-1][0] is registered
    assert observed[-1][1] == ("version",)
    assert observed[-1][2]["env"] == isolated_python_environment

    monkeypatch.setattr(
        control,
        "run_bounded_process",
        lambda *_args, **_kwargs: BoundedProcessResult(0, b"valid\xffoutput", b"", False, False, False, True),
    )
    with pytest.raises(DeploymentControlError) as encoding_error:
        runner.run(("git", "version"), check=False)
    assert diagnostic_code(encoding_error) == "EXTERNAL_COMMAND_OUTPUT_ENCODING_INVALID"
    assert runner.last_failure_evidence is not None
    assert runner.last_failure_evidence.exit_code == 65

    for failure, exit_code in ((FileNotFoundError(), 127), (OSError(), 126)):
        monkeypatch.setattr(control, "run_bounded_process", Mock(side_effect=failure))
        with pytest.raises(DeploymentControlError) as process_error:
            runner.run(("git", "version"))
        diagnostic = process_error.value.diagnostics[0]
        assert diagnostic.code == "EXTERNAL_COMMAND_PROCESS_FAILED"
        assert "启动或回收失败" in diagnostic.reason
        assert "确认阶段结果后" in diagnostic.remediation
        assert runner.last_failure_evidence is not None
        assert runner.last_failure_evidence.exit_code == exit_code


def test_command_runner_rejects_untrusted_host_executable_before_process_launch(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """真实 PATH 或 executable 无法证明受信时不得进入 bounded subprocess。"""

    bounded = Mock(
        side_effect=EdgeSecurityError(
            "untrusted",
            diagnostic_paths=("/usr/local/bin",),
        )
    )
    monkeypatch.setattr(
        control,
        "run_bounded_process",
        bounded,
    )
    runner = SubprocessCommandRunner(control_environment=TEST_CONTROL_ENVIRONMENT)

    with pytest.raises(DeploymentControlError) as captured:
        runner.run(("docker", "version"))

    assert diagnostic_code(captured) == "CONTROL_EXECUTABLE_UNTRUSTED"
    assert str(captured.value) == "宿主控制命令不能证明来自 root 独占的登记 PATH"
    assert captured.value.human_locations == ("/usr/local/bin",)
    bounded.assert_called_once()


def test_command_runner_rejects_noncanonical_control_environment_at_construction() -> None:
    """构造期只拒绝非规范环境结构，不提前读取宿主目录事实。"""

    with pytest.raises(DeploymentControlError) as captured:
        SubprocessCommandRunner(control_environment={})

    assert diagnostic_code(captured) == "CONTROL_EXECUTABLE_UNTRUSTED"


@pytest.mark.parametrize(
    ("result", "expected_code", "expected_exit_code"),
    (
        (
            BoundedProcessResult(0, b"partial", b"", True, False, False, True),
            "EXTERNAL_COMMAND_OUTPUT_LIMIT_EXCEEDED",
            75,
        ),
        (
            BoundedProcessResult(0, b"partial", b"", False, False, False, False),
            "EXTERNAL_COMMAND_OUTPUT_INCOMPLETE",
            125,
        ),
        (
            BoundedProcessResult(-9, b"partial", b"", False, False, True, True),
            "EXTERNAL_COMMAND_TIMEOUT",
            124,
        ),
    ),
)
def test_command_runner_never_consumes_incomplete_success_output(
    monkeypatch: pytest.MonkeyPatch,
    result: BoundedProcessResult,
    expected_code: str,
    expected_exit_code: int,
) -> None:
    """截断、排空失败或超时都必须在结构化输出被消费前失败关闭。"""

    monkeypatch.setattr(control, "run_bounded_process", lambda *_args, **_kwargs: result)
    runner = SubprocessCommandRunner(control_environment=TEST_CONTROL_ENVIRONMENT)
    with pytest.raises(DeploymentControlError) as captured:
        runner.run(("git", "version"), check=False)
    assert diagnostic_code(captured) == expected_code
    assert runner.last_failure_evidence is not None
    assert runner.last_failure_evidence.exit_code == expected_exit_code
    assert runner.last_failure_evidence.truncated is True
