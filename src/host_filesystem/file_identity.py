"""宿主文件的稳定身份、绝对路径和精确普通文件操作；调用方选择权限与路径策略。"""

from __future__ import annotations

import ctypes
import errno
import os
import stat
import sys
from collections.abc import Callable
from functools import lru_cache
from pathlib import Path, PurePosixPath
from platform import machine as _platform_machine
from typing import Final, Protocol


def chmod_directory_nofollow(path: Path, mode: int) -> None:
    """设置已选目录权限。Linux 的 O_PATH 也能绑定在严格 umask 下新建的零权限目录。"""
    try:
        os.chmod(path, mode, follow_symlinks=False)
    except NotImplementedError:
        if not sys.platform.startswith("linux"):
            raise
        fd = os.open(path, os.O_PATH | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC)
        try:
            os.chmod(f"/proc/self/fd/{fd}", mode)
        finally:
            os.close(fd)


# 正式 backend digest 是多平台 index；uname 可来自 64 位宿主，最终裁决还必须绑定容器用户态 ABI 位数。
_LINUX_RENAMEAT2_32BIT_SYSCALL_BY_MACHINE = {
    "aarch64": 382,
    "armv6l": 382,
    "armv7l": 382,
    "i386": 353,
    "i486": 353,
    "i586": 353,
    "i686": 353,
    "x86_64": 353,
}
_LINUX_RENAMEAT2_64BIT_SYSCALL_BY_MACHINE = {
    "aarch64": 276,
    "ppc64le": 357,
    "riscv64": 276,
    "s390x": 347,
    "x86_64": 316,
}


class FileStatV1(Protocol):
    """稳定身份比较所需的文件元数据视图；不声明业务权限。"""

    @property
    def st_dev(self) -> int: ...

    @property
    def st_ino(self) -> int: ...

    @property
    def st_mode(self) -> int: ...

    @property
    def st_nlink(self) -> int: ...

    @property
    def st_uid(self) -> int: ...

    @property
    def st_gid(self) -> int: ...

    @property
    def st_size(self) -> int: ...

    @property
    def st_mtime_ns(self) -> int: ...

    @property
    def st_ctime_ns(self) -> int: ...



def same_single_link_regular_file_v1(left: FileStatV1, right: FileStatV1) -> bool:
    """比较两个元数据快照是否仍指向同一个单链接普通文件。

    参数:
        left（FileStatV1）表示调用方已验证为单链接普通文件的先前元数据快照。
        right（FileStatV1）表示文件描述符或读取后路径取得的最小安全元数据视图。

    返回:
        bool: 后快照为单链接普通文件，且设备号、inode、大小、mode 与修改时间与前快照一致时返回 ``True``；
        POSIX 还要求 owner 与 ctime 一致。

    平台边界:
        Windows 的 ``st_ctime_ns`` 是创建时间兼容字段，NTFS 在文件刚创建后可能让路径 stat 与句柄
        fstat 短暂返回不同精度的值；它不能作为稳定身份依据。Windows 使用卷设备号与文件索引
        ``st_ino`` 绑定身份，并继续校验大小、mode、链接数和修改时间，避免把正常 Secret 误判为竞态。
    """

    stable_identity = (
        left.st_dev == right.st_dev
        and left.st_ino == right.st_ino
        and stat.S_ISREG(right.st_mode)
        and right.st_nlink == 1
        and left.st_size == right.st_size
        and left.st_mode == right.st_mode
        and left.st_mtime_ns == right.st_mtime_ns
    )
    if not stable_identity or os.name == "nt":
        return stable_identity
    return (
        left.st_uid == right.st_uid
        and left.st_gid == right.st_gid
        and left.st_ctime_ns == right.st_ctime_ns
    )



_STABLE_FILE_SNAPSHOT_FIELDS: Final[tuple[str, ...]] = (
    "st_dev",
    "st_ino",
    "st_mode",
    "st_nlink",
    "st_uid",
    "st_gid",
    "st_size",
    "st_mtime_ns",
) + (("st_ctime_ns",) if os.name == "posix" else ())

def rename_noreplace_at_v1(source_parent: int, source_name: str, target_parent: int, target_name: str) -> None:
    """在两个稳定目录句柄间原子发布名称，目标存在时由内核拒绝覆盖。

    参数:
        source_parent（int）表示持有源名称绑定的目录描述符。
        source_name（str）表示该目录下已经核验的单层源名称。
        target_parent（int）表示最终名称所属的稳定目录描述符。
        target_name（str）表示不得覆盖的单层最终名称。
    """

    _rename_at(source_parent, source_name, target_parent, target_name, 1)


def exchange_entries_at_v1(source_parent: int, source_name: str, target_parent: int, target_name: str) -> None:
    """在两个稳定目录句柄之间原子互换名称，保留双方原始目录项。"""
    _rename_at(source_parent, source_name, target_parent, target_name, 2)


