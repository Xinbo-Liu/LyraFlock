"""以唯一受控句柄打开或消费有界普通文件。

完整消费入口统一拒绝链接、reparse point、硬链接、父链替换和读取期漂移；已经自行冻结父链的
调用方可只复用最终节点的稳定打开语义。Windows 缺少可用的 ``O_NOFOLLOW``/``ctime`` 写入证明，
因此以不共享写入或删除权限的原生句柄消费文件；句柄无法取得时失败关闭，不用可恢复的 ``mtime``
冒充读取期内容稳定性。
"""

from __future__ import annotations

import os
import stat
import sys
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Final

from scripts.common.file_identity import (
    is_filesystem_link_or_reparse_point as _is_filesystem_link_or_reparse_point,
)


class StableFileInputError(ValueError):
    """表示输入无法证明为父链闭合且读取期间稳定的单链接普通文件。"""


class StableFileReader:
    """提供同一文件的有界顺序读取与元数据，不泄露底层描述符或平台写入排他句柄。"""

    def __init__(self, descriptor: int, *, max_bytes: int) -> None:
        """绑定稳定文件入口已校验身份的描述符与读取预算。

        参数:
            descriptor（int）表示只由稳定文件入口拥有的已打开普通文件描述符。
            max_bytes（int）表示本次消费允许读取的最大字节数。
        """

        self._descriptor = descriptor
        self._max_bytes = max_bytes
        self._total_bytes = 0
        self._reached_eof = False

    @property
    def metadata(self) -> os.stat_result:
        """返回当前受控描述符的元数据，权限与正文始终来自同一文件。"""

        return os.fstat(self._descriptor)

    @property
    def reached_eof(self) -> bool:
        """返回消费者是否已经从受控描述符观察到 EOF。

        返回:
            bool: 至少一次底层读取返回空字节串时为真，否则为假。
        """

        return self._reached_eof

    def read(self, size: int) -> bytes:
        """顺序读取最多一个显式有界块，并在文件增长越过预算时失败。

        参数:
            size（int）表示期望读取的最大字节数，必须是正整数。

        返回:
            bytes: 下一段文件内容；已到 EOF 时为空字节串。

        异常:
            ValueError: ``size`` 不是正整数时抛出。
            StableFileInputError: 消费期间读取量超过声明的文件预算时抛出。
        """

        if isinstance(size, bool) or not isinstance(size, int) or size <= 0:
            raise ValueError("稳定文件单次读取大小必须是正整数")
        if self._reached_eof:
            return b""

        remaining = self._max_bytes - self._total_bytes
        chunk = os.read(self._descriptor, min(size, remaining + 1))
        if not chunk:
            self._reached_eof = True
            return b""
        self._total_bytes += len(chunk)
        if self._total_bytes > self._max_bytes:
            raise StableFileInputError("稳定文件消费期间超过字节预算")
        return chunk

    def read_all(self) -> bytes:
        """从当前位置在原字节预算内读取至 EOF，不关闭句柄或重置累计读取量。"""

        return b"".join(iter(lambda: self.read(1024 * 1024), b""))


def open_stable_regular_file_descriptor(path: Path) -> int:
    """只读打开且不跟随最终链接；非 Windows 非阻塞打开，Windows 拒绝共享写入与删除。

    参数:
        path（Path）表示调用方已完成父链和文件形态预检的现存普通文件路径。

    返回:
        int: 由调用方负责 ``fstat`` 复核并关闭的只读文件描述符。

    异常:
        StableFileInputError: Windows 无法取得写入排他句柄或无法把原生句柄交给 Python。
        OSError: 非 Windows 平台无法以只读、不跟随链接方式打开目标。

    边界:
        本函数只拥有最终节点的打开语义，不重复遍历调用方已经冻结的父链；调用方必须在读取前后继续
        比较描述符与最终路径身份。完整的独立文件消费应优先使用 :func:`consume_stable_regular_file`。
    """

    return _open_stable_descriptor(Path(os.path.abspath(path)))


@dataclass(frozen=True, slots=True)
class _ParentBinding:
    """保存一个无链接父目录在消费开始时的文件系统身份。"""

    path: Path
    metadata: os.stat_result


