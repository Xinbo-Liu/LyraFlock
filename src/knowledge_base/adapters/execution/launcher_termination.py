"""本次 root 启动器的信号所有权与有限延期，不改变子进程信号 mask。"""

from __future__ import annotations

import signal
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from types import FrameType

from knowledge_base.domain.execution.local_launcher import LauncherTerminationRequestedV1, LocalLauncherFailure
from knowledge_base.ports.local_launcher import LauncherTerminationControlPort


class _LauncherTerminationControlV1:
    """保存第一个停止请求；只交付一次，重复信号不能中断清理。"""

    def __init__(self) -> None:
        """初始化仅属于当前 main-thread 入口的延期深度和停止状态。"""
        self._depth = 0
        self._signal_number: int | None = None
        self._delivered = False

    @contextmanager
    def protect(self) -> Iterator[None]:
        """保护资源身份交接和收尾，不屏蔽内核信号或自动交付停止请求。"""
        self._depth += 1
        try:
            yield
        finally:
            self._depth -= 1

    def checkpoint(self) -> None:
        """显式安全点交付第一个请求；可用于仍在 owner 内的可取消等待。"""
        if self._signal_number is not None and not self._delivered:
            self._delivered = True
            raise LauncherTerminationRequestedV1(self._signal_number)

    def request(self, signal_number: int, _frame: FrameType | None) -> None:
        """执行阶段立即停止，保护区只记录，已经交付的请求不再次抛出。"""
        if self._signal_number is None:
            self._signal_number = signal_number
        if self._depth == 0:
            self.checkpoint()


@contextmanager
def hold_launcher_termination_v1() -> Iterator[LauncherTerminationControlPort]:
    """在入口资源生命周期拥有 SIGTERM/SIGINT，逐个恢复原处理器时交回对应所有权。"""
    control = _LauncherTerminationControlV1()
    previous: dict[int, Callable[[int, FrameType | None], object] | int | None] = {}
    primary_error: BaseException | None = None
    failures: list[BaseException] = []
    restored = False

    def restore() -> None:
        """不改变内核 mask；各原处理器恢复成功后，新信号由原 owner 处理。"""
        nonlocal restored
        with control.protect():
            for selected_signal, handler in reversed(tuple(previous.items())):
                try:
                    signal.signal(selected_signal, handler)
                except (OSError, RuntimeError, ValueError) as error:
                    failures.append(error)
            restored = True

    try:
        try:
            try:
                for selected_signal in (signal.SIGTERM, signal.SIGINT):
                    previous[selected_signal] = signal.getsignal(selected_signal)
                    signal.signal(selected_signal, control.request)
            except (OSError, RuntimeError, ValueError) as error:
                raise LocalLauncherFailure("launcher_runtime_failed") from error
            yield control
        except BaseException as error:
            primary_error = error
        finally:
            restore()
    except LauncherTerminationRequestedV1 as error:
        primary_error = primary_error or error
        if not restored:
            restore()
    if failures:
        raise LocalLauncherFailure("launcher_cleanup_failed") from failures[0]
    if primary_error is not None:
        raise primary_error
    control.checkpoint()