def _rename_at(source_parent: int, source_name: str, target_parent: int, target_name: str, flags: int) -> None:
    for name in (source_name, target_name):
        if not name or name in (".", "..") or "/" in name or "\x00" in name:
            raise ValueError("rename_component_invalid")
    if _linux_renameat2()(source_parent, os.fsencode(source_name), target_parent, os.fsencode(target_name), flags) != 0:
        error_number = ctypes.get_errno()
        raise OSError(error_number, os.strerror(error_number), target_name)


@lru_cache(maxsize=1)
def _linux_renameat2() -> Callable[[int, bytes, int, bytes, int], int]:
    """惰性加载并缓存 Linux ``renameat2`` wrapper 或受支持架构的原始 syscall。"""

    if sys.platform != "linux":
        raise OSError(errno.ENOSYS, "renameat2 requires Linux")
    library = ctypes.CDLL(None, use_errno=True)
    raw_rename = getattr(library, "renameat2", None)
    if raw_rename is not None:
        raw_rename.argtypes = [ctypes.c_int, ctypes.c_char_p, ctypes.c_int, ctypes.c_char_p, ctypes.c_uint]
        raw_rename.restype = ctypes.c_int

        def invoke_wrapper(old_dir_fd: int, old_path: bytes, new_dir_fd: int, new_path: bytes, flags: int) -> int:
            """以静态签名调用 libc 已导出的 ``renameat2`` wrapper。"""

            return int(raw_rename(old_dir_fd, old_path, new_dir_fd, new_path, flags))

        return invoke_wrapper

    syscall_number = _linux_renameat2_syscall_number(
        _platform_machine(),
        ctypes.sizeof(ctypes.c_void_p) * 8,
    )
    raw_syscall = getattr(library, "syscall", None)
    if syscall_number is None or raw_syscall is None:
        raise OSError(errno.ENOSYS, "renameat2 ABI unavailable")
    raw_syscall.argtypes = [
        ctypes.c_long,
        ctypes.c_long,
        ctypes.c_char_p,
        ctypes.c_long,
        ctypes.c_char_p,
        ctypes.c_long,
    ]
    raw_syscall.restype = ctypes.c_long

    def invoke_syscall(old_dir_fd: int, old_path: bytes, new_dir_fd: int, new_path: bytes, flags: int) -> int:
        """在 libc 未导出包装函数时按实际进程 ABI 调用 ``SYS_renameat2``。"""

        return int(raw_syscall(syscall_number, old_dir_fd, old_path, new_dir_fd, new_path, flags))

    return invoke_syscall


def _linux_renameat2_syscall_number(uname_machine: str, pointer_bits: int) -> int | None:
    """按 Linux uname 标签与当前进程指针位数裁决 ``renameat2`` syscall 号。

    参数:
        uname_machine（str）表示内核暴露的机器标签，可能来自承载 32 位容器的 64 位宿主。
        pointer_bits（int）表示当前 Python 用户态 ABI 的指针位数，只接受 32 或 64。

    返回:
        int | None: 正式镜像闭集内的固定 syscall 号；架构与用户态 ABI 组合未知时返回 ``None``。
    """

    normalized_machine = uname_machine.casefold()
    if pointer_bits == 32:
        return _LINUX_RENAMEAT2_32BIT_SYSCALL_BY_MACHINE.get(normalized_machine)
    if pointer_bits == 64:
        return _LINUX_RENAMEAT2_64BIT_SYSCALL_BY_MACHINE.get(normalized_machine)
    return None


def same_file_snapshot_v1(left: os.stat_result, right: os.stat_result) -> bool:
    """比较设备、inode、模式、链接数、所有权、长度及修改时间；POSIX 另核状态变更时间。

    Windows 的句柄与路径查询可给同一未变文件返回不同精度的创建时间，故不以其 ctime 拒绝真实
    相同文件。本函数只比较快照字段，不读取正文、计算内容摘要或取得文件系统锁；不比较访问时间。

    参数:
        left（os.stat_result）表示首次打开或读取前取得的文件元数据。
        right（os.stat_result）表示需要与首次快照比较的后续文件元数据。

    返回:
        bool: 全部稳定身份、权限、长度与纳秒时间字段逐项相等时返回 ``True``。
    """

    return all(getattr(left, field) == getattr(right, field) for field in _STABLE_FILE_SNAPSHOT_FIELDS)


def is_host_absolute_path_v1(value: Path) -> bool:
    """检查路径的绝对表示；非 POSIX 平台同时接受 POSIX 绝对形式。

    本函数不访问文件系统，不证明路径存在、无链接或可信。

    参数:
        value（Path）表示需要进入宿主文件边界的路径对象。

    返回:
        bool: 路径采用当前平台绝对形式，或非 POSIX 平台上的 POSIX 绝对形式时返回 ``True``。
    """

    return value.is_absolute() or (os.name != "posix" and PurePosixPath(value.as_posix()).is_absolute())


def read_posix_access_acl_v1(descriptor: int) -> bytes | None:
    """读取已打开文件或目录的访问 ACL，属性缺失时返回空值，其他读取错误向上传递。"""
    try:
        return os.getxattr(descriptor, "system.posix_acl_access")
    except OSError as error:
        if error.errno != errno.ENODATA:
            raise
        return None