def consume_stable_regular_file[ResultT](
    path: Path,
    *,
    max_bytes: int,
    allow_empty: bool,
    consumer: Callable[[StableFileReader], ResultT],
) -> ResultT:
    """在父链和单文件身份闭合期间，把有界顺序读取器交给唯一内容消费者。

    参数:
        path（Path）表示待消费的现存普通文件；相对路径按当前进程目录词法锚定。
        max_bytes（int）表示允许的最大文件及实际读取字节数。
        allow_empty（bool）表示零字节普通文件是否属于调用方的合法输入域。
        consumer（Callable[[StableFileReader], ResultT]）表示必须读到 EOF 并返回领域结果的
            同步内容解释器。

    返回:
        ResultT: 内容解释器在稳定性复核通过后形成的领域结果。

    异常:
        StableFileInputError: 路径、父链、文件类型、大小、写入排他、读取闭包或身份不安全时抛出；
            打开或消费过程的系统错误也包装为此异常，并保留原异常原因。
    """

    _validate_budget(max_bytes)
    absolute_path = Path(os.path.abspath(path))
    parent_bindings = _bind_parent_chain(absolute_path)
    before = _read_regular_file_metadata(
        absolute_path,
        max_bytes=max_bytes,
        allow_empty=allow_empty,
    )
    try:
        descriptor = open_stable_regular_file_descriptor(absolute_path)
    except StableFileInputError:
        raise
    except OSError as exc:
        raise StableFileInputError("稳定文件无法安全打开") from exc

    try:
        opened = os.fstat(descriptor)
        if not _is_expected_file(opened, max_bytes=max_bytes, allow_empty=allow_empty):
            raise StableFileInputError("稳定文件必须是有界单链接普通文件")
        if not os.path.samestat(before, opened):
            raise StableFileInputError("稳定文件打开时身份漂移")
        reader = StableFileReader(descriptor, max_bytes=max_bytes)
        result = consumer(reader)
        if not reader.reached_eof:
            raise StableFileInputError("稳定文件消费者未读取至 EOF")

        opened_after = os.fstat(descriptor)
        after = _read_regular_file_metadata(
            absolute_path,
            max_bytes=max_bytes,
            allow_empty=allow_empty,
        )
        _validate_parent_bindings(parent_bindings)
        if (
            not os.path.samestat(opened, opened_after)
            or not os.path.samestat(opened, after)
            or _mutation_stamp(opened) != _mutation_stamp(opened_after)
            or _mutation_stamp(opened_after) != _mutation_stamp(after)
        ):
            raise StableFileInputError("稳定文件消费期间发生漂移")
        return result
    except StableFileInputError:
        raise
    except OSError as exc:
        raise StableFileInputError("稳定文件无法完成受控消费") from exc
    finally:
        os.close(descriptor)


def _validate_budget(max_bytes: int) -> None:
    """验证字节预算可作为顺序 reader 的严格正整数上界。

    参数:
        max_bytes（int）表示调用方准备施加的最大文件字节数。

    异常:
        ValueError: 预算不是正整数时抛出。
    """

    if isinstance(max_bytes, bool) or not isinstance(max_bytes, int) or max_bytes <= 0:
        raise ValueError("稳定文件字节预算必须是正整数")


def _bind_parent_chain(path: Path) -> tuple[_ParentBinding, ...]:
    """从文件系统锚点到目标父目录绑定每一级无链接目录身份。

    参数:
        path（Path）表示已经转为绝对词法路径的目标文件。

    返回:
        tuple[_ParentBinding, ...]: 按根到叶顺序排列的父目录身份闭包。

    异常:
        StableFileInputError: 任一父级缺失、不是目录或属于链接/reparse point 时抛出。
    """

    bindings: list[_ParentBinding] = []
    for parent in reversed(path.parents):
        try:
            metadata = os.lstat(parent)
        except OSError as exc:
            raise StableFileInputError("稳定文件父链不可读取") from exc
        if _is_filesystem_link_or_reparse_point(parent, metadata=metadata) or not stat.S_ISDIR(metadata.st_mode):
            raise StableFileInputError("稳定文件父链必须是无链接真实目录")
        bindings.append(_ParentBinding(path=parent, metadata=metadata))
    return tuple(bindings)


def _validate_parent_bindings(bindings: tuple[_ParentBinding, ...]) -> None:
    """复核消费结束时每一级父目录仍保持原身份且不含链接。

    参数:
        bindings（tuple[_ParentBinding, ...]）表示消费开始时记录的根到叶父目录闭包。

    异常:
        StableFileInputError: 父链消失、变为链接/非目录或身份替换时抛出。
    """

    for binding in bindings:
        try:
            metadata = os.lstat(binding.path)
        except OSError as exc:
            raise StableFileInputError("稳定文件消费后父链不可复核") from exc
        if (
            _is_filesystem_link_or_reparse_point(binding.path, metadata=metadata)
            or not stat.S_ISDIR(metadata.st_mode)
            or not os.path.samestat(binding.metadata, metadata)
        ):
            raise StableFileInputError("稳定文件消费期间父链发生漂移")


def _read_regular_file_metadata(
    path: Path,
    *,
    max_bytes: int,
    allow_empty: bool,
) -> os.stat_result:
    """读取最终路径元数据，并应用无链接、类型、链接数与大小约束。

    参数:
        path（Path）表示已经完成父链校验的绝对目标路径。
        max_bytes（int）表示允许的最大文件字节数。
        allow_empty（bool）表示是否接受零字节普通文件。

    返回:
        os.stat_result: 同时满足输入约束的路径元数据快照。

    异常:
        StableFileInputError: 目标缺失、不可读取或不满足普通文件约束时抛出。
    """

    try:
        metadata = os.lstat(path)
    except OSError as exc:
        raise StableFileInputError("稳定文件元数据不可读取") from exc
    if _is_filesystem_link_or_reparse_point(path, metadata=metadata):
        raise StableFileInputError("稳定文件必须是现存的无链接文件")
    if not _is_expected_file(metadata, max_bytes=max_bytes, allow_empty=allow_empty):
        raise StableFileInputError("稳定文件必须是有界单链接普通文件")
    return metadata


