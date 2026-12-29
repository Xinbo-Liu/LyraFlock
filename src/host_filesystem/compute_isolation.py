"""在 Linux 子进程装入所需模块后，仅允许内存计算与既有文件描述符 I/O。"""

import ctypes
import errno
import os
import resource
import sys

# Linux x86-64 unistd_64.h 与 aarch64 asm-generic/unistd.h 的系统调用编号。
_COMPUTE_SYSCALLS = {
    "read": (0, 63),
    "write": (1, 64),
    "close": (3, 57),
    "fstat": (5, 80),
    "newfstatat": (262, 79),
    "lseek": (8, 62),
    "brk": (12, 214),
    "mmap": (9, 222),
    "munmap": (11, 215),
    "mremap": (25, 216),
    "madvise": (28, 233),
    "mprotect": (10, 226),
    "futex": (202, 98),
    "clock_gettime": (228, 113),
    "getrusage": (98, 165),
    "getpid": (39, 172),
    "gettid": (186, 178),
    "rt_sigaction": (13, 134),
    "rt_sigprocmask": (14, 135),
    "rt_sigreturn": (15, 139),
    "sigaltstack": (131, 132),
    "getrandom": (318, 278),
    "exit": (60, 93),
    "exit_group": (231, 94),
}


class _Filter(ctypes.Structure):
    _fields_ = [("code", ctypes.c_ushort), ("jt", ctypes.c_ubyte), ("jf", ctypes.c_ubyte), ("k", ctypes.c_uint32)]


class _Program(ctypes.Structure):
    _fields_ = [("length", ctypes.c_ushort), ("instructions", ctypes.POINTER(_Filter))]


def restrict_process(*, memory_bytes: int, cpu_seconds: int) -> None:
    """Linux seccomp 只放行计算及既有管道 I/O；缺少内核能力时拒绝校验。"""
    if sys.platform != "linux" or os.uname().machine not in {"x86_64", "aarch64"}:
        raise RuntimeError("compute_isolation_unavailable")
    resource.setrlimit(resource.RLIMIT_AS, (memory_bytes,) * 2)
    resource.setrlimit(resource.RLIMIT_CPU, (cpu_seconds, cpu_seconds))
    resource.setrlimit(resource.RLIMIT_FSIZE, (0, 0))
    resource.setrlimit(resource.RLIMIT_NOFILE, (16, 16))
    resource.setrlimit(resource.RLIMIT_CORE, (0, 0))
    abi, architecture = (0, 0xC000003E) if os.uname().machine == "x86_64" else (1, 0xC00000B7)
    # seccomp_data.arch 在偏移 4，nr 在偏移 0；架构不符立即退出，未许可调用返回 EPERM。
    instructions = [
        _Filter(0x20, 0, 0, 4),
        _Filter(0x15, 1, 0, architecture),
        _Filter(0x06, 0, 0, 0x80000000),
        _Filter(0x20, 0, 0, 0),
    ]
    for numbers in _COMPUTE_SYSCALLS.values():
        instructions.extend((_Filter(0x15, 0, 1, numbers[abi]), _Filter(0x06, 0, 0, 0x7FFF0000)))
    instructions.append(_Filter(0x06, 0, 0, 0x00050000 | errno.EPERM))
    filters = (_Filter * len(instructions))(*instructions)
    program = _Program(len(filters), filters)
    libc = ctypes.CDLL(None, use_errno=True)
    libc.prctl.argtypes = [ctypes.c_int, ctypes.c_ulong, ctypes.c_ulong, ctypes.c_ulong, ctypes.c_ulong]
    libc.prctl.restype = ctypes.c_int
    if libc.prctl(38, 1, 0, 0, 0) != 0 or libc.prctl(22, 2, ctypes.addressof(program), 0, 0) != 0:
        raise RuntimeError("compute_isolation_unavailable")