def set_posix_access_permissions_v1(descriptor: int, *, mode: int, acl: bytes) -> None:
    """只写有差异的权限。chmod 可改变 ACL 掩码，因此在模式位就绪后核对 ACL。"""
    if stat.S_IMODE(os.fstat(descriptor).st_mode) != mode:
        os.fchmod(descriptor, mode)
    if read_posix_access_acl_v1(descriptor) != acl:
        os.setxattr(descriptor, "system.posix_acl_access", acl)


def link_unnamed_inode_at_v1(
    source_descriptor: int,
    parent_descriptor: int,
    target_name: str,
) -> None:
    """把完整 O_TMPFILE inode 以 no-replace 名称链接到同一稳定目录 FD。

    通过当前进程的 procfs 描述符引用执行 linkat，普通工作器 UID 无需 DAC_READ_SEARCH capability。

    参数:
        source_descriptor（int）表示已经写完并同步的未命名普通文件描述符。
        parent_descriptor（int）表示目标名称所属稳定目录的打开描述符。
        target_name（str）表示不得覆盖既有成员的单层最终文件名。
    """

    os.link(
        f"/proc/self/fd/{source_descriptor}", target_name,
        dst_dir_fd=parent_descriptor, follow_symlinks=True,
    )


_READ_CHUNK_BYTES_V1: Final[int] = 65_536


def read_exact_regular_file_v1(
    path: Path,
    *,
    owner_uid: int,
    owner_gid: int,
    mode: int,
    maximum_bytes: int,
    parent_descriptor: int | None = None,
) -> bytes:
    """非阻塞打开后核验精确 owner/mode/nlink，再通过同一稳定句柄读取普通文件。

    参数:
        path（Path）表示调用方已选定的文件；本入口核叶名字，不代替祖先目录信任检查。
        owner_uid（int）表示叶文件必须具有的用户 ID。
        owner_gid（int）表示叶文件必须具有的组 ID。
        mode（int）表示必须精确匹配的权限位。
        maximum_bytes（int）表示非空文件的最大允许字节数。
        parent_descriptor（int | None）表示调用方已打开并核验的父目录句柄；提供时仅按该句柄打开叶名称。

    返回:
        bytes: 读取长度等于文件声明大小，且前后句柄和叶名字仍绑定同一身份的完整原始字节。
    """

    # 类型核验在 open 之后；先以非阻塞方式取得句柄，避免 FIFO 等待写者而绕过拒绝路径。
    flags = (
        os.O_RDONLY
        | vars(os).get("O_BINARY", 0)
        | vars(os).get("O_NOFOLLOW", 0)
        | vars(os).get("O_CLOEXEC", 0)
        | vars(os).get("O_NONBLOCK", 0)
    )
    if parent_descriptor is not None:
        if type(parent_descriptor) is not int or parent_descriptor < 0 or path.name in {"", ".", ".."}:
            raise OSError("parent descriptor")
        named_before = os.stat(path.name, dir_fd=parent_descriptor, follow_symlinks=False)
        descriptor = os.open(path.name, flags, dir_fd=parent_descriptor)
    else:
        named_before = os.lstat(path)
        descriptor = os.open(path, flags)
    try:
        before = os.fstat(descriptor)
        validate_exact_regular_stat_v1(before, owner_uid=owner_uid, owner_gid=owner_gid, mode=mode)
        if not same_file_snapshot_v1(named_before, before):
            raise OSError("file identity")
        if before.st_size <= 0 or before.st_size > maximum_bytes:
            raise OSError("file size")
        chunks: list[bytes] = []
        total = 0
        while True:
            chunk = os.read(descriptor, min(_READ_CHUNK_BYTES_V1, maximum_bytes + 1 - total))
            if not chunk:
                break
            total += len(chunk)
            if total > maximum_bytes:
                raise OSError("file size")
            chunks.append(chunk)
        after = os.fstat(descriptor)
        named = (
            os.stat(path.name, dir_fd=parent_descriptor, follow_symlinks=False)
            if parent_descriptor is not None else os.lstat(path)
        )
        # 稳定元数据不证明已经读完；提前 EOF 不能把截断前缀当成完整文件。
        # 完整快照已包含设备号和 inode，名称身份无需另做同值比较。
        if (
            total != before.st_size
            or not same_file_snapshot_v1(before, after)
            or not same_file_snapshot_v1(after, named)
        ):
            raise OSError("file changed")
        return b"".join(chunks)
    finally:
        os.close(descriptor)


def validate_exact_regular_stat_v1(value: os.stat_result, *, owner_uid: int, owner_gid: int, mode: int) -> None:
    """拒绝非普通、多链接或 owner/mode 值不一致文件。

    参数:
        value（os.stat_result）表示已取得的文件快照；本函数不重新打开路径。
        owner_uid（int）表示必须精确匹配的用户 ID。
        owner_gid（int）表示必须精确匹配的组 ID。
        mode（int）表示必须精确匹配的权限位。
    """

    if not stat.S_ISREG(value.st_mode) or value.st_nlink != 1:
        raise OSError("file kind")
    if value.st_uid != owner_uid or value.st_gid != owner_gid or stat.S_IMODE(value.st_mode) != mode:
        raise OSError("file identity")
