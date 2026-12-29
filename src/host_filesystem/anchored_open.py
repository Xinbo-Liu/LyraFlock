"""在可信目录句柄下逐级打开文件，每一步固定目录身份并拒绝符号链接。"""

import errno
import os
import stat
from pathlib import PurePosixPath


def open_beneath_owned_directories(root: int, relative: str, flags: int) -> int:
    """只允许稳定祖先。最终父目录可由隔离子任务写入，打开叶子时仍强制 NOFOLLOW。"""
    parts = PurePosixPath(relative).parts
    if (not parts or relative.startswith("/") or "/".join(parts) != relative or "\\" in relative
            or "\x00" in relative or any(part in {".", ".."} for part in parts)):
        raise ValueError("anchored_path_invalid")
    current = os.dup(root)
    try:
        for part in parts[:-1]:
            parent = os.fstat(current)
            sticky = bool(parent.st_mode & stat.S_ISVTX)
            if parent.st_uid != 0 or parent.st_mode & 0o022 and not sticky:
                raise PermissionError(errno.EACCES, "anchored_directory_can_be_replaced")
            child = os.open(part, os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC | os.O_PATH, dir_fd=current)
            if sticky and os.fstat(child).st_uid != 0:
                os.close(child)
                raise PermissionError(errno.EACCES, "anchored_sticky_entry_can_be_replaced")
            os.close(current)
            current = child
        descriptor = os.open(parts[-1], flags | os.O_NOFOLLOW | os.O_CLOEXEC, dir_fd=current)
        if stat.S_ISLNK(os.fstat(descriptor).st_mode):
            os.close(descriptor)
            raise OSError(errno.ELOOP, "anchored_leaf_is_link")
        return descriptor
    finally:
        os.close(current)
