"""核对 root 私有临时目录的身份及实际挂载选项。"""

from __future__ import annotations

import os
import stat
from pathlib import Path

from knowledge_base.domain.execution.local_launcher import LocalLauncherFailure


def require_root_tmpfs_directory_v1(path: Path) -> None:
    """要求绝对路径指向 root:root 0700 目录及 nodev/noexec/nosuid 可写 tmpfs。

    参数:
        path（Path）表示调用方已选定的私有临时工作根；本函数只读取身份和挂载信息。
    """
    if not isinstance(path, Path) or not path.is_absolute():
        raise LocalLauncherFailure("launcher_workspace_unavailable")
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_DIRECTORY | os.O_CLOEXEC)
        try:
            value = os.fstat(fd)
            flags = os.fstatvfs(fd).f_flag
            required = os.ST_NODEV | os.ST_NOEXEC | os.ST_NOSUID
            # 由已打开目录的 mount ID 找到实际文件系统，也覆盖绑定挂载和子目录。
            info = Path(f"/proc/self/fdinfo/{fd}").read_text(encoding="ascii").splitlines()
            mount_id, = [line.split()[1] for line in info if line.startswith("mnt_id:")]
            mounts = Path("/proc/self/mountinfo").read_bytes().splitlines()
            mount, = [line for line in mounts if line.split(b" ", 1)[0] == mount_id.encode("ascii")]
            valid = (value.st_uid == value.st_gid == 0 and stat.S_IMODE(value.st_mode) == 0o700
                     and flags & required == required and not flags & os.ST_RDONLY
                     and mount.partition(b" - ")[2].split(b" ", 1)[0] == b"tmpfs")
        finally:
            os.close(fd)
    except (OSError, ValueError, IndexError):
        raise LocalLauncherFailure("launcher_workspace_unavailable") from None
    if not valid:
        raise LocalLauncherFailure("launcher_workspace_unavailable")


__all__ = ["require_root_tmpfs_directory_v1"]