def _is_expected_file(
    metadata: os.stat_result,
    *,
    max_bytes: int,
    allow_empty: bool,
) -> bool:
    """判断元数据是否属于大小合法的单链接普通文件。

    参数:
        metadata（os.stat_result）表示路径或已打开句柄的文件系统元数据。
        max_bytes（int）表示允许的最大文件字节数。
        allow_empty（bool）表示零字节是否属于合法输入域。

    返回:
        bool: 类型、链接数和大小全部满足调用方政策时为真。
    """

    minimum_size = 0 if allow_empty else 1
    return stat.S_ISREG(metadata.st_mode) and metadata.st_nlink == 1 and minimum_size <= metadata.st_size <= max_bytes


def _mutation_stamp(metadata: os.stat_result) -> tuple[int, ...]:
    """返回读取前后复核所用的大小、修改时间与元数据时间戳。

    参数:
        metadata（os.stat_result）表示同一文件对象某一时点的元数据。

    返回:
        tuple[int, ...]: 文件大小与纳秒 mtime；POSIX 额外包含不可回设的纳秒 ctime。
    """

    stamp: tuple[int, ...] = (metadata.st_size, metadata.st_mtime_ns)
    if sys.platform != "win32":
        stamp += (metadata.st_ctime_ns,)
    return stamp


if sys.platform == "win32":
    import ctypes
    import msvcrt
    from ctypes import wintypes

    _GENERIC_READ: Final[int] = 0x80000000
    _FILE_SHARE_READ: Final[int] = 0x00000001
    _OPEN_EXISTING: Final[int] = 3
    _FILE_ATTRIBUTE_NORMAL: Final[int] = 0x00000080
    _FILE_FLAG_OPEN_REPARSE_POINT: Final[int] = 0x00200000
    _INVALID_HANDLE_VALUE: Final[int] = int(ctypes.c_void_p(-1).value)

    _kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    _create_file = _kernel32.CreateFileW
    _create_file.argtypes = (
        wintypes.LPCWSTR,
        wintypes.DWORD,
        wintypes.DWORD,
        wintypes.LPVOID,
        wintypes.DWORD,
        wintypes.DWORD,
        wintypes.HANDLE,
    )
    _create_file.restype = wintypes.HANDLE
    _close_handle = _kernel32.CloseHandle
    _close_handle.argtypes = (wintypes.HANDLE,)
    _close_handle.restype = wintypes.BOOL

    def _open_stable_descriptor(path: Path) -> int:
        """以不共享写入/删除且不跟随最终 reparse point 的 Windows 句柄打开文件。

        参数:
            path（Path）表示已完成父链与最终节点预检的绝对路径。

        返回:
            int: 所有权已经转交 Python CRT、关闭时同步释放原生句柄的只读描述符。

        异常:
            StableFileInputError: 路径存在写入者、需要跟随 reparse point 或无法创建句柄时抛出。
        """

        handle = _create_file(
            str(path),
            _GENERIC_READ,
            _FILE_SHARE_READ,
            None,
            _OPEN_EXISTING,
            _FILE_ATTRIBUTE_NORMAL | _FILE_FLAG_OPEN_REPARSE_POINT,
            None,
        )
        if int(handle) == _INVALID_HANDLE_VALUE:
            raise StableFileInputError("Windows 稳定文件无法取得写入排他句柄") from ctypes.WinError(
                ctypes.get_last_error()
            )
        try:
            return msvcrt.open_osfhandle(
                int(handle),
                os.O_RDONLY | getattr(os, "O_BINARY", 0),
            )
        except OSError as exc:
            _close_handle(handle)
            raise StableFileInputError("Windows 稳定文件句柄无法绑定只读描述符") from exc

else:

    def _open_stable_descriptor(path: Path) -> int:
        """以平台支持的 ``O_NONBLOCK`` 和 ``O_NOFOLLOW`` 打开非 Windows 文件。

        非阻塞打开使后续类型复核可以拒绝预检后被替换的 FIFO，无需等待写入者。

        参数:
            path（Path）表示已完成父链与最终节点预检的绝对路径。

        返回:
            int: 由稳定输入入口唯一拥有的只读文件描述符。

        异常:
            OSError: 路径无法以只读、禁止跟随方式打开时抛出。
        """

        flags = (
            os.O_RDONLY
            | getattr(os, "O_BINARY", 0)
            | getattr(os, "O_NOFOLLOW", 0)
            | getattr(os, "O_NONBLOCK", 0)
        )
        return os.open(path, flags)
